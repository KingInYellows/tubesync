"""Generation and membership boundaries for a managed download root.

Call attach only after activation and the legacy absence check. Hold the
upload lock for short state transitions, never while fetching metadata or
transferring files. A lease owner must recheck its token under this lock
before publishing. No action here changes a Source, a Media or a file.
"""

from contextlib import contextmanager

from django.db import connection, transaction
from django.db.models import F

from common.yt_dlp import retry_django_db
from sync.models import Media

from .deletion import FOLDER_PREFIX
from .models import ManagedUpload, UploadOccurrence
from .videolist import VIDEO_ID_PATTERN, is_videolist


class OwnershipHold(ValueError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def is_managed_source(source):
    # A video list has a user-supplied display name and a reserved key.
    return is_videolist(source) or (
        source.name.startswith(FOLDER_PREFIX)
        and source.directory.startswith(FOLDER_PREFIX)
    )


def eligible(media, override=False):
    """Manual selection can opt in to index-only, never undo a withdrawal."""
    source = media.source
    if not is_managed_source(source) or media.skip or media.manual_skip:
        return False
    if not source.index_schedule and not is_videolist(source):
        return False
    if not source.download_media and not (override and source.index_schedule):
        return False
    cutoff = source.download_cap_date
    return not cutoff or bool(media.published and media.published > cutoff)


def reference_count(owner):
    # A paused membership still protects the file. Never trust a missing
    # upstream row alone as evidence that an occurrence was detached.
    return owner.occurrences.filter(attached=True).count()


def eligible_media(owner):
    """Recheck the current source and selection for every candidate."""
    bindings = {
        row.media_uuid: row
        for row in owner.occurrences.filter(attached=True, generation=owner.generation)
    }
    candidates = (
        Media.objects.filter(pk__in=bindings).select_related('source').order_by('pk')
    )
    if connection.in_atomic_block:
        candidates = candidates.select_for_update()
    return [
        media
        for media in candidates
        if media.key == owner.upload_id
        and media.source_id == bindings[media.pk].source_uuid
        and eligible(media, bindings[media.pk].override)
    ]


def _locked_query(dataset, upload_id):
    query = ManagedUpload.objects.filter(dataset=dataset, upload_id=upload_id)
    if connection.vendor == 'sqlite':
        # SQLite ignores SELECT FOR UPDATE. Reserve the writer slot *before*
        # the first read, even when the owner doesn't yet exist.
        query.update(revision=F('revision'))
    return query.select_for_update()


@contextmanager
def locked_upload(upload_id, *, dataset='default'):
    """Serialize an existing owner's state and membership changes."""
    with transaction.atomic():
        yield _locked_query(dataset, upload_id).get()


def save_upload(owner, **changes):
    """Advance a snapshot, rejecting stale or replaced owner instances."""
    if {'pk', 'id', 'revision', 'upload_id', 'dataset'}.intersection(changes):
        raise ValueError('immutable owner identity or revision')
    changes['revision'] = owner.revision + 1
    updated = ManagedUpload.objects.filter(
        pk=owner.pk, revision=owner.revision, generation=owner.generation
    ).update(**changes)
    if not updated:
        raise OwnershipHold('STALE_REVISION')
    for name, value in changes.items():
        setattr(owner, name, value)
    return owner


def _replacement(owner, media):
    # Only a verified deletion ('removed') permits a new generation.
    # Reuse neither its worker token nor its cut, paths or sidecar evidence.
    if reference_count(owner):
        raise OwnershipHold('STALE_GENERATION')
    return {
        'generation': owner.generation + 1,
        'trigger_media_uuid': media.pk,
        'state': 'new',
        'reason': None,
        'creator_id': None,
        'relative_path': None,
        'size_bytes': None,
        'policy_version': None,
        'sponsor_block': None,
        'sponsor_block_categories': [],
        'sidecars': [],
        'claim_token': None,
        'lease_until': None,
        'staging_path': None,
        'manifest': {},
    }


@retry_django_db(5)
@transaction.atomic
def attach(media, *, dataset='default', override=False):
    """Idempotently join a new occurrence to its dataset's single owner."""
    if not VIDEO_ID_PATTERN.fullmatch(media.key):
        raise OwnershipHold('INVALID_UPLOAD_ID')
    if not dataset or len(dataset) > 100 or dataset != dataset.strip():
        raise OwnershipHold('INVALID_DATASET')
    owner, created = _locked_query(dataset, media.key).get_or_create(
        dataset=dataset, upload_id=media.key, defaults={'trigger_media_uuid': media.pk}
    )
    if owner.state == 'deleting':
        raise OwnershipHold('REMOVAL_PENDING')
    current = (
        Media.objects.select_related('source')
        .select_for_update()
        .filter(pk=media.pk)
        .first()
    )
    if not current or current.source_id != media.source_id or current.key != media.key:
        raise OwnershipHold('OCCURRENCE_CHANGED')
    binding = UploadOccurrence.objects.filter(pk=current.pk).first()
    if binding:
        if (
            not binding.attached
            or binding.upload_id != owner.pk
            or binding.generation != owner.generation
            or binding.source_uuid != current.source_id
        ):
            raise OwnershipHold('OCCURRENCE_CHANGED')
    elif current.downloaded or current.media_file:
        raise OwnershipHold('LEGACY_EVIDENCE')
    if not eligible(current, override or (binding and binding.override)):
        raise OwnershipHold('INELIGIBLE')
    if binding:
        if override and not binding.override:
            binding.override = True
            binding.save(update_fields=['override'])
            save_upload(owner)
        return owner
    changes = _replacement(owner, current) if owner.state == 'removed' else {}
    UploadOccurrence.objects.create(
        media_uuid=current.pk,
        source_uuid=current.source_id,
        upload=owner,
        generation=changes.get('generation', owner.generation),
        override=override,
    )
    if not created:
        save_upload(owner, **changes)
    return owner


@retry_django_db(5)
def detach(media_uuid):
    """Detach once, preserving the binding even after upstream deletion."""
    binding = (
        UploadOccurrence.objects.select_related('upload').filter(pk=media_uuid).first()
    )
    if not binding:
        return None
    with locked_upload(
        binding.upload.upload_id, dataset=binding.upload.dataset
    ) as owner:
        if owner.occurrences.filter(pk=media_uuid, attached=True).update(
            attached=False
        ):
            save_upload(owner)
        return owner
