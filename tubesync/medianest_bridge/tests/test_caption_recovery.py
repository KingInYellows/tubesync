"""MED-1092: settle an interrupted caption placement without a live requester."""

import ctypes
import errno
import fcntl
import os
from pathlib import Path
from unittest.mock import Mock, patch

from django.db import transaction

from sync.choices import IndexSchedule, Val
from sync.models import Source

from .. import acquisition, publication, shared_removal
from ..models import ManagedUpload
from ..ownership import eligible_media, reference_count
from .test_acquisition import AcquisitionCase, item

BODY = b'WEBVTT\n\n00:00.000 --> 00:01.000\nHi\n'


class CaptionRecoveryTests(AcquisitionCase):
    def setUp(self):
        super().setUp()
        self.fetch = self.enterContext(
            patch.object(acquisition.captions, 'fetch_track', return_value=BODY)
        )
        self.queue = self.enterContext(patch.object(acquisition, '_queue_captions'))

    def interrupt(self, *, linked, killed=False, paused=True):
        """Stop on one side of the link. A kill also leaves the claim behind."""
        self.media = item(write_subtitles=True, sub_langs='en', auto_subtitles=False)
        place = publication.place

        def crash(path, key, stamp):
            if not key.endswith('.vtt'):
                return place(path, key, stamp)
            if linked:
                os.link(path, publication.local(key))
            raise RuntimeError('interrupted')

        release = (lambda *args: None) if killed else acquisition._release
        with (
            patch.object(publication, 'place', side_effect=crash),
            patch.object(acquisition, '_release', side_effect=release),
            self.assertRaisesRegex(RuntimeError, 'interrupted'),
        ):
            acquisition.acquire(self.media)
        if paused:
            self.pause()
        owner = self.owner()
        self.assertIn('placing', owner.manifest)
        self.assertEqual(bool(owner.claim_token), killed)
        self.video = self.final()[0]
        self.video_before = (self.video.stat().st_ino, self.video.read_bytes())
        self.track = self.video.with_suffix('.en.vtt')
        self.staged = self.downloads / owner.staging_path / 'caption-0.vtt'
        self.assertTrue(self.staged.exists())
        self.assertEqual(self.track.exists(), linked)

    def pause(self, paused=True):
        Source.objects.filter(pk=self.media.source_id).update(
            index_schedule=(
                Val(IndexSchedule.NEVER)
                if paused
                else Val(IndexSchedule.EVERY_24_HOURS)
            ),
            download_media=not paused,
        )

    def owner(self):
        return ManagedUpload.objects.get()

    def resume_job(self, generation=1):
        acquisition.continue_captions(str(self.owner().pk), generation)

    def remove(self, key):
        return shared_removal.remove(
            source_uuid=self.media.source_id,
            media_uuid=self.media.pk,
            upload_id=self.media.key,
            file_id=self.owner().pk,
            generation=1,
            delete_files=True,
            idempotency_key=key,
        )

    def assert_settled(self, *, ready):
        owner = self.owner()
        self.assertNotIn('placing', owner.manifest)
        self.assertIsNone(owner.claim_token)
        self.assertIsNone(owner.lease_until)
        self.assertEqual(owner.state, 'complete')
        self.assertEqual(owner.sidecars[0]['state'], 'ready' if ready else 'pending')
        self.assertFalse(self.staged.exists())
        self.assertEqual(self.track.exists(), ready)
        key = str(self.track.relative_to(self.downloads))
        self.assertEqual(key in owner.manifest['files'], ready)
        if ready:
            self.assertEqual(
                owner.manifest['files'][key], publication.proof(self.track)
            )
        self.assert_untouched()

    def assert_untouched(self):
        self.assertEqual(
            (self.video.stat().st_ino, self.video.read_bytes()), self.video_before
        )
        self.assertEqual(reference_count(self.owner()), 1)
        self.fetch.assert_called_once()
        self.assertEqual(len(self.transfers), 1)

    def assert_held(self):
        """Neither the job nor the removal may guess past an ambiguous file."""
        before = self.owner().manifest
        with self.assertRaises(acquisition.OwnershipHold):
            self.resume_job()
        for key in ('held', 'held', 'held-again'):
            self.assertEqual(self.remove(key)['reason'], 'MEDIA_BUSY')
        self.assertEqual(self.owner().manifest, before)
        self.assert_untouched()

    def assert_deletable(self, key='after-recovery'):
        self.assertEqual(self.remove(key)['outcome'], 'verified')
        self.assertFalse(self.video.exists())
        self.assertFalse(self.track.exists())

    def test_paused_job_withdraws_an_unlinked_track(self):
        self.interrupt(linked=False)
        self.resume_job()
        self.assert_settled(ready=False)
        self.assertEqual(eligible_media(self.owner()), [])
        self.assert_deletable()

    def test_paused_job_records_a_linked_track(self):
        self.interrupt(linked=True)
        inode = self.track.stat().st_ino
        self.resume_job()
        self.assert_settled(ready=True)
        self.assertEqual(self.track.stat().st_ino, inode)
        self.assertEqual(eligible_media(self.owner()), [])
        self.assert_deletable()

    def check_removal(self, *, linked, paused=True):
        self.interrupt(linked=linked, killed=True, paused=paused)
        self.queue.reset_mock()
        first = self.remove('first')
        self.assertEqual(first['reason'], 'MEDIA_BUSY')
        # An eligible source still wants the verified track.
        self.assert_settled(ready=linked or not paused)
        self.assertEqual(self.remove('first'), first)
        self.assertTrue(self.video.exists())
        self.assert_deletable()
        self.assertEqual(self.remove('first'), first)
        self.fetch.assert_called_once()
        self.queue.assert_not_called()

    def test_refused_removal_settles_an_unlinked_track(self):
        self.check_removal(linked=False)

    def test_refused_removal_settles_a_linked_track(self):
        self.check_removal(linked=True)

    def test_eligible_source_unlinked(self):
        self.check_removal(linked=False, paused=False)

    def test_eligible_source_linked(self):
        self.check_removal(linked=True, paused=False)

    def test_restart_after_the_staged_name_was_dropped(self):
        self.interrupt(linked=True)
        self.staged.unlink()
        self.resume_job()
        self.assert_settled(ready=True)

    def test_resumed_source_can_request_a_withdrawn_track_again(self):
        self.interrupt(linked=False)
        self.resume_job()
        self.assert_settled(ready=False)
        self.pause(False)
        self.resume_job()
        self.assertEqual(self.fetch.call_count, 2)
        self.assertEqual(self.owner().sidecars[0]['state'], 'ready')
        self.assertTrue(self.track.exists())
        self.assertEqual(len(self.transfers), 1)

    def test_unrecorded_staged_track_keeps_its_owner(self):
        self.interrupt(linked=False, killed=True)
        # Simulate interruption after writing the file but before committing
        # its placement. The remaining token may expire or be released.
        manifest = self.owner().manifest
        del manifest['placing']
        ManagedUpload.objects.update(manifest=manifest)
        for key in ('first', 'first', 'second'):
            self.assertEqual(self.remove(key)['reason'], 'MEDIA_BUSY')
        self.assertEqual(self.staged.read_bytes(), BODY)
        self.assertEqual(self.owner().state, 'complete')
        self.assert_untouched()

    def test_refusal_replay_cannot_settle_work_after_detach(self):
        self.interrupt(linked=False, killed=True)
        with (self.staged.parent / 'worker.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            refused = self.remove('busy')
        self.assertEqual(refused['reason'], 'MEDIA_BUSY')
        detached = shared_removal.remove(
            source_uuid=self.media.source_id,
            media_uuid=self.media.pk,
            upload_id=self.media.key,
            file_id=self.owner().pk,
            generation=1,
            delete_files=False,
            idempotency_key='detach',
        )
        self.assertEqual(detached['outcome'], 'retained')
        before = self.owner()
        self.assertEqual(self.remove('busy'), refused)
        self.assertEqual(self.owner().revision, before.revision)
        self.assertEqual(self.owner().manifest, before.manifest)
        self.assertEqual(self.staged.read_bytes(), BODY)

    def test_claim_abandoned_during_the_provider_request(self):
        self.media = item(write_subtitles=True, sub_langs='en', auto_subtitles=False)
        self.fetch.side_effect = SystemExit
        with (
            patch.object(acquisition, '_release'),
            self.assertRaises(SystemExit),
        ):
            acquisition.acquire(self.media)
        self.pause()
        self.assertTrue(self.owner().claim_token)
        self.assertEqual(self.remove('first')['reason'], 'MEDIA_BUSY')
        self.assertIsNone(self.owner().claim_token)
        self.assertEqual(self.remove('second')['outcome'], 'verified')
        self.fetch.assert_called_once()

    def test_failed_commit_keeps_the_only_copy(self):
        self.interrupt(linked=False)
        before = self.owner().manifest
        with (
            patch.object(acquisition, 'save_upload', side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            self.resume_job()
        self.assertTrue(self.staged.exists())
        self.assertEqual(self.owner().manifest, before)
        self.resume_job()
        self.assert_settled(ready=False)

    def fail_unlink(self):
        unlink = Path.unlink

        def fail(path, *args, **kwargs):
            if path == self.staged:
                raise PermissionError('read-only staging')
            return unlink(path, *args, **kwargs)

        return patch.object(Path, 'unlink', fail)

    def test_failed_discard_keeps_deletion_refused_and_retries(self):
        self.interrupt(linked=False)
        with self.fail_unlink():
            with self.assertRaises(PermissionError):
                self.resume_job()
            for key in ('first', 'second'):
                self.assertEqual(self.remove(key)['reason'], 'MEDIA_BUSY')
        self.assertTrue(self.staged.exists())
        self.assertTrue(self.owner().manifest['placing']['discard'])
        self.assertEqual(self.remove('third')['reason'], 'MEDIA_BUSY')
        self.assert_settled(ready=False)
        self.assert_deletable()

    def test_crash_after_the_discard_before_the_marker_is_cleared(self):
        self.interrupt(linked=False)
        with (
            patch.object(publication, 'sync_directory', side_effect=OSError),
            self.assertRaises(OSError),
        ):
            self.resume_job()
        self.assertFalse(self.staged.exists())
        self.assertIn('placing', self.owner().manifest)
        self.assertEqual(self.remove('first')['reason'], 'MEDIA_BUSY')
        self.assert_settled(ready=False)
        self.assert_deletable()

    def test_resume_can_still_publish_a_track_that_failed_to_discard(self):
        self.interrupt(linked=False)
        with self.fail_unlink(), self.assertRaises(PermissionError):
            self.resume_job()
        self.pause(False)
        self.resume_job()
        self.assert_settled(ready=True)

    def test_discard_rechecks_staged_identity_after_commit(self):
        self.interrupt(linked=False)
        replacement = self.downloads / 'replacement.vtt'
        replacement.write_bytes(b'unrelated')
        with self.assertRaises(acquisition.OwnershipHold), transaction.atomic():
            self.resume_job()
            # Defer the callback past the first verification.
            replacement.replace(self.staged)
        self.assertEqual(self.staged.read_bytes(), b'unrelated')
        self.assertTrue(self.owner().manifest['placing']['discard'])
        self.assert_held()

    def test_delayed_discard_cannot_clear_another_placement(self):
        self.interrupt(linked=False)
        with transaction.atomic():
            self.resume_job()
            owner = self.owner()
            owner.manifest['placing']['index'] = 1
            ManagedUpload.objects.update(manifest=owner.manifest)
        self.assertEqual(self.staged.read_bytes(), BODY)
        self.assertEqual(self.owner().manifest['placing']['index'], 1)

    def test_cleanup_hold_keeps_and_reuses_the_only_track(self):
        self.interrupt(linked=False, killed=True)
        proof = publication.proof(self.staged)
        with patch.dict(os.environ, MEDIANEST_CLEANUP_HOLD='true'):
            first = self.remove('first')
            self.assertEqual(first['reason'], 'MEDIA_BUSY')
            self.assertEqual(self.remove('first'), first)
            self.resume_job()
            owner = self.owner()
            self.assertNotIn('placing', owner.manifest)
            self.assertEqual(owner.manifest['retainedCaptions'], {'0': proof})
            self.assertIsNone(owner.claim_token)
            self.assertIsNone(owner.lease_until)
            self.assertEqual(self.remove('second')['reason'], 'MEDIA_BUSY')
            self.assertEqual(publication.proof(self.staged), proof)
            self.assertFalse(self.track.exists())
            self.assert_untouched()
            self.pause(False)
            self.resume_job()
            self.assert_settled(ready=True)
            self.assertNotIn('retainedCaptions', self.owner().manifest)
            self.assertEqual(publication.proof(self.track), proof)
            self.assertEqual(self.remove('third')['reason'], 'MEDIA_BUSY')
            self.assert_untouched()

    def test_retained_track_must_still_match_before_reuse(self):
        self.interrupt(linked=False)
        with patch.dict(os.environ, MEDIANEST_CLEANUP_HOLD='true'):
            self.resume_job()
        # A restart with the hold absent cannot abandon retained evidence.
        self.assertEqual(self.remove('after-restart')['reason'], 'MEDIA_BUSY')
        self.edit_in_place(self.staged)
        self.pause(False)
        with self.assertRaises(acquisition.OwnershipHold):
            self.resume_job()
        self.assertFalse(self.track.exists())
        self.assertTrue(self.staged.exists())
        self.assert_untouched()

    def test_interrupted_reuse_cannot_lose_a_retained_caption(self):
        self.interrupt(linked=False)
        with patch.dict(os.environ, MEDIANEST_CLEANUP_HOLD='true'):
            self.resume_job()
        self.pause(False)
        publish = acquisition._publish_caption

        def crash(owner, stage):
            if 'placing' in self.owner().manifest:
                raise RuntimeError('interrupted')
            return publish(owner, stage)

        with (
            patch.object(acquisition, '_publish_caption', side_effect=crash),
            self.assertRaisesRegex(RuntimeError, 'interrupted'),
        ):
            self.resume_job()
        self.pause()
        self.resume_job()
        self.assertEqual(self.staged.read_bytes(), BODY)
        self.assertFalse(self.track.exists())
        self.assert_untouched()

    def test_unrequested_retained_track_allows_another_language(self):
        self.interrupt(linked=False)
        with patch.dict(os.environ, MEDIANEST_CLEANUP_HOLD='true'):
            self.resume_job()
            Source.objects.filter(pk=self.media.source_id).update(sub_langs='es')
            self.pause(False)
            self.resume_job()
        self.assertEqual(self.staged.read_bytes(), BODY)
        self.assertFalse(self.track.exists())
        self.assertEqual(self.video.with_suffix('.es.vtt').read_bytes(), BODY)
        self.assertEqual(self.fetch.call_count, 2)
        self.assertEqual(len(self.transfers), 1)

    def test_unproven_private_caption_is_never_overwritten_or_refetched(self):
        self.interrupt(linked=False)
        owner = self.owner()
        del owner.manifest['placing']
        ManagedUpload.objects.update(manifest=owner.manifest)
        self.pause(False)
        with self.assertRaises(acquisition.OwnershipHold):
            self.resume_job()
        self.assertEqual(self.staged.read_bytes(), BODY)
        self.assertFalse(self.track.exists())
        self.assert_untouched()

    def check_failed_caption_write(self, held):
        self.media = item(write_subtitles=True, sub_langs='en', auto_subtitles=False)
        opened = Path.open

        def full(path, mode='r', *args, **kwargs):
            handle = opened(path, mode, *args, **kwargs)
            if mode == 'xb' and 'caption-write-' in path.name:
                write = handle.write

                def partial(content):
                    write(content[:4])
                    raise OSError(errno.ENOSPC, 'disk full')

                handle.write = partial
            return handle

        self.enterContext(patch.dict(os.environ, MEDIANEST_CLEANUP_HOLD=held))
        with (
            patch.object(Path, 'open', full),
            self.assertRaisesRegex(OSError, 'disk full'),
        ):
            acquisition.acquire(self.media)
        stage = self.downloads / self.owner().staging_path
        self.assertFalse((stage / 'caption-0.vtt').exists())
        attempts = list(stage.glob('*caption-write-*'))
        self.assertEqual(len(attempts), 1 if held == 'true' else 0)
        self.resume_job()
        self.assertEqual(self.owner().sidecars[0]['state'], 'ready')
        track = self.final()[0].with_suffix('.en.vtt')
        self.assertEqual(track.read_bytes(), BODY)
        self.assertEqual(track.stat().st_nlink, 1)
        self.assertEqual(len(self.transfers), 1)
        if attempts:
            self.assertEqual(attempts[0].read_bytes(), BODY[:4])
            with patch.dict(os.environ, MEDIANEST_CLEANUP_HOLD='false'):
                self.assertEqual(self.remove('after-restart')['reason'], 'MEDIA_BUSY')
        else:
            self.assertEqual(self.remove('after-retry')['outcome'], 'verified')

    def test_failed_caption_write_leaves_nothing_and_can_run_again(self):
        self.check_failed_caption_write('false')

    def test_failed_caption_write_is_retained_without_blocking_retry(self):
        self.check_failed_caption_write('true')

    def test_temporary_name_collision_never_unlinks_an_existing_file(self):
        path = self.root / 'caption-0.vtt'
        for held, prefix in (('false', '.'), ('true', '')):
            temp = self.root / f'{prefix}caption-write-collision'
            temp.write_bytes(b'other')
            with (
                patch.dict(os.environ, MEDIANEST_CLEANUP_HOLD=held),
                patch.object(publication, 'uuid4', return_value='collision'),
                self.assertRaises(FileExistsError),
            ):
                publication.stage_caption(path, BODY)
            self.assertEqual(temp.read_bytes(), b'other')
            self.assertFalse(path.exists())

    def test_filesystem_without_rename_flags_links_without_replacement(self):
        def refuse(*args):
            ctypes.set_errno(errno.EINVAL)
            return -1

        path = self.root / 'caption-0.vtt'
        library = Mock(renameat2=refuse)
        for held in ('false', 'true'):
            with (
                patch.dict(os.environ, MEDIANEST_CLEANUP_HOLD=held),
                patch.object(publication.ctypes, 'CDLL', return_value=library),
            ):
                stamp = publication.stage_caption(path, BODY)
                self.assertTrue(publication.matches(path, stamp))
                self.assertEqual(path.stat().st_nlink, 1)
                self.assertEqual(list(self.root.glob('*caption-write-*')), [])
                path.write_bytes(b'prior')
                with self.assertRaises(FileExistsError):
                    publication.stage_caption(path, BODY)
            self.assertEqual(path.read_bytes(), b'prior')
            attempts = list(self.root.glob('*caption-write-*'))
            self.assertEqual(len(attempts), 1 if held == 'true' else 0)
            path.unlink()

    def check_failed_unlink_after_link(self, held):
        def refuse(*args):
            ctypes.set_errno(errno.EINVAL)
            return -1

        self.media = item(write_subtitles=True, sub_langs='en', auto_subtitles=False)
        self.enterContext(patch.dict(os.environ, MEDIANEST_CLEANUP_HOLD=held))
        library = Mock(renameat2=refuse)
        self.enterContext(
            patch.object(publication.ctypes, 'CDLL', return_value=library)
        )
        unlink = Path.unlink

        def fail(path, *args, **kwargs):
            if 'caption-write-' in path.name:
                raise OSError(errno.EIO, 'unlink failed')
            unlink(path, *args, **kwargs)

        with (
            patch.object(Path, 'unlink', fail),
            self.assertRaisesRegex(OSError, 'unlink failed'),
        ):
            acquisition.acquire(self.media)
        stage = self.downloads / self.owner().staging_path
        self.assertFalse((stage / 'caption-0.vtt').exists())
        (attempt,) = stage.glob('*caption-write-*')
        self.assertEqual(attempt.read_bytes(), BODY)
        self.assertEqual(attempt.stat().st_nlink, 1)
        self.resume_job()
        self.assertEqual(self.owner().sidecars[0]['state'], 'ready')
        self.assertEqual(self.final()[0].with_suffix('.en.vtt').read_bytes(), BODY)
        self.assertEqual(attempt.read_bytes(), BODY)

    def test_failed_unlink_after_link_can_run_again(self):
        self.check_failed_unlink_after_link('false')
        self.assertEqual(self.remove('after-retry')['outcome'], 'verified')

    def test_failed_unlink_after_link_can_run_again_under_hold(self):
        self.check_failed_unlink_after_link('true')

    def test_late_staged_file_collision_preserves_both_files_under_hold(self):
        path = self.root / 'caption-0.vtt'
        path.write_bytes(b'prior')
        with (
            patch.dict(os.environ, MEDIANEST_CLEANUP_HOLD='true'),
            self.assertRaises(FileExistsError),
        ):
            publication.stage_caption(path, BODY)
        self.assertEqual(path.read_bytes(), b'prior')
        (attempt,) = self.root.glob('caption-write-*')
        self.assertEqual(attempt.read_bytes(), BODY)
        self.assertEqual(attempt.stat().st_nlink, 1)

    def test_failed_flush_leaves_a_replaced_temporary_untouched(self):
        path = self.root / 'caption-0.vtt'
        replacement = self.root / 'replacement'
        replacement.write_bytes(b'other')

        def fail(temp):
            replacement.replace(temp)
            raise OSError(errno.EIO, 'sync failed')

        with patch.object(publication, 'proof', fail), self.assertRaises(OSError):
            publication.stage_caption(path, BODY)
        (attempt,) = self.root.glob('.caption-write-*')
        self.assertEqual(attempt.read_bytes(), b'other')
        self.assertFalse(path.exists())

    def test_interrupted_stage_install_leaves_one_unproven_name(self):
        self.media = item(write_subtitles=True, sub_langs='en', auto_subtitles=False)
        sync = publication.sync_directory

        def interrupt(directory):
            if (directory / 'caption-0.vtt').exists():
                raise OSError(errno.EIO, 'sync failed')
            sync(directory)

        with (
            patch.object(publication, 'sync_directory', interrupt),
            self.assertRaisesRegex(OSError, 'sync failed'),
        ):
            acquisition.acquire(self.media)
        owner = self.owner()
        self.assertNotIn('placing', owner.manifest)
        staged = self.downloads / owner.staging_path / 'caption-0.vtt'
        self.assertEqual(staged.stat().st_nlink, 1)
        self.assertEqual(staged.read_bytes(), BODY)
        with self.assertRaises(acquisition.OwnershipHold):
            self.resume_job()
        self.assertEqual(self.remove('first')['reason'], 'MEDIA_BUSY')
        self.fetch.assert_called_once()

    def test_hold_covers_a_previously_committed_discard(self):
        self.interrupt(linked=False)
        with self.fail_unlink(), self.assertRaises(PermissionError):
            self.resume_job()
        with patch.dict(os.environ, MEDIANEST_CLEANUP_HOLD='true'):
            self.resume_job()
            self.assertEqual(self.staged.read_bytes(), BODY)
            self.assertNotIn('placing', self.owner().manifest)
            self.assertEqual(self.remove('new')['reason'], 'MEDIA_BUSY')
            self.assert_untouched()

    def test_removed_row_keeps_the_recorded_refusal(self):
        self.interrupt(linked=False)
        with patch.object(
            acquisition, 'locked_upload', side_effect=ManagedUpload.DoesNotExist
        ):
            self.assertEqual(self.remove('first')['reason'], 'MEDIA_BUSY')

    def edit_in_place(self, path):
        """Same inode, size and mtime. Only the content hash can tell."""
        info = path.stat()
        path.write_bytes(BODY.replace(b'Hi', b'No'))
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))

    def test_hold_edited_unlinked_track(self):
        self.interrupt(linked=False)
        self.edit_in_place(self.staged)
        self.assert_held()
        self.assertTrue(self.staged.exists())
        self.assertFalse(self.track.exists())

    def test_hold_edited_linked_track(self):
        self.interrupt(linked=True)
        self.edit_in_place(self.track)
        self.assert_held()
        self.assertTrue(self.track.exists())

    def test_hold_edited_track_for_an_eligible_source(self):
        self.interrupt(linked=False, paused=False)
        self.edit_in_place(self.staged)
        self.assert_held()
        self.assertFalse(self.track.exists())

    def test_a_symlink_loop_does_not_change_the_recorded_refusal(self):
        self.interrupt(linked=False)
        self.track.symlink_to(self.track.name)
        first = self.remove('loop')
        self.assertEqual(first['reason'], 'MEDIA_BUSY')
        self.assertEqual(self.remove('loop'), first)
        self.assertEqual(self.staged.read_bytes(), BODY)
        self.assertIn('placing', self.owner().manifest)
        self.assert_untouched()

    def test_hold_foreign_file_at_the_library_name(self):
        self.interrupt(linked=False)
        self.track.write_bytes(BODY)
        self.assert_held()
        self.assertEqual(self.track.read_bytes(), BODY)
        self.assertTrue(self.staged.exists())

    def test_hold_replaced_staged_name(self):
        self.interrupt(linked=True)
        self.staged.unlink()
        self.staged.write_bytes(BODY)
        self.assert_held()
        self.assertTrue(self.staged.exists())

    def test_hold_unknown_extra_link(self):
        self.interrupt(linked=False)
        os.link(self.staged, self.downloads / 'extra.vtt')
        self.assert_held()

    def test_hold_when_neither_name_exists(self):
        self.interrupt(linked=False)
        self.staged.unlink()
        self.assert_held()

    def test_hold_malformed_marker(self):
        self.interrupt(linked=False)
        owner = self.owner()
        for marker in (
            {},
            None,
            {'index': 0},
            {'index': 9, 'proof': {}},
            ['bad'],
            'bad',
        ):
            with self.subTest(marker=marker):
                owner.manifest['placing'] = marker
                ManagedUpload.objects.update(manifest=owner.manifest)
                self.assertEqual(self.remove(repr(marker))['reason'], 'MEDIA_BUSY')
                self.assertEqual(self.owner().manifest['placing'], marker)
                self.assertTrue(self.staged.exists())

    def test_live_worker_and_stale_generation_are_left_alone(self):
        self.interrupt(linked=False, killed=True)
        before = self.owner().revision
        self.resume_job(generation=2)
        with (self.staged.parent / 'worker.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.remove('live')['reason'], 'MEDIA_BUSY')
        self.assertEqual(self.owner().revision, before)
        self.assertTrue(self.staged.exists())
        self.assertEqual(self.remove('live')['reason'], 'MEDIA_BUSY')
        self.assert_settled(ready=False)

    def test_paused_writer_recovers_nothing(self):
        self.interrupt(linked=False)
        with patch.dict(os.environ, MEDIANEST_SINGLE_COPY='off'):
            self.resume_job()
        with patch.object(acquisition, 'inventory_ready', return_value=False):
            self.resume_job()
            self.assertEqual(self.remove('paused')['reason'], 'MEDIA_BUSY')
        self.assertIn('placing', self.owner().manifest)
        self.assertTrue(self.staged.exists())
