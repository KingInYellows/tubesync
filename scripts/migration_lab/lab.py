"""Isolated test entry point. Run only with the provisional snapshot."""

import os
import secrets
import json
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
        (root / ".synthetic").write_text(secrets.token_hex(12))
        for folder in ["library", "tasks", "static", "media", "recovery"]:
            (root / folder).mkdir()
    os.environ["DJANGO_SETTINGS_MODULE"] = "lab_settings"
    django.setup()
    import synthetic

    if sys.argv[1:] == ["seed"]:
        call_command("migrate", verbosity=0, interactive=False)
        from medianest_bridge.migration_barrier import Barrier

        Barrier.seed(root / "barrier.db")
        synthetic.seed()
        st = (root / "library").stat()
        (root / "mounts.json").write_text(json.dumps({".": [st.st_dev, st.st_ino]}))
    elif sys.argv[1:] == ["inventory"]:
        print(json.dumps(synthetic.inventory_page()))
    elif sys.argv[1:] in (["serve"], ["inspect"]):
        from server import serve

        serve(root, read_only=sys.argv[1] == "inspect")
    else:
        raise SystemExit("Use seed, inventory or serve")
