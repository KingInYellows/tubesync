"""Authenticated HTTP views over disposable source rows, files and queues."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from huey import MemoryHuey

from sync.models import Media

from ..legacy_inventory import build_inventory
from ..models import HouseholdPolicy, ManagedUpload
from ..ownership import attach, detach, save_upload
from ..publication import proof
from .base import BridgeTestCase
from .test_endpoints import assert_matches_schema
from .test_mapping import make_download_task
from .test_ownership import UPLOAD, occurrence
from .test_source_controls import API, media_url, source_url

CREATOR = 'UC' + 'A' * 22


class SharedReadTests(BridgeTestCase):
    def setUp(self):
        super().setUp()
        self.base = Path(self.enterContext(TemporaryDirectory()))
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
        for module in ('legacy_inventory', 'download_queue'):
            self.enterContext(
                patch(f'medianest_bridge.{module}.get_queue', return_value=self.queue)
            )
        self.enable_bridge(MEDIANEST_BRIDGE_READ_ONLY='false')
        self.enterContext(patch.dict(os.environ, MEDIANEST_SINGLE_COPY='enabled'))
        self.policy = HouseholdPolicy.objects.create(protected=True)
        build_inventory(drained=True)

    def item(self, **options):
        media = occurrence(**options)
        media.metadata = json.dumps({'id': media.key, 'channel_id': CREATOR})
        media.can_download = True
        Media.objects.filter(pk=media.pk).update(
            metadata=media.metadata, can_download=True
        )
        return media

    def complete(self, owner):
        relative = f'video/creator-{CREATOR}/Season 2026/s2026e010101 - Concert [{owner.upload_id}].mkv'
        video = self.root / relative
        video.parent.mkdir(parents=True, exist_ok=True)
        video.write_bytes(b'synthetic')
        save_upload(
            owner,
            state='complete',
            creator_id=CREATOR,
            policy_version=2,
            sponsor_block=False,
            relative_path=relative,
            size_bytes=9,
            sidecars=[{'language': 'en', 'automatic': False, 'state': 'ready'}],
            manifest={'files': {relative: proof(video)}},
        )
        return video

    def get(self, url):
        response = self.client.get(url, **self.auth_header())
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def read(self, media):
        item = self.get(source_url(media.source_id) + '/media')['data'][0]
        assert_matches_schema(self, item, 'MediaItem')
        if 'singleCopy' in item:
            state = item['singleCopy']
            assert_matches_schema(self, state, 'SingleCopyState')
            self.assertEqual(item['relativePath'], state['relativePath'])
            self.assertEqual(item['sizeBytes'], state['sizeBytes'])
            self.assertEqual(state['occurrenceId'], str(media.pk))
            self.assertEqual(state['uploadId'], media.key)
        return item

    def control(self, media, action):
        return self.client.post(
            media_url(media.source_id, media.pk, action), **self.auth_header()
        )

    def test_disabled_unprotected_and_rollback(self):
        item = self.item()
        self.policy.protected = False
        self.policy.save()
        caps = self.get(API + '/capabilities')
        self.assertFalse(caps['singleCopy'])
        self.assertFalse(caps['singleCopyWrites'])
        self.assertNotIn('singleCopy', self.read(item))
        self.policy.protected = True
        self.policy.save()
        self.complete(attach(item))
        self.assertTrue(self.get(API + '/capabilities')['singleCopyWrites'])
        with patch.dict(os.environ, MEDIANEST_SINGLE_COPY='disabled'):
            caps = self.get(API + '/capabilities')
            self.assertTrue(caps['singleCopy'])
            self.assertFalse(caps['singleCopyWrites'])
            self.assertFalse(caps['deleteSourceFiles'])
            self.assertTrue(self.read(item)['singleCopy']['complete'])
            self.assertEqual(
                self.control(self.item(key=UPLOAD.lower()), 'retry').status_code, 503
            )

    def test_one_file_three_sources_and_retained_physical_total(self):
        a, b, c = self.item(), self.item(direct=True), self.item()
        attach(a)
        attach(b)
        owner = attach(c)
        self.assertEqual(self.read(a)['singleCopy']['outcome'], 'new')
        self.assertEqual(self.read(b)['singleCopy']['outcome'], 'joining')
        video = self.complete(owner)
        for i, media in enumerate((a, b, c)):
            item = self.read(media)
            state = item['singleCopy']
            self.assertEqual(item['normalizedState'], 'downloaded')
            self.assertEqual(state['fileId'], str(owner.pk))
            self.assertEqual(state['outcome'], 'new' if i == 0 else 'reused')
            self.assertEqual(state['referenceCount'], 3)
            self.assertEqual(state['relativePath'], str(video.relative_to(self.root)))
            self.assertEqual(state['sidecars'][0]['state'], 'ready')
            self.assertFalse(state['sponsorBlock'])
            self.assertEqual(self.get(source_url(media.source_id))['sizeBytes'], 9)
        queue = self.get(API + '/download-queue')
        self.assertEqual(queue['physicalSizeBytes'], 9)
        self.assertEqual(queue['sources'], [])
        for action in ('retry', 'skip'):
            self.assertEqual(self.control(c, action).json()['code'], 'MEDIA_DOWNLOADED')
        for media in (a, b, c):
            detach(media.pk)
            Media.objects.filter(pk=media.pk).update(skip=True, manual_skip=True)
        self.assertEqual(self.read(a)['singleCopy']['outcome'], 'retained')
        self.assertEqual(self.get(API + '/download-queue')['physicalSizeBytes'], 9)
        self.assertEqual(self.get(source_url(a.source_id))['sizeBytes'], 0)
        self.assertEqual(self.control(c, 'retry').json()['code'], 'MEDIA_BUSY')

    def test_conflict_and_missing_file_cannot_be_playable(self):
        first, other = self.item(), self.item()
        attach(first)
        video = self.complete(attach(other))
        Media.objects.filter(pk=other.pk).update(
            metadata=json.dumps({'channel_id': CREATOR.lower(), 'id': other.key})
        )
        conflict = self.read(other)['singleCopy']
        self.assertEqual(conflict['reason'], 'CREATOR_CONFLICT')
        self.assertIsNone(conflict['relativePath'])
        self.assertTrue(self.read(first)['singleCopy']['complete'])
        video.unlink()
        missing = self.read(first)['singleCopy']
        self.assertEqual(missing['outcome'], 'missing')
        self.assertFalse(missing['complete'])
        self.assertIsNone(missing['relativePath'])
        self.assertIsNone(self.get(source_url(first.source_id))['sizeBytes'])
        self.assertIsNone(self.get(API + '/download-queue')['physicalSizeBytes'])

    def test_changed_video_invalidates_totals_even_with_other_verified_files(self):
        first = self.item()
        video = self.complete(attach(first))
        self.complete(attach(self.item(key=UPLOAD.lower())))
        self.assertEqual(self.get(API + '/download-queue')['physicalSizeBytes'], 18)
        replacement = video.with_suffix('.part')
        replacement.write_bytes(b'different')
        replacement.replace(video)
        self.assertEqual(self.read(first)['singleCopy']['reason'], 'FILE_MISSING')
        self.assertIsNone(self.get(source_url(first.source_id))['sizeBytes'])
        self.assertIsNone(self.get(API + '/download-queue')['physicalSizeBytes'])

    def test_queue_coalesces_pending_and_active_without_merging_case(self):
        a, b = self.item(), self.item(direct=True)
        self.item(key=UPLOAD.lower())
        groups = self.get(API + '/download-queue')['sources']
        self.assertEqual(sum(g['waiting'] for g in groups), 2)
        make_download_task(a)
        make_download_task(b)
        groups = self.get(API + '/download-queue')['sources']
        self.assertEqual(sum(g['waiting'] for g in groups), 1)
        self.assertEqual(sum(len(g['active']) for g in groups), 1)

    def test_legacy_is_read_only_and_unavailable_storage_holds_claims(self):
        item = self.item()
        original = self.root / 'video' / f'Concert [{UPLOAD}].mkv'
        original.write_bytes(b'legacy')
        original.with_suffix('.nfo').write_text(
            f'<episodedetails><id>{UPLOAD}</id></episodedetails>'
        )
        build_inventory(drained=True)
        state = self.read(item)['singleCopy']
        self.assertEqual(state['outcome'], 'legacy')
        self.assertIsNone(state['fileId'])
        self.assertEqual(self.control(item, 'retry').json()['code'], 'MEDIA_DOWNLOADED')
        self.assertEqual(self.get(API + '/download-queue')['sources'], [])
        self.assertEqual(self.get(API + '/download-queue')['physicalSizeBytes'], 0)
        self.assertEqual(self.get(source_url(item.source_id))['sizeBytes'], 6)
        (self.root / 'video').rename(self.root / 'unmounted')
        self.assertIsNone(self.get(source_url(item.source_id))['sizeBytes'])
        self.assertIsNone(self.get(API + '/download-queue')['physicalSizeBytes'])
        self.assertFalse(self.get(API + '/capabilities')['singleCopyWrites'])
        self.assertEqual(self.read(item)['singleCopy']['outcome'], 'held')
        self.assertFalse(ManagedUpload.objects.exists())

    def test_second_source_references_verified_legacy_bytes_without_adoption(self):
        original, second = self.item(), self.item(direct=True)
        video = self.root / 'video' / f'Concert [{UPLOAD}].mkv'
        video.write_bytes(b'legacy')
        Media.objects.filter(pk=original.pk).update(
            downloaded=True,
            media_file=str(video.relative_to(self.root)),
            downloaded_filesize=6,
        )
        build_inventory(drained=True)
        self.assertEqual(self.read(second)['singleCopy']['outcome'], 'legacy')
        for item in (original, second):
            self.assertEqual(self.get(source_url(item.source_id))['sizeBytes'], 6)
        self.assertEqual(self.get(API + '/download-queue')['physicalSizeBytes'], 0)
        video.write_bytes(b'changed')
        for item in (original, second):
            self.assertIsNone(self.get(source_url(item.source_id))['sizeBytes'])
        self.assertFalse(ManagedUpload.objects.exists())

    def test_ambiguous_legacy_reference_has_no_asserted_size(self):
        media = self.item()
        for name in ('Clip', 'Copy'):
            path = self.root / 'video' / f'{name} [{UPLOAD}].mkv'
            path.write_bytes(b'legacy')
            path.with_suffix('.nfo').write_text(
                f'<episodedetails><id>{UPLOAD}</id></episodedetails>'
            )
        build_inventory(drained=True)
        self.assertEqual(self.read(media)['singleCopy']['outcome'], 'held')
        self.assertIsNone(self.get(source_url(media.source_id))['sizeBytes'])

    def test_skip_retry_pause_resume_affect_only_one_occurrence(self):
        a, b = self.item(), self.item(direct=True)
        attach(a)
        attach(b)
        skipped = self.control(a, 'skip')
        self.assertEqual(skipped.status_code, 202, skipped.content)
        self.assertEqual(skipped.json()['normalizedState'], 'skipped')
        self.assertFalse(self.read(a)['eligible'])
        self.assertTrue(self.read(b)['eligible'])
        # The fixture has identity metadata only, no provider formats.
        with patch.object(Media, 'get_format_str', return_value='synthetic'):
            retry = self.control(a, 'retry')
        self.assertEqual(retry.status_code, 202, retry.content)
        self.assertEqual(
            retry.json()['singleCopy']['fileId'], self.read(b)['singleCopy']['fileId']
        )
        for paused in (True, False):
            result = self.client.patch(
                source_url(a.source_id),
                data=json.dumps({'paused': paused}),
                content_type='application/json',
                **self.auth_header(),
            )
            self.assertEqual(result.status_code, 200, result.content)
            self.assertEqual(result.json()['settings']['paused'], paused)
            self.assertTrue(self.read(b)['eligible'])
            self.assertEqual(self.read(a)['eligible'], not paused)
            if paused:
                self.assertEqual(
                    self.control(a, 'retry').json()['code'], 'SOURCE_PAUSED'
                )
