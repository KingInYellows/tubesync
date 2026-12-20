'''
    Check for model changes missing a migration. Despite the historical
    test name, committed migrations in any app are allowed, including
    the fork's sync.0040_creator_episode.

    Runs `makemigrations --check` as a genuinely separate subprocess
    (`manage.py`, not `django.core.management.call_command` in-process)
    -- found empirically, not assumed: calling
    `call_command('makemigrations', '--check', '--dry-run')` from inside
    a running test suite corrupts shared Django app/migration-loader
    state for every test that runs afterward in the same process (11
    unrelated test failures + 1 error appeared across both
    medianest_bridge and upstream sync tests the moment this ran
    in-process; removing that one test and rerunning restored 239/239
    green -- confirmed by toggling it on/off, not guessed). A subprocess
    doesn't share that state with the surrounding test run at all, so
    it's the correct isolation here, not merely a workaround.

    Rehearse upgrades separately for each release. Historical commands and
    results are in medianest_bridge/docs/migration-upgrade-proof.md.
'''
import subprocess
import sys
from pathlib import Path

from django.test import SimpleTestCase

MANAGE_PY = Path(__file__).resolve().parent.parent.parent / 'manage.py'


class ZeroMigrationsTestCase(SimpleTestCase):

    def test_makemigrations_check_reports_no_changes(self):
        result = subprocess.run(
            [sys.executable, str(MANAGE_PY), 'makemigrations', '--check', '--dry-run'],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(
            result.returncode, 0,
            f'makemigrations --check found unrecorded model changes (exit '
            f'{result.returncode}) -- the fork must keep all model changes '
            f'captured cleanly with zero unrecorded upstream-app changes. '
            f'stdout: {result.stdout!r} stderr: {result.stderr!r}',
        )
