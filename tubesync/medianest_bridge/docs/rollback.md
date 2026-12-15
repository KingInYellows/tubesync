# TubeSync bridge rollback

## Check schema compatibility first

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
   Reconcile writes since the backup. Restore the paired pre-upgrade
   configuration and media for an exact return, or rehearse and verify a
   migration reversal on an isolated copy before considering it in production.
   A restore can discard newer work.

## Image-level rollback

Only use an image-only rollback if the previous build can read the current
database and media state. Follow the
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
