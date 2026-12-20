import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from huey import MemoryHuey

from .. import acquisition, policy
from ..models import ManagedUpload, SharedRemoval
from .base import BridgeTransactionTestCase
from .test_acquisition import item
from .test_contract_conformance import CONTRACT_DIR
from .test_endpoints import assert_matches_schema

BASE = '/api/medianest/v1'
POLICY = BASE + '/single-copy/policy'


class ProtectedBridge(BridgeTransactionTestCase):
    def setUp(self):
        super().setUp()
        self.enable_bridge(MEDIANEST_BRIDGE_READ_ONLY='false')
        base = Path(self.enterContext(TemporaryDirectory()))
        (base / 'downloads' / 'video').mkdir(parents=True)
        self.enterContext(
            self.settings(
                DOWNLOAD_ROOT=base / 'downloads',
                CONFIG_BASE_DIR=base,
                SOURCE_DOWNLOAD_DIRECTORY_PREFIX=True,
                DOWNLOAD_VIDEO_DIR='video',
            )
        )
        self.enterContext(
            patch(
                'medianest_bridge.legacy_inventory.get_queue', return_value=MemoryHuey()
            )
        )
        self.enterContext(patch.dict(os.environ, MEDIANEST_SINGLE_COPY='enabled'))

    def activate(self):
        call_command(
            'medianest_protect_dataset', writers_drained=True, compatible_readers=True
        )

    def test_policy_requires_compatibility_and_version(self):
        self.assertEqual(self.client.get(POLICY).status_code, 401)
        self.assertEqual(self.client.get(POLICY, **self.auth_header()).status_code, 403)
        with self.assertRaises(CommandError):
            call_command('medianest_protect_dataset', writers_drained=True)
        self.activate()

        def change(version, enabled):
            return self.client.patch(
                POLICY,
                data=json.dumps({'version': version, 'sponsorBlock': enabled}),
                content_type='application/json',
                **self.auth_header(),
            )

        self.assertEqual(change(True, 1).status_code, 400)
        result = change(1, False)
        self.assertEqual(result.status_code, 200)
        assert_matches_schema(self, result.json(), 'SingleCopyPolicy')
        self.assertEqual(change(1, False).json(), result.json())
        self.assertEqual(change(1, True).status_code, 409)
        with patch.dict(os.environ, MEDIANEST_SINGLE_COPY='off'):
            self.assertEqual(change(2, True).status_code, 403)
            self.assertTrue(policy.protected())
            self.assertEqual(
                self.client.get(POLICY, **self.auth_header()).json(), result.json()
            )

    def removal_request(
        self,
        source='00000000-0000-0000-0000-000000000000',
        media='FFFFFFFF-FFFF-FFFF-FFFF-FFFFFFFFFFFF',
        file_id='Abcdef12-3456-8789-aBCD-123456789abc',
        generation=2**53 - 1,
        key='bounds',
        upload_id='YnX_FX-aB3s',
    ):
        return self.client.post(
            f'{BASE}/sources/{source}/media/{media}/removal',
            data=json.dumps(
                {
                    'uploadId': upload_id,
                    'fileId': file_id,
                    'generation': generation,
                    'deleteFiles': False,
                }
            ),
            content_type='application/json',
            HTTP_IDEMPOTENCY_KEY=key,
            **self.auth_header(),
        )

    def test_invalid_removal_identities_do_not_create_receipts(self):
        self.activate()
        invalid = json.loads(
            (CONTRACT_DIR / 'single-copy.v1.10.json').read_text(encoding='utf-8')
        )['invalidUuids']
        invalid.extend(
            ['11111111-1111-9111-8111-111111111111', '11111111111141118111111111111111']
        )
        for field in ('file_id', 'source', 'media'):
            for index, value in enumerate(invalid):
                with self.subTest(field=field, value=value):
                    response = self.removal_request(
                        key=f'{field}-{index}', **{field: value}
                    )
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.json()['code'], 'SOURCE_INVALID')
        self.assertFalse(SharedRemoval.objects.exists())

    def test_removal_generation_bounds_and_canonical_replay(self):
        self.activate()
        for invalid in (0, True, None, 2**53):
            with self.subTest(generation=invalid):
                response = self.removal_request(generation=invalid)
                self.assertEqual(response.status_code, 400)
                self.assertFalse(SharedRemoval.objects.exists())

        # Nil, max and mixed-case UUIDs all have canonical receipt spellings.
        response = self.removal_request()
        self.assertEqual(response.status_code, 200)
        receipt = response.json()
        assert_matches_schema(self, receipt, 'SingleCopyRemoval')
        self.assertEqual(receipt['outcome'], 'refused')
        self.assertEqual(receipt['generation'], 2**53 - 1)
        self.assertEqual(receipt['fileId'], 'abcdef12-3456-8789-abcd-123456789abc')
        replay = self.removal_request(
            file_id=receipt['fileId'], media=receipt['occurrenceId']
        )
        self.assertEqual(replay.json(), receipt)
        self.assertEqual(self.removal_request(generation=1).status_code, 409)
        self.assertEqual(SharedRemoval.objects.get().response, receipt)

    def test_retained_receipt_captures_completion_after_preview_and_replays(self):
        from sync.models import Media

        from ..ownership import attach

        self.activate()
        media = item(direct=True)
        policy.update_policy(1, False)
        preview = {}

        def transfer(media, owner, target):
            response = self.client.get(
                f'{BASE}/sources/{media.source_id}/media', **self.auth_header()
            )
            self.assertEqual(response.status_code, 200, response.content)
            preview.update(response.json()['data'][0]['singleCopy'])
            self.assertFalse(preview['complete'])
            self.assertIsNone(preview['relativePath'])
            self.assertEqual(preview['fileId'], str(owner.pk))
            target.write_bytes(b'synthetic')
            return []

        with patch.object(acquisition, 'transfer', side_effect=transfer):
            self.assertEqual(acquisition.acquire(media), 'COMPLETE')
        policy.update_policy(2, True)
        owner = ManagedUpload.objects.get()
        target = {
            'source': media.source_id,
            'media': preview['occurrenceId'],
            'file_id': preview['fileId'],
            'generation': preview['generation'],
            'upload_id': preview['uploadId'],
        }
        response = self.removal_request(**target)
        self.assertEqual(response.status_code, 200, response.content)
        receipt = response.json()
        self.assertEqual(receipt['outcome'], 'retained')
        self.assertEqual(receipt['referenceCount'], 0)
        self.assertFalse(Media.objects.filter(pk=media.pk).exists())
        self.assertIn('retainedState', receipt)
        state = receipt['retainedState']
        assert_matches_schema(self, receipt, 'SingleCopyRemoval')
        assert_matches_schema(self, state, 'SingleCopyState')
        self.assertEqual(
            state,
            dict(
                preview,
                complete=True,
                outcome='retained',
                reason=None,
                referenceCount=0,
                revision=owner.revision + 1,
                relativePath=owner.relative_path,
                sizeBytes=len(b'synthetic'),
                policyVersion=2,
                sponsorBlock=False,
                sidecars=owner.sidecars,
            ),
        )
        owner.refresh_from_db()
        self.assertEqual(state['revision'], owner.revision)
        self.assertEqual(SharedRemoval.objects.get().response, receipt)
        replacement = Media(source=media.source, key=media.key)
        Media.objects.bulk_create([replacement])
        self.assertGreater(attach(replacement).revision, state['revision'])
        self.assertEqual(self.removal_request(**target).json(), receipt)
        self.assertTrue(Media.objects.filter(pk=replacement.pk).exists())

    def test_retained_receipt_omits_metadata_without_complete_proof(self):
        from sync.models import Media

        self.activate()

        def transfer(media, owner, target):
            target.write_bytes(b'synthetic')
            return []

        for i, fault in enumerate(('creator', 'conflict', 'file', 'mount', 'policy')):
            with self.subTest(fault=fault):
                media = item(f'YnX_FX-aB3{i}')
                with patch.object(acquisition, 'transfer', side_effect=transfer):
                    self.assertEqual(acquisition.acquire(media), 'COMPLETE')
                owner = ManagedUpload.objects.get(upload_id=media.key)
                if fault == 'creator':
                    Media.objects.filter(pk=media.pk).update(metadata='{}')
                elif fault == 'conflict':
                    Media.objects.filter(pk=media.pk).update(
                        metadata=json.dumps(
                            {'id': media.key, 'channel_id': 'UC' + 'B' * 22}
                        )
                    )
                elif fault == 'file':
                    (settings.DOWNLOAD_ROOT / owner.relative_path).write_bytes(b'other')
                elif fault == 'policy':
                    ManagedUpload.objects.filter(pk=owner.pk).update(sponsor_block=None)
                target = {
                    'source': media.source_id,
                    'media': media.pk,
                    'file_id': str(owner.pk),
                    'generation': owner.generation,
                    'key': fault,
                    'upload_id': media.key,
                }
                # Model a mount lost after the HTTP preflight.
                with patch(
                    'medianest_bridge.shared_reads.inventory_ready',
                    return_value=fault != 'mount',
                ):
                    response = self.removal_request(**target)
                self.assertEqual(response.status_code, 200, response.content)
                receipt = response.json()
                self.assertEqual(receipt['outcome'], 'retained')
                self.assertNotIn('retainedState', receipt)
                self.assertNotIn(owner.relative_path, response.content.decode())
                # Even a recovered mount cannot upgrade an existing receipt.
                self.assertEqual(self.removal_request(**target).json(), receipt)

    def test_delete_requires_exact_generation_and_replays_after_loss(self):
        self.activate()
        a, b = item(), item(direct=True)

        def transfer(media, owner, target):
            target.write_bytes(b'synthetic')
            return []

        with patch.object(acquisition, 'transfer', side_effect=transfer):
            acquisition.acquire(a)
            acquisition.acquire(b)
        owner = ManagedUpload.objects.get()

        def remove(media, key, delete=True):
            url = f'{BASE}/sources/{media.source_id}/media/{media.pk}/removal'
            return self.client.post(
                url,
                data=json.dumps(
                    {
                        'fileId': str(owner.pk),
                        'generation': 1,
                        'uploadId': a.key,
                        'deleteFiles': delete,
                    }
                ),
                content_type='application/json',
                HTTP_IDEMPOTENCY_KEY=key,
                **self.auth_header(),
            )

        self.assertEqual(remove(a, '').status_code, 400)
        self.assertEqual(remove(a, 'shared').json()['outcome'], 'refused')
        self.assertEqual(remove(a, 'shared', False).status_code, 409)
        detached = remove(a, 'detach', False).json()
        self.assertEqual(detached['outcome'], 'detached')
        self.assertNotIn('retainedState', detached)
        proof = remove(b, 'last').json()
        assert_matches_schema(self, proof, 'SingleCopyRemoval')
        self.assertEqual(proof['outcome'], 'verified')
        self.assertNotIn('retainedState', proof)
        self.assertEqual(remove(b, 'last').json(), proof)

    def assert_replayed_refusal(self, media, owner=None):
        url = f'{BASE}/sources/{media.source_id}/media/{media.pk}/removal'
        body = {
            'uploadId': media.key,
            'fileId': str(owner.pk) if owner else None,
            'generation': owner.generation if owner else None,
            'deleteFiles': owner is not None,
        }

        def post():
            response = self.client.post(
                url,
                data=json.dumps(body),
                content_type='application/json',
                HTTP_IDEMPOTENCY_KEY='lost-before-dispatch',
                **self.auth_header(),
            )
            self.assertEqual(response.status_code, 200, response.content)
            return response.json()

        self.assertFalse(SharedRemoval.objects.exists())
        receipt = post()
        assert_matches_schema(self, receipt, 'SingleCopyRemoval')
        self.assertEqual(receipt['outcome'], 'refused')
        self.assertEqual(receipt['sourceId'], str(media.source_id))
        self.assertEqual(receipt['occurrenceId'], str(media.pk))
        for field in ('uploadId', 'fileId', 'generation'):
            self.assertEqual(receipt[field], body[field])
        self.assertEqual(SharedRemoval.objects.get().response, receipt)
        self.assertEqual(post(), receipt)
        self.assertEqual(SharedRemoval.objects.count(), 1)

    def test_source_detach_refuses_existing_and_missing_ids_after_inventory_loss(self):
        from sync.models import Media, Source

        self.activate()
        media = item(direct=True)
        capabilities = BASE + '/capabilities'
        headers = self.auth_header()
        self.assertTrue(
            self.client.get(capabilities, **headers).json()['singleCopyWrites']
        )
        with (
            self.settings(CONFIG_BASE_DIR=settings.CONFIG_BASE_DIR / 'unmounted'),
            patch('common.models.TaskHistory.schedule') as schedule,
        ):
            caps = self.client.get(capabilities, **headers).json()
            self.assertTrue(caps['singleCopy'])
            self.assertFalse(caps['singleCopyWrites'])
            for source in (media.source_id, '00000000-0000-0000-0000-000000000000'):
                with self.subTest(source=source):
                    response = self.client.delete(
                        f'{BASE}/sources/{source}?deleteFiles=false', **headers
                    )
                    self.assertEqual(response.status_code, 409, response.content)
                    self.assertEqual(response.json()['code'], 'SOURCE_CONFLICT')
                    self.assertFalse(response.json()['retryable'])
            self.assertTrue(Source.objects.filter(pk=media.source_id).exists())
            self.assertEqual(Media.objects.get(pk=media.pk).source_id, media.source_id)
            schedule.assert_not_called()

    def test_source_lost_before_delete_dispatch_replays_refusal_and_keeps_files(self):
        from sync.models import Source

        self.activate()
        media = item(direct=True)

        def transfer(media, owner, target):
            target.write_bytes(b'synthetic')
            return []

        with patch.object(acquisition, 'transfer', side_effect=transfer):
            acquisition.acquire(media)
        owner = ManagedUpload.objects.get()
        files = [settings.DOWNLOAD_ROOT / name for name in owner.manifest['files']]
        self.assertTrue(files)
        original = [path.read_bytes() for path in files]
        with patch('common.models.TaskHistory.schedule'):
            response = self.client.delete(
                f'{BASE}/sources/{media.source_id}', **self.auth_header()
            )
        self.assertEqual(response.status_code, 202, response.content)
        self.assertFalse(Source.objects.filter(pk=media.source_id).exists())
        before = ManagedUpload.objects.values().get()
        self.assert_replayed_refusal(media, owner)
        self.assertEqual(ManagedUpload.objects.values().get(), before)
        self.assertEqual([path.read_bytes() for path in files], original)

    def test_occurrence_lost_before_detach_dispatch_replays_refusal(self):
        from sync.models import Media

        self.activate()
        media = item(direct=True)
        Media.objects.filter(pk=media.pk).update(skip=True, manual_skip=True)
        Media.objects.filter(pk=media.pk).delete()
        self.assertFalse(Media.objects.filter(pk=media.pk).exists())
        self.assert_replayed_refusal(media)
        self.assertFalse(ManagedUpload.objects.exists())

    def add(self, source, key, video='dQw4w9WgXcQ'):
        headers = self.auth_header()
        if key is not None:
            headers['HTTP_IDEMPOTENCY_KEY'] = key
        return self.client.post(
            f'{BASE}/sources/{source.pk}/videos',
            data=json.dumps({'videoId': video}),
            content_type='application/json',
            **headers,
        )

    def test_direct_add_supplies_a_held_snapshot_for_a_historical_row(self):
        from sync.models import Media

        from .test_videolists import make_videolist

        self.activate()
        source = make_videolist()
        media = Media(
            source=source,
            key='dQw4w9WgXcQ',
            downloaded=True,
            media_file='video/old.mp4',
            downloaded_filesize=7,
        )
        Media.objects.bulk_create([media])
        with patch('medianest_bridge.videolist._schedule_metadata'):
            response = self.add(source, 'historical')
        self.assertEqual(response.status_code, 200, response.content)
        item = response.json()
        self.assertEqual(item['singleCopyKind'], 'managed')
        self.assertEqual(item['singleCopy']['reason'], 'LEGACY_EVIDENCE_REQUIRED')
        self.assertIsNone(item['relativePath'])
        self.assertIsNone(item['sizeBytes'])
        media.refresh_from_db()
        self.assertEqual(media.media_file.name, 'video/old.mp4')
        self.assertFalse(ManagedUpload.objects.exists())

    def test_add_receipt_survives_removal_and_fresh_add(self):
        from sync.models import Media

        from ..models import SharedVideoAdd
        from .test_videolists import make_videolist

        self.activate()
        self.enterContext(patch('common.models.TaskHistory.schedule'))
        fetch = self.enterContext(patch('medianest_bridge.videolist._schedule_fetches'))
        source = make_videolist()
        for invalid in (None, ' ', 'x' * 256):
            self.assertEqual(self.add(source, invalid).status_code, 400)
        with patch.dict(os.environ, MEDIANEST_SINGLE_COPY='off'):
            paused = self.add(source, 'paused')
            self.assertEqual(paused.status_code, 403)
            self.assertEqual(paused.json()['code'], 'PROVIDER_READ_ONLY')
            self.assertFalse(SharedVideoAdd.objects.exists())
            fetch.assert_not_called()
        self.assertFalse(Media.objects.exists())
        steps = json.loads(
            (CONTRACT_DIR / 'single-copy.v1.10.json').read_text(encoding='utf-8')
        )['directAddSequence']

        def run(step, detached=False):
            self.assertIs(step['afterDetach'], detached)
            response = self.add(source, step['key'])
            self.assertEqual(response.status_code, step['status'], response.content)
            if response.status_code in (200, 201):
                self.assertEqual(response.json()['singleCopyKind'], 'managed')
                self.assertIn('singleCopy', response.json())
            return response.json()

        original = run(steps[0])
        assert_matches_schema(self, original, 'MediaItem')
        state = original['singleCopy']
        self.assertEqual(state['occurrenceId'], original['id'])
        self.assertEqual(state['uploadId'], original['youtubeKey'])
        self.assertIsNone(state['fileId'])
        self.assertIsNone(state['generation'])
        self.assertEqual(state['reason'], 'AWAITING_FILE_CLAIM')
        self.assertFalse(state['complete'])
        self.assertEqual(run(steps[1])['id'], original['id'])
        conflict = self.add(source, steps[0]['key'], 'DQw4w9WgXcQ')
        self.assertEqual(conflict.status_code, 409)
        fetch.assert_called_once()

        # Use the real detach endpoint before the worker has claimed a file.
        response = self.client.post(
            f'{BASE}/sources/{source.pk}/media/{original["id"]}/removal',
            data=json.dumps(
                {
                    'uploadId': original['youtubeKey'],
                    'fileId': None,
                    'generation': None,
                    'deleteFiles': False,
                }
            ),
            content_type='application/json',
            HTTP_IDEMPOTENCY_KEY='detach',
            **self.auth_header(),
        )
        self.assertEqual(response.json()['outcome'], 'detached')
        self.assertEqual(run(steps[2], True)['code'], 'SOURCE_CONFLICT')
        self.assertFalse(Media.objects.exists())
        fresh = run(steps[3], True)
        self.assertNotEqual(fresh['id'], original['id'])
        self.assertEqual(run(steps[4], True)['code'], 'SOURCE_CONFLICT')
        self.assertEqual(self.add(source, steps[3]['key']).json()['id'], fresh['id'])
        self.assertEqual(str(Media.objects.get().pk), fresh['id'])
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(SharedVideoAdd.objects.count(), 2)

    def test_add_does_not_revive_skips_or_detached_bindings(self):
        from sync.models import Media, Source

        from ..ownership import attach, detach

        self.activate()
        first = item(direct=True)
        Source.objects.filter(pk=first.source_id).update(name='Other list')
        second = item(direct=True)
        for media in (first, second):
            response = self.add(media.source, 'shared-key', video=media.key)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()['id'], str(media.pk))
        attach(first)
        detach(first.pk)
        self.assertEqual(
            self.add(first.source, 'shared-key', video=first.key).status_code, 409
        )
        Media.objects.filter(pk=second.pk).update(manual_skip=True, skip=True)
        replay = self.add(second.source, 'shared-key', video=second.key)
        self.assertEqual(replay.status_code, 200)
        second.refresh_from_db()
        self.assertTrue(second.manual_skip)

    def test_concurrent_same_key_adds_commit_a_single_membership(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        from django.db import connections

        from sync.models import Media

        from .. import videolist
        from ..models import SharedVideoAdd
        from .test_videolists import make_videolist

        self.activate()
        self.enterContext(patch('common.models.TaskHistory.schedule'))
        source = make_videolist()
        barrier = Barrier(2)

        def submit():
            try:
                barrier.wait(timeout=20)
                media, _ = videolist.add_video(
                    source, 'dQw4w9WgXcQ', idempotency_key='shared'
                )
                return media.pk
            finally:
                connections.close_all()

        with (
            patch.object(videolist, '_schedule_fetches') as fetch,
            patch.object(videolist, '_schedule_metadata'),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            requests = [pool.submit(submit) for _ in range(2)]
            received = {request.result() for request in requests}
        media = Media.objects.get()
        receipt = SharedVideoAdd.objects.get()
        self.assertEqual(received, {media.pk})
        self.assertEqual(receipt.media_uuid, media.pk)
        self.assertTrue(receipt.scheduled)
        fetch.assert_called_once()

    def test_failed_enqueue_replays_only_original_media(self):
        from sync.models import Media

        from .. import videolist
        from .test_videolists import make_videolist

        self.activate()
        self.enterContext(patch('common.models.TaskHistory.schedule'))
        source = make_videolist()
        args = (source, 'dQw4w9WgXcQ')
        with (
            patch.object(videolist, '_schedule_fetches', side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            videolist.add_video(*args, idempotency_key='lost')
        original = Media.objects.get()
        with patch.object(videolist, '_schedule_metadata') as repair:
            for _ in range(2):
                replay, created = videolist.add_video(*args, idempotency_key='lost')
                self.assertFalse(created)
                self.assertEqual(replay.pk, original.pk)
            repair.assert_called_once()
