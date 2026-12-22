# Shared media reads (MED-1056)

`singleCopy` reports dataset protection. `singleCopyWrites` additionally
requires explicit enablement, writable authenticated bridge configuration
and a current [legacy inventory receipt](legacy-inventory.md). Pausing the
writer preserves protected reads and never restores the older folder-delete
capability.

The media page and single-link responses share one serializer. An existing
download keeps its original fields. A new, unclaimed occurrence has no
provisional file ID. One proven historical reference is read-only. Multiple
historical paths yield a hold, even when all paths are valid. A current
managed binding reports the owner's generation and revision. When present,
`policyVersion` and `sponsorBlock` describe the household policy assigned
to the transfer. Neither field proves that any segment was cut. The transfer
manifest records the verified cut timeline in `cuts`, which can be unknown.

Before reporting completion, TubeSync checks the occurrence's creator and
the stored file identity. It never infers a Plex match. A skipped or paused
source retains its membership but cannot transfer an upload. A verified managed
file still reads `downloaded` with `eligible: false` while its source is
paused, or after an age cap or filter excludes it. A manual skip reads
`skipped`, and a detached occurrence never reads `downloaded`.

Legacy files have no owner or membership, so that rule does not cover them.
The row that downloaded a legacy file keeps its original `downloaded` fields.
Another occurrence of the same upload refers to that file only while it is
eligible. During a pause, or after an age cap, filter or skip excludes it, the
occurrence reads `unclaimed` without `singleCopy` or a path. Nothing is removed,
and the reference returns if the occurrence becomes eligible again.

Source `sizeBytes` is a referenced size. Adding those numbers can count
the same video several times. Use `DownloadQueue.physicalSizeBytes` for
the managed total from durable completion receipts, including retained
files and excluding legacy, staging and sidecars. A missing total means
unprotected mode. Null means an unavailable inventory or pending deletion.
The queue groups managed work by exact upload ID and gives active work
precedence over waiting occurrences.

Run `python manage.py test medianest_bridge.tests.test_shared_reads`
against a disposable database. These are authenticated bridge tests with
synthetic storage and a local memory queue.

## Interrupted subtitle placement (MED-1092)

A worker records a subtitle file's proof before linking it into the library.
If it stops before the link, or after the link but before the final commit,
that record stays behind and file deletion answers `MEDIA_BUSY`.

The queued subtitle job and a deletion request refused with `MEDIA_BUSY`
can both settle that record. Recovery works with every source paused. It
never contacts the provider or makes a source eligible. Both callers check
the generation, take the worker's file lock and the upload lock, and compare
the private and library names with the stored size, times, inode and hash.

| Found on disk | Result |
| --- | --- |
| Library file matches | Recorded as ready |
| Only the private file matches, an eligible source still wants it | Linked, then recorded as ready |
| Only the private file matches, no requester, cleanup held | Kept in private staging with its proof, pending reuse |
| Only the private file matches, no requester, ordinary operation | Dropped unless already retained. The track stays pending |
| Unexplained absence, changed bytes, malformed marker or extra link | Nothing changes and deletion stays refused |

The refused request keeps its recorded answer on replay. A new deletion
decision requires a new idempotency key. A fresh request still checks all
current holds, memberships and file proofs.

### Cleanup hold

Set `MEDIANEST_CLEANUP_HOLD=true` on the bridge and every worker before
starting them. Unset and the exact value `false` preserve ordinary behavior.
Any other value enables the hold. Apply the same setting after a restart or
recreation. Drain old processes first. A new setting cannot interrupt an
operation in a process that started without it.

With the hold enabled, a new shared file deletion is refused. Replaying a
pending deletion leaves it pending. A request to detach and retain the file
still works. Unpublished captions stay under the generation's private
`.medianest-staging` directory. Exclude it from all scanners and cleanup,
preserve it with the owner database and include it in backup and recovery.
Keep writers that do not understand retained captions away from this dataset.

The owner's private manifest records each retained proof by track index.
A later request for that language rechecks the file and uses those same
bytes without another provider request. Unrequested tracks stay private
and do not prevent work on other languages. Neither removing the flag nor
a crash while resuming allows the worker to drop a retained private track.
While any retained proof remains, a request to delete the last copy returns
`MEDIA_BUSY`, even after a restart without the flag. A new request key
cannot release the proof. Without a requester for that language the wait
is indefinite. Detaching with `deleteFiles=false` still retains the owner
and the private file. Never clear the proof to make a deletion succeed.

The worker writes and syncs each subtitle under a unique private name.
It installs the completed `caption-N.vtt` with a Linux atomic no-replace
rename, or with a hard link where the filesystem has no such rename (NFS).
A failed write can retry. Under the hold, preserve every `caption-write-*`
attempt with its generation, including incomplete files. These attempts
block deletion and never serve as proof of a complete track.

An interruption after the install but before a proof commits can also leave
an unrecorded `caption-N.vtt`.
This blocks file deletion and can stop the caption job at that language,
including later tracks in the same job. Preserve the entire generation
and investigate before retrying. A replayed refusal can settle an
interruption only while its original occurrence is still attached to that
generation. It always returns the recorded refusal.

In ordinary operation, a discard is recorded before the private file is
deleted. The callback rechecks the owner revision, marker, requesters and
file identity. It clears the record only after deletion succeeds. If the
process stops in between, the next caller can finish the discard. Finding
neither name is accepted only for a recorded discard outside the hold.

This setting covers shared file removal and interrupted subtitle placement
here. Verify the controls on older removal paths, native jobs and external
cleanup separately.
