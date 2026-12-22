"""Bounded, non-disposing I/O scoped to the supervised operation process."""

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import time
from uuid import uuid4

from .migration_bridge import require
from .migration_storage import journal, load, move, operator_io
from .migration_walk import _generation


class EffectIO:
    """Reuse only exact file generations under the continuous external stop.

    The exported media stream was already decoded. An independently written
    copy must have the same full digest before inheriting that playback proof.
    Never infer a digest from an expected destination name, length or mtime.
    """

    def __init__(self, session):
        self.session = session
        self.rate = session.grant['hashBytesPerSecond']
        self.known = {
            row['generation']: row['sha256'] for row in session.evidence['files']
        }
        self.videos = {
            row['sha256']: {
                k: row[k] for k in ('tracks', 'durationMs', 'cut', 'integrityVerified')
            }
            for row in session.evidence['files']
            if row['kind'] == 'video' and row['integrityVerified'] is True
        }
        self.vault = None
        self.work = None

    @contextmanager
    def use(self, operation):
        token = operator_io.set(self)
        self.vault, self.work = operation.vault, operation.work
        self.guard = operation.guard
        self.recheck = time.monotonic() + 1
        try:
            yield
        finally:
            operator_io.reset(token)
            self.vault = self.work = None

    def transfer(self, handle, size, write):
        while size:
            self.session.budget()
            if time.monotonic() >= self.recheck:
                self.guard()
                self.recheck = time.monotonic() + 1
            start = time.monotonic()
            data = handle.read(min(1024**2, self.rate, size))
            require(data)
            write(data)
            size -= len(data)
            delay = len(data) / self.rate - (time.monotonic() - start)
            if delay > 0:
                time.sleep(delay)
        self.session.budget()

    def sha256(self, handle, info):
        generation = _generation(info)
        require(_generation(os.fstat(handle.fileno())) == generation)
        path = self.vault / ('hash-' + generation)
        if generation not in self.known:
            if path.exists():
                stamp = load(path)
                require(stamp['generation'] == generation)
                self.known[generation] = stamp['sha256']
            else:
                digest = hashlib.sha256()
                self.transfer(handle, info.st_size, digest.update)
                require(_generation(os.fstat(handle.fileno())) == generation)
                self.known[generation] = digest.hexdigest()
                if self.vault.exists() and self.session.writing:
                    journal(
                        path, dict(generation=generation, sha256=digest.hexdigest())
                    )
        return self.known[generation]

    def probe(self, fd):
        with os.fdopen(os.dup(fd), 'rb') as stream:
            sha = self.sha256(stream, os.fstat(fd))
        return self.videos[sha]

    def save(self, path, content, mode, guard):
        """Interrupted writes survive. A temporary is never the published proof."""
        require(self.session.writing)
        guard()
        self.session.budget()
        name = path.parent / ('partial-' + uuid4().hex)
        # Reserve the scratch name in private storage before any staging write.
        if path.parent == self.work:
            require(not os.path.lexists(name))
            journal(self.vault / name.name, dict(name=name.name, target=path.name))
        with name.open('xb') as temp:
            os.fchmod(temp.fileno(), 0o600)
            if isinstance(content, Path):
                with content.open('rb') as src:
                    before = os.fstat(src.fileno())
                    space = os.statvfs(path.parent)
                    require(
                        space.f_bavail * space.f_frsize
                        >= before.st_size + self.session.grant['reserveBytes']
                    )
                    self.transfer(src, before.st_size, temp.write)
                    require(_generation(before) == _generation(os.fstat(src.fileno())))
            else:
                temp.write(content)
            temp.flush()
            os.fchmod(temp.fileno(), mode)
            os.fsync(temp.fileno())
        guard()
        move(name, path)
