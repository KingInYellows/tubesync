"""Read-only preconditions for supervised operations."""

import os

from django.core.management.base import CommandError
from django.db.models import F, Q
from django_huey import get_queue

from common.models import TaskHistory
from sync.choices import TaskQueue, Val
from . import readiness


def check_stopped():
    """Require externally drained writers plus observable worker and scan checks."""
    if readiness._s6_root_present():
        # Check the static bundle AND every dynamic instance. The status
        # endpoint tolerates an unreadable directory, a write cannot.
        paths = [f'/run/service/{name}' for name in readiness.WORKER_SERVICE_NAMES]
        root = readiness.DJANGO_TASKS_DEFAULT_INSTANCES_DIR
        try:
            instances = os.listdir(root)
        except FileNotFoundError:
            instances = []
        except OSError:
            raise CommandError('Cannot inspect consumer instances.') from None
        paths.extend(os.path.join(root, entry) for entry in instances)
        for path in paths:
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
