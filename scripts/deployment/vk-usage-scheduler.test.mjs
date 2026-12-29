import { mkdirSync, rmSync, writeFileSync } from "node:fs";
import { resolve } from "node:path";
import test from "node:test";
import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { DatabaseSync } from "node:sqlite";
import { Readable } from "node:stream";
import {
  openScheduler,
  reserveAdmission,
  serveUsageScheduler,
} from "./vk-usage-scheduler.mjs";
import {
  quotaObservation,
  readObservation,
} from "./vk-frontend-codex-usage.mjs";

const account = "a".repeat(64);
const workspace = { id: randomUUID(), task_id: null };
function job() {
  return {
    action: "save",
    id: randomUUID(),
    threshold: 80,
    account,
    dueAt: 0,
    lastUsed: 0,
    request: {
      name: "saved",
      prompt: "  first turn\n\nexact text  ",
      attachment_ids: [randomUUID()],
      repos: [{ repo_id: randomUUID(), target_branch: "staging" }],
      executor_config: {
        executor: "CODEX",
        model_id: "gpt-6.2-sol-fast",
        reasoning_id: "high",
        variant: "DEFAULT",
        routing: { mode: "manual" },
      },
      linked_issue: { remote_project_id: randomUUID(), issue_id: randomUUID() },
    },
  };
}
const reading = () => ({
  account,
  observedAt: Date.now() - 1000,
  expiresAt: Date.now() + 45000,
  remainingPercent: 81,
});
const status = (scheduler, row) =>
  scheduler.handle({ id: row.id, action: "status" });
const cancel = (scheduler, row) =>
  scheduler.handle({ id: row.id, action: "cancel" });

test("strict limits, account, time, freshness and migrated watermark must all qualify", async () => {
  const row = job();
  const now = Date.now();
  row.lastUsed = now - 2000;
  const starts = [];
  let observed;
  const scheduler = openScheduler(
    ":memory:",
    async () => observed,
    async (path, ...args) => {
      if (path !== "/health") starts.push([path, ...args]);
      return { workspace, launch: { state: "queued" } };
    },
  );
  const later = { ...job(), dueAt: now + 60000, threshold: 0 };
  assert.equal(scheduler.handle(later).state, "pending");
  assert.equal(scheduler.handle(row).state, "pending");
  for (const override of [
    { account: "b".repeat(64) },
    { remainingPercent: 80 },
    { remainingPercent: 0 },
    { observedAt: now - 60000 },
    { observedAt: now + 10000 },
    { expiresAt: now },
    { observedAt: row.lastUsed },
  ]) {
    observed = { ...reading(), ...override };
    await scheduler.tick();
    assert.equal(starts.length, 0);
  }
  observed = reading();
  await scheduler.tick();
  assert.deepEqual(starts, [
    ["/workspaces/start", row.request, row.id],
    [
      "/workspaces/" + workspace.id + "/links",
      {
        project_id: row.request.linked_issue.remote_project_id,
        issue_id: row.request.linked_issue.issue_id,
      },
    ],
  ]);
  assert.equal(status(scheduler, row).state, "started");
  assert.equal(status(scheduler, later).state, "pending");
  scheduler.close();
});

test("durable handoff, two workers, one launch per reading and no replay after restart", async (t) => {
  const file = randomUUID() + ".sqlite";
  const { unlinkSync } = await import("node:fs");
  t.after(() => unlinkSync(file));
  let observed = reading();
  const ids = [];
  const open = () =>
    openScheduler(
      file,
      async () => observed,
      async (path, request, id) => {
        if (path === "/workspaces/start") ids.push(id);
        return { workspace };
      },
    );
  const row = job(),
    next = job();
  const s = open();
  assert.equal(s.handle(row).state, "pending");
  assert.equal(s.handle(row).state, "pending");
  assert.equal(s.handle({ ...row, threshold: 20 }), null);
  s.handle(next);
  s.close();
  const first = open(),
    second = open();
  await Promise.all([first.tick(), second.tick(), first.tick()]);
  first.close();
  second.close();
  const restarted = open();
  await restarted.tick();
  assert.deepEqual(ids, [row.id]);
  assert.equal(restarted.handle(row).state, "started");
  observed.observedAt++;
  await restarted.tick();
  assert.deepEqual(ids, [row.id, next.id]);
  assert.equal(cancel(restarted, row).state, "started");
  restarted.close();
});

test("cancel beats a delayed save and pending work, never a claim", async () => {
  const row = job(),
    other = job(),
    active = job();
  const ids = [];
  let claimed;
  const s = openScheduler(":memory:", reading, async (path, request, id) => {
    if (path === "/workspaces/start") {
      ids.push(id);
      claimed = cancel(s, active).state;
      throw Error("response lost");
    }
  });
  assert.equal(cancel(s, row).state, "cancelled");
  assert.equal(s.handle(row).state, "cancelled");
  s.handle(other);
  assert.equal(cancel(s, other).state, "cancelled");
  s.handle(active);
  await s.tick();
  await s.tick();
  assert.equal(claimed, "dispatching");
  assert.deepEqual(ids, [active.id]);
  assert.equal(status(s, active).state, "review");
  assert.equal(s.handle(active).state, "review");
  s.close();
});

test("a failed health probe leaves the exact request pending", async () => {
  const row = job();
  const s = openScheduler(":memory:", reading, async () => {
    throw Error("offline");
  });
  s.handle(row);
  await assert.rejects(s.tick(), /offline/);
  assert.equal(status(s, row).state, "pending");
  s.close();
});

test("an interrupted claim retains the prompt for review and consumes its reading", async (t) => {
  const file = randomUUID() + ".sqlite";
  const { unlinkSync } = await import("node:fs");
  t.after(() => unlinkSync(file));
  const row = job();
  const s = openScheduler(file);
  s.handle(row);
  s.close();
  const db = new DatabaseSync(file);
  db.prepare("UPDATE jobs SET state='dispatching',claimed_at=1").run();
  const starts = [];
  const reopened = openScheduler(file, reading, async (path) =>
    starts.push(path),
  );
  await reopened.tick();
  assert.equal(status(reopened, row).state, "review");
  assert.deepEqual(
    JSON.parse(db.prepare("SELECT request FROM jobs").get().request),
    row.request,
  );
  assert.deepEqual(starts, []);
  db.close();
  reopened.close();
});

test("tightest reported usage window wins, invalid reports hold", () => {
  const limit = {
    windowMinutes: 10080,
    usedPercent: 5,
    resetsAt: new Date(Date.now() + 50000).toISOString(),
  };
  const view = {
    fresh: true,
    cycle: account + ":1",
    checkedAt: new Date().toISOString(),
    weekly: limit,
    shortWindowStatus: "reported",
    shortWindow: { ...limit, windowMinutes: 300, usedPercent: 25 },
  };
  assert.equal(quotaObservation(view).remainingPercent, 75);
  assert.equal(quotaObservation({ ...view, shortWindow: null }), null);
  assert.equal(quotaObservation({ ...view, fresh: false }), null);
});

test("only same-origin Green POSTs can submit valid Codex jobs, no prompts returned", async () => {
  const s = openScheduler(":memory:");
  const row = job();
  const send = async (body, headers = {}) => {
    const text = JSON.stringify(body);
    const req = Object.assign(Readable.from([Buffer.from(text)]), {
      method: "POST",
      socket: { remoteAddress: "127.0.0.1" },
      headers: {
        host: "vibe.local",
        origin: "https://vibe.local",
        "x-forwarded-proto": "https",
        "sec-fetch-site": "same-origin",
        "content-type": "application/json",
        "x-vk-scheduler": "1",
        "content-length": String(Buffer.byteLength(text)),
        ...headers,
      },
    });
    const res = {
      setHeader() {},
      writeHead(code) {
        this.code = code;
        return this;
      },
      end(data) {
        this.body = data;
      },
    };
    await serveUsageScheduler(req, res, s);
    return res;
  };
  assert.equal(
    (await send(row, { origin: "https://elsewhere.local" })).code,
    403,
  );
  assert.equal((await send(row, { "x-vk-scheduler": "" })).code, 403);
  assert.equal((await send(row, { "content-length": 3000000 })).code, 413);
  assert.equal((await send({ ...row, threshold: 100 })).code, 409);
  assert.equal(
    (
      await send({
        ...row,
        request: { ...row.request, executor_config: { executor: "OTHER" } },
      })
    ).code,
    409,
  );
  const res = await send(row);
  assert.equal(res.code, 200);
  assert.deepEqual(JSON.parse(res.body), {
    state: "pending",
    workspaceId: null,
  });
  s.close();
});

test("the bounded reader accepts control telemetry over 64 KiB and returns only quota", async (t) => {
  const view = {
    fresh: true,
    cycle: account + ":1",
    checkedAt: new Date().toISOString(),
    weekly: {
      windowMinutes: 10080,
      usedPercent: 12,
      resetsAt: new Date(Date.now() + 120000).toISOString(),
    },
    shortWindowStatus: "not_reported",
    telemetry: "x".repeat(90 * 1024),
  };
  t.mock.method(globalThis, "fetch", async () => Response.json(view));
  assert.deepEqual(await readObservation(), quotaObservation(view));
  view.telemetry = "x".repeat(1024 * 1024);
  assert.equal(await readObservation(), null);
});

test("the owner hold survives quota rollover and leaves the exact queued request unclaimed", async (t) => {
  const dir = resolve("reserve-test-" + randomUUID());
  mkdirSync(dir, { mode: 0o700 });
  t.after(() => rmSync(dir, { recursive: true }));
  const helper = resolve(dir, "admission.py");
  const policy = resolve(dir, "release");
  const dbFile = resolve(dir, "queue.sqlite");
  const row = { ...job(), threshold: 5 };
  let observation = { ...reading(), remainingPercent: 10 };
  const starts = [];
  const call = async (path, request, id) => {
    if (path === "/workspaces/start") starts.push({ request, id });
    return { workspace };
  };
  const open = () =>
    openScheduler(
      dbFile,
      async () => observation,
      call,
      reserveAdmission(helper),
    );
  const first = open();
  assert.equal(first.handle(row).state, "pending");
  // A missing or unavailable guard is a hold.
  await first.tick();
  assert.equal(status(first, row).state, "pending");
  writeFileSync(
    helper,
    `
import os, sys
from pathlib import Path
assert sys.argv[1:] == ['admit']
assert 'VK_WORKSPACE_ID' not in os.environ
assert 'VK_EXECUTION_PROCESS_ID' not in os.environ
if not Path(${JSON.stringify(policy)}).exists():
    raise SystemExit(75)
print('allow')
`,
  );
  await first.tick();
  assert.equal(status(first, row).state, "pending");
  first.close();
  const restarted = open();
  observation = { ...reading(), remainingPercent: 100 };
  await restarted.tick();
  assert.equal(status(restarted, row).state, "pending");
  assert.deepEqual(starts, []);
  writeFileSync(policy, "");
  await restarted.tick();
  await restarted.tick();
  assert.equal(status(restarted, row).state, "started");
  assert.deepEqual(starts, [{ request: row.request, id: row.id }]);
  restarted.close();
});
