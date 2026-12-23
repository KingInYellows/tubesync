# Creator episodes for new managed videos (MED-1050)

The additive `sync.0040_creator_episode` migration creates empty show and episode
reservation tables. The reservation service itself has no download or publication
hook; single-copy acquisition and offline adoption call it. It never creates a
source, queries a channel, reads a legacy directory or issues a Plex request.

In `sync.creator_episode.reserve_episode`, pass the dataset, exact upload ID,
confirmed per-video metadata, container extension and any independently
verified channel ID. An `EpisodeHold` must stop acquisition and surface its
reason for retry. A playlist owner, handle or display name cannot supply the
channel ID. A mismatch with a stored reservation also holds the upload.

The first reservation freezes the creator directory and display title.
TubeSync serializes allocation with a short creator row lock, or SQLite's
worker `BEGIN IMMEDIATE`. Commit it before starting network work. Keep
reservations after detach or deletion, including failed acquisition attempts.
A retry reuses the saved path. Changes to a title or a release date cannot
move another episode.

The season uses the release timestamp in UTC, then the video timestamp,
then the exact upload date. Each creator gets a separate sequence for each
day. Positions 1–99 use the existing six-digit MMDDNN format. Positions
100–9999 use TubeSync's existing overflow formula. Hold the 10,000th
reservation instead of wrapping into another date.

For one synthetic concert the layout relative to the download root is

```text
video/creator-UCAAAAAAAAAAAAAAAAAAAAAA/
  tvshow.nfo
  Season 2026/
    s2026e010101 - Live & local [AbCdEf012_-].mkv
    s2026e010101 - Live & local [AbCdEf012_-].nfo
    s2026e010101 - Live & local [AbCdEf012_-].jpg
```

The video prefix follows the configured source directory prefix setting.
The publisher must verify storage, check for path conflicts (including
case-insensitive directory collisions) and use generation fencing before
placing the bundle. It must preserve foreign files.

## Offline proof and remaining checks

Run `python manage.py test sync.tests.test_creator_episode` from `tubesync/`
with disposable settings. Tests read the generated XML and local thumbnail,
race separate SQLite connections and reconnect to the same temporary file.
They cannot certify a live scanner. A separately approved NFO Series trial
must confirm the actual TV scanner's handling of six- and eight-digit
episode numbers, creator identity, local titles, artwork, exact upload ID
and one episode across repeat scans. Keep publication disabled until
qualified. Existing-library migration is outside this work.
