"""Offline registration custody. No real server, credentials or provider."""

import json
from datetime import timedelta
from importlib import import_module
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.apps import apps
from django.core.management import CommandError, call_command
from django.db import DatabaseError, connection
from django.db.migrations.exceptions import IrreversibleError
from django.utils import timezone
from huey import MemoryHuey

from sync.choices import MediaServerType
from sync.models import MediaServer

from .. import plex_registration, readiness, runtime_checks
from ..models import PlexRegistrationArchive
from .base import BridgeTransactionTestCase, env_override

HOLDS = {
    'MEDIANEST_WORKERS_HELD': 'true',
    'MEDIANEST_CLEANUP_HOLD': 'true',
    'MEDIANEST_PLEX_SCAN_HOLD': 'true',
    'MEDIANEST_BRIDGE_READ_ONLY': 'true',
    'MEDIANEST_BRIDGE_YOUTUBE_PROBE_ENABLED': 'false',
}


class RegistrationTest(BridgeTransactionTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(env_override(**HOLDS))
        self.enterContext(self.settings(DEBUG=False))
        self.queue = MemoryHuey()
        self.enterContext(
            patch.object(runtime_checks, 'get_queue', return_value=self.queue)
        )
        self.enterContext(
            patch.object(readiness, '_s6_root_present', return_value=False)
        )
        self.http = self.enterContext(patch('sync.mediaservers.requests.get'))
        self.addCleanup(self.http.assert_not_called)
        self.server = MediaServer.objects.create(
            host='synthetic.invalid',
            port=32400,
            use_https=True,
            verify_https=False,
            options={
                'token': 'synthetic opaque text',
                'libraries': '1,2',
                'extra': {'enabled': True},
            },
        )
        self.original = MediaServer.objects.values().get()
        self.other = MediaServer.objects.create(
            host='other.invalid',
            port=8096,
            server_type=MediaServerType.JELLYFIN,
        )
        self.operation = str(uuid4())
        self.restore_id = str(uuid4())
        self.target = self.call('status')['current']

    def call(self, action, *args, output=None):
        out = output if output is not None else StringIO()
        err = StringIO()
        try:
            call_command(
                'medianest_plex_registration', action, *args, stdout=out, stderr=err
            )
        finally:
            for text in (out.getvalue(), err.getvalue()):
                for private in (
                    'synthetic.invalid',
                    'synthetic opaque text',
                    'libraries',
                    'options',
                    'host',
                    'token',
                ):
                    self.assertNotIn(private, text)
        return json.loads(out.getvalue())

    def change(self, action='isolate', *, output=None, omit=(), **overrides):
        scope = {
            'server-id': self.target['serverId'],
            'fingerprint': self.target['fingerprint'],
            'operation-id': self.operation,
            'expires-at': (timezone.now() + timedelta(minutes=10)).isoformat(),
        }
        if action == 'restore':
            scope['restore-id'] = self.restore_id
        scope.update(overrides)
        args = [f'--{k}={v}' for k, v in scope.items() if k not in omit]
        args.extend(
            f'--{key}' for key in ('writers-drained', 'execute') if key not in omit
        )
        return self.call(action, *args, output=output)

    def assert_restored(self):
        self.assertEqual(
            MediaServer.objects.values().get(pk=self.server.pk), self.original
        )
        self.assertTrue(MediaServer.objects.filter(pk=self.other.pk).exists())
        self.assertEqual(readiness.check_plex()['status'], 'unknown')

    def test_round_trip_preserves_every_field_and_rejects_stale_operations(self):
        self.assert_restored()
        first = self.change()
        self.assertEqual(first['registeredPlexServers'], 0)
        self.assertEqual(first['archive']['state'], 'isolated')
        self.assertEqual(readiness.check_plex()['status'], 'not_configured')
        self.assertTrue(MediaServer.objects.filter(pk=self.other.pk).exists())
        self.assertEqual(self.call('status', '--operation-id', self.operation), first)
        self.assertEqual(self.change(), first)
        archive = PlexRegistrationArchive.objects.get()
        self.assertEqual(archive.registration, self.original)
        restored = self.change('restore')
        self.assert_restored()
        self.assertEqual(self.change('restore'), restored)
        self.assertEqual(restored['archive']['restoreId'], self.restore_id)
        self.assertEqual(restored['archive']['state'], 'restored')
        self.assertEqual(restored['current'], self.target)
        self.assertEqual(
            self.call('status', '--operation-id', self.operation), restored
        )
        with self.assertRaises(CommandError):
            self.change()
        with self.assertRaises(CommandError):
            self.change('restore', **{'restore-id': str(uuid4())})
        archive.refresh_from_db()
        self.assertEqual(archive.registration, self.original)
        self.assertIsNotNone(archive.restored_at)
        self.assert_restored()

    def test_ambiguous_response_after_commit_uses_same_ids(self):
        class LostReply(StringIO):
            def write(self, text):
                raise BrokenPipeError

        for action, expected in (('isolate', 0), ('restore', 1)):
            with self.assertRaises(BrokenPipeError):
                self.change(action, output=LostReply())
            status = self.call('status', '--operation-id', self.operation)
            self.assertEqual(status['registeredPlexServers'], expected)
            self.assertEqual(self.change(action), status)
        self.assert_restored()
        self.assertEqual(PlexRegistrationArchive.objects.count(), 1)

    def test_post_effect_failure_rolls_back_both_directions_and_redacts_errors(self):
        with (
            patch.object(
                plex_registration,
                '_status',
                side_effect=DatabaseError('synthetic opaque text'),
            ),
            self.assertRaises(CommandError) as error,
        ):
            self.change()
        self.assertNotIn('synthetic opaque text', str(error.exception))
        self.assertFalse(PlexRegistrationArchive.objects.exists())
        self.assert_restored()
        first = self.change()
        with (
            patch.object(
                plex_registration,
                'check_stopped',
                side_effect=[None, CommandError('scan appeared')],
            ),
            self.assertRaisesRegex(CommandError, 'scan appeared'),
        ):
            self.change('restore')
        self.assertEqual(self.call('status'), first)
        self.assertEqual(readiness.check_plex()['status'], 'not_configured')
        self.change('restore')
        self.assert_restored()

    def test_holds_exact_target_scope_and_expiry_required(self):
        for name in HOLDS:
            with (
                self.subTest(name=name),
                env_override(**{name: None}),
                self.assertRaises(CommandError),
            ):
                self.change()
        with self.settings(DEBUG=True), self.assertRaises(CommandError):
            self.change()
        for key in (
            'writers-drained',
            'execute',
            'operation-id',
            'server-id',
            'expires-at',
            'fingerprint',
        ):
            with self.subTest(missing=key), self.assertRaises(CommandError):
                self.change(omit=(key,))
        for key, value in (
            ('expires-at', '2000-01-01T00:00:00Z'),
            ('expires-at', '2040-01-01'),
            ('server-id', self.other.pk),
            ('fingerprint', 'invalid'),
            ('restore-id', str(uuid4())),
        ):
            with self.subTest(wrong=key), self.assertRaises(CommandError):
                self.change(**{key: value})
        self.assert_restored()
        self.assertFalse(PlexRegistrationArchive.objects.exists())

    def test_scan_or_unknown_supervisor_state_stops_before_move(self):
        for name in ('pending', 'scheduled'):
            with (
                patch.object(
                    self.queue,
                    name,
                    return_value=[SimpleNamespace(name='rescan_media_server')],
                ),
                self.assertRaisesRegex(CommandError, 'rescan'),
            ):
                self.change()
        with (
            patch.object(readiness, '_s6_root_present', return_value=True),
            patch.object(readiness, '_s6_path_pid', return_value=None),
            self.assertRaisesRegex(CommandError, 'unknown'),
        ):
            self.change()
        self.assert_restored()
        self.assertFalse(PlexRegistrationArchive.objects.exists())

    def test_registration_drift_or_multiple_servers_do_not_move(self):
        self.server.options['libraries'] = '3'
        self.server.save()
        with self.assertRaises(CommandError):
            self.change()
        self.target = self.call('status')['current']
        MediaServer.objects.create(host='additional.invalid', port=32400)
        with self.assertRaises(CommandError):
            self.change()
        self.assertEqual(self.call('status')['registeredPlexServers'], 2)
        self.assertFalse(PlexRegistrationArchive.objects.exists())

    def test_restore_requires_exact_archive_and_free_slot(self):
        first = self.change()
        for args in (
            {'restore-id': self.operation},
            {'operation-id': str(uuid4())},
            {'fingerprint': 'changed'},
            {'server-id': self.other.pk},
        ):
            with self.assertRaises(CommandError):
                self.change('restore', **args)
        MediaServer.objects.create(
            pk=self.server.pk,
            host='collision.invalid',
            port=3000,
            server_type=MediaServerType.JELLYFIN,
        )
        with self.assertRaisesRegex(CommandError, 'occupied'):
            self.change('restore')
        self.assertEqual(self.call('status'), first)
        self.assertTrue(
            MediaServer.objects.filter(
                pk=self.server.pk, host='collision.invalid'
            ).exists()
        )

    def test_archive_tampering_refuses_restore_and_preserves_evidence(self):
        self.change()
        PlexRegistrationArchive.objects.update(
            registration={**self.original, 'port': 3000}
        )
        with self.assertRaisesRegex(CommandError, 'Archive verification failed'):
            self.change('restore')
        self.assertEqual(
            PlexRegistrationArchive.objects.get().registration['port'], 3000
        )
        self.assertEqual(readiness.check_plex()['status'], 'not_configured')

    def test_even_restored_archives_block_schema_rollback(self):
        migration = import_module(
            'medianest_bridge.migrations.0006_plex_registration_archive'
        )
        editor = SimpleNamespace(connection=connection)
        migration.protect_archive(apps, editor)
        self.change()
        self.change('restore')
        with self.assertRaises(IrreversibleError):
            migration.protect_archive(apps, editor)
        self.assert_restored()
