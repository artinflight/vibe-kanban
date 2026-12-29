# Graphify in Vibe

This is a source integration for the external release owner. It does not change the
running backend, the public frontend, provider profiles, worker admission or the
production database. Review and qualify it on the release composition before use.
The existing deployment runbook, source preservation gate and restart protocol apply.

## How it works

The local deployment schedules registered repositories and existing unarchived
worktrees five seconds after background services start and every 15 minutes
thereafter. Launch and completion of coding actions prioritize the actual workspace
checkouts. A single writer coalesces duplicate pending requests. Three concurrent
readers can prefetch context or answer status requests. Launch never waits for a
scan, installation or query. QA mocks, scripts and exact fixed launches are excluded.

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
selector routes status to the selected host. Never send dirty files, graphs or
credentials to another worker to warm its cache. A coding agent launched through
the host executor uses the same mechanism on MCP, Desktop or Laptop. Separate
maintenance converters and externally invoked shells do not run that executor.
The history conversion worker queue is not a general coding agent transport.

Only Git-listed regular source files that pass Graphify's ignore and sensitive-file
checks participate. Content and relative paths identify snapshots within a
repository. Identical worktrees share data. Changes to the set of source paths
invalidate import resolution. Edits use Graphify's content cache. The worker
checks inventory again after extraction and lookup, and suppresses mismatches.
A query during an edit can return no rows. Inline rows are launch-time hints.
Agents should check current files and query again after changes. Graphify's AST
coverage varies by language. The worker does not perform semantic document extraction.

Each source file is limited to 2 MiB. A scan over 30,000 eligible files or 160 MiB
of eligible code is deferred. The worker checks for 3 GiB free disk, runs a
single parser, and limits Linux address space and CPU time. Twelve recent snapshots
per repository are retained. The graph database and parse cache are disposable
derived data. Do not put them in the attachment, database or source directories.

## Evaluation

Open Settings → Repositories and select the machine and repository. The card reads
`GET /api/repos/{repo_id}/graphify` through the existing machine client. It reports
last scan state, indexed source coverage, nodes, edges, recorded lookups and
execution aggregates. No graph contents or prompts are returned by this route.

Compare the same model and comparable tasks over the 30-day window. Inline rows
mean the launcher supplied graph context. Other runs may still make explicit
queries. Read-only sandboxes can query without recording a lookup. The input count
includes cached input. Missing telemetry stays unknown. A multi-repo execution is
represented in each participating repository, so totals cannot be added across
repositories. The figures are observational. To measure attributable savings,
compare matched isolated runs using the same revision, model, reasoning settings,
task and acceptance criteria with and without graph context. Subtract the measured
graph-run input from the measured baseline, including context and query outputs.
Do not equate indexed bytes with avoided tokens or replay production conversations.

## Verification before rollout

Run the Python fixtures in `crates/executors/src/graphify` with the locked wheels
using `python -B -m unittest -v test_worker`. Check current code in the candidate
backend, verify a synthetic initial request, follow-up, review and goal, then check
the settings card on each host. Confirm an unavailable worker still allows normal
delivery. Use isolated fixtures with separate authorization for real provider
tests. Validate the live source composition and fallback before promotion.
The external managing agent owns the restart.
