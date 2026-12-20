"""Private SQLite + Huey settings. This module cannot inherit a local install."""

from functools import partial
import os
from pathlib import Path
import sys
import types

import common.huey

base = Path(os.environ["MIGRATION_LAB"]).resolve(strict=True)
if not (base / ".synthetic").is_file() or base.stat().st_mode & 0o077:
    raise RuntimeError("Expected a private disposable fixture")
common.huey.sqlite_tasks = partial(common.huey.sqlite_tasks, tasks_dir=base / "tasks")
local = types.ModuleType("tubesync.local_settings")
sys.modules[local.__name__] = local
local.DATABASES = {
    "default": {"ENGINE": "django.db.backends.sqlite3", "NAME": base / "db.sqlite3"}
}
local.DATABASE_CONNECTION_STR = "disposable"
local.CONFIG_BASE_DIR = base
local.DOWNLOAD_ROOT = base / "library"
local.SOURCE_DOWNLOAD_DIRECTORY_PREFIX = False
local.MEDIA_ROOT = base / "media"
local.STATIC_ROOT = base / "static"
local.LOGGING = {"version": 1, "disable_existing_loggers": True}
local.ALLOWED_HOSTS = ["127.0.0.1", "testserver"]
from tubesync.settings import *  # noqa: E402,F403

# Opening an existing Huey store normally performs schema maintenance and
# vacuum. The seeded queues are frozen evidence in every HTTP/inspection mode.
if sys.argv[1:] in (["inventory"], ["inspect"], ["serve"]):
    from tubesync.settings import DJANGO_HUEY, HUEY

    for config in [HUEY, *DJANGO_HUEY["queues"].values()]:
        config["connection"]["create_tables"] = False
