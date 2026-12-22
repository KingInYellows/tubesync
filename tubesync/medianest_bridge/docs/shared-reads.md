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

Two callers settle the record: the queued subtitle job, and a deletion request
that was refused with `MEDIA_BUSY`. They work with every source paused, never
contact the provider and never make a source eligible. Both check the
generation, take the worker's file lock and the upload lock, and compare the
private and library names with the stored size, times, inode and hash.

| Found on disk | Result |
| --- | --- |
| Library file matches | Recorded as ready |
| Only the private file matches, a source still wants it | Linked, then recorded as ready |
| Only the private file matches, no eligible source | Dropped. The track stays pending for a later resume |
| Anything else, including neither file or an extra link | Nothing changes and deletion stays refused |

A drop is recorded before the private file is deleted, and the record is cleared
only after the delete succeeds. If the delete fails or the process stops in
between, deletion stays refused and the next caller finishes the drop. Finding
neither file is accepted only when a drop was recorded.

The refused request keeps its recorded answer on every replay. After a
successful recovery, deletion needs a new request with a new idempotency key.
