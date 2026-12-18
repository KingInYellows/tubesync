"""Isolated test entry point. Run only with the provisional snapshot."""

import os
from pathlib import Path
import sys

import django
from django.core.management import call_command

if __name__ == "__main__":
    os.umask(0o077)
    root = Path(os.environ["MIGRATION_LAB"]).resolve(strict=True)
    if sys.argv[1:] == ["seed"]:
        if any(root.iterdir()):
            raise RuntimeError("New empty lab required")
        (root / ".synthetic").touch(exist_ok=False)
        for folder in ["library", "tasks", "static", "media", "recovery"]:
            (root / folder).mkdir()
    os.environ["DJANGO_SETTINGS_MODULE"] = "lab_settings"
    django.setup()
    import synthetic

    if sys.argv[1:] == ["seed"]:
        call_command("migrate", verbosity=0, interactive=False)
        synthetic.seed()
    else:
        raise SystemExit("Use seed")
