import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from huey import MemoryHuey

from .. import acquisition, policy
from ..models import ManagedUpload
from .base import BridgeTransactionTestCase
from .test_acquisition import item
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
        self.assertEqual(remove(a, 'detach', False).json()['outcome'], 'detached')
        proof = remove(b, 'last').json()
        assert_matches_schema(self, proof, 'SingleCopyRemoval')
        self.assertEqual(proof['outcome'], 'verified')
        self.assertEqual(remove(b, 'last').json(), proof)
