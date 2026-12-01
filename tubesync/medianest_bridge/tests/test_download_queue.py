from datetime import timedelta
from unittest.mock import patch

from django.utils import timezone
from huey import MemoryHuey

from sync.models import Media

from .base import BridgeTestCase
from .test_endpoints import assert_matches_schema
from .test_mapping import make_download_task
from .test_source_controls import API, make_media, make_source


class DownloadQueueTests(BridgeTestCase):

    def setUp(self):
        super().setUp()
        self.enable_bridge(MEDIANEST_BRIDGE_READ_ONLY='true')
        self.queue = MemoryHuey()

        @self.queue.task()
        def download_media_file(media_id, override=False):
            raise AssertionError('Reading the download queue must never execute tasks')

        self.download_task = download_media_file
        queue_patch = patch('medianest_bridge.download_queue.get_queue', return_value=self.queue)
        queue_patch.start()
        self.addCleanup(queue_patch.stop)

    def read(self):
        response = self.client.get(f'{API}/download-queue', **self.auth_header())
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        assert_matches_schema(self, body, 'DownloadQueue')
        return body['sources']

    def video(self, source, key, **state):
        video = make_media(source, key=key, title=key)
        Media.objects.filter(pk=video.pk).update(**({'can_download': True} | state))
        return video

    def test_capability_and_authentication(self):
        self.assertEqual(self.client.get(f'{API}/download-queue').status_code, 401)
        capabilities = self.client.get(f'{API}/capabilities', **self.auth_header()).json()
        self.assertTrue(capabilities['readDownloadQueue'])
        self.assertEqual(self.read(), [])

    def test_full_eligible_backlog_with_retries_and_overrides(self):
        source = make_source(download_cap=3600)
        index_only = make_source(key='UCgone0000000000000000', name='Index', directory='index', download_media=False)
        self.video(source, 'eligible')
        scheduled = self.video(source, 'scheduled')
        for _ in range(2):
            self.queue.enqueue(self.download_task.s(str(scheduled.pk)))
        retry = self.video(source, 'retrying')
        now = timezone.now()
        failed_state = dict(start_at=now - timedelta(minutes=1), end_at=now, failed_at=now)
        make_download_task(retry, **failed_state)
        task = self.download_task.s(str(retry.pk))
        task.eta = (now + timedelta(minutes=15)).replace(tzinfo=None)
        self.queue.add_schedule(task)
        make_download_task(self.video(source, 'terminal'), **failed_state)
        self.video(source, 'downloaded', downloaded=True)
        self.video(source, 'auto-skipped', skip=True)
        self.video(source, 'manual-skip', manual_skip=True)
        self.video(source, 'over-cap', published=now - timedelta(hours=2))
        make_media(source, key='unknown-eligibility')
        self.video(index_only, 'index-only')
        manual = self.video(index_only, 'manual-download')
        self.queue.enqueue(self.download_task.s(str(manual.pk), override=True))
        revoked = self.video(index_only, 'revoked-override')
        revoked_task = self.download_task.s(str(revoked.pk), override=True)
        self.queue.enqueue(revoked_task)
        self.queue.revoke(revoked_task, revoke_once=True)
        pending_ids = [queued.id for queued in self.queue.pending()]
        scheduled_ids = [queued.id for queued in self.queue.scheduled()]

        self.assertCountEqual(self.read(), [
            {'sourceId': str(source.pk), 'waiting': 3, 'active': []},
            {'sourceId': str(index_only.pk), 'waiting': 1, 'active': []},
        ])
        self.assertTrue(self.queue.is_revoked(revoked_task, peek=True))
        self.assertCountEqual([queued.id for queued in self.queue.pending()], pending_ids)
        self.assertCountEqual([queued.id for queued in self.queue.scheduled()], scheduled_ids)

    def test_waiting_to_running_to_downloaded(self):
        source = make_source()
        video = self.video(source, 'Current video')
        self.assertEqual(self.read(), [{'sourceId': str(source.pk), 'waiting': 1, 'active': []}])

        make_download_task(video)
        self.assertEqual(self.read(), [{
            'sourceId': str(source.pk), 'waiting': 0,
            'active': [{'id': str(video.pk), 'title': 'Current video'}],
        }])

        Media.objects.filter(pk=video.pk).update(downloaded=True)
        self.assertEqual(self.read(), [])

    def test_a_queued_job_outlives_eligibility_but_still_obeys_the_skip_flag(self):
        source = make_source()
        video = self.video(source, 'queued-video', can_download=False)
        self.assertEqual(self.read(), [])

        self.queue.enqueue(self.download_task.s(str(video.pk)))
        self.assertEqual(self.read(), [{'sourceId': str(source.pk), 'waiting': 1, 'active': []}])

        Media.objects.filter(pk=video.pk).update(manual_skip=True)
        self.assertEqual(self.read(), [])

    def test_only_the_latest_attempt_for_each_waiting_video_matters(self):
        source = make_source()
        recovered = self.video(source, 'recovered')
        failed = self.video(source, 'recent-failure')
        self.video(source, 'no-attempt-yet')
        downloaded = self.video(source, 'old-download', downloaded=True)
        now = timezone.now()
        older_start = now - timedelta(hours=1)
        older_end = now - timedelta(minutes=55)
        newer_start = now - timedelta(minutes=10)
        newer_end = now - timedelta(minutes=9)
        make_download_task(recovered, start_at=older_start, failed_at=older_end, end_at=older_end)
        make_download_task(recovered, start_at=newer_start, end_at=newer_end)
        make_download_task(failed, start_at=older_start, end_at=older_end)
        make_download_task(failed, start_at=newer_start, failed_at=newer_end, end_at=newer_end)
        make_download_task(downloaded, start_at=now - timedelta(minutes=1), failed_at=now, end_at=now)

        self.assertEqual(self.read(), [{'sourceId': str(source.pk), 'waiting': 2, 'active': []}])
