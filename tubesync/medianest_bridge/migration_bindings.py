"""A checked transaction over existing TubeSync ownership and reservation tables."""

import json
from pathlib import Path
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

from django.db import transaction
from django.db.models import Q

from sync.models import Media

from . import adopted_files
from .migration_bridge import fingerprint, require
from .migration_catalog import _jobs, jobs_clear
from .migration_storage import journal, load
from .models import VideoFileRemoval


class Bindings:
    def __init__(self, dataset, item):
        try:
            from sync.creator_episode import reserve_episode
            from sync.models import CreatorEpisode, CreatorShow
            from .models import ManagedUpload, UploadOccurrence, SharedRemoval
            from .shared_removal import _manifest, _inspect
        except ImportError as error:
            raise ValueError('owner-unavailable') from error
        self.removal_manifest = _manifest
        self.inspect_removal = _inspect
        self.owner = ManagedUpload.objects.filter(
            dataset=dataset, upload_id=item['uploadId']
        )
        self.episode = CreatorEpisode.objects.filter(
            show__dataset=dataset, upload_id=item['uploadId']
        )
        self.show = CreatorShow.objects.filter(
            dataset=dataset, channel_id=item['creatorId']
        )
        self.dataset = dataset
        self.item = item
        self.reserve = reserve_episode
        self.ids = [row['mediaId'] for row in item['occurrences']]
        self.media = Media.objects.filter(pk__in=self.ids)
        self.links = UploadOccurrence.objects.filter(
            Q(media_uuid__in=self.ids) | Q(upload__in=self.owner)
        )
        self.shared = SharedRemoval.objects
        self.link_model = UploadOccurrence

    def preflight_manifest(self, assets, originals, reuse):
        """Check serving names with the owner's own read-only validator."""
        if reuse:
            self.check_manifest(self.owner.get(), set(assets.values()))
            return
        destination = self.item['destination']
        stem = str(Path(destination).with_suffix(''))
        files = {
            stem + suffix if suffix else destination: originals[name]
            for suffix, name in assets.items()
            if suffix.casefold() != '.nfo'
        }
        # No generated NFO exists yet. Supply just its schema here, never
        # persist this projection or use it to attest to a physical file.
        files[stem + '.nfo'] = dict.fromkeys(
            ('dev', 'ino', 'size', 'mtime_ns', 'sha256')
        )
        adopted_files.tracks(destination, files)
        self.removal_manifest(
            SimpleNamespace(
                relative_path=destination,
                upload_id=self.item['uploadId'],
                creator_id=self.item['creatorId'],
                size_bytes=originals[self.item['selected']]['size'],
                manifest=dict(files=files),
            )
        )

    def check_manifest(self, owner, expected_paths):
        require(adopted_files.verified_policy(owner))
        files = self.removal_manifest(owner)
        require(set(files) == expected_paths)
        # The pinned removal service also requires a single link and a
        # complete set of matching siblings. Only run its read-only check.
        self.inspect_removal(
            SimpleNamespace(files=files, directory_identity=None),
            Path(owner.relative_path),
        )

    def reserve_slot(self):
        slot = self.reserve(
            dataset=self.dataset,
            upload_id=self.item['uploadId'],
            metadata=self.item['metadata'],
            extension=Path(self.item['selected']).suffix[1:],
            expected_channel_id=self.item['creatorId'],
        )
        require(slot.relative_path == self.item['destination'])
        return slot

    def snapshot(self):
        key = self.item['uploadId']
        require(
            jobs_clear(
                _jobs(), self.ids, {row['sourceId'] for row in self.item['occurrences']}
            )
        )
        require(
            not VideoFileRemoval.objects.filter(
                Q(media_uuid__in=self.ids) | Q(video_id=key)
            ).exists()
        )
        require(
            not self.shared.filter(
                Q(request__uploadId=key) | Q(request__occurrenceId__in=self.ids)
            ).exists()
        )
        require(
            {
                str(pk)
                for pk in Media.objects.filter(key=key).values_list('pk', flat=True)
            }
            == set(self.ids)
        )
        rows = list(
            self.media.order_by('pk').values(
                'pk',
                'source_id',
                'key',
                'media_file',
                'downloaded',
                'skip',
                'manual_skip',
                'download_date',
                'downloaded_filesize',
                'metadata',
                'new_metadata__value',
            )
        )
        require(
            [dict(mediaId=str(r['pk']), sourceId=str(r['source_id'])) for r in rows]
            == self.item['occurrences']
        )
        require(
            all(
                r['key'] == key and not r['manual_skip'] and not r['skip'] for r in rows
            )
        )
        owners = list(self.owner.values())
        links = list(self.links.order_by('pk').values())
        if owners:
            owner = owners[0]
            require(
                owner['state'] == 'complete'
                and owner['relative_path'] == self.item['destination']
                and owner['creator_id'] == self.item['creatorId']
                and not owner['claim_token']
                and not owner['lease_until']
                and not owner['reason']
                and 'placing' not in owner['manifest']
                and 'retainedCaptions' not in owner['manifest']
                and all(track.get('state') != 'pending' for track in owner['sidecars'])
            )
        for link in links:
            require(
                owners
                and link['attached']
                and link['upload_id'] == owner['id']
                and link['generation'] == owner['generation']
                and dict(
                    mediaId=str(link['media_uuid']), sourceId=str(link['source_uuid'])
                )
                in self.item['occurrences']
            )
        # Include the show even before this upload owns an episode. The
        # creation of a matching row by another upload changes the baseline.
        shows = list(self.show.values())
        require(len(shows) <= 1)
        slots = list(
            self.episode.values(
                'identity',
                'show_id',
                'show__title',
                'show__directory',
                'show__channel_id',
                'aired',
                'day_index',
                'number',
                'title',
                'relative_path',
            )
        )
        # Metadata never leaves this process. Store only the digest and fields we change.
        digest = fingerprint(
            json.loads(json.dumps([rows, owners, links, slots, shows], default=str))
        )
        return dict(
            digest=digest,
            episode=bool(slots),
            show=bool(shows),
            owner=str(owners[0]['id']) if owners else None,
            revision=owners[0]['revision'] if owners else None,
            links=[str(link['media_uuid']) for link in links],
            paths=[
                dict(
                    id=str(row['pk']),
                    path=row['media_file'],
                    downloaded=row['downloaded'],
                )
                for row in rows
            ],
        )

    def commit(self, scope, before, after_path, manifest, fault, guard):
        with transaction.atomic():
            list(self.media.select_for_update())
            current = self.snapshot()
            if after_path.exists() and current == load(after_path):
                return
            require(current == before)
            guard()
            require(bool(list(self.show.select_for_update())) == before['show'])
            slot = self.reserve_slot()
            if before['owner']:
                owner = self.owner.select_for_update().get()
                for name, stamp in owner.manifest['files'].items():
                    require(manifest['files'][name] == stamp)
            else:
                owner = self.owner.model(
                    id=uuid5(NAMESPACE_URL, scope),
                    dataset=self.dataset,
                    upload_id=self.item['uploadId'],
                    trigger_media_uuid=self.ids[0],
                    state='complete',
                    relative_path=slot.relative_path,
                    creator_id=slot.show.channel_id,
                    size_bytes=manifest['files'][slot.relative_path]['size'],
                    manifest=manifest,
                    sidecars=adopted_files.tracks(
                        slot.relative_path, manifest['files']
                    ),
                )
                owner.manifest['adoption'] = adopted_files.origin(scope, owner)
                owner.save(force_insert=True)
            self.check_manifest(owner, set(manifest['files']))
            for row in self.item['occurrences']:
                if row['mediaId'] not in before['links']:
                    self.link_model.objects.create(
                        media_uuid=row['mediaId'],
                        source_uuid=row['sourceId'],
                        upload=owner,
                        generation=owner.generation,
                    )
            if before['owner'] and len(before['links']) != len(self.ids):
                from .ownership import save_upload

                save_upload(owner)
            self.media.update(media_file='', downloaded=False)
            journal(after_path, self.snapshot())
            fault('before-owner')
            guard()
        fault('after-owner')

    def reverse(self, before, after_path, fault, guard):
        with transaction.atomic():
            list(self.media.select_for_update())
            current = self.snapshot()
            if current == before:
                return
            require(current == load(after_path))
            guard()
            self.links.exclude(media_uuid__in=before['links']).delete()
            if not before['owner']:
                self.owner.delete()
            else:
                self.owner.update(revision=before['revision'])
            for row in before['paths']:
                self.media.filter(pk=row['id']).update(
                    media_file=row['path'], downloaded=row['downloaded']
                )
            if not before['episode']:
                self.episode.delete()
            # Compare the verified ownership transaction with its exact
            # pre-state. A speculative placement plan never owns a show.
            if current['show'] and not before['show']:
                require(not self.show.filter(creatorepisode__isnull=False).exists())
                self.show.delete()
            require(self.snapshot() == before)
            fault('before-unbind')
            guard()
        fault('after-unbind')

    def evidence(self, owner):
        """Only transmit the public occurrence state, without local paths or grants."""
        from .shared_reads import _state

        require(adopted_files.verified_policy(owner))
        rows = list(self.media.order_by('pk'))
        require(len(rows) == len(self.ids))
        binding = SimpleNamespace(upload=owner, references=len(rows))
        occurrences = []
        for media in rows:
            state = _state(
                media,
                'new' if media.pk == owner.trigger_media_uuid else 'reused',
                binding=binding,
                path=owner.relative_path,
                size=owner.size_bytes,
            )
            state['revision'] = str(owner.revision)
            occurrences.append(dict(sourceId=str(media.source_id), singleCopy=state))
        return dict(
            provenance='historical' if adopted_files.historical(owner) else 'managed',
            occurrences=occurrences,
        )
