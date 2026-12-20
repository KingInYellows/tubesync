"""One-way writer fence. Stopping acquisition never removes the fence."""

from django.core.management.base import BaseCommand, CommandError

from medianest_bridge.legacy_inventory import (
    InventoryHold,
    build_inventory,
    inventory_ready,
)
from medianest_bridge.models import HouseholdPolicy


class Command(BaseCommand):
    help = 'Seal the legacy inventory and require compatible single-copy writers.'

    def add_arguments(self, parser):
        parser.add_argument('--writers-drained', action='store_true')
        parser.add_argument('--compatible-readers', action='store_true')

    def handle(self, *args, **options):
        if not (options['writers_drained'] and options['compatible_readers']):
            raise CommandError('Confirm drained workers and compatible clients.')
        try:
            build_inventory(drained=True)
        except InventoryHold as err:
            raise CommandError(str(err)) from err
        except (ValueError, OSError) as err:
            raise CommandError('Legacy inventory could not be sealed.') from err
        if not inventory_ready():
            raise CommandError('Legacy inventory is unavailable.')
        HouseholdPolicy.objects.update_or_create(
            dataset='default', defaults={'protected': True}
        )
        self.stdout.write('Dataset protected. Legacy writers must remain stopped.')
