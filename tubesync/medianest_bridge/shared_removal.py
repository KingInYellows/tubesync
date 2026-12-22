"""Detach by default. Deletion needs a durable, generation-bound receipt.

Commit the claim before any unlink. A retry may tolerate absent files only
after the *whole* manifest was verified and its directory identity committed.
No source deletion, missing row or old request can authorize a new generation.
"""

import hashlib
import os
import re
import stat
from pathlib import Path
from uuid import UUID

from django.conf import settings
from django.db import DatabaseError, transaction

from common.logger import log
from common.yt_dlp import retry_django_db
from sync.models import Media

from . import acquisition, policy, publication, shared_reads
from .cleanup_hold import cleanup_held
from .models import ManagedUpload, SharedRemoval, UploadOccurrence
from .ownership import (
    OwnershipHold,
    is_managed_source,
    locked_upload,
    reference_count,
    save_upload,
)
from .videolist import VIDEO_ID_PATTERN, is_videolist


def _finish(receipt, outcome, count, reason=None, *, retained_state=None):
    target = receipt.request.copy()
    target.pop('deleteFiles')
    receipt.response = dict(
        target, outcome=outcome, referenceCount=count, reason=reason
    )
    if retained_state is not None:
        receipt.response['retainedState'] = retained_state
    receipt.save(update_fields=['response', 'files'])
    return receipt


def _retained_state(item):
    # The transfer may have completed since the caller's preview. Read the
    # detached revision under the upload lock while the direct list's media
    # row still supplies creator evidence. Preserve an unproven receipt as is.
    snapshot = shared_reads.snapshots([item])[item.pk]
    state = snapshot and snapshot[0]
    if (
        state
        and state['outcome'] == 'retained'
        and state['complete']
        and state['referenceCount'] == 0
        and state['reason'] is None
        and (
            state['sponsorBlock'] is not None or state.get('provenance') == 'historical'
        )
    ):
        return state
    return None


def _withdraw(media):
    # Channel indexing must not re-add the video. A direct add, however,
    # must get a fresh UUID, distinct from this detached occurrence.
    media.skip = media.manual_skip = True
    if is_videolist(media.source):
        media._retire_shared_occurrence = True
        media.delete()
    else:
        Media.objects.filter(pk=media.pk).update(skip=True, manual_skip=True)


def _media(target):
    item = (
        Media.objects.select_related('source')
        .select_for_update()
        .filter(pk=target['occurrenceId'], source_id=target['sourceId'])
        .first()
    )
    if (
        item
        and item.key == target['uploadId']
        and is_managed_source(item.source)
        and not item.media_file
        and not item.downloaded
    ):
        return item
    return None


@retry_django_db(5)
@transaction.atomic(durable=True)
def _begin(key, target):
    receipt, created = SharedRemoval.objects.select_for_update().get_or_create(
        key_hash=key, defaults={'request': target}
    )
    if not created:
        if receipt.request != target:
            raise OwnershipHold('IDEMPOTENCY_CONFLICT')
        return receipt
    if target['fileId'] is None:
        item = _media(target)
        if not item or UploadOccurrence.objects.filter(pk=item.pk).exists():
            return _finish(receipt, 'refused', None, 'OCCURRENCE_CHANGED')
        _withdraw(item)
        return _finish(receipt, 'detached', None)
    try:
        with locked_upload(target['uploadId']) as owner:
            return _prepare(receipt, owner)
    except ManagedUpload.DoesNotExist:
        return _finish(receipt, 'refused', None, 'STALE_GENERATION')


def _staged_caption(owner):
    # A crash between the exclusive write and the manifest commit leaves
    # a private file without a marker. Do not retire its generation.
    try:
        stage = publication.local(f'.medianest-staging/{owner.pk}/{owner.generation}')
        return any(path.name.startswith('caption-') for path in stage.iterdir())
    except FileNotFoundError:
        # Historical owners can have no stage. A missing expected one is drift.
        return bool(owner.staging_path)
    except (OSError, RuntimeError, OwnershipHold):
        return True


def _deletion_held(owner):
    return (
        cleanup_held()
        or owner.claim_token
        or owner.lease_until
        or not isinstance(owner.manifest, dict)
        or 'placing' in owner.manifest
        or 'retainedCaptions' in owner.manifest
        or _staged_caption(owner)
    )


def _binding(owner, target):
    return owner.occurrences.filter(
        pk=target['occurrenceId'],
        source_uuid=target['sourceId'],
        generation=target['generation'],
        attached=True,
    )


def _prepare(receipt, owner):
    target = receipt.request
    binding = _binding(owner, target)
    if (
        str(owner.pk) != target['fileId']
        or owner.generation != target['generation']
        or not binding.exists()
    ):
        return _finish(receipt, 'refused', None, 'STALE_GENERATION')
    item = _media(target)
    if not item:
        return _finish(receipt, 'refused', None, 'OCCURRENCE_CHANGED')
    count = reference_count(owner)
    if target['deleteFiles']:
        if count > 1:
            return _finish(receipt, 'refused', count, 'SHARED_FILE')
        if owner.state != 'complete' or _deletion_held(owner):
            return _finish(receipt, 'refused', count, 'MEDIA_BUSY')
        try:
            receipt.files = _manifest(owner)
        except (ValueError, KeyError, TypeError):
            return _finish(receipt, 'refused', count, 'FILE_REMOVAL_UNCONFIRMED')
    binding.update(attached=False)
    if not target['deleteFiles']:
        save_upload(owner)
        kept = count == 1 and owner.state == 'complete'
        retained = _retained_state(item) if kept else None
        _withdraw(item)
        return _finish(
            receipt,
            'retained' if kept else 'detached',
            count - 1,
            retained_state=retained,
        )
    _withdraw(item)
    save_upload(owner, state='deleting', reason='FILE_REMOVAL_UNCONFIRMED')
    return _finish(receipt, 'pending', 0, 'FILE_REMOVAL_UNCONFIRMED')


def _manifest(owner):
    """A corrupt manifest must never expand authority to a different episode."""
    video = Path(owner.relative_path)
    files = owner.manifest['files']
    if (
        not re.fullmatch(r'UC[\w-]{22}', owner.creator_id, re.ASCII)
        or video.is_absolute()
        or len(video.parts) not in (3, 4)
        or '..' in video.parts
        or video.parts[-3] != f'creator-{owner.creator_id}'
        or not re.fullmatch(r'Season [0-9]{4}', video.parts[-2])
        or not video.stem.endswith(f'[{owner.upload_id}]')
        or video.suffix not in {'.mkv', '.mp4', '.webm'}
        or not isinstance(files, dict)
        or not isinstance(files.get(owner.relative_path), dict)
        or str(video.with_suffix('.nfo')) not in files
        or files[owner.relative_path]['size'] != owner.size_bytes
    ):
        raise ValueError
    for name, proof in files.items():
        path = Path(name)
        if (
            str(path) != name
            or path.parent != video.parent
            or (
                path != video
                and not re.fullmatch(
                    re.escape(video.stem) + r'\.(?:nfo|jpg|webp|[\w.-]+\.vtt)',
                    path.name,
                    re.ASCII,
                )
            )
            or not isinstance(proof, dict)
            or not {'dev', 'ino', 'size', 'mtime_ns', 'sha256'} <= proof.keys()
        ):
            raise ValueError
    return files


def _check_identity(info, proof):
    if not (
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and info.st_dev == proof['dev']
        and info.st_ino == proof['ino']
        and info.st_size == proof['size']
        and info.st_mtime_ns == proof['mtime_ns']
    ):
        raise ValueError


def _inspect(receipt, video, *, hash_content=False):
    root = Path(settings.DOWNLOAD_ROOT).resolve(strict=True)
    directory = root / video.parent
    if directory.resolve(strict=True) != directory:
        raise ValueError
    info = directory.stat()
    identity = [info.st_dev, info.st_ino]
    if receipt.directory_identity and identity != receipt.directory_identity:
        raise ValueError
    paths = []
    for path in directory.iterdir():
        if not path.name.startswith((video.stem + '.', video.stem + '-')):
            continue
        proof = receipt.files[str(path.relative_to(root))]
        _check_identity(path.lstat(), proof)
        if hash_content:
            with path.open('rb') as stream:
                _check_identity(os.fstat(stream.fileno()), proof)
                if hashlib.file_digest(stream, 'sha256').hexdigest() != proof['sha256']:
                    raise ValueError
        paths.append((path, proof))
    if receipt.directory_identity is None and len(paths) != len(receipt.files):
        raise ValueError
    return identity, paths


def _resume(receipt):
    if cleanup_held():
        return receipt.response
    target = receipt.request
    owner = ManagedUpload.objects.get(pk=target['fileId'])
    if owner.generation != target['generation'] or owner.state != 'deleting':
        return SharedRemoval.objects.get(pk=receipt.pk).response
    video = Path(owner.relative_path)
    # No database transaction across video hashing. The 'deleting' state
    # prevents new claims, attachments and sidecar work in the meantime.
    identity, _ = _inspect(receipt, video, hash_content=True)
    if receipt.directory_identity is None:
        SharedRemoval.objects.filter(
            pk=receipt.pk, directory_identity__isnull=True
        ).update(directory_identity=identity)
    with locked_upload(target['uploadId']) as owner:
        receipt.refresh_from_db()
        if (
            owner.state != 'deleting'
            or str(owner.pk) != target['fileId']
            or owner.generation != target['generation']
            or owner.relative_path != str(video)
            or reference_count(owner)
            or not policy.writable()
            or _deletion_held(owner)
            or _manifest(owner) != receipt.files
        ):
            return receipt.response
        _, paths = _inspect(receipt, video)
        # Remove the video last. Failure leaves the claim and all proofs.
        for path, proof in sorted(paths, key=lambda pair: pair[0].name == video.name):
            _check_identity(path.lstat(), proof)
            path.unlink()
        # Persist directory mutations before we commit the verified receipt.
        folder = Path(settings.DOWNLOAD_ROOT) / video.parent
        fd = os.open(folder, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        if _inspect(receipt, video)[1]:
            return receipt.response
        save_upload(
            owner,
            state='removed',
            reason=None,
            relative_path=None,
            size_bytes=None,
            sidecars=[],
            manifest={},
        )
        return _finish(receipt, 'verified', 0).response


def _recover_busy(target):
    """Let a *later* request succeed. This one keeps its recorded refusal."""
    try:
        acquisition.recover_captions(
            target['fileId'],
            target['generation'],
            check_binding=lambda owner: (
                owner.upload_id == target['uploadId']
                and _binding(owner, target).exists()
                and _media(target) is not None
            ),
        )
    except (
        OSError,
        RuntimeError,  # Path.resolve() on a symlink loop before Python 3.13
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        AttributeError,
        DatabaseError,
        ManagedUpload.DoesNotExist,
    ) as error:
        # A live worker or an unproven file. Deletion stays refused.
        log.warning(
            'Caption work is still unsettled for upload %s: %s',
            target['uploadId'],
            getattr(error, 'reason', type(error).__name__),
        )


def _target_uuid(value):
    """Receipts echo canonical SingleCopyUuidOrNull values, including nil and max."""
    raw = str(value).lower()
    parsed = UUID(raw)
    # UUID.version is None for non-RFC variants.
    if raw != str(parsed) or (
        parsed.int not in (0, 2**128 - 1) and parsed.version not in range(1, 9)
    ):
        raise ValueError
    return raw


def remove(
    *,
    source_uuid,
    media_uuid,
    upload_id,
    file_id,
    generation,
    delete_files,
    idempotency_key,
):
    if not policy.writable():
        raise OwnershipHold('SINGLE_COPY_DISABLED')
    if (
        not isinstance(idempotency_key, str)
        or not idempotency_key.strip()
        or len(idempotency_key) > 255
        or not isinstance(upload_id, str)
        or not VIDEO_ID_PATTERN.fullmatch(upload_id)
        or type(delete_files) is not bool
        or (file_id is None) != (generation is None)
        or (delete_files and file_id is None)
        or (
            generation is not None
            and (type(generation) is not int or not 1 <= generation < 2**53)
        )
    ):
        raise OwnershipHold('INVALID_REQUEST')
    try:
        target = {
            'sourceId': _target_uuid(source_uuid),
            'occurrenceId': _target_uuid(media_uuid),
            'uploadId': upload_id,
            'fileId': _target_uuid(file_id) if file_id is not None else None,
            'generation': generation,
            'deleteFiles': delete_files,
        }
    except ValueError as exc:
        raise OwnershipHold('INVALID_REQUEST') from exc
    key = hashlib.sha256(idempotency_key.encode()).hexdigest()
    receipt = _begin(key, target)
    if receipt.response['outcome'] == 'pending':
        try:
            return _resume(receipt)
        except (OSError, ValueError, TypeError, KeyError, ManagedUpload.DoesNotExist):
            # Never convert a missing mount or changed identity to absence.
            receipt.refresh_from_db()
    elif receipt.response['reason'] == 'MEDIA_BUSY':
        # After an interruption with no eligible source, nothing else would
        # ever finish the caption work that caused this refusal.
        _recover_busy(target)
    return receipt.response
