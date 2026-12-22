"""Persistent writer interlock for the disposable migration bridge.

All competing writers must participate, or be stopped outside this process.
An expired lease still blocks *other* writers until explicitly reconciled.
"""

import json
import os
import sqlite3
import stat
import time
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4


WRITERS = frozenset(
    {
        'upload',
        're-add',
        'subtitle',
        'rename',
        'reapply-defaults',
        'sweep',
        'retention',
        'delete',
        'old-queue',
        'removal-tombstone',
        'priorProviderFileTargets',
        'source-cleanup',
        'playlist',
        'label',
    }
)
STATES = frozenset({'queued', 'scheduled', 'running', 'retry', 'pending', 'unknown'})
SCHEMA = """
CREATE TABLE IF NOT EXISTS claim (
    holder TEXT PRIMARY KEY,
    token TEXT NOT NULL,
    expires INTEGER NOT NULL,
    scope TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS resource (
    name TEXT NOT NULL, holder TEXT NOT NULL REFERENCES claim(holder) ON DELETE CASCADE,
    shared_plan TEXT, PRIMARY KEY(name, holder)
);
CREATE TABLE IF NOT EXISTS generation (name TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def _text(value):
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > 4096
        or '\x00' in value
    ):
        raise ValueError('invalid-identity')
    return value


def _scope(resources):
    if not isinstance(resources, (list, tuple)) or not 1 <= len(resources) <= 4096:
        raise ValueError('invalid-scope')
    keys = sorted({_text(value) for value in resources})
    for key in keys:
        kind, _, identity = key.partition(':')
        if kind not in ('source', 'media', 'upload', 'path') or not identity:
            raise ValueError('unscoped-resource')
    return keys


def _holder(plan, upload):
    return json.dumps([_text(plan), _text(upload)])


def _now():
    return time.time_ns() // 1000000


def _match(db, holder, token=None):
    row = db.execute(
        'SELECT token,expires,scope FROM claim WHERE holder=?', (holder,)
    ).fetchone()
    if row is None or (token is not None and row[0] != token):
        raise ValueError('lease-lost')
    if row[1] <= _now():
        raise ValueError('lease-expired')
    return row


def _insert(db, holder, token, expires, scope, resources, plan=None):
    db.execute('INSERT INTO claim VALUES (?,?,?,?)', (holder, token, expires, scope))
    for key in resources:
        # A batch can contain multiple episodes under one existing creator.
        # Only a migration sharing that plan can share the show metadata.
        shared = key.startswith('source:') or (
            key.startswith('path:') and key.endswith('/tvshow.nfo')
        )
        share = plan if shared else None
        claims = db.execute('SELECT shared_plan FROM resource WHERE name=?', (key,))
        if any(share is None or value != share for (value,) in claims):
            raise ValueError('writer-conflict')
        db.execute('INSERT INTO resource VALUES (?,?,?)', (key, holder, share))


class Barrier:
    """One private database per server/library/dataset. No application settings writes."""

    @classmethod
    def seed(cls, db_path):
        """Initialize once in a new lab. Starting a service never creates state."""
        return cls(db_path, _seed=True)

    @staticmethod
    def initialize(db, marker):
        for statement in SCHEMA.strip().split(';'):
            if statement.strip():
                db.execute(statement)
        db.execute('CREATE TABLE identity (marker TEXT PRIMARY KEY)')
        db.execute('INSERT INTO identity VALUES (?)', (marker,))

    def __init__(self, db_path, *, _seed=False):
        self.path = Path(db_path)
        pin = self.path.with_suffix('.identity')
        parent = self.path.parent
        info = parent.stat()
        if (
            parent.resolve(strict=True) != parent
            or info.st_mode & 0o077
            or info.st_uid != os.getuid()
        ):
            raise ValueError('private-directory-required')
        if _seed:
            if pin.exists():
                raise ValueError('existing-barrier')
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
        try:
            self.identity = self._file_identity(self.path)
            if _seed:
                self.marker = uuid4().hex
                with self._transaction(initialize=True) as db:
                    self.initialize(db, self.marker)
                fd = os.open(pin, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, 'w') as stream:
                    json.dump([*self.identity, self.marker], stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                fd = os.open(parent, os.O_DIRECTORY | os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            else:
                self._file_identity(pin)
                device, inode, self.marker = json.loads(pin.read_text())
                if self.identity != (device, inode):
                    raise ValueError('barrier-changed')
                with self._transaction() as db:
                    for table in ('claim', 'resource', 'generation'):
                        db.execute(f'SELECT 1 FROM {table} LIMIT 1')
        except (OSError, sqlite3.Error) as error:
            raise ValueError('barrier-unavailable') from error

    @staticmethod
    def _file_identity(path):
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_mode & 0o077
            or info.st_uid != os.getuid()
        ):
            raise ValueError('unsafe-barrier')
        return info.st_dev, info.st_ino

    @contextmanager
    def _transaction(self, *, initialize=False):
        try:
            if self._file_identity(self.path) != self.identity:
                raise ValueError('barrier-changed')
            with (
                closing(
                    sqlite3.connect(self.path.as_uri() + '?mode=rw', uri=True)
                ) as db,
                db,
            ):
                db.execute('PRAGMA foreign_keys=ON')
                db.execute('PRAGMA synchronous=FULL')
                db.execute('BEGIN IMMEDIATE')
                if not initialize and db.execute(
                    'SELECT marker FROM identity'
                ).fetchall() != [(self.marker,)]:
                    raise ValueError('barrier-changed')
                yield db
        except (OSError, sqlite3.Error) as error:
            raise ValueError('barrier-unavailable') from error

    def acquire(
        self, plan_hash, upload_id, resources, expires_at_ms, *, reversing=False
    ):
        holder = _holder(plan_hash, upload_id)
        keys = sorted(set(_scope(resources)) | {'upload:' + upload_id})
        scope = json.dumps(keys)
        with self._transaction() as db:
            if type(expires_at_ms) is not int or not _now() < expires_at_ms < 2**63:
                raise ValueError('lease-expired')
            previous = db.execute(
                'SELECT token,expires,scope FROM claim WHERE holder=?', (holder,)
            ).fetchone()
            if previous:
                # An explicitly approved reversal may shorten an open forward
                # window after the plan-wide reversal marker is durable.
                if previous[2] != scope or (
                    not reversing and previous[1] > expires_at_ms
                ):
                    raise ValueError('lease-changed')
                if previous[1] == expires_at_ms:
                    return previous[0]
                db.execute('DELETE FROM claim WHERE holder=?', (holder,))
            token = uuid4().hex
            _insert(db, holder, token, expires_at_ms, scope, keys, plan_hash)
            return token

    def check(self, plan_hash, upload_id, resources, expires_at_ms, lease=None):
        holder = _holder(plan_hash, upload_id)
        keys = sorted(set(_scope(resources)) | {'upload:' + upload_id})
        with self._transaction() as db:
            token, expires, scope = _match(db, holder, lease)
            if expires != expires_at_ms or scope != json.dumps(keys):
                raise ValueError('lease-changed')
            return token

    def renew(self, plan_hash, upload_id, resources, expires_at_ms, previous):
        """Replace an expired claim, or recover only its own interrupted renewal."""
        holder = _holder(plan_hash, upload_id)
        keys = sorted(set(_scope(resources)) | {'upload:' + upload_id})
        previous = _text(previous)
        with self._transaction() as db:
            now = _now()
            if type(expires_at_ms) is not int or not now < expires_at_ms < 2**63:
                raise ValueError('lease-expired')
            row = db.execute(
                'SELECT token,expires,scope FROM claim WHERE holder=?', (holder,)
            ).fetchone()
            if not row or row[2] != json.dumps(keys):
                raise ValueError('lease-lost')
            # This record lives in the claim transaction. Dropping the holder
            # also drops its lineage, even if the same plan reacquires later.
            db.execute(
                'CREATE TABLE IF NOT EXISTS renewal('
                'holder TEXT PRIMARY KEY REFERENCES claim(holder) ON DELETE CASCADE,'
                'previous TEXT NOT NULL)'
            )
            if row[0] != previous:
                parent = db.execute(
                    'SELECT previous FROM renewal WHERE holder=?', (holder,)
                ).fetchone()
                if parent != (previous,):
                    raise ValueError('lease-lost')
                if row[1] == expires_at_ms:
                    return row[0]
            if row[1] > now:
                raise ValueError('lease-changed')
            token = uuid4().hex
            db.execute(
                'UPDATE claim SET token=?,expires=? WHERE holder=?',
                (token, expires_at_ms, holder),
            )
            db.execute(
                'INSERT OR REPLACE INTO renewal VALUES (?,?)', (holder, previous)
            )
            return token

    def released(self, plan_hash, upload_id):
        """An expired claim still exists. Never drop a replacement while checking."""
        holder = _holder(plan_hash, upload_id)
        with self._transaction() as db:
            return (
                db.execute('SELECT 1 FROM claim WHERE holder=?', (holder,)).fetchone()
                is None
            )

    def release(self, plan_hash, upload_id, lease):
        holder = _holder(plan_hash, upload_id)
        lease = _text(lease)
        with self._transaction() as db:
            if db.execute('SELECT 1 FROM claim WHERE holder=?', (holder,)).fetchone():
                _match(db, holder, lease)
                db.execute('DELETE FROM claim WHERE holder=?', (holder,))

    def publish(self, plan_hash, upload_id, lease, generations):
        """Fence late queue work by recording the generation now owning each target."""
        holder = _holder(plan_hash, upload_id)
        with self._transaction() as db:
            _, _, scope = _match(db, holder, _text(lease))
            if not generations or not set(generations).issubset(json.loads(scope)):
                raise ValueError('not-claimed')
            db.executemany(
                'INSERT INTO generation VALUES (?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value',
                ((key, _text(value)) for key, value in generations.items()),
            )

    def add_writer(self, job_id, kind, resources, state, expected=None):
        """Register lab work before enqueue, holding through execution or reconciliation."""
        if kind not in WRITERS or state not in STATES:
            raise ValueError('unknown-writer')
        keys = _scope(resources)
        job = 'job:' + _text(job_id)
        expected = {} if expected is None else expected
        if not isinstance(expected, dict) or not set(expected).issubset(keys):
            raise ValueError('unscoped-generation')
        scope = json.dumps([kind, keys, expected], sort_keys=True)
        with self._transaction() as db:
            previous = db.execute(
                'SELECT scope FROM claim WHERE holder=?', (job,)
            ).fetchone()
            if previous:
                if previous[0] != scope:
                    raise ValueError('writer-changed')
                db.execute('UPDATE claim SET token=? WHERE holder=?', (state, job))
                return
            for key in keys:
                row = db.execute(
                    'SELECT value FROM generation WHERE name=?', (key,)
                ).fetchone()
                if row and row[0] != expected.get(key):
                    raise ValueError('stale-generation')
            _insert(db, job, state, 0, scope, keys)

    def drain(self, job_id):
        """Only after observing confirmed completion or cancellation."""
        with self._transaction() as db:
            db.execute('DELETE FROM claim WHERE holder=?', ('job:' + _text(job_id),))
