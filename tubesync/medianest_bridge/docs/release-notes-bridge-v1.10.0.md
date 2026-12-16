# Release notes: `bridge-v1.10.0`

This release syncs the `KingInYellows/tubesync` fork from upstream `v0.18.4`
to upstream **`v0.19.4`** (`80b82997b1e049dced94bf614a31e0421ed2b39d`),
bringing upstream fixes, `django.tasks` (`django_tasks_db`), `huey[stats]`,
and `Source.audio_track` while preserving `medianest_bridge` contract
`1.9.0` parity and MediaNest's Plex/SQLite safeguards.

[Published December 15, 2026](https://github.com/KingInYellows/tubesync/releases/tag/bridge-v1.10.0)
from `84eb4cb7ffe912a5e4acda7fbf5248ba97456491` (#101).
The [release build](https://github.com/KingInYellows/tubesync/actions/runs/49487278971)
published this multi-platform image index for amd64 and arm64.

```text
ghcr.io/kinginyellows/tubesync@sha256:82329d335513c8820853fc731cf44fed194e65f11e5662a7e9810006cb82e29b
```

## What ships

1. **Upstream `v0.19.4` base (`UPSTREAM_SHA` = `80b82997...`).** Incorporates
   400 upstream commits including `django-tasks-db` for `save_media` /
   `make_source_directory` / `cleanup_huey_storage`, `huey[stats]`,
   `requeue_db_locked_tasks`, age-restricted cookies support, updated
   `bgutil-ytdlp-pot-provider` (`~= 2.0.2`), and upstream `sync` migrations
   (`0038_source_audio_track`, `0039_alter_metadata_options_alter_metadataformat_options`).
2. **Hourly feed scan gated off by default (ADR-0004).** `TUBESYNC_ENABLE_FEED_SCAN`
   defaults to `false` so upstream's hourly `scan_feed` Atom polling does
   not ingest Shorts/livestreams or bypass `index_schedule` and
   `TUBESYNC_INDEX_ONLY_SKIP_METADATA`. Set `TUBESYNC_ENABLE_FEED_SCAN=true`
   to opt in.
3. **Extended `/health/ready` worker & queue monitoring.** `check_workers()`
   and `check_queues()` now monitor both the four legacy `huey-*`
   services and the three `django-tasks-*` s6 services
   (`django-tasks-default` instances, `django-tasks-net-limited`,
   `django-tasks-huey`) with no contract schema change.
4. **SQLite 1-writer posture preserved.** `django-tasks-default` defaults to
   `1` worker when running on SQLite (overridable via
   `TUBESYNC_DJANGO_TASKS_WORKERS`, or scaled by core count when
   `DATABASE_CONNECTION` is set), alongside all existing MED-636 / MED-695
   SQLite lock safeguards and upstream's `requeue_db_locked_tasks`.
5. **Syslog retention & shutdown script aligned.** `hat-syslog-server/run`
   adopts upstream's `500000` / `100000` default row caps while keeping
   fork env overrides, `--ui-addr http://127.0.0.1:23020`, and
   `TUBESYNC_SYSLOG_DB_ARCHIVE=false` default; `hat-syslog-server/finish`
   respects `TUBESYNC_SYSLOG_DB_ARCHIVE=false` so `syslog.db.<N>` archive
   files are not created on stop.
6. **`BRIDGE_VERSION` bumped to `1.10.0`.** `GET /meta` reports `bridgeVersion`
   `"1.10.0"`, `tubesyncVersion` `"0.19.4"`, and `upstreamCommit`
   `"80b82997b1e049dced94bf614a31e0421ed2b39d"`.

## Contract

`1.9.0` (unchanged). Parity release against upstream `v0.19.4`; new
upstream fields such as `Source.audio_track` are not yet exposed on the
bridge API.

## Upgrade and rollback

Before upgrading, stop TubeSync and any other writers. During the same
maintenance window, copy the full `/config` directory, snapshot the media
dataset and back up the database in use.

- For local SQLite, include `db.sqlite3` and any WAL and SHM files in the
  configuration copy.
- If `DATABASE_CONNECTION` selects PostgreSQL or MySQL/MariaDB, take a
  consistent backup of that external database with its native backup tools.
  Copying `/config` alone leaves out the external database.

Verify the backups are restorable before upgrading. Keep the database
backup, configuration copy, media snapshot and previous image digest
together as one recovery point.

Upgrading from 1.9.0 applies two `sync` migrations (`0038` and `0039`),
21 `django_tasks_database` migrations and one `hueystats` migration.
Before resuming work, check `GET /api/medianest/v1/meta` from the MediaNest
host and confirm the database, workers and queues are healthy in
`GET /api/medianest/v1/health/ready`.

Returning to 1.9.0 requires a pre-upgrade database restore or a verified
reversal of the intervening migrations. Review [rollback requirements](https://github.com/KingInYellows/tubesync/blob/main/tubesync/medianest_bridge/docs/rollback.md)
before switching images.
