# TubeSync offline adoption and reversal (MED-1076)

Only the disposable lab wires this adapter into the bridge. The adapter
requires the lab marker, private storage, the actual single-copy ownership
models and the creator reservation API. A stock checkout without those
capabilities refuses adoption. No production URL, worker, schema or schedule
is installed. There is no download or provider fallback. The separate
[supervised operator command](../../../docs/medianest-migration-operations.md)
reuses this adapter's steps under its own grants. It has not been authorised or
run against a live library.

## What changes in an authorized fixture

The bridge owns the scoped lease and operation journal. It validates the
approved item against the mounted inventory. Each step consumes the same
plan hash and complete original file, generation and occurrence set.

1. **Prepare** checks every original, link count, probe result, destination
   and current binding. A competing owner, stale removal receipt, queued job,
   extra link, mismatched track sidecar, unsafe mode or case collision holds
   the whole item. Prepare makes no owner, file or reservation change.
2. **Stage** saves the prior database digest and the exact reversible Media
   fields. It streams an independent, verified 0600 copy per original path
   to private recovery storage, which may be on another filesystem.
3. **Adopt** checks the exact creator slot with the native allocator in a
   rolled-back transaction. It stages the selected bytes and compatible
   sidecars in a private sibling of the library and records original versus
   regenerated NFO evidence. Only the selected metadata is served. Recovery
   retains all versions. The serving manifest must pass the pinned owner's
   validation, including an episode NFO and supported sidecar names. Hold
   incompatible items such as SRT captions without rewriting the source. An existing verified managed bundle stays in place.
4. Before publication, Linux no-replace renames park original inodes outside
   the scanner. Their hard-link topology survives. Shared show metadata must
   match exactly and unrelated artwork remains untouched. A show file and its
   creator row must agree before reuse. Only the verified before and after
   transaction states can establish ownership of a newly created row. Publish the video
   last. Verify decoding and content again. In one Django transaction commit
   the actual creator reservation, owner and occurrence links, and clear the
   legacy Media file and downloaded flag. No source is created or reactivated.
5. **Verify** rechecks ownership, all serving and parked file identities,
   recovery bytes, queue state and the exact committed digest. Keep the
   lease until the entire cross-service operation is verified.

## Reconciliation

Keep the operation database, barrier, private recovery directory and every
`.custody-*` sibling together. The lab requires a private library parent
on the same device as the library. This layout keeps originals outside every
lab scan root and permits atomic renames. The sibling and recovery directory
must never be Plex scan roots. An unsupported filesystem blocks the move.
The lab trusts its isolated process, operating system and private journal.
Real ACLs, scanner access and storage semantics remain unverified.

Before each copy, file move and ownership change the adapter rechecks the
grant and lease. Expiration during an ownership transaction rolls it back.
An interrupted intent keeps its fence. Renew the identical scope explicitly
before restarting, or obtain a separate undo grant.

On a lost reply, re-enter the open step through the serialized bridge.
Exactly one recorded location must hold each original or staged inode.
Compare inode, device, size, permissions, link count, modification time and
digest. Initial generation checks include change time. Renames can change it
on every hard link. A retry needs the recorded
post-rename generation and must flush both directories before accepting
the move. A crash between rename and generation recording requires manual
reconciliation even when the same inode is visible. Before a database
commit the adapter records the exact
expected post-state in the private journal. A retry accepts the prior or
the exact committed state. Anything else requires reconciliation.

Undo in reverse adoption order under a fresh scoped grant. Restore only the
recorded Media fields and remove only associations and reservations introduced
by this operation. A conflicting new reservation, owner revision, late job,
foreign path, edited byte or damaged recovery copy stops reversal. Withdraw the
published video before restoring old paths. Never overwrite a competing file.
Verify the restored database and original inodes. Empty creator directories,
recovery copies, staged files and the journal remain for review. No purge is
scheduled. If the journal or storage is lost, use the [consistent full restore
procedure](migration-barrier.md#consistent-full-restore) in isolation.

## Reproducible checks

From the Django directory run
`python manage.py test medianest_bridge.tests.test_migration_adoption` with
isolated settings. The model-dependent cases need the single-copy and creator
models, which are now on `main`; they skip on a base without them. The
[qualification runner](../../../scripts/migration_lab/README.md) also runs the
migration tests on the earlier provisional snapshot
`e4ea09fceb76fd403ab15cc8272ea0a916986376` with the migration-only modules and
tests overlaid. The suite injects failures
before and after recovery copy, parking, placement, ownership commit, database
reversal, withdrawal and restoration. The cross-device case uses a disposable
directory on a separate writable tmpfs when available. The HTTP lab separately
exercises generated decodable bytes.
