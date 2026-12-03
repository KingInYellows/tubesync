'''
    Contract 1.8.0 (MED-814): count how many videos a source would bring
    in, before it is created, for POST /sources/preview (views_preview.py).

    MediaNest asks before adding a member's source: more than its limit
    (100 by default) and the source waits for an admin. Counting a whole
    channel can take hundreds of YouTube pages, so each tab is listed flat
    (no per-video lookups) and only up to `limit + 1` entries: that is
    enough to say "more than the limit" without the exact number. A
    playlist reports its own count when YouTube gives one.

    The lookup runs inside TubeSync with its yt-dlp options (cookies, the
    VPN egress, ADR-0006 Sec.2), the same way channel_resolve.py does.
'''
import yt_dlp

from sync.choices import Val, YouTube_SourceType
from sync.models import Source

from .channel_resolve import (
    LOOKUP_EXTRACTOR_RETRIES,
    LOOKUP_SOCKET_TIMEOUT_SECONDS,
    ChannelLookupError,
    _is_not_found,
    _YtDlpLogger,
)

# Contract tab names and the YouTube tab each one reads.
CHANNEL_TABS = (
    ('videos', 'videos'),
    ('shorts', 'shorts'),
    ('livestreams', 'streams'),
)


def _count_opts(limit):
    from sync.youtube import get_yt_opts
    opts = get_yt_opts()
    opts.update({
        'skip_download': True,
        'simulate': True,
        'logger': _YtDlpLogger(),
        'extract_flat': True,
        'check_formats': False,
        'playlist_items': f'1-{limit + 1}',
        'socket_timeout': LOOKUP_SOCKET_TIMEOUT_SECONDS,
        'extractor_retries': LOOKUP_EXTRACTOR_RETRIES,
        # An operator's YOUTUBE_DEFAULTS may set ignoreerrors; a lookup that
        # failed must raise, not count as zero videos (get_media_info() does
        # the same).
        'ignoreerrors': False,
    })
    return opts


def _missing_tab(error, youtube_tab):
    return f'does not have a {youtube_tab} tab' in str(error)


def count_url(url, limit, *, youtube_tab=None, use_reported_count=False):
    '''
        Entries at `url`, at most `limit + 1`. A channel without that tab
        counts 0. With `use_reported_count`, YouTube's own playlist_count
        is used when it reports one (a playlist), still capped at
        `limit + 1` so every count means the same thing.

        Raises ChannelLookupError on any other yt-dlp failure.
    '''
    with yt_dlp.YoutubeDL(_count_opts(limit)) as ydl:
        try:
            response = ydl.extract_info(url, download=False)
        except yt_dlp.utils.DownloadError as e:
            if youtube_tab and _missing_tab(e, youtube_tab):
                return 0
            raise ChannelLookupError(str(e), not_found=_is_not_found(e)) from e
    if not isinstance(response, dict):
        return 0
    if use_reported_count:
        reported = response.get('playlist_count')
        if isinstance(reported, int) and not isinstance(reported, bool) and reported >= 0:
            return min(reported, limit + 1)
    entries = response.get('entries') or []
    return min(sum(1 for _ in entries), limit + 1)


def preview(*, contract_source_type, canonical_key, limit, include_videos=True,
            include_shorts=False, include_livestreams=False):
    '''
        The PreviewSource body (without the identity fields): one entry per
        counted tab, the total and whether it is over `limit`.
    '''
    tabs = []
    if contract_source_type == 'playlist':
        url = Source.create_index_url(
            Val(YouTube_SourceType.PLAYLIST), url_key=canonical_key, url_type='videos',
        )
        tabs.append(('playlist', count_url(url, limit, use_reported_count=True)))
    else:
        wanted = {
            'videos': include_videos,
            'shorts': include_shorts,
            'livestreams': include_livestreams,
        }
        for tab, youtube_tab in CHANNEL_TABS:
            if not wanted[tab]:
                continue
            url = Source.create_index_url(
                Val(YouTube_SourceType.CHANNEL_ID), url_key=canonical_key, url_type=youtube_tab,
            )
            tabs.append((tab, count_url(url, limit, youtube_tab=youtube_tab)))
    total = sum(count for _, count in tabs)
    return {
        'limit': limit,
        'tabs': [
            {'tab': tab, 'count': count, 'overLimit': count > limit}
            for tab, count in tabs
        ],
        'total': total,
        'overLimit': total > limit,
    }
