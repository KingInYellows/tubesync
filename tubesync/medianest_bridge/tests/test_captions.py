from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from ..captions import align_vtt, fetch_track, plan
from ..models import HouseholdPolicy
from ..policy import current, update_policy
from .base import BridgeTestCase

VTT = (
    'WEBVTT\n\n00:01.500 --> 00:02.000\nad\n\n00:02.500 --> 00:04.000\na<00:03.500>b\n'
)


class CaptionsTest(SimpleTestCase):
    def test_dedup_late_requests_keep_ready_tracks(self):
        ready = {'language': 'en', 'automatic': False, 'state': 'ready'}
        item = SimpleNamespace(
            source=SimpleNamespace(
                write_subtitles=True,
                sub_langs='en,fr,../x',
                auto_subtitles=True,
            )
        )
        tracks = plan([ready], [item, item])
        self.assertEqual(len(tracks), 4)
        self.assertEqual(tracks[0], ready)
        self.assertEqual(plan(tracks, [item]), tracks)
        self.assertEqual(plan(tracks, []), tracks)

    @patch('medianest_bridge.captions.MAX_TRACKS', 2)
    def test_all_selector_does_not_use_track_budget(self):
        item = SimpleNamespace(
            source=SimpleNamespace(
                write_subtitles=True,
                sub_langs='all,ALL,en-US',
                auto_subtitles=True,
            )
        )
        self.assertEqual(
            plan([], [item]),
            [
                {'language': 'en-US', 'automatic': auto, 'state': 'pending'}
                for auto in (False, True)
            ],
        )

    @patch('medianest_bridge.captions.yt_dlp.YoutubeDL')
    def test_fetch_rejects_already_queued_all_selectors(self, ydl):
        ydl.return_value.__enter__.return_value.download.return_value = 0
        with TemporaryDirectory() as folder:
            for lang in ('all', 'ALL'):
                for auto in (False, True):
                    track = {'language': lang, 'automatic': auto}
                    self.assertIsNone(fetch_track('test', track, folder, []))
        ydl.assert_not_called()

    def test_cut_cue_removed_crossing_clipped_and_unknown_refused(self):
        self.assertEqual(
            align_vtt(VTT, [[1000, 3000]]),
            'WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nab\n',
        )
        for cuts in (None, [[200, 300], [100, 400]]):
            with self.assertRaises(ValueError):
                align_vtt(VTT, cuts)

    @patch('medianest_bridge.captions.get_yt_opts', return_value={'allsubtitles': True})
    @patch('medianest_bridge.captions.yt_dlp.YoutubeDL')
    def test_only_subtitles_even_after_failure(self, ydl, opts):
        track = {'language': 'en', 'automatic': True}
        download = ydl.return_value.__enter__.return_value.download
        with TemporaryDirectory() as folder:
            download.return_value = 0
            self.assertIsNone(fetch_track('test', track, folder, []))
            self.assertTrue(ydl.call_args.args[0]['skip_download'])
            self.assertFalse(ydl.call_args.args[0]['writesubtitles'])
            self.assertFalse(ydl.call_args.args[0]['allsubtitles'])
            self.assertEqual(ydl.call_args.args[0]['subtitleslangs'], ['en'])
            Path(folder, 'captions.en.vtt').write_text(VTT)
            self.assertIn(b'ab', fetch_track('test', track, folder, []))
            download.return_value = 1
            with self.assertRaises(ValueError):
                fetch_track('test', track, folder, [])


class PolicyTest(BridgeTestCase):
    def test_disabled_then_compare_and_swap_and_replay(self):
        self.assertTrue(current()['sponsorBlock'])
        self.assertNotIn('music_offtopic', current()['sponsorBlockCategories'])
        with self.assertRaises(ValueError):
            update_policy(1, False)
        self.enable_bridge(MEDIANEST_BRIDGE_READ_ONLY='false')
        HouseholdPolicy.objects.create(protected=True)
        with patch.dict('os.environ', MEDIANEST_SINGLE_COPY='enabled'):
            result = update_policy(1, False)
            self.assertEqual(result['version'], 2)
            self.assertEqual(update_policy(1, False), result)
            with self.assertRaises(ValueError):
                update_policy(1, True)

    def test_source_switch_and_later_policy_change_cannot_recut(self):
        from ..ownership import attach, locked_upload
        from ..policy import freeze_policy
        from .test_ownership import occurrence

        self.enable_bridge(MEDIANEST_BRIDGE_READ_ONLY='false')
        HouseholdPolicy.objects.create(protected=True)
        first = attach(occurrence(enable_sponsorblock=False))
        with locked_upload(first.upload_id) as owner:
            freeze_policy(owner)
        with patch.dict('os.environ', MEDIANEST_SINGLE_COPY='enabled'):
            update_policy(1, False)
        other = attach(occurrence(enable_sponsorblock=True))
        with locked_upload(other.upload_id) as owner:
            freeze_policy(owner)
            self.assertEqual(owner.policy_version, 1)
            self.assertTrue(owner.sponsor_block)
        fresh = attach(occurrence('a5-hOasZc_1'))
        with locked_upload(fresh.upload_id) as owner:
            freeze_policy(owner)
            self.assertEqual(owner.policy_version, 2)
            self.assertFalse(owner.sponsor_block)
