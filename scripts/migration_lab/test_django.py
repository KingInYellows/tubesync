"""Run the stock bridge and provisional migration suites without a live install."""

import argparse
import ctypes
import errno
import importlib.util
import io
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory


LAB = Path(__file__).resolve().parent
ROOT = LAB.parents[1]
PIN = 'e4ea09fceb76fd403ab15cc8272ea0a916986376'


def isolate():
    """Deny socket creation in this process and its descendants, including syslog."""
    sec = ctypes.CDLL('libseccomp.so.2')
    sec.seccomp_init.argtypes = [ctypes.c_uint32]
    sec.seccomp_init.restype = ctypes.c_void_p
    sec.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    sec.seccomp_rule_add.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_int,
        ctypes.c_uint,
    ]
    sec.seccomp_load.argtypes = [ctypes.c_void_p]
    sec.seccomp_release.argtypes = [ctypes.c_void_p]
    ctx = sec.seccomp_init(0x7FFF0000)  # SCMP_ACT_ALLOW
    if not ctx:
        raise RuntimeError('Cannot initialize network isolation')
    try:
        number = sec.seccomp_syscall_resolve_name(b'socket')
        deny = 0x00050000 | errno.EPERM  # SCMP_ACT_ERRNO
        if (
            number < 0
            or sec.seccomp_rule_add(ctx, deny, number, 0)
            or sec.seccomp_load(ctx)
        ):
            raise RuntimeError('Cannot install network isolation')
    finally:
        sec.seccomp_release(ctx)
    try:
        with socket.socket():
            raise RuntimeError('Network isolation did not take effect')
    except PermissionError:
        pass


def git(*args):
    return subprocess.check_output(['git', '-C', ROOT, '--no-lazy-fetch', *args])


def archive(revision, folder):
    raw = git('archive', revision, 'tubesync', 'patches/yt_dlp')
    with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
        tar.extractall(folder, filter='data')


# Prevent network syslog from queueing retries on a disconnected host.
# assertLogs still installs its own temporary audit handler during tests.
RUNNER = """
import sys
import django
django.setup()
from common.logger import log
from django.core.management import execute_from_command_line
log.handlers.clear()
execute_from_command_line(sys.argv)
"""


def qualify(suite, head):
    with TemporaryDirectory(prefix='migration-qa-') as temp:
        base = Path(temp).resolve()
        (base / '.synthetic').touch()
        for name in ('library', 'static', 'media', 'tasks', 'tmp'):
            (base / name).mkdir()
        archive(head, base)
        project = base / 'tubesync'
        labels = ['medianest_bridge.tests']
        if suite == 'pinned':
            snapshot = base / 'provisional'
            archive(PIN, snapshot)
            source = project / 'medianest_bridge'
            project = snapshot / 'tubesync'
            target = project / 'medianest_bridge'
            for pattern in ('migration_*.py', 'tests/test_migration_*.py'):
                for file in source.glob(pattern):
                    shutil.copyfile(file, target / file.relative_to(source))
            labels = [
                'medianest_bridge.tests.' + test.stem
                for test in sorted((target / 'tests').glob('test_migration_*.py'))
            ]
            if not labels:
                raise RuntimeError('No migration tests found')
        # Upstream tests launch separate Python interpreters. Provide the same
        # private settings to them and keep the "tubesync" logger namespace.
        shutil.copyfile(
            LAB / 'test_settings.py', project / 'tubesync' / 'qualification_settings.py'
        )
        shutil.copyfile(LAB / 'lab_settings.py', project / 'lab_settings.py')
        package = importlib.util.find_spec('yt_dlp')
        if not package or not package.origin:
            raise RuntimeError('Install requirements-test.txt in a dedicated venv')
        shutil.copytree(Path(package.origin).parent, project / 'yt_dlp')
        shutil.copytree(base / 'patches/yt_dlp', project / 'yt_dlp', dirs_exist_ok=True)
        env = dict(
            HOME=str(base),
            TMPDIR=str(base / 'tmp'),
            MIGRATION_LAB=str(base),
            PYTHONPATH=str(project),
            PYTHONDONTWRITEBYTECODE='1',
            PATH=str(Path(sys.executable).parent) + os.pathsep + os.defpath,
            DJANGO_SETTINGS_MODULE='tubesync.qualification_settings',
        )
        print(
            f'{suite}: bridge={head} models={PIN if suite == "pinned" else head}',
            flush=True,
        )
        subprocess.run(
            [
                sys.executable,
                '-c',
                RUNNER,
                'test',
                '--no-input',
                '--buffer',
                '--verbosity=1',
                *labels,
            ],
            cwd=project,
            env=env,
            check=True,
            timeout=600,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--suite', choices=['stock', 'pinned', 'both'], default='both')
    args = parser.parse_args()
    os.umask(0o077)
    isolate()
    head = git('rev-parse', 'HEAD').decode().strip()
    for suite in ('stock', 'pinned') if args.suite == 'both' else (args.suite,):
        qualify(suite, head)


if __name__ == '__main__':
    main()
