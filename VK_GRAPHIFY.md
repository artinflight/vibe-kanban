# Graphify in Vibe

The external release owner activated the initial integration on December 29.
The follow-up changes below require a separate release. They do not change
provider profiles, worker admission or the production database.
The existing deployment runbook, source preservation gate and restart protocol apply.

## How it works

The local deployment schedules registered repositories and existing unarchived
worktrees five seconds after background services start and every 15 minutes
thereafter. Launch and completion of coding actions prioritize the actual workspace
checkouts. A single writer coalesces duplicate pending requests. Three concurrent
readers can prefetch context or answer status requests. Launch never waits for a
scan, installation or query. QA mocks, scripts, exact fixed launches and protected
worker or provider handoffs are excluded from context injection. Native slash commands retain their payloads.
Codex gets guidance on its own instruction channel, including goals and reviews.
Other executors receive a bounded suffix on ordinary coding and review prompts.

The executor embeds the Python adapter and the hash lock for
[Graphify](https://github.com/Graphify-Labs/graphify) 0.9.137. Each execution host
provisions a private wheel-only runtime on first use. It uses Python 3.12 or newer
with matching wheels and uv or pip. The initial download needs package index access.
Subsequent extraction is local. No repository installation, assistant skill,
provider token, paid model, Git hook, shared type generation or migration is needed.
Unavailable dependencies leave execution available. A later refresh retries.

On MCP the cache belongs on the mounted SSD under
`/mnt/vk-storage/vibe-graphify/v1`. Other machines use the OS cache directory.
Every host running this backend indexes its own checked-out bytes. The machine
selector routes status to the selected host. No dirty files, graph database or credentials
are transferred to warm another machine's cache. A coding agent launched through
the host executor uses the same mechanism on MCP, Desktop or Laptop. Separate
maintenance converters and externally invoked shells do not run that executor.
The history conversion queue handles maintenance only. No Desktop coding relay
was present in the reviewed staging revision. The read-only [Laptop pilot](VK_LAPTOP_CODEX_PILOT.md)
receives portable hints only when every selected source matches the Git blobs at
the exact approved commit. No MCP-local command or new tool travels with it.
Background refresh checks eligible object IDs in one Git tree read and
records a proof for the repository, inventory and commit. Only a selected
Laptop pilot requests that proof. A different HEAD or dirty snapshot cannot
reuse it. No per-file Git calls run during launch.
Missing or late hints leave the original transport unchanged. Preserve the
separate pilot activation, release package and verification steps.

Only Git-listed regular source files that pass Graphify's ignore and sensitive-file
checks participate. Content and relative paths identify snapshots within a
repository. Identical worktrees share data. Changes to the set of source paths
invalidate import resolution. Edits use Graphify's content cache. The worker
checks inventory again after extraction and lookup, and suppresses mismatches.
A query during an edit can return no rows. Inline rows are launch-time hints.
Agents should check current files and query again after changes. Graphify's AST
coverage varies by language. The worker does not perform semantic document extraction.
Vibe accepts a symlinked workspace checkout only when the target is a linked
worktree listed by its registered Git repository. An automatic lookup with no
matching symbol can show shared dependencies. A named CLI search with no
matches still returns an empty list. Multi-repository launches share the
context budget across checkouts.

The follow-up retries a cold or aging prefetch once during launch preparation.
It never waits on a query to start the agent. When a snapshot is missing, the
worker can return two-field declaration hints from byte-identical sources at
the same relative path in a recent graph of this repository. It rechecks current
ignore rules and excludes changed files. Relationships and portable hints
require a complete matching snapshot. Existing graphs gain per-file hashes on
refresh. Below the free-space floor, verified cached graphs remain usable and
new installs and extractions stay paused.

Each source file is limited to 2 MiB. A scan over 30,000 eligible files or 160 MiB
of eligible code is deferred. The worker checks for 3 GiB free disk, runs a
single parser, and limits Linux address space and CPU time. Linux allows 30
minutes of wall time for a low-priority scan subject to 360 seconds of CPU
and a 2 GiB address-space limit. Agent launches never wait on this deadline.
Each current
checkout retains its graph. The history limit of twelve per repository applies
only to unreferenced snapshots. The graph database and parse cache are disposable
derived data. Do not put them in the attachment, database or source directories.

## Evaluation

Open Settings → Repositories and select the machine and repository. The card reads
`GET /api/repos/{repo_id}/graphify` through the existing machine client. It reports
last scan state, indexed source coverage, nodes, edges, recorded lookups and
execution aggregates. No graph contents or prompts are returned by this route.

Compare the same model and comparable tasks over the 30-day window. Inline rows
mean the launcher supplied graph context. Other runs may still make explicit
queries. The original counter misses read-only sandbox queries. In the follow-up
the worker leaves at most two empty markers per execution and repository
in shared Linux scratch space or the private worker directory on other hosts,
one for empty or failed queries and one for results.
The recorder consumes them at completion. The delivery breakdown counts runs
with attempts and results, independent of inline rows. It contains no query
text or paths. A separate scratch namespace, missing execution ID, interrupted
recorder or older worker may leave usage unobserved. Other successful lookups
are counted separately when the caller can write to the cache. The input count
includes cached input. Missing telemetry stays unknown. A multi-repo execution is
represented in each participating repository, so totals cannot be added across
repositories. The comparison uses only single-repository
initial requests with a matching hash of the initial action and source inventory,
the same model, and observed input on both sides. The follow-up excludes known
successful direct queries from the comparison. It reports the mean difference
between groups with and without inline rows. No prompt or source bytes are stored
in the usage records. The figures are observational. To measure attributable savings,
compare matched isolated runs using the same revision, model, reasoning settings,
task and acceptance criteria with and without graph context. Subtract the measured
graph-run input from the measured baseline, including context and query outputs.
Do not equate indexed bytes with avoided tokens or replay production conversations.

## Source validation on December 29

The task branch incorporated fork/staging `5e64e489c`. An isolated frozen copy
of merge `437b6f312` with the SQL-enabled adapter yielded 29,058 nodes and 76,094
edges across 2,298 of 2,755 eligible files. Files without extracted nodes remain
outside the indexed count. The repeat lookup for `CodingAgentInitialRequest`
improved from 5.44 to 0.89 seconds with Linux checkout metadata validation.
This measured a single warm lookup on MCP. The first
260-second cold test timed out. The bounded retry completed with the longer
background deadline. No production token savings have been established.

Formatting and Ops checks passed. The server, local deployment and executor crates
and their tests passed offline acceptance-profile type checking. The existing
unused mutable binding in the services remote client still produces a warning.
Seven Graphify, 42 Laptop, 37 advisory worker, 12 issue workflow and nine routing
tests passed. Four settings card render fixtures passed with mocked host data.
Three Rust module tests and a Rust-to-worker protocol check ran in an isolated harness with a
synthetic action. They exercised native counters, pin and scope checks, automatic
indexing, inline context and persisted metrics. The protocol check found and
verified a fix for Graphify progress output interfering with JSON framing.
Live delivery, physical workers, browser acceptance, full workspace tests and the
release baseline remain separate gates.

## December 29 live audit

The writer started at 20:25 UTC. Through 22:35:39 UTC, 30 completed coding
executions across seven repositories had 30 distinct matching usage records.
None had inline graph rows. A read-only check of completed Codex tool events
identified eight command calls across five executions. One returned six import
relationships. A later tool call referenced two of those files. The repository
had no recorded lookup hit. These observations exclude the audit turn and
its own checks. There were 181,442,715 observed input tokens, including
177,563,315 cached. No matched comparison established savings.

After a low-space interval, all 59 available Git bases were ready. 54 had
nodes and the bases covered 9,140 of 10,957 eligible files. Of 77 registered
bases, 17 paths were absent and one lacked Git metadata. 352 of 361 workspace
records still showed an earlier low-disk check at the sample time. A health
record is the last scan result, not proof of current checkout coverage.
The gateway and backend returned matching status responses for this repository.
The sample verifies MCP. It provides no evidence of a physical Desktop or
Laptop agent execution. Recheck all three hosts after release, including
actual query results and delivery state for completed runs.

## December 30 release handoff

At 01:42 UTC the December 29 writer had recorded all 40 completed coding turns.
Three received inline context across three repositories. Of 312 worktrees
marked ready, 92 had already lost their graph to the previous retention limit.
Four base graphs were also evicted. A registered symlink accounted for the
remaining unavailable worktree. After storage recovered, 18 base paths and
47 workspace paths remained absent or lacked Git metadata. Leave their
registrations in place. Do not manufacture repositories to clear the count.

Nightly is reclaiming storage independently. Preserve the active graph cache
and its linked locked runtime throughout recovery. Confirm the SSD is mounted,
free space exceeds the release and worker floors, and the live wheel binding
resolves. The worker can provision its own locked directory if an old runtime
link becomes dangling. Do not modify the running worker or launch a second writer.

The external owner must compose current private inputs and live repairs,
preserve the paired frontend and fallback, and follow the restart protocol.
Run this read-only check from the released source on each execution host,
using the exact writer start timestamp with timezone and its actual SQLite path.

```sh
python3 -IB scripts/check-graphify-release.py --cache "$GRAPH_CACHE" \
  --database "$WRITER_DB" --since "$WRITER_STARTED_UTC"
```

The report counts completed coding turns once even in multi-repository
workspaces. The delivery breakdown counts repository records. On old writers,
unobserved delivery is unknown. Wait for the initial sweep. Reconcile missing,
empty and excluded checkouts separately. Require the adapter match, verify
fresh populated graphs without recurring evictions, and reconcile completed
turn IDs with the counters. Verify actual inline rows and direct query results
on an ordinary eligible turn. Check the repository settings on the same host.
An inline row confirms delivery only. Use observed matching inputs to assess
savings. Do not infer throughput on another host or claim savings from bytes.

## Verification before rollout

Run the Python fixtures in `crates/executors/src/graphify` with the locked wheels
using `python -B -m unittest -v test_worker`. Check current code in the candidate
backend, verify a synthetic initial request, follow-up, review and goal, then check
the settings card on each host. Confirm an unavailable worker still allows normal
delivery. Use isolated fixtures with separate authorization for real provider
tests. Validate the live source composition and fallback before promotion.
The external managing agent owns the restart.
