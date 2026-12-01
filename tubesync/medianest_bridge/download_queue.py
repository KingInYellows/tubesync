'''Read a snapshot of the download backlog without invoking the scheduler.'''
from collections import defaultdict
from itertools import batched, chain
from uuid import UUID

from django.utils import timezone
from django_huey import get_queue

from common.models import TaskHistory
from sync.choices import TaskQueue, Val
from sync.models import Media
from sync.tasks import get_running_tasks

from .mapping import _iso, _task_has_override

DOWNLOAD_TASK = 'sync.tasks.download_media_file'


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
            jobs[media_id] = jobs.get(media_id, False) or task.kwargs.get('override') is True
    return jobs


def _terminal_failures(media_ids):
    '''A newer attempt supersedes a failed attempt, including retries of the same task.'''
    remaining = set(media_ids)
    failed = set()
    if not remaining:
        return failed

    attempts = TaskHistory.objects.filter(
        name=DOWNLOAD_TASK, start_at__isnull=False,
    ).order_by('-start_at', '-pk').values_list('task_params', 'start_at', 'failed_at')
    for params, started_at, failed_at in attempts.iterator():
        media_id = _recorded_media_id(params)
        if media_id in remaining:
            remaining.remove(media_id)
            if failed_at and failed_at >= started_at:
                failed.add(media_id)
            if not remaining:
                break
    return failed


def _media_rows(task_media_ids):
    rows = Media.objects.values_list(
        'pk', 'source_id', 'title', 'key', 'downloaded', 'skip', 'manual_skip',
        'can_download', 'source__download_media', 'published', 'source__download_cap',
    )
    eligible = rows.filter(
        can_download=True, downloaded=False, skip=False, manual_skip=False,
        source__download_media=True,
    )
    for row in eligible.iterator():
        task_media_ids.discard(row[0])
        yield row
    # A queued or active job can outlive a change to the media's flags.
    # Keep each lookup within SQLite's parameter limit.
    for batch in batched(task_media_ids, 500):
        yield from rows.filter(pk__in=batch).iterator()


def download_queue_snapshot():
    now = timezone.now()
    jobs = _waiting_jobs()
    running = {}
    tasks = get_running_tasks(now).filter(name=DOWNLOAD_TASK).exclude(
        verbose_name__startswith='[revoked] ',
    ).only('task_params')
    for task in tasks:
        media_id = _recorded_media_id(task.task_params)
        if media_id is not None:
            running[media_id] = running.get(media_id, False) or _task_has_override(task)

    sources = defaultdict(lambda: {'waiting': 0, 'active': []})
    waiting = {}
    for (
        media_id, source_id, title, key, downloaded, skip, manual_skip,
        can_download, source_downloads, published, cap,
    ) in _media_rows(jobs.keys() | running.keys()):
        if media_id in running and (not downloaded or running[media_id]):
            sources[source_id]['active'].append({'id': str(media_id), 'title': (title or '').strip() or key})
            continue
        if jobs.get(media_id):
            waiting[media_id] = source_id
            continue
        if downloaded or skip or manual_skip or not source_downloads:
            continue
        # The worker checks source/skip/cap when a job starts. can_download
        # is a prerequisite for automatic scheduling, not for an existing job.
        if not can_download and media_id not in jobs:
            continue
        if cap > 0 and published and published <= now - timezone.timedelta(seconds=cap):
            continue
        waiting[media_id] = source_id

    failed = _terminal_failures(waiting.keys() - jobs.keys())
    for media_id, source_id in waiting.items():
        if media_id not in failed:
            sources[source_id]['waiting'] += 1

    return {
        'checkedAt': _iso(now),
        'sources': [
            {'sourceId': str(source_id), 'waiting': group['waiting'],
             'active': sorted(group['active'], key=lambda item: (item['title'], item['id']))}
            for source_id, group in sorted(sources.items())
        ],
    }
