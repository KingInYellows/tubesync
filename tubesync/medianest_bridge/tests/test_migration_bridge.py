from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from django.test import override_settings
from django.urls import path

from .base import BridgeTestCase
from ..migration_bridge import (
    MigrationService,
    MigrationView,
    fingerprint,
    FEATURES,
    FORWARD,
    REVERSE,
)

urlpatterns = [path('migration', MigrationView.as_view())]


@override_settings(ROOT_URLCONF=__name__)
class MigrationTests(BridgeTestCase):
    def setUp(self):
        super().setUp()
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.base = Path(work.name)
        self.features = dict.fromkeys(FEATURES, True)
        upload = 'AbCdEfGhI_1'
        channel = 'UC' + 'a' * 22
        original = dict(
            relativePath='playlist/one.mp4',
            generation='a' * 64,
            sha256='b' * 64,
            sizeBytes=10,
            kind='video',
            mediaIds=['m'],
            sourceIds=['s'],
        )
        video = dict(
            **original,
            uploadId=upload,
            creatorId=channel,
            ownership='bridge',
            holds=[],
            sidecars=[],
            integrityVerified=True,
            tracks='en',
            cut='raw',
            durationMs=10,
        )
        media = dict(sourceId='s', mediaId='m', uploadId=upload, bridge=True, holds=[])
        self.evidence = dict(
            version=1,
            complete=True,
            dataset='synthetic',
            errors=[],
            ownerModel=True,
            files=[video],
            media=[media],
            jobs=[],
            removals=[],
            sharedRemovals=[],
            occurrences=[],
            managed=[],
            episodes=[],
        )
        item = dict(
            uploadId=upload,
            creatorId=channel,
            selected=original['relativePath'],
            destination='creator/one.mp4',
            originals=[original],
            occurrences=[dict(mediaId='m', sourceId='s')],
            priorHash=fingerprint([[video], [media], [], [], []]),
        )
        self.body = dict(
            version=1,
            planHash='d' * 64,
            item=item,
            expiresAtMs=1000,
            target=dict(
                serverId='plex-test', sectionId='7', dataset='synthetic', epoch='a'
            ),
        )
        self.barrier = Mock()
        self.barrier.acquire.return_value = 'lease'
        self.adapter = Mock()
        self.adapter.run.return_value = {'generation': '1'}

    def service(self):
        return MigrationService(
            self.base,
            self.body['target'],
            self.features,
            lambda: self.evidence,
            self.barrier,
            self.adapter,
            lambda plan, item, expiry, undo: plan == self.body['planHash'],
            clock=lambda: 500,
        )

    def send(self, action, **changes):
        return self.service().execute(self.body | dict(action=action) | changes)

    def test_default_off_and_auth(self):
        self.enable_bridge()
        self.assertEqual(self.client.get('/migration').status_code, 401)
        self.assertEqual(
            self.client.get('/migration', **self.auth_header()).status_code, 503
        )
        self.assertEqual(
            self.client.post('/migration', **self.auth_header()).status_code, 403
        )

    def test_restart_lost_reply_and_reverse(self):
        for action in FORWARD + REVERSE:
            first = self.send(action)
            count = self.adapter.run.call_count
            self.assertEqual(first, self.send(action))
            self.assertEqual(
                count + int(action in ('verify', 'verifyUndo')),
                self.adapter.run.call_count,
            )
        self.assertRaises(ValueError, self.send, 'adopt')
        self.assertEqual(self.barrier.release.call_count, 2)

    def test_lost_adapter_reply_requires_reconciliation(self):
        self.send('prepare')
        self.adapter.run.side_effect = OSError('lost')
        self.assertRaises(OSError, self.send, 'stage')
        self.assertRaises(ValueError, self.send, 'adopt')
        self.adapter.run.side_effect = None
        self.assertEqual(self.send('stage')['action'], 'stage')
        self.assertEqual(self.send('adopt')['action'], 'adopt')

    def test_wrong_client_missing_features_and_stale_plan(self):
        for change in [
            dict(version=True),
            dict(version=2),
            dict(planHash='e' * 64),
            dict(target={}),
            dict(expiresAtMs=500),
        ]:
            self.assertRaises(ValueError, self.send, 'prepare', **change)
        for key in FEATURES:
            self.features[key] = False
            self.assertRaises(ValueError, self.send, 'prepare')
            self.features[key] = True
        self.barrier.acquire.assert_not_called()
        self.assertRaises(ValueError, self.send, 'stage')
        self.evidence['files'][0]['generation'] = 'e' * 64
        self.assertRaises(ValueError, self.send, 'prepare')
        self.adapter.run.assert_not_called()
        self.barrier.release.assert_called_once()

    def test_removal_receipt_blocks_same_media_even_if_old_upload(self):
        self.evidence['removals'] = [dict(uploadId='abCdEfGhI_1', mediaId='m')]
        self.assertRaises(ValueError, self.send, 'prepare')
        self.adapter.run.assert_not_called()
        self.barrier.release.assert_called_once()

    def test_undo_after_ambiguous_adoption_cannot_replay_forward(self):
        self.send('prepare')
        self.send('stage')
        self.adapter.run.side_effect = OSError('lost')
        self.assertRaises(OSError, self.send, 'adopt')
        self.adapter.run.side_effect = None
        for action in REVERSE:
            self.send(action)
        self.assertRaises(ValueError, self.send, 'adopt')
