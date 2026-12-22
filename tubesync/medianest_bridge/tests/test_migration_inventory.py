"""Synthetic mounted library and disposable Django and Huey stores."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.apps import apps
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from huey import MemoryHuey, SqliteHuey

from sync.choices import YouTube_SourceType
from sync.models import Media, Source

from ..migration_inventory import inventory
from ..models import VideoFileRemoval
from .test_mapping import make_download_task

UPLOAD = 'AbCdEfGhI_1'
OTHER = 'abCdEfGhI_1'
CREATOR = 'UC' + 'a' * 22


def has_owner_models():
    """Ownership can land before creator reservations or shared removal."""
    labels = {model._meta.label for model in apps.get_models()}
    return {
        'medianest_bridge.ManagedUpload',
        'medianest_bridge.UploadOccurrence',
        'medianest_bridge.SharedRemoval',
        'sync.CreatorEpisode',
        'sync.CreatorShow',
    } <= labels


def isolate_queues(test):
    queue = MemoryHuey()
    test.enterContext(patch('medianest_bridge.migration_catalog.HUEY', queue))
    test.enterContext(
        patch(
            'medianest_bridge.migration_catalog.get_queue',
            side_effect=lambda _: MemoryHuey(),
        )
    )
    return queue


def probe(fd):
    return dict(
        tracks='avc1,aac',
        cut='original',
        durationMs=3456,
        integrityVerified=os.read(fd, 20) == b'synthetic',
    )


def mount(root):
    info = root.stat()
    return [info.st_dev, info.st_ino]


class MigrationInventoryTests(TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.root = self.home / 'library'
        self.root.mkdir()
        self.enterContext(
            self.settings(
                DOWNLOAD_ROOT=self.root,
                CONFIG_BASE_DIR=self.home,
                SOURCE_DOWNLOAD_DIRECTORY_PREFIX=False,
            )
        )
        self.sources = set()
        self.params = dict(
            dataset='test',
            expected_mounts={'.': mount(self.root)},
            bridge_sources=self.sources,
            checkpoint=self.home / 'inventory.db',
            probe=probe,
            entry_rate=1000000,
        )
        self.queue = isolate_queues(self)

    def scan(self, **options):
        return inventory(self.root, **(self.params | options))

    def file(self, path, data=b'synthetic'):
        target = self.root / path
        target.parent.mkdir(exist_ok=True, parents=True)
        target.write_bytes(data)
        return target

    def seed(
        self, name='channel-1', path='channel/one.mp4', upload=UPLOAD, native=False
    ):
        channel = name == 'channel-1'
        source = Source(
            name=name,
            directory=name,
            key=CREATOR if channel else name,
            source_type=YouTube_SourceType.CHANNEL_ID
            if channel
            else YouTube_SourceType.PLAYLIST,
        )
        Source.objects.bulk_create([source])
        item = Media(
            source=source,
            key=upload,
            media_file=path,
            downloaded=bool(path),
            metadata=json.dumps(
                dict(
                    id=upload,
                    channel_id=CREATOR,
                    channel='One',
                    title='One',
                    upload_date='20260101',
                    private='do not export',
                )
            ),
        )
        Media.objects.bulk_create([item])
        if not native:
            self.sources.add(str(source.pk))
        return item

    def test_restart_matches_full_walk_without_writes(self):
        self.seed()
        self.seed('playlist-1', 'playlist/one.mp4')
        self.seed('pick-1', None)
        self.seed('control', 'elsewhere/one.mp4', OTHER, True)
        a = self.file('channel/one.mp4')
        b = self.file('playlist/one.mp4')
        self.file('elsewhere/one.mp4')
        self.file(
            'channel/one.nfo',
            f'<episodedetails><id>{UPLOAD}</id></episodedetails>'.encode(),
        )
        for suffix in ['.en.vtt', '.jpg', '.live_chat.json', '-poster.webp']:
            self.file('channel/one' + suffix)
        self.file('playlist/draft.mp4.part')
        receipt = self.home / 'legacy.ready'
        receipt.write_bytes(b'ready')
        with CaptureQueriesContext(connection) as queries:
            first = self.scan(checkpoint=self.home / 'control.db')
            self.assertTrue(first['complete'], first['errors'])
            for _ in range(25):
                page = self.scan(limit=1)
                if page['complete']:
                    break
                self.assertEqual(page['errors'], ['page-pending'])
                self.assertNotIn('media', page)
                self.assertFalse(page['files'])
            self.assertEqual(first, page)
        self.assertTrue(all(q['sql'].startswith('SELECT') for q in queries))
        self.assertEqual(receipt.read_bytes(), b'ready')
        self.assertNotIn('do not export', json.dumps(first))
        self.assertNotIn(str(self.root), json.dumps(first))
        files = {item['relativePath']: item for item in first['files']}
        video = files['channel/one.mp4']
        self.assertEqual(video['holds'], [])
        self.assertEqual(video['creatorId'], CREATOR)
        self.assertEqual(video['sha256'], files['playlist/one.mp4']['sha256'])
        self.assertNotEqual(
            video['generation'], files['playlist/one.mp4']['generation']
        )
        self.assertEqual(a.read_bytes(), b.read_bytes())
        self.assertEqual(len(video['sidecars']), 5)
        self.assertEqual(files['elsewhere/one.mp4']['ownership'], 'native')
        self.assertEqual(files['elsewhere/one.mp4']['uploadId'], OTHER)
        self.assertEqual(files['playlist/draft.mp4.part']['kind'], 'partial')
        self.assertEqual({m['uploadDate'] for m in first['media']}, {'20260101'})

    def test_queue_and_generation_receipts_remain_intact(self):
        item = self.seed()
        path = self.file('channel/one.mp4')

        @self.queue.task()
        def download_media_file(media_id):
            self.fail('must never execute')

        self.queue.enqueue(download_media_file.s(str(item.pk)))
        make_download_task(item)
        VideoFileRemoval.objects.create(
            media_uuid=uuid4(),
            source_uuid=item.source_id,
            video_id=UPLOAD,
            video_path=str(path),
            completed=True,
            files=[dict(path=str(path), identity=[123, 456])],
        )
        before = self.queue.storage.enqueued_items()
        result = self.scan()
        self.assertEqual(self.queue.storage.enqueued_items(), before)
        self.assertEqual({j['state'] for j in result['jobs']}, {'running', 'queued'})
        self.assertEqual(
            result['files'][0]['holds'], ['job-pending', 'removal-conflict']
        )
        self.assertTrue(result['removals'][0]['completed'])

    def test_source_job_holds_only_affected_upload_but_index_blocks_all(self):
        first = self.seed()
        second = self.seed('control', 'other/two.mp4', OTHER)
        self.file('channel/one.mp4')
        self.file('other/two.mp4')

        @self.queue.task()
        def rename_all_media_for_source(source_id):
            self.fail('must never execute')

        @self.queue.task()
        def index_source(source_id):
            self.fail('must never execute')

        self.queue.enqueue(rename_all_media_for_source.s(str(first.source_id)))
        rows = {f['uploadId']: f for f in self.scan()['files']}
        self.assertEqual(rows[UPLOAD]['holds'], ['job-pending'])
        self.assertEqual(rows[OTHER]['holds'], [])
        self.queue.enqueue(index_source.s(str(second.source_id)))
        after = self.scan(checkpoint=self.home / 'new.db')
        self.assertEqual(len(after['files']), 2)
        for row in after['files']:
            self.assertEqual(row['holds'], ['job-pending'])

    def test_completed_legacy_receipt_follows_upload_after_a_rename(self):
        first = self.seed()
        self.seed('control', 'other/two.mp4', OTHER)
        self.file('channel/one.mp4')
        self.file('other/two.mp4')
        VideoFileRemoval.objects.create(
            media_uuid=uuid4(),
            source_uuid=first.source_id,
            video_id=UPLOAD,
            video_path=str(self.root / 'elsewhere/old.mp4'),
            completed=True,
            files=[],
        )
        rows = {f['uploadId']: f for f in self.scan()['files']}
        self.assertEqual(rows[UPLOAD]['holds'], ['removal-conflict'])
        self.assertEqual(rows[OTHER]['holds'], [])

    def test_shared_receipts_match_by_upload_or_occurrence_even_if_complete(self):
        first = self.seed()
        self.seed('control', 'other/two.mp4', OTHER)
        self.file('channel/one.mp4')
        self.file('other/two.mp4')
        for upload, media in ((UPLOAD, str(uuid4())), (None, str(first.pk))):
            for completed in (True, False):
                receipt = dict(uploadId=upload, mediaId=media, completed=completed)
                with patch(
                    'medianest_bridge.migration_catalog._managed',
                    return_value=dict(
                        managed=[],
                        episodes=[],
                        sharedRemovals=[receipt],
                    ),
                ):
                    result = self.scan(checkpoint=self.home / str(uuid4()))
                rows = {f['uploadId']: f for f in result['files']}
                self.assertEqual(rows[UPLOAD]['holds'], ['removal-conflict'])
                self.assertEqual(rows[OTHER]['holds'], [])

    def test_source_art_is_never_attached_to_a_same_stem_video(self):
        self.seed()
        self.file('channel/one.mp4')
        self.file('channel/one-poster.webp')
        names = ['poster', 'season-poster', 'banner', 'background', 'thumbnail']
        for stem in names:
            self.file('channel/' + stem + '.mp4')
            self.file('channel/' + stem + '.jpg')
        files = {f['relativePath']: f for f in self.scan()['files']}
        for stem in names:
            video = files['channel/' + stem + '.mp4']
            self.assertIn('source-artwork-conflict', video['holds'])
            self.assertEqual(video['sidecars'], [])
            self.assertEqual(files['channel/' + stem + '.jpg']['videoPaths'], [])
        self.assertEqual(files['channel/one.mp4']['holds'], [])
        self.assertEqual(
            files['channel/one.mp4']['sidecars'], ['channel/one-poster.webp']
        )

    def test_empty_trickplay_directory_blocks_video_across_pages(self):
        self.seed()
        self.file('channel/one.mp4')
        directory = self.root / 'channel/one.trickplay'
        directory.mkdir()
        first = self.scan()
        self.assertTrue(first['complete'])
        self.assertEqual(len(first['files']), 1)
        video = first['files'][0]
        self.assertEqual(video['holds'], ['unsupported-trickplay'])
        (evidence,) = video['unsupportedSidecars']
        self.assertEqual(evidence['relativePath'], 'channel/one.trickplay')
        self.assertEqual(len(evidence['generation']), 64)
        for _ in range(5):
            page = self.scan(limit=1, checkpoint=self.home / 'resumed.db')
            if page['complete']:
                break
        self.assertEqual(page, first)
        (directory / 'frame.jpg').write_bytes(b'frame')
        self.assertEqual(self.scan()['errors'], ['stale-checkpoint'])
        fresh = self.scan(checkpoint=self.home / 'new.db')
        self.assertIn('unsupported-trickplay', fresh['files'][0]['holds'])

    def test_frozen_queue_read_does_not_create_wal_or_ignore_pending_writes(self):
        path = self.home / 'isolated.db'
        queue = SqliteHuey(filename=str(path))

        @queue.task()
        def queued():
            self.fail('must never execute')

        queue.enqueue(queued.s())
        queue.storage.close()
        with patch('medianest_bridge.migration_catalog.HUEY', queue):
            before = path.read_bytes()
            self.assertEqual(self.scan()['jobs'][0]['state'], 'queued')
            self.assertEqual(path.read_bytes(), before)
            self.assertFalse(Path(str(path) + '-shm').exists())
            Path(str(path) + '-wal').write_bytes(b'pending')
            self.assertEqual(self.scan()['errors'], ['queue-not-frozen'])

    def test_corrupt_queue_cannot_establish_absence(self):
        self.queue.storage.enqueue(b'unreadable-task')
        self.assertEqual(self.scan()['errors'], ['queue-unavailable'])

    def test_interrupted_hash_uses_only_verified_cache(self):
        self.file('a.mp4')
        self.file('b.mp4')
        seen = []

        def fail(fd):
            seen.append(fd)
            if len(seen) == 2:
                raise InterruptedError
            return probe(fd)

        self.assertFalse(self.scan(probe=fail)['complete'])
        self.assertEqual(len(self.scan(probe=fail)['files']), 2)
        self.assertEqual(len(seen), 3)

    def test_file_and_target_drift_require_new_checkpoint(self):
        a = self.file('a.mp4')
        self.file('b.mp4')
        self.assertFalse(self.scan(limit=2)['complete'])
        self.assertEqual(self.scan(dataset='other')['errors'], ['stale-checkpoint'])
        a.write_bytes(b'changed')
        self.assertEqual(self.scan()['errors'], ['stale-checkpoint'])
        self.assertTrue(self.scan(checkpoint=self.home / 'fresh.db')['complete'])

    def test_catalog_drift(self):
        self.file('channel/one.mp4')
        self.assertFalse(self.scan(limit=1)['complete'])
        self.seed()
        self.assertEqual(self.scan()['errors'], ['stale-checkpoint'])

    def test_missing_mount_links_and_in_tree_checkpoint(self):
        self.assertFalse(self.scan(expected_mounts={})['complete'])
        self.assertFalse(self.scan(expected_mounts={'.': [0, 0]})['complete'])
        self.assertFalse(
            self.scan(expected_mounts={'.': mount(self.root), 'video': [0, 0]})[
                'complete'
            ]
        )
        self.assertFalse(self.scan(checkpoint=self.root / 'cache.db')['complete'])
        self.assertFalse((self.root / 'cache.db').exists())
        (self.root / 'link').symlink_to(self.home)
        self.assertEqual(self.scan()['errors'], ['link-or-special-file'])

    def test_missing_rows_only_reported_when_complete(self):
        self.seed()
        self.seed('unsafe', '../outside.mp4', OTHER)
        with patch('os.scandir', side_effect=PermissionError):
            self.assertFalse(self.scan()['complete'])
        rows = {item['uploadId']: item for item in self.scan()['media']}
        self.assertEqual(rows[UPLOAD]['presence'], 'missing')
        self.assertEqual(rows[OTHER]['presence'], 'unknown')
        self.assertIn('unsafe-path', rows[OTHER]['holds'])

    def test_hardlinks_orphans_shared_sidecars_and_identity_conflicts(self):
        self.seed()
        path = self.file('channel/one.mp4')
        self.file('channel/one.mkv').unlink()
        (self.root / 'channel/one.mkv').hardlink_to(path)
        self.file(
            'channel/one.nfo',
            f'<episodedetails><id>{OTHER}</id></episodedetails>'.encode(),
        )
        self.file(f'retained/one [{UPLOAD}].mp4')
        self.file(
            f'retained/one [{UPLOAD}].info.json',
            json.dumps(dict(id=UPLOAD, channel_id=CREATOR)).encode(),
        )
        files = {f['relativePath']: f for f in self.scan()['files']}
        video = files['channel/one.mp4']
        self.assertEqual(video['links'], 2)
        self.assertEqual(video['inode'], files['channel/one.mkv']['inode'])
        self.assertIn('shared-sidecar', video['holds'])
        self.assertIn('identity-conflict', video['holds'])
        self.assertIsNone(video['uploadId'])
        retained = files[f'retained/one [{UPLOAD}].mp4']
        self.assertEqual(retained['uploadId'], UPLOAD)
        self.assertEqual(retained['ownership'], 'orphan')
        self.assertIn('ownership-unverified', retained['holds'])

    def test_no_probe_duplicate_claim_and_conflicting_uploader(self):
        self.seed()
        self.seed('playlist-1', 'channel/one.mp4')
        self.file('channel/one.mp4')
        self.file(
            'channel/one.info.json',
            json.dumps(
                dict(id=UPLOAD, channel_id=CREATOR, uploader_id='UC' + 'b' * 22)
            ).encode(),
        )
        video = next(f for f in self.scan(probe=None)['files'] if f['kind'] == 'video')
        self.assertEqual(
            video['holds'],
            ['creator-conflict', 'duplicate-path', 'integrity-unverified'],
        )

    def test_owner_support_matches_installed_capabilities(self):
        if not has_owner_models():
            from ..migration_bindings import Bindings

            self.assertFalse(self.scan()['ownerModel'])
            with self.assertRaisesRegex(ValueError, 'owner-unavailable'):
                Bindings('test', {'uploadId': UPLOAD})
            return
        owner = apps.get_model('medianest_bridge', 'ManagedUpload')
        from sync.creator_episode import reserve_episode
        from ..publication import proof

        item = self.seed('pick-1', None)
        episode = reserve_episode(
            dataset='test',
            upload_id=UPLOAD,
            metadata=json.loads(item.metadata),
            extension='mp4',
        )
        path = self.file(episode.relative_path)
        self.file(episode.nfo_path, episode.episode_nfo())
        row = owner.objects.create(
            dataset='test',
            trigger_media_uuid=item.pk,
            state='complete',
            upload_id=UPLOAD,
            creator_id=CREATOR,
            relative_path=episode.relative_path,
            size_bytes=path.stat().st_size,
            manifest={'files': {episode.relative_path: proof(path)}},
        )
        result = self.scan()
        self.assertTrue(result['ownerModel'])
        self.assertEqual(result['episodes'][0]['dayIndex'], 1)
        video = next(f for f in result['files'] if f['kind'] == 'video')
        self.assertEqual(video['ownership'], 'managed')
        self.assertEqual(video['holds'], [])
        owner.objects.filter(pk=row.pk).update(claim_token=uuid4())
        after = self.scan(checkpoint=self.home / 'second.db')
        self.assertIn(
            'owner-unverified',
            next(f for f in after['files'] if f['kind'] == 'video')['holds'],
        )
        owner.objects.filter(pk=row.pk).update(claim_token=None)
        self.file(f'.medianest-staging/{row.pk}/{row.generation}/caption-0.vtt')
        interrupted = self.scan(checkpoint=self.home / 'third.db')
        self.assertIn(
            'caption-pending',
            next(f for f in interrupted['files'] if f['kind'] == 'video')['holds'],
        )
