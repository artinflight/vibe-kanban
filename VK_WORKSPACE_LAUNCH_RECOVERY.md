# Workspace launch recovery

December 20, 2026 UTC. Keep the Vibe backend running. No cutover, database
migration, second writer or automatic historical replay is authorized. The
Rust changes below are for qualification on Desktop B only. Production
still uses the November writer.

## Incident and scope

A December 19 workflow had a committed issue, assignment, chat, workspace,
repository and session. The launch claim committed at 13:40:08.080 UTC.
The old route ignored every dispatch error. It had only the request hash,
no recoverable input, no capacity queue entry and no diagnostic. Subsequent
POSTs could only reconcile persisted terminal executions. GET never dispatched.

The execution intervals at the four comparison points support 7, 8, 4 and 4
active Codex processes. Independently counting systemd starts and exits shows
eight live Codex units at the claim. The service limit was eight. The repository
had no setup script. The shared launch path can reject at this limit before
inserting a process. The first unit stopped seconds later. No retained error
proves which check rejected this request. Provider ownership and other
pre-execution failures could have produced the same historical symptom.

The audit covered all 59 start records. Of 55 marked started, 11 pointed to
setup and 44 to coding agents. Each of the 11 later had an agent execution.
Two settled records also had later activity. One launching record had a
separately confirmed manual first turn and later a follow-up. Never replay it
or claim its manual work as proof of original delivery. One December 1
reservation had chat acknowledgment but no agent, queue, received input or
draft. Leave it alone pending renewed intent and recovery of exact selections.
Of eight workspaces with sessions but no execution, only that reservation was
unarchived. An empty history alone cannot prove a launch was requested.
Keep private IDs and prompts out of Git.

## Contract

* Authorization ends at the explicit launch POST. Reservation and chat setup
  alone never authorize a restart replay. Repeat the same project, request UUID
  and complete selection for an interrupted reservation. For an accepted
  request read its receipt. Do not switch launch paths.
* The issue claim, input in the existing user queue and launch receipt commit
  together. The input includes the prompt and full executor configuration.
  The receipt pins session, workspace, task, branch, working directory and
  repository targets. Existing attachment associations and imported references
  stay with the workspace. A changed owner, link, assignment, repository,
  archived workspace or competing execution prevents automatic launch.
* Native workspace POSTs accept a UUID Idempotency-Key. Reuse it for identical
  retries. The browser reuses it for the same mutation input. The native MCP
  tool accepts request_id. Older clients without a stable key cannot deduplicate
  independent new creations. An interrupted construction before queue acceptance
  requires inspection of the reserved workspace. Never guess missing input.
* The existing queue selects the oldest capacity batch. Exit events and the
  five-second idle poller use the same owner lock, setup and executor admission.
  Known full capacity is checked before setup and authoritative admission runs
  again at dispatch. A successful sequential setup releases only its recorded
  successor. Interrupted setup, side effects with a missing acknowledgment or an
  unconfirmed dispatch require inspection. Never infer failure from elapsed time.
* The queue's dispatching marker prevents older consumers treating a first turn
  as a follow-up. Only a new pending, capacity or retrying receipt can release
  it. Repository preparation gets three attempts. Failure and review holds
  retain the input for inspection and explicit queue cancellation. The last
  blocker remains on the receipt after admission. Raw exception text and
  prompts are excluded from the status.
* New capacity follow-ups persist independent of automatic Git publication.
  They verify their previous turn and retain the reset anchor. Uncertain
  dispatches remain held. Ordinary active-turn steering, scheduled grants,
  bounded worker, storage watcher and provider takeover rules remain separate.
  In particular the storage watcher and scheduled routes must never inherit a
  delayed user launch after their authorization expires.
* The connector reports capacity and preparation as pending. It still requires
  exact native turn or successful completion evidence for agent_started=true.
  A legacy launching record has no safe automatic retry. Inspect manual work.
  Existing connector follow-up receipts record queue acceptance. Check current
  queue and execution status separately for eventual delivery.

## Production connector activation

On December 20 at 11:48:41 UTC the operator-approved connector update went
live. Only vibe-dot-connector.service reconnected. The adapter was waiting
for input for 12 seconds with no change in its I/O counters. The Vibe
backend kept PID 171709 and its December 11 start time. All six active
execution units remained running across the reconnect. No migration ran.
The original ordinary-worker module and follow-up handler kept their hashes.

The installed adapter SHA256 is
`06af970715e521202b4fe594704b6cbe52d6cca3e08122e58b4067185b96c024`.
The verified original adapter and before/after file hashes are in the
private SSD directory `vk-launch-recovery-19e2/approved-rollback-1147`.
The preparation script expects the original adapter. Do not apply it over
the live overlay. Preserve the receipt journal through any code change.

Post-activation read-only calls through Dot returned operator_required for
the incident with its two existing executions and reserved for the earlier
unstarted request. Neither was enrolled. The installed adapter listed the
expected workflow and follow-up tools with the saved upstream schemas.
No production agent was started as a test. The full-capacity demonstration
below used a synthetic launch destination.

## Dot delivery with the current backend

The connector can protect new `create_issue_and_start_workspace` calls while
the November backend stays up. The ordinary worker still imports the original
hash-pinned `issue_workflow.py`. The installed Dot adapter alone loads the updated
module as `dot_issue_workflow.py` and enables the delivery checks from main.
No additional daemon, client loop, capacity grant or alternate launch endpoint
is used. The connector has its own long-lived Python process. Changing files
alone cannot activate this code. A separate idle connector reconnect requires
operator confirmation. No backend restart is part of that operation.

After authorization, native reservation and chat confirmation, a private
record in the existing connector receipt journal retains the exact canonical
payload, owner, thread, selection and native request binding. A receipt read
cannot enroll work. The adapter checks the oldest pending delivery every
eight seconds, including after a connector interruption. It checks the same
running systemd Codex units against the current limit of eight and yields to
visible persisted native capacity work. The native launch route owns final
admission. The connector checks access, task, link revision, session, queue,
input history and repository selection again. The backend atomically refuses
to claim a workspace with any existing execution.

Only a pre-dispatch wait can resume. Before the one POST the connector commits
a sending marker. Missing replies, a process interruption after that marker,
changed selections, access changes and manual input require inspection.
A sending marker older than two minutes reports uncertainty. Fifteen consecutive
observation failures or a gap of more than a day between checks require review.
Capacity waits with continuing checks have no attempt limit. Successful
delivery removes the prompt from the connector record. Logs and receipt
responses exclude prompts. Check the native execution, queued inputs and
saved receipt together before considering manual action. Keep the same ID.
Never delete or revert the journal to roll back code.

The capacity observation cannot reserve a slot, count in-process delegates
or serialize a concurrent native manual submission with the POST. An admission
race after the check can still leave the November writer with an uncertain
claim. This path deliberately refuses replay. It cannot change native UI
creation, other MCP starts, follow-up persistence or automated activity in
the running binary. The compiled change is needed for atomic admission.
The new writer includes a launch field on its start receipts. New requests
then go directly to its durable queue. Pending connector deliveries retain
their own existing identities through the transition.

Prepare an isolated overlay with `prepare_launch_connector.py` under
`scripts/dot-connector`, passing `--source` for the installed connector and
`--output` for a new private directory. Run `verify_launch_connector.py` with
the same source and `--overlay` for the output. The verifier uses an isolated
journal and supplies session and issue identities missing from two old test
fixtures. Check the installed baseline hashes and current limit again before
activation. Keep the original ordinary-worker module and its manifest intact.
Confirm a quiet connector with no calls in flight. Preserve the original
adapter for rollback. Stage the helper modules before atomically replacing
the adapter. Reconcile outstanding deliveries before any rollback. Reconnect
only the connector if approved and check the tool list and receipt reads.

## Desktop B and live observation, December 20 UTC

The isolated Linux validation build used the Desktop B WSL distribution
`VK-Candidate-20261009`, under `/mnt/vk-storage/launch-recovery-19e2-2e14a191`
inside that distribution. Rust and web inputs came from commit 2e14a1919c4c.
The source archive SHA256 is
`050340f35cf6121e153312683f3846212a243d505df009922e7f5652801f3450`.
All archived files matched after compilation. No production data, service
settings or private retained histories were in the build. The destination
passed the B drive checks with a consistent transfer reset count of 2.

The locked offline Rust validation build used the pinned nightly, one shared
Desktop B target, incremental disabled, debug info off and a task-local copy
of the Ubuntu Clang 18 libraries and headers for SQLite. The dev profile
server SHA256 is
`514bf1a9bb55cdde9bfe738dc9340333bca6f2f289bede8be475c60a8fe076b0`.
The native MCP executable SHA256 is
`aeec6dff65bb9ff7c1c89b9cdd24782e2280cbaccdb0849868ef4455ee6ace59`.
The two ELF64 x86-64 executables and all web checksums were verified on B.
These are test builds without the live archive overlay. Do not activate them.
TypeScript and Vite succeeded. The index asset references resolved and the
417-file web manifest SHA256 is
`8264a1c1af3185f8905e60370b782c631db9a1df88cfcdb99bf73e448b415f4e`.
Vite reported large bundles and missing Sentry authorization. Source map
publication was not verified.

All 17 targeted Rust tests passed on B, covering nine launch tests, three
queue tests, three workflow route tests and two idle poller tests. The
separate connector source passed 51 Python tests on B and the host. The
staged adapter passed 44 overlapping checks on the host with its installed
journal implementation redirected to temporary fixtures. The two old
Recommend fixtures also fail against the original adapter. The staged suite
supplies the required identities without weakening production checks.

The staged delivery code saw actual full capacity at 11:01:42. It held a
synthetic request across reopening the installed journal implementation on
a private fixture. At 11:09:11 the first available observation released one
exact mock POST with the original selection. Reopening and checking again
produced no second delivery. Only the slot observation was live. No model,
issue, session or prompt was created in production. The pre-activation MCP read
reported launch_unknown on the incident with two executions. The overlay
reported operator_required with an explicit instruction against replay.

## Qualification and rollout

The focused tests exercise the queue, SQLite transactions, restart by opening
a new queue service, injected capacity denial before and at dispatch, controlled
release, duplicate requests, cancellation, loss of acknowledgment, changed
history, preparation and setup. They use simulated admission and execution.
The live audit was read-only. The additive migration and scope queries also
ran on an in-memory copy of relevant live table definitions with no user rows.

Run the ordinary build and additional checks in a qualified environment.

```sh
cargo test -p services --lib workspace_launch
cargo test -p services --lib queued_message
cargo test -p server --lib issue_workflows
cargo test -p local-deployment --lib capacity_queue
python3 -B -m unittest discover -s scripts/dot-connector -p 'test_*.py'
pnpm run format
pnpm run ops:check
```

The managed branch started at bc3b89dee. Preserve the live archive and
revival changes from the manager's 57a0134e source, subsequent follow-up and
checkout repairs, protected history inputs, and the latest public frontend.
A text merge check alone cannot qualify this composition. Do not replace the
live checkout with the staging tree. The current instruction rules out
activating a replacement backend.
Retain the release safeguards in VK_AGENT_DEPLOYMENT_RUNBOOK.md and
VK_BACKEND_RESTART_PROTOCOL.md for any separately authorized future change.
Do not cut back to software that can consume a queued first turn as a
follow-up. Never restore an old database over newer work.

Qualify on isolated synthetic state first. At a natural full-capacity window
use a fresh approved canary, preserve the eight-slot limit, close the client,
verify a waiting receipt and no execution, then observe one exact turn after
a slot opens. Re-read by the same ID. Verify prompt, attachment, model, effort,
chat, task, queue removal and duplicate prevention. Repeat with interrupted
delivery, setup, a manual replacement and a restart in isolation. Record the
live service, binary and frontend identities and acceptance evidence before
claiming production success.
