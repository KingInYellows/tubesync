"""Linux no-replace transitions for a frozen, synthetic download root."""

import ctypes
import hashlib
import json
import os
import shutil
import stat
from pathlib import Path
from tempfile import NamedTemporaryFile

from .migration_bridge import fingerprint, require
from .migration_walk import _generation, relative


def private(path):
    data = path.lstat()
    require(
        path.resolve(strict=True) == path
        and stat.S_ISDIR(data.st_mode)
        and data.st_uid == os.getuid()
        and not data.st_mode & 0o077
    )


def local(root, name):
    require(relative(name))
    path = root / name
    require(path.resolve() == path)
    parent = root
    for part in Path(name).parts:
        if not parent.exists():
            break
        require(parent.is_dir())
        require(
            not any(
                p.name.casefold() == part.casefold() and p.name != part
                for p in parent.iterdir()
            )
        )
        parent = parent / part
    return path


def proof(path):
    before = path.lstat()
    require(stat.S_ISREG(before.st_mode) and before.st_size > 0)
    with path.open('rb') as handle:
        sha = hashlib.file_digest(handle, 'sha256').hexdigest()
    after = path.lstat()
    require(_generation(before) == _generation(after))
    return dict(
        dev=before.st_dev,
        ino=before.st_ino,
        size=before.st_size,
        mtime_ns=before.st_mtime_ns,
        sha256=sha,
        mode=stat.S_IMODE(before.st_mode),
        uid=before.st_uid,
        gid=before.st_gid,
        links=before.st_nlink,
    )


def _sync(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def folders(path):
    if not path.exists():
        folders(path.parent)
        path.mkdir(mode=0o755)
        _sync(path.parent)
    require(path.resolve() == path and path.is_dir())


def move(source, target):
    # Atomic RENAME_NOREPLACE. A normal rename could overwrite an unrelated file.
    folders(target.parent)
    rename = getattr(ctypes.CDLL(None, use_errno=True), 'renameat2', None)
    require(rename is not None)
    if rename(-100, os.fsencode(source), -100, os.fsencode(target), 1):
        raise OSError(ctypes.get_errno(), 'migration move refused')
    _sync(target.parent)
    _sync(source.parent)


def save(path, content, mode=0o600):
    """Materialize an independent copy. Incomplete temporaries are never authoritative."""
    with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        if isinstance(content, Path):
            with content.open('rb') as src:
                shutil.copyfileobj(src, temp, length=1024**2)
        else:
            temp.write(content)
        temp.flush()
        os.fchmod(temp.fileno(), mode)
        os.fsync(temp.fileno())
    move(Path(temp.name), path)


def journal(path, record):
    if not path.exists():
        save(path, json.dumps([fingerprint(record), record], sort_keys=True).encode())
    require(load(path) == record)


def load(path):
    require(not path.is_symlink())
    digest, record = json.loads(path.read_text())
    require(digest == fingerprint(record))
    return record


def validate_copy(path, original):
    current = proof(path)
    require(
        current['mode'] == 0o600
        and current['links'] == 1
        and (current['dev'], current['ino']) != (original['dev'], original['ino'])
        and current['size'] == original['size']
        and current['sha256'] == original['sha256']
    )
    return current


def shift(source, target, expected, fault, phase):
    """Each replay accepts exactly one verified location for this inode."""
    if not target.exists():
        require(proof(source) == expected)
        fault('before-' + phase)
        move(source, target)
        fault('after-' + phase)
    require(not source.exists() and proof(target) == expected)
