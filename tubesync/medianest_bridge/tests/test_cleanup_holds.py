"""Contain stale and fresh cleanup before and after protection."""

import os
import sqlite3
from contextlib import closing
import subprocess
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import uuid4

from django.core.management import CommandError, call_command
from django.db.models.deletion import ProtectedError
from django.test import SimpleTestCase
from django.utils import timezone

from common.huey import SqliteStorage, h_q_reset_tasks
from common.utils import sqlite_init_command
from sync import tasks
from sync.models import Media, Source
from sync.source_delete import prepare_source_for_deletion
from sync.utils import delete_file, write_text_file

from .. import deletion, video_files, videolist
from ..models import VideoFileRemoval
from .base import BridgeTransactionTestCase, env_override
from .test_delete_sources import CAPS_URL, folder_url, source_url, temp_download_root
from .test_ownership import occurrence
from .test_runtime_holds import S6
from .test_videolists import video_url


MAINTENANCE_HOLDS = (
    {'MEDIANEST_CLEANUP_HOLD': 'true', 'MEDIANEST_WORKERS_HELD': 'false'},
    {'MEDIANEST_CLEANUP_HOLD': 'false', 'MEDIANEST_WORKERS_HELD': 'true'},
)


class SqliteMaintenanceTest(SimpleTestCase):
    def test_django_open_preserves_free_pages_and_database_bytes(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        path = root / 'db.sqlite3'
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('PRAGMA auto_vacuum = INCREMENTAL')
            db.execute('CREATE TABLE t (payload BLOB)')
            db.execute('INSERT INTO t VALUES (zeroblob(131072))')
            db.execute("UPDATE t SET payload = x'42'")
            self.assertGreater(db.execute('PRAGMA freelist_count').fetchone()[0], 0)
        original = path.read_bytes()
        for flags in MAINTENANCE_HOLDS:
            for mode in ('TRUNCATE', 'DELETE'):
                with self.subTest(flags=flags, mode=mode), env_override(**flags):
                    command = sqlite_init_command(mode)
                    with closing(sqlite3.connect(path)) as db:
                        db.executescript(command)
                        rows = db.execute('SELECT * FROM t').fetchall()
                        self.assertEqual(rows, [(b'B',)])
                    self.assertTrue(path.read_bytes() == original, 'changed pages')
                    self.assertNotIn('vacuum', command.lower())
                    self.assertIn(f'PRAGMA journal_mode = {mode};', command)

    def test_queue_open_skips_reclamation_and_preserves_existing_work(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        path = root / 'queue.db'
        with (
            env_override(
                MEDIANEST_WORKERS_HELD='false', MEDIANEST_CLEANUP_HOLD='false'
            ),
            closing(SqliteStorage(filename=str(path))) as queue,
        ):
            queue.enqueue(b'pending')
            queue.put_data('key', b'result', is_result=True)
        original = path.read_bytes()
        connect = sqlite3.connect

        def traced_connect(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        for flags in MAINTENANCE_HOLDS:
            with self.subTest(flags=flags), env_override(**flags):
                statements = []
                with (
                    patch.object(sqlite3, 'connect', traced_connect),
                    closing(SqliteStorage(filename=str(path))) as queue,
                ):
                    self.assertEqual(queue.enqueued_items(), [b'pending'])
                    self.assertEqual(queue.peek_data('key'), b'result')
                self.assertTrue(statements)
                self.assertFalse(any('vacuum' in s.lower() for s in statements))
                self.assertFalse(any('wal_checkpoint' in s.lower() for s in statements))
                self.assertTrue(path.read_bytes() == original, 'held queue changed')


class CleanupHoldTest(BridgeTransactionTestCase):
    def setUp(self):
        super().setUp()
        cache = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(self.settings(MEDIA_ROOT=cache))
        self.root = self.enterContext(temp_download_root())
        self.enable_bridge(
            MEDIANEST_BRIDGE_READ_ONLY='false', MEDIANEST_CLEANUP_HOLD='true'
        )
        self.item = occurrence(
            direct=True, delete_removed_media=True, delete_files_on_disk=True
        )
        self.source = self.item.source
        self.folder = Path(self.source.directory_path)
        self.folder.mkdir(parents=True)
        self.video = self.folder / 'original.mkv'
        self.thumb = cache / 'thumbs/entry.jpg'
        self.thumb.parent.mkdir(parents=True)
        self.files = [
            self.video,
            self.video.with_suffix('.en.vtt'),
            self.video.with_suffix('.nfo'),
            self.video.with_suffix('.jpg'),
            self.folder / '.to_be_removed',
            self.thumb,
        ]
        for path in self.files:
            path.write_bytes(path.name.encode())
        Media.objects.filter(pk=self.item.pk).update(
            media_file=str(self.video.relative_to(self.root)),
            thumb='thumbs/entry.jpg',
            download_date=timezone.now(),
            downloaded=True,
        )
        self.item.refresh_from_db()
        self.identities = self.snapshot()

    def snapshot(self):
        return [
            (p.stat().st_ino, p.stat().st_ctime_ns, p.read_bytes()) for p in self.files
        ]

    def assert_preserved(self):
        self.assertEqual(self.snapshot(), self.identities)
        self.assertTrue(Media.objects.filter(pk=self.item.pk, downloaded=True).exists())
        self.assertTrue(Source.objects.filter(pk=self.source.pk).exists())

    def test_api_and_native_actions_refuse_without_starting_work(self):
        caps = self.client.get(CAPS_URL, **self.auth_header()).json()
        self.assertFalse(caps['deleteSource'])
        self.assertFalse(caps['deleteSourceFiles'])
        for url in (
            source_url(self.source.pk),
            folder_url(self.source.key),
            video_url(self.source.pk, self.item.key),
        ):
            for value in ('true', 'false'):
                response = self.client.delete(
                    f'{url}?deleteFiles={value}', **self.auth_header()
                )
                self.assertEqual(response.status_code, 409)
                self.assertNotIn('X-MediaNest-File-Removal', response)
        for action in ('media-redownload', 'media-skip', 'media-thumb-redownload'):
            self.assertEqual(
                self.client.post(f'/{action}/{self.item.pk}').status_code, 409
            )
        with self.assertRaises(ValueError):
            prepare_source_for_deletion(self.source, delete_files=True)
        with self.assertRaises(ProtectedError):
            self.item.delete()
        with self.assertRaises(ProtectedError):
            Source.objects.filter(pk=self.source.pk).delete()
        with self.assertRaises(ValueError):
            self.item.thumb.delete(save=False)
        self.assertFalse(delete_file(self.video))
        with self.assertRaises(ValueError):
            write_text_file(self.video.with_suffix('.nfo'), 'replacement')
        self.assert_preserved()

    def test_periodic_cleanup_does_not_even_enqueue_under_hold(self):
        at = timezone.now().replace(minute=29)
        self.assertFalse(tasks._cleanup_due(at))
        with env_override(MEDIANEST_CLEANUP_HOLD='false'):
            self.assertTrue(tasks._cleanup_due(at))

    def test_delayed_tasks_do_not_modify_files_or_dispatch_retention(self):
        with (
            patch.object(tasks, 'create_cleanup_threads') as pruning,
            patch.object(tasks, 'schedule_media_servers_update') as rescan,
            patch.object(tasks, 'get_remote_image') as fetch,
        ):
            tasks.cleanup_huey_storage.func(None)
            tasks.delete_deleted_sources.call_local()
            tasks.cleanup_old_media.call_local()
            tasks.cleanup_removed_media.call_local(str(self.source.pk), [])
            tasks.delete_media.call_local(str(self.item.pk))
            tasks.rename_media.call_local(str(self.item.pk))
            tasks.rename_all_media_for_source.call_local(str(self.source.pk))
            tasks.upgrade_media.call_local(str(self.item.pk))
            tasks.download_media_thumbnails.call_local(str(self.item.pk))
            tasks.download_source_images.call_local(str(self.source.pk))
            tasks.download_media_image.call_local(
                str(self.item.pk), 'http://invalid.invalid', manual=True
            )
            for source_id in (self.source.pk, uuid4()):
                tasks.delete_all_media_for_source.call_local(
                    str(source_id), 'source', str(self.folder)
                )
            pruning.assert_not_called()
            rescan.assert_not_called()
            fetch.assert_not_called()
        self.assert_preserved()

    def test_pending_folder_and_video_removal_receipts_stay_intact(self):
        removal = VideoFileRemoval.objects.create(
            media_uuid=uuid4(),
            source_uuid=self.source.pk,
            video_id=self.item.key,
            video_path=str(self.video),
            files=[],
            directory_identity=None,
        )
        with self.assertRaises(video_files.FileRemovalUnconfirmed):
            video_files.replay_removal(
                self.source.pk, self.item.key, removal.media_uuid
            )
        with self.assertRaises(video_files.FileRemovalUnconfirmed):
            video_files.remove_and_verify_files(removal)
        with self.assertRaises(video_files.FileRemovalUnconfirmed):
            videolist.remove_video(self.source, self.item.key, delete_files=True)
        removal.refresh_from_db()
        self.assertFalse(removal.completed)
        storage = Mock()
        videolist._delete_cached_thumbnail(storage, self.item.pk)
        storage.delete.assert_not_called()
        with patch.object(deletion, '_pending_entries') as pending:
            deletion.recover_stale_pending()
            self.assertEqual(deletion.sweep_leftover_trash(), 0)
            pending.assert_not_called()
        with self.assertRaises(deletion.FolderRefused):
            deletion.delete_folders([self.folder])
        deletion._remove_tree(self.folder)
        self.assert_preserved()

    def test_cleanup_commands_and_task_resets_are_refused(self):
        for name in (
            'delete-source',
            'reset-tasks',
            'reset-metadata',
            'shrink-metadata',
            'medianest_plex_naming',
            'medianest_backfill_plex_sidecars',
        ):
            command = import_module(f'sync.management.commands.{name}').Command()
            with self.subTest(name=name), self.assertRaises(CommandError):
                command.handle(apply=True, dry_run=False)
        with self.assertRaises(CommandError):
            call_command('delete-source', source=str(self.source.pk))
        queue = Mock()
        with self.assertRaises(RuntimeError):
            h_q_reset_tasks(queue)
        queue.storage.flush_queue.assert_not_called()
        self.assert_preserved()

    def test_queue_reopen_preserves_work_and_rejects_legacy_schema(self):
        path = str(self.root / 'queue.sqlite3')
        queue = SqliteStorage(filename=path)
        queue.enqueue(b'queued')
        queue.put_data('key', b'result', is_result=True)
        queue.close()
        queue = SqliteStorage(filename=path)
        self.assertEqual(queue.enqueued_items(), [b'queued'])
        self.assertEqual(queue.peek_data('key'), b'result')
        queue.close()

        legacy = str(self.root / 'old.sqlite3')
        with closing(sqlite3.connect(legacy)) as db, db:
            db.execute('CREATE TABLE kv (value TEXT)')
            db.execute("INSERT INTO kv VALUES ('old')")
        with self.assertRaisesRegex(RuntimeError, 'schema change is held'):
            SqliteStorage(filename=legacy)
        with closing(sqlite3.connect(legacy)) as db:
            self.assertEqual(db.execute('SELECT * FROM kv').fetchall(), [('old',)])
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (0,))

    def test_syslog_hold_disables_rotation_on_start_and_stop(self):
        base = S6 / 's6-rc.d/hat-syslog-server'
        (self.root / 'hat').mkdir()
        (self.root / 'hat' / 'syslog.db').write_bytes(b'preserve')
        for script in ('run', 'finish'):
            content = (base / script).read_text().replace('cd /app', ':')
            for command in ('mkdir -p', 'chmod 0700', 'chown -R'):
                content = content.replace(command, ':')
            for flags in MAINTENANCE_HOLDS:
                result = subprocess.run(
                    ['bash', '-c', content.replace('s6-setuidgid', '/bin/echo')],
                    env={
                        'PATH': os.environ['PATH'],
                        **flags,
                        'TUBESYNC_SYSLOG_DB_ARCHIVE': (
                            'true' if script == 'run' else 'false'
                        ),
                        'XDG_STATE_HOME': str(self.root),
                    },
                    capture_output=True,
                    text=True,
                    check=True,
                )
                if script == 'run':
                    self.assertIn('--db-high-size 0 ', result.stdout)
                    self.assertNotIn('--db-enable-archive', result.stdout)
                else:
                    self.assertEqual(result.stdout, '')
