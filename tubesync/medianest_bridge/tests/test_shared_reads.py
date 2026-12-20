"""Authenticated HTTP views over disposable source rows, files and queues."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import UUID

from django.utils import timezone
from huey import MemoryHuey

from sync.choices import IndexSchedule
from sync.models import Media, Metadata, Source

from ..acquisition import acquire
from ..legacy_inventory import build_inventory
from ..models import HouseholdPolicy, ManagedUpload
from ..ownership import attach, detach, save_upload
from ..publication import proof
from .base import BridgeTestCase
from .test_acquisition import item as transfer_item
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
            self.assertEqual(item['singleCopyKind'], 'managed')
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
        unprotected = self.read(item)
        self.assertNotIn('singleCopy', unprotected)
        self.assertNotIn('singleCopyKind', unprotected)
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

    def test_protected_page_distinguishes_historical_and_unclaimed_rows(self):
        pending = self.item()
        old = Media(
            source=pending.source,
            key=UPLOAD.lower(),
            downloaded=True,
            media_file='video/old.mp4',
            downloaded_filesize=5,
        )
        partial = Media(source=pending.source, key=UPLOAD.swapcase(), downloaded=True)
        Media.objects.bulk_create([old, partial])
        page = self.get(source_url(pending.source_id) + '/media')
        items = {row['id']: row for row in page['data']}
        self.assertEqual(items[str(pending.pk)]['singleCopyKind'], 'unclaimed')
        self.assertEqual(items[str(old.pk)]['singleCopyKind'], 'historical')
        self.assertEqual(items[str(old.pk)]['relativePath'], 'video/old.mp4')
        self.assertEqual(items[str(partial.pk)]['singleCopyKind'], 'historical')
        for item in items.values():
            self.assertNotIn('singleCopy', item)
        self.assertFalse(ManagedUpload.objects.exists())

    def test_binding_with_unexpected_local_file_never_falls_back_to_history(self):
        media = self.item()
        attach(media)
        for downloaded in (False, True):
            Media.objects.filter(pk=media.pk).update(
                downloaded=downloaded,
                media_file='video/other.mp4',
                downloaded_filesize=6,
            )
            item = self.read(media)
            self.assertEqual(item['singleCopyKind'], 'managed')
            self.assertEqual(item['singleCopy']['outcome'], 'held')
            self.assertFalse(item['eligible'])
            self.assertIsNone(item['relativePath'])
            self.assertIsNone(item['sizeBytes'])

    def test_skip_before_binding_still_identifies_unclaimed_media(self):
        response = self.control(self.item(), 'skip')
        self.assertEqual(response.status_code, 202, response.content)
        self.assertEqual(response.json()['singleCopyKind'], 'unclaimed')
        self.assertNotIn('singleCopy', response.json())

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

    def assert_available(self, media, video, *, eligible):
        item = self.read(media)
        state = item['singleCopy']
        self.assertEqual(item['normalizedState'], 'downloaded')
        self.assertTrue(state['complete'])
        self.assertIn(state['outcome'], ('new', 'reused'))
        self.assertEqual(item['relativePath'], str(video.relative_to(self.root)))
        self.assertIsNone(item['error'])
        self.assertEqual(item['eligible'], eligible)

    def test_pause_and_resume_keep_a_complete_file_available(self):
        a, b = self.item(), self.item(direct=True)
        attach(a)
        video = self.complete(attach(b))
        for paused in (True, False):
            with self.subTest(paused=paused):
                response = self.client.patch(
                    source_url(a.source_id),
                    data=json.dumps({'paused': paused}),
                    content_type='application/json',
                    **self.auth_header(),
                )
                self.assertEqual(response.status_code, 200, response.content)
                self.assert_available(a, video, eligible=not paused)
                self.assert_available(b, video, eligible=True)

    def test_age_cap_keeps_a_complete_file_available(self):
        media = self.item()
        video = self.complete(attach(media))
        Source.objects.filter(pk=media.source_id).update(download_cap=3600)
        Media.objects.filter(pk=media.pk).update(
            published=timezone.now() - timezone.timedelta(days=1)
        )
        self.assert_available(media, video, eligible=False)
        # TubeSync also sets its automatic skip flag the next time it saves
        # a row older than the cap. That is not a request to withdraw it.
        with (
            patch('common.models.TaskHistory.schedule'),
            patch.object(Media, 'get_format_str', return_value='synthetic'),
        ):
            Media.objects.get(pk=media.pk).save()
        media.refresh_from_db()
        self.assertTrue(media.skip)
        self.assertFalse(media.manual_skip)
        self.assert_available(media, video, eligible=False)

    def test_manual_skip_stays_skipped_when_another_source_completes(self):
        skipped, other = self.item(), self.item(direct=True)
        attach(skipped)
        owner = attach(other)
        self.assertEqual(self.control(skipped, 'skip').status_code, 202)
        video = self.complete(owner)
        item = self.read(skipped)
        self.assertEqual(item['normalizedState'], 'skipped')
        self.assertTrue(item['singleCopy']['complete'])
        self.assertFalse(item['eligible'])
        self.assert_available(other, video, eligible=True)

    def test_retained_or_unfinished_files_are_not_made_available(self):
        pending, retained = self.item(), self.item(key=UPLOAD.lower())
        attach(pending)
        self.complete(attach(retained))
        detach(retained.pk)
        for media, outcome in ((pending, 'new'), (retained, 'retained')):
            for flags, status in (
                ({'index_schedule': IndexSchedule.NEVER}, 'ineligible'),
                ({'index_schedule': IndexSchedule.EVERY_HOUR}, None),
            ):
                with self.subTest(outcome=outcome, **flags):
                    Source.objects.filter(pk=media.source_id).update(**flags)
                    item = self.read(media)
                    self.assertEqual(item['singleCopy']['outcome'], outcome)
                    self.assertNotEqual(item['normalizedState'], 'downloaded')
                    if status:
                        self.assertEqual(item['normalizedState'], status)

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

    def test_queue_keeps_a_running_transfer_when_its_source_is_paused(self):
        running = transfer_item()
        make_download_task(running)
        Media.objects.filter(pk=running.pk).update(title='Running title')
        snapshots = []
        other = self.item(direct=True)
        Media.objects.filter(pk=other.pk).update(title='Own title', can_download=False)

        def transfer(media, owner, target):
            response = self.client.patch(
                source_url(media.source_id),
                data=json.dumps({'paused': True}),
                content_type='application/json',
                **self.auth_header(),
            )
            self.assertEqual(response.status_code, 200, response.content)
            snapshots.append(self.get(API + '/download-queue'))
            Media.objects.filter(pk=other.pk).update(can_download=True)
            self.assertEqual(acquire(other), 'JOINING')
            snapshots.append(self.get(API + '/download-queue'))
            target.write_bytes(b'fixture')
            return []

        with patch('medianest_bridge.acquisition.transfer', side_effect=transfer):
            self.assertEqual(acquire(running), 'COMPLETE')

        item = {'id': str(running.pk), 'title': 'Running title'}
        primary = str(running.source_id)
        for joined, result in enumerate(snapshots):
            with self.subTest(joined=joined):
                assert_matches_schema(self, result, 'DownloadQueue')
                self.assertEqual(
                    result['sources'],
                    [{'sourceId': primary, 'waiting': 0, 'active': [item]}],
                )
        self.assertEqual(snapshots[0]['sharedQueue'], {'waiting': [], 'active': []})
        occurrences = [
            {'sourceId': primary, **item},
            {
                'sourceId': str(other.source_id),
                'id': str(other.pk),
                'title': 'Own title',
            },
        ]
        self.assertEqual(
            snapshots[1]['sharedQueue'],
            {'waiting': [], 'active': [{'occurrences': occurrences}]},
        )
        self.assertEqual(self.get(API + '/download-queue')['sources'], [])

    def test_queue_keeps_a_claim_when_the_running_source_ages_out(self):
        running = transfer_item(download_cap=60)
        make_download_task(running)
        other = self.item(direct=True)
        snapshots = []

        def transfer(media, owner, target):
            clock.return_value = running.published + timezone.timedelta(seconds=60)
            self.assertEqual(acquire(other), 'JOINING')
            snapshots.append(self.get(API + '/download-queue'))
            make_download_task(other)
            snapshots.append(self.get(API + '/download-queue'))
            target.write_bytes(b'fixture')
            return []

        with (
            patch.object(timezone, 'now', return_value=running.published) as clock,
            patch('medianest_bridge.acquisition.transfer', side_effect=transfer),
        ):
            self.assertEqual(acquire(running), 'COMPLETE')

        occurrences = []
        for row, result in zip((running, other), snapshots, strict=True):
            with self.subTest(source=row.source_id):
                assert_matches_schema(self, result, 'DownloadQueue')
                primary = str(row.source_id)
                item = {'id': str(row.pk), 'title': row.key}
                occurrences.append({'sourceId': primary, **item})
                self.assertEqual(
                    result['sources'],
                    [{'sourceId': primary, 'waiting': 0, 'active': [item]}],
                )
        self.assertEqual(
            snapshots[0]['sharedQueue'],
            {'waiting': [], 'active': [{'occurrences': occurrences}]},
        )
        # An expired occurrence cannot be an alternative to a live eligible job.
        self.assertEqual(snapshots[1]['sharedQueue'], {'waiting': [], 'active': []})
        self.assertEqual(self.get(API + '/download-queue')['sources'], [])

    def test_queue_does_not_count_a_paused_task_before_claim_or_after_detach(self):
        paused, other = self.item(), self.item(direct=True)
        attach(paused)
        owner = attach(other)
        Source.objects.filter(pk=paused.source_id).update(
            index_schedule=IndexSchedule.NEVER, download_media=False
        )
        make_download_task(paused)

        def only_waiting():
            result = self.get(API + '/download-queue')
            self.assertEqual(
                result['sources'],
                [{'sourceId': str(other.source_id), 'waiting': 1, 'active': []}],
            )
            self.assertEqual(result['sharedQueue'], {'waiting': [], 'active': []})

        only_waiting()
        save_upload(owner, state='acquiring', creator_id=CREATOR)
        only_waiting()
        save_upload(owner, claim_token=UUID(int=1))
        # A claim belongs to the upload. It is not proof of membership.
        unbound = self.item(index_schedule=IndexSchedule.NEVER, download_media=False)
        make_download_task(unbound)
        Media.objects.filter(pk=paused.pk).update(manual_skip=True)
        only_waiting()
        Media.objects.filter(pk=paused.pk).update(manual_skip=False)
        detach(paused.pk)
        only_waiting()

    def test_queue_excludes_paused_worker_as_an_alternate_during_overlap(self):
        paused, other = sorted(
            (self.item(), self.item()), key=lambda media: media.source_id
        )
        attach(paused)
        owner = attach(other)
        save_upload(
            owner, state='acquiring', creator_id=CREATOR, claim_token=UUID(int=1)
        )
        Source.objects.filter(pk=paused.source_id).update(
            index_schedule=IndexSchedule.NEVER, download_media=False
        )
        for media in (paused, other):
            make_download_task(media)
        result = self.get(API + '/download-queue')
        self.assertEqual(result['sharedQueue'], {'waiting': [], 'active': []})
        active = [{'id': str(other.pk), 'title': other.title or other.key}]
        self.assertEqual(
            result['sources'],
            [{'sourceId': str(other.source_id), 'waiting': 0, 'active': active}],
        )

    def test_queue_alternate_links_survive_unlinked_primary_without_double_count(self):
        # Only MediaNest knows which of these two source IDs it has linked.
        first, other = sorted(
            [self.item(), self.item(direct=True)], key=lambda item: item.source_id
        )
        ids = [str(first.source_id), str(other.source_id)]
        Media.objects.bulk_create(
            [
                Media(
                    source=item.source,
                    key=UPLOAD.lower(),
                    can_download=True,
                    published=timezone.now(),
                )
                for item in (other, first)
            ]
        )
        Media.objects.filter(pk=first.pk).update(title='First title')
        Media.objects.filter(pk=other.pk).update(title=' Other title ')
        result = self.get(API + '/download-queue')
        self.assertEqual(
            result['sources'],
            [
                {'sourceId': ids[0], 'waiting': 2, 'active': []},
            ],
        )
        self.assertEqual(
            result['sharedQueue'],
            {
                'waiting': [{'sourceIds': ids, 'count': 2}],
                'active': [],
            },
        )

        # The running job takes priority even if it sorts last. Its waiting
        # alternate must have the linked occurrence's own ID and title.
        make_download_task(other)
        result = self.get(API + '/download-queue')
        running = {'id': str(other.pk), 'title': 'Other title'}
        self.assertEqual(
            result['sources'],
            [
                {'sourceId': ids[0], 'waiting': 1, 'active': []},
                {'sourceId': ids[1], 'waiting': 0, 'active': [running]},
            ],
        )
        self.assertEqual(
            result['sharedQueue'],
            {
                'waiting': [{'sourceIds': ids, 'count': 1}],
                'active': [
                    {
                        'occurrences': [
                            {'sourceId': ids[1], **running},
                            {
                                'sourceId': ids[0],
                                'id': str(first.pk),
                                'title': 'First title',
                            },
                        ]
                    }
                ],
            },
        )

    def test_protected_queue_matches_shared_consumer_fixture(self):
        # A/B overlap on two uploads and B/C on one. C is downloading the
        # fourth upload, so its occurrence precedes A's despite UUID order.
        def fixed_id(n):
            return UUID(f'11111111-1111-4111-8111-{n:012d}')

        a = self.item(uuid=fixed_id(1)).source
        b = self.item(uuid=fixed_id(2)).source
        c = self.item(uuid=fixed_id(3), key=UPLOAD.lower()).source

        def video(source, key, **kwargs):
            return Media(
                source=source,
                key=key,
                published=timezone.now(),
                can_download=True,
                **kwargs,
            )

        running = video(c, 'dQw4w9WgXcQ', uuid=fixed_id(30), title='Primary title')
        Media.objects.bulk_create(
            [
                video(b, UPLOAD.lower()),
                video(a, UPLOAD.swapcase()),
                video(b, UPLOAD.swapcase()),
                video(a, running.key, uuid=fixed_id(10), title='Alternate title'),
                running,
            ]
        )
        make_download_task(running)
        with patch(
            'medianest_bridge.download_queue._iso',
            return_value='2026-12-18T12:00:00.000Z',
        ):
            result = self.get(API + '/download-queue')
        fixture = Path(__file__).with_name('fixtures') / 'shared-queue.json'
        self.assertEqual(result, json.loads(fixture.read_text(encoding='utf-8')))
        assert_matches_schema(self, result, 'DownloadQueue')

    def test_queue_oversized_waiting_overlap_preserves_all_primary_work(self):
        # Exercise 25k distinct source pairs without inserting 50k records.
        # All jobs are already bound, so no legacy check or provider is needed.
        first, second = self.item(), self.item(direct=True)
        first_source, second_source = first.source, second.source
        first_source.pk = UUID(int=1, version=4)
        first.source = first_source
        for row in (first, second):
            row.stale_binding = False
            row.owner_state = 'new'
            row.owner_creator = None

        def rows(*args):
            for n in range(25000):
                first.key = second.key = f'{n:011d}'
                second_source.pk = UUID(int=n + 3, version=4)
                second.source = second_source
                first.pk, second.pk = (
                    UUID(int=2 * n + 1, version=4),
                    UUID(int=2 * n + 2, version=4),
                )
                yield first
                yield second

        with (
            patch('medianest_bridge.download_queue._media_rows', rows),
            patch(
                'medianest_bridge.download_queue._terminal_failures', return_value=set()
            ),
        ):
            result = self.get(API + '/download-queue')
        self.assertNotIn('sharedQueue', result.keys())
        self.assertEqual(result['physicalSizeBytes'], 0)
        self.assertEqual(
            result['sources'],
            [
                {'sourceId': str(first.source_id), 'waiting': 25000, 'active': []},
            ],
        )

    def test_queue_measures_full_wire_size_including_escaped_titles(self):
        running, alternate = self.item(), self.item()
        make_download_task(running)
        Media.objects.filter(pk=alternate.pk).update(title='🎬' * 200)
        response = self.client.get(API + '/download-queue', **self.auth_header())
        expected = response.json()
        self.assertIn('sharedQueue', expected)
        size = len(response.content)
        with patch('medianest_bridge.download_queue.MAX_QUEUE_BYTES', size):
            self.assertEqual(
                self.get(API + '/download-queue')['sharedQueue'],
                expected['sharedQueue'],
            )
        with patch('medianest_bridge.download_queue.MAX_QUEUE_BYTES', size - 1):
            result = self.get(API + '/download-queue')
        self.assertNotIn('sharedQueue', result)
        self.assertEqual(result['physicalSizeBytes'], expected['physicalSizeBytes'])
        self.assertEqual(result['sources'], expected['sources'])

    def test_queue_excludes_native_and_ineligible_alternates_even_on_override(self):
        @self.queue.task()
        def download_media_file(media_id, override=False):
            raise AssertionError('Reading a queue must not start work')

        primary, manual = self.item(), self.item(download_media=False)
        native = self.item(name='Native')
        paused = self.item(index_schedule=IndexSchedule.NEVER)
        skipped, complete, detached = self.item(), self.item(), self.item()
        Media.objects.filter(pk=skipped.pk).update(manual_skip=True)
        Media.objects.filter(pk=complete.pk).update(downloaded=True)
        attach(primary)
        attach(detached)
        detach(detached.pk)
        terminal = self.item()
        now = timezone.now()
        make_download_task(
            terminal,
            start_at=now - timezone.timedelta(minutes=1),
            end_at=now,
            failed_at=now,
        )
        for item in (manual, paused, skipped, complete, detached):
            self.queue.enqueue(download_media_file.s(str(item.pk), override=True))
        result = self.get(API + '/download-queue')
        ids = sorted([str(primary.source_id), str(manual.source_id)])
        self.assertEqual(
            result['sharedQueue'],
            {
                'waiting': [{'sourceIds': ids, 'count': 1}],
                'active': [],
            },
        )
        self.assertCountEqual(
            result['sources'],
            [
                {'sourceId': ids[0], 'waiting': 1, 'active': []},
                {'sourceId': str(native.source_id), 'waiting': 1, 'active': []},
            ],
        )

    def test_queue_active_keeps_attached_manual_pick_and_excludes_creator_conflict(
        self,
    ):
        running = self.item()
        manual = self.item(download_media=False)
        conflict = self.item()
        attach(running)
        attach(manual, override=True)
        owner = attach(conflict)
        save_upload(owner, state='acquiring', creator_id=CREATOR)
        Media.objects.filter(pk=conflict.pk).update(
            metadata=json.dumps({'channel_id': CREATOR.lower(), 'id': conflict.key})
        )
        make_download_task(running)
        result = self.get(API + '/download-queue')
        active = result['sharedQueue']['active']
        self.assertEqual(len(active), 1)
        self.assertEqual(
            [row['id'] for row in active[0]['occurrences']],
            [str(running.pk), str(manual.pk)],
        )
        self.assertEqual(sum(group['waiting'] for group in result['sources']), 0)

    def test_queue_omits_blocked_owners_even_with_a_stale_running_task(self):
        a, b = self.item(), self.item(direct=True)
        attach(a)
        owner = attach(b)
        make_download_task(a)
        for state in ('held', 'failed', 'missing', 'complete', 'deleting'):
            with self.subTest(state=state):
                save_upload(owner, state=state)
                result = self.get(API + '/download-queue')
                self.assertEqual(result['sources'], [])
                self.assertEqual(result['sharedQueue'], {'waiting': [], 'active': []})
        self.policy.protected = False
        self.policy.save()
        self.assertNotIn('sharedQueue', self.get(API + '/download-queue'))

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

    def legacy_reference(self, *, direct=True):
        original, second = self.item(), self.item(direct=direct)
        video = self.root / 'video' / f'Concert [{UPLOAD}].mkv'
        video.write_bytes(b'legacy')
        Media.objects.filter(pk=original.pk).update(
            downloaded=True,
            media_file=str(video.relative_to(self.root)),
            downloaded_filesize=6,
        )
        build_inventory(drained=True)
        return original, second, video

    def test_skip_refuses_a_downloaded_legacy_reference_in_another_source(self):
        original, second, video = self.legacy_reference()
        self.assertEqual(self.read(second)['normalizedState'], 'downloaded')
        response = self.control(second, 'skip')
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()['code'], 'MEDIA_DOWNLOADED')
        second.refresh_from_db()
        self.assertFalse(second.skip or second.manual_skip)
        self.assertEqual(self.read(second)['singleCopy']['outcome'], 'legacy')
        self.assertEqual(self.read(original)['singleCopyKind'], 'historical')
        self.assertEqual(video.read_bytes(), b'legacy')
        self.assertFalse(ManagedUpload.objects.exists())

    def test_retry_restores_a_skipped_legacy_reference_without_downloading(self):
        original, second, video = self.legacy_reference()
        Media.objects.filter(pk=second.pk).update(skip=True, manual_skip=True)
        self.assertEqual(self.read(second)['normalizedState'], 'skipped')
        self.assertEqual(self.control(second, 'skip').status_code, 202)
        with self.captureOnCommitCallbacks() as queued:
            response = self.control(second, 'retry')
        self.assertEqual(response.status_code, 202, response.content)
        self.assertEqual(response.json()['normalizedState'], 'downloaded')
        self.assertEqual(response.json()['singleCopy']['outcome'], 'legacy')
        self.assertEqual(queued, [])
        self.assertEqual(
            self.control(second, 'retry').json()['code'], 'MEDIA_DOWNLOADED'
        )
        self.assertEqual(self.read(original)['singleCopyKind'], 'historical')
        self.assertEqual(video.read_bytes(), b'legacy')
        self.assertFalse(ManagedUpload.objects.exists())

    def test_legacy_retry_rechecks_source_filters_without_saving_or_downloading(self):
        _, second, video = self.legacy_reference(direct=False)
        rows = Media.objects.filter(pk=second.pk)
        source = Source.objects.filter(pk=second.source_id)
        metadata = json.dumps({'id': UPLOAD, 'channel_id': CREATOR, 'duration': 60})
        for reason, title_filter, min_seconds, custom in (
            ('title', '^News', None, False),
            ('duration from metadata', '', 120, False),
            ('custom', '', None, True),
        ):
            with self.subTest(reason=reason):
                source.update(
                    filter_text=title_filter,
                    filter_seconds=min_seconds,
                    filter_seconds_min=True,
                )
                rows.update(
                    title='Concert',
                    metadata=metadata,
                    duration=None,
                    skip=True,
                    manual_skip=custom,
                )
                with (
                    patch('sync.filtering.filter_custom', return_value=custom),
                    patch.object(Media, 'save') as save,
                    self.captureOnCommitCallbacks() as queued,
                ):
                    response = self.control(second, 'retry')
                self.assertEqual(response.status_code, 409, response.content)
                self.assertEqual(response.json()['code'], 'MEDIA_BUSY')
                save.assert_not_called()
                self.assertEqual(queued, [])
                second.refresh_from_db()
                self.assertTrue(second.skip)
                self.assertEqual(second.manual_skip, custom)
                self.assertIsNone(second.duration)
                self.assertEqual(self.read(second)['singleCopyKind'], 'unclaimed')
        source.update(filter_text='^Concert', filter_seconds=30)
        with patch.object(Media, 'save') as save:
            response = self.control(second, 'retry')
        save.assert_not_called()
        self.assertEqual(response.status_code, 202, response.content)
        self.assertEqual(response.json()['normalizedState'], 'downloaded')
        self.assertEqual(video.read_bytes(), b'legacy')
        self.assertFalse(ManagedUpload.objects.exists())

    def test_legacy_retry_does_not_compact_stored_metadata_to_check_duration(self):
        _, second, _ = self.legacy_reference(direct=False)
        source = Source.objects.filter(pk=second.source_id)
        source.update(filter_seconds=120, filter_seconds_min=True)
        Media.objects.filter(pk=second.pk).update(
            skip=True,
            manual_skip=True,
            duration=None,
            metadata=json.dumps({'_using_table': True}),
        )
        stored = {'id': UPLOAD, 'duration': 60, 'heatmap': list(range(100))}
        metadata = Metadata.objects.create(media=second, key=UPLOAD, value=stored)
        with self.settings(SHRINK_OLD_MEDIA_METADATA=True):
            refused = self.control(second, 'retry')
            self.assertEqual(refused.status_code, 409, refused.content)
            self.assertEqual(refused.json()['code'], 'MEDIA_BUSY')
            second.refresh_from_db()
            self.assertTrue(second.skip and second.manual_skip)
            self.assertIsNone(second.duration)
            metadata.refresh_from_db()
            self.assertEqual(metadata.value, stored)
            source.update(filter_seconds=30)
            restored = self.control(second, 'retry')
            self.assertEqual(restored.status_code, 202, restored.content)
            self.assertEqual(restored.json()['normalizedState'], 'downloaded')
            metadata.refresh_from_db()
            self.assertEqual(metadata.value, stored)

    def test_retry_cannot_override_an_age_cap_to_restore_a_legacy_reference(self):
        _, second, _ = self.legacy_reference()
        Source.objects.filter(pk=second.source_id).update(download_cap=3600)
        Media.objects.filter(pk=second.pk).update(
            skip=True,
            manual_skip=True,
            published=timezone.now() - timezone.timedelta(days=1),
        )
        self.assertEqual(self.control(second, 'retry').json()['code'], 'MEDIA_BUSY')
        second.refresh_from_db()
        self.assertTrue(second.skip and second.manual_skip)
        self.assertEqual(self.read(second)['singleCopyKind'], 'unclaimed')
        self.assertFalse(ManagedUpload.objects.exists())

    def test_retry_keeps_the_skip_when_legacy_evidence_is_stale(self):
        _, second, video = self.legacy_reference()
        Media.objects.filter(pk=second.pk).update(skip=True, manual_skip=True)
        video.write_bytes(b'changed')
        self.assertEqual(self.control(second, 'retry').json()['code'], 'MEDIA_BUSY')
        second.refresh_from_db()
        self.assertTrue(second.skip and second.manual_skip)
        self.assertFalse(ManagedUpload.objects.exists())

    def test_second_source_references_verified_legacy_bytes_without_adoption(self):
        original, second, video = self.legacy_reference()
        self.assertEqual(self.read(second)['singleCopy']['outcome'], 'legacy')
        for item in (original, second):
            self.assertEqual(self.get(source_url(item.source_id))['sizeBytes'], 6)
        self.assertEqual(self.get(API + '/download-queue')['physicalSizeBytes'], 0)
        video.write_bytes(b'changed')
        for item in (original, second):
            self.assertIsNone(self.get(source_url(item.source_id))['sizeBytes'])
        self.assertFalse(ManagedUpload.objects.exists())

    def test_legacy_reference_lasts_only_while_the_occurrence_is_eligible(self):
        # Unlike a managed file, a legacy file has no membership to keep.
        original, second = self.item(), self.item()
        video = self.root / 'video' / f'Concert [{UPLOAD}].mkv'
        video.write_bytes(b'legacy')
        path = str(video.relative_to(self.root))
        Media.objects.filter(pk=original.pk).update(
            downloaded=True, media_file=path, downloaded_filesize=6
        )
        build_inventory(drained=True)
        rows = Media.objects.filter(pk=second.pk)
        sources = Source.objects.filter(pk__in=(original.source_id, second.source_id))
        old = timezone.now() - timezone.timedelta(days=1)
        for reason, exclude, restore, status in (
            (
                'paused',
                lambda: sources.update(index_schedule=IndexSchedule.NEVER),
                lambda: sources.update(index_schedule=IndexSchedule.EVERY_HOUR),
                'discovered',
            ),
            (
                'age cap',
                lambda: (sources.update(download_cap=3600), rows.update(published=old)),
                lambda: sources.update(download_cap=0),
                'discovered',
            ),
            (
                'automatic skip',
                lambda: rows.update(skip=True),
                lambda: rows.update(skip=False),
                'skipped',
            ),
        ):
            with self.subTest(reason=reason):
                exclude()
                item = self.read(second)
                self.assertEqual(item['singleCopyKind'], 'unclaimed')
                self.assertNotIn('singleCopy', item)
                self.assertEqual(item['normalizedState'], status)
                self.assertFalse(item['eligible'])
                self.assertIsNone(item['relativePath'])
                self.assertEqual(self.get(source_url(second.source_id))['sizeBytes'], 0)
                # The row that downloaded the file never depends on eligibility.
                item = self.read(original)
                self.assertEqual(item['singleCopyKind'], 'historical')
                self.assertEqual(item['normalizedState'], 'downloaded')
                self.assertEqual(item['relativePath'], path)
                restore()
                item = self.read(second)
                self.assertEqual(item['singleCopy']['outcome'], 'legacy')
                self.assertEqual(item['normalizedState'], 'downloaded')
                self.assertEqual(item['relativePath'], path)
        self.assertEqual(video.read_bytes(), b'legacy')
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
        Media.objects.filter(pk=media.pk).update(skip=True, manual_skip=True)
        self.assertEqual(self.control(media, 'retry').json()['code'], 'MEDIA_BUSY')
        media.refresh_from_db()
        self.assertTrue(media.skip and media.manual_skip)

    def test_skip_retry_pause_resume_affect_only_one_occurrence(self):
        a, b = self.item(), self.item(direct=True)
        attach(a)
        attach(b)
        skipped = self.control(a, 'skip')
        self.assertEqual(skipped.status_code, 202, skipped.content)
        self.assertEqual(skipped.json()['normalizedState'], 'skipped')
        self.assertEqual(skipped.json()['singleCopyKind'], 'managed')
        self.assertFalse(self.read(a)['eligible'])
        self.assertTrue(self.read(b)['eligible'])
        # The fixture has identity metadata only, no provider formats.
        with patch.object(Media, 'get_format_str', return_value='synthetic'):
            retry = self.control(a, 'retry')
        self.assertEqual(retry.status_code, 202, retry.content)
        self.assertEqual(retry.json()['singleCopyKind'], 'managed')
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
