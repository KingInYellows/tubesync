"""Independent read-side checks for the supervised TubeSync migration operator."""

import hashlib
import os
import sqlite3
import stat
import time
from collections import Counter
from contextlib import closing
from pathlib import Path

from .migration_walk import InventoryHold, _generation, check_mounts, digest


QUEUE_NAMES = ('database', 'filesystem', 'net_limited', 'network', 'tasks')
SUFFIXES = ('', '-wal', '-shm', '-journal')
HOLDS = {
    'MEDIANEST_WORKERS_HELD': 'true',
    'MEDIANEST_PLEX_SCAN_HOLD': 'true',
    'MEDIANEST_CLEANUP_HOLD': 'true',
    'MEDIANEST_SINGLE_COPY': 'enabled',
    'MEDIANEST_BRIDGE_READ_ONLY': 'true',
    'MEDIANEST_BRIDGE_YOUTUBE_PROBE_ENABLED': 'false',
    'TUBESYNC_RESET_CONFIG_DIR': 'False',
    'TUBESYNC_RESET_DOWNLOAD_DIR': 'False',
}


def check(condition, reason):
    if not condition:
        raise InventoryHold(reason)


def window(request):
    now = time.time_ns() // 1000000
    check(request['startsAtMs'] <= now < request['expiresAtMs'], 'outside-window')


def identity(info):
    return [str(info.st_dev), str(info.st_ino)]


def mounts(request):
    return {key: list(map(int, value)) for key, value in request['mounts'].items()}


def source_file(path):
    info = path.lstat()
    check(
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and path.resolve(strict=True) == path,
        'unsafe-store',
    )
    return info


def sqlite_uri(path):
    """Never start SQLite recovery on the source or silently omit its WAL."""
    source_file(path)
    sizes = {}
    for suffix in SUFFIXES[1:]:
        side = Path(f'{path}{suffix}')
        try:
            sizes[suffix] = source_file(side).st_size
        except FileNotFoundError:
            sizes[suffix] = 0
    check(not sizes['-journal'], 'journal-pending')
    if sizes['-wal']:
        check(sizes['-shm'], 'missing-wal-index')
        # mode=ro alone can still update read marks in a writable SHM file.
        check(
            all(
                os.statvfs(f'{path}{suffix}').f_flag & os.ST_RDONLY
                for suffix in ('', '-wal', '-shm')
            ),
            'read-only-mount-required',
        )
        return path.as_uri() + '?mode=ro'
    return path.as_uri() + '?mode=ro&immutable=1'


def _queue_files(directory, *, hash_files):
    check(directory.resolve(strict=True) == directory, 'unsafe-queue')
    names = {f'huey_{name}.db{suffix}' for name in QUEUE_NAMES for suffix in SUFFIXES}
    files = {}
    for path in sorted(directory.iterdir()):
        check(path.name in names, 'unknown-queue')
        info = source_file(path)
        check(info.st_size <= 64 * 1024**2, 'queue-size')
        entry = dict(
            identity=identity(info),
            generation=_generation(info),
            sizeBytes=info.st_size,
        )
        if hash_files or path.name.endswith(('-wal', '-shm', '-journal')):
            with path.open('rb') as stream:
                entry['sha256'] = hashlib.file_digest(stream, 'sha256').hexdigest()
                check(
                    _generation(os.fstat(stream.fileno())) == entry['generation'],
                    'queue-changed',
                )
        files[path.name] = entry
    for name in QUEUE_NAMES:
        check(f'huey_{name}.db' in files, 'missing-queue')
    return files


def queues(config):
    """Inspect all five physical databases, including unrelated queue labels.

    Never deserialize task arguments. Opaque Huey work is unscopable, and
    therefore blocks every upload. A sealed queue must have no pending work.
    """
    directory = config / 'tasks'
    before = _queue_files(directory, hash_files=True)
    jobs, summary = [], []
    for name in QUEUE_NAMES:
        path = directory / f'huey_{name}.db'
        with closing(sqlite3.connect(sqlite_uri(path), uri=True, timeout=0.25)) as db:
            db.execute('PRAGMA query_only=ON')
            db.execute('PRAGMA trusted_schema=OFF')
            db.execute('BEGIN')
            check(
                db.execute('PRAGMA quick_check').fetchall() == [('ok',)],
                'queue-corrupt',
            )
            version = db.execute('PRAGMA user_version').fetchone()[0]
            check(version == 2, 'queue-schema')
            row = {'name': name, 'version': version}
            for table, state in [('task', 'queued'), ('schedule', 'scheduled')]:
                ids = list(db.execute(f'SELECT id FROM {table} ORDER BY id LIMIT 4097'))
                check(len(ids) <= 4096, 'queue-limit')
                row[state] = len(ids)
                jobs.extend(
                    dict(
                        jobId=f'{name}-{state}-{key}',
                        name='huey.opaque',
                        state=state,
                        mediaId=None,
                        sourceId=None,
                    )
                    for (key,) in ids
                )
            summary.append(row)
    check(before == _queue_files(directory, hash_files=True), 'queue-changed')
    return dict(files=before, databases=summary), jobs


def job_summary(jobs):
    from .migration_catalog import _MEDIA_TASKS, _SOURCE_TASKS

    counts = Counter()
    for job in jobs:
        name = job['name'].removeprefix('sync.tasks.')
        if name in {
            'delete_media',
            'delete_deleted_sources',
            'delete_all_media_for_source',
            'cleanup_huey_storage',
            'cleanup_old_media',
            'cleanup_removed_media',
        }:
            kind = 'retention'
        elif name in ('snapshot_running_task_ids', 'transition_still_running_tasks'):
            kind = 'task-maintenance'
        elif name in ('rescan_media_server', 'schedule_media_servers_update'):
            kind = 'scan'
        elif name in _MEDIA_TASKS | _SOURCE_TASKS | {
            'index_source',
            'download_shared_captions',
            'upcoming_media',
            'schedule_indexing',
            'requeue_db_locked_tasks',
            'retry_long_running_tasks',
        }:
            kind = 'acquisition'
        else:
            kind = 'unknown'
        state = job['state'].lower()
        if state not in ('scheduled', 'ready', 'running', 'waiting', 'queued'):
            state = 'unknown'
        counts[(kind, state)] += 1
    return [dict(kind=k, state=s, count=n) for (k, s), n in sorted(counts.items())]


def _consumers():
    from . import readiness

    if readiness._s6_root_present():
        targets = readiness._worker_targets()
        if any(label.startswith('django-tasks-default#') for label, _ in targets):
            targets.append(
                ('django-tasks-default', '/run/service/django-tasks-default')
            )
        for _, path in targets:
            pid = readiness._s6_path_pid(path)
            check(
                pid is not None
                and pid <= 0
                and readiness._s6_path_wanted_up(path) is False,
                'worker-not-stopped',
            )
    for proc in Path('/proc').iterdir():
        if not proc.name.isdecimal() or int(proc.name) == os.getpid():
            continue
        try:
            args = (proc / 'cmdline').read_bytes().split(b'\x00')
        except (FileNotFoundError, ProcessLookupError):
            continue
        if set(args).intersection(
            {b'db_worker', b'djangohuey', b'run_huey', b'process_tasks'}
        ) or (
            args[0].rsplit(b'/', 1)[-1]
            in {b'ffmpeg', b'yt-dlp', b'aria2c', b'huey_consumer'}
        ):
            raise InventoryHold('worker-running')


def controls():
    """Check the local process. The host interlock is a separate operator proof."""
    from sync.models import MediaServer
    from .legacy_inventory import _receipt
    from .models import HouseholdPolicy
    from . import config

    check(
        all(os.environ.get(key) == value for key, value in HOLDS.items()),
        'unsafe-flags',
    )
    check(config.is_read_only(), 'writer-enabled')
    _consumers()
    check(not MediaServer.objects.filter(server_type='p').exists(), 'plex-registered')
    policy = HouseholdPolicy.objects.filter(dataset='default', protected=True).first()
    check(policy is not None, 'unprotected-dataset')
    _, receipt = _receipt('default')
    return dict(
        singleCopy=True,
        singleCopyWrites=False,
        policyVersion=policy.version,
        inventorySeal=hashlib.sha256(receipt).hexdigest(),
    )


def capacity(request):
    volumes = {}
    for relative in request['mounts']:
        path = Path(request['downloadRoot']) / relative
        space = os.statvfs(path)
        available = space.f_bavail * space.f_frsize
        check(available >= request['reserveBytes'], 'capacity')
        volumes[str(path.stat().st_dev)] = available
    return [dict(device=k, availableBytes=v) for k, v in sorted(volumes.items())]


def verify_target(runtime):
    from django.conf import settings

    window(runtime)
    root, config = Path(runtime['downloadRoot']), Path(runtime['configRoot'])
    database = config / 'db.sqlite3'
    check(
        Path(settings.DOWNLOAD_ROOT) == root
        and Path(settings.CONFIG_BASE_DIR) == config,
        'wrong-target',
    )
    check(
        str(settings.DATABASES['default']['NAME'])
        in (
            str(database),
            database.as_uri() + '?mode=rw',
            database.as_uri() + '?mode=ro',
            database.as_uri() + '?mode=ro&immutable=1',
        ),
        'wrong-database',
    )
    check(identity(source_file(database)) == runtime['database'], 'database-changed')
    check_mounts(root, mounts(runtime))
    if settings.SOURCE_DOWNLOAD_DIRECTORY_PREFIX:
        check(settings.DOWNLOAD_VIDEO_DIR in runtime['mounts'], 'missing-video-mount')
    capacity(runtime)


def sources(request):
    from sync.models import Source
    from .ownership import is_managed_source

    rows = []
    bridge = []
    for item in Source.objects.order_by('pk').iterator(chunk_size=250):
        check(len(rows) < 100000, 'catalog-limit')
        key = str(item.pk)
        if is_managed_source(item):
            bridge.append(key)
        rows.append(
            [
                key,
                item.source_type,
                item.key,
                item.directory,
                item.name,
                item.index_schedule,
                item.download_media,
                item.delete_old_media,
            ]
        )
    check(sorted(bridge) == sorted(request['bridgeSources']), 'source-scope')
    return digest(rows)


def settled(catalog):
    check(not catalog['jobs'], 'pending-jobs')
    check(
        all(
            row['completed'] for row in catalog['removals'] + catalog['sharedRemovals']
        ),
        'removal-pending',
    )
    check(not any(row['claimed'] for row in catalog['managed']), 'owner-claimed')
