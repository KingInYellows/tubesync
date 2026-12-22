# TubeSync bridge rollback

## Check schema compatibility first

For [bridge 1.12.0](release-notes-bridge-v1.12.0.md), retain migration
`0006` and the registration archive, including restore records. Keep
scans disabled and preserve all five queues with sidecars. A protected or
partially adopted dataset needs a compatible held build and the matching
operator state. Never drop the archive, unseal protection, reverse a schema
migration or point an older writer at this dataset to recover service.

**Never start legacy writers on a protected dataset**, even when single-copy
writes are paused. For the [bridge 1.11.0 upgrade](release-notes-bridge-v1.11.0.md#upgrade-and-rollback),
keep both services' writes and workers stopped until a compatible pair has
been verified against the current schema, ownership records and media.
Preserve removal receipts and reconcile pending operations on both sides
before any coordinated restore. Reversing the new table migrations can
destroy ownership and recovery evidence.

**After the [1.10.0 upgrade](release-notes-bridge-v1.10.0.md#upgrade-and-rollback),
do not start 1.9.0 against the upgraded database.** Both versions implement
HTTP contract 1.9.0, but the upstream database schema changed.

1. Identify the running and target builds in the [compatibility matrix](compatibility-matrix.md).
   Compare the running bridge's `GET /api/medianest/v1/meta` response with
   the target release's upstream commit and contract.
2. Review migrations between the two commits, including upstream apps and
   the bridge's [own migrations](../migrations/). The
   [migration test](../tests/test_migrations.py) checks for model changes
   missing a migration. It cannot establish downgrade compatibility.
3. If the older image cannot use the current schema, stop new work and
   preserve the current database, configuration and media before recovery.
   Reconcile writes since the backup. For an exact return, restore the
   pre-upgrade database (including a separate external database backup
   when applicable), configuration and media from the same recovery point.
   A restore can discard newer work. If considering a migration reversal,
   rehearse it on an isolated copy first. Keep TubeSync stopped until the
   restore or reversal is complete and verified.

## Image-level rollback

Require evidence that the target build can **read and write** the current
database and handle the existing media state. Rehearse source creation and
updates on an isolated database copy with disposable media. If compatibility
is unknown or a write fails, stop and follow the schema recovery steps above.

For example, [sync migration 0038](../../sync/migrations/0038_source_audio_track.py)
adds a required `audio_track` column. Its default lives in Django. Older
builds omit the column when inserting a source, so inserts can fail even
when reads succeed. Never use an image-only rollback across this change.

Follow the
[MediaNest two-host procedure](https://github.com/KingInYellows/medianest/blob/main/docs/deployment/two-host-rollback.md)
for containment, backups and restore order. If both applications need to
move back, roll back MediaNest first.

Use the recorded repository digest for the previous working image. Check
the resolved Compose image, mounts, database journal mode and service
configuration before starting TubeSync. Verify the expected bridge version,
worker and queue readiness, and MediaNest connectivity before resuming work.

## Configuration compatibility

- **Configuration drift between versions.** If a rolled-back-to version
  predates an environment variable a newer version introduced (see
  `medianest_bridge/README.md`'s "Environment variables" table), that
  variable is simply unread by the older code. Metadata-only variables
  are then inert. Security-affecting ones are not: rolling back past
  `MEDIANEST_BRIDGE_ALLOWED_CIDRS` or `MEDIANEST_BRIDGE_READ_ONLY`
  disables those gates even though bearer auth still runs. Confirm the
  rollback target still enforces CIDR allowlisting and read-only writes
  before treating the extra env as leftover config.
