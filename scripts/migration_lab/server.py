"""Loopback-only migration URLConf for disposable qualification."""

import json
import os
import secrets
from pathlib import Path
from wsgiref.simple_server import make_server

from django.conf import settings
from django.core.wsgi import get_wsgi_application
from django.urls import path

from medianest_bridge.migration_barrier import Barrier
from medianest_bridge.migration_bridge import FEATURES, MigrationService, MigrationView
from synthetic import DATASET, inventory_page, probe


def approved(plan, item, expires, undo):
    # Simulated operator's private, out-of-band grant. The HTTP caller cannot
    # register a manifest or amend the allowlist through the bridge.
    grant = json.loads((settings.CONFIG_BASE_DIR.parent / "grant.json").read_text())
    return (
        plan == grant["digest"]
        and grant["expiresAtMs"] == expires
        and item in grant["items"]
        and grant["direction"] == ("undo" if undo else "apply")
    )


urlpatterns = []


def serve(root: Path, read_only=False):
    adapter = None
    if not read_only:
        from medianest_bridge.migration_adoption import Adoption

        adapter = Adoption(root / "library", root / "recovery", DATASET, probe)

    # Importing the pinned owner and reservation APIs is a prerequisite.
    from medianest_bridge.ownership import locked_upload
    from sync.creator_episode import reserve_episode

    if not callable(locked_upload) or not callable(reserve_episode):
        raise RuntimeError("Owner not available")
    token = secrets.token_hex()
    token_file = root / ".lab-token"
    token_file.write_text(token)
    os.environ["MEDIANEST_BRIDGE_TOKEN_FILE"] = str(token_file)
    os.environ["MEDIANEST_BRIDGE_READ_ONLY"] = "true" if read_only else "false"
    settings.ROOT_URLCONF = __name__
    target = dict(
        serverId="plex-test",
        sectionId="7",
        dataset=DATASET,
        epoch=(root / ".synthetic").read_text(),
    )
    service = MigrationService(
        root,
        target,
        dict.fromkeys(FEATURES, True) | dict(migrationV1=not read_only),
        inventory_page,
        Barrier(root / "barrier.db"),
        adapter,
        approved,
    )
    urlpatterns.append(
        path("api/medianest/v1/migration", MigrationView.as_view(service=service))
    )
    with make_server("127.0.0.1", 0, get_wsgi_application()) as http:
        ready = root.parent / "starting.json"
        ready.write_text(json.dumps(dict(port=http.server_port, token=token)))
        ready.replace(root.parent / "ready.json")
        http.serve_forever()
