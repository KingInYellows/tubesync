from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from django.test import override_settings
from django.urls import path

from .base import BridgeTestCase
from ..migration_barrier import Barrier
from ..migration_bridge import (
    MigrationService,
    MigrationView,
    fingerprint,
    FEATURES,
    FORWARD,
    REVERSE,
    _resources,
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
            destination='creator/Season 2026/one.mp4',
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
            clock=getattr(self, 'clock', lambda: 500),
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

    def test_status_reports_only_a_committed_stage_without_writing(self):
        self.enable_bridge()
        params = dict(
            planHash=self.body['planHash'], uploadId=self.body['item']['uploadId']
        )

        def lookup():
            result = self.client.get('/migration', params, **self.auth_header())
            self.assertEqual(result.status_code, 200)
            return result.json()

        self.send('prepare')
        with patch.object(MigrationView, 'service', self.service()):
            self.adapter.run.side_effect = InterruptedError('lost')
            self.assertRaises(InterruptedError, self.send, 'stage')
            self.assertEqual(lookup(), dict(prepared=True, pending=False))
            self.adapter.run.side_effect = None
            self.adapter.run.return_value = dict(recoveryVerified=True)
            receipt = self.send('stage')
            before = {p.name: p.read_bytes() for p in self.base.iterdir()}
            self.assertEqual(lookup()['stage'], receipt)
            self.assertEqual(
                {p.name: p.read_bytes() for p in self.base.iterdir()}, before
            )
            params['planHash'] = 'f' * 64
            self.assertEqual(lookup(), dict(prepared=False, pending=False))
            params['planHash'] = self.body['planHash']
            self.send('lockUndo')
            self.assertEqual(lookup(), dict(prepared=True, pending=False))

    def test_status_credits_adoption_only_after_commit_and_before_reversal(self):
        def lookup():
            return self.service().status(
                self.body['planHash'], self.body['item']['uploadId']
            )

        self.send('prepare')
        self.adapter.run.return_value = dict(recoveryVerified=True)
        stage = self.send('stage')
        self.adapter.run.side_effect = InterruptedError('pending adoption')
        self.assertRaises(InterruptedError, self.send, 'adopt')
        self.assertNotIn('adopt', lookup())
        self.adapter.run.side_effect = None
        self.adapter.run.return_value = dict(
            recoveryVerified=True, ownerId='owner', generation='1'
        )
        adoption = self.send('adopt')
        before = {p.name: p.read_bytes() for p in self.base.iterdir()}
        self.assertEqual(
            lookup(), dict(prepared=True, pending=False, stage=stage, adopt=adoption)
        )
        self.assertEqual({p.name: p.read_bytes() for p in self.base.iterdir()}, before)
        self.send('lockUndo')
        self.assertEqual(lookup(), dict(prepared=True, pending=False))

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

    def real_barrier(self):
        self.barrier = Barrier.seed(self.base / 'barrier.db')
        self.now = self.enterContext(
            patch('medianest_bridge.migration_barrier._now', return_value=500)
        )
        self.clock = lambda: self.now.return_value

    def test_authenticated_lookup_for_lost_and_rejected_prepare(self):
        self.enable_bridge()
        self.real_barrier()
        service = self.service()
        params = {
            'planHash': self.body['planHash'],
            'uploadId': self.body['item']['uploadId'],
        }

        def lookup():
            return self.client.get('/migration', params, **self.auth_header()).json()

        with patch.object(MigrationView, 'service', service):
            self.assertEqual(self.client.get('/migration', params).status_code, 401)
            initial = set(self.base.iterdir())
            self.assertEqual(lookup(), dict(prepared=False, pending=False))
            self.assertEqual(set(self.base.iterdir()), initial)
            self.evidence['jobs'] = [dict(sourceId='s', mediaId=None)]
            self.assertRaises(ValueError, self.send, 'prepare')
            self.assertEqual(lookup(), dict(prepared=False, pending=False))
            self.barrier.add_writer('cleanup', 'delete', ['source:s'], 'queued')
            self.assertRaisesRegex(ValueError, 'writer-conflict', self.send, 'prepare')
            self.assertEqual(lookup(), dict(prepared=False, pending=False))
            self.barrier.drain('cleanup')
            self.evidence['jobs'] = [dict(sourceId='other', mediaId=None)]
            self.adapter.run.side_effect = InterruptedError('lost')
            # An OS error handled before prepare completes releases its fence.
            self.assertRaises(InterruptedError, self.send, 'prepare')
            self.assertEqual(lookup(), dict(prepared=False, pending=False))
            self.adapter.run.side_effect = RuntimeError('process exit')
            self.assertRaises(RuntimeError, self.send, 'prepare')
            self.assertEqual(lookup(), dict(prepared=False, pending=True))
            self.assertRaisesRegex(
                ValueError,
                'writer-conflict',
                self.barrier.add_writer,
                'late',
                'rename',
                ['media:m'],
                'queued',
            )
            self.adapter.run.side_effect = None
            self.send('prepare')
            before = {p.name: p.read_bytes() for p in self.base.iterdir()}
            self.assertEqual(lookup(), dict(prepared=True, pending=False))
            self.assertEqual(
                {p.name: p.read_bytes() for p in self.base.iterdir()}, before
            )
            params['uploadId'] = 'abCdEfGhI_1'
            self.assertEqual(lookup(), dict(prepared=False, pending=False))
            params['uploadId'] = '*'
            self.assertEqual(
                self.client.get('/migration', params, **self.auth_header()).status_code,
                409,
            )

    def test_lost_verification_reply_with_explicit_renewal_and_real_writer_fence(self):
        self.real_barrier()
        self.send('prepare')
        for resource in [
            'media:m',
            'source:s',
            'path:creator/Season 2026/one.mp4',
            'path:creator/Season 2026/one.nfo',
            'path:creator/tvshow.nfo',
            'path:playlist/one.mp4',
            'upload:AbCdEfGhI_1',
        ]:
            self.assertRaisesRegex(
                ValueError,
                'writer-conflict',
                self.barrier.add_writer,
                'late',
                'rename',
                [resource],
                'queued',
            )
        self.send('stage')
        self.send('adopt')
        result = self.send('verify')
        self.now.return_value = 1000
        self.assertRaises(ValueError, self.send, 'verify')
        self.body['expiresAtMs'] = 2000
        self.assertEqual(result, self.send('verify'))
        self.send('release')
        for resource in [
            'source:s',
            'media:m',
            'path:creator/Season 2026/one.mp4',
            'path:creator/tvshow.nfo',
        ]:
            self.assertRaisesRegex(
                ValueError,
                'stale-generation',
                self.barrier.add_writer,
                'late',
                'source-cleanup',
                [resource],
                'queued',
            )
        self.send('lockUndo')
        self.send('undo')
        result = self.send('verifyUndo')
        self.now.return_value = 2000
        self.body['expiresAtMs'] = 3000
        self.assertEqual(result, self.send('verifyUndo'))
        self.send('finishUndo')
        self.assertRaisesRegex(
            ValueError,
            'stale-generation',
            self.barrier.add_writer,
            'late',
            'delete',
            ['source:s'],
            'queued',
        )

    def test_pending_prepare_can_only_undo_the_same_scope_after_expiry(self):
        self.real_barrier()
        self.assertRaises(ValueError, self.send, 'lockUndo')
        self.adapter.run.side_effect = RuntimeError('process exit')
        self.assertRaises(RuntimeError, self.send, 'prepare')
        self.adapter.run.side_effect = None
        self.now.return_value = 1000
        self.body['expiresAtMs'] = 2000
        self.assertRaises(ValueError, self.send, 'stage')
        changed = self.body['item'] | dict(destination='other/video.mp4')
        self.assertRaises(ValueError, self.send, 'lockUndo', item=changed)
        for action in REVERSE:
            self.send(action)
        self.assertEqual(
            [call.args[0] for call in self.adapter.run.call_args_list],
            ['prepare', 'undo', 'verifyUndo', 'verifyUndo'],
        )
        self.assertRaises(ValueError, self.send, 'prepare')
        self.assertRaises(ValueError, self.send, 'stage')
        self.barrier.acquire('another-plan', 'other', ['media:m'], 2000)

    def test_release_and_finish_undo_recheck_recovery_under_the_fence(self):
        self.real_barrier()
        copy = self.base / 'recovery'
        copy.write_bytes(b'synthetic')

        def adapter(action, plan, item, **kwargs):
            if action in ('verify', 'verifyUndo'):
                return dict(recoveryVerified=copy.read_bytes() == b'synthetic')
            return {}

        self.adapter.run.side_effect = adapter
        for series in (FORWARD, REVERSE):
            for step in series[:-1]:
                self.send(step)
            action = series[-1]
            copy.write_bytes(b'tampered')
            self.assertRaises(ValueError, self.send, action)
            self.assertRaisesRegex(
                ValueError,
                'writer-conflict',
                self.barrier.acquire,
                'other-plan',
                'another',
                ['media:m'],
                1000,
            )
            copy.write_bytes(b'synthetic')
            with patch.object(self.barrier, 'release', side_effect=InterruptedError):
                self.assertRaises(InterruptedError, self.send, action)
            # A saved verification marker does not authorize another drop
            # while the same lease is still active.
            copy.write_bytes(b'tampered')
            self.assertRaises(ValueError, self.send, action)
            self.assertRaisesRegex(
                ValueError,
                'writer-conflict',
                self.barrier.acquire,
                'other-plan',
                'another',
                ['media:m'],
                1000,
            )
            copy.write_bytes(b'synthetic')
            self.send(action)

    def test_reconcile_lost_drop_reply_after_expiry_preserves_new_work(self):
        self.real_barrier()
        drop = self.barrier.release

        def lose_reply(*args):
            drop(*args)
            raise InterruptedError('lost')

        for series in (FORWARD, REVERSE):
            for step in series[:-1]:
                self.send(step)
            action = series[-1]
            with patch.object(self.barrier, 'release', side_effect=lose_reply):
                self.assertRaises(InterruptedError, self.send, action)
            self.now.return_value = self.body['expiresAtMs']
            self.body['expiresAtMs'] += 1000
            competing = ('other-plan', 'other', ['media:m'], self.body['expiresAtMs'])
            token = self.barrier.acquire(*competing)
            self.adapter.run.side_effect = AssertionError('work already released')
            receipt = self.send(action)
            self.assertEqual(receipt, self.send(action))
            self.assertEqual(token, self.barrier.check(*competing, token))
            drop(*competing[:2], token)
            self.adapter.run.side_effect = None

    def test_unexplained_missing_fence_cannot_complete_release(self):
        self.real_barrier()
        for step in FORWARD[:-1]:
            self.send(step)
        self.drop_current_claim()
        self.assertRaisesRegex(ValueError, 'lease-lost', self.send, 'release')
        self.assertRaisesRegex(ValueError, 'lease-lost', self.send, 'release')

    def test_retry_cannot_drop_a_replacement_fence_with_the_same_identity(self):
        self.real_barrier()
        for step in FORWARD[:-1]:
            self.send(step)
        with patch.object(self.barrier, 'release', side_effect=InterruptedError):
            self.assertRaises(InterruptedError, self.send, 'release')
        plan, upload = self.body['planHash'], self.body['item']['uploadId']
        self.drop_current_claim()
        token = self.barrier.acquire(plan, upload, ['media:m'], 1000)
        self.assertRaisesRegex(ValueError, 'lease-lost', self.send, 'release')
        self.barrier.check(plan, upload, ['media:m'], 1000, token)

    def lease_args(self):
        return (
            self.body['planHash'],
            self.body['item']['uploadId'],
            _resources(self.body['item']),
            self.body['expiresAtMs'],
        )

    def drop_current_claim(self):
        args = self.lease_args()
        self.barrier.release(*args[:2], self.barrier.check(*args))

    def test_revocation_during_verification_keeps_generations_and_claim(self):
        self.real_barrier()

        def generations():
            with closing(sqlite3.connect(self.barrier.path)) as db:
                return db.execute('SELECT * FROM generation ORDER BY name').fetchall()

        for series in (FORWARD, REVERSE):
            for step in series[:-2]:
                self.send(step)
            for action in series[-2:]:
                service = self.service()
                token = self.barrier.check(*self.lease_args())
                before = generations()

                def revoke(*args, service=service, **kwargs):
                    service.approved = lambda *args: False
                    return self.adapter.run.return_value

                self.adapter.run.side_effect = revoke
                with self.assertRaisesRegex(ValueError, 'migration hold'):
                    service.execute(self.body | dict(action=action))
                self.adapter.run.side_effect = None
                self.barrier.check(*self.lease_args(), token)
                self.assertEqual(generations(), before)
                with closing(sqlite3.connect(self.base / 'migration.sqlite3')) as db:
                    receipt = db.execute(
                        'SELECT receipt FROM event WHERE step=?', (action,)
                    ).fetchone()
                    self.assertEqual(receipt, (None,))
                self.assertEqual(self.send(action)['action'], action)

    def test_restart_after_renewal_before_recording_token_can_release(self):
        self.real_barrier()
        for series in (FORWARD, REVERSE):
            for step in series[:-1]:
                self.send(step)
            action = series[-1]
            with patch.object(self.barrier, 'release', side_effect=InterruptedError):
                self.assertRaises(InterruptedError, self.send, action)
            self.now.return_value = self.body['expiresAtMs']
            self.body['expiresAtMs'] += 1000
            # Fail between the barrier commit and the journal commit.
            with closing(sqlite3.connect(self.base / 'migration.sqlite3')) as db:
                db.execute(
                    'CREATE TRIGGER fail_renewal BEFORE UPDATE ON fence '
                    "BEGIN SELECT RAISE(ABORT, 'interrupted'); END"
                )
                self.assertRaisesRegex(
                    sqlite3.IntegrityError, 'interrupted', self.send, action
                )
                db.execute('DROP TRIGGER fail_renewal')
            self.barrier = Barrier(self.barrier.path)
            token = self.barrier.check(*self.lease_args())
            self.adapter.run.return_value = dict(generation='unexpected')
            self.assertRaises(ValueError, self.send, action)
            self.barrier.check(*self.lease_args(), token)
            self.adapter.run.return_value = dict(generation='1')
            self.assertEqual(self.send(action)['action'], action)
            self.assertRaisesRegex(
                ValueError, 'lease-lost', self.barrier.check, *self.lease_args()
            )

    def test_renewal_cannot_adopt_unrelated_replacement_with_identical_scope(self):
        self.real_barrier()
        for step in FORWARD[:-1]:
            self.send(step)
        with patch.object(self.barrier, 'release', side_effect=InterruptedError):
            self.assertRaises(InterruptedError, self.send, 'release')
        self.drop_current_claim()
        self.now.return_value = self.body['expiresAtMs']
        self.body['expiresAtMs'] += 1000
        replacement = self.barrier.acquire(*self.lease_args())
        self.assertRaisesRegex(ValueError, 'lease-lost', self.send, 'release')
        self.barrier.check(*self.lease_args(), replacement)

    def test_expiry_in_adapter_stops_before_the_next_effect(self):
        self.real_barrier()
        self.send('prepare')
        self.send('stage')

        def expire(action, plan, item, *, guard):
            guard()
            self.now.return_value = self.body['expiresAtMs']
            guard()
            self.fail('Expired operation advanced')

        self.adapter.run.side_effect = expire
        self.assertRaisesRegex(ValueError, 'migration hold', self.send, 'adopt')
        self.adapter.run.side_effect = None
        self.body['expiresAtMs'] += 1000
        self.assertEqual(self.send('adopt')['action'], 'adopt')

    def test_revoked_grant_stops_inside_adapter(self):
        self.real_barrier()
        self.send('prepare')
        service = self.service()

        def revoke(action, plan, item, *, guard):
            guard()
            service.approved = lambda *args: False
            guard()
            self.fail('Revoked operation advanced')

        self.adapter.run.side_effect = revoke
        self.assertRaisesRegex(
            ValueError,
            'migration hold',
            service.execute,
            self.body | dict(action='stage'),
        )
        self.assertRaisesRegex(
            ValueError,
            'writer-conflict',
            self.barrier.add_writer,
            'late',
            'rename',
            ['media:m'],
            'queued',
        )
