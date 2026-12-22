"""Real SQLite, legacy inventory and publication. Only the provider is fake."""

import errno
import json
import os
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.db import connection
from django.utils import timezone
from huey import MemoryHuey

from sync.models import CreatorEpisode, Media
from .. import acquisition, publication
from ..legacy_inventory import build_inventory
from ..models import HouseholdPolicy, ManagedUpload
from ..ownership import attach, detach, reference_count
from ..policy import update_policy
from ..transfer import Timeline
from .base import BridgeTransactionTestCase
from .test_ownership import UPLOAD, occurrence


def item(key=UPLOAD, **kwargs):
    media = occurrence(key, **kwargs)
    media.metadata = json.dumps(
        dict(
            id=key,
            channel_id='UC' + 'A' * 22,
            channel='Creator',
            title='Concert',
            upload_date='20260102',
        )
    )
    Media.objects.filter(pk=media.pk).update(metadata=media.metadata)
    return media


class AcquisitionCase(BridgeTransactionTestCase):
    def setUp(self):
        super().setUp()
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.downloads = self.root / 'downloads'
        (self.downloads / 'video').mkdir(parents=True)
        self.enterContext(
            self.settings(
                CONFIG_BASE_DIR=self.root,
                DOWNLOAD_ROOT=self.downloads,
                SOURCE_DOWNLOAD_DIRECTORY_PREFIX=True,
                DOWNLOAD_VIDEO_DIR='video',
            )
        )
        self.enterContext(
            patch(
                'medianest_bridge.legacy_inventory.get_queue', return_value=MemoryHuey()
            )
        )
        build_inventory(drained=True)
        self.enable_bridge(MEDIANEST_BRIDGE_READ_ONLY='false')
        self.enterContext(patch.dict(os.environ, MEDIANEST_SINGLE_COPY='enabled'))
        HouseholdPolicy.objects.create(protected=True)
        self.transfers = []
        self.transfer = self.enterContext(
            patch.object(acquisition, 'transfer', side_effect=self.write)
        )

    def write(self, media, owner, target):
        self.transfers.append((media.key, owner.policy_version))
        target.write_bytes(b'fixture')
        return []

    def final(self):
        return list((self.downloads / 'video').rglob('*.mkv'))


class AcquisitionTests(AcquisitionCase):
    def test_three_memberships_and_distinct_case(self):
        for media in [item(), item(direct=True), item()]:
            self.assertEqual(acquisition.acquire(media), 'COMPLETE')
        self.assertEqual(reference_count(ManagedUpload.objects.get()), 3)
        self.assertEqual(len(self.final()), 1)
        self.assertEqual(self.transfers, [(UPLOAD, 1)])
        self.assertEqual(acquisition.acquire(item(UPLOAD.swapcase())), 'COMPLETE')
        self.assertEqual(len(self.final()), 2)
        self.assertEqual(CreatorEpisode.objects.count(), 2)

    def test_native_file_route_does_not_serve_the_shared_bundle(self):
        from django.test import RequestFactory
        from sync.views.media import MediaContent

        media = item()
        self.assertEqual(acquisition.acquire(media), 'COMPLETE')
        self.assertTrue(self.final()[0].exists())
        response = MediaContent.as_view()(RequestFactory().get('/'), pk=media.pk)
        self.assertEqual(response.status_code, 404)
        self.assertNotIn('X-Accel-Redirect', response)

    def test_join_while_transferring_and_withdraw_first(self):
        a, b = item(), item(direct=True)

        def concurrent(media, owner, target):
            # Expiry alone cannot steal a live worker's exclusive file lock.
            ManagedUpload.objects.filter(pk=owner.pk).update(
                lease_until=timezone.now() - timedelta(minutes=1)
            )
            self.assertEqual(acquisition.acquire(b), 'JOINING')
            detach(a.pk)
            update_policy(1, False)
            return self.write(media, owner, target)

        self.transfer.side_effect = concurrent
        self.assertEqual(acquisition.acquire(a), 'COMPLETE')
        self.assertEqual(self.transfers, [(UPLOAD, 1)])
        self.assertEqual(reference_count(ManagedUpload.objects.get()), 1)
        self.assertEqual(len(self.final()), 1)

    def test_interruption_before_receipt_only_retries_private_output(self):
        media = item()

        def interrupted(media, owner, target):
            target.write_bytes(b'unverified')
            raise RuntimeError('interrupted')

        self.transfer.side_effect = interrupted
        with self.assertRaises(RuntimeError):
            acquisition.acquire(media)
        self.assertFalse(self.final())
        owner = ManagedUpload.objects.get()
        staged = self.downloads / owner.staging_path / Path(owner.relative_path).name
        retained = self.downloads / 'retained.mkv'
        os.link(staged, retained)
        self.assertEqual(acquisition.acquire(media), 'UNCONFIRMED_VIDEO')
        self.assertEqual(retained.read_bytes(), b'unverified')
        retained.unlink()

        def retry(media, owner, target):
            self.assertFalse(target.exists())
            return self.write(media, owner, target)

        self.transfer.side_effect = retry
        self.assertEqual(acquisition.acquire(media), 'COMPLETE')
        self.assertEqual(self.final()[0].read_bytes(), b'fixture')
        self.assertEqual(len(self.transfers), 1)

    def test_private_file_without_attempt_is_never_overwritten(self):
        media = item()
        owner = attach(media)
        episode = acquisition._reserve(media, owner)
        stage = (
            self.downloads
            / '.medianest-staging'
            / str(owner.pk)
            / str(owner.generation)
        )
        stage.mkdir(parents=True)
        target = stage / Path(episode.relative_path).name
        target.write_bytes(b'unknown')
        self.assertEqual(acquisition.acquire(media), 'UNCONFIRMED_VIDEO')
        self.transfer.assert_not_called()
        self.assertEqual(target.read_bytes(), b'unknown')
        self.assertFalse(self.final())

    def test_probe_timeout_reuses_attested_transfer(self):
        from ..transfer import transfer

        media = item()

        def download(url, fmt, ext, path, *args, **kwargs):
            Path(path).write_bytes(b'provider result')
            return 0

        self.transfer.side_effect = transfer
        with (
            patch.object(Media, 'get_format_str', return_value='best'),
            patch(
                'medianest_bridge.transfer.download_media', side_effect=download
            ) as provider,
            patch('medianest_bridge.transfer.verify_video', side_effect=TimeoutError),
            self.assertRaises(TimeoutError),
        ):
            acquisition.acquire(media)
        self.assertFalse(self.final())
        provider.assert_called_once()
        with patch.object(acquisition, 'verify_video') as verify:
            self.assertEqual(acquisition.acquire(media), 'COMPLETE')
            verify.assert_called_once()
        self.transfer.assert_called_once()
        self.assertEqual(self.final()[0].read_bytes(), b'provider result')

    def test_rejected_probe_allows_a_fresh_paced_attempt(self):
        from ..transfer import transfer

        media = item()

        def download(url, fmt, ext, path, *args, **kwargs):
            Path(path).write_bytes(b'no video')
            return 0

        self.transfer.side_effect = transfer
        with (
            patch.object(Media, 'get_format_str', return_value='best'),
            patch(
                'medianest_bridge.transfer.download_media', side_effect=download
            ) as provider,
            patch('medianest_bridge.transfer.verify_video', side_effect=TimeoutError),
            self.assertRaises(TimeoutError),
        ):
            acquisition.acquire(media)
        with patch.object(
            acquisition,
            'verify_video',
            side_effect=acquisition.OwnershipHold('INVALID_VIDEO'),
        ):
            self.assertEqual(acquisition.acquire(media), 'INVALID_VIDEO')
        provider.assert_called_once()
        self.transfer.assert_called_once()
        self.assertFalse(self.final())
        self.transfer.side_effect = self.write
        self.assertEqual(acquisition.acquire(media), 'COMPLETE')
        self.assertEqual(self.final()[0].read_bytes(), b'fixture')

    def test_restart_after_transfer(self):
        a = item()
        with (
            patch.object(publication, 'stage_bundle', side_effect=OSError),
            self.assertRaises(OSError),
        ):
            acquisition.acquire(a)
        self.assertFalse(self.final())
        self.assertEqual(acquisition.acquire(a), 'COMPLETE')
        self.assertEqual(len(self.transfers), 1)

    def test_restart_after_placement_before_commit(self):
        a = item()
        publish = publication.publish

        def fail(*args):
            publish(*args)
            raise RuntimeError('simulated commit interruption')

        with (
            patch.object(publication, 'publish', side_effect=fail),
            self.assertRaises(RuntimeError),
        ):
            acquisition.acquire(a)
        inode = self.final()[0].stat().st_ino
        self.assertEqual(ManagedUpload.objects.get().state, 'staged')
        self.assertEqual(acquisition.acquire(a), 'COMPLETE')
        self.assertEqual(len(self.transfers), 1)
        self.assertEqual(self.final()[0].stat().st_ino, inode)

    def test_immediate_retry_fences_interrupted_worker_before_lease_expiry(self):
        media = item()
        with (
            patch.object(acquisition, '_finish', side_effect=SystemExit),
            patch.object(acquisition, '_release'),
            self.assertRaises(SystemExit),
        ):
            acquisition.acquire(media)
        interrupted = ManagedUpload.objects.get()
        self.assertEqual(interrupted.state, 'staged')
        self.assertGreater(interrupted.lease_until, timezone.now())
        self.assertIsNotNone(interrupted.claim_token)
        publish = publication.publish

        def check_takeover(current, episode, stage):
            self.assertNotEqual(current.claim_token, interrupted.claim_token)
            with self.assertRaisesRegex(acquisition.OwnershipHold, 'STALE_WORKER'):
                acquisition._require_claim(current, interrupted.claim_token)
            acquisition._release(media.key, interrupted.claim_token, 'TRANSFER_FAILED')
            publish(current, episode, stage)

        with patch.object(publication, 'publish', side_effect=check_takeover):
            self.assertEqual(acquisition.acquire(media), 'COMPLETE')
        current = ManagedUpload.objects.get()
        self.assertEqual(current.state, 'complete')
        self.assertIsNone(current.claim_token)
        self.assertEqual(len(self.final()), 1)
        self.assertEqual(len(self.transfers), 1)

    def test_task_refreshes_servers_only_for_committed_publication(self):
        from sync import tasks

        first, other = item(), item(direct=True)
        scans = []

        def refresh():
            scans.append(
                (connection.in_atomic_block, ManagedUpload.objects.get().state)
            )

        with (
            patch.object(Media, 'download_checklist', return_value=True),
            patch.object(tasks, 'wait_for_errors'),
            patch.object(tasks, 'huey_lock_task'),
            patch.object(tasks, 'terminate_queue_worker') as watchdog,
            patch.object(tasks, 'schedule_media_servers_update', side_effect=refresh),
        ):
            watchdog.return_value.id = str(uuid4())
            with (
                patch.object(publication, 'publish', side_effect=OSError),
                self.assertRaises(OSError),
            ):
                tasks.download_media_file.call_local(str(first.pk))
            self.assertEqual(scans, [])
            # Optional captions fail after publication. The file still needs a scan.
            with (
                patch.object(acquisition, '_captions', side_effect=RuntimeError),
                patch.object(acquisition, '_queue_captions'),
                self.assertRaises(RuntimeError),
            ):
                tasks.download_media_file.call_local(str(first.pk))
            self.assertEqual(scans, [(False, 'complete')])
            tasks.download_media_file.call_local(str(first.pk))
            tasks.download_media_file.call_local(str(other.pk))
            self.assertEqual(scans, [(False, 'complete')])
            self.assertEqual(len(self.transfers), 1)

    def test_reject_stale_worker(self):
        a = item()

        def stale(media, owner, target):
            ManagedUpload.objects.filter(pk=owner.pk).update(claim_token=uuid4())
            return self.write(media, owner, target)

        self.transfer.side_effect = stale
        self.assertEqual(acquisition.acquire(a), 'STALE_WORKER')
        self.assertFalse(self.final())
        self.assertTrue(ManagedUpload.objects.get().claim_token)

    def test_no_space_and_paused_rollback_never_fall_back(self):
        a = item()
        self.transfer.side_effect = OSError(errno.ENOSPC, 'full')
        with self.assertRaises(OSError):
            acquisition.acquire(a)
        self.assertEqual(ManagedUpload.objects.get().reason, 'STORAGE_FULL')
        with patch.dict(os.environ, MEDIANEST_SINGLE_COPY='off'):
            self.assertTrue(acquisition.intercept(a))
            self.assertEqual(acquisition.acquire(a), 'WRITER_PAUSED')
        self.downloads.rename(self.root / 'unmounted')
        self.assertEqual(acquisition.acquire(a), 'WRITER_PAUSED')
        self.transfer.assert_called_once()

    def test_late_captions_no_recut_or_video_retry(self):
        a = item(write_subtitles=False)
        acquisition.acquire(a)
        b = item(write_subtitles=True, sub_langs='en,fr')
        with patch.object(
            acquisition.captions, 'fetch_track', side_effect=[b'WEBVTT', ValueError]
        ) as fetch:
            acquisition.acquire(b)
            acquisition.acquire(a)
            self.assertEqual(fetch.call_count, 2)
        owner = ManagedUpload.objects.get()
        self.assertEqual(owner.state, 'complete')
        self.assertEqual([s['state'] for s in owner.sidecars], ['ready', 'failed'])
        self.assertEqual(len(owner.manifest['files']), 3)
        self.assertEqual(len(self.transfers), 1)

    def test_cut_receipt_checks_actual_duration(self):
        owner = attach(item())
        owner.sponsor_block = True
        owner.sponsor_block_categories = ['sponsor']
        hook = Timeline(owner)
        hook(
            dict(
                postprocessor='ModifyChapters',
                status='started',
                info_dict={'duration': 20},
            )
        )
        event = dict(
            postprocessor='ModifyChapters',
            status='finished',
            info_dict={
                'duration': 18,
                'sponsorblock_chapters': [
                    dict(category='sponsor', start_time=1, end_time=4)
                ],
            },
        )
        hook(event)
        self.assertIsNone(hook.cuts)
        event['info_dict']['duration'] = 17
        hook(event)
        self.assertEqual(hook.cuts, [[1000, 4000]])

    def test_expired_lease_before_network_and_mid_publication(self):
        a = item()
        owner = attach(a)
        owner.claim_token = uuid4()
        owner.lease_until = timezone.now() - timedelta(minutes=1)
        owner.state = 'acquiring'
        owner.save()
        place = publication.place

        def interrupt(path, relative, stamp):
            place(path, relative, stamp)
            raise RuntimeError('simulated worker exit')

        with (
            patch.object(publication, 'place', side_effect=interrupt),
            self.assertRaises(RuntimeError),
        ):
            acquisition.acquire(a)
        self.assertEqual(len(self.final()), 0)
        self.assertEqual(acquisition.acquire(a), 'COMPLETE')
        self.assertEqual(len(self.transfers), 1)

    def test_losing_last_source_or_replacing_mount_blocks_publication(self):
        a = item()

        def cancel(media, owner, target):
            detach(media.pk)
            return self.write(media, owner, target)

        self.transfer.side_effect = cancel
        self.assertEqual(acquisition.acquire(a), 'NO_ELIGIBLE_SOURCE')
        self.assertFalse(self.final())
        self.assertEqual(acquisition.acquire(item()), 'COMPLETE')
        self.assertEqual(len(self.transfers), 1)

    def test_caption_publication_is_replayed_after_link_and_rollback(self):
        media = item(write_subtitles=True, sub_langs='en', auto_subtitles=False)
        publish = publication.place

        def crash_after_link(path, key, stamp):
            publish(path, key, stamp)
            if key.endswith('.vtt'):
                raise RuntimeError('database unavailable after caption link')

        with (
            patch.object(
                acquisition.captions, 'fetch_track', return_value=b'WEBVTT'
            ) as fetch,
            patch.object(acquisition, '_queue_captions') as queue,
        ):
            with (
                patch.object(publication, 'place', side_effect=crash_after_link),
                patch.object(acquisition, '_release'),
                self.assertRaisesRegex(RuntimeError, 'database unavailable'),
            ):
                acquisition.acquire(media)
            owner = ManagedUpload.objects.get()
            self.assertIn('placing', owner.manifest)
            track = self.final()[0].with_suffix('.en.vtt')
            inode = track.stat().st_ino
            queue.assert_called_once()
            acquisition.continue_captions(str(owner.pk), owner.generation)
            fetch.assert_called_once()
        owner.refresh_from_db()
        self.assertNotIn('placing', owner.manifest)
        stamp = owner.manifest['files'][str(track.relative_to(self.downloads))]
        self.assertEqual(stamp['ino'], inode)
        self.assertEqual(owner.sidecars[0]['state'], 'ready')
        self.assertEqual(len(self.transfers), 1)

    def test_late_join_and_bounded_caption_continuation(self):
        first = item(write_subtitles=True, sub_langs='en', auto_subtitles=False)
        late = item(
            write_subtitles=True, sub_langs='es,fr,de,it,nl', auto_subtitles=False
        )
        languages = []

        def fetch_track(url, track, tmp, cuts):
            if not languages:
                self.assertEqual(acquisition.acquire(late), 'JOINING')
            languages.append(track['language'])
            return b'WEBVTT'

        with (
            patch.object(acquisition.captions, 'fetch_track', side_effect=fetch_track),
            patch('common.models.TaskHistory.schedule') as queue,
            patch('django_huey.get_queue', return_value=MemoryHuey()) as cooldown,
        ):
            self.assertEqual(acquisition.acquire(first), 'COMPLETE')
            queue.assert_called_once()
            task, key, generation = queue.call_args.args
            self.assertEqual(task.s(key, generation).name, 'download_shared_captions')
            # A delayed continuation cannot target another generation.
            task.call_local(key, generation + 1)
            self.assertEqual(languages, ['en'])
            task.call_local(key, generation)
            cooldown.assert_called()
            self.assertEqual(len(languages), 5)
            self.assertEqual(queue.call_count, 2)
            task.call_local(key, generation)
            self.assertCountEqual(languages, ['en', 'es', 'fr', 'de', 'it', 'nl'])
            self.assertEqual(queue.call_count, 2)
        self.assertEqual(len(self.transfers), 1)

    def test_cross_mount_hold_before_transfer(self):
        with patch.object(
            publication.os, 'link', side_effect=OSError(errno.EXDEV, 'mount')
        ):
            self.assertEqual(acquisition.acquire(item()), 'PUBLICATION_MOUNT_MISMATCH')
        self.assertEqual(ManagedUpload.objects.get().state, 'held')
        self.transfer.assert_not_called()
