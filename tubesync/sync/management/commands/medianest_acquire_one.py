"""One supervised acquisition or reuse. Never start, dequeue or drain a worker."""

import fcntl
import json
import os
from pathlib import Path
from uuid import UUID

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from medianest_bridge import acquisition, captions, policy, publication, readiness
from medianest_bridge.legacy_inventory import check_legacy, inventory_ready
from medianest_bridge.models import ManagedUpload
from medianest_bridge.ownership import eligible, eligible_media, reference_count
from medianest_bridge.runtime_checks import check_stopped
from sync import tasks
from sync.choices import TaskQueue, Val
from sync.models import Media


def _window(expires):
    if expires is None or timezone.is_naive(expires) or timezone.now() >= expires:
        raise CommandError('Approval window is absent or expired.')
    for name, value in (
        ('MEDIANEST_WORKERS_HELD', 'true'),
        ('MEDIANEST_CLEANUP_HOLD', 'true'),
        ('MEDIANEST_PLEX_SCAN_HOLD', 'true'),
        ('MEDIANEST_BRIDGE_YOUTUBE_PROBE_ENABLED', 'false'),
        ('MEDIANEST_BRIDGE_READ_ONLY', 'false'),
        ('MEDIANEST_SINGLE_COPY', 'enabled'),
    ):
        if os.getenv(name) != value:
            raise CommandError(f'Require {name}={value}.')
    if not policy.writable() or not inventory_ready():
        raise CommandError(
            'A writable protected dataset and sealed inventory are required.'
        )
    if readiness.check_plex()['status'] != 'not_configured':
        raise CommandError('Verify zero registered Plex servers.')


class Command(BaseCommand):
    help = 'Process one approved, pre-indexed managed occurrence with workers held.'

    def add_arguments(self, parser):
        parser.add_argument('--source-id', type=UUID, required=True)
        parser.add_argument('--media-id', type=UUID, required=True)
        parser.add_argument('--upload-id', required=True)
        parser.add_argument('--creator-id', required=True)
        parser.add_argument('--policy-version', type=int, required=True)
        parser.add_argument('--sponsor-block', choices=('on', 'off'), required=True)
        parser.add_argument('--expires-at', type=parse_datetime, required=True)
        mode = parser.add_mutually_exclusive_group(required=True)
        mode.add_argument('--new', action='store_true')
        mode.add_argument('--file-id', type=UUID)
        parser.add_argument('--generation', type=int)
        parser.add_argument('--writers-drained', action='store_true', required=True)
        parser.add_argument('--execute', action='store_true', required=True)

    def handle(self, *args, **options):
        if not options['writers_drained'] or not options['execute']:
            raise CommandError('Confirm writer isolation and the approved operation.')
        if options['new'] != (options['generation'] is None):
            raise CommandError('Specify --generation only with --file-id.')
        try:
            _window(options['expires_at'])
            path = Path(settings.CONFIG_BASE_DIR) / '.medianest-supervisor.lock'
            fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'r+') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._process(options)
        except CommandError:
            raise
        except Exception as exc:  # noqa: BLE001 - redact provider exceptions
            # Never echo provider responses, paths or options into the receipt.
            raise CommandError(
                f'Supervised operation stopped ({type(exc).__name__}). '
                'Reconcile owner, queue and private files before retry.'
            ) from None

    def _process(self, options):
        expires = options['expires_at']
        upload = options['upload_id']
        creator = options['creator_id']
        sponsor = options['sponsor_block'] == 'on'
        version = options['policy_version']
        check_stopped()
        media = (
            Media.objects.select_related('source')
            .filter(pk=options['media_id'], source_id=options['source_id'])
            .first()
        )
        if (
            not media
            or media.key != upload
            or media.downloaded
            or media.media_file
            or not eligible(media)
            or not media.download_checklist()
            or media.loaded_metadata.get('id') != upload
            or media.loaded_metadata.get('channel_id') != creator
        ):
            raise CommandError('Occurrence, eligibility or provider identity changed.')

        def check_policy(owner):
            if owner.policy_version != version or owner.sponsor_block is not sponsor:
                raise CommandError('Frozen acquisition policy changed.')

        def check_target(owner):
            _window(expires)
            if options['new']:
                current = policy.current()
                if (
                    current['version'] != version
                    or current['sponsorBlock'] is not sponsor
                ):
                    raise CommandError('Household policy changed.')
                if owner and (
                    owner.state != 'new'
                    or owner.manifest
                    or owner.claim_token
                    or owner.lease_until
                    or owner.policy_version is not None
                ):
                    raise CommandError(
                        'Existing work must be reconciled before a new transfer.'
                    )
            else:
                if (
                    owner is None
                    or owner.pk != options['file_id']
                    or owner.generation != options['generation']
                    or owner.creator_id != creator
                    or owner.state != 'complete'
                    or owner.claim_token
                    or owner.lease_until
                    or 'placing' in owner.manifest
                ):
                    raise CommandError('Expected generation is unavailable.')
                check_policy(owner)
            requests = captions.requested([media])
            if len(requests) > 4 or (
                owner and not captions.requested(eligible_media(owner)) <= requests
            ):
                raise CommandError('Caption work exceeds this occurrence.')

        def before_request(owner):
            _window(expires)
            check_policy(owner)
            if owner.upload_id != upload or owner.creator_id != creator:
                raise CommandError('Provider identity changed.')

        owners = ManagedUpload.objects.filter(dataset='default', upload_id=upload)
        existing = owners.first()
        check_target(existing)
        if options['new']:
            if not media.get_format_str():
                raise CommandError('No eligible format. Refresh metadata separately.')
        elif (
            publication.proof(publication.local(existing.relative_path))
            != existing.manifest['files'][existing.relative_path]
        ):
            raise CommandError('Existing video proof changed.')
        if options['new'] and check_legacy(upload_id=upload).outcome != 'new':
            raise CommandError('The upload is not verified new.')
        tasks.wait_for_errors(media, queue_name=Val(TaskQueue.LIMIT))
        check_stopped()
        _window(expires)
        result = acquisition.acquire(
            media, check_target=check_target, before_request=before_request
        )
        if result != 'COMPLETE':
            raise CommandError(f'Acquisition held ({result}). Reconcile before retry.')
        owner = owners.get()
        check_policy(owner)
        proof = owner.manifest['files'][owner.relative_path]
        if (
            owner.state != 'complete'
            or owner.creator_id != creator
            or not owner.occurrences.filter(
                pk=media.pk, attached=True, generation=owner.generation
            ).exists()
            or publication.proof(publication.local(owner.relative_path)) != proof
        ):
            raise CommandError('Publication could not be verified.')
        self.stdout.write(
            json.dumps(
                {
                    'uploadId': upload,
                    'fileId': str(owner.pk),
                    'generation': owner.generation,
                    'references': reference_count(owner),
                    'bytes': owner.size_bytes,
                    'sha256': proof['sha256'],
                    'policyVersion': owner.policy_version,
                    'sponsorBlock': owner.sponsor_block,
                    'timelineVerified': owner.manifest.get('cuts') is not None,
                    'captions': [track['state'] for track in owner.sidecars],
                },
                sort_keys=True,
            )
        )
