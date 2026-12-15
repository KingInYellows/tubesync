'''
    Contract 1.8.0 (MED-814, MED-815, MED-817, MED-824, MediaNest
    ADR-0043): the source choices (includeShorts, includeLivestreams,
    downloadCapDays) on create and PATCH, POST /sources/preview, POST
    /sources/reapply-defaults and Source.sizeBytes. yt-dlp is always
    mocked; no test here makes a network call.
'''
import fcntl
import json
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import yt_dlp
from django.test import override_settings

from common.models import TaskHistory
from sync.choices import CapChoices, IndexSchedule, Val, YouTube_SourceType
from sync.models import Media, Source

from .. import source_options
from ..sync_dedup import find_pending_or_running_index_task
from .base import BridgeTestCase
from .test_endpoints import assert_matches_schema
from .test_write_sources import post_json

API = '/api/medianest/v1'
SOURCES_URL = f'{API}/sources'
PREVIEW_URL = f'{API}/sources/preview'
REAPPLY_URL = f'{API}/sources/reapply-defaults'
CAPS_URL = f'{API}/capabilities'
KEY = 'UCabcdefghijklmnopqrstuv'
PLAYLIST_KEY = 'PLabcdefghijklmnopqrstuvwxyz012345'
CHANNEL_URL = f'https://www.youtube.com/channel/{KEY}'
PLAYLIST_URL = f'https://www.youtube.com/playlist?list={PLAYLIST_KEY}'
YOUTUBE_DL = 'medianest_bridge.source_preview.yt_dlp.YoutubeDL'
HOURLY = Val(IndexSchedule.EVERY_HOUR)


def create_body(**overrides):
    body = {
        'sourceType': 'channel',
        'canonicalKey': KEY,
        'canonicalUrl': CHANNEL_URL,
        'name': f'acq-src-{KEY}',
        'directory': f'acq-src-{KEY}',
    }
    body.update(overrides)
    return body


def make_source(**overrides):
    fields = dict(
        source_type=Val(YouTube_SourceType.CHANNEL_ID),
        key=KEY, name=f'acq-src-{KEY}', directory=f'acq-src-{KEY}',
        index_schedule=HOURLY,
    )
    fields.update(overrides)
    return Source.objects.create(**fields)


class ConfigDirMixin:

    def setUp(self):
        super().setUp()
        self._config_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._config_dir.cleanup)
        settings_ctx = override_settings(CONFIG_BASE_DIR=Path(self._config_dir.name))
        settings_ctx.enable()
        self.addCleanup(settings_ctx.disable)

    def writable(self, **extra_env):
        self.enable_bridge(MEDIANEST_BRIDGE_READ_ONLY='false', **extra_env)

    def patch_json(self, url, body):
        return self.client.patch(
            url, data=json.dumps(body), content_type='application/json',
            **self.auth_header(),
        )


class CreateWithOptionsTestCase(ConfigDirMixin, BridgeTestCase):

    def test_create_applies_the_choices(self):
        self.writable()
        response = post_json(
            self.client, SOURCES_URL,
            create_body(includeShorts=True, includeLivestreams=True, downloadCapDays=365),
            **self.auth_header(),
        )
        self.assertEqual(response.status_code, 201, response.content)
        body = json.loads(response.content)
        assert_matches_schema(self, body, 'Source')
        assert_matches_schema(self, body['settings'], 'SourceSettings')
        self.assertEqual(body['settings']['includeShorts'], True)
        self.assertEqual(body['settings']['includeLivestreams'], True)
        self.assertEqual(body['settings']['downloadCapDays'], 365)
        source = Source.objects.get(key=KEY)
        self.assertTrue(source.index_streams)
        self.assertEqual(source.download_cap, Val(CapChoices.CAP_1YEAR))
        self.assertTrue(source.indexes_shorts())
        self.assertIn(f'{CHANNEL_URL}/shorts', source.index_metadata_keys())

    def test_a_failed_shorts_record_rolls_the_source_back(self):
        self.writable()
        with patch.object(source_options, 'set_include_shorts', side_effect=OSError('disk full')):
            response = post_json(
                self.client, SOURCES_URL, create_body(includeShorts=True), **self.auth_header(),
            )
        self.assertEqual(response.status_code, 500)
        self.assertFalse(Source.objects.filter(key=KEY).exists())

    def test_the_cap_choices_match_the_validator(self):
        from ..request_schemas import DOWNLOAD_CAP_DAY_CHOICES

        self.assertEqual(tuple(sorted(source_options.DOWNLOAD_CAP_DAYS)), DOWNLOAD_CAP_DAY_CHOICES)
        self.assertEqual(source_options.cap_seconds(None), 0)
        with self.assertRaises(ValueError):
            source_options.cap_seconds(90)

    def test_create_without_choices_keeps_the_defaults(self):
        self.writable()
        response = post_json(self.client, SOURCES_URL, create_body(), **self.auth_header())
        self.assertEqual(response.status_code, 201, response.content)
        settings = json.loads(response.content)['settings']
        self.assertEqual(settings['includeShorts'], False)
        self.assertEqual(settings['includeLivestreams'], False)
        self.assertIsNone(settings['downloadCapDays'])
        source = Source.objects.get(key=KEY)
        self.assertFalse(source.indexes_shorts())
        self.assertNotIn(f'{CHANNEL_URL}/shorts', source.index_metadata_keys())

    def test_create_refuses_tab_choices_on_a_playlist(self):
        self.writable()
        response = post_json(
            self.client, SOURCES_URL,
            create_body(
                sourceType='playlist', canonicalKey=PLAYLIST_KEY, canonicalUrl=PLAYLIST_URL,
                name=f'acq-src-{PLAYLIST_KEY}', directory=f'acq-src-{PLAYLIST_KEY}',
                includeShorts=True,
            ),
            **self.auth_header(),
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(response.content)['code'], 'SOURCE_INVALID')
        self.assertFalse(Source.objects.exists())

    def test_create_refuses_a_cap_it_does_not_offer(self):
        self.writable()
        for value in (7, 0, True, '365'):
            response = post_json(
                self.client, SOURCES_URL, create_body(downloadCapDays=value), **self.auth_header(),
            )
            self.assertEqual(response.status_code, 400, value)
        self.assertFalse(Source.objects.exists())

    def test_adopting_an_existing_source_ignores_the_choices(self):
        self.writable()
        source = make_source()
        response = post_json(
            self.client, SOURCES_URL, create_body(includeShorts=True), **self.auth_header(),
        )
        self.assertEqual(response.status_code, 409)
        self.assertFalse(source_options.includes_shorts(source))


class UpdateOptionsTestCase(ConfigDirMixin, BridgeTestCase):

    def test_turning_shorts_on_asks_for_an_index(self):
        self.writable()
        source = make_source()
        # make_source() already queued an index; the PATCH must ask again.
        with patch.object(
            source_options, 'schedule_sync_now_index',
            wraps=source_options.schedule_sync_now_index,
        ) as scheduled:
            response = self.patch_json(f'{SOURCES_URL}/{source.pk}', {'includeShorts': True})
        self.assertEqual(response.status_code, 200, response.content)
        scheduled.assert_called_once()
        self.assertTrue(json.loads(response.content)['settings']['includeShorts'])
        self.assertTrue(source_options.includes_shorts(source))
        self.assertIsNotNone(find_pending_or_running_index_task(str(source.pk)))

        response = self.patch_json(f'{SOURCES_URL}/{source.pk}', {'includeShorts': False})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(json.loads(response.content)['settings']['includeShorts'])
        self.assertFalse(source_options.includes_shorts(source))

    def test_a_failed_index_request_puts_the_shorts_record_back(self):
        self.writable()
        source = make_source()
        with patch.object(source_options, 'schedule_sync_now_index', side_effect=RuntimeError('queue down')):
            response = self.patch_json(f'{SOURCES_URL}/{source.pk}', {'includeShorts': True})
        self.assertEqual(response.status_code, 500)
        # A retry sees Shorts off, turns them on and asks for the index.
        self.assertFalse(source_options.includes_shorts(source))

    def test_a_failed_option_write_keeps_the_pause_uncommitted(self):
        self.writable()
        source = make_source()
        with patch.object(source_options, 'apply_update', side_effect=RuntimeError('boom')):
            response = self.patch_json(
                f'{SOURCES_URL}/{source.pk}', {'indexSchedule': 86400, 'includeLivestreams': True},
            )
        self.assertEqual(response.status_code, 500)
        source.refresh_from_db()
        self.assertEqual(source.index_schedule, HOURLY)

    def test_a_failed_option_write_never_queues_the_resume_index(self):
        self.writable()
        source = make_source()
        paused = self.patch_json(f'{SOURCES_URL}/{source.pk}', {'paused': True})
        self.assertEqual(paused.status_code, 200, paused.content)
        TaskHistory.objects.all().delete()
        with (
            self.captureOnCommitCallbacks(execute=True),
            patch.object(source_options, 'apply_update', side_effect=RuntimeError('boom')),
        ):
            response = self.patch_json(
                f'{SOURCES_URL}/{source.pk}', {'paused': False, 'includeLivestreams': True},
            )
        self.assertEqual(response.status_code, 500)
        self.assertIsNone(find_pending_or_running_index_task(str(source.pk)))

    def test_a_failure_after_the_option_write_puts_shorts_back(self):
        # CodeRabbit review on #93: the Shorts record is a file, so the
        # view restores it when the request fails after apply_update().
        self.writable()
        source = make_source()
        real = source_options.apply_update

        def then_fail(*args, **kwargs):
            real(*args, **kwargs)
            raise RuntimeError('boom')

        with patch.object(source_options, 'apply_update', side_effect=then_fail):
            response = self.patch_json(
                f'{SOURCES_URL}/{source.pk}', {'includeShorts': True, 'downloadCapDays': 30},
            )
        self.assertEqual(response.status_code, 500)
        self.assertFalse(source_options.includes_shorts(source))
        source.refresh_from_db()
        self.assertFalse(source.download_cap)

    def test_a_failed_request_that_wrote_nothing_leaves_shorts_alone(self):
        # CodeRabbit review on #93: another request turned Shorts on before
        # this one took the lock, so this one wrote nothing and its failure
        # must not undo the other's choice.
        self.writable()
        source = make_source()
        real = source_options.apply_update

        def other_request_first(*args, **kwargs):
            source_options.set_include_shorts(source.pk, True)
            real(*args, **kwargs)
            raise RuntimeError('boom')

        with patch.object(source_options, 'apply_update', side_effect=other_request_first):
            response = self.patch_json(f'{SOURCES_URL}/{source.pk}', {'includeShorts': True})
        self.assertEqual(response.status_code, 500)
        self.assertTrue(source_options.includes_shorts(source))

    def test_a_failed_request_puts_back_the_value_it_replaced(self):
        # CodeRabbit review on #93: the snapshot is taken under the lock, so
        # a choice another request made before it is what comes back.
        self.writable()
        source = make_source()
        source_options.set_include_shorts(source.pk, True)
        real = source_options.apply_update

        def other_request_first(*args, **kwargs):
            source_options.set_include_shorts(source.pk, False)
            real(*args, **kwargs)
            raise RuntimeError('boom')

        with patch.object(source_options, 'apply_update', side_effect=other_request_first):
            response = self.patch_json(f'{SOURCES_URL}/{source.pk}', {'includeShorts': True})
        self.assertEqual(response.status_code, 500)
        self.assertFalse(source_options.includes_shorts(source))

    def test_a_failure_puts_shorts_back_before_the_lock_is_released(self):
        # CodeRabbit review on #93: put back inside the transaction, so a
        # request that sets the same value after the rollback is never
        # undone by a late restore.
        self.writable()
        source = make_source()
        real = source_options.apply_update

        def then_fail(*args, **kwargs):
            real(*args, **kwargs)
            raise RuntimeError('boom')

        with (
            patch.object(source_options, 'apply_update', side_effect=then_fail),
            patch.object(source_options, 'restore_include_shorts') as late_restore,
        ):
            response = self.patch_json(f'{SOURCES_URL}/{source.pk}', {'includeShorts': True})
        self.assertEqual(response.status_code, 500)
        self.assertFalse(source_options.includes_shorts(source))
        late_restore.assert_not_called()

    def test_a_failed_commit_restores_shorts_while_holding_the_choice_lock(self):
        # CodeRabbit review on #93: after a failed commit, no other request
        # may set Shorts before this one puts its write back.
        from .. import views_controls

        self.writable()
        source = make_source()
        real = views_controls.SourceDetailControlView._apply
        lock_held_during_restore = []

        def commit_fails(*args, **kwargs):
            real(*args, **kwargs)
            raise RuntimeError('commit failed')

        def restore(source_pk, *, written, previous):
            lock_path = source_options.record_dir() / f'.{source_pk}.lock'
            with open(lock_path, 'a', encoding='utf-8') as other:
                try:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    lock_held_during_restore.append(True)
                else:
                    fcntl.flock(other, fcntl.LOCK_UN)
                    lock_held_during_restore.append(False)
            source_options.set_include_shorts(source_pk, previous)

        with (
            patch.object(views_controls.SourceDetailControlView, '_apply', side_effect=commit_fails),
            patch.object(source_options, 'restore_include_shorts', side_effect=restore),
        ):
            response = self.patch_json(f'{SOURCES_URL}/{source.pk}', {'includeShorts': True})
        self.assertEqual(response.status_code, 500)
        self.assertEqual(lock_held_during_restore, [True])
        self.assertFalse(source_options.includes_shorts(source))

    def test_a_failed_combined_update_keeps_the_resume_schedule(self):
        # Codex review on #93: the pause record is a file the rollback
        # cannot undo, so a failed request puts it back.
        from .. import pause

        self.writable()
        source = make_source()
        paused = self.patch_json(f'{SOURCES_URL}/{source.pk}', {'paused': True})
        self.assertEqual(paused.status_code, 200, paused.content)
        before = pause.read_record(source)
        real = source_options.apply_update

        def then_fail(*args, **kwargs):
            real(*args, **kwargs)
            raise RuntimeError('boom')

        with patch.object(source_options, 'apply_update', side_effect=then_fail):
            response = self.patch_json(
                f'{SOURCES_URL}/{source.pk}', {'indexSchedule': 86400, 'includeShorts': True},
            )
        self.assertEqual(response.status_code, 500)
        self.assertEqual(pause.read_record(source), before)
        self.assertFalse(source_options.includes_shorts(source))

    def test_a_failed_commit_takes_back_a_pause_record(self):
        from .. import pause, views_controls

        self.writable()
        source = make_source()
        real = views_controls.SourceDetailControlView._apply

        def commit_fails(*args, **kwargs):
            real(*args, **kwargs)
            raise RuntimeError('commit failed')

        with patch.object(views_controls.SourceDetailControlView, '_apply', side_effect=commit_fails):
            response = self.patch_json(f'{SOURCES_URL}/{source.pk}', {'paused': True})
        self.assertEqual(response.status_code, 500)
        self.assertIsNone(pause.read_record(source))

    def test_a_shorts_only_index_only_source_is_active_and_indexes(self):
        self.writable()
        source = make_source(download_media=False, index_videos=False, index_streams=False)
        self.assertFalse(source.is_active)
        response = self.patch_json(f'{SOURCES_URL}/{source.pk}', {'includeShorts': True})
        self.assertEqual(response.status_code, 200, response.content)
        source.refresh_from_db()
        self.assertTrue(source.is_active)
        self.assertIsNotNone(find_pending_or_running_index_task(str(source.pk)))

    def test_a_shorts_only_source_paused_in_tubesync_can_be_resumed(self):
        # Codex review on #93: no bridge record, schedule set to never in
        # TubeSync's own UI; the Shorts choice alone makes it read paused.
        from .. import pause

        self.writable()
        source = make_source(download_media=False, index_videos=False, index_streams=False)
        source_options.set_include_shorts(source.pk, True)
        source.index_schedule = Val(IndexSchedule.NEVER)
        source.save(update_fields={'index_schedule'})
        self.assertTrue(pause.is_paused(source))
        response = self.patch_json(f'{SOURCES_URL}/{source.pk}', {'paused': False})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(json.loads(response.content)['settings']['paused'])
        source.refresh_from_db()
        self.assertNotEqual(source.index_schedule, Val(IndexSchedule.NEVER))

    def test_a_failed_request_never_undoes_a_later_shorts_choice(self):
        # cubic review on #93: the restore checks the record under the lock.
        self.writable()
        source = make_source()
        source_options.set_include_shorts(source.pk, True)
        source_options.restore_include_shorts(source.pk, written=False, previous=False)
        self.assertTrue(source_options.includes_shorts(source))
        source_options.restore_include_shorts(source.pk, written=True, previous=False)
        self.assertFalse(source_options.includes_shorts(source))

    def test_livestreams_and_cap(self):
        self.writable()
        source = make_source()
        response = self.patch_json(
            f'{SOURCES_URL}/{source.pk}',
            {'includeLivestreams': True, 'downloadCapDays': 30},
        )
        self.assertEqual(response.status_code, 200, response.content)
        source.refresh_from_db()
        self.assertTrue(source.index_streams)
        self.assertEqual(source.download_cap, Val(CapChoices.CAP_30DAYS))

        response = self.patch_json(f'{SOURCES_URL}/{source.pk}', {'downloadCapDays': None})
        self.assertEqual(response.status_code, 200)
        source.refresh_from_db()
        self.assertEqual(source.download_cap, Val(CapChoices.CAP_NOCAP))
        self.assertIsNone(json.loads(response.content)['settings']['downloadCapDays'])

    def test_a_paused_source_stays_paused_without_an_index(self):
        self.writable()
        source = make_source()
        self.patch_json(f'{SOURCES_URL}/{source.pk}', {'paused': True})
        TaskHistory.objects.all().delete()
        response = self.patch_json(f'{SOURCES_URL}/{source.pk}', {'includeShorts': True})
        self.assertEqual(response.status_code, 200)
        body = json.loads(response.content)
        self.assertEqual(body['normalizedState'], 'paused')
        self.assertTrue(body['settings']['includeShorts'])
        self.assertIsNone(find_pending_or_running_index_task(str(source.pk)))

    def test_tab_choices_refused_on_a_playlist(self):
        self.writable()
        source = make_source(
            source_type=Val(YouTube_SourceType.PLAYLIST), key=PLAYLIST_KEY,
            name=f'acq-src-{PLAYLIST_KEY}', directory=f'acq-src-{PLAYLIST_KEY}',
        )
        response = self.patch_json(f'{SOURCES_URL}/{source.pk}', {'includeShorts': True})
        self.assertEqual(response.status_code, 400)
        response = self.patch_json(f'{SOURCES_URL}/{source.pk}', {'downloadCapDays': 180})
        self.assertEqual(response.status_code, 200)
        source.refresh_from_db()
        self.assertEqual(source.download_cap, Val(CapChoices.CAP_6MONTHS))

    def test_read_only_refuses(self):
        self.enable_bridge()
        source = make_source()
        response = self.patch_json(f'{SOURCES_URL}/{source.pk}', {'includeShorts': True})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(source_options.includes_shorts(source))


class IndexShortsTestCase(ConfigDirMixin, BridgeTestCase):

    def test_index_media_reads_the_shorts_tab_only_when_included(self):
        source = make_source()
        calls = []

        def fake_get_index(self, url_type):
            calls.append(url_type)
            return [{'id': f'{url_type}-1'}]

        with patch.object(Source, 'get_index', fake_get_index):
            entries, seen_keys = source.index_media()
            entries = list(entries)
            self.assertEqual(calls, ['videos'])
            self.assertEqual(len(entries), 1)
            self.assertEqual(seen_keys, {'videos-1'})
            calls.clear()
            source_options.set_include_shorts(source.pk, True)
            entries, seen_keys = source.index_media()
            entries = list(entries)
            self.assertEqual(calls, ['videos', 'shorts'])
            self.assertEqual(len(entries), 2)
            self.assertEqual(seen_keys, {'videos-1', 'shorts-1'})

    @override_settings(MAX_ENTRIES_PROCESSING=100)
    def test_a_bounded_queue_keeps_a_share_of_every_tab(self):
        source = make_source(index_streams=True)
        source_options.set_include_shorts(source.pk, True)

        def fake_get_index_bounded(self, url_type):
            return [{'id': f'{url_type}-{n}'} for n in range(200)]

        with patch.object(Source, 'get_index', fake_get_index_bounded):
            entries, _ = source.index_media()
            entries = list(entries)
        tabs = [entry['id'].split('-')[0] for entry in entries]
        self.assertEqual(len(entries), 100)
        self.assertEqual(
            {tab: tabs.count(tab) for tab in set(tabs)},
            {'videos': 33, 'streams': 33, 'shorts': 34},
        )
        # Each tab keeps its newest entries (get_index lists newest first).
        self.assertIn({'id': 'videos-0'}, entries)
        self.assertNotIn({'id': 'videos-40'}, entries)

    def test_share_queue_room_gives_unused_room_to_the_others(self):
        from sync.models.source import share_queue_room

        self.assertEqual(share_queue_room(100, [[0] * 10, [0] * 200, [0] * 200]), [10, 45, 45])
        self.assertEqual(share_queue_room(100, [[0] * 200]), [100])
        self.assertEqual(share_queue_room(10, [[], [0] * 3]), [0, 3])

    def test_unreadable_record_means_no_shorts(self):
        source = make_source()
        source_options.record_dir().mkdir(parents=True, exist_ok=True)
        (source_options.record_dir() / f'{source.pk}.json').write_text('{oops', encoding='utf-8')
        self.assertFalse(source.indexes_shorts())


def _ydl_counting(responses):
    '''
        A YoutubeDL mock whose extract_info answers by the URL's last path
        segment: a dict response, an int (that many flat entries) or an
        exception to raise.
    '''
    ydl_class = MagicMock(name='YoutubeDL')
    seen = []

    def extract_info(url, download=False):
        seen.append(url)
        for marker, answer in responses.items():
            if url.endswith(marker):
                if isinstance(answer, Exception):
                    raise answer
                if isinstance(answer, int):
                    return {'entries': [{'id': str(i)} for i in range(answer)]}
                return answer
        raise AssertionError(f'unexpected url {url}')

    ydl_class.return_value.__enter__.return_value.extract_info.side_effect = extract_info
    return ydl_class, seen


class PreviewTestCase(BridgeTestCase):

    def preview(self, body, responses):
        ydl_class, seen = _ydl_counting(responses)
        with patch(YOUTUBE_DL, ydl_class):
            response = post_json(self.client, PREVIEW_URL, body, **self.auth_header())
        return response, seen, ydl_class

    def channel_body(self, **extra):
        body = {'sourceType': 'channel', 'canonicalKey': KEY, 'canonicalUrl': CHANNEL_URL}
        body.update(extra)
        return body

    def test_counts_the_videos_tab_by_default(self):
        self.enable_bridge()  # read-only: preview persists nothing
        response, seen, ydl_class = self.preview(self.channel_body(), {'/videos': 40})
        self.assertEqual(response.status_code, 200, response.content)
        body = json.loads(response.content)
        assert_matches_schema(self, body, 'SourcePreview')
        self.assertEqual(body['tabs'], [{'tab': 'videos', 'count': 40, 'overLimit': False}])
        self.assertEqual(body['total'], 40)
        self.assertFalse(body['overLimit'])
        self.assertEqual(seen, [f'{CHANNEL_URL}/videos'])
        opts = ydl_class.call_args[0][0]
        self.assertEqual(opts['playlist_items'], '1-101')
        self.assertTrue(opts['extract_flat'])

    def test_total_over_the_limit_across_tabs(self):
        self.enable_bridge()
        response, _, _ = self.preview(
            self.channel_body(includeShorts=True, includeLivestreams=True, limit=50),
            {
                '/videos': 30,
                '/shorts': 30,
                '/streams': yt_dlp.utils.DownloadError(
                    'ERROR: [youtube:tab] UC...: This channel does not have a streams tab',
                ),
            },
        )
        self.assertEqual(response.status_code, 200, response.content)
        body = json.loads(response.content)
        self.assertEqual([tab['count'] for tab in body['tabs']], [30, 30, 0])
        self.assertEqual(body['total'], 60)
        self.assertTrue(body['overLimit'])

    def test_a_tab_count_stops_at_limit_plus_one(self):
        self.enable_bridge()
        response, _, _ = self.preview(self.channel_body(limit=10), {'/videos': 500})
        body = json.loads(response.content)
        self.assertEqual(body['tabs'][0], {'tab': 'videos', 'count': 11, 'overLimit': True})

    def test_playlist_uses_its_reported_count(self):
        self.enable_bridge()
        response, _seen, _ = self.preview(
            {'sourceType': 'playlist', 'canonicalKey': PLAYLIST_KEY, 'canonicalUrl': PLAYLIST_URL},
            {PLAYLIST_KEY: {'playlist_count': 250, 'entries': [{'id': '1'}]}},
        )
        self.assertEqual(response.status_code, 200, response.content)
        body = json.loads(response.content)
        self.assertEqual(body['tabs'], [{'tab': 'playlist', 'count': 101, 'overLimit': True}])

    def test_not_found_and_unavailable(self):
        self.enable_bridge()
        response, _, _ = self.preview(
            self.channel_body(),
            {'/videos': yt_dlp.utils.DownloadError('ERROR: This channel does not exist.')},
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(json.loads(response.content)['code'], 'SOURCE_NOT_FOUND')
        response, _, _ = self.preview(
            self.channel_body(),
            {'/videos': yt_dlp.utils.DownloadError('ERROR: Read timed out')},
        )
        self.assertEqual(response.status_code, 503)
        body = json.loads(response.content)
        self.assertEqual(body['code'], 'PROVIDER_UNAVAILABLE')
        self.assertTrue(body['retryable'])

    def test_bad_requests_never_reach_youtube(self):
        self.enable_bridge()
        for body in (
            self.channel_body(limit=0),
            self.channel_body(limit=501),
            self.channel_body(includeShorts='yes'),
            self.channel_body(canonicalUrl=PLAYLIST_URL),
            self.channel_body(extra=True),
            {'sourceType': 'playlist', 'canonicalKey': PLAYLIST_KEY,
             'canonicalUrl': PLAYLIST_URL, 'includeLivestreams': True},
        ):
            response, seen, _ = self.preview(body, {})
            self.assertEqual(response.status_code, 400, body)
            self.assertEqual(seen, [])


class SizeBytesTestCase(ConfigDirMixin, BridgeTestCase):

    def test_size_sums_downloaded_videos(self):
        self.enable_bridge()
        source = make_source()
        common = dict(source=source, title='A video')
        Media.objects.create(key='aaaaaaaaaaa', downloaded=True, downloaded_filesize=1000, **common)
        Media.objects.create(key='bbbbbbbbbbb', downloaded=True, downloaded_filesize=500, **common)
        Media.objects.create(key='ccccccccccc', downloaded=False, downloaded_filesize=9999, **common)
        response = self.client.get(f'{SOURCES_URL}/{source.pk}', **self.auth_header())
        self.assertEqual(response.status_code, 200)
        body = json.loads(response.content)
        assert_matches_schema(self, body, 'Source')
        self.assertEqual(body['sizeBytes'], 1500)

    def test_size_is_zero_with_nothing_downloaded(self):
        self.enable_bridge()
        source = make_source()
        response = self.client.get(f'{SOURCES_URL}/{source.pk}', **self.auth_header())
        self.assertEqual(json.loads(response.content)['sizeBytes'], 0)


class ReapplyDefaultsTestCase(ConfigDirMixin, BridgeTestCase):

    def reapply(self, body=None):
        if body is None:
            return self.client.post(
                REAPPLY_URL, data='', content_type='application/json', **self.auth_header(),
            )
        return post_json(self.client, REAPPLY_URL, body, **self.auth_header())

    def test_applies_profile_fields_and_keeps_per_source_ones(self):
        self.writable(MEDIANEST_BRIDGE_SOURCE_DEFAULTS=json.dumps({
            'channel': {'write_json': True, 'index_schedule': 86400, 'index_streams': True},
            'playlist': {},
        }))
        source = make_source(write_json=False, index_streams=False)
        other = make_source(
            key='UCzzzzzzzzzzzzzzzzzzzzzz', name='my-own-source', directory='my-own-source',
            write_json=False,
        )
        response = self.reapply()
        self.assertEqual(response.status_code, 200, response.content)
        body = json.loads(response.content)
        assert_matches_schema(self, body, 'ReapplyDefaultsResult')
        self.assertEqual(body['updated'], 1)
        self.assertEqual(body['fields'], ['write_json'])
        source.refresh_from_db()
        other.refresh_from_db()
        self.assertTrue(source.write_json)
        self.assertEqual(source.index_schedule, HOURLY)
        self.assertFalse(source.index_streams)
        self.assertFalse(other.write_json)

        # A second run changes nothing.
        body = json.loads(self.reapply({}).content)
        self.assertEqual(body['updated'], 0)
        self.assertEqual(body['unchanged'], 1)

    def test_a_source_of_a_type_the_bridge_never_makes_is_counted_as_failed(self):
        self.writable(MEDIANEST_BRIDGE_SOURCE_DEFAULTS=json.dumps({
            'channel': {'write_json': True}, 'playlist': {},
        }))
        by_handle = make_source(source_type=Val(YouTube_SourceType.CHANNEL), key='somehandle')
        body = json.loads(self.reapply().content)
        self.assertEqual(body['failed'], 1)
        by_handle.refresh_from_db()
        self.assertFalse(by_handle.write_json)

    def test_a_path_change_that_would_move_a_file_is_left_alone(self):
        self.writable(MEDIANEST_BRIDGE_SOURCE_DEFAULTS=json.dumps({
            'channel': {'media_format': '{yyyy_mm_dd}_{key}.{ext}'},
            'playlist': {},
        }))
        source = make_source()
        before = source.media_format
        with patch('medianest_bridge.reapply_defaults._file_would_move', return_value=True), \
                patch('medianest_bridge.reapply_defaults._media_locked', return_value=False):
            body = json.loads(self.reapply().content)
        self.assertEqual(body['needsRename'], 1)
        self.assertEqual(body['updated'], 0)
        source.refresh_from_db()
        self.assertEqual(source.media_format, before)

        with patch('medianest_bridge.reapply_defaults._media_locked', return_value=True):
            body = json.loads(self.reapply().content)
        self.assertEqual(body['busy'], 1)

        with patch('medianest_bridge.reapply_defaults._file_would_move', return_value=False), \
                patch('medianest_bridge.reapply_defaults._media_locked', return_value=False):
            body = json.loads(self.reapply().content)
        self.assertEqual(body['updated'], 1)
        source.refresh_from_db()
        self.assertEqual(source.media_format, '{yyyy_mm_dd}_{key}.{ext}')

    @override_settings(RENAME_ALL_SOURCES=True)
    def test_any_change_is_held_while_the_rename_cascade_would_move_files(self):
        # Saving a source queues TubeSync's rename of every downloaded file,
        # whichever field changed, so a non-path field is checked too.
        self.writable(MEDIANEST_BRIDGE_SOURCE_DEFAULTS=json.dumps({
            'channel': {'write_json': True}, 'playlist': {},
        }))
        source = make_source(write_json=False)
        with patch('medianest_bridge.reapply_defaults._file_would_move', return_value=True), \
                patch('medianest_bridge.reapply_defaults._media_locked', return_value=False):
            body = json.loads(self.reapply().content)
        self.assertEqual(body['needsRename'], 1)
        source.refresh_from_db()
        self.assertFalse(source.write_json)

    @override_settings(RENAME_ALL_SOURCES=False, RENAME_SOURCES=())
    def test_a_non_path_change_is_applied_when_the_cascade_is_off(self):
        self.writable(MEDIANEST_BRIDGE_SOURCE_DEFAULTS=json.dumps({
            'channel': {'write_json': True}, 'playlist': {},
        }))
        source = make_source(write_json=False)
        with patch('medianest_bridge.reapply_defaults._file_would_move', return_value=True):
            body = json.loads(self.reapply().content)
        self.assertEqual(body['updated'], 1)
        source.refresh_from_db()
        self.assertTrue(source.write_json)

    @override_settings(RENAME_ALL_SOURCES=False, RENAME_SOURCES=())
    def test_a_change_that_moves_no_file_applies_during_a_download(self):
        # `busy` guards file moves; with the cascade off and no path field
        # changed, nothing can move (cubic review on #93).
        self.writable(MEDIANEST_BRIDGE_SOURCE_DEFAULTS=json.dumps({
            'channel': {'write_json': True}, 'playlist': {},
        }))
        source = make_source(write_json=False)
        with patch('medianest_bridge.reapply_defaults._media_locked', return_value=True) as locked:
            body = json.loads(self.reapply().content)
        self.assertEqual(body['updated'], 1)
        locked.assert_not_called()
        source.refresh_from_db()
        self.assertTrue(source.write_json)

    def test_read_only_and_bad_body(self):
        self.enable_bridge()
        self.assertEqual(self.reapply().status_code, 403)
        self.writable()
        self.assertEqual(self.reapply({'all': True}).status_code, 400)

    def test_invalid_defaults_change_nothing(self):
        self.writable(MEDIANEST_BRIDGE_SOURCE_DEFAULTS='{not json')
        response = self.reapply()
        self.assertEqual(response.status_code, 503)
        body = json.loads(response.content)
        self.assertEqual(body['code'], 'PROVIDER_UNAVAILABLE')
        self.assertIn('cannot reapply source defaults', body['detail'])


class CapabilitiesTestCase(BridgeTestCase):

    def test_reports_the_new_capabilities(self):
        self.enable_bridge()
        body = json.loads(self.client.get(CAPS_URL, **self.auth_header()).content)
        assert_matches_schema(self, body, 'Capabilities')
        self.assertTrue(body['previewSource'])
        self.assertTrue(body['sourceOptions'])
        self.assertTrue(body['reapplySourceDefaults'])


class FileWouldMoveTestCase(ConfigDirMixin, BridgeTestCase):

    def test_compares_each_downloaded_file_with_its_new_path(self):
        from unittest.mock import PropertyMock

        from ..reapply_defaults import _file_would_move

        source = make_source()
        media = Media.objects.create(
            source=source, key='aaaaaaaaaaa', title='A video', downloaded=True,
        )
        Media.objects.create(source=source, key='bbbbbbbbbbb', title='Not downloaded')
        media.media_file.name = 'acq-src-x/a.mkv'
        media.save(update_fields=['media_file'])
        current = str(Media.objects.get(pk=media.pk).media_file.path)
        with patch.object(Media, 'filepath', new_callable=PropertyMock, return_value=current):
            self.assertFalse(_file_would_move(source, source))
        with patch.object(Media, 'filepath', new_callable=PropertyMock, return_value='/elsewhere.mkv'):
            self.assertTrue(_file_would_move(source, source))
        with patch.object(Media, 'filepath', new_callable=PropertyMock, side_effect=ValueError('bad')):
            self.assertTrue(_file_would_move(source, source))


class CountOptionsTestCase(BridgeTestCase):

    def test_a_failed_lookup_raises_even_when_the_defaults_ignore_errors(self):
        # CodeRabbit review on #93: an operator's YOUTUBE_DEFAULTS may set
        # ignoreerrors, which would turn a failed count into zero videos.
        from sync import youtube

        from .. import source_preview

        with patch.dict(youtube._defaults, {'ignoreerrors': True}):
            self.assertIs(source_preview._count_opts(10)['ignoreerrors'], False)
