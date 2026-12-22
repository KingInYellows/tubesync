import re
import shutil
from pathlib import Path
from stat import S_ISDIR, S_ISREG

from django.conf import settings

from sync.models import Media
from sync.utils import delete_file

from . import policy
from .cleanup_hold import cleanup_held
from .models import VideoFileRemoval


def file_identity(stat):
    return [stat.st_dev, stat.st_ino]


class FileRemovalUnconfirmed(Exception):
    """The bridge cannot verify removal for this download."""


def replay_removal(source_uuid, video_id, media_uuid):
    if cleanup_held():
        raise FileRemovalUnconfirmed
    if media_uuid is None:
        return False
    removal = VideoFileRemoval.objects.filter(
        media_uuid=media_uuid, source_uuid=source_uuid, video_id=video_id,
    ).first()
    if removal is None or removal.completed:
        return removal is not None
    if Media.objects.filter(pk=media_uuid).exists():
        return False

    # A provider-side removal may have purged the media row after the
    # manifest was saved. Verify the original paths, without mutating a
    # directory that may now be owned by a replacement source.
    try:
        if paths_for_removal(removal):
            raise FileRemovalUnconfirmed
    except OSError as exc:
        raise FileRemovalUnconfirmed from exc
    removal.completed = True
    removal.save(update_fields=['completed'])
    return True


def related_files(path):
    """Enumerate the video and the sidecar names written beside it."""
    stem = re.escape(path.stem)
    subtitle = r'(?:[\w-]+\.)?(?:vtt|srt|ass|ttml|json3|srv[1-3])'
    sidecar = re.compile(
        rf'{stem}(?:\.(?:nfo|jpg|webp|info\.json|live_chat\.json|{subtitle}|trickplay)'
        rf'|-poster\.(?:jpg|webp))\Z'
    )
    return [item for item in path.parent.iterdir()
            if item.name == path.name or sidecar.fullmatch(item.name)]


def prepare_file_removal(media):
    """Persist the file identities before changing the download or the filesystem."""
    if cleanup_held() or policy.protected():
        raise FileRemovalUnconfirmed
    path = Path(media.media_file.path) if media.media_file else media.filepath
    if media.media_file and Media.objects.filter(media_file=media.media_file.name).exclude(
        pk=media.pk,
    ).exists():
        raise FileRemovalUnconfirmed
    existing = VideoFileRemoval.objects.filter(media_uuid=media.pk).first()
    if existing is not None:
        if existing.video_path != str(path):
            raise FileRemovalUnconfirmed
        return existing

    allow_missing_directory = not media.media_file and not media.downloaded
    directory_identity, paths = find_paths(path, allow_missing_directory=allow_missing_directory)
    # A file without a stored path might belong to an earlier source at
    # the same location. Its name is insufficient evidence of ownership.
    if not media.media_file and (media.downloaded or paths):
        raise FileRemovalUnconfirmed

    files = []
    for item in paths:
        identity = item.lstat()
        if not S_ISREG(identity.st_mode) and not (
            item.suffix == '.trickplay' and S_ISDIR(identity.st_mode)
        ):
            raise FileRemovalUnconfirmed
        files.append({'path': str(item), 'identity': file_identity(identity)})

    return VideoFileRemoval.objects.create(
        media_uuid=media.pk, source_uuid=media.source_id, video_id=media.key,
        video_path=str(path), directory_identity=directory_identity, files=files,
    )


def find_paths(path, *, allow_missing_directory):
    root = Path(settings.DOWNLOAD_ROOT).resolve(strict=True)
    parent = path.parent.resolve()
    if not parent.is_relative_to(root) or parent != path.parent:
        raise FileRemovalUnconfirmed
    try:
        return file_identity(parent.stat()), related_files(path)
    except FileNotFoundError:
        if not allow_missing_directory:
            raise FileRemovalUnconfirmed from None
        return None, []


def paths_for_removal(removal):
    identity, paths = find_paths(
        Path(removal.video_path), allow_missing_directory=removal.directory_identity is None,
    )
    if identity != removal.directory_identity:
        raise FileRemovalUnconfirmed
    return paths


def remove_and_verify_files(removal):
    if cleanup_held() or policy.protected():
        raise FileRemovalUnconfirmed
    paths = paths_for_removal(removal)
    expected = {item['path']: item for item in removal.files}
    for path in paths:
        identity = path.lstat()
        item = expected.get(str(path))
        if item is None or file_identity(identity) != item['identity']:
            raise FileRemovalUnconfirmed
        if S_ISREG(identity.st_mode):
            delete_file(path)
        elif path.suffix == '.trickplay' and S_ISDIR(identity.st_mode):
            shutil.rmtree(path)
        else:
            raise FileRemovalUnconfirmed
    if paths_for_removal(removal):
        raise FileRemovalUnconfirmed
