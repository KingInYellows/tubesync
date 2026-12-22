'''
    Per-component readiness checks for GET /health/ready.

    The contract (bridge-openapi.v1.yaml, ComponentStatus) is explicit: a
    component the bridge cannot cheaply/honestly verify MUST report
    "unknown", never a fabricated "healthy". This module follows that rule
    literally.

    T4 turned `workers` and `queues` from T1's honest-unknown into real
    checks, using a pattern this fork already establishes for itself:
    `healthcheck.py` (the container's own Docker HEALTHCHECK script)
    already queries s6-overlay's live service state via
    `s6-svstat -o pid /run/service/<name>` (see its get_service_pid()) and
    already manages a per-service `down` file at
    `/run/service/<name>/down` to pause huey-net-limited when yt-dlp is
    stale. The `queues` check reads the supervisor's live `wantedup`
    state (same s6-svstat field sync/views/services.py::S6OverlayReporter
    already uses) because stop-queue.py brings consumers down via
    `s6-svc -D`, which does not create a persistent `down` marker --
    inspecting only the down file would miss the real administrative-pause
    flow. A present `down` file is still counted when it exists. Both
    signals are genuinely observable from *this* process too:
    every huey consumer runs as an s6 longrun service inside the same
    container as gunicorn (config/root/etc/s6-overlay/s6-rc.d/huey-*), so
    `/run/service/` is on the same filesystem this app already reads.
    When that directory doesn't exist at all (dev/test environments,
    `manage.py runserver`, this app's own test suite -- none of which run
    under s6-overlay), both checks honestly fall back to "unknown" rather
    than fabricating a status for a precondition that doesn't hold.

    `youtube` is now a real probe (T-side follow-up to M6b's deployment
    work). T4 left this "unknown" pending confirmation of the production
    deployment's VPN/network topology -- that confirmation has since
    landed and closes DECISIONS #29: under the chosen wiring
    (`network_mode: service:gluetun` plus a LAN carve-out on
    `FIREWALL_OUTBOUND_SUBNETS`, documented in the M6b deployment/routing
    doc), the bridge web process genuinely shares yt-dlp's VPN egress for
    all internet-bound traffic -- a reachability probe from this process
    IS now a valid proxy for yt-dlp's own reachability, which is the
    exact precondition T4's version of this check said was missing.

    The probe: a single `GET` to `https://www.youtube.com/generate_204`
    (Google's own purpose-built connectivity-check convention, the same
    kind used for `www.gstatic.com/generate_204` elsewhere) -- no auth,
    no cookies, no custom headers, no yt-dlp invocation, no cookie-file
    involvement (this app's own test asserts no `headers`/`cookies`/`auth`
    kwarg is ever passed). Verified live with the *exact* request this
    code sends -- default `requests` User-Agent, no overrides, run from
    inside `ts-bridge-test:latest` (the same environment this app's own
    tests run in): a zero-byte HTTP 204 in ~50ms, no redirect/consent-wall
    concern (none observed) that a content page would risk. Response
    detail records only the outcome (HTTP status or exception class name,
    never the full exception message, which for `requests` can embed the
    request URL) and latency -- nothing else is logged or returned.

    Bounded by `_call_with_timeout()`'s total wall-clock deadline
    (`_YOUTUBE_PROBE_WALL_TIMEOUT_SECONDS`, 2s) around the whole
    `requests.get()` call, with `requests`' own native `timeout=`
    (`_YOUTUBE_PROBE_TIMEOUT_SECONDS`, also 2s) as a second layer on
    connect/read socket inactivity. The outer wrapper is what actually
    matters for `/health/ready` never blocking: unlike socket I/O,
    `requests` does not bound a stalled `getaddrinfo()` DNS lookup, so
    relying on `timeout=` alone would still let a dead resolver hold a
    synchronous gunicorn worker until gunicorn's own worker timeout.
    The inner `timeout=` still applies to connect and read phases
    *separately* (`requests`/`urllib3` semantics), but the outer bound
    caps total wall time regardless. Fires at most once per
    `_YOUTUBE_CACHE_TTL_SECONDS`, cached, can never hang indefinitely.

    Cached under its own `_YOUTUBE_CACHE_TTL_SECONDS` (120s), separate
    from `collect_components()`'s shared 5s TTL: an external network
    probe against a third party is a different cost/frequency tradeoff
    than a local syscall -- 120s is frequent enough that a real VPN
    egress loss surfaces within about two polling cycles for anything
    watching `/health/ready`, infrequent enough not to look like scraping
    traffic against YouTube's own infrastructure. `check_youtube()`
    manages this cache internally (its own module-level dict), so
    `collect_components()`'s generic per-check loop and its own 5s cache
    are completely unaffected -- this is a one-function, additive change,
    not a restructuring of the shared cache.

    Enabled by default (`MEDIANEST_BRIDGE_YOUTUBE_PROBE_ENABLED`,
    defaulting to `true`, same fail-toward-default parsing as
    `config.py::is_read_only()`) because the M6b production topology is
    the shared-egress wiring this probe's meaning depends on. Cleanly
    disableable for any deployment that does NOT use that wiring, where a
    "youtube unreachable" result would actually be reporting on the wrong
    network path entirely -- disabling reports `not_configured` (an
    operator-controlled absence, matching `check_cookies()`'s existing
    precedent), not `unknown` (which would incorrectly imply this fork
    still can't determine the answer).

    No change to `aggregate_status()` was needed for this: only
    `database`/`application` reporting `unavailable` escalates the
    *overall* status to `unavailable` (see the aggregation rule below);
    every other component's `degraded`/`unavailable` -- `youtube`
    included -- already maps to overall `degraded` only, which is exactly
    "the bridge itself still works for reads even if YouTube is
    unreachable," the correct signal here.

    `plex` stays "unknown"/"not_configured" as in T1 -- reachability was
    out of T1's scope and remains out of T4's (no new endpoints, per the
    T4 brief).

    `sourceDefaults` (T3, OPTIONAL in the contract -- see
    bridge-openapi.v1.yaml's HealthReady.components.properties, added
    without joining `required` so an older MediaNest caller pinned to a
    pre-T3 fixture stays conformant against a bridge that now reports
    it): reports whether MEDIANEST_BRIDGE_SOURCE_DEFAULTS (config.py's
    source_defaults()/validate_source_defaults()) currently parses and
    validates -- "healthy" if so, "unavailable" (with the specific
    error(s) in `detail`, never the env var's own raw value) otherwise.
    A healthy result names, in `detail`, any type an explicit per-type
    `{}` opts out of a non-empty `"*"` block. An unexpected error in the
    check is logged and reported as "unavailable".
    This component calls config.validate_source_defaults() (the error
    list alone); POST /sources/validate and POST /sources call the same
    underlying config.load_validated_source_defaults() directly, via
    views_write.py's shared _source_defaults_or_error() helper, since
    they also need its parsed per-type overlays, not just the error
    list -- validate_source_defaults() is that same function's error
    list (`load_validated_source_defaults()[1]`), so this component and
    both endpoints' 503s can never disagree about whether the
    configuration is valid. Unlike `youtube`, this has no dedicated
    cache -- it shares collect_components()'s ordinary 5s TTL, since
    it's a local env-var/DB-free check (no network call, no subprocess,
    nothing that benefits from a longer TTL).

    MED-623/MED-624 (contract 1.2.0): every component also carries the
    OPTIONAL `reason` and `latestVersion` fields, null unless set. `ytDlp`
    compares the installed yt-dlp with the newest release the container
    HEALTHCHECK recorded in YTDLP_RELEASE_STATE_FILE and reports
    `degraded`/`stale_ytdlp` when it is older; the fork's healthcheck.py
    only warns about that by default instead of stopping downloads (see
    docs/adr-0001-stale-ytdlp-guard.md). `workers` counts only a PID above
    0 as running: s6-svstat prints -1 for a stopped service.

    Failure isolation: every check function is called through
    _run_check(), which converts an unexpected exception into "unknown"
    (never lets one check's bug crash the whole /health/ready response)
    and every check that shells out has an explicit subprocess timeout.
    Results are cached for _CACHE_TTL_SECONDS per process (module-level,
    not a shared cache backend -- this fork has no CACHES setting and
    T4 adds no new dependency to provide one; gunicorn's sync worker
    class means each worker process's cache is independent, which still
    substantially bounds work under a polling load even though it isn't
    perfectly deduplicated across workers) so repeated readiness polling
    can't force a subprocess call or disk stat on every single request.

    Aggregation rule (contract-silent; documented here rather than invented
    silently, per the T1 take-over instructions):
      - database (or application) unavailable -> overall "unavailable"
      - any checked (non-unknown, non-not_configured) component
        degraded/unavailable -> overall "degraded"
      - "unknown"/"not_configured" components never worsen the overall
        status -- otherwise this endpoint would report permanently
        degraded outside a real s6-overlay deployment, which is not an
        honest signal either.
'''
import json
import os
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError

import requests

from .cleanup_hold import plex_scan_held, workers_held

_SUBPROCESS_TIMEOUT_SECONDS = 2
_BLOCKING_CALL_TIMEOUT_SECONDS = 2
_CACHE_TTL_SECONDS = 5

# One worker per kernel-blocking syscall check. future.cancel() cannot
# stop a thread blocked in the kernel, so a shared pool would let a
# stuck NFS stat occupy every worker and then make database probes time
# out even when the database is healthy. Isolating the executors keeps a
# poisoned check from starving the other. Each still leaks at most one
# thread for the process lifetime if that check's syscall never returns.
# The YouTube HTTP probe is not on this pool: requests already times out.
_database_executor = ThreadPoolExecutor(
    max_workers=1,
    thread_name_prefix='medianest_bridge_readiness_db',
)
_storage_executor = ThreadPoolExecutor(
    max_workers=1,
    thread_name_prefix='medianest_bridge_readiness_storage',
)


# youtube probe: see this module's docstring for the full rationale.
_YOUTUBE_PROBE_URL = 'https://www.youtube.com/generate_204'
_YOUTUBE_PROBE_TIMEOUT_SECONDS = 2
_YOUTUBE_PROBE_WALL_TIMEOUT_SECONDS = 2
_YOUTUBE_CACHE_TTL_SECONDS = 120


def _call_with_timeout(fn, *, timeout=_BLOCKING_CALL_TIMEOUT_SECONDS, executor):
    '''
        Bounds a blocking call (a DB query, a disk stat, a DNS lookup)
        that has no native Python timeout parameter -- unlike the
        subprocess calls elsewhere in this module, a plain syscall such
        as statvfs() on a dead network mount can block in the kernel for
        a very long time, uninterruptible by ordinary Python-level
        mechanisms. Running it on the caller-supplied one-worker executor
        and bounding *this* call's wait via Future.result(timeout=...)
        bounds the caller's wait even though the underlying thread may
        itself remain stuck forever (at most one leaked thread per check
        for the process lifetime).

        Raises FutureTimeoutError on timeout; callers decide what status
        that maps to (see check_database/check_storage below).

        Deliberately does NOT use `with ThreadPoolExecutor(...) as executor:`
        -- that context manager's __exit__ calls shutdown(wait=True),
        which blocks until the submitted thread finishes, defeating the
        entire point of the timeout the moment the wrapped call actually
        hangs. The per-check executor is never shut down from this path.
    '''
    future = executor.submit(fn)
    try:
        return future.result(timeout=timeout)
    except FutureTimeoutError:
        future.cancel()
        raise

# The four legacy huey consumer services plus the three django-tasks
# consumer services introduced in upstream v0.19.4
# (config/root/etc/s6-overlay/s6-rc.d/).
HUEY_SERVICE_NAMES = (
    'huey-database', 'huey-filesystem', 'huey-net-limited', 'huey-network',
)
DJANGO_TASKS_SERVICE_NAMES = (
    'django-tasks-default', 'django-tasks-net-limited', 'django-tasks-huey',
)
WORKER_SERVICE_NAMES = HUEY_SERVICE_NAMES + DJANGO_TASKS_SERVICE_NAMES
DJANGO_TASKS_DEFAULT_INSTANCES_DIR = '/run/s6-rc/servicedirs/django-tasks-default-workers/instances'


def _status(status, *, version=None, detail=None, reason=None, latest_version=None):
    # `reason` and `latestVersion` are the contract's OPTIONAL
    # ComponentStatus fields (contract 1.2.0, MED-623/MED-624). They are
    # always sent, null when there is nothing to say.
    return {
        'status': status,
        'version': version,
        'detail': detail,
        'reason': reason,
        'latestVersion': latest_version,
    }


# Machine-readable reasons (ComponentStatus.reason). Callers must tolerate
# codes they do not know.
REASON_STALE_YTDLP = 'stale_ytdlp'
REASON_QUEUE_PAUSED = 'queue_paused'
REASON_WORKER_DOWN = 'worker_down'


def _run_check(check_fn):
    try:
        return check_fn()
    except Exception:  # noqa: BLE001
        return _status('unknown', detail='check raised an unexpected exception')


def check_application():
    # Reaching this function at all means the WSGI app, URL routing, and
    # this view's own dispatch gating all worked.
    return _status('healthy')


def _select_1():
    from django.db import connection
    with connection.cursor() as cursor:
        cursor.execute('SELECT 1')
        cursor.fetchone()


def check_database():
    # T4 verifier LOW: bounded the same way workers/queues' subprocess
    # calls already are. A plain SELECT 1 is normally instant, but
    # "normally" stops holding the moment DOWNLOAD_ROOT-style network
    # storage concerns apply to the DB connection too (a remote
    # Postgres/MySQL backend per common/utils.py's
    # parse_database_connection_string(), not just SQLite) -- an
    # unresponsive network DB should report unavailable within
    # _BLOCKING_CALL_TIMEOUT_SECONDS, not hang this endpoint.
    try:
        _call_with_timeout(_select_1, executor=_database_executor)
    except FutureTimeoutError:
        return _status('unavailable', detail='database query timed out')
    except Exception:  # noqa: BLE001
        return _status('unavailable', detail='database query failed')
    return _status('healthy')


def _svstat_field(service_path, field):
    try:
        return subprocess.check_output(
            ['/command/s6-svstat', '-o', field, service_path],
            timeout=_SUBPROCESS_TIMEOUT_SECONDS,
            stderr=subprocess.DEVNULL,
        )
    except Exception:  # noqa: BLE001
        return None


def _s6_path_pid(service_path):
    if not os.path.isdir(service_path):
        return None
    output = _svstat_field(service_path, 'pid')
    if output is None:
        return None
    try:
        return int(output.strip())
    except ValueError:
        return None


def _s6_service_pid(service_name):
    '''
        Reproduces healthcheck.py::get_service_pid()'s exact approach
        (this app does not import that standalone script -- it isn't
        part of the Django app -- but deliberately mirrors its command
        and path convention rather than inventing a different one).
        Returns an int PID, or None if the service directory doesn't
        exist, s6-svstat isn't available, or the call fails/times out.
    '''
    return _s6_path_pid(os.path.join('/run/service', service_name))


def _s6_path_wanted_up(service_path):
    if not os.path.isdir(service_path):
        return None
    output = _svstat_field(service_path, 'wantedup')
    if output is None:
        return None
    return output.strip() == b'true'


def _s6_service_wanted_up(service_name):
    '''
        Returns True/False for s6's wantedup flag, or None when the
        service directory is absent or s6-svstat fails. Mirrors
        sync/views/services.py::S6OverlayReporter's is_wanted_up field
        without importing that view-layer module into readiness.
    '''
    return _s6_path_wanted_up(os.path.join('/run/service', service_name))


def _s6_root_present():
    return os.path.isdir('/run/service')


def _django_tasks_default_instance_targets():
    if not os.path.isdir(DJANGO_TASKS_DEFAULT_INSTANCES_DIR):
        return []
    try:
        entries = sorted(os.listdir(DJANGO_TASKS_DEFAULT_INSTANCES_DIR))
    except OSError:
        return []
    targets = []
    for entry in entries:
        path = os.path.join(DJANGO_TASKS_DEFAULT_INSTANCES_DIR, entry)
        if os.path.isdir(path):
            targets.append((f'django-tasks-default#{entry}', path))
    return targets


def _worker_targets():
    targets = []
    for name in WORKER_SERVICE_NAMES:
        if name == 'django-tasks-default':
            instance_targets = _django_tasks_default_instance_targets()
            if instance_targets:
                targets.extend(instance_targets)
                continue
        targets.append((name, os.path.join('/run/service', name)))
    return targets


def check_workers():
    if not _s6_root_present():
        return _status(
            'unknown',
            detail='not running under s6-overlay (/run/service absent) -- '
                   'expected outside the container image',
        )
    targets = _worker_targets()
    up = []
    down = []
    for label, path in targets:
        pid = _s6_path_pid(path)
        # MED-624: only a positive PID is a running process. s6-svstat
        # prints -1 for a stopped service (e.g. after `s6-svc -D`, which is
        # how stop-queue pauses a consumer) -- and -1 is truthy, so the old
        # `if pid` test counted a stopped huey-net-limited as up. 0 and a
        # failed/timed-out call (None) are down too.
        (up if pid is not None and pid > 0 else down).append(label)
    if workers_held():
        return _status(
            'unavailable',
            detail=f'worker hold active, {len(up)}/{len(targets)} positive PIDs',
            reason=REASON_WORKER_DOWN,
        )
    if not down:
        return _status('healthy', detail=f'{len(up)}/{len(targets)} task consumers running')
    if not up:
        return _status(
            'unavailable',
            detail=f'no task consumers running: {", ".join(down)}',
            reason=REASON_WORKER_DOWN,
        )
    return _status(
        'degraded',
        detail=f'{len(up)}/{len(targets)} task consumers running; down: {", ".join(down)}',
        reason=REASON_WORKER_DOWN,
    )


def check_queues():
    if not _s6_root_present():
        return _status(
            'unknown',
            detail='not running under s6-overlay (/run/service absent) -- '
                   'expected outside the container image',
        )
    targets = _worker_targets()
    expanded_default = any(label.startswith('django-tasks-default#') for label, _ in targets)
    if expanded_default:
        targets = [('django-tasks-default', '/run/service/django-tasks-default'), *targets]
    paused = []
    indeterminate = []
    for label, path in targets:
        wanted_up = _s6_path_wanted_up(path) if path != f'/run/service/{label}' else _s6_service_wanted_up(label)
        if wanted_up is False:
            paused.append(label)
            continue
        if wanted_up is None:
            indeterminate.append(label)
            continue
        if os.path.exists(os.path.join(path, 'down')):
            paused.append(label)
    if indeterminate:
        return _status(
            'unknown',
            detail=(
                'queue wantedup state could not be determined: '
                f'{", ".join(indeterminate)}'
            ),
        )
    if workers_held():
        return _status(
            'degraded',
            detail=f'worker hold active, {len(paused)}/{len(targets)} paused',
            reason=REASON_QUEUE_PAUSED,
        )
    if not paused:
        return _status('healthy', detail='no queue is administratively paused')
    reason = REASON_QUEUE_PAUSED
    if _STALE_GUARD_SERVICE in paused and _read_ytdlp_release_state().get('paused') is True:
        # Only when the opt-in pause mode of the stale-yt-dlp guard
        # (TUBESYNC_STALE_YTDLP_ACTION=pause) is what stopped it.
        reason = REASON_STALE_YTDLP
    return _status(
        'degraded',
        detail=f'administratively paused: {", ".join(paused)}',
        reason=reason,
    )


# MED-623: the container's Docker HEALTHCHECK (healthcheck.py) looks up the
# newest yt-dlp release and records it here. That file is the only source
# for `latestVersion`: this process never calls GitHub itself.
YTDLP_RELEASE_STATE_FILE = '/dev/shm/.healthcheck/yt-dlp-release.json'
_STALE_GUARD_SERVICE = 'huey-net-limited'


def _read_ytdlp_release_state():
    '''
        Returns the healthcheck's recorded state as a dict, or {} when the
        file is absent (outside the container, or before the first lookup
        finished) or unreadable. Never raises.
    '''
    try:
        with open(YTDLP_RELEASE_STATE_FILE, encoding='utf-8') as f:
            state = json.load(f)
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _version_key(version):
    try:
        return tuple(int(part) for part in str(version).strip().split('.'))
    except ValueError:
        return None


def _is_older(installed, latest):
    '''Same comparison as healthcheck.py::is_older().'''
    if not installed or not latest:
        return False
    installed_key = _version_key(installed)
    latest_key = _version_key(latest)
    if installed_key is not None and latest_key is not None:
        return installed_key < latest_key
    return str(installed).strip() != str(latest).strip()


def check_yt_dlp():
    try:
        import yt_dlp
        version = getattr(yt_dlp, 'version', None)
        version = getattr(version, '__version__', None) if version else None
    except ImportError:
        return _status('unavailable', detail='yt_dlp module not importable')
    state = _read_ytdlp_release_state()
    latest = state.get('latest')
    latest = latest.strip() if isinstance(latest, str) and latest.strip() else None
    if not _is_older(version, latest):
        return _status('healthy', version=version, latest_version=latest)
    # Say only what the release state shows; whether the download queue is
    # actually running is the `queues`/`workers` components' job.
    if state.get('paused') is True:
        effect = (
            'TUBESYNC_STALE_YTDLP_ACTION=pause asked to stop the download '
            'queue (see queues)'
        )
    else:
        effect = 'the stale-yt-dlp guard only warns and does not pause downloads'
    return _status(
        'degraded',
        version=version,
        latest_version=latest,
        reason=REASON_STALE_YTDLP,
        detail=(
            f'yt-dlp {version} is older than the latest release {latest}; '
            f'{effect}. Pull or rebuild a newer image.'
        ),
    )


def check_ffmpeg():
    path = shutil.which('ffmpeg')
    if not path:
        return _status('unavailable', detail='ffmpeg not found on PATH')
    try:
        result = subprocess.run(
            ['ffmpeg', '-version'],
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_SECONDS,
            check=False,
        )
    except Exception:  # noqa: BLE001
        return _status('unavailable', detail='ffmpeg version probe failed')
    if result.returncode != 0:
        return _status('unavailable', detail='ffmpeg version probe exited nonzero')
    first_line = (result.stdout or '').splitlines()[0] if result.stdout else None
    if not first_line:
        return _status('unavailable', detail='ffmpeg version probe produced no output')
    return _status('healthy', version=first_line)


def _storage_thresholds():
    '''
        Configurable via env vars (not contract fields -- purely an
        operational tuning knob, same pattern as the other
        MEDIANEST_BRIDGE_* settings in config.py). Defaults are
        conservative round numbers, not derived from any measured
        workload -- an operator with a better sense of their own disk
        growth rate should override them.
    '''
    from common.utils import getenv
    warn = getenv('MEDIANEST_BRIDGE_STORAGE_WARN_BYTES', 5 * 1024 ** 3, integer=True)  # 5 GiB
    critical = getenv('MEDIANEST_BRIDGE_STORAGE_CRITICAL_BYTES', 1 * 1024 ** 3, integer=True)  # 1 GiB
    return warn, critical


def _stat_download_root():
    '''
        The actual blocking syscalls (exists/access/disk_usage -- all
        stat-family calls) bundled into one unit so a single
        _call_with_timeout() bounds all of them together, not just
        disk_usage alone. Returns (exists, writable, usage_or_None).
    '''
    from django.conf import settings
    root = settings.DOWNLOAD_ROOT
    exists = root.exists()
    if not exists:
        return False, False, None
    writable = os.access(root, os.W_OK)
    if not writable:
        return True, False, None
    try:
        usage = shutil.disk_usage(root)
    except OSError:
        usage = None
    return True, True, usage


def check_storage():
    # T4 verifier LOW: M6 may put DOWNLOAD_ROOT on a network mount: an
    # unresponsive/dead NFS mount can block a stat-family syscall
    # (exists/access/disk_usage) in the kernel for a very long time.
    # Bounded the same way check_database() now is.
    try:
        exists, writable, usage = _call_with_timeout(
            _stat_download_root, executor=_storage_executor,
        )
    except FutureTimeoutError:
        return _status('unavailable', detail='DOWNLOAD_ROOT stat timed out')
    except OSError:
        return _status('unavailable', detail='DOWNLOAD_ROOT could not be statted')
    if not exists:
        return _status('unavailable', detail='DOWNLOAD_ROOT does not exist')
    if not writable:
        return _status('unavailable', detail='DOWNLOAD_ROOT is not writable')
    if usage is None:
        return _status(
            'healthy', detail='DOWNLOAD_ROOT is writable; free space could not be determined',
        )
    warn_bytes, critical_bytes = _storage_thresholds()
    detail = f'free_bytes={usage.free}'
    if usage.free <= critical_bytes:
        return _status('unavailable', detail=f'{detail} (<= critical threshold {critical_bytes})')
    if usage.free <= warn_bytes:
        return _status('degraded', detail=f'{detail} (<= warn threshold {warn_bytes})')
    return _status('healthy', detail=detail)


_youtube_cache = {'expires_at': 0.0, 'component': None}


def _youtube_probe_enabled():
    from common.utils import getenv
    return 'false' != getenv('MEDIANEST_BRIDGE_YOUTUBE_PROBE_ENABLED', 'true').strip().lower()


def _fetch_youtube_probe_response():
    return requests.get(
        _YOUTUBE_PROBE_URL,
        timeout=_YOUTUBE_PROBE_TIMEOUT_SECONDS,
        allow_redirects=False,
    )


def _probe_youtube():
    '''
        The actual network call, isolated from check_youtube()'s caching
        and enabled/disabled logic so each is independently testable.
        Records only an HTTP status or an exception CLASS NAME (never
        `str(exc)`, which for `requests` exceptions commonly embeds the
        full request URL) plus latency -- nothing else about the request
        or failure is ever included in the returned detail.

        allow_redirects=False, deliberately: `requests` defaults to
        following redirects, which would silently resolve any 3xx to its
        final destination before this function ever saw the 3xx status --
        the `200 <= status_code < 400` check below would then only ever
        observe the chain's last response, not the bare 3xx a redirecting
        generate_204 would actually return. generate_204 isn't expected
        to redirect at all, but a bare 3xx already proves reachability
        (all this probe measures) without paying for a redirect chain's
        extra requests and latency on top of it -- caught in review
        before this shipped, not after.

        Wall-clock bound uses a throwaway one-worker executor so a
        stalled DNS lookup cannot occupy the database/storage executors.
        shutdown(wait=False) returns on timeout even if the worker is
        still blocked; that thread is abandoned, not reused.
    '''
    start = time.monotonic()
    probe_executor = ThreadPoolExecutor(
        max_workers=1,
        thread_name_prefix='medianest_bridge_yt_probe',
    )
    try:
        response = _call_with_timeout(
            _fetch_youtube_probe_response,
            timeout=_YOUTUBE_PROBE_WALL_TIMEOUT_SECONDS,
            executor=probe_executor,
        )
    except FutureTimeoutError:
        latency_ms = round((time.monotonic() - start) * 1000, 1)
        return _status('unavailable', detail=f'probe timed out after {latency_ms}ms')
    except requests.exceptions.RequestException as exc:
        latency_ms = round((time.monotonic() - start) * 1000, 1)
        return _status(
            'unavailable',
            detail=f'{type(exc).__name__} after {latency_ms}ms',
        )
    finally:
        probe_executor.shutdown(wait=False)
    latency_ms = round((time.monotonic() - start) * 1000, 1)
    if 200 <= response.status_code < 400:
        return _status('healthy', detail=f'HTTP {response.status_code} in {latency_ms}ms')
    return _status('unavailable', detail=f'HTTP {response.status_code} in {latency_ms}ms')


def check_youtube():
    if workers_held():
        return _status('not_configured', detail='probe disabled by worker hold')
    if not _youtube_probe_enabled():
        return _status(
            'not_configured',
            detail='MEDIANEST_BRIDGE_YOUTUBE_PROBE_ENABLED=false -- probe '
                   'disabled by operator (correct for any deployment not '
                   'using the shared-egress-namespace wiring; see this '
                   'module\'s docstring)',
        )
    now = time.monotonic()
    if _youtube_cache['component'] is not None and _youtube_cache['expires_at'] > now:
        return _youtube_cache['component']
    component = _probe_youtube()
    _youtube_cache['component'] = component
    _youtube_cache['expires_at'] = now + _YOUTUBE_CACHE_TTL_SECONDS
    return component


def check_cookies():
    from django.conf import settings
    cookies_file = settings.COOKIES_FILE
    try:
        present = cookies_file.exists()
    except OSError:
        present = False
    if present:
        # Contents are never inspected or reported -- presence only.
        return _status('healthy', detail='cookies file present')
    return _status('not_configured', detail='no cookies file configured')


def check_source_defaults():
    from common.logger import log
    from . import config
    try:
        errors = config.validate_source_defaults()
        opt_outs = config.source_defaults_star_opt_outs()
    except Exception:  # noqa: BLE001
        # Every expected configuration problem is already an entry in
        # `errors`; this is a bug in the check itself. Say so in the log
        # rather than letting _run_check() turn it into a silent unknown.
        log.exception('medianest_bridge: sourceDefaults check failed')
        return _status(
            'unavailable',
            detail='the source defaults could not be checked; see the bridge log',
        )
    if errors:
        return _status('unavailable', detail='; '.join(errors))
    if opt_outs:
        return _status('healthy', detail=(
            f'{", ".join(opt_outs)}: an explicit {{}} opts out of every '
            '"*" field'
        ))
    return _status('healthy')


def check_plex():
    try:
        from sync.choices import MediaServerType, Val
        from sync.models import MediaServer
        configured = MediaServer.objects.filter(
            server_type=Val(MediaServerType.PLEX),
        ).exists()
    except Exception:  # noqa: BLE001
        return _status('unknown', detail='plex configuration could not be queried')
    if not configured:
        return _status('not_configured', detail='no Plex media server configured')
    detail = 'a Plex media server is configured; reachability is not checked'
    if plex_scan_held():
        detail += '. Explicit Plex scans are held'
    return _status('unknown', detail=detail)


CHECKS = {
    'application': check_application,
    'database': check_database,
    'queues': check_queues,
    'workers': check_workers,
    'ytDlp': check_yt_dlp,
    'ffmpeg': check_ffmpeg,
    'storage': check_storage,
    'youtube': check_youtube,
    'cookies': check_cookies,
    'plex': check_plex,
    'sourceDefaults': check_source_defaults,
}

# Components whose degraded/unavailable status affects overall aggregation.
# "unknown" and "not_configured" never worsen the overall status (see
# module docstring).
_AGGREGATING_STATUSES = {'degraded', 'unavailable'}

_cache = {'expires_at': 0.0, 'components': None}


def _reset_cache():
    '''
        Test-only: forces the next collect_components() call to recompute,
        including the youtube probe's own separately-TTL'd cache (see
        check_youtube() -- it isn't swept up by the shared _cache dict
        above, so it needs resetting here too or a test could observe a
        stale probe result left over from an earlier test).
    '''
    _cache['components'] = None
    _cache['expires_at'] = 0.0
    _youtube_cache['component'] = None
    _youtube_cache['expires_at'] = 0.0


def collect_components():
    now = time.monotonic()
    if _cache['components'] is not None and _cache['expires_at'] > now:
        return _cache['components']
    components = {name: _run_check(check) for name, check in CHECKS.items()}
    _cache['components'] = components
    _cache['expires_at'] = now + _CACHE_TTL_SECONDS
    return components


def aggregate_status(components):
    if components.get('database', {}).get('status') == 'unavailable':
        return 'unavailable'
    if components.get('application', {}).get('status') == 'unavailable':
        return 'unavailable'
    for component in components.values():
        if component.get('status') in _AGGREGATING_STATUSES:
            return 'degraded'
    return 'healthy'
