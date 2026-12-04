# Release notes: `bridge-v1.8.0`

This release lets MediaNest count a channel's videos before it adds the
channel, so an admin can approve big ones first. Each channel can include
its Shorts and livestreams, an admin can limit a source to recent videos,
the current download settings can be applied to every source, and every
source reports how much disk it uses. It also carries the retry and skip
race fixes from #92.

Tagging and image publication are human-gated actions for the repository
owner. This file was written after the tag, so it records what the tag
contains and what was verified.

## What ships

1. **`POST /sources/preview`** (MED-814). Counts the tabs the request
   names (Videos by default, Shorts and livestreams on request, or a
   playlist's own list). It lists flat through TubeSync's own egress and
   stops at `limit + 1` entries per tab (`limit` 1 to 500). It persists
   nothing and works in read-only mode. `404` when YouTube has no such
   source, `503` when the lookup fails.
2. **Source choices** (MED-814, MED-815). `includeShorts`,
   `includeLivestreams` and `downloadCapDays` (30, 180, 365 or null) work
   on `POST /sources` and `PATCH /sources/{sourceUuid}`, and
   `Source.settings` reports them. `includeLivestreams` maps to TubeSync's
   `index_streams` and `downloadCapDays` to `download_cap`. Turning a tab
   on asks for an index at once, unless the source is paused. Either tab
   choice on a playlist is a `400`.
3. **Shorts without a migration.** The Shorts choice is a JSON record per
   source under `<config>/medianest-bridge/options/`, next to the pause
   records. `Source.indexes_shorts()` reads it, and `index_media()` and
   `index_metadata_keys()` include the Shorts tab when it is on. The fork
   still adds no migrations.
4. **`POST /sources/reapply-defaults`** (MED-817). Applies the current
   `MEDIANEST_BRIDGE_SOURCE_DEFAULTS` to every `acq-src-` source and leaves
   the per-source fields alone (schedule, pause, cap, tabs, filters). It
   never downloads a video again and never renames a file: a source whose
   new settings would move a downloaded file comes back as `needsRename`,
   and one with a download running as `busy`.
5. **`Source.sizeBytes`** (MED-824). The sum of the downloaded file sizes
   of the source's videos.
6. **Retry and skip races** (#92, MED-851). A repeat retry no longer
   queues extra metadata fetches. A skip made while TubeSync fetches
   metadata, refreshes formats, saves a thumbnail or is about to start a
   download is no longer lost or downloaded anyway. A retry always uses
   the manual download with its retry policy, and a resume whose save
   fails can be resumed again.
7. **`GET /capabilities`** reports the new capabilities, and
   **`BRIDGE_VERSION` is `1.8.0`**, so `GET /meta` shows "bridge 1.8.0".

## Contract

`1.8.0`. Additive: the new routes and source fields are optional and
feature-detected through `GET /capabilities`. MediaNest v1.6.0 and older
never call them. Against `bridge-v1.7.0`, MediaNest v1.7.0 behaves as
v1.6.0 did for these features: no Shorts or livestream boxes, no count
before adding, no approvals, no size.

## Known limits

- Turning a tab off on a source with TubeSync's `delete_removed_media` on
  (off in the built-in profile) lets TubeSync's next index remove that
  tab's videos, as it does for anything that leaves a channel.
- If a source's Shorts record under `<config>/medianest-bridge/options/`
  can't be read, the bridge logs a warning and treats Shorts as off. With
  `delete_removed_media` on, the next index can then remove that source's
  Shorts. Restore the record (or turn Shorts on again from MediaNest)
  before that source is indexed.
- The preview is a count up to `limit + 1`, not a full channel size.

## Tag and release

- Bridge PRs: #92 (races) and #93 (contract 1.8.0); #94 re-vendored the
  contract from MediaNest `main` after MediaNest #3707 merged (`31c5fdd`).
- `bridge-v1.8.0` is tagged on `39d58b7`, the `main` commit that merged
  #94. The "MediaNest Bridge Release Image" run for the tag succeeded (run
  47210550252, 2026-12-03 22:07Z).
- MediaNest v1.7.0 is the release it pairs with.

## Upgrade and rollback

No migrations and no new settings. Recreate the container on the new
image, before upgrading MediaNest. Rolling back to `bridge-v1.7.0` hides
the new features in MediaNest (`/capabilities` no longer reports them).
The Shorts records under `<config>/medianest-bridge/options/` stay on
disk; `bridge-v1.7.0` ignores them, so those channels go back to their
Videos tab until the bridge is upgraded again. On a source with
`delete_removed_media` on, that means the next index can remove its Shorts,
as when the tab is turned off. Turn `delete_removed_media` off on those
sources before rolling back if you want to keep them. Livestream and
"recent only" choices are TubeSync's own fields and keep working.
