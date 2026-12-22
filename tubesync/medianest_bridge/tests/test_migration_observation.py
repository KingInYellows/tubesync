"""Exercise interrupted walks, catalog joins, grant scopes and held revalidation."""

import json
import os
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.db import connection
from django.test import TestCase
from huey import MemoryHuey

from sync.models import Media, MediaServer, Source
from .. import legacy_inventory, migration_observation as observation
from .. import migration_runtime as runtime
from ..migration_export import load_export, verify_fence
from ..migration_walk import InventoryHold
from ..models import HouseholdPolicy, VideoFileRemoval
from .test_migration_export import make_queues, period
from .test_ownership import UPLOAD, occurrence


class SyntheticDecoder:
    def __init__(self):
        self.data = b''

    def write(self, block):
        self.data += block

    def finish(self, sha):
        return dict(
            tracks='synthetic',
            durationMs=1000,
            cut='observed-bytes:' + sha,
            integrityVerified=self.data == b'movie',
        )


class ObservationFixture:
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory()))
        self.root = self.base / 'library'
        self.config = self.base / 'config'
        self.queues = make_queues(self.config)
        video = self.root / 'video'
        video.mkdir(parents=True)
        self.movie = video / f'One [{UPLOAD}].mkv'
        self.movie.write_bytes(b'movie')
        self.movie.with_suffix('.nfo').write_text(
            f'<episodedetails><uniqueid type="youtube">{UPLOAD}</uniqueid></episodedetails>'
        )
        self.item = occurrence(direct=True)
        Media.objects.filter(pk=self.item.pk).update(
            metadata=json.dumps(
                dict(id=UPLOAD, channel_id='UC' + 'a' * 22, private='never export')
            ),
            downloaded=True,
            downloaded_filesize=5,
            media_file=str(self.movie.relative_to(self.root)),
        )
        self.enterContext(
            self.settings(
                CONFIG_BASE_DIR=self.config,
                DOWNLOAD_ROOT=self.root,
                SOURCE_DOWNLOAD_DIRECTORY_PREFIX=True,
                DOWNLOAD_VIDEO_DIR='video',
            )
        )
        # The ORM runs on Django's disposable test connection. Pin the
        # service's independent file preflight to a private inode.
        self.database = self.config / 'db.sqlite3'
        self.database.write_bytes(b'synthetic database identity')
        self.enterContext(patch.object(connection, 'close'))
        self.enterContext(
            patch.dict(connection.settings_dict, NAME=runtime.sqlite_uri(self.database))
        )
        self.enterContext(patch.dict(os.environ, runtime.HOLDS))
        self.enterContext(
            patch.object(observation, 'probe_version', return_value='fixture-v1')
        )
        self.decoder = self.enterContext(
            patch.object(
                observation,
                'decoder',
                side_effect=lambda: nullcontext(SyntheticDecoder()),
            )
        )
        self.request = dict(
            version=1,
            mode='observe',
            **period(),
            target=dict(
                serverId='server', sectionId='1', epoch='unit', dataset='default'
            ),
            downloadRoot=str(self.root),
            configRoot=str(self.config),
            bridgeSources=[str(self.item.source_id)],
            mounts={
                k: runtime.identity((self.root / k).stat()) for k in ('.', 'video')
            },
            database=runtime.identity(self.database.stat()),
            pageSize=2,
            reserveBytes=1,
            entriesPerSecond=100000,
            hashBytesPerSecond=1000000,
            maxBytes=1024,
        )
        self.new_directory()

    def new_directory(self):
        self.output = self.base / uuid4().hex
        self.output.mkdir(mode=0o700)
        self.request['directory'] = str(self.output)

    def protect(self):
        HouseholdPolicy.objects.create(protected=True)
        with patch.object(legacy_inventory, 'get_queue', return_value=MemoryHuey()):
            legacy_inventory.build_inventory(drained=True)
        self.request.update(mode='fenced', fenceDigest='1' * 64)

    def scan(self, *, pages=None, resume=None, digest='a' * 64):
        with observation._lock(self.output, resume):
            return observation._scan(self.request, digest, pages)

    def evidence(self):
        return load_export(self.output, self.scan()['manifestDigest'])


class ObservationTests(ObservationFixture, TestCase):
    def test_observe_partial_then_resume_before_protection(self):
        partial = self.scan(pages=1)
        self.assertEqual(partial['status'], 'partial')
        self.assertFalse((self.output / 'manifest.json').exists())
        with self.assertRaisesRegex(InventoryHold, 'stale-resume'):
            self.scan(resume='b' * 64)
        result = self.scan(resume=partial['checkpointDigest'])
        evidence = load_export(self.output, result['manifestDigest'])
        (movie,) = [row for row in evidence['files'] if row['kind'] == 'video']
        self.assertEqual(movie['holds'], [])
        self.assertEqual(movie['uploadId'], UPLOAD)
        self.assertNotIn('never export', json.dumps(evidence))
        self.assertFalse(HouseholdPolicy.objects.exists())
        self.assertFalse(list(self.config.glob('legacy*')))
        with self.assertRaisesRegex(InventoryHold, 'unfenced'):
            verify_fence(evidence)
        self.decoder.assert_called_once()

    def test_same_request_resume_cannot_change_binding(self):
        partial = self.scan(pages=1)
        with self.assertRaisesRegex(InventoryHold, 'stale-checkpoint'):
            self.scan(resume=partial['checkpointDigest'], digest='b' * 64)

    def test_cross_window_reuse_requires_the_same_file_generation(self):
        first = self.scan()
        self.request.update(
            cache=dict(
                directory=str(self.output), checkpointDigest=first['checkpointDigest']
            )
        )
        self.new_directory()
        cached = self.scan()
        self.assertEqual(cached['reusedBytes'], 5)
        self.assertEqual(cached['chargedBytes'] + 5, first['chargedBytes'])
        self.decoder.assert_called_once()
        self.new_directory()
        self.movie.write_bytes(b'other')
        (movie,) = [r for r in self.evidence()['files'] if r['kind'] == 'video']
        self.assertIn('integrity-unverified', movie['holds'])
        self.assertEqual(self.decoder.call_count, 2)

    def test_budget_and_window_refuse_without_a_complete_manifest(self):
        self.request.update(maxBytes=4)
        result = self.scan()
        self.assertEqual(
            (result['status'], result['reason']), ('partial', 'byte-limit')
        )
        self.assertFalse((self.output / 'manifest.json').exists())
        self.new_directory()
        self.request.update(expiresAtMs=1)
        with self.assertRaisesRegex(InventoryHold, 'outside-window'):
            self.scan()

    def test_indexed_seek_requires_opt_in_and_debits_a_second_pass(self):
        indexed = self.movie.with_suffix('.mp4')
        indexed.write_bytes(b'moov-at-end')
        with patch.object(
            observation,
            'seek_probe',
            return_value=dict(
                integrityVerified=True,
                tracks='synthetic',
                cut='exact',
                durationMs=7,
            ),
        ) as probe:
            default = self.scan()
            probe.assert_not_called()
            self.new_directory()
            self.request.update(allowSeekableProbe=True)
            explicit = self.scan()
            self.assertEqual(
                explicit['chargedBytes'] - default['chargedBytes'],
                indexed.stat().st_size,
            )
            probe.assert_called_once()

    def test_only_the_exact_empty_cache_marker_is_recognized(self):
        cache = self.root / 'cache'
        cache.mkdir()
        (cache / '.ignore').touch()
        (cache / 'peer').touch()
        files = {r['relativePath']: r['kind'] for r in self.evidence()['files']}
        self.assertEqual(files['cache/.ignore'], 'cache-marker')
        self.assertEqual(files['cache/peer'], 'unknown')
        self.new_directory()
        os.link(cache / '.ignore', cache / 'other')
        files = {r['relativePath']: r['kind'] for r in self.evidence()['files']}
        self.assertEqual(files['cache/.ignore'], 'unknown')

    def test_catalog_drift_across_final_checks_is_held(self):
        snapshot = observation._snapshot

        def interfere(request):
            value = snapshot(request)
            Media.objects.filter(pk=self.item.pk).update(downloaded=False)
            return value

        with (
            patch.object(observation, '_snapshot', interfere),
            self.assertRaisesRegex(InventoryHold, 'catalog-or-queue-changed'),
        ):
            self.scan()
        self.assertFalse((self.output / 'manifest.json').exists())

    def test_fenced_export_and_selected_revalidation_preserve_ready_receipt(self):
        self.protect()
        _, ready = legacy_inventory._files('default')
        stamp = ready.stat()
        before = ready.read_bytes()
        data = self.evidence()
        for options in ({}, {'check_catalog': True}, {'upload_ids': [UPLOAD]}):
            verify_fence(data, **options)
        self.assertEqual(ready.stat().st_mtime_ns, stamp.st_mtime_ns)
        self.assertEqual(ready.read_bytes(), before)
        self.movie.with_suffix('.en.vtt').write_text('unplanned')
        with self.assertRaisesRegex(InventoryHold, 'sidecar-changed'):
            verify_fence(data, upload_ids=[UPLOAD])
        with self.assertRaisesRegex(InventoryHold, 'file-changed'):
            verify_fence(data, check_catalog=True)
        self.decoder.assert_called_once()

    def test_late_registration_or_released_switch_blocks_effects(self):
        self.protect()
        data = self.evidence()
        for key in runtime.HOLDS:
            with (
                patch.dict(os.environ, {key: 'bad'}),
                self.assertRaisesRegex(InventoryHold, 'unsafe-flags'),
            ):
                verify_fence(data)
        MediaServer.objects.bulk_create(
            [MediaServer(server_type='p', host='fixture', port=1)]
        )
        with self.assertRaisesRegex(InventoryHold, 'plex-registered'):
            verify_fence(data)

    def test_selected_row_drift_and_unrelated_control(self):
        self.protect()
        data = self.evidence()
        Media.objects.filter(pk=self.item.pk).update(downloaded=False)
        with self.assertRaisesRegex(InventoryHold, 'catalog-changed'):
            verify_fence(data, upload_ids=[UPLOAD])
        with self.assertRaisesRegex(InventoryHold, 'upload-missing'):
            verify_fence(data, upload_ids=[UPLOAD.swapcase()])

    def test_queue_sidecar_drift_blocks_even_an_unscoped_guard(self):
        self.protect()
        data = self.evidence()
        (self.queues / 'huey_tasks.db-shm').write_bytes(b'late')
        with self.assertRaisesRegex(InventoryHold, 'queue-changed'):
            verify_fence(data)

    def test_completed_removal_between_review_and_prepare_blocks_selected_group(self):
        self.protect()
        data = self.evidence()
        VideoFileRemoval.objects.create(
            media_uuid=self.item.pk,
            source_uuid=self.item.source_id,
            video_id=UPLOAD,
            video_path=str(self.movie),
            completed=True,
            files=[],
        )
        with self.assertRaisesRegex(InventoryHold, 'catalog-changed'):
            verify_fence(data, upload_ids=[UPLOAD])

    def test_an_unfinished_same_stem_sidecar_blocks_only_its_group(self):
        self.movie.with_suffix('.en.vtt.part').write_bytes(b'partial')
        (movie,) = [r for r in self.evidence()['files'] if r['kind'] == 'video']
        self.assertIn('unrecognized-sidecar', movie['holds'])

    def test_scope_and_writable_input_refusals(self):
        with self.assertRaisesRegex(InventoryHold, 'read-only-mount-required'):
            observation._validate(self.request)
        self.request.update(bridgeSources=[])
        with self.assertRaisesRegex(InventoryHold, 'source-scope'):
            self.scan()

    def test_new_source_or_wrong_database_is_held(self):
        self.protect()
        data = self.evidence()
        Source.objects.filter(pk=self.item.source_id).update(index_schedule=86400)
        with self.assertRaisesRegex(InventoryHold, 'fence-changed'):
            verify_fence(data)
        replacement = self.base / 'replacement'
        replacement.write_bytes(b'other')
        replacement.replace(self.database)
        with self.assertRaisesRegex(InventoryHold, 'database-changed'):
            verify_fence(data)
