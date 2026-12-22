"""Read only TubeSync catalog fields relevant to existing video migration."""

import json
import sqlite3
from contextlib import closing
import re
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from django.apps import apps
from django.db.models import F, Q
from django.utils import timezone
from django_huey import get_queue
from django_tasks_db.models import DBTaskResult, get_date_max
from huey.storage import SqliteStorage
from huey.contrib.djhuey import HUEY

from common.models import TaskHistory
from sync.choices import TaskQueue, YouTube_SourceType
from sync.models import Media

from .migration_walk import InventoryHold, digest, relative
from .models import VideoFileRemoval

UPLOAD = re.compile(r'[a-zA-Z0-9_-]{11}')
CREATOR = re.compile(r'UC[a-zA-Z0-9_-]{22}')


def _rows(query, maximum=100000):
    for index, row in enumerate(
        query.order_by('pk')[: maximum + 1].iterator(chunk_size=250)
    ):
        if index >= maximum:
            raise InventoryHold('catalog-limit')
        yield row


# Only recognized tasks with a known argument contract can narrow a hold.
# Huey names the function, TaskHistory and DBTaskResult use dotted paths.
# index_source dispatches global cleanup_old_media before reading its source.
_SOURCE_TASKS = {
    'scan_feed',
    'cleanup_removed_media',
    'delete_all_media_for_source',
    'save_all_media_for_source',
    'rename_all_media_for_source',
    'make_source_directory',
    'check_source_directory_exists',
    'download_source_images',
}
_MEDIA_TASKS = {
    'migrate_to_metadata',
    'delete_media',
    'rename_media',
    'save_media',
    'upgrade_media',
    'download_media_metadata',
    'download_media_image',
    'download_media_file',
    'download_media_thumbnails',
    'refresh_formats',
    'terminate_queue_worker',
}


def _job(job_id, name, state, args):
    task = name.removeprefix('sync.tasks.') if isinstance(name, str) else ''
    identity = None
    if isinstance(args, (list, tuple)) and args:
        try:
            identity = str(UUID(str(args[0])))
        except ValueError:
            pass
    return dict(
        jobId=str(job_id),
        name=name,
        state=state,
        mediaId=identity if task in _MEDIA_TASKS else None,
        sourceId=identity if task in _SOURCE_TASKS else None,
    )


def job_scope(jobs):
    """Index provable task targets. Ambiguous work applies to every upload."""
    media_ids, source_ids = set(), set()
    for job in jobs:
        media, source = job.get('mediaId'), job.get('sourceId')
        if bool(media) == bool(source):
            return None
        if media:
            media_ids.add(media)
        else:
            source_ids.add(source)
    return media_ids, source_ids


def jobs_clear(jobs, media_ids, source_ids):
    """Reject conflicting or unscopable work across all queue backends."""
    scope = job_scope(jobs)
    return (
        scope is not None
        and scope[0].isdisjoint(media_ids)
        and scope[1].isdisjoint(source_ids)
    )


def _messages(storage, state):
    if not isinstance(storage, SqliteStorage):
        reader = (
            storage.enqueued_items if state == 'queued' else storage.scheduled_items
        )
        return reader(limit=4097)
    # TubeSync's normal Huey connection may vacuum and create WAL/SHM files.
    # Immutable reads are valid only for a drained, stable offline snapshot.
    path = Path(storage.filename)

    def stamp():
        if path.resolve(strict=True) != path or any(
            f.exists() and f.stat().st_size
            for f in (Path(str(path) + suffix) for suffix in ('-wal', '-journal'))
        ):
            raise InventoryHold('queue-not-frozen')
        info = path.stat()
        return info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns

    start = stamp()
    with closing(
        sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)
    ) as db:
        sql = (
            'SELECT data FROM task WHERE queue=? ORDER BY priority DESC,id LIMIT 4097'
            if state == 'queued'
            else 'SELECT data FROM schedule WHERE queue=? ORDER BY timestamp,id LIMIT 4097'
        )
        messages = [row[0] for row in db.execute(sql, (storage.name,))]
    if start != stamp():
        raise InventoryHold('queue-changed')
    return messages


def _jobs():
    # Avoid pending(), which silently drops undecodable tasks, and
    # is_revoked(), which can delete expired revocation markers.
    for queue in [HUEY, *(get_queue(name) for name in TaskQueue.values)]:
        for state in ('queued', 'scheduled'):
            messages = _messages(queue.storage, state)
            if len(messages) > 4096:
                raise InventoryHold('queue-limit')
            for msg in messages:
                try:
                    job = queue.deserialize_task(msg)
                except Exception as error:
                    raise InventoryHold('queue-unavailable') from error
                yield _job(job.id, job.name, state, job.args)
    yield from database_jobs()


def database_jobs():
    """Include future Django work. The max-date sentinel means ready now."""
    for job in _rows(
        TaskHistory.objects.filter(
            Q(start_at__isnull=True) | Q(end_at__isnull=True) | Q(start_at=F('end_at'))
        ).only('task_id', 'name', 'task_params', 'start_at')
    ):
        args = (
            job.task_params[0]
            if isinstance(job.task_params, list) and job.task_params
            else []
        )
        yield _job(
            job.task_id, job.name, 'running' if job.start_at else 'waiting', args
        )
    now = timezone.now()
    for job in _rows(
        DBTaskResult.objects.filter(
            Q(finished_at__isnull=True) | ~Q(status__in=('FAILED', 'SUCCESSFUL'))
        )
    ):
        state = job.status
        if state == 'READY':
            state = (
                'scheduled'
                if job.run_after != get_date_max() and job.run_after > now
                else 'ready'
            )
        yield _job(job.pk, job.task_path, state, job.args_kwargs.get('args')) | {
            'runAfter': job.run_after.isoformat(),
        }


def creator_id(data, upload_id, holds):
    if not isinstance(data, dict) or not data:
        return None
    if data.get('id') != upload_id:
        holds.append('metadata-conflict')
        return None
    channel = data.get('channel_id')
    if not isinstance(channel, str) or not CREATOR.fullmatch(channel):
        holds.append('creator-unverified')
        return None
    uploader = str(data.get('uploader_id'))
    linked = re.search(r'/channel/([^/?#]+)', str(data.get('channel_url')))
    if (CREATOR.fullmatch(uploader) and uploader != channel) or (
        linked and linked[1] != channel
    ):
        holds.append('creator-conflict')
        return None
    return channel


def _label(value):
    if isinstance(value, str):
        return (
            re.sub(r'[\x00-\x1f\ud800-\udfff\ufffe\uffff]', ' ', value).strip()[:512]
            or None
        )
    return None


def _date(data):
    try:
        for key in ('release_timestamp', 'timestamp'):
            value = data.get(key)
            if value is not None:
                if type(value) not in (int, float) or value <= 0:
                    return None
                return datetime.fromtimestamp(value, UTC).strftime('%Y%m%d')
        date = data.get('upload_date')
        if isinstance(date, str) and re.fullmatch(r'[0-9]{8}', date):
            return datetime.strptime(date, '%Y%m%d').strftime('%Y%m%d')
    except (ValueError, OSError, OverflowError):
        return None
    return None


def _media(bridge_sources, upload_ids=None, paths=()):
    query = Media.objects.values(
        'pk',
        'source_id',
        'source__key',
        'source__source_type',
        'key',
        'metadata',
        'new_metadata__value',
        'media_file',
        'downloaded',
        'downloaded_filesize',
        'download_date',
        'duration',
        'downloaded_audio_codec',
        'downloaded_video_codec',
    )
    if upload_ids is not None:
        query = query.filter(Q(key__in=upload_ids) | Q(media_file__in=paths))
    for row in _rows(query):
        holds = []
        source_id = str(row['source_id'])
        upload = row['key']
        if not UPLOAD.fullmatch(upload):
            holds.append('invalid-upload-id')
        try:
            old = json.loads(row['metadata'] or '{}')
        except (ValueError, RecursionError):
            old = None
            holds.append('invalid-metadata')
        metadata = {}
        for value in (old, row['new_metadata__value']):
            if isinstance(value, dict) and value.get('id') == upload:
                metadata.update(value)
        creators = {
            creator_id(data, upload, holds)
            for data in (old, row['new_metadata__value'])
        } - {None}
        creator = next(iter(creators)) if len(creators) == 1 else None
        if len(creators) > 1 or (
            creator
            and row['source__source_type'] == YouTube_SourceType.CHANNEL_ID
            and row['source__key'] != creator
        ):
            holds.append('creator-conflict')
        path = relative(row['media_file'])
        if row['media_file'] and not path:
            holds.append('unsafe-path')
        yield dict(
            mediaId=str(row['pk']),
            sourceId=source_id,
            uploadId=upload,
            creatorId=creator,
            title=_label(metadata.get('title')),
            channel=_label(metadata.get('channel')),
            uploadDate=_date(metadata),
            relativePath=path,
            downloaded=row['downloaded'],
            downloadedAt=row['download_date'].isoformat()
            if row['download_date']
            else None,
            sizeBytes=row['downloaded_filesize'],
            durationSeconds=row['duration'],
            audioCodec=row['downloaded_audio_codec'],
            videoCodec=row['downloaded_video_codec'],
            bridge=source_id in bridge_sources,
            holds=holds,
        )


def _receipt_path(root, value):
    path = Path(value)
    return relative(str(path.relative_to(root))) if path.is_relative_to(root) else None


def _removals(root):
    for item in _rows(VideoFileRemoval.objects.all()):
        yield dict(
            mediaId=str(item.media_uuid),
            sourceId=str(item.source_uuid),
            uploadId=item.video_id,
            relativePath=_receipt_path(root, item.video_path),
            completed=item.completed,
            files=[
                dict(
                    relativePath=_receipt_path(root, f['path']),
                    identity=[str(x) for x in f['identity']],
                )
                for f in item.files
            ],
            generation=digest([item.directory_identity, item.files]),
        )


def _managed(dataset):
    """Only consume the registered single-copy models. Never install a parallel owner."""
    try:
        owner = apps.get_model('medianest_bridge', 'ManagedUpload')
        episode = apps.get_model('sync', 'CreatorEpisode')
        occurrence = apps.get_model('medianest_bridge', 'UploadOccurrence')
        shared = apps.get_model('medianest_bridge', 'SharedRemoval')
    except LookupError:
        return dict(
            ownerModel=False, managed=[], episodes=[], occurrences=[], sharedRemovals=[]
        )
    managed = []
    for item in _rows(owner.objects.filter(dataset=dataset)):
        proof = item.manifest.get('files', {}).get(item.relative_path, {})
        managed.append(
            dict(
                ownerId=str(item.pk),
                uploadId=item.upload_id,
                creatorId=item.creator_id,
                relativePath=relative(item.relative_path),
                sizeBytes=item.size_bytes,
                generation=str(item.generation),
                revision=str(item.revision),
                state=item.state,
                claimed=item.claim_token is not None or item.lease_until is not None,
                unsettledCaptions=bool(
                    {'placing', 'retainedCaptions'}.intersection(item.manifest)
                    or any(track.get('state') == 'pending' for track in item.sidecars)
                ),
                proof={
                    k: str(proof[k])
                    for k in ('dev', 'ino', 'mtime_ns', 'size', 'sha256')
                    if k in proof
                },
                manifestDigest=digest(item.manifest),
            )
        )
    episodes = [
        dict(
            uploadId=item.upload_id,
            creatorId=item.show.channel_id,
            relativePath=relative(item.relative_path),
            number=item.number,
            aired=item.aired.isoformat(),
            dayIndex=item.day_index,
        )
        for item in _rows(
            episode.objects.select_related('show').filter(show__dataset=dataset)
        )
    ]
    occurrences = [
        dict(
            ownerId=str(item.upload_id),
            sourceId=str(item.source_uuid),
            mediaId=str(item.media_uuid),
            generation=str(item.generation),
            attached=item.attached,
        )
        for item in _rows(occurrence.objects.filter(upload__dataset=dataset))
    ]
    receipts = [
        dict(
            key=item.key_hash,
            uploadId=item.request.get('uploadId'),
            mediaId=item.request.get('occurrenceId'),
            ownerId=item.request.get('fileId'),
            ownerGeneration=str(item.request.get('generation')),
            completed=item.response is not None
            and item.response.get('outcome') != 'pending',
            generation=digest([item.request, item.response, item.files]),
        )
        for item in _rows(shared.objects.all())
    ]
    return dict(
        ownerModel=True,
        managed=managed,
        episodes=episodes,
        occurrences=occurrences,
        sharedRemovals=receipts,
    )


def catalog(
    root, dataset, bridge_sources, *, queue_jobs=None, upload_ids=None, paths=()
):
    jobs = list(_jobs()) if queue_jobs is None else [*queue_jobs, *database_jobs()]
    return dict(
        media=list(_media(bridge_sources, upload_ids, paths)),
        jobs=jobs,
        removals=list(_removals(root)),
        **_managed(dataset),
    )
