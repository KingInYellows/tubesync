from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import SimpleTestCase

from ..migration_barrier import Barrier, STATES, WRITERS


class MigrationBarrierTests(SimpleTestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / 'barrier.db'
        self.barrier = Barrier.seed(self.path)
        self.now = self.enterContext(
            patch('medianest_bridge.migration_barrier._now', return_value=100)
        )
        self.args = ('plan', 'AbCdEfGhI_1', ['media:1', 'source:1'], 500)

    def test_expiry_restart_reconcile_and_delayed_release(self):
        lease = self.barrier.acquire(*self.args)
        fresh = Barrier(self.path)
        self.assertEqual(fresh.acquire(*self.args), lease)
        self.assertEqual(fresh.check(*self.args), lease)
        self.now.return_value = 500
        with self.assertRaisesRegex(ValueError, 'expired'):
            fresh.check(*self.args)
        with self.assertRaisesRegex(ValueError, 'expired'):
            fresh.release(*self.args[:2], lease)
        with self.assertRaisesRegex(ValueError, 'conflict'):
            fresh.acquire('other', self.args[1], ['media:other'], 600)
        renewed = fresh.acquire(*self.args[:3], 600)
        self.assertNotEqual(lease, renewed)
        with self.assertRaisesRegex(ValueError, 'lost'):
            fresh.release(*self.args[:2], lease)
        fresh.release(*self.args[:2], renewed)
        fresh.release(*self.args[:2], renewed)
        reverse = self.barrier.acquire(*self.args[:3], 700)
        self.assertNotEqual(renewed, reverse)

    def test_direct_release_needs_an_explicit_nonempty_lease(self):
        self.barrier.acquire(*self.args)
        replacement = self.barrier.acquire(*self.args[:3], 600)
        with self.assertRaises(TypeError):
            self.barrier.release(*self.args[:2])
        for token in (None, '', ' '):
            with self.assertRaises(ValueError):
                self.barrier.release(*self.args[:2], token)
        self.barrier.check(*self.args[:3], 600, replacement)
        self.barrier.release(*self.args[:2], replacement)
        self.barrier.release(*self.args[:2], replacement)

    def test_recovery_after_multiple_expiries_ends_when_claim_is_dropped(self):
        original = self.barrier.acquire(*self.args)
        self.now.return_value = 500
        first = self.barrier.renew(*self.args[:3], 600, original)
        self.now.return_value = 600
        fresh = Barrier(self.path)
        second = fresh.renew(*self.args[:3], 700, original)
        self.assertNotEqual(first, second)
        self.assertEqual(fresh.renew(*self.args[:3], 700, original), second)
        fresh.release(*self.args[:2], second)
        replacement = fresh.acquire(*self.args[:3], 700)
        with self.assertRaisesRegex(ValueError, 'lease-lost'):
            fresh.renew(*self.args[:3], 700, original)
        fresh.check(*self.args[:3], 700, replacement)

    def test_fence_every_conflicting_writer_and_queue_state(self):
        for kind in sorted(WRITERS):
            with self.subTest(kind=kind):
                for state in sorted(STATES):
                    self.barrier.add_writer('job', kind, ['media:1'], state)
                    with self.assertRaisesRegex(ValueError, 'conflict'):
                        self.barrier.acquire(*self.args)
                self.barrier.drain('job')
                lease = self.barrier.acquire(*self.args)
                with self.assertRaisesRegex(ValueError, 'conflict'):
                    self.barrier.add_writer('other', kind, ['source:1'], 'queued')
                self.barrier.add_writer('other', kind, ['media:unrelated'], 'scheduled')
                self.barrier.drain('other')
                self.barrier.release(*self.args[:2], lease)

    def test_cleanup_requires_exact_post_migration_generation(self):
        lease = self.barrier.acquire(*self.args)
        with self.assertRaisesRegex(ValueError, 'not-claimed'):
            self.barrier.publish(*self.args[:2], lease, {'media:other': '1'})
        self.barrier.publish(*self.args[:2], lease, {'media:1': 'new'})
        self.barrier.release(*self.args[:2], lease)
        fresh = Barrier(self.path)
        for kind in ('removal-tombstone', 'source-cleanup', 'priorProviderFileTargets'):
            for receipt in (None, {'media:1': 'old'}):
                with self.assertRaisesRegex(ValueError, 'stale-generation'):
                    fresh.add_writer('late', kind, ['media:1'], 'queued', receipt)
        fresh.add_writer('normal', 'upload', ['media:1'], 'queued', {'media:1': 'new'})

    def test_simultaneous_claims_are_atomic_and_exact_case(self):
        def claim(plan):
            try:
                self.barrier.acquire(plan, *self.args[1:])
            except ValueError as error:
                self.assertEqual(str(error), 'writer-conflict')
                return False
            return True

        with ThreadPoolExecutor(2) as workers:
            self.assertEqual(sum(workers.map(claim, ['plan-a', 'plan-b'])), 1)
        self.barrier.acquire('plan-c', 'abCdEfGhI_1', ['media:2'], 500)

    def test_changed_scope_or_missing_database_is_not_permission(self):
        self.barrier.acquire(*self.args)
        with self.assertRaisesRegex(ValueError, 'changed'):
            self.barrier.acquire(*self.args[:2], ['media:1'], 501)
        with self.assertRaisesRegex(ValueError, 'changed'):
            self.barrier.check(*self.args[:3], 501)
        self.path.rename(self.path.with_suffix('.moved'))
        with self.assertRaisesRegex(ValueError, 'unavailable'):
            self.barrier.check(*self.args)

    def test_same_plan_can_share_source_until_both_uploads_finish(self):
        first = self.barrier.acquire(*self.args)
        with self.assertRaisesRegex(ValueError, 'conflict'):
            self.barrier.acquire('plan', 'other', ['media:1'], 500)
        second = self.barrier.acquire('plan', 'other', ['source:1', 'media:2'], 500)
        self.barrier.release(*self.args[:2], first)
        with self.assertRaisesRegex(ValueError, 'conflict'):
            self.barrier.acquire('foreign', 'third', ['source:1'], 500)
        with self.assertRaisesRegex(ValueError, 'conflict'):
            self.barrier.add_writer(
                'cleanup', 'source-cleanup', ['source:1'], 'running'
            )
        self.barrier.release('plan', 'other', second)
        self.barrier.add_writer('cleanup', 'source-cleanup', ['source:1'], 'running')

    def test_bare_resources_cannot_bypass_generation_checks(self):
        for key in ['uuid', 'unknown:uuid', 'source:', 'folder/a.mp4']:
            self.assertRaisesRegex(
                ValueError,
                'unscoped-resource',
                self.barrier.add_writer,
                'late',
                'rename',
                [key],
                'queued',
            )

    def test_restart_never_recreates_lost_or_replaced_barrier(self):
        self.barrier.acquire(*self.args)
        old = self.path.with_suffix('.old')
        self.path.rename(old)
        with self.assertRaisesRegex(ValueError, 'unavailable'):
            Barrier(self.path)
        self.assertFalse(self.path.exists())
        with self.assertRaisesRegex(ValueError, 'existing'):
            Barrier.seed(self.path)
        self.path.write_bytes(old.read_bytes())
        self.path.chmod(0o600)
        with self.assertRaisesRegex(ValueError, 'changed'):
            Barrier(self.path)
        old.replace(self.path)
        self.path.with_suffix('.identity').unlink()
        with self.assertRaisesRegex(ValueError, 'unavailable'):
            Barrier(self.path)

    def test_restart_rejects_in_place_database_replacement(self):
        self.barrier.acquire(*self.args)
        other = self.path.parent / 'other.db'
        Barrier.seed(other)
        self.path.write_bytes(other.read_bytes())
        with self.assertRaisesRegex(ValueError, 'changed'):
            Barrier(self.path)

    def test_only_same_plan_can_share_creator_metadata(self):
        show = 'path:creator-a/tvshow.nfo'
        a = self.barrier.acquire('plan', 'a', [show], 500)
        b = self.barrier.acquire('plan', 'b', [show], 500)
        self.barrier.release('plan', 'a', a)
        with self.assertRaisesRegex(ValueError, 'writer-conflict'):
            self.barrier.acquire('other', 'c', [show], 500)
        with self.assertRaisesRegex(ValueError, 'writer-conflict'):
            self.barrier.add_writer('late', 'delete', [show], 'queued')
        self.barrier.release('plan', 'b', b)
