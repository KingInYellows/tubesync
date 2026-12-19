"""Build the isolated read-only lookup before enabling managed downloads."""

import sqlite3
from xml.etree.ElementTree import ParseError

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from medianest_bridge.legacy_inventory import InventoryHold, build_inventory


class Command(BaseCommand):
    help = 'Inventory a mounted, frozen dataset after draining all legacy writers.'

    def add_arguments(self, parser):
        parser.add_argument('--dataset', default='default')
        parser.add_argument('--writers-drained', action='store_true', required=True)

    def handle(self, *args, **options):
        try:
            build_inventory(
                dataset=options['dataset'], drained=options['writers_drained']
            )
        except InventoryHold as error:
            raise CommandError(str(error)) from error
        except (
            OSError,
            RuntimeError,
            ValueError,
            DatabaseError,
            sqlite3.Error,
            ParseError,
        ) as error:
            raise CommandError('LEGACY_INVENTORY_UNAVAILABLE') from error
        self.stdout.write('Legacy inventory built. No downloads enabled.')
