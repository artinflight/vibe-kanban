# WakeWatch web attention

This change is based on the queued-workspace frontend (6594228bb). It is
independent of a native migration. The running static service invokes
scripts/deployment/workspace_queue.py through its existing same-origin GET.
Use the current deployed combined web source and the frontend preservation
gate when building. Keep workspace_queue.py paired with this UI on upgrades.
Existing clients ignore the prefixed rows. Reload open tabs after publication.

The deployed watcher and connector supply session-bound origin receipts.
Keep the current client and guard configuration. No changes to their
prompts, schedules, reservations or historical receipts are required.
Native receipt IDs and accepted
connector IDs must match session and execution. A queued delivery can only
match its first later coding turn and an exact single-message digest.

The reader uses read-only SQLite snapshots and returns identifiers and
visibility flags without report text. The final standalone Human Needed:: Yes
decision exposes intervention. Unknown provenance, manual holds, untagged
unread replies and manual follow-ups retain ordinary visibility. Older unseen
replies keep their badge without causing an automatic completion push.
Raw API flags and history stay intact. The web filter only affects the local
Vibe UI. Independent safety events and approval prompts retain their paths.

Run the deployment queue and attention Python tests, workspace-queue.test.mjs,
and the watcher-events suite. Browser acceptance covers desktop and mobile
routine completion, older unread, late decision, manual send and queue return.
Use a synthetic API and mock Notification. Never send a live test wake.

## A seen handoff with earlier unread activity

A matching armed, unexpired job and a terminal handoff explicitly stating
that no input is needed can defer earlier badges. The reader checks the
original final answers, the next completed follow-up in the same session,
the review journal and both hold stores. Unknown history, another session,
manual unread, questions or review requests preserve attention. The reader
checks at most twelve earlier reports per workspace. Larger sets retain
their badges. This projection never marks those reports seen. The UI
rechecks both queue records against the latest summary, retains approvals
and subagent activity, and leaves the Read Later bookmark intact.

The scheduled publisher also checks earlier generated follow-up notices.
Each needs its own completed, previously reviewed report in that session
and a matching untouched dispatch. Conversation messages, manual unread and
attention flags remain protected. The existing publisher checks fresh state
and uses the connector's selective acknowledgement. Never clear all unread
activity or infer report delivery from a subsequent prompt.

Ship the static and publisher copies of the reader together with the
publisher and updated frontend. The tests in `test_queued_history.py` and
`workspaceQueue.test.ts` use synthetic records. Use intercepted HTTP and
WebSocket fixtures for desktop and phone replay.
