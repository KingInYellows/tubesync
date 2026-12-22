"""Supervised command with real Django ownership, isolated stores and no provider."""

from argparse import Namespace
import hashlib
import json
import os
from unittest.mock import patch
from uuid import uuid4

from django.db import connection
from django.test import TransactionTestCase

from huey import MemoryHuey
from sync.models import Media, MediaServer

from .. import (
    legacy_inventory,
    migration_bootstrap as bootstrap,
    migration_custody as custody,
    migration_observation as observation,
    migration_operations as command,
    migration_runtime as runtime,
)
from ..migration_bridge import fingerprint, original
from ..migration_effect_io import EffectIO
from ..migration_effects import Adapter
from ..migration_export import _save, load_export
from ..migration_storage import journal, load
from ..migration_walk import InventoryHold
from ..models import ManagedUpload
from .test_migration_inventory import CREATOR, isolate_queues
from .test_migration_observation import ObservationFixture
from .test_ownership import UPLOAD


class SupervisedTests(ObservationFixture, TransactionTestCase):
    def setUp(self):
        super().setUp()
        isolate_queues(self)
        self.request['startsAtMs'] -= 600000
        self.request['expiresAtMs'] += 600000
        self.enterContext(
            patch.object(observation, 'probe_version', return_value='d' * 64)
        )
        self.enterContext(patch.object(observation, '_bootstrap'))
        self.enterContext(patch.object(command, '_readonly', return_value=True))
        self.state = self.base / 'state'
        self.backup = self.base / 'backup'
        self.depot = self.root / custody.DEPOT
        for path in (self.state, self.backup, self.depot):
            path.mkdir(mode=0o700)
        self.metadata = dict(
            id=UPLOAD,
            title='One',
            channel='Creator',
            channel_id=CREATOR,
            upload_date='20260101',
        )
        Media.objects.filter(pk=self.item.pk).update(metadata=json.dumps(self.metadata))
        self.movie.with_suffix('.en.vtt').write_bytes(b'WEBVTT')
        self.movie.with_suffix('.info.json').write_text(
            json.dumps(self.metadata | dict(private='never-export'))
        )
        self.movie.with_suffix('.live_chat.json').write_bytes(b'private-chat')
        self.originals = {
            p: (p.stat().st_ino, p.read_bytes()) for p in self.movie.parent.iterdir()
        }
        self.protect()
        self.target = self.request['target']
        self.window = {k: self.request[k] for k in ('startsAtMs', 'expiresAtMs')}
        fence = dict(
            version=1,
            target=self.target,
            host='test',
            observationDigest='b' * 64,
            writersStopped=True,
            scansHeld=True,
            cleanupHeld=True,
            scannerRoots=[str(self.root / 'video')],
            **self.window,
        )
        self.fence, sha = self.document(fence)
        self.request['fenceDigest'] = sha
        self.manifest = self.scan()['manifestDigest']
        self.inventory = load_export(self.output, self.manifest, fenced=True)
        files = self.inventory['files']
        media = self.inventory['media']
        self.destination = (
            f'video/creator-{CREATOR}/Season 2026/s2026e010101 - One [{UPLOAD}].mkv'
        )
        self.selected = dict(
            uploadId=UPLOAD,
            creatorId=CREATOR,
            metadata=self.metadata,
            destination=self.destination,
            selected=str(self.movie.relative_to(self.root)),
            originals=[original(r) for r in files],
            occurrences=[
                dict(mediaId=r['mediaId'], sourceId=r['sourceId']) for r in media
            ],
            priorHash=fingerprint([files, media, [], [], []]),
        )

        def store(path):
            return dict(directory=str(path), identity=runtime.identity(path.stat()))

        self.grant = dict(
            version=1,
            direction='apply',
            target=self.target,
            digest='a' * 64,
            items=[self.selected],
            maxUploads=1,
            maxBytes=2**20,
            recoveryHash='c' * 64,
            export=dict(directory=str(self.output), sha256=self.manifest),
            fence=dict(path=str(self.fence), sha256=sha),
            state=store(self.state),
            backup=store(self.backup),
            custody=store(self.depot),
            reserveBytes=1,
            hashBytesPerSecond=2**24,
            **self.window,
        )

    def document(self, body):
        path = self.base / uuid4().hex
        return path, _save(path, body)

    def args(self, action, *, grant=None, item=None):
        grant = grant or self.grant
        request = dict(
            version=1, action=action, target=self.target, planHash=grant['digest']
        )
        if action == 'status':
            request['uploadId'] = UPLOAD
        elif action != 'inspect':
            request.update(item=item or self.selected, expiresAtMs=grant['expiresAtMs'])
        path, sha = self.document(request)
        authority, pin = self.document(grant)
        return Namespace(request=path, sha256=sha, grant=authority, grant_sha256=pin)

    def step(self, action, *, recover=None, **kwargs):
        # The dedicated operator starts in query-only mode. Reuse Django's
        # isolated connection only in this test, returning it to the runner.
        args = self.args(action, **kwargs)
        args.recover_bootstrap = recover
        with connection.cursor() as cursor:
            cursor.execute('PRAGMA query_only=ON')
            try:
                result = command.run(args)
                cursor.execute('PRAGMA query_only')
                self.assertEqual(cursor.fetchone(), (1,))
                return result
            finally:
                cursor.execute('PRAGMA query_only=OFF')

    def stop_bootstrap(self, name, *, before=False, recover=None):
        """Kill the writer at publication, before context managers can unwind."""
        link = os.link

        def stop(source, destination, **kwargs):
            if before and destination == name:
                os._exit(73)
            link(source, destination, **kwargs)
            if destination == name:
                os._exit(73)

        self.interrupt_bootstrap('link', stop, recover=recover)

    def interrupt_bootstrap(self, operation, stop, *, recover=None):
        pid = os.fork()
        if not pid:
            with patch.object(os, operation, stop):
                try:
                    self.step('inspect' if recover else 'prepare', recover=recover)
                finally:
                    os._exit(99)
        self.assertEqual(os.waitpid(pid, 0)[1], 73 << 8)

    def test_reopening_after_activation_exit_syncs_the_configuration_parent(self):
        control = self.config / custody.CONTROL
        parent = self.config.stat()
        fsync = os.fsync
        synced = []

        def stop(fd):
            if os.path.samestat(os.fstat(fd), parent) and control.exists():
                os._exit(73)
            fsync(fd)

        def observe(fd):
            fsync(fd)
            if os.path.samestat(os.fstat(fd), parent):
                synced.append(control.stat().st_ino)

        self.interrupt_bootstrap('fsync', stop)
        inode = control.stat().st_ino
        self.assertFalse(any(self.state.glob('request-*')))
        with patch.object(os, 'fsync', observe):
            self.assertEqual(self.step('status'), dict(prepared=False, pending=False))
        self.assertIn(inode, synced)
        self.assertEqual(self.step('prepare')['action'], 'prepare')
        self.assertEqual(control.stat().st_ino, inode)

    def test_failed_activation_sync_blocks_reopen_until_persistence_is_proved(self):
        control = self.config / custody.CONTROL
        parent = self.config.stat()
        fsync = os.fsync

        def fail(fd):
            if os.path.samestat(os.fstat(fd), parent) and control.exists():
                raise OSError('activation sync failed')
            fsync(fd)

        with patch.object(os, 'fsync', fail):
            with self.assertRaisesRegex(OSError, 'activation sync failed'):
                self.step('prepare')
            self.assertTrue((control / 'identity.json').is_file())
            for action in ('inspect', 'status', 'prepare'):
                with (
                    self.subTest(action=action),
                    self.assertRaisesRegex(OSError, 'activation sync failed'),
                ):
                    self.step(action)
        self.assertFalse(any(self.state.glob('request-*')))
        self.assertEqual(self.step('status'), dict(prepared=False, pending=False))
        self.assertEqual(self.step('prepare')['action'], 'prepare')

    def test_bootstrap_stops_at_atomic_boundaries_and_renews_only_for_recovery(self):
        self.stop_bootstrap(bootstrap.INTENT, before=True)
        self.assertFalse(any(self.state.iterdir()))
        self.assertEqual(self.step('inspect')['inventory'], self.inventory)
        self.stop_bootstrap(bootstrap.INTENT)
        intent = self.state / bootstrap.INTENT
        digest = hashlib.sha256(intent.read_bytes()).hexdigest()
        for action in ('inspect', 'status', 'prepare'):
            with self.assertRaises(ValueError):
                self.step(action)
        for change in (
            dict(recoveryHash='2' * 64),
            dict(digest='3' * 64),
        ):
            with self.assertRaises(ValueError):
                self.step('inspect', recover=digest, grant=self.grant | change)
        with self.assertRaises(ValueError):
            self.step('inspect', recover='1' * 64)
        with self.assertRaises(ValueError):
            self.step('prepare', recover=digest)
        self.assertEqual(list(self.state.iterdir()), [intent])
        for path in (self.config, self.state):
            with (
                command._exclusive(path, runtime.identity(path.stat())),
                self.assertRaises(BlockingIOError),
            ):
                self.step('inspect', recover=digest)
        self.stop_bootstrap('migration.sqlite3', before=True, recover=digest)
        self.stop_bootstrap('migration.sqlite3', recover=digest)
        ledger = self.state / 'migration.sqlite3'
        original = ledger.read_bytes(), ledger.stat().st_ino
        self.stop_bootstrap('identity.json', recover=digest)
        self.assertTrue((self.state / 'identity.json').is_file())
        self.assertFalse((self.config / custody.CONTROL).exists())
        self.stop_bootstrap('identity.json', recover=digest)
        (stage,) = self.config.glob(bootstrap.PENDING + '*')
        self.assertTrue((stage / 'identity.json').is_file())
        with self.assertRaises(ValueError):
            self.step('prepare')
        later = self.grant['expiresAtMs'] + 1000
        with (
            patch('time.time_ns', return_value=later * 1000000),
            patch('time.time', return_value=later / 1000),
        ):
            with self.assertRaises(ValueError):
                self.step('inspect', recover=digest)
            sha = self.renew_undo(later, '4' * 64)
            result = self.step('inspect', recover=digest)
            self.assertEqual(result['bootstrapDigest'], digest)
            self.assertFalse(result['prepared'] or result['pending'])
            self.assertEqual(original, (ledger.read_bytes(), ledger.stat().st_ino))
            self.assertEqual(self.step('status'), dict(prepared=False, pending=False))
            current = self.step('inspect')['inventory']
            self.assertEqual(current['runtime']['fenceDigest'], sha)
            self.assertEqual(current['runtime']['basisDigest'], self.manifest)
            with self.assertRaises(ValueError):
                self.step('lockUndo')
            with self.assertRaises(ValueError):
                self.step('inspect', recover=digest)
        self.assertEqual(custody.catalog(self.root, self.config), {})
        self.assertFalse(any(self.backup.iterdir()))
        self.assertFalse(ManagedUpload.objects.exists())
        for path, (inode, body) in self.originals.items():
            self.assertEqual((path.stat().st_ino, path.read_bytes()), (inode, body))

    def test_bootstrap_recovery_never_claims_prepare_was_sent(self):
        self.stop_bootstrap('barrier.sqlite3')
        digest = hashlib.sha256(
            (self.state / bootstrap.INTENT).read_bytes()
        ).hexdigest()
        self.step('inspect', recover=digest)
        self.assertEqual(self.step('status'), dict(prepared=False, pending=False))
        receipt = self.step('prepare')
        self.assertEqual(self.step('prepare'), receipt)
        self.assertTrue(self.step('status')['prepared'])
        with self.assertRaises(ValueError):
            self.step('inspect', recover=digest)

    def test_bootstrap_refuses_replaced_empty_database_and_unknown_files(self):
        self.stop_bootstrap('migration.sqlite3')
        digest = hashlib.sha256(
            (self.state / bootstrap.INTENT).read_bytes()
        ).hexdigest()
        ledger = self.state / 'migration.sqlite3'
        original = self.base / 'retained-ledger'
        ledger.rename(original)
        ledger.write_bytes(original.read_bytes())
        ledger.chmod(0o600)
        with self.assertRaises(ValueError):
            self.step('inspect', recover=digest)
        self.assertEqual(ledger.read_bytes(), original.read_bytes())
        ledger.rename(self.base / 'unverified-copy')
        original.rename(ledger)
        side = self.state / 'migration.sqlite3-journal'
        side.write_bytes(b'unverified')
        with self.assertRaises(ValueError):
            self.step('inspect', recover=digest)
        self.assertEqual(side.read_bytes(), b'unverified')
        self.assertFalse((self.state / 'migration.lock').exists())
        self.assertFalse((self.config / custody.CONTROL).exists())

    def test_bootstrap_rechecks_earlier_images_before_activating_registry(self):
        check = command.Session.guard
        ledger = self.state / 'migration.sqlite3'

        def change_after_verification(session, **kwargs):
            check(session, **kwargs)
            if kwargs.get('check_catalog') and (self.state / 'identity.json').exists():
                with ledger.open('ab') as handle:
                    handle.write(b'drift')

        with (
            patch.object(command.Session, 'guard', change_after_verification),
            self.assertRaises(ValueError),
        ):
            self.step('prepare')
        self.assertTrue(ledger.read_bytes().endswith(b'drift'))
        self.assertFalse((self.config / custody.CONTROL).exists())
        self.assertTrue(any(self.config.glob(bootstrap.PENDING + '*')))
        with self.assertRaises(ValueError):
            self.step('prepare')

    def test_pre_bootstrap_registry_requires_its_own_writer(self):
        self.step('prepare')
        identities = [
            self.state / 'identity.json',
            self.config / custody.CONTROL / 'identity.json',
        ]
        for index, path in enumerate(identities):
            previous = load(path)
            previous.pop('control')
            previous.pop('bootstrap')
            path.rename(self.base / f'retained-identity-{index}')
            journal(path, previous)
        paths = [*identities, self.state / 'migration.sqlite3']
        before = [(path.stat().st_ino, path.read_bytes()) for path in paths]
        for action in ('inspect', 'status', 'prepare'):
            with self.assertRaisesRegex(ValueError, 'migration hold'):
                self.step(action)
        self.assertEqual(
            before, [(path.stat().st_ino, path.read_bytes()) for path in paths]
        )

    def test_activated_bootstrap_cannot_recreate_its_missing_first_plan(self):
        self.stop_bootstrap('migration.sqlite3')
        digest = hashlib.sha256(
            (self.state / bootstrap.INTENT).read_bytes()
        ).hexdigest()
        self.step('inspect', recover=digest)
        plan = self.state / ('plan-' + self.grant['digest'])
        plan.rename(self.base / 'retained-plan')
        with self.assertRaises(OSError):
            self.step('prepare')
        self.assertFalse(plan.exists())
        with self.assertRaises(ValueError):
            self.step('inspect', recover=digest)

    def test_real_adoption_lost_responses_and_separately_authorized_undo(self):
        initial = self.step('inspect')
        self.assertEqual(initial['inventory'], self.inventory)
        self.assertTrue(initial['features']['supervisedMigration'])
        self.assertFalse(initial['features']['singleCopyWrites'])
        self.assertEqual(list(self.state.iterdir()), [])
        for action in ('prepare', 'stage', 'adopt', 'verify', 'release'):
            result = self.step(action)
            self.assertEqual(result, self.step(action))
            if action in ('stage', 'adopt'):
                self.assertEqual(self.step('status')[action], result)
        self.step('verify')
        self.step('release')
        live = self.step('inspect')['inventory']
        self.assertEqual(len(live['managed']), 1)
        self.assertEqual(sum(r['kind'] == 'video' for r in live['files']), 1)
        self.assertNotIn('private-chat', json.dumps(live))
        self.assertNotIn('never-export', json.dumps(live))
        self.assertTrue(ManagedUpload.objects.get().manifest['adoption'])
        self.assertEqual((self.root / self.destination).read_bytes(), b'movie')
        self.assertFalse(
            (self.root / self.destination).with_suffix('.info.json').exists()
        )
        self.assertFalse(
            (self.root / self.destination).with_suffix('.live_chat.json').exists()
        )
        self.assertEqual(
            len(custody.catalog(self.root, self.config)), len(self.originals)
        )
        self.assertEqual(len(list(self.backup.glob('*/*'))), len(self.originals))
        self.assertTrue(legacy_inventory.inventory_ready())
        self.new_directory()
        refreshed = self.evidence()
        self.assertEqual(
            refreshed['runtime']['reusedBytes'],
            sum(len(body) for _, body in self.originals.values()),
        )
        self.assertEqual(
            sum(r['kind'] == 'custody' for r in refreshed['files']), len(self.originals)
        )
        with self.assertRaises(ValueError):
            self.step('lockUndo')
        self.grant['direction'] = 'undo'
        for action in ('lockUndo', 'undo', 'verifyUndo', 'finishUndo'):
            result = self.step(action)
            self.assertEqual(self.step(action), result)
        self.step('verifyUndo')
        self.step('finishUndo')
        self.assertFalse(ManagedUpload.objects.exists())
        self.assertEqual(self.step('inspect')['inventory']['managed'], [])
        for path, (inode, body) in self.originals.items():
            self.assertEqual((path.stat().st_ino, path.read_bytes()), (inode, body))
        self.assertEqual(len(list(self.backup.glob('*/*'))), len(self.originals))
        self.assertTrue(custody.catalog(self.root, self.config))
        with patch.object(legacy_inventory, 'get_queue', return_value=MemoryHuey()):
            legacy_inventory.build_inventory(drained=True)
        self.assertTrue(legacy_inventory.inventory_ready())

    def test_fence_scope_cap_mount_and_request_cannot_be_relaxed(self):
        for changed in (
            dict(maxBytes=1),
            dict(expiresAtMs=1),
            dict(direction='undo'),
            dict(recoveryHash='none'),
            dict(extra=True),
            dict(version=True),
            dict(custody=self.grant['custody'] | dict(identity=['0', '0'])),
        ):
            with self.subTest(change=list(changed)), self.assertRaises(ValueError):
                self.step('prepare', grant=self.grant | changed)
        with self.assertRaises(ValueError):
            self.step(
                'prepare', item=self.selected | dict(destination='video/other.mp4')
            )
        args = self.args('prepare')
        args.grant.chmod(0o644)
        with self.assertRaisesRegex(ValueError, 'unsafe-evidence'):
            command.run(args)
        with (
            patch.object(command, '_readonly', return_value=False),
            self.assertRaises(ValueError),
        ):
            self.step('prepare')
        with (
            patch.object(command, '_mount', side_effect=[1, 3]),
            self.assertRaises(ValueError),
        ):
            self.step('prepare')
        self.fence.write_text('{}')
        with self.assertRaisesRegex(ValueError, 'evidence-changed'):
            self.step('prepare')
        self.assertEqual(list(self.state.iterdir()), [])

    def test_drift_during_the_commit_rolls_back_ownership_and_retains_all_files(self):
        self.step('prepare')
        self.step('stage')

        def fault(phase):
            if phase == 'before-owner':
                os.environ['MEDIANEST_CLEANUP_HOLD'] = 'false'

        with (
            patch.object(Adapter, 'fault', side_effect=fault),
            self.assertRaises(ValueError),
        ):
            self.step('adopt')
        self.assertFalse(ManagedUpload.objects.exists())
        self.assertEqual(len(list(self.backup.glob('*/*'))), len(self.originals))
        os.environ.update(runtime.HOLDS)
        self.assertNotIn('adopt', self.step('status'))
        self.assertTrue(self.step('inspect')['inventory']['complete'])
        self.assertTrue(self.step('adopt')['proof']['recoveryVerified'])

    def test_unrecognized_custody_or_lost_ledger_cannot_be_replaced(self):
        self.step('prepare')
        self.step('stage')
        self.step('adopt')
        protected = next(self.depot.iterdir())
        unknown = protected / 'extra.mp4'
        unknown.write_bytes(b'unaccounted')
        self.new_directory()
        with self.assertRaises(ValueError):
            self.scan()
        with (
            patch.object(legacy_inventory, 'get_queue', return_value=MemoryHuey()),
            self.assertRaises(ValueError),
        ):
            legacy_inventory.build_inventory(drained=True)
        self.assertEqual(unknown.read_bytes(), b'unaccounted')

    def test_missing_receipt_database_never_reinitializes(self):
        self.step('prepare')
        path = self.state / 'migration.sqlite3'
        path.rename(self.state / 'lost')
        with self.assertRaises(OSError):
            self.step('prepare')
        self.assertFalse(path.exists())

    def test_partial_copy_is_retained_and_undo_does_not_dispose_it(self):
        self.step('prepare')

        def interrupt(source, size, write):
            write(source.read(1))
            raise InterruptedError

        with (
            patch.object(EffectIO, 'transfer', side_effect=interrupt),
            self.assertRaises(InterruptedError),
        ):
            self.step('stage')
        (partial,) = self.backup.glob('*/partial-*')
        body = partial.read_bytes()
        self.assertEqual(len(body), 1)
        self.step('stage')
        self.grant['direction'] = 'undo'
        for action in ('lockUndo', 'undo', 'verifyUndo', 'finishUndo'):
            self.step(action)
        self.assertEqual(partial.read_bytes(), body)

    def test_registration_job_and_backup_drift_refuse_replay(self):
        self.step('prepare')
        self.step('stage')
        with patch.object(MediaServer.objects, 'filter') as registered:
            registered.return_value.exists.return_value = True
            with self.assertRaisesRegex(InventoryHold, 'plex-registered'):
                self.step('adopt')
        with (
            patch(
                'medianest_bridge.migration_catalog.database_jobs',
                return_value=[{'state': 'ready'}],
            ),
            self.assertRaisesRegex(InventoryHold, 'pending-jobs'),
        ):
            self.step('adopt')
        backup = next(self.backup.glob('*/*'))
        backup.write_bytes(b'changed')
        with self.assertRaises(ValueError):
            self.step('stage')
        with self.assertRaises(ValueError):
            self.step('status')
        self.assertTrue(self.movie.exists())

    def test_later_undo_requires_fresh_grant_and_matching_forward_evidence(self):
        for action in ('prepare', 'stage', 'adopt', 'verify', 'release'):
            self.step(action)
        later = self.grant['expiresAtMs'] + 1000
        with patch('time.time_ns', return_value=later * 1000000):
            with self.assertRaises(InventoryHold):
                self.step('verify')
            interval = dict(startsAtMs=later - 1, expiresAtMs=later + 600000)
            authority = (
                json.loads(self.fence.read_bytes())
                | interval
                | dict(observationDigest='4' * 64)
            )
            path, sha = self.document(authority)
            self.grant.update(
                direction='undo', fence=dict(path=str(path), sha256=sha), **interval
            )
            with self.assertRaises(ValueError):
                self.step('lockUndo', grant=self.grant | dict(digest='5' * 64))
            for action in ('lockUndo', 'undo', 'verifyUndo', 'finishUndo'):
                self.step(action)
        self.assertTrue(self.movie.exists())

    def renew_undo(self, later, proof):
        interval = dict(startsAtMs=later - 1, expiresAtMs=later + 600000)
        fence = json.loads(self.fence.read_bytes()) | interval
        path, sha = self.document(fence | dict(observationDigest=proof))
        self.grant.update(
            direction='undo',
            fence=dict(path=str(path), sha256=sha),
            recoveryHash=proof,
            **interval,
        )
        return sha

    def test_missing_prepare_can_reverse_inspect_without_opening_stores(self):
        self.assertEqual(self.step('inspect')['inventory'], self.inventory)
        later = self.grant['expiresAtMs'] + 1000
        with patch('time.time_ns', return_value=later * 1000000):
            sha = self.renew_undo(later, '5' * 64)
            inventory = self.step('inspect')['inventory']
            self.assertEqual(inventory['runtime']['fenceDigest'], sha)
            self.assertEqual(inventory['runtime']['basisDigest'], self.manifest)
            self.assertEqual(inventory['runtime']['startsAtMs'], later - 1)
            self.assertEqual(inventory['files'], self.inventory['files'])
            self.assertEqual(self.step('status'), dict(prepared=False, pending=False))
            with self.assertRaises(ValueError):
                self.step('lockUndo')
            self.assertFalse(any(self.state.iterdir()))
            self.assertFalse((self.config / custody.CONTROL).exists())
            self.movie.write_bytes(b'changed-before-undo')
            with self.assertRaises(ValueError):
                self.step('inspect')

    def test_undo_rehearsal_rotates_proof_for_the_same_campaign_and_lease(self):
        self.step('prepare')
        with self.assertRaises(ValueError):
            self.step('stage', grant=self.grant | dict(recoveryHash='2' * 64))
        self.step('stage')
        self.step('adopt')
        self.grant.update(direction='undo', recoveryHash='3' * 64)
        locked = self.step('lockUndo')
        later = self.grant['expiresAtMs'] + 1000
        with (
            patch('time.time_ns', return_value=later * 1000000),
            patch('time.time', return_value=later / 1000),
        ):
            sha = self.renew_undo(later, '4' * 64)
            current = self.step('inspect')['inventory']
            self.assertEqual(current['runtime']['fenceDigest'], sha)
            self.assertEqual(current['runtime']['basisDigest'], self.manifest)
            with self.assertRaises(ValueError):
                self.step(
                    'inspect',
                    grant=self.grant | dict(target=self.target | dict(epoch='other')),
                )
            self.assertEqual(self.step('lockUndo'), locked)
            for action in ('undo', 'verifyUndo', 'finishUndo'):
                self.step(action)
            self.assertEqual(self.step('inspect')['inventory']['managed'], [])
        grants = [load(path) for path in self.state.glob('grant-*')]
        self.assertEqual(
            {row['recoveryHash'] for row in grants}, {'c' * 64, '3' * 64, '4' * 64}
        )
        self.assertEqual(
            {row['pin']['forwardRecoveryHash'] for row in grants}, {'c' * 64}
        )
        for path, (inode, body) in self.originals.items():
            self.assertEqual((path.stat().st_ino, path.read_bytes()), (inode, body))

    def test_undo_requires_durable_scope_after_interrupted_custody_creation(self):
        self.step('prepare')
        fsync = os.fsync

        def fail(fd):
            if any(self.depot.iterdir()) and os.path.samestat(
                os.fstat(fd), self.depot.stat()
            ):
                raise OSError('custody directory sync failed')
            fsync(fd)

        with patch.object(os, 'fsync', fail):
            with self.assertRaisesRegex(OSError, 'custody directory sync failed'):
                self.step('stage')
            (folder,) = self.depot.iterdir()
            identity = folder.stat()
            self.grant['direction'] = 'undo'
            self.step('lockUndo')
            with self.assertRaisesRegex(OSError, 'custody directory sync failed'):
                self.step('undo')
            self.assertFalse(any((self.config / custody.CONTROL).glob('*.undo')))
        for action in ('undo', 'verifyUndo', 'finishUndo'):
            self.step(action)
        self.assertTrue(os.path.samestat(identity, folder.stat()))
        self.assertEqual(custody.catalog(self.root, self.config), {})
        for path, (inode, data) in self.originals.items():
            self.assertEqual((path.stat().st_ino, path.read_bytes()), (inode, data))

    def test_interrupted_custody_copy_has_separate_non_serving_evidence(self):
        self.step('prepare')
        self.step('stage')

        transfer = EffectIO.transfer

        def fail(io, source, size, write):
            if write.__name__ == 'update':
                return transfer(io, source, size, write)
            write(source.read(1))
            raise InterruptedError

        with (
            patch.object(EffectIO, 'transfer', fail),
            self.assertRaises(InterruptedError),
        ):
            self.step('adopt')
        (partial,) = self.depot.glob('*/partial-*')
        self.assertTrue(self.movie.exists())
        fsync = os.fsync

        def refuse_partial(fd):
            if os.path.samestat(os.fstat(fd), partial.stat()):
                raise OSError('partial custody sync failed')
            fsync(fd)

        with (
            patch.object(os, 'fsync', refuse_partial),
            self.assertRaisesRegex(OSError, 'partial custody sync failed'),
        ):
            self.step('adopt')
        self.assertTrue(self.movie.exists())
        self.assertFalse(any((self.config / custody.CONTROL).glob('*.apply')))
        self.step('adopt')
        self.assertEqual(len(partial.read_bytes()), 1)
        self.assertIn(
            str(partial.relative_to(self.root)), custody.catalog(self.root, self.config)
        )
        self.step('verify')
        self.grant['direction'] = 'undo'
        self.step('lockUndo')
        self.step('undo')
        self.assertEqual(len(partial.read_bytes()), 1)
        self.assertIn(
            str(partial.relative_to(self.root)), custody.catalog(self.root, self.config)
        )

    def test_two_episodes_under_an_existing_show_use_independent_slots_and_undo(self):
        from sync.creator_episode import reserve_episode

        first = reserve_episode(
            dataset='default',
            upload_id='OldUpload_1',
            metadata=self.metadata | dict(id='OldUpload_1', upload_date='20251230'),
            extension='mkv',
            expected_channel_id=CREATOR,
        )
        show = self.root / first.show_nfo_path
        show.parent.mkdir(parents=True)
        show.write_bytes(first.show_nfo())
        key = 'OtherKey_12'
        path = self.movie.with_name(f'Two [{key}].mkv')
        path.write_bytes(b'movie')
        metadata = self.metadata | dict(id=key, title='Two')
        relative = str(path.relative_to(self.root))
        Media.objects.bulk_create(
            [
                Media(
                    source=self.item.source,
                    key=key,
                    media_file=relative,
                    downloaded=True,
                    downloaded_filesize=5,
                    metadata=json.dumps(metadata),
                )
            ]
        )
        self.new_directory()
        self.grant['export'] = dict(
            directory=str(self.output), sha256=self.scan()['manifestDigest']
        )
        data = load_export(self.output, self.grant['export']['sha256'])
        files = [r for r in data['files'] if r['relativePath'] == relative]
        media = [r for r in data['media'] if r['uploadId'] == key]
        destination = (
            f'video/creator-{CREATOR}/Season 2026/s2026e010102 - Two [{key}].mkv'
        )
        second = dict(
            uploadId=key,
            creatorId=CREATOR,
            selected=relative,
            destination=destination,
            metadata=metadata,
            originals=[original(r) for r in files],
            occurrences=[
                dict(mediaId=r['mediaId'], sourceId=r['sourceId']) for r in media
            ],
            priorHash=fingerprint([files, media, [], [], []]),
        )
        self.grant.update(items=[self.selected, second], maxUploads=2)
        for action in ('prepare', 'stage'):
            for item in self.grant['items']:
                self.step(action, item=item)
        for item in self.grant['items']:
            self.step('adopt', item=item)
            self.step('verify', item=item)
        self.assertEqual(len(self.step('inspect')['inventory']['managed']), 2)
        for item in self.grant['items']:
            self.step('release', item=item)
        self.grant['direction'] = 'undo'
        for item in reversed(self.grant['items']):
            self.step('lockUndo', item=item)
        for item in reversed(self.grant['items']):
            self.step('undo', item=item)
            self.step('verifyUndo', item=item)
        for item in reversed(self.grant['items']):
            self.step('finishUndo', item=item)
        self.assertEqual(show.read_bytes(), first.show_nfo())
        self.assertTrue(self.movie.exists() and path.exists())
        self.assertEqual(self.step('inspect')['inventory']['managed'], [])

    def test_fresh_undo_can_shorten_open_apply_but_cannot_reopen_forward_work(self):
        self.step('prepare')
        self.step('stage')
        forward = dict(self.grant)
        self.grant.update(
            direction='undo', expiresAtMs=self.grant['expiresAtMs'] - 100000
        )
        self.step('lockUndo')
        with self.assertRaises(ValueError):
            self.step('adopt', grant=forward)
        for action in ('undo', 'verifyUndo', 'finishUndo'):
            self.step(action)
        self.assertTrue(self.movie.exists())
