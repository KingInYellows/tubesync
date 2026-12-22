# TubeSync operator holds

Apply the same environment to **all** web, worker and command processes. Three
independent switches default to legacy operation when unset or exactly
`false`. Every other value, including an empty or misspelled value, holds the
corresponding action. Use the literal values below for a restricted start.

```dotenv
MEDIANEST_WORKERS_HELD=true
MEDIANEST_CLEANUP_HOLD=true
MEDIANEST_PLEX_SCAN_HOLD=true
TUBESYNC_RESET_CONFIG_DIR=False
TUBESYNC_RESET_DOWNLOAD_DIR=False
MEDIANEST_BRIDGE_READ_ONLY=true
MEDIANEST_BRIDGE_YOUTUBE_PROBE_ENABLED=false
```

Keep the existing single-copy policy appropriate to the dataset. The holds
do not authorize activation or removal. Keep the cleanup hold through rollback
and recovery. Never run an older writer against a protected dataset.

## Restricted startup and restart

1. Drain writers and stop the old consumers and schedulers. Stop competing
   deployments. Preserve the database, full config (including every queue and
   its SQLite sidecars), download tree and recovery material. Verify restore
   on an isolated copy. Environment changes cannot interrupt an in-flight job.
2. Complete approved schema work offline. Prepare directories for the runtime
   UID/GID. The worker hold runs only `migrate --check` at startup. A pending
   migration is a failed start. Both reset flags must be exactly `False` when
   the cleanup or worker hold is active.
3. Recreate with the settings above and the image's unmodified entrypoint.
   Before s6 compiles the service graph the entrypoint parks the two consumer
   bundle activation markers in the container layer. They stay parked on
   restart. No volume holds these markers. The web application, local health
   check and supervisor status remain available. Native mutation routes and
   worker launch commands refuse work. The bridge has its own read-only gate.
4. Confirm no worker PID, wanted-up service, dynamic worker instance, periodic
   firing, running job or new provider request. Check the seven worker services
   and the queues themselves. Readiness reports the worker hold, measured
   positive PIDs and queue pause observations. Unknown evidence still needs
   investigation. Opening Django can initialize queue storage even for a
   read-only command. Compare queue contents and retain SQLite sidecars.
5. To release workers only after approval, recreate with
   `MEDIANEST_WORKERS_HELD=false`. Keep cleanup and scan holds independent.
   A container with parked markers refuses an in-place unhold. Verify active
   consumers and queues. To reapply the hold, drain and recreate again.

## Explicit scans

`MEDIANEST_PLEX_SCAN_HOLD=true` stops Plex dispatch at enqueue time, queued
execution and HTTP request time. It also freezes native server registration
changes. Jellyfin dispatch is independent. A configured Plex server still
reports `unknown` reachability. Only zero actual Plex registrations reports
`not_configured`. The hold neither changes registration records nor empties
queued tasks. If a release needs zero registrations, keep it blocked until
reversible isolation is separately performed and verified. Check all running,
pending and scheduled scan work before any transition. The switch cannot
stop Plex's own scheduled, automatic or external scans.
