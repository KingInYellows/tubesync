"""Read a snapshot of the download backlog without invoking the scheduler."""

from collections import Counter, defaultdict
from itertools import batched, chain
from typing import NamedTuple
from uuid import UUID

from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import Case, Exists, F, OuterRef, Subquery, TextField, Value, When
from django.db.models.fields.json import KT
from django.db.models.functions import Cast
from django.utils import timezone
from django_huey import get_queue

from common.models import TaskHistory
from sync.choices import TaskQueue, Val, YouTube_SourceType
from sync.models import Media
from sync.tasks import get_running_tasks

from . import policy, shared_reads
from .legacy_inventory import pending_candidates
from .models import ManagedUpload, UploadOccurrence
from .ownership import eligible, is_managed_source
from .videolist import VIDEO_ID_PATTERN, is_videolist
from .mapping import _iso, _task_has_override

DOWNLOAD_TASK = 'sync.tasks.download_media_file'
PENDING_STATES = ('new', 'acquiring', 'staged')
MAX_QUEUE_BYTES = 2 * 1024 * 1024


class _Occurrence(NamedTuple):
    waiting: bool
    ineligible: bool
    source_id: UUID
    media_id: UUID
    title: str


def _media_id(args):
    if not isinstance(args, (list, tuple)) or not args:
        return None
    try:
        return UUID(str(args[0]))
    except (TypeError, ValueError):
        return None


def _recorded_media_id(params):
    return _media_id(params[0]) if isinstance(params, list) and params else None


def _waiting_jobs():
    queue = get_queue(Val(TaskQueue.LIMIT))
    jobs = {}
    for task in chain(queue.pending(), queue.scheduled()):
        if task.name != 'download_media_file':
            continue
        media_id = _media_id(task.args)
        if media_id is not None and not queue.is_revoked(task, peek=True):
            jobs[media_id] = (
                jobs.get(media_id, False) or task.kwargs.get('override') is True
            )
    return jobs


def _terminal_failures(media_ids):
    """A newer attempt supersedes a failed attempt, including retries of the same task."""
    failed = set()
    attempts = (
        TaskHistory.objects.filter(
            name=DOWNLOAD_TASK,
            start_at__isnull=False,
        )
        .annotate(media_id=Cast(KT('task_params__0__0'), TextField()))
        .order_by('-start_at', '-pk')
    )
    for batch in batched(media_ids, 500):
        remaining = {str(media_id): media_id for media_id in batch}
        relevant = attempts.filter(media_id__in=remaining).values_list(
            'media_id', 'start_at', 'failed_at'
        )
        for media_id, started_at, failed_at in relevant.iterator():
            candidate = remaining.pop(media_id, None)
            if candidate is not None and failed_at and failed_at >= started_at:
                failed.add(candidate)
            if not remaining:
                break
    return failed


def _media_rows(task_media_ids, protected):
    rows = Media.objects.select_related('source').only(
        'pk',
        'title',
        'key',
        'downloaded',
        'skip',
        'manual_skip',
        'can_download',
        'published',
        'media_file',
        'source__source_type',
        'source__key',
        'source__name',
        'source__directory',
        'source__index_schedule',
        'source__download_media',
        'source__download_cap',
    )
    if protected:
        owners = ManagedUpload.objects.filter(
            dataset='default',
            upload_id=OuterRef('key'),
        ).annotate(
            status=Case(
                When(reason__isnull=False, then=Value('held')),
                default=F('state'),
            )
        )
        bindings = UploadOccurrence.objects.filter(pk=OuterRef('pk'))
        stale = bindings.exclude(
            attached=True,
            source_uuid=OuterRef('source_id'),
            upload__dataset='default',
            upload__upload_id=OuterRef('key'),
            generation=F('upload__generation'),
        )
        claimed = bindings.filter(
            upload__state__in=('acquiring', 'staged'),
            upload__claim_token__isnull=False,
        )
        rows = rows.annotate(
            claimed_binding=Exists(claimed),
            owner_state=Subquery(owners.values('status')[:1]),
            stale_binding=Exists(stale),
            owner_creator=Subquery(owners.values('creator_id')[:1]),
        )
    automatic = rows.filter(
        can_download=True,
        downloaded=False,
        skip=False,
        manual_skip=False,
        source__download_media=True,
    )
    for row in automatic.iterator():
        task_media_ids.discard(row.pk)
        yield row
    # A queued or active job can outlive a change to the media's flags.
    # Keep each lookup within SQLite's parameter limit.
    for batch in batched(task_media_ids, 500):
        yield from rows.filter(pk__in=batch).iterator()


def _claimed_transfer(row, running):
    # A pause or an expired age cap prevents a new claim but cannot stop
    # an in-flight transfer. TaskHistory alone does not prove a claim.
    if (
        row.pk not in running
        or not row.claimed_binding
        or not row.owner_creator
        or row.skip
        or row.manual_skip
    ):
        return False
    if not row.source.index_schedule and not is_videolist(row.source):
        return True
    cutoff = row.source.download_cap_date
    return bool(cutoff and row.published and row.published <= cutoff)


def _count_shared(groups, owners, expected, failed, sources):
    # A conflicting creator is held for this occurrence only. Read identity
    # metadata in bounded batches, and only for jobs that have a known owner.
    for batch in batched(expected, 500):
        creators = shared_reads._creator_fields(batch)
        failed.update(pk for pk in batch if creators.get(pk) != expected[pk])

    # TubeSync cannot know which sources have live MediaNest links. Count
    # the first occurrence once and supply alternatives only for overlaps.
    candidates = owners | pending_candidates(groups.keys() - owners)
    buckets = Counter()
    active = []
    for key, group in groups.items():
        if key not in candidates:
            continue
        # Media is unique per (source, key). Active transfers sort first,
        # then source UUID keeps each waiting set in a deterministic bucket.
        rows = sorted(row for row in group if row.media_id not in failed)
        if not rows:
            continue
        waiting, _, primary, media_id, title = rows[0]
        if waiting:
            sources[primary]['waiting'] += 1
            if len(rows) > 1:
                buckets[tuple(str(row.source_id) for row in rows)] += 1
        else:
            sources[primary]['active'].append({'id': str(media_id), 'title': title})
            # Only the primary may be ineligible to start. Another running
            # task on an eligible source wins any tie for that upload.
            alternates = [row for row in rows[1:] if not row.ineligible]
            if alternates:
                active.append(
                    {
                        'occurrences': [
                            {'sourceId': str(source_id), 'id': str(pk), 'title': name}
                            for _, _, source_id, pk, name in (rows[0], *alternates)
                        ]
                    }
                )
    return {
        'waiting': [
            {'sourceIds': list(ids), 'count': count}
            for ids, count in sorted(buckets.items())
        ],
        'active': active,
    }


def _fits_queue_response(snapshot):
    # Match JsonResponse's ASCII-escaped JSON, including its whitespace and
    # the required primary fields. Stop before allocating an oversized body.
    remaining = MAX_QUEUE_BYTES
    for chunk in DjangoJSONEncoder().iterencode(snapshot):
        remaining -= len(chunk)
        if remaining < 0:
            return False
    return True


def download_queue_snapshot():
    now = timezone.now()
    jobs = _waiting_jobs()
    running = {}
    tasks = (
        get_running_tasks(now)
        .filter(name=DOWNLOAD_TASK)
        .exclude(
            verbose_name__startswith='[revoked] ',
        )
        .only('task_params')
    )
    for task in tasks:
        media_id = _recorded_media_id(task.task_params)
        if media_id is not None:
            running[media_id] = running.get(media_id, False) or _task_has_override(task)

    sources = defaultdict(lambda: {'waiting': 0, 'active': []})
    waiting = {}
    owners = set()
    expected = {}
    manual = set()
    groups = defaultdict(list)
    totals = {}
    protected = policy.protected()
    writable = protected and shared_reads.writable()
    if protected:
        totals['physicalSizeBytes'] = shared_reads.managed_size_bytes()
    if writable:
        # A manual selection on an index-only source can join a transfer
        # and finish its own task while the other source is still active.
        manual = set(
            UploadOccurrence.objects.filter(
                upload__dataset='default',
                upload__state__in=PENDING_STATES,
                attached=True,
                override=True,
            ).values_list('pk', flat=True)
        )
    for row in _media_rows(jobs.keys() | running.keys() | manual, protected):
        media_id, source_id = row.pk, row.source_id
        title = (row.title or '').strip() or row.key
        if protected and is_managed_source(row.source):
            if (
                not writable
                or row.downloaded
                or row.media_file
                or row.stale_binding
                or not VIDEO_ID_PATTERN.fullmatch(row.key)
                or row.owner_state not in (None, 'removed', *PENDING_STATES)
            ):
                continue
            override = running.get(media_id, jobs.get(media_id, False))
            can_start = eligible(row, override or media_id in manual)
            if not can_start and not _claimed_transfer(row, running):
                continue
            if row.owner_state in PENDING_STATES:
                owners.add(row.key)
                if row.owner_creator:
                    if (
                        row.source.source_type == YouTube_SourceType.CHANNEL_ID
                        and row.source.key != row.owner_creator
                    ):
                        continue
                    expected[media_id] = (row.key, row.owner_creator)
            queued = media_id not in running
            groups[row.key].append(
                _Occurrence(queued, not can_start, source_id, media_id, title)
            )
            if queued:
                waiting[media_id] = None
            continue
        if media_id in running and (not row.downloaded or running[media_id]):
            sources[source_id]['active'].append({'id': str(media_id), 'title': title})
            continue
        if jobs.get(media_id):
            waiting[media_id] = source_id
            continue
        if (
            row.downloaded
            or row.skip
            or row.manual_skip
            or not row.source.download_media
        ):
            continue
        # The worker checks source/skip/cap when a job starts. can_download
        # is a prerequisite for automatic scheduling, not for an existing job.
        if not row.can_download and media_id not in jobs:
            continue
        cap = row.source.download_cap
        if (
            cap > 0
            and row.published
            and row.published <= now - timezone.timedelta(seconds=cap)
        ):
            continue
        waiting[media_id] = source_id

    failed = _terminal_failures(waiting.keys() - jobs.keys())
    for media_id, source_id in waiting.items():
        if source_id is not None and media_id not in failed:
            sources[source_id]['waiting'] += 1
    if protected:
        totals['sharedQueue'] = _count_shared(groups, owners, expected, failed, sources)

    snapshot = {
        'checkedAt': _iso(now),
        **totals,
        'sources': [
            {
                'sourceId': str(source_id),
                'waiting': group['waiting'],
                'active': sorted(
                    group['active'], key=lambda item: (item['title'], item['id'])
                ),
            }
            for source_id, group in sorted(sources.items())
        ],
    }
    # Partial attribution can misrepresent which linked sources have work.
    # Preserve the original once-per-upload totals even without alternatives.
    if protected and not _fits_queue_response(snapshot):
        del snapshot['sharedQueue']
    return snapshot
