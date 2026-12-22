"""Publish the first private ledger and custody registry as one activation.

A named file is always complete. Until the registry rename, only an explicitly
pinned offline recovery can finish a prior process's exact initial prefix.
"""

from contextlib import closing
import hashlib
import json
import os
import sqlite3
import stat

from .migration_barrier import Barrier
from .migration_bridge import MigrationService, fingerprint, require
from .migration_custody import CONTROL, _directory
from .migration_export import SHA256, private_file, read
from .migration_runtime import identity
from .migration_storage import _sync, load, move
from .migration_walk import _generation

INTENT = 'bootstrap-v1.json'
PENDING = CONTROL + '.pending-'


def _encode(value):
    return json.dumps(
        value,
        sort_keys=True,
        separators=(',', ':'),
        ensure_ascii=False,
        allow_nan=False,
    ).encode()


def _record(value):
    return _encode([fingerprint(value), value])


def _publish(path, render, guard):
    """Linux O_TMPFILE and linkat. No partial path, replacement or cleanup."""
    directory = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        fd = os.open('.', os.O_TMPFILE | os.O_RDWR, 0o600, dir_fd=directory)
        with os.fdopen(fd, 'wb') as stream:
            data = render(identity(os.fstat(fd)))
            stream.write(data)
            stream.flush()
            os.fsync(fd)
            guard()
            os.link(
                f'/proc/self/fd/{fd}',
                path.name,
                dst_dir_fd=directory,
                follow_symlinks=True,
            )
            os.fsync(directory)
            return hashlib.sha256(data).hexdigest()
    finally:
        os.close(directory)


def _install(path, render, guard):
    if not os.path.lexists(path):
        _publish(path, render, guard)
    info = private_file(path)
    expected = render(identity(info))
    require(stat.S_IMODE(info.st_mode) == 0o600 and info.st_size == len(expected))
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as stream:
        require(os.path.samestat(os.fstat(stream.fileno()), info))
        require(stream.read(len(expected) + 1) == expected)
    _sync(path.parent)
    return info


def _empty_db(marker, *, barrier=False):
    # No SQLite journal, lock or hot sidecar can escape this empty image.
    with closing(sqlite3.connect(':memory:')) as db:
        with db:
            if barrier:
                Barrier.initialize(db, marker)
            else:
                MigrationService.initialize(db)
                db.execute('CREATE TABLE bootstrap (marker TEXT PRIMARY KEY)')
                db.execute('INSERT INTO bootstrap VALUES (?)', (marker,))
        return db.serialize()


def _roots(session):
    return dict(
        version=1,
        target=session.grant['target'],
        host=session.fence['host'],
        root=session.runtime['mounts']['.'],
        config=session.config_identity,
        database=session.runtime['database'],
        custody=session.grant['custody']['identity'],
        backup=session.grant['backup']['identity'],
        state=session.grant['state']['identity'],
    )


def _identity(session, control, marker, digest):
    return _roots(session) | dict(
        control=_directory(control),
        bootstrap=digest,
        barrier=marker,
        ledger=identity(private_file(session.state / 'migration.sqlite3')),
        lock=identity(private_file(session.state / 'migration.lock')),
    )


def _pending(session):
    return [p for p in session.config.iterdir() if p.name.startswith(PENDING)]


def _intent(session, pin):
    path = session.state / INTENT
    if session.recover is None:
        require(session.request['action'] == 'prepare')
        digest = _publish(
            path,
            lambda file: _encode(
                dict(
                    stores=_roots(session),
                    plan=pin,
                    file=file,
                    grant=session.args.grant_sha256,
                    request=session.args.sha256,
                )
            ),
            session.guard,
        )
    else:
        digest = session.recover
    info = private_file(path)
    require(stat.S_IMODE(info.st_mode) == 0o600)
    intent = read(path, digest, maximum=65536)
    if session.reverse:
        proof = intent['plan']['forwardRecoveryHash']
        require(SHA256.fullmatch(proof))
        pin = pin | dict(forwardRecoveryHash=proof)
    require(
        set(intent) == {'stores', 'plan', 'file', 'grant', 'request'}
        and fingerprint(intent) == digest
        and intent['file'] == identity(info)
        and intent['stores'] == _roots(session)
        and intent['plan'] == pin
        and SHA256.fullmatch(intent['grant'])
        and SHA256.fullmatch(intent['request'])
    )
    _sync(path.parent)
    return digest, pin, _generation(info)


def _provision(session, pin):
    require(
        not os.path.lexists(session.control)
        and not any(session.backup.iterdir())
        and not any(session.custody.iterdir())
    )
    digest, pin, initial = _intent(session, pin)
    state = session.state
    stage = session.config / (PENDING + digest)
    plan = state / ('plan-' + pin['planHash'])
    ledger = state / 'migration.sqlite3'
    lock = state / 'migration.lock'
    barrier = state / 'barrier.sqlite3'
    pair = barrier.with_suffix('.identity')
    registry = state / 'identity.json'
    replica = stage / 'identity.json'
    sequence = [state / INTENT, ledger, lock, barrier, pair, registry, plan, replica]
    # Reject gaps, extra names, symlinks and unknown data
    # before completing the remaining prefix.
    current = set(state.iterdir())
    if not _pending(session):
        require(current == {state / INTENT})
        session.guard()
        stage.mkdir(mode=0o700)
    require(_pending(session) == [stage])
    control = _directory(stage)
    _sync(stage.parent)
    current.update(stage.iterdir())
    require(current == set(sequence[: len(current)]))
    stamps = {state / INTENT: initial}

    def install(path, render):
        require(os.path.lexists(path) == (path in current))
        info = _install(path, render, session.storage)
        stamps[path] = _generation(info)
        return identity(info)

    def marker(file):
        return fingerprint([digest, control, file])

    install(ledger, lambda file: _empty_db(marker(file)))
    install(lock, lambda file: _encode(marker(file)))
    db = install(barrier, lambda file: _empty_db(marker(file), barrier=True))
    install(pair, lambda _: _encode([*map(int, db), marker(db)]))
    record = _record(_identity(session, stage, marker(db), digest))
    install(registry, lambda _: record)
    install(plan, lambda _: _record(pin))
    install(replica, lambda _: record)
    session.guard(check_catalog=True)
    require(
        set(state.iterdir()) | set(stage.iterdir()) == set(sequence)
        and all(_generation(private_file(p)) == stamp for p, stamp in stamps.items())
        and _pending(session) == [stage]
        and _directory(stage) == control
        and not any(session.backup.iterdir())
        and not any(session.custody.iterdir())
    )
    move(stage, session.control)


def stores(session, pin, barrier_type):
    """Read a committed pair, or initialize only on a pristine first prepare."""
    state = session.state
    if session.recover is not None:
        _provision(session, pin)
    elif not os.path.lexists(session.control):
        require(
            not any(state.iterdir())
            and not any(session.backup.iterdir())
            and not any(session.custody.iterdir())
            and not _pending(session)
        )
        if session.request['action'] != 'prepare':
            return None
        _provision(session, pin)
    else:
        # A previous activation may have stopped after rename. Persist the
        # registry name in its parent before accepting any existing ledger.
        _sync(session.config)
    require(not _pending(session))
    registry = state / 'identity.json'
    replica = session.control / 'identity.json'
    private_file(registry)
    private_file(replica)
    record = load(registry)
    # Earlier preview stores have no initialization proof. Only the image
    # that activated one can reconcile it. Never infer or add that proof.
    require(isinstance(record, dict) and 'bootstrap' in record)
    digest = record['bootstrap']
    intent = read(state / INTENT, digest, maximum=65536)
    first = intent['plan']
    require(SHA256.fullmatch(first['planHash']))
    plan = state / ('plan-' + first['planHash'])
    private_file(plan)
    expected = _identity(session, session.control, record['barrier'], digest)
    require(
        intent['file'] == identity(private_file(state / INTENT))
        and intent['stores'] == _roots(session)
        and record == expected
        and load(replica) == expected
        and load(plan) == first
    )
    marker = fingerprint([digest, record['control'], record['ledger']])
    uri = (state / 'migration.sqlite3').as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as db:
        require(db.execute('SELECT marker FROM bootstrap').fetchall() == [(marker,)])
    claims = barrier_type(state / 'barrier.sqlite3')
    require(claims.marker == record['barrier'])
    return claims
