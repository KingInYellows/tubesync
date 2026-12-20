# Migration/upgrade proof (T4)

**Historical evidence through `bridge-v1.10.0`.** The captured runs below
predate `sync.0040_creator_episode` and `medianest_bridge.0002` through
`0005`. The [1.11.0 upgrade](release-notes-bridge-v1.11.0.md#upgrade-and-rollback)
requires a separate rehearsal.

1. **Check for unrecorded model changes.** The test suite's
   `medianest_bridge/tests/test_migrations.py::ZeroMigrationsTestCase`
   runs `manage.py makemigrations --check --dry-run` as a genuinely
   separate `subprocess.run(...)` call and fails the test if its exit
   code is non-zero -- i.e. if any model change (in `medianest_bridge` or
   anywhere else) is ever left uncaptured by an existing migration file.
   This check permits committed migrations in any app. Inspect the actual
   migration files and upgrade plan separately.
   **Not** `django.core.management.call_command()` in-process: an earlier
   version tried exactly that, and it corrupted shared Django app/
   migration-loader state for every test running afterward in the same
   process (11 unrelated test failures + 1 error appeared across both
   medianest_bridge and upstream sync tests the moment it ran in-process;
   confirmed by toggling it on/off, not guessed -- see this test's own
   docstring for the full account). The subprocess form doesn't share
   that state with the surrounding test run at all, so it's the correct
   isolation here, not merely a workaround. This has also been checked
   manually via `manage.py makemigrations --check --dry-run` on every
   T1-T4 commit ("No changes detected" every time -- see each commit
   message/PR body), but it is now a standing assertion in the suite
   itself, not only a command someone has to remember to run.

2. **Rehearse the upgrade from the pinned upstream base
   (`docs/UPSTREAM_SHA`) on an existing TubeSync database.** This is not a
   rehearsal against whatever `meeb/tubesync` `main` is today. Not
   expressible as a single `manage.py test` run --
   requires two different code checkouts running sequentially against
   the same database file -- so this was executed once as a scripted
   procedure and the output captured here. No destructive step: a fresh
   throwaway sqlite file, a disposable git worktree, both discarded
   afterward.

## Procedure (reproducible)

Angle-bracket and `/path/to/...` values below (`<fork-worktree>`,
`/path/to/shared-local-settings.py`, the pre-built `ts-bridge-test:latest`
image) are environment-specific substitutions, not commands that work
from a clone with no further setup.

```bash
# 1. A disposable worktree at the upstream-base commit this fork tracks --
#    read from medianest_bridge/docs/UPSTREAM_SHA (the single canonical
#    source, per upstream-sync.md's Step 3), not hardcoded here, so
#    re-running this procedure after a re-pin checks out the *current*
#    base, not the one recorded when this doc was first written. (The
#    original pin was confirmed identical to origin/main and
#    upstream/main at fork creation time, per the T1 upstream audit.)
git worktree add --detach /tmp/upstream-base-checkout \
  "$(cat tubesync/medianest_bridge/docs/UPSTREAM_SHA)"

mkdir -p /tmp/shared-upgrade-db

# 2. Both checkouts' local_settings.py point DATABASES at the SAME file:
#    /shared-db/upgrade-proof.sqlite3 (mounted from /tmp/shared-upgrade-db).
#    Otherwise identical to tubesync/tubesync/local_settings.py.example.

# 3. Run against the container image this app's own test suite uses
#    (all Pipfile deps pre-installed; see this app's README "Tests"
#    section for how that image is built).
docker run --rm \
  -v <fork-worktree>:/workspace-fork \
  -v /tmp/upstream-base-checkout:/workspace-base \
  -v /tmp/shared-upgrade-db:/shared-db \
  ts-bridge-test:latest bash -c '
    cp -a -t /usr/local/lib/python3.12/site-packages/yt_dlp/ /workspace-fork/patches/yt_dlp/*
    cp /path/to/shared-local-settings.py /workspace-base/tubesync/tubesync/local_settings.py
    cd /workspace-base/tubesync && python3 manage.py migrate --no-input

    cp /path/to/shared-local-settings.py /workspace-fork/tubesync/tubesync/local_settings.py
    cd /workspace-fork/tubesync
    python3 manage.py migrate --no-input --verbosity=2
    python3 manage.py makemigrations --check --dry-run --verbosity=2
    python3 manage.py check
  '

# 4. Cleanup (no destructive step against anything persistent):
git worktree remove /tmp/upstream-base-checkout
rm -rf /tmp/shared-upgrade-db
```

## Captured result (this exact run)

Re-run 2026-12-14 for the re-pin to upstream `v0.19.4`
(`80b82997b1e049dced94bf614a31e0421ed2b39d`), against `chore/sync-upstream-v0.19.4`.
The production `Dockerfile` build hit the sandbox's known Cosmopolitan APE
`binfmt_misc` exit-127 limit in `quickjs-extracted` (see
`image-build-proof.md`), so both rehearsals below ran inside a
`debian:13-slim` test container built from the merged `Pipfile` (all
runtime + dev packages, including `django-tasks-db==0.13.0`,
`huey[stats]`, `mysqlclient`, and `patches/yt_dlp`), against fresh
throwaway SQLite databases and disposable git worktrees.

### Rehearsal A -- Upstream `v0.19.4` database -> synced fork

**Step 1 -- upstream-base checkout (`v0.19.4`), fresh database:**
All upstream migrations applied cleanly (`admin`, `auth`, `common` `0001`-`0004`,
`contenttypes`, `django_tasks_database` `0001`-`0021`, `hueystats` `0001`,
`sessions`, `sync` `0001`-`0039_alter_metadata_options_alter_metadataformat_options`).

**Step 2 -- same database file, codebase swapped to the synced fork HEAD:**
```
Operations to perform:
  Apply all migrations: admin, auth, common, contenttypes, django_tasks_database, hueystats, medianest_bridge, sessions, sync
Running pre-migrate handlers for application admin
[... pre-migrate handlers for every installed app, including django_huey ...]
Running migrations:
  Applying medianest_bridge.0001_video_file_removal... OK (0.020s)
Running post-migrate handlers for application admin
[... post-migrate handlers for every installed app ...]
```
Only the bridge's own isolated `medianest_bridge.0001_video_file_removal`
applied; zero upstream `sync` or `common` migrations were added or altered.

**Step 3 -- `makemigrations --check --dry-run` on the upgraded database's codebase:**
```
No changes detected
```

**Step 4 -- `manage.py check` on the fork against the upgraded database:**
```
System check identified no issues (0 silenced).
```

### Rehearsal B -- Live upgrade (`bridge-v1.9.0` database -> synced fork)

**Step 1 -- `bridge-v1.9.0` (`1dea9993`) checkout, fresh database:**
Applied `v0.18.4` upstream migrations (`sync` through `0037_alter_source_fallback`,
`common` `0001`-`0004`) plus `medianest_bridge.0001_video_file_removal`.

**Step 2 -- same database file, codebase swapped to the synced fork HEAD:**
```
Operations to perform:
  Apply all migrations: admin, auth, common, contenttypes, django_tasks_database, hueystats, medianest_bridge, sessions, sync
Running migrations:
  Applying django_tasks_database.0001_initial... OK
  [... django_tasks_database.0002 through 0021 ...]
  Applying hueystats.0001_initial... OK (0.015s)
  Applying sync.0038_source_audio_track... OK (0.023s)
  Applying sync.0039_alter_metadata_options_alter_metadataformat_options... OK (0.020s)
```
Followed by `No changes detected` (`makemigrations --check --dry-run`) and
`System check identified no issues (0 silenced).` (`manage.py check`).

## What this does and does not prove

The rehearsed revision added no migrations to upstream `sync`/`common` and
upgraded cleanly both (a) from an upstream `v0.19.4` database (applying
only `medianest_bridge.0001_video_file_removal`), and (b) from a
`bridge-v1.9.0` database (applying only upstream `django_tasks_database`,
`hueystats`, and `sync.0038`/`0039`), with zero unrecorded model changes
and a clean `manage.py check`.

Does not prove: anything about a real Docker image upgrade's *file
system* layer (image layer changes, volume permissions, s6-overlay
service definition changes) -- only the Django/database layer, which is
what the schema-upgrade proof checks.
