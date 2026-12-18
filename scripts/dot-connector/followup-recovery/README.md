# Ordinary follow-up delivery on Green

## Release contract

This directory owns the saved-selection CODEX follow-up overlay loaded by
the Dot adapter. The adapter and user services live outside the Git checkout.
The integration pin in `release.py` covers the adapter that imports
`followup_dispatch` for `run_session_prompt` without overrides. Other launch
modes retain their existing handlers. Keep the separate native Git observer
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
  checkpoint rights. In the three known historical capture failure cases,
  require matching native execution, session, repo inventory, timely before
  and after HEAD records and locally present commit objects. Check stopped
  writer groups and matching API/DB observation states even for retained input.
  Keep failed observations and original inputs unchanged. Pending, unrecognised
  or unverifiable evidence holds. No original observation is synthesized.
* Only a verified HEAD mismatch can request the local branch verifier. It
  checks sole native ownership, the exact successful turn and switch interval,
  clean registered worktree and backlink, both tips and competing owners.
  A same-tip switch also requires the worktree checkout reflog. It uses
  exclusive custody and a conditional single-field transaction. No branch is
  created, reset, checked out, deleted or force-moved. Recheck shared custody,
  native preparation, saved selection and queues before reserving.
* The branch verifier watches the next completed turn only for sessions that
  already proved a move. A first switch in another chat needs a normal Dot
  preflight before the native UI benefits from that correction. Unsupported
  changes or a disputed owner require review. A held request never launches.
* `vk-followup-observer.socket` activates a same-user reader. Its only inputs
  are an ID and the expected terminal flag. It derives paths from Green,
  includes physical alias destinations and returns digests. Dot retains its
  read-only system namespace. Only the verifier needs the private database
  directory for the conditional update. Both use the existing archive locks.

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
Test the published composer after path maintenance with an empty draft
and no active owner. Do not call editor preparation or Dot before Send.
Observe the browser's request sequence without suppressing its retry.
Verify one matching completed turn, one reply and the original pending
inputs. Repeat after the next maintenance cycle. The separate compiled
writer changes are unnecessary for this browser release.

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

The binding service must remain enabled. A service restart here applies to
the connector and its independent verifier only. Verify the running Vibe PID
and launch time are unchanged. Confirm live history and receipt readback,
an idle existing chat, native composer delivery and conflict refusal. Never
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
