"""Process-wide hold on destructive operations against managed files."""

import os


def cleanup_held():
    """Preserve legacy defaults. Treat any unrecognized setting as a hold."""
    return os.getenv('MEDIANEST_CLEANUP_HOLD', 'false') != 'false'
