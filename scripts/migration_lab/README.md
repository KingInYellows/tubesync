# Offline Django qualification for the existing-video migration

Run from the root of a local TubeSync checkout. Use Linux with CPython 3.12,
`libseccomp.so.2`, Git supporting `--no-lazy-fetch` and `uv`. The scripts use
the current committed HEAD and an exact, locally available provisional commit.
They do not need a second worktree, running services, personal settings,
provider credentials or library mounts.

## Prepare a dedicated environment

The pinned requirements cover the SQLite bridge tests and PyAV for the
synthetic media lab. They omit the optional production database drivers.
Use a populated local uv cache. If it is empty, obtain the pinned packages in
a separate authorized dependency setup before attempting offline qualification.

```sh
qa_dir=$(mktemp -d)
uv venv --offline --python 3.12 "$qa_dir/venv"
uv pip sync --offline --python "$qa_dir/venv/bin/python" \
  scripts/migration_lab/requirements-test.txt
python_qa="$qa_dir/venv/bin/python"
"$python_qa" -c 'import av, django; print(av.__version__, django.get_version())'
git --no-lazy-fetch cat-file -e e4ea09fceb76fd403ab15cc8272ea0a916986376^{commit}
```

## Run the suites

```sh
"$python_qa" scripts/migration_lab/test_django.py
```

Use `--suite stock` for the full `medianest_bridge.tests` package on HEAD,
or `--suite pinned` for all migration test modules on provisional TubeSync
`e4ea09fceb76fd403ab15cc8272ea0a916986376` with only HEAD's migration modules
and tests overlaid. The default runs both in sequence. Record the printed
commit IDs, test counts, failures and skips for each run.

The helper blocks socket creation for itself and subprocesses before running
Git or Django. Failure to install the filter stops qualification. Each suite
gets a separate private temporary archive, SQLite database, Huey stores,
home and download tree. The repository's yt-dlp patches are applied only to
a temporary package copy. The helper removes its temporary trees on exit.
The isolated virtual environment remains available for reuse.

The stock branch skips adoption scenarios when the single-copy models are
absent. A missing pinned commit leaves provisional compatibility unverified.
The cross-filesystem test needs writable `/dev/shm` on a different device
from the temporary tree. Check skips before claiming coverage.

These are Django tests. The separate MediaNest loopback rehearsal exercises
HTTP, generated video and the Plex double. None of these checks establish live
readiness, scanner behavior, appliance permissions or approval to migrate.
