"""Non-overwriting publication, restartable from a durable staging manifest."""

import ctypes
import errno
import hashlib
import json
import os
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from django.conf import settings
from PIL import Image

from .cleanup_hold import cleanup_held
from .ownership import OwnershipHold


def local(relative):
    root = Path(settings.DOWNLOAD_ROOT).resolve(strict=True)
    target = root / relative
    if (
        target == root
        or not target.is_relative_to(root)
        or target.resolve() != target
        or Path(relative).is_absolute()
    ):
        raise OwnershipHold('UNSAFE_PATH')
    return target


def require_publication_mount(stage, relative):
    # Stage outside the Plex library. os.link cannot publish across devices
    # or bind mounts, even on some filesystems with the same st_dev.
    directory = local(relative).parent
    while not directory.exists():
        directory = directory.parent
    if stage.stat().st_dev != directory.stat().st_dev:
        raise OwnershipHold('PUBLICATION_MOUNT_MISMATCH')
    # An empty hidden probe is never media, even on a cold restart.
    probe = directory / f'.medianest-probe-{uuid4().hex}.json'
    with NamedTemporaryFile(dir=stage) as empty:
        try:
            os.link(empty.name, probe)
        except OSError as error:
            if error.errno == errno.EXDEV:
                raise OwnershipHold('PUBLICATION_MOUNT_MISMATCH') from error
            raise
        probe.unlink()


def identity(path):
    if path.is_symlink() or not path.is_file():
        raise OwnershipHold('FILE_MISSING')
    stat = path.stat()
    return dict(
        size=stat.st_size, mtime_ns=stat.st_mtime_ns, dev=stat.st_dev, ino=stat.st_ino
    )


def proof(path):
    info = identity(path)
    if not info['size']:
        raise OwnershipHold('EMPTY_FILE')
    with path.open('rb') as handle:
        digest = hashlib.file_digest(handle, 'sha256').hexdigest()
        os.fsync(handle.fileno())
    if identity(path) != info:
        raise OwnershipHold('FILE_CHANGED')
    return dict(info, sha256=digest)


def stage_caption(path, content):
    """Install a complete private caption with a single no-replace rename."""
    # As in migration storage, require Linux renameat2(RENAME_NOREPLACE).
    # A link followed by an unlink can strand an extra name on a crash.
    rename = getattr(ctypes.CDLL(None, use_errno=True), 'renameat2', None)
    if rename is None:
        raise OSError(errno.ENOSYS, 'Atomic caption staging unavailable')
    held = cleanup_held()
    # Retained attempts keep the generation protected by _staged_caption.
    prefix = 'caption-write-' if held else '.caption-write-'
    temp = path.with_name(f'{prefix}{uuid4()}')
    created = None
    try:
        with temp.open('xb') as handle:
            created = os.fstat(handle.fileno())
            if handle.write(content) != len(content):
                raise OSError(errno.EIO, 'Incomplete caption write')
        stamp = proof(temp)  # Includes fsync, before the canonical name exists.
        current = temp.lstat()
        if (
            not os.path.samestat(created, current)
            or current.st_nlink != 1
            or stamp['sha256'] != hashlib.sha256(content).hexdigest()
        ):
            raise OwnershipHold('CAPTION_UNCONFIRMED')
        if rename(-100, os.fsencode(temp), -100, os.fsencode(path), 1):
            code = ctypes.get_errno()
            if code != errno.EINVAL:
                raise OSError(code, 'Caption staging refused')
            # NFS rejects every rename flag. A hard link never replaces a file
            # either; a crash before the unlink leaves an unrecorded caption,
            # which already holds the generation.
            os.link(temp, path)
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                # Undo, or the unrecorded caption would stop every retry.
                if os.path.samestat(temp.lstat(), path.lstat()):
                    path.unlink()
                raise
        return stamp
    except OSError:
        if created is not None and not held and not cleanup_held():
            try:
                current = temp.lstat()
            except FileNotFoundError:
                pass
            else:
                if os.path.samestat(created, current) and current.st_nlink == 1:
                    temp.unlink()
        raise


def matches(path, expected):
    try:
        return all(expected.get(k) == v for k, v in identity(path).items())
    except (OSError, OwnershipHold):
        return False


def sync_directory(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def receipt(stage, data, name='transfer.json'):
    tmp = stage / str(uuid4())
    with tmp.open('x') as handle:
        json.dump(data, handle)
        handle.flush()
        os.fsync(handle.fileno())
    if cleanup_held():
        try:
            os.link(tmp, stage / name)
        except FileExistsError as error:
            raise OwnershipHold('STAGING_MISMATCH') from error
        tmp.unlink()  # Same inode, now anchored by the receipt name.
    else:
        os.replace(tmp, stage / name)
    sync_directory(stage)


def _stage_sidecar(path, body):
    if not cleanup_held():
        path.write_bytes(body)
        return
    try:
        with path.open('xb') as output:
            output.write(body)
            output.flush()
            os.fsync(output.fileno())
    except FileExistsError:
        # Interrupted after writing a sidecar but before committing the
        # bundle manifest. Reuse only the same private, byte-exact file.
        if (
            path.is_symlink()
            or not path.is_file()
            or path.stat().st_nlink != 1
            or path.stat().st_size != len(body)
            or path.read_bytes() != body
        ):
            raise OwnershipHold('STAGING_MISMATCH') from None


def stage_bundle(stage, episode, media, cuts):
    files = [episode.nfo_path]
    _stage_sidecar(stage / Path(episode.nfo_path).name, episode.episode_nfo())
    if media.thumb_file_exists:
        with Image.open(media.thumb.path) as image:
            artwork = stage / Path(episode.artwork_path).name
            data = BytesIO()
            image.convert('RGB').save(
                data, format=Image.registered_extensions()[artwork.suffix]
            )
            _stage_sidecar(artwork, data.getvalue())
        files.append(episode.artwork_path)
    files.append(episode.relative_path)
    entries = {key: proof(stage / Path(key).name) for key in files}
    sync_directory(stage)
    return {'files': entries, 'cuts': cuts}


def place(staged, relative, expected):
    """No replace and no trust in an existing filename, even after a crash."""
    final = local(relative)
    final.parent.mkdir(parents=True, exist_ok=True)
    if not final.exists():
        if not matches(staged, expected):
            raise OwnershipHold('STAGING_MISMATCH')
        os.link(staged, final)
        sync_directory(final.parent)
    if not matches(final, expected):
        raise OwnershipHold('PUBLICATION_CONFLICT')
    if staged.exists() and matches(staged, expected):
        staged.unlink()


def publish(owner, episode, stage):
    show = local(episode.show_nfo_path)
    show.parent.mkdir(parents=True, exist_ok=True)
    if not show.exists():
        temp = stage / 'tvshow.nfo'
        _stage_sidecar(temp, episode.show_nfo())
        try:
            os.link(temp, show)
            sync_directory(show.parent)
        except FileExistsError:
            pass  # Another episode may have created this same show.
        finally:
            if not cleanup_held() or (
                show.is_file() and not show.is_symlink() and temp.samefile(show)
            ):
                temp.unlink()
    if show.is_symlink() or show.read_bytes() != episode.show_nfo():
        raise OwnershipHold('SHOW_CONFLICT')
    # Make the video visible last, including after a JSONB round trip.
    paths = owner.manifest['files']
    for key in sorted(paths, key=lambda path: path == owner.relative_path):
        place(stage / Path(key).name, key, paths[key])
    sync_directory(stage)
