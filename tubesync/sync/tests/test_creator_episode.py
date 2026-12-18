"""Synthetic Plex layout. No subscription, media fetch or Plex client."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import skipUnless
from xml.etree import ElementTree as ET

from django.db import connection, connections
from django.test import TestCase, TransactionTestCase, override_settings
from PIL import Image

from sync.creator_episode import EpisodeHold, reserve_episode
from sync.models import CreatorEpisode, CreatorShow, Source

CHANNEL = 'UC' + 'A' * 22
OTHER = 'UC' + 'a' * 22
UPLOAD = 'AbCdEf012_-'
VIDEO = {
    'title': 'Live & local',
    'channel': 'Artists <Live>',
    'channel_id': CHANNEL,
    'upload_date': '20260101',
}
PLAYLIST = {
    'playlist_uploader_id': OTHER,
    'playlist_title': 'Favourite concerts',
    'playlist_channel_id': OTHER,
    'playlist_index': 42,
}


def reserve(upload=UPLOAD, *, dataset='default', extension='mkv', **changes):
    return reserve_episode(
        dataset=dataset,
        upload_id=upload,
        metadata={'id': upload, **VIDEO, **changes},
        extension=extension,
    )


@override_settings(SOURCE_DOWNLOAD_DIRECTORY_PREFIX=True, DOWNLOAD_VIDEO_DIR='video')
class CreatorEpisodeTests(TestCase):
    def test_playlist_or_direct_arrival_produce_same_local_bundle(self):
        for first, second in ((PLAYLIST, {}), ({}, PLAYLIST)):
            with self.subTest(first=first), TemporaryDirectory() as tmp:
                root = Path(tmp)
                previous = root / 'video/acq-src-legacy/tvshow.nfo'
                previous.parent.mkdir(parents=True)
                previous.write_bytes(b'preserved')
                dataset = root.name
                episode = reserve(dataset=dataset, **first)
                show = f'video/creator-{CHANNEL}'
                stem = f'{show}/Season 2026/s2026e010101 - Live & local [{UPLOAD}]'
                self.assertEqual(episode.relative_path, stem + '.mkv')
                self.assertEqual(episode.nfo_path, stem + '.nfo')
                self.assertEqual(episode.artwork_path, stem + '.jpg')
                self.assertEqual(episode.show_nfo_path, show + '/tvshow.nfo')
                video = root / episode.relative_path
                video.parent.mkdir(parents=True)
                video.write_bytes(b'fixture')
                Image.new('RGB', (16, 9)).save(root / episode.artwork_path)
                (root / episode.nfo_path).write_bytes(episode.episode_nfo())
                (root / episode.show_nfo_path).write_bytes(episode.show_nfo())
                again = reserve(dataset=dataset, **second)
                self.assertEqual(again.relative_path, episode.relative_path)
                details = ET.parse(root / again.nfo_path).getroot()
                series = ET.parse(root / again.show_nfo_path).getroot()
                self.assertEqual(series.tag, 'tvshow')
                self.assertEqual(series.findtext('uniqueid'), CHANNEL)
                self.assertEqual(series.findtext('title'), VIDEO['channel'])
                self.assertEqual(details.tag, 'episodedetails')
                self.assertEqual(details.findtext('title'), VIDEO['title'])
                self.assertEqual(
                    details.findtext('showtitle'), series.findtext('title')
                )
                self.assertEqual(details.findtext('season'), '2026')
                self.assertEqual(details.findtext('episode'), '10101')
                self.assertEqual(details.findtext('aired'), '2026-01-01')
                self.assertEqual(details.findtext("uniqueid[@type='youtube']"), UPLOAD)
                with Image.open(video.parent / details.findtext('thumb')) as thumb:
                    thumb.verify()
                self.assertEqual(previous.read_bytes(), b'preserved')
                self.assertFalse(Source.objects.exists())

    def test_prefix_changes_apply_only_to_new_creators(self):
        original = reserve()
        with self.settings(SOURCE_DOWNLOAD_DIRECTORY_PREFIX=False):
            self.assertEqual(reserve().relative_path, original.relative_path)
            sibling = reserve(UPLOAD.lower())
            self.assertEqual(sibling.show_nfo_path, original.show_nfo_path)
            self.assertTrue(
                sibling.relative_path.startswith(original.show.directory + '/')
            )
            new = reserve('AbCdEf012_A', channel_id=OTHER)
            self.assertEqual(new.show.directory, f'creator-{OTHER}')
        with self.settings(DOWNLOAD_VIDEO_DIR='../invalid'):
            self.assertEqual(reserve().relative_path, original.relative_path)
            with self.assertRaisesRegex(EpisodeHold, 'INVALID_VIDEO_DIRECTORY'):
                reserve('AbCdEf012_B', channel_id='UC' + 'B' * 22)

    def test_no_identity_from_labels_handles_or_playlist(self):
        for change in (
            {'channel_id': None, 'uploader_id': CHANNEL, **PLAYLIST},
            {'channel_id': '@handle'},
            {'channel_id': 'UC' + '.' * 22},
            {'id': UPLOAD.lower()},
            {'channel_url': f'https://www.youtube.com/channel/{OTHER}'},
            {'uploader_id': OTHER},
            {'upload_date': '20260229'},
            {'upload_date': None},
            {'timestamp': float('nan')},
            {'extension': '../foo'},
            {'channel': None},
            {'title': ''},
        ):
            with self.subTest(change=change), self.assertRaises(EpisodeHold):
                reserve(**change)
        with self.assertRaisesRegex(EpisodeHold, 'CREATOR_CONFLICT'):
            reserve_episode(
                dataset='default',
                upload_id=UPLOAD,
                metadata={**VIDEO, 'id': UPLOAD},
                extension='mkv',
                expected_channel_id=OTHER,
            )
        self.assertFalse(CreatorEpisode.objects.exists())
        self.assertFalse(CreatorShow.objects.exists())

    def test_case_sensitive_ids_and_renames(self):
        first = reserve(uploader_id='@handle')
        retry = reserve(channel='New', title='Changed', upload_date='20251231')
        self.assertEqual(retry.relative_path, first.relative_path)
        self.assertEqual(retry.episode_nfo(), first.episode_nfo())
        self.assertEqual(retry.show_nfo(), first.show_nfo())
        with self.assertRaisesRegex(EpisodeHold, 'CREATOR_CONFLICT'):
            reserve(channel_id=OTHER)
        second = reserve(UPLOAD.lower(), channel='New')
        self.assertEqual(first.show_nfo(), second.show_nfo())
        self.assertEqual(second.day_index, 2)
        self.assertNotEqual(first.relative_path, second.relative_path)
        other = reserve(UPLOAD.upper(), channel_id=OTHER)
        self.assertEqual(other.day_index, 1)
        self.assertNotEqual(other.show_id, first.show_id)

    def test_late_arrival_and_utc_year_boundary(self):
        midnight = int(datetime(2026, 1, 1, tzinfo=UTC).timestamp())
        first = reserve(timestamp=midnight + 10)
        late = reserve(UPLOAD.lower(), timestamp=midnight)
        old = reserve(
            UPLOAD.upper(), timestamp=midnight, release_timestamp=midnight - 1
        )
        self.assertEqual(
            (first.number, late.number, old.number), (10101, 10102, 123101)
        )
        self.assertIn('Season 2025/s2025e123101', old.relative_path)
        first.refresh_from_db()
        self.assertIn('s2026e010101', first.relative_path)

    def test_disjoint_overflow_and_hard_limit(self):
        normal = reserve()
        # Seed a full prefix without creating thousands of fixture rows.
        CreatorEpisode.objects.filter(pk=normal.pk).update(day_index=99)
        overflow = reserve(UPLOAD.lower())
        self.assertEqual(overflow.number, 11010100)
        self.assertIn('s2026e11010100', overflow.relative_path)
        self.assertEqual(
            ET.fromstring(overflow.episode_nfo()).findtext('episode'), '11010100'
        )
        CreatorEpisode.objects.filter(pk=overflow.pk).update(day_index=9999)
        with self.assertRaisesRegex(EpisodeHold, 'EPISODE_DAY_FULL'):
            reserve(UPLOAD.upper())
        self.assertEqual(reserve(UPLOAD.upper(), upload_date='20260102').number, 10201)

    @override_settings(SOURCE_DOWNLOAD_DIRECTORY_PREFIX=False)
    def test_bounded_path_preserves_id_and_xml_title(self):
        title = '../\\\x00' + '曲' * 180
        episode = reserve(title=title)
        path = Path(episode.relative_path)
        self.assertEqual(path.parts[:-1], (f'creator-{CHANNEL}', 'Season 2026'))
        self.assertLess(len(path.name.encode()), 216)
        self.assertTrue(path.name.endswith(f'[{UPLOAD}].mkv'))
        self.assertTrue(
            ET.fromstring(episode.episode_nfo()).findtext('title').endswith('曲' * 180)
        )


@skipUnless(connection.vendor == 'sqlite', 'SQLite worker configuration')
class CreatorConcurrencyTests(TransactionTestCase):
    def test_concurrent_reservations_survive_reconnect(self):
        # A file-backed database uses the real worker lock semantics. Django's
        # shared-cache in-memory test DB can fail immediately with SQLITE_LOCKED.
        with TemporaryDirectory() as tmp:
            config = {
                **connection.settings_dict,
                'NAME': str(Path(tmp) / 'reservations.sqlite3'),
                'OPTIONS': {'transaction_mode': 'IMMEDIATE', 'timeout': 5},
            }
            setup = connection.copy()
            setup.settings_dict = config
            with setup.schema_editor() as schema:
                schema.create_model(CreatorShow)
                schema.create_model(CreatorEpisode)
            setup.close()
            start = Barrier(3, timeout=10)

            def worker(upload, *, retry=False):
                db = connection.copy()
                db.settings_dict = config
                connections['default'] = db
                try:
                    if not retry:
                        start.wait()
                    episode = reserve(upload, title='renamed' if retry else 'concert')
                    return episode.day_index, episode.relative_path
                finally:
                    db.close()

            with ThreadPoolExecutor(max_workers=3) as pool:
                a, b, again = pool.map(worker, (UPLOAD, UPLOAD.lower(), UPLOAD))
            self.assertEqual(a, again)
            self.assertEqual({a[0], b[0]}, {1, 2})
            with ThreadPoolExecutor(max_workers=1) as pool:
                self.assertEqual(pool.submit(worker, UPLOAD, retry=True).result(), a)
