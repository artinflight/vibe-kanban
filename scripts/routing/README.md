# AutoSwitch compatibility checks

These scripts preserve the Green runtime contract. Merging them does not start
a worker, change permissions, activate Auto or replace a running service.

## Replay the checks offline

Run from the repository root with Node and Python 3.11 or later.

```sh
node scripts/testing/codex-classifier-compat.test.mjs
python3 -B scripts/testing/test_advisory_worker_start.py
python3 -B -m unittest discover -s scripts/routing -p 'test_*.py'
python3 -B -m unittest discover -s scripts/dot-connector -p test_issue_workflow.py
```

The worker tests exercise the repository connector and, when present, the
pinned installed client over a fake transport. A capacity wait may appear as
an unconfirmed launch on older clients. Neither result justifies resubmission.

## Restore the reviewed files

* The existing launcher imports `scripts/codex-classifier-compat.mjs` beside
  its entry point. It translates the obsolete disabled image flag before
  spawning the restricted classifier. Preserve the rest of the wrapper.
* The release helper `routing_release.py` and the hash-checked fixture
  `../testing/codex-composer-probe.py` belong alongside the separate Green
  updater. Apply `green-update.patch` with zero fuzz to a **staged copy** of
  updater SHA-256 `199fdc9367cab54f0c1c9fad46c82e0569a1746767390383dda462bdaec1529a`.
  The result must match `95be9800b4b6155a89c18613fe7584298bf81c28d4892da664d87a8697ab1cbc`.
  Review changed inputs separately. The real update path can consume model
  allowance for the two previously qualified pairs. Offline tests do not run it.
  Preserve pending journals and unresolved claims during rollback.
* Bundle `scripts/advisory_worker_start.py` beside a byte-for-byte copy of
  `crates/executors/src/routing_models.json` named `routing_models.builtin.json`.
  Check the client, catalog, connector and backend pins before adoption.
  When the connector or backend changes, review the new contract and rerun
  the checks before changing any pin. Keep the previous bundle for rollback.

## Confirm an ordinary assignment

Use the existing authorized independent CODEX worker workflow in Recommend.
Supply one stable request ID and the complete saved selection, permissions and
routing policy. Omitting `--launch` checks configuration without dispatch.
Only use `--launch` for an approved, unassigned task after reconciling prior
work. The client does not patch the embedded delegation tool.

Read `get_issue_workflow_receipt` for the original project and request.
Match workspace, session and exact coding execution. A native turn confirms
startup. Require `completed_coding_agent` with a retained zero-exit process
for completion, then review the work product. A successful workflow alone
does not identify its caller. Keep the assignment's request reference private.
