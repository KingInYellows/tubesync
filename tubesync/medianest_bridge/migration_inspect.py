"""Refresh controls and scoped effects without another library content walk."""

import os
from pathlib import Path
import stat

from .migration_bridge import require
from .migration_custody import DEPOT, members
from .migration_inventory import reconcile
from .migration_observation import _catalog
from .migration_runtime import capacity, settled
from .migration_storage import load
from .migration_walk import (
    _generation,
    _kind,
    _read,
    _shared_extents,
    beneath,
    digest,
    relative,
)


def _files(session):
    pending, directories = ['.'], []
    files = {}
    while pending:
        session.budget()
        parent = pending.pop()
        with beneath(session.root, parent, directory=True) as fd:
            start = _generation(os.fstat(fd))
            directories.append((parent, start))
            with os.scandir(fd) as entries:
                for i, entry in enumerate(entries):
                    name = str(Path(parent) / entry.name)
                    require(i < 16384 and relative(name))
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(name)
                    else:
                        require(stat.S_ISREG(info.st_mode))
                        files[name] = _generation(info)
                    require(len(files) + len(pending) + len(directories) <= 250000)
            require(_generation(os.fstat(fd)) == start)
    return files, digest(sorted(directories))


def _observe(session, io, op, name, stamp):
    kind = 'custody' if name.startswith(DEPOT + '/') else _kind(Path(name))
    with beneath(session.root, name) as fd, io.use(op):
        info = os.fstat(fd)
        require(stamp == _generation(info))
        if kind in ('metadata', 'nfo'):
            return _read(fd, info, name, None, io.rate, guard=session.budget)
        with os.fdopen(os.dup(fd), 'rb') as handle:
            sha = io.sha256(handle, info)
        row = dict(
            relativePath=name,
            generation=stamp,
            kind=kind,
            sha256=sha,
            device=str(info.st_dev),
            inode=str(info.st_ino),
            sizeBytes=info.st_size,
            allocatedBytes=info.st_blocks * 512,
            mtimeNs=str(info.st_mtime_ns),
            ctimeNs=str(info.st_ctime_ns),
            links=info.st_nlink,
            sharedExtents=_shared_extents(fd),
            holds=[],
        )
        if kind == 'video':
            row.update(io.videos[sha])
        require(_generation(os.fstat(fd)) == stamp)
        return row


def _changes(session, service):
    adapter = service.adapter
    modified = {}
    plan = session.grant['digest']
    for key, item in session.items.items():
        events = service.events(item)
        if events.get('stage'):
            adapter.check_backups(item)
        if events.get('undo'):
            require(adapter.run('verifyUndo', plan, item) == events['undo']['proof'])
        elif 'undo' not in events and events.get('adopt'):
            require(adapter.run('verify', plan, item) == events['adopt']['proof'])
        elif 'adopt' not in events:
            session.guard(upload_ids=[key])
        op = adapter.operation(item, session.guard)
        names = set(op.originals)
        if op.layout.exists():
            names.update(load(op.layout)['publish'])
        if op.work.exists():
            for name in members(op.work)['files']:
                names.add(str((op.work / name).relative_to(session.root)))
        for name in names:
            require(name not in modified)
            modified[name] = op
    return modified


def _controls(catalog, uploads):
    def remaining(key):
        return [
            {k: v for k, v in row.items() if k != 'presence'}
            for row in catalog[key]
            if row['uploadId'] not in uploads
        ]

    owners = {r['ownerId'] for r in catalog['managed'] if r['uploadId'] in uploads}
    links = [row for row in catalog['occurrences'] if row['ownerId'] not in owners]
    return (
        remaining('media'),
        remaining('managed'),
        remaining('episodes'),
        links,
        catalog['removals'],
        catalog['sharedRemovals'],
    )


def refreshed_runtime(session):
    return session.runtime | dict(
        capacity=capacity(session.runtime),
        fenceDigest=session.grant['fence']['sha256'],
        basisDigest=session.grant['export']['sha256'],
    )


def inspect(session, service):
    """Never infer completion from an intent or turn a missing file into absence."""
    before = session.evidence
    current = _catalog(session.runtime, [])
    settled(current)
    require(_controls(current, session.items) == _controls(before, session.items))
    changed = _changes(session, service)
    files, directories = _files(session)
    controls = {
        row['relativePath']: row
        for row in before['files']
        if row['relativePath'] not in changed
    }
    for name, row in controls.items():
        require(files.pop(name, None) == row['generation'])
    require(set(files) <= changed.keys())
    rows = [
        _observe(session, service.adapter.io, changed[name], name, files[name])
        for name in sorted(files)
    ]
    runtime = refreshed_runtime(session) | dict(
        catalogDigest=digest(current),
        directoryDigest=directories,
    )
    require(runtime['catalogDigest'] == digest(_catalog(session.runtime, [])))
    # Reconcile only the covered paths. Already verified control rows retain
    # their preimage evidence (including private sidecar signals stripped at export).
    inventory = reconcile(before | current | dict(files=rows, runtime=runtime))
    for key in ('media', 'managed', 'episodes'):
        for row in inventory[key]:
            if row['relativePath'] in controls:
                require(row['uploadId'] not in session.items)
                record = controls[row['relativePath']]
                row['presence'] = 'present' if record['kind'] == 'video' else 'conflict'
    inventory['files'] = sorted(
        [*rows, *controls.values()], key=lambda row: row['relativePath']
    )
    return inventory
