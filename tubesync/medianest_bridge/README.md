# medianest_bridge

A Django app inside this TubeSync fork that exposes a small, authenticated,
versioned JSON API for the [MediaNest](https://github.com/KingInYellows/medianest)
control plane to talk to. It is consumed only by MediaNest's backend, never
by a browser.

**T1 (bridge foundation)** shipped diagnostics endpoints and the auth
skeleton. **T2 (read API)** added the contract's read-only source and
media endpoints. **T3 (this slice, write API)** adds the contract's three
write endpoints -- the first mutation surface in this app.

**MED-657 (contract 1.4.0)** adds the first delete routes: remove a source,
keeping or deleting its files, and delete the folder of a source already
removed (see "Endpoints").

**MED-809/810/813 (contract 1.6.0)** adds the first update routes: pause,
resume or reschedule a source, and retry or skip one video. Failed videos
also say why they failed (`failureKind`). See "Endpoints".

**MED-816 (contract 1.6.1)** adds `nextCheckAt` to every source read: when
TubeSync next looks the source over for new videos (`next_check.py`).

**Contract 1.7.0** adds `GET /download-queue` and the `readDownloadQueue`
capability. See “Endpoints.”

**Contract 1.8.0** (MED-814, MED-815, MED-817, MED-824, MediaNest
ADR-0043) adds `POST /sources/preview` (count a source's videos up to a
limit before creating it), per-source choices (`includeShorts`,
`includeLivestreams`, `downloadCapDays`) on create, on PATCH and in
`Source.settings`, `POST /sources/reapply-defaults`, and
`Source.sizeBytes`. See "Endpoints."

**Contract 1.9.0** adds verified single-video file removal (MED-925) and
(MED-931) the subtitle and SponsorBlock switches (`downloadSubtitles`,
`includeAutoSubtitles`, `sponsorBlock`) on create and on PATCH, reported
with `subtitleLanguages` and `sponsorBlockCategories` in `Source.settings`
(`mediaOptions` capability). See "Endpoints."

**Contract 1.11.0** adds explicit historical file provenance. See the
[bridge 1.12.0 upgrade notes](docs/release-notes-bridge-v1.12.0.md)
for the new registration archive, maintenance holds, supervised commands
and recovery requirements.

**Contract 1.10.0** adds source occurrence filtering, [shared reads](docs/shared-reads.md),
household policy and generation-bound removal. See the [bridge 1.11.0
upgrade notes](docs/release-notes-bridge-v1.11.0.md) before deployment.

Every slice deliberately implements only the endpoints the vendored
contract actually defines: no general paginated source list, no `GET
/media/{mediaId}`, no `/tasks` endpoint. The M0 contract is scoped to the vertical-slice minimum by
design; a broader surface is a documented roadmap item, to be added
contract-first (proposed, accepted, re-vendored, then implemented) rather
than built ahead of the contract -- the same pattern that added
`REQUEST_TOO_LARGE` to `Error.code` after T1, and that codified T3's
`/sources/validate` scope reduction (below) as DECISIONS #27 on the
canonical contract.

## Purpose

TubeSync has no existing API (see the upstream audit referenced from
`docs/adr/ADR-0006-tubesync-as-youtube-acquisition-provider.md` in the
MediaNest repo): every route upstream is an HTML-rendering Django view.
`medianest_bridge` is a new, additive app that gives MediaNest a stable JSON
contract to depend on, built entirely from TubeSync's own models, forms, and
task-scheduling primitives -- it never talks to TubeSync's database directly
from outside the process, and it never bypasses TubeSync's own Django ORM
signal-driven task scheduling.

## Fork delta

The 1.11.0 changes extend the earlier list below. They add [creator
reservations](docs/creator-episodes.md) in `sync`, including a fork migration,
and integrate ownership checks into tasks, signals, native views and
management commands. The fork also owns the `medianest-bridge-*.yaml`
release workflows and a job-level `bridge-v*` guard in the inherited
`.github/workflows/release.yml`.

1. `tubesync/tubesync/settings.py` -- `INSTALLED_APPS += 'medianest_bridge'`.
2. `tubesync/tubesync/urls.py` -- one `include('medianest_bridge.urls')` at
   `api/medianest/v1/`.
3. `tubesync/tubesync/settings.py` -- `BASICAUTH_PREFIX_ALLOW_URIS` gains
   `'/api/medianest/v1/'`, exempting the whole bridge namespace from
   `BasicAuthMiddleware` (see "Auth model" below).
4. `common/middleware.py` -- **a deliberate T2 fork deviation**, approved
   explicitly for this change: `BasicAuthMiddleware.process_request` now
   checks a separate `BASICAUTH_PREFIX_ALLOW_URIS` tuple for path-prefix
   matches (`startswith`), leaving `BASICAUTH_ALWAYS_ALLOW_URIS` as
   exact-match only (byte-identical to before for every existing entry
   like `/healthcheck`). This is generically useful beyond the bridge
   (any future exemption need with dynamic sub-paths), so it's flagged here
   as a candidate to propose upstream to `meeb/tubesync`, not just kept as
   a fork-only patch.
5. `Dockerfile` (T5) -- one `ARG MEDIANEST_BRIDGE_UPSTREAM_SHA=""` plus its
   fold into the final stage's existing `ENV` instruction (one line added to
   an existing multi-line `ENV`, no new `ENV` instruction). Empty by
   default, so every image build that doesn't pass the build-arg behaves
   identically to every pre-T5 build. See "Compatibility reporting" below.
6. `sync/models/media.py` (Plex T1, Plex T2) -- Plex T1 adds module-level
   `_aware_utc`, `_format_field_names`, `_episode_date_coalesce`,
   `_episode_day_index_from_name` and `_parse_episode_token` helpers and
   their constants, and new members `Media.episode_date`,
   `Media.title_full_bounded`, `Media._same_day_index`,
   `Media._episode_sort_key`, `Media._same_day_others`,
   `Media._episode_day_index`, `Media._frozen_day_index`,
   `Media._episode_mmdd_and_index`, `Media.episode_yyyy`,
   `Media.episode_mmddnn` and `Media.nfo_episode_number`. Three existing
   method bodies change: `format_dict` gains `title_full_bounded` always
   and `episode_yyyy`/`episode_mmddnn` only when the source's
   `media_format` uses them (each costs a query); `rename_files` rewrites
   the episode NFO whenever `write_nfo` is on (previously only with
   `copy_thumbnails` too), so a renumbered file's `<episode>` follows its
   new name; and `nfoxml` computes
   `<season>`/`<episode>` from the episode date (previously
   `upload_date.year` / `calculate_episode_number()`) for channels and for
   playlists whose `media_format` uses `{episode_mmddnn}` (every
   bridge-created playlist), so the NFO matches the filename. Other
   playlists keep the pre-T1 values: season `1`, episode
   `calculate_episode_number()`. `episode_date`'s precedence is the
   related `Metadata` row's `new_metadata.published` (see point 8), then
   `Media.published`, then `Media.upload_date`, then `Media.created` --
   `new_metadata.published` is checked first because it is *stable*,
   unlike `Media.published`, which is rewritten with approximate data on
   every re-index; `_same_day_index` is a single annotated `COUNT` (via
   `_episode_date_coalesce`) instead of an O(n) Python scan; and
   `episode_mmddnn` returns `nfo_episode_number`'s overflow value past 99
   same-day items so the filename and the NFO's `<episode>` never
   disagree once parsed as an int. For a source filed by
   `{episode_mmddnn}`, a downloaded file keeps the number its name
   carries and other same-day items take the free numbers around it
   (`_episode_day_index`), so a later-indexed earlier video never gets
   an existing file's name as its download target. Other formats number
   live, so once an earlier same-day row is gone for good (its skipped
   placeholder deleted too) a later one's `<episode>` shifts on its next
   NFO rewrite, as upstream's `calculate_episode_number()` does.
   Plex T2 additionally
   changes `nfoxml`'s `<showtitle>` from `source.name` to `sync/tvshow_nfo.py`'s
   `resolve_show_title()` (a local import inside the method, to avoid a
   circular import with the new module -- see that module's own
   docstring), so an episode's `<showtitle>` names the same show as the
   source's `tvshow.nfo` -- including one this writer leaves alone. It
   can lag a title change by up to that function's 60-second
   per-process cache (cleared whenever `write_tvshow_nfo()` next
   recomputes it), since `nfoxml` calls it once per episode, including
   from `rename_all_media_for_source`'s loop over every downloaded item
   of a source; a database error while resolving never propagates (it is
   logged and `source.name` is returned instead, uncached, so the next
   call retries the real lookup).
7. `sync/models/source.py` (Plex T1) -- adds the same three keys
   (`episode_yyyy`, `episode_mmddnn`, `title_full_bounded`) to the dict
   `example_media_format_dict` returns, required for
   `get_example_media_format()` (and so `run_edit_source_checks`) to accept
   a `media_format` that uses them. No existing keys change. A later
   review fix (PR #85) adds `Source.index_metadata_keys()`, the one place
   that decides which index `Metadata` rows (videos tab, then streams tab
   for a non-playlist with `index_streams`) `download_source_images()`,
   `get_image_urls()` and `sync/tvshow_nfo.py` read; `get_image_urls()`
   orders by it instead of its own two hard-coded keys. MED-815 adds
   `Source.indexes_shorts()`, which asks `medianest_bridge.source_options`
   whether the source includes its Shorts tab (a record beside the
   database, so no migration); `index_media()` then also reads the shorts
   tab. With `MAX_ENTRIES_PROCESSING` set, `share_queue_room()` shares the
   entry queue across every enabled tab together, so Shorts never push a
   tab's videos out. `index_metadata_keys()` lists the shorts tab last.
8. `sync/models/metadata.py` (Plex T1) -- `Metadata.ingest_metadata`'s
   `published` fallback (when the ingested data has neither
   `release_timestamp` nor `timestamp`) now tries `upload_date` (parsed
   the same way `Media.upload_date` does) before falling back to
   `media.published` or `retrieved`. This makes `new_metadata.published`
   a stable, date-accurate value point 6's `episode_date` and
   `_episode_date_coalesce` can rely on, including for metadata ingested
   without an epoch timestamp (e.g. `import-existing-media`). No other
   change to this file.
9. `sync/templates/sync/_mediaformatvars.html` (Plex T1) -- three new
   rows in the source form's "Available media name variables" table
   (`{title_full_bounded}`, `{episode_yyyy}`, `{episode_mmddnn}`). No
   existing row changes.
10. `sync/tasks.py` (Plex T2) -- one new import (`sync/tvshow_nfo.py`'s
   `write_tvshow_nfo`) and three call sites: the end of `index_source()`,
   a `finally:` around `download_source_images()`'s image loop (so a
   failed image still refreshes the NFO from the index metadata the task
   just read), and right after
   `download_media_metadata()` saves the media (so the first real channel
   name refreshes the show title), each just `write_tvshow_nfo(source)`.
   `write_tvshow_nfo` logs any error instead of raising it. The image
   loop is only re-indented under the `try:`; no existing logic in any
   of these tasks is changed, reordered, or made conditional on the new
   call, and an image error still propagates and retries the task.
   One later fork change (MED-632, #31) does change
   `download_source_images()`'s image list: when a source has no channel
   avatar (a playlist), its thumbnail is also written as `poster.jpg` and
   `season-poster.jpg`, so Plex has a show poster. With an avatar, the
   list is upstream's.
   Since upstream v0.18.4, `download_source_images()` cancels and retries
   before its `try:` while the source has no index data yet, so this call
   site does not run then; `index_source()`'s call writes `tvshow.nfo`
   once indexing has stored data. The task takes its index keys from
   `Source.index_metadata_keys()` (point 7). Two review fixes (PR #85)
   change upstream lines here too: `download_media_metadata()` makes
   `published` timezone-aware only when it is set (it is nullable), and
   `migrate_to_metadata()` cancels and retries, instead of migrating and
   deleting, an index row whose batch `index_source()` has not written
   yet. Since upstream `v0.19.4` (ADR-0004), `schedule_indexing()` also
   gates `scan_feed` behind `settings.ENABLE_FEED_SCAN`
   (`TUBESYNC_ENABLE_FEED_SCAN`, default `false`).
11. `healthcheck.py` (MED-623, see `docs/adr-0001-stale-ytdlp-guard.md`)
   -- upstream's Docker HEALTHCHECK stops the `huey-net-limited`
   (download) consumer as soon as the bundled yt-dlp is older than the
   newest release. The fork only warns by default:
   `TUBESYNC_STALE_YTDLP_ACTION=pause` restores upstream's stop. Version
   comparison is numeric (`is_older()`), so a nightly yt-dlp ahead of the
   latest stable tag is not stale. Each run also writes
   `/dev/shm/.healthcheck/yt-dlp-release.json` (installed, latest,
   stale, action, paused, checkedAt), which `readiness.check_yt_dlp()`
   reads. The `stop-queue` call itself is unchanged.
12. `sync/apps.py` (MED-634) -- `SyncConfig.ready()` imports
   `sync/signals.py`. Upstream connected those receivers only as a side
   effect of importing `sync/views/sources.py` when the URLconf loads, so
   `manage.py shell` (which skips system checks) had none: a source's
   quality change saved there scheduled no "Checking all media" task and
   skipped media stayed skipped. No receiver changes.

13. `tubesync/local_settings.py.container` + `common/utils.py` (MED-636)
   -- the SQLite `init_command` PRAGMAs moved into
   `common.utils.sqlite_init_command()`, and
   `TUBESYNC_SQLITE_JOURNAL_MODE` (`TRUNCATE` default, `DELETE`, `WAL`)
   picks the journal mode. The default matches upstream when both holds
   are off. Either the cleanup hold or the worker hold skips both vacuum
   PRAGMAs in every journal mode, including on health checks.
   `WAL` also sets `synchronous = NORMAL` and skips the per-connection
   `auto_vacuum = INCREMENTAL` and `incremental_vacuum(100)`, which need
   the write lock and would make every new connection wait behind the
   writer (`auto_vacuum` is already stored in the file); `locking_mode`
   stays `NORMAL`.
   An unsupported value logs a warning and keeps `TRUNCATE`. The active
   mode is logged (as requested, not read back) at start-up. Not used when
   `DATABASE_CONNECTION` is set.
   `TUBESYNC_SQLITE_TIMEOUT` (MED-636 follow-up) sets how long a
   connection waits for the write lock before "database is locked":
   30 s by default (upstream hard-codes 10 s), clamped to 5-80 s, and
   logged at start-up as `SQLite lock timeout: <n> s`. With SQLite,
   `tubesync/settings.py` also runs the `database` huey queue with one
   worker instead of two, because SQLite takes one writer at a time and
   that queue's tasks (such as `migrate_to_metadata` after an index)
   nearly all write.
14. `config/root/etc/s6-overlay/s6-rc.d/hat-syslog-server/run` and `finish` (MED-655)
   -- the log viewer's database (`/config/state/hat/syslog.db`) is capped
   at `TUBESYNC_SYSLOG_DB_HIGH_SIZE` rows (default 500,000), trimmed back
   to the newest `TUBESYNC_SYSLOG_DB_LOW_SIZE` (default 100,000), and no
   longer writes archive files (either during run or in `finish` on stop)
   unless `TUBESYNC_SYSLOG_DB_ARCHIVE=true`.
   Upstream enabled `--db-enable-archive` unconditionally, which let
   archive files accumulate on disk.
15. `sync/views/sources.py` (MED-657) -- `DeleteSourceView.post`'s body
   moved, unchanged, into the new `sync/source_delete.py`
   (`prepare_source_for_deletion()`); the view now calls it, so the
   bridge's `DELETE /sources/{uuid}` runs TubeSync's own delete instead of
   a copy. The moved function gains branches the view never takes.
   `bridge=True` renames the original with a queryset update (no
   `source_pre_save`, so the folder is not moved into `<dir>/deleted`),
   shortens the temporary name, key and directory to their 100-character
   columns, and turns off the hidden copy's `copy_channel_images` so no
   artwork is fetched into the folder. `keep_files=True` (bridge only)
   also turns off the hidden copy's `delete_files_on_disk` and
   `delete_removed_media` and drops a stale `.to_be_removed` marker,
   because `media_post_delete` otherwise deletes every downloaded video of
   a source whose "delete files on disk" box is ticked, even when the
   caller asked to keep files. On an upstream merge that touches
   `DeleteSourceView.post`, carry the change into `source_delete.py`.
16. `config/root/etc/nginx/logs_location.conf`, `common/templates/base.html`
   and `sync/templates/sync/dashboard.html` -- `/web-logs/` returns 410 and
   both links to it are gone. nginx proxied the log viewer without Django,
   so `HTTP_USER`/`HTTP_PASS` did not cover it. hat-syslog-server keeps
   running and keeps its database; point 14's `run` script now binds its
   viewer to `127.0.0.1:23020` instead of the library default `0.0.0.0`.
17. `sync/admin.py` (PR #85 review) -- `MediaAdmin`'s bulk actions take
   the selected media UUIDs before their `update()` and queue
   `save_media` from that list. Upstream re-read the filtered changelist
   queryset after the update, so with a filter on the changed field no
   task was queued.
18. `shasum.py` (PR #85 review) -- `fill_buffer()` returns the buffer it
   borrowed to the pool when opening or reading a file fails. Upstream
   dropped it, so enough unreadable files emptied the pool and the
   blocking `get()` hung verification.
19. `common/huey.py` (MED-695) -- `historical_task()` writes the
   `TaskHistory` row with no retry and, when SQLite reports a lock
   outside a transaction, logs a warning and skips that update.
   Upstream wrapped `get_or_create` in `retry_django_db(5)`, and
   `TaskHistory.save` carries `retry_django_db(10)`; with the fork's 30 s
   lock timeout either could block the worker's signal thread for
   minutes. The handler calls the undecorated `save` (`__wrapped__`).
20. `common/yt_dlp.py` (PR #85 review) -- `retry_django_db` re-raises a
   lock error inside a transaction instead of retrying it (the failed
   query has already marked the transaction for rollback, so a retry
   only raises `TransactionManagementError`), and also retries
   "database table is locked".
21. `config/root/etc/s6-overlay/s6-rc.d/django-tasks-default/run` (`v0.19.4` sync)
   -- defaults `WORKERS` to `1` when `TUBESYNC_DJANGO_TASKS_WORKERS` and
   `DATABASE_CONNECTION` are both unset (SQLite 1-writer discipline,
   MED-636); upstream's core-count scaling remains active when
   `DATABASE_CONNECTION` is set or `TUBESYNC_DJANGO_TASKS_WORKERS` is
   provided.

`sync/tvshow_nfo.py` (Plex T2) is a new, wholly fork-owned module (like
`medianest_bridge/` itself), not an upstream touch point -- it is not
counted above. It only replaces a `tvshow.nfo` it wrote itself and that
nobody has edited since: its files carry a `<uniqueid type="tubesync">`
with the source's uuid and a `checksum` of the file. A hand-edited copy,
a `create-tvshow-nfo` file or any other `tvshow.nfo` is left alone (a
warning is logged), and episode NFOs take their `<showtitle>` from it.
Delete such a file to have it regenerated. A symlinked `tvshow.nfo`,
dangling or not, is never replaced either; a live one's `<title>` still
names the show.
`tvshow_nfo_needs_write()` and `write_tvshow_nfo()` share one call to
`build_tvshow_nfo()` per write (a private helper returns the
content-or-`None` both use), rather than each building it separately.

Points 1-5 are tagged with the bridge's own slices (T1-T5); points 6 on
are tagged with the Plex TV library slices (Plex T1-T4), a separate
series.

Known limits of the Plex T1 date-based numbering:

- An index-only source (`download_media` off; see fork PR #14's
  `TUBESYNC_INDEX_ONLY_SKIP_METADATA`) never fetches per-item metadata,
  so its items only carry the approximate listing date (`Media.published`,
  which yt-dlp can derive from text like "3 weeks ago" and which a
  re-index can move) until an item is downloaded manually, which fetches
  its metadata first.
- `{yyyy}`, `{mm}` and `{dd}` still come from `upload_date` (upstream
  behavior), so they can name a different day than `{episode_yyyy}` and
  `{episode_mmddnn}`, which come from `Media.episode_date`.
- A downloaded file whose name carries no number for its current day (a
  legacy name, or fetched metadata moved the item to another day) is
  renumbered and moved by the next rename. Its NFO is rewritten when
  `write_nfo` is on, but Plex sees a new file.
- A same-day renumber of items not yet downloaded is expected: only a
  downloaded file's number is kept. A custom `media_format` with no
  literal text on either side of `{episode_mmddnn}` keeps no numbers at
  all (nothing reliable anchors the number in the file name).

Everything else the bridge needs is imported (models,
`common.utils.getenv`, `common.logger.log`, `sync.tasks` helpers), never
edited.

## Auth model

`common/middleware.py`'s `BasicAuthMiddleware` wraps every request in the
app unless it's exempted via `BASICAUTH_ALWAYS_ALLOW_URIS` (exact match)
or `BASICAUTH_PREFIX_ALLOW_URIS` (prefix match). T1 originally listed
each of its four routes as an individual exact-match entry, but that broke
down once T2 added path-parameterized routes (`/sources/{sourceUuid}`,
`/sources/{sourceUuid}/media`) -- a static tuple of exact strings can
never enumerate "every valid source UUID." T2 added one prefix entry,
`'/api/medianest/v1/'`, in `BASICAUTH_PREFIX_ALLOW_URIS` (see "Fork
delta" above) -- the entire bridge namespace is exempted as a unit, since
every route under it enforces its own complete, independent auth in
`BridgeView.dispatch()` regardless of Basic Auth.

Since the bridge's `Authorization` header carries a `Bearer <token>` value
that Basic Auth's own parser cannot understand, this exemption is required
for the bridge to be reachable at all when an operator has Basic Auth
enabled (`HTTP_USER`/`HTTP_PASS` set).

**Behavior note:** a request to an unmatched sub-path under
`/api/medianest/v1/` (no bridge route defines it) now falls through to
Django's ordinary URL-pattern-mismatch handling -- a plain 404, not a
Basic Auth challenge and not the bridge's own JSON error envelope (no
bridge view ever ran to produce one). This supersedes T1's "fails closed
behind Basic Auth" language for unlisted sub-paths, which described the
old exact-match design; there is no meaningful security regression, since
no route exists there for either Basic Auth or the bridge's own auth to
protect.

**The BasicAuth exemption and the bridge's own bearer-token check land in
the same commit.** Landing the exemption alone, even briefly, would leave
the bridge reachable with no authentication at all.

Every bridge request is gated by `medianest_bridge/views.py::BridgeView.dispatch()`,
in this order, each check short-circuiting on failure:

1. **Disabled check.** If `MEDIANEST_BRIDGE_TOKEN_FILE` is unset, unreadable,
   or empty, every request gets `503 PROVIDER_UNAVAILABLE`. Fail-closed: an
   unconfigured bridge is not reachable at all, not "reachable but
   unauthenticated." (503, not 404, because the contract's `Error.code`
   enum has no code that would honestly describe a 404 here.)
2. **CIDR allowlist** (`MEDIANEST_BRIDGE_ALLOWED_CIDRS`, optional,
   comma-separated). A mismatch returns `401 PROVIDER_AUTHENTICATION_FAILED`
   -- the vendored contract's `Unauthorized` response explicitly covers
   "missing or invalid bearer token, **or source CIDR not allowlisted**";
   there is no dedicated 403 for this case, only `ReadOnly` is 403.
3. **Bearer token** (`Authorization: Bearer <token>`), compared with
   `hmac.compare_digest` for constant-time comparison. Missing/invalid also
   returns `401 PROVIDER_AUTHENTICATION_FAILED`. The token is never logged
   or echoed in any response, success or error.
4. **Read-only gate** (`MEDIANEST_BRIDGE_READ_ONLY`, default `true`). Any
   non-GET/HEAD/OPTIONS request is rejected with `403 PROVIDER_READ_ONLY`
   while enabled -- implemented from T1 onward so T2/T3's write endpoints
   shipped read-only-by-default structurally, not by omission. As of T3
   this gate has teeth: `POST /sources` and `POST /sources/{uuid}/sync`
   genuinely mutate and are blocked by it (matching the contract's own
   403 `ReadOnly` response on both operations). `POST /sources/validate`
   is the one exception -- `BridgeView.read_only_exempt = True` on that
   view, because it never persists anything and the contract's own
   operation definition for it lists **no** 403 response at all (unlike
   the other two writes). Blocking a genuinely non-mutating request
   because of its HTTP method alone would have been a bug, not caution.
5. **Body-size gate** (`MEDIANEST_BRIDGE_MAX_BODY_BYTES`, default `65536`).
   Oversized requests get `413` with code `REQUEST_TOO_LARGE` -- flagged
   as a contract gap during T1 (no existing code described an
   oversized-body rejection honestly) and accepted by the contract owner
   as a canonical addition to `Error.code` for the T2 re-vendor
   (`bridge-openapi.v1.yaml` @ `713f9b4ac9efc24e0f285f9af58a50276f29ebb9`);
   it is a normal contract code now, not a proposed one.
   **T3 hardening** (a due obligation carried from the T1 verifier,
   through T2, to T3's first body-reading endpoints): the gate now
   actually reads the body (bounded to `limit + 1` bytes via
   `request.read()`) and checks the real byte count, rather than
   trusting the `Content-Length` header's stated value without
   verification -- and applies the same check even when that header is
   absent, instead of skipping the check entirely in that case (T1/T2's
   behavior). Precise scope of what this improves, researched by reading
   Django's own WSGI request-body handling directly rather than assumed:
   `django.core.handlers.wsgi.WSGIRequest` already wraps the WSGI input
   stream in a `LimitedStream` bounded by the `Content-Length` header's
   own value (defaulting to 0 bytes if that header is absent or
   malformed), and `LimitedStream.read()` enforces that bound even for an
   unbounded `.read()` call. For this fork's synchronous gunicorn worker
   class (`worker_class = 'sync'` in `gunicorn.py`), that means a request
   can never actually deliver more bytes to this app than its own
   declared `Content-Length`, regardless of what this gate does -- there
   is no "read unlimited bytes into memory" vulnerability at this layer
   to fix. What the T3 hardening actually adds: the size decision is now
   based on bytes Django's stream actually handed back, not a
   client-supplied number taken on faith. When `Content-Length` is
   absent or malformed, Django 6 assigns a zero-byte `LimitedStream`, so
   this gate observes 0 bytes and cannot detect an oversized chunked
   body -- it does not claim to. See
   `medianest_bridge/views.py::_read_body_is_oversized`'s docstring for
   the full reasoning.

None of this is implemented as Django middleware (`settings.MIDDLEWARE`) --
that would be a fourth upstream touch point beyond the three enumerated
above. It is a `dispatch()` override on a shared `BridgeView` base class
that every bridge view subclasses.

### Client IP for the CIDR gate

`medianest_bridge/auth.py::client_ip()` deliberately does **not** reuse
`common.utils.get_client_ip()`. That helper trusts the first entry of a
client-supplied `X-Forwarded-For` header, which a client can forge by
prepending arbitrary IPs. That's an acceptable trade-off for its one
existing caller (`HealthCheckView`'s `HEALTHCHECK_ALLOWED_IPS`, a
defense-in-depth check on an unauthenticated endpoint), but ADR-0006
promotes the bridge's CIDR allowlist to **primary access control** across a
real two-host LAN segment -- reusing the spoofable helper here would
silently defeat that.

The trustworthy signal instead is `X-Real-IP`, which this fork's own
openresty config (`config/root/etc/nginx/nginx.conf`) sets unconditionally
from `$remote_addr` on every proxied request (`proxy_set_header X-Real-IP
$remote_addr;`) -- nginx overwrites this header rather than passing through
any client-supplied value. `gunicorn.py` binds to `127.0.0.1` by default, so
gunicorn is only reachable through nginx's `proxy_pass`, not directly from
the LAN. Under that topology `X-Real-IP` is the actual TCP peer address as
seen by nginx and cannot be forged by the client. `REMOTE_ADDR` is used as a
fallback for direct-to-Django access with no proxy in front (`runserver`,
the Django test client).

This trust chain assumes nginx remains the sole ingress in front of
gunicorn; if a load balancer or another proxy is ever placed in front of
nginx, `X-Real-IP`'s trustworthiness needs re-establishing at that new hop.

**This assumption is not verified at the network layer -- only warned
about.** `LISTEN_HOST` (read by `gunicorn.py`, default `127.0.0.1`) is the
knob that must stay loopback for the assumption above to hold. Nothing in
this app can force gunicorn's actual bind address; if an operator sets
`LISTEN_HOST` to a non-loopback address while
`MEDIANEST_BRIDGE_ALLOWED_CIDRS` is also configured, a LAN host can reach
gunicorn directly, bypass nginx, and set `X-Real-IP` itself to impersonate
an allowlisted address -- silently degrading the CIDR gate to a no-op (the
bearer token is unaffected and still required, so this is a control
degradation, not a full auth bypass).

`medianest_bridge/auth.py::cidr_trust_warning()` detects exactly that
combination (CIDRs configured + `LISTEN_HOST` not loopback, checked via
the same env var and default `gunicorn.py` itself reads) and
`BridgeView.dispatch()` logs it loudly on every request while the
condition holds -- it never hard-fails the app, since an operator may have
a legitimate alternate ingress this app has no way to verify. The warning
text never contains the bearer token.

## Environment variables

| Variable | Default | Meaning |
| --- | --- | --- |
| `MEDIANEST_BRIDGE_TOKEN_FILE` | unset (disabled) | Path to a file whose stripped contents are the bearer token. Unset/missing/empty ⇒ bridge disabled, `503` on every request. |
| `MEDIANEST_BRIDGE_READ_ONLY` | `true` | Any value other than exactly `false` (case-insensitive) is treated as `true` -- fails closed to read-only. |
| `MEDIANEST_SINGLE_COPY` | unset | Leave unset for legacy installations. The exact value `enabled` intercepts managed downloads even before protection. [Protected writes](docs/shared-reads.md) also require a writable bridge and valid inventory. |
| `MEDIANEST_CLEANUP_HOLD` | unset | Set `true` on all workers and the bridge to [retain interrupted captions and block shared file deletion](docs/shared-reads.md#cleanup-hold). Only unset or the exact value `false` disables this hold. |
| `MEDIANEST_BRIDGE_MAX_BODY_BYTES` | `65536` | Integer. Enforced via `Content-Length` before any field-level validation. |
| `MEDIANEST_BRIDGE_ALLOWED_CIDRS` | unset (gate disabled) | Comma-separated CIDR list, e.g. `192.168.1.68/32`. A malformed entry fails closed to an empty (deny-all) list rather than silently admitting everything. |
| `MEDIANEST_BRIDGE_UPSTREAM_SHA` | `unknown` | Build-time git SHA of the tracked upstream commit, injected at image build time via the `Dockerfile`'s `ARG MEDIANEST_BRIDGE_UPSTREAM_SHA` (T5). `GET /meta`'s `upstreamCommit` reports the literal string `"unknown"` (not a fabricated value) whenever this is unset or empty -- true for the bare/local path (no container involved at all) and for any image build that omits the build-arg. See "Compatibility reporting" below for the wired value, its single canonical source, and build+run proof. |
| `MEDIANEST_BRIDGE_STORAGE_WARN_BYTES` | `5368709120` (5 GiB) | `storage` readiness component reports `degraded` at or below this many free bytes on `DOWNLOAD_ROOT`. |
| `MEDIANEST_BRIDGE_STORAGE_CRITICAL_BYTES` | `1073741824` (1 GiB) | `storage` readiness component reports `unavailable` at or below this many free bytes. Defaults are round numbers, not derived from any measured workload -- an operator with a better sense of their own disk growth rate should override them. |
| `MEDIANEST_BRIDGE_YOUTUBE_PROBE_ENABLED` | `true` | Any value other than exactly `false` (case-insensitive) is treated as `true`. Enables the `youtube` readiness component's real network probe (a `GET https://www.youtube.com/generate_204`, no auth/cookies, cached 120s). Meaningful only under the shared-egress-namespace deployment wiring (DECISIONS #29, M6b routing doc) where this process shares yt-dlp's VPN egress -- set to `false` for any deployment that does NOT use that wiring, where a probe result would describe the wrong network path; the component then honestly reports `not_configured`. See `medianest_bridge/readiness.py`'s module docstring for the full design rationale. |
| `MEDIANEST_BRIDGE_SOURCE_DEFAULTS` | unset (built-in profile) | JSON object of `POST /sources` field overrides, keyed by contract source type (`channel`, `playlist`) plus an optional shared `"*"` block merged under both before the per-type block wins on conflict. Read fresh per call, like every other variable here. **Unset**: both types get the built-in profile -- `write_nfo`, `copy_thumbnails`, `copy_channel_images` all `true`, `index_streams` `false`, `source_resolution` `"4320p"` (TubeSync has no "best" choice, so this caps at 8K and each video downloads at the highest resolution it offers), `fallback` `"n"` (next best resolution in any codec, so a video with no HD or no VP9 format still downloads), `sponsorblock_categories` every category except `music_offtopic` and `sub_langs` `"en"` (MED-931), and `media_format` set to `"Season {episode_yyyy}/s{episode_yyyy}e{episode_mmddnn} - {title_full_bounded} [{key}].{ext}"` (T1's date-based Plex-TV-Shows keys; a playlist is treated as its own show using the same scheme). **`{}`** (an explicitly empty top-level JSON object): the escape hatch back to plain `Source` model defaults for both types -- distinct from "unset". Any other JSON value: only `SourceForm` fields are allowed, EXCLUDING `source_type`/`key`/`name`/`directory` (the create contract itself owns those) and `target_schedule` (one fixed timestamp is meaningless as a default for every source). Boolean fields must be JSON `true`/`false`; a `media_format` whose rendered path has a `..` segment and a `filter_text` that is not a valid regular expression (both checked on the value the source form would store, so `.{ext:.0}.` or a list-typed `filter_text` cannot slip past) are rejected. Error details name the field and error code, never the configured value. Every source type must be COVERED -- either its own key is present (any value, including an explicit `{}`, which is a per-type opt-out that deliberately ignores `"*"` too) or `"*"` is present (covering both types). A type covered by neither is a configuration error, not a silent "no overrides": an operator who configures only `channel` must not get `playlist` sources created with plain defaults and no signal anything differs for that type. An unknown field, a forbidden field, an uncovered type, or a value that fails the same field-level/`run_edit_source_checks()` validation a real create applies is a configuration error -- see the `sourceDefaults` readiness component below and `POST /sources`' own 503 in that state. Never silently falls back to model defaults on an invalid value. |
| `TUBESYNC_SQLITE_JOURNAL_MODE` | `TRUNCATE` | **Not a `medianest_bridge` setting** -- read once at start-up by `local_settings.py.container` (fork point 13, MED-636). `TRUNCATE`, `DELETE` or `WAL`, case-insensitive; anything else logs a warning and keeps `TRUNCATE`. `WAL` lets the bridge's reads continue while TubeSync writes, which stops the "database is locked" timeouts during index crawls. Convert an existing database with TubeSync stopped; see "Switching the SQLite journal mode" under Operator commands. Ignored when `DATABASE_CONNECTION` is set. |
| `TUBESYNC_SQLITE_TIMEOUT` | `30` | **Not a `medianest_bridge` setting** -- read once at start-up by `local_settings.py.container` (fork point 13). Seconds a connection waits for SQLite's write lock before raising "database is locked"; whole numbers, clamped to 5-80 (below the 89 s nginx and 90 s gunicorn request timeouts). Anything that is not a whole number logs a warning and keeps 30. Ignored when `DATABASE_CONNECTION` is set. |
| `TUBESYNC_SYSLOG_DB_HIGH_SIZE` | `500000` | **Not a `medianest_bridge` setting** -- read by `hat-syslog-server` (`run` and `finish`, fork point 14, MED-655). Row count at which the log viewer's `syslog.db` deletes its oldest rows. An integer from 2 to 999999999999; anything else logs a warning and uses the default. |
| `TUBESYNC_SYSLOG_DB_LOW_SIZE` | `100000` | **Not a `medianest_bridge` setting** -- rows kept after a trim (fork point 14). An integer from 1 to 999999999999 and below the high size; otherwise a warning and the default (or a quarter of the high size when it is not below it). |
| `TUBESYNC_SYSLOG_DB_ARCHIVE` | `false` | **Not a `medianest_bridge` setting** -- `true` (or `1`, `yes`) writes trimmed rows to archive files next to `syslog.db` during run and on stop (`finish`), as upstream did (fork point 14). `false`, `0`, `no` or unset keeps it off; any other value logs a warning and keeps it off. |
| `TUBESYNC_ENABLE_FEED_SCAN` | `false` | **Not a `medianest_bridge` setting** -- read by `settings.py` (ADR-0004). `true` enables upstream's hourly YouTube Atom feed polling (`scan_feed`); `false` (default) skips it so MediaNest's `includeShorts`, `includeLivestreams`, `indexSchedule`, and `TUBESYNC_INDEX_ONLY_SKIP_METADATA` remain authoritative. |
| `TUBESYNC_DJANGO_TASKS_WORKERS` | `1` on SQLite (`determine_cores 2` with `DATABASE_CONNECTION`) | **Not a `medianest_bridge` setting** -- read by `django-tasks-default/run` (fork point 21). Defaults to `1` worker on SQLite (MED-636) to avoid `django_tasks_db` write-lock contention; set explicitly to override. |
| `LISTEN_HOST` | `127.0.0.1` | **Not a `medianest_bridge` setting** -- read by `gunicorn.py` to choose gunicorn's bind address. Must stay loopback (the default) for the CIDR gate's `X-Real-IP` trust to hold; see the warning behavior described just above. |

The app reads these values directly from the environment. An operator can
rotate the token file's contents without a process restart. The HTTP
read-only gate does not stop background workers.

## Compatibility reporting

`GET /meta` reports `bridgeVersion` (this app's own version constant,
`config.BRIDGE_VERSION`), `tubesyncVersion` (upstream's own `settings.VERSION`
string -- known stale relative to the actually-checked-out commit, see the
upstream audit; not something this app can fix, it's TubeSync's own
constant), and `upstreamCommit`. Current, verified truthful state of each
path:

- **Bare local path** (dev server, `manage.py test`, this repo's own CI if
  Actions is ever enabled without a build-arg pipeline): `upstreamCommit`
  reports the literal string `"unknown"`, never a fabricated value. Tested
  directly (`tests/test_endpoints.py::MetaEndpointTestCase`).
- **Image-build path (T5, wired)**: the `Dockerfile`'s final stage declares
  `ARG MEDIANEST_BRIDGE_UPSTREAM_SHA=""` and folds it into that stage's
  `ENV` block, so `config.py::upstream_sha()` reads whatever value the
  build invocation supplies (or the honest `"unknown"` fallback -- via
  that function's own `.strip() or 'unknown'` -- when the build-arg is
  omitted, exactly matching the bare-local behavior). No application code
  change was needed on top of T1-T4: `config.py::upstream_sha()` already
  read exactly this env var name.

  **The value itself is `bridge-openapi.v1.yaml`'s own definition, taken
  literally**: "Full git SHA of the upstream commit the fork tracks" --
  the fixed upstream base this fork branched from
  (`medianest_bridge/docs/migration-upgrade-proof.md`'s upstream-base
  commit), *not* this image's own build commit, which changes on every
  fork commit and is a different fact than what the contract field
  describes. That value has exactly one canonical source in this repo,
  `medianest_bridge/docs/UPSTREAM_SHA` (a single 40-character SHA, nothing
  else) -- both the fork's release workflow
  (`.github/workflows/medianest-bridge-release.yaml`) and this doc read
  from that one file rather than duplicating the literal SHA anywhere
  else, so a future upstream re-sync only has one place to update (see
  `medianest_bridge/docs/upstream-sync.md`).

  Build+run proof (both paths -- built with the pin, and built without any
  `MEDIANEST_BRIDGE_UPSTREAM_SHA` build-arg at all) is captured verbatim in
  `medianest_bridge/docs/image-build-proof.md`: exact `docker build`
  invocations, exact `docker run` + authenticated `curl /meta` transcripts,
  and the truthful value in one case and the literal `"unknown"` string in
  the other.

## Endpoints

All under `/api/medianest/v1/`, all requiring the bearer token. T1/T2
reads are `GET`; T3 writes are `POST`; MED-657's are `DELETE`.

**T1 (diagnostics):**

- `GET /health/live` -- liveness only, no database access.
- `GET /health/ready` -- per-component readiness (`application`,
  `database`, `queues`, `workers`, `ytDlp`, `ffmpeg`, `storage`, `youtube`,
  `cookies`, `plex`, plus `sourceDefaults` -- Plex T3, OPTIONAL in the contract,
  see below). Components that cannot be cheaply/honestly verified
  from the web process report `unknown`, never a fabricated `healthy` --
  see `medianest_bridge/readiness.py`'s module docstring for exactly which
  components and why, and for the (contract-silent, documented-here)
  overall-status aggregation rule. `sourceDefaults` (DECISIONS #54) reports
  whether `MEDIANEST_BRIDGE_SOURCE_DEFAULTS` currently parses and validates
  -- `healthy` if so, `unavailable` (with the specific error(s) in `detail`,
  never the env var's own raw value) otherwise. A `healthy` result names,
  in `detail`, any type whose explicit `{}` opts it out of a non-empty
  `"*"` block (the documented opt-out, but also what a half-edited
  configuration looks like), and an unexpected error in the check is
  logged and reported as `unavailable`. It's deliberately excluded
  from the contract's `components.required` list, so an older MediaNest
  caller pinned to a pre-Plex-T3 fixture stays conformant against a
  bridge that now reports it.
  Contract 1.2.0 (MED-623/MED-624) adds two OPTIONAL, always-sent,
  nullable fields to every component: `reason` and `latestVersion`.
  `ytDlp` reports `degraded` with `reason: "stale_ytdlp"` and
  `latestVersion` when the healthcheck has seen a newer yt-dlp release;
  `queues` reports `reason: "queue_paused"` for a paused consumer
  (`"stale_ytdlp"` when the opt-in pause mode of the stale guard did
  it); `workers` monitors both the four legacy `huey-*` services and
  the three `django-tasks-*` services (`django-tasks-default` instances,
  `django-tasks-net-limited`, `django-tasks-huey`), treats s6's `-1` PID
  (a stopped service) as down (`reason: "worker_down"`), and `queues`
  checks all of them for administrative pauses.
- `GET /meta` -- bridge version, upstream `VERSION` string (known stale
  relative to the actual checked-out commit -- see the upstream audit), and
  `upstreamCommit`.
- `GET /capabilities` -- capability negotiation. As of T2, `health`,
  `readSources`, and `readMedia` report `true`; every other capability
  (writes, tasks, Plex actions) stays `false` until the corresponding
  endpoints ship. T3 turned the validate/create/sync flags on, and
  MED-589 added `resolveChannelHandle` (contract 1.1.0, `true`). The bridge
  advertises `readDownloadQueue: true` from contract 1.7.0.

**T2 (read API, `medianest_bridge/views_sources.py`, all backed by
`medianest_bridge/mapping.py`'s pure Source/Media -> contract-schema
functions):**

- `GET /sources?key=<canonicalKey>` -- key-based lookup. `key` is
  required; missing or empty returns `400 SOURCE_INVALID`. Returns
  `{"data": [...]}` with zero or one item (`Source.key` is unique) --
  never a general paginated listing.
- `GET /sources/{sourceUuid}` -- source detail. A malformed UUID segment
  and a well-formed-but-nonexistent UUID both return
  `404 SOURCE_NOT_FOUND` (no separate 400 for bad ID syntax). The route
  uses Django's `<str:...>` path converter rather than `<uuid:...>`
  specifically so a malformed ID still reaches the view and gets this
  JSON envelope, instead of Django's ordinary URL-pattern-mismatch 404.
- `GET /sources/{sourceUuid}/media` -- paginated media for a source
  (`page`, default `1`; `limit`, default `50`, max `200`). Out-of-bounds
  or non-integer `page`/`limit` values are rejected with
  `400 SOURCE_INVALID`, not silently clamped -- the contract's bounds
  describe a valid request, not an auto-correction instruction. Ordered
  newest-published-first, matching the existing upstream convention in
  `sync/views/sources.py::SourceView`.

TubeSync-state -> contract-`normalizedState` mapping has no
contract-defined precedence, so `mapping.py` documents its own considered
choices inline -- most notably, TubeSync's `MediaState.UNKNOWN` maps to
`"discovered"`, not `"unknown"`, since it's a well-determined state
(indexed, no work item yet), not one the bridge genuinely cannot verify.

**Source choices, preview, defaults and size (contract 1.8.0)**

- `POST /sources` and `PATCH /sources/{sourceUuid}` take `includeShorts`
  and `includeLivestreams` (channels only; either set to true on a
  playlist is `400 SOURCE_INVALID`) and `downloadCapDays` (30, 180, 365 or
  null).
  `includeLivestreams` is TubeSync's `index_streams` and `downloadCapDays`
  its `download_cap`. TubeSync has no Shorts setting: `includeShorts` is a
  JSON record per source under `<config>/medianest-bridge/options/`, read
  by the fork's `Source.indexes_shorts()`. Turning a tab on asks for an
  index right away unless the source is paused (`source_options.py`).
  Turning one off keeps the videos already found, except on a source with
  TubeSync's `delete_removed_media` on (off in the built-in profile; an
  operator's `MEDIANEST_BRIDGE_SOURCE_DEFAULTS` can turn it on), where
  TubeSync's next index removes them like any video that leaves a channel.
  `Source.settings` reports all three.
- `POST /sources/preview` lists the requested tabs flat, through
  TubeSync's own yt-dlp options, and stops at `limit + 1` entries per tab
  (`limit` 1-500, default 100), so MediaNest can ask an admin before a big
  source downloads. Persists nothing; works in read-only mode
  (`source_preview.py`, `views_preview.py`).
- `POST /sources/reapply-defaults` gives every `acq-src-` channel (by ID)
  and playlist the current `MEDIANEST_BRIDGE_SOURCE_DEFAULTS` profile,
  minus the per-source fields. Video lists and sources being deleted are
  skipped and not counted. It never re-downloads a video and never renames a
  file. Any source save queues TubeSync's rename cascade, so while that is
  on (`RENAME_ALL_SOURCES` / `RENAME_SOURCES`), or a path field changes,
  a source whose new settings would move a downloaded file is
  reported as `needsRename` and left for
  `medianest_backfill_plex_sidecars`, and one with a download in progress
  as `busy` (`reapply_defaults.py`).
- Every source read carries `sizeBytes`, the sum of
  `Media.downloaded_filesize` over its downloaded videos.

**Subtitle and SponsorBlock switches (contract 1.9.0, MED-931)**

- `POST /sources` and `PATCH /sources/{sourceUuid}` take
  `downloadSubtitles`, `includeAutoSubtitles` and `sponsorBlock`
  (booleans, channels and playlists alike). They map to TubeSync's own
  `write_subtitles`, `auto_subtitles` and `enable_sponsorblock` without
  a migration for these switches (`media_options.py`). A change reaches
  videos downloaded after it; a downloaded video is never downloaded again.
- `Source.settings` reports the three switches plus `subtitleLanguages`
  (`sub_langs`) and `sponsorBlockCategories` (`sponsorblock_categories`,
  "all" expanded to the nine names). Languages and categories are set
  only by the source defaults.
- The built-in profile now sets `sponsorblock_categories` to every
  category except `music_offtopic` (owner decision 2026-12-09: a music
  video keeps its "non-music" talk and crowd) and `sub_langs` to `en`.
  It leaves the switches at TubeSync's model defaults (SponsorBlock on,
  subtitles off), and `POST /sources/reapply-defaults` never changes them,
  so a switch set from MediaNest is never reset. Reapply does bring the
  new category list to existing sources.
- `profile.subtitles`, `profile.autoSubtitles` and `profile.sponsorBlock`
  are still accepted and ignored; the top-level fields are the ones
  applied.

**Download queue (contract 1.7.0)**

- `GET /download-queue` returns `checkedAt` and `sources`. Each source has a
  waiting count and the IDs and titles of its active downloads. Sources with no
  waiting or active downloads are omitted. The endpoint reads local media and
  Huey state and works in read-only mode. It returns `401` when bearer or CIDR
  checks fail, and `503 PROVIDER_UNAVAILABLE` when the bridge is disabled.

**T3 (write API, `medianest_bridge/views_write.py`, backed by
`source_forms.py` and `sync_dedup.py`) -- the first mutation surface:**

- `POST /sources/validate` -- validates a candidate source **without
  persisting anything**. Runs `SourceForm`'s field-level checks for
  `sourceType`/`canonicalKey` plus a pure `validate_url()` shape
  cross-check that `canonicalUrl` matches the declared `sourceType` (no
  network call). Does **not** run the directory-traversal/media-format
  checks POST /sources runs -- `ValidateSourceRequest` has no `directory`
  field to check them against; this scope was flagged to the contract
  owner during T3 and codified as DECISIONS #27 on the canonical
  contract. `displayName` in the response is `canonicalKey` echoed back
  as an explicit placeholder (no TubeSync-side display name exists
  without a live metadata fetch, out of scope here) -- also codified in
  the contract's own schema description. Not blocked by
  `MEDIANEST_BRIDGE_READ_ONLY` (see the read-only gate section above).
  Also checks `MEDIANEST_BRIDGE_SOURCE_DEFAULTS` for the requested
  `sourceType` (after the request's schema and URL-shape checks, before
  its `sourceType`/`canonicalKey` field-level checks, so a request whose
  key fails those still gets the 503 while the configuration is broken)
  and returns `503 PROVIDER_UNAVAILABLE` when it's invalid, identical to
  `POST /sources`' own check below (`views_write.py`'s
  `_source_defaults_or_error()` is the one shared implementation both
  views call). Only the requested type's block (and `"*"`) is
  field-checked; a parse error, an unknown top-level key, an uncovered
  type or a non-object block fails every type. This is the 503 that matters for retries: MediaNest calls
  this endpoint before `POST /sources` and treats any validate failure
  as a definite, user-retryable failure, so a broken configuration fails
  cleanly here and the user can re-submit once an operator fixes it --
  see `POST /sources`' own bullet below for why its create-time 503 is
  only a backstop.
- `POST /sources` -- create-or-adopt on the canonical key. A `key`
  collision (an existing source already uses it) returns `409
  SOURCE_CONFLICT` with `existingSourceUuid`, adopt semantics, and always
  takes priority over a name/directory collision. A `name`/`directory`
  collision without a matching `key` collision returns `400
  SOURCE_NAMESPACE_CONFLICT` (a genuinely different canonical source,
  never merged). Concurrent creates for the same key converge via the
  real DB-level unique constraint: `form.save()` is wrapped in
  `try/except IntegrityError`, and on conflict the code re-queries
  (get-after-conflict) rather than trusting an earlier pre-check's
  now-stale result. `sourceType: "channel"` maps to TubeSync's
  `CHANNEL_ID` source type, never `CHANNEL` -- see `source_forms.py`'s
  module docstring for the reasoning and its consequence for what
  MediaNest must supply as `canonicalKey`. Fields the request schema
  doesn't supply (media format, resolution, codecs, filters, etc.) use
  TubeSync's own `Source` model defaults, obtained via `model_to_dict()`
  on a blank instance, overlaid with this bridge's own configured
  profile (Plex T3: `MEDIANEST_BRIDGE_SOURCE_DEFAULTS`, see "Environment
  variables" above) -- never a bridge-invented default outside that
  documented, operator-controlled overlay. A `MEDIANEST_BRIDGE_SOURCE_DEFAULTS`
  that fails to parse, or whose overlay for the requested `sourceType`
  fails validation, fails the whole request with `503
  PROVIDER_UNAVAILABLE` (checked before any DB query) rather than
  silently falling back to plain model defaults -- see the
  `sourceDefaults` readiness component above, which reports the same
  underlying check. This create-time check is a **backstop**, not the
  primary defense: `POST /sources/validate` (above) runs the identical
  check first, and MediaNest calls it before `POST /sources`, so a
  broken configuration should already have failed there with a 503
  MediaNest treats as a definite, re-submittable failure. A 503 reaching
  a caller from create's own check specifically has no dedicated retry
  semantics on the MediaNest side (its `translateBridgeWriteError` has
  no 503 case), so it is reconciled as an unknown outcome rather than
  retried -- do not rely on MediaNest retrying a create-time 503 on its
  own; the validate-time 503 is the one that gets a clean, user-visible
  retry. `profile` is
  accepted and structurally validated but not currently mapped onto any
  TubeSync field (no contract-level field-name/enum-value mapping exists
  yet); created sources use TubeSync's own (bridge-overlaid) defaults for
  everything `profile` might have described. **Side effect, deliberate:** a
  successful create goes through `Source`'s real `.save()`, firing
  `sync/signals.py`'s `post_save` receiver exactly as the HTML UI would
  -- schedules `check_source_directory_exists`, conditionally
  `download_source_images`, `TaskHistory.schedule(index_source,
  delay=600)` if the source is active, and
  `TaskHistory.schedule(save_all_media_for_source, ...)`.
- `POST /sources/{sourceUuid}/sync` -- wraps TubeSync's own
  `SourceSyncNowView` mechanism exactly (same `TaskHistory.schedule()`
  call, same `index_source` task, same `delay` setting). Bridge-side
  dedup checks for any *non-completed* `index_source` task for this
  source (running **or** merely scheduled/enqueued), not just actively
  executing ones -- `sync_dedup.py`'s module docstring documents the
  exact `TaskHistory.start_at`/`end_at` predicate this uses, derived from
  reading `common/huey.py`'s signal handler directly. Per the contract's
  own caveat, this is a static-analysis-derived best-effort dedup, not a
  dynamically-verified idempotency guarantee.

**MED-589 (contract 1.1.0, `medianest_bridge/views_resolve.py`, backed by
`channel_resolve.py`):**

- `POST /sources/resolve` -- body `{"url": "..."}` (required, 1-2048
  characters, no other keys). Resolves a channel URL MediaNest users
  paste as `https://www.youtube.com/@handle`, `/c/NAME` or `/user/NAME`
  to the channel's stable `UC...` ID with one flat yt-dlp metadata
  lookup, so MediaNest can then call `/sources/validate` and `/sources`
  with the canonical `/channel/UC...` form. The lookup runs here, on
  TubeSync's own YouTube egress (ADR-0006: MediaNest never contacts
  YouTube). Accepted: scheme `https`, no username/password, no port, host
  `youtube.com`, `www.youtube.com` or `m.youtube.com` (any case), path
  exactly `/@HANDLE` (3-30 of `[A-Za-z0-9_.-]`), `/c/NAME` or
  `/user/NAME` (1-100 of the same), optionally followed by a trailing
  slash or one of the tabs `videos`, `shorts`, `streams`, `featured`,
  `playlists`, `about`. Query string and fragment are ignored (YouTube's
  own channel share links carry `?si=...`). Anything else, including a
  percent-encoded character or a `/channel/UC...` URL (already
  canonical -- nothing to resolve), is `400 SOURCE_INVALID` without any
  lookup. The bridge rebuilds the lookup URL itself
  (`https://www.youtube.com/@HANDLE`, `/c/NAME`, `/user/NAME`) and never
  hands the caller's URL to yt-dlp. The lookup uses `get_yt_opts()` (so
  `cookies.txt` applies) with `extract_flat`, `playlist_items: '1'`, a
  10s `socket_timeout` and one extractor retry. Returns `200`
  `{"sourceType": "channel", "canonicalKey": "UC...", "canonicalUrl":
  "https://www.youtube.com/channel/UC...", "displayName": ...}`, where
  `displayName` is the channel title (`channel`, else `uploader`, else
  `title`; stripped, at most 200 characters) or `null`. A returned ID
  that does not match `^UC[A-Za-z0-9_-]{22}$` is `400 SOURCE_INVALID`;
  YouTube reporting no such channel (an HTTP 404, "does not exist", or
  "does the playlist exist?" from yt-dlp) is `404 SOURCE_NOT_FOUND`
  (`retryable: false`); any other lookup failure is `503
  PROVIDER_UNAVAILABLE` (`retryable: true`). These lookup outcomes are
  logged at warning with yt-dlp's message sanitized; the response never
  carries yt-dlp's own text. Persists nothing, so it is not blocked by
  `MEDIANEST_BRIDGE_READ_ONLY`. `GET /capabilities` reports
  `resolveChannelHandle: true`.

**MED-657 (contract 1.4.0, `medianest_bridge/views_delete.py`, backed by
`deletion.py` and `sync/source_delete.py`):** both are write routes, so
`MEDIANEST_BRIDGE_READ_ONLY` blocks them (`403 PROVIDER_READ_ONLY`) and
each call writes a `mutation_audit` line (the folder route logs
`source_key=` instead of `source_uuid=`). `GET /capabilities` reports
`deleteSource: true` and `deleteSourceFiles: true`.

- `DELETE /sources/{uuid}?deleteFiles=<true|false>` (default `false`) --
  runs TubeSync's own delete in one transaction: the source stops at once,
  its media move to a hidden copy (no schedule, nothing downloads,
  `filter_text` = the deleted uuid), and TubeSync's
  `delete_all_media_for_source` task removes them afterwards. Returns `202`
  `{"uuid", "canonicalKey", "directory", "deleteFiles", "normalizedState":
  "deleting"}`. With `deleteFiles=false` no file is touched, whatever the
  source's "delete files on disk" setting says. With `deleteFiles=true`
  the task also removes the whole download folder (TubeSync's
  `.to_be_removed` marker). A repeat call while the task runs returns the
  same `202` and does nothing new; `deleteFiles` in the body is what the
  first call asked for. Any `deleteFiles` value other than
  `true`/`false`/`1`/`0` is `400 SOURCE_INVALID`.
- While that task runs, `GET /sources/{uuid}` answers with the hidden
  copy's data under the deleted uuid and `normalizedState: "deleting"`,
  then `404` once it is done. `GET /sources?key=` no longer returns the
  hidden copy, and `POST /sources` for that key is `409 SOURCE_DELETING`
  (`retryable: true`, no `existingSourceUuid`) instead of offering the
  dying row for adoption. This also covers a source deleted in TubeSync's
  own UI.
- `DELETE /folders/{sourceKey}` -- deletes the folder `acq-src-<key>`
  (MediaNest's name for every source it creates; nothing else can be
  named) under `video/` and `audio/` (or the download root when
  `TUBESYNC_DIRECTORY_PREFIX` is off). The key must be 1-92 of
  `[A-Za-z0-9_-]` (else `400`). `409 SOURCE_CONFLICT` with
  `existingSourceUuid` while a live source uses the key or folder (also
  compared as resolved paths, so `./acq-src-x` or a subfolder counts, and
  checked again after the move: a source created meanwhile gets its folder
  back and the call answers `409`; if the new source already wrote into a
  recreated folder, the old contents stay in `.medianest-trash/kept-...`,
  which no sweep removes), `409
  SOURCE_DELETING` while one is still being deleted, `400` for a folder
  that is a symlink or resolves outside the download root, `404 FOLDER_NOT_FOUND` when nothing is there. The
  folder is first renamed into a `.medianest-trash/` directory next to it
  (one atomic rename, so a Plex scan right after the `200` already sees
  it gone) and then removed by a background thread; a later call also
  sweeps anything an interrupted removal left there (only entries named
  like its own, `acq-src-<key>-<32 hex>`), including a retry that gets the
  `404`. A move is named `pending-...` until the claim check passes, so a
  concurrent sweep never removes a folder that may still go back; a
  `pending-` entry older than 10 minutes (a crash mid-request) is moved
  back to its folder, or to `kept-...` if the folder exists again, and
  never deleted. Each call does that recovery first; while a younger
  `pending-` entry for the key exists it answers `409 SOURCE_DELETING`
  (retryable), never `404`. Returns `200`
  `{"canonicalKey", "folders": ["video/acq-src-..."]}` (paths relative to
  the download root).

**MED-809/810/813 (contract 1.6.0, `medianest_bridge/views_controls.py`,
backed by `pause.py` and `failure_kind.py`; MediaNest ADR-0038):**

- `PATCH /sources/{sourceUuid}` -- `updateSource`. The body has only
  `paused` (boolean) and `indexSchedule` (seconds, one of TubeSync's
  schedules except "never"); any other field, an empty body or a bad value
  is `400 SOURCE_INVALID` and changes nothing. Pause sets the source's
  `index_schedule` to NEVER and `download_media` off, so TubeSync stops
  indexing and a queued download does nothing when it starts. What resume
  brings back is kept in `<CONFIG_BASE_DIR>/medianest-bridge/paused/<uuid>.json`
  (no migration; the record sits beside `db.sqlite3`, so it is backed up
  with it). Resume restores the schedule and download setting, removes the
  record and asks for an index right away (the same dedup as sync-now). No
  record (a source set to "never" in TubeSync itself) resumes on the
  default schedule (`MEDIANEST_BRIDGE_SOURCE_DEFAULTS`' `index_schedule`
  for its type, else 24 hours). `indexSchedule` on a paused source sets
  what resume brings back. A video list is `400`; a source being deleted
  is `409 SOURCE_DELETING`. Returns the `Source`.
- Every `Source` now carries `settings` (`paused`, `pausedAt`,
  `indexSchedule`, `downloadMedia`), and `normalizedState` is `paused` for
  a paused source, ahead of every other state. A source is paused when it
  is not a video list, its schedule is NEVER and it still indexes videos
  or streams; a source with every index and download flag off stays
  TubeSync's own `disabled`, and the hidden row a deletion leaves has
  `index_videos` off, so it is never mistaken for one.
- `POST /sources/{sourceUuid}/media/{mediaId}/retry` -- `retryMedia`.
  Un-skips the video and queues a manual download the way TubeSync's
  redownload button does for a video with nothing on disk (fresh formats,
  then `schedule_manual_media_download()`), or a manual metadata fetch when
  it has no metadata yet. `202` with the `MediaItem`; a download already
  running is left alone. `409 MEDIA_DOWNLOADED` for a downloaded video
  (this route never deletes a file), `409 SOURCE_PAUSED` on a paused
  source, `404 MEDIA_NOT_FOUND` for a video not on this source.
- `POST /sources/{sourceUuid}/media/{mediaId}/skip` -- `skipMedia`. Sets
  `skip` and `manual_skip` as TubeSync's skip button does (so a later index
  keeps it skipped) and revokes the video's queued downloads, override ones
  included. `409 MEDIA_DOWNLOADED` for a downloaded video, `409 MEDIA_BUSY`
  (retryable) while it downloads. Retry undoes it.
- `MediaItem.failureKind` is set exactly when `error` is: `unavailable`,
  `private`, `members_only`, `age_restricted`, `geo_blocked`, `upcoming`,
  `temporary`, `disk_full` or `unknown`, matched from the stored error text
  (`failure_kind.py`).

Every response (success and error) echoes `X-Request-ID`. A caller-supplied
`X-Request-ID` header is echoed verbatim when it is a valid UUID; otherwise
the bridge generates a new UUID4. `X-Correlation-ID`, if supplied, is logged (paired with the request
ID) but is not itself part of any response schema.

Errors use the vendored contract's RFC 7807-style envelope
(`type`/`title`/`status`/`code`/`detail`/`requestId`/`retryable`). No raw
stack traces or exception messages ever reach a response body -- unhandled
exceptions are caught by `BridgeView.dispatch()`'s catch-all, logged
server-side via `common.logger.log.exception(...)`, and returned as a
sanitized `500 INTERNAL_PROVIDER_ERROR`.

## Structured logging (not a metrics stack)

T4 researched what this fork already has for operational metrics before
building anything: no Prometheus, no metrics endpoint, no existing hook
anywhere in the codebase to attach to (confirmed by inspection, not
assumed -- there is no `django_prometheus`/`prometheus_client` dependency
in `Pipfile`, and no metrics-shaped view in `common/` or `sync/`).
Bolting on a new metrics stack for this alone would be a new dependency
and a new operational surface for a single fork app to carry; the honest
T4 deliverable instead is consistent, greppable request/outcome logging
through the same `common.logger.log` this app already uses everywhere
else -- no new dependency, no new infrastructure.

Every bridge request produces exactly one line via `BridgeView.dispatch()`
(`views.py::_log_outcome`), regardless of which gate or view produced the
response:

```
medianest_bridge: request_complete route=<path> method=<verb> status=<code> duration_ms=<float> request_id=<uuid>
```

Every mutation *attempt* (any non-GET/HEAD/OPTIONS request to a bridge
route -- accepted or rejected, including a read-only rejection) also
produces one audit-shaped line (`views.py::_log_mutation_audit`):

```
medianest_bridge: mutation_audit route=<path> outcome=<accepted|rejected_<CODE>> source_uuid=<uuid-or-'-'> request_id=<uuid>
```

`source_uuid` comes from the URL's own `source_uuid` kwarg when the route
names one (`POST /sources/{uuid}/sync`), or from a successful
`POST /sources`'s response body (the uuid didn't exist before that
request). Neither line ever contains the bearer token or a filesystem
path -- by construction, not by scrubbing: the five/four fields logged
are route, method, status, duration, request id, outcome, and source
uuid, none of which can carry either.

## Contract

`medianest_bridge/contract/bridge-openapi.v1.yaml` is a vendored, read-only
copy of the canonical MediaNest contract, currently version 1.11.0. See the
[compatibility matrix](docs/compatibility-matrix.md) for release pairs and
protected datasets. Contract 1.9.0 (MED-931) adds the
`mediaOptions` capability and the subtitle and SponsorBlock switches (see
"Endpoints"). Contract 1.9.0 (MED-925) also adds the
`verifyVideoFileRemoval` capability. For single-video deletion with
`deleteFiles=true`, a verified 204 includes `X-MediaNest-File-Removal: verified`.
Pass the original list UUID and `mediaUuid` to replay a verified deletion.
An unconfirmed file state returns a retryable conflict and keeps any
remaining provider media row available for retry. Old rows without file
evidence may require operator reconciliation. The bridge migration creates
the table that stores these per-download removal records.

Contract 1.8.0 added `POST /sources/preview`, `POST /sources/reapply-defaults`,
the source choices, `Source.sizeBytes` and the optional `previewSource`,
`sourceOptions` and `reapplySourceDefaults` capabilities.

Contract 1.7.0 added `GET /download-queue` and the optional
`readDownloadQueue` capability. Contract 1.6.1 added `Source.nextCheckAt`. Contract 1.6.0 added source
scheduling and pause controls, video retry and skip, and `MediaItem.failureKind`.
Contract 1.5.0 (MED-730, TubeSync #80 and MediaNest #3388) added `POST /videolists`,
`POST /sources/{sourceUuid}/videos` and
`DELETE /sources/{sourceUuid}/videos/{videoId}?deleteFiles=<bool>`, the
video-list request and response schemas, `Error.code` `MEDIA_BUSY`, and
`Capabilities.oneOffVideoDownload` now true. `POST /sources` refuses the
reserved `medianest-videolist-` key prefix. No required field changed.
Before that, contract 1.4.0 (MED-657),
from MediaNest main `89c6fc651aee` (PR #3161, byte-identical), added `DELETE /sources/{sourceUuid}?deleteFiles=<bool>`,
`DELETE /folders/{sourceKey}`, the `SourceDeletion` and `FolderDeletion`
schemas (both now in `contract_fixtures.json`), the `SourceKey` parameter,
`Error.code` `SOURCE_DELETING` and `FOLDER_NOT_FOUND`,
`Source.normalizedState` `deleting`, and the optional
`Capabilities.deleteSourceFiles`; `listSourcesByKey` and `createSource`
describe how a source being deleted is reported. No required field changed.
Before that, contract 1.3.0 (MED-635),
MediaNest `3e57252260c520ec34fa4237592d49e0f7653442`, the squash merge of
MediaNest #3100 to `main` (byte-identical to the branch copy `133dc07` first
vendored), added the optional, nullable `Source.title`: the channel or
playlist title `sync/tvshow_nfo.py::resolve_show_title()` resolves (what the
source's `tvshow.nfo` gives Plex), or null when nothing better than `name` is
known. MediaNest shows it as the source's display name, since `name` is the
derived `acq-src-<key>`. No path, response or required field changed. Before
that, contract 1.2.0 (MED-623/MED-624), MediaNest
`22a5062f1bb4d2d260c3dd551f1fa6706b3cfe5b`, the squash merge of MediaNest
#3082 to `main`, added the optional, nullable `ComponentStatus.reason` and
`ComponentStatus.latestVersion`. Before that, contract 1.1.0 (MED-589),
MediaNest `03aae130702e1a1cc36e9839f3d807c2bc3a28b5`, the squash merge of
MediaNest #2783 to `main`, added `POST /sources/resolve`, the `ResolveSourceRequest`/`ResolvedSource`
schemas (both now in `contract_fixtures.json`) and the optional
`Capabilities.resolveChannelHandle`; no existing schema changed. Before
that (MediaNest repo,
`docs/planning/tubesync-integration/bridge-openapi.v1.yaml` @
`0e7d2375b42ac99505b11c4c1b88294f234d8d03`, the squash merge of MediaNest
#2404 to `main`, a description-only re-vendor scoping the source-defaults
503 to the requested source type). Its contract file is byte-identical to
the pre-merge branch commit `479b97ea4fa990def968f99db7052b04cafd5e0d` this
copy first recorded; only the header's SHA and the fixture's sha256 below
changed when re-synced to the merged commit. History: T1 vendored `ce17a28773a6f3866c9c9235ae4eae04f4bafff4`; T2
re-vendored `713f9b4ac9efc24e0f285f9af58a50276f29ebb9`
(`REQUEST_TOO_LARGE` joining `Error.code`'s enum); T4 re-vendored
`35a9c069fe4f1512ff7b606c33c0c2a11c7efa76` (description-only, DECISIONS
#27: codifies `/sources/validate`'s slice-1 scope and
`ValidatedSource.displayName`'s placeholder, both already implemented
exactly this way since T3); `a7689cdc7a87f93f0ddc8a5c8efd9d9ec7c88eda`
(2026-09-24) added the OPTIONAL `sourceDefaults` property under
`HealthReady.components.properties` (DECISIONS #54) -- NOT added to that
object's `required` list, so `contract_fixtures.json`'s
`health_ready_component_names` is unchanged;
`f84aa1853cf8b3ba2cd4c68be6dca8b997e64731` (2026-09-25) declared
`POST /sources`' own 503 `ProviderUnavailable` response;
`118834c5c4e1611ac51694334feeb93d2b4ae1f2` (2026-09-25) further declared
`POST /sources/validate`'s own 503 `ProviderUnavailable` response and
rewords the shared `ProviderUnavailable` response description (and
DECISIONS #54) to say MediaNest treats the validate-time 503 as a
definite, re-submittable failure the user can retry once an operator
fixes the configuration, while the create-time 503 remains a backstop
only, reconciled as an unknown outcome (never blind-retried) -- matching
`views_write.py`'s own `ValidateSourceView`/`CreateSourceView` docstrings;
and this re-vendor (`479b97ea4fa990def968f99db7052b04cafd5e0d`,
2026-09-25, merged as `0e7d2375b42ac99505b11c4c1b88294f234d8d03`) scopes the source-defaults 503 to the requested source type
(as `_source_defaults_or_error()` validates it), limits "serves no
endpoint" to a disabled bridge, and states that a bridge reporting
`sourceDefaults` says `healthy` (never `not_configured`) with nothing
configured, and may put a `detail` on a healthy status.
Only response/description text changed across these last four
re-vendors -- no `components.schemas` shape changed, confirmed by
`test_contract_conformance.py`'s own PyYAML cross-check. Do not edit this
file directly -- re-vendor from the canonical source instead.

`medianest_bridge/contract/contract_fixtures.json` is a small JSON
extraction (required fields + enums for the schemas this app exercises)
generated once from that YAML, so `medianest_bridge/tests/test_endpoints.py` can
assert response shape using only the stdlib `json` module -- no new Pipfile
dependency. `test_contract_conformance.py` sha256-locks the fixture against
the vendored YAML (so the two can never silently drift) and, only when
PyYAML happens to be importable (it is a transitive dependency of the
`hat-syslog` pin already in `Pipfile`, via `hat-json` -- not a dependency
this app adds), cross-checks the fixture was actually derived correctly
from the YAML rather than hand-edited.

## Tests

`medianest_bridge/tests/` (Django test runner, same as upstream):

- `test_config.py` -- env var parsing/defaults/fail-closed behavior,
  including `MEDIANEST_BRIDGE_SOURCE_DEFAULTS` (Plex T3): unset -> built-in
  profile, `{}` -> the no-overrides escape hatch, invalid JSON/unknown
  field/forbidden field -> `SourceDefaultsConfigError`, `*`-block
  merging, a type covered by neither its own key nor `*` ->
  `SourceDefaultsConfigError` (not a silent no-overrides fallback), an
  explicit per-type `{}` -> an allowed opt-out that ignores `*` too, and
  `validate_source_defaults()`'s own field-level/
  `run_edit_source_checks()` pass (a bad `media_format`, no raw env
  value ever echoed in an error message).
- `test_next_check.py` -- contract 1.6.1: `nextCheckAt` from a queued
  index or the hourly sweep, revoked (marked, held by huey or dropped by
  the worker), expired, failed and other sources' rows ignored, live rows
  from before the last crawl or re-enqueued while workers are busy kept,
  null while paused, inactive or indexing.
- `test_source_controls.py` -- contract 1.6.0: pause, resume and schedule
  through `PATCH /sources/{uuid}` (record kept and removed, default
  schedule with no or a broken record, video lists and deleting sources
  refused), retry and skip of one video (manual download or metadata
  fetch, queued downloads revoked, downloaded/paused/busy refusals), and
  `failureKind` phrase matching.
- `test_auth.py` -- client-IP resolution, CIDR allow/deny,
  `hmac.compare_digest` patch-asserted as the actual comparison mechanism.
- `test_dispatch.py` -- the full gate order end-to-end: disabled,
  CIDR-denied, missing/invalid/valid token, read-only blocking non-safe
  methods, oversized body, request-ID echo/generation, unhandled-exception
  sanitization, and that the token never appears in a response body or a
  log call.
- `test_endpoints.py` -- each of the T1 diagnostic endpoints' response
  shape against the vendored contract fixtures, plus the "never fabricate
  healthy" invariant for `queues`/`workers` (still unverifiable outside a
  real s6-overlay deployment) and that `youtube`'s real probe result
  (mocked, never a live network call) is actually wired through to the
  response. See `test_readiness.py::YoutubeProbeTestCase` for the probe's
  own success/timeout/refused/disabled/caching behavior, and
  `test_readiness.py::SourceDefaultsCheckTestCase` (Plex T3) for the
  `sourceDefaults` component's healthy/unavailable/overall-aggregation
  behavior and its own "never echoes the raw env value" assertion.
- `test_contract_conformance.py` -- the fixture/YAML sha256 lock described
  above.
- `test_basicauth_exemption.py` -- redesigned for T2's prefix-based
  exemption: the prefix entry is present, every bridge route (including
  the parameterized ones) resolves under it, a real UUID path reaches the
  bridge's own auth (not a Basic Auth challenge) while a non-bridge route
  still requires Basic Auth, and the prefix match has an exact boundary
  (`/api/medianest/v1x...` does not match).
- `test_listen_host_trust.py` -- the `LISTEN_HOST`/CIDR trust warning:
  emitted when CIDRs are configured and `LISTEN_HOST` is non-loopback, not
  emitted otherwise, never contains the token, and never blocks the
  request it's logged alongside.
- `test_mapping.py` -- `mapping.py`'s Source/Media -> contract-schema
  functions against real ORM rows: state-mapping precedence, the
  `source_type` channel/playlist collapse, downloaded-vs-undownloaded
  media field population, and the `MediaState.UNKNOWN` -> `"discovered"`
  choice.
- `test_sources.py` -- the T2 read endpoints end-to-end: contract shape
  (via `test_endpoints.py`'s `assert_matches_schema`), key-lookup
  required-param handling, malformed/nonexistent-ID 404 handling,
  pagination bounds (rejected not clamped, including the exact-200
  boundary), ordering, and non-GET method rejection (12 method x route
  combinations).
- `test_write_sources.py` -- the three T3 write endpoints: valid/invalid
  requests for each, the `channel` -> `CHANNEL_ID` mapping assertion,
  read-only-mode behavior (blocked for create/sync, exempt for validate),
  key/name/directory conflict handling (409 vs 400, with
  `existingSourceUuid` on the former), that create genuinely schedules an
  `index_source` `TaskHistory` row (a real, directly-assertable side
  effect, not mocked), that a repeated sync-now does not duplicate a
  still-pending task, directory-traversal rejection, that validate never
  persists anything, contract-shape conformance for every success
  response, and body-size hardening against a real write route with a
  real JSON payload. `SourceDefaultsCreateTestCase` (Plex T3, in the same
  file) covers the built-in profile landing on a created channel/
  playlist, the `{}` escape hatch, `*`/per-type merge, and an invalid
  `MEDIANEST_BRIDGE_SOURCE_DEFAULTS` producing `503 PROVIDER_UNAVAILABLE`
  with nothing persisted and no raw env value in the response body.

- `test_resolve_source.py` (MED-589) -- `POST /sources/resolve`: every
  accepted URL shape and the rebuilt lookup URL actually passed to yt-dlp
  (never the caller's), rejected shapes (http, other hosts, ports,
  credentials, `/channel/UC...`, `/watch`, extra segments, bad charset or
  length, percent-encoding) and body shapes, all with no lookup; the 200
  body, the 404/503 mapping (message markers and the structural
  `HTTPError` 404), an invalid returned ID, display-name fallbacks,
  warning-not-error logging, no yt-dlp text or secrets in a response,
  gating (401/503/413, read-only exemption, route not swallowed by
  `sources/<uuid>`), and `resolveChannelHandle: true`. yt-dlp is always
  mocked.

Run with `cd tubesync && python3 manage.py test medianest_bridge` (or omit
the app label to run the full suite, upstream included).

## Operator commands

`sync/management/commands/medianest_backfill_plex_sidecars.py` (Plex T4) is a
new, wholly fork-owned management command -- like `sync/tvshow_nfo.py`
(Plex T2), a new file rather than an edit to an existing upstream one, so it
adds no "Fork delta" upstream touch point above. It applies Plex T3's
per-type `MEDIANEST_BRIDGE_SOURCE_DEFAULTS` profile to one or more
already-existing sources and backfills the Plex TV-library sidecars
(renamed video files, per-episode NFOs, thumbnails, `tvshow.nfo`) their
already-downloaded media would have had if created under that profile
from the start -- for sources that predate Plex T3, or predate an operator
changing `MEDIANEST_BRIDGE_SOURCE_DEFAULTS`.

Dry-run by default; `--apply` is required to change anything on disk or
in the DB. `--source <uuid>` (repeatable) or `--all-bridge-sources`
(every source whose `directory` AND `name` both start with `acq-src-`)
selects which sources to process; exactly one of the two is required.
Never deletes a file. Resumable: a second `--apply` changes nothing
(content is compared before any write, and a source is saved only when a
field actually changes).

**Rename-cascade gate.** Saving a source (via `SourceForm`, same as a
real edit) fires TubeSync's own `source_post_save` signal, which
unconditionally schedules `save_all_media_for_source` -- and that task,
once a huey consumer processes it, always schedules
`rename_all_media_for_source` in turn (`sync/tasks.py`, upstream-owned).
That task calls upstream `Media.rename_files()` directly, with none of
this command's own refusal checks, and `Path.replace()` silently
overwrites a same-stem sidecar at the destination. It only skips a
source when both `settings.RENAME_ALL_SOURCES` is `False` (env
`TUBESYNC_RENAME_ALL_SOURCES`, **default `true`** --
`tubesync/settings.py`/`local_settings.py.container`) and the source's
`directory` is not listed in `settings.RENAME_SOURCES` (env
`TUBESYNC_RENAME_SOURCES`, a comma-separated list, default empty) -- so
on a typical deployment that cascade WILL run a few minutes after this
command saves a source, and would silently clobber exactly the media
this command itself refused to touch. To prevent that, `--apply` runs
the same per-media decision logic a dry-run would (touching nothing)
*before* saving any source whose overlay would actually change a field:
when the cascade is enabled for that source and any media would be
refused, the source is **not saved at all** -- nothing for it changes,
one error is counted, and stdout names the refused count and tells the
operator to resolve the conflicts, or set `TUBESYNC_RENAME_ALL_SOURCES=false`
(and drop the source's directory from `TUBESYNC_RENAME_SOURCES`), before
re-running. The same happens, counted as `in_flight` rather than as an
error, when the overlay can change the rendered path (`media_format`,
`source_resolution`, `source_vcodec`, `source_acodec`, `prefer_60fps`,
`prefer_hdr` or `fallback`) or the sidecars written on finishing
(`write_nfo`, `copy_thumbnails`), or turns `copy_channel_images` on, and
any of the source's media is downloading right now (or finishing, still
under its lock). This applies with the cascade on or off. That download
would finish under the old name, which the cascade would rename later
unchecked, and it has not created its final file yet, so this run could
rename another video onto that path first. Dry-run runs the same preflight
and stops the source the same way, so its summary matches `--apply`'s.

Per-media and per-source failures are both logged and printed to stdout
(a `FAILED`/`SKIPPED`/`LOCKED` line naming the media or source), and
counted without aborting the rest of the run, but the command then exits
non-zero, as it does when media were skipped as locked or a selected
source has no T3 profile (a handle-based channel), so re-run it once the
cause is fixed. A missing current file, one that is not a regular file
(a directory), an occupied target for the video (on disk -- a dangling
symlink counts -- or claimed by another media earlier in the same run,
as its video or a sidecar destination, dry-run included), an occupied or
so-claimed destination for any sidecar `rename_files()` would move, OR an
already-occupied target-side `.nfo` that no move of this media's own
would bring (this command's own NFO write would otherwise silently
clobber it right after the video moves), is an error -- nothing moves. A
foreign target-side `.jpg` is left alone and does not block the rename.
With `{key}` in the profile, `rename_files()` also moves every path under
the source directory whose name contains the media's key; the dry-run
lists those moves (`key_matched_moves`), and one that would take another
media's video or sidecar, or a directory, or whose destination is already
taken, is an error, as is a current file or target directory reaching
outside `DOWNLOAD_ROOT` through a symlink, or a current or target
directory reached through a symlink inside it (`rename_files()` resolves
both). The whole run is refused when `DOWNLOAD_ROOT` itself goes through a
symlink, and a whole source when any of its downloaded rows is recorded
through a symlinked directory, when its directory contains another
source's or lies inside one, or when its media_format would put an
episode NFO at `tvshow.nfo` or on the video file itself. The media_format
itself is also checked for what media data could do to it, so an empty
source cannot save an unsafe one. It must use the whole `{key}`, in a part
of the path no `..` segment removes, since
dates, titles and episode numbers repeat and only the video ID is unique
per media. It must not be able to leave the source directory, which rules
out `uploader`/`playlist_title` (never cleaned, so they can hold `/`), a
format spec with a `/` fill or a nested field (which can supply one), a
directory made only of title fields or padded fields that can render
`..`, and literal `..` segments, the source's own name included. Its file
name must not be able to render as empty, `.` or `..` either. It must
also not be able to name a video after `tvshow` or a channel image in the
source directory. Before any of that, a source whose
directory holds any symlink or special file (FIFO, socket, device) is
refused outright; TubeSync never creates those itself. A media already at
its target
gets the same checks before its NFO and thumbnail are written. An
existing episode `.nfo` that is not this media's own (or is a symlink,
or not a regular file at all, which is never read) is never overwritten, nor carried onto the target NFO name by either
move set (`rename_files()` would overwrite it there). No channel-image
download is queued while any file it writes (`thumbnail.jpg`,
`banner.jpg`, `background.jpg`, `poster.jpg`, `season-poster.jpg`) is a
symlink, even a dangling one (it would write through them), or anything
other than a regular file (a directory or FIFO), or while the source
directory is missing and no save in this run recreates it. A
source directory that resolves outside `DOWNLOAD_ROOT` is an error in both
modes: no `tvshow.nfo` is written and no image download queued. So is a
source directory path taken by a regular file or a dangling symlink. An
overlay that would turn `copy_channel_images` on while such a link exists
(or the source directory resolves outside `DOWNLOAD_ROOT`) makes the
source an error in both modes, refused before anything is saved: saving
that overlay would otherwise queue TubeSync's own image download
unconditionally, ahead of this command's own checks.
Adopting an
earlier half-finished move (the video already sits at its target but the
database row does not, from a prior run that moved the file and then
failed before saving) that left a stray same-key sidecar behind, or whose
target is a symlink, resolves outside `DOWNLOAD_ROOT`, or belongs to
another media (its video, a sidecar of one, or a file an earlier rename in
this run moves there), is also an error
-- nothing is adopted, moved, or deleted; a stray old-name sidecar in the
target's own directory counts too (only names that are the target's stem
plus a `.` are its own). `--apply` saves only the
overlay fields that change, onto a freshly read source row; processes
media that finish downloading while it runs; and, after an overlay that
can change the rendered path, counts media that started downloading after
that check (skipped or not) as `in_flight` and exits non-zero so the run
is repeated. Dry-run turns `TUBESYNC_SHRINK_OLD` off
so its metadata reads write nothing. The known limits (locked media, the
cascade settings read in the command's own process, legacy names without
the key, the in-flight race, downloads still in progress, legacy stored
publish dates) are listed in
`docs/release-notes-bridge-v1.1.0.md`. `--apply` refuses to run unless the effective user
owns `DOWNLOAD_ROOT`, so new files and `Season YYYY/` directories stay
writable by TubeSync. See the command's own module docstring for the
full per-media/per-source decision logic (it is long enough that
duplicating it here would just drift out of sync), and
`sync/tests/test_backfill_plex_sidecars.py` (not
`medianest_bridge/tests/` -- this command lives in the upstream `sync`
app's own management-command directory, following the existing
`create-tvshow-nfo`/`import-existing-media`/etc. commands there) for its
test coverage: dry-run leaves everything unchanged, an exact target-tree
assertion for both a channel and a playlist source, the N4 fix
(an NFO gets written even when nothing needed renaming), idempotent
second `--apply`, non-bridge sources left untouched by
`--all-bridge-sources`, a `CommandError` (nothing changed) for an
invalid `MEDIANEST_BRIDGE_SOURCE_DEFAULTS`, the rename-cascade gate
(blocking a save when the cascade is enabled and a refusal or an
in-flight download exists, proceeding when it is disabled or nothing is
refused, dry-run stopping the source the same way with a matching
summary), the target-side sidecar collision, dangling symlinks at the
video and sidecar targets, a directory as the current file, an adoption
with a leftover stray sidecar, one source's overlay-validation failure
not stopping `--all-bridge-sources`, and the per-source directory
snapshot (`Path.rglob`) built once and reused across every
already-in-place/adopted media of that source instead of once per
media.

Run as the app user, dry-run first:
```
docker exec -u app <container> python3 /app/manage.py medianest_backfill_plex_sidecars --all-bridge-sources
docker exec -u app <container> python3 /app/manage.py medianest_backfill_plex_sidecars --all-bridge-sources --apply
```

If `--apply` reports that it skipped a source because of the
rename-cascade gate, either fix the reported per-media conflicts (or wait
for the reported downloads to finish) and re-run, or set
`TUBESYNC_RENAME_ALL_SOURCES=false` and remove that source's directory
from `TUBESYNC_RENAME_SOURCES` before re-running. Running the backfill
with the cascade off is recommended in any case (see the release notes'
known limits).


### Switching the SQLite journal mode (MED-636)

WAL needs the database on a local filesystem (not NFS/SMB), because readers
share memory through the `db.sqlite3-shm` file. Keep `db.sqlite3`,
`db.sqlite3-wal` and `db.sqlite3-shm` together: copying only `db.sqlite3`
while TubeSync runs can lose recent commits.

Before switching:

- Run one TubeSync version against the file at a time (stop, then start).
  Every connection re-applies its journal mode, so an older image running
  beside a WAL one would flip the file back to `TRUNCATE`.
- A persisted `/config/tubesync/local_settings.py` replaces the image's
  settings file at start-up and would hide this variable. Check it does
  not exist, or port the change into it.
- `synchronous = NORMAL` keeps the database consistent after a crash, but
  a power loss can roll back the last few commits (SQLite's documented
  WAL trade-off). TubeSync re-indexes from YouTube, so that is accepted.

To switch on:

1. Stop the container (`docker compose stop tubesync`).
2. Back up `/config/db.sqlite3`, together with `db.sqlite3-wal` and
   `db.sqlite3-shm` if they exist (they can after a crash, or once the
   file is already in WAL). Nothing else may have the database open.
3. Convert once, from the host or a throwaway container with `sqlite3`:
   `sqlite3 /path/to/config/db.sqlite3 'PRAGMA journal_mode=WAL;'` prints
   `wal`. WAL is stored in the file, so this persists.
4. Set `TUBESYNC_SQLITE_JOURNAL_MODE=WAL` in the env file and start the
   container. The log shows `Requested SQLite journal mode: WAL`; confirm
   the file itself with `PRAGMA journal_mode;` (prints `wal`). The
   dashboard's database size counts only `db.sqlite3`, not `-wal`.

Step 3 is belt and braces: with the env set and nothing else holding the
file, the first connection would convert it too.

To switch back (or before rolling back to an image older than
`bridge-v1.2.3`, which forces `TRUNCATE` on every connection): stop the
container, run `sqlite3 /path/to/config/db.sqlite3 'PRAGMA journal_mode=DELETE;'`
(this checkpoints the WAL into the main file and removes `-wal`/`-shm`),
unset the variable, and start the container.

### Shrinking an existing syslog.db (MED-655)

The row cap stops `syslog.db` growing, but SQLite reuses the space of
deleted rows rather than returning it, so a file that grew under the old
defaults keeps its size. The trim itself runs only when the upgraded
server receives a new log line, so first run the new image long enough for
that (any activity logs; `SELECT COUNT(*) FROM log;` on a read-only open
shows at most the high size). Then stop the container and run
`sqlite3 /path/to/config/state/hat/syslog.db 'VACUUM;'` (SQLite can need
free disk up to twice the file's current size while it rebuilds it).
Alternatively, with the container stopped, move `state/hat/syslog.db`
somewhere else, which needs no free space and no prior trim; the service
creates a new empty one on start. Archive files from the old defaults
(`syslog.db.1`, `syslog.db.2`, ... beside it) can be removed the same way.

## License

This app is part of the `KingInYellows/tubesync` fork and is distributed
under the same AGPLv3 license as the rest of this repository (see
`LICENSE` at the repository root, byte-identical to upstream's own
`LICENSE` -- verified, not assumed, see
`medianest_bridge/docs/agpl-compliance.md`). Corresponding source for any
deployment of this fork -- including this app -- is available via the
public fork repository (`github.com/KingInYellows/tubesync`, confirmed
public), satisfying AGPLv3 §13's network-use clause.

**Fork-delta notice**: `medianest_bridge` is original code added by this
fork; it is not present in upstream `meeb/tubesync` at the pinned
upstream-base commit (`medianest_bridge/docs/UPSTREAM_SHA`). It is
licensed identically to the rest of this repository, AGPLv3, under the
unmodified `LICENSE` at the repository root. The upstream files this
fork's delta touches ("Fork delta" section above) remain licensed as
upstream TubeSync itself is licensed, modified only as that section
describes. See `medianest_bridge/docs/agpl-compliance.md` for the full
verification record and open items flagged for legal review.
