"""Record the timeline actually used by the existing paced yt-dlp transfer."""

import subprocess

from common.errors import NoFormatException
from sync.youtube import download_media

from . import publication
from .ownership import OwnershipHold


class Timeline:
    def __init__(self, owner):
        self.categories = set(owner.sponsor_block_categories)
        self.before = None
        self.cuts = None if owner.sponsor_block else []

    def __call__(self, event):
        if event.get('postprocessor') != 'ModifyChapters':
            return
        data = event['info_dict']
        if event['status'] == 'started':
            self.before = data.get('duration')
            return
        if event['status'] != 'finished' or not self.before:
            return
        ranges = sorted(
            (round(c['start_time'] * 1000), round(c['end_time'] * 1000))
            for c in data.get('sponsorblock_chapters') or []
            if c['category'] in self.categories
        )
        merged = []
        for a, b in ranges:
            if a < 0 or b <= a:
                return
            if merged and a <= merged[-1][1]:
                merged[-1][1] = max(b, merged[-1][1])
            else:
                merged.append([a, b])
        after = data.get('duration')
        if (
            after
            and abs((self.before - after) * 1000 - sum(b - a for a, b in merged)) <= 5
        ):
            self.cuts = merged


def transfer(media, owner, target):
    fmt = media.get_format_str()
    if not fmt:
        raise NoFormatException('No eligible format')
    timeline = Timeline(owner)
    result = download_media(
        media.url,
        fmt,
        target.suffix[1:],
        str(target),
        False,
        owner.sponsor_block_categories,
        media.source.embed_thumbnail,
        media.source.embed_metadata,
        owner.sponsor_block,
        timeline_hook=timeline,
    )
    if result != 0 or not target.is_file() or target.is_symlink():
        raise OwnershipHold('TRANSFER_FAILED')
    # Persist the successful provider result before a fallible ffprobe.
    # A timeout can then retry validation without repeating the transfer.
    publication.receipt(
        target.parent,
        {
            'token': str(owner.pk),
            'generation': owner.generation,
            'video': publication.proof(target),
            'cuts': timeline.cuts,
        },
        name='probe.json',
    )
    verify_video(target)
    return timeline.cuts


def verify_video(target):
    probe = subprocess.run(
        [
            'ffprobe',
            '-v',
            'error',
            '-select_streams',
            'v:0',
            '-show_entries',
            'stream=codec_type',
            '-of',
            'csv=p=0',
            str(target),
        ],
        capture_output=True,
        timeout=60,
        check=False,
    )
    if probe.returncode < 0:
        raise OwnershipHold('PROBE_INTERRUPTED')
    if probe.returncode or probe.stdout.strip() != b'video':
        raise OwnershipHold('INVALID_VIDEO')
