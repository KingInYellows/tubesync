# Release notes: `bridge-v1.7.0`

This release lets MediaNest read the YouTube download queue: how many
videos wait per source and which titles are downloading now. It adds one
read-only endpoint; nothing else changes.

Tagging and image publication are human-gated actions for the repository
owner. This file was written after the tag, so it records what the tag
contains, what was verified and where it runs.

## What ships

1. **`GET /download-queue`** (`download_queue.py`, authenticated). It
   returns `checkedAt` and `sources`. Each source has `sourceId`, a
   `waiting` count, and the `id` and `title` of each active download.
   Sources with no waiting and no active downloads are left out.
2. **What counts as waiting.** Eligible indexed videos and pending file
   download jobs, retries included. An automatic download needs a source
   that downloads videos and a video that is not downloaded, not skipped
   and inside the source's publish-age cap. A video no job has scheduled
   also needs a supported format. A queued job counts without that format
   check, but it still drops out when the video is downloaded or skipped,
   the source stops downloading, or the video falls outside the publish-age
   cap. A queued job started with `override` counts whatever the video's
   flags. A video whose latest attempt failed, with no retry waiting, is
   left out. Each video counts once per source.
3. **Active downloads.** A running download job is listed under `active`
   until the video is downloaded, even if the video was skipped after the
   job started. A running `override` job stays listed until it ends.
4. **Read-only.** The snapshot reads TubeSync's local media and Huey state.
   It never enqueues work and never contacts YouTube. It works in
   read-only mode.
5. **Errors.** `401` when the bearer or CIDR check fails, and `503
   PROVIDER_UNAVAILABLE` when the bridge is disabled.
6. **`GET /capabilities`** reports `readDownloadQueue` as true.
7. **`BRIDGE_VERSION` is `1.7.0`**, so `GET /meta` shows "bridge 1.7.0".

## Contract

`1.7.0`. Additive: `GET /download-queue` is new and `readDownloadQueue`
is an optional capability that defaults to false. No existing path,
request or required field changed. MediaNest releases that speak 1.6.1
do not call it.

## Known limits

- MediaNest filters the snapshot to the sources it has linked. The bridge
  reports every source that has waiting or active videos.
- The counts come from TubeSync's own records and Huey's queue. They are
  a snapshot, so a video can change state right after `checkedAt`.

## Tag and release

- The bridge PR is #90. MediaNest #3642 carries contract 1.7.0. The
  vendored contract header points at `d31f9ab`, a commit on MediaNest's
  download tracker branch. The PR description names `eb0fffd` as the
  canonical contract commit. Both belong to #3642, which squash-merged as
  MediaNest `40976d3`. The header has not been moved to the squash-merge
  SHA.
- `bridge-v1.7.0` is tagged on `51babb1`, the `main` commit that merged
  #90. The "MediaNest Bridge Release Image" run for the tag succeeded (run
  46557339322, 2026-12-01 01:57Z).
- The reference TubeSync host has run `bridge-v1.7.0` since 2026-12-01
  02:16Z, paired with MediaNest `main`.

## Upgrade and rollback

No migrations and no new settings. Recreate the container on the new
image. Rolling back to `bridge-v1.6.1` only removes the queue view:
`/capabilities` omits `readDownloadQueue`, which the contract reads as
false, so MediaNest shows "TubeSync update needed" for the queue.
