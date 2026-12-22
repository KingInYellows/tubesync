"""Bounded file evidence for offline migration, independent of acquisition."""

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import struct
import time
from contextlib import closing, contextmanager
from pathlib import Path
from xml.etree import ElementTree


class InventoryHold(ValueError):
    """No absence or eligibility result is available."""


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def relative(value):
    if not value or not isinstance(value, str):
        return None
    path = Path(value)
    if (
        path.is_absolute()
        or '..' in path.parts
        or not path.parts
        or str(path) != value
        or '\\' in value
        or re.search(r'[\x00-\x1f\ud800-\udfff]', value)
    ):
        return None
    return value


@contextmanager
def beneath(root, path='.', *, directory=False):
    """Pin every directory. Never follow a link or open a FIFO for a blocking read."""
    if path != '.' and not relative(path):
        raise InventoryHold('unsafe-path')
    flags = os.O_NOFOLLOW | os.O_RDONLY | os.O_NONBLOCK
    fd = os.open(root, flags | os.O_DIRECTORY)
    try:
        parts = Path(path).parts
        for i, part in enumerate(parts):
            child = os.open(
                part,
                flags | (os.O_DIRECTORY if directory or i < len(parts) - 1 else 0),
                dir_fd=fd,
            )
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def check_mounts(root, mounts):
    if '.' not in mounts or root.resolve(strict=True) != root:
        raise InventoryHold('mount-unverified')
    for path, expected in mounts.items():
        if path != '.' and not relative(path):
            raise InventoryHold('unsafe-mount')
        with beneath(root, path, directory=True) as fd:
            info = os.fstat(fd)
            if [info.st_dev, info.st_ino] != expected:
                raise InventoryHold('mount-changed')


def _kind(path):
    suffix = path.suffix.lower()
    if '.medianest-staging' in path.parts or suffix in ('.part', '.ytdl', '.tmp'):
        return 'partial'
    if suffix in (
        '.mp4',
        '.webm',
        '.mkv',
        '.mov',
        '.flv',
        '.m4v',
        '.avi',
        '.ts',
        '.mpeg',
    ):
        return 'video'
    if path.name.endswith('.live_chat.json'):
        return 'chat'
    if suffix in ('.vtt', '.srt', '.ttml', '.ass', '.json3', '.srv1', '.srv2', '.srv3'):
        return 'caption'
    if suffix in ('.jpg', '.jpeg', '.gif', '.png', '.webp'):
        if path.stem in ('poster', 'banner', 'fanart', 'folder') or path.stem.endswith(
            '-poster'
        ):
            return 'artwork'
        return 'thumbnail'
    if suffix == '.nfo':
        return 'nfo'
    if path.name.endswith('.info.json'):
        return 'metadata'
    return 'unknown'


def _generation(info):
    return digest(
        [
            info.st_dev,
            info.st_ino,
            info.st_mode,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
            info.st_nlink,
        ]
    )


def _shared_extents(fd):
    # Linux FS_IOC_FIEMAP without SYNC. Truncation, delayed allocation and
    # unsupported filesystems cannot prove that extents are private.
    data = bytearray(32 + 56 * 64)
    struct.pack_into('=QQIIII', data, 0, 0, 2**64 - 1, 0, 0, 64, 0)
    try:
        fcntl.ioctl(fd, 0xC020660B, data)
    except OSError:
        return None
    count = struct.unpack_from('=I', data, 20)[0]
    flags = [struct.unpack_from('=I', data, 32 + 56 * i + 40)[0] for i in range(count)]
    if any(value & 0x2000 for value in flags):
        return True
    # Delayed allocation can finish between pages with no generation
    # change. A negative flag never proves independent physical storage.
    return None


def _sidecar(record, data):
    try:
        if record['kind'] == 'metadata':
            item = json.loads(data)
            if not isinstance(item, dict):
                raise ValueError
            record['evidence'] = {
                key: item[key]
                for key in ('id', 'channel_id', 'uploader_id', 'channel_url')
                if key in item and isinstance(item[key], str)
            }
        else:
            if b'<!DOCTYPE' in data.upper() or b'\0' in data:
                raise ValueError
            tree = ElementTree.fromstring(data)
            if tree.tag == 'episodedetails':
                ids = {
                    node.text or ''
                    for node in tree.findall("uniqueid[@type='youtube']")
                }
                ids.update(node.text or '' for node in tree.findall('id'))
                if not ids:
                    raise ValueError
                record['episodeIds'] = sorted(ids)
            elif tree.tag != 'tvshow':
                raise ValueError
    except (ElementTree.ParseError, ValueError, RecursionError):
        record['holds'].append('invalid-sidecar')


def _read(fd, info, name, probe, rate, *, stream=None, guard=None):
    kind = _kind(Path(name))
    sha = hashlib.sha256()
    metadata = kind in ('metadata', 'nfo')
    data = bytearray()
    remaining = info.st_size
    while remaining:
        start = time.monotonic()
        if guard:
            guard()
        block = os.read(fd, min(remaining, max(1, int(rate)), 1024 * 1024))
        if not block:
            raise InventoryHold('file-changed')
        remaining -= len(block)
        sha.update(block)
        if stream:
            stream.write(block)
        if metadata and info.st_size <= 2**20:
            data.extend(block)
        delay = len(block) / rate - (time.monotonic() - start)
        if delay > 0:
            time.sleep(delay)
    row = dict(
        relativePath=name,
        kind=kind,
        generation=_generation(info),
        sizeBytes=info.st_size,
        sha256=sha.hexdigest(),
        device=str(info.st_dev),
        inode=str(info.st_ino),
        links=info.st_nlink,
        allocatedBytes=info.st_blocks * 512,
        mtimeNs=str(info.st_mtime_ns),
        ctimeNs=str(info.st_ctime_ns),
        sharedExtents=_shared_extents(fd),
        holds=[],
    )
    if metadata:
        _sidecar(row, data)
    elif kind == 'video':
        if stream:
            result = stream.finish(row['sha256'])
        else:
            os.lseek(fd, 0, os.SEEK_SET)
            result = probe(fd) if probe else {}
        for key in ('tracks', 'cut', 'durationMs', 'integrityVerified'):
            row[key] = result.get(key)
        if (
            row['integrityVerified'] is not True
            or not info.st_size
            or type(row['durationMs']) is not int
            or row['durationMs'] <= 0
            or not all(
                isinstance(row[key], str) and row[key].strip()
                for key in ('tracks', 'cut')
            )
        ):
            row['holds'].append('integrity-unverified')
    elif kind in ('partial', 'unknown'):
        row['holds'].append(kind)
    if row['generation'] != _generation(os.fstat(fd)):
        raise InventoryHold('file-changed')
    return row


def _checkpoint(root, checkpoint):
    parent = checkpoint.parent
    if (
        parent.resolve(strict=True) != parent
        or parent.is_relative_to(root)
        or parent.stat().st_uid != os.getuid()
        or parent.stat().st_mode & 0o077
    ):
        raise InventoryHold('private-checkpoint-required')
    try:
        fd = os.open(checkpoint, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        info = checkpoint.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise InventoryHold('unsafe-checkpoint')
        db = sqlite3.connect(checkpoint.as_uri() + '?mode=rw', uri=True)
        try:
            db.execute('SELECT binding FROM migration_walk_v1').fetchone()
        except sqlite3.Error as error:
            db.close()
            raise InventoryHold('invalid-checkpoint') from error
        return db
    os.close(fd)
    db = sqlite3.connect(checkpoint)
    db.executescript("""
        CREATE TABLE migration_walk_v1(binding TEXT);
        CREATE TABLE entry(name TEXT PRIMARY KEY, generation TEXT, payload TEXT);
        CREATE INDEX todo ON entry(name) WHERE generation IS NULL;
        INSERT INTO entry(name) VALUES ('.');
    """)
    return db


def _inspect(db, root, name, probe, rate, allowed_devices, observer=None):
    with beneath(root, str(Path(name).parent), directory=True) as folder:
        info = os.stat(Path(name).name or '.', dir_fd=folder, follow_symlinks=False)
    if info.st_dev not in allowed_devices:
        raise InventoryHold('unexpected-mount')
    directory = stat.S_ISDIR(info.st_mode)
    if not directory and not stat.S_ISREG(info.st_mode):
        raise InventoryHold('link-or-special-file')
    stamp = _generation(info)
    with beneath(root, name, directory=directory) as fd:
        if stamp != _generation(os.fstat(fd)):
            raise InventoryHold('file-changed')
        payload = None
        if directory:
            with os.scandir(fd) as entries:
                for i, item in enumerate(entries):
                    if i >= 16384:
                        raise InventoryHold('directory-limit')
                    child = str(Path(name) / item.name)
                    if not relative(child):
                        raise InventoryHold('unsafe-path')
                    db.execute('INSERT INTO entry(name) VALUES (?)', (child,))
        else:
            row = (
                observer.read(fd, info, name)
                if observer is not None
                else _read(fd, info, name, probe, rate)
            )
            payload = json.dumps(row)
        db.execute(
            'UPDATE entry SET generation=?,payload=? WHERE name=?',
            (stamp, payload, name),
        )


def walk(
    root,
    checkpoint,
    binding,
    mounts,
    limit,
    probe,
    hash_rate,
    entry_rate,
    *,
    observer=None,
):
    """Commit progress per entry. Only expose files after a full generation check."""
    if not (0 < limit <= 10000 and hash_rate > 0 and entry_rate > 0):
        raise InventoryHold('invalid-budget')
    check_mounts(root, mounts)
    start = time.monotonic()
    count = 0

    def throttle():
        nonlocal count
        if observer is not None:
            return observer.throttle()
        count += 1
        delay = count / entry_rate - (time.monotonic() - start)
        if delay > 0:
            time.sleep(delay)

    with closing(_checkpoint(root, checkpoint)) as db:
        with db:
            saved = db.execute('SELECT binding FROM migration_walk_v1').fetchone()
            if not saved:
                db.execute('INSERT INTO migration_walk_v1 VALUES (?)', (binding,))
            elif saved[0] != binding:
                raise InventoryHold('stale-checkpoint')
        devices = {item[0] for item in mounts.values()}
        for _ in range(limit):
            row = db.execute(
                'SELECT name FROM entry WHERE generation IS NULL ORDER BY name LIMIT 1'
            ).fetchone()
            if not row:
                break
            with db:
                throttle()
                _inspect(db, root, row[0], probe, hash_rate, devices, observer)
                if db.execute('SELECT max(rowid) FROM entry').fetchone()[0] > 250000:
                    raise InventoryHold('inventory-limit')
        if db.execute(
            'SELECT 1 FROM entry WHERE generation IS NULL LIMIT 1'
        ).fetchone():
            return None
        if observer is not None:
            observer.before_verify()
        files = []
        trickplay = {}
        for name, stamp, payload in db.execute('SELECT * FROM entry ORDER BY name'):
            throttle()
            if not relative(name) and name != '.':
                raise InventoryHold('invalid-checkpoint')
            with beneath(root, str(Path(name).parent), directory=True) as folder:
                info = os.stat(
                    Path(name).name or '.', dir_fd=folder, follow_symlinks=False
                )
            if stamp != _generation(info):
                raise InventoryHold('stale-checkpoint')
            if payload:
                files.append(json.loads(payload))
            elif stat.S_ISDIR(info.st_mode) and name.casefold().endswith('.trickplay'):
                trickplay.setdefault(name.casefold(), []).append(
                    dict(relativePath=name, generation=stamp)
                )
        # Keep directories out of regular file and byte counts. Include even
        # empty trickplay trees, using the same verified checkpoint generations.
        for row in files:
            if row['kind'] == 'video':
                path = Path(row['relativePath']).with_suffix('.trickplay')
                if siblings := trickplay.get(str(path).casefold()):
                    row['unsupportedSidecars'] = siblings
                    row['holds'].append('unsupported-trickplay')
        from .migration_custody import classify

        classify(root, files)
        check_mounts(root, mounts)
        return files
