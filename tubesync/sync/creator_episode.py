"""Reserve a new creator episode from verified per-video metadata only.

This does not subscribe, fetch, publish, touch a Source or read legacy paths.
Call before transfer. Commit the short reservation before doing any I/O.
"""

import hashlib
import re
from datetime import UTC, datetime
from pathlib import PurePosixPath

from django.conf import settings
from django.db import transaction
from django.db.models import Max

from .models import CreatorEpisode, CreatorShow, Media
from .models.media import _bounded_filename_text


class EpisodeHold(ValueError):
    """Retryable reason. Never substitute a source folder for a held episode."""


def _identity(dataset, youtube_id):
    # The primary key uses only lowercase hex, even under MySQL's default
    # case-insensitive collation. Never fold the YouTube ID itself.
    return hashlib.sha256(f'{dataset}\0{youtube_id}'.encode()).hexdigest()


def _title(value):
    # XML 1.0 cannot represent these, even when escaped.
    if isinstance(value, str):
        text = re.sub(r'[\x00-\x1f\ud800-\udfff\ufffe\uffff]', ' ', value).strip()
        if text:
            return text
    raise EpisodeHold('METADATA_INCOMPLETE')


def _air_date(metadata):
    # Match Metadata.ingest_metadata's UTC order. A new reservation must
    # never silently inherit the time the playlist happened to be indexed.
    try:
        for key in ('release_timestamp', 'timestamp'):
            stamp = metadata.get(key)
            if stamp is not None:
                if type(stamp) not in (int, float) or stamp <= 0:
                    raise ValueError('invalid timestamp')
                return datetime.fromtimestamp(stamp, UTC).date()
        date = metadata.get('upload_date')
        if isinstance(date, str) and re.fullmatch(r'[0-9]{8}', date):
            return datetime.strptime(date, '%Y%m%d').date()
    except (ValueError, OSError, OverflowError) as error:
        raise EpisodeHold('INVALID_UPLOAD_DATE') from error
    raise EpisodeHold('INVALID_UPLOAD_DATE')


def _directory(channel_id):
    folder = f'creator-{channel_id}'
    if not settings.SOURCE_DOWNLOAD_DIRECTORY_PREFIX:
        return folder
    prefix = settings.DOWNLOAD_VIDEO_DIR
    if not re.fullmatch(r'[a-zA-Z0-9_-]+', prefix):
        raise EpisodeHold('INVALID_VIDEO_DIRECTORY')
    return str(PurePosixPath(prefix) / folder)


@transaction.atomic
def reserve_episode(
    *, dataset, upload_id, metadata, extension, expected_channel_id=None
):
    """Return an immutable reservation. Only the upload's channel_id is authoritative.

    expected_channel_id, when supplied, is independent verified evidence
    (e.g. the channel subscription or owner record), never a playlist owner.
    """
    if (
        not isinstance(dataset, str)
        or not dataset
        or len(dataset) > 255
        or '\0' in dataset
    ):
        raise EpisodeHold('INVALID_DATASET')
    if not isinstance(upload_id, str) or not re.fullmatch(
        r'[\w-]{11}', upload_id, re.ASCII
    ):
        raise EpisodeHold('INVALID_UPLOAD_ID')
    if not isinstance(metadata, dict) or metadata.get('id') != upload_id:
        raise EpisodeHold('UPLOAD_MISMATCH')
    channel = metadata.get('channel_id')
    if not isinstance(channel, str) or not re.fullmatch(
        r'UC[\w-]{22}', channel, re.ASCII
    ):
        raise EpisodeHold('CREATOR_UNVERIFIED')
    # An unambiguous secondary channel ID may veto, never supply identity.
    uploader = metadata.get('uploader_id')
    linked = re.search(r'/channel/([^/?#]+)', str(metadata.get('channel_url')))
    if (
        (expected_channel_id is not None and channel != expected_channel_id)
        or (linked and linked[1] != channel)
        or (
            re.fullmatch(r'UC[\w-]{22}', str(uploader), re.ASCII)
            and uploader != channel
        )
    ):
        raise EpisodeHold('CREATOR_CONFLICT')
    if extension not in ('mkv', 'mp4', 'webm'):
        raise EpisodeHold('INVALID_VIDEO_FORMAT')

    aired = _air_date(metadata)
    title = _title(metadata.get('title'))
    # PostgreSQL/MySQL serialize by show. TubeSync's SQLite workers use
    # BEGIN IMMEDIATE. The unique day constraint also protects other writers.
    show, _ = CreatorShow.objects.select_for_update().get_or_create(
        identity=_identity(dataset, channel),
        defaults={
            'dataset': dataset,
            'channel_id': channel,
            'title': _title(metadata.get('channel')),
            'directory': lambda: _directory(channel),
        },
    )
    # The prefix setting applies only at first reservation. Never move
    # an existing show, and reject any unexpected stored path.
    directory = show.directory
    if not re.fullmatch(
        rf'(?:[a-zA-Z0-9_-]+/)?creator-{re.escape(channel)}', directory
    ):
        raise EpisodeHold('CREATOR_DIRECTORY_CHANGED')
    identity = _identity(dataset, upload_id)
    reservation = CreatorEpisode.objects.filter(pk=identity).first()
    if reservation is not None:
        if reservation.show_id != show.pk:
            raise EpisodeHold('CREATOR_CONFLICT')
        return reservation

    previous = CreatorEpisode.objects.filter(show=show, aired=aired).aggregate(
        last=Max('day_index')
    )['last']
    index = (previous or 0) + 1
    # TubeSync's overflow range strides by 10,000 per MMDD. Never wrap
    # into a different day or recycle a detached upload's index.
    if index > 9999:
        raise EpisodeHold('EPISODE_DAY_FULL')
    number = Media._nfo_episode_number_for(aired.strftime('%m%d'), index)
    label = _bounded_filename_text(title) or upload_id
    filename = f's{aired.year}e{number:06} - {label} [{upload_id}].{extension}'
    path = PurePosixPath(directory) / f'Season {aired.year}' / filename
    episode, _ = CreatorEpisode.objects.get_or_create(
        identity=identity,
        defaults={
            'show': show,
            'upload_id': upload_id,
            'aired': aired,
            'day_index': index,
            'number': number,
            'title': title,
            'relative_path': str(path),
        },
    )
    # Concurrent first claims with contradictory creator metadata can
    # lock different shows. Only the dataset/upload constraint resolves it.
    if episode.show_id != show.pk:
        raise EpisodeHold('CREATOR_CONFLICT')
    return episode
