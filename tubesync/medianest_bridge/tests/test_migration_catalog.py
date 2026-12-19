from uuid import uuid4

from django.test import SimpleTestCase

from ..migration_catalog import _job, jobs_clear


class MigrationCatalogJobTests(SimpleTestCase):
    def test_source_jobs_are_not_misclassified_as_media_jobs(self):
        media, source = str(uuid4()), str(uuid4())
        for name in (
            'sync.tasks.delete_all_media_for_source',
            'rename_all_media_for_source',
            'sync.tasks.cleanup_removed_media',
            'scan_feed',
        ):
            with self.subTest(name=name):
                task = _job('task', name, 'queued', [source])
                self.assertEqual(task['sourceId'], source)
                self.assertIsNone(task['mediaId'])
                self.assertFalse(jobs_clear([task], [media], [source]))
                self.assertTrue(jobs_clear([task], [media], ['other-source']))

    def test_media_job_and_unscopable_jobs(self):
        media, source = str(uuid4()), str(uuid4())
        task = _job('task', 'sync.tasks.download_media_file', 'running', [media])
        self.assertFalse(jobs_clear([task], [media], [source]))
        self.assertTrue(jobs_clear([task], [], [source]))
        for name, args in [
            ('foreign.tasks.delete_media', [str(uuid4())]),
            ('index_source', []),
            ('index_source', [str(uuid4())]),
            ('sync.tasks.index_source', [str(uuid4())]),
            ('rename_media', ['bad-id']),
            ('cleanup_old_media', [str(uuid4())]),
        ]:
            self.assertFalse(
                jobs_clear([_job('task', name, 'scheduled', args)], [media], [source])
            )
