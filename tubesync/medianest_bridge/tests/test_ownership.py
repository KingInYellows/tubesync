"""Synthetic source rows only. Bulk creation bypasses upstream task signals."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

from django.db import IntegrityError, connection, connections, transaction
from django.utils import timezone

from sync.choices import IndexSchedule, YouTube_SourceType
from sync.models import Media, Source

from ..models import ManagedUpload, UploadOccurrence
from ..ownership import (
    OwnershipHold,
    attach,
    detach,
    eligible_media,
    locked_upload,
    reference_count,
    save_upload,
)
from .base import BridgeTestCase, BridgeTransactionTestCase

UPLOAD = 'A5-hOasZc_1'


def occurrence(key=UPLOAD, *, direct=False, **settings):
    suffix = uuid.uuid4().hex
    name = f'acq-src-{suffix}'
    fields = {'name': name, 'key': suffix, 'directory': name}
    if direct:
        fields.update(
            name='Test video list',
            key=f'medianest-videolist-{suffix}',
            source_type=YouTube_SourceType.PLAYLIST,
            index_schedule=IndexSchedule.NEVER,
            index_streams=False,
            index_videos=False,
        )
    fields.update(settings)
    source = Source(**fields)
    Source.objects.bulk_create([source])
    media = Media(source=source, key=key, published=timezone.now())
    Media.objects.bulk_create([media])
    return media


class OwnershipTest(BridgeTestCase):
    def test_no_implicit_adoption_or_legacy_rewrites(self):
        item = occurrence()
        # A pre-activation worker can still write the upstream tables.
        before = {'downloaded': True, 'media_file': 'legacy/test.mp4'}
        Media.objects.filter(pk=item.pk).update(**before)
        self.assertFalse(ManagedUpload.objects.exists())
        with self.assertRaisesRegex(OwnershipHold, 'LEGACY_EVIDENCE'):
            attach(item)
        with self.assertRaisesRegex(OwnershipHold, 'INELIGIBLE'):
            attach(occurrence(name='Native source'), override=True)
        self.assertFalse(ManagedUpload.objects.exists())
        self.assertFalse(UploadOccurrence.objects.exists())
        self.assertEqual(Media.objects.values(*before).get(pk=item.pk), before)

    def test_exact_dataset_and_upload_keys_and_constraint(self):
        a = occurrence()
        b = occurrence(UPLOAD.swapcase())
        c = occurrence()
        owners = [attach(a), attach(b), attach(c, dataset='Default')]
        self.assertEqual(len({o.id for o in owners}), 3)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ManagedUpload.objects.create(upload_id=UPLOAD, trigger_media_uuid=a.pk)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Media.objects.bulk_create([Media(source=a.source, key=UPLOAD)])
        with self.assertRaisesRegex(OwnershipHold, 'OCCURRENCE_CHANGED'):
            attach(a, dataset='another')
        self.assertEqual(ManagedUpload.objects.count(), 3)

    def test_database_collations_on_supported_engines(self):
        for key in ('dataset', 'upload_id'):
            field = ManagedUpload._meta.get_field(key)
            for vendor, expected in (
                ('mysql', 'utf8mb4_bin'),
                ('postgresql', 'C'),
                ('sqlite', 'BINARY'),
            ):
                with patch.object(connection, 'vendor', vendor):
                    self.assertEqual(
                        field.db_parameters(connection)['collation'], expected
                    )

    def test_independent_eligibility_pause_cap_and_manual_intent(self):
        index_only = occurrence(download_media=False)
        direct = occurrence(direct=True)
        with self.assertRaisesRegex(OwnershipHold, 'INELIGIBLE'):
            attach(index_only)
        owner = attach(index_only, override=True)
        self.assertEqual(attach(index_only).revision, owner.revision)
        self.assertEqual(attach(direct).id, owner.id)
        self.assertCountEqual(eligible_media(owner), [index_only, direct])
        Source.objects.filter(pk=index_only.source_id).update(index_schedule=0)
        self.assertEqual(eligible_media(owner), [direct])
        with self.assertRaisesRegex(OwnershipHold, 'INELIGIBLE'):
            attach(index_only, override=True)
        Source.objects.filter(pk=index_only.source_id).update(
            index_schedule=3600, download_cap=3600
        )
        Media.objects.filter(pk=index_only.pk).update(
            published=timezone.now() - timedelta(days=1)
        )
        with self.assertRaisesRegex(OwnershipHold, 'INELIGIBLE'):
            attach(index_only, override=True)
        Media.objects.filter(pk=direct.pk).update(manual_skip=True)
        self.assertFalse(eligible_media(owner))
        with self.assertRaisesRegex(OwnershipHold, 'INELIGIBLE'):
            attach(direct, override=True)
        self.assertEqual(reference_count(owner), 2)

    def test_cloned_source_cannot_take_ownership_or_erase_evidence(self):
        video = occurrence()
        owner = attach(video)
        clone = occurrence(key=UPLOAD.swapcase()).source
        Media.objects.filter(pk=video.pk).update(source=clone)
        self.assertFalse(eligible_media(owner))
        with self.assertRaisesRegex(OwnershipHold, 'OCCURRENCE_CHANGED'):
            attach(video)
        self.assertEqual(reference_count(owner), 1)
        self.assertEqual(owner.occurrences.get().source_uuid, video.source_id)
        self.assertEqual(detach(video.pk).revision, 2)
        self.assertEqual(detach(video.pk).revision, 2)
        self.assertEqual(reference_count(owner), 0)

    def test_readd_reuses_retained_file_and_stale_retry_cannot_reattach(self):
        first = occurrence()
        owner = attach(first)
        save_upload(owner, state='complete', relative_path='creator/episode.mkv')
        detached = detach(first.pk)
        self.assertEqual(detached.state, 'complete')
        self.assertEqual(reference_count(owner), 0)
        with self.assertRaisesRegex(OwnershipHold, 'OCCURRENCE_CHANGED'):
            attach(first)
        second = occurrence()
        again = attach(second)
        self.assertEqual(again.id, owner.id)
        self.assertEqual(again.generation, 1)
        self.assertEqual(again.relative_path, 'creator/episode.mkv')
        self.assertEqual(eligible_media(again), [second])
        self.assertEqual(detach(first.pk).revision, again.revision)
        self.assertEqual(reference_count(again), 1)

    def test_pending_deletion_blocks_attach_and_replacement_fences_stale_writes(self):
        old = occurrence()
        new = occurrence()
        stale = attach(old)
        with locked_upload(UPLOAD) as owner:
            save_upload(
                owner,
                state='deleting',
                policy_version=2,
                sidecars=[{'language': 'en'}],
                manifest={'proof': 'synthetic'},
            )
        with self.assertRaisesRegex(OwnershipHold, 'REMOVAL_PENDING'):
            attach(new)
        owner = detach(old.pk)
        save_upload(owner, state='removed')
        replacement = attach(new)
        self.assertEqual(replacement.generation, 2)
        self.assertEqual(replacement.revision, 5)
        self.assertEqual(replacement.id, stale.id)
        self.assertEqual(replacement.trigger_media_uuid, new.pk)
        self.assertIsNone(replacement.policy_version)
        self.assertEqual(replacement.sidecars, [])
        self.assertEqual(replacement.manifest, {})
        self.assertEqual(UploadOccurrence.objects.get(pk=old.pk).generation, 1)
        self.assertEqual(UploadOccurrence.objects.get(pk=new.pk).generation, 2)
        with self.assertRaisesRegex(OwnershipHold, 'STALE_REVISION'):
            save_upload(stale, state='complete')
        self.assertEqual(attach(new).state, 'new')


class OwnershipConcurrencyTest(BridgeTransactionTestCase):
    def test_separate_connections_create_attach_and_retry_together(self):
        contenders = [occurrence(), occurrence(), occurrence(direct=True)] * 2
        barrier = Barrier(len(contenders))

        def compete(media):
            try:
                connection.ensure_connection()
                identity = id(connection.connection)
                barrier.wait(timeout=20)
                return identity, attach(media).id
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=len(contenders)) as pool:
            results = list(pool.map(compete, contenders))
        self.assertEqual(len({ident for ident, _ in results}), len(contenders))
        owner = ManagedUpload.objects.get()
        self.assertEqual({pk for _, pk in results}, {owner.pk})
        self.assertEqual(owner.revision, 3)
        self.assertEqual(reference_count(owner), 3)
        self.assertCountEqual(eligible_media(owner), contenders[:3])
        self.assertEqual(attach(contenders[0]).revision, 3)
