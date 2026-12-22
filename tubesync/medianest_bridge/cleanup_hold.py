"""Process-wide hold on destructive operations against managed files."""

import os


def cleanup_held():
    """Preserve legacy defaults. Treat any unrecognized setting as a hold."""
    return os.getenv('MEDIANEST_CLEANUP_HOLD', 'false') != 'false'


def workers_held():
    """Keep background consumers, schedulers and external probes stopped."""
    return os.getenv('MEDIANEST_WORKERS_HELD', 'false') != 'false'


def sqlite_maintenance_held():
    """Keep connection setup from reclaiming pages during a held start."""
    return cleanup_held() or workers_held()


def plex_scan_held():
    """Keep Plex registered while preventing explicit dispatch."""
    return os.getenv('MEDIANEST_PLEX_SCAN_HOLD', 'false') != 'false'


def require_cleanup_allowed():
    """Stop destructive management commands, including call_command invocations."""
    if cleanup_held():
        from django.core.management.base import CommandError

        raise CommandError('Cleanup is held.')
