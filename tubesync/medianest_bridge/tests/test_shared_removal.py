import hashlib
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections

from sync.models import Media
from sync.tasks import (
    cleanup_old_media,
    cleanup_removed_media,
    delete_all_media_for_source,
)

from .. import deletion, shared_removal, video_files
from ..models import HouseholdPolicy, ManagedUpload
from ..ownership import (
    OwnershipHold,
    attach,
    eligible_media,
    reference_count,
    save_upload,
)
from .base import BridgeTransactionTestCase, env_override
from .test_delete_sources import folder_url, source_url, temp_download_root
from .test_ownership import UPLOAD, occurrence
from .test_videolists import video_url

CREATOR = 'UC' + 'a' * 22
VIDEO = f'video/creator-{CREATOR}/Season 2026/s2026e010101 - X [{UPLOAD}].mkv'


def proof(path):
    info = path.stat()
    return {
        'dev': info.st_dev,
        'ino': info.st_ino,
        'mtime_ns': info.st_mtime_ns,
        'size': info.st_size,
        'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
    }


class SharedRemovalTest(BridgeTransactionTestCase):
    def setUp(self):
        super().setUp()
        self.root = self.enterContext(temp_download_root())
        self.enterContext(env_override(MEDIANEST_SINGLE_COPY='enabled'))
        self.enable_bridge(MEDIANEST_BRIDGE_READ_ONLY='false')
        HouseholdPolicy.objects.create(protected=True)
        self.video = self.root / VIDEO
        self.video.parent.mkdir(parents=True)
        self.sidecar = self.video.with_suffix('.en.vtt')
        self.files = [
            self.video,
            self.video.with_suffix('.nfo'),
            self.video.with_suffix('.jpg'),
            self.sidecar,
        ]
        for path in self.files:
            path.write_bytes(path.name.encode())
        self.show_file = self.video.parent.parent / 'tvshow.nfo'
        self.show_file.write_bytes(b'show')
        self.direct = occurrence(direct=True)
        self.owner = attach(self.direct)
        save_upload(
            self.owner,
            state='complete',
            creator_id=CREATOR,
            relative_path=VIDEO,
            size_bytes=self.video.stat().st_size,
            manifest={
                'files': {str(p.relative_to(self.root)): proof(p) for p in self.files}
            },
        )
        self.target = {
            'source_uuid': self.direct.source_id,
            'media_uuid': self.direct.pk,
            'upload_id': UPLOAD,
            'file_id': self.owner.pk,
            'generation': 1,
            'delete_files': True,
            'idempotency_key': 'attempt-1',
        }

    def test_unfinished_caption_commit_blocks_deletion(self):
        self.owner.manifest['placing'] = {'index': 0}
        save_upload(self.owner, manifest=self.owner.manifest)
        self.assertEqual(self.remove()['reason'], 'MEDIA_BUSY')
        self.assertEqual(reference_count(self.owner), 1)
        self.assertTrue(self.video.exists())

    def remove(self, **extra):
        return shared_removal.remove(**{**self.target, **extra})

    def test_shared_refusal_then_detach_then_retain_and_readd(self):
        other = occurrence()
        attach(other)
        refused = self.remove()
        self.assertEqual(refused['reason'], 'SHARED_FILE')
        self.assertEqual(reference_count(self.owner), 2)
        self.assertEqual(
            self.remove(delete_files=False, idempotency_key='detach')['outcome'],
            'detached',
        )
        self.assertEqual(eligible_media(self.owner), [other])
        self.assertFalse(Media.objects.filter(pk=self.direct.pk).exists())
        kept = self.remove(
            source_uuid=other.source_id,
            media_uuid=other.pk,
            delete_files=False,
            idempotency_key='keep',
        )
        self.assertEqual(kept['outcome'], 'retained')
        self.assertEqual(reference_count(self.owner), 0)
        self.assertEqual(attach(occurrence()).generation, 1)
        self.assertEqual(self.remove(), refused)
        self.assertEqual(
            self.remove(idempotency_key='stale')['reason'], 'STALE_GENERATION'
        )
        self.assertTrue(all(path.exists() for path in self.files))

    def test_held_occurrence_has_no_authority_over_file(self):
        held = occurrence(key=UPLOAD.swapcase())
        target = {
            'source_uuid': held.source_id,
            'media_uuid': held.pk,
            'upload_id': held.key,
            'file_id': None,
            'generation': None,
        }
        with self.assertRaisesRegex(OwnershipHold, 'INVALID_REQUEST'):
            self.remove(**target)
        result = self.remove(**target, delete_files=False)
        self.assertEqual(result['outcome'], 'detached')
        held.refresh_from_db()
        self.assertTrue(held.manual_skip)
        self.assertTrue(self.video.exists())

    def test_cleanup_hold_rejects_new_deletions_but_preserves_detach(self):
        for flag in ('true', '', 'unknown', 'FALSE'):
            with self.subTest(flag=flag), env_override(MEDIANEST_CLEANUP_HOLD=flag):
                response = self.remove(idempotency_key=f'held-{flag}')
                self.assertEqual(response['reason'], 'MEDIA_BUSY')
                self.assertEqual(reference_count(self.owner), 1)
        self.assertEqual(
            self.remove(idempotency_key='held-true')['reason'], 'MEDIA_BUSY'
        )
        with env_override(MEDIANEST_CLEANUP_HOLD='true'):
            self.assertEqual(self.remove(delete_files=False)['outcome'], 'retained')
        self.assertTrue(all(p.exists() for p in self.files))

    def test_cleanup_hold_blocks_replay_of_pending_deletion(self):
        with patch.object(Path, 'unlink', side_effect=PermissionError):
            first = self.remove()
        self.assertEqual(first['outcome'], 'pending')
        with env_override(MEDIANEST_CLEANUP_HOLD='true'):
            self.assertEqual(self.remove(), first)
            self.assertTrue(all(p.exists() for p in self.files))
        with env_override(MEDIANEST_CLEANUP_HOLD='false'):
            self.assertEqual(self.remove()['outcome'], 'verified')

    def test_pending_delete_cannot_retire_unrecorded_private_caption(self):
        with patch.object(Path, 'unlink', side_effect=PermissionError):
            first = self.remove()
        self.assertEqual(first['outcome'], 'pending')
        stage = self.root / '.medianest-staging' / str(self.owner.pk) / '1'
        stage.mkdir(parents=True)
        caption = stage / 'caption-0.vtt'
        caption.write_bytes(b'private')
        self.assertEqual(self.remove(), first)
        self.assertTrue(all(p.exists() for p in self.files))
        self.assertEqual(caption.read_bytes(), b'private')

    def test_lost_reply_retry_is_bound_to_original_generation(self):
        receipt = self.remove()
        self.assertEqual(receipt['outcome'], 'verified')
        self.assertFalse(any(path.exists() for path in self.files))
        self.assertEqual(self.show_file.read_bytes(), b'show')
        fresh = attach(occurrence())
        self.assertEqual(fresh.generation, 2)
        self.video.write_bytes(b'replacement')
        self.assertEqual(self.remove(), receipt)
        with self.assertRaisesRegex(OwnershipHold, 'IDEMPOTENCY_CONFLICT'):
            self.remove(generation=2)
        self.assertEqual(self.video.read_bytes(), b'replacement')

    def test_partial_failure_rechecks_the_manifest_then_resumes(self):
        original = Path.unlink

        def fail_video(path, *args, **kwargs):
            if path == self.video:
                raise OSError('simulated fault')
            return original(path, *args, **kwargs)

        with patch.object(Path, 'unlink', fail_video):
            self.assertEqual(self.remove()['outcome'], 'pending')
        self.assertFalse(self.sidecar.exists())
        self.assertTrue(self.video.exists())
        with self.assertRaisesRegex(OwnershipHold, 'REMOVAL_PENDING'):
            attach(occurrence())
        self.sidecar.write_bytes(b'unrecognized replacement sidecar')
        self.assertEqual(self.remove()['outcome'], 'pending')
        self.assertTrue(self.video.exists())
        self.sidecar.unlink()
        self.assertEqual(self.remove()['outcome'], 'verified')

    def test_unknown_sidecar_or_missing_mount_cannot_verify(self):
        rogue = self.video.with_suffix('.live_chat.json')
        rogue.write_bytes(b'unknown')
        self.assertEqual(self.remove()['outcome'], 'pending')
        self.assertTrue(all(p.exists() for p in self.files))
        rogue.unlink()
        with self.settings(DOWNLOAD_ROOT=self.root / 'unavailable'):
            self.assertEqual(self.remove()['outcome'], 'pending')
        self.assertEqual(self.remove()['outcome'], 'verified')

    def test_owner_proof_cannot_target_another_episode(self):
        sibling = self.video.with_name('unrelated.mkv')
        sibling.write_bytes(b'untouched')
        manifest = self.owner.manifest
        manifest['files'][str(sibling.relative_to(self.root))] = proof(sibling)
        save_upload(self.owner, manifest=manifest)
        self.assertEqual(self.remove()['outcome'], 'refused')
        self.assertTrue(all(path.exists() for path in self.files))
        self.assertEqual(sibling.read_bytes(), b'untouched')
        self.assertEqual(reference_count(self.owner), 1)

    def test_first_attempt_must_see_every_proven_file(self):
        self.sidecar.unlink()
        self.assertEqual(self.remove()['outcome'], 'pending')
        self.assertEqual(self.remove()['outcome'], 'pending')
        self.assertTrue(self.video.exists())

    def test_racing_attach_cannot_claim_an_incomplete_removal(self):
        hashing, resume = Event(), Event()
        digest = hashlib.file_digest

        def wait_at_hash(*args):
            hashing.set()
            if not resume.wait(10):
                raise TimeoutError
            return digest(*args)

        def compete():
            try:
                return self.remove()
            finally:
                connections.close_all()

        other = occurrence()
        with (
            patch.object(hashlib, 'file_digest', wait_at_hash),
            ThreadPoolExecutor() as pool,
        ):
            future = pool.submit(compete)
            try:
                self.assertTrue(hashing.wait(10))
                with self.assertRaisesRegex(OwnershipHold, 'REMOVAL_PENDING'):
                    attach(other)
            finally:
                resume.set()
            self.assertEqual(future.result(timeout=10)['outcome'], 'verified')
        self.assertEqual(attach(other).generation, 2)

    def test_active_work_refused_without_withdrawing_other_requests(self):
        save_upload(self.owner, state='staged', claim_token=uuid.uuid4())
        self.assertEqual(self.remove()['reason'], 'MEDIA_BUSY')
        other = occurrence()
        attach(other)
        self.remove(delete_files=False, idempotency_key='withdraw')
        self.assertEqual(eligible_media(self.owner), [other])
        self.assertTrue(self.video.exists())

    def test_source_removal_and_queued_orphan_cleanup_leave_video_untouched(self):
        other = occurrence()
        attach(other)
        with (
            patch('medianest_bridge.shared_reads.inventory_ready', return_value=True),
            patch('common.models.TaskHistory.schedule'),
        ):
            response = self.client.delete(
                source_url(self.direct.source_id), **self.auth_header()
            )
        self.assertEqual(response.status_code, 202, response.content)
        self.assertFalse(response.json()['deleteFiles'])
        self.assertEqual(eligible_media(self.owner), [other])
        self.assertEqual(reference_count(self.owner), 1)
        marker = self.video.parent / '.to_be_removed'
        marker.touch()
        delete_all_media_for_source.call_local(
            str(uuid.uuid4()), 'gone', str(marker.parent)
        )
        self.assertTrue(all(path.exists() for path in self.files))

    def test_retention_keeps_legacy_evidence(self):
        from datetime import timedelta
        from django.utils import timezone

        old = occurrence(
            delete_old_media=True, days_to_keep=1, delete_removed_media=True
        )
        Media.objects.filter(pk=old.pk).update(
            downloaded=True,
            media_file='legacy/retained.mkv',
            download_date=timezone.now() - timedelta(days=3),
        )
        with patch('sync.tasks.schedule_media_servers_update'):
            cleanup_old_media.call_local()
            cleanup_removed_media.call_local(str(old.source_id), [])
        old.refresh_from_db()
        self.assertEqual(old.media_file.name, 'legacy/retained.mkv')
        self.assertTrue(old.downloaded)

    def test_rollback_closes_legacy_paths_not_just_new_endpoint(self):
        with env_override(MEDIANEST_SINGLE_COPY=None):
            for path in (
                folder_url(self.direct.source.key),
                video_url(self.direct.source_id, UPLOAD),
                source_url(self.direct.source_id),
            ):
                response = self.client.delete(
                    path + '?deleteFiles=true', **self.auth_header()
                )
                self.assertEqual(response.status_code, 409, response.content)
            with self.assertRaisesRegex(OwnershipHold, 'SINGLE_COPY_DISABLED'):
                self.remove()
            with self.assertRaises(deletion.FolderRefused):
                deletion.delete_folders([self.video.parent], background=False)
            with self.assertRaises(video_files.FileRemovalUnconfirmed):
                video_files.prepare_file_removal(self.direct)
            with self.assertRaises(CommandError):
                call_command('import-existing-media')
            with self.assertRaises(CommandError):
                call_command(
                    'medianest_backfill_plex_sidecars',
                    '--all-bridge-sources',
                    '--apply',
                )
            self.direct.downloaded = True
            self.direct.media_file.name = VIDEO
            self.direct.rename_files()
            self.assertTrue(all(path.exists() for path in self.files))
            self.assertEqual(ManagedUpload.objects.get().state, 'complete')
