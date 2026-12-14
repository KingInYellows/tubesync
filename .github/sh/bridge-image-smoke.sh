#!/usr/bin/env bash
# Exercise the shipped /init and SQLite defaults with disposable volumes.
set -euo pipefail

container=$(docker run -d --network none --pull never \
    -e PUID=1000 -e PGID=1000 -e TZ=UTC \
    -e MEDIANEST_BRIDGE_READ_ONLY=true \
    -e MEDIANEST_BRIDGE_TOKEN_FILE=/tmp/bridge-smoke-token "${1:?image required}")
trap 'docker rm -fv "$container" >/dev/null' EXIT

docker exec "$container" sh -ec '
    head -c 32 /dev/urandom | base64 > /tmp/bridge-smoke-token
    chmod 644 /tmp/bridge-smoke-token
'
docker exec -i "$container" python3 - <<'PY'
import json
import time
import urllib.request
from pathlib import Path

token = Path('/tmp/bridge-smoke-token').read_text().strip()
request = urllib.request.Request(
    'http://127.0.0.1:4848/api/medianest/v1/health/ready',
    headers={'Authorization': f'Bearer {token}'},
)
deadline = time.monotonic() + 150
while time.monotonic() < deadline:
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            components = json.load(response)['components']
    except OSError as exc:
        print('Waiting for /init and gunicorn', exc)
    else:
        states = {name: components[name]['status']
                  for name in ('database', 'workers', 'queues')}
        print(states, components['workers']['detail'])
        if all(status == 'healthy' for status in states.values()):
            break
    time.sleep(5)
else:
    raise SystemExit('Bridge workers, queues or database failed readiness')
PY
