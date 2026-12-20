"""Freeze the household policy for each transfer. Only its timeline proves cuts."""
import os

from django.db import transaction

from . import config
from .models import HouseholdPolicy


def protected():
    """A paused dataset must never silently fall back to the old writer."""
    return HouseholdPolicy.objects.filter(dataset='default', protected=True).exists()


def writable():
    return (
        os.getenv('MEDIANEST_SINGLE_COPY') == 'enabled'
        and config.bridge_enabled()
        and not config.is_read_only()
        and protected()
    )


def current(dataset='default'):
    row = (HouseholdPolicy.objects.filter(pk=dataset).first()
           or HouseholdPolicy(dataset=dataset))
    return {
        'version': row.version,
        'sponsorBlock': row.sponsor_block,
        'sponsorBlockCategories': list(
            config._BUILTIN_SOURCE_DEFAULTS_PROFILE['sponsorblock_categories']
        ),
    }


@transaction.atomic
def update_policy(version, enabled):
    if not writable() or type(enabled) is not bool or type(version) is not int:
        raise ValueError('SINGLE_COPY_DISABLED')
    changed = HouseholdPolicy.objects.filter(
        pk='default', protected=True, version=version
    ).update(sponsor_block=enabled, version=version + 1)
    snapshot = current()
    # Replay of the exact previous PATCH following a lost reply.
    if not changed and (snapshot['version'] != version + 1
                        or snapshot['sponsorBlock'] != enabled):
        raise ValueError('POLICY_CHANGED')
    return snapshot


def freeze_policy(owner):
    """Called under the upload lock, before network work, including retries."""
    from .ownership import save_upload

    if owner.policy_version is None:
        snapshot = current(owner.dataset)
        save_upload(owner, policy_version=snapshot['version'],
                    sponsor_block=snapshot['sponsorBlock'],
                    sponsor_block_categories=snapshot['sponsorBlockCategories'])
