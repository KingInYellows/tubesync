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

Held startup leaves the download cache and its marker untouched. Include
the entire cache in the inventory and backup. When the configured yt-dlp
temporary directory is exactly `DOWNLOAD_ROOT/cache`, the protection command
recognizes an existing `cache/.ignore` only as an empty regular file with one
link. A nonempty marker, extra hard link, symbolic link or unknown transfer
artifact still blocks the seal. Preserve these inputs and investigate them
without editing or moving them to pass the check.

Either the cleanup hold or the worker hold suppresses automatic SQLite
vacuum on Django and Huey connections, queue schema conversion, the explicit
queue truncate checkpoint and syslog trimming or archiving on start and stop.
Use the existing journal mode on every start. SQLite can still create WAL and
shared-memory files, and the log server continues to record new events. Check
the effective database settings and preserve the entire set of files.

## Restricted startup and restart

1. Drain writers and stop the old consumers and schedulers. Stop competing
   deployments. Preserve the database, full config (including every queue and
   its SQLite sidecars), download tree and recovery material. Verify restore
   on an isolated copy. Environment changes cannot interrupt an in-flight job.
2. Complete approved schema work offline. Prepare directories for the runtime
   UID/GID. The worker hold runs only `migrate --check` at startup. A pending
   migration is a failed start. Both reset flags must be `False` (case insensitive) when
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
[reversible isolation](medianest-plex-registration.md) is separately performed
and verified. Check all running,
pending and scheduled scan work before any transition. The switch cannot
stop Plex's own scheduled, automatic or external scans.

## Cleanup containment

While held, the legacy source, video and folder delete routes return 409.
Both source deletion capabilities are false. Pending receipts stay pending
and the folder recovery, trash sweep and background deletion paths leave
their trees in place. Shared membership detach remains available through its
normal writer checks with files kept. No automatic removal of hidden sources,
expired media or missing playlist items runs. Already queued legacy downloads,
upgrades, renames and bulk sidecar refreshes stop before touching media.
New shared acquisitions use the generation-specific publication path. A
missing cached thumbnail may still be added, without replacing an older one.

The hold also stops task resets, result/history pruning, log rotation, legacy
metadata cleanup commands and the sidecar or Plex naming apply commands.
The log viewer database and queue results can grow. Monitor free space and
pause work before consuming the recovery reserve. A queue on a legacy schema
refuses startup instead of being converted. A hold is application containment.
Restrict shell access, maintain independently protected copies, disable
external disposal and verify all queue files, sidecars, results, pending jobs
and schedules before and after every start.

Before any restricted web start, verify offline that all five expected queue
databases are already provisioned. Check both the version 2 marker and the
current tables and columns on isolated copies with the matching sidecars.
A first open can commit tables before stamping the version. An interrupted
initialization, a missing queue or an older schema requires operator recovery.
Django can open queues before serving HTTP, even with only the worker hold.
Leave the service stopped and keep every file and sidecar. Do not clear
the hold, stamp a version, initialize over a queue or retry startup to repair
it. Reconcile the frozen set against the coordinated backup and qualify the
complete set on isolated copies before an approved recovery.

The readiness YouTube probe retains the legacy default when its setting is
absent. When supplied only the exact value `true` enables the probe, and the
worker hold always suppresses it.

## Private material and retries

Keep `DOWNLOAD_ROOT/.medianest-staging` outside every library and automated
cleanup root. It must support hard links into the library. Protect the entire
tree and the corresponding owner database together. A transfer uses a private
raw directory per generation. yt-dlp keeps the constituent streams, fragments
and uncut output. A completion hook anchors the input before metadata or
timeline processing. Caption attempts retain raw provider files separately
from the aligned VTT. A fulfilled publication retires a staging name only
when the identical inode is anchored by the published name. An uncertain
attempt with no verified transfer receipt stops for investigation. A rejected
probe stays private. Do not retry by removing evidence or resetting the owner.

Raw metadata responses may contain private URLs. Each attempt uses a private
`.medianest-raw-info-*` directory under `CONFIG_BASE_DIR`. Replaced pause,
source option and legacy inventory records retain their previous inodes in
private `.medianest-history` directories next to the active records. Back up
these directories and failed workspaces. The inventory builder moves an
active admission receipt into a private `.medianest-retired-*` directory
before touching history. If archival fails, admission stays closed and the
retired receipt remains there. Keep all of them indefinitely.
Allow for the private inputs and intermediate streams when budgeting space.
A retained hard link preserves a name on one device. Take independent backups
as well. Never use an inventory rebuild to check readiness.

## One supervised managed occurrence

This foreground operation is separate from worker release. It never starts a
consumer, claims the next queued task, schedules a scan or opens intake.
It needs one pre-indexed, eligible occurrence with exact provider metadata
and an eligible format. No discovery, metadata refresh or bulk retry is part
of this command.

After explicit authorization, keep all three holds at `true`, the YouTube
readiness probe at `false`, and independently confirm zero writers and
scans. Only during approved activation set `MEDIANEST_SINGLE_COPY=enabled` and
`MEDIANEST_BRIDGE_READ_ONLY=false` on compatible processes. Run as the app
user on the prepared image with its normal isolated storage and settings.
The operator must enforce the authorized stop time for the whole process
group, including child processes. The command rechecks the window after
rate-limit pacing and before starting video and caption requests. An active
provider call may outlive a check. Do not start if the window cannot cover
the work.

```sh
python /app/manage.py medianest_acquire_one \
  --source-id "$SOURCE_UUID" --media-id "$MEDIA_UUID" \
  --upload-id "$UPLOAD_ID" --creator-id "$CHANNEL_ID" \
  --policy-version "$POLICY_VERSION" --sponsor-block on \
  --expires-at "$APPROVAL_EXPIRY_UTC" --writers-drained --new --execute
```

For an approved reuse, substitute the exact new occurrence and source IDs
and replace `--new` with `--file-id "$FILE_UUID" --generation "$GENERATION"`.
Use the frozen policy from that transfer. Do not retry `--new` after an
uncertain result. Inspect the committed owner, generation, claims, receipts,
staged and final files, pending work and audit evidence first. Retain the
private JSON receipt. Check the timeline, requested captions, NFO identity,
reference count, file checksum and actual source memberships independently.
A complete video can have failed or unavailable captions. Pending caption
work does not schedule a continuation while workers are held. More than four
tracks or requests outside the approved occurrence need separate handling.

Close intake, restore read-only containment and compare the independent
worker, scan and queue evidence again. Existing queued work stays queued.
Reconcile it before any general worker release.
