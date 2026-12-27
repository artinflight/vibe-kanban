# Deduplication recovery and measured result — 29 November 2026

The selected historical conversion and forward conversion are reconciled. The
file-count problem is repaired. Current SQL, compatible software and frontend
have been independently restored from Desktop B. Full acceptance remains open
for the physical phone check. Backup-drive growth is measured, but its exact
share attributable to deduplication has not been established.

## Evidence locations

These are private operator provenance, not downloadable links or a replacement
for the backup payloads. Keep private histories and receipts out of public Git.

- `B=/mnt/vk-storage/vk-log-dedup-20261103-0815`
- `R=B/packed-object-qualification-20261124`
- `E=R/combined-live-20261128-v1`
- `O=E/completion-20261129-v1`
- `C=O/final-validation-v1`
- `J=C/runtime-closure-v1`
- `K=C/runtime-closure-recovery1`
- `A=C/acceptance-20261129`
- `D=E/daily-activation`

The historical operation is `57cfd413a7264b739e56a3372f283d10`:
311 batches, 3,639 histories, 6,130 journal records and 96 independently restored
checkpoints. `O/FINITE_RECONCILED.private.json` binds that selection. The earlier
finite online conversion is distinct; neither script's success alone certifies
all deduplication requirements.

Forward operation `858cb196df9248f59e6262782b43295c` completed 105 batches:
169 converted logs and 81 nonbeneficial logs preserved. `C/FORWARD_RECONCILED`
binds 959 journal records and 43 actual recovery checkpoints. Tail operation
`3ee6d0948bca49f6925d1e582273890a` completed two batches/three logs; J preserves
its 43 records and two independent restore checkpoints. New writes since these
finite selections belong to the existing daily service.

## Space and file count

The 29 November 11:51 UTC measurement uses allocated blocks, including directory
blocks, and counts each inode once. Decimal GB means 1,000,000,000 bytes. These
figures do not add together logical compression and allocated-byte savings.

| Measurement | Bytes | Decimal GB |
| --- | ---: | ---: |
| Original live history allocation | 91,761,684,480 | 91.76 |
| Current live history allocation | 7,573,659,648 | 7.57 |
| Reduction in live history allocation | 84,188,024,832 | 84.19 |
| Entire retained local task staging charged against saving | 27,484,803,072 | 27.48 |
| Retained Desktop/Laptop temporary file allocation | 357,604,976 | 0.36 |
| Conservative local and temporary net saving | 56,345,616,784 | 56.35 |

The staging charge includes the entire dedup task root and the previously created
Nightly completion staging, without overlapping parent/child counts. Charging
pre-existing task files too deliberately understates the local saving. No staging
or deferred workspace/archive cleanup was performed. Remote directory/MFT overhead
is not included. The final controls and documentation created after the sample
are also outside that timestamp; this is a measured snapshot, not a permanent size.

Authoritative backup growth is separate. Desktop B had 51,370,762,240 bytes free
at 11:38 UTC, versus 72,076,763,136 on 24 November: 20,706,000,896 bytes of shared
volume growth. Other owners use this drive, and this interval differs from the
original live-history baseline. Do not subtract it as if it were an exact dedup
backup cost, or call 56.35 GB a whole-machine/all-backup net. Broad namespace scans
timed out; only the two proven scan processes were stopped. Exact dedup-attributed
backup allocation remains unmeasured. Future accounting should use receipt-selected
objects, not another broad traversal of the shared backup repository.

Observed root free space was 119,820,206,080 bytes (81,395,429,376 above the original
window); SSD free space was 32,511,533,056 (19,452,702,720 below it). These filesystem
changes also include other owners. They are not independent dedup savings to add
to the table. SSD remains below the separate 50 GB WakeWatch recovery target;
this deduplication report does not close that capacity incident or authorize cleanup.

The live tree has 13,287 files: 3,811 archived manifests, 630 packs, 112 raw/pending
logs and 8,734 sidecars/other files. It previously had 1,065,426 files after loose
conversion, and 38,791 before conversion. No loose `.log-objects` files were found.
The file count fell 98.75% from the loose peak and is below the original count.
A metadata-only walk took 0.865 seconds. A scan that also classified file headers
took 19.07 seconds; these are different workloads, not a before/after speed ratio.

Sources: `A/SPACE_ACCOUNTING.private.json` and `A/FILE_COUNT_AND_SCAN.private.json`.

## Current recovery points

`K/RECOVERY_INDEX.private.json`, SHA256
`8134a71792a04acba481e419279db8311f43ac1fffc38ed70ab6a0bfdb993e46`, binds
39 recovery checkpoints and 363,405,568 control bytes. The audit in
`A/RUNTIME_RECONCILED.private.json` checked 1,544 restored members, both SQL epochs,
current source hashes and live reader identities. These are actual normal-B
restores, not assertions that a staging copy exists.

| SQL owner | Point accepted at, UTC | Bytes | SHA256 |
| --- | --- | ---: | --- |
| Main | 2026-11-29 11:13:55 | 192,602,112 | `c56688dec7d270663f91a4c71d7e3240bbfa463a1a1f30ca63611dea53662b7b` |
| Protected history | 2026-11-29 11:15:02 | 115,453,952 | `21fb08a128805b0bf583bd5e08eb973902d454c8fe610672e041562732470861` |

The database points were made through the SQLite backup API, restored to separate
inodes and checked for integrity, schema, full hash and Linux metadata. K reopened
the existing B acceptance objects without recapturing either point. Production
has continued to advance; these are named recovery epochs, not current live files.

Main and protected serving software match
`2afe331a77288938367f6b27728dc03a3f9fe7cb9090c4543e0db6896b1f15f3` (83,939,312 bytes).
The compatible fallback is
`5fa04fa9058a7a111d6337293d84ef6208f05f874f3d13302dbf389999fb1ade` (84,019,952 bytes).
All 1,517 frontend files and directory layout are indexed. Source/current hashes
were checked after the independent restores. Both production services and their
SQL paths remained unchanged during this acceptance work.

## Restore procedure

Restore into an isolated directory on mounted SSD. Read the current deployment
manifest and preserve present data, selected settings, pending inputs and all
backup epochs. This procedure does not authorize overwriting live databases or
switching services. Never rerun a converter or a capture script to obtain a restore.

1. Start from the root index checkpoint in `K/ROOT_INDEX_0000_CAPTURE.private.json`
   and its VERIFIED receipt. Reopen its immutable Desktop-B controls using the
   pinned normal recovery implementation in E, its existing owner lease and
   dependency configuration. Verify the index SHA above. The normal controls and
   data live under `B:/vk-backups/vk-nightly-efficiency-20261026/controls-v1` and
   `objects-v1`. Module names containing Nightly refer to the existing recovery
   transport; they do not authorize commissioning or running Nightly jobs.
2. For logs, follow `catalog.PACKED_CATALOG.private.json` to the pinned INDEX and
   each group's normal-B checkpoint. At this epoch it covers 3,811 manifests and
   630 packs. Reopen the associated MAPPING from its actual checkpoint using
   `NormalPreparedRecovery.read_mapping(recovery, checkpoint, source, expected_sha256)`
   in `packed_admission.py`. `CheckpointCatalog` and `packed_forward_recovery.py`
   retain original source selectors and verified aliases by content hash. A
   retired staging pathname is a source key, not a reason to fabricate missing
   bytes or discard its backup epoch. Restore the mapped relative paths and Linux
   metadata together; preserve manifest-to-pack references. Verify every selected
   hash and read the reconstructed history to full EOF with both compatible readers.
3. For each SQL owner, follow its indexed `member.segments` and
   `B_acceptance_object`, using the pinned native SQL recovery path. Decode and
   verify every encoded/raw segment and full file. Check SQLite integrity, schema,
   metadata and a separate destination inode against that owner's point. Keep the
   main/protected point identities distinct. Do not copy an old point over newer
   production data to make a rollback appear compatible.
4. For software, recover each `software[].parts[]` member from its referenced
   checkpoint, verify its length/hash, and assemble it at the recorded offset.
   The temporary `/dev/shm/.../artifact.part` names are checkpoint source keys;
   those RAM files need not survive. Verify the whole executable hash, length and
   mode. Candidate/main/protected share one artifact; fallback is a separate one.
5. For the frontend, restore every indexed relative file and directory into a new
   release directory, verify all hashes and index.html, and retain the existing
   public artifact viewer/download routes. Do not overwrite the active alias.
6. Qualify an isolated compatible reader against restored SQL/logs/frontend before
   any separately authorized serving switch. If a real switch is necessary, use
   the paired deployment/restart runbooks, fresh identities and owned writer
   boundary. Preserve current writes and other owners. Read-only restore success
   alone is not permission for a production rollback.

There is no standalone all-in-one restore CLI in this change. The qualified APIs,
exact mapping/receipt chain and immutable indexes above are the recovery interface.
If a dispatch receipt is uncertain, reconcile it before any further action.

## Ordinary behavior, growth and remaining limits

`A/API_ORDINARY.private.json` verifies public TLS, paired history content hashes,
unchanged selected settings/SQL identities and current frontend. The final browser
receipt `A/BROWSER_ORDINARY_ACCEPTED.private.json` verifies desktop history and
older-page loading, review, general settings, queue reads and 393-pixel mobile
layout without JavaScript exceptions or horizontal overflow. Only the code-verified
read-only workspace-summary POST was permitted; settings/seen writes were blocked.
Existing remote auth/relay HTTP400 responses are recorded separately. No user
message was sent, cancelled or replayed for this read-only qualification.

The representative large history returned identical content in sequential repeats:
main 7.31/7.37 seconds, protected 8.41/8.26 seconds. The earlier comparable pages
were approximately 8.96/7.75 seconds. Some concurrent checks took 15–19 seconds.
This does not establish a sustained packing regression, and it does not prove a
large end-to-end latency improvement. Large histories still take several seconds.

The physical S25 check could not run: at 11:38 UTC the saved tailnet ADB listener
was unreachable. There was no fresh selector/identity proof, reset, re-pair or
network/security change. Browser viewport testing is not physical-phone proof.
The operator must make the saved authorized device connection available before
that remaining check; follow the shared S25 runbook and preserve pairing.

The original daily timer owns newly closed histories; active/pending inputs and
unchanged nonbeneficial files remain preserved. Its calendar and existing issue
watcher stay selected. Daily packing prevents a return to per-object loose-file
fan-out. Future writes, sidecars, retained epochs and other owners can still grow;
there is no fixed permanent saving or claim that all possible savings are maximized.
Do not repeatedly chase this active conversation with new manual conversion runs.
Nightly commissioning and deferred cleanup remain excluded.
