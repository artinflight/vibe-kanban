# Task scheduling

Choose **Schedule workspace** in the composer, enable **Wait for available
Codex usage**, enter a whole percentage from 0 to 99 and optionally choose an
earliest start. Wait for **Scheduled · Background** before closing Vibe. Keep
the host, frontend service, Vibe API and CodexUsage running. Alerts and the
workspace link appear in the original browser when you return. Cancel pending
jobs there before clearing site data. Clearing browser data does not cancel work.

Open each browser profile with old usage schedules once. Under the legacy Web
Lock, Vibe disarms pending browser launches, copies the original requests and
IDs to a separate outbox, then sends them with the last consumed reading. Lost
acknowledgements retry the same immutable registration. Started, uncertain and
already claimed browser rows never migrate. Time-only starts and reminders
still run in the browser and catch up on reopen.

The Green frontend checks every ten seconds while eligible work is pending.
A current observation from the bound account must exceed the threshold in
every reported window. The worker checks gateway health before atomically
claiming one job and consuming the reading across all browser profiles.
The original workspace request goes through the existing workspace start
API with the schedule UUID as the idempotency key. This retains prompts,
repositories, attachments, issue links, model, tier, reasoning, routing and
Vibe's ordinary capacity and approval controls. Workspace creation can leave
the first turn queued. Uncertain starts and interrupted claims require review.
Check Workspaces before scheduling again.

## Frontend service installation

Use Node 24 with built-in SQLite. Copy both modules from scripts/deployment
alongside the existing frontend static server. Set VK_USAGE_SCHEDULE_DB to a
stable private file under a mode 0700 directory on the mounted SSD outside
the release, web root and Vibe database. Preserve this file across updates.
Use one worker on the serving Green frontend. In the static entrypoint import
the scheduler, route the exact path before static fallback and initialize the
worker only after the server has bound its port.

```js
import { startUsageScheduler } from './vk-usage-scheduler.mjs';
let schedule;
const server = createServer(async (req, res) => {
  if (req.url === '/_vk/usage-schedules') return await schedule(req, res);
  if (req.url === '/_vk/schedule-usage') return await serveScheduleUsage(req, res);
  // Preserve existing frontend routes here.
});
server.listen(port, host, () => {
  schedule = startUsageScheduler(process.env.VK_USAGE_SCHEDULE_DB);
});
```

Use the existing HTTPS ingress at vibe.local. The POST handler accepts
same-origin requests only, identifies a schedule by its random UUID and
returns status and workspace ID only. The usage route reads the fixed
CodexUsage loopback endpoint. Legacy clients receive no actionable reading
after activation. Save, status and cancel never forward client headers.
Cancellation and successful creation erase the server request. Uncertain
requests remain private for review. Never restore or replay an older queue
over current receipts. For frontend rollback retain the active queue file,
the scheduler modules and their routes so acknowledged work stays owned.

Run `node scripts/deployment/vk-usage-scheduler.test.mjs` with fake workspace
calls. Follow the frontend preservation and paired publication checks in
VK_WORKFLOW.md. Only the frontend static service requires a restart.

## Green deployment on 2026-12-29

The live frontend release at 02:05 UTC includes b3dce9d55 over the WakeWatch
display snapshot with the updated composer helper. The serving release and
verification receipts are in
`/mnt/vk-storage/vk-task-scheduling-6af5/autonomous-v4`. The queue lives at
`/mnt/vk-storage/vk-usage-schedules/queue.sqlite`. Preserve the scheduler
route, timer, environment setting and this private file on future frontend
updates. A browser with previously saved usage jobs must reload once to upload
them. Wait for **Scheduled · Background**. Never recreate a job to migrate it.

Both switches restarted only vk-frontend-static.service. Backend PID 1482340,
the protected reader and database identity stayed unchanged. The final
reader accepts bounded mobile control reports up to 1 MiB. A real report
exceeded the previous 64 KiB limit. Chromium verified fresh usage and the
status route. Desktop and phone checks covered reminders, selected settings,
cancellation, legacy migration, closed tabs and single dispatch. The workspace
API was intercepted during these tests. No real agent run was requested.
Desktop B readback verified the paired assets and subsequent reader update.

## Preserve scheduler state and owner admission on the next deployment

Carry both scheduler modules, the two frontend routes above and the effective
`VK_USAGE_SCHEDULE_DB` setting into the candidate and rollback packages.
Point both releases at the existing private queue. Inventory it read-only and
include it in the approved current-data backup. Keep existing pending requests,
watermarks and terminal receipts. If a dispatch is still in flight, wait for its
outcome before stopping the serving scheduler. Leave the incumbent in place until
the approved switch and keep a single scheduling owner. A failed cutover uses
the current queue and never replays a claim or restores a stale copy over it.

While the overnight reserve is installed, carry this setting into the
frontend service before its next approved start:

```ini
[Service]
Environment="VK_USAGE_SCHEDULE_ADMISSION_HELPER=/mnt/vk-storage/cu-reserve-20261229/reserve.py"
```

Keep the wrapped Codex executable and the reserve owner's existing state file
and timer with the approved deployment. The frontend worker runs the helper's
`admit` command before it claims a job. New workspaces have no priority
exemption. Only an explicit allow response proceeds. A hold or failed check
leaves the original UUID, request and usage reading unclaimed. The native
wrapper enforces the same policy again before spawning Codex, including after
a quota reset. Only the guard owner's release applies. Staging this code requires no live
launches, reserve changes or service restarts.
