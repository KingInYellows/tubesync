"""Read-only migration observation and revalidation under an external writer stop."""

import fcntl
import hashlib
import json
import os
import signal
import sqlite3
import stat
import sys
import time
import types
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from uuid import UUID

from .migration_custody import catalog as custody_catalog
from .migration_export import SHA256, load_export, private, private_file, publish
from .migration_probe import decoder, probe_version, seek_probe
from .migration_runtime import (
    _queue_files,
    capacity,
    check,
    controls,
    identity,
    job_summary,
    mounts,
    queues,
    settled,
    source_file,
    sources,
    sqlite_uri,
    verify_target,
    window,
)
from .migration_walk import (
    InventoryHold,
    _generation,
    _kind,
    _read,
    _shared_extents,
    beneath,
    check_mounts,
    digest,
    walk,
)


def _validate(request):
    keys = {
        'version',
        'mode',
        'target',
        'configRoot',
        'downloadRoot',
        'directory',
        'mounts',
        'database',
        'bridgeSources',
        'startsAtMs',
        'expiresAtMs',
        'hashBytesPerSecond',
        'maxBytes',
        'entriesPerSecond',
        'pageSize',
        'reserveBytes',
    }
    if request['mode'] == 'fenced':
        keys.add('fenceDigest')
        check(SHA256.fullmatch(request['fenceDigest']), 'invalid-fence')
    if 'allowSeekableProbe' in request:
        keys.add('allowSeekableProbe')
        check(type(request['allowSeekableProbe']) is bool, 'invalid-seek-policy')
    if 'cache' in request:
        keys.add('cache')
        check(
            set(request['cache'])
            in ({'directory', 'sha256'}, {'directory', 'checkpointDigest'}),
            'invalid-cache',
        )
    check(set(request) == keys and request['version'] == 1, 'invalid-request')
    check(request['mode'] in ('observe', 'fenced'), 'invalid-mode')
    target = request['target']
    check(
        set(target) == {'serverId', 'sectionId', 'dataset', 'epoch'}
        and target['dataset'] == 'default'
        and all(isinstance(v, str) and v.strip() for v in target.values()),
        'invalid-target',
    )
    for key in (
        'hashBytesPerSecond',
        'maxBytes',
        'entriesPerSecond',
        'pageSize',
        'reserveBytes',
        'startsAtMs',
        'expiresAtMs',
    ):
        check(type(request[key]) is int and 0 < request[key] < 2**53, 'invalid-budget')
    check(request['pageSize'] <= 10000, 'invalid-page-size')
    window(request)
    check('.' in request['mounts'], 'missing-mount')
    for pair in [request['database'], *request['mounts'].values()]:
        check(
            isinstance(pair, list)
            and len(pair) == 2
            and all(
                isinstance(v, str) and v.isdecimal() and str(int(v)) == v for v in pair
            ),
            'invalid-identity',
        )
    ids = request['bridgeSources']
    check(
        isinstance(ids, list)
        and len(set(ids)) == len(ids)
        and all(str(UUID(key)) == key for key in ids),
        'invalid-sources',
    )
    paths = [Path(request[k]) for k in ('downloadRoot', 'configRoot', 'directory')]
    for path in paths:
        check(path.resolve(strict=True) == path and path.is_dir(), 'invalid-root')
        check(sum(path.is_relative_to(other) for other in paths) == 1, 'overlap')
    private(paths[-1])
    check_mounts(paths[0], mounts(request))
    check(
        identity(source_file(paths[1] / 'db.sqlite3')) == request['database'],
        'database-changed',
    )
    for path in (
        paths[:2]
        + [paths[1] / 'tasks', paths[1] / 'db.sqlite3']
        + [paths[0] / k for k in request['mounts']]
    ):
        check(os.statvfs(path).f_flag & os.ST_RDONLY, 'read-only-mount-required')


def _bootstrap(request, *, operator=False):
    """Use the shipped model definitions, never the normal writable SQLite setup."""
    import django
    from common import huey

    def memory_queue(key, *args, **kwargs):
        return dict(
            huey_class='huey.MemoryHuey', name=key, immediate=False, consumer={}
        )

    check(
        'tubesync.settings' not in sys.modules and not os.getenv('DATABASE_CONNECTION'),
        'dedicated-sqlite-process-required',
    )
    huey.sqlite_tasks = memory_queue
    config = Path(request['configRoot'])
    local = types.ModuleType('tubesync.local_settings')
    sys.modules[local.__name__] = local
    local.CONFIG_BASE_DIR = config
    local.DOWNLOAD_ROOT = Path(request['downloadRoot'])
    local.MEDIA_ROOT = config / 'media'
    local.SOURCE_DOWNLOAD_DIRECTORY_PREFIX = (
        os.getenv('TUBESYNC_DIRECTORY_PREFIX', 'true').strip().lower() == 'true'
    )
    local.DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': (
                (config / 'db.sqlite3').as_uri() + '?mode=rw'
                if operator
                else sqlite_uri(config / 'db.sqlite3')
            ),
            'OPTIONS': {
                'timeout': 0.25,
                'uri': True,
                'init_command': 'PRAGMA query_only=ON; PRAGMA trusted_schema=OFF',
            },
        }
    }
    local.DATABASE_CONNECTION_STR = 'read only'
    local.LOGGING = {'version': 1, 'disable_existing_loggers': True}
    os.environ['DJANGO_SETTINGS_MODULE'] = 'tubesync.settings'
    from tubesync import settings

    settings.INSTALLED_APPS.remove('huey.contrib.djhuey.stats')
    django.setup()
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute('PRAGMA query_only')
        check(cursor.fetchone() == (1,), 'database-not-read-only')


def _checkpoint_digest(directory):
    sha = hashlib.sha256()
    for name in ('walk.sqlite3', 'charged'):
        path = directory / name
        private_file(path)
        with path.open('rb') as handle:
            sha.update(hashlib.file_digest(handle, 'sha256').digest())
    return sha.hexdigest()


@contextmanager
def _lock(directory, resume):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        names = {p.name for p in directory.iterdir()}
        if resume is None:
            check(not names, 'existing-export')
            (directory / 'charged').touch(mode=0o600, exist_ok=False)
        else:
            check(
                names == {'walk.sqlite3', 'charged'}
                and resume == _checkpoint_digest(directory),
                'stale-resume',
            )
        yield
    finally:
        os.close(fd)


def _file_cache(cache, scope):
    """Use earlier proofs only for exact generations. Never inherit eligibility."""
    directory = Path(cache['directory'])
    if 'checkpointDigest' in cache:
        check(_checkpoint_digest(directory) == cache['checkpointDigest'], 'stale-cache')
        check(
            (directory / 'charged').read_text().splitlines()[0] == scope, 'cache-target'
        )
        path = directory / 'walk.sqlite3'
        check(
            not any(
                Path(f'{path}{suffix}').exists() for suffix in ('-wal', '-journal')
            ),
            'stale-cache',
        )
        with closing(
            sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)
        ) as db:
            files = [
                json.loads(payload)
                for (payload,) in db.execute(
                    'SELECT payload FROM entry WHERE payload IS NOT NULL'
                )
            ]
        check(_checkpoint_digest(directory) == cache['checkpointDigest'], 'stale-cache')
    else:
        prior = load_export(directory, cache['sha256'])
        check(_cache_scope(prior['runtime']) == scope, 'cache-target')
        files = prior['files']
    return {
        row['generation']: row
        for row in files
        if row['kind'] == 'video' and row.get('integrityVerified') is True
    }


def _cache_scope(data):
    return digest(
        [data[key] for key in ('target', 'mounts', 'database', 'probeVersion')]
    )


class _ReadLimit(InventoryHold):
    """A safe page boundary before reading the next file."""


class _Observer:
    def __init__(self, request):
        self.request = request
        self.directory = Path(request['directory'])
        self.ledger = self.directory / 'charged'
        self.deadline = time.monotonic() + request['expiresAtMs'] / 1000 - time.time()
        self.next_entry = time.monotonic()
        self.version = probe_version()
        scope = _cache_scope(request | dict(probeVersion=self.version))
        lines = self.ledger.read_text().splitlines()
        if not lines:
            self._record(scope)
        else:
            check(lines[0] == scope, 'checkpoint-target')
        charges = [int(n) for n in lines[1:]]
        self.charged = sum(n for n in charges if n > 0)
        self.reused = -sum(n for n in charges if n < 0)
        self.cache = _file_cache(request['cache'], scope) if 'cache' in request else {}
        self.retained = custody_catalog(
            request['downloadRoot'], request['configRoot'], digests=True
        )
        self.snapshot = None

    def _record(self, value):
        with self.ledger.open('a') as log:
            print(value, file=log)
            log.flush()
            os.fsync(log.fileno())

    def before_verify(self):
        # Observation may take hours while writers are running. Bracket the
        # final generation pass with fresh, matching catalog and queue reads.
        if self.snapshot is None:
            self.snapshot = _snapshot(self.request)

    def throttle(self):
        self.guard()
        delay = self.next_entry - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        self.next_entry = time.monotonic() + 1 / self.request['entriesPerSecond']

    def guard(self):
        window(self.request)
        check(time.monotonic() < self.deadline, 'outside-window')
        space = os.statvfs(self.directory)
        check(
            space.f_bavail * space.f_frsize >= self.request['reserveBytes'],
            'evidence-capacity',
        )

    def reserve(self, size):
        if self.charged + size > self.request['maxBytes']:
            raise _ReadLimit('byte-limit')
        if (
            self.deadline - time.monotonic()
            < 2 + size / self.request['hashBytesPerSecond']
        ):
            raise _ReadLimit('window-limit')
        self.charged += size
        self._record(size)

    def read(self, fd, info, name):
        self.guard()
        kind = _kind(Path(name))
        if name in self.retained:
            stamp, sha = self.retained[name]
            check(stamp == _generation(info), 'custody-changed')
            self.reused += info.st_size
            self._record(-info.st_size)
            return dict(
                relativePath=name,
                kind='custody',
                holds=[],
                generation=stamp,
                sizeBytes=info.st_size,
                sha256=sha,
                device=str(info.st_dev),
                inode=str(info.st_ino),
                links=info.st_nlink,
                allocatedBytes=info.st_blocks * 512,
                mtimeNs=str(info.st_mtime_ns),
                ctimeNs=str(info.st_ctime_ns),
                sharedExtents=_shared_extents(fd),
            )
        previous = self.cache.get(_generation(info))
        if previous and kind == 'video':
            self.reused += info.st_size
            self._record(-info.st_size)
            return {
                key: previous[key]
                for key in (
                    'kind',
                    'generation',
                    'sizeBytes',
                    'sha256',
                    'device',
                    'inode',
                    'links',
                    'allocatedBytes',
                    'mtimeNs',
                    'ctimeNs',
                    'sharedExtents',
                    'tracks',
                    'cut',
                    'durationMs',
                    'integrityVerified',
                )
            } | dict(relativePath=name, holds=[])
        # Debit the whole file before reading. Interrupted work is charged too.
        self.reserve(info.st_size)
        with decoder() if kind == 'video' else nullcontext() as stream:
            row = _read(
                fd,
                info,
                name,
                None,
                self.request['hashBytesPerSecond'],
                stream=stream,
                guard=self.guard,
            )
        if (
            self.request.get('allowSeekableProbe') is True
            and kind == 'video'
            and Path(name).suffix.lower() in ('.mp4', '.m4v', '.mov')
            and not row.get('integrityVerified')
        ):
            self.guard()
            self.reserve(info.st_size)
            start = time.monotonic()
            verified = seek_probe(fd, row['sha256'])
            delay = info.st_size / self.request['hashBytesPerSecond'] - (
                time.monotonic() - start
            )
            if delay > 0:
                time.sleep(delay)
            self.guard()
            check(_generation(os.fstat(fd)) == row['generation'], 'file-changed')
            if verified:
                row.update(verified)
                row['holds'].remove('integrity-unverified')
        if row.get('integrityVerified'):
            self.cache[row['generation']] = row
        # The deployed downloader leaves precisely this marker under its
        # temp root. Count it and preserve its proof like every other file.
        if (
            name == 'cache/.ignore'
            and not info.st_size
            and info.st_nlink == 1
            and stat.S_ISREG(info.st_mode)
        ):
            row.update(kind='cache-marker', holds=[])
        return row


def _catalog(request, queue_jobs, upload_ids=None, paths=()):
    from .migration_catalog import catalog

    return catalog(
        Path(request['downloadRoot']),
        request['target']['dataset'],
        set(request['bridgeSources']),
        queue_jobs=queue_jobs,
        upload_ids=upload_ids,
        paths=paths,
    )


def _snapshot(request):
    from django.db import connection, transaction

    verify_target(request)
    # Even immutable SQLite readers can otherwise reuse an old page cache
    # after the file changes between transactions during an active assessment.
    connection.close()
    database = Path(request['configRoot']) / 'db.sqlite3'
    check(
        sqlite_uri(database) == connection.settings_dict['NAME'],
        'database-mode-changed',
    )
    generation = _generation(database.stat())
    physical, jobs = queues(Path(request['configRoot']))
    with transaction.atomic():
        metadata = _catalog(request, jobs)
        runtime = dict(
            queues=physical,
            jobSummary=job_summary(metadata['jobs']),
            catalogDigest=digest(metadata),
            sourceDigest=sources(request),
        )
        if request['mode'] == 'fenced':
            settled(metadata)
            runtime['controls'] = controls()
    check(generation == _generation(database.stat()), 'database-changed')
    check(
        sqlite_uri(database) == connection.settings_dict['NAME'],
        'database-mode-changed',
    )
    return metadata, runtime


def _scan(request, request_digest, pages):
    from .migration_inventory import reconcile

    directory = Path(request['directory'])
    checkpoint = directory / 'walk.sqlite3'
    observer = _Observer(request)
    verify_target(request)
    if request['mode'] == 'fenced':
        observer.snapshot = _snapshot(request)
        initial = observer.snapshot[1]
    else:
        initial = sources(request)
    binding = digest([observer.version, request_digest, initial])
    try:
        while True:
            files = walk(
                Path(request['downloadRoot']),
                checkpoint,
                binding,
                mounts(request),
                request['pageSize'],
                None,
                request['hashBytesPerSecond'],
                request['entriesPerSecond'],
                observer=observer,
            )
            if files is not None:
                break
            if pages is not None:
                pages -= 1
                if not pages:
                    raise _ReadLimit('page-limit')
    except _ReadLimit as limit:
        observer.guard()
        return dict(
            status='partial',
            reason=str(limit),
            checkpointDigest=_checkpoint_digest(directory),
            chargedBytes=observer.charged,
            reusedBytes=observer.reused,
        )
    before, state = observer.snapshot
    _, after = _snapshot(request)
    check(state == after, 'catalog-or-queue-changed')
    if request['mode'] == 'observe':
        check(initial == after['sourceDigest'], 'source-changed')
    with closing(
        sqlite3.connect(checkpoint.as_uri() + '?mode=ro&immutable=1', uri=True)
    ) as db:
        directory_digest = digest(
            list(
                db.execute(
                    'SELECT name,generation FROM entry WHERE payload IS NULL ORDER BY name'
                )
            )
        )
    runtime = (
        {k: v for k, v in request.items() if k not in ('cache', 'directory')}
        | state
        | dict(
            requestDigest=request_digest,
            fenceDigest=request.get('fenceDigest'),
            probeVersion=observer.version,
            directoryDigest=directory_digest,
            chargedBytes=observer.charged,
            reusedBytes=observer.reused,
            capacity=capacity(request),
        )
    )
    evidence = reconcile(
        before
        | dict(
            version=1,
            dataset=request['target']['dataset'],
            complete=True,
            errors=[],
            files=files,
            runtime=runtime,
        )
    )
    sha = publish(directory, evidence, request['pageSize'], observer.guard)
    return dict(
        status='complete',
        manifestDigest=sha,
        checkpointDigest=_checkpoint_digest(directory),
        files=len(files),
        chargedBytes=observer.charged,
        reusedBytes=observer.reused,
        jobs=state['jobSummary'],
    )


def run(request, request_digest, *, resume=None, pages=None):
    def expire(*args):
        raise InventoryHold('outside-window')

    _validate(request)
    check(pages is None or pages > 0, 'invalid-page-limit')
    signal.signal(signal.SIGALRM, expire)
    signal.setitimer(
        signal.ITIMER_REAL, max(0.001, request['expiresAtMs'] / 1000 - time.time())
    )
    try:
        _bootstrap(request)
        with _lock(Path(request['directory']), resume):
            return _scan(request, request_digest, pages)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)


def _check_tree(evidence):
    """Recheck every original name and generation without reading file contents."""
    runtime = evidence['runtime']
    root = Path(runtime['downloadRoot'])
    expected = {row['relativePath']: row['generation'] for row in evidence['files']}
    pending, directories = ['.'], []
    while pending:
        window(runtime)
        directory = pending.pop()
        with beneath(root, directory, directory=True) as fd:
            start = _generation(os.fstat(fd))
            directories.append((directory, start))
            with os.scandir(fd) as items:
                for item in items:
                    name = str(Path(directory) / item.name)
                    info = item.stat(follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(name)
                        check(
                            len(directories) + len(pending) <= 250000, 'directory-limit'
                        )
                    else:
                        check(
                            expected.pop(name, None) == _generation(info),
                            'file-changed',
                        )
            check(_generation(os.fstat(fd)) == start, 'directory-changed')
    check(
        not expected and digest(sorted(directories)) == runtime['directoryDigest'],
        'tree-changed',
    )


def _group(catalog, ids, paths):
    def select(key):
        return [
            {k: v for k, v in row.items() if k != 'presence'}
            for row in catalog[key]
            if row['uploadId'] in ids or row['relativePath'] in paths
        ]

    owners, media = select('managed'), select('media')
    owner_ids = {r['ownerId'] for r in owners}
    media_ids = {r['mediaId'] for r in media}
    bindings = [
        r
        for r in catalog['occurrences']
        if r['ownerId'] in owner_ids or r['mediaId'] in media_ids
    ]
    receipts = [
        row
        for row in catalog['removals'] + catalog['sharedRemovals']
        if row['uploadId'] in ids
        or row['mediaId'] in media_ids
        or row.get('ownerId') in owner_ids
        or row.get('relativePath') in paths
        or any(file['relativePath'] in paths for file in row.get('files', []))
    ]
    return media, owners, select('episodes'), bindings, receipts


def _check_selected(evidence, ids):
    from .migration_inventory import sidecar_stems

    root = Path(evidence['runtime']['downloadRoot'])
    rows = {row['relativePath']: row for row in evidence['files']}
    videos = [
        r for r in rows.values() if r.get('uploadId') in ids and r['kind'] == 'video'
    ]
    check({r['uploadId'] for r in videos} == ids, 'upload-missing')
    paths = set()
    for video in videos:
        path = Path(video['relativePath'])
        names = {str(path), *video['sidecars']}
        paths.update(names)
        for name in names:
            with beneath(root, name) as fd:
                check(
                    _generation(os.fstat(fd)) == rows[name]['generation'],
                    'file-changed',
                )
        with beneath(root, str(path.parent), directory=True) as folder:
            stem = path.with_suffix('')
            for sibling in os.listdir(folder):
                item = path.parent / sibling
                if str(item) in names:
                    continue
                check(
                    not item.name.casefold().startswith(stem.name.casefold() + '.')
                    and stem not in sidecar_stems(item, _kind(item)),
                    'sidecar-changed',
                )
    return paths


def verify(evidence, *, check_catalog, upload_ids):
    """Revalidate the stop on every effect, with optional preimage checks."""
    from .migration_catalog import UPLOAD, database_jobs
    from .models import ManagedUpload, SharedRemoval, VideoFileRemoval
    from django.db.models import Q

    state = evidence['runtime']
    check(
        state['mode'] == 'fenced'
        and SHA256.fullmatch(state['fenceDigest'])
        and evidence['complete'] is True
        and not evidence['errors']
        and evidence['dataset'] == state['target']['dataset'] == 'default',
        'unfenced',
    )
    verify_target(state)
    check(
        controls() == state['controls'] and sources(state) == state['sourceDigest'],
        'fence-changed',
    )
    directory = Path(state['configRoot']) / 'tasks'
    files = _queue_files(directory, hash_files=check_catalog)
    expected = state['queues']['files']
    if not check_catalog:
        expected = {
            name: {
                k: v
                for k, v in row.items()
                if k != 'sha256' or not name.endswith('.db')
            }
            for name, row in expected.items()
        }
    check(files == expected, 'queue-changed')
    check(not any(database_jobs()), 'pending-jobs')
    check(
        not VideoFileRemoval.objects.filter(completed=False).exists()
        and not SharedRemoval.objects.filter(
            Q(response__isnull=True) | Q(response__outcome='pending')
        ).exists(),
        'removal-pending',
    )
    check(
        not ManagedUpload.objects.filter(dataset='default')
        .filter(Q(claim_token__isnull=False) | Q(lease_until__isnull=False))
        .exists(),
        'owner-claimed',
    )
    if upload_ids is not None:
        ids = set(upload_ids)
        check(ids and all(UPLOAD.fullmatch(key) for key in ids), 'upload-scope')
        paths = _check_selected(evidence, ids)
        current = _catalog(state, [], ids, paths)
        settled(current)
        check(
            _group(current, ids, paths) == _group(evidence, ids, paths),
            'catalog-changed',
        )
    elif check_catalog:
        check(digest(_catalog(state, [])) == state['catalogDigest'], 'catalog-changed')
        _check_tree(evidence)
    window(state)
