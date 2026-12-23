# Release notes for `bridge-v1.12.0`

> **Status, 2026-12-23:** no longer a candidate. `bridge-v1.12.0` is tagged on
> `a730945` and was published 2026-12-22. Its documented pair is MediaNest
> 1.11.0. The migration tooling ships switched off. No live migration,
> protection or historical adoption has been authorised or run. The text below is as written before publication.

The bridge reports `1.12.0` at `GET /api/medianest/v1/meta`. It implements
[contract 1.11.0](../contract/bridge-openapi.v1.yaml) on the existing
TubeSync v0.19.4 base. A build records the fork commit and bridge version
in OCI labels. The upstream pin is a separate compatibility identifier.
Record the actual platform digest and tools for each build, including a
refresh of a previously released version.

## Changes

- Explicit historical provenance distinguishes a verified adoption from a
  new transfer. Keep the existing cut and leave an unknown policy unset.
  Upgrade MediaNest to a compatible reader before enabling this behavior.
- The worker, scan and cleanup holds apply to supervised starts. Preserve
  interrupted captions and retained originals. Resolve any uncertain
  transfer before continuing.
- Migration `medianest_bridge.0006_plex_registration_archive` adds the
  reversible registration archive. It leaves existing registrations active.
  `medianest_plex_registration` requires separate authorization for isolation
  and restoration. Treat the archive like the original sensitive settings.
- The [read-only export](../../../docs/medianest-migration-export.md)
  and [supervised operations](../../../docs/medianest-migration-operations.md)
  are local TubeSync tools. Only the reviewed export and bounded receipts
  cross to the controller. No shared database access is required.

## Upgrade and recovery

1. Verify the exact compatible images and a coordinated restore rehearsal.
   Drain writes, delayed work and rescans. Stop workers and scanners on all
   hosts. Freeze the application database and all five Huey databases,
   including their sidecars. Preserve the before images and compare them
   independently after every one-off command and held start.
2. From bridge 1.11.0, apply the additive archive migration under the
   maintenance stop. Start with writes, cleanup and scans held. Verify the
   worker count, queue contents, registration state, health and feature flags
   again after restart. Installation alone leaves protection unchanged.
3. Require zero active Plex registrations, no pending scans and independent
   scanner containment before protection. The operator must separately
   authorize protection, intake, viewer access and each historical batch.
   Protection is one-way. Keep both intake and general writers closed while
   historical operations run.
4. On drift or a lost response, stop new work. Keep the inventory seal,
   queues, custody directories, independent backups and all journals.
   Reconcile actual state and receipts before any scoped recovery. Preserve
   originals and sidecars indefinitely. Follow the [rollback
   guide](rollback.md) with a compatible held pair. Never restore a single
   store in isolation or restart a legacy writer on protected data.

These notes describe a candidate. Publication, deployment and client
acceptance each require their own recorded evidence.
