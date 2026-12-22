"""Retain each private attempt and never overwrite an uncertain publication."""

import os
from pathlib import Path
from unittest.mock import patch

from sync import youtube
from sync.models import Media
from .. import acquisition, legacy_inventory, publication, retention, transfer
from ..models import ManagedUpload
from ..ownership import OwnershipHold
from .base import env_override
from .test_acquisition import AcquisitionCase, item


class RetainedMaterialTest(AcquisitionCase):
    def setUp(self):
        super().setUp()
        self.enterContext(env_override(MEDIANEST_CLEANUP_HOLD='true'))

    def test_interruption_before_receipt_holds_scratch_and_provider_restart(self):
        media = item()

        def interrupt(media, owner, target):
            target.write_bytes(b'raw')
            raise RuntimeError('interrupted')

        self.transfer.side_effect = interrupt
        with self.assertRaises(RuntimeError):
            acquisition.acquire(media)
        owner = ManagedUpload.objects.get()
        private = self.downloads / owner.staging_path
        target = private / Path(owner.relative_path).name
        self.assertEqual(acquisition.acquire(media), 'UNCONFIRMED_VIDEO')
        self.assertEqual(target.read_bytes(), b'raw')
        target.rename(private / 'uncertain.part')
        self.assertEqual(acquisition.acquire(media), 'UNCONFIRMED_VIDEO')
        self.transfer.assert_called_once()
        self.assertFalse(self.final())

    def test_rejected_probe_and_raw_video_survive_unmodified(self):
        media = item()

        def download(url, fmt, ext, path, *args, **kwargs):
            Path(path).write_bytes(b'no video')
            return 0

        self.transfer.side_effect = transfer.transfer
        with (
            patch.object(Media, 'get_format_str', return_value='best'),
            patch.object(transfer, 'download_media', side_effect=download) as provider,
            patch.object(
                transfer, 'verify_video', side_effect=OwnershipHold('INVALID_VIDEO')
            ),
            patch.object(
                acquisition, 'verify_video', side_effect=OwnershipHold('INVALID_VIDEO')
            ),
        ):
            self.assertEqual(acquisition.acquire(media), 'INVALID_VIDEO')
            owner = ManagedUpload.objects.get()
            private = self.downloads / owner.staging_path
            marker = private / 'probe.json'
            before = marker.read_bytes()
            self.assertEqual(acquisition.acquire(media), 'INVALID_VIDEO')
            self.assertEqual(marker.read_bytes(), before)
            self.assertEqual(
                (private / Path(owner.relative_path).name).read_bytes(), b'no video'
            )
            provider.assert_called_once()
            self.assertFalse(self.final())

    def test_retained_raw_caption_and_published_track_are_distinct(self):
        media = item(write_subtitles=True, sub_langs='en', auto_subtitles=False)

        def fetch(url, track, directory, cuts):
            (Path(directory) / 'original.vtt').write_bytes(b'raw caption')
            return b'aligned caption'

        with patch.object(
            acquisition.captions, 'fetch_track', side_effect=fetch
        ) as fetcher:
            self.assertEqual(acquisition.acquire(media), 'COMPLETE')
            self.assertEqual(acquisition.acquire(media), 'COMPLETE')
            fetcher.assert_called_once()
        nfo = self.final()[0].with_suffix('.nfo')
        self.assertTrue(nfo.is_file())
        self.assertEqual(
            self.final()[0].with_suffix('.en.vtt').read_bytes(), b'aligned caption'
        )
        owner = ManagedUpload.objects.get()
        stage = self.downloads / owner.staging_path
        (raw,) = stage.glob('caption-raw-*/original.vtt')
        self.assertEqual(raw.read_bytes(), b'raw caption')
        self.assertEqual(raw.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(len(self.final()), 1)

    def test_existing_private_sidecar_or_receipt_cannot_be_overwritten(self):
        nfo = self.root / 's.nfo'
        publication._stage_sidecar(nfo, b'first')
        original = nfo.stat()
        publication._stage_sidecar(nfo, b'first')
        self.assertEqual(nfo.stat().st_ctime_ns, original.st_ctime_ns)
        with self.assertRaises(OwnershipHold):
            publication._stage_sidecar(nfo, b'changed')
        self.assertEqual(nfo.read_bytes(), b'first')
        receipt = self.root / 'transfer.json'
        receipt.write_bytes(b'original')
        with self.assertRaises(OwnershipHold):
            publication.receipt(self.root, {'replacement': True})
        self.assertEqual(receipt.read_bytes(), b'original')
        other = self.root / 'other'
        os.link(nfo, other)
        with self.assertRaises(OwnershipHold):
            publication._stage_sidecar(other, b'first')

    def test_reseal_keeps_both_old_files_and_rejects_unsafe_history(self):
        index, marker = legacy_inventory._files('default')
        old = {p.name: (p.stat().st_ino, p.read_bytes()) for p in (index, marker)}
        legacy_inventory.build_inventory(drained=True)
        self.assertTrue(legacy_inventory.inventory_ready())
        history = self.root / '.medianest-history'
        for name, before in old.items():
            (prior,) = history.glob(f'*-{name}')
            self.assertEqual((prior.stat().st_ino, prior.read_bytes()), before)
        history.chmod(0o755)
        with self.assertRaises(OSError):
            retention.retain_record(index)

    def test_failed_receipt_archive_closes_admission_and_keeps_the_inode(self):
        _, ready = legacy_inventory._files('default')
        before = (ready.stat().st_ino, ready.read_bytes())
        history = self.root / '.medianest-history'
        history.mkdir(exist_ok=True)
        history.chmod(0o755)
        self.assertTrue(legacy_inventory.inventory_ready())
        with self.assertRaises(OSError):
            legacy_inventory.build_inventory(drained=True)
        self.assertFalse(legacy_inventory.inventory_ready())
        self.assertFalse(ready.exists())
        result = legacy_inventory.check_legacy(upload_id='video000001')
        self.assertEqual(result.outcome, 'held')
        (retired,) = self.root.glob(f'.medianest-retired-*/{ready.name}')
        self.assertEqual((retired.stat().st_ino, retired.read_bytes()), before)
        history.chmod(0o700)
        legacy_inventory.build_inventory(drained=True)
        self.assertTrue(legacy_inventory.inventory_ready())
        self.assertEqual((retired.stat().st_ino, retired.read_bytes()), before)

    def test_provider_options_keep_raw_streams_in_generation_stage(self):
        media = item()
        stage = self.downloads / '.medianest-staging' / 'test'
        stage.mkdir(parents=True)
        output = stage / 'video.mkv'
        real = youtube.yt_dlp.YoutubeDL
        with patch.object(youtube.yt_dlp, 'YoutubeDL') as provider:
            provider.validate_outtmpl = real.validate_outtmpl
            provider.return_value.__enter__.return_value.download.return_value = 0
            result = youtube.download_media(
                media.url,
                'best',
                'mkv',
                str(output),
                False,
                skip_sponsors=False,
                timeline_hook=lambda event: None,
            )
            self.assertEqual(result, 0)
            opts = provider.call_args.args[0]
        private = Path(opts['paths']['temp'])
        self.assertEqual(private.parent, stage)
        self.assertTrue(private.exists())
        self.assertTrue(opts['keepvideo'] and opts['keep_fragments'])
        self.assertFalse(opts['overwrites'])
        self.assertFalse(opts['continuedl'])
        self.assertTrue(opts['noplaylist'])
        stream = private / 'video.mkv'
        stream.write_bytes(b'input')
        hook = opts['progress_hooks'][0]
        hook({'status': 'finished', 'filename': str(stream)})
        changed = private / 'postprocessed.mkv'
        changed.write_bytes(b'processed')
        changed.replace(stream)
        (retained,) = private.glob('input-*.mkv')
        self.assertEqual(retained.read_bytes(), b'input')
        with self.assertRaises(OSError):
            hook({'status': 'finished', 'filename': str(stage / 'video.mkv')})

    def test_new_metadata_is_private_and_attempts_are_isolated(self):
        media = item()
        real = youtube.yt_dlp.YoutubeDL
        with patch.object(youtube.yt_dlp, 'YoutubeDL') as provider:
            provider.validate_outtmpl = real.validate_outtmpl
            provider.return_value.__enter__.return_value.extract_info.return_value = {
                'id': media.key
            }
            locations = []
            for _ in range(2):
                youtube.get_media_info(media.url, info_json=self.downloads / 'video')
                opts = provider.call_args.args[0]
                private = Path(opts['paths']['infojson'])
                self.assertEqual(private.parent, self.root)
                self.assertEqual(private.stat().st_mode & 0o777, 0o700)
                self.assertFalse(opts['overwrites'])
                locations.append(private)
            self.assertNotEqual(*locations)
            self.assertTrue(all(p.exists() for p in locations))
