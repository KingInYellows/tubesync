"""One private, supervised TubeSync migration request. No installed HTTP route."""

import argparse
from contextlib import contextmanager
import fcntl
import json
import os
import re
from pathlib import Path
import time

from .migration_custody import CONTROL, DEPOT, _directory
from .migration_export import SHA256, _read_export, read, verify_fence
from .migration_runtime import HOLDS, check, identity, source_file, window
from .migration_walk import InventoryHold, relative


def _request(path, sha):
    return read(path, sha, maximum=16 * 1024**2)


def _mount(path):
    """st_dev equality alone does not permit rename across separate bind mounts."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        text = Path(f'/proc/self/fdinfo/{fd}').read_text()
        return int(
            next(
                line for line in text.splitlines() if line.startswith('mnt_id:')
            ).split()[1]
        )
    finally:
        os.close(fd)


def _readonly(path):
    return bool(os.statvfs(path).f_flag & os.ST_RDONLY)


def _integer(value):
    return type(value) is int and 0 < value < 2**53


def _approve(grant, request):
    check(
        set(grant)
        == {
            'version',
            'direction',
            'target',
            'digest',
            'items',
            'maxUploads',
            'maxBytes',
            'startsAtMs',
            'expiresAtMs',
            'recoveryHash',
            'export',
            'fence',
            'state',
            'backup',
            'custody',
            'reserveBytes',
            'hashBytesPerSecond',
        }
        and grant['direction'] in ('apply', 'undo')
        and _integer(grant['version'])
        and grant['version'] == 1
        and _integer(request['version'])
        and request['version'] == 1
        and SHA256.fullmatch(grant['recoveryHash'])
        and SHA256.fullmatch(grant['digest'])
        and request['planHash'] == grant['digest']
        and request['target'] == grant['target'],
        'unapproved-grant',
    )
    check(
        all(
            _integer(grant[k])
            for k in (
                'maxUploads',
                'maxBytes',
                'startsAtMs',
                'expiresAtMs',
                'reserveBytes',
                'hashBytesPerSecond',
            )
        )
        and set(grant['export']) == {'directory', 'sha256'}
        and set(grant['fence']) == {'path', 'sha256'}
        and isinstance(grant['items'], list)
        and 0 < len(grant['items']) <= grant['maxUploads'] <= 100,
        'invalid-limits',
    )
    window(grant)
    items = {}
    total = 0
    for item in grant['items']:
        upload = item['uploadId']
        check(
            re.fullmatch(r'[a-zA-Z0-9_-]{11}', upload)
            and upload not in items
            and set(item)
            == {
                'uploadId',
                'creatorId',
                'selected',
                'destination',
                'originals',
                'occurrences',
                'metadata',
                'priorHash',
            }
            and relative(item['destination'])
            and item['destination'].startswith('video/')
            and all(
                relative(row['relativePath'])
                and row['relativePath'].startswith('video/')
                and _integer(row['sizeBytes'])
                for row in item['originals']
            ),
            'item-scope',
        )
        items[upload] = item
        total += sum(row['sizeBytes'] for row in item['originals'])
    check(0 < total <= grant['maxBytes'], 'batch-cap')
    base = {'version', 'action', 'target', 'planHash'}
    action = request['action']
    if action == 'inspect':
        check(set(request) == base, 'inspect-scope')
    elif action == 'status':
        check(
            set(request) == base | {'uploadId'} and request['uploadId'] in items,
            'status-scope',
        )
    else:
        steps = (
            ('prepare', 'stage', 'adopt', 'verify', 'release')
            if grant['direction'] == 'apply'
            else ('lockUndo', 'undo', 'verifyUndo', 'finishUndo')
        )
        check(
            set(request) == base | {'expiresAtMs', 'item'}
            and action in steps
            and _integer(request['expiresAtMs'])
            and request['expiresAtMs'] == grant['expiresAtMs']
            and json.dumps(items[request['item']['uploadId']], sort_keys=True)
            == json.dumps(request['item'], sort_keys=True),
            'unapproved-action',
        )
    return items


class Session:
    """An operator-provisioned grant is independent of the client request."""

    def __init__(self, args):
        self.args = args
        self.writer = False
        self.grant = grant = _request(args.grant, args.grant_sha256)
        self.request = _request(args.request, args.sha256)
        self.items = _approve(grant, self.request)
        self.recover = getattr(args, 'recover_bootstrap', None)
        if self.recover is not None:
            check(
                self.request['action'] == 'inspect' and SHA256.fullmatch(self.recover),
                'bootstrap-scope',
            )
        self.reverse = grant['direction'] == 'undo'
        self.writing = self.request['action'] not in ('inspect', 'status')
        self.deadline = time.monotonic() + grant['expiresAtMs'] / 1000 - time.time()
        self.evidence = _read_export(
            grant['export']['directory'],
            grant['export']['sha256'],
            fenced=True,
            archive=self.reverse,
        )
        self.runtime = state = self.evidence['runtime']
        check(
            self.evidence['ownerModel'] is True
            and state['target'] == grant['target']
            and not self.evidence['jobs']
            and SHA256.fullmatch(state['probeVersion'])
            and all(os.getenv(k) == v for k, v in HOLDS.items()),
            'unsealed-runtime',
        )
        self.root, self.config = Path(state['downloadRoot']), Path(state['configRoot'])
        self.config_identity = identity(self.config.stat())
        self.control = self.config / CONTROL
        self.custody = self.root / DEPOT
        self.state = Path(grant['state']['directory'])
        self.backup = Path(grant['backup']['directory'])
        self.fence = self._fence()
        if self.reverse:
            # Only the reverse action set is reachable. The private ledger must
            # also bind this exact original manifest before any operation.
            state.update({k: grant[k] for k in ('startsAtMs', 'expiresAtMs')})
        else:
            check(
                state['fenceDigest'] == grant['fence']['sha256']
                and state['startsAtMs'] <= grant['startsAtMs']
                and grant['expiresAtMs'] <= state['expiresAtMs'],
                'outside-export',
            )
        roots = [
            self.root,
            self.config,
            self.state,
            self.backup,
            Path(grant['export']['directory']),
        ]
        for path in roots:
            check(
                path.resolve(strict=True) == path
                and path.is_dir()
                and sum(path.is_relative_to(p) for p in roots) == 1,
                'overlap',
            )
        check(
            len({(p.stat().st_dev, p.stat().st_ino) for p in roots}) == len(roots),
            'aliased-root',
        )
        for path in (args.grant, args.request, Path(grant['fence']['path'])):
            check(not any(path.is_relative_to(p) for p in roots), 'unsafe-control')
        self.storage()

    def _fence(self):
        spec = self.grant['fence']
        observation = _request(Path(spec['path']), spec['sha256'])
        check(
            set(observation)
            == {
                'version',
                'target',
                'host',
                'observationDigest',
                'writersStopped',
                'scansHeld',
                'cleanupHeld',
                'scannerRoots',
                'startsAtMs',
                'expiresAtMs',
            }
            and _integer(observation['version'])
            and observation['version'] == 1
            and observation['target'] == self.grant['target']
            and isinstance(observation['host'], str)
            and observation['host'].strip()
            and SHA256.fullmatch(observation['observationDigest'])
            and observation['scannerRoots'] == [str(self.root / 'video')]
            and all(
                observation[k] is True
                for k in ('writersStopped', 'scansHeld', 'cleanupHeld')
            )
            and _integer(observation['startsAtMs'])
            and _integer(observation['expiresAtMs'])
            and observation['startsAtMs'] <= self.grant['startsAtMs']
            and self.grant['expiresAtMs'] <= observation['expiresAtMs'],
            'writer-stop',
        )
        window(observation)
        return observation

    def budget(self):
        window(self.grant)
        check(time.monotonic() < self.deadline, 'expired')
        for path in (self.state, self.backup, self.custody, self.config):
            space = os.statvfs(path)
            check(
                space.f_bavail * space.f_frsize >= self.grant['reserveBytes'],
                'capacity',
            )

    def storage(self):
        for key, path in [
            ('state', self.state),
            ('backup', self.backup),
            ('custody', self.custody),
        ]:
            spec = self.grant[key]
            check(
                set(spec) == {'directory', 'identity'}
                and str(path) == spec['directory']
                and _directory(path) == spec['identity'],
                'store-changed',
            )
        video = self.root / 'video'
        database = self.config / 'db.sqlite3'
        check(
            self.config.resolve(strict=True) == self.config
            and identity(self.config.stat()) == self.config_identity
            and video.resolve(strict=True) == video
            and self.runtime['mounts']['video'] == identity(video.stat())
            and self.runtime['mounts']['.'] == identity(self.root.stat())
            and self.runtime['database'] == identity(source_file(database))
            and _mount(self.custody) == _mount(video) == _mount(self.root)
            and _readonly(self.config / 'tasks'),
            'store-changed',
        )
        for suffix in ('-wal', '-shm', '-journal'):
            path = Path(f'{database}{suffix}')
            if os.path.lexists(path):
                info = source_file(path)
                if suffix == '-journal' and info.st_size:
                    from django.db import connection

                    check(self.writer and connection.in_atomic_block, 'journal-pending')
        self.budget()

    def guard(self, **scope):
        args = self.args
        self.storage()
        check(
            _request(args.grant, args.grant_sha256) == self.grant
            and _request(args.request, args.sha256) == self.request
            and self._fence() == self.fence,
            'authority-changed',
        )
        spec = self.grant['export']
        read(Path(spec['directory']) / 'manifest.json', spec['sha256'])
        verify_fence(self.evidence, **scope)
        self.budget()


@contextmanager
def _exclusive(path, expected):
    lock = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        check(identity(os.fstat(lock)) == expected, 'store-changed')
        yield
    finally:
        os.close(lock)


def run(args):
    session = Session(args)
    # Both roots participate even before a controller ledger exists. A dead
    # process releases its locks. Timeouts never transfer their ownership.
    with (
        _exclusive(session.config, session.config_identity),
        _exclusive(session.state, session.grant['state']['identity']),
    ):
        from .migration_observation import _bootstrap

        _bootstrap(session.runtime, operator=True)
        from .migration_effects import dispatch

        session.guard()
        result = dispatch(session)
        session.guard()
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--request', type=Path, required=True)
    parser.add_argument('--sha256', required=True)
    parser.add_argument('--grant', type=Path, required=True)
    parser.add_argument('--grant-sha256', required=True)
    parser.add_argument('--recover-bootstrap', metavar='APPROVED_INTENT_SHA256')
    args = parser.parse_args()
    os.umask(0o077)
    try:
        print(
            json.dumps(run(args), sort_keys=True, ensure_ascii=False, allow_nan=False)
        )
    except InventoryHold as error:
        reason = str(error)
        if not re.fullmatch(r'[a-z-]{1,48}', reason):
            reason = 'evidence-unavailable'
        raise SystemExit(f'Migration held ({reason})') from None
    except Exception:  # noqa: BLE001 - no paths, media metadata, DB or grant details on stderr
        raise SystemExit('Migration held') from None


if __name__ == '__main__':
    main()
