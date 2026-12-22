"""Linux no-replace transitions for a frozen download root."""

import ctypes
from contextvars import ContextVar
import hashlib
import json
import os
import shutil
import stat
from pathlib import Path
from tempfile import NamedTemporaryFile

from .cleanup_hold import cleanup_held
from .migration_bridge import fingerprint, require
from .migration_walk import _generation, relative

operator_io = ContextVar('operator_io', default=None)


def private(path):
    data = path.lstat()
    require(
        path.resolve(strict=True) == path
        and stat.S_ISDIR(data.st_mode)
        and data.st_uid == os.getuid()
        and not data.st_mode & 0o077
    )


def private_directory(path):
    path.mkdir(mode=0o700, exist_ok=True)
    private(path)
    _sync(path.parent)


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
        if io := operator_io.get():
            sha = io.sha256(handle, before)
        else:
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


def _rename(source, target):
    # Atomic RENAME_NOREPLACE. A normal rename could overwrite an unrelated file.
    folders(target.parent)
    rename = getattr(ctypes.CDLL(None, use_errno=True), 'renameat2', None)
    require(rename is not None)
    if rename(-100, os.fsencode(source), -100, os.fsencode(target), 1):
        raise OSError(ctypes.get_errno(), 'migration move refused')


def _sync_move(source, target):
    _sync(target.parent)
    if source.parent != target.parent:
        _sync(source.parent)


def move(source, target):
    _rename(source, target)
    _sync_move(source, target)


def save(path, content, mode=0o600, *, guard=lambda: None):
    """Materialize an independent copy. Incomplete temporaries are never authoritative."""
    if io := operator_io.get():
        return io.save(path, content, mode, guard)
    guard()
    name = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
            name = Path(temp.name)
            if isinstance(content, Path):
                with content.open('rb') as src:
                    shutil.copyfileobj(src, temp, length=1024**2)
            else:
                temp.write(content)
            temp.flush()
            os.fchmod(temp.fileno(), mode)
            os.fsync(temp.fileno())
        guard()
        move(name, path)
    finally:
        # A failed directory sync can leave the destination published.
        # Only the private, unpublished temporary belongs to this cleanup.
        if name is not None and not cleanup_held():
            name.unlink(missing_ok=True)


def journal(path, record):
    if not path.exists():
        save(path, json.dumps([fingerprint(record), record], sort_keys=True).encode())
    require(load(path) == record)


def load(path):
    require(not path.is_symlink())
    if cleanup_held():
        info = path.lstat()
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.geteuid()
            and info.st_nlink == 1
            and not info.st_mode & 0o077
        )
    digest, record = json.loads(path.read_text())
    require(digest == fingerprint(record))
    # A preceding attempt could have failed after the no-replace rename.
    _sync(path.parent)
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
    _sync(path.parent)
    return current


class Moves:
    """Track the current generation per inode, including all its hard links.

    A rename can advance ctime for all aliases. Capture the generation at
    rename time, then flush both directories before recording completion.
    Without that independent observation a retry must hold for reconciliation.
    """

    def __init__(self, vault, guard):
        self.guard = guard
        self.vault = vault
        self.generations = {}
        self.pending = None
        self.index = 0
        for intent in sorted(vault.glob('intent-*.json')):
            require(intent == self._file('intent') and self.pending is None)
            self.pending = load(intent)
            if self._file('moved').exists():
                self._record(load(self._file('moved')))

    def _file(self, kind):
        return self.vault / f'{kind}-{self.index:06d}.json'

    def _record(self, receipt):
        require(receipt['intent'] == fingerprint(self.pending))
        self.generations[self.pending['inode']] = receipt['generation']
        self.index += 1
        self.pending = None

    def _complete(self, generation):
        receipt = dict(intent=fingerprint(self.pending), generation=generation)
        journal(self._file('moved'), receipt)
        self._record(receipt)

    def check(self, path, expected, initial, counterpart=None):
        require(proof(path) == expected)
        key = f'{expected["dev"]}:{expected["ino"]}'
        actual = _generation(path.lstat())
        if self.pending and self.pending['inode'] == key:
            target = self.pending['target']
            source = self.pending['source']
            witness = self._file('renamed')
            if fingerprint(str(path)) == target:
                # Never infer the post-rename generation from the replay.
                require(witness.exists() and counterpart is not None)
                require(fingerprint(str(counterpart)) == source)
                try:
                    counterpart.lstat()
                except FileNotFoundError:
                    pass
                else:
                    raise ValueError('move source occupied')
                require(
                    load(witness)
                    == dict(intent=fingerprint(self.pending), generation=actual)
                )
                _sync_move(counterpart, path)
                require(_generation(path.lstat()) == actual)
                self._complete(actual)
            elif fingerprint(str(path)) == source:
                require(not witness.exists())
                require(actual == self.pending['generation'])
                self._complete(actual)
            else:
                # Another alias may be visited before the interrupted move.
                return
        require(actual == self.generations.setdefault(key, initial))

    def shift(self, source, target, expected, fault, phase):
        if not target.exists():
            key = f'{expected["dev"]}:{expected["ino"]}'
            fault('before-' + phase)
            self.check(source, expected, None)
            self.pending = dict(
                inode=key,
                source=fingerprint(str(source)),
                target=fingerprint(str(target)),
                generation=self.generations[key],
            )
            journal(self._file('intent'), self.pending)
            self.guard()
            _rename(source, target)
            journal(
                self._file('renamed'),
                dict(
                    intent=fingerprint(self.pending),
                    generation=_generation(target.lstat()),
                ),
            )
            self.check(target, expected, None, source)
            fault('after-' + phase)
        require(not source.exists())
        self.check(target, expected, None)
