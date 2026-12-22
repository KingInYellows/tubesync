"""Runtime controls without a live supervisor, provider or media server."""

import os
import runpy
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import SimpleTestCase
from huey.exceptions import CancelExecution

from common.huey import start_consumer
from medianest_bridge import readiness
from medianest_bridge.cleanup_hold import plex_scan_held, workers_held
from sync import tasks
from sync.choices import MediaServerType
from sync.mediaservers import MediaServerError
from sync.models import MediaServer

from .base import BridgeTestCase, env_override

APP = Path(__file__).resolve().parents[2]
ROOT = APP.parent / 'config/root'
S6 = ROOT / 'etc/s6-overlay'
NO_RESET = {
    'TUBESYNC_RESET_CONFIG_DIR': 'False',
    'TUBESYNC_RESET_DOWNLOAD_DIR': 'False',
}


class DownloadCacheStartupTest(SimpleTestCase):
    def test_unheld_import_prepares_the_legacy_cache(self):
        with TemporaryDirectory() as tmp:
            cache = Path(tmp) / 'cache'
            with (
                self.settings(YOUTUBE_DL_TEMPDIR=cache, YOUTUBE_DEFAULTS={}),
                env_override(MEDIANEST_CLEANUP_HOLD='false', MEDIANEST_WORKERS_HELD='false'),
            ):
                runpy.run_path(str(APP / 'sync/youtube.py'), run_name='sync._legacy')
            self.assertEqual((cache / '.ignore').read_bytes(), b'')

    def test_held_import_never_creates_or_touches_scratch(self):
        for flag in ('MEDIANEST_CLEANUP_HOLD', 'MEDIANEST_WORKERS_HELD'):
            with self.subTest(flag=flag), TemporaryDirectory() as tmp:
                cache = Path(tmp) / 'cache'
                marker = cache / '.ignore'
                with (
                    self.settings(YOUTUBE_DL_TEMPDIR=cache, YOUTUBE_DEFAULTS={}),
                    env_override(**{flag: 'true'}),
                ):
                    runpy.run_path(str(APP / 'sync/youtube.py'), run_name='sync._held')
                    self.assertFalse(cache.exists())
                    cache.mkdir()
                    target = Path(tmp) / 'original'
                    target.write_bytes(b'preserve this input')
                    marker.symlink_to(target)
                    before = target.stat()
                    runpy.run_path(str(APP / 'sync/youtube.py'), run_name='sync._held')
                    self.assertEqual(before.st_ctime_ns, target.stat().st_ctime_ns)
                    self.assertEqual(target.read_bytes(), b'preserve this input')


class StartupTest(SimpleTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.bundles = self.base / 'user-bundles.d'
        shutil.copytree(S6 / 'user-bundles.d', self.bundles)
        self.active = self.bundles / 'user/contents.d'
        self.script = (
            (ROOT / 'usr/local/bin/tubesync-init')
            .read_text()
            .replace('/etc/s6-overlay', str(self.base))
            .replace('exec /init', 'exec /bin/echo')
        )

    def start(self, **env):
        return subprocess.run(
            ['bash', '-c', self.script, 'tubesync-init', 'sentinel'],
            env={'PATH': os.environ['PATH'], **env},
            capture_output=True,
            text=True,
            check=False,
        )

    def test_legacy_start_and_restricted_restart(self):
        original = set(self.active.iterdir())
        self.assertEqual(self.start().stdout, 'sentinel\n')
        self.assertEqual(set(self.active.iterdir()), original)
        # Simulate both a first start and a restart in the same container layer.
        for flag in ('true', 'typo', ''):
            result = self.start(MEDIANEST_WORKERS_HELD=flag, **NO_RESET)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, 'sentinel\n')
            self.assertEqual(
                original - set(self.active.iterdir()),
                {self.active / n for n in ('huey-consumers', 'django-tasks-consumers')},
            )
            # Follow the actual s6 bundle and service dependencies to all roots.
            remaining = [p.name for p in self.active.iterdir()]
            visited = set()
            while remaining:
                name = remaining.pop()
                if name in visited:
                    continue
                visited.add(name)
                for directory in (
                    self.bundles / name / 'contents.d',
                    S6 / 's6-rc.d' / name / 'dependencies.d',
                ):
                    if directory.is_dir():
                        remaining.extend(p.name for p in directory.iterdir())
            self.assertIn('gunicorn', visited)
            self.assertFalse(visited.intersection(readiness.WORKER_SERVICE_NAMES))
        self.assertNotEqual(self.start().returncode, 0)

    def test_reset_or_ambiguous_state_stops_before_init(self):
        for env in (
            {'MEDIANEST_WORKERS_HELD': 'true'},
            {'MEDIANEST_CLEANUP_HOLD': 'true'},
        ):
            self.assertNotEqual(self.start(**env).returncode, 0)
        marker = self.active / 'huey-consumers'
        marker.write_text('unexpected')
        result = self.start(MEDIANEST_WORKERS_HELD='true', **NO_RESET)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, '')
        self.assertEqual(marker.read_text(), 'unexpected')

    def test_held_migration_script_uses_check_only(self):
        script = (S6 / 's6-rc.d/tubesync-migrations-init/run').read_text()
        result = subprocess.run(
            ['bash', '-c', script.replace('s6-setuidgid', '/bin/echo')],
            env={'MEDIANEST_WORKERS_HELD': 'true'},
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(
            result.stdout.strip(), 'app /usr/bin/python3 /app/manage.py migrate --check'
        )


class OperationHoldTest(BridgeTestCase):
    def test_strict_opt_out(self):
        for value in ('true', 'False', 'typo', '', 'false', None):
            with env_override(
                MEDIANEST_WORKERS_HELD=value, MEDIANEST_PLEX_SCAN_HOLD=value
            ):
                self.assertEqual(workers_held(), value not in ('false', None))
                self.assertEqual(plex_scan_held(), value not in ('false', None))

    def test_probe_requires_explicit_true_if_set(self):
        for value in ('true', 'TRUE', 'false', 'typo', ' true ', '', None):
            with env_override(MEDIANEST_BRIDGE_YOUTUBE_PROBE_ENABLED=value):
                self.assertEqual(
                    readiness._youtube_probe_enabled(), value in ('true', None)
                )

    def test_worker_commands_fail_before_django(self):
        with env_override(MEDIANEST_WORKERS_HELD='true'):
            for command in (
                'db_worker',
                'djangohuey',
                'run_huey',
                'reset-tasks',
                'stop-queue',
            ):
                with (
                    patch.object(sys, 'argv', ['manage.py', command]),
                    self.assertRaisesRegex(SystemExit, 'workers are held'),
                ):
                    runpy.run_path(str(APP / 'manage.py'), run_name='__main__')
            with patch('common.huey.subprocess.Popen') as launch:
                start_consumer('huey_network')
                launch.assert_not_called()

    def test_held_healthcheck_makes_one_local_request_only(self):
        for host, port in (('127.0.0.1', '8080'), ('127.0.0.5', '8901')):
            with self.subTest(host=host, port=port):
                self._check_held_bind(host, port)

    def _check_held_bind(self, host, port):
        with (
            patch.dict(
                os.environ,
                {
                    'MEDIANEST_WORKERS_HELD': 'true',
                    'LISTEN_HOST': host,
                    'LISTEN_PORT': port,
                },
            ),
            patch('requests.get') as get,
            patch('threading.Thread') as thread,
            patch('subprocess.Popen') as popen,
        ):
            get.return_value.status_code = 200
            with self.assertRaises(SystemExit) as result:
                runpy.run_path(str(APP / 'healthcheck.py'), run_name='__main__')
            self.assertEqual(result.exception.code, 0)
            get.assert_called_once()
            self.assertEqual(get.call_args.args[0], f'http://{host}:{port}/healthcheck')
            thread.assert_not_called()
            popen.assert_not_called()

    def test_held_readiness_exposes_unexpected_live_workers_and_skips_probe(self):
        with (
            env_override(MEDIANEST_WORKERS_HELD='true'),
            patch.object(readiness, '_s6_root_present', return_value=True),
            patch.object(
                readiness, '_worker_targets', return_value=[('job', '/run/service/job')]
            ),
            patch.object(readiness, '_s6_path_pid', return_value=123),
            patch.object(readiness, '_s6_service_wanted_up', return_value=True),
            patch.object(readiness, '_probe_youtube') as probe,
        ):
            workers = readiness.check_workers()
            self.assertEqual(workers['status'], 'unavailable')
            self.assertIn('1/1 positive PIDs', workers['detail'])
            self.assertEqual(readiness.check_queues()['status'], 'degraded')
            self.assertEqual(readiness.check_youtube()['status'], 'not_configured')
            probe.assert_not_called()

    def test_registered_plex_stays_registered_and_only_jellyfin_dispatches(self):
        plex = MediaServer.objects.create(
            host='plex.invalid',
            port=32400,
            server_type=MediaServerType.PLEX,
            options={'libraries': '1'},
        )
        other = MediaServer.objects.create(
            host='jellyfin.invalid',
            port=8096,
            server_type=MediaServerType.JELLYFIN,
        )
        with (
            env_override(MEDIANEST_PLEX_SCAN_HOLD='true'),
            patch('sync.mediaservers.requests.get') as get,
        ):
            with patch.object(tasks, 'rescan_media_server') as dispatch:
                tasks.schedule_media_servers_update()
                dispatch.assert_called_once()
                self.assertEqual(dispatch.call_args.args, (str(other.pk),))
            with self.assertRaises(CancelExecution) as cancelled:
                tasks.rescan_media_server.call_local(str(plex.pk))
            self.assertFalse(cancelled.exception.retry)
            with self.assertRaises(MediaServerError):
                plex.update()
            with self.assertRaises(MediaServerError):
                plex.handler.make_request()
            get.assert_not_called()
            response = self.client.post(f'/mediaserver-delete/{plex.pk}')
            self.assertEqual(response.status_code, 409)
            self.assertEqual(readiness.check_plex()['status'], 'unknown')
            self.assertEqual(MediaServer.objects.count(), 2)
        with patch.object(tasks, 'rescan_media_server') as dispatch:
            tasks.schedule_media_servers_update()
            self.assertEqual(dispatch.call_count, 2)

    def test_native_mutations_and_admin_blocked_but_bridge_health_works(self):
        self.enable_bridge(MEDIANEST_WORKERS_HELD='true')
        for url in (
            '/task/1/cancel',
            '/tasks-reset',
            '/admin/',
            '/source-sync-now/00000000-0000-0000-0000-000000000001',
        ):
            self.assertEqual(self.client.get(url).status_code, 409)
        self.assertEqual(self.client.post('/tasks-reset').status_code, 409)
        response = self.client.get(
            '/api/medianest/v1/health/live', **self.auth_header()
        )
        self.assertEqual(response.status_code, 200)
