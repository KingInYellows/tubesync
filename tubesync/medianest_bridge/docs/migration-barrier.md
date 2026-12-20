# Offline writer coordination (MED-1072)

The migration bridge uses one private 0600 SQLite barrier per independently
identified server, library and dataset. Keep it in dedicated 0700 storage
outside scanner roots. Back it up and restore it alongside the operation
journal. Missing barrier state after a restart requires reconciliation from
the matching restore point. The seed step creates the database and a private sibling identity file once.
Keep the device, inode and database marker together. Missing or replaced
state blocks startup. A restored clone must obtain a fresh assessment before
its writer service can start.

The interlock covers **participating fixture writers only**. Leave migration
disabled unless every other writer is either stopped and drained independently
or verified to use the same barrier throughout its work. Merely installing
this code cannot attest deployed worker behavior.

1. Freeze dispatch for affected resources. Include future retries, pending
   operations, queued and active jobs, prior file targets and tombstones. Call
   `add_writer(job_id,kind,resources,state,expected)` before admitting a lab
   writer and `drain(job_id)` only on confirmed completion or cancellation.
   Treat unscopable old queues as blocking all work until drained.
2. Use exact case-sensitive upload keys (`upload:ID`), `source:UUID`,
   `media:UUID` and `path:relative/path`. Include every affected key,
   including original and destination paths for video and sidecars.
   Bare UUIDs and paths are invalid. Source-wide jobs report a `sourceId`
   and media jobs a `mediaId`. An unknown task or invalid ID holds migration.
   Two uploads on the same approved plan can share a source fence and
   their creator’s `tvshow.nfo` fence. Other
   resources remain exclusive. No application defaults or settings change.
3. Acquire with the approved plan hash, upload ID, resources and absolute
   expiry in milliseconds. Persist the returned lease token if requests
   can run outside a single serialized journal. Check the same scope and
   lease before and after each effect. Expiry preserves exclusion. Reconcile
   the last effect before renewing with a newer approved expiry. Do not
   steal, shorten or silently drop another operation's lease.
4. Publish new generation strings under the current lease for protected
   files, sources, uploads and media identities before releasing, including
   on reversal. Use the current generation for each affected resource.
   Each verification publishes the SHA-256 fingerprint of the canonical JSON
   array `[scope, action, proof]` from the verified bridge response. For a
   shared source the last verified operation determines its generation.
   Old and absent generation proofs then fail even after restart. Release
   after verification. A delayed release must carry its original token or
   be deduplicated by the serialized bridge journal. Re-enable normal dispatch
   only after checking queued targets against current authoritative state.

Use the [isolated Django runner](../../../scripts/migration_lab/README.md)
to exercise both the barrier and its bridge contract.

## Lost prepare, stage and adoption replies

The authenticated, read-only `GET migration?planHash=<digest>&uploadId=<id>`
looks up one prepare intent without running an inventory or changing a lease.
An unavailable journal or failed request requires reconciliation. Keep the
original plan, exact target epoch and source evidence available.

| prepared | pending | Next step |
| --- | --- | --- |
| false | false | No confirmed prepare or open intent. Skip undo for this item. A rejected preflight reaches this state only after confirmed fence release. |
| false | true | A prepare intent has no receipt. Resume it under a valid forward grant or request separately authorized lockUndo on this exact scope. A lone pending prepare cannot stage. |
| true | false | Prepare was acknowledged. Continue from the coordinator journal or start separately approved undo. |

The optional `stage` and `adopt` fields contain committed recovery and
adoption receipts for this plan and upload until reversal starts. A pending
step earns no credit. For adoption verify the destination, owner, generation
and selected content as well as the prior stage receipt. Compare action,
version, scope, plan, upload and recovery proof
against the open intent before subtracting the booked allocation once.
Never infer ownership of the copy from a drop in free space.

A receipt confirms a past step only. Before advancing after a lost verification
reply, replay the verification under the same scope and compare the observed
result with the receipt. An expired lease needs an explicitly renewed grant.

If the original window expired, a separately approved undo may supply a later
expiry for the identical scope. Status describes historical receipts only. Use the reverse
journal to check whether undo is already
complete. Never retry a forward step after reversal starts.

Both release actions repeat the storage verification under the current lease.
A durable check binds the proof digest to the token before dropping the fence.
After a lost release response the bridge can recognize a completed drop without
taking a new lease over intervening work. A different token, unverified proof
or conflicting generation stops the operation.


## Consistent full restore

1. Stop the operation and keep all writers, scanners and queues fenced. Save
   the interrupted state separately, including the barrier database, identity,
   operation journal, held leases and generations, database and task stores,
   library, parked originals, recovery vault and settings. Never overwrite a
   later change to force a journal match.
2. Rehearse restoration to isolated storage from the same verified cutoff.
   Include MediaNest's database and queue and the corresponding Plex snapshot.
   Compare every component digest, source relationship, file, hard link,
   ownership generation and pending job. Account for legitimate later changes
   separately. Cross-check each intent against actual files and both journals.
3. A copied barrier has a different physical identity. Do not edit its identity
   file, reuse its old tokens or restart that operation on the clone. Keep the
   old operation stopped. Record the disposition of every claim, interrupted
   write and generation fence with the original evidence. Any discrepancy
   keeps recovery on hold.
4. Once reconciliation is independently accepted, close the old operation.
   A separately authorized reassessment must use a fresh target epoch, a new
   private barrier and fresh mount, owner and queue checks. Invalidate old
   grants and cursors. Reconcile or quarantine delayed jobs against the new
   generations before considering writer release. Neither the rehearsal nor
   this procedure approves a live restore or restart.
