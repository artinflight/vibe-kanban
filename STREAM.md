# Graphify integration

Branch `vk/6552-vk-graphify-inte` starts at fork/staging `5a24d9819`.
Add host-local graph maintenance, agent context and per-machine repository health
and usage. Preserve admission and exact execution receipts. See [Graphify](VK_GRAPHIFY.md).
Cutover and frontend publication remain separate.

# Existing conversations

Give native sends priority over speculative composer predictions. Preserve
ownership and every original Git obligation through folder moves. See the
[continuation checks](scripts/dot-connector/followup-recovery/README.md).

# Workspace reply layout

Branch `vk/c4f1-vk-adjust-layout` keeps the workspace composer centered below
the transcript. The editor grows to four lines. Desktop drafts that overflow
open a live, read-only review sidebar that spans both the transcript and
composer rows. Phones keep the four-line scrolling editor.

# Codex model picker

Add GPT-6.3 Astra, GPT-6.1 Terra, and GPT-6 Luna to the Codex picker. Keep
Astra Medium as the default, show the CLI descriptions, and preserve saved
chat and draft selections.

# Workspace launch recovery on vk/19e2-vk-workspace-lau

Restore durable first-turn admission and capacity handling through the existing
queue. Preserve current owners and exclude historical replay. See
[the recovery plan](VK_WORKSPACE_LAUNCH_RECOVERY.md). The integration branch is based
on fork/staging at a8525d802. Keep the production backend running. Use Desktop B for build
qualification. The separate Dot connector overlay is live. The native
backend change remains a candidate. Existing archive qualification work continues below.

# Combined archive/revival cutover preparation

Finish the full dedup/packed-reader/archive/revival/Nightly release so the
external managing agent can perform spinup/cutover. [Acceptance](VK_WORKSPACE_ARCHIVAL.md)
and [takeover scope](VK_DEDUP_TAKEOVER.md) remain authoritative. None of the five
full requirements is closed; source tests are not a deployable release.

Archived workspaces should move automatically to independently verified Desktop B
recovery. A message should revive the same workspace/session, preserve exact input
and settings, and dispatch once. Nightly should capture current active payloads,
SQL/catalog and shared dependencies while referencing cold generations separately.
Existing and future archives use the same lifecycle. Preserve active, pinned,
dirty, shared, pending and unresolved work and all earlier backup epochs.

Current work is on `vk/0815-archive-release` in the separate SSD checkout documented
in HANDOFF, based on staging78e472543. It retains staging provenance/delegation and
now also the exact shipped frontend patches missing from staging. Physical-driver
and actual Nightly source integration is implemented; production qualification is
unfinished. The root process-inspector package awaits the external manager.

No production restart/cutover, Nightly calendar activation, duplicate controller,
watcher or continuation loop is authorized here. Preserve Nightly ownership,
tracking/cursor and STOP/health controls. The old sealed dedup-only activation
remains unarmed and is not the combined archive release.

[Previous stream](deployment-history/20261128-before-runtime-integration/STREAM.md).

[Full historical archive](STREAM_HISTORY_20261017.md).
