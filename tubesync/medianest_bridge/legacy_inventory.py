"""Read-only legacy evidence for a frozen download root (MED-1052).

Only the explicit offline builder enumerates the library. The worker opens
a sealed, disposable index under CONFIG_BASE_DIR read-only. No owner, Media,
source or library file is created or changed by either operation.
"""

import json
import os
import re
import sqlite3
import stat
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from itertools import chain
from pathlib import Path
from xml.etree import ElementTree

from django.conf import settings
from django.db import DatabaseError
from django.db.models import F, Q

from django_huey import get_queue

from sync.choices import TaskQueue, Val

from . import migration_custody as custody
from .models import VideoFileRemoval
from .retention import retain_record, retire_receipt, workspace
from .videolist import VIDEO_ID_PATTERN

MAX_REFERENCES = 32
VIDEO = {'.mkv', '.webm', '.mp4', '.m4v', '.mov', '.avi', '.flv', '.ts', '.mpeg'}
NON_VIDEO = {
    '.jpg',
    '.jpeg',
    '.png',
    '.webp',
    '.gif',
    '.json',
    '.xml',
    '.vtt',
    '.srt',
    '.ass',
    '.ttml',
    '.json3',
    '.srv1',
    '.srv2',
    '.srv3',
    '.m4a',
    '.ogg',
    '.opus',
    '.mp3',
    '.flac',
    '.wav',
    '.aac',
}
WRITERS = ('download_media_file', 'upgrade_media')


@dataclass(frozen=True)
class LegacyEvidence:
    outcome: str
    reason: str | None = None
    paths: tuple[str, ...] = ()
    size_bytes: int | None = None


class InventoryHold(ValueError):
    """A stable reason for withholding permission to start a transfer."""


def _files(dataset):
    if not isinstance(dataset, str) or not dataset.strip() or len(dataset) > 100:
        raise InventoryHold('INVALID_DATASET')
    base = Path(settings.CONFIG_BASE_DIR).resolve(strict=True)
    if base.is_relative_to(Path(settings.DOWNLOAD_ROOT).resolve()):
        raise InventoryHold('LEGACY_INVENTORY_LOCATION')
    index = base / f'legacy-v1-{sha256(dataset.encode()).hexdigest()}.sqlite3'
    return index, index.with_suffix('.ready')


def _mount():
    root = Path(settings.DOWNLOAD_ROOT).absolute()
    try:
        custody.pin(root, settings.CONFIG_BASE_DIR)
    except (ValueError, TypeError, KeyError) as error:
        raise InventoryHold('LEGACY_CUSTODY_UNVERIFIED') from error
    dirs = [root]
    if settings.SOURCE_DOWNLOAD_DIRECTORY_PREFIX:
        video = root / settings.DOWNLOAD_VIDEO_DIR
        if video.parent != root:
            raise InventoryHold('LEGACY_MOUNT_UNAVAILABLE')
        dirs.append(video)
    identities = []
    for path in dirs:
        if path.resolve(strict=True) != path or not path.is_dir():
            raise InventoryHold('LEGACY_MOUNT_UNAVAILABLE')
        info = path.stat()
        identities.append([str(path), info.st_dev, info.st_ino])
    return identities


def _fingerprint(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or not info.st_size:
        raise InventoryHold('LEGACY_PATH_CHANGED')
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _attest_drain():
    from common.models import TaskHistory

    # Protection disables legacy removal replay. A committed manifest can
    # outlive every worker without the file cleanup having been verified.
    if VideoFileRemoval.objects.filter(completed=False).exists():
        raise InventoryHold('LEGACY_REMOVALS_PENDING')

    # A queue scan alone cannot see workers which have already picked up
    # a job. Require operator drain *and* reject outstanding history rows.
    pending = TaskHistory.objects.filter(
        Q(start_at__isnull=True) | Q(start_at=F('end_at')),
        name__in=[f'sync.tasks.{name}' for name in WRITERS],
    ).exclude(verbose_name__startswith='[revoked] ')
    queue = get_queue(Val(TaskQueue.LIMIT))
    if pending.exists() or any(
        task.name in WRITERS and not queue.is_revoked(task, peek=True)
        for task in chain(queue.pending(), queue.scheduled())
    ):
        raise InventoryHold('LEGACY_WRITERS_PENDING')


def _media_rows():
    from sync.models import Media

    return Media.objects.filter(
        Q(downloaded=True)
        | Q(media_file__gt='')
        | Q(download_date__isnull=False)
        | Q(downloaded_filesize__gt=0)
    ).values_list('key', 'media_file', 'downloaded', 'downloaded_filesize')


def _read_nfo(path):
    if _fingerprint(path)[2] > 1024 * 1024:
        raise InventoryHold('LEGACY_INVENTORY_INCOMPLETE')
    xml = path.read_bytes()
    if b'<!DOCTYPE' in xml.upper() or b'\0' in xml:
        raise InventoryHold('LEGACY_INVENTORY_INCOMPLETE')
    details = ElementTree.fromstring(xml)
    if details.tag != 'episodedetails':
        raise InventoryHold('LEGACY_INVENTORY_INCOMPLETE')
    ids = {n.text for n in details.findall("uniqueid[@type='youtube']")}
    if details.findtext('id'):
        ids.add(details.findtext('id'))
    if not ids or not all(VIDEO_ID_PATTERN.fullmatch(key or '') for key in ids):
        raise InventoryHold('LEGACY_INVENTORY_INCOMPLETE')
    return ids


def _hold(db, ids):
    if not ids:
        # An unidentified file could be any upload. No negative lookups.
        raise InventoryHold('LEGACY_INVENTORY_INCOMPLETE')
    db.executemany('INSERT OR IGNORE INTO held VALUES (?)', ((key,) for key in ids))


def _sidecar(path):
    # Resolve the same bounded set on inventory and on every recheck.
    # Keep the stem case-sensitive, including the upload ID.
    matches = []
    for suffix in ('.nfo', '.Nfo', '.nFo', '.nfO', '.NFo', '.NfO', '.nFO', '.NFO'):
        candidate = path.with_suffix(suffix)
        try:
            candidate.lstat()
        except FileNotFoundError:
            continue
        if candidate.is_symlink():
            raise InventoryHold('LEGACY_PATH_CHANGED')
        matches.append(candidate)
    if len(matches) > 1:
        raise InventoryHold('LEGACY_INVENTORY_INCOMPLETE')
    return matches[0] if matches else path.with_suffix('.nfo')


def _record(db, root, path):
    relative = path.relative_to(root).as_posix()
    rows = db.execute(
        'SELECT upload, size FROM media WHERE path=?', (relative,)
    ).fetchall()
    row_ids = {row[0] for row in rows}
    suffix = re.search(r'\[([a-zA-Z0-9_-]{11})\]\Z', path.stem)
    name_ids = {suffix[1]} if suffix else set()
    nfo = _sidecar(path)
    nfo_ids = _read_nfo(nfo) if nfo.exists() else set()
    ids = row_ids | name_ids | nfo_ids
    file = _fingerprint(path)
    # Require two agreeing signals. A retained video without a row needs
    # both an episode NFO and the bracketed ID. Never infer from a title.
    if (
        len(ids) != 1
        or sum(bool(group) for group in (row_ids, name_ids, nfo_ids)) < 2
        or any(size is not None and size != file[2] for _, size in rows)
        or any(re.fullmatch(r'creator-UC[\w-]{22}', part) for part in path.parts)
        or '.medianest-trash' in path.parts
    ):
        return _hold(db, ids)
    stamp = json.dumps([file, _fingerprint(nfo) if nfo_ids else None])
    db.execute('INSERT INTO evidence VALUES (?, ?, ?)', (ids.pop(), relative, stamp))


def _raise(error):
    raise error


def _index(db, root):
    db.executescript("""
        CREATE TEMP TABLE media (path TEXT, upload TEXT, size INTEGER);
        CREATE INDEX temp.by_path ON media(path);
        CREATE TABLE evidence (
            upload TEXT, path TEXT, stamp TEXT, PRIMARY KEY(upload, path)
        );
        CREATE TABLE held (upload TEXT PRIMARY KEY);
    """)
    for key, path, downloaded, size in _media_rows().iterator():
        if not VIDEO_ID_PATTERN.fullmatch(key):
            raise InventoryHold('LEGACY_INVENTORY_INCOMPLETE')
        if not path or not downloaded or Path(path).suffix.lower() not in VIDEO:
            _hold(db, {key})
        else:
            db.execute('INSERT INTO media VALUES (?, ?, ?)', (path, key, size))

    # The container's legacy yt-dlp setup leaves an empty cache/.ignore.
    # Keep inspecting the entire directory, including interrupted transfers.
    cache = root / 'cache'
    temp = getattr(settings, 'YOUTUBE_DL_TEMPDIR', None)
    configured_cache = bool(temp) and Path(temp) == cache
    try:
        protected = custody.catalog(root, settings.CONFIG_BASE_DIR)
    except (ValueError, TypeError, KeyError) as error:
        raise InventoryHold('LEGACY_CUSTODY_UNVERIFIED') from error
    remaining = dict(protected)
    for directory, dirs, files in root.walk(on_error=_raise):
        if directory == cache and '.ignore' in dirs:
            raise InventoryHold('LEGACY_INVENTORY_INCOMPLETE')
        if directory == root and '.medianest-staging' in dirs:
            # Reserved for fenced managed transfers only. Legacy writers
            # must be drained before introducing this private directory.
            dirs.remove('.medianest-staging')
        video_stems = {
            Path(name).stem for name in files if Path(name).suffix.lower() in VIDEO
        }
        for name in files:
            path = directory / name
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode):
                raise InventoryHold('LEGACY_INVENTORY_INCOMPLETE')
            if path.is_relative_to(root / custody.DEPOT):
                if remaining.pop(
                    str(path.relative_to(root)), None
                ) != custody._generation(info):
                    raise InventoryHold('LEGACY_CUSTODY_UNVERIFIED')
                continue
            if (
                configured_cache
                and directory == cache
                and name == '.ignore'
                and info.st_size == 0
                and info.st_nlink == 1
            ):
                continue
            ext = path.suffix.lower()
            if ext in VIDEO:
                _record(db, root, path)
            elif ext == '.nfo':
                if name != 'tvshow.nfo' and path.stem not in video_stems:
                    _hold(db, _read_nfo(path))
            elif ext not in NON_VIDEO and name not in ('.plexignore', '.DS_Store'):
                # Includes unfinished .part files and unknown containers.
                raise InventoryHold('LEGACY_INVENTORY_INCOMPLETE')

    if remaining or protected != custody.catalog(root, settings.CONFIG_BASE_DIR):
        raise InventoryHold('LEGACY_CUSTODY_UNVERIFIED')
    db.execute("""
        INSERT OR IGNORE INTO held SELECT upload FROM media m
        WHERE NOT EXISTS (
            SELECT 1 FROM evidence e WHERE e.upload=m.upload AND e.path=m.path
        )
    """)


def build_inventory(*, dataset='default', drained=False):
    """Offline only. Invalidate the prior receipt even on an interrupted rebuild."""
    index, ready = _files(dataset)
    retire_receipt(ready)
    if drained is not True:
        raise InventoryHold('LEGACY_DRAIN_REQUIRED')
    _attest_drain()
    mount = _mount()
    with workspace(index.parent, '.medianest-seal-') as tmp:
        staged = Path(tmp) / index.name
        with closing(sqlite3.connect(staged)) as db, db:
            _index(db, Path(mount[0][0]))
        _attest_drain()
        if _mount() != mount:
            raise InventoryHold('LEGACY_MOUNT_UNAVAILABLE')
        retain_record(index)
        os.replace(staged, index)
        marker = Path(tmp) / ready.name
        marker.write_text(json.dumps([mount, _fingerprint(index)]), encoding='utf-8')
        os.replace(marker, ready)


def _lookup(index, root, upload_id):
    with closing(sqlite3.connect(f'{index.as_uri()}?mode=ro', uri=True)) as db:
        if db.execute('SELECT 1 FROM held WHERE upload=?', (upload_id,)).fetchone():
            raise InventoryHold('LEGACY_UNVERIFIED')
        rows = db.execute(
            'SELECT path, stamp FROM evidence WHERE upload=? LIMIT ?',
            (upload_id, MAX_REFERENCES + 1),
        ).fetchall()
    current = _media_rows().filter(key=upload_id)[: MAX_REFERENCES + 1]
    return _verify_references(root, upload_id, rows, current)


def _verify_references(root, upload_id, rows, current):
    if len(rows) > MAX_REFERENCES:
        raise InventoryHold('LEGACY_TOO_MANY_REFERENCES')
    references = {}
    for relative, stamp in rows:
        path = root / relative
        if not path.is_relative_to(root) or path.resolve(strict=True) != path:
            raise InventoryHold('LEGACY_PATH_CHANGED')
        file = _fingerprint(path)
        nfo = _sidecar(path)
        if json.dumps([file, _fingerprint(nfo) if nfo.exists() else None]) != stamp:
            raise InventoryHold('LEGACY_PATH_CHANGED')
        references[relative] = file[2]

    # Even if an incompatible writer unexpectedly left a DB receipt after
    # the drain, never take an empty inventory result as permission.
    for i, (key, path, downloaded, size) in enumerate(current):
        if i >= MAX_REFERENCES:
            raise InventoryHold('LEGACY_TOO_MANY_REFERENCES')
        if key == upload_id and (
            not downloaded
            or path not in references
            or (size is not None and size != references[path])
        ):
            raise InventoryHold('LEGACY_UNVERIFIED')
    if references:
        size = next(iter(references.values())) if len(references) == 1 else None
        return LegacyEvidence('legacy', paths=tuple(references), size_bytes=size)
    return LegacyEvidence('new')


def _receipt(dataset):
    index, ready = _files(dataset)
    receipt = ready.read_bytes()
    mount, expected = json.loads(receipt)
    if _mount() != mount:
        raise InventoryHold('LEGACY_MOUNT_UNAVAILABLE')
    if _fingerprint(index) != expected:
        raise InventoryHold('LEGACY_INVENTORY_INCOMPLETE')
    return index, receipt


def inventory_ready(dataset='default'):
    try:
        _receipt(dataset)
        return True
    except (OSError, ValueError, RuntimeError, TypeError):
        return False


def check_legacy(*, upload_id, dataset='default'):
    """Return every verified path or a retryable hold, never choose a winner."""
    try:
        if not isinstance(upload_id, str) or not VIDEO_ID_PATTERN.fullmatch(upload_id):
            raise InventoryHold('INVALID_UPLOAD_ID')
        index, receipt = _receipt(dataset)
        evidence = _lookup(index, Path(settings.DOWNLOAD_ROOT).absolute(), upload_id)
        if _receipt(dataset)[1] != receipt:
            raise InventoryHold('LEGACY_INVENTORY_INCOMPLETE')
        return evidence
    except InventoryHold as error:
        return LegacyEvidence('held', str(error))
    except (OSError, ValueError, RuntimeError, TypeError, DatabaseError, sqlite3.Error):
        return LegacyEvidence('held', 'LEGACY_INVENTORY_UNAVAILABLE')


def legacy_references(keys, *, dataset='default'):
    """Display only. Verify one bounded page of legacy candidates in bulk.

    Any ambiguous, missing or stale evidence makes the total unknown.
    Writers must continue to use check_legacy immediately before a claim.
    """
    if not keys:
        return {}
    try:
        index, receipt = _receipt(dataset)
        root = Path(settings.DOWNLOAD_ROOT).absolute()
        markers = ','.join('?' for _ in keys)
        files = {}
        with closing(sqlite3.connect(f'{index.as_uri()}?mode=ro', uri=True)) as db:
            if db.execute(
                f'SELECT 1 FROM held WHERE upload IN ({markers}) LIMIT 1', tuple(keys)
            ).fetchone():
                return None
            for key, path, stamp in db.execute(
                f'SELECT upload, path, stamp FROM evidence WHERE upload IN ({markers})',
                tuple(keys),
            ):
                if key in files:
                    return None
                files[key] = (path, stamp)

        current = {}
        for row in _media_rows().filter(key__in=keys).iterator():
            rows = current.setdefault(row[0], [])
            if len(rows) >= MAX_REFERENCES or row[0] not in files:
                return None
            rows.append(row)
        verified = {
            key: _verify_references(root, key, [file], current.get(key, ()))
            for key, file in files.items()
        }
        if _receipt(dataset)[1] == receipt:
            return verified
    except (OSError, ValueError, RuntimeError, TypeError, DatabaseError, sqlite3.Error):
        pass
    return None


def pending_candidates(keys, *, dataset='default'):
    """Queue display only. The writer must still use check_legacy per claim."""
    from itertools import batched

    eligible = set(keys)
    if not eligible:
        return eligible
    try:
        index, receipt = _receipt(dataset)
        with closing(sqlite3.connect(f'{index.as_uri()}?mode=ro', uri=True)) as db:
            for batch in batched(tuple(eligible), 500):
                markers = ','.join('?' for _ in batch)
                for table in ('held', 'evidence'):
                    rows = db.execute(
                        f'SELECT upload FROM {table} WHERE upload IN ({markers})',
                        batch,
                    )
                    eligible.difference_update(row[0] for row in rows)
        if _receipt(dataset)[1] == receipt:
            return eligible
    except (OSError, ValueError, RuntimeError, TypeError, sqlite3.Error):
        return set()
    return set()
