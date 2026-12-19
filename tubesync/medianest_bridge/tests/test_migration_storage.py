"""Durable no-replace publication and replay on disposable Linux storage."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from .. import migration_storage as storage
from ..migration_walk import _generation


class StorageTests(SimpleTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.vault = root / 'vault'
        self.source = root / 'library' / 'one.mp4'
        self.target = root / 'park' / 'original'
        for path in (self.vault, self.source.parent, self.target.parent):
            path.mkdir(mode=0o700)
        self.source.write_bytes(b'fixture')
        self.expected = storage.proof(self.source)
        self.initial = _generation(self.source.lstat())

    def test_unpublished_temporaries_are_removed_after_failure(self):
        path = self.vault / 'backup'
        for operation in ('shutil.copyfileobj', 'os.fsync'):
            with self.subTest(operation), patch(operation, side_effect=OSError):
                with self.assertRaises(OSError):
                    storage.save(path, self.source)
                self.assertEqual(list(self.vault.iterdir()), [])
        guard = Mock(side_effect=[None, ValueError])
        with self.assertRaises(ValueError):
            storage.save(path, self.source, guard=guard)
        self.assertEqual(list(self.vault.iterdir()), [])
        path.write_bytes(b'unrelated')
        with self.assertRaises(FileExistsError):
            storage.save(path, self.source)
        self.assertEqual(list(self.vault.iterdir()), [path])
        self.assertEqual(path.read_bytes(), b'unrelated')

    def test_failed_directory_sync_keeps_published_copy_and_retry_resyncs(self):
        path = self.vault / 'backup'
        with patch.object(storage, '_sync', side_effect=OSError):
            with self.assertRaises(OSError):
                storage.save(path, self.source)
            self.assertEqual(list(self.vault.iterdir()), [path])
            with self.assertRaises(OSError):
                storage.validate_copy(path, self.expected)
        self.assertEqual(
            storage.validate_copy(path, self.expected)['sha256'],
            self.expected['sha256'],
        )

    def test_existing_journal_must_sync_before_acceptance(self):
        path = self.vault / 'before.json'
        with patch.object(storage, '_sync', side_effect=OSError):
            with self.assertRaises(OSError):
                storage.journal(path, self.expected)
            self.assertTrue(path.exists())
            with self.assertRaises(OSError):
                storage.journal(path, self.expected)
            with self.assertRaises(OSError):
                storage.load(path)
        self.assertEqual(storage.load(path), self.expected)

    def shift(self):
        moves = storage.Moves(self.vault, lambda: None)
        moves.check(self.source, self.expected, self.initial)
        moves.shift(self.source, self.target, self.expected, lambda _: None, 'park')

    def replay(self):
        moves = storage.Moves(self.vault, lambda: None)
        moves.check(self.target, self.expected, self.initial, self.source)
        self.assertIsNone(moves.pending)

    def test_retry_flushes_both_directories_before_recording_move(self):
        sync = storage._sync
        paths = []

        def flush(path):
            if path != self.vault:
                paths.append(path)
                if path == fail:
                    raise OSError('directory sync refused')
            sync(path)

        receipt = self.vault / 'moved-000000.json'
        with patch.object(storage, '_sync', side_effect=flush):
            fail = self.target.parent
            with self.assertRaises(OSError):
                self.shift()
            self.assertFalse(receipt.exists())
            self.assertEqual(paths, [self.target.parent])
            fail = self.source.parent
            with self.assertRaises(OSError):
                self.replay()
            self.assertFalse(receipt.exists())
            self.assertEqual(paths[1:], [self.target.parent, self.source.parent])
            fail = None
            self.replay()
            self.assertEqual(paths[3:], [self.target.parent, self.source.parent])
            self.assertTrue(receipt.exists())

    def test_generation_drift_between_rename_and_receipt_blocks_replay(self):
        with (
            patch.object(storage.Moves, '_complete', side_effect=InterruptedError),
            self.assertRaises(InterruptedError),
        ):
            self.shift()
        mode = self.target.stat().st_mode
        self.target.chmod(0o400)
        self.target.chmod(mode)
        self.assertEqual(storage.proof(self.target), self.expected)
        with self.assertRaises(ValueError):
            self.replay()
        self.assertFalse((self.vault / 'moved-000000.json').exists())

    def test_unwitnessed_rename_retains_both_copies_for_reconciliation(self):
        backup = self.vault / 'recovery'
        storage.save(backup, self.source)
        journal = storage.journal

        def interrupt(path, record):
            if path.name.startswith('renamed-'):
                raise InterruptedError
            journal(path, record)

        with (
            patch.object(storage, 'journal', side_effect=interrupt),
            self.assertRaises(InterruptedError),
        ):
            self.shift()
        with self.assertRaises(ValueError):
            self.replay()
        self.assertTrue((self.vault / 'intent-000000.json').exists())
        self.assertFalse((self.vault / 'moved-000000.json').exists())
        self.assertEqual(storage.proof(self.target), self.expected)
        storage.validate_copy(backup, self.expected)
