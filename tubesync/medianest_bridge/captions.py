"""Bounded sidecar work on the existing download queue, never a video retry."""

import re
import shutil
from pathlib import Path

import yt_dlp
from django.conf import settings

from sync.youtube import get_yt_opts

from .media_options import subtitle_languages

MAX_TRACKS = 32
MAX_BYTES = 8 * 1024 * 1024
_LANGUAGE = re.compile(r'[a-zA-Z]{2,3}(?:-[a-zA-Z0-9]{1,8}){0,3}')
_CLOCK = r'(?:[0-9]{2,}:)?[0-5][0-9]:[0-5][0-9][.][0-9]{3}'
_CUE = re.compile(rf'^({_CLOCK})[ \t]+-->[ \t]+({_CLOCK})(.*)$')


def _concrete_language(lang):
    # yt-dlp expands the reserved 'all' selector before parsing regexes.
    return (
        isinstance(lang, str)
        and lang.lower() != 'all'
        and _LANGUAGE.fullmatch(lang) is not None
    )


def requested(media):
    result = set()
    for item in media:
        source = item.source
        if not source.write_subtitles:
            continue
        for lang in subtitle_languages(source):
            if _concrete_language(lang):
                result.add((lang, False))
                if source.auto_subtitles:
                    result.add((lang, True))
    return result


def plan(existing, media):
    """Preserve previous tracks even if a requesting source later leaves."""
    seen = {(t['language'], t['automatic']) for t in existing}
    new = sorted(requested(media) - seen)[: max(0, MAX_TRACKS - len(existing))]
    return [
        *existing,
        *(
            {'language': lang, 'automatic': auto, 'state': 'pending'}
            for lang, auto in new
        ),
    ]


def _ms(clock):
    total = 0
    for part in clock[:-4].split(':'):
        total = total * 60 + int(part)
    return total * 1000 + int(clock[-3:])


def _stamp(t):
    seconds, ms = divmod(t, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f'{hours:02}:{minutes:02}:{seconds:02}.{ms:03}'


def align_vtt(text, cuts):
    """Project cue endpoints onto the *recorded* cut timeline, in ms."""
    if cuts is None or not text.startswith('WEBVTT') or 'X-TIMESTAMP-MAP' in text:
        raise ValueError('Unproven subtitle timeline')
    previous = 0
    for start, end in cuts:
        if not previous <= start < end:
            raise ValueError('Invalid cut receipt')
        previous = end

    def project(clock):
        t = _ms(clock)
        return t - sum(max(0, min(t, b) - a) for a, b in cuts)

    blocks = ['WEBVTT']
    for block in re.split(r'\n[ \t]*\n', text.replace('\r\n', '\n').strip()):
        lines = block.splitlines()
        if '-->' not in block:
            continue
        if '-->' not in lines[0]:
            lines.pop(0)
        match = _CUE.fullmatch(lines[0])
        if not match or len(lines) < 2 or '-->' in '\n'.join(lines[1:]):
            raise ValueError('Invalid subtitle cue')
        start, end = map(project, match.groups()[:2])
        if end > start:
            # YouTube rolling captions contain absolute word timestamps.
            body = re.sub(rf'<{_CLOCK}>', '', '\n'.join(lines[1:]))
            blocks.append(f'{_stamp(start)} --> {_stamp(end)}{match[3]}\n{body}')
    if len(blocks) == 1:
        raise ValueError('No compatible captions')
    return '\n\n'.join(blocks) + '\n'


def fetch_track(url, track, directory, cuts):
    """One exact language and origin per request. Caller holds no DB lock."""
    lang, auto = track['language'], track['automatic']
    if not _concrete_language(lang) or cuts is None:
        return None
    if shutil.disk_usage(directory).free < 2 * MAX_BYTES:
        raise OSError('Insufficient caption staging space')
    opts = get_yt_opts()
    opts.update(
        skip_download=True,
        noplaylist=True,
        writesubtitles=not auto,
        writeautomaticsub=auto,
        allsubtitles=False,
        subtitleslangs=[re.escape(lang)],
        subtitlesformat='vtt',
        postprocessors=[],
        writeinfojson=False,
        writethumbnail=False,
        max_filesize=MAX_BYTES,
        retries=1,
        sleep_interval_subtitles=max(10, settings.DOWNLOAD_MEDIA_DELAY),
        paths={'home': str(directory), 'temp': str(directory)},
        outtmpl='captions.%(ext)s',
    )
    with yt_dlp.YoutubeDL(opts) as client:
        if client.download([url]):
            raise ValueError('Caption request failed')
    path = Path(directory) / f'captions.{lang}.vtt'
    if not path.is_file():
        return None
    if path.is_symlink() or path.stat().st_size > MAX_BYTES:
        raise ValueError('Unsafe caption file')
    return align_vtt(path.read_text(encoding='utf-8-sig'), cuts).encode()
