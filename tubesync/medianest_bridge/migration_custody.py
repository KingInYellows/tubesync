"""Recognize only owner-pinned, journaled non-serving migration files.

The legacy index and the bounded walk both enumerate this tree. Neither can
mistake an arbitrary hidden directory, interrupted move or stale inode for an
authorized exclusion. The operation controller also verifies the private copy.
"""

import json
import os
import re
import stat
from pathlib import Path

from .migration_walk import InventoryHold, _generation

CONTROL = '.medianest-custody-v1'
DEPOT = '.medianest-custody'
SCOPE = re.compile('[0-9a-f]{64}')
MEMBER = re.compile('(?:old|new)-[0-9a-f]{64}|partial-[0-9a-f]{32}')


def _require(condition):
    if not condition:
        raise InventoryHold('unverified-custody')


def _directory(path):
    info = path.lstat()
    _require(
        stat.S_ISDIR(info.st_mode)
        and stat.S_IMODE(info.st_mode) == 0o700
        and info.st_uid == os.geteuid()
        and path.resolve(strict=True) == path
    )
    return [str(info.st_dev), str(info.st_ino)]


def _read(path):
    from .migration_bridge import fingerprint

    info = path.lstat()
    _require(
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and info.st_uid == os.geteuid()
        and not info.st_mode & 0o077
        and info.st_size <= 4 * 1024 * 1024
    )
    digest, body = json.loads(path.read_bytes())
    _require(isinstance(body, dict) and fingerprint(body) == digest)
    return body


def pin(root, config):
    """Fast restart gate. Empty pre-provisioned directories convey no authority."""
    root, config = Path(root), Path(config)
    control, depot = config / CONTROL, root / DEPOT
    if not os.path.lexists(control):
        if os.path.lexists(depot):
            _directory(depot)
            _require(not any(depot.iterdir()))
        return None
    _directory(control)
    identity = _read(control / 'identity.json')
    root_info = root.stat()
    _require(
        identity.get('version') == 1
        and identity.get('root') == [str(root_info.st_dev), str(root_info.st_ino)]
        and identity.get('custody') == _directory(depot)
        and root_info.st_dev == depot.stat().st_dev
    )
    return identity


def members(path):
    result = {}
    identity = _directory(path)
    for member in path.iterdir():
        info = member.lstat()
        _require(
            MEMBER.fullmatch(member.name)
            and stat.S_ISREG(info.st_mode)
            and info.st_uid == os.geteuid()
            and str(info.st_dev) == identity[0]
            and len(result) < 16384
        )
        result[member.name] = _generation(info)
    return dict(directory=identity, files=result)


def catalog(root, config, *, digests=False):
    """Rejoin every scope and file with its latest immutable custody statement."""
    root, config = Path(root), Path(config)
    identity = pin(root, config)
    if identity is None:
        return {}
    depot, control = root / DEPOT, config / CONTROL
    scopes = {}
    for path in control.iterdir():
        if path.name == 'identity.json':
            continue
        if re.fullmatch('partial-[0-9a-f]{32}', path.name):
            # An interrupted private receipt can stay beside its final retry.
            # It conveys no authority over any file in the download tree.
            info = path.lstat()
            _require(
                stat.S_ISREG(info.st_mode)
                and info.st_nlink == 1
                and info.st_uid == os.geteuid()
                and not info.st_mode & 0o077
            )
            continue
        key, dot, phase = path.name.partition('.')
        _require(dot and SCOPE.fullmatch(key) and phase in ('apply', 'undo'))
        if phase == 'undo' or key not in scopes:
            scopes[key] = path
    actual = {}
    for path in depot.iterdir():
        _require(path.name in scopes)
        entry = _read(scopes.pop(path.name))
        _require(
            entry.get('scope') == path.name and entry.get('members') == members(path)
        )
        for name, stamp in entry['members']['files'].items():
            sha = entry['digests'][name]
            _require(SCOPE.fullmatch(sha))
            actual[str((path / name).relative_to(root))] = (
                (stamp, sha) if digests else stamp
            )
    _require(not scopes and pin(root, config) == identity)
    return actual


def classify(root, files):
    """Never drop protected media or disclose it as a serving candidate."""
    from django.conf import settings

    if root != Path(settings.DOWNLOAD_ROOT):
        return
    expected = catalog(root, settings.CONFIG_BASE_DIR)
    for row in files:
        name = row['relativePath']
        if name.startswith(DEPOT + '/'):
            _require(expected.pop(name, None) == row['generation'])
            row.update(kind='custody', holds=[])
    _require(not expected)
