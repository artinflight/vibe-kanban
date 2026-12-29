# Composer capacity for the next approved release

This change is inactive by default. Keep the eight conversation slots,
in-process delegate accounting, original worker reserve, disable switches
and existing queue owners. Do not drain or replay queued work for testing.
The separate slot costs at most one extra app-server and one concurrent
sample. Third-party billing is unconfirmed.

## Activation

Use the coordinated backend release procedure in
[the restart protocol](VK_BACKEND_RESTART_PROTOCOL.md). Keep the deployed
composer route, frontend supervisor, paired helper, cancellation on
superseding turns and existing private stores. This change covers admission
and the monitor only. It does not install the composer UI or its supervisor.

Only on an approved build with systemd enabled and
`VK_CODEX_MAX_ACTIVE_EXECUTIONS=8`, set `VK_CODEX_MAX_ACTIVE_PREDICTIONS=1`
on the backend. Verify the live writer and its direct loopback GET to
`/api/health` return 200 and `X-VK-Composer-Capacity: 1`. The paired monitor
requires both the writer setting and the capability at saturation. Missing
evidence keeps shared admission. Never supply this header through a proxy.

Only the exact fixed unit `vk-exec-codex-composer.service` has a separate
budget. Leave its resource limits and visibility in place. External queue
guards such as Dot may still conservatively count all units before dispatch.

## Acceptance and fallback

In an isolated release rehearsal verify the following before activation.

- Eight conversations can coexist with one sample. A ninth conversation
  and second sampler must wait. Include in-process delegates in the limit.
- Missing authorization holds the waiting row. After admission, repeated
  reads share one result. A newer turn cancels stale work. Confirm draft,
  paused goal, history, queue and ordinary send behavior.
- Recheck the actual monitor path and helper hash. Test rollback and
  check CPU, memory and provider usage at saturation.

To return to shared admission, let the sampler finish and remove the
opt-in during an approved writer deployment. Verify the header is absent.
Preserve both queues, diagnostics and the prediction store.

## Paired worker for the scheduled restart

Use the writer from PR #315 or a release that retains its executor
accounting and health handler. Include the paired
`scripts/deployment/composer_sample.py` from the same staging tree in
the static frontend service. The older live monitor lacks the writer
worker's allowance checks. Compare the source and installed helper hashes
and verify the supervisor has actually loaded the new monitor. Preserve
the enabled preference, both SQLite stores, the original queue and
the existing browser assets. Do not install a second host listener,
change Laptop admission or move threads between machines.

With the writer opt-in and direct capability, the same fixed systemd
unit accepts one pair of Vibe IDs at a time over a private pipe. It
checks the owner, latest turn, saved model, goal and permissions again.
Reuse requires a confirmed unsubscribe and matching thread closure.
A newer execution cancels a pending sample. The worker retires after
five idle minutes, an hour of service, or a change of release or config.
These deadlines never expire a stored suggestion.

Before claiming, require a fresh included allowance above the configured
owner reserve and affirmative ordinary-use permission from Codex. An
unknown decision keeps the row waiting. Preserve account and overnight
stops. Never buy credits, reset limits or change providers. The reserve
applies to interactive suggestions independently of the weekly pacing
target for scheduled background jobs. Third-party allowance treatment
is still unconfirmed.

Run `python3 -B -m unittest discover -s scripts/deployment -p 'test_composer*.py'`
in the staging checkout. After release, observe a natural completion at
eight occupied slots. Correlate `dedicated_admitted`, `stored`, `lookup_hit`
and `visible` for the same reply with eight conversations and one fixed
unit. A hold, abstention or fixture result does not establish live delivery.
`waiting_budget` precedes a claim when usage permission is missing.
`waiting_capacity` indicates unavailable admission. Keep queued work
intact during the restart and never manufacture load with extra turns.
