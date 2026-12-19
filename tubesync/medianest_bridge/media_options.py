'''
    Contract 1.9.0 (MED-931): the subtitle and SponsorBlock switches of a
    source, set on create (POST /sources) and changed later (PATCH
    /sources/{sourceUuid}), and reported in Source.settings.

    Each maps onto a field TubeSync's Source already has, so the fork adds
    no migration:

    - `downloadSubtitles`: `write_subtitles`. The languages are
      `sub_langs`, reported as `subtitleLanguages` and set only by the
      source defaults (the built-in profile says English).
    - `includeAutoSubtitles`: `auto_subtitles`, YouTube's auto-generated
      subtitles when a video has none of its own. Only matters while
      `downloadSubtitles` is on.
    - `sponsorBlock`: `enable_sponsorblock`, which cuts the segments
      SponsorBlock users marked out of each new download. Which kinds it
      cuts is `sponsorblock_categories`, reported as
      `sponsorBlockCategories` and set only by the source defaults.

    A change reaches videos downloaded after it. A downloaded video is never
    downloaded again for it. The three switches are per-source choices:
    the built-in profile leaves them at TubeSync's model defaults
    (SponsorBlock on, subtitles off) and POST /sources/reapply-defaults
    never changes them (reapply_defaults.PER_SOURCE_FIELDS), while the
    languages and the category list are defaults it does apply.
'''
from django.db import transaction

from sync.choices import SponsorBlock_Category
from sync.models import Source

# Request field -> TubeSync Source field.
FIELD_MAP = {
    'downloadSubtitles': 'write_subtitles',
    'includeAutoSubtitles': 'auto_subtitles',
    'sponsorBlock': 'enable_sponsorblock',
}

# CreateSourceRequest / UpdateSourceRequest fields this module applies.
OPTION_FIELDS = frozenset(FIELD_MAP)

# Every SponsorBlock category TubeSync knows, in its own order.
ALL_CATEGORIES = tuple(choice.value for choice in SponsorBlock_Category)


def subtitle_languages(source):
    '''
        `sub_langs` as a list ("en,fr" -> ["en", "fr"]), token for token as
        sync/youtube.py hands it to yt-dlp, so a stray space ("en, fr" ->
        ["en", " fr"]) shows up instead of being hidden. Only blank tokens
        are left out.
    '''
    return [
        lang for lang in str(source.sub_langs or '').split(',')
        if lang.strip()
    ]


def sponsorblock_categories(source):
    '''
        The categories `source` cuts, in ALL_CATEGORIES order. TubeSync
        stores "all" for every category; a saved row reads back as a
        CommaSepChoice, an unsaved one as the plain string default. An
        unknown name is left out.
    '''
    value = source.sponsorblock_categories
    if hasattr(value, 'selected_choices'):
        chosen = list(value.selected_choices or [])
    elif isinstance(value, str):
        chosen = [part.strip() for part in value.split(',') if part.strip()]
    else:
        chosen = list(value or [])
    if 'all' in chosen:
        return list(ALL_CATEGORIES)
    return [category for category in ALL_CATEGORIES if category in chosen]


def options_for(source):
    '''The switches as Source.settings reports them.'''
    from .policy import current, protected
    policy = current() if source.pk and protected() else {}
    return {
        'downloadSubtitles': bool(source.write_subtitles),
        'includeAutoSubtitles': bool(source.auto_subtitles),
        'subtitleLanguages': subtitle_languages(source),
        'sponsorBlock': bool(source.enable_sponsorblock),
        'sponsorBlockCategories': sponsorblock_categories(source),
        **({'householdSponsorBlock': True} if policy else {}),
        **{k: v for k, v in policy.items() if k != 'version'},
    }


def form_overrides(body):
    '''
        The SourceForm fields a create request's switches set, applied over
        the source defaults. A switch the request leaves out keeps the
        default.
    '''
    return {
        field: bool(body[key])
        for key, field in FIELD_MAP.items()
        if body.get(key) is not None
    }


def gate_auto_subtitles(fields):
    '''
        yt-dlp fetches auto-generated subtitles whenever `auto_subtitles` is
        on, even with `write_subtitles` off, so "Include auto-generated"
        only counts while subtitles download (Codex review on #98). Turns
        `auto_subtitles` off in a create overlay whose subtitles are off.
    '''
    if not fields.get('write_subtitles'):
        fields['auto_subtitles'] = False
    return fields


def apply_update(source_pk, body):
    '''
        Applies the switches `body` carries, under a row lock. Only fields
        that change are saved. TubeSync's own post-save handler then
        re-checks the videos not downloaded yet; a downloaded one stays as
        it is. Callers validate the fields first.
    '''
    with transaction.atomic():
        source = Source.objects.select_for_update().get(pk=source_pk)
        update_fields = set()
        for key, field in FIELD_MAP.items():
            if key not in body:
                continue
            value = bool(body[key])
            if bool(getattr(source, field)) != value:
                setattr(source, field, value)
                update_fields.add(field)
        # Subtitles off turns auto-generated ones off too (gate_auto_subtitles).
        if not source.write_subtitles and source.auto_subtitles:
            source.auto_subtitles = False
            update_fields.add('auto_subtitles')
        if update_fields:
            source.save(update_fields=update_fields)
    return Source.objects.get(pk=source_pk)
