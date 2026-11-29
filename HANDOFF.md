# Pickup: finish real qualification, then hand off to the external manager

**Not cutover-ready.** Authoritative goal: complete the combined dedup/packed-reader/
archive/revival/Nightly release, not another source milestone. Five fixed outcomes
remain: archive lifecycle; revival/history; Nightly selection; combined candidate;
qualified staging/cutover handoff. Do not create a new goal or continuation loop.

## November 29 bounded archive-owner handoff

Nightly workspace604d owns the production backup consolidation. This workspace's
current assignment is one prequalified production cold generation, with its real
revival message reserved to604d. Do not take over the Nightly scheduler or parent
goal, dispatch that message, launch agents or restart either production reader.

Current production uses the manager's November28 combined cutover, source57a0134e.
The writer and protected reader both passed fresh identity/configuration checks.
Their cached driver still lacks registered worktree pool alias support, so no
cold receipt exists for the selected canary. The source repair and regression
checks are prepared here; a source-pinned single-workspace package is in
`/mnt/vk-storage/vk-archive-release-20261127/archive-owner-canary-20261129`.
That private handoff contains the exact workspace/session, current preflight,
manager package hashes and pending Desktop B acceptance. The external manager
must adopt both role bindings through the existing paired-reader procedure;
source/config edits are not a reload. No production changes occurred in this
bounded owner turn. Earlier uninstalled-inspector/cutover notes below are history;
the installed inspector passed the current canary's process clearance.

## Working source and authorization

Use `/mnt/vk-storage/vk-archive-release-20261127/source`, branch
`vk/0815-archive-release`, operator remote `fork` (artinflight/vibe-kanban).
The user explicitly approved this task's source/tests/docs publication to that
public repository. Keep private histories/SQL/config/credentials/evidence outside
Git. `origin` is upstream: do not push there. Preserve unrelated dirty canonical
staging work. The managed0815 checkout was unexpectedly recreated; use this SSD
checkout and preserve committed work. The earlier narrative is linked below.

Native goal bookkeeping remains the old `clear` goal in paused state. Checkpoint
calls report no active goal. The publication hold was already resolved by Yes;
do not ask again or invent completion to repair that bookkeeping.

## What is implemented

`scripts/workspace-archive` contains the tested catalog, lifecycle, kernel custody,
current SQL/native/Git/attachment ownership, normal-B capture/recovery, finite
controller, physical driver and actual serving-pair/config/resource guards.
New messages invalidate byte-stream archive preparation before retirement.
Backend/frontend source retains exact messages/settings, reserves one ordinary
execution, restores send/review/worktree/history access, protects populated
worktrees, and coordinates writer plus protected reader. Cross-filesystem restore
publishes complete create-only files and journals interrupted publication.

`scripts/nightly-owner` contains exact maintained d419d85f4 source and tests plus
archive integration. UPSTREAM_SOURCE.json pins the original files. The optional
service bridge opens qualified shared cold custody before the normal capture
lane. Its current-map finalizer requires cold payload absence and active SQL/shared
coverage. The ordinary independent SQL decoder validates the exact cold catalog.
Pending/incomplete revival holds a new backup; old backups and tracking remain.
No second conversion workflow or recurring schedule was introduced.

The actual live frontend snapshot had menu/read-later/sidebar/preservation patches
not present in staging. A clean three-way merge against dbcbfbe4e preserved them
and the new archive UI. The preservation gate compares1,327 pinned live inputs and
passes with only nine reviewed archive/staging differences. Preserve that merge.

## Current external dependency

The installed scoped process inspector passed the current canary at source
qualification. Both live readers still cache the old driver/configuration hashes.
The external managing agent must adopt the new immutable single-workspace package
and both writer/protected runtime configurations using the established deployment
procedure. No backend binary rebuild or inspector permission expansion is needed
for this Python/configuration change; any actual reader restart remains solely
the external manager's action.

Private package:
`/mnt/vk-storage/vk-archive-release-20261127/archive-owner-canary-20261129/manager-canary-v1`.
`MANIFEST.private.json` SHA256
`440f3c98e0e6a75d22ce6477ce8a4296d3bdc038b2be1f9e4e9872aeabad59ad`.
It retains existing reader artifacts, databases, shared dependency roots,
resource floors, B transport and installed inspector policy. Only the reviewed
canary may enter archival; recovery remains available for other workspaces.
Do not edit the currently loaded pinned files or replay an old cutover controller.

After manager adoption, reconcile the existing finite operation and its B recovery
points before reporting cold acceptance. Nightly604d owns the subsequent single
real message. No production cold receipt or B canary acceptance is claimed yet.

## Validation and artifacts

Private evidence: `/mnt/vk-storage/vk-archive-release-20261127/source-recovery/`.
- `combined-nightly-archive-tests.log`:119 passed in93.322s, no skips.
- `nightly-service-tests.log`:14 passed; `nightly-consumer-tests.log`:14 passed.
- `nightly-composed-integration-tests.log`:7 normal composed restore and14 service
  tests passed before the later service bridge; final service tests are above.
- `combined-driver-build.log`:offline shared-target backend build completed in17m11s,
  Rust source pinb2330ee1ff9d7640197f95d2a336d8cdb72d4aba. Qualification copy is sealed at `qualification-artifacts-v1/reader-server`,
  SHA77f5ea94cd09dbab63633c77e8a7484295068a2b1eda1ab80b1c11308587cd9c.
  Actual build-info confirms archive custody/packed reader protocols. It requires
  the separately sealed frontend; it is not cutover-qualified.
- `combined-frontend-preserved-build.log`:frontend build completed in2m15s with
  bounded3072MiB heap. Optional Sentry map upload lacked authentication.
- `frontend-preservation-reviewed.json`:all1,327 live source pins checked; pass.

Earlier narrow Rust, generated-types, frontend check/lint and recovery results
remain in the previous handoff. Final format and ops checks passed; continuity is within the pickup budget.
The preserved live model menu passed3 tests and preservation reconciliation passed18.
These fixtures/builds are not real Desktop B or combined serving acceptance.

## Next meaningful work

For this bounded assignment, obtain the external manager's adoption receipt,
recheck current reader/source pins and one canary operation, then validate the
actual Desktop B Git/attachments/workspace and current SQL recovery before
reporting cold acceptance to Nightly604d. Leave the one real revival message to
604d. Do not take over the parent qualification goal, scheduler or other archive
workspaces. The wider acceptance requirements remain in the prior handoff.

Accepted finite dedup/catch-up evidence remains in
`/mnt/vk-storage/vk-log-dedup-20261103-0815/packed-object-qualification-20261124`.
Packed311 plans/3,639 histories/580 packs are prepared, not livepublished. The old
sealed dedup-only activation must not be replayed. Current production has the
manager-installed archive runtime; this owner did not change Nightly activation. Preserve current owner/cursor,
pending inputs, selected settings and all backup epochs.

[Prior detailed pickup](deployment-history/20261128-before-runtime-integration/HANDOFF.md).

[Full historical archive](HANDOFF_HISTORY_20261017.md).
