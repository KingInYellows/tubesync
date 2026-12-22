"""Production binding for the supervised local migration command only."""

from contextlib import closing, contextmanager
import json
import os
import sqlite3

from django.db import connection

from . import migration_custody as custody
from .migration_adoption import _Operation
from .migration_barrier import Barrier
from .migration_bridge import (
    FEATURES,
    REVERSE,
    MigrationService,
    _resources,
    fingerprint,
    require,
    validate_prior,
)
from .migration_effect_io import EffectIO
from .migration_export import SHA256, private_file
from .migration_operations import _mount
from .migration_runtime import identity
from .migration_storage import journal, load, private, private_directory


SUPERVISED = dict.fromkeys(FEATURES, True) | {
    'singleCopyWrites': False,
    'supervisedMigration': True,
}
PRESERVED = {'metadata': '.info.json', 'chat': '.live_chat.json'}


@contextmanager
def _writer(session, guard):
    """The dedicated connection remains query-only outside an approved operation."""
    require(not connection.in_atomic_block)
    with connection.cursor() as cursor:
        cursor.execute('PRAGMA query_only')
        require(cursor.fetchone() == (1,))
        guard()
        cursor.execute('PRAGMA synchronous=FULL')
        cursor.execute('PRAGMA query_only=OFF')
        session.writer = True
    try:
        yield
    finally:
        session.writer = False
        with connection.cursor() as cursor:
            cursor.execute('PRAGMA query_only=ON')


class _Supervised(_Operation):
    def __init__(self, adapter, plan, item, guard):
        super().__init__(adapter, plan, item, guard)
        self.session = adapter.session
        self.io = adapter.io
        self.work = self.session.custody / self.scope
        self.copies = self.session.backup / self.scope

    def _assets(self):
        assets = super()._assets()
        for suffix, name in list(assets.items()):
            kind = self.originals[name]['kind']
            if kind in PRESERVED:
                # Never serve raw provider metadata or chat. Both originals
                # remain in the journal and in the verified undo copy.
                require(not self.reuse and suffix == PRESERVED[kind])
                del assets[suffix]
        return assets

    def _backup(self, path):
        return self.copies / fingerprint(path)

    def _preflight(self):
        expected = _mount(self.work.parent)
        for name in [*self.originals, self.destination]:
            parent = self._original(name).parent
            while not parent.exists():
                parent = parent.parent
            require(_mount(parent) == expected)
        return super()._preflight()

    def _stage(self):
        self.guard()
        private_directory(self.copies)
        needed = sum(
            row['sizeBytes']
            for path, row in self.originals.items()
            if not self._backup(path).exists()
        )
        space = os.statvfs(self.copies)
        require(
            space.f_bavail * space.f_frsize
            >= self.session.grant['reserveBytes'] + needed
        )
        return super()._stage()

    def _backup_check(self, state):
        private(self.copies)
        super()._backup_check(state)

    def check_work(self, action):
        if not self.work.exists():
            return
        members = custody.members(self.work)
        if action in ('verify', 'verifyUndo'):
            phase = 'apply' if action == 'verify' else 'undo'
            statement = load(self.session.control / f'{self.scope}.{phase}')
            require(
                statement['scope'] == self.scope and statement['members'] == members
            )
            return
        allowed = set()
        for record in self.vault.glob('partial-*'):
            entry = load(record)
            require(entry['name'] == record.name)
            allowed.update((record.name, entry['target']))
        if self.layout.exists():
            allowed.update(self._parked(name).name for name in self.originals)
        require(members['files'].keys() <= allowed)

    def _record(self, reverse):
        """Bind the private tree for later sealed reads, including interrupted writes."""
        if not self.work.exists():
            require(reverse and not self.before.exists())
            return
        private(self.vault)
        entries = custody.members(self.work)
        layout = load(self.layout) if self.layout.exists() else None
        if layout:
            if reverse:
                expected = {self._staged(path).name for path in layout['publish']}
            else:
                expected = {
                    self._parked(path).name
                    for path in self.originals
                    if path not in layout['keep']
                }
        else:
            require(reverse)
            # No placement intent exists. A crash may have left privately
            # produced files whose reserved targets have never been served.
            expected = {
                load(path)['target']
                for path in self.vault.glob('partial-*')
                if (self.work / load(path)['target']).is_file()
            }
        for name in entries['files']:
            if name.startswith('partial-'):
                require(load(self.vault / name)['name'] == name)
                expected.add(name)
        require(set(entries['files']) == expected)
        digests = {}
        for name in entries['files']:
            with (self.work / name).open('rb') as handle:
                digests[name] = self.io.sha256(handle, os.fstat(handle.fileno()))
        require(custody.members(self.work) == entries)
        self.guard()
        phase = 'undo' if reverse else 'apply'
        journal(
            self.session.control / f'{self.scope}.{phase}',
            dict(scope=self.scope, members=entries, digests=digests),
        )


class Adapter:
    def __init__(self, session):
        self.session = session
        self.root, self.recovery = session.root, session.state
        self.dataset = session.evidence['dataset']
        self.io = EffectIO(session)
        self.probe = self.io.probe

    @staticmethod
    def fault(phase):
        pass

    def operation(self, item, guard):
        return _Supervised(self, self.session.grant['digest'], item, guard)

    def run(self, action, plan, item, *, guard=None):
        session = self.session
        require(
            plan == session.grant['digest'] and item == session.items[item['uploadId']]
        )
        operation = self.operation(item, guard or session.guard)
        if (
            action in ('prepare', 'stage')
            or action == 'adopt'
            and not operation.layout.exists()
        ):
            session.guard(upload_ids=[item['uploadId']])
        if operation.vault.exists():
            private(operation.vault)
        operation.check_work(action)
        with self.io.use(operation):
            if action in ('adopt', 'undo'):
                require(guard is not None)
                with _writer(session, guard):
                    result = operation.run(action)
                operation._record(action == 'undo')
                return result
            return operation.run(action)

    def check_backups(self, item, *, pristine=False):
        op = self.operation(item, self.session.guard)
        private(op.vault)
        state = load(op.before)
        require(state['mount'] == op.identity)
        with self.io.use(op):
            op._backup_check(state)
            if pristine:
                self.session.guard(upload_ids=[item['uploadId']])
                require(op._preflight() == state)


class Service(MigrationService):
    def _check_features(self):
        require(self.features == SUPERVISED)

    def events(self, item):
        plan = self.adapter.session.grant['digest']
        upload = item['uploadId']
        scope = fingerprint([self.target, plan, item])
        path = self.directory / 'migration.sqlite3'
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            steps = {}
            for prior, action, encoded in db.execute(
                'SELECT scope,step,receipt FROM event WHERE plan=? AND upload=? ORDER BY rowid',
                (plan, upload),
            ):
                require(prior == scope)
                if encoded is None:
                    steps[action] = None
                else:
                    data = json.loads(encoded)
                    require(
                        data
                        == dict(
                            version=1,
                            action=action,
                            planHash=plan,
                            uploadId=upload,
                            scope=scope,
                            proof=data['proof'],
                        )
                    )
                    steps[action] = data
        return steps

    def status(self, plan, upload):
        item = self.adapter.session.items[upload]
        events = self.events(item)
        status = super().status(plan, upload)
        if 'stage' in status:
            self.adapter.check_backups(item, pristine='adopt' not in events)
        if 'adopt' in status:
            require(self.adapter.run('verify', plan, item) == status['adopt']['proof'])
        return status

    def execute(self, body):
        """A lost reply must still agree with its durable physical postcondition."""
        item, action, plan = body['item'], body['action'], body['planHash']
        steps = self.events(item)
        if action in REVERSE and steps.get('stage'):
            self.adapter.check_backups(item)
        if action in steps:
            last = next(reversed(steps))
            # A controller that lost a release response asks for the verified
            # postcondition again before retrying its open release intent.
            if (action, last) in (('verify', 'release'), ('verifyUndo', 'finishUndo')):
                require(self.adapter.run(action, plan, item) == steps[action]['proof'])
                return super().execute(body)
            require(action == last)
            previous = steps[action]
            if previous:
                if action == 'prepare':
                    self.adapter.run('prepare', plan, item)
                elif action == 'stage':
                    self.adapter.check_backups(item, pristine=True)
                elif action in ('adopt', 'undo'):
                    verify = 'verify' if action == 'adopt' else 'verifyUndo'
                    require(self.adapter.run(verify, plan, item) == previous['proof'])
                if action not in ('release', 'finishUndo'):
                    args = (
                        plan,
                        item['uploadId'],
                        _resources(item),
                        body['expiresAtMs'],
                    )
                    path = self.directory / 'migration.sqlite3'
                    with closing(
                        sqlite3.connect(path.as_uri() + '?mode=rw', uri=True)
                    ) as db:
                        token = self._lease(db, previous['scope'], args)
                    self.barrier.check(*args, token)
            if action in ('release', 'finishUndo'):
                verify = 'verify' if action == 'release' else 'verifyUndo'
                require(self.adapter.run(verify, plan, item) == steps[verify]['proof'])
                if previous:
                    require(self.barrier.released(plan, item['uploadId']))
        return super().execute(body)


class _UndoBarrier(Barrier):
    def acquire(self, plan_hash, upload_id, resources, expires_at_ms):
        return super().acquire(
            plan_hash,
            upload_id,
            resources,
            expires_at_ms,
            reversing=True,
        )


def _stores(session):
    """Provision only on the first approved prepare. Never silently reset state."""
    state = session.state
    path = state / 'migration.sqlite3'
    ledger = state / 'identity.json'
    control = session.control
    barrier = state / 'barrier.sqlite3'
    initial = not os.path.lexists(ledger)
    if initial:
        require(
            not any(state.iterdir())
            and not any(session.backup.iterdir())
            and not any(session.custody.iterdir())
            and not os.path.lexists(control)
        )
        if session.request['action'] != 'prepare':
            return None
        for file in [path, state / 'migration.lock']:
            file.touch(mode=0o600, exist_ok=False)
        with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True)) as db, db:
            MigrationService.initialize(db)
        Barrier.seed(barrier)
        private_directory(control)
    else:
        private_file(ledger)
        private_file(control / 'identity.json')
    claims = (_UndoBarrier if session.reverse else Barrier)(barrier)
    pin = dict(
        version=1,
        target=session.grant['target'],
        host=session.fence['host'],
        root=session.runtime['mounts']['.'],
        database=session.runtime['database'],
        custody=session.grant['custody']['identity'],
        backup=session.grant['backup']['identity'],
        state=session.grant['state']['identity'],
        barrier=claims.marker,
        ledger=identity(private_file(path)),
        lock=identity(private_file(state / 'migration.lock')),
    )
    if initial:
        journal(ledger, pin)
        journal(control / 'identity.json', pin)
    else:
        require(load(ledger) == pin and load(control / 'identity.json') == pin)
    return claims


def _validate_items(session):
    evidence = session.evidence
    for key, item in session.items.items():
        validate_prior(evidence, item)
        media = [row for row in evidence['media'] if row['uploadId'] == key]
        chosen = next(
            (r for r in media if r['relativePath'] == item['selected']), media[0]
        )
        require(
            item['metadata']
            == dict(
                id=key,
                channel_id=item['creatorId'],
                title=chosen['title'],
                channel=chosen['channel'],
                upload_date=chosen['uploadDate'],
            )
            and all(
                r['creatorId'] == item['creatorId']
                and r['uploadDate'] == chosen['uploadDate']
                for r in media
            )
        )


def dispatch(session):
    from .migration_inspect import inspect, refreshed_runtime

    _validate_items(session)
    grant, request = session.grant, session.request
    action = request['action']
    plan = grant['digest']
    plan_path = session.state / ('plan-' + plan)
    pin = dict(
        target=grant['target'],
        planHash=plan,
        manifestDigest=grant['export']['sha256'],
        items=fingerprint(grant['items']),
        forwardRecoveryHash=grant['recoveryHash'],
    )
    initial = not os.path.lexists(plan_path)
    if initial:
        require(action in ('inspect', 'status', 'prepare'))
        session.guard(check_catalog=True)
    claims = _stores(session)
    if initial:
        if claims is not None:
            path = session.state / 'migration.sqlite3'
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
                require(
                    not db.execute(
                        'SELECT 1 FROM event WHERE plan=?', (plan,)
                    ).fetchone()
                )
        if action == 'inspect':
            inventory = session.evidence
            if session.reverse:
                # A lost prepare request can leave no plan or stores at all.
                # The full catalog and generations matched the original above.
                inventory = inventory | dict(runtime=refreshed_runtime(session))
            return dict(
                version=1,
                target=grant['target'],
                features=SUPERVISED,
                inventory=inventory,
            )
        if action == 'status':
            return dict(prepared=False, pending=False)
        journal(plan_path, pin)
    private_file(plan_path)
    if session.reverse:
        # MediaNest verifies the same recovery binding for a fresh rehearsal.
        # Retain the original proof and record the new grant independently.
        original = load(plan_path)['forwardRecoveryHash']
        require(SHA256.fullmatch(original))
        pin['forwardRecoveryHash'] = original
    require(claims is not None and load(plan_path) == pin)
    reversal = session.state / ('reverse-' + plan)
    if os.path.lexists(reversal):
        require(session.reverse and load(reversal) == pin)
    if session.writing:
        journal(
            session.state / ('grant-' + session.args.grant_sha256),
            dict(
                pin=pin,
                direction=grant['direction'],
                recoveryHash=grant['recoveryHash'],
                expiresAtMs=grant['expiresAtMs'],
                fence=grant['fence']['sha256'],
            ),
        )

    def approved(plan_hash, item, expiry, reverse):
        session.guard()
        require(load(plan_path) == pin)
        return (
            plan_hash == plan
            and expiry == grant['expiresAtMs']
            and reverse == session.reverse
            and item == session.items[item['uploadId']]
        )

    service = Service(
        session.state,
        grant['target'],
        SUPERVISED,
        lambda: session.evidence,
        claims,
        Adapter(session),
        approved,
    )
    if action == 'status':
        return service.status(plan, request['uploadId'])
    if action == 'inspect':
        return dict(
            version=1,
            target=grant['target'],
            features=SUPERVISED,
            inventory=inspect(session, service),
        )
    if action == 'lockUndo':
        require('prepare' in service.events(request['item']))
        journal(reversal, pin)
    record = dict(
        version=1,
        planHash=plan,
        action=action,
        uploadId=request['item']['uploadId'],
        grantDigest=session.args.grant_sha256,
        requestDigest=session.args.sha256,
    )
    key = fingerprint(record)
    journal(session.state / ('request-' + key), record)
    result = service.execute(request)
    session.guard()
    journal(
        session.state / ('receipt-' + key),
        record | dict(receiptDigest=fingerprint(result)),
    )
    return result
