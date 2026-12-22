"""Crash and reversal exercises for the pinned single-copy model snapshot."""

import errno
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.apps import apps
from django.db import transaction
from django.test import TestCase, SimpleTestCase

from huey import MemoryHuey

from sync.choices import YouTube_SourceType
from sync.models import Media, Source

from ..migration_adoption import Adoption
from ..migration_bridge import original
from ..migration_inventory import inventory
from ..migration_storage import move
from ..models import VideoFileRemoval
from .test_migration_inventory import (
    CREATOR,
    UPLOAD,
    has_owner_models,
    isolate_queues,
    mount,
    probe,
)

PLAN = 'a' * 64
DEST = f'creator-{CREATOR}/Season 2026/s2026e010101 - One [{UPLOAD}].mp4'


class NoReplaceTests(SimpleTestCase):
    def test_rename_never_replaces_competing_file(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        src, dst = root / 'source', root / 'destination'
        src.write_bytes(b'planned')
        dst.write_bytes(b'later')
        identity = src.stat()
        with self.assertRaises(OSError) as failure:
            move(src, dst)
        self.assertEqual(failure.exception.errno, errno.EEXIST)
        self.assertEqual(dst.read_bytes(), b'later')
        self.assertEqual(src.read_bytes(), b'planned')
        fresh = root / 'unused'
        move(src, fresh)
        self.assertFalse(src.exists())
        self.assertTrue(os.path.samestat(identity, fresh.stat()))


@skipUnless(has_owner_models(), 'Full single-copy model set unavailable')
class AdoptionTests(TestCase):
    dataset = 'test'

    def setUp(self):
        isolate_queues(self)
        self.base = Path(self.enterContext(TemporaryDirectory()))
        (self.base / '.synthetic').touch()
        self.root = self.base / 'library'
        self.root.mkdir()
        self.vault = self.base / 'recovery'
        self.vault.mkdir(mode=0o700)
        self.enterContext(
            self.settings(
                DOWNLOAD_ROOT=self.root,
                CONFIG_BASE_DIR=self.base,
                SOURCE_DOWNLOAD_DIRECTORY_PREFIX=False,
            )
        )
        self.sources = []
        self.metadata = dict(
            id=UPLOAD,
            channel_id=CREATOR,
            channel='First',
            title='One',
            upload_date='20260101',
        )
        self.asset = self.seed('channel')
        self.target = self.root / DEST
        self.owner = apps.get_model('medianest_bridge', 'ManagedUpload')
        self.link = apps.get_model('medianest_bridge', 'UploadOccurrence')

    def seed(self, folder, link=None):
        source = Source(
            name=folder,
            directory=folder,
            key=folder,
            source_type=YouTube_SourceType.PLAYLIST,
        )
        Source.objects.bulk_create([source])
        self.sources.append(str(source.pk))
        name = folder + '/one.mp4'
        path = self.root / name
        path.parent.mkdir()
        if link is not None:
            path.hardlink_to(link)
        else:
            path.write_bytes(b'synthetic')
        path.with_suffix('.en.vtt').write_bytes(b'caption')
        path.with_suffix('.jpg').write_bytes(b'thumbnail')
        path.with_suffix('.nfo').write_text(
            f'<episodedetails><id>{self.metadata["id"]}</id></episodedetails>'
        )
        Media.objects.bulk_create(
            [
                Media(
                    source=source,
                    key=self.metadata['id'],
                    media_file=name,
                    downloaded=True,
                    metadata=json.dumps(self.metadata),
                )
            ]
        )
        return path

    def prepare(self, selected='channel/one.mp4', plan=PLAN, destination=DEST):
        upload = self.metadata['id']
        self.plan = plan
        page = inventory(
            self.root,
            dataset=self.dataset,
            expected_mounts={'.': mount(self.root)},
            bridge_sources=set(self.sources),
            checkpoint=self.base / str(uuid4()),
            probe=probe,
            entry_rate=1000000,
        )
        self.assertTrue(page['complete'], page['errors'])
        videos = [r for r in page['files'] if r.get('uploadId') == upload]
        self.assertTrue(videos)
        names = {row['relativePath'] for row in videos} | {
            name for row in videos for name in row['sidecars']
        }
        self.item = dict(
            uploadId=upload,
            creatorId=CREATOR,
            selected=selected,
            destination=destination,
            originals=[
                original(row) for row in page['files'] if row['relativePath'] in names
            ],
            occurrences=[
                dict(mediaId=r['mediaId'], sourceId=r['sourceId'])
                for r in page['media']
                if r['uploadId'] == upload
            ],
            metadata=self.metadata,
        )
        self.step('prepare')

    def step(self, action, stop=None):
        def interrupt(phase):
            if phase == stop:
                raise InterruptedError(phase)

        return Adoption(self.root, self.vault, self.dataset, probe, interrupt).run(
            action, self.plan, self.item
        )

    def interrupted(self, action, *phases):
        for phase in phases:
            for boundary in ('before-', 'after-'):
                with self.assertRaisesRegex(InterruptedError, boundary + phase):
                    self.step(action, boundary + phase)
        return self.step(action)

    def test_each_boundary_replays_preserving_links_membership_and_artwork(self):
        second = self.seed('playlist', self.asset)
        art = self.target.parent.parent / 'poster.jpg'
        art.parent.mkdir()
        art.write_bytes(b'foreign-art')
        self.prepare()
        self.assertFalse(self.owner.objects.exists())
        self.assertFalse(list(self.vault.iterdir()))
        self.interrupted('stage', 'backup')
        receipt = self.interrupted('adopt', 'park', 'place', 'owner')
        self.assertEqual(receipt, self.step('adopt'))
        self.assertEqual(receipt, self.step('verify'))
        self.assertEqual(self.target.read_bytes(), b'synthetic')
        self.assertEqual(self.target.with_suffix('.en.vtt').read_bytes(), b'caption')
        self.assertIn(
            '<showtitle>First</showtitle>', self.target.with_suffix('.nfo').read_text()
        )
        self.assertFalse(self.asset.exists() or second.exists())
        self.assertEqual(self.link.objects.filter(attached=True).count(), 2)
        self.assertEqual(Source.objects.count(), 2)
        self.assertFalse(Media.objects.filter(downloaded=True).exists())
        self.interrupted('undo', 'unbind', 'withdraw', 'restore')
        self.assertEqual(self.step('undo'), self.step('verifyUndo'))
        self.assertFalse(self.target.exists())
        self.assertEqual(art.read_bytes(), b'foreign-art')
        self.assertTrue(self.asset.samefile(second))
        self.assertEqual(Media.objects.filter(downloaded=True).count(), 2)
        self.assertFalse(self.owner.objects.exists())

    def test_adopted_file_is_readable_without_inventing_a_cut(self):
        from .. import acquisition, shared_reads, shared_removal
        from ..legacy_inventory import build_inventory
        from ..ownership import FOLDER_PREFIX, detach

        from ..models import HouseholdPolicy

        self.dataset = 'default'
        HouseholdPolicy.objects.create(dataset='default', protected=True)
        source = Source.objects.get()
        Source.objects.update(
            name=FOLDER_PREFIX + source.name,
            directory=FOLDER_PREFIX + source.directory,
            write_subtitles=True,
            sub_langs='fr',
        )
        with patch(
            'medianest_bridge.legacy_inventory.get_queue', return_value=MemoryHuey()
        ):
            build_inventory(drained=True)
        self.prepare()
        self.step('stage')
        receipt = self.step('adopt')
        self.assertEqual(self.step('verify'), receipt)
        owner = self.owner.objects.get()
        row = Media.objects.select_related('source').get()
        state = shared_reads.snapshots([row])[row.pk][0]
        self.assertTrue(state['complete'], state)
        self.assertEqual(state['provenance'], 'historical')
        self.assertIsNone(state['policyVersion'])
        self.assertIsNone(state['sponsorBlock'])
        self.assertEqual(state['relativePath'], DEST)
        self.assertEqual(
            state['sidecars'], [dict(language='en', automatic=False, state='ready')]
        )
        self.assertEqual(
            receipt['adoption'],
            dict(
                provenance='historical',
                occurrences=[
                    dict(
                        sourceId=str(row.source_id),
                        singleCopy={**state, 'revision': str(owner.revision)},
                    )
                ],
            ),
        )
        self.assertEqual(shared_reads.managed_size_bytes(), self.target.stat().st_size)
        # The original timeline is unknown. A delayed job cannot fetch or
        # align new captions to it, even when a source requests more tracks.
        with patch.object(acquisition.captions, 'fetch_track') as fetch:
            acquisition.continue_captions(owner.pk, owner.generation)
            fetch.assert_not_called()
        detach(row.pk)
        retained = shared_removal._retained_state(row)
        self.assertEqual(retained['provenance'], 'historical')
        self.assertEqual(retained['referenceCount'], 0)
        self.assertTrue(retained['complete'])
        self.assertEqual(self.target.with_suffix('.en.vtt').read_bytes(), b'caption')

    def test_null_policy_requires_the_same_bound_historical_owner(self):
        from ..shared_reads import _verified_file

        self.prepare()
        self.step('stage')
        self.step('adopt')
        owner = self.owner.objects.get()
        self.assertTrue(_verified_file(owner))
        for field, value in [
            ('pk', uuid4()),
            ('upload_id', 'video000009'),
            ('creator_id', 'UC' + 'z' * 22),
            ('generation', 2),
            ('sponsor_block', False),
        ]:
            with self.subTest(field=field):
                changed = self.owner.objects.get()
                setattr(changed, field, value)
                self.assertFalse(_verified_file(changed))
        owner.manifest.pop('adoption')
        self.assertFalse(_verified_file(owner))

    def test_reuse_owned_episode_without_rewriting_generation(self):
        self.prepare()
        self.step('stage')
        first = self.step('adopt')
        stamp = self.target.stat()
        duplicate = self.seed('new')
        self.prepare(DEST, 'b' * 64)
        self.step('stage')
        previous = self.owner.objects.get().revision
        adopted = self.step('adopt')
        self.assertEqual(self.step('adopt'), adopted)
        self.assertEqual(adopted['ownerId'], first['ownerId'])
        self.assertEqual(adopted['generation'], first['generation'])
        self.assertEqual(self.owner.objects.get().revision, previous + 1)
        self.assertEqual(len(adopted['adoption']['occurrences']), 2)
        self.assertFalse(duplicate.exists())
        self.assertEqual(self.link.objects.count(), 2)
        self.step('undo')
        self.assertTrue(duplicate.exists())
        self.assertEqual(self.owner.objects.get().revision, previous)
        self.assertEqual(self.link.objects.count(), 1)
        self.assertEqual(self.target.stat().st_ino, stamp.st_ino)
        self.assertEqual(str(self.owner.objects.get().pk), first['ownerId'])

    def test_interrupted_placement_can_be_undone_without_owner(self):
        self.prepare()
        self.step('stage')
        with self.assertRaises(InterruptedError):
            self.step('adopt', 'after-place')
        self.step('undo')
        self.assertTrue(self.asset.exists())
        self.assertFalse(self.owner.objects.exists())

    def test_later_slot_or_asset_changes_are_preserved(self):
        self.prepare()
        self.step('stage')
        self.step('adopt')
        self.target.write_bytes(b'later')
        self.assertRaises(ValueError, self.step, 'undo')
        self.assertEqual(self.target.read_bytes(), b'later')
        self.assertTrue(self.owner.objects.exists())

    def test_late_claim_or_cleanup_receipt_is_a_hold(self):
        self.prepare()
        self.step('stage')
        self.step('adopt')
        self.owner.objects.update(claim_token=uuid4())
        self.assertRaises(ValueError, self.step, 'undo')
        self.owner.objects.update(claim_token=None)
        VideoFileRemoval.objects.create(
            media_uuid=Media.objects.get().pk,
            source_uuid=self.sources[0],
            video_id=UPLOAD,
            video_path=str(self.asset),
        )
        self.assertRaises(ValueError, self.step, 'undo')
        self.assertTrue(self.target.exists())

    def test_newly_occupied_or_mis_cased_destination(self):
        self.prepare()
        self.step('stage')
        alternate = self.target.parent.parent.with_name('Creator-' + CREATOR)
        alternate.mkdir()
        self.assertRaises(ValueError, self.step, 'adopt')
        self.assertTrue(self.asset.exists())

    def test_foreign_same_bytes_are_never_accepted(self):
        self.prepare()
        self.step('stage')
        self.target.parent.mkdir(parents=True)
        self.target.write_bytes(b'synthetic')
        self.assertRaises(ValueError, self.step, 'adopt')
        self.assertTrue(self.asset.exists())

    def test_only_exact_stem_nfo_is_used_for_dotted_video(self):
        other = self.seed('second')
        # Overlapping caption stems really are ambiguous. NFO and thumbnail
        # association is exact, even when both stems share one directory.
        for video in (self.asset, other):
            video.with_suffix('.en.vtt').unlink()
        dotted = self.asset.with_name('one.alt.mp4')
        for suffix in ('.mp4', '.nfo', '.jpg'):
            other.with_suffix(suffix).rename(dotted.with_suffix(suffix))
        Media.objects.filter(source_id=self.sources[1]).update(
            media_file=str(dotted.relative_to(self.root))
        )
        ambiguous = dotted.with_suffix('.en.vtt')
        ambiguous.write_bytes(b'caption')
        self.assertRaises(ValueError, self.prepare)
        ambiguous.unlink()
        self.prepare()
        self.step('stage')
        self.step('adopt')
        self.assertEqual(self.target.with_suffix('.jpg').read_bytes(), b'thumbnail')
        self.step('undo')
        self.assertTrue(self.asset.exists() and dotted.exists())

    def test_incompatible_selected_sidecars_hold_before_staging(self):
        for suffix in ('.en.srt', '.live_chat.json', '.vtt', '.info.json'):
            with self.subTest(suffix=suffix):
                file = self.asset.with_suffix(suffix)
                file.write_bytes(json.dumps(self.metadata).encode())
                self.assertRaises(ValueError, self.prepare)
                self.assertTrue(file.exists() and self.asset.exists())
                self.assertFalse(list(self.vault.iterdir()))
                self.assertFalse(self.owner.objects.exists())
                file.unlink()

    def test_served_manifest_passes_the_pinned_removal_checks(self):
        from types import SimpleNamespace
        from ..shared_removal import _manifest, _inspect

        self.prepare()
        self.step('stage')
        self.step('adopt')
        files = _manifest(self.owner.objects.get())
        self.assertEqual(
            set(files),
            {
                str(Path(DEST).with_suffix(ext))
                for ext in ('.mp4', '.nfo', '.jpg', '.en.vtt')
            },
        )
        _, inspected = _inspect(
            SimpleNamespace(files=files, directory_identity=None),
            Path(DEST),
            hash_content=True,
        )
        self.assertEqual(len(inspected), len(files))
        self.assertTrue(self.target.exists())

    def test_owner_validator_refusal_rolls_back_commit(self):
        self.prepare()
        self.step('stage')
        self.assertRaises(InterruptedError, self.step, 'adopt', 'before-park')
        with patch('medianest_bridge.shared_removal._manifest', side_effect=ValueError):
            self.assertRaises(ValueError, self.step, 'adopt')
        self.assertFalse(self.owner.objects.exists())
        self.assertFalse(self.link.objects.exists())
        self.step('undo')
        self.assertTrue(self.asset.exists())

    def test_caption_conflict_refuses_entire_item(self):
        other = self.seed('playlist')
        other.with_suffix('.en.vtt').write_bytes(b'different timing')
        self.assertRaises(ValueError, self.prepare)
        self.assertTrue(self.asset.exists() and other.exists())

    def test_lost_recovery_copy_blocks_adoption(self):
        self.prepare()
        self.step('stage')
        backup = next(
            p for p in self.vault.rglob('*') if p.is_file() and p.suffix != '.json'
        )
        backup.write_bytes(b'damaged')
        self.assertRaises(ValueError, self.step, 'adopt')
        self.assertTrue(self.asset.exists())

    @skipUnless(os.access('/dev/shm', os.W_OK), 'Separate temporary filesystem needed')
    def test_recovery_copy_can_cross_filesystems(self):
        self.vault = Path(self.enterContext(TemporaryDirectory(dir='/dev/shm')))
        if self.vault.stat().st_dev == self.root.stat().st_dev:
            self.skipTest('No second device')
        self.prepare()
        self.step('stage')
        self.step('adopt')
        self.step('undo')
        self.assertEqual(self.asset.read_bytes(), b'synthetic')

    def test_late_worker_blocks_adoption(self):
        from .test_mapping import make_download_task

        self.prepare()
        self.step('stage')
        make_download_task(Media.objects.get())
        self.assertRaises(ValueError, self.step, 'adopt')
        self.assertTrue(self.asset.exists())

    def test_other_upload_cannot_claim_an_interrupted_show_publication(self):
        self.prepare()
        self.step('stage')
        first = self.item
        key = 'SingleFile1'
        self.metadata = self.metadata | dict(id=key, upload_date='20260102')
        second = self.seed('solo')
        dest = DEST.replace(UPLOAD, key).replace('010101', '010201')
        self.prepare('solo/one.mp4', destination=dest)
        self.step('stage')
        other = self.item
        self.item = first
        self.assertRaises(InterruptedError, self.step, 'adopt', 'before-owner')
        show = self.target.parent.parent / 'tvshow.nfo'
        self.assertTrue(show.exists())
        self.item = other
        self.assertRaises(ValueError, self.step, 'adopt')
        self.assertTrue(second.exists())
        self.assertFalse(self.owner.objects.exists())
        self.item = first
        self.step('adopt')
        self.step('undo')
        self.assertFalse(show.exists())
        self.item = other
        self.step('adopt')
        self.step('undo')
        self.assertTrue(second.exists() and self.asset.exists())
        self.assertFalse(show.exists())

    def test_show_created_after_placement_plan_cannot_be_claimed_or_deleted(self):
        from sync.models import CreatorShow

        self.prepare()
        self.step('stage')
        self.assertRaises(InterruptedError, self.step, 'adopt', 'before-park')
        with transaction.atomic():
            from sync.creator_episode import reserve_episode

            slot = reserve_episode(
                dataset='test',
                upload_id=UPLOAD,
                metadata=self.metadata,
                extension='mp4',
            )
            slot.delete()
        self.assertRaises(ValueError, self.step, 'adopt')
        self.assertTrue(CreatorShow.objects.exists())
        self.assertFalse(self.owner.objects.exists())
        self.assertTrue(self.asset.exists())

    def test_rollback_reuses_deterministic_keys_after_unrelated_commit(self):
        self.prepare()
        self.step('stage')
        self.assertRaises(InterruptedError, self.step, 'adopt', 'before-owner')
        other = self.owner.objects.create(
            dataset='test', upload_id='SingleFile1', trigger_media_uuid=uuid4()
        )
        self.link.objects.create(
            media_uuid=other.trigger_media_uuid, source_uuid=uuid4(), upload=other
        )
        self.step('adopt')
        self.step('undo')
        self.assertEqual(self.link.objects.get().pk, other.trigger_media_uuid)
        self.assertEqual(self.owner.objects.get().pk, other.pk)

    def test_later_shared_creator_cannot_lose_its_show(self):
        from sync.creator_episode import reserve_episode

        self.prepare()
        self.step('stage')
        self.step('adopt')
        key = 'SingleFile1'
        reserve_episode(
            dataset='test',
            upload_id=key,
            metadata=self.metadata | dict(id=key),
            extension='mp4',
        )
        self.assertRaises(ValueError, self.step, 'undo')
        self.assertTrue(self.target.exists())
        self.assertTrue((self.target.parent.parent / 'tvshow.nfo').exists())

    def test_late_source_or_unscopable_task_holds(self):
        from .test_mapping import make_download_task

        self.prepare()
        self.step('stage')
        for task in ('sync.tasks.rename_all_media_for_source', 'unknown'):
            job = make_download_task(
                Media.objects.get(), name=task, task_params=[[self.sources[0]], '{}']
            )
            self.assertRaises(ValueError, self.step, 'adopt')
            self.assertTrue(self.asset.exists())
            job.delete()

    def test_unexpected_source_sidecar_before_stage_is_not_ignored(self):
        self.prepare()
        late = self.asset.with_suffix('.fr.srt')
        late.write_bytes(b'later')
        self.assertRaises(ValueError, self.step, 'prepare')
        self.assertRaises(ValueError, self.step, 'stage')
        self.assertEqual(late.read_bytes(), b'later')

    def test_unplanned_creator_sidecar_blocks_placement(self):
        self.prepare()
        self.step('stage')
        self.target.parent.mkdir(parents=True)
        self.target.with_suffix('.fr.srt').write_bytes(b'later')
        self.assertRaises(ValueError, self.step, 'adopt')
        self.assertTrue(self.asset.exists())

    def test_late_sibling_blocks_verification_and_undo(self):
        self.prepare()
        self.step('stage')
        self.step('adopt')
        for file in (self.target, self.asset):
            late = file.with_suffix('.fr.srt')
            late.write_bytes(b'later')
            self.assertRaises(ValueError, self.step, 'verify')
            self.assertRaises(ValueError, self.step, 'undo')
            self.assertTrue(self.target.exists())
            self.assertEqual(late.read_bytes(), b'later')
            late.rename(late.parent / 'unrelated.srt')
        self.step('undo')

    def check_serving_parent_retry(self, folder):
        self.prepare()
        self.step('stage')
        fsync = os.fsync

        def fail(fd):
            if folder.exists() and os.path.samestat(os.fstat(fd), folder.parent.stat()):
                raise OSError('serving directory sync failed')
            fsync(fd)

        with patch.object(os, 'fsync', fail):
            for _ in range(2):
                with self.assertRaisesRegex(OSError, 'serving directory sync failed'):
                    self.step('adopt')
                self.assertTrue(folder.is_dir())
                self.assertFalse(any(folder.iterdir()))
                self.assertFalse(self.owner.objects.exists())
        self.step('adopt')
        self.assertEqual(self.target.read_bytes(), b'synthetic')
        self.step('undo')
        self.assertEqual(self.asset.read_bytes(), b'synthetic')

    def test_interrupted_creator_directory_sync_precedes_every_publication(self):
        self.check_serving_parent_retry(self.target.parent.parent)

    def test_interrupted_season_directory_sync_precedes_every_publication(self):
        self.check_serving_parent_retry(self.target.parent)

    def test_existing_staged_entry_requires_successful_parent_sync(self):
        self.prepare()
        self.step('stage')
        work = next(self.base.glob('.custody-*'))
        with patch('medianest_bridge.migration_adoption._sync', side_effect=OSError):
            self.assertRaises(OSError, self.step, 'adopt')
            staged = list(work.iterdir())
            self.assertEqual(len(staged), 1)
            self.assertRaises(OSError, self.step, 'adopt')
            self.assertEqual(list(work.iterdir()), staged)
        self.assertTrue(self.asset.exists())
        self.assertFalse(self.target.exists())
        self.step('adopt')
        self.step('undo')
        self.assertTrue(self.asset.exists())

    def test_same_bytes_generation_change_after_placement_intent(self):
        self.prepare()
        self.step('stage')
        self.assertRaises(InterruptedError, self.step, 'adopt', 'before-park')
        info = self.asset.stat()
        self.asset.chmod(0o400)
        self.asset.chmod(info.st_mode)
        self.assertRaises(ValueError, self.step, 'adopt')
        self.assertTrue(self.asset.exists())

    def test_rename_lost_receipt_reconciles_by_recorded_generation(self):
        self.prepare()
        self.step('stage')
        from ..migration_storage import Moves

        with patch.object(Moves, '_complete', side_effect=InterruptedError):
            self.assertRaises(InterruptedError, self.step, 'adopt')
        self.step('adopt')
        self.step('undo')
        self.assertTrue(self.asset.exists())

    def test_changed_published_generation_blocks_undo_even_after_metadata_reset(self):
        self.prepare()
        self.step('stage')
        self.step('adopt')
        info = self.target.stat()
        self.target.chmod(0o400)
        self.target.chmod(info.st_mode)
        self.assertRaises(ValueError, self.step, 'undo')
        self.assertTrue(self.target.exists())

    def test_owner_group_must_be_representable(self):
        self.prepare()
        for func in ('geteuid', 'getegid'):
            with patch('os.' + func, return_value=-1):
                self.assertRaises(ValueError, self.step, 'prepare')

    def test_stage_flushes_both_private_directory_entries(self):
        from ..migration_storage import _sync

        self.prepare()
        with patch('medianest_bridge.migration_storage._sync', wraps=_sync) as sync:
            self.step('stage')
        sync.assert_any_call(self.base)
        sync.assert_any_call(self.vault)

    def test_sibling_after_partial_parking_stops_replay(self):
        self.prepare()
        self.step('stage')
        self.assertRaises(InterruptedError, self.step, 'adopt', 'after-park')
        late = self.asset.with_suffix('.fr.srt')
        late.write_bytes(b'later')
        self.assertRaises(ValueError, self.step, 'adopt')
        self.assertRaises(ValueError, self.step, 'undo')
        self.assertFalse(self.target.exists())
        self.assertEqual(late.read_bytes(), b'later')

    def test_lease_loss_blocks_moves_and_rolls_back_ownership(self):
        self.prepare()

        def expire(action, phase):
            expired = False

            def fault(point):
                nonlocal expired
                if point == phase:
                    expired = True

            def guard():
                if expired:
                    raise ValueError('lease-expired')

            adapter = Adoption(self.root, self.vault, 'test', probe, fault)
            with self.assertRaisesRegex(ValueError, 'lease-expired'):
                adapter.run(action, self.plan, self.item, guard=guard)

        expire('stage', 'before-backup')
        self.step('stage')
        expire('adopt', 'before-park')
        self.assertTrue(self.asset.exists())
        expire('adopt', 'before-place')
        self.assertFalse(self.target.exists())
        expire('adopt', 'before-owner')
        self.assertFalse(self.owner.objects.exists())
        self.step('adopt')
        expire('undo', 'before-unbind')
        self.assertTrue(self.owner.objects.exists())
        expire('undo', 'before-withdraw')
        self.assertTrue(self.target.exists())
        expire('undo', 'before-restore')
        self.assertFalse(self.asset.exists())
        self.step('undo')
        self.assertTrue(self.asset.exists())
