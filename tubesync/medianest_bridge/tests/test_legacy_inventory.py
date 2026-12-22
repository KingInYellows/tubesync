"""File-backed legacy evidence. All media and queues here are disposable."""

import subprocess
from hashlib import sha256
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone
from huey import MemoryHuey

from common.models import TaskHistory
from medianest_bridge import legacy_inventory, policy
from medianest_bridge.legacy_inventory import (
    MAX_REFERENCES,
    InventoryHold,
    build_inventory,
    check_legacy,
    inventory_ready,
)
from medianest_bridge.models import VideoFileRemoval
from medianest_bridge.video_files import prepare_file_removal
from sync.models import Media, Source
from sync.models._migrations import media_file_storage

OLD = 'AbCdEf012_-'
NEW = OLD.lower()


def snapshot(root):
    result = {}
    for path in root.rglob('*'):
        if path.is_file():
            info = path.stat()
            result[path.relative_to(root)] = (
                sha256(path.read_bytes()).digest(),
                info.st_ino,
                info.st_mtime_ns,
                info.st_ctime_ns,
            )
    return result


class LegacyInventoryTests(TestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.base = Path(tmp)
        self.root = self.base / 'downloads'
        (self.root / 'video').mkdir(parents=True)
        self.enterContext(
            self.settings(
                CONFIG_BASE_DIR=self.base,
                DOWNLOAD_ROOT=self.root,
                SOURCE_DOWNLOAD_DIRECTORY_PREFIX=True,
                DOWNLOAD_VIDEO_DIR='video',
            )
        )
        self.queue = MemoryHuey()
        self.enterContext(
            patch(
                'medianest_bridge.legacy_inventory.get_queue', return_value=self.queue
            )
        )
        self.old = Source(key='old', name='old', directory='old')
        Source.objects.bulk_create([self.old])

    def legacy(self, folder='old', *, upload=OLD, with_nfo=True):
        path = self.root / 'video' / folder / f'Same title [{upload}].mkv'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'original')
        if with_nfo:
            path.with_suffix('.nfo').write_text(
                '<episodedetails>'
                f'<uniqueid type="youtube">{upload}</uniqueid>'
                '</episodedetails>'
            )
        return path

    def row(self, path):
        Media.objects.bulk_create(
            [
                Media(
                    source=self.old,
                    key=OLD,
                    downloaded=True,
                    media_file=str(path.relative_to(self.root)),
                    downloaded_filesize=8,
                )
            ]
        )

    def test_old_subscription_new_video_and_new_subscription_old_video(self):
        original = self.legacy(with_nfo=False)
        self.row(original)
        before = snapshot(self.root)
        call_command(
            'medianest_legacy_inventory', '--writers-drained', stdout=StringIO()
        )
        self.assertTrue(inventory_ready())
        new = Source(key='new', name='new', directory='new')
        Source.objects.bulk_create([new])
        Media.objects.bulk_create(
            [Media(source=self.old, key=NEW), Media(source=new, key=OLD)]
        )
        with patch.object(Path, 'walk', side_effect=AssertionError('unbounded search')):
            with self.assertNumQueries(1):
                self.assertEqual(check_legacy(upload_id=NEW).outcome, 'new')
            with self.assertNumQueries(1):
                result = check_legacy(upload_id=OLD)
        self.assertEqual(result.outcome, 'legacy')
        self.assertEqual(result.size_bytes, 8)
        self.assertEqual(result.paths, (str(original.relative_to(self.root)),))
        self.assertEqual(snapshot(self.root), before)
        self.assertEqual(Media.objects.filter(downloaded=True).count(), 1)

    def test_duplicates_and_retained_copies_without_rows(self):
        files = [self.legacy(f'retained-{i}') for i in range(2)]
        before = snapshot(self.root)
        build_inventory(drained=True)
        result = check_legacy(upload_id=OLD)
        self.assertEqual(result.outcome, 'legacy')
        self.assertCountEqual(
            result.paths, [str(p.relative_to(self.root)) for p in files]
        )
        self.assertIsNone(result.size_bytes)
        self.assertFalse(Media.objects.exists())
        self.assertEqual(snapshot(self.root), before)
        files[0].unlink()
        self.assertEqual(check_legacy(upload_id=OLD).outcome, 'held')

    def test_ambiguous_files_stale_metadata_and_changed_evidence(self):
        item = self.legacy(with_nfo=False)
        build_inventory(drained=True)
        self.assertEqual(check_legacy(upload_id=OLD).reason, 'LEGACY_UNVERIFIED')
        self.row(item)
        build_inventory(drained=True)
        self.assertEqual(check_legacy(upload_id=OLD).outcome, 'legacy')
        item.write_bytes(b'replaced')
        self.assertEqual(check_legacy(upload_id=OLD).reason, 'LEGACY_PATH_CHANGED')
        item.unlink()
        build_inventory(drained=True)
        self.assertEqual(check_legacy(upload_id=OLD).reason, 'LEGACY_UNVERIFIED')

    def test_noncanonical_sidecars_are_evidence_and_rechecked(self):
        item = self.legacy()
        item = item.rename(item.with_suffix('.MKV'))
        nfo = item.with_suffix('.nfo').rename(item.with_suffix('.NFO'))
        before = snapshot(self.root)
        build_inventory(drained=True)
        self.assertEqual(check_legacy(upload_id=OLD).outcome, 'legacy')
        self.assertEqual(before, snapshot(self.root))
        nfo.write_text(nfo.read_text().replace(OLD, NEW))
        self.assertEqual(check_legacy(upload_id=OLD).outcome, 'held')
        build_inventory(drained=True)
        for key in (OLD, NEW):
            self.assertEqual(check_legacy(upload_id=key).outcome, 'held')
        item.with_suffix('.nFo').write_bytes(nfo.read_bytes())
        with self.assertRaises(InventoryHold):
            build_inventory(drained=True)
        self.assertFalse(inventory_ready())

    def test_conflicting_ids_hold_both(self):
        item = self.legacy()
        nfo = item.with_suffix('.nfo')
        nfo.write_text(nfo.read_text().replace(OLD, NEW))
        build_inventory(drained=True)
        for key in (OLD, NEW):
            self.assertEqual(check_legacy(upload_id=key).reason, 'LEGACY_UNVERIFIED')

    def test_partial_or_unidentified_files_reject_even_a_previous_snapshot(self):
        build_inventory(drained=True)
        self.assertTrue(inventory_ready())
        for name in ('unknown.mkv', 'unfinished.mkv.part', 'episode.nfo'):
            path = self.root / name
            path.write_bytes(b'unknown')
            with self.assertRaises(CommandError):
                call_command('medianest_legacy_inventory', '--writers-drained')
            self.assertFalse(inventory_ready())
            self.assertEqual(check_legacy(upload_id=NEW).outcome, 'held')
            path.unlink()
            build_inventory(drained=True)

    def test_only_the_configured_empty_download_cache_marker_is_metadata(self):
        cache = self.root / 'cache'
        cache.mkdir()
        marker = cache / '.ignore'
        marker.touch()
        self.legacy()
        before = snapshot(self.root)
        with self.settings(YOUTUBE_DL_TEMPDIR=str(cache)):
            build_inventory(drained=True)
            self.assertTrue(inventory_ready())
            self.assertEqual(check_legacy(upload_id=OLD).outcome, 'legacy')
            self.assertEqual(before, snapshot(self.root))
            # A legitimate marker never exempts its siblings.
            (cache / 'transfer.part').write_bytes(b'still downloading')
            with self.assertRaises(InventoryHold):
                build_inventory(drained=True)
            self.assertFalse(inventory_ready())

    def test_cache_marker_must_not_hide_inputs_or_links(self):
        for kind in ('wrong-root', 'misconfigured', 'nonempty', 'link', 'alias', 'directory'):
            with self.subTest(kind=kind), TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / 'video').mkdir()
                cache = root / 'cache'
                cache.mkdir()
                marker = (root if kind == 'wrong-root' else cache) / '.ignore'
                original = self.base / ('input-' + kind)
                original.touch()
                if kind == 'nonempty':
                    marker.write_bytes(b'unclassified')
                elif kind == 'link':
                    marker.symlink_to(original)
                elif kind == 'alias':
                    marker.hardlink_to(original)
                elif kind == 'directory':
                    marker.mkdir()
                else:
                    marker.touch()
                before = original.stat()
                configured = None if kind == 'misconfigured' else cache
                with self.settings(DOWNLOAD_ROOT=root, YOUTUBE_DL_TEMPDIR=configured):
                    with self.assertRaises(InventoryHold):
                        build_inventory(drained=True)
                    self.assertFalse(inventory_ready())
                self.assertEqual(before.st_ctime_ns, original.stat().st_ctime_ns)

    def test_missing_mount_replaced_mount_and_bad_index(self):
        self.assertEqual(check_legacy(upload_id=OLD).outcome, 'held')
        build_inventory(drained=True)
        self.assertFalse(inventory_ready('another-dataset'))
        video = self.root / 'video'
        video.rename(self.root / 'other')
        self.assertFalse(inventory_ready())
        self.assertEqual(check_legacy(upload_id=OLD).outcome, 'held')
        video.mkdir()
        self.assertEqual(check_legacy(upload_id=OLD).reason, 'LEGACY_MOUNT_UNAVAILABLE')
        build_inventory(drained=True)
        next(self.base.glob('*.sqlite3')).write_bytes(b'incomplete')
        self.assertFalse(inventory_ready())
        self.assertEqual(check_legacy(upload_id=OLD).outcome, 'held')
        next(self.base.glob('*.ready')).write_text('null')
        self.assertFalse(inventory_ready())

    def config_init(self, **settings):
        """Run the packaged shell logic only on fixture paths as this user."""
        script = (
            Path(__file__).resolve().parents[3]
            / 'config/root/etc/s6-overlay/s6-rc.d/tubesync-config-init/run'
        ).read_text()
        # No host accounts, ownership changes, service manager or absolute mounts.
        actions = script.replace('/config', './config').replace('/run/app', './run')
        stubs = """
groupmod() { :; }
usermod() { :; }
chown() { :; }
s6-setuidgid() { test "$1" = app || exit 1; shift; "$@"; }
"""
        return subprocess.run(
            ['bash', '-c', stubs + actions],
            cwd=self.base,
            env={'PATH': '/usr/bin:/bin', **settings},
            capture_output=True,
            check=False,
            text=True,
            timeout=10,
        )

    def test_prepared_config_preserves_sealed_inventory_on_restart(self):
        self.config_init().check_returncode()
        config = self.base / 'config'
        with self.settings(CONFIG_BASE_DIR=config):
            self.row(self.legacy())
            self.protect()
            before = snapshot(config)
            self.assertTrue(inventory_ready())
            for _ in range(2):
                self.config_init(
                    TUBESYNC_RESET_CONFIG_DIR='False',
                    TUBESYNC_RESET_DOWNLOAD_DIR='False',
                ).check_returncode()
                self.assertTrue(inventory_ready())
                self.assertEqual(snapshot(config), before)
                self.assertEqual(check_legacy(upload_id=OLD).outcome, 'legacy')
            # The no-reset path must never repair or relax a failing receipt.
            next(config.glob('*.sqlite3')).write_bytes(b'incomplete')
            self.config_init(
                TUBESYNC_RESET_CONFIG_DIR='false',
                TUBESYNC_RESET_DOWNLOAD_DIR='false',
            ).check_returncode()
            self.assertFalse(inventory_ready())

    def test_refuse_permission_reset_on_a_sealed_volume(self):
        self.config_init().check_returncode()
        config = self.base / 'config'
        with self.settings(CONFIG_BASE_DIR=config):
            build_inventory(drained=True)
            before = snapshot(config)
            for overrides in (
                {},
                {'TUBESYNC_RESET_CONFIG_DIR': 'False'},
                {'TUBESYNC_RESET_DOWNLOAD_DIR': 'False'},
            ):
                with self.subTest(settings=overrides):
                    self.assertNotEqual(self.config_init(**overrides).returncode, 0)
                    self.assertEqual(snapshot(config), before)

    def test_reject_missing_or_linked_directories_without_preparing_them(self):
        config = self.base / 'config'
        for value in ('False', 'invalid', ''):
            init = self.config_init(TUBESYNC_RESET_CONFIG_DIR=value)
            self.assertNotEqual(init.returncode, 0)
            self.assertFalse(config.exists())
        self.config_init().check_returncode()
        (config / 'cache').rmdir()
        (config / 'cache').symlink_to(self.root, target_is_directory=True)
        init = self.config_init(TUBESYNC_RESET_CONFIG_DIR='False')
        self.assertNotEqual(init.returncode, 0)

    def test_drain_gate_rejects_queued_and_executing_jobs(self):
        with self.assertRaisesRegex(InventoryHold, 'LEGACY_DRAIN_REQUIRED'):
            build_inventory()
        now = timezone.now()
        row = TaskHistory.objects.create(
            task_id='running',
            name='sync.tasks.download_media_file',
            start_at=now,
            end_at=now,
        )
        with self.assertRaisesRegex(InventoryHold, 'LEGACY_WRITERS_PENDING'):
            build_inventory(drained=True)
        row.delete()

        @self.queue.task()
        def upgrade_media():
            raise AssertionError('must not run')

        self.queue.enqueue(upgrade_media.s())
        with self.assertRaisesRegex(InventoryHold, 'LEGACY_WRITERS_PENDING'):
            build_inventory(drained=True)
        self.assertEqual(len(self.queue.pending()), 1)
        self.assertEqual(check_legacy(upload_id=OLD).outcome, 'held')

    def protect(self):
        call_command(
            'medianest_protect_dataset',
            writers_drained=True,
            compatible_readers=True,
            stdout=StringIO(),
        )

    def test_protection_preserves_unfinished_legacy_removal_for_replay(self):
        self.enterContext(patch.object(media_file_storage, 'location', str(self.root)))
        self.row(self.legacy())
        build_inventory(drained=True)
        before = snapshot(self.root)
        removal = prepare_file_removal(Media.objects.get(key=OLD))
        evidence = VideoFileRemoval.objects.values().get()
        self.assertFalse(removal.completed)
        with self.assertRaisesRegex(CommandError, 'LEGACY_REMOVALS_PENDING'):
            self.protect()
        self.assertFalse(policy.protected())
        self.assertFalse(inventory_ready())
        self.assertEqual(snapshot(self.root), before)
        self.assertEqual(VideoFileRemoval.objects.values().get(), evidence)
        self.assertTrue(Media.objects.filter(pk=removal.pk).exists())

    def test_recheck_removals_before_sealing_inventory(self):
        self.enterContext(patch.object(media_file_storage, 'location', str(self.root)))
        self.row(self.legacy())
        index = legacy_inventory._index

        def interrupted(*args):
            index(*args)
            prepare_file_removal(Media.objects.get(key=OLD))

        with (
            patch.object(legacy_inventory, '_index', side_effect=interrupted),
            self.assertRaisesRegex(CommandError, 'LEGACY_REMOVALS_PENDING'),
        ):
            self.protect()
        self.assertFalse(policy.protected())
        self.assertFalse(inventory_ready())

    def test_completed_legacy_removal_does_not_prevent_protection(self):
        removal = VideoFileRemoval.objects.create(
            media_uuid=uuid4(),
            source_uuid=self.old.pk,
            video_id=OLD,
            video_path=str(self.root / 'video' / 'old' / 'gone.mkv'),
            completed=True,
        )
        self.protect()
        self.assertTrue(policy.protected())
        self.assertTrue(inventory_ready())
        self.assertTrue(VideoFileRemoval.objects.get(pk=removal.pk).completed)

    def test_post_drain_legacy_receipt_blocks_fresh_transfer(self):
        build_inventory(drained=True)
        self.row(self.legacy())
        self.assertEqual(check_legacy(upload_id=OLD).reason, 'LEGACY_UNVERIFIED')

    def test_reserved_creator_and_staging_never_become_legacy(self):
        self.legacy('creator-UC' + 'A' * 22)
        stage = self.root / '.medianest-staging'
        stage.mkdir()
        (stage / 'incomplete.part').write_bytes(b'pending')
        build_inventory(drained=True)
        self.assertEqual(check_legacy(upload_id=OLD).outcome, 'held')
        self.assertEqual(check_legacy(upload_id=NEW).outcome, 'new')

    def test_reference_bound_never_silently_truncates(self):
        for i in range(MAX_REFERENCES + 1):
            self.legacy(f'copy-{i}')
        build_inventory(drained=True)
        self.assertEqual(
            check_legacy(upload_id=OLD).reason, 'LEGACY_TOO_MANY_REFERENCES'
        )

    def test_does_not_follow_linked_directories(self):
        (self.root / 'video' / 'link').symlink_to(self.base, target_is_directory=True)
        with self.assertRaisesRegex(InventoryHold, 'LEGACY_INVENTORY_INCOMPLETE'):
            build_inventory(drained=True)
        self.assertFalse(inventory_ready())
