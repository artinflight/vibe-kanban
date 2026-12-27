# Codex context in Green

On 19 December 2026 at 11:41:12 UTC Green loaded six updated Codex profiles
and a smaller shared guide. The current writer stayed on PID 171709, binary
SHA256 `2afe331a77288938367f6b27728dc03a3f9fe7cb9090c4543e0db6896b1f15f3`.
This was a configuration change. Older release manifests describe their own
binaries. No backend swap, frontend release or database migration was involved.

## How delivery works

Codex chat starts and follow-ups use `spawn_agent_with_prompt` in
`crates/executors/src/executors/codex/slash_commands.rs`.
`AppendPrompt::combine_prompt` concatenates text to **every** ordinary prompt.
Those additions enter native user history and can be quoted in approval reviews.
Changing resume response size alone leaves that input intact.

The three ordinary variants now have a null append field. Their three DIRECT
counterparts keep the direct-work instruction on every message. The Android
and iOS entries use the existing, newer Codex-home guidance. The worker
route is preserved from the old profile. Other providers retain their own
settings. This approach also reaches agent paths that load native instructions
without constructing a Vibe chat prompt, including automatic reviews.
No message matching, trimming, transcript rewrite, input replay, permission
change or new lifecycle hook runs during execution.

The shared `$CODEX_HOME/AGENTS.md` now gives mandatory triggers for 12 files in
`$CODEX_HOME/vibe-guides/`. Storage and branch rules stay inline. Repository
instructions remain independent. Native Codex 0.177.4 picked up changed global
instructions on resume and during live execution. An unchanged resume did not
append another copy. A changed developer instruction alone failed this probe.
Changes apply when Codex next reads its instructions. Previously appended
messages remain, even across some compactions. Never edit rollouts to clear them.

## Maintenance and recovery

1. For a new shared capability add a short, explicit trigger and the matching
   backticked Markdown filename to the live index. Put detailed instructions
   in the topic file. Keep essential safety requirements visible. Check the
   current file first and preserve other owners' edits. Reserve profile append
   text for deliberate per-message behavior. Do not rerun legacy installers
   that append worker or device instructions across profiles.
2. After any topic edit, run the audit below. It reports the replacement
   revision comment if the topic digest changed. Replace only that comment,
   then recheck. This makes a guide-only edit visible to a resumed thread.
   Group related edits since an index change can bring in the project guide
   again. Keep old paths available to conversations already in progress.
3. Audit full effective profiles after profile edits and as part of release
   preparation. Obtain `data.content` from the existing GET /api/profiles,
   decoded as JSON. Keep snapshots private. The file on disk can be a subset.
   The checker reports known legacy headings on any variant without deleting
   anything. Review intentional matches. CI also checks for new per-message
   defaults. There is no daemon overriding operator preferences.

```sh
python3 -B scripts/deployment/codex_context.py "$EFFECTIVE_PROFILES" --home "$CODEX_HOME"
python3 -B -m unittest discover -s scripts/deployment -p test_codex_context.py -v
```

`prepare` is a pure, one-time migration for the reviewed original digests.
It returns the complete updated profiles, index and guide contents. It refuses
changed instructions on the six targets and preserves unrelated variants. Never use
the original template to overwrite a later live index. Private qualification
and recovery material lives under the mounted SSD in
`vk-context-5716-20261219`. Keep it out of Git. The original six settings,
original index and verified replacements are in the before and after snapshots
and the candidate directory. The one-shot installer has been consumed.

For recovery, first check for active pinned grants or provider handoffs,
changes to shared instructions and concurrent profile writers. Reconcile
any differences. Restore only affected fields against a fresh full effective
object through the supported PUT /api/profiles. Recheck immediate preconditions
since PUT has no compare-and-swap. Read back runtime, public and persisted
settings before continuing or retrying an uncertain write. Restore the
corresponding index atomically after the worker guidance is available in the
profiles. Keep topic files for readers using the new index. Never replace
other preferences, the conversation store, pending inputs or the database.
An old profile-bound authorization must be revalidated by its original owner.

## Evidence and limits

The five complete UTC days from 14 through 18 December included 609 exact
ordinary suffix matches across 64 threads. Tokenizing the 2,441-character
block by itself gives 558 tokens. Automatic approval inputs also contained
12,133 complete Android paragraphs, 12,060 worker paragraphs and 7,976 iOS
paragraphs. Counting them separately gives an estimated 5.88 million text
tokens in recorded review inputs. Those are overlapping content counts,
including history quotes. They cannot be interpreted as billed tokens.
The global guide appeared in 715 review and 93 ordinary context entries.
Of 63.2 million ordinary tool text characters, 0.10% repeated an earlier
output exactly within a thread. Generic tool deduplication risks hiding
state changes. Request smaller outputs where the task permits.

Native telemetry for 45,172 distinct response IDs reported 5,427,447,624
input tokens with 5,308,949,416 cached. No isolated allowance measurement
was taken. There is no claim of a fixed credit reduction, longer measured
time to compaction or improved task scores.

The controlled test used the installed native 0.177.4 binary, a disposable home
and the December 1 causal study's restricted loopback Responses fixture.
It used synthetic replies, no account credentials and a fresh app-server
process per follow-up. It verified message roles and content after accounting
for the intended substitutions, plus model settings and tools. Values below
sum tiktoken 0.14.0 o200k_base counts of individual message text fields in
captured outgoing requests. They exclude framing, tool schemas and fixed
request instructions. Synthetic usage counters were ignored.

| 20 turns with this repository guide | First request | Last request | Total text tokens |
| --- | ---: | ---: | ---: |
| Original | 12,853 | 23,582 | 364,386 |
| New thread | 10,293 | 10,439 | 207,356 |
| Switched after turn two | 12,853 | 17,252 | 335,667 |

The updated thread's third request added 3,139 tokens versus control because
the project guide arrived again. Its requests were smaller from turn 9 and
its cumulative cost broke even on turn 15. Without a project guide, cumulative
break-even was turn 5. Large or frequently edited guides can extend this delay.
Two identical intentional user quotes survived, the direct override remained,
a revision arrived once, a fork retained it and synthetic compaction restored
one current index through another resume.

The HTTPS response, cache and saved configuration matched after the single
profile PUT. Full comparison found no other preference changes. At 11:47:43 UTC,
native messages and subsequent usage confirmed the current index once in
each of five existing conversations, one new conversation and seven new
review threads. Two existing conversations had an exact old suffix before
the switch and continued with no such suffix. The new ordinary input also
had none. Some new reviews still quoted historical text.
No paid test, new worker, scheduled run or device operation was launched.
Native telemetry is observational. Distinct tasks and cache states preclude
an allowance comparison. Future native upgrades should repeat the synthetic
request checks, including guide revisions, compaction, forks and intentional
repetition. The private SSD directory retains the fixture drivers, per-turn
aggregate results, profile readback and checks.


## Local checks

The deployment recovery workflow selection ran 165 tests. All eight new
checks and 135 other tests passed. The 22 skipped cases require sealed host
manifests, native controls or private Nightly profiles and modules.
`pnpm run format`, `pnpm run ops:check`, the live audit and diff checks passed.
No Rust or frontend application source changed. Full Rust, type, lint and
hosted PR suites were not run. The self-contained evidence report passed
phone and desktop layout checks at all 20 chart positions. The workspace
attachment helper verified the published bytes.

To reproduce the controlled measurements on this host, use the private
`vk-context-5716-20261219` directory on the mounted SSD. The restricted
drivers expect ROOT set to this repository, STUDY to the December 1 causal
test directory and BIN to the qualified native binary (SHA256 starts with
`3a06dba71dee`). Use a fresh output name with each run. The drivers reject
changed runtime or fixture hashes. Keep Python assertions enabled.

```sh
bash ab.sh NEW_SHORT_RUN compare
bash long.sh NEW_REPO_RUN compare
bash ab.sh NEW_REVISION_RUN verify
bash compact.sh NEW_COMPACTION_RUN compact
```

The synthetic fixture logs and tables stay private. The read-only aggregate
scans in the same directory record the date filters, role separation and
response-ID accounting. Historical scans can change as rollouts are archived.
Do not launch provider jobs to reproduce these offline checks.

## Follow-up on oversized tool results

On 19 December at 12:00:33 UTC the live index gained 58 tokens of guidance
on targeted queries and reading saved logs. The index now measures 1,139
standalone o200k_base tokens. The earlier 20-turn comparison used the
1,081-token version. This second index update can also cause a one-time
refresh of project instructions. The six profile settings remain in place.

The initial review of entire tool results had missed repeated lines inside
different responses. In the 14–18 December ordinary sample, 10,067,912
of 49,877,992 characters in trimmed lines at least 48 characters long
matched a line in a prior result from the same rollout. The in-memory
fingerprint set was cleared above 100,000 entries. This is a diagnostic,
not evidence that those lines can all be removed.

Green agents can use the installed `/home/mcp/.local/bin/vk-output` from
`scripts/deployment/vk_output.py` on existing non-sensitive text logs.
It reads a snapshot up to the observed file length. The preview shows
numbered head, tail and selected diagnostic lines, omissions and clipping.
Use `--match 'literal'` to add a search term. Pass the returned `--since`
cursor for an append-only update. It verifies the previous complete prefix
by SHA256 before skipping it. It rechecks an unfinished line. A changed
prefix or shorter log requires a fresh inspection. This saves model context
while still reading the prior bytes locally.

Keep the command's actual exit status and inspect original ranges for
critical diagnostics, including errors outside the preview. A successful
preview says nothing about the logged command's success. Do not pipe
commands through a truncating filter or retain sensitive payloads to
use this feature. Direct reads remain available. No hook modifies tool
results, history, approvals or the operator's choice of limits.

In a controlled loopback test, a synthetic failure was inserted into a
170-line recovery log. The native tool-result text was 5,939 tokens in
full and 278 in preview. Both included the middle error and final failed
status. Other message content matched after accounting for the new guide,
and the tool definition and model settings matched. The reduction is
specific to this example. Adoption, extra follow-up reads and the 58-token
instruction overhead determine the actual net effect.

For rollback, reconcile intervening edits and remove only the new guidance
paragraph. Keep the helper available to older readers. The pre-change and
installed copies, native test driver, browser checks and aggregate evidence
are in the original SSD evidence directory under `followup/`. No VK
restart, new agent or live provider test was used.

## Seven-day production observation

The user timer `vk-context-5716.timer` runs the matching one-shot service
at 00:20 UTC on 21–27 December 2026 only. Green's existing telemetry
supplies the data. The service is unprivileged, limited to local Unix
sockets, 35% CPU and 768 MiB of memory. It requires mounted SSD storage.
It sends no messages and launches no model. The December 19 report is a
static snapshot. The final local comparison is due after the last run.

For status and readback on MCP use the following commands.

```sh
systemctl --user show vk-context-5716.timer -p ActiveState,NextElapseUSecRealtime
systemctl --user show vk-context-5716.service -p Result,ExecMainStatus
cd /mnt/vk-storage/vk-context-5716-20261219/followup
cat metrics/comparison.md
```

The deployed units, held in the user systemd directory, are also recorded
in that private directory. It contains the pinned measurement code under
`monitor/`. The parent directory holds tiktoken 0.14.0 and the verified
o200k_base cache. Preserve these inputs and the native and credit sources.
If a day was missed, starting only `vk-context-5716.service` rechecks all
closed missing days in the finite windows and refreshes the comparison.
It reuses existing immutable day receipts. Check schema, storage and source
coverage first on failure. To retire the schedule use
`systemctl --user disable --now vk-context-5716.timer`. Preserve receipts.
Use the artifact helper when delivering a subsequent report.

- Baseline days are December 12–18 UTC. Observation days are December 20–26
  UTC. Partial comparisons match the same weekdays. The rollout day is
  excluded. The baseline had 34,071 ordinary model requests, 996 turn
  contexts, 148 compactions and 33,025 nonempty tool text results.
  The 858 results above 4,000 tokens represented 24.4% of tool text.
- The collector reads native session files including resumed older threads.
  It separates ordinary, review and other sources, counts compacted records
  and deduplicates usage by response ID within each scan. Tool tokens
  exclude images. A suffix or preview match can include quoted text.
  Dates rely on UTC events and accessible rollout files. One unreadable
  undated historical record was flagged and excluded. Unreadable records
  bearing a study date stop the collection for that window.
- Only daily aggregate counts are persisted. The credit source is opened
  read-only. Skip adjacent samples across account changes, resets, gaps
  above two minutes and backwards or invalid readings. Mixed accounts
  refuse the comparison. The baseline recorded 171 percentage points of
  cumulative weekly movement across account cycles with 92.94% coverage.
  No credit decreases were seen during covered intervals. These values
  include other clients. Workload, holidays, model mix, caching and sample
  coverage limit causal interpretation. No allowance savings are claimed.

Verification included an independent service-limited repeat of December 18,
which matched all daily counts. The five overlapping days matched the
previous 45,172 response IDs by count, input tokens and cached tokens.
The recovery suite passed 155 tests including all 12 new tests. Another
22 required private deployment fixtures and were skipped. Formatting,
ops checks and phone and desktop report charts passed. Software deployment
and PR baselines remain outside this configuration-only rollout.

## One WakeWatch analysis

On December 19 the operator requested one follow-up in session
`6b0d6eba-7cb6-4d74-add4-58bd654d0c02` to analyze the final results and
recommend next steps. The collector remains independent. The existing
`resource-guard.timer` checks for completion through its service drop-in
`zz-vk-context-5716.conf`. The last collection starts at 00:20 UTC on
December 27. A calendar date alone cannot trigger the analysis.

The installed copy of `scripts/deployment/codex_context_wake.py` checks
the successful collector invocation, both output timestamps, 14 daily
receipts, aggregate counts and matching Markdown. It records the SHA-256
of the JSON bytes, a NUL byte and the Markdown bytes in that order.
WakeWatch uses its existing connector and incident ledger implementation
with a private store for this target. A busy session, pending input,
changed executor settings, missing or low allowance readings and ordinary
admission holds can delay delivery. The request authorizes analysis only.

On MCP, check this source from the private follow-up directory above.

```sh
systemctl --user show resource-guard.timer -p ActiveState,LastTriggerUSec
cat wakewatch/state/latest.json
```

The first normal tick wrote `waiting_for_final` with zero attempts. The
early check skips further writes before December 27. If delivery is held,
check the collector status, timestamps, pinned files and owner activity.
Preserve `wakewatch/state/` including the ledger and connector receipts.
Reconcile queued or uncertain attempts in the original session. Never
replay an ambiguous delivery. Terminal state stops further attempts.
To retire the source after reconciling receipts, move only
`~/.config/systemd/user/resource-guard.service.d/zz-vk-context-5716.conf`
outside that directory and run `systemctl --user daemon-reload`. Leave
the shared timer and other owners in place.

The recovery suite passed 160 tests with 22 host-specific skips. A
fixture using the real baseline and simulated observation days passed
the completion check. Separate isolated tests used WakeWatch's actual
ledger and a simulated connector. Busy and low-allowance cases held.
Accepted, queued and lost replies each produced one attempt across
repeated checks. No live prompt was sent during setup. Delivery and
analysis still depend on the final collection.
