# Offline writer coordination (MED-1072)

The migration bridge uses one private 0600 SQLite barrier per independently
identified server, library and dataset. Keep it in dedicated 0700 storage
outside scanner roots. Back it up and restore it alongside the operation
journal. Missing barrier state after a restart requires reconciliation from
the matching restore point. Never replace a lost lock file with an empty one.

The interlock covers **participating fixture writers only**. Leave migration
disabled unless every other writer is either stopped and drained independently
or verified to use the same barrier throughout its work. Merely installing
this code cannot attest deployed worker behavior.

1. Freeze dispatch for affected resources. Include future retries, pending
   operations, queued and active jobs, prior file targets and tombstones. Call
   `add_writer(job_id,kind,resources,state,expected)` before admitting a lab
   writer and `drain(job_id)` only on confirmed completion or cancellation.
   Treat unscopable old queues as blocking all work until drained.
2. Use exact case-sensitive upload keys (`upload:ID`), `source:UUID`, raw
   media UUIDs, original and destination paths. Include every affected key.
   Two uploads on the same approved plan can share a source fence. Other
   resources remain exclusive. No application defaults or settings change.
3. Acquire with the approved plan hash, upload ID, resources and absolute
   expiry in milliseconds. Persist the returned lease token if requests
   can run outside a single serialized journal. Check the same scope and
   lease before and after each effect. Expiry preserves exclusion. Reconcile
   the last effect before renewing with a newer approved expiry. Do not
   steal, shorten or silently drop another operation's lease.
4. Publish new generation strings under the current lease for protected
   files and media identities before releasing, including on reversal.
   Old and absent generation proofs then fail even after restart. Release
   after verification. A delayed release must carry its original token or
   be deduplicated by the serialized bridge journal. Re-enable normal dispatch
   only after checking queued targets against current authoritative state.

Exercise the disposable implementation with
`python manage.py test medianest_bridge.tests.test_migration_barrier`.
