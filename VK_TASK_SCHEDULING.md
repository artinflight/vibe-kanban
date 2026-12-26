# Browser task scheduling

Vibe stores reminders and workspace schedules in the current browser. Keep
Vibe open to receive alerts and start eligible workspaces. The browser checks
overdue entries when you return. Workspace starts use the existing Vibe API and
retain the selected model, service tier and reasoning strength.

Codex workspace schedules can require a fresh reading strictly above a selected
percentage. An optional earliest start handles a schedule with both conditions.
When CodexUsage reports a weekly and a short window, both must qualify. The
browser binds the saved schedule to the observed account, holds stale or
mismatched readings, and claims at most one launch per reading across its tabs.
Date-only schedules and quota schedules use separate storage keys so earlier
frontend versions in open tabs continue to process date-only schedules safely.

For the local frontend static service, import
`serveScheduleUsage` from `scripts/deployment/vk-frontend-codex-usage.mjs` and
route the exact path `/_vk/schedule-usage` to it before the static-file
fallback. The handler makes a read-only loopback request to CodexUsage and
returns only the account fingerprint, freshness, and available percentage.
Deploy the frontend assets and restart only the frontend static service. The
Vibe backend continues to serve existing workspace and issue APIs.
