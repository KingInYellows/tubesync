import os
from pathlib import Path
from django.conf import settings
from django.test import TestCase, Client
from .testutils import prevent_request_warnings
from .utils import (
    clean_filename,
    parse_database_connection_string,
    sqlite_init_command,
    sqlite_journal_mode,
    sqlite_timeout,
)
from .errors import DatabaseConnectionError


class ErrorPageTestCase(TestCase):
    @prevent_request_warnings
    def test_error_403(self):
        c = Client()
        response = c.get('/error403')
        self.assertEqual(response.status_code, 403)

    @prevent_request_warnings
    def test_error_404(self):
        c = Client()
        response = c.get('/error404')
        self.assertEqual(response.status_code, 404)

    @prevent_request_warnings
    def test_error_500(self):
        c = Client()
        response = c.get('/error500')
        self.assertEqual(response.status_code, 500)


class HealthcheckTestCase(TestCase):
    def test_healthcheck(self):
        c = Client()
        response = c.get('/healthcheck')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content.decode(), 'ok')


class CommonStaticTestCase(TestCase):
    def test_robots(self):
        response = self.client.get('/robots.txt')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content.decode(), settings.ROBOTS)

    def test_favicon(self):
        root = Path(settings.STATIC_ROOT)

        # /favicon.ico should be a redirect to the real icon somewhere in STATIC_FILES
        response = self.client.get('/favicon.ico')
        self.assertEqual(response.status_code, 302)
        # Given tests run with DEBUG=False calls to files in /static/ will fail, check
        # the file exists on disk in common/static/ manually
        url_sep = '/'
        url = response.url.removeprefix(url_sep)
        url_parts = url.split(url_sep)
        if url_parts[0] == root.name:
            del url_parts[0]
            root = root.parent
        root /= 'common'
        root /= 'static'
        favicon_real_path = root.joinpath(*url_parts)
        self.assertTrue(favicon_real_path.exists())


class UtilsTestCase(TestCase):
    def test_parse_database_connection_string(self):
        database_dict = parse_database_connection_string(
            'postgresql://tubesync:password@localhost:5432/tubesync')
        self.assertEqual(database_dict,
            {
                'DRIVER': 'postgresql',
                'ENGINE': 'django.db.backends.postgresql',
                'USER': 'tubesync',
                'PASSWORD': 'password',
                'HOST': 'localhost',
                'PORT': 5432,
                'NAME': 'tubesync',
                'CONN_HEALTH_CHECKS': True,
                'CONN_MAX_AGE': 0,
                'OPTIONS': dict(pool={
                    'max_size': 10,
                    'min_size': 3,
                    'num_workers': 2,
                    'timeout': 180,
                }),
            }
        )
        database_dict = parse_database_connection_string(
            'mysql://tubesync:password@localhost:3306/tubesync')
        self.assertEqual(database_dict,
            {
                'DRIVER': 'mysql',
                'ENGINE': 'django.db.backends.mysql',
                'USER': 'tubesync',
                'PASSWORD': 'password',
                'HOST': 'localhost',
                'PORT': 3306,
                'NAME': 'tubesync',
                'CONN_HEALTH_CHECKS': True,
                'CONN_MAX_AGE': 300,
                'OPTIONS': {'charset': 'utf8mb4'}
            }
        )
        # Invalid driver
        with self.assertRaises(DatabaseConnectionError):
            parse_database_connection_string(
                'test://tubesync:password@localhost:5432/tubesync')
        # No username
        with self.assertRaises(DatabaseConnectionError):
            parse_database_connection_string(
                'postgresql://password@localhost:5432/tubesync')
        # No database name
        with self.assertRaises(DatabaseConnectionError):
            parse_database_connection_string(
                'postgresql://tubesync:password@5432')
        # Invalid port
        with self.assertRaises(DatabaseConnectionError):
            parse_database_connection_string(
                'postgresql://tubesync:password@localhost:test/tubesync')
        # Invalid port
        with self.assertRaises(DatabaseConnectionError):
            parse_database_connection_string(
                'postgresql://tubesync:password@localhost:65537/tubesync')
        # Invalid port
        with self.assertRaises(DatabaseConnectionError):
            parse_database_connection_string(
                'postgresql://tubesync:password@localhost:65536/tubesync')
        # Invalid port
        with self.assertRaises(DatabaseConnectionError):
            parse_database_connection_string(
                'postgresql://tubesync:password@localhost:0/tubesync')
        # Valid port at the upper boundary
        database_dict = parse_database_connection_string(
            'postgresql://tubesync:password@localhost:65535/tubesync')
        self.assertEqual(database_dict['PORT'], (1<<16)-1)
        # Valid port at the lower boundary
        database_dict = parse_database_connection_string(
            'postgresql://tubesync:password@localhost:1/tubesync')
        self.assertEqual(database_dict['PORT'], 1)
        # Invalid username or password
        with self.assertRaises(DatabaseConnectionError):
            parse_database_connection_string(
                'postgresql://tubesync:password:test@localhost:5432/tubesync')
        # Invalid database name
        with self.assertRaises(DatabaseConnectionError):
            parse_database_connection_string(
                'postgresql://tubesync:password@localhost:5432/tubesync/test')

    def test_clean_filename(self):
        self.assertEqual(clean_filename('a'), 'a')
        self.assertEqual(clean_filename('a\t'), 'a')
        self.assertEqual(clean_filename('a\n'), 'a')
        self.assertEqual(clean_filename('a a'), 'a a')
        self.assertEqual(clean_filename('a  a'), 'a  a')
        self.assertEqual(clean_filename('a\t\t\ta'), 'a   a')
        self.assertEqual(clean_filename('a\t\t\ta\t\t\t'), 'a   a')


class SqliteTimeoutTestCase(TestCase):

    def test_default_is_30_seconds(self):
        for value in (None, '', '   '):
            self.assertEqual(sqlite_timeout(value), (30, None))

    def test_valid_value_is_used(self):
        self.assertEqual(sqlite_timeout(' 45 '), (45, None))
        self.assertEqual(sqlite_timeout('5'), (5, None))
        self.assertEqual(sqlite_timeout('80'), (80, None))

    def test_out_of_range_is_clamped(self):
        seconds, msg = sqlite_timeout('1')
        self.assertEqual(seconds, 5)
        self.assertIn('1', msg)
        seconds, msg = sqlite_timeout('600')
        self.assertEqual(seconds, 80)
        self.assertIn('600', msg)

    def test_not_a_number_falls_back(self):
        for value in ('thirty', '2.5', '30s'):
            seconds, msg = sqlite_timeout(value)
            self.assertEqual(seconds, 30)
            self.assertIn(value, msg)


class SqliteDatabaseQueueTestCase(TestCase):

    def test_database_queue_has_one_worker_with_sqlite(self):
        import runpy
        import os
        from pathlib import Path
        from unittest import mock
        for connection, workers in (('', 1), ('postgresql://u:p@h:5432/d', None)):
            with mock.patch.dict(os.environ, {'DATABASE_CONNECTION': connection}), \
                    mock.patch.object(Path, 'mkdir'):
                queues = runpy.run_module('tubesync.settings')['DJANGO_HUEY']['queues']
            consumer = queues['database']['consumer']
            if workers is None:
                self.assertEqual(consumer['worker_type'], 'thread')
                self.assertEqual(consumer['workers'], 2)
            else:
                self.assertEqual(consumer['worker_type'], 'process')
                self.assertEqual(consumer['workers'], workers)


class SqliteJournalModeTestCase(TestCase):

    def test_default_is_truncate(self):
        for value in (None, '', '   '):
            self.assertEqual(sqlite_journal_mode(value), ('TRUNCATE', None))

    def test_supported_modes_are_normalised(self):
        self.assertEqual(sqlite_journal_mode(' wal '), ('WAL', None))
        self.assertEqual(sqlite_journal_mode('Delete'), ('DELETE', None))
        self.assertEqual(sqlite_journal_mode('TRUNCATE'), ('TRUNCATE', None))

    def test_unsupported_mode_falls_back(self):
        for value in ('memory', 'off', 'persist', 'wall'):
            mode, msg = sqlite_journal_mode(value)
            self.assertEqual(mode, 'TRUNCATE')
            self.assertIn(value.upper(), msg)

    def test_truncate_init_command_matches_upstream(self):
        cmd = sqlite_init_command()
        self.assertIn('PRAGMA journal_mode = TRUNCATE;', cmd)
        self.assertIn('PRAGMA locking_mode = NORMAL;', cmd)
        self.assertIn('PRAGMA journal_size_limit = 67108864;', cmd)
        self.assertNotIn('synchronous', cmd)
        self.assertNotIn('WAL', cmd)

    def test_truncate_init_command_keeps_vacuum_pragmas(self):
        cmd = sqlite_init_command()
        self.assertIn('PRAGMA auto_vacuum = INCREMENTAL;', cmd)
        self.assertIn('PRAGMA incremental_vacuum(100);', cmd)

    def test_wal_init_command(self):
        cmd = sqlite_init_command('wal')
        self.assertIn('PRAGMA journal_mode = WAL;', cmd)
        self.assertIn('PRAGMA synchronous = NORMAL;', cmd)
        self.assertIn('PRAGMA locking_mode = NORMAL;', cmd)
        self.assertNotIn('EXCLUSIVE', cmd)
        self.assertNotIn('incremental_vacuum', cmd)
        self.assertNotIn('auto_vacuum', cmd)

    def test_wal_reader_connects_while_writer_holds_lock(self):
        import sqlite3
        import tempfile
        cmd = sqlite_init_command('WAL')
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'db.sqlite3')
            # Like a real TubeSync database: created under TRUNCATE with
            # auto_vacuum = INCREMENTAL, then switched to WAL.
            setup = sqlite3.connect(path, isolation_level=None)
            setup.executescript(sqlite_init_command('TRUNCATE'))
            setup.execute('CREATE TABLE t (x INTEGER)')
            setup.execute('VACUUM')
            self.assertEqual(setup.execute('PRAGMA auto_vacuum').fetchone()[0], 2)
            setup.executescript(cmd)
            setup.execute('INSERT INTO t VALUES (1)')
            setup.close()
            writer = sqlite3.connect(path, isolation_level=None, timeout=0.2)
            reader = None
            try:
                writer.executescript(cmd)
                writer.execute('BEGIN IMMEDIATE')
                writer.execute('INSERT INTO t VALUES (2)')
                reader = sqlite3.connect(path, isolation_level=None, timeout=0.2)
                # Same order Django uses: each statement on its own.
                for statement in cmd.split(';'):
                    if statement.strip():
                        reader.execute(statement)
                count = reader.execute('SELECT COUNT(*) FROM t').fetchone()[0]
                self.assertEqual(count, 1)
            finally:
                if reader is not None:
                    reader.close()
                writer.execute('ROLLBACK')
                writer.close()

    def test_init_command_applies_to_a_real_database(self):
        import sqlite3
        import tempfile
        for mode, expected in (('TRUNCATE', 'truncate'), ('WAL', 'wal')):
            with tempfile.TemporaryDirectory() as tmp:
                db = sqlite3.connect(os.path.join(tmp, 'db.sqlite3'))
                try:
                    db.executescript(sqlite_init_command(mode))
                    got = db.execute('PRAGMA journal_mode').fetchone()[0]
                    self.assertEqual(got, expected)
                    if 'WAL' == mode:
                        sync = db.execute('PRAGMA synchronous').fetchone()[0]
                        self.assertEqual(sync, 1)  # NORMAL
                finally:
                    db.close()

    def _container_databases(self, env_value, timeout_value=None):
        import runpy
        import os
        from pathlib import Path
        from unittest import mock
        path = Path(settings.BASE_DIR) / 'tubesync' / 'local_settings.py.container'
        env = {'DATABASE_CONNECTION': ''}
        if env_value is not None:
            env['TUBESYNC_SQLITE_JOURNAL_MODE'] = env_value
        if timeout_value is not None:
            env['TUBESYNC_SQLITE_TIMEOUT'] = timeout_value
        # The settings file also creates and tidies the yt-dlp cache
        # directory under /config; keep that off the host filesystem.
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(Path, 'is_dir', return_value=True), \
                mock.patch.object(Path, 'glob', return_value=iter(())), \
                mock.patch.object(Path, 'mkdir') as mkdir, \
                mock.patch.object(Path, 'rename') as rename, \
                mock.patch.object(Path, 'rmdir'):
            if env_value is None:
                os.environ.pop('TUBESYNC_SQLITE_JOURNAL_MODE', None)
            if timeout_value is None:
                os.environ.pop('TUBESYNC_SQLITE_TIMEOUT', None)
            db = runpy.run_path(str(path))['DATABASES']['default']
        mkdir.assert_not_called()
        rename.assert_not_called()
        return db

    def test_container_settings_default_is_truncate(self):
        db = self._container_databases(None)
        cmd = db['OPTIONS']['init_command']
        self.assertIn('PRAGMA journal_mode = TRUNCATE;', cmd)
        self.assertEqual(db['OPTIONS']['timeout'], 30)
        self.assertIn(('Requested SQLite journal mode: TRUNCATE',), db['_msgs'])
        self.assertIn(('SQLite lock timeout: 30 s',), db['_msgs'])

    def test_container_skips_sqlite_reclamation_for_either_hold(self):
        from unittest.mock import patch

        for flag in ('MEDIANEST_CLEANUP_HOLD', 'MEDIANEST_WORKERS_HELD'):
            with self.subTest(flag=flag), patch.dict(os.environ, {flag: ''}):
                db = self._container_databases('TRUNCATE')
                command = db['OPTIONS']['init_command']
                self.assertNotIn('vacuum', command.lower())
                self.assertIn('PRAGMA journal_mode = TRUNCATE;', command)

    def test_container_settings_timeout_from_env(self):
        db = self._container_databases(None, '45')
        self.assertEqual(db['OPTIONS']['timeout'], 45)
        self.assertIn(('SQLite lock timeout: 45 s',), db['_msgs'])

    def test_container_settings_bad_timeout_warns(self):
        import logging
        db = self._container_databases(None, 'soon')
        self.assertEqual(db['OPTIONS']['timeout'], 30)
        warnings = [m for m in db['_msgs'] if logging.WARNING == m[0]]
        self.assertEqual(len(warnings), 1)
        self.assertIn('soon', warnings[0][1])

    def test_container_settings_unsupported_mode_warns(self):
        import logging
        db = self._container_databases('memory')
        self.assertIn('PRAGMA journal_mode = TRUNCATE;', db['OPTIONS']['init_command'])
        warnings = [m for m in db['_msgs'] if logging.WARNING == m[0]]
        self.assertEqual(len(warnings), 1)
        self.assertIn('MEMORY', warnings[0][1])

    def test_container_settings_wal(self):
        db = self._container_databases('WAL')
        cmd = db['OPTIONS']['init_command']
        self.assertIn('PRAGMA journal_mode = WAL;', cmd)
        self.assertIn('PRAGMA synchronous = NORMAL;', cmd)
        self.assertIn(('Requested SQLite journal mode: WAL',), db['_msgs'])


class ReadAtomicTestCase(TestCase):

    def _connection(self):
        from django.db import connections
        return connections['default']

    def test_sqlite_outside_atomic_takes_no_transaction(self):
        from contextlib import nullcontext
        from unittest import mock
        from .transactions import read_atomic
        conn = self._connection()
        with mock.patch.object(conn, 'vendor', 'sqlite'), \
                mock.patch.object(conn, 'in_atomic_block', False):
            self.assertIsInstance(read_atomic(), nullcontext)

    def test_sqlite_inside_atomic_uses_savepoint(self):
        from django.db.transaction import Atomic
        from unittest import mock
        from .transactions import read_atomic
        conn = self._connection()
        with mock.patch.object(conn, 'vendor', 'sqlite'), \
                mock.patch.object(conn, 'in_atomic_block', True):
            self.assertIsInstance(read_atomic(), Atomic)

    def test_other_databases_use_atomic(self):
        from django.db.transaction import Atomic
        from unittest import mock
        from .transactions import read_atomic
        conn = self._connection()
        for in_block in (False, True):
            with mock.patch.object(conn, 'vendor', 'postgresql'), \
                    mock.patch.object(conn, 'in_atomic_block', in_block):
                self.assertIsInstance(read_atomic(), Atomic)

    def test_wal_autocommit_read_does_not_wait_for_writer(self):
        # What read_atomic() relies on: under WAL, a read outside BEGIN
        # IMMEDIATE returns while another connection holds the write lock,
        # and the same read inside BEGIN IMMEDIATE times out.
        import sqlite3
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'db.sqlite3')
            setup = sqlite3.connect(path, isolation_level=None)
            setup.executescript(sqlite_init_command('WAL'))
            setup.execute('CREATE TABLE t (x INTEGER)')
            setup.execute('INSERT INTO t VALUES (1)')
            setup.close()
            writer = sqlite3.connect(path, isolation_level=None, timeout=0.2)
            reader = sqlite3.connect(path, isolation_level=None, timeout=0.2)
            try:
                writer.execute('BEGIN IMMEDIATE')
                writer.execute('INSERT INTO t VALUES (2)')
                count = reader.execute('SELECT COUNT(*) FROM t').fetchone()[0]
                self.assertEqual(count, 1)
                with self.assertRaises(sqlite3.OperationalError):
                    reader.execute('BEGIN IMMEDIATE')
            finally:
                writer.execute('ROLLBACK')
                writer.close()
                reader.close()
