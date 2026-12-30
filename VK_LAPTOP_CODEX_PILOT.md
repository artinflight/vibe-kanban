# Laptop Codex pilot for the Green release owner

The feature defaults to off. It needs a backend built from the staging revision
containing `codex/laptop.rs`, the matching private package and one explicit
writer setting. Restarting the old executable or installing a frontend has no
effect. This is a single read-only acceptance session. Automatic overflow,
writable worktrees and a sustainable lane count remain outside this pilot.

## Before the release

Use the [deployment runbook](VK_AGENT_DEPLOYMENT_RUNBOOK.md) and
[restart protocol](VK_BACKEND_RESTART_PROTOCOL.md). Only the designated release
owner performs an approved switch. Reconcile live-only fixes, private history
inputs, deployment identity, backup and current-data recovery as for every
release. Keep Green as the sole writer. Preserve queued work, active turns,
review markers, approvals, saved routing and all Git guards.

1. Check out the reviewed staging commit. Run the checks below using the
   shared, bounded build environment. Review the full result and branch CI.
2. On MCP the prepared package is under
   `/mnt/vk-storage/vk-laptop-2256/release-01`. It contains six read-only
   Python files and a private `pilot.env`. Do not print the file, check it
   into Git, pass its contents through a prompt, or reuse a request that has
   a receipt. Check it against **the actual deployment source**. If any input
   differs, stop and review the differences. Keep the original package.
3. Preserve the Laptop's dedicated ChatGPT home and the restricted
   `laptop-worker` SSH route to VibeUbuntu as user `worker`. Verify the
   transport hash, runtime hashes and UID with the isolated probe. It creates
   no app-server or model turn. Never copy credentials or set an API key.
4. Reconcile the [atomic worker bundle](scripts/routing/README.md) with the
   reviewed connector, new sealed server SHA-256 and built-in model catalog.
   The existing client pins the prior server. Verify the replacement pins
   against the actual artifacts and repeat the fake-transport tests before
   adoption. An old pin must continue to reject an unknown executable.
   Preserve the existing client route and the prior bundle for cutback.
5. In the **candidate writer unit only**, include the following line under
   `[Service]` in the approved service definition. Retain existing environment
   inputs and capacity limits. Do not install this on individual executors.

```ini
EnvironmentFile=/mnt/vk-storage/vk-laptop-2256/release-01/pilot.env
```

Keep `VK_USE_SYSTEMD_RUN` enabled and `VK_CODEX_MAX_ACTIVE_EXECUTIONS=8`.
[Composer](VK_COMPOSER_CAPACITY.md) has its own optional prediction setting
and monitor checks. Its sampler never qualifies as a ninth conversation.
Confirm that the release supervisor accounts for `vk-exec-laptop-*.service`
as live work during draining, without charging a transport to the eight MCP
slots. Require no active transport at cutover.

```sh
python3 -B -W error::ResourceWarning -m unittest discover -s scripts/laptop-worker
python3 -B scripts/testing/test_advisory_worker_start.py
python3 -B -m unittest discover -s scripts/dot-connector -p test_issue_workflow.py
python3 -B -m unittest discover -s scripts/routing -p 'test_*.py'
cargo test --locked --offline --profile acceptance -p executors -p services --lib -- laptop::tests prediction_capacity::tests workspace_launch::tests
python3 -B scripts/laptop-worker/package_pilot.py check /mnt/vk-storage/vk-laptop-2256/release-01
python3 -B scripts/laptop-worker/probe.py
python3 -B scripts/laptop-worker/admission.py
```

The package checker verifies source contents, file modes, active project,
registered repository, fixture head and unused request. It grants no launch.
The admission diagnostic samples CU, Windows and the production scheduler.
Only the actual admitted process can confirm the Laptop account.

## After an approved switch, before the first assignment

Verify the new service identity, executable hash, systemd limits, protected
history, ordinary send, queue and other release checks. Then run the following
from the exact deployment source once more, before submitting anything.

```sh
python3 -B scripts/laptop-worker/package_pilot.py live-check /mnt/vk-storage/vk-laptop-2256/release-01
python3 -B scripts/laptop-worker/admission.py
```

A successful live check verifies the running writer has the **exact** private
pin and eight ordinary lanes. If it fails, hold the assignment. This prevents
the fixture starting on the wrong host. A receipt means reconcile the existing
request, even if the initial call timed out.

Use the existing approved atomic advisory worker client in Recommend/Shadow
for a separately authorized acceptance turn. The private `pilot.env` has a
single assignment, `VK_CODEX_LAPTOP_PILOT='<request UUID>=<JSON>'`. Use that
unused request UUID and project for `create_issue_and_start_workspace`.
Select the single registered repository whose canonical path matches the JSON
and the local-only branch `pilot/laptop-readonly-2256`. Its reviewed public
guidance and sample are pinned by commit. Keep the fixture isolated from
production delivery, active conversations, queued inputs and armed wakes.
Use a new issue and workspace, the complete saved Recommend policy, a
read-only or Plan profile with explicit standard model and reasoning effort.
No launcher overrides, paid fallback, Fast tier, scheduled execution, goals,
subdelegation, slash commands or reviews. Use the approved client's preflight
before launch. A hold is binding. Never resubmit an ambiguous launch.

The worker client and writer still own the reservation, project authorization,
setup, Git checks, approvals and saved model. Vibe creates the new session
inside that transaction. Queue admission, execution admission and Codex spawn
resolve the same durable request against the exact session, workspace, issue,
project, link revision and repository. The pin never matches a sibling session.
No schema change or additional Vibe instance is required. Catalog renewal and
classifier work still respect local capacity.

## What to verify

- Use naturally concurrent work. Require a completed Vibe reply from the
  fixture, a zero-exit coding execution and matching Laptop start, terminal,
  resource and token receipts. Have it total the supplied sample and retain
  a fresh nonce. Check nonce recall on the same native thread with an
  authorized follow-up. Check cancellation only in a disposable test.
- During positive native Laptop output require the event
  `Laptop Codex usage overlapped eight active server turns`. Match its
  execution and native turn IDs with all nine receipts. It samples eight
  distinct other turns twice. Process counts, the transport probe, an open
  socket and mock traffic cannot establish overlap.
- Compare model, effort, included permission, usage and branch cleanliness.
  CU's ordinary project authority must allow every repository owner. CU's
  regular account digest and windows must match the native Laptop response.
  The dynamic reserve, weekly and short-window vetoes and any active account
  stop remain effective. No credit authorization can substitute. The host
  exports only the native counters and minimal metadata for scoped CU
  ingestion and checks exact observation IDs. This is reconciliation after
  usage, without an atomic account-wide spending reservation.
- The relay sends only approved regular Git blobs from a clean, attached
  `vk/` checkout. It checks the snapshot again before sending the turn.
  There is no writeback, attachment transfer or tool forwarding. Private
  receipts stay on the SSD and under the worker home. The relay has a
  five-minute bound, heartbeat and exclusive locks on both hosts.
- Respect Laptop reservations and uncertain or eligible FFmpeg work. Only the
  active scheduler's exact unassigned, unstarted input refusal clears that job
  for a sample. Initial margins are 4 GiB available Windows memory, 35 GiB
  free storage and four half-second readings below 75% CPU. These are
  provisional. Measure sustained memory, paging, CPU, latency, native usage
  and production throughput over representative completed turns before
  increasing concurrency. A single child's peak RSS understates tree memory.

## Failure and cutback

Stop assigning the pilot, drain it and preserve the session binding, approved
branch, private package, worker home and receipts. Reconcile any inflight or
unsettled marker against exact Vibe, native and CU records. No automatic retry
or fallback. Quarantine a previously bound session before removing its pin.
Do not resume that thread on MCP. Remove the candidate EnvironmentFile
reference only through an approved deployment and restore the paired client
for the selected executable. Retain all subsequent writes.

To prepare a replacement for an **unused** package, first establish that no
old or uncertain launch exists. Use `package_pilot.py stage` with a new
private SSD directory, `--project`, `--repo`, reviewed fixture `--commit`
and the writer's verified routing `--catalog`. This creates a new request
identity. Never rotate a pin to resolve a failed request.
