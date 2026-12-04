# Release notes: `bridge-v1.5.1`

A patch release on top of `bridge-v1.5.0`. This file was written after the tag,
from the merged PR, so the tag's Release page has notes like the others.

## What ships

- **Playlist metadata with yt-dlp caching off** (#83). Adapts upstream fix
  `e13884ed`: when the yt-dlp cache setting is missing, false or null, the
  playlist metadata writer and the full-playlist check now use the same
  directory. A configured cache path is honoured; otherwise a mode-0700
  directory under TubeSync's config volume is used, and the temporary
  metadata is removed afterwards.
- Cloud-agent setup no longer installs the Graphite CLI (#82, tooling only).

`BRIDGE_VERSION` stays `1.5.0` and the contract stays `1.5.0`, so `GET /meta`
still reports "bridge 1.5.0" on this image.

## Upgrade and rollback

No migrations and no new settings. Recreate the container on the new image.
Rolling back to `bridge-v1.5.0` needs no database step.

## Tag and release

- Bridge PRs: #83 (playlist metadata fix) and #82 (tooling).
- `bridge-v1.5.1` is tagged on `4cccda0`, the `main` commit that merged #83.
