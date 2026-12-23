# Release notes for `bridge-v1.11.0` (unpublished draft)

> **Status, 2026-12-23:** no longer a draft. `bridge-v1.11.0` is tagged on
> `99e090f` and was published 2026-12-21. The text below is as written before
> publication.

The bridge reports `1.11.0` at `GET /api/medianest/v1/meta` and implements
contract `1.10.0` on upstream TubeSync `v0.19.4`. The previous bridge
release, `1.10.0`, implemented contract `1.9.0`.

## What changes

MediaNest can request specific source occurrences and read single-copy
capabilities. With separate activation, managed sources can share one
upload while retaining each source membership. The bridge adds stable
creator episode numbers, queue and file evidence, household SponsorBlock
policy and verified removal for a specific file generation. A policy
setting alone cannot establish whether a segment was cut.

Upgrading does not protect a dataset or adopt existing files. Adoption
remains limited to synthetic rehearsals. Historical transfer policy may
be unknown.

## Upgrade and rollback

1. Rehearse the upgrade and coordinated restore on disposable data. Freeze
   both services' writes, drain retries and stop workers. Preserve both
   database backups, configuration, media and image digests together.
   Include SQLite WAL and SHM files where present. Back up any external
   database separately. Record the digest and source revision of each
   image. A version string alone does not identify a build.
2. Verify **before startup** that workers and automatic scans will stay
   stopped during the upgrade. The standard image runs migrations and
   starts consumers. `MEDIANEST_BRIDGE_READ_ONLY=true` blocks bridge
   writes and protected acquisition. Workers and legacy downloads can
   still run. For a legacy installation keep `MEDIANEST_SINGLE_COPY`
   unset on every replica. Setting it to `enabled` before protection can
   interrupt managed downloads even when both capability flags are false.
   Check the [prepared volumes](https://github.com/KingInYellows/tubesync/blob/main/tubesync/medianest_bridge/docs/legacy-inventory.md#container-restarts)
   before sealing inventory. A receipt under `/config` requires both
   `TUBESYNC_RESET_CONFIG_DIR=False` and `TUBESYNC_RESET_DOWNLOAD_DIR=False`
   to prevent recursive permission resets on restart.
3. From `bridge-v1.10.0`, expect `sync.0040_creator_episode` and
   `medianest_bridge.0002` through `0005`. They create seven empty tables
   without backfilling media. Verify the schema and existing files before
   resuming work. On an unprotected dataset, check
   `/api/medianest/v1/capabilities` for `singleCopy=false` and
   `singleCopyWrites=false` on every replica.
4. Before any later protection step, reconcile outstanding operations on
   both sides, including lost replies to completed legacy deletions.
   Protected datasets require compatible readers and writers even when
   paused. Never run legacy writers against them. If compatibility is
   uncertain, keep writes frozen and follow the
   [rollback guide](https://github.com/KingInYellows/tubesync/blob/main/tubesync/medianest_bridge/docs/rollback.md).
