'''
    Contract 1.5.0 (MED-730, MediaNest ADR-0030): video-list sources.

    A video list is a TubeSync source that holds only the single videos
    MediaNest puts on it, one Plex show per MediaNest group ("Cooking:
    Single videos"). A video list is an ordinary playlist-type Source
    ('p') told apart by its reserved key prefix:

    - its key is `medianest-videolist-<suffix>`. No YouTube playlist ID
      contains "medianest-", and POST /sources refuses that prefix, so a
      real playlist can never be mistaken for one;
    - it never indexes: index_videos, index_streams off and
      index_schedule NEVER. TubeSync's index task and schedule_indexing()
      both skip a source that is not is_active, so nothing ever builds a
      URL from the fake key;
    - it still downloads (download_media on). Adding a video creates its
      Media row and schedules the same thumbnail and metadata tasks
      index_source() schedules for a newly indexed item. The metadata
      task sets `published`, and the save after it un-skips the media and
      schedules its download, exactly as for an indexed video;
    - channel images, removed-media cleanup, the download cap and file
      deletion on media delete are forced off, so nothing reaches YouTube
      for the list itself and a removed video only loses its files when
      the caller asks for that.
'''
import re
from hashlib import sha256

from django.db import connection, transaction
from django.db.models import F
from django_huey import lock_task as huey_lock_task
from huey.exceptions import TaskLockedException

from common.logger import log
from common.models import TaskHistory
from common.yt_dlp import retry_django_db
from sync.choices import IndexSchedule, TaskQueue, Val, YouTube_SourceType
from sync.models import Media, Source

from . import policy, video_files
from .cleanup_hold import cleanup_held
from .models import ManagedUpload, SharedVideoAdd, UploadOccurrence, VideoFileRemoval

KEY_PREFIX = 'medianest-videolist-'


class VideoBusy(Exception):
    '''The video is being downloaded right now; removing it must wait.'''

# Lowercase letters, digits and hyphens; 100 is Source.key's max_length.
KEY_PATTERN = re.compile(r'^medianest-videolist-[a-z0-9][a-z0-9-]{0,79}$')

# A YouTube video ID: 11 characters of the URL-safe base64 alphabet.
# \Z, not $: $ also matches before a trailing newline.
VIDEO_ID_PATTERN = re.compile(r'^[A-Za-z0-9_-]{11}\Z')

# Applied over the playlist defaults overlay (MEDIANEST_BRIDGE_SOURCE_DEFAULTS)
# for every video list, whatever that overlay says.
FORCED_FIELDS = {
    'index_videos': False,
    'index_streams': False,
    'index_schedule': Val(IndexSchedule.NEVER),
    'download_media': True,
    'download_cap': 0,
    'copy_channel_images': False,
    'delete_removed_media': False,
    'delete_old_media': False,
    'delete_files_on_disk': False,
    'filter_text': '',
    'filter_seconds': None,
}

_THUMBNAIL_URL = 'https://i.ytimg.com/vi/{}/{}default.jpg'


def is_videolist_key(key):
    return isinstance(key, str) and key.startswith(KEY_PREFIX)


def is_videolist(source):
    return (
        source.source_type == Val(YouTube_SourceType.PLAYLIST)
        and is_videolist_key(source.key)
    )


class AddConflict(Exception):
    """The operation was bound to a different or withdrawn occurrence."""


class AddPaused(Exception):
    """The protected dataset is read-only."""


class InvalidAddKey(Exception):
    """Protected adds require a bounded, non-empty operation key."""


def _check_occurrence(media, source, video_id):
    binding = UploadOccurrence.objects.select_related('upload').filter(
        pk=media.pk,
    ).first()
    if media.key != video_id or (binding and (
        not binding.attached
        or binding.source_uuid != source.pk
        or binding.upload.dataset != 'default'
        or binding.upload.upload_id != video_id
        or binding.generation != binding.upload.generation
        or binding.upload.state in ('removed', 'deleting')
    )):
        raise AddConflict


@transaction.atomic
def _save_video(source, video_id, key_hash):
    if key_hash and connection.vendor == 'sqlite':
        # SQLite ignores SELECT FOR UPDATE. Reserve its writer slot even
        # before the first operation on a new key.
        SharedVideoAdd.objects.filter(pk=key_hash).update(media_uuid=F('media_uuid'))
    locked = Source.objects.select_for_update().filter(pk=source.pk).first()
    if not locked or not is_videolist(locked) or locked.key != source.key:
        raise AddConflict
    if policy.protected() != bool(key_hash):
        raise AddPaused
    media = Media.objects.select_for_update().filter(source=locked, key=video_id).first()
    if key_hash:
        receipt = SharedVideoAdd.objects.filter(pk=key_hash).first()
        if media:
            _check_occurrence(media, locked, video_id)
        if receipt:
            if (
                receipt.source_uuid != locked.pk
                or receipt.upload_id != video_id
                or not media
                or receipt.media_uuid != media.pk
            ):
                raise AddConflict
            # Never revive a manually skipped row on replay.
            return media, False, receipt
        if ManagedUpload.objects.filter(
            dataset='default', upload_id=video_id, state='deleting',
        ).exists():
            raise video_files.FileRemovalUnconfirmed
    if VideoFileRemoval.objects.filter(
        source_uuid=locked.pk, video_id=video_id, completed=False,
    ).exists():
        raise video_files.FileRemovalUnconfirmed

    revived = bool(media and media.manual_skip)
    created = media is None or revived
    if revived:
        media.manual_skip = False
        media.skip = False
        media.save()
    elif media is None:
        # The save fires media_post_save, which marks the row skipped
        # until it has a published date. The tasks below fetch metadata.
        media = Media(source=locked, key=video_id, title='')
        media.save()
    receipt = None
    if key_hash:
        receipt = SharedVideoAdd.objects.create(
            key_hash=key_hash,
            source_uuid=locked.pk,
            upload_id=video_id,
            media_uuid=media.pk,
        )
    return media, created, receipt


@retry_django_db(5)
def add_video(source, video_id, *, idempotency_key=None):
    """Bind an add to its original occurrence in the same database commit."""
    key_hash = None
    if policy.protected():
        from .shared_reads import writable

        if not writable():
            raise AddPaused
        if (
            not isinstance(idempotency_key, str)
            or not idempotency_key.strip()
            or len(idempotency_key) > 255
        ):
            raise InvalidAddKey
        key_hash = sha256(f'{source.pk}\0{idempotency_key}'.encode()).hexdigest()
    media, created, receipt = _save_video(source, video_id, key_hash)
    if receipt and (receipt.scheduled or media.manual_skip):
        return media, False
    if created:
        _schedule_fetches(media)
        log.info(
            'medianest_bridge: video added to video list source=%s key=%s media=%s',
            source.pk, video_id, media.pk,
        )
    elif not media.has_metadata:
        # Repair a failure after commit but before enqueue. The scheduler
        # deduplicates metadata and the metadata save queues missing artwork.
        _schedule_metadata(media)
    if receipt:
        SharedVideoAdd.objects.filter(pk=receipt.pk).update(scheduled=True)
    return media, created


def _schedule_fetches(media):
    '''The thumbnail and metadata tasks index_source() schedules for new media.'''
    # Imported here: source_forms imports this module for KEY_PREFIX, and
    # sync.tasks is heavy and best kept out of that import chain.
    from sync.tasks import download_media_image

    for num, prefix in enumerate(reversed(('hq', 'sd', 'maxres'))):
        download_media_image(
            str(media.pk),
            _THUMBNAIL_URL.format(media.key, prefix),
            priority=10 + (5 * num),
            delay=max(0, 65 - (30 * num)),
        )
    _schedule_metadata(media)


def _schedule_metadata(media):
    from sync.tasks import download_media_metadata

    TaskHistory.schedule(
        download_media_metadata,
        str(media.pk),
        priority=download_media_metadata.settings.get('default_priority', 50) + 5,
        remove_duplicates=True,
        vn_fmt='Downloading metadata for: "{}": {}',
        vn_args=(media.key, media.name),
    )


def remove_video(source, video_id, *, delete_files, media_uuid=None):
    '''
        Takes `video_id` off the video list `source`. Returns False when it
        was not on the list. With delete_files the video's file and its
        sidecars (NFO, thumbnail, subtitles) go too; without it every file
        stays. The file manifest survives a partial cleanup or a lost reply.

        The delete takes the same `media:<uuid>` lock download_media_file()
        holds while it downloads, and raises VideoBusy when that lock is
        held: a download that finished after the delete would save the
        row again and leave its file on disk. download_media_file()
        re-reads the row once it holds the lock, so a download that
        started before the delete but locked after it stops there. The row
        is read again under the lock too, so a download that finished just
        before it still has its files deleted.
    '''
    if cleanup_held() or policy.protected():
        raise video_files.FileRemovalUnconfirmed
    found = Media.objects.filter(source=source, key=video_id).only('uuid').first()
    if found is None or (media_uuid is not None and found.pk != media_uuid):
        if delete_files and not video_files.replay_removal(source.pk, video_id, media_uuid):
            raise video_files.FileRemovalUnconfirmed
        return False
    try:
        with huey_lock_task(f'media:{found.uuid}', queue=Val(TaskQueue.DB)):
            # Serialize the manifest and committed skip flags with add_video's
            # revival. Commit them before touching the filesystem.
            with transaction.atomic():
                Source.objects.select_for_update().filter(pk=source.pk).first()
                media = Media.objects.filter(pk=found.pk).select_related('source').first()
                if media is None:
                    if delete_files and not video_files.replay_removal(
                        source.pk, video_id, media_uuid,
                    ):
                        raise video_files.FileRemovalUnconfirmed
                    return False
                removal = video_files.prepare_file_removal(media) if delete_files else None
                if removal is not None:
                    # Keep queued workers from writing files after partial cleanup.
                    Media.objects.filter(pk=media.pk).update(skip=True, manual_skip=True)
            if removal is not None:
                video_files.remove_and_verify_files(removal)
            # This operation has its own bounded path set.
            media.source.delete_files_on_disk = False
            # skip + manual_skip stop media_post_delete from recreating the
            # row as a skipped placeholder (it keeps one so an index does
            # not download a deleted video again); a video list is never
            # indexed, and the video must be addable again later.
            media.skip = True
            media.manual_skip = True
            storage, uuid = media.thumb.storage, media.uuid
            with transaction.atomic():
                media.delete()
                if removal is not None:
                    removal.completed = True
                    removal.save(update_fields=['completed'])
            # media_pre_delete deletes the thumbnail this instance knows
            # of. A thumbnail task that saved its image after the read
            # above (it does not take the media lock) left one this
            # instance does not know: its cached path is fixed per
            # video, so delete that path too.
            _delete_cached_thumbnail(storage, uuid)
    except TaskLockedException as exc:
        raise VideoBusy(video_id) from exc
    except OSError as exc:
        if delete_files:
            raise video_files.FileRemovalUnconfirmed from exc
        raise
    log.info(
        'medianest_bridge: video removed from video list source=%s key=%s delete_files=%s',
        source.pk, video_id, bool(delete_files),
    )
    return True


def _delete_cached_thumbnail(storage, uuid):
    '''Deletes the cached thumbnail at the path get_media_thumb_path() gives.'''
    if cleanup_held():
        return
    # Taken before the delete: Django clears the deleted instance's pk.
    fileid = str(uuid).lower()
    name = f'thumbs/{fileid[:2]}/{fileid}.jpg'
    try:
        if storage.exists(name):
            storage.delete(name)
    except OSError as exc:
        log.warning('medianest_bridge: could not delete cached thumbnail %s: %s', name, exc)
