'''
    Contract 1.8.0 (MED-814, MED-815, MediaNest ADR-0043): per-source
    choices a caller sets on create (POST /sources) and changes later
    (PATCH /sources/{sourceUuid}):

    - `includeShorts`: also index the channel's Shorts tab. TubeSync only
      reads a channel's Videos tab, and YouTube keeps Shorts on their own
      tab, so without this a channel never downloads a Short. TubeSync has
      no field for it. The bridge stores the choice in a small JSON
      record per source under the config directory, next to the pause
      records (pause.py). Source.indexes_shorts() (a fork touch point in
      sync/models/source.py) reads it through includes_shorts() below.
    - `includeLivestreams`: TubeSync's own `index_streams`.
    - `downloadCapDays`: TubeSync's own `download_cap` (videos older than
      this are not downloaded), offered as 30, 180 or 365 days, or null for
      no limit. MediaNest shows it to admins only.

    Playlists take none of the tab choices: a playlist downloads what is on
    it. A video list takes none of the three.
'''
import fcntl
import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

from django.conf import settings
from django.db import transaction

from common.logger import log
from sync.choices import CapChoices, Val
from sync.models import Source

from .retention import retain_record
from .sync_dedup import schedule_sync_now_index
from .videolist import is_videolist

RECORD_DIR_PARTS = ('medianest-bridge', 'options')

# UpdateSourceRequest fields this module applies.
OPTION_FIELDS = frozenset({'includeShorts', 'includeLivestreams', 'downloadCapDays'})

# The limits a caller may set, in days, and TubeSync's matching
# download_cap value in seconds.
DOWNLOAD_CAP_DAYS = {
    30: Val(CapChoices.CAP_30DAYS),
    180: Val(CapChoices.CAP_6MONTHS),
    365: Val(CapChoices.CAP_1YEAR),
}

_SECONDS_PER_DAY = 86400


def record_dir():
    return Path(settings.CONFIG_BASE_DIR).joinpath(*RECORD_DIR_PARTS)


def _record_path(source_pk):
    return record_dir() / f'{source_pk}.json'


def _read_record(source_pk):
    try:
        raw = json.loads(_record_path(source_pk).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        log.warning('medianest_bridge: unreadable options record for source %s', source_pk)
        return {}
    return raw if isinstance(raw, dict) else {}


def _write_record(source_pk, record):
    '''Atomic write, as pause.py does: a reader sees the old record or the new one.'''
    directory = record_dir()
    directory.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=directory, prefix='.tmp-', suffix='.json')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(record, handle)
        retain_record(_record_path(source_pk))
        os.replace(tmp_name, _record_path(source_pk))
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _remove_record(source_pk):
    try:
        retain_record(_record_path(source_pk))
        _record_path(source_pk).unlink()
    except FileNotFoundError:
        pass


def takes_tab_choices(source):
    '''Only a channel has Shorts and livestream tabs.'''
    return not source.is_playlist and not is_videolist(source)


def includes_shorts(source):
    '''
        Whether `source` also indexes its Shorts tab. Read by the fork's
        Source.indexes_shorts(). Never raises: an unreadable record means
        no Shorts, the upstream behaviour.
    '''
    if source.pk is None or not takes_tab_choices(source):
        return False
    return _read_record(source.pk).get('includeShorts') is True


def download_cap_days(source):
    '''
        The download cap in days, or None for no cap. A cap set in
        TubeSync's own UI to a value MediaNest doesn't offer (a week, two
        years) is reported in whole days all the same.
    '''
    cap = source.download_cap or 0
    if cap <= 0:
        return None
    return cap // _SECONDS_PER_DAY


def options_for(source):
    '''The three choices as Source.settings reports them.'''
    if is_videolist(source):
        return {'includeShorts': False, 'includeLivestreams': False, 'downloadCapDays': None}
    tabs = takes_tab_choices(source)
    return {
        'includeShorts': tabs and includes_shorts(source),
        'includeLivestreams': tabs and bool(source.index_streams),
        'downloadCapDays': download_cap_days(source),
    }


def form_overrides(body):
    '''
        The SourceForm fields a create request's choices set, applied over
        the source defaults. A field the request leaves out keeps the
        default; `downloadCapDays: null` means no limit. includeShorts is
        not a form field; save it with set_include_shorts() once the source
        exists.
    '''
    overrides = {}
    if body.get('includeLivestreams') is not None:
        overrides['index_streams'] = bool(body['includeLivestreams'])
    if 'downloadCapDays' in body:
        overrides['download_cap'] = cap_seconds(body['downloadCapDays'])
    return overrides


def cap_seconds(days):
    '''TubeSync's download_cap for a caller's downloadCapDays (None: no cap).'''
    if not days:
        return 0
    try:
        return DOWNLOAD_CAP_DAYS[days]
    except KeyError:
        # request_schemas.DOWNLOAD_CAP_DAY_CHOICES lets only these through;
        # a test keeps the two lists equal.
        raise ValueError(f'downloadCapDays {days!r} has no TubeSync download_cap') from None


def set_include_shorts(source_pk, include_shorts):
    record = _read_record(source_pk)
    if include_shorts:
        record['includeShorts'] = True
        _write_record(source_pk, record)
    elif record.get('includeShorts'):
        record.pop('includeShorts', None)
        if record:
            _write_record(source_pk, record)
        else:
            _remove_record(source_pk)


@contextmanager
def shorts_choice_lock(source_pk):
    '''
        Serializes the requests that change one source's Shorts choice,
        across worker processes, from the snapshot through a failed
        commit's restore. The record is a file outside the database
        transaction, so the row lock alone ends too early: after a failed
        commit another request could set the same value and then see it
        undone by the restore (CodeRabbit review on #93).
    '''
    directory = record_dir()
    directory.mkdir(parents=True, exist_ok=True)
    with open(directory / f'.{source_pk}.lock', 'a', encoding='utf-8') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def restore_include_shorts(source_pk, *, written, previous):
    '''
        Puts the Shorts record back to `previous` after a request that wrote
        `written` failed. Under the source's row lock, and only while the
        record still holds what that request wrote, so a later request's
        choice is never undone (cubic review on #93).
    '''
    with transaction.atomic():
        source = Source.objects.select_for_update().filter(pk=source_pk).first()
        if source is not None and includes_shorts(source) == written:
            set_include_shorts(source_pk, previous)


def apply_update(source_pk, *, include_shorts=None, include_livestreams=None,
                 download_cap_days=None, set_cap=False, shorts_written=None):
    '''
        Applies the contract 1.8.0 fields of an UpdateSourceRequest, under
        a row lock. `set_cap` tells "downloadCapDays: null" (remove the cap)
        apart from the field being absent. Turning a tab on asks for an
        index right away, as POST /sources/{uuid}/sync does, unless the
        source is paused; the index finds that tab's videos. Turning one off
        stops looking for new videos on that tab; videos already found stay
        as they are, downloaded or not. One exception is TubeSync's own:
        with the source's "delete removed media" on (the built-in profile
        leaves it off; an operator's MEDIANEST_BRIDGE_SOURCE_DEFAULTS can
        turn it on), TubeSync's next index removes videos no longer on an
        indexed tab, as it does for any video that leaves a channel. Callers
        validate the fields first. When it writes the Shorts record it
        appends (previous, new) to `shorts_written`, so a caller whose
        transaction fails later can put back exactly that write.
    '''
    from . import pause

    with transaction.atomic():
        source = Source.objects.select_for_update().get(pk=source_pk)
        tab_added = False
        update_fields = set()
        if include_livestreams is not None and bool(source.index_streams) != include_livestreams:
            source.index_streams = include_livestreams
            update_fields.add('index_streams')
            tab_added = tab_added or include_livestreams
        if set_cap:
            cap = cap_seconds(download_cap_days)
            if (source.download_cap or 0) != cap:
                source.download_cap = cap
                update_fields.add('download_cap')
        if update_fields:
            # TubeSync's own post-save handler re-checks every video not yet
            # downloaded against the new cap; a downloaded one never changes.
            source.save(update_fields=update_fields)
        shorts_changed = include_shorts is not None and includes_shorts(source) != include_shorts
        if shorts_changed:
            # The Shorts record is a file, outside the transaction: put it
            # back if anything after it fails, so a retry sees the old state
            # and asks for the index again.
            set_include_shorts(source.pk, include_shorts)
            if shorts_written is not None:
                shorts_written.append((not include_shorts, include_shorts))
            tab_added = tab_added or include_shorts
        try:
            if tab_added and not pause.is_paused(source):
                schedule_sync_now_index(source)
        except Exception:
            if shorts_changed:
                set_include_shorts(source.pk, not include_shorts)
                if shorts_written is not None:
                    shorts_written.clear()
            raise
    return Source.objects.get(pk=source_pk)
