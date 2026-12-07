import re
import shutil
from pathlib import Path
from stat import S_ISDIR, S_ISREG

from django.conf import settings

from sync.models import Media
from sync.utils import delete_file

from .models import VideoFileRemoval


def file_identity(stat):
    return [stat.st_dev, stat.st_ino]


class FileRemovalUnconfirmed(Exception):
    """The bridge cannot verify removal for this download."""


def confirmed_removal(source_uuid, video_id, media_uuid):
    return media_uuid is not None and VideoFileRemoval.objects.filter(
        media_uuid=media_uuid, source_uuid=source_uuid, video_id=video_id, completed=True,
    ).exists()


def related_files(path):
    """Enumerate the video and the sidecar names written beside it."""
    stem = re.escape(path.stem)
    sidecar = re.compile(
        rf'{stem}(?:\.(?:nfo|jpg|webp|info\.json|(?:[\w-]+\.)?(?:vtt|srt|ass)|trickplay)'
        rf'|-poster\.(?:jpg|webp))\Z'
    )
    return [item for item in path.parent.iterdir()
            if item.name == path.name or sidecar.fullmatch(item.name)]


def prepare_file_removal(media):
    """Persist the file identities before changing the download or the filesystem."""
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


def remove_and_verify_files(removal):
    video_path = Path(removal.video_path)
    allow_missing_directory = removal.directory_identity is None
    identity, paths = find_paths(video_path, allow_missing_directory=allow_missing_directory)
    if identity != removal.directory_identity:
        raise FileRemovalUnconfirmed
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
    identity, paths = find_paths(video_path, allow_missing_directory=allow_missing_directory)
    if identity != removal.directory_identity or paths:
        raise FileRemovalUnconfirmed
