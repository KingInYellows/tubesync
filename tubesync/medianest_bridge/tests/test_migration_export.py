"""Disposable export transport, physical queue evidence and deadline checks."""

import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from django_tasks_db.models import DBTaskResult, get_date_max

from .. import migration_export as export
from .. import migration_runtime as runtime
from ..migration_catalog import database_jobs
from ..migration_probe import _evidence
from ..migration_walk import InventoryHold


def period():
    now = time.time_ns() // 1000000
    return dict(startsAtMs=now - 1000, expiresAtMs=now + 60000)


def make_queues(config):
    directory = config / 'tasks'
    directory.mkdir(parents=True)
    for name in runtime.QUEUE_NAMES:
        with closing(sqlite3.connect(directory / f'huey_{name}.db')) as db:
            db.executescript("""
                PRAGMA user_version = 2;
                CREATE TABLE task (id INTEGER PRIMARY KEY, queue TEXT, data BLOB);
                CREATE TABLE schedule (id INTEGER PRIMARY KEY, queue TEXT, data BLOB);
            """)
    return directory


class ExportPagesTests(SimpleTestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.manifest = self.directory / 'manifest.json'
        self.data = {
            'version': 1,
            'dataset': 'default',
            'complete': True,
            'errors': [],
            'runtime': dict(
                version=1,
                target={'dataset': 'default'},
                mode='observe',
                pageSize=2,
                **period(),
            ),
            **{key: [] for key in export.COLLECTIONS},
            'files': [dict(relativePath=f'{i}.mkv') for i in range(5)],
            'media': [{'mediaId': 'one'}],
        }

    def publish(self, guard=lambda: None):
        return export.publish(self.directory, self.data, 2, guard)

    def test_transport_requires_exact_digest_and_preserves_order(self):
        sha = self.publish()
        self.assertEqual(export.load_export(self.directory, sha), self.data)
        with self.assertRaisesRegex(InventoryHold, 'unfenced'):
            export.load_export(self.directory, sha, fenced=True)
        with self.assertRaisesRegex(InventoryHold, 'evidence-changed'):
            export.load_export(self.directory, '0' * 64)
        with self.assertRaises(FileExistsError):
            self.publish()
        for path in self.directory.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        (self.directory / 'page-000002.json').write_text('[]')
        with self.assertRaisesRegex(InventoryHold, 'evidence-changed'):
            export.load_export(self.directory, sha)

    def test_expiry_no_absence_or_mutation_authority(self):
        self.data['runtime']['expiresAtMs'] = 1
        with self.assertRaisesRegex(InventoryHold, 'outside-window'):
            export.load_export(self.directory, self.publish())

    def test_reordered_or_missing_page_in_signed_transport(self):
        self.publish()
        manifest = json.loads(self.manifest.read_text())
        manifest['pages'].reverse()
        for reason in ('page-order', 'missing-page'):
            self.manifest.write_text(json.dumps(manifest))
            sha = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
            with self.assertRaisesRegex(InventoryHold, reason):
                export.load_export(self.directory, sha)
            manifest['pages'].pop()

    def test_externally_linked_page_is_never_accepted(self):
        sha = self.publish()
        path = self.directory / 'page-000001.json'
        os.link(path, self.directory / 'another')
        with self.assertRaisesRegex(InventoryHold, 'unsafe-evidence'):
            export.load_export(self.directory, sha)

    def test_paused_between_pages_exposes_no_result(self):
        def guard():
            if (self.directory / 'page-000001.json').exists():
                raise InventoryHold('outside-window')

        with self.assertRaisesRegex(InventoryHold, 'outside-window'):
            self.publish(guard)
        self.assertFalse(self.manifest.exists())

    def test_unprotected_directory_is_refused(self):
        self.directory.chmod(0o750)
        with self.assertRaisesRegex(InventoryHold, 'private-directory-required'):
            self.publish()

    def test_duplicate_json_keys_are_rejected(self):
        body = b'{"mode":"observe","mode":"fenced"}'
        self.manifest.write_bytes(body)
        self.manifest.chmod(0o600)
        with self.assertRaisesRegex(InventoryHold, 'duplicate-field'):
            export.read(self.manifest, hashlib.sha256(body).hexdigest())


class QueueProofTests(SimpleTestCase):
    def setUp(self):
        self.config = Path(self.enterContext(TemporaryDirectory()))
        self.directory = make_queues(self.config)
        self.main = self.directory / 'huey_tasks.db'

    def test_all_stores_and_opaque_tasks_are_covered_without_deserialization(self):
        with closing(sqlite3.connect(self.main)) as db, db:
            db.execute("INSERT INTO task(queue,data) VALUES ('unrelated', X'0102')")
            db.execute("INSERT INTO schedule(queue,data) VALUES ('other', X'0000')")
        before = runtime._queue_files(self.directory, hash_files=True)
        proof, jobs = runtime.queues(self.config)
        self.assertEqual(proof['files'], before)
        self.assertEqual(len(proof['databases']), 5)
        self.assertEqual({j['state'] for j in jobs}, {'queued', 'scheduled'})
        self.assertTrue(all(j['name'] == 'huey.opaque' for j in jobs))
        with self.assertRaisesRegex(InventoryHold, 'pending-jobs'):
            runtime.settled({'jobs': jobs})

    def test_missing_or_extra_queue_blocks_absence(self):
        self.main.rename(self.directory / 'unrecognized.db')
        with self.assertRaisesRegex(InventoryHold, 'unknown-queue'):
            runtime.queues(self.config)
        (self.directory / 'unrecognized.db').rename(self.config / 'retained.db')
        with self.assertRaisesRegex(InventoryHold, 'missing-queue'):
            runtime.queues(self.config)

    def test_active_wal_on_writable_source_is_refused_without_touching_shm(self):
        with closing(sqlite3.connect(self.main)) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('PRAGMA user_version=2')
            before = runtime._queue_files(self.directory, hash_files=True)
            self.assertIn(self.main.name + '-shm', before)
            with self.assertRaisesRegex(InventoryHold, 'read-only-mount-required'):
                runtime.queues(self.config)
            self.assertEqual(
                runtime._queue_files(self.directory, hash_files=True), before
            )

    def test_journal_and_sidecar_links_are_refused(self):
        journal = self.directory / (self.main.name + '-journal')
        journal.write_bytes(b'pending')
        with self.assertRaisesRegex(InventoryHold, 'journal-pending'):
            runtime.queues(self.config)
        (self.directory / (self.main.name + '-shm')).symlink_to(self.main.name)
        with self.assertRaisesRegex(InventoryHold, 'unsafe-store'):
            runtime.queues(self.config)

    def test_detects_sidecar_created_during_lookup(self):
        original = runtime.sqlite_uri

        def late(path):
            if path == self.main:
                Path(str(path) + '-shm').write_bytes(b'new')
            return original(path)

        with (
            patch.object(runtime, 'sqlite_uri', late),
            self.assertRaisesRegex(InventoryHold, 'queue-changed'),
        ):
            runtime.queues(self.config)


class JobClassificationTests(TestCase):
    def test_future_ready_is_distinct_from_immediate_or_unknown_work(self):
        future = timezone.now() + timedelta(days=1)
        DBTaskResult.objects.bulk_create(
            [
                DBTaskResult(task_path=name, run_after=when, args_kwargs={'args': []})
                for name, when in [
                    ('sync.tasks.cleanup_huey_storage', future),
                    ('sync.tasks.save_media', get_date_max()),
                    ('sync.tasks.snapshot_running_task_ids', future),
                    ('unknown.private_task', timezone.now()),
                ]
            ]
        )
        jobs = list(database_jobs())
        summary = runtime.job_summary(jobs)
        self.assertEqual(
            {(s['kind'], s['state']) for s in summary},
            {
                ('retention', 'scheduled'),
                ('acquisition', 'ready'),
                ('task-maintenance', 'scheduled'),
                ('unknown', 'ready'),
            },
        )
        self.assertNotIn('private_task', str(summary))
        with self.assertRaisesRegex(InventoryHold, 'pending-jobs'):
            runtime.settled({'jobs': jobs})


class FrameEvidenceTests(SimpleTestCase):
    def test_proof_does_not_infer_uncut_or_accept_audio_only_or_partial_video(self):
        image = dict(
            codec_type='video', codec_name='mpeg4', nb_frames='3', nb_read_frames='3'
        )
        sound = dict(codec_type='audio', codec_name='aac', nb_read_frames='4')

        def decode(*streams):
            return _evidence(
                json.dumps({'format': {'duration': '1.500'}, 'streams': streams}),
                'a' * 64,
            )

        valid = decode(image, sound)
        self.assertEqual(valid['durationMs'], 1500)
        self.assertEqual(valid['cut'], 'observed-bytes:' + 'a' * 64)
        self.assertNotEqual(valid['tracks'], decode(image)['tracks'])
        self.assertFalse(decode(sound))
        self.assertFalse(decode(image | dict(nb_read_frames=2)))
        self.assertFalse(decode(image, sound | dict(nb_read_frames=0)))
        self.assertFalse(_evidence(b'not JSON', 'b' * 64))
