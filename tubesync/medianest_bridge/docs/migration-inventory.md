# Existing-video inventory v1 (MED-1069)

Use only with an authorized, frozen offline copy. The Python entry point
`medianest_bridge.migration_inventory.inventory` has no HTTP route, automatic
startup hook, readiness update, source creation, provider call or task dispatch.
It requires an initialized Django application with separate offline queues.
Starting a Django process can itself initialize queue databases, so never
bootstrap a new process against production stores to take this snapshot.

## Inputs and continuation

- Pass the absolute configured download root, exact dataset ID, independently
  attested `expected_mounts` (relative path to device and inode pair, including
  `.`, the configured video prefix when enabled and any nested mounts) and the
  complete `bridge_sources` set of confirmed source UUIDs. Never infer these
  from names or self-certify an empty mount. Unlisted rows are native controls.
- Specify a fresh absolute `checkpoint` file inside a private 0700 directory
  outside every scan root and source database directory. Reserve this directory
  for one trusted operator and one inventory process. The 0600 SQLite cache
  contains sensitive path and identity evidence. Protect any export the same
  way. Do not publish it or return paths in diagnostics.
- Supply a trusted, local, read-only `probe(fd)` returning `tracks` and `cut`
  as stable comparison strings, positive integer `durationMs` and boolean
  `integrityVerified`. Change `probe_version` when implementation or policy
  changes. An omitted probe leaves every video held. The tests probe synthetic
  bytes only. No decoder is certified for production here.
- Call again with identical inputs when `errors` equals `["page-pending"]`.
  Each call visits up to `limit` new files/directories (default 500, max
  10,000). Hashing uses 1 MiB reads with a default 32 MiB/s budget. The
  metadata budget defaults to 500 entries/s. The current file restarts on
  interruption. The last page also verifies every recorded generation.
  Each page rechecks the catalog. Limits are 250,000 entries, 16,384 children
  per directory, 100,000 rows per query and 4,096 tasks per queue state.
  Exceeding any limit blocks completion. No truncated result proves absence.
- Treat every other incomplete response as unknown. Investigate inaccessible
  files, symlinks, missing mounts, unsupported evidence or changed inputs.
  Start a fresh checkpoint after drift. Only consume a complete export from
  the same frozen target. Revalidate before taking any action.

## Result

A complete response contains `version: 1`, `dataset`, `complete: true`,
`errors`, `media`, `files`, `jobs`, `removals`, `ownerModel`, `managed`,
`episodes`, `occurrences` and `sharedRemovals`. Registration of the
single-copy tables allows read-only reconciliation. An absent ownership model
cannot authorize adoption. Capability checks remain separate.

A video row includes exact `uploadId` and `creatorId` fields, candidate IDs, relative
path, media and source UUIDs, generation, SHA-256, size, time and storage
evidence, ownership, sidecar paths, probe evidence and holds. Missing files
are distinguished from an unknown path in catalog `presence`. Orphaned files
remain held even when the terminal bracketed ID, NFO or per-video metadata
agree. Shared sidecars carry all matching video paths. Source artwork remains
independent. The provider field `uploader_id` helps detect conflicting
identity evidence and is absent from the export. Completed or in-flight removal evidence requires reconciliation.

Equal SHA-256 values never establish upload identity or physical savings.
Group hard links by device and inode. Linux FIEMAP shared extents are a
separate signal. Unsupported or incomplete evidence is null. Block counts
cannot measure snapshot retention or future reclaimed bytes.

Run `python manage.py test medianest_bridge.tests.test_migration_inventory`
from the Django directory with disposable SQLite settings. The capability
test exercises a real creator reservation only when both the ownership and the
creator models exist (both are now on `main`). If either set is missing, it
checks the disabled state instead.

Read SQLite Huey queues only from a frozen, checkpointed offline copy.
The normal worker connection initializes storage and can vacuum files, so
the inventory opens those queue databases with SQLite immutable read-only
mode. A nonempty WAL, rollback journal, missing store or changed stamp
invalidates the snapshot. Never apply this mode to an active writer.
