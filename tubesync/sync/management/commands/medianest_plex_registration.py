"""Supervised local control only. No endpoint or job can invoke this command."""

import json
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError
from django.utils.dateparse import parse_datetime

from medianest_bridge.plex_registration import run


class Command(BaseCommand):
    help = 'Inspect, isolate or restore one approved Plex registration offline.'

    def add_arguments(self, parser):
        parser.add_argument('action', choices=('status', 'isolate', 'restore'))
        parser.add_argument('--operation-id', type=UUID)
        parser.add_argument('--server-id', type=int)
        parser.add_argument('--fingerprint')
        parser.add_argument('--restore-id', type=UUID)
        parser.add_argument('--expires-at', type=parse_datetime)
        parser.add_argument('--writers-drained', action='store_true')
        parser.add_argument('--execute', action='store_true')

    def handle(self, *args, **options):
        try:
            receipt = run(
                action=options['action'],
                operation_id=options['operation_id'],
                server_id=options['server_id'],
                fingerprint=options['fingerprint'],
                restore_id=options['restore_id'],
                expires=options['expires_at'],
                writers_drained=options['writers_drained'],
                execute=options['execute'],
            )
        except CommandError:
            raise
        except Exception:  # noqa: BLE001 - DB exceptions may include private fields
            raise CommandError(
                'Registration operation stopped. Check isolated state before retry.'
            ) from None
        # Emit only after the durable transaction commits. A missing response is
        # reconciled by reading status with the same isolation ID.
        self.stdout.write(json.dumps(receipt, sort_keys=True))
