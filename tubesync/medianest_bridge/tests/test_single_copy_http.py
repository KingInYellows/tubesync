"""Loopback-only cross-repository fixture. Normal CI needs no external consumer."""

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch
from urllib.request import Request, urlopen

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections
from django.test import LiveServerTestCase
from huey import MemoryHuey

from sync.choices import YouTube_SourceType
from sync.models import CreatorEpisode, Media, Source

from .. import acquisition
from ..models import HouseholdPolicy, ManagedUpload
from ..ownership import reference_count
from .base import BRIDGE_TOKEN, BridgeTestMixin
from .test_acquisition import item
from .test_legacy_inventory import OLD, snapshot
from .test_source_controls import API

UPLOAD = 'AbCdef12345'


class SingleCopyHTTP(BridgeTestMixin, LiveServerTestCase):
    host = '127.0.0.1'

    def setUp(self):
        super().setUp()
        base = Path(self.enterContext(TemporaryDirectory()))
        self.root = base / 'downloads'
        self.legacy = self.root / 'video' / 'old'
        self.legacy.mkdir(parents=True)
        self.enterContext(
            self.settings(
                CONFIG_BASE_DIR=base,
                DOWNLOAD_ROOT=self.root,
                SOURCE_DOWNLOAD_DIRECTORY_PREFIX=True,
                DOWNLOAD_VIDEO_DIR='video',
            )
        )
        self.enable_bridge(MEDIANEST_BRIDGE_READ_ONLY='false')
        self.enterContext(patch.dict(os.environ, MEDIANEST_SINGLE_COPY='enabled'))
        queue = MemoryHuey()
        for module in ('legacy_inventory', 'download_queue'):
            self.enterContext(
                patch(f'medianest_bridge.{module}.get_queue', return_value=queue)
            )
        path = self.legacy / f'Concert [{OLD}].mkv'
        path.write_bytes(b'original')
        self.original = item(OLD)
        Media.objects.filter(pk=self.original.pk).update(
            downloaded=True,
            media_file=str(path.relative_to(self.root)),
            downloaded_filesize=8,
        )
        self.before = self.snapshot()
        with self.assertRaises(CommandError):
            call_command('medianest_protect_dataset', '--writers-drained')
        self.assertFalse(self.get('/capabilities')['singleCopyWrites'])
        call_command(
            'medianest_protect_dataset',
            '--writers-drained',
            '--compatible-readers',
            stdout=StringIO(),
        )
        self.assertTrue(self.get('/capabilities')['singleCopyWrites'])
        self.requests = []
        self.transfer = self.enterContext(
            patch.object(acquisition, 'transfer', side_effect=self.write)
        )
        self.sources = [
            item(
                UPLOAD,
                source_type=YouTube_SourceType.PLAYLIST,
                index_streams=False,
                index_videos=False,
            ),
            item(UPLOAD, direct=True),
            item(UPLOAD, source_type=YouTube_SourceType.CHANNEL_ID),
        ]
        channel = self.sources[-1].source
        channel.key = 'UC' + 'A' * 22
        Source.objects.filter(pk=channel.pk).update(key=channel.key)

    def snapshot(self):
        return snapshot(self.legacy), Media.objects.values().get(pk=self.original.pk)

    def write(self, media, owner, target):
        self.requests.append(media.key)
        target.write_bytes(b'synthetic-video')
        return []

    def get(self, suffix):
        req = Request(
            self.live_server_url + API + suffix,
            headers={'Authorization': f'Bearer {BRIDGE_TOKEN}'},
        )
        with urlopen(req, timeout=10) as result:
            return json.load(result)

    def verify(self, scenario):
        ids = [str(row.source_id) for row in self.sources]
        states = [
            self.get(f'/sources/{pk}/media')['data'][0]['singleCopy'] for pk in ids
        ]
        self.assertEqual(len({state['occurrenceId'] for state in states}), 3)
        self.assertTrue(all(state['complete'] for state in states))
        paths = {state['relativePath'] for state in states}
        self.assertEqual(len(paths), 1)
        video = self.root / paths.pop()
        self.assertEqual(video.read_bytes(), b'synthetic-video')
        self.assertEqual(
            set(self.root.rglob('*.mkv')) - set(self.legacy.glob('*')), {video}
        )
        self.assertTrue(video.with_suffix('.nfo').is_file())
        self.assertEqual(len(list(self.root.rglob('tvshow.nfo'))), 1)
        self.assertEqual(CreatorEpisode.objects.count(), 1)
        self.assertEqual(reference_count(ManagedUpload.objects.get()), 3)
        self.assertEqual(self.requests, [UPLOAD])
        self.assertEqual(self.transfer.call_count, 1)
        directory = os.getenv('MED1063_FIXTURE_DIR')
        if directory:
            # An opt-in consumer reads only HTTP coordinates, never the database.
            out = Path(directory) / scenario
            out.mkdir()
            (out / 'manifest.tmp').write_text(
                json.dumps(
                    {
                        'MED1063_SOURCES': json.dumps(ids),
                        'MED1063_TOKEN': BRIDGE_TOKEN,
                        'MED1063_URL': self.live_server_url + API + '/',
                    }
                )
            )
            (out / 'manifest.tmp').rename(out / 'manifest.json')
            deadline = time.monotonic() + 300
            while not (out / 'done').exists():
                self.assertLess(time.monotonic(), deadline, 'consumer timeout')
                time.sleep(0.1)
        self.assertEqual(acquisition.acquire(item(OLD)), 'LEGACY_REFERENCE')
        shared = snapshot(self.root)
        with patch.dict(os.environ, MEDIANEST_SINGLE_COPY='disabled'):
            caps = self.get('/capabilities')
            self.assertTrue(caps['singleCopy'])
            self.assertFalse(caps['singleCopyWrites'])
            self.assertTrue(HouseholdPolicy.objects.get().protected)
            self.assertTrue(acquisition.intercept(self.sources[0]))
            for pk in ids:
                state = self.get(f'/sources/{pk}/media')['data'][0]['singleCopy']
                self.assertTrue(state['complete'])
                self.assertEqual(state['fileId'], states[0]['fileId'])
            self.assertEqual(
                acquisition.acquire(item(UPLOAD.swapcase())), 'WRITER_PAUSED'
            )
            self.assertEqual(reference_count(ManagedUpload.objects.get()), 3)
            self.assertEqual(snapshot(self.root), shared)
        self.assertEqual(self.transfer.call_count, 1)
        self.assertEqual(self.snapshot(), self.before)
        self.assertEqual(acquisition.acquire(item(UPLOAD.swapcase())), 'COMPLETE')
        self.assertEqual(self.requests, [UPLOAD, UPLOAD.swapcase()])
        self.assertEqual(CreatorEpisode.objects.count(), 2)
        self.assertEqual(len(list(self.root.rglob('*.mkv'))), 3)
        self.assertEqual(self.snapshot(), self.before)

    def test_playlist_first(self):
        for media in self.sources:
            self.assertEqual(acquisition.acquire(media), 'COMPLETE')
        self.verify('playlist')

    def test_channel_first(self):
        for media in reversed(self.sources):
            self.assertEqual(acquisition.acquire(media), 'COMPLETE')
        self.verify('channel')

    def test_concurrent(self):
        started, finish = Event(), Event()

        def transfer(*args):
            started.set()
            self.assertTrue(finish.wait(10))
            return self.write(*args)

        def first_worker():
            try:
                return acquisition.acquire(self.sources[0])
            finally:
                connections.close_all()

        self.transfer.side_effect = transfer
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(first_worker)
            try:
                self.assertTrue(started.wait(10))
                for media in self.sources[1:]:
                    self.assertEqual(acquisition.acquire(media), 'JOINING')
            finally:
                finish.set()
            self.assertEqual(first.result(), 'COMPLETE')
        self.verify('concurrent')
