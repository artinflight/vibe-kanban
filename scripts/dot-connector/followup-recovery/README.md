# Ordinary follow-up delivery on Green

## Release contract

This directory owns the saved-selection CODEX follow-up overlay loaded by
the Dot adapter. The adapter and user services live outside the Git checkout.
The integration pins in `release.py` cover the installed adapter,
`codex_selection` and `dot_followup_dispatch`. They use the shared
`followup_checkout` and `followup_boundary` modules. The original
`followup_dispatch` module remains available to existing callers. Keep the separate native Git observer
change in the next backend build. The server embeds `scripts/preservation/turn_git.py`
through Rust `include_str!`. Replacing that file on disk cannot update a
running writer.

The connector prepares one existing chat, reserves by session, digest and
request UUID, and sends through the ordinary idle-only Vibe route. Never resend
an uncertain request. Read back its reservation and execution before taking
further action. Native spawn clears a composer draft. The connector checks for
edits before submission and restores a missing draft after confirmed launch
using create-only scratch semantics. A newer edit wins. Check the draft if the
receipt reports uncertainty. A concurrent change after the last preflight
cannot be made atomic with launch from outside the server.

## Admission and preservation

* The provider target combines child jobs, host path users, real queues,
  unconsumed inputs and checkpoint eligibility. Check actual queue and native
  ownership independently. An idle integrated terminal requires a sleeping
  bare shell with the correct parent, service, database, foreground group,
  PTY master, descriptors and no children. Other users of the path hold.
* An ordinary message does not grant handoff, reset, cleanup, publication or
  checkpoint rights. In the known historical capture failure cases,
  require matching native execution, session, repo inventory, timely before
  and after HEAD records and locally present commit objects. Check stopped
  writer groups and matching API/DB observation states even for retained input.
  Keep failed observations and original inputs unchanged. An interrupted
  terminal capture needs the independent proof below. In-flight, unrecognised
  and unverifiable records still hold. Never synthesize an observation.
* The Dec 27 Nightly interruption has a blocked baseline symlink review
  and no completed publication observation. Only the reviewed original
  ledger digest qualifies for the additional local proof. Require the
  exact observed successor in the same session, unchanged pinned HEAD,
  nonoverlapping native captures, and the normal inventory and object
  checks. Changed evidence holds. This leaves the original Git review
  pending and grants no authority to change the checkout or publish it.
* Only an actual HEAD mismatch can request a branch correction. Require an
  idle, active, single-repository CODEX workspace, unique ownership, exact
  native turn and switch interval, matching before and after commits, Git
  registration, backlink, no queue, and exclusive archive custody. Every
  in-place switch needs the exact checkout reflog entry, even after a commit.
  The conditional transaction changes just the recorded branch. No checkout,
  file movement, ref edit, cleanup, message or provider launch is involved.
* Keep [the Vibe branch guidance](workspace-branch.md) in Green's shared
  agent instructions, scoped to the managed workspace. Use a separate worktree
  for promotion or a different branch. Check for an existing copy and preserve
  unrelated instructions when updating. Previously loaded chats may retain
  earlier guidance.
* The existing verifier follows new execution IDs from its startup cursor.
  It checks once a second and waits up to two minutes after success for the
  repository and observation records. A first switch needs a direct checkout.
  Normal matching checkouts need no API request, custody lock or write.
  Prior registrations remain monitored, including verified linked checkouts.
  No historical sweep runs on install. An unregistered turn already underway
  at startup, a switch while the verifier is down, or a send racing completion
  may still need another check through the normal connector.
* Require a clean index and no tracked edits. A direct checkout may contain
  unchanged regular untracked files that predate the turn, are absent from
  the old commit and have exact existing Git blobs. Recheck names, file
  identities and bytes, with an upper bound of 128 files and 32 MiB. Links,
  new files, unknown content and competing owners still hold. Never hide,
  stage or move files to satisfy this check. A held change needs review.
* `vk-followup-observer.socket` activates a same-user reader. Its only inputs
  are an ID and the expected terminal flag. It derives paths from Green,
  includes physical alias destinations and returns digests. Dot retains its
  read-only system namespace. Only the verifier needs the private database
  directory for the conditional update. Both use the existing archive locks.

## Native continuation and reviewed history

The composer prediction helper opens the existing thread. Before every
thread call and while waiting for responses, check that its source is still
the latest completed Vibe execution. A newer owner cancels only that helper's
client. Never remove a lock, terminate the foreground owner or resend a turn.
The executor retries only an explicit refusal to resume the same thread before
input, with bounded delays. A persistent owner or uncertain reply still stops
delivery. Updating the helper alone does not activate the compiled changes.

A physical folder rename requires native workspace and repository identities,
the registered branch, the actual Git common directory and linked checkout
backlink, an absent previous location and retained originals. A missing
original stays unverified. Keep the earlier publication hold even when new
local captures succeed. Use an earlier matching observation for an unchanged
failed resume only when the old obligation and both native endpoints agree.

Six closed historical intervals needed separate review of their native
captures, registrations, Git objects and private ledgers. The hashes in
`REVIEWED_CAPTURES` pin the full ordered evidence, including original failures
and exact repository inventory. They do not exempt a workspace. Recheck each
job, registered branch and commit on every use. Evaluate newer records
normally. The separate interrupted baseline case still requires its exact
successor. A mismatch requires investigation of the originals. Never refresh
a digest merely to get past a hold. A successful check permits only ordinary
input after fresh admission. No history rewrite, branch correction, replay or
publication follows from it.

A delayed native capture after a reviewed move can inherit the same local
evidence only across an uninterrupted sequence of completed turns. Check
every workspace execution from the reviewed endpoint, including other
sessions and dropped turns. Require the same session, exact inherited
obligations, inventory, unchanged before and after heads, and no overlap.
Keep the normal successor or current branch and reflog checks. An old empty
obligation remains empty and unverified. Never fill it from a later head.

The reviewed dispatch wrapper adds the WakeWatch flag only for its exact
scheduled session. Ordinary connector calls must carry no such marker.

## Reviewed capacity refusal before spawn

The December 29 refusal created a Git admission before the final capacity
check. The execution was dropped without a child. The service journal showed
eight occupied slots and no new executor start until a slot opened. The
release source excludes session reset while earlier observations are pending.
The next execution in that session used the same action. No end-of-turn
capture exists for the refused attempt.

For ordinary input only, require the reviewed evidence digest, adjacent
native executions and their repository identities, identical action and
thread, original ledger, retained commits and unchanged handoff head.
A missing group, a duplicate prompt or a dropped row alone is insufficient.
Require the real replacement to complete successfully and pass its own Git
checks. Every bound writer must still be quiescent. Other unbound records,
intervening work and any change to the reviewed evidence stop delivery.
Do not mint a new digest to clear a hold.

The connector makes no change to the observation, ledger, queue, worktree
or session. Never synthesize a terminal HEAD for a refusal. The earlier Git
hold still applies to reset, publication, branch changes and handoff.
The live server embeds the observer and executor. Only a later authorized
backend release can activate the compiled move and resume handling.

## Interrupted turns and historical evidence

The deployed connector applies a read-only test for ordinary input. A terminal
execution and a completed Git observation are separate facts. The native job,
its report, the original ledger and any pending user work stay intact. A local
continuation finding makes no claim about history capture, publication, remote
coverage, backup completeness, handoff, checkout changes or cleanup.

* Require the actual latest native owner and exact predecessor. A failed or
  killed predecessor is eligible only for ordinary input. Branch correction
  still requires a successful owner. Genuine user queues, capacity, approvals,
  pause, native binding and writer checks remain in force.
* For missing legacy session fields, interrupted terminal records or a capture
  beyond five seconds, match the historical execution to its own session and
  workspace, the original admitted commit and the retained blocked ledger.
  Check every repository and all accumulated commit objects. A present session
  field must match. In-flight observations and missing native endpoints hold.
* Reject overlapping writers except for the closed legacy case below.
  Require the immediate successor’s native start
  commit to corroborate each terminal commit. When there is no successor the
  registered checkout must match the captured endpoint. A late final capture
  also requires the matching worktree reflog before completion. Never use the
  current checkout to fill in an absent endpoint.
* The returned per-turn disposition is
  `originals_retained_observation_unproven`. Re-evaluate on each admission.
  A retained receipt is audit evidence only. Never feed it back as authority
  or use it to mark historical checkpoints successful.

### Closed legacy overlaps

A failed legacy inventory observation can have an empty publication inventory
and a complete admitted repository list. Old executions sometimes overlapped
within one session. A delayed terminal capture can also cross the next start.
For ordinary input, inspect the entire connected interval through the last
capture, including other sessions, dropped turns and scripts.

Every member and the immediate following turn must independently pass the
legacy inventory, terminal status, session, native endpoint and retained
ledger checks. Require one session, a closed interval, at least one timely
capture, and identical unchanged heads in every repository throughout the
group. The next ledger must retain the common head. A different successor
start is admissible only if every capture was timely and Git proves that
the new start descends from the retained head. A late capture requires an
exact match. All original objects still have to exist locally.

The per-turn witness `shared_terminal_heads` establishes local retention only.
It grants no permission to change branches or publish. Keep the current
owner, queues, saved profile, child jobs and writer fences intact. A missing
witness calls for inspecting the historical records, never replaying inputs.

### Carried obligations and ordinary input

The writer copies earlier obligations into each new admission. A retained
`unverifiable` flag can fail completion again even when both native heads
were recorded. A workspace rename can leave the original path on the
obligation. The publication inventory may be empty when policy denied
publication. Bind the actual observation inventory to the admitted request.

* For a failed original-history capture, require the session-bound blocked
  report and private retained ledger to agree on inventories, sources and
  obligations. Check both native heads against the accumulated commits and
  any reported terminal source against its exact native head. Require the
  successor or registered-head proof above even for a fast capture.
* A pending interrupted successor may inherit the flag only from a matching
  preceding obligation and native endpoint. Check both turns independently.
* Keep the normal timely native proof for linked worktrees. For a late capture
  after a rename, require an absent old directory, the same workspace and
  repository, a matching prior observed request and terminal ledger at that
  location, and every original and native commit locally. Never follow an
  old path to discover an owner. An occupied location or ambiguous evidence
  holds. The normal checkout and queue checks still apply.
* The connector reads these records on each send. No repair flag is stored.
  Historical warnings, publication blocks and the original ledger survive.

For an update limited to `followup_boundary.py`, compare `LEDGER` with the
active Green preservation policy, test the installed caller against a clean
candidate and check for unresolved submits. At an idle boundary use the
fingerprinted installer and verify the backup. Fresh one-shot processes
load the new module. The Dot tunnel runs a persistent Python adapter which
can cache an earlier import. Verify its process lifetime. If needed, refresh
only the idle standalone Dot client as described below. Keep Green, history,
the binding service and the watcher running.
Do not manually tick the watcher, repeat a prompt or change its config. Confirm
one fresh batch, one attempt, native execution ID, original session, exact
prompt and saved executor digest through the watcher and independent Vibe
readback. A successful readiness check does not establish delivery.

## Native Send and archive path maintenance

The archive path timer needs the physical checkout for its ownership check.
The previous writer replaced that path with the configured parent alias
during preparation. Native Send had already read the physical path, so its
next exact comparison returned `ownership_changed` before creating a turn.
The new writer keeps the physical path when only the parent is aliased.
It rejects redirected workspace leaves and competing folders with the same
name. The Git worktree and exact pre-route checks still run.

Roll the compatible overlay out first. It accepts the old writer's serving
path or an unchanged physical registration only with the exact corresponding
editor path and a second checkout proof. A working Send immediately after
editor preparation on the old writer is temporary. For release qualification,
wait for normal path maintenance, verify a physical registration and use
native Send directly, without opening the editor or preparing through Dot.
Confirm one turn and one response, then repeat after an ordinary save or
branch move. Test a genuinely conflicting owner separately. Keep the timer
and archive protections enabled. A browser cannot hold the writer's custody
lock across preparation and Send.

## Native browser Send without a writer change

The previous public UI retried one confirmed ownership rejection. That retry
was missing from the integration branch. It could also leave the initial
refusal as an additional received input. Blocking a second HTTP request in
a browser test hides the published client's retry logic.

The existing-chat composer now binds the workspace and host to the send.
For an active Green registration it uses the normal Git status API to run
writer-owned checkout preparation before a prompt reaches the server.
It checks the workspace, task, branch, native session, last turn and
composer queue around this call. A queued provider target alone can reflect
retained originals. Keep them intact. A real running turn, queue, Git
conflict, changed owner or unavailable Git tip stops submission.

Path maintenance can still take place between two HTTP requests. Only
the exact pre-launch ownership rejection for this workspace permits one
more attempt with the same body, host and request UUID. The native owner,
prepared path and repository tips must match again. Never replay a
timeout or uncertain write. Archive revival and explicit retry/reset keep
their original endpoints and options. Existing Git preservation failures
and publication permissions remain unchanged.

The local writer consumes an existing session draft on a successful spawn.
The browser must not issue another deletion for that key. It could remove
a newer draft, and a missing key causes an error after the message starts.
Queued and restoring requests keep their draft until delivery. New-session,
approval and remote drafts retain client cleanup. During browser checks,
record the HTTP result and the absence of a second draft DELETE on success.

For every frontend release preserve the live source manifest, including
`useSessionSend.ts`, `api.ts` and `followUpDelivery.ts`. Run
`node --experimental-strip-types --test packages/web-core/src/shared/lib/followUpDelivery.test.ts`.
Use a paired frontend and a verified rollback per `VK_WORKFLOW.md`.
Test the published composer in an isolated fixture after path maintenance
with an empty draft and no active owner. Do not call editor preparation or Dot before Send.
Observe the browser's request sequence without suppressing its retry.
Verify one matching completed turn, one reply and the original pending
inputs. Repeat after the next maintenance cycle. The separate compiled
writer changes are unnecessary for this browser release.

## Delivery test isolation

Use mocked dispatch and temporary receipts for diagnostics. Never select a
working session as a test target. An empty native queue can coexist with a
reserved production job. Even a reply with no tools can supersede the wake.
Read existing receipts and history for real conversations. Check the original
handoff, workspace production jobs, WakeWatch reservations, pending inputs
and owners before interpreting idle status. Treat missing evidence as a hold.
Keep all queued or armed sessions out of verification. For end-to-end tests
use only a separately authorized, dedicated fixture isolated from production.

Both dispatch variants reject known diagnostic headers after receipt lookup
and before preflight, regardless of queue state. This catches historical test
formats. Free-form text cannot establish test intent, so target isolation is
required for every verification. Never reword a rejected test to send it.
The release tool patches only the pinned private variant and verifies both
input and output fingerprints. For a dispatch-only change reconnect only
the idle standalone Dot client after checking its receipt journal.

## Rollout and verification

Use a reviewed clean checkout on the mounted SSD. Keep the existing connector
service, adapter, receipt store, private config and access controls. The release
tool upgrades the existing installation only. For each release, including a
backend data cutover, verify the Green database symlink, custody directory,
capacity controller, serving/pool mapping and service names against the
active deployment. The tool renders the writable database directory from the
current Green pointer and refuses an unrelated adapter or changed baseline.

```sh
cd scripts/dot-connector/followup-recovery
python3 -B -m unittest discover -s . -p 'test_*.py'
python3 -B release.py plan
```

Review changed names and record the exact current fingerprint. At a quiet
connector boundary, with no in-flight dispatch, use that fingerprint once.

```sh
python3 -B release.py install --expect "$REVIEWED_CURRENT"
python3 -B release.py verify
systemd-analyze --user verify vk-followup-binding.service vk-followup-observer.socket vk-followup-observer@.service
systemctl --user daemon-reload
systemctl --user restart vk-followup-binding.service
systemctl --user restart vibe-dot-connector.service
systemctl --user is-active vk-followup-binding.service vk-followup-observer.socket vibe-dot-connector.service
```

For a binding-only update where the plan changes just `followup_binding.py`,
verify the adapter, unchanged wire protocol, empty socket backlog, and idle
receipts. Restart only `vk-followup-binding.service` and verify its new
invocation and ready cursor. No unit reload or adapter restart is needed.
Check the original Dot and Vibe invocation IDs and do a read-only checkout
proof with no real submission. No implicit authorization to synchronize
remote Git refs or send a test prompt is included.

The binding service must remain enabled. A service restart here applies to
the connector and its independent verifier only. Verify the running Vibe PID
and launch time are unchanged. Confirm live history and receipt readback,
native composer delivery and conflict refusal using isolated fixtures. Never
replay a failed real request for validation. Run `release.py verify` again
after any adapter, connector or backend rollout. A new adapter must be
reviewed and pinned against the same behavior before release.

Rollback at a quiet boundary uses the private SSD directory created by
`release.py` for this revision and previous fingerprint. Check current files
against the installed fingerprint and the backup against the previous one.
Restore the exact old modules and unit definitions together, reload only
these services, and reconcile any uncertain receipt. Keep current chats,
branch records, original obligations, drafts, receipt DB and registry.
Never transplant old workspace state from the rollback directory.

## Interrupted follow-up before worker launch

The server must include migration 20261229095500 and the corresponding
admission checks. The connector alone cannot establish worker absence.
Use an approved deployment with a migration-compatible fallback. Do not run
the SQL independently. The running backend is the only authority for its
child handles, native registry and admission lock.

Startup checks interrupted ordinary follow-ups before generic cleanup.
The existing pending-work poller checks again once per minute. No timeout
qualifies a launch. Every worker must first commit a coding turn under the
same admission lock. A missing turn, empty runtime registries, complete
original Git starts, a single matching retained input and absence of other
ownership evidence are all required. A transaction records the failure and
closes only that running row. A late turn insert is fenced. No retry, Git
completion, reset, ownership change or queue consumption is authorized.

Inspect the workspace github-sync response for pre_worker_failures. Match
the execution, session and input ID. Expect failed status with no exit code,
the original received input and draft, no new coding turn and unchanged
repository states. The receipt describes the admission, never task success.
Review current intent before a new send. A missing or ambiguous match
requires operator review. Preserve all holds and do not replay the input.

For ordinary input only, verify the server receipt against the same database
and the previous successful turn on the same session. Require every starting
commit to match its prior end and retain the usual writer and ownership checks.
The receipt cannot authorize branch repair, handoff or publication. Qualify
the paired connector before release and recheck a real idle conversation
without submitting old messages.

## Interrupted launches with a later real turn

A coding turn can exist before the writer group is bound. The initial
Git capture can survive even when there is no exit code or final capture.
A missing group, unknown stop receipt or matching current HEAD proves
neither delivery nor failure to deliver. Never replay a retained input.

For ordinary messages only, the connector rechecks individually reviewed
intervals. The surrounding native turns must have completed on the same
thread with real writer groups and independent terminal observations.
The previous end, interrupted start and following start must agree.
Check the full inventory, every carried commit object, both local reflogs
and the registered branch. Require an idle host snapshot even when the
provider reports no conflicting jobs. An active writer, new queue item,
different owner or changed record stops the send.

For a launch without a bound writer, the reviewed evidence includes the
stop claim, retained inputs, absence of worker output, original admission
and the exact ledger state, including absence during interrupted setup.
For a delayed capture from a bound writer, require both recorded endpoints
and the blocked ledger. The review does not assert successful execution.
No evidence is created or repaired. Publication, handoff, reset, cleanup
and branch changes retain their own restrictions.

A new interval needs independent review. Do not add a fingerprint to get
past a refusal. If an original object is unavailable, verify the exact
object and ancestry against a trusted source before restoring local Git
retention. Never substitute an equivalent patch or a newer commit.
