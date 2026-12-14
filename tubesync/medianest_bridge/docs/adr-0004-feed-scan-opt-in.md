# ADR-0004: Opt-in hourly YouTube feed scan (`TUBESYNC_ENABLE_FEED_SCAN`)

- Status: Accepted (2026-12-14)
- Upstream sync: `v0.19.4` (`bridge-v1.10.0`)

## Context

Upstream TubeSync `v0.19.4` adds `scan_feed`, which `schedule_indexing()` enqueues every hour for every source whose `index_schedule` is not `NEVER`. `scan_feed` fetches YouTube's `/feeds/videos.xml` Atom feed and immediately ingests any unseen video IDs, downloads thumbnails, and triggers `media_post_save` downloads.

YouTube's channel Atom feed mixes regular uploads, Shorts, and livestreams in a single feed without distinguishing them, and `scan_feed` does not honor `Source.index_videos`, `Source.index_streams` (`includeLivestreams`), `Source.indexes_shorts()` (`includeShorts`), `Source.index_schedule`, or `TUBESYNC_INDEX_ONLY_SKIP_METADATA`. Allowing it to run unconditionally would download Shorts and livestreams into channels where MediaNest explicitly disabled them and wake up index-only or less-frequently scheduled sources every hour.

## Decision

Gate upstream's `scan_feed` enqueueing in `sync/tasks.py::schedule_indexing()` behind `settings.ENABLE_FEED_SCAN`, driven by `TUBESYNC_ENABLE_FEED_SCAN` and defaulting to `false`. Setting `TUBESYNC_ENABLE_FEED_SCAN=true` restores upstream's hourly feed polling.

## Considered options

- **Enable `scan_feed` for playlists only**: rejected because playlist feed polling still ignores `index_schedule` and `TUBESYNC_INDEX_ONLY_SKIP_METADATA`, and adds conditional divergence for little gain over scheduled indexing.
- **Leave `scan_feed` enabled unconditionally**: rejected because it silently breaks MediaNest's `includeShorts=false` and `includeLivestreams=false` source controls.

## Consequences

- MediaNest's per-source tab choices (`includeShorts`, `includeLivestreams`), `index_schedule`, and `TUBESYNC_INDEX_ONLY_SKIP_METADATA` remain authoritative by default.
- Operators who want sub-schedule upload discovery and accept Atom feed behavior can opt in with `TUBESYNC_ENABLE_FEED_SCAN=true`.
- `sync/tasks.py` gains one small fork guard in `schedule_indexing()` that must be preserved across future upstream merges.
