# Legacy absence check for single-copy acquisition (MED-1052)

A missing Media row cannot prove absence. Run the index builder only during
an approved offline activation window on the correct mounted dataset. These
instructions do not activate a writer. Review [container restarts](#container-restarts)
before sealing the index.

1. Freeze source and file mutations. Stop enqueueing, drain all old workers
   and queues (including upgrades and delayed retries) and verify no other
   application, native source, importer or operator can write to this dataset.
   Confirm the expected existing download root and video mount independently.
   An empty substitute mount cannot certify itself. Reserve the root-level
   `.medianest-staging` directory exclusively for the new writer.
2. From the Django project directory run
   `python manage.py medianest_legacy_inventory --writers-drained`.
   The flag attests the drain and freeze. The command also rejects pending
   or running download and upgrade history and queued Huey transfers. It
   invalidates any earlier receipt before walking the root. Failed or
   interrupted scans leave new acquisition blocked.

   Both inventory and dataset protection stop with
   `LEGACY_REMOVALS_PENDING` if an earlier video list file removal remains
   unverified. Keep protection off and preserve the journal and files.
   Reconcile the original operation through the legacy bridge under a
   separately approved recovery procedure. Never mark the journal complete by
   hand. Repeat the drain and inventory after verification.
3. Check readiness and deploy only compatible writers before resuming.
   Keep the legacy layout frozen. Never run an older writer against this
   dataset. If the mount, layout, queue guarantees or writer set change,
   pause new work first and repeat the barrier and inventory before resuming.
   This is a snapshot, not a filesystem watcher. An untracked external
   addition after the barrier cannot be detected by a negative lookup.

The builder stores only a disposable SQLite index and readiness receipt
in the private configuration directory. It makes no change to ownership,
media records, memberships or library files. A full walk includes retained
video files after their sources disappear. It rejects unknown containers,
partial files, symlinks and unreadable or unidentified evidence. Only the
private managed staging directory is pruned. A reserved creator episode
can never be returned as a historical reference.

For a positive result at least two of the exact downloaded Media key,
terminal bracketed upload ID and YouTube episode NFO ID must agree with
no conflicting evidence. Without a Media row both file and NFO IDs are
required. Stale receipts or ambiguous IDs hold the affected upload. All
verified duplicate paths are returned together without choosing a winner.
Only an independently authorized playback lookup can use a reference.

For each new upload, `check_legacy` rechecks the mounted directories and
index receipt before and after a read-only indexed lookup. It checks
current Media evidence by indexed key and revalidates file and NFO
fingerprints. It never walks directories. More than 32 matches, changed
evidence or any missing prerequisite returns a retryable hold. Only
`outcome == 'new'` permits a new claim. Existing managed owners keep their
own generation and recovery rules, including the mount gate.

Run `python manage.py test medianest_bridge.tests.test_legacy_inventory`
with disposable settings. Tests include synthetic retained copies, competing
identities, damaged inventory, stale paths, workers and replacement mounts.

## Container restarts

TubeSync normally resets ownership and permissions recursively on startup.
Even an unchanged mode can give a file a new change timestamp. This
invalidates the sealed inventory, including the evidence for existing
media files. Before sealing, rehearse startup with both
`TUBESYNC_RESET_CONFIG_DIR=False` and `TUBESYNC_RESET_DOWNLOAD_DIR=False`.
Keep both values on every restart. When a legacy inventory receipt exists
in `/config`, the config initializer refuses a reset of either directory.

With the config reset off, the initializer checks the existing `/config`
directory and its `cache`, `media`, `state`, `tasks` and `tubesync` directories
as the service user. Each must be a real directory, owned by the configured
user and group, with read, write and search access. The check does not
create or repair these paths. Verify all mounts, access to individual files
and dataset identity independently. Other services can still write logs,
run migrations and start workers. Worker and scan holds remain separate.

Check file identities and the inventory receipt through a disposable
restart and recreation. A changed receipt or mount is a hold. Keep writers
stopped and verify the original storage. Never edit a receipt to make
a failed check pass.
