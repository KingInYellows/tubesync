"""Opt-in migration protocol. No URL or adapter is installed on a running site."""

from contextlib import closing
import fcntl
import hashlib
import json
import re
import sqlite3
import time

from django.db import DatabaseError
from django.http import JsonResponse

from .views import BridgeView

FORWARD = ('prepare', 'stage', 'adopt', 'verify', 'release')
REVERSE = ('lockUndo', 'undo', 'verifyUndo', 'finishUndo')
FEATURES = (
    'singleCopy',
    'singleCopyWrites',
    'creatorReservations',
    'generationFencing',
    'sharedReferences',
    'writerBarrier',
    'migrationV1',
)


def fingerprint(value):
    canonical = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def require(condition):
    if not condition:
        raise ValueError('migration hold')


def original(row):
    return {
        k: row[k] for k in ('relativePath', 'generation', 'kind', 'sha256', 'sizeBytes')
    } | {k: row.get(k, []) for k in ('sourceIds', 'mediaIds')}


def validate_prior(evidence, item):
    """Rejoin under the fence. Neither a filename nor a client hash grants ownership."""
    key = item['uploadId']
    require(
        evidence['version'] == 1
        and evidence['complete'] is True
        and not evidence['errors']
        and evidence['ownerModel'] is True
    )
    videos = [
        r
        for r in evidence['files']
        if r['kind'] == 'video' and r.get('uploadId') == key
    ]
    require(videos and re.fullmatch(r'[a-zA-Z0-9_-]{11}', key))
    paths = {r['relativePath'] for r in videos}
    require(item['selected'] in paths)
    require(
        all(
            r['creatorId'] == item['creatorId']
            and r['ownership'] in ('bridge', 'managed')
            and r['integrityVerified'] is True
            for r in videos
        )
    )
    require(
        len({(v['sha256'], v['tracks'], v['cut'], v['durationMs']) for v in videos})
        == 1
    )
    for video in videos:
        paths.update(video['sidecars'])
    files = [r for r in evidence['files'] if r['relativePath'] in paths]
    require(len(files) == len(paths) and not any(r['holds'] for r in files))
    require([original(r) for r in files] == item['originals'])
    media = [r for r in evidence['media'] if r['uploadId'] == key]
    require(media and all(not r['holds'] and r['bridge'] for r in media))
    require(
        item['occurrences']
        == [dict(mediaId=r['mediaId'], sourceId=r['sourceId']) for r in media]
    )
    mids = {r['mediaId'] for r in media}
    require(not any(not r['mediaId'] or r['mediaId'] in mids for r in evidence['jobs']))
    require(
        not any(
            r['uploadId'] == key or r['mediaId'] in mids
            for r in evidence['removals'] + evidence['sharedRemovals']
        )
    )
    require(
        not any(
            not r.get('uploadId') and key in r.get('candidateIds', [])
            for r in evidence['files']
        )
    )
    owners = [r for r in evidence['managed'] if r['uploadId'] == key]
    episodes = [r for r in evidence['episodes'] if r['uploadId'] == key]
    require(all(o['relativePath'] == item['destination'] for o in owners + episodes))
    bindings = [
        r
        for r in evidence['occurrences']
        if r['mediaId'] in mids or any(r['ownerId'] == o['ownerId'] for o in owners)
    ]
    require(
        fingerprint([files, media, owners, episodes, bindings]) == item['priorHash']
    )


class MigrationService:
    """Intent and receipt are separate commits. The adapter reconciles an open intent."""

    def __init__(
        self,
        directory,
        target,
        features,
        inventory,
        barrier,
        adapter,
        approved,
        clock=lambda: time.time_ns() // 1_000_000,
    ):
        self.directory = directory
        self.target = target
        self.features = features
        self.inventory = inventory
        self.barrier = barrier
        self.adapter = adapter
        self.approved = approved
        self.clock = clock

    def execute(self, body):
        require(all(self.features.get(k) is True for k in FEATURES))
        require(
            set(body)
            == {'version', 'action', 'target', 'planHash', 'expiresAtMs', 'item'}
        )
        action, plan, item = body['action'], body['planHash'], body['item']
        require(
            type(body['version']) is int
            and body['version'] == 1
            and body['target'] == self.target
            and re.fullmatch('[a-f0-9]{64}', plan)
        )
        require(action in FORWARD + REVERSE)
        expires = body['expiresAtMs']
        require(type(expires) is int and self.clock() < expires)
        require(self.approved(plan, item, expires, action in REVERSE))
        upload = item['uploadId']
        scope = fingerprint([self.target, plan, item])
        resources = sorted(
            {
                item['destination'],
                *(r['relativePath'] for r in item['originals']),
                *('source:' + r['sourceId'] for r in item['occurrences']),
                *(r['mediaId'] for r in item['occurrences']),
            }
        )
        args = (plan, upload, resources, expires)
        # Process and thread exclusion for this offline controller. Actual
        # writers share the durable barrier, including across process exits.
        with (
            (self.directory / 'migration.lock').open('a') as lock,
            closing(sqlite3.connect(self.directory / 'migration.sqlite3')) as db,
        ):
            fcntl.flock(lock, fcntl.LOCK_EX)
            db.execute(
                'CREATE TABLE IF NOT EXISTS event(plan, upload, scope, step, receipt, PRIMARY KEY(plan,upload,step))'
            )
            db.execute(
                'CREATE TABLE IF NOT EXISTS fence(scope PRIMARY KEY,token,expiry)'
            )
            steps = {}
            for prior, step, result in db.execute(
                'SELECT scope,step,receipt FROM event WHERE plan=? AND upload=? ORDER BY rowid',
                (plan, upload),
            ):
                require(prior == scope)
                steps[step] = result
            if action in FORWARD:
                require('lockUndo' not in steps)
            if steps.get(action):
                # Never replay an old success as live authority for a later phase.
                if action in ('verify', 'verifyUndo') and action == list(steps)[-1]:
                    self.barrier.check(*args)
                    require(
                        self.adapter.run(action, plan, item)
                        == json.loads(steps[action])['proof']
                    )
                return json.loads(steps[action])
            if action not in steps:
                if action in FORWARD:
                    require(all(steps.values()))
                elif action != 'lockUndo':
                    require(all(value for k, value in steps.items() if k in REVERSE))
                series = FORWARD if action in FORWARD else REVERSE
                index = series.index(action)
                if index:
                    require(series[index - 1] in steps)
                elif action == 'lockUndo':
                    require(steps.get('prepare'))
                with db:
                    db.execute(
                        'INSERT INTO event VALUES(?,?,?,?,NULL)',
                        (plan, upload, scope, action),
                    )
            proof = {}
            if action in ('prepare', 'lockUndo'):
                lease = self.barrier.acquire(*args)
                with db:
                    db.execute(
                        'INSERT OR REPLACE INTO fence VALUES(?,?,?)',
                        (scope, lease, expires),
                    )
            else:
                row = db.execute(
                    'SELECT token,expiry FROM fence WHERE scope=?', (scope,)
                ).fetchone()
                require(row and row[1] <= expires)
                lease = row[0]
                # A later explicit grant may renew an expired identical scope.
                if row[1] < expires:
                    require(row[1] <= self.clock())
                    lease = self.barrier.acquire(*args)
                    with db:
                        db.execute(
                            'UPDATE fence SET token=?,expiry=? WHERE scope=?',
                            (lease, expires, scope),
                        )
            if action in ('release', 'finishUndo'):
                self.barrier.release(plan, upload, lease)
            else:
                self.barrier.check(*args, lease)
                if action == 'prepare':
                    try:
                        evidence = self.inventory()
                        require(evidence['dataset'] == self.target['dataset'])
                        validate_prior(evidence, item)
                        proof = self.adapter.run(action, plan, item)
                    except (
                        ValueError,
                        KeyError,
                        OSError,
                        TypeError,
                        DatabaseError,
                        sqlite3.Error,
                    ):
                        # No file or owner effect has been attempted.
                        self.barrier.release(plan, upload, lease)
                        raise
                elif action != 'lockUndo':
                    if action == 'stage':
                        evidence = self.inventory()
                        require(evidence['dataset'] == self.target['dataset'])
                        validate_prior(evidence, item)
                    proof = self.adapter.run(action, plan, item)
                if action in ('verify', 'verifyUndo'):
                    generation = fingerprint([scope, action, proof])
                    self.barrier.publish(
                        plan,
                        upload,
                        lease,
                        {
                            key: generation
                            for key in [*resources, 'upload:' + upload]
                            if not key.startswith('source:')
                        },
                    )
                self.barrier.check(*args, lease)
            receipt = dict(
                version=1,
                action=action,
                planHash=plan,
                uploadId=upload,
                scope=scope,
                proof=proof,
            )
            with db:
                db.execute(
                    'UPDATE event SET receipt=? WHERE plan=? AND upload=? AND step=?',
                    (json.dumps(receipt), plan, upload, action),
                )
            return receipt


class MigrationView(BridgeView):
    service = None

    def get(self, request, **kwargs):
        if self.service is None:
            return JsonResponse({'code': 'MIGRATION_DISABLED'}, status=503)
        return JsonResponse(
            dict(
                version=1,
                target=self.service.target,
                features=self.service.features,
                inventory=self.service.inventory(),
            )
        )

    def post(self, request, **kwargs):
        if self.service is None:
            return JsonResponse({'code': 'MIGRATION_DISABLED'}, status=503)
        try:
            return JsonResponse(self.service.execute(json.loads(request.body)))
        except (
            ValueError,
            TypeError,
            KeyError,
            OSError,
            sqlite3.Error,
            AttributeError,
        ):
            return JsonResponse({'code': 'MIGRATION_HOLD'}, status=409)
