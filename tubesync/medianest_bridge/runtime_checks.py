"""Read-only preconditions for supervised operations."""

from django.core.management.base import CommandError
from django.db.models import F, Q
from django_huey import get_queue

from common.models import TaskHistory
from sync.choices import TaskQueue, Val
from . import readiness


def check_stopped():
    """Require externally drained writers plus observable worker and scan checks."""
    if readiness._s6_root_present():
        targets = readiness._worker_targets()
        if any(label.startswith('django-tasks-default#') for label, _ in targets):
            targets.append(
                ('django-tasks-default', '/run/service/django-tasks-default')
            )
        for _, path in targets:
            pid = readiness._s6_path_pid(path)
            if (
                pid is None
                or pid > 0
                or readiness._s6_path_wanted_up(path) is not False
            ):
                raise CommandError('A consumer is active or its state is unknown.')
    pending = TaskHistory.objects.filter(
        Q(start_at__isnull=True) | Q(start_at=F('end_at')),
        name='sync.tasks.rescan_media_server',
    )
    queue = get_queue(Val(TaskQueue.NET))
    if pending.exists() or any(
        task.name == 'rescan_media_server'
        for batch in (queue.pending(), queue.scheduled())
        for task in batch
    ):
        raise CommandError('An explicit rescan is pending or running.')
