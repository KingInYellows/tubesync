"""Single-copy branch of TubeSync's existing rate-limited download task."""

import errno
import fcntl
import json
import os
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from sync.choices import TaskQueue, Val, YouTube_SourceType
from sync.creator_episode import EpisodeHold, reserve_episode

from . import adopted_files, captions, policy, publication
from .cleanup_hold import cleanup_held, workers_held
from .legacy_inventory import check_legacy, inventory_ready
from .models import ManagedUpload
from .retention import workspace
from .ownership import (
    OwnershipHold,
    attach,
    eligible_media,
    is_managed_source,
    locked_upload,
    save_upload,
)
from .transfer import transfer, verify_video


def intercept(media):
    return is_managed_source(media.source) and (
        os.getenv('MEDIANEST_SINGLE_COPY') == 'enabled' or policy.protected()
    )


def _active():
    if not policy.writable() or not inventory_ready():
        raise OwnershipHold('WRITER_PAUSED')


def _requesters(owner):
    """Eligible memberships whose own metadata agrees with the stored identity."""
    return [
        item
        for item in eligible_media(owner)
        if item.loaded_metadata.get('channel_id') == owner.creator_id
        and item.loaded_metadata.get('id') == owner.upload_id
        and (
            item.source.source_type != YouTube_SourceType.CHANNEL_ID
            or item.source.key == owner.creator_id
        )
    ]


def _require_claim(owner, token):
    if owner.claim_token != token:
        raise OwnershipHold('STALE_WORKER')
    _active()
    media = _requesters(owner)
    if not media:
        raise OwnershipHold('NO_ELIGIBLE_SOURCE')
    return media


def _reserve(media, owner):
    expected = owner.creator_id
    if media.source.source_type == YouTube_SourceType.CHANNEL_ID:
        if expected and media.source.key != expected:
            raise EpisodeHold('CREATOR_CONFLICT')
        expected = media.source.key
    return reserve_episode(
        dataset=owner.dataset,
        upload_id=media.key,
        metadata=media.loaded_metadata,
        extension=media.source.extension,
        expected_channel_id=expected,
    )


def _claim(media, token, reservation, check_target=None):
    """Called only while holding this owner's generation-specific worker.lock."""
    with locked_upload(media.key) as owner:
        if (
            owner.pk != reservation.pk
            or owner.generation != reservation.generation
            or not owner.occurrences.filter(
                pk=media.pk, attached=True, generation=owner.generation
            ).exists()
        ):
            raise OwnershipHold('STALE_GENERATION')
        if check_target is not None:
            check_target(owner)
        if owner.state in ('deleting', 'removed', 'missing'):
            raise OwnershipHold('OWNER_UNAVAILABLE')
        # A retry can arrive before an interrupted worker's lease expires.
        # The exclusive file lock rules out a live transfer. Retire any old
        # token under the row lock, including when reservation now fails.
        if owner.claim_token or owner.lease_until:
            save_upload(owner, claim_token=None, lease_until=None)
        if not eligible_media(owner):
            raise OwnershipHold('NO_ELIGIBLE_SOURCE')
        try:
            episode = _reserve(media, owner)
        except EpisodeHold as error:
            if owner.state not in ('staged', 'complete'):
                save_upload(owner, state='held', reason=str(error))
            return None
        if owner.state == 'complete':
            if not adopted_files.verified_policy(owner):
                raise OwnershipHold('POLICY_UNVERIFIED')
            target = publication.local(owner.relative_path)
            expected = owner.manifest['files'][owner.relative_path]
            if not publication.matches(target, expected):
                save_upload(owner, state='missing', reason='FILE_MISSING')
                return None
        elif owner.state != 'staged':
            policy.freeze_policy(owner)
            save_upload(
                owner,
                state='acquiring',
                creator_id=episode.show.channel_id,
                relative_path=episode.relative_path,
            )
        save_upload(
            owner,
            claim_token=token,
            reason=None,
            staging_path=f'.medianest-staging/{owner.pk}/{owner.generation}',
            lease_until=timezone.now() + timedelta(seconds=settings.MAX_RUN_TIME),
        )
        return owner, episode


def _reserve_transfer(owner, stage, target):
    """Fence recovery to this generation's private, unpublished scratch file."""
    directory = stage.stat()
    slot = {
        'generation': owner.generation,
        'directory': [directory.st_dev, directory.st_ino],
        'name': target.name,
    }
    with locked_upload(owner.upload_id) as current:
        _require_claim(current, owner.claim_token)
        if (
            current.generation != owner.generation
            or current.state != 'acquiring'
            or current.relative_path != owner.relative_path
            or publication.local(current.relative_path).exists()
            or target.is_symlink()
        ):
            raise OwnershipHold('UNCONFIRMED_VIDEO')
        # A persisted attempt without a usable processing receipt may have
        # left raw streams even when yt-dlp never produced the final name.
        if cleanup_held() and (target.exists() or current.manifest):
            raise OwnershipHold('UNCONFIRMED_VIDEO')
        if target.exists():
            # An interrupted transfer never attested successful processing.
            # Never unlink a final file, a shared inode or an unknown target.
            if (
                current.manifest != {'attempt': slot}
                or not target.is_file()
                or target.stat().st_nlink != 1
            ):
                raise OwnershipHold('UNCONFIRMED_VIDEO')
            target.unlink()
            publication.sync_directory(stage)
        save_upload(current, manifest={'attempt': slot})


def _stage_video(media, owner, episode, stage, before_request=None):
    """Never infer successful postprocessing from a filename alone."""
    target = stage / Path(episode.relative_path).name
    marker = stage / 'transfer.json'
    probe = stage / 'probe.json'
    if marker.is_symlink() or probe.is_symlink():
        raise OwnershipHold('STAGING_MISMATCH')
    if marker.exists() or probe.exists():
        data = json.loads((marker if marker.exists() else probe).read_text())
        if data['token'] != str(owner.pk) or data['generation'] != owner.generation:
            raise OwnershipHold('STAGING_MISMATCH')
        if data['video'] != publication.proof(target):
            raise OwnershipHold('STAGING_MISMATCH')
        if not marker.exists():
            verify_video(target)
            publication.receipt(stage, data)
        cuts = data['cuts']
    else:
        publication.require_publication_mount(stage, episode.relative_path)
        if before_request is not None:
            before_request(owner)
        _reserve_transfer(owner, stage, target)
        cuts = transfer(media, owner, target)
        publication.receipt(
            stage,
            {
                'token': str(owner.pk),
                'generation': owner.generation,
                'video': publication.proof(target),
                'cuts': cuts,
            },
        )
    return cuts


def _prepare(media, owner, episode, stage, before_request=None):
    try:
        cuts = _stage_video(media, owner, episode, stage, before_request)
    except OwnershipHold as error:
        if error.reason == 'INVALID_VIDEO' and not cleanup_held():
            # Only a definitive rejection invalidates a probe receipt. A
            # timeout or interrupted probe retries the same attested video.
            probe = stage / 'probe.json'
            target = stage / Path(episode.relative_path).name
            with locked_upload(owner.upload_id) as current:
                _require_claim(current, owner.claim_token)
                if (
                    current.generation == owner.generation
                    and current.state == 'acquiring'
                    and not (stage / 'transfer.json').exists()
                    and not probe.is_symlink()
                    and probe.is_file()
                ):
                    data = json.loads(probe.read_text())
                    if (
                        data['token'] == str(owner.pk)
                        and data['generation'] == owner.generation
                        and publication.matches(target, data['video'])
                    ):
                        # The next paced attempt still has to pass every
                        # scratch-file check before replacing the output.
                        probe.unlink()
                        publication.sync_directory(stage)
        raise
    manifest = publication.stage_bundle(stage, episode, media, cuts)
    with locked_upload(media.key) as current:
        _require_claim(current, owner.claim_token)
        save_upload(current, state='staged', manifest=manifest)


def _finish(owner, episode, stage, on_published):
    with locked_upload(owner.upload_id) as current:
        media = _require_claim(current, owner.claim_token)
        publishing = current.state == 'staged'
        if publishing:
            publication.publish(current, episode, stage)
        elif current.state != 'complete':
            raise OwnershipHold('STALE_WORKER')
        size = current.manifest['files'][current.relative_path]['size']
        save_upload(
            current,
            state='complete',
            size_bytes=size,
            sidecars=(
                current.sidecars
                if adopted_files.historical(current)
                else captions.plan(current.sidecars, media)
            ),
        )
        # Notify only for the first committed publication. Subsequent caption
        # work or a reuse of this generation must not rescan the library.
        if publishing and on_published is not None:
            transaction.on_commit(on_published, robust=True)


def _queue_captions(owner):
    if workers_held():
        return
    from common.models import TaskHistory
    from sync.tasks import download_shared_captions

    TaskHistory.schedule(
        download_shared_captions,
        str(owner.pk),
        owner.generation,
        remove_duplicates=True,
        vn_fmt='Fetching subtitles for "{}"',
        vn_args=(owner.upload_id,),
    )


def _next_track(owner, media):
    desired = captions.requested(media)
    return next(
        (
            t
            for t in owner.sidecars
            if t['state'] == 'pending' and (t['language'], t['automatic']) in desired
        ),
        None,
    )


def _caption_names(staged, final, pending):
    """Check both paths. Only a committed discard explains two absent names."""
    names = []
    for path in (staged, final):
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        if path.is_symlink() or path.resolve() != path:
            raise OwnershipHold('CAPTION_UNCONFIRMED')
        names.append(path)
    if not names and pending.get('discard') is not True:
        raise OwnershipHold('CAPTION_UNCONFIRMED')
    # Before the link only the staged name exists. After it both share one
    # inode, until the staged name is dropped. Allow no other link.
    if any(
        publication.proof(path) != pending['proof']
        or path.stat().st_nlink != len(names)
        for path in names
    ):
        raise OwnershipHold('CAPTION_UNCONFIRMED')
    return names


def _discard_caption(owner, staged, final):
    """Recheck the committed intent before discarding an unwanted track."""
    with locked_upload(owner.upload_id) as current:
        pending = current.manifest.get('placing')
        if (
            cleanup_held()
            or current.revision != owner.revision
            or not _still_complete(current, owner)
            or pending != owner.manifest['placing']
        ):
            return
        _active()
        names = _caption_names(staged, final, pending)
        if final in names:
            raise OwnershipHold('CAPTION_UNCONFIRMED')
        track = current.sidecars[pending['index']]
        if names and (track['language'], track['automatic']) in captions.requested(
            _requesters(current)
        ):
            return
        staged.unlink(missing_ok=True)
        publication.sync_directory(staged.parent)
        del current.manifest['placing']
        save_upload(current, manifest=current.manifest)


def _settle_caption(current, stage, media):
    """Finish one interrupted placement from its stored proof, never a guess.

    Call under the upload lock while holding this generation's worker.lock.
    A track already linked into the library keeps its recorded identity. One
    that never got there is published only for a source that still wants it.
    Anything the proof cannot explain raises, so the marker keeps deletion
    refused.
    """
    if 'placing' not in current.manifest:
        return
    pending = current.manifest['placing']
    if not isinstance(pending, dict):
        raise OwnershipHold('CAPTION_UNCONFIRMED')
    index = pending.get('index')
    stamp = pending.get('proof')
    if (
        type(index) is not int
        or not 0 <= index < len(current.sidecars)
        or not isinstance(stamp, dict)
        or set(stamp) != {'dev', 'ino', 'size', 'mtime_ns', 'sha256'}
    ):
        raise OwnershipHold('CAPTION_UNCONFIRMED')
    track = current.sidecars[index]
    lang, auto = track['language'], track['automatic']
    key = str(
        Path(current.relative_path).with_suffix(f'.{"auto." if auto else ""}{lang}.vtt')
    )
    staged = stage / f'caption-{index}.vtt'
    final = publication.local(key)
    names = _caption_names(staged, final, pending)
    if final in names or (names and (lang, auto) in captions.requested(media)):
        publication.place(staged, key, stamp)
        current.manifest['files'][key] = stamp
        track['state'] = 'ready'
        publication.sync_directory(stage)
        del current.manifest['placing']
    elif cleanup_held() or pending.get('retained') is True:
        # No move, no disposal. The generation's private stage stays outside
        # library scans. Keep its proof until a requester can use these bytes.
        if not names:
            raise OwnershipHold('CAPTION_UNCONFIRMED')
        retained = current.manifest.setdefault('retainedCaptions', {})
        if str(index) in retained:
            raise OwnershipHold('CAPTION_UNCONFIRMED')
        retained[str(index)] = stamp
        del current.manifest['placing']
    else:
        # Commit before touching the only copy. A failed discard leaves the
        # marker in place, even if the failure is after the unlink.
        pending['discard'] = True
        transaction.on_commit(lambda: _discard_caption(current, staged, final))
    save_upload(current, sidecars=current.sidecars, manifest=current.manifest)


def _resume_retained(current, stage, index):
    """Commit the proof as a pending placement before linking retained bytes."""
    if 'placing' in current.manifest:
        raise OwnershipHold('CAPTION_UNCONFIRMED')
    retained = current.manifest.get('retainedCaptions', {})
    if str(index) not in retained:
        try:
            (stage / f'caption-{index}.vtt').lstat()
        except FileNotFoundError:
            return False
        # Refuse to fetch a replacement for unrecorded private bytes.
        raise OwnershipHold('CAPTION_UNCONFIRMED')
    current.manifest['placing'] = {
        'index': index,
        'proof': retained.pop(str(index)),
        'retained': True,
    }
    if not retained:
        del current.manifest['retainedCaptions']
    save_upload(current, manifest=current.manifest)
    return True


def _publish_caption(owner, stage):
    """Replay the exact inode across a crash after link or before commit."""
    with locked_upload(owner.upload_id) as current:
        media = _require_claim(current, owner.claim_token)
        _settle_caption(current, stage, media)


def _recover(owner, stage, media):
    """Settle abandoned local caption work. Never contacts the provider.

    The caller holds the upload lock and this generation's worker.lock, which
    rules out a live worker. As in _claim, any claim still stored is stale.
    """
    _active()
    _settle_caption(owner, stage, media)
    if owner.claim_token or owner.lease_until:
        save_upload(owner, claim_token=None, lease_until=None)


def _captions(owner, stage, before_request=None):
    _publish_caption(owner, stage)
    for _ in range(4):
        with locked_upload(owner.upload_id) as current:
            media = _require_claim(current, owner.claim_token)
            track = _next_track(current, media)
            if not track:
                return
            index = current.sidecars.index(track)
            reuse = _resume_retained(current, stage, index)
            cuts = current.manifest.get('cuts')
        if reuse:
            _publish_caption(owner, stage)
            continue
        if before_request is not None:
            before_request(current)
        with workspace(stage, f'caption-raw-{index}-') as tmp:
            try:
                content = captions.fetch_track(media[0].url, track, tmp, cuts)
                state = 'ready' if content else 'unavailable'
            except Exception:  # noqa: BLE001 - optional captions cannot fail the video
                content, state = None, 'failed'
        with locked_upload(owner.upload_id) as current:
            media = _require_claim(current, owner.claim_token)
            if (track['language'], track['automatic']) not in captions.requested(media):
                continue
            index = current.sidecars.index(track)
            if not content:
                current.sidecars[index]['state'] = state
                save_upload(current, sidecars=current.sidecars)
                continue
            # Commit proof of the complete private file before linking it.
            path = stage / f'caption-{index}.vtt'
            current.manifest['placing'] = {
                'index': index,
                'proof': publication.stage_caption(path, content),
            }
            publication.sync_directory(stage)
            save_upload(current, manifest=current.manifest)
        _publish_caption(owner, stage)
    with locked_upload(owner.upload_id) as current:
        more = _next_track(current, _require_claim(current, owner.claim_token))
    if more:
        _queue_captions(current)


def _complete_row(file_id, generation):
    row = ManagedUpload.objects.filter(
        pk=file_id, generation=generation, state='complete', dataset='default'
    ).first()
    if not row or not policy.writable() or not inventory_ready():
        return None
    return row


def _still_complete(owner, row):
    return (
        owner.pk == row.pk
        and owner.generation == row.generation
        and owner.state == 'complete'
        and publication.matches(
            publication.local(owner.relative_path),
            owner.manifest['files'][owner.relative_path],
        )
    )


def recover_captions(file_id, generation, *, check_binding):
    """Settle interrupted caption work without resuming any source.

    Raises, changing nothing, while a worker is alive or an identity is
    uncertain.
    """
    row = _complete_row(file_id, generation)
    if not row or not (row.claim_token or row.lease_until or 'placing' in row.manifest):
        return
    stage = publication.local(f'.medianest-staging/{row.pk}/{generation}')
    with (stage / 'worker.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with locked_upload(row.upload_id) as owner:
            # A refused request may be replayed after its source detached.
            # Require that same binding under the generation and upload locks.
            if _still_complete(owner, row) and check_binding(owner):
                _recover(owner, stage, _requesters(owner))


def continue_captions(file_id, generation):
    """A delayed job can never claim a new video or generation."""
    from sync.tasks import wait_for_errors

    row = _complete_row(file_id, generation)
    if not row or not row.policy_version or 'adoption' in row.manifest:
        return
    wait_for_errors(
        row,
        queue_name=Val(TaskQueue.LIMIT),
        task_name='sync.tasks.download_shared_captions',
    )
    stage = publication.local(f'.medianest-staging/{row.pk}/{generation}')
    with (stage / 'worker.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        token = uuid4()
        with locked_upload(row.upload_id) as owner:
            if not _still_complete(owner, row):
                return
            media = _requesters(owner)
            if not media:
                _recover(owner, stage, media)
                return
            # As in _claim, the generation lock permits immediate takeover.
            # Rotate the token before replaying any pending caption placement.
            save_upload(
                owner,
                claim_token=token,
                lease_until=timezone.now() + timedelta(seconds=settings.MAX_RUN_TIME),
                sidecars=captions.plan(owner.sidecars, media),
            )
        try:
            _captions(owner, stage)
        finally:
            _release(owner.upload_id, token, None)


def _release(upload_id, token, reason):
    with locked_upload(upload_id) as current:
        if current.claim_token != token:
            return
        state = current.state
        if state == 'acquiring':
            state = (
                'failed' if reason in ('TRANSFER_FAILED', 'STORAGE_FULL') else 'held'
            )
        save_upload(
            current, state=state, reason=reason, claim_token=None, lease_until=None
        )


def acquire(
    media, override=False, *, on_published=None, check_target=None, before_request=None
):
    """Join before waiting. A second worker cannot publish an expired claim."""
    if not policy.writable() or not inventory_ready():
        return 'WRITER_PAUSED'
    if (
        not ManagedUpload.objects.filter(dataset='default', upload_id=media.key)
        .exclude(state='removed')
        .exists()
    ):
        evidence = check_legacy(upload_id=media.key)
        if evidence.outcome != 'new':
            return evidence.reason or 'LEGACY_REFERENCE'
    try:
        owner = attach(media, override=override)
    except OwnershipHold as error:
        return error.reason
    token = uuid4()
    stage = publication.local(f'.medianest-staging/{owner.pk}/{owner.generation}')
    stage.mkdir(mode=0o700, parents=True, exist_ok=True)
    # A slow but live transfer retains this OS lock past a lease timeout.
    # Process exit releases the lock. The durable token also fences stale
    # workers after a storage interruption or manual recovery.
    with (stage / 'worker.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # If the video is already complete, the worker may have
            # planned its last track before this new membership committed.
            if (
                owner.state == 'complete'
                and owner.policy_version
                and captions.plan(owner.sidecars, [media]) != owner.sidecars
            ):
                _queue_captions(owner)
            return 'JOINING'
        try:
            claimed = _claim(media, token, owner, check_target)
        except OwnershipHold as error:
            return error.reason
        if not claimed:
            return 'JOINING_OR_HELD'
        owner, episode = claimed
        reason = None
        try:
            if owner.state == 'acquiring':
                _prepare(media, owner, episode, stage, before_request)
            _finish(owner, episode, stage, on_published)
            if adopted_files.historical(owner):
                return 'COMPLETE'
            try:
                _captions(owner, stage, before_request)
            except Exception:
                # Failed publication can be resumed without another transfer.
                _queue_captions(owner)
                raise
            return 'COMPLETE'
        except OwnershipHold as error:
            reason = error.reason
            return reason
        except OSError as error:
            reason = 'STORAGE_FULL' if error.errno == errno.ENOSPC else 'STORAGE_ERROR'
            raise
        except Exception:
            reason = 'TRANSFER_FAILED'
            raise
        finally:
            _release(media.key, token, reason)
