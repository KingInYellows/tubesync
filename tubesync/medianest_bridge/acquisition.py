"""Single-copy branch of TubeSync's existing rate-limited download task."""

import errno
import fcntl
import json
import os
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from django.conf import settings
from django.utils import timezone

from sync.choices import YouTube_SourceType
from sync.creator_episode import EpisodeHold, reserve_episode

from . import captions, policy, publication
from .legacy_inventory import check_legacy, inventory_ready
from .models import ManagedUpload
from .ownership import (
    OwnershipHold,
    attach,
    eligible_media,
    is_managed_source,
    locked_upload,
    save_upload,
)
from .transfer import transfer


def intercept(media):
    return is_managed_source(media.source) and (
        os.getenv('MEDIANEST_SINGLE_COPY') == 'enabled' or policy.protected()
    )


def _active():
    if not policy.writable() or not inventory_ready():
        raise OwnershipHold('WRITER_PAUSED')


def _require_claim(owner, token):
    if owner.claim_token != token:
        raise OwnershipHold('STALE_WORKER')
    _active()
    media = [
        item
        for item in eligible_media(owner)
        if item.loaded_metadata.get('channel_id') == owner.creator_id
        and item.loaded_metadata.get('id') == owner.upload_id
        and (
            item.source.source_type != YouTube_SourceType.CHANNEL_ID
            or item.source.key == owner.creator_id
        )
    ]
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


def _claim(media, token, generation):
    with locked_upload(media.key) as owner:
        if (
            owner.generation != generation
            or not owner.occurrences.filter(
                pk=media.pk, attached=True, generation=generation
            ).exists()
        ):
            raise OwnershipHold('STALE_GENERATION')
        if owner.state in ('deleting', 'removed', 'missing'):
            raise OwnershipHold('OWNER_UNAVAILABLE')
        if (
            owner.claim_token
            and owner.lease_until
            and owner.lease_until > timezone.now()
        ):
            return None
        if not eligible_media(owner):
            raise OwnershipHold('NO_ELIGIBLE_SOURCE')
        try:
            episode = _reserve(media, owner)
        except EpisodeHold as error:
            if owner.state not in ('staged', 'complete'):
                save_upload(owner, state='held', reason=str(error))
            return None
        if owner.state == 'complete':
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


def _prepare(media, owner, episode, stage):
    """Never infer successful postprocessing from a filename alone."""
    target = stage / Path(episode.relative_path).name
    marker = stage / 'transfer.json'
    if marker.exists():
        data = json.loads(marker.read_text())
        if data['token'] != str(owner.pk) or data['generation'] != owner.generation:
            raise OwnershipHold('STAGING_MISMATCH')
        if data['video'] != publication.proof(target):
            raise OwnershipHold('STAGING_MISMATCH')
        cuts = data['cuts']
    else:
        if target.exists() or publication.local(episode.relative_path).exists():
            raise OwnershipHold('UNCONFIRMED_VIDEO')
        with locked_upload(media.key) as current:
            _require_claim(current, owner.claim_token)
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
    manifest = publication.stage_bundle(stage, episode, media, cuts)
    with locked_upload(media.key) as current:
        _require_claim(current, owner.claim_token)
        save_upload(current, state='staged', manifest=manifest)


def _finish(owner, episode, stage):
    with locked_upload(owner.upload_id) as current:
        media = _require_claim(current, owner.claim_token)
        if current.state == 'staged':
            publication.publish(current, episode, stage)
        elif current.state != 'complete':
            raise OwnershipHold('STALE_WORKER')
        size = current.manifest['files'][current.relative_path]['size']
        save_upload(
            current,
            state='complete',
            size_bytes=size,
            sidecars=captions.plan(current.sidecars, media),
        )


def _captions(owner, stage):
    for _ in range(4):
        with locked_upload(owner.upload_id) as current:
            media = _require_claim(current, owner.claim_token)
            desired = captions.requested(media)
            track = next(
                (
                    t
                    for t in current.sidecars
                    if t['state'] == 'pending'
                    and (t['language'], t['automatic']) in desired
                ),
                None,
            )
            if not track:
                return
            cuts = current.manifest.get('cuts')
        with TemporaryDirectory(dir=stage) as tmp:
            try:
                content = captions.fetch_track(media[0].url, track, tmp, cuts)
                state = 'ready' if content else 'unavailable'
            except Exception:  # noqa: BLE001 - optional captions cannot fail the video
                content, state = None, 'failed'
            with locked_upload(owner.upload_id) as current:
                media = _require_claim(current, owner.claim_token)
                lang, auto = track['language'], track['automatic']
                if (lang, auto) not in captions.requested(media):
                    return
                if content:
                    path = Path(tmp) / 'aligned.vtt'
                    path.write_bytes(content)
                    key = str(
                        Path(current.relative_path).with_suffix(
                            f'.{"auto." if auto else ""}{lang}.vtt'
                        )
                    )
                    stamp = publication.proof(path)
                    publication.place(path, key, stamp)
                    current.manifest['files'][key] = stamp
                current.sidecars[current.sidecars.index(track)]['state'] = state
                save_upload(
                    current, sidecars=current.sidecars, manifest=current.manifest
                )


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


def acquire(media, override=False):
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
    stage.mkdir(parents=True, exist_ok=True)
    # A slow but live transfer retains this OS lock past a lease timeout.
    # Process exit releases the lock. The durable token also fences stale
    # workers after a storage interruption or manual recovery.
    with (stage / 'worker.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 'JOINING'
        try:
            claimed = _claim(media, token, owner.generation)
        except OwnershipHold as error:
            return error.reason
        if not claimed:
            return 'JOINING_OR_HELD'
        owner, episode = claimed
        reason = None
        try:
            if owner.state == 'acquiring':
                _prepare(media, owner, episode, stage)
            _finish(owner, episode, stage)
            _captions(owner, stage)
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
