'''
    Contract 1.6.0 (MED-809, MED-810, MediaNest ADR-0038):
    PATCH /sources/{sourceUuid} (pause, resume, schedule) and
    POST /sources/{sourceUuid}/media/{mediaId}/retry|skip.

    Ordinary write routes: BridgeView.dispatch() applies the same gates as
    POST /sources (bearer token, CIDR, MEDIANEST_BRIDGE_READ_ONLY, body
    size) and writes the mutation audit line.

    Retry and skip do what TubeSync's own "redownload" and "skip" buttons
    do (sync/views/media.py MediaRedownloadView, MediaSkipView), minus the
    parts that touch files: neither route deletes or replaces a
    downloaded file, so both refuse a downloaded video (409
    MEDIA_DOWNLOADED).
'''
import contextlib
import uuid

from django.conf import settings
from django.db import transaction
from django.db.models import F, Q
from django.http import JsonResponse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_huey import lock_task as huey_lock_task
from huey.exceptions import TaskLockedException

from common.logger import log
from common.models import TaskHistory
from sync.choices import TaskQueue, Val
from sync.filtering import filter_media
from sync.models import Media, Source
from sync.tasks import (
    download_media_metadata,
    get_model_tasks,
    refresh_formats,
    schedule_manual_media_download,
)

from . import deletion, mapping, media_options, pause, policy, shared_reads, source_options
from .models import UploadOccurrence
from .ownership import eligible, is_managed_source
from .errors import error_response
from .request_schemas import validate_update_source_request
from .sync_dedup import _REVOKED_VERBOSE_PREFIX, _revoke_pending_index_task
from .videolist import is_videolist
from .views import BridgeView
from .views_delete import SourceDetailDeleteView
from .views_sources import _get_source_or_error, _source_not_found
from .views_write import _invalid, _parse_json_body, source_deleting


def _source_or_error(source_uuid, request_id):
    '''
        The live source, or the error for a write route: 409
        SOURCE_DELETING for a source being deleted (its uuid, or the hidden
        row the deletion leaves), 404 otherwise.
    '''
    source, error = _get_source_or_error(source_uuid, request_id)
    if error:
        if deletion.pending_deletion_for_uuid(source_uuid) is not None:
            return None, source_deleting(request_id)
        return None, error
    if deletion.is_pending_deletion(source):
        return None, _source_not_found(request_id)
    return source, None


class SourceDetailControlView(SourceDetailDeleteView):
    '''
        GET and DELETE /sources/{sourceUuid} (inherited) + PATCH, the
        contract's updateSource. Changes only UpdateSourceRequest's fields;
        see pause.py for what pausing does to the TubeSync source, and
        source_options.py for the contract 1.8.0 choices and
        media_options.py for the contract 1.9.0 switches.
    '''

    def patch(self, request, source_uuid, *args, **kwargs):
        request_id = request._bridge_request_id
        body, error = _parse_json_body(request, request_id)
        if error:
            return error
        schema_errors = validate_update_source_request(body)
        if schema_errors:
            return _invalid(request_id, schema_errors)
        from .policy import protected
        if 'sponsorBlock' in body and protected():
            return _invalid(request_id, ['Use the household SponsorBlock policy.'])
        source, error = _source_or_error(source_uuid, request_id)
        if error:
            return error
        if is_videolist(source):
            return _invalid(request_id, [
                'A video list never indexes, so it cannot be paused or given a schedule.',
            ])
        if not source_options.takes_tab_choices(source):
            refused = [
                f'{field} applies to channels only; a playlist has no such tab.'
                for field in ('includeShorts', 'includeLivestreams')
                if body.get(field) is True
            ]
            if refused:
                return _invalid(request_id, refused)
        # The Shorts record is a file the rollback cannot undo. Only a write
        # this request made (recorded under the source lock) is put back.
        # _apply() puts it back before it lets go of the row lock; this
        # covers only a failed commit, and only while the record still holds
        # that write. A request that sets Shorts holds the choice lock until
        # then, so no other request can set it in between (CodeRabbit and
        # cubic reviews on #93).
        shorts_written = []
        # The pause record is a file too: (before, after) once _apply()
        # has written it, so a failed commit can put it back.
        pause_written = []
        with self._shorts_lock(source, body):
            try:
                updated = self._apply(source, body, shorts_written, pause_written)
            except Exception:
                for previous, written in shorts_written:
                    source_options.restore_include_shorts(
                        source.pk, written=written, previous=previous,
                    )
                for before, after in pause_written:
                    pause.restore_record_if_unchanged(
                        source.pk, expected=after, snapshot=before,
                    )
                raise
        log.info(
            'medianest_bridge: source updated source_uuid=%s fields=%s request_id=%s',
            source.pk, ','.join(sorted(body)), request_id,
        )
        return JsonResponse(mapping.serialize_source(updated))

    @staticmethod
    def _shorts_lock(source, body):
        if body.get('includeShorts') is None:
            return contextlib.nullcontext()
        return source_options.shorts_choice_lock(source.pk)

    @staticmethod
    def _apply(source, body, shorts_written, pause_written):
        updated = source
        # One transaction, so a failed option write never leaves a pause or
        # schedule change committed behind an error.
        with transaction.atomic():
            # Locked first, so the pause record read here is the one this
            # request changes (Codex review on #93).
            locked = Source.objects.select_for_update().get(pk=source.pk)
            pause_before = pause.record_snapshot(locked)
            try:
                if 'paused' in body or 'indexSchedule' in body:
                    updated = pause.apply_update(
                        source.pk,
                        paused=body.get('paused'),
                        index_schedule=body.get('indexSchedule'),
                    )
                # Contract 1.8.0 (MED-814, MED-815).
                if source_options.OPTION_FIELDS & set(body):
                    updated = source_options.apply_update(
                        source.pk,
                        include_shorts=body.get('includeShorts'),
                        include_livestreams=body.get('includeLivestreams'),
                        download_cap_days=body.get('downloadCapDays'),
                        set_cap='downloadCapDays' in body,
                        shorts_written=shorts_written,
                    )
                # Contract 1.9.0 (MED-931).
                if media_options.OPTION_FIELDS & set(body):
                    updated = media_options.apply_update(source.pk, body)
            except Exception:
                # Still under the source lock that apply_update() took, so
                # no other request can see or set Shorts in between.
                for previous, _written in shorts_written:
                    source_options.set_include_shorts(source.pk, previous)
                shorts_written.clear()
                pause.restore_record(locked, pause_before)
                raise
            pause_after = pause.record_snapshot(locked)
            if pause_after != pause_before:
                pause_written.append((pause_before, pause_after))
        return updated


def _media_or_error(source, media_id, request_id):
    try:
        parsed = uuid.UUID(str(media_id))
    except (ValueError, AttributeError, TypeError):
        parsed = None
    media = None
    if parsed is not None:
        media = Media.objects.select_related('source').filter(pk=parsed, source=source).first()
    if media is None:
        return None, error_response(
            status=404,
            code='MEDIA_NOT_FOUND',
            title='Video not found',
            detail='This source has no video with the given identifier.',
            request_id=request_id,
            retryable=False,
        )
    return media, None


def _media_downloaded(request_id):
    return error_response(
        status=409,
        code='MEDIA_DOWNLOADED',
        title='Video is already downloaded',
        detail='The video is already downloaded. This route never deletes or replaces a file.',
        request_id=request_id,
        retryable=False,
    )


def _media_busy(request_id):
    return error_response(
        status=409,
        code='MEDIA_BUSY',
        title='Video is busy',
        detail='TubeSync is still processing this video. Try again shortly.',
        request_id=request_id,
        retryable=True,
    )


def _source_paused(request_id):
    return error_response(
        status=409,
        code='SOURCE_PAUSED',
        title='Source is paused',
        detail='The source is paused. Resume it, then retry the video.',
        request_id=request_id,
        retryable=False,
    )


def _running_download_task(media):
    task = mapping.get_relevant_media_download_task(str(media.pk))
    if task and getattr(task, 'locked_by_pid_running', lambda: False)():
        return task
    return None


def _huey_revoked(task):
    '''True when huey holds a revoke for this task id. common/huey.py's
    on_executing_remove_duplicates() revokes a queued duplicate when its
    twin starts, and leaves the duplicate's history row unmarked (start_at
    null, no [revoked] prefix) until a worker dequeues it.'''
    from django_huey import DJANGO_HUEY, get_queue
    from huey.api import Task

    for name in DJANGO_HUEY.get('queues', {}):
        queue = get_queue(name)
        if queue.name == task.queue:
            return queue.is_revoked(Task(id=task.task_id), peek=True)
    return False


def _not_started_download(media):
    '''A download for this video that is queued and has never started (a
    failed one awaiting its huey retry has start_at set, so a retry still
    re-queues it now). A duplicate huey revoked without marking its row
    does not count.'''
    queued = get_model_tasks(
        str(media.pk),
        name='download_media_file',
        # failed_at set means the row is finished even when its EXECUTING
        # update was lost to a locked SQLite database (common/huey.py).
        qs=TaskHistory.objects.filter(start_at__isnull=True, failed_at__isnull=True).exclude(
            verbose_name__startswith=_REVOKED_VERBOSE_PREFIX,
        ),
    )
    executed = list(get_model_tasks(
        str(media.pk),
        name='download_media_file',
        qs=TaskHistory.objects.filter(start_at__isnull=False),
    ))
    for task in queued:
        if _huey_revoked(task):
            continue
        # Once a worker has dequeued the revoked twin its revoke is gone;
        # mapping uses the same shape check for the reported state.
        if mapping._pending_likely_auto_revoked_duplicate(task, executed):
            continue
        return task
    return None


def _pending_retry_metadata_fetch(media):
    '''A metadata fetch an earlier retry queued (download_after=True)
    that has not finished: queued and not revoked, or running now.
    remove_duplicates=True only drops a queued twin once one of them
    starts, so without this check every repeat retry queued another
    yt-dlp call (MED-851 item 1).'''
    cutoff = timezone.now() - timezone.timedelta(
        seconds=getattr(settings, 'MAX_RUN_TIME', 3600),
    )
    candidates = get_model_tasks(
        str(media.pk),
        name='download_media_metadata',
        qs=TaskHistory.objects.filter(
            Q(start_at__isnull=True, failed_at__isnull=True)
            | Q(start_at__isnull=False, start_at=F('end_at'), end_at__gt=cutoff),
        ).exclude(
            verbose_name__startswith=_REVOKED_VERBOSE_PREFIX,
        ),
    )
    executed = list(get_model_tasks(
        str(media.pk),
        name='download_media_metadata',
        qs=TaskHistory.objects.filter(start_at__isnull=False),
    ))
    for task in candidates:
        # task_params[1] is repr(kwargs), as mapping._task_has_override().
        params = task.task_params or []
        if len(params) < 2 or "'download_after': True" not in (params[1] or ''):
            continue
        if task.start_at is None and (
            _huey_revoked(task)
            # A twin huey revoked and a worker already dequeued: its
            # revoke is gone and its row still looks queued, behind a
            # sibling that ran and failed (CodeRabbit review on #92; the
            # same shape check _not_started_download() uses).
            # Only a twin with the same task data: huey revokes nothing
            # else, so an automatic fetch that failed says nothing about a
            # manual one (cubic review on #92).
            or mapping._pending_likely_auto_revoked_duplicate(
                task,
                [sibling for sibling in executed if sibling.task_params == task.task_params],
            )
        ):
            continue
        return task
    return None


def _running_row_saving_task(media):
    '''A metadata fetch or format refresh running right now (start_at ==
    end_at, as sync_dedup._is_actively_running): each loads the video
    before its network call and saves the whole row when done, which
    would undo a skip committed meanwhile.'''
    # Bounded by MAX_RUN_TIME like sync_dedup: a dead worker leaves its row
    # looking like this forever, and must not block skip.
    cutoff = timezone.now() - timezone.timedelta(
        seconds=getattr(settings, 'MAX_RUN_TIME', 3600),
    )
    running = TaskHistory.objects.filter(
        start_at__isnull=False, start_at=F('end_at'), end_at__gt=cutoff,
    ).exclude(
        verbose_name__startswith=_REVOKED_VERBOSE_PREFIX,
    )
    for name in ('download_media_metadata', 'refresh_formats'):
        task = get_model_tasks(str(media.pk), name=name, qs=running).first()
        if task:
            return task
    return None


def _queue_formats_and_download(media):
    '''Fresh formats first (the usual cure for an expired-format 403), then
    the one manual download with TubeSync's own retries.'''
    TaskHistory.schedule(
        refresh_formats,
        str(media.pk),
        manual_download=True,
        priority=90,
        remove_duplicates=False,
        retries=1,
        retry_delay=300,
        vn_fmt=_('Refreshing formats (manually) for "{}"'),
        vn_args=(media.key,),
    )
    schedule_manual_media_download(media)


def _media_response(media):
    fresh = Media.objects.select_related('source').get(pk=media.pk)
    return JsonResponse(mapping.serialize_media(fresh), status=202)


class _MediaControlView(BridgeView):

    def _load(self, request_id, source_uuid, media_id):
        source, error = _source_or_error(source_uuid, request_id)
        if error:
            return None, error
        media, error = _media_or_error(source, media_id, request_id)
        if error:
            return None, error
        return media, None


def _shared_control_response(media, request_id, *, retry):
    if not is_managed_source(media.source) or not policy.protected():
        return None
    if retry and not shared_reads.writable():
        return error_response(
            status=503, code='PROVIDER_UNAVAILABLE',
            title='Downloads paused',
            detail='Shared downloads are paused or storage is unavailable.',
            request_id=request_id, retryable=True,
        )
    binding = UploadOccurrence.objects.select_related('upload').filter(pk=media.pk).first()
    if binding:
        owner = binding.upload
        if (
            not binding.attached or owner.state in ('deleting', 'removed')
            or binding.source_uuid != media.source_id
            or owner.upload_id != media.key or binding.generation != owner.generation
        ):
            return _media_busy(request_id)
        if owner.state == 'complete' and not (retry and media.skip):
            return _media_downloaded(request_id)
    elif retry or eligible(media):
        state = shared_reads.legacy_state(media)
        if not state:
            return None
        if state['outcome'] == 'held':
            return _media_busy(request_id)
        if not retry or not (media.skip or media.manual_skip) or media.media_file:
            return _media_downloaded(request_id)
        # Restore only the skipped reference. The source and media are locked.
        # Recheck the same filters as media_post_save. Supply the duration
        # in memory so filter_duration cannot save it and trigger new work.
        media.skip = media.manual_skip = False
        # Duration and custom filters may read metadata. Even a refused
        # retry must leave the stored metadata untouched.
        media._skip_metadata_reduction = True
        if media.source.filter_seconds and not media.duration:
            media.duration = media.metadata_duration
        filter_media(media)
        if not eligible(media):
            return _media_busy(request_id)
        Media.objects.filter(pk=media.pk).update(skip=False, manual_skip=False)
        return _media_response(media)
    return None


class RetryMediaView(_MediaControlView):
    '''
        POST /sources/{sourceUuid}/media/{mediaId}/retry -- retryMedia.
        Un-skips the video and queues a manual download, the way
        MediaRedownloadView does for a video with nothing on disk: fresh
        formats first (the usual cure for an expired-format 403), then
        schedule_manual_media_download() with TubeSync's own retries. A
        video with no metadata yet gets a manual metadata fetch, and that
        task queues the download itself once the metadata is in.
    '''

    def post(self, request, source_uuid, media_id, *args, **kwargs):
        request_id = request._bridge_request_id
        media, error = self._load(request_id, source_uuid, media_id)
        if error:
            return error
        if pause.is_paused(media.source):
            return _source_paused(request_id)
        if media.downloaded:
            return _media_downloaded(request_id)
        # Safe to repeat: a video already downloading, or with a download
        # queued that has not started yet, is left as it is (contract
        # retryMedia). A skipped video is retried anyway, which un-skips
        # it; a queued metadata fetch is deduplicated by the schedule
        # below (remove_duplicates=True).
        if _running_download_task(media) or (
            not media.skip and _not_started_download(media)
        ):
            return _media_response(media)

        # Held until the work below is queued: the work is queued after the
        # commit, so the dedup checks of a second retry that got the row
        # locks in between would find nothing and queue it all again. That
        # retry answers like a repeat retry instead (Codex review on #92).
        retry_lock = huey_lock_task(f'retry_media:{media.uuid}', queue=Val(TaskQueue.DB))
        try:
            retry_lock.acquire()
        except TaskLockedException:
            return _media_response(media)
        try:
            response = self._retry_locked(request_id, media)
        finally:
            retry_lock.release()
        if response is not None:
            return response
        log.info(
            'medianest_bridge: media retry media_id=%s source_uuid=%s request_id=%s',
            media.pk, media.source_id, request_id,
        )
        return _media_response(media)

    def _retry_locked(self, request_id, media):
        '''The retry itself, under the retry lock. None once the work is
        queued, else the response to send.'''
        with transaction.atomic():
            # The source row lock is the one PATCH /sources/{uuid} takes, so
            # a pause and a retry apply one after the other (CodeRabbit
            # review on #86).
            source = Source.objects.select_for_update().get(pk=media.source_id)
            media = Media.objects.select_for_update().select_related('source').get(pk=media.pk)
            # A download can finish between the check above and the lock;
            # the override download below would then replace the file.
            if media.downloaded:
                return _media_downloaded(request_id)
            if pause.is_paused(source):
                return _source_paused(request_id)
            response = _shared_control_response(media, request_id, retry=True)
            if response is not None:
                return response
            # A second retry that waited on the lock finds the first one's
            # work queued and leaves it as it is.
            if _running_download_task(media) or (
                not media.skip and _not_started_download(media)
            ):
                return _media_response(media)
            if media.has_metadata:
                media.save_to_metadata('_refresh_formats_attempted', 1)
                media.save_to_metadata('formats_epoch', 1)
                # Queued once the un-skip below is committed: a worker that
                # read the row first would drop the download as skipped
                # (cubic review on #92).
                transaction.on_commit(lambda m=media: _queue_formats_and_download(m))
                media.skip = False
                media.manual_skip = False
                # The manual download above is the one download; no
                # automatic twin from media_post_save() (MED-851 item 7).
                media._skip_automatic_download = True
                media.save()
            else:
                self._fetch_metadata_then_download(media)
        return None

    @staticmethod
    def _fetch_metadata_then_download(media):
        '''One manual metadata fetch that queues the download itself
        (MED-851 item 1): none when an earlier retry's fetch is still
        queued or running.'''
        if not _pending_retry_metadata_fetch(media):
            # After the un-skip below commits: the fetch returns at once for
            # a manually skipped video (cubic review on #92).
            transaction.on_commit(lambda: TaskHistory.schedule(
                download_media_metadata,
                str(media.pk),
                manual=True,
                download_after=True,
                priority=90,
                remove_duplicates=True,
                vn_fmt=_('Downloading metadata (manually) for "{}": "{}"'),
                vn_args=(media.key, media.name),
            ))
        # An UPDATE, not save(): media_post_save() would queue an automatic
        # metadata fetch beside the manual one, a second yt-dlp call. The
        # manual fetch's own save runs the signal once the metadata is in.
        Media.objects.filter(pk=media.pk).update(skip=False, manual_skip=False)


class SkipMediaView(_MediaControlView):
    '''
        POST /sources/{sourceUuid}/media/{mediaId}/skip -- skipMedia. Sets
        skip and manual_skip, as MediaSkipView does: media_post_save()
        returns early for a manually skipped video, so no later index or
        filter change un-skips it. Queued downloads are revoked too, since
        a download a retry queued carries override=True, which would
        otherwise download a skipped video anyway.
    '''

    def post(self, request, source_uuid, media_id, *args, **kwargs):
        request_id = request._bridge_request_id
        media, error = self._load(request_id, source_uuid, media_id)
        if error:
            return error
        if media.downloaded:
            return _media_downloaded(request_id)
        if _running_download_task(media) or _running_row_saving_task(media):
            return _media_busy(request_id)

        # download_media_file() rechecks the skip under this lock, so a
        # download that passed its checklist either sees the skip or holds
        # the lock and the skip answers busy (MED-851 item 5). The lock is
        # released only after the transaction commits.
        media_lock = huey_lock_task(f'media:{media.uuid}', queue=Val(TaskQueue.DB))
        try:
            media_lock.acquire()
        except TaskLockedException:
            return _media_busy(request_id)
        try:
            response = self._skip_locked(request_id, media)
        finally:
            media_lock.release()
        if response is not None:
            return response
        log.info(
            'medianest_bridge: media skip media_id=%s source_uuid=%s request_id=%s',
            media.pk, media.source_id, request_id,
        )
        return _media_response(media)

    def _skip_locked(self, request_id, media):
        '''The skip itself, under the media lock. None when it committed,
        else the error response.'''
        with transaction.atomic():
            media = Media.objects.select_for_update().select_related('source').get(pk=media.pk)
            if media.downloaded:
                return _media_downloaded(request_id)
            response = _shared_control_response(media, request_id, retry=False)
            if response is not None:
                return response
            # A queued download a worker started after the check above is
            # no longer selected by the revoke below (Codex review on #86).
            if _running_download_task(media) or _running_row_saving_task(media):
                return _media_busy(request_id)
            # Every download that could still run: not started yet, a
            # failed one huey will retry (its retry reuses the row, with
            # scheduled_at moved on, which may already be due while it
            # waits for a worker), or one scheduled ahead. All are revoked
            # in huey and marked [revoked], so the media list reads
            # `skipped`, not `failed`, even for a failed manual download,
            # whose override=True would otherwise keep it current (see
            # mapping._task_has_override()) and download a skipped video.
            # A running one was refused above.
            queued = get_model_tasks(
                str(media.pk),
                name='download_media_file',
                qs=TaskHistory.objects.filter(
                    Q(start_at__isnull=True)
                    | Q(failed_at__isnull=False)
                    | Q(scheduled_at__gt=timezone.now()),
                ).exclude(
                    verbose_name__startswith=_REVOKED_VERBOSE_PREFIX,
                ),
            )
            for task in queued:
                _revoke_pending_index_task(task)
            if not (media.skip and media.manual_skip):
                media.skip = True
                media.manual_skip = True
                media.save()
        return None
