'''
    Contract 1.8.0 (MED-817): POST /sources/reapply-defaults gives every
    MediaNest-created source the current MEDIANEST_BRIDGE_SOURCE_DEFAULTS
    profile, so a changed default (best quality, say) reaches sources made
    before the change.

    What it never does:

    - change a per-source choice (PER_SOURCE_FIELDS: pause and schedule,
      the download cap, which tabs are indexed, title and length filters,
      the subtitle and SponsorBlock switches);
    - re-download a video: TubeSync's post-save handler re-checks only
      videos not downloaded yet, so those use the new settings and every
      downloaded video stays as it is;
    - rename a downloaded file. Saving a source queues TubeSync's rename
      cascade, which moves every downloaded file to where the settings put
      it. So when that cascade is on (RENAME_ALL_SOURCES / RENAME_SOURCES),
      or a changed field could change where a file belongs (the backfill
      command's _PATH_FIELDS), and any downloaded video's file is not
      already where the new settings would put it, the source is left
      alone and reported as `needsRename`: the
      operator command medianest_backfill_plex_sidecars applies it with its
      own safety checks. In that same case (a file could move), a source
      with a video being downloaded is left alone the same way (`busy`)
      and can be retried later; a change that moves no file applies.

    Sources are those the backfill command's --all-bridge-sources picks
    (name and directory both start with acq-src-), minus video lists and
    sources being deleted.
'''
import copy

from django.db import transaction

from common.logger import log
from sync.choices import TaskQueue, Val
from sync.models import Media, Source

from . import config, deletion, policy
from .videolist import is_videolist

# Per-source fields the defaults never overwrite.
PER_SOURCE_FIELDS = frozenset({
    'index_schedule', 'download_media', 'download_cap',
    'index_videos', 'index_streams',
    'filter_text', 'filter_text_invert', 'filter_seconds', 'filter_seconds_min',
    # Contract 1.9.0 (MED-931): the switches MediaNest sets per source. The
    # subtitle languages and SponsorBlock categories are defaults and do
    # apply.
    'write_subtitles', 'auto_subtitles', 'enable_sponsorblock',
})

OUTCOMES = ('updated', 'unchanged', 'needsRename', 'busy', 'failed')


class DefaultsUnavailable(Exception):
    '''MEDIANEST_BRIDGE_SOURCE_DEFAULTS is invalid; nothing was changed.'''


def _bridge_sources():
    from sync.management.commands.medianest_backfill_plex_sidecars import BRIDGE_SOURCE_PREFIX

    return Source.objects.filter(
        name__startswith=BRIDGE_SOURCE_PREFIX,
        directory__startswith=BRIDGE_SOURCE_PREFIX,
    ).order_by('name')


def _media_locked(source):
    '''
        Whether any video of `source` holds its `media:<uuid>` lock: a
        download running or finishing (download_media_file holds it for the
        whole download and its renames).
    '''
    from django_huey import lock_task as huey_lock_task

    candidates = Media.objects.filter(source=source).only('pk', 'uuid')
    return any(
        huey_lock_task(f'media:{media.uuid}', queue=Val(TaskQueue.DB)).is_locked()
        for media in candidates
    )


def _file_would_move(source, working_source):
    '''
        True when a downloaded video's file is not where `working_source`
        (the source with the new settings, unsaved) would put it.
    '''
    downloaded = Media.objects.filter(source=source, downloaded=True)
    for media in downloaded.iterator():
        if not media.media_file:
            continue
        media.source = working_source
        try:
            target = media.filepath
            current = media.media_file.path
        except Exception as e:  # noqa: BLE001
            log.warning(
                'medianest_bridge: reapply-defaults could not render a path for media %s: %s',
                media.pk, type(e).__name__,
            )
            return True
        if str(current) != str(target):
            return True
    return False


def reapply_to_source(source, overlay, command):
    '''Applies `overlay` to one source. Returns one of OUTCOMES.'''
    from sync.management.commands.medianest_backfill_plex_sidecars import _PATH_FIELDS

    from .policy import protected
    if 'sponsorblock_categories' in overlay and protected():
        overlay = {k: v for k, v in overlay.items() if k != 'sponsorblock_categories'}
    if not overlay:
        return 'unchanged'
    original = {field: getattr(source, field, None) for field in overlay}
    form = command._overlay_form(copy.copy(source), overlay)
    if not form.is_valid():
        log.warning(
            'medianest_bridge: reapply-defaults refused for source %s: invalid form',
            source.pk,
        )
        return 'failed'
    changes = command._overlay_changes(original, form.cleaned_data, overlay)
    if not changes:
        return 'unchanged'
    # Any save of a source queues TubeSync's rename cascade
    # (source_post_save -> save_all_media_for_source ->
    # rename_all_media_for_source), which moves every downloaded file to
    # where the source's settings now put it, whichever field changed. So
    # the files are checked whenever that cascade is on, not only when a
    # path field changes. `busy` belongs to that guarantee: a source whose
    # files could move is left alone while a video holds its lock. A change
    # that moves no file applies even then (cubic review on #93).
    if _PATH_FIELDS & set(changes) or command._cascade_enabled_for(source):
        if _media_locked(source):
            return 'busy'
        if _file_would_move(source, form.instance):
            return 'needsRename'
    with transaction.atomic():
        locked = Source.objects.select_for_update().get(pk=source.pk)
        for field, value in changes.items():
            setattr(locked, field, form.cleaned_data.get(field, value))
        # TubeSync's own post-save handlers run: videos not downloaded yet are
        # re-checked against the new settings; downloaded ones are not.
        locked.save(update_fields=set(changes))
    log.info(
        'medianest_bridge: reapply-defaults updated source %s fields=%s',
        source.pk, ','.join(sorted(changes)),
    )
    return 'updated'


def reapply_all():
    '''
        Runs reapply_to_source() over every bridge source. Returns
        {outcome: count} for every OUTCOMES entry plus `fields`, the profile
        fields that were considered. Raises DefaultsUnavailable when the
        configured defaults are invalid.
    '''
    from sync.management.commands.medianest_backfill_plex_sidecars import (
        _TUBESYNC_TO_CONTRACT_SOURCE_TYPE,
        Command,
    )

    defaults_by_type, errors = config.load_validated_source_defaults()
    if errors:
        raise DefaultsUnavailable('; '.join(errors))
    command = Command()
    excluded = PER_SOURCE_FIELDS
    if policy.protected():
        # Report only the fields eligible for this reapply. Household
        # categories belong to the policy, even while writes are paused.
        excluded = excluded | {'sponsorblock_categories'}
    overlays = {
        source_type: {
            field: value for field, value in (overlay or {}).items()
            if field not in excluded
        }
        for source_type, overlay in defaults_by_type.items()
    }
    counts = dict.fromkeys(OUTCOMES, 0)
    for source in _bridge_sources():
        if is_videolist(source) or deletion.is_pending_deletion(source):
            continue
        # The backfill command's own type map. A channel by handle never
        # comes from the bridge; one found anyway is counted and logged, as
        # that command does, so the totals add up (cubic review on #93).
        contract_type = _TUBESYNC_TO_CONTRACT_SOURCE_TYPE.get(source.source_type)
        if contract_type is None:
            log.warning(
                'medianest_bridge: reapply-defaults skipped source %s: no contract source type',
                source.pk,
            )
            counts['failed'] += 1
            continue
        overlay = overlays.get(contract_type)
        if overlay is None:
            continue
        try:
            outcome = reapply_to_source(source, overlay, command)
        except Exception:  # noqa: BLE001
            log.exception('medianest_bridge: reapply-defaults failed for source %s', source.pk)
            outcome = 'failed'
        counts[outcome] += 1
    fields = sorted({field for overlay in overlays.values() for field in overlay})
    return {**counts, 'fields': fields}
