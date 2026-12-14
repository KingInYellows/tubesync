import json
import logging
from collections import deque
from datetime import timedelta
from unittest.mock import patch
from PIL import Image
from django.test import TestCase, Client, override_settings
from django.urls import reverse
from django.utils import timezone
from sync.choices import (
    CapChoices, Fallback, IndexSchedule, SourceResolution, Val,
    YouTube_AudioCodec, YouTube_SourceType, YouTube_VideoCodec,
)
from sync.models import Source, Media
from sync.tasks import (
    cleanup_old_media,
    download_media_image,
    download_media_metadata,
    get_model_tasks,
    index_source,
    refresh_formats,
    schedule_indexing,
)
from .fixtures import all_test_metadata


def download_task_has_override(media):
    # Mirrors medianest_bridge/mapping.py's _task_has_override(): task_params[1]
    # is repr(task_obj.kwargs), a string, not a real dict.
    tasks = get_model_tasks(str(media.pk), name='download_media_file')
    return any("'override': True" in (t.task_params[1] or '') for t in tasks)

class TasksTestCase(TestCase):

    def setUp(self):
        # Disable general logging for test case
        logging.disable(logging.CRITICAL)

    def test_delete_old_media(self):
        src1 = Source.objects.create(key='aaa', name='aaa', directory='/tmp/a', delete_old_media=False, days_to_keep=14)
        src2 = Source.objects.create(key='bbb', name='bbb', directory='/tmp/b', delete_old_media=True, days_to_keep=14)

        now = timezone.now()

        m11 = Media.objects.create(source=src1, downloaded=True, key='a11', download_date=now - timedelta(days=5)) # noqa: F841
        m12 = Media.objects.create(source=src1, downloaded=True, key='a12', download_date=now - timedelta(days=25)) # noqa: F841
        m13 = Media.objects.create(source=src1, downloaded=False, key='a13') # noqa: F841

        m21 = Media.objects.create(source=src2, downloaded=True, key='a21', download_date=now - timedelta(days=5)) # noqa: F841
        m22 = Media.objects.create(source=src2, downloaded=True, key='a22', download_date=now - timedelta(days=25))
        m23 = Media.objects.create(source=src2, downloaded=False, key='a23') # noqa: F841
        self.assertEqual(src1.media_source.all().count(), 3)

        self.assertEqual(src2.media_source.all().count(), 3)

        cleanup_old_media.call_local(durable=False)

        self.assertEqual(src1.media_source.all().count(), 3)
        self.assertEqual(src2.media_source.all().count(), 3)
        self.assertEqual(Media.objects.filter(pk=m22.pk).exists(), False)
        self.assertEqual(Media.objects.filter(source=src2, key=m22.key, skip=True).exists(), True)


class IndexOnlySkipMetadataRuntimeGuardTestCase(TestCase):
    '''
        Covers the runtime guard at the top of download_media_metadata()
        and download_media_image(): a task that was already queued before
        a source flipped to index-only (or that index_source() scheduled
        directly for a brand-new item on an index-only source, bypassing
        media_post_save()'s own scheduling gate) must become a silent
        no-op instead of touching YouTube -- and must not raise, retry, or
        get marked failed.
    '''

    def setUp(self):
        logging.disable(logging.CRITICAL)

    def tearDown(self):
        logging.disable(logging.NOTSET)

    def test_download_media_metadata_is_a_noop_for_index_only_source(self):
        source = Source.objects.create(
            key='ro-meta', name='ro-meta', directory='/tmp/ro-meta',
            download_media=False,
        )
        media = Media.objects.create(source=source, key='vid1', title='Vid 1', published=timezone.now())
        with patch.object(Media, 'index_metadata') as mocked_index:
            result = download_media_metadata.call_local(str(media.pk))
        mocked_index.assert_not_called()
        self.assertIsNone(result)
        media.refresh_from_db()
        self.assertFalse(media.has_metadata)

    def test_download_media_image_is_a_noop_for_index_only_source(self):
        source = Source.objects.create(
            key='ro-thumb', name='ro-thumb', directory='/tmp/ro-thumb',
            download_media=False,
        )
        media = Media.objects.create(source=source, key='vid2', title='Vid 2', published=timezone.now())
        with patch('sync.tasks.get_remote_image') as mocked_fetch:
            result = download_media_image.call_local(str(media.pk), media.thumbnail)
        mocked_fetch.assert_not_called()
        self.assertFalse(result)
        media.refresh_from_db()
        self.assertFalse(media.thumb_file_exists)

    def test_normal_source_metadata_task_still_hits_the_indexer(self):
        # Confirms the guard is specific to index-only sources, not a
        # blanket short-circuit.
        source = Source.objects.create(
            key='rw-meta', name='rw-meta', directory='/tmp/rw-meta',
            download_media=True,
        )
        media = Media.objects.create(source=source, key='vid3', title='Vid 3', published=timezone.now())
        fake_response = json.loads(all_test_metadata['minimal'])
        with patch.object(Media, 'index_metadata', return_value=fake_response) as mocked_index:
            download_media_metadata.call_local(str(media.pk))
        mocked_index.assert_called_once()

    @override_settings(INDEX_ONLY_SKIP_METADATA=False)
    def test_setting_disabled_restores_upstream_metadata_fetch(self):
        source = Source.objects.create(
            key='ro-legacy-meta', name='ro-legacy-meta', directory='/tmp/ro-legacy-meta',
            download_media=False,
        )
        media = Media.objects.create(source=source, key='vid4', title='Vid 4', published=timezone.now())
        fake_response = json.loads(all_test_metadata['minimal'])
        with patch.object(Media, 'index_metadata', return_value=fake_response) as mocked_index:
            download_media_metadata.call_local(str(media.pk))
        mocked_index.assert_called_once()

    @override_settings(INDEX_ONLY_SKIP_METADATA=False)
    def test_setting_disabled_restores_upstream_thumbnail_fetch(self):
        source = Source.objects.create(
            key='ro-legacy-thumb', name='ro-legacy-thumb', directory='/tmp/ro-legacy-thumb',
            download_media=False,
        )
        media = Media.objects.create(source=source, key='vid5', title='Vid 5', published=timezone.now())
        # A real (tiny) image, not a bare MagicMock -- download_media_image()
        # compares its .width/.height to the resize thresholds and then
        # actually calls .save() on it.
        fake_image = Image.new('RGB', (16, 16))
        with patch('sync.tasks.get_remote_image', return_value=fake_image) as mocked_fetch:
            download_media_image.call_local(str(media.pk), media.thumbnail)
        mocked_fetch.assert_called_once()


class ManualActionBypassesIndexOnlyGuardTestCase(TestCase):
    '''
        A user-initiated action (MediaRedownloadView's redownload
        confirmation, MediaItemView's thumbnail-redownload action) must
        still work for an index-only source's media -- the rc9 gate's
        step 6 proof manually redownloads one item from an index-only
        pilot source via media-redownload. manual=True on
        download_media_metadata()/download_media_image() is how those
        views ask for that, bypassing the automatic-scheduling-only
        index-only guard.
    '''

    def setUp(self):
        logging.disable(logging.CRITICAL)

    def tearDown(self):
        logging.disable(logging.NOTSET)

    def test_manual_metadata_fetch_bypasses_guard_and_schedules_download(self):
        source = Source.objects.create(
            key='ro-manual-meta', name='ro-manual-meta', directory='/tmp/ro-manual-meta',
            download_media=False,
            source_resolution=Val(SourceResolution.VIDEO_1080P),
            source_vcodec=Val(YouTube_VideoCodec.VP9),
            source_acodec=Val(YouTube_AudioCodec.OPUS),
            prefer_60fps=False,
            prefer_hdr=False,
            fallback=Val(Fallback.FAIL),
        )
        media = Media.objects.create(
            source=source, key='vid-manual-1', title='Vid Manual 1', published=timezone.now(),
        )
        self.assertFalse(media.has_metadata)
        self.assertFalse(media.can_download)

        fake_response = json.loads(all_test_metadata['minimal'])
        with patch.object(Media, 'index_metadata', return_value=fake_response) as mocked_index:
            download_media_metadata.call_local(str(media.pk), manual=True)
        mocked_index.assert_called_once()

        media.refresh_from_db()
        self.assertTrue(media.has_metadata)
        self.assertTrue(media.can_download)
        # download_media_metadata(manual=True), on success, explicitly
        # schedules download_media_file(override=True) itself -- the
        # automatic scheduling in media_post_save() never would, since
        # source.download_media is still False.
        self.assertTrue(download_task_has_override(media))

    def test_manual_metadata_fetch_on_normal_source_is_unaffected(self):
        # The manual kwarg must not change behavior for a normal source:
        # media_post_save()'s own automatic download_media_file scheduling
        # already covers it, so download_media_metadata() must not
        # double-schedule an extra override=True task.
        source = Source.objects.create(
            key='rw-manual-meta', name='rw-manual-meta', directory='/tmp/rw-manual-meta',
            download_media=True,
            source_resolution=Val(SourceResolution.VIDEO_1080P),
            source_vcodec=Val(YouTube_VideoCodec.VP9),
            source_acodec=Val(YouTube_AudioCodec.OPUS),
            prefer_60fps=False,
            prefer_hdr=False,
            fallback=Val(Fallback.FAIL),
        )
        media = Media.objects.create(
            source=source, key='vid-manual-2', title='Vid Manual 2', published=timezone.now(),
        )
        fake_response = json.loads(all_test_metadata['minimal'])
        with patch.object(Media, 'index_metadata', return_value=fake_response) as mocked_index:
            download_media_metadata.call_local(str(media.pk), manual=True)
        mocked_index.assert_called_once()
        media.refresh_from_db()
        self.assertTrue(media.can_download)
        # media_post_save()'s own automatic scheduling already covers this
        # (source.download_media is True): no override=True task exists,
        # only the plain automatic one.
        self.assertFalse(download_task_has_override(media))
        self.assertTrue(get_model_tasks(str(media.pk), name='download_media_file').exists())

    def test_bridge_retry_downloads_a_video_the_filters_skip(self):
        # download_after=True (the MediaNest bridge's retry): on a normal
        # source whose download cap skips the video once its metadata is
        # in, the automatic scheduling never downloads it, so the manual
        # override download is chained here (Codex review on tubesync #86).
        source = Source.objects.create(
            key='rw-bridge-retry', name='rw-bridge-retry', directory='/tmp/rw-bridge-retry',
            download_media=True,
            download_cap=Val(CapChoices.CAP_7DAYS),
            source_resolution=Val(SourceResolution.VIDEO_1080P),
            source_vcodec=Val(YouTube_VideoCodec.VP9),
            source_acodec=Val(YouTube_AudioCodec.OPUS),
            prefer_60fps=False,
            prefer_hdr=False,
            fallback=Val(Fallback.FAIL),
        )
        media = Media.objects.create(
            source=source, key='vid-bridge-retry', title='Vid Bridge Retry',
            published=timezone.now() - timezone.timedelta(days=30),
        )
        fake_response = json.loads(all_test_metadata['minimal'])
        with patch.object(Media, 'index_metadata', return_value=fake_response):
            download_media_metadata.call_local(str(media.pk), manual=True, download_after=True)
        media.refresh_from_db()
        self.assertTrue(media.skip)
        self.assertTrue(download_task_has_override(media))

    def test_skip_committed_during_the_metadata_fetch_is_kept(self):
        # CodeRabbit review on tubesync #86: the task loads the video before
        # its network fetch; a bridge skip committed meanwhile must survive
        # the save and get no chained download.
        source = Source.objects.create(
            key='rw-skip-race', name='rw-skip-race', directory='/tmp/rw-skip-race',
            download_media=False,
        )
        media = Media.objects.create(
            source=source, key='vid-skip-race', title='Vid Skip Race',
            published=timezone.now() - timezone.timedelta(days=30),
        )
        fake_response = json.loads(all_test_metadata['minimal'])

        def fetch_while_skipped(*args, **kwargs):
            Media.objects.filter(pk=media.pk).update(skip=True, manual_skip=True)
            return fake_response

        with patch.object(Media, 'index_metadata', side_effect=fetch_while_skipped):
            download_media_metadata.call_local(str(media.pk), manual=True, download_after=True)
        media.refresh_from_db()
        self.assertTrue(media.skip)
        self.assertTrue(media.manual_skip)
        self.assertTrue(media.has_metadata)
        self.assertFalse(download_task_has_override(media))

    def test_skip_committed_during_a_format_refresh_is_kept(self):
        # Codex review on tubesync #86: Media.refresh_formats() clears skip
        # on an instance loaded before a skip committed; the task's save
        # must keep the committed skip.
        source = Source.objects.create(
            key='rw-refresh-race', name='rw-refresh-race', directory='/tmp/rw-refresh-race',
            download_media=False,
        )
        media = Media.objects.create(
            source=source, key='vid-refresh-race', title='Vid Refresh Race',
            published=timezone.now() - timezone.timedelta(days=30),
        )

        def refresh_while_skipped(self):
            Media.objects.filter(pk=self.pk).update(skip=True, manual_skip=True)
            self.skip = False
            return (True, False, 'refreshed')

        with patch('sync.tasks.wait_for_errors'), \
                patch.object(Media, 'refresh_formats', refresh_while_skipped):
            refresh_formats.call_local(str(media.pk))
        media.refresh_from_db()
        self.assertTrue(media.skip)
        self.assertTrue(media.manual_skip)

    def test_skip_committed_during_a_thumbnail_fetch_is_kept(self):
        # Codex review on tubesync #86: the thumbnail task saves the whole
        # row it loaded before its network fetch.
        source = Source.objects.create(
            key='rw-thumb-race', name='rw-thumb-race', directory='/tmp/rw-thumb-race',
            download_media=False,
        )
        media = Media.objects.create(
            source=source, key='vid-thumb-race', title='Vid Thumb Race', published=timezone.now(),
        )

        def fetch_while_skipped(*args, **kwargs):
            Media.objects.filter(pk=media.pk).update(skip=True, manual_skip=True)
            return Image.new('RGB', (16, 16))

        with patch('sync.tasks.get_remote_image', side_effect=fetch_while_skipped):
            download_media_image.call_local(str(media.pk), media.thumbnail, manual=True)
        media.refresh_from_db()
        self.assertTrue(media.skip)
        self.assertTrue(media.manual_skip)

    def test_manual_thumbnail_fetch_bypasses_guard(self):
        source = Source.objects.create(
            key='ro-manual-thumb', name='ro-manual-thumb', directory='/tmp/ro-manual-thumb',
            download_media=False,
        )
        media = Media.objects.create(
            source=source, key='vid-manual-3', title='Vid Manual 3', published=timezone.now(),
        )
        fake_image = Image.new('RGB', (16, 16))
        with patch('sync.tasks.get_remote_image', return_value=fake_image) as mocked_fetch:
            result = download_media_image.call_local(str(media.pk), media.thumbnail, manual=True)
        mocked_fetch.assert_called_once()
        self.assertTrue(result)
        media.refresh_from_db()
        self.assertTrue(media.thumb_file_exists)

class BridgeSkipRaceTestCase(TestCase):
    '''
        MED-851: the retry/skip races left after tubesync #86. A skip here
        is what the MediaNest bridge (and TubeSync's own Skip) writes:
        skip and manual_skip both set.
    '''

    def setUp(self):
        logging.disable(logging.CRITICAL)

    def tearDown(self):
        logging.disable(logging.NOTSET)

    def make(self, key, **source_overrides):
        fields = dict(
            key=f'race-{key}', name=f'race-{key}', directory=f'/tmp/race-{key}',
            download_media=True,
            source_resolution=Val(SourceResolution.VIDEO_1080P),
            source_vcodec=Val(YouTube_VideoCodec.VP9),
            source_acodec=Val(YouTube_AudioCodec.OPUS),
            prefer_60fps=False,
            prefer_hdr=False,
            fallback=Val(Fallback.FAIL),
        )
        fields.update(source_overrides)
        source = Source.objects.create(**fields)
        media = Media.objects.create(
            source=source, key=f'vid-{key}', title=f'Vid {key}',
            published=timezone.now() - timezone.timedelta(days=30),
        )
        return source, media

    def skip_after_the_reread(self, media):
        '''keep_committed_skip() runs, then a skip commits before the save:
        the gap a re-read alone cannot close (items 2 and 4).'''
        from sync import tasks

        real = tasks.keep_committed_skip

        def keep_then_skip(instance):
            real(instance)
            Media.objects.filter(pk=media.pk).update(skip=True, manual_skip=True)

        return patch.object(tasks, 'keep_committed_skip', side_effect=keep_then_skip)

    def assert_skipped(self, media):
        media.refresh_from_db()
        self.assertTrue(media.skip)
        self.assertTrue(media.manual_skip)

    def test_metadata_save_keeps_a_skip_after_the_reread(self):
        _, media = self.make('meta-gap', download_cap=Val(CapChoices.CAP_7DAYS))
        fake_response = json.loads(all_test_metadata['minimal'])
        with patch.object(Media, 'index_metadata', return_value=fake_response), \
                self.skip_after_the_reread(media):
            download_media_metadata.call_local(str(media.pk))
        self.assert_skipped(media)
        self.assertTrue(media.has_metadata)

    def test_format_refresh_keeps_a_skip_after_the_reread(self):
        _, media = self.make('refresh-gap')

        def refreshed(instance):
            instance.skip = False
            return (True, False, 'refreshed')

        with patch('sync.tasks.wait_for_errors'), \
                patch.object(Media, 'refresh_formats', refreshed), \
                self.skip_after_the_reread(media):
            refresh_formats.call_local(str(media.pk))
        self.assert_skipped(media)

    def test_format_refresh_still_clears_a_filter_skip(self):
        # Upstream: refreshing formats clears skip so the filters decide
        # again. Only a manual skip is protected.
        _, media = self.make('refresh-unskip')
        Media.objects.filter(pk=media.pk).update(skip=True)

        def refreshed(instance):
            instance.skip = False
            return (True, False, 'refreshed')

        with patch('sync.tasks.wait_for_errors'), \
                patch.object(Media, 'refresh_formats', refreshed), \
                patch('sync.signals.filter_media', return_value=False):
            refresh_formats.call_local(str(media.pk))
        media.refresh_from_db()
        self.assertFalse(media.skip)

    def test_a_retry_format_refresh_queues_no_automatic_download(self):
        # cubic review on #92: the retry's manual download can still be
        # waiting for a worker when the refresh saves the row, and
        # media_post_save() only sees running downloads.
        def refreshed(instance):
            instance.skip = False
            instance.can_download = True
            return (True, False, 'refreshed')

        for manual_download, expected in ((False, 1), (True, 0)):
            with self.subTest(manual_download=manual_download):
                _, media = self.make(f'refresh-auto-{manual_download}')
                get_model_tasks(str(media.pk)).delete()
                with patch('sync.tasks.wait_for_errors'), \
                        patch.object(Media, 'refresh_formats', refreshed), \
                        patch('sync.signals.filter_media', return_value=False):
                    refresh_formats.call_local(str(media.pk), manual_download=manual_download)
                downloads = get_model_tasks(str(media.pk), name='download_media_file')
                self.assertEqual(downloads.count(), expected)

    def test_thumbnail_save_writes_only_the_thumbnail(self):
        _, media = self.make('thumb-gap', download_media=False)

        def fetch_while_renamed(*args, **kwargs):
            # After the task loaded the row (cubic review on #92).
            Media.objects.filter(pk=media.pk).update(title='Renamed meanwhile')
            return Image.new('RGB', (16, 16))

        with patch('sync.tasks.get_remote_image', side_effect=fetch_while_renamed), \
                self.skip_after_the_reread(media):
            self.assertTrue(
                download_media_image.call_local(str(media.pk), media.thumbnail, manual=True),
            )
        self.assert_skipped(media)
        self.assertEqual(media.title, 'Renamed meanwhile')
        self.assertTrue(media.thumb_file_exists)

    def premiere_error(self):
        from sync.youtube import YouTubeError
        return YouTubeError('ERROR: [youtube] vid: Premieres in 5 hours')

    def test_premiere_marks_a_waiting_premiere(self):
        _, media = self.make('premiere')
        with patch.object(Media, 'index_metadata', side_effect=self.premiere_error()):
            download_media_metadata.call_local(str(media.pk))
        media.refresh_from_db()
        self.assertTrue(media.manual_skip)
        self.assertFalse(media.skip)
        self.assertGreater(media.published, timezone.now() + timezone.timedelta(hours=4))
        # Once it starts, upcoming_media() lets it download as before.
        Media.objects.filter(pk=media.pk).update(
            published=timezone.now() - timezone.timedelta(minutes=5),
        )
        from sync.tasks import upcoming_media
        upcoming_media.call_local()
        media.refresh_from_db()
        self.assertFalse(media.manual_skip)

    def test_skip_during_a_premiere_error_fetch_is_kept(self):
        # Item 3: the premiere branch used to save the row it loaded before
        # the fetch, and upcoming_media() later cleared both flags.
        _, media = self.make('premiere-skip')
        published = media.published
        error = self.premiere_error()

        def fetch_while_skipped(*args, **kwargs):
            Media.objects.filter(pk=media.pk).update(skip=True, manual_skip=True)
            raise error

        with patch.object(Media, 'index_metadata', side_effect=fetch_while_skipped):
            download_media_metadata.call_local(str(media.pk))
        self.assert_skipped(media)
        self.assertEqual(media.published, published)

    def test_upcoming_media_keeps_a_skip_made_while_it_runs(self):
        # cubic review on #92: the skip lands after upcoming_media()'s query.
        _, media = self.make('upcoming-race')
        Media.objects.filter(pk=media.pk).update(
            skip=False, manual_skip=True,
            published=timezone.now() - timezone.timedelta(minutes=5),
        )
        real = Media.wait_for_premiere

        def started_then_skipped(instance):
            result = real(instance)
            Media.objects.filter(pk=instance.pk).update(skip=True, manual_skip=True)
            return result

        from sync.tasks import upcoming_media
        with patch.object(Media, 'wait_for_premiere', started_then_skipped):
            upcoming_media.call_local()
        self.assert_skipped(media)

    def test_upcoming_media_leaves_a_skip_by_a_person_alone(self):
        _, media = self.make('upcoming-skip')
        Media.objects.filter(pk=media.pk).update(
            skip=True, manual_skip=True,
            published=timezone.now() - timezone.timedelta(minutes=5),
        )
        from sync.tasks import upcoming_media
        upcoming_media.call_local()
        self.assert_skipped(media)

    def run_download(self, media, override, **flags):
        '''Runs the download; flags are committed after download_checklist()
        passes, before the media lock (cubic review on #92).'''
        from sync.tasks import download_media_file

        def checklist_then_flags(*args, **kwargs):
            if flags:
                Media.objects.filter(pk=media.pk).update(**flags)
            return True

        with patch('sync.tasks.wait_for_errors'), \
                patch.object(Media, 'download_checklist', side_effect=checklist_then_flags), \
                patch.object(Media, 'download_media', side_effect=RuntimeError('downloading')) as fetch:
            try:
                download_media_file.call_local(str(media.pk), override=override)
            except RuntimeError:
                pass
        return fetch

    def test_download_rechecks_a_skip_under_the_media_lock(self):
        # Item 5: the skip lands after download_checklist() passed.
        _, media = self.make('lock-skip')
        skipped = dict(skip=True, manual_skip=True)
        self.run_download(media, override=False, **skipped).assert_not_called()
        # A manual skip stops a retry's override download too.
        Media.objects.filter(pk=media.pk).update(skip=False, manual_skip=False)
        self.run_download(media, override=True, **skipped).assert_not_called()

    def test_override_download_still_downloads_a_filter_skip(self):
        _, media = self.make('lock-filter')
        self.run_download(media, override=True, skip=True).assert_called_once()
        self.run_download(media, override=False, skip=True).assert_not_called()

    def test_retry_of_a_video_the_filters_pass_queues_one_manual_download(self):
        # Item 7: download_after=True on a normal source whose filters pass
        # used to leave only the automatic download.
        _, media = self.make('retry-pass')
        media.published = timezone.now()
        media.save()
        get_model_tasks(str(media.pk)).delete()
        fake_response = json.loads(all_test_metadata['minimal'])
        with patch.object(Media, 'index_metadata', return_value=fake_response):
            download_media_metadata.call_local(str(media.pk), manual=True, download_after=True)
        media.refresh_from_db()
        self.assertFalse(media.skip)
        downloads = list(get_model_tasks(str(media.pk), name='download_media_file'))
        self.assertEqual(len(downloads), 1)
        self.assertIn("'override': True", downloads[0].task_params[1])


class IndexSourceSkipsIndexOnlyFetchTestCase(TestCase):
    '''
        index_source() schedules metadata/thumbnail fetches for a
        brand-new item directly (bypassing media_post_save()'s own
        scheduling gate entirely), unconditional on source.download_media
        before this fix. It must not create those TaskHistory rows at all
        for an index-only source, matching the scheduling gate in
        media_post_save().
    '''

    def setUp(self):
        logging.disable(logging.CRITICAL)

    def tearDown(self):
        logging.disable(logging.NOTSET)

    def _run_index_with_one_fake_video(self, source):
        fake_video = {
            'id': 'newvid1',
            'duration': 120,
            'title': 'New Video',
            'ie_key': 'Youtube',
            'timestamp': int(timezone.now().timestamp()),
        }
        with patch.object(
            Source, 'index_media', return_value=(deque([fake_video]), {'newvid1'}),
        ):
            index_source.call_local(str(source.pk))
        return Media.objects.get(source=source, key='newvid1')

    def test_index_only_source_creates_no_fetch_tasks_for_new_media(self):
        source = Source.objects.create(
            key='ro-index', name='ro-index', directory='/tmp/ro-index',
            source_type=Val(YouTube_SourceType.CHANNEL),
            download_media=False,
        )
        media = self._run_index_with_one_fake_video(source)
        self.assertFalse(get_model_tasks(str(media.pk), name='download_media_metadata').exists())
        self.assertFalse(get_model_tasks(str(media.pk), name='download_media_thumbnails').exists())
        # Title/duration/published still come through from the index
        # listing itself, independent of any per-item metadata fetch.
        self.assertEqual(media.title, 'New Video')
        self.assertEqual(media.duration, 120)
        self.assertIsNotNone(media.published)

    def test_normal_source_still_creates_fetch_tasks_for_new_media(self):
        source = Source.objects.create(
            key='rw-index', name='rw-index', directory='/tmp/rw-index',
            source_type=Val(YouTube_SourceType.CHANNEL),
            download_media=True,
        )
        media = self._run_index_with_one_fake_video(source)
        self.assertTrue(get_model_tasks(str(media.pk), name='download_media_metadata').exists())
        self.assertTrue(get_model_tasks(str(media.pk), name='download_media_thumbnails').exists())

    @override_settings(INDEX_ONLY_SKIP_METADATA=False)
    def test_setting_disabled_restores_upstream_index_scheduling(self):
        source = Source.objects.create(
            key='ro-index-legacy', name='ro-index-legacy', directory='/tmp/ro-index-legacy',
            source_type=Val(YouTube_SourceType.CHANNEL),
            download_media=False,
        )
        media = self._run_index_with_one_fake_video(source)
        self.assertTrue(get_model_tasks(str(media.pk), name='download_media_metadata').exists())
        self.assertTrue(get_model_tasks(str(media.pk), name='download_media_thumbnails').exists())


class ScheduleIndexingFeedScanTestCase(TestCase):
    '''
        ADR-0004: schedule_indexing() only enqueues upstream's hourly
        scan_feed task when settings.ENABLE_FEED_SCAN is True (default False).
    '''

    def setUp(self):
        logging.disable(logging.CRITICAL)

    def tearDown(self):
        logging.disable(logging.NOTSET)

    def _create_source(self):
        return Source.objects.create(
            source_type=Val(YouTube_SourceType.CHANNEL),
            key='UC_feed_scan_test',
            name='Feed Scan Test',
            directory='feed_scan_test',
            index_schedule=Val(IndexSchedule.EVERY_24_HOURS),
            target_schedule=timezone.now() + timedelta(days=2),
        )

    def test_feed_scan_is_skipped_by_default(self):
        self._create_source()
        with patch('sync.tasks.scan_feed') as mock_scan_feed:
            schedule_indexing.call_local()
        mock_scan_feed.using.assert_not_called()

    @override_settings(ENABLE_FEED_SCAN=True)
    def test_feed_scan_enqueued_when_enabled(self):
        source = self._create_source()
        with patch('sync.tasks.scan_feed') as mock_scan_feed:
            schedule_indexing.call_local()
        mock_scan_feed.using.assert_called_once()
        mock_scan_feed.using.return_value.enqueue.assert_called_once()
        self.assertEqual(
            mock_scan_feed.using.return_value.enqueue.call_args.args[0],
            str(source.pk),
        )


class ManualDownloadSchedulingParityTestCase(TestCase):
    '''
        MediaRedownloadView.form_valid()'s can_download branch (the
        "Begin Downloading" link) and download_media_metadata(manual=
        True)'s own chained download (the "Fetch Metadata and Download"
        link) both schedule a manual (override=True) download_media_file
        task via the single schedule_manual_media_download() helper
        (sync/tasks.py) -- not their own independently-parameterized
        TaskHistory.schedule() calls. This is deliberate: if a user
        triggers both paths for the same media close together,
        common/huey.py's own duplicate-task handling
        (on_executing_remove_duplicates()) only revokes a pending
        duplicate when the executing task's priority/retries match (or
        dominate) the pending one's -- which requires identical
        scheduling parameters on both sides regardless of which one
        starts first. Proving that huey actually revokes one requires a
        running consumer (out of scope for a unit test); this instead
        proves the parity itself directly.
    '''

    def setUp(self):
        logging.disable(logging.CRITICAL)

    def tearDown(self):
        logging.disable(logging.NOTSET)

    def _make_index_only_source_and_media(self, key_suffix, **media_overrides):
        source = Source.objects.create(
            key=f'ro-parity-{key_suffix}', name=f'ro-parity-{key_suffix}',
            directory=f'/tmp/ro-parity-{key_suffix}',
            download_media=False,
            source_resolution=Val(SourceResolution.VIDEO_1080P),
            source_vcodec=Val(YouTube_VideoCodec.VP9),
            source_acodec=Val(YouTube_AudioCodec.OPUS),
            prefer_60fps=False,
            prefer_hdr=False,
            fallback=Val(Fallback.FAIL),
        )
        media = Media.objects.create(
            source=source, key=f'vid-parity-{key_suffix}',
            title=f'Vid Parity {key_suffix}', published=timezone.now(),
            **media_overrides,
        )
        return source, media

    def test_view_and_chain_schedule_download_with_identical_parameters(self):
        # View path: media already downloadable (as if an earlier manual
        # fetch already succeeded) -- this is what the can_download
        # branch schedules from.
        _, view_media = self._make_index_only_source_and_media(
            'view', can_download=True,
        )
        response = Client().post(
            reverse('sync:redownload-media', kwargs={'pk': view_media.pk}),
        )
        self.assertEqual(response.status_code, 302)
        view_task = get_model_tasks(str(view_media.pk), name='download_media_file').get()

        # Chain path: a manual metadata fetch makes a different media
        # downloadable and schedules its own download.
        _, chain_media = self._make_index_only_source_and_media('chain')
        fake_response = json.loads(all_test_metadata['minimal'])
        with patch.object(Media, 'index_metadata', return_value=fake_response):
            download_media_metadata.call_local(str(chain_media.pk), manual=True)
        chain_task = get_model_tasks(str(chain_media.pk), name='download_media_file').get()

        self.assertEqual(view_task.priority, chain_task.priority)
        # task_params[1] is repr(kwargs) -- task_params[0] (the media pk)
        # legitimately differs between the two media used here, so only
        # the kwargs portion is compared.
        self.assertEqual(view_task.task_params[1], chain_task.task_params[1])
