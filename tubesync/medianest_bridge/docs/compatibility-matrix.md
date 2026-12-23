# Compatibility matrix (T5)

Three pins and one matrix, each with a single canonical source so none of
them can silently drift against each other.

## 1. Upstream base

**the value in `medianest_bridge/docs/UPSTREAM_SHA`** -- the `meeb/tubesync`
commit this fork was branched from, confirmed identical to `origin/main`
and `upstream/main` at fork creation time (T1 upstream audit). Not
duplicated as a literal SHA here (this table is a living reference, not a
point-in-time snapshot -- see "Single canonical source" immediately below):
a re-pin only has one file to update.

Single canonical source in this repo: `medianest_bridge/docs/UPSTREAM_SHA`
(one line, nothing else). Read from that file by:

- `medianest_bridge/docs/migration-upgrade-proof.md`'s reproducible
  procedure (item 2's upstream-base checkout).
- `.github/workflows/medianest-bridge-release.yaml`'s `MEDIANEST_BRIDGE_UPSTREAM_SHA`
  build-arg, which the `Dockerfile`'s `ARG`/`ENV` wiring (T5) plumbs into
  `GET /meta`'s `upstreamCommit` field at runtime (see
  `medianest_bridge/docs/image-build-proof.md`).

This value changes only when the fork deliberately re-syncs against a
newer upstream commit -- see `medianest_bridge/docs/upstream-sync.md` for
that process, which updates this one file rather than the several places
that used to hardcode the literal SHA before T5.

## 2. Fork delta (the bridge branch chain)

Each slice was a stacked PR against `KingInYellows/tubesync`, building on
the previous slice's branch tip. All five merged on 2026-08-22, and the
bridge now lives on `main`:

| Slice | Branch | PR | Scope |
| --- | --- | --- | --- |
| T1 | `feat/medianest-bridge-foundation` | #1 | Diagnostics endpoints (`/health/live`, `/health/ready`, `/meta`, `/capabilities`) + bearer-token auth skeleton. |
| T2 | `feat/medianest-bridge-read-api` | #2 | Read-only `/sources` and `/sources/{uuid}` (+ media) endpoints, backed by `mapping.py`'s pure Source/Media -> contract-schema functions. |
| T3 | `feat/medianest-bridge-write-api` | #3 | The contract's three write endpoints: `/sources/validate`, `POST /sources`, `POST /sources/{uuid}/sync`. |
| T4 | `feat/medianest-bridge-hardening` | #4 | Operational hardening: deeper readiness checks, error-detail redaction, structured request/audit logging, migration/upgrade proof. One post-review fix-up commit closed a verifier FAIL (universal error-detail sanitization, a redaction regex bug, two other LOWs). |
| T5 | `feat/medianest-bridge-release` | #5 | Release image: build-time `upstreamCommit` wiring, a fork-owned (not upstream-modifying) publish workflow, this compatibility matrix, AGPL verification, the upstream-sync process, and rollback evidence. |

T1–T5 added no migrations to upstream apps. The
[historical upgrade rehearsal](migration-upgrade-proof.md) covers the
schema through `bridge-v1.10.0`. `bridge-v1.11.0` adds a fork migration in
`sync` for creator episodes and four migrations in `medianest_bridge`, and
`bridge-v1.12.0` adds `medianest_bridge.0006`.

## 3. Bridge contract version

**`bridge-openapi.v1.yaml` @ `35a9c069fe4f1512ff7b606c33c0c2a11c7efa76`**
(the 1.0.0 baseline, kept for history; canonical source:
`KingInYellows/medianest`, `docs/planning/tubesync-integration/bridge-openapi.v1.yaml`), vendored
read-only into `medianest_bridge/contract/bridge-openapi.v1.yaml`. `info.version:
"1.0.0"` inside that file at that commit; contract 1.7.0 was
re-vendored from MediaNest `d31f9ab` as its header records
(adds `GET /download-queue` and the optional `readDownloadQueue` capability; 1.6.1, MED-816, added the optional, nullable `Source.nextCheckAt`;
1.6.0, MED-809/810/813, added source pause and schedule, video retry and skip,
and `MediaItem.failureKind`; 1.5.0, MED-730, added `POST /videolists`, `POST
/sources/{sourceUuid}/videos` and `DELETE /sources/{sourceUuid}/videos/{videoId}`;
1.4.0, MED-657, added `DELETE /sources/{sourceUuid}` and `DELETE
/folders/{sourceKey}`; 1.3.0, MED-635, added the optional, nullable `Source.title`; 1.2.0,
MED-623/MED-624, added `ComponentStatus.reason` and `latestVersion` -- see
the README's "Contract" section). This is the contract version, not the release
version: `GET /meta`'s `bridgeVersion` field (`config.py::BRIDGE_VERSION`)
reports the bridge release (`1.1.0` for `bridge-v1.1.0`, `1.2.0` for `bridge-v1.2.0` and its untagged `bridge-v1.2.1` rebuild, `1.2.2` for `bridge-v1.2.2`, `1.2.3` for `bridge-v1.2.3`, `1.3.0` for `bridge-v1.3.0`, `1.3.1` for `bridge-v1.3.1`, `1.4.0` for `bridge-v1.4.0`, `1.4.1` for `bridge-v1.4.1`, `1.4.2` for `bridge-v1.4.2`, `1.4.3` for `bridge-v1.4.3`, `1.4.4` for `bridge-v1.4.4`, `1.5.0` for `bridge-v1.5.0`, `1.6.0` for `bridge-v1.6.0`, `1.6.1` for `bridge-v1.6.1`, `1.7.0` for `bridge-v1.7.0`, and likewise from `1.8.0` through `1.12.0`; the exceptions are `bridge-v1.0.1`, which reports `1.0.0`, and `bridge-v1.5.1`, which reports `1.5.0`), which can move
ahead of the contract for additive or internal changes. Full re-vendor history is in
`medianest_bridge/README.md`'s "Contract" section; not repeated here to
avoid a second place that can drift out of sync with the first.

### Contract 1.11.0 · MED-1068

[Bridge 1.12.0](release-notes-bridge-v1.12.0.md) implements the
[historical provenance extension](../contract/single-copy.v1.11.json).
Upgrade the reader before adopting any file. Keep the same upstream pin.
Verify the runtime bridge version separately from the contract version,
the fork revision, the platform image digest and the upstream base.
The registration archive requires migration `medianest_bridge.0006`.
The supervised operator interface has no public HTTP mutation endpoint.

### Contract 1.10.0 · MED-1049

The [vendored contract](../contract/bridge-openapi.v1.yaml) and
[examples](../contract/single-copy.v1.10.json) specify the single-copy
extension implemented by [bridge 1.11.0](release-notes-bridge-v1.11.0.md).
Release 1.10.0 implements contract 1.9.0. Inspect the capability flags to
determine whether a dataset is protected and whether writes are available.

| Client | Server | Expected behavior |
| --- | --- | --- |
| Old | Old or never activated | Legacy APIs on unprotected data. |
| New | Old, absent flags | Read historical data. Refuse shared operations. |
| Old | Active or paused after activation | Drain before activation. Preserve reads and reject unsafe file, folder, cut or transfer requests. |
| New | `singleCopy=true`, `singleCopyWrites=false` | Preserve ownership and allow protected reads. No new claims or shared mutations. |
| New | Both flags true | Require explicit local enablement, normal eligibility, authorization and policy checks. |
| New | Invalid flags, incomplete replies or conflicting evidence | Hold affected work. Never infer playability, another download or deletion. |

Existing index, add and retry operations attach or join once by exact upload
ID. A removal replay uses the same key, source, occurrence, upload, file and
generation. Only an explicit verified result proves removal of that file and
its sidecars. Never downgrade to legacy writers on a protected dataset.

## 4. Compatibility matrix -- bridge API v1 <-> MediaNest milestones

The contract's own `info.description` states plainly what this matrix
formalizes: request/response shapes in `bridge-openapi.v1.yaml` are
"load-bearing for T1-T3 (tubesync fork) and M3-M4 (MediaNest)
implementers," and `/sources/{sourceUuid}/media`'s response shape is
separately pinned by ADR-0006 §4 as "the interface M6's Plex
reconciliation consumes."

**Scope note, stated plainly rather than assumed**: this matrix's
TubeSync-side ("Implemented in this fork") column is directly verifiable
from this repository -- endpoint code, tests, and the vendored contract
itself. Its MediaNest-side milestone descriptions are quoted from what the
vendored contract states MediaNest consumes; this repository has no
visibility into MediaNest's actual M1-M6 implementation *status* (only
TubeSync's own side is this agent's assigned scope, per this program's
repository-boundary rules -- see the workspace `CLAUDE.md`). Confirming
which MediaNest milestones are actually complete against this contract
version is the MediaNest repository's own verification to make, not
something asserted here.

| Contract endpoint | Implemented in this fork | MediaNest consumer (per contract/ADR) |
| --- | --- | --- |
| `GET /health/live`, `GET /health/ready`, `GET /meta`, `GET /capabilities` | T1 | Provider-readiness/version negotiation, covered by the contract's general "T1-T3 / M3-M4" framing above -- not pinned to a more specific milestone by the contract or any ADR this repo has visibility into. |
| `GET /sources`, `GET /sources/{sourceUuid}` | T2 | Source lookup/adoption flow. |
| `POST /sources/validate` | T3 (slice-1 scope: `SourceForm` field-level checks + `validate_url()` shape cross-check only -- no directory-traversal/media-format checks, no network calls; DECISIONS #27) | Pre-submission validation in MediaNest's playlist-submission UI. |
| `POST /sources` | T3 | Source creation/adoption. |
| `POST /sources/{sourceUuid}/sync` | T3 | Sync-now trigger. |
| `POST /sources/resolve` (contract 1.1.0, optional) | MED-589 (`@handle`/`c/`/`user/` URL -> `UC...` ID, one yt-dlp lookup on TubeSync's egress; `resolveChannelHandle: true`) | Channel-handle URL submission: MediaNest calls it only when `/capabilities` reports the flag. |
| `DELETE /sources/{sourceUuid}?deleteFiles=<bool>`, `DELETE /folders/{sourceKey}` (contract 1.4.0, optional) | MED-657 (TubeSync's own delete via `sync/source_delete.py`, files kept by default; folder delete limited to `acq-src-<key>`; `deleteSource` and `deleteSourceFiles: true`) | Removing a YouTube source (MediaNest ADR-0022): MediaNest offers each action only when `/capabilities` reports its flag. |
| `POST /videolists`, `POST /sources/{sourceUuid}/videos`, `DELETE /sources/{sourceUuid}/videos/{videoId}?deleteFiles=<bool>` (contract 1.5.0, optional) | MED-730 (`medianest_bridge/videolist.py`: a video list is a playlist-type source keyed `medianest-videolist-<suffix>` that never indexes; a video being downloaded answers 409 `MEDIA_BUSY`; `oneOffVideoDownload: true`) | Single videos added by link, one Plex show per MediaNest group (MediaNest ADR-0030): MediaNest offers them only when `/capabilities` reports the flag. |
| `GET /download-queue` (contract 1.7.0, optional) | `medianest_bridge/download_queue.py`: waiting videos and active download titles per source, read from local TubeSync and Huey state; it does not enqueue work or contact YouTube; `readDownloadQueue: true` | The YouTube download queue view on MediaNest's Home and YouTube pages (MediaNest PR #3642): MediaNest reads it only when `/capabilities` reports the flag. |
| `GET /sources/{sourceUuid}/media` | T2 (list), response shape ADR-0006 §4-pinned | **M6's Plex reconciliation consumes this directly, per ADR-0006 §4** -- this response shape "MUST NOT change without an ADR amendment" (contract's own words, quoted, not paraphrased). |

Endpoints the contract explicitly defers (out of v1.0.0 scope, per the
contract's own `info.description`): media enable and task listing
(`DELETE` sources arrived in contract 1.4.0; `PATCH` sources and media
retry/skip in 1.6.0). None of these exist anywhere in this fork; `GET /capabilities`' `false` flags for each are the bridge's own
truthful statement of that (see `medianest_bridge/README.md`'s
"Endpoints" section).

## 5. Release rows

One row per `bridge-v*` tag. Added at release-readiness time; the tag itself
is created by the repository owner.

| Bridge tag | Fork commit | `UPSTREAM_SHA` (upstream version) | Contract | MediaNest min | Notes |
| --- | --- | --- | --- | --- | --- |
| `bridge-v1.0.0` | fork `main` after PR #9 merges (docs-only on top of `c802ff5e1efd49640bc32c1c460455041476e57a`; bridge code identical to that SHA) | `3b9d72f28dda9c931776f76e7428a72a24a57f82` (v0.18.3 era; 85 behind v0.18.4 at tag time, rehearsal merge clean) | `bridge-openapi.v1.yaml` `1.0.0` | `v1.0.0-rc2` (proposed) | See `release-notes-bridge-v1.0.0.md`. yt-dlp/FFmpeg resolved at build time (not source-pinned). |
| `bridge-v1.0.1` | `049a6b230db286cf17c12e5e733fe9acb55fff4b` (#14) | `3b9d72f28dda9c931776f76e7428a72a24a57f82` | `bridge-openapi.v1.yaml` `1.0.0` | `v1.0.0-rc9` | Index-only sources skip per-item metadata and thumbnail fetches. Paired with MediaNest `v1.0.0` GA. `BRIDGE_VERSION` still read `1.0.0` in this build. |
| `bridge-v1.1.0` | fork `main` after the release-prep PR merges | `3b9d72f28dda9c931776f76e7428a72a24a57f82` | `bridge-openapi.v1.yaml` `1.0.0` (additive `sourceDefaults` component) | `v1.0.0` (MediaNest `v1.1.0` requires this tag) | See `release-notes-bridge-v1.1.0.md`. Plex TV library NFO sidecars, date-based episode numbering, configurable source defaults, sidecar backfill command. |
| `bridge-v1.2.0` | fork `main` after the release-prep PR merges | `3b9d72f28dda9c931776f76e7428a72a24a57f82` | `bridge-openapi.v1.yaml` `1.1.0` (additive `POST /sources/resolve`, optional `resolveChannelHandle`) | `v1.0.0` (handle URLs need MediaNest `v1.1.0`, which includes #2783; older MediaNest ignores the flag) | See `release-notes-bridge-v1.2.0.md`. Channel `@handle`/`c/`/`user/` URL resolution. |
| `bridge-v1.2.2` | fork `main` after the release-prep PR merges | `3b9d72f28dda9c931776f76e7428a72a24a57f82` | `bridge-openapi.v1.yaml` `1.2.0` (additive, optional `ComponentStatus.reason`/`latestVersion`) | `v1.0.0` (MediaNest with #3082 shows the reasons; older MediaNest ignores them) | See `release-notes-bridge-v1.2.2.md`. A new yt-dlp release no longer pauses downloads, stopped consumers report down, self-refreshing image and `bridge-stable` tag, best-available fallback for new sources, playlist posters. `bridge-v1.2.1` was an untagged yt-dlp rebuild of `bridge-v1.2.0`. |
| `bridge-v1.2.3` | fork `main` after the release-prep PR merges | `3b9d72f28dda9c931776f76e7428a72a24a57f82` | `bridge-openapi.v1.yaml` `1.2.0` (unchanged) | `v1.0.0` | See `release-notes-bridge-v1.2.3.md`. Opt-in SQLite WAL (`TUBESYNC_SQLITE_JOURNAL_MODE`) so bridge reads stop timing out behind TubeSync writes; new sources default to best available quality (`4320p`, fallback `n`). |
| `bridge-v1.3.0` | fork `main` after the release-prep PR merges | `3b9d72f28dda9c931776f76e7428a72a24a57f82` | `bridge-openapi.v1.yaml` `1.3.0` (additive, optional `Source.title`) | `v1.0.0` (MediaNest with #3100 names sources from the title; older MediaNest ignores it) | See `release-notes-bridge-v1.3.0.md`. Each source reports its channel or playlist title, so MediaNest shows readable source names. |
| `bridge-v1.3.1` | fork `main` at or after `bfe28e2` (#67 merge; includes #55 and #56) | `3b9d72f28dda9c931776f76e7428a72a24a57f82` | `bridge-openapi.v1.yaml` `1.3.0` (unchanged) | `v1.0.0` | See `release-notes-bridge-v1.3.1.md`. The log viewer's `syslog.db` is capped (default 1,000,000 rows) and no longer writes archive files; SQLite waits 30 s by default for the write lock (`TUBESYNC_SQLITE_TIMEOUT`, 5-80 s) with one `database` queue writer (MED-636); `bridge-stable` stays on the `bridge-v1` line. |
| `bridge-v1.4.0` | fork `main` after the release-prep PR merges (includes #69) | `3b9d72f28dda9c931776f76e7428a72a24a57f82` | `bridge-openapi.v1.yaml` `1.4.0` (additive `DELETE /sources/{uuid}`, `DELETE /folders/{key}`, optional `deleteSourceFiles`) | `v1.0.0` (removing sources needs MediaNest with MED-658; older MediaNest ignores the new flags) | See `release-notes-bridge-v1.4.0.md`. MediaNest can remove a source, keeping or deleting its files, and delete a removed source's folder. |
| `bridge-v1.4.1` | fork `main` at or after `28f5221` (#71 merge) | `3b9d72f28dda9c931776f76e7428a72a24a57f82` | `bridge-openapi.v1.yaml` `1.4.0` (unchanged) | `v1.0.0` | See `release-notes-bridge-v1.4.1.md`. Read-only database paths (the bridge's `GET /sources/{uuid}` show title, the dashboard's task list) no longer take SQLite's write lock, so they stop waiting behind the nightly crawl (MED-636). |
| `bridge-v1.4.2` | fork `main` after the MED-663 PR merges (includes bridge-v1.4.1) | `3b9d72f28dda9c931776f76e7428a72a24a57f82` | `bridge-openapi.v1.yaml` `1.4.0` (unchanged) | `v1.0.0` | See `release-notes-bridge-v1.4.2.md`. New video metadata is stored trimmed (`TUBESYNC_SHRINK_NEW` defaults to true) and refreshes only write what changed, so the database stops growing every day; `manage.py shrink-metadata` trims rows stored before (MED-663). |
| `bridge-v1.4.3` | fork `main` after the release-prep PR merges (includes #75, #76 and MED-668 #74) | `3b9d72f28dda9c931776f76e7428a72a24a57f82` | `bridge-openapi.v1.yaml` `1.4.0` (unchanged) | `v1.0.0` | See `release-notes-bridge-v1.4.3.md`. Renaming a source's files no longer holds SQLite's write lock for the whole run, and `save_media` no longer sleeps inside its transaction, so huey's task-history writes stop hitting "database is locked" during the nightly crawl; a history write that still finds the database locked is logged as a warning instead of failing the task (MED-695). |
| `bridge-v1.4.4` | fork `main` after the release-prep PR merges (includes #78) | `3b9d72f28dda9c931776f76e7428a72a24a57f82` | `bridge-openapi.v1.yaml` `1.4.0` (unchanged) | `v1.0.0` | See `release-notes-bridge-v1.4.4.md`. New `{artist_title}` / `{artist_title_bounded}` media-format keys put the artist first in episode file names and NFO titles, and `manage.py medianest_plex_naming` applies them to a source's existing files without downloading again (MED-702). |
| `bridge-v1.5.0` | fork `main` after the release-prep PR merges (includes #80) | `3b9d72f28dda9c931776f76e7428a72a24a57f82` | `bridge-openapi.v1.yaml` `1.5.0` (additive) | `v1.0.0` | See `release-notes-bridge-v1.5.0.md`. Video lists: `POST /videolists`, `POST /sources/{uuid}/videos` and `DELETE /sources/{uuid}/videos/{videoId}` hold single videos, one Plex show per MediaNest group; capability `oneOffVideoDownload` is true (MED-730). |
| `bridge-v1.5.1` | `4cccda0` (#83 merge) | `3b9d72f28dda9c931776f76e7428a72a24a57f82` | `bridge-openapi.v1.yaml` `1.5.0` (unchanged) | `v1.0.0` | See `release-notes-bridge-v1.5.1.md`. Playlist metadata works with yt-dlp caching off. |
| `bridge-v1.6.0` | fork `main` after the release-prep PR merges | `255b5b754ef8d47f79af58438b137e1374a63a94` (v0.18.4, #85) | `bridge-openapi.v1.yaml` `1.6.0` (additive) | `v1.0.0` (the controls need MediaNest with MED-809/810/813; older MediaNest shows a paused source as unknown) | See `release-notes-bridge-v1.6.0.md`. Pause, resume and reschedule a source (`PATCH /sources/{uuid}`), retry or skip one video, and `failureKind` on failed videos; capabilities `updateSource`, `retryMedia`, `skipMedia` are true. |
| `bridge-v1.6.1` | fork `main` after the MED-816 PR merges | `255b5b754ef8d47f79af58438b137e1374a63a94` (v0.18.4, #85) | `bridge-openapi.v1.yaml` `1.6.1` (additive, optional `Source.nextCheckAt`) | `v1.0.0` (MediaNest with MED-816 shows it; older MediaNest ignores it) | See `release-notes-bridge-v1.6.1.md`. Each source reports when it next looks for new videos. |
| `bridge-v1.7.0` | fork `main` at `51babb1` (#90 merge) | `255b5b754ef8d47f79af58438b137e1374a63a94` (v0.18.4, #85) | `bridge-openapi.v1.yaml` `1.7.0` (additive `GET /download-queue`, optional `readDownloadQueue`) | MediaNest main after v1.5.0 (unreleased), MediaNest #3642; MediaNest `v1.5.0` pairs with `bridge-v1.6.0` | See `release-notes-bridge-v1.7.0.md`. `GET /download-queue` reports waiting videos and active download titles per source from local state; capability `readDownloadQueue` is true. No migration. |
| `bridge-v1.8.0` | `39d58b7` (#94 merge) | `255b5b754ef8d47f79af58438b137e1374a63a94` (v0.18.4, #85) | `bridge-openapi.v1.yaml` `1.8.0` (additive `POST /sources/preview`, `POST /sources/reapply-defaults`, source choices, `sizeBytes`) | MediaNest `v1.7.0` | See `release-notes-bridge-v1.8.0.md`. Source preview, Shorts/livestream/cap choices, reapply defaults, `sizeBytes`, retry/skip race fixes. |
| `bridge-v1.9.0` | `1dea999` (#99 merge) | `255b5b754ef8d47f79af58438b137e1374a63a94` (v0.18.4, #85) | `bridge-openapi.v1.yaml` `1.9.0` (additive `downloadSubtitles`, `includeAutoSubtitles`, `sponsorBlock`, `mediaOptions` capability, MED-925) | MediaNest `main` after `v1.7.0` (MED-931) | Verified single-video file removal (`medianest_bridge.0001_video_file_removal`), per-source subtitle & SponsorBlock switches, Debian `libc6` deb13u6 unhold fix. |
| [`bridge-v1.10.0`](https://github.com/KingInYellows/tubesync/releases/tag/bridge-v1.10.0) | `84eb4cb` (#101 merge) | `80b82997b1e049dced94bf614a31e0421ed2b39d` (v0.19.4) | `bridge-openapi.v1.yaml` `1.9.0` (unchanged) | MediaNest `v1.8.0` | See [release notes](release-notes-bridge-v1.10.0.md). Upstream `v0.19.4` sync (`django-tasks-db`, `huey[stats]`, `sync` `0038`/`0039`), `TUBESYNC_ENABLE_FEED_SCAN=false` (ADR-0004), `django-tasks-*` readiness monitoring, SQLite 1-worker default for `django-tasks-default`. Establishes DB rollback floor at `sync` `0039` / `django_tasks_database`. |
| [`bridge-v1.11.0`](https://github.com/KingInYellows/tubesync/releases/tag/bridge-v1.11.0) | `99e090f` (#116 merge) | `80b82997b1e049dced94bf614a31e0421ed2b39d` (v0.19.4) | `bridge-openapi.v1.yaml` `1.10.0` | MediaNest `v1.10.0` (documented pair) | Published 2026-12-21. See [release notes](release-notes-bridge-v1.11.0.md). Single-copy support, off until separately activated; `sync.0040_creator_episode` and `medianest_bridge.0002`-`0005`. |
| [`bridge-v1.12.0`](https://github.com/KingInYellows/tubesync/releases/tag/bridge-v1.12.0) | `a730945` (#127 merge) | `80b82997b1e049dced94bf614a31e0421ed2b39d` (v0.19.4) | `bridge-openapi.v1.yaml` `1.11.0` | MediaNest `v1.11.0` (documented pair) | Published 2026-12-22. See [release notes](release-notes-bridge-v1.12.0.md). Historical provenance, `medianest_bridge.0006`, supervised migration tooling shipped switched off (no live migration, protection or adoption run). |
