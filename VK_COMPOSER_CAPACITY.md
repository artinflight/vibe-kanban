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
