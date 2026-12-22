# Supervised existing-library operations

This command is for the TubeSync operator during an explicitly approved,
continuously supervised maintenance interval. It has no URL or scheduled
entry point. The existing disposable adapter still requires its private
`.synthetic` marker. An ordinary read-only export grants no write authority.

## Preserve the writer that activated the store

Before changing images, pin the exact TubeSync and controller images, their
configuration, and the original registry and ledger. A pre-release store
whose `identity.json` lacks `bootstrap` requires its matching preview writer.
This command refuses that format, and the earlier writer cannot read an
activated bootstrap store. There is no in-place conversion.

Keep the matching pair available until all receipt, reconciliation and
reversal obligations are settled. If an older campaign is still active,
hold the upgrade. Under separate recovery authority, use that campaign's
compatible pair and original mounts to inspect and settle it. Preserve all
evidence and protection. Do not edit a registry, run bootstrap recovery on
an activated store, substitute a fresh store or switch to a legacy writer.
If the matching pair is unavailable, keep writers stopped.

## Prepare the stop and independent evidence

1. Preserve the release, controller state, databases, queues and all source
   material. Validate a separately maintained recovery point and its restore
   rehearsal. Account for the original bytes, independent copies of every
   original, projected serving copies, generated NFOs, retained partial
   writes, file allocation overhead and free-space reserves.
2. Stop ordinary writers, delayed work, competing hosts and scanners. Confirm
   the exact Plex library root is the `video` child of the approved download
   mount. Confirm cleanup and every other scanner exclude the private
   locations. A dedicated process cannot see competing hosts. The supervisor
   must verify both sides continuously and stop on any uncertainty.
3. Provision an empty owner-only `.medianest-custody` directory beside `video`
   on the **same mount** before the [fenced export](medianest-migration-export.md).
   Cross-bind renames can fail even on one device. Separately provision
   owner-only durable state and independent recovery directories outside
   downloads, configuration and every scan or cleanup tree. Capture the
   decimal device and inode of each. Reuse those exact locations. Never
   reset a missing or interrupted store.
   Confirm Linux directory locks, directory fsync, anonymous `O_TMPFILE`
   publication using `linkat` through `/proc/self/fd` on the state and
   configuration mounts, and no-replace directory rename on configuration.
   Unsupported storage must remain held.
4. Keep the deployment sealed and the normal bridge read-only. Confirm zero
   actual Plex registrations, consumers, pending jobs in the application and
   all five physical queues, outstanding removal work and active owner claims.
   Keep the protected household policy and sealed legacy inventory. Require
   each of the following exact values in the dedicated process.

```sh
MEDIANEST_WORKERS_HELD=true
MEDIANEST_CLEANUP_HOLD=true
MEDIANEST_PLEX_SCAN_HOLD=true
MEDIANEST_SINGLE_COPY=enabled
MEDIANEST_BRIDGE_READ_ONLY=true
MEDIANEST_BRIDGE_YOUTUBE_PROBE_ENABLED=false
TUBESYNC_RESET_CONFIG_DIR=False
TUBESYNC_RESET_DOWNLOAD_DIR=False
```

Run the exporter with its read-only binds. Run this operation command in the
reviewed application image, as the TubeSync file owner, without normal startup,
provider credentials or network. Only the supervised operation needs write
access to the existing configuration, downloads, controller and backup
locations. The configuration's `tasks` subtree must stay mounted read-only.
The dedicated SQLite connection starts query-only. Only scoped adoption
and reversal can enable ORM writes. The command never starts a consumer,
requests provider data, changes the serving policy or schedules a scan.

## Bind authorization separately from each request

The supervisor must independently authorize and supply both file digests.
A digest protects integrity. It cannot establish that a person authorized
the work. Keep every document in an encrypted, owner-only location, with
mode 0700 directories and 0600 regular files. Supply immutable files, using
the SHA256 of the exact bytes. Keep stdout private too.

```sh
python -B -m medianest_bridge.migration_operations \
  --grant /operator/grant.json --grant-sha256 "$APPROVED_GRANT_SHA256" \
  --request /operator/request.json --sha256 "$APPROVED_REQUEST_SHA256"
```

This abbreviated example uses placeholders and an expired interval. Replace
the item placeholder with the complete reviewed v1 bridge item. Use the same
ordered upload list, plan digest, target, recovery digest, caps and interval
as the controlling application. Recompute identities from the approved
mounts. The maximum is 100 uploads. The byte cap covers the sum of all
originals. Hash and copy throughput limits apply to content reads.

```json
{
  "version": 1,
  "direction": "apply",
  "target": {"serverId":"example","sectionId":"1","dataset":"default","epoch":"example-v1"},
  "digest": "<planHash>",
  "items": ["<reviewed item>"],
  "maxUploads": 1,
  "maxBytes": 104857600,
  "startsAtMs": 1700000000000,
  "expiresAtMs": 1700003600000,
  "recoveryHash": "<sha256>",
  "export": {"directory":"/operator/export-1","sha256":"<manifestDigest>"},
  "fence": {"path":"/operator/fence.json","sha256":"<fenceDigest>"},
  "state": {"directory":"/operator/state","identity":["101","2345"]},
  "backup": {"directory":"/vault/backup","identity":["102","3456"]},
  "custody": {"directory":"/downloads/.medianest-custody","identity":["100","1234"]},
  "reserveBytes": 1073741824,
  "hashBytesPerSecond": 8388608
}
```

Bind the following independent observation before the export. On apply its
raw file hash must match the fenced export. The supervisor verifies the
underlying observation, scanner exclusions, holder, recovery and expiry.
Keep the approved host and target stable.

```json
{
  "version": 1,
  "target": {"serverId":"example","sectionId":"1","dataset":"default","epoch":"example-v1"},
  "host": "example",
  "observationDigest": "<sha256>",
  "writersStopped": true,
  "scansHeld": true,
  "cleanupHeld": true,
  "scannerRoots": ["/downloads/video"],
  "startsAtMs": 1700000000000,
  "expiresAtMs": 1700003600000
}
```

## Issue one request and retain the response

Every request has `version: 1`, `target`, `planHash` and `action`. Use exactly
the following additional fields.

| Action | Extra fields | Successful result |
| --- | --- | --- |
| `inspect` | None | v1 target, features and inventory |
| `status` | `uploadId` | Prepared and pending flags, with any verified stage and adoption receipts |
| `prepare`, `stage`, `adopt`, `verify`, `release` | `item`, `expiresAtMs` | v1 receipt for that forward effect |
| `lockUndo`, `undo`, `verifyUndo`, `finishUndo` | `item`, `expiresAtMs` | v1 receipt for that reverse effect |

An item contains `uploadId`, `creatorId`, `selected`, `destination`,
`originals`, `occurrences`, `metadata` and `priorHash`. Preserve the exact
export order, generations, sizes, digests, kinds, source and media IDs.
Include the selected upload's id, title, channel, channel_id and upload_date.
The command rejoins the original evidence under the stop. Receipts carry
version, action, planHash, uploadId, scope and proof. Verify the scope as the
canonical SHA256 of `[target, planHash, item]` and retain every private receipt.
Only the local operator exposes `supervisedMigration=true`. Ordinary
`singleCopyWrites` remains false.

- Authorize one initial reservation per new creator. Existing shows can
  accept several ordered episodes. Prepare every item and stage all recovery
  copies before adoption. Adopt one item, verify it, and complete the
  controller's separately authorized Plex scan, reference and playback
  checks before advancing. Release only when the controller verifies the
  reviewed batch. Release drops the scoped claim. All operational holds stay
  in place.
- The first prepare creates durable private claims, controller records and
  a pinned `.medianest-custody-v1` registry under the configuration root.
  Preserve the registry, queues, state, backups and custody together.
  The bounded export inventories each verified parked generation as
  `custody` and can reuse its content digest. The legacy builder rechecks
  all recorded entries. An unrecognized folder, missing receipt or changed
  generation blocks a clean inventory.
- For newly adopted media, retain exact `.info.json` and `.live_chat.json`
  siblings privately with the other originals. Never publish raw metadata
  or chat into the projected creator tree. Preserve supported serving
  artwork and captions and generate creator and episode NFOs. Existing
  managed files must satisfy their entire owner manifest.
- On timeout or ambiguous output keep the deployment held. Inspect status
  and retry the identical request under valid authority. Physical storage
  and database evidence must agree with the journal. An unwitnessed move
  requires explicit reconciliation. Keep all partial files and backups.
  Never infer completion from a missing source, an open intent or free space.
- Undo needs an explicit separate `direction: "undo"` grant. A later approved
  recovery rehearsal and fresh external stop may bind the exact original
  manifest after the forward deadline. They cannot extend forward authority.
  MediaNest must prove the same restore point, components and versions. The
  proof digest includes the rehearsal dates and can change for reversal.
  TubeSync pins the original digest on prepare, checks it on forward work
  and records each new grant separately. If prepare never arrived, undo
  inspection revalidates the unchanged tree and catalog against the archived
  export and returns its digest and the fresh stop. An absent preparation
  confers no permission to lock or undo an item.
  Keep the same plan, host, target, ordered items, stores, sealed controls
  and queue generations. Lock prepared items in reverse order, undo and
  verify each, then reconcile the controller and Plex before finishing.
  Undo parks the generated serving files and restores the original inodes.
  It leaves the recovery copies and journals intact.

A successful TubeSync receipt alone does not establish household playback,
permission to resume normal workers, or approval for cleanup or disposal.

## Recover an interrupted first prepare

The first prepare publishes a complete `state/bootstrap-v1.json` before
creating any ledger files. It stages the private registry under a name
ending in the intent digest. Activation renames the complete directory to
`.medianest-custody-v1` under configuration. A process exit cannot expose a
partially written intent or SQLite image. Keep every named file. Never move
aside, edit, unlock or reconstruct an ambiguous ledger.

1. Stop dispatch and retain both sides' evidence. Verify the old process has
   exited, the original holder and host, downstream quiescence, all writer
   and scanner exclusions, backups and every hold. A timeout cannot establish
   that a process has stopped. The command also takes nonblocking exclusive
   locks on both the configuration and state directories.
2. If the intent never appeared and all stores are pristine, use ordinary
   inspection and status under current authority. If the registry was already
   activated, use ordinary inspection and status too. Resolve a lost reply
   from the actual receipts. Neither case authorizes a bootstrap recovery.
3. For an interrupted prefix, independently compare the original grant and
   prepare request digests, campaign, manifest, item order, host, storage
   identities and recovery proof with the complete private intent. Obtain
   explicit approval for that exact intent SHA256 and the recovery action.
   Supply a current approved grant and matching v1 `inspect` request. After
   the original export expires, only a separately approved undo grant with a
   current stop and verified rehearsal of the same recovery point is usable.
4. Run this operation directly in the isolated operator process, outside
   normal request forwarding. Keep its private output with the approvals.

```sh
python -B -m medianest_bridge.migration_operations \
  --grant /operator/grant.json --grant-sha256 "$APPROVED_GRANT_SHA256" \
  --request /operator/inspect.json --sha256 "$APPROVED_INSPECT_SHA256" \
  --recover-bootstrap "$APPROVED_BOOTSTRAP_SHA256"
```

Recovery accepts only the exact initial sequence of empty images and pins,
with empty backup and custody directories and unchanged source evidence.
Unknown files, missing intermediate records, active locks and drift stop
recovery. The result includes `bootstrapDigest`, `grantDigest` and false
`prepared` and `pending` flags. Check ordinary inspection and status under
current authority before reconciling the controller. Recovery reserves no
upload and performs no migration step. Apply still needs a separately
authorized prepare within the original export interval.
