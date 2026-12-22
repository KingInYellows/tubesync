"""Preserve private work and replaced configuration while cleanup is held."""

import os
import stat
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from uuid import uuid4

from .cleanup_hold import cleanup_held


def workspace(parent, prefix):
    """Give each attempt a private directory, including failed attempts."""
    if cleanup_held():
        return nullcontext(mkdtemp(dir=parent, prefix=prefix))
    return TemporaryDirectory(dir=parent, prefix=prefix)


def retire_receipt(path):
    """Revoke admission before archival. Any failed archive stays private."""
    if not cleanup_held():
        path.unlink(missing_ok=True)
        return
    try:
        prior = path.lstat()
    except FileNotFoundError:
        return
    # A new, private directory on the same filesystem makes rename atomic
    # without risking an overwrite. No history lookup precedes retirement.
    directory = Path(mkdtemp(dir=path.parent, prefix='.medianest-retired-'))
    retired = directory / path.name
    path.rename(retired)
    _sync_directories(directory, path.parent)
    if not os.path.samestat(prior, retired.lstat()):
        raise OSError('Inventory receipt changed')
    retain_record(retired, history_root=path.parent)


def retain_record(path, *, history_root=None):
    """Keep the prior inode before replacing or retiring a config record.

    The caller owns the corresponding source lock or exclusive offline seal.
    No copy-and-delete fallback on cross-device or permission failures.
    """
    if not cleanup_held():
        return
    try:
        prior = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISREG(prior.st_mode):
        raise OSError('Unsafe recovery record')
    history = (history_root or path.parent) / '.medianest-history'
    history.mkdir(mode=0o700, exist_ok=True)
    info = history.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise OSError('Unsafe recovery directory')
    retained = history / f'{uuid4().hex}-{path.name}'
    os.link(path, retained, follow_symlinks=False)
    if not os.path.samestat(prior, retained.lstat()):
        raise OSError('Recovery record changed')
    _sync_directories(history, history.parent)


def _sync_directories(*paths):
    for parent in paths:
        fd = os.open(parent, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def raw_metadata_directory(config, download):
    """Raw metadata may contain provider URLs. Keep it outside served roots."""
    base = Path(config).resolve(strict=True)
    if base.is_relative_to(Path(download).resolve()):
        raise OSError('Private metadata cannot be written under the download root')
    return Path(mkdtemp(dir=base, prefix='.medianest-raw-info-'))


def keep_raw_stream(directory, event):
    """Anchor completed inputs before a postprocessor can replace the name."""
    if event.get('status') != 'finished':
        return
    path = Path(event['filename'])
    if (
        path.parent != directory
        or path.resolve(strict=True) != path
        or not stat.S_ISREG(path.lstat().st_mode)
    ):
        raise OSError('Unexpected provider output path')
    # FFmpeg may replace the input during metadata embedding even when
    # keepvideo retains unmerged streams and the pre-cut copy.
    retained = directory / f'input-{uuid4().hex}{path.suffix}'
    os.link(path, retained, follow_symlinks=False)
    with retained.open('rb') as handle:
        os.fsync(handle.fileno())
    fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
