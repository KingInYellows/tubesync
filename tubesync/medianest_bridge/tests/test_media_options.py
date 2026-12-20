'''
    Contract 1.9.0 (MED-931): the subtitle and SponsorBlock switches
    (downloadSubtitles, includeAutoSubtitles, sponsorBlock) on create and
    PATCH, what Source.settings reports for them, the built-in profile's
    new defaults and how POST /sources/reapply-defaults treats them.
'''
import json

from sync.choices import Val, YouTube_SourceType
from sync.models import Source

from .. import config, media_options
from .base import BridgeTestCase
from .test_endpoints import assert_matches_schema
from .test_source_options import (
    CAPS_URL, KEY, PLAYLIST_KEY, PLAYLIST_URL, REAPPLY_URL, SOURCES_URL,
    ConfigDirMixin, create_body, make_source,
)
from .test_write_sources import post_json

EVERY_CATEGORY = [
    'sponsor', 'intro', 'outro', 'selfpromo', 'preview', 'filler',
    'interaction', 'music_offtopic', 'hook',
]
# The owner's default (2026-12-09): everything but "non-music" parts.
DEFAULT_CATEGORIES = [c for c in EVERY_CATEGORY if c != 'music_offtopic']


class CreateWithMediaOptionsTestCase(ConfigDirMixin, BridgeTestCase):

    def test_new_sources_get_the_built_in_defaults(self):
        self.writable()
        response = post_json(self.client, SOURCES_URL, create_body(), **self.auth_header())
        self.assertEqual(response.status_code, 201, response.content)
        settings = json.loads(response.content)['settings']
        assert_matches_schema(self, settings, 'SourceSettings')
        self.assertEqual(settings['downloadSubtitles'], False)
        self.assertEqual(settings['includeAutoSubtitles'], False)
        self.assertEqual(settings['subtitleLanguages'], ['en'])
        self.assertEqual(settings['sponsorBlock'], True)
        self.assertEqual(settings['sponsorBlockCategories'], DEFAULT_CATEGORIES)
        source = Source.objects.get(key=KEY)
        self.assertTrue(source.enable_sponsorblock)
        self.assertNotIn('music_offtopic', source.sponsorblock_categories.selected_choices)

    def test_create_applies_the_switches(self):
        self.writable()
        response = post_json(
            self.client, SOURCES_URL,
            create_body(downloadSubtitles=True, includeAutoSubtitles=True, sponsorBlock=False),
            **self.auth_header(),
        )
        self.assertEqual(response.status_code, 201, response.content)
        settings = json.loads(response.content)['settings']
        self.assertTrue(settings['downloadSubtitles'])
        self.assertTrue(settings['includeAutoSubtitles'])
        self.assertFalse(settings['sponsorBlock'])
        source = Source.objects.get(key=KEY)
        self.assertTrue(source.write_subtitles)
        self.assertTrue(source.auto_subtitles)
        self.assertFalse(source.enable_sponsorblock)
        # The category list is still the default; the switch turns it off.
        self.assertEqual(media_options.sponsorblock_categories(source), DEFAULT_CATEGORIES)

    def test_a_playlist_takes_the_switches(self):
        self.writable()
        response = post_json(
            self.client, SOURCES_URL,
            create_body(
                sourceType='playlist', canonicalKey=PLAYLIST_KEY, canonicalUrl=PLAYLIST_URL,
                name=f'acq-src-{PLAYLIST_KEY}', directory=f'acq-src-{PLAYLIST_KEY}',
                downloadSubtitles=True,
            ),
            **self.auth_header(),
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(Source.objects.get(key=PLAYLIST_KEY).write_subtitles)

    def test_an_operator_overlay_still_loses_to_the_request(self):
        self.writable(MEDIANEST_BRIDGE_SOURCE_DEFAULTS=json.dumps({
            '*': {'write_subtitles': True, 'enable_sponsorblock': False},
        }))
        response = post_json(
            self.client, SOURCES_URL, create_body(downloadSubtitles=False), **self.auth_header(),
        )
        self.assertEqual(response.status_code, 201, response.content)
        source = Source.objects.get(key=KEY)
        self.assertFalse(source.write_subtitles)
        self.assertFalse(source.enable_sponsorblock)

    def test_create_keeps_auto_subtitles_off_without_subtitles(self):
        # yt-dlp would fetch auto-generated subtitles on their own (Codex review on #98).
        self.writable(MEDIANEST_BRIDGE_SOURCE_DEFAULTS=json.dumps({'*': {'auto_subtitles': True}}))
        response = post_json(
            self.client, SOURCES_URL, create_body(includeAutoSubtitles=True), **self.auth_header(),
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertFalse(json.loads(response.content)['settings']['includeAutoSubtitles'])
        source = Source.objects.get(key=KEY)
        self.assertFalse(source.write_subtitles)
        self.assertFalse(source.auto_subtitles)

    def test_create_refuses_a_switch_that_is_not_a_boolean(self):
        self.writable()
        for field in ('downloadSubtitles', 'includeAutoSubtitles', 'sponsorBlock'):
            response = post_json(
                self.client, SOURCES_URL, create_body(**{field: 'yes'}), **self.auth_header(),
            )
            self.assertEqual(response.status_code, 400, field)
            self.assertIn(f'{field} must be a boolean.', response.content.decode())
        self.assertFalse(Source.objects.filter(key=KEY).exists())


class UpdateMediaOptionsTestCase(ConfigDirMixin, BridgeTestCase):

    def url(self, source):
        return f'{SOURCES_URL}/{source.pk}'

    def test_patch_changes_the_switches(self):
        self.writable()
        source = make_source()
        response = self.patch_json(
            self.url(source), {'downloadSubtitles': True, 'sponsorBlock': False},
        )
        self.assertEqual(response.status_code, 200, response.content)
        body = json.loads(response.content)
        assert_matches_schema(self, body, 'Source')
        assert_matches_schema(self, body['settings'], 'SourceSettings')
        self.assertTrue(body['settings']['downloadSubtitles'])
        self.assertFalse(body['settings']['includeAutoSubtitles'])
        self.assertFalse(body['settings']['sponsorBlock'])
        # A source made with TubeSync's model defaults cuts every category.
        self.assertEqual(body['settings']['sponsorBlockCategories'], EVERY_CATEGORY)
        source.refresh_from_db()
        self.assertTrue(source.write_subtitles)
        self.assertFalse(source.enable_sponsorblock)

        response = self.patch_json(self.url(source), {'includeAutoSubtitles': True})
        self.assertEqual(response.status_code, 200)
        source.refresh_from_db()
        self.assertTrue(source.auto_subtitles)
        self.assertTrue(source.write_subtitles)

    def test_turning_subtitles_off_turns_auto_subtitles_off(self):
        self.writable()
        source = make_source()
        media_options.apply_update(source.pk, {'downloadSubtitles': True, 'includeAutoSubtitles': True})
        response = self.patch_json(self.url(source), {'downloadSubtitles': False})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(json.loads(response.content)['settings']['includeAutoSubtitles'])
        source.refresh_from_db()
        self.assertFalse(source.auto_subtitles)
        # Asking for auto-generated ones alone, with subtitles off, changes nothing.
        response = self.patch_json(self.url(source), {'includeAutoSubtitles': True})
        self.assertEqual(response.status_code, 200)
        source.refresh_from_db()
        self.assertFalse(source.auto_subtitles)

    def test_patch_on_a_playlist(self):
        self.writable()
        source = make_source(
            source_type=Val(YouTube_SourceType.PLAYLIST), key=PLAYLIST_KEY,
            name=f'acq-src-{PLAYLIST_KEY}', directory=f'acq-src-{PLAYLIST_KEY}',
        )
        response = self.patch_json(self.url(source), {'sponsorBlock': False})
        self.assertEqual(response.status_code, 200, response.content)
        source.refresh_from_db()
        self.assertFalse(source.enable_sponsorblock)

    def test_patch_saves_only_what_changed(self):
        self.writable()
        source = make_source()
        before = Source.objects.get(pk=source.pk)
        updated = media_options.apply_update(source.pk, {'sponsorBlock': True})
        self.assertEqual(updated.enable_sponsorblock, before.enable_sponsorblock)
        self.assertEqual(updated.last_crawl, before.last_crawl)

    def test_patch_refuses_bad_values(self):
        self.writable()
        source = make_source()
        response = self.patch_json(self.url(source), {'sponsorBlock': 1})
        self.assertEqual(response.status_code, 400)
        self.assertIn('sponsorBlock must be a boolean.', response.content.decode())

    def test_read_only_refuses(self):
        self.enable_bridge()
        source = make_source()
        response = self.patch_json(self.url(source), {'sponsorBlock': False})
        self.assertEqual(response.status_code, 403)
        source.refresh_from_db()
        self.assertTrue(source.enable_sponsorblock)


class ReapplyMediaDefaultsTestCase(ConfigDirMixin, BridgeTestCase):

    def test_protected_reapply_omits_household_categories_from_result(self):
        from ..models import HouseholdPolicy

        self.writable()
        HouseholdPolicy.objects.create(protected=True)
        source = make_source(sub_langs='fr')
        before = media_options.sponsorblock_categories(source)
        response = self.client.post(
            REAPPLY_URL, data='', content_type='application/json', **self.auth_header(),
        )
        self.assertEqual(response.status_code, 200, response.content)
        fields = response.json()['fields']
        self.assertNotIn('sponsorblock_categories', fields)
        self.assertIn('sub_langs', fields)
        source.refresh_from_db()
        self.assertEqual(media_options.sponsorblock_categories(source), before)
        self.assertEqual(source.sub_langs, 'en')

    def test_reapply_moves_categories_and_keeps_the_switches(self):
        # Built-in profile (no operator overlay).
        self.writable()
        source = make_source(write_subtitles=True, enable_sponsorblock=False, sub_langs='fr')
        response = self.client.post(
            REAPPLY_URL, data='', content_type='application/json', **self.auth_header(),
        )
        self.assertEqual(response.status_code, 200, response.content)
        body = json.loads(response.content)
        self.assertIn('sponsorblock_categories', body['fields'])
        self.assertIn('sub_langs', body['fields'])
        for field in ('write_subtitles', 'auto_subtitles', 'enable_sponsorblock'):
            self.assertNotIn(field, body['fields'])
        source.refresh_from_db()
        self.assertEqual(media_options.sponsorblock_categories(source), DEFAULT_CATEGORIES)
        self.assertEqual(source.sub_langs, 'en')
        self.assertTrue(source.write_subtitles)
        self.assertFalse(source.enable_sponsorblock)


class ReportingTestCase(BridgeTestCase):

    def test_categories_from_each_stored_shape(self):
        source = Source()
        self.assertEqual(media_options.sponsorblock_categories(source), EVERY_CATEGORY)
        source.sponsorblock_categories = 'hook,sponsor,nonsense'
        self.assertEqual(media_options.sponsorblock_categories(source), ['sponsor', 'hook'])
        source.sponsorblock_categories = ''
        self.assertEqual(media_options.sponsorblock_categories(source), [])

    def test_languages(self):
        source = Source(sub_langs='en, fr,,de')
        # As yt-dlp gets them: the space stays, so a misconfigured list shows.
        self.assertEqual(media_options.subtitle_languages(source), ['en', ' fr', 'de'])
        self.assertEqual(media_options.subtitle_languages(Source(sub_langs='en,fr')), ['en', 'fr'])

    def test_built_in_profile_matches_the_owner_default(self):
        profile = config.source_defaults()['channel']
        self.assertEqual(profile['sponsorblock_categories'], DEFAULT_CATEGORIES)
        self.assertEqual(profile['sub_langs'], 'en')
        # The switches are left to TubeSync's model defaults, so no profile
        # run ever resets one MediaNest set.
        for field in ('enable_sponsorblock', 'write_subtitles', 'auto_subtitles'):
            self.assertNotIn(field, profile)
        source = Source()
        self.assertTrue(source.enable_sponsorblock)
        self.assertFalse(source.write_subtitles)
        self.assertFalse(source.auto_subtitles)
        self.assertEqual(config.validate_source_defaults(), [])

    def test_capability(self):
        self.enable_bridge()
        body = json.loads(self.client.get(CAPS_URL, **self.auth_header()).content)
        assert_matches_schema(self, body, 'Capabilities')
        self.assertTrue(body['mediaOptions'])
