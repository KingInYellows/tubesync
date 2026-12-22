"""Offline exact-record Plex isolation. No client calls or credentials in receipts."""

import hashlib
import json
import os

from django.conf import settings
from django.core.management.base import CommandError
from django.db import DEFAULT_DB_ALIAS, connection, router, transaction
from django.utils import timezone

from sync.choices import MediaServerType, Val
from sync.models import MediaServer

from . import config
from .models import PlexRegistrationArchive
from .runtime_checks import check_stopped


PLEX = Val(MediaServerType.PLEX)
FIELDS = {'id', 'server_type', 'host', 'port', 'use_https', 'verify_https', 'options'}


def _require(condition, message):
    if not condition:
        raise CommandError(message)


def _preconditions():
    _require(
        not settings.DEBUG and not connection.force_debug_cursor,
        'Disable debugging and SQL tracing before accessing registration records.',
    )
    for key, value in (
        ('MEDIANEST_WORKERS_HELD', 'true'),
        ('MEDIANEST_CLEANUP_HOLD', 'true'),
        ('MEDIANEST_PLEX_SCAN_HOLD', 'true'),
        ('MEDIANEST_BRIDGE_READ_ONLY', 'true'),
        ('MEDIANEST_BRIDGE_YOUTUBE_PROBE_ENABLED', 'false'),
    ):
        _require(os.getenv(key) == value, f'Require {key}={value}.')
    _require(config.is_read_only(), 'Bridge writes must be disabled.')
    _require(
        connection.features.supports_transactions
        and all(
            router.db_for_read(model) == router.db_for_write(model) == DEFAULT_DB_ALIAS
            for model in (MediaServer, PlexRegistrationArchive)
        ),
        'Both models must share one transactional database.',
    )
    _require(
        {field.attname for field in MediaServer._meta.concrete_fields} == FIELDS
        and not MediaServer._meta.related_objects,
        'Unexpected registration schema.',
    )


def _identity(record):
    _require(
        isinstance(record, dict)
        and set(record) == FIELDS
        and record['server_type'] == PLEX
        and type(record['id']) is int
        and record['id'] > 0,
        'Malformed Plex registration.',
    )
    # Options stay in this DB. Bind every field, including the original PK.
    encoded = json.dumps(
        record, sort_keys=True, separators=(',', ':'), allow_nan=False
    ).encode()
    return {
        'serverId': record['id'],
        'fingerprint': hashlib.sha256(encoded).hexdigest(),
    }


def _archive_status(row):
    if row is None:
        return None
    identity = _identity(row.registration)
    _require(
        identity == {'serverId': row.server_id, 'fingerprint': row.fingerprint},
        'Archive verification failed.',
    )
    return {
        **identity,
        'operationId': str(row.pk),
        'state': 'isolated' if row.active_slot is not None else 'restored',
        'restoreId': str(row.restore_id) if row.restore_id else None,
    }


def _status(operation_id):
    active = MediaServer.objects.filter(server_type=PLEX)
    count = active.count()
    archives = PlexRegistrationArchive.objects
    if operation_id:
        archive = archives.filter(pk=operation_id).first()
        _require(archive is not None, 'Isolation operation not found.')
    else:
        archive = archives.filter(active_slot=1).first()
    return {
        'registeredPlexServers': count,
        'current': _identity(active.values().get()) if count == 1 else None,
        'archive': _archive_status(archive),
    }


def _check_window(expires):
    _require(
        expires is not None and timezone.is_aware(expires) and timezone.now() < expires,
        'A future, timezone-aware approval expiry is required.',
    )


def _isolate(records, archive, operation_id, target):
    if archive is not None:
        _require(
            archive.active_slot == 1 and not records, 'Isolation is no longer current.'
        )
        return
    _require(
        len(records) == 1 and _identity(records[0]) == target,
        'Expected one matching Plex registration.',
    )
    _require(
        not PlexRegistrationArchive.objects.filter(active_slot=1).exists(),
        'Another isolation is still active.',
    )
    archived = PlexRegistrationArchive.objects.create(
        operation_id=operation_id,
        server_id=target['serverId'],
        fingerprint=target['fingerprint'],
        registration=records[0],
    )
    archived.refresh_from_db()
    _archive_status(archived)
    # The archive and removal from the active registry commit together.
    # A cascade or a missing row invalidates the entire transaction.
    count, removed = MediaServer.objects.filter(
        pk=archived.server_id, server_type=PLEX
    ).delete()
    _require(
        count == 1 and removed == {MediaServer._meta.label: 1},
        'Unexpected active registry change.',
    )


def _restore(records, archive, restore_id, target):
    _require(archive is not None, 'Isolation operation not found.')
    if archive.active_slot is None:
        _require(
            archive.restore_id == restore_id
            and len(records) == 1
            and _identity(records[0]) == target,
            'Restoration is no longer current.',
        )
        return
    _require(not records, 'An active Plex registration already exists.')
    record = archive.registration
    registry = MediaServer.objects.select_for_update()
    _require(
        not registry.filter(pk=record['id']).exists()
        and not registry.filter(host=record['host'], port=record['port']).exists(),
        'The original registration slot is occupied.',
    )
    # Explicit insertion preserves the original PK and cannot overwrite an
    # intervening server. Do not call validate() or update(), which use HTTP.
    MediaServer.objects.create(**record)
    archive.restore_id = restore_id
    archive.restored_at = timezone.now()
    archive.active_slot = None
    archive.save(update_fields=['restore_id', 'restored_at', 'active_slot'])


@transaction.atomic(durable=True)
def run(
    *,
    action,
    operation_id=None,
    server_id=None,
    fingerprint=None,
    restore_id=None,
    expires=None,
    writers_drained=False,
    execute=False,
):
    _preconditions()
    if action == 'status':
        _require(
            not execute
            and not writers_drained
            and all(
                value is None for value in (restore_id, server_id, fingerprint, expires)
            ),
            'Status accepts only the optional isolation operation ID.',
        )
        return _status(operation_id)

    _require(
        action in ('isolate', 'restore')
        and execute
        and writers_drained
        and operation_id
        and operation_id.int
        and server_id
        and server_id > 0
        and fingerprint,
        'Specify the operation, server ID, fingerprint and explicit execution attestations.',
    )
    _require(
        (action == 'isolate' and restore_id is None)
        or (
            action == 'restore'
            and restore_id
            and restore_id.int
            and restore_id != operation_id
        ),
        'Restoration requires its own distinct ID.',
    )
    _check_window(expires)
    check_stopped()
    target = {'serverId': server_id, 'fingerprint': fingerprint}
    records = list(
        MediaServer.objects.select_for_update()
        .filter(server_type=PLEX)
        .order_by('pk')
        .values()[:2]
    )
    archive = (
        PlexRegistrationArchive.objects.select_for_update()
        .filter(pk=operation_id)
        .first()
    )
    if archive is not None:
        _archive_status(archive)
        _require(_identity(archive.registration) == target, 'Archive target changed.')
    _check_window(expires)
    if action == 'isolate':
        _isolate(records, archive, operation_id, target)
    else:
        _restore(records, archive, restore_id, target)
    result = _status(operation_id)
    isolated = action == 'isolate'
    _require(
        result['registeredPlexServers'] == (0 if isolated else 1)
        and result['current'] == (None if isolated else target)
        and result['archive']['state'] == ('isolated' if isolated else 'restored')
        and result['archive']['restoreId'] == (None if isolated else str(restore_id)),
        'Unexpected final registry or archive state.',
    )
    check_stopped()
    _check_window(expires)
    return result
