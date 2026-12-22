"""Read-only projection of shared owners onto independent source occurrences."""

import json
import re
from itertools import batched
from pathlib import PurePosixPath

from django.db.models import Count, Q
from django.utils import timezone

from sync.choices import YouTube_SourceType
from sync.models import Media

from . import adopted_files, policy, publication
from .legacy_inventory import (
    check_legacy,
    inventory_ready,
    legacy_references,
    pending_candidates,
)
from .models import ManagedUpload, UploadOccurrence
from .ownership import OwnershipHold, eligible, is_managed_source
from .videolist import VIDEO_ID_PATTERN


def writable():
    return policy.writable() and inventory_ready()


def _state(media, outcome, reason=None, *, binding=None, path=None, size=None):
    owner = binding.upload if binding else None
    return {
        'occurrenceId': str(media.pk),
        'uploadId': media.key,
        'fileId': str(owner.pk) if owner else None,
        'generation': owner.generation if owner else None,
        'revision': owner.revision if owner else 1,
        'creatorId': owner.creator_id if owner else None,
        'referenceCount': binding.references if binding else None,
        **(
            {'provenance': 'historical'}
            if path and owner and adopted_files.historical(owner)
            else {}
        ),
        'policyVersion': owner.policy_version if owner else None,
        'sponsorBlock': owner.sponsor_block if owner else None,
        'sidecars': owner.sidecars if owner else [],
        'complete': bool(path),
        'relativePath': path,
        'sizeBytes': size,
        'outcome': outcome,
        'reason': reason,
    }


def _safe_path(path):
    return bool(path) and not (
        re.search(r'[\\:\x00-\x1f\x7f-\x9f]', path)
        or any(part in ('', '.', '..') for part in path.split('/'))
    )


def legacy_state(media):
    """Check for one safe legacy reference without claiming a file."""
    evidence = check_legacy(upload_id=media.key)
    if evidence.outcome == 'held':
        return _state(media, 'held', evidence.reason)
    if evidence.outcome == 'legacy':
        if len(evidence.paths) != 1 or not _safe_path(evidence.paths[0]):
            return _state(media, 'held', 'AMBIGUOUS_LEGACY_REFERENCE')
        return _state(media, 'legacy', path=evidence.paths[0], size=evidence.size_bytes)
    # No claim yet. A read never creates one or assigns a provisional file ID.
    return None


def _creator_fields(pks):
    # Mirror loaded_metadata's new_metadata precedence without loading
    # a video's entire list of formats for each item on a page.
    result = {
        key: (upload, channel)
        for key, upload, channel in Media.objects.filter(
            pk__in=pks, new_metadata__isnull=False
        ).values_list(
            'pk', 'new_metadata__value__id', 'new_metadata__value__channel_id'
        )
    }
    # Only read the old JSON blobs if the new metadata table lacks the IDs.
    fallback = [key for key in pks if key not in result or not all(result[key])]
    for key, raw in Media.objects.filter(pk__in=fallback).values_list('pk', 'metadata'):
        try:
            legacy = json.loads(raw or '{}')
        except ValueError:
            continue
        if isinstance(legacy, dict):
            upload, channel = result.get(key, (None, None))
            result[key] = (
                upload or legacy.get('id'),
                channel or legacy.get('channel_id'),
            )
    return result


def _verified_file(owner):
    try:
        path = owner.relative_path
        if not (
            owner.creator_id
            and owner.size_bytes
            and adopted_files.verified_policy(owner)
        ):
            return False
        if not _safe_path(path):
            return False
        expected = owner.manifest['files'][path]
        return expected['size'] == owner.size_bytes and publication.matches(
            publication.local(path), expected
        )
    except (OSError, OwnershipHold, KeyError, TypeError, RuntimeError):
        return False


def managed_size_bytes(source=None):
    """Count verified videos once. Retained files count only dataset-wide."""
    if not inventory_ready():
        return None
    owners = ManagedUpload.objects.filter(dataset='default').exclude(state='removed')
    if source is not None:
        owners = owners.filter(
            occurrences__source_uuid=source.pk,
            occurrences__attached=True,
        ).distinct()
    owners = owners.filter(
        Q(state__in=('complete', 'staged', 'missing', 'deleting'))
        | Q(size_bytes__isnull=False)
    ).only(
        'state',
        'size_bytes',
        'manifest',
        'relative_path',
        'creator_id',
        'policy_version',
        'sponsor_block',
        'sponsor_block_categories',
        'dataset',
        'generation',
        'upload_id',
        'sidecars',
    )
    total = 0
    for owner in owners.iterator(chunk_size=500):
        if owner.state != 'complete' or not _verified_file(owner):
            return None
        total += owner.size_bytes
    return total


def referenced_size_bytes(source):
    """Include read-only legacy references, even without a local download."""
    total = managed_size_bytes(source)
    if total is None:
        return None
    bindings = UploadOccurrence.objects.filter(source_uuid=source.pk)
    unbound = (
        Media.objects.filter(source=source)
        .exclude(pk__in=bindings.values('media_uuid'))
        .only(
            'key',
            'source',
            'downloaded',
            'media_file',
            'skip',
            'manual_skip',
            'published',
        )
    )
    for batch in batched(unbound.iterator(chunk_size=500), 500):
        required, keys = set(), set()
        for media in batch:
            media.source = source
            if media.downloaded or media.media_file:
                required.add(media.key)
            elif eligible(media) and VIDEO_ID_PATTERN.fullmatch(media.key):
                keys.add(media.key)
        references = legacy_references(keys | required)
        if references is None or not required.issubset(references):
            return None
        for evidence in references.values():
            if not _safe_path(evidence.paths[0]):
                return None
            total += evidence.size_bytes
    return total


def _owned(media, binding, creator, ready):
    owner = binding.upload
    if (
        owner.dataset != 'default'
        or binding.source_uuid != media.source_id
        or owner.upload_id != media.key
        or binding.generation != owner.generation
    ):
        return _state(media, 'held', 'OCCURRENCE_CHANGED')
    if owner.state == 'removed':
        return _state(media, 'removed', binding=binding)
    if owner.state == 'deleting':
        return _state(media, 'held', 'REMOVAL_PENDING', binding=binding)
    if not binding.attached and binding.references:
        return _state(media, 'held', 'OCCURRENCE_DETACHED')
    if owner.state in ('missing', 'held', 'failed'):
        return _state(
            media, owner.state, owner.reason or 'OWNER_UNAVAILABLE', binding=binding
        )
    if owner.creator_id and (
        creator != (media.key, owner.creator_id)
        or (
            media.source.source_type == YouTube_SourceType.CHANNEL_ID
            and media.source.key != owner.creator_id
        )
    ):
        # A bad occurrence must not invalidate the verified shared file.
        return _state(
            media,
            'held',
            'CREATOR_CONFLICT' if creator and all(creator) else 'CREATOR_UNVERIFIED',
        )
    initiating = owner.trigger_media_uuid == media.pk
    if owner.state == 'complete':
        if not ready:
            return _state(media, 'held', 'MOUNT_UNVERIFIED', binding=binding)
        if not _verified_file(owner):
            return _state(media, 'missing', 'FILE_MISSING', binding=binding)
        outcome = 'new' if initiating else 'reused'
        if not binding.attached:
            outcome = 'retained'
        return _state(
            media,
            outcome,
            binding=binding,
            path=owner.relative_path,
            size=owner.size_bytes,
        )
    if owner.state not in ('new', 'acquiring', 'staged') or owner.reason:
        return _state(
            media, 'held', owner.reason or 'OWNER_UNAVAILABLE', binding=binding
        )
    return _state(media, 'new' if initiating else 'joining', binding=binding)


def snapshots(rows):
    """Check bindings once per page, including rows with old file flags."""
    if not rows or not policy.protected():
        return dict.fromkeys(m.pk for m in rows)
    bindings = {
        b.pk: b
        for b in UploadOccurrence.objects.filter(media_uuid__in=[m.pk for m in rows])
        .select_related('upload')
        .annotate(
            references=Count(
                'upload__occurrences', filter=Q(upload__occurrences__attached=True)
            )
        )
    }
    states, candidates = {}, []
    for media in rows:
        if (
            is_managed_source(media.source)
            and not media.downloaded
            and not media.media_file
            and VIDEO_ID_PATTERN.fullmatch(media.key)
        ):
            candidates.append(media)
        elif media.pk in bindings:
            # Never treat a bound occurrence as an untouched historical row.
            states[media.pk] = (
                _state(media, 'held', 'OCCURRENCE_CHANGED'),
                False,
                False,
            )
        else:
            states[media.pk] = (None, None, False)
    if not candidates:
        return states
    creators = _creator_fields(bindings)
    ready = inventory_ready()
    # Most indexed uploads have no legacy candidate. A single indexed
    # query avoids opening the inventory separately for each negative.
    absent = pending_candidates(m.key for m in candidates if m.pk not in bindings)
    for media in candidates:
        binding = bindings.get(media.pk)
        allowed = eligible(media, binding.override if binding else False)
        active = False
        if binding:
            state = _owned(media, binding, creators.get(media.pk), ready)
            owner = binding.upload
            active = bool(
                owner.claim_token
                and owner.lease_until
                and owner.lease_until > timezone.now()
            )
            allowed = allowed and binding.attached
        elif allowed and not ready:
            state = _state(media, 'held', 'INVENTORY_INCOMPLETE')
        elif allowed and media.key not in absent:
            state = legacy_state(media)
        else:
            state = None
        states[media.pk] = (state, allowed, active)
    return states


def direct_add(item, media):
    """Bind even a pre-index add to its occurrence without inventing a file."""
    if 'singleCopy' in item or not policy.protected():
        return item
    historical = media.downloaded or media.media_file
    reason = 'LEGACY_EVIDENCE_REQUIRED' if historical else 'AWAITING_FILE_CLAIM'
    # This proof belongs only to the add reply. Ordinary reads must leave
    # historical rows alone and cannot create an owner or a membership.
    item.update(
        singleCopyKind='managed',
        singleCopy=_state(media, 'held', reason),
        relativePath=None,
        filename=None,
        sizeBytes=None,
    )
    if historical:
        item.update(normalizedState='unknown', eligible=False, downloadedAt=None)
    return item


def project(item, media, snapshot):
    if snapshot is None:
        return item
    state, allowed, active = snapshot
    if allowed is not None:
        item['eligible'] = bool(allowed and media.can_download)
    if state is None:
        item['singleCopyKind'] = (
            'historical' if media.downloaded or media.media_file else 'unclaimed'
        )
        return item
    item['singleCopyKind'] = 'managed'
    item['singleCopy'] = state
    path = state['relativePath']
    item.update(
        relativePath=path,
        sizeBytes=state['sizeBytes'],
        filename=PurePosixPath(path).name if path else None,
    )
    # Eligibility governs new transfers, so a pause, age cap or automatic skip
    # cannot withdraw a verified file. Only a manual skip or a detach does.
    if state['complete'] and state['outcome'] != 'retained' and not media.manual_skip:
        status = 'downloaded'
    elif not allowed:
        status = 'skipped' if media.skip or media.manual_skip else 'ineligible'
    elif state['outcome'] in ('failed', 'missing'):
        status = 'failed'
    elif state['outcome'] == 'held':
        status = 'unknown'
    elif active:
        status = 'downloading'
    else:
        return item
    item['normalizedState'] = status
    if status != 'failed':
        item.update(error=None, failureKind=None, retryAt=None)
    return item
