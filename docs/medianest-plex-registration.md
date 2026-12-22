# Offline Plex registration isolation

This operation changes TubeSync's registry. It needs its own approval.
Restoration is a separate decision. Neither action calls Plex, edits its
database, dispatches a scan or releases any hold.

## Preconditions

1. Stop intake, external writers, API processes, consumers, schedulers and
   automatic restarts. Keep all scanners and trash operations stopped.
   Confirm there is no pending, running or scheduled `rescan_media_server`
   job, including requests already in flight. Check supervisor processes and
   independent frozen queue copies. Do not purge, reset or run old jobs to
   clear a gate. Reconcile conflicts before proceeding.
2. Preserve and verify a coordinated recovery checkpoint, including the
   database, config, five queues with SQLite sidecars, secrets, storage and
   journals. Rehearse with disposable data and the exact image first.
3. Apply the reviewed additive `medianest_bridge.0006_plex_registration_archive`
   migration offline under schema-change authority. It creates an empty
   archive without changing the active registry. A downgrade refuses to drop
   any archive containing records, including completed restorations.
4. Use a compatible image, the normal app account and the prepared volumes.
   Apply the [restricted startup environment](medianest-holds.md). Require
   `MEDIANEST_WORKERS_HELD=true`, `MEDIANEST_CLEANUP_HOLD=true`,
   `MEDIANEST_PLEX_SCAN_HOLD=true`, `MEDIANEST_BRIDGE_READ_ONLY=true` and
   `MEDIANEST_BRIDGE_YOUTUBE_PROBE_ENABLED=false` explicitly. Disable debug,
   SQL tracing and query capture, including in the database service.
   The command has no token argument. The private archive contains the full
   registration, including options, at the same sensitivity as the original
   database. Keep it, backups and receipts under restricted access indefinitely.
5. Compare independent queue snapshots and file evidence before and after
   every command and start. Django initialization can open queue databases
   even for status. Inspecting the registration is a separate, read-only
   operation and does not prove that the worker or scan gates are closed.

## Inspect and isolate

Run the following offline. Keep all JSON receipts private.

```sh
python /app/manage.py medianest_plex_registration status
```

Require exactly one registered Plex server and no unresolved archive.
Use the returned `current.serverId` and `current.fingerprint` for the specific
approval. The fingerprint covers the entire row. Record a fresh isolation UUID,
an explicit timezone-aware expiry and the checkpoint with that approval.

Only inside the approved window run

```sh
python /app/manage.py medianest_plex_registration isolate \
  --server-id "$SERVER_ID" --fingerprint "$FINGERPRINT" \
  --operation-id "$ISOLATION_UUID" --expires-at "$ISOLATION_EXPIRY_UTC" \
  --writers-drained --execute
```

TubeSync locks the registration, verifies the target, saves and rereads
the full archive, and withdraws only the matching active record in the same
transaction. It checks state and scan work again before committing. Any error
or incomplete reply requires reconciliation. Inspect with the original UUID.

```sh
python /app/manage.py medianest_plex_registration status \
  --operation-id "$ISOLATION_UUID"
```

Expect `registeredPlexServers` zero, `current` null and `archive.state`
`isolated` with the approved identity. After an authorized held restart,
independently confirm authenticated readiness reports Plex `not_configured`,
the operator checks still agree and no scan has appeared. This does not
authorize intake.

## Restore under a separate decision

Re-establish the same frozen conditions. Confirm the original archive,
server ID and fingerprint. Require the original primary key and host/port
slot to remain free, with no active Plex registration. Bind a fresh restore
UUID and expiry to the restoration decision.

```sh
python /app/manage.py medianest_plex_registration restore \
  --server-id "$SERVER_ID" --fingerprint "$FINGERPRINT" \
  --operation-id "$ISOLATION_UUID" --restore-id "$RESTORE_UUID" \
  --expires-at "$RESTORE_EXPIRY_UTC" --writers-drained --execute
```

Repeat the status lookup with the isolation UUID. Require one actual
registration with the original identity, archive state `restored` and the
expected restore UUID. All registration fields, including the original
primary key, must match. Readiness returns `unknown` reachability for a
configured server. The explicit scan hold remains in force.

A repeated operation inside its authorization with the same IDs and unchanged
state returns the committed result. A new ID is a different operation. On
drift, a collision, a missing archive or uncertain effects keep writers held
and preserve the entire checkpoint. Never reconstruct the record by copying
credentials through a terminal or by rolling back just one store.
