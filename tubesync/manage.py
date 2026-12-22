#!/usr/bin/env python3


import os
import sys

from medianest_bridge.cleanup_hold import workers_held


def main():
    if workers_held() and sys.argv[1:2] and sys.argv[1] in {
        'db_worker', 'djangohuey', 'run_huey', 'reset-tasks', 'stop-queue',
    }:
        sys.exit('Background workers are held.')
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'tubesync.settings')
    try:
        from django.core.management import execute_from_command_line
    except ImportError as exc:
        raise ImportError('Unable to import django, is it installed?') from exc
    execute_from_command_line(sys.argv)


if __name__ == '__main__':
    main()
