# Existing YouTube library evidence

Use the supervised TubeSync exporter for a separately approved MED-1068
assessment or a maintenance preflight. It installs no endpoint. It reads the
deployed SQLite schema, the five Huey databases and their sidecars, and the
download tree. It never starts a normal worker, contacts a provider, changes
protection, rebuilds the acquisition index or authorizes a migration.

## Prepare the reader

Use a reviewed TubeSync image with its packaged FFprobe. Start only the
Python command below as the application UID in a dedicated network-isolated
process. Bypass the normal image entrypoint. Mount the configuration,
download root and child volumes **read-only** at their verified paths.
Use the deployed directory-prefix setting. Omit external database connections,
provider credentials and normal service startup. The reader uses a read-only
Django connection and in-memory task backends. Never run this export via
`manage.py` or through application startup.

Use a private encrypted operator volume outside every scanner, service,
backup-expiry and cleanup root. Create a new empty export directory with mode
0700 and a separate request file with mode 0600 beneath another owner-only
directory. Protect all evidence indefinitely. Transport only the manifest and
its indexed pages to approved readers. The walk checkpoint and byte ledger
stay on the TubeSync side.

The operator must independently verify the approved machine, section, image,
dataset epoch, source scope and actual mounts. Supply exact decimal device
and inode strings from the reader's namespace. The example below uses
synthetic identities and an expired interval. A requested source set must
match all bridge-managed source UUIDs. The inventory includes native controls,
unclaimed files and pending work across the whole download root.

```json
{
  "version": 1,
  "mode": "observe",
  "target": {
    "serverId": "synthetic",
    "sectionId": "1",
    "dataset": "default",
    "epoch": "example"
  },
  "configRoot": "/config",
  "downloadRoot": "/downloads",
  "directory": "/operator/export-1",
  "mounts": { ".": ["100", "1001"], "video": ["100", "1002"] },
  "database": ["100", "2001"],
  "bridgeSources": ["00000000-0000-0000-0000-000000000001"],
  "startsAtMs": 1700000000000,
  "expiresAtMs": 1700003600000,
  "hashBytesPerSecond": 8388608,
  "maxBytes": 21474836480,
  "entriesPerSecond": 50,
  "pageSize": 250,
  "reserveBytes": 1073741824,
  "allowSeekableProbe": false
}
```

Run from the packaged application directory. Use the approved SHA256 of the
exact request bytes. Enforce the same deadline on the entire foreground
process group. Never auto-renew or schedule a continuation.

```sh
python -B -m medianest_bridge.migration_export \
  --request /operator/request.json --sha256 "$APPROVED_REQUEST_SHA256"
```

An optional `--pages N` caps the number of walk pages in that invocation.
A partial receipt carries a checkpoint digest, cumulative charges and the
reason. It conveys no absence, eligibility or write authority. Within the
same grant, resume a page-limited run with the original arguments plus
`--resume "$CHECKPOINT_DIGEST"`. An exhausted byte or time budget needs
a new grant, a fresh directory and a new request. Preserve the earlier
directory intact. An unexpected interruption or incomplete publication
requires review before using any checkpoint. Never overwrite earlier evidence.

To reuse hashes in a separately approved interval, include a `cache` object
with `directory` and the previous receipt's `checkpointDigest`. Alternatively
supply `directory` and `sha256` of an unexpired complete manifest. The reader
reuses only successful video proofs for the same target, mounts, application
database identity, probe revision and exact file generation. It rewalks the
tree and joins current database rows, queue work and sidecars. A prior grant
or writer stop never carries over.

## Measure the work

The reader debits each file's logical bytes before hashing, including failed
attempts. FFprobe normally counts decoded frames from the same throttled
stream. It receives no named input. An unverified stream, missing duration,
bad subtitle evidence or unknown track cannot establish a healthy group.
The timeline identifier describes the observed bytes. It makes no inference
about historical SponsorBlock settings.

With explicit permission, `allowSeekableProbe` enables one additional pass
on the already-open descriptor for an MP4, M4V or MOV that failed streaming.
This covers indexes stored after the frames. The reader charges another full
file size before that attempt and paces the average over the pass. FFprobe
can seek and burst within a pass. Leave this option off for a strict
instantaneous storage limit. No second content hash or temporary video copy
is made. The media budget excludes database queries and independent hashes
of bounded Huey stores. Include those separate reads in the assessment scope.

The export reports observed free bytes by device and checks the minimum
reserve on each media device and the evidence volume. The migration planner
must separately budget peak staging, independent backups, snapshots,
retained originals, recovery and rollback space. Retention implies no
realized space saving.

## Distinguish the two modes

- `observe` works before protection. Active writes can invalidate evidence.
  Current database and five-queue snapshots bracket the final file generation
  check. A change or missing store refuses a complete result. Future Django
  work is distinguished from actionable READY rows, including the special
  max-date sentinel. Opaque Huey work remains unknown. No task arguments
  are deserialized from broker payloads.
- `fenced` additionally requires `fenceDigest`, the SHA256 of the approved
  independent operator record of stopped external writers. The coordinator
  must bind this digest, the target and the returned manifest digest to its
  own expiring authority. The exporter checks local process and s6 state,
  protected household policy, the existing sealed inventory, zero Plex
  registrations, all five queue files and sidecars, open tasks, pending
  removals and ownership claims. Supply every setting below exactly.

```text
MEDIANEST_SINGLE_COPY=enabled
MEDIANEST_BRIDGE_READ_ONLY=true
MEDIANEST_WORKERS_HELD=true
MEDIANEST_CLEANUP_HOLD=true
MEDIANEST_PLEX_SCAN_HOLD=true
MEDIANEST_BRIDGE_YOUTUBE_PROBE_ENABLED=false
TUBESYNC_RESET_CONFIG_DIR=False
TUBESYNC_RESET_DOWNLOAD_DIR=False
```

This stop keeps ordinary shared writes disabled. A process-local check cannot
attest other containers, followers or host schedulers. Independently compare
their stopped state and physical task files before and after every operation.
Do not drain work by running cleanup. A pending job, including a future task,
keeps fenced export blocked.

## Verify the transport and the stop

A complete receipt pins the exact bytes of `manifest.json`. The
`tubesync-migration-v1` manifest has a header, eight collection counts and
ordered page descriptors with index, collection, rows and SHA256. Each
`page-000001.json` style file is a JSON array. Keep row order and all
evidence fields. Missing, reordered, modified or incomplete pages are unsafe.

TubeSync consumers can call `migration_export.load_export(directory, digest,
fenced=True)` to reconstruct the v1 inventory. Compare the complete target,
request digest and independent fence digest with the approved record. Use
`verify_fence(evidence, check_catalog=True)` to compare the complete original
catalog and filesystem generations before the first effect. Use
`verify_fence(evidence, upload_ids=[...])` for each selected preimage before
its first change, followed by the ordinary item-level prior proof checks.
At each subsequent effect boundary, use `verify_fence(evidence)` and the
adapter's current-state and journal checks. An earlier placement can
legitimately have changed a prior path. Never replay from a stale preimage.

Any deadline, capacity, scope, identity, queue, receipt, ownership or proof
failure stops that step. Preserve evidence, keep writers stopped where already
fenced and reconcile actual state. Never infer success from a lost reply.
