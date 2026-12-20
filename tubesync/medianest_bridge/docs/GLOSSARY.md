# TubeSync MediaNest Fork

Domain vocabulary for maintaining the `KingInYellows/tubesync` fork and `medianest_bridge` integration alongside upstream `meeb/tubesync`.

## Language

**Upstream Base**:
The exact `meeb/tubesync` commit or release tag that the fork trunk currently tracks and builds upon.
_Avoid_: upstream head, latest upstream

**Fork Delta**:
The set of fork-owned files and explicitly tracked modifications to upstream files required by `medianest_bridge` and MediaNest operational invariants.
_Avoid_: fork patch, local diff

**Zero Upstream-App Migrations** (historical):
Through `bridge-v1.10.0`, the fork kept its own migrations in `medianest_bridge`. The creator reservation tables introduce a fork migration in an upstream app, `sync.0040_creator_episode`.
_Avoid_: zero migrations, migrationless fork

**Feed Scan**:
Upstream's hourly polling of YouTube Atom feeds (`videos.xml`) to discover new uploads outside scheduled full-source indexing.
_Avoid_: RSS crawl, fast index

**Rollback Floor**:
The oldest bridge image release that can safely run against the database without reversing schema migrations or restoring a pre-upgrade backup.
_Avoid_: minimum tag, downgrade limit
