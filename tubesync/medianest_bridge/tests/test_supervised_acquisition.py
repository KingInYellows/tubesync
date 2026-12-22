"""One approved transfer and an exact file reuse with the general queue held."""

from datetime import timedelta
from io import StringIO
from json import loads
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.core.management import CommandError, call_command
from django.utils import timezone
from huey import MemoryHuey

from sync.choices import MediaServerType
from sync.management.commands import medianest_acquire_one as command
from common.models import TaskHistory
from sync.models import Media, MediaServer
from ..models import ManagedUpload
from .base import env_override
from .test_acquisition import AcquisitionCase, item


class SupervisedAcquisitionTest(AcquisitionCase):
    def setUp(self):
        super().setUp()
        self.enterContext(
            env_override(
                MEDIANEST_WORKERS_HELD='true',
                MEDIANEST_CLEANUP_HOLD='true',
                MEDIANEST_PLEX_SCAN_HOLD='true',
                MEDIANEST_BRIDGE_YOUTUBE_PROBE_ENABLED='false',
            )
        )
        self.queue = MemoryHuey()
        self.enterContext(
            patch('medianest_bridge.runtime_checks.get_queue', return_value=self.queue)
        )
        self.enterContext(
            patch.object(command.readiness, '_s6_root_present', return_value=False)
        )
        self.wait = self.enterContext(patch.object(command.tasks, 'wait_for_errors'))
        self.enterContext(patch.object(Media, 'get_format_str', return_value='best'))
        self.first = item()

    def run_one(self, media=None, *, mode=None, **overrides):
        media = media or self.first
        arguments = {
            'source-id': str(media.source_id),
            'media-id': str(media.pk),
            'upload-id': media.key,
            'creator-id': 'UC' + 'A' * 22,
            'policy-version': '1',
            'sponsor-block': 'on',
            'expires-at': (timezone.now() + timedelta(minutes=10)).isoformat(),
            **overrides,
        }
        flags = mode if mode is not None else ['--new']
        output = StringIO()
        call_command(
            'medianest_acquire_one',
            '--writers-drained',
            '--execute',
            *flags,
            *(f'--{key}={val}' for key, val in arguments.items()),
            stdout=output,
        )
        return loads(output.getvalue())

    def test_new_one_reuse_and_lost_reply_reconciliation(self):
        other = item(direct=True)
        unrelated = item(key='Unrelated00')
        with (
            patch.object(command.tasks, 'schedule_media_servers_update') as scan,
            patch.object(TaskHistory, 'schedule') as queued,
        ):
            result = self.run_one()
            self.assertEqual(result['references'], 1)
            with self.assertRaises(CommandError):
                self.run_one()
            target = ['--file-id', result['fileId'], '--generation', '1']
            for _ in range(2):
                receipt = self.run_one(other, mode=target)
                self.assertEqual(receipt['sha256'], result['sha256'])
                self.assertEqual(receipt['references'], 2)
                self.assertEqual(receipt['fileId'], result['fileId'])
            self.wait.assert_called()
            self.transfer.assert_called_once()
            scan.assert_not_called()
            queued.assert_not_called()
            self.assertEqual(len(self.final()), 1)
            self.assertFalse(
                ManagedUpload.objects.filter(upload_id=unrelated.key).exists()
            )

    def test_flags_registration_and_queued_rescans_fail_closed(self):
        for name in (
            'MEDIANEST_WORKERS_HELD',
            'MEDIANEST_CLEANUP_HOLD',
            'MEDIANEST_PLEX_SCAN_HOLD',
            'MEDIANEST_BRIDGE_YOUTUBE_PROBE_ENABLED',
            'MEDIANEST_BRIDGE_READ_ONLY',
            'MEDIANEST_SINGLE_COPY',
        ):
            with (
                self.subTest(name=name),
                env_override(**{name: None}),
                self.assertRaises(CommandError),
            ):
                self.run_one()
        with (
            patch.object(
                self.queue,
                'scheduled',
                return_value=[SimpleNamespace(name='rescan_media_server')],
            ),
            self.assertRaisesRegex(CommandError, 'rescan'),
        ):
            self.run_one()
        MediaServer.objects.create(
            server_type=MediaServerType.PLEX, host='plex.invalid', port=32400
        )
        with self.assertRaisesRegex(CommandError, 'zero registered'):
            self.run_one()
        self.transfer.assert_not_called()
        self.assertFalse(ManagedUpload.objects.exists())

    def test_wrong_scope_or_expired_operation_cannot_transfer(self):
        for field, value in (
            ('source-id', str(uuid4())),
            ('media-id', str(uuid4())),
            ('creator-id', 'UC' + 'B' * 22),
            ('upload-id', self.first.key.swapcase()),
            ('expires-at', '2001-01-01T00:00:00Z'),
            ('expires-at', '2038-01-01'),
            ('policy-version', '2'),
            ('sponsor-block', 'off'),
        ):
            with self.subTest(field=field), self.assertRaises(CommandError):
                self.run_one(**{field: value})
        with self.assertRaises(CommandError):
            self.run_one(mode=['--file-id', str(uuid4()), '--generation', '1'])
        self.transfer.assert_not_called()
        self.assertFalse(ManagedUpload.objects.exists())

    def test_unreadable_dynamic_workers_cannot_pass_the_drain_check(self):
        with (
            patch.object(command.readiness, '_s6_root_present', return_value=True),
            patch.object(command.readiness, '_s6_path_pid', return_value=-1),
            patch.object(command.readiness, '_s6_path_wanted_up', return_value=False),
            patch('os.listdir', side_effect=PermissionError),
            self.assertRaisesMessage(CommandError, 'inspect consumer'),
        ):
            command.check_stopped()

    def test_stopped_consumer_bundle_does_not_hide_dynamic_workers(self):
        root = command.readiness.DJANGO_TASKS_DEFAULT_INSTANCES_DIR
        for active in (f'{root}/3', '/run/service/django-tasks-default'):
            with (
                self.subTest(active=active),
                patch.object(command.readiness, '_s6_root_present', return_value=True),
                patch.object(
                    command.readiness,
                    '_s6_path_pid',
                    side_effect=lambda path, pid_path=active: (
                        42 if path == pid_path else -1
                    ),
                ),
                patch.object(command.readiness, '_s6_path_wanted_up', return_value=False),
                patch('os.listdir', return_value=['3']),
                self.assertRaisesMessage(CommandError, 'active'),
            ):
                command.check_stopped()

    def test_approval_checked_after_pacing_and_before_each_request(self):
        def invalidate(*args, **kwargs):
            MediaServer.objects.create(
                server_type=MediaServerType.PLEX, host='plex.invalid', port=32400
            )

        self.wait.side_effect = invalidate
        with self.assertRaisesRegex(CommandError, 'zero registered'):
            self.run_one()
        self.transfer.assert_not_called()
        self.assertFalse(ManagedUpload.objects.exists())

    def test_recheck_stops_captions_after_video_without_queuing(self):
        media = item(
            'MoreVideo01', write_subtitles=True, sub_langs='en', auto_subtitles=False
        )

        def finish(*args):
            MediaServer.objects.create(
                server_type=MediaServerType.PLEX, host='plex.invalid', port=32400
            )
            return self.write(*args)

        self.transfer.side_effect = finish
        with (
            patch.object(command.captions, 'fetch_track') as fetch,
            patch.object(TaskHistory, 'schedule') as queue,
            self.assertRaisesRegex(CommandError, 'zero registered'),
        ):
            self.run_one(media)
        self.transfer.assert_called_once()
        fetch.assert_not_called()
        queue.assert_not_called()
        self.assertEqual(len(self.final()), 1)
        self.assertEqual(ManagedUpload.objects.get().state, 'complete')
