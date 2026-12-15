'''
    Contract 1.6.0 (MED-809, MED-810, MED-813, MediaNest ADR-0038):
    PATCH /sources/{uuid} (pause, resume, schedule), POST
    /sources/{uuid}/media/{id}/retry and /skip, Source.settings and
    MediaItem.failureKind.
'''
import contextlib
import json
import tempfile
import uuid
from pathlib import Path
from typing import ClassVar
from unittest.mock import PropertyMock, patch

from django.db import transaction
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from common.models import TaskHistory
from sync.choices import IndexSchedule, TaskQueue, Val, YouTube_SourceType
from sync.models import Media, Source
from sync.tasks import download_media_file, download_media_metadata, refresh_formats

from .. import failure_kind, mapping, pause
from ..sync_dedup import find_pending_or_running_index_task
from .base import BridgeTestCase, BridgeTransactionTestCase
from .test_delete_sources import temp_download_root
from .test_endpoints import assert_matches_schema
from .test_mapping import make_download_task

API = '/api/medianest/v1'
KEY = 'UCabcdefghijklmnopqrstuv'
HOURLY = Val(IndexSchedule.EVERY_HOUR)
DAILY = Val(IndexSchedule.EVERY_24_HOURS)
WEEKLY = Val(IndexSchedule.EVERY_7_DAYS)
NEVER = Val(IndexSchedule.NEVER)


# Contract 1.9.0 (MED-931): what Source.settings reports for a source
# made with TubeSync's own model defaults (make_source() below).
MODEL_DEFAULT_MEDIA_SETTINGS = {
    'downloadSubtitles': False, 'includeAutoSubtitles': False,
    'subtitleLanguages': ['en'],
    'sponsorBlock': True,
    'sponsorBlockCategories': [
        'sponsor', 'intro', 'outro', 'selfpromo', 'preview', 'filler',
        'interaction', 'music_offtopic', 'hook',
    ],
}


def source_url(source_uuid):
    return f'{API}/sources/{source_uuid}'


def media_url(source_uuid, media_id, action):
    return f'{API}/sources/{source_uuid}/media/{media_id}/{action}'


def make_source(**overrides):
    fields = dict(
        source_type=Val(YouTube_SourceType.CHANNEL_ID),
        key=KEY, name=f'acq-src-{KEY}', directory=f'acq-src-{KEY}',
        index_schedule=HOURLY,
    )
    fields.update(overrides)
    return Source.objects.create(**fields)


def make_media(source, **overrides):
    fields = dict(source=source, key='dQw4w9WgXcQ', title='A video', published=timezone.now())
    fields.update(overrides)
    return Media.objects.create(**fields)


class ControlsTestMixin:

    def setUp(self):
        super().setUp()
        self._config_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._config_dir.cleanup)
        settings_ctx = override_settings(CONFIG_BASE_DIR=Path(self._config_dir.name))
        settings_ctx.enable()
        self.addCleanup(settings_ctx.disable)

    def committed(self):
        '''Each request commits in production: run what it queues on commit.
        A TransactionTestCase commits for real and runs them itself.'''
        capture = getattr(self, 'captureOnCommitCallbacks', None)
        return capture(execute=True) if capture else contextlib.nullcontext()

    def patch_json(self, url, body, **extra):
        with self.committed():
            return self.client.patch(
                url, data=json.dumps(body), content_type='application/json',
                **self.auth_header(), **extra,
            )

    def post(self, url):
        with self.committed():
            return self.client.post(url, **self.auth_header())

    def writable(self):
        self.enable_bridge(MEDIANEST_BRIDGE_READ_ONLY='false')


class PauseResumeTestCase(ControlsTestMixin, BridgeTestCase):

    def test_pause_stops_indexing_and_downloads(self):
        self.writable()
        source = make_source()
        response = self.patch_json(source_url(source.pk), {'paused': True})
        self.assertEqual(response.status_code, 200)
        body = json.loads(response.content)
        assert_matches_schema(self, body, 'Source')
        assert_matches_schema(self, body['settings'], 'SourceSettings')
        self.assertEqual(body['normalizedState'], 'paused')
        self.assertTrue(body['settings']['paused'])
        self.assertEqual(body['settings']['indexSchedule'], HOURLY)
        self.assertFalse(body['settings']['downloadMedia'])
        self.assertIsNotNone(body['settings']['pausedAt'])
        source.refresh_from_db()
        self.assertEqual(source.index_schedule, NEVER)
        self.assertFalse(source.download_media)
        self.assertTrue(source.index_videos)
        self.assertFalse(source.is_active)

    def test_get_reports_settings(self):
        self.enable_bridge()
        source = make_source(index_schedule=WEEKLY)
        body = json.loads(self.client.get(source_url(source.pk), **self.auth_header()).content)
        self.assertEqual(body['settings'], {
            'paused': False, 'pausedAt': None,
            'indexSchedule': WEEKLY, 'downloadMedia': True,
            'includeShorts': False, 'includeLivestreams': False, 'downloadCapDays': None,
            **MODEL_DEFAULT_MEDIA_SETTINGS,
        })

    def test_pause_twice_keeps_the_first_record(self):
        self.writable()
        source = make_source()
        first = json.loads(self.patch_json(source_url(source.pk), {'paused': True}).content)
        second = json.loads(self.patch_json(source_url(source.pk), {'paused': True}).content)
        self.assertEqual(first['settings'], second['settings'])
        self.assertEqual(second['settings']['indexSchedule'], HOURLY)

    def test_pause_of_a_source_set_to_never_index_in_tubesync_turns_downloads_off(self):
        # CodeRabbit review on #86: a source set to never index in
        # TubeSync's own UI already reads as paused, but its downloads are
        # still on until the bridge pauses it.
        self.writable()
        source = make_source(index_schedule=NEVER)
        body = json.loads(self.patch_json(source_url(source.pk), {'paused': True}).content)
        self.assertTrue(body['settings']['paused'])
        self.assertFalse(body['settings']['downloadMedia'])
        source.refresh_from_db()
        self.assertFalse(source.download_media)
        self.patch_json(source_url(source.pk), {'paused': False})
        source.refresh_from_db()
        self.assertTrue(source.download_media)
        self.assertEqual(source.index_schedule, pause.default_schedule(source))

    def test_pause_after_a_schedule_only_change_still_turns_downloads_off(self):
        # CodeRabbit review on #86: a schedule-only PATCH on a source set
        # to never index in TubeSync stages a record without pausedAt; a
        # later pause must still turn downloads off and keep that schedule.
        self.writable()
        source = make_source(index_schedule=NEVER)
        self.patch_json(source_url(source.pk), {'indexSchedule': WEEKLY})
        source.refresh_from_db()
        self.assertTrue(source.download_media)
        body = json.loads(self.patch_json(source_url(source.pk), {'paused': True}).content)
        self.assertFalse(body['settings']['downloadMedia'])
        self.assertIsNotNone(body['settings']['pausedAt'])
        self.assertEqual(body['settings']['indexSchedule'], WEEKLY)
        source.refresh_from_db()
        self.assertFalse(source.download_media)
        self.patch_json(source_url(source.pk), {'paused': False})
        source.refresh_from_db()
        self.assertTrue(source.download_media)
        self.assertEqual(source.index_schedule, WEEKLY)

    def test_a_source_that_indexes_nothing_can_still_be_resumed(self):
        # CodeRabbit review on #86.
        self.writable()
        source = make_source(index_videos=False, index_streams=False)
        body = json.loads(self.patch_json(source_url(source.pk), {'paused': True}).content)
        self.assertTrue(body['settings']['paused'])
        body = json.loads(self.patch_json(source_url(source.pk), {'paused': False}).content)
        self.assertFalse(body['settings']['paused'])
        source.refresh_from_db()
        self.assertEqual(source.index_schedule, HOURLY)
        self.assertTrue(source.download_media)

    def test_resume_restores_the_schedule_and_asks_for_an_index(self):
        self.writable()
        source = make_source()
        self.patch_json(source_url(source.pk), {'paused': True})
        TaskHistory.objects.all().delete()
        response = self.patch_json(source_url(source.pk), {'paused': False})
        self.assertEqual(response.status_code, 200)
        body = json.loads(response.content)
        self.assertNotEqual(body['normalizedState'], 'paused')
        self.assertEqual(body['settings'], {
            'paused': False, 'pausedAt': None,
            'indexSchedule': HOURLY, 'downloadMedia': True,
            'includeShorts': False, 'includeLivestreams': False, 'downloadCapDays': None,
            **MODEL_DEFAULT_MEDIA_SETTINGS,
        })
        source.refresh_from_db()
        self.assertEqual(source.index_schedule, HOURLY)
        self.assertTrue(source.download_media)
        self.assertFalse(list(pause.record_dir().glob('*.json')))
        self.assertIsNotNone(find_pending_or_running_index_task(str(source.pk)))

    def test_a_resume_whose_commit_fails_keeps_the_record(self):
        # MED-851 item 6: for a source with both indexing flags off, the
        # record is the only thing that says it is paused.
        self.writable()
        source = make_source(index_videos=False, index_streams=False)
        self.patch_json(source_url(source.pk), {'paused': True})

        class CommitFailed(Exception):
            pass

        with (
            self.captureOnCommitCallbacks(execute=True) as callbacks,
            self.assertRaises(CommitFailed),
            transaction.atomic(),
        ):
            pause.apply_update(source.pk, paused=False)
            raise CommitFailed
        self.assertEqual(callbacks, [])
        source.refresh_from_db()
        self.assertEqual(source.index_schedule, NEVER)
        self.assertTrue(pause.is_paused(source))
        self.assertIsNotNone(pause.read_record(source))
        body = json.loads(self.patch_json(source_url(source.pk), {'paused': False}).content)
        self.assertFalse(body['settings']['paused'])
        self.assertFalse(list(pause.record_dir().glob('*.json')))

    def test_a_failed_index_request_still_resumes_and_clears_the_record(self):
        # cubic review on #93: the index request runs after commit; if it
        # fails, the resume stands and the pause record still goes.
        self.writable()
        source = make_source()
        self.patch_json(source_url(source.pk), {'paused': True})
        with (
            self.captureOnCommitCallbacks(execute=True),
            patch.object(pause, 'schedule_sync_now_index', side_effect=RuntimeError('boom')),
        ):
            response = self.patch_json(source_url(source.pk), {'paused': False})
        self.assertEqual(response.status_code, 200, response.content)
        source.refresh_from_db()
        self.assertFalse(pause.is_paused(source))
        self.assertFalse(list(pause.record_dir().glob('*.json')))

    def test_a_resume_leaves_the_record_of_a_pause_that_followed_it(self):
        # MED-851 item 6: the record goes only if it is still the one the
        # resume read.
        self.writable()
        source = make_source()
        self.patch_json(source_url(source.pk), {'paused': True})
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            pause.apply_update(source.pk, paused=False)
        # The index request, then the record cleanup.
        self.assertEqual(len(callbacks), 2)
        pause.apply_update(source.pk, paused=True, index_schedule=WEEKLY)
        callbacks[-1]()
        source.refresh_from_db()
        record = pause.read_record(source)
        self.assertIsNotNone(record)
        self.assertEqual(record['indexSchedule'], WEEKLY)
        self.assertTrue(pause.is_paused(source))

    def test_a_failed_record_cleanup_does_not_fail_the_resume(self):
        # cubic review on #92: the resume is already committed.
        from django.db import OperationalError

        self.writable()
        source = make_source()
        self.patch_json(source_url(source.pk), {'paused': True})
        with patch.object(pause, '_remove_matching_record',
                          side_effect=OperationalError('database is locked')):
            response = self.patch_json(source_url(source.pk), {'paused': False})
        self.assertEqual(response.status_code, 200)
        source.refresh_from_db()
        self.assertEqual(source.index_schedule, HOURLY)

    def test_retry_queues_its_work_only_after_the_unskip_commits(self):
        # cubic review on #92: a worker must not read the row while the
        # retry's un-skip is still uncommitted.
        self.writable()
        media = make_media(make_source(key='UCyyyyyyyyyyyyyyyyyyyyyy', name='y', directory='y'))
        Media.objects.filter(pk=media.pk).update(skip=True, manual_skip=True)
        fetches = lambda: [
            c for c in schedule.call_args_list if c.args[0] is download_media_metadata
        ]
        with patch.object(TaskHistory, 'schedule') as schedule:
            with self.captureOnCommitCallbacks(execute=False) as callbacks:
                self.client.post(media_url(media.source_id, media.pk, 'retry'), **self.auth_header())
            self.assertFalse(fetches())
            self.assertTrue(callbacks)
            for callback in callbacks:
                callback()
            self.assertEqual(len(fetches()), 1)

    def test_resume_keeps_a_source_that_did_not_download_index_only(self):
        self.writable()
        source = make_source(download_media=False)
        self.patch_json(source_url(source.pk), {'paused': True})
        self.patch_json(source_url(source.pk), {'paused': False})
        source.refresh_from_db()
        self.assertFalse(source.download_media)

    def test_resume_with_no_record_uses_the_default_schedule(self):
        self.enable_bridge(
            MEDIANEST_BRIDGE_READ_ONLY='false', MEDIANEST_BRIDGE_SOURCE_DEFAULTS='{}',
        )
        # Set to "never" in TubeSync's own UI: paused, with no record.
        source = make_source(index_schedule=NEVER, download_media=False)
        body = json.loads(self.client.get(source_url(source.pk), **self.auth_header()).content)
        self.assertEqual(body['normalizedState'], 'paused')
        self.assertIsNone(body['settings']['pausedAt'])
        self.assertEqual(body['settings']['indexSchedule'], DAILY)
        self.patch_json(source_url(source.pk), {'paused': False})
        source.refresh_from_db()
        self.assertEqual(source.index_schedule, DAILY)
        self.assertTrue(source.download_media)

    def test_unreadable_record_falls_back_to_the_default(self):
        self.enable_bridge(MEDIANEST_BRIDGE_READ_ONLY='false', MEDIANEST_BRIDGE_SOURCE_DEFAULTS='{}')
        source = make_source()
        self.patch_json(source_url(source.pk), {'paused': True})
        (pause.record_dir() / f'{source.pk}.json').write_text('{not json', encoding='utf-8')
        self.patch_json(source_url(source.pk), {'paused': False})
        source.refresh_from_db()
        self.assertEqual(source.index_schedule, DAILY)

    def test_schedule_while_paused_sets_what_resume_brings_back(self):
        self.writable()
        source = make_source()
        self.patch_json(source_url(source.pk), {'paused': True})
        body = json.loads(self.patch_json(source_url(source.pk), {'indexSchedule': WEEKLY}).content)
        self.assertEqual(body['normalizedState'], 'paused')
        self.assertEqual(body['settings']['indexSchedule'], WEEKLY)
        source.refresh_from_db()
        self.assertEqual(source.index_schedule, NEVER)
        self.patch_json(source_url(source.pk), {'paused': False})
        source.refresh_from_db()
        self.assertEqual(source.index_schedule, WEEKLY)

    def test_resume_with_a_schedule_uses_it(self):
        self.writable()
        source = make_source()
        self.patch_json(source_url(source.pk), {'paused': True})
        self.patch_json(source_url(source.pk), {'paused': False, 'indexSchedule': DAILY})
        source.refresh_from_db()
        self.assertEqual(source.index_schedule, DAILY)

    def test_pause_with_a_schedule_records_it(self):
        self.writable()
        source = make_source()
        body = json.loads(self.patch_json(
            source_url(source.pk), {'paused': True, 'indexSchedule': WEEKLY},
        ).content)
        self.assertEqual(body['settings']['indexSchedule'], WEEKLY)

    def test_schedule_on_an_active_source_changes_it(self):
        self.writable()
        source = make_source()
        body = json.loads(self.patch_json(source_url(source.pk), {'indexSchedule': DAILY}).content)
        self.assertEqual(body['settings']['indexSchedule'], DAILY)
        source.refresh_from_db()
        self.assertEqual(source.index_schedule, DAILY)

    def test_resume_of_an_active_source_changes_nothing(self):
        self.writable()
        source = make_source()
        response = self.patch_json(source_url(source.pk), {'paused': False})
        self.assertEqual(response.status_code, 200)
        source.refresh_from_db()
        self.assertEqual(source.index_schedule, HOURLY)

    def test_bad_requests_change_nothing(self):
        self.writable()
        source = make_source()
        for body in (
            {}, {'downloadCap': '1y'}, {'paused': 'yes'}, {'paused': 1},
            {'indexSchedule': 0}, {'indexSchedule': True}, {'indexSchedule': '3600'},
            {'indexSchedule': 1234}, [], {'paused': True, 'extra': 1},
        ):
            response = self.patch_json(source_url(source.pk), body)
            self.assertEqual(response.status_code, 400, body)
            self.assertEqual(json.loads(response.content)['code'], 'SOURCE_INVALID')
        source.refresh_from_db()
        self.assertEqual(source.index_schedule, HOURLY)
        self.assertTrue(source.download_media)

    def test_video_list_cannot_be_paused(self):
        self.writable()
        source = make_source(
            source_type=Val(YouTube_SourceType.PLAYLIST),
            key='medianest-videolist-cooking', name='Cooking', directory='acq-src-cooking',
            index_videos=False, index_streams=False, index_schedule=NEVER,
        )
        body = json.loads(self.client.get(source_url(source.pk), **self.auth_header()).content)
        self.assertEqual(body['normalizedState'], 'active')
        self.assertFalse(body['settings']['paused'])
        self.assertIsNone(body['settings']['indexSchedule'])
        response = self.patch_json(source_url(source.pk), {'paused': True})
        self.assertEqual(response.status_code, 400)

    def test_unknown_source_is_not_found(self):
        self.writable()
        for source_uuid in (uuid.uuid4(), 'not-a-uuid'):
            response = self.patch_json(source_url(source_uuid), {'paused': True})
            self.assertEqual(response.status_code, 404)
            self.assertEqual(json.loads(response.content)['code'], 'SOURCE_NOT_FOUND')

    def test_read_only_bridge_refuses(self):
        self.enable_bridge()
        source = make_source()
        response = self.patch_json(source_url(source.pk), {'paused': True})
        self.assertEqual(response.status_code, 403)
        source.refresh_from_db()
        self.assertEqual(source.index_schedule, HOURLY)

    def test_a_source_turned_all_off_in_tubesync_stays_disabled(self):
        self.enable_bridge()
        source = make_source(
            index_schedule=NEVER, download_media=False,
            index_videos=False, index_streams=False,
        )
        body = json.loads(self.client.get(source_url(source.pk), **self.auth_header()).content)
        self.assertEqual(body['normalizedState'], 'disabled')
        self.assertFalse(body['settings']['paused'])


class PauseWhileDeletingTestCase(ControlsTestMixin, BridgeTransactionTestCase):

    def test_a_source_being_deleted_is_a_conflict(self):
        self.writable()
        with temp_download_root():
            source = make_source()
            with patch.object(TaskHistory, 'schedule'):
                self.client.delete(source_url(source.pk), **self.auth_header())
            response = self.patch_json(source_url(source.pk), {'paused': True})
            self.assertEqual(response.status_code, 409)
            self.assertEqual(json.loads(response.content)['code'], 'SOURCE_DELETING')
            hidden = Source.objects.get(key=KEY)
            response = self.patch_json(source_url(hidden.pk), {'paused': True})
            self.assertEqual(response.status_code, 404)
            hidden.refresh_from_db()
            self.assertEqual(hidden.index_schedule, NEVER)


def make_failed_task(media, last_error='ERROR: HTTP Error 403: Forbidden', **overrides):
    failed_at = timezone.now()
    fields = dict(
        start_at=failed_at - timezone.timedelta(seconds=30),
        end_at=failed_at, scheduled_at=failed_at, failed_at=failed_at,
        last_error=last_error,
    )
    fields.update(overrides)
    return make_download_task(media, **fields)


def has_metadata(value):
    return patch.object(Media, 'has_metadata', new_callable=PropertyMock, return_value=value)


class RetryMediaTestCase(ControlsTestMixin, BridgeTestCase):

    def setUp(self):
        super().setUp()
        self.source = make_source()
        self.media = make_media(self.source)

    def scheduled(self, schedule_mock):
        return [getattr(call.args[0], 'name', None) for call in schedule_mock.call_args_list]

    def metadata_fetches(self, schedule_mock):
        return [c for c in schedule_mock.call_args_list if c.args[0] is download_media_metadata]

    def test_failed_video_with_metadata_queues_a_manual_download(self):
        self.writable()
        make_failed_task(self.media)
        with has_metadata(True), patch.object(Media, 'save_to_metadata'), \
                patch.object(TaskHistory, 'schedule') as schedule:
            response = self.post(media_url(self.source.pk, self.media.pk, 'retry'))
        self.assertEqual(response.status_code, 202)
        assert_matches_schema(self, json.loads(response.content), 'MediaItem')
        names = self.scheduled(schedule)
        self.assertIn(refresh_formats.name, names)
        self.assertIn(download_media_file.name, names)
        refresh = [c for c in schedule.call_args_list if c.args[0] is refresh_formats]
        self.assertTrue(refresh[0].kwargs.get('manual_download'))
        manual = [
            call for call in schedule.call_args_list
            if call.args[0] is download_media_file and call.kwargs.get('override')
        ]
        self.assertEqual(len(manual), 1)

    def test_retry_of_a_queued_video_changes_nothing(self):
        # CodeRabbit review on #86: the contract says a video already
        # queued is left as it is.
        self.writable()
        make_download_task(
            self.media, start_at=None,
            scheduled_at=timezone.now() + timezone.timedelta(minutes=5),
        )
        with patch.object(TaskHistory, 'schedule') as schedule:
            response = self.post(media_url(self.source.pk, self.media.pk, 'retry'))
        self.assertEqual(response.status_code, 202)
        schedule.assert_not_called()

    def test_retry_ignores_a_queued_duplicate_huey_revoked(self):
        # CodeRabbit review on #86: on_executing_remove_duplicates() revokes
        # a queued twin without marking its history row, so that row must
        # not make a retry do nothing.
        from django_huey import DJANGO_HUEY, get_queue

        self.writable()
        queue = get_queue(next(iter(DJANGO_HUEY['queues'])))
        twin = make_download_task(
            self.media, start_at=None, queue=queue.name,
            scheduled_at=timezone.now() + timezone.timedelta(minutes=5),
        )
        queue.revoke_by_id(twin.task_id, revoke_once=True)
        try:
            with patch.object(TaskHistory, 'schedule') as schedule:
                response = self.post(media_url(self.source.pk, self.media.pk, 'retry'))
        finally:
            queue.restore_by_id(twin.task_id)
        self.assertEqual(response.status_code, 202)
        schedule.assert_called()

    def test_retry_ignores_a_dequeued_auto_revoked_duplicate(self):
        # Codex review on #86: after a worker dequeues a twin huey revoked,
        # the revoke is gone and its row is still unmarked; a failed
        # sibling that ran after it was queued shows it is dead.
        self.writable()
        failed_at = timezone.now() - timezone.timedelta(seconds=30)
        make_download_task(
            self.media,
            start_at=timezone.now() - timezone.timedelta(seconds=60),
            end_at=failed_at, failed_at=failed_at, attempts=1,
            scheduled_at=timezone.now() - timezone.timedelta(seconds=60),
        )
        make_download_task(
            self.media, start_at=None, attempts=0,
            end_at=timezone.now() - timezone.timedelta(seconds=55),
            scheduled_at=timezone.now() + timezone.timedelta(seconds=300),
        )
        with patch.object(TaskHistory, 'schedule') as schedule:
            response = self.post(media_url(self.source.pk, self.media.pk, 'retry'))
        self.assertEqual(response.status_code, 202)
        schedule.assert_called()

    def test_retry_ignores_a_failed_row_that_never_recorded_a_start(self):
        # Codex review on #86: a lost EXECUTING update leaves start_at null
        # on a download that then failed for good.
        self.writable()
        failed_at = timezone.now() - timezone.timedelta(minutes=5)
        make_download_task(
            self.media, start_at=None, end_at=failed_at, failed_at=failed_at,
            scheduled_at=failed_at, attempts=1,
        )
        with patch.object(TaskHistory, 'schedule') as schedule:
            response = self.post(media_url(self.source.pk, self.media.pk, 'retry'))
        self.assertEqual(response.status_code, 202)
        schedule.assert_called()

    def test_video_without_metadata_fetches_it_first(self):
        self.writable()
        with patch.object(TaskHistory, 'schedule') as schedule:
            response = self.post(media_url(self.source.pk, self.media.pk, 'retry'))
        self.assertEqual(response.status_code, 202)
        calls = [c for c in schedule.call_args_list if c.args[0] is download_media_metadata]
        self.assertTrue(calls)
        self.assertTrue(any(c.kwargs.get('manual') for c in calls))
        self.assertTrue(any(c.kwargs.get('download_after') for c in calls))

    def test_repeat_retries_queue_one_metadata_fetch(self):
        # MED-851 item 1: remove_duplicates=True drops a queued twin only
        # once one starts; a repeat retry must not queue another fetch.
        self.writable()
        first = make_download_task(
            self.media, name='sync.tasks.download_media_metadata', start_at=None,
            scheduled_at=timezone.now() + timezone.timedelta(seconds=60),
            task_params=[[str(self.media.pk)], repr({'manual': True, 'download_after': True})],
        )
        Media.objects.filter(pk=self.media.pk).update(skip=True, manual_skip=True)
        with patch.object(TaskHistory, 'schedule') as schedule:
            response = self.post(media_url(self.source.pk, self.media.pk, 'retry'))
        self.assertEqual(response.status_code, 202)
        self.assertFalse(self.metadata_fetches(schedule))
        # The retry still un-skips the video, so the queued fetch runs.
        self.media.refresh_from_db()
        self.assertFalse(self.media.skip)
        self.assertFalse(self.media.manual_skip)
        first.refresh_from_db()
        self.assertFalse((first.verbose_name or '').startswith('[revoked] '))

    def test_a_running_retry_metadata_fetch_is_not_queued_again(self):
        self.writable()
        now = timezone.now()
        make_download_task(
            self.media, name='sync.tasks.download_media_metadata',
            start_at=now, end_at=now, scheduled_at=now - timezone.timedelta(seconds=5),
            task_params=[[str(self.media.pk)], repr({'manual': True, 'download_after': True})],
        )
        Media.objects.filter(pk=self.media.pk).update(skip=True, manual_skip=True)
        with patch.object(TaskHistory, 'schedule') as schedule:
            response = self.post(media_url(self.source.pk, self.media.pk, 'retry'))
        self.assertEqual(response.status_code, 202)
        self.assertFalse(self.metadata_fetches(schedule))

    def test_a_dequeued_revoked_retry_fetch_does_not_block_the_next_retry(self):
        # CodeRabbit review on #92: the running twin revoked this row and
        # then failed; once a worker dequeued it, huey's revoke is gone.
        self.writable()
        params = [[str(self.media.pk)], repr({'manual': True, 'download_after': True})]
        failed_at = timezone.now() - timezone.timedelta(seconds=30)
        make_download_task(
            self.media, name='sync.tasks.download_media_metadata',
            start_at=failed_at - timezone.timedelta(seconds=30),
            end_at=failed_at, failed_at=failed_at, attempts=1,
            scheduled_at=failed_at - timezone.timedelta(seconds=30),
            task_params=params,
        )
        make_download_task(
            self.media, name='sync.tasks.download_media_metadata',
            start_at=None, attempts=0,
            end_at=failed_at - timezone.timedelta(seconds=25),
            scheduled_at=timezone.now() + timezone.timedelta(seconds=60),
            task_params=params,
        )
        with patch.object(TaskHistory, 'schedule') as schedule:
            response = self.post(media_url(self.source.pk, self.media.pk, 'retry'))
        self.assertEqual(response.status_code, 202)
        self.assertEqual(len(self.metadata_fetches(schedule)), 1)

    def test_a_failed_automatic_fetch_does_not_hide_a_queued_retry_fetch(self):
        # cubic review on #92: huey revokes only a twin with the same task
        # data, so a failed automatic fetch says nothing about a queued
        # manual one.
        self.writable()
        failed_at = timezone.now() - timezone.timedelta(seconds=30)
        make_download_task(
            self.media, name='sync.tasks.download_media_metadata',
            start_at=failed_at - timezone.timedelta(seconds=30),
            end_at=failed_at, failed_at=failed_at, attempts=1,
            scheduled_at=failed_at - timezone.timedelta(seconds=30),
            task_params=[[str(self.media.pk)], '{}'],
        )
        make_download_task(
            self.media, name='sync.tasks.download_media_metadata',
            start_at=None, attempts=0,
            end_at=failed_at - timezone.timedelta(seconds=25),
            scheduled_at=timezone.now() + timezone.timedelta(seconds=60),
            task_params=[[str(self.media.pk)], repr({'manual': True, 'download_after': True})],
        )
        with patch.object(TaskHistory, 'schedule') as schedule:
            response = self.post(media_url(self.source.pk, self.media.pk, 'retry'))
        self.assertEqual(response.status_code, 202)
        self.assertEqual(self.metadata_fetches(schedule), [])

    def test_an_automatic_metadata_fetch_does_not_stand_in_for_a_retry(self):
        # The automatic fetch has no download_after: it would not download
        # a video the filters skip.
        self.writable()
        make_download_task(
            self.media, name='sync.tasks.download_media_metadata', start_at=None,
            scheduled_at=timezone.now() + timezone.timedelta(seconds=60),
            task_params=[[str(self.media.pk)], '{}'],
        )
        with patch.object(TaskHistory, 'schedule') as schedule:
            response = self.post(media_url(self.source.pk, self.media.pk, 'retry'))
        self.assertEqual(response.status_code, 202)
        calls = self.metadata_fetches(schedule)
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0].kwargs.get('download_after'))

    def test_a_revoked_retry_metadata_fetch_is_queued_again(self):
        self.writable()
        make_download_task(
            self.media, name='sync.tasks.download_media_metadata', start_at=None,
            scheduled_at=timezone.now() + timezone.timedelta(seconds=60),
            verbose_name='[revoked] Downloading metadata (manually)',
            task_params=[[str(self.media.pk)], repr({'manual': True, 'download_after': True})],
        )
        with patch.object(TaskHistory, 'schedule') as schedule:
            response = self.post(media_url(self.source.pk, self.media.pk, 'retry'))
        self.assertEqual(response.status_code, 202)
        self.assertEqual(len(self.metadata_fetches(schedule)), 1)

    def test_retry_unskips_a_skipped_video(self):
        self.writable()
        Media.objects.filter(pk=self.media.pk).update(skip=True, manual_skip=True)
        with patch.object(TaskHistory, 'schedule'):
            response = self.post(media_url(self.source.pk, self.media.pk, 'retry'))
        self.assertEqual(response.status_code, 202)
        self.media.refresh_from_db()
        self.assertFalse(self.media.manual_skip)

    def test_downloaded_video_is_refused(self):
        self.writable()
        Media.objects.filter(pk=self.media.pk).update(downloaded=True)
        with patch.object(TaskHistory, 'schedule') as schedule:
            response = self.post(media_url(self.source.pk, self.media.pk, 'retry'))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(json.loads(response.content)['code'], 'MEDIA_DOWNLOADED')
        schedule.assert_not_called()

    def test_paused_source_is_refused(self):
        self.writable()
        Source.objects.filter(pk=self.source.pk).update(index_schedule=NEVER, download_media=False)
        with patch.object(TaskHistory, 'schedule') as schedule:
            response = self.post(media_url(self.source.pk, self.media.pk, 'retry'))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(json.loads(response.content)['code'], 'SOURCE_PAUSED')
        schedule.assert_not_called()

    def test_a_pause_that_wins_the_source_lock_refuses_the_retry(self):
        # CodeRabbit review on #86: the pause check is repeated under the
        # source row lock that PATCH takes.
        self.writable()
        with patch.object(pause, 'is_paused', side_effect=[False, True]), \
                patch.object(TaskHistory, 'schedule') as schedule:
            response = self.post(media_url(self.source.pk, self.media.pk, 'retry'))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(json.loads(response.content)['code'], 'SOURCE_PAUSED')
        schedule.assert_not_called()

    def test_a_retry_that_waited_on_the_lock_leaves_the_first_retrys_work(self):
        # CodeRabbit review on #86: two retries both saw nothing queued;
        # the second one must not queue the work again.
        self.writable()
        make_failed_task(self.media)
        queued = object()
        with patch('medianest_bridge.views_controls._not_started_download',
                   side_effect=[None, queued]), \
                patch.object(TaskHistory, 'schedule') as schedule:
            response = self.post(media_url(self.source.pk, self.media.pk, 'retry'))
        self.assertEqual(response.status_code, 202)
        schedule.assert_not_called()

    def test_a_retry_queueing_its_work_after_commit_holds_off_a_second(self):
        # Codex review on #92: the first retry queues its work after its
        # commit; a second retry in that gap must not queue it again.
        from django_huey import lock_task

        self.writable()
        make_failed_task(self.media)
        key = f'retry_media:{self.media.uuid}'
        held = lock_task(key, queue=Val(TaskQueue.DB))
        held.acquire()
        try:
            with patch.object(TaskHistory, 'schedule') as schedule:
                response = self.post(media_url(self.source.pk, self.media.pk, 'retry'))
        finally:
            held.release()
        self.assertEqual(response.status_code, 202)
        schedule.assert_not_called()
        # The real retry releases it once its work is queued.
        with has_metadata(True), patch.object(Media, 'save_to_metadata'), \
                patch.object(TaskHistory, 'schedule') as schedule:
            response = self.post(media_url(self.source.pk, self.media.pk, 'retry'))
        self.assertEqual(response.status_code, 202)
        self.assertIn(download_media_file.name, self.scheduled(schedule))
        self.assertFalse(lock_task(key, queue=Val(TaskQueue.DB)).is_locked())

    def test_a_running_download_is_left_alone(self):
        self.writable()
        make_download_task(self.media)  # the running() shape
        with patch.object(TaskHistory, 'schedule') as schedule:
            response = self.post(media_url(self.source.pk, self.media.pk, 'retry'))
        self.assertEqual(response.status_code, 202)
        self.assertEqual(json.loads(response.content)['normalizedState'], 'downloading')
        schedule.assert_not_called()

    def test_media_of_another_source_is_not_found(self):
        self.writable()
        other = make_source(key='UCzzzzzzzzzzzzzzzzzzzzzz', name='other', directory='other')
        for media_id in (self.media.pk, uuid.uuid4(), 'nope'):
            response = self.post(media_url(other.pk, media_id, 'retry'))
            self.assertEqual(response.status_code, 404)
            self.assertEqual(json.loads(response.content)['code'], 'MEDIA_NOT_FOUND')

    def test_read_only_bridge_refuses(self):
        self.enable_bridge()
        response = self.post(media_url(self.source.pk, self.media.pk, 'retry'))
        self.assertEqual(response.status_code, 403)


class SkipMediaTestCase(ControlsTestMixin, BridgeTestCase):

    def setUp(self):
        super().setUp()
        self.source = make_source()
        self.media = make_media(self.source)

    def test_a_download_that_started_before_the_lock_answers_busy(self):
        # Codex review on #86: the running check is repeated under the lock.
        self.writable()
        running = object()
        with patch('medianest_bridge.views_controls._running_download_task',
                   side_effect=[None, running]):
            response = self.post(media_url(self.source.pk, self.media.pk, 'skip'))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(json.loads(response.content)['code'], 'MEDIA_BUSY')
        self.media.refresh_from_db()
        self.assertFalse(self.media.manual_skip)

    def test_skip_marks_the_video_and_revokes_queued_downloads(self):
        self.writable()
        future = timezone.now() + timezone.timedelta(minutes=5)
        queued = make_download_task(
            self.media, start_at=None, scheduled_at=future,
            task_params=[[str(self.media.pk)], repr({'override': True})],
        )
        failed = make_failed_task(
            self.media, last_error='ERROR: Private video',
            task_params=[[str(self.media.pk)], repr({'override': True})],
        )
        response = self.post(media_url(self.source.pk, self.media.pk, 'skip'))
        self.assertEqual(response.status_code, 202)
        body = json.loads(response.content)
        assert_matches_schema(self, body, 'MediaItem')
        self.assertEqual(body['normalizedState'], 'skipped')
        self.assertIsNone(body['error'])
        self.assertIsNone(body['failureKind'])
        self.media.refresh_from_db()
        self.assertTrue(self.media.skip)
        self.assertTrue(self.media.manual_skip)
        for task in (queued, failed):
            task.refresh_from_db()
            self.assertTrue(task.verbose_name.startswith('[revoked] '))

    def test_skip_revokes_a_failed_download_whose_retry_is_due(self):
        # Codex review on #86: a retry that is due but still waiting for a
        # worker has start_at set and scheduled_at in the past; huey must
        # still be told to drop it, or its override=True downloads anyway.
        self.writable()
        due = make_failed_task(
            self.media,
            scheduled_at=timezone.now() - timezone.timedelta(seconds=5),
            task_params=[[str(self.media.pk)], repr({'override': True})],
        )
        # The row names a configured queue, so the revoke reaches huey
        # itself, not only the helper (MED-851 item 9).
        from django_huey import DJANGO_HUEY, get_queue
        from huey.api import Task

        queue = get_queue(next(iter(DJANGO_HUEY['queues'])))
        TaskHistory.objects.filter(pk=due.pk).update(queue=queue.name)
        self.assertFalse(queue.is_revoked(Task(id=due.task_id), peek=True))
        try:
            response = self.post(media_url(self.source.pk, self.media.pk, 'skip'))
            self.assertEqual(response.status_code, 202)
            self.assertTrue(queue.is_revoked(Task(id=due.task_id), peek=True))
        finally:
            queue.restore_by_id(due.task_id)
        due.refresh_from_db()
        self.assertTrue(due.verbose_name.startswith('[revoked] '))

    def test_skip_while_metadata_is_being_fetched_is_busy(self):
        # CodeRabbit review on #86: the fetch saves the whole row when it
        # finishes, which would undo the skip.
        self.writable()
        now = timezone.now()
        make_download_task(
            self.media, name='sync.tasks.download_media_metadata',
            start_at=now, end_at=now, scheduled_at=now - timezone.timedelta(seconds=5),
        )
        response = self.post(media_url(self.source.pk, self.media.pk, 'skip'))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(json.loads(response.content)['code'], 'MEDIA_BUSY')
        self.media.refresh_from_db()
        self.assertFalse(self.media.manual_skip)

    def test_skip_ignores_a_metadata_task_its_worker_abandoned(self):
        # Codex review on #86: a dead worker leaves start_at == end_at
        # forever; past MAX_RUN_TIME it must not block skip.
        self.writable()
        old = timezone.now() - timezone.timedelta(days=2)
        make_download_task(
            self.media, name='sync.tasks.download_media_metadata',
            start_at=old, end_at=old, scheduled_at=old,
        )
        response = self.post(media_url(self.source.pk, self.media.pk, 'skip'))
        self.assertEqual(response.status_code, 202)
        self.media.refresh_from_db()
        self.assertTrue(self.media.manual_skip)

    def test_skip_while_formats_are_being_refreshed_is_busy(self):
        # Codex review on #86: refresh_formats saves the whole row too.
        self.writable()
        now = timezone.now()
        make_download_task(
            self.media, name='sync.tasks.refresh_formats',
            start_at=now, end_at=now, scheduled_at=now - timezone.timedelta(seconds=5),
        )
        response = self.post(media_url(self.source.pk, self.media.pk, 'skip'))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(json.loads(response.content)['code'], 'MEDIA_BUSY')

    def test_skip_while_the_media_lock_is_held_is_busy(self):
        # MED-851 item 5: a download that passed its checklist and holds
        # the media lock; the skip must not commit around it.
        from django_huey import lock_task

        self.writable()
        held = lock_task(f'media:{self.media.uuid}', queue=Val(TaskQueue.DB))
        held.acquire()
        try:
            response = self.post(media_url(self.source.pk, self.media.pk, 'skip'))
        finally:
            held.release()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(json.loads(response.content)['code'], 'MEDIA_BUSY')
        self.media.refresh_from_db()
        self.assertFalse(self.media.manual_skip)
        # Free again once the skip is done.
        response = self.post(media_url(self.source.pk, self.media.pk, 'skip'))
        self.assertEqual(response.status_code, 202)
        self.assertFalse(lock_task(f'media:{self.media.uuid}', queue=Val(TaskQueue.DB)).is_locked())

    def test_skip_survives_a_later_save(self):
        self.writable()
        self.post(media_url(self.source.pk, self.media.pk, 'skip'))
        media = Media.objects.get(pk=self.media.pk)
        media.save()
        media.refresh_from_db()
        self.assertTrue(media.skip)

    def test_skip_twice_is_fine(self):
        self.writable()
        self.post(media_url(self.source.pk, self.media.pk, 'skip'))
        response = self.post(media_url(self.source.pk, self.media.pk, 'skip'))
        self.assertEqual(response.status_code, 202)

    def test_retry_undoes_skip(self):
        self.writable()
        self.post(media_url(self.source.pk, self.media.pk, 'skip'))
        with patch.object(TaskHistory, 'schedule'):
            self.post(media_url(self.source.pk, self.media.pk, 'retry'))
        self.media.refresh_from_db()
        self.assertFalse(self.media.manual_skip)

    def test_downloaded_video_is_refused(self):
        self.writable()
        Media.objects.filter(pk=self.media.pk).update(downloaded=True)
        response = self.post(media_url(self.source.pk, self.media.pk, 'skip'))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(json.loads(response.content)['code'], 'MEDIA_DOWNLOADED')
        self.media.refresh_from_db()
        self.assertFalse(self.media.manual_skip)

    def test_downloading_video_is_busy(self):
        self.writable()
        make_download_task(self.media)
        response = self.post(media_url(self.source.pk, self.media.pk, 'skip'))
        self.assertEqual(response.status_code, 409)
        body = json.loads(response.content)
        self.assertEqual(body['code'], 'MEDIA_BUSY')
        self.assertTrue(body['retryable'])

    def test_a_paused_source_can_still_skip(self):
        self.writable()
        self.patch_json(source_url(self.source.pk), {'paused': True})
        response = self.post(media_url(self.source.pk, self.media.pk, 'skip'))
        self.assertEqual(response.status_code, 202)


class FailureKindMappingTestCase(BridgeTestCase):

    def test_media_item_carries_the_kind_with_the_error(self):
        source = make_source()
        media = make_media(source)
        make_failed_task(
            media,
            last_error=(
                'Traceback (most recent call last):\n'
                '  ...\n'
                'yt_dlp.utils.DownloadError: ERROR: [youtube] dQw4w9WgXcQ: Private video. '
                'Sign in if you\'ve been granted access to this video'
            ),
        )
        body = mapping.serialize_media(media)
        self.assertEqual(body['normalizedState'], 'failed')
        self.assertIsNotNone(body['error'])
        self.assertEqual(body['failureKind'], 'private')

    def test_no_error_no_kind(self):
        source = make_source()
        body = mapping.serialize_media(make_media(source))
        self.assertIsNone(body['error'])
        self.assertIsNone(body['failureKind'])


class FailureKindClassifyTestCase(SimpleTestCase):

    CASES: ClassVar[dict[str, str]] = {
        'ERROR: [youtube] x: Video unavailable. This video has been removed by the uploader': 'unavailable',
        'ERROR: [youtube] x: This video is no longer available because the YouTube account associated with this video has been terminated.': 'unavailable',
        'ERROR: [youtube] x: Private video. Sign in if you\'ve been granted access': 'private',
        'ERROR: [youtube] x: Join this channel to get access to members-only content like this video': 'members_only',
        'ERROR: [youtube] x: Sign in to confirm your age. This video may be inappropriate for some users.': 'age_restricted',
        'ERROR: [youtube] x: The uploader has not made this video available in your country': 'geo_blocked',
        'ERROR: [youtube] x: Premieres in 3 hours': 'upcoming',
        'ERROR: [youtube] x: This live event will begin in a few moments.': 'upcoming',
        "ERROR: [youtube] x: Sign in to confirm you're not a bot.": 'temporary',
        'ERROR: unable to download video data: HTTP Error 403: Forbidden': 'temporary',
        'OSError: [Errno 101] Network is unreachable': 'temporary',
        'OSError: [Errno 28] No space left on device': 'disk_full',
        'NoFormatException: Cannot download, media has no valid format available': 'unknown',
        '': 'unknown',
        None: 'unknown',
    }

    def test_known_phrases(self):
        for text, expected in self.CASES.items():
            with self.subTest(text=text):
                self.assertEqual(failure_kind.classify(text), expected)

    def test_every_kind_is_in_the_contract(self):
        import json as _json
        from pathlib import Path as _Path
        fixtures = _json.loads(
            (_Path(__file__).resolve().parent.parent / 'contract' / 'contract_fixtures.json')
            .read_text(encoding='utf-8'),
        )
        enum = fixtures['schemas']['MediaItem']['properties']['failureKind']['enum']
        for kind in failure_kind.KNOWN_KINDS:
            self.assertIn(kind, enum)
