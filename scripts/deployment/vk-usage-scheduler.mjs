import { execFile } from "node:child_process";
import { createHash } from "node:crypto";
import { isAbsolute } from "node:path";
import { DatabaseSync } from "node:sqlite";
import { promisify } from "node:util";
import { readObservation } from "./vk-frontend-codex-usage.mjs";

const uuid = /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/;
const maxBytes = 2 * 1024 * 1024;
const gateway = "http://127.0.0.1:4720/api";
const validId = (id) =>
  typeof id === "string" && uuid.test(id) && !/^0[-0]+$/.test(id);
const timestamp = (value) => Number.isSafeInteger(value) && value >= 0;

function validJob(job) {
  const { request, account, threshold, dueAt, lastUsed } = job;
  const issue = request?.linked_issue;
  return (
    typeof account === "string" &&
    /^[a-f0-9]{64}$/i.test(account) &&
    Number.isInteger(threshold) &&
    threshold >= 0 &&
    threshold < 100 &&
    timestamp(dueAt) &&
    timestamp(lastUsed) &&
    lastUsed <= Date.now() &&
    request?.executor_config?.executor === "CODEX" &&
    typeof request.prompt === "string" &&
    request.prompt.trim().length > 0 &&
    Array.isArray(request.repos) &&
    request.repos.length > 0 &&
    request.repos.every(
      (repo) =>
        validId(repo?.repo_id) &&
        typeof repo.target_branch === "string" &&
        repo.target_branch.length > 0,
    ) &&
    (issue == null ||
      (validId(issue.remote_project_id) && validId(issue.issue_id))) &&
    (request.attachment_ids == null ||
      (Array.isArray(request.attachment_ids) &&
        request.attachment_ids.every(validId)))
  );
}

async function api(path, data, key) {
  const response = await fetch(gateway + path, {
    method: data ? "POST" : "GET",
    headers: {
      "Content-Type": "application/json",
      ...(key && { "Idempotency-Key": key }),
    },
    body: data && JSON.stringify(data),
    redirect: "error",
    signal: AbortSignal.timeout(data ? 45_000 : 3_000),
  });
  if (!response.ok) throw new Error("Vibe unavailable");
  const result = await response.json();
  if (result.success !== true) throw new Error("Request rejected");
  return result.data;
}

const runFile = promisify(execFile);

// Use the same owner admission check as the native wrapper. A scheduled
// workspace has no existing identity and cannot inherit priority exemptions.
export function reserveAdmission(helper) {
  return async () => {
    if (!isAbsolute(helper)) return false;
    try {
      const { stdout } = await runFile(
        "/usr/bin/python3",
        ["-I", "-B", helper, "admit"],
        { env: {}, timeout: 9_000, maxBuffer: 1024, killSignal: "SIGKILL" },
      );
      return stdout === "allow\n";
    } catch {
      return false;
    }
  };
}

// Only this frontend's private SQLite file is opened here. Vibe owns workspace
// creation, launch receipts, routing, capacity admission and queued first turns.
export function openScheduler(
  file,
  read = readObservation,
  call = api,
  admit = async () => true,
) {
  const db = new DatabaseSync(file);
  db.exec(`
    PRAGMA busy_timeout=1500;
    PRAGMA synchronous=FULL;
    PRAGMA secure_delete=ON;
    CREATE TABLE IF NOT EXISTS jobs (
      id TEXT PRIMARY KEY, fingerprint TEXT, account TEXT, threshold INTEGER,
      due_at INTEGER, request TEXT, state TEXT NOT NULL, claimed_at INTEGER, workspace TEXT
    );
    CREATE INDEX IF NOT EXISTS ready ON jobs(state, due_at);
    CREATE TABLE IF NOT EXISTS readings (account TEXT PRIMARY KEY, used INTEGER NOT NULL);
  `);

  function transaction(fn) {
    db.exec("BEGIN IMMEDIATE");
    try {
      const result = fn();
      db.exec("COMMIT");
      return result;
    } catch (error) {
      db.exec("ROLLBACK");
      throw error;
    }
  }

  const consume = db.prepare(`INSERT INTO readings VALUES (?,?)
    ON CONFLICT(account) DO UPDATE SET used=max(used,excluded.used)`);
  function handle(job) {
    if (!validId(job?.id)) return null;
    const { id, action } = job;
    return transaction(() => {
      if (action === "save") {
        if (!validJob(job)) return null;
        const { account, threshold, dueAt, request, lastUsed } = job;
        const fingerprint = createHash("sha256")
          .update(JSON.stringify([account, threshold, dueAt, request]))
          .digest("hex");
        const old = db
          .prepare("SELECT fingerprint FROM jobs WHERE id=?")
          .get(id);
        if (old?.fingerprint && old.fingerprint !== fingerprint) return null;
        if (!old) {
          consume.run(account, lastUsed);
          db.prepare(
            `INSERT INTO jobs(id,fingerprint,account,threshold,due_at,request,state)
            VALUES (?,?,?,?,?,?,'pending')`,
          ).run(
            id,
            fingerprint,
            account,
            threshold,
            dueAt,
            JSON.stringify(request),
          );
        }
      } else if (action === "cancel") {
        // A lost save acknowledgement can race cancellation. Keep a tombstone
        // even when cancellation arrived first. A claim always wins once made.
        db.prepare(
          `INSERT INTO jobs(id,state) VALUES (?,'cancelled')
          ON CONFLICT(id) DO UPDATE SET state='cancelled',request=NULL
          WHERE state='pending'`,
        ).run(id);
      } else if (action !== "status") return null;

      // Both bounded API operations finish within 90s. An interrupted dispatch
      // stays consumed, including across service restarts.
      db.prepare(
        `UPDATE jobs SET state='review' WHERE id=? AND
        state='dispatching' AND claimed_at < ?`,
      ).run(id, Date.now() - 120_000);
      return (
        db
          .prepare("SELECT state,workspace AS workspaceId FROM jobs WHERE id=?")
          .get(id) ?? null
      );
    });
  }

  function eligible(observation) {
    const now = Date.now();
    const { observedAt, expiresAt, account, remainingPercent } = observation;
    if (
      !timestamp(observedAt) ||
      observedAt > now ||
      now - observedAt >= 60_000 ||
      !timestamp(expiresAt) ||
      expiresAt <= now ||
      !Number.isFinite(remainingPercent) ||
      remainingPercent < 0 ||
      remainingPercent > 100
    )
      return null;
    return db
      .prepare(
        `SELECT id,request FROM jobs
        WHERE state='pending' AND due_at<=? AND account=? AND threshold<?
          AND ? > (SELECT used FROM readings WHERE account=?)
        ORDER BY due_at,rowid LIMIT 1`,
      )
      .get(now, account, remainingPercent, observedAt, account);
  }

  function claim(observation) {
    return transaction(() => {
      const job = eligible(observation);
      if (!job) return null;
      consume.run(observation.account, observation.observedAt);
      db.prepare(
        "UPDATE jobs SET state='dispatching',claimed_at=? WHERE id=?",
      ).run(Date.now(), job.id);
      return job;
    });
  }

  let running = false;
  async function tick() {
    if (
      running ||
      !db
        .prepare(
          "SELECT 1 FROM jobs WHERE state='pending' AND due_at<=? LIMIT 1",
        )
        .get(Date.now())
    )
      return;
    running = true;
    try {
      const observation = await read();
      if (!observation || !eligible(observation)) return;
      await call("/health");
      // A hold leaves the request, its ID and the usage reading unclaimed.
      // The native wrapper checks again at provider startup.
      if (!(await admit())) return;
      const job = claim(observation);
      if (!job) return;
      let workspaceId = null;
      let state = "review";
      try {
        const request = JSON.parse(job.request);
        const { workspace, launch } = await call(
          "/workspaces/start",
          request,
          job.id,
        );
        if (!validId(workspace?.id)) throw new Error("Unknown start result");
        workspaceId = workspace.id;
        const issue = request.linked_issue;
        if (issue && !workspace.task_id) {
          await call(`/workspaces/${workspaceId}/links`, {
            project_id: issue.remote_project_id,
            issue_id: issue.issue_id,
          });
        }
        if (
          (!issue ||
            !workspace.task_id ||
            workspace.task_id === issue.issue_id) &&
          !["failed", "review", "cancelled"].includes(launch?.state)
        )
          state = "started";
      } catch {
        // Do not replay an uncertain mutation, even if linking failed.
      }
      db.prepare(
        `UPDATE jobs SET state=?,workspace=?,
        request=CASE WHEN ?='started' THEN NULL ELSE request END WHERE id=?`,
      ).run(state, workspaceId, state, job.id);
    } finally {
      running = false;
    }
  }

  return { handle, tick, close: () => db.close() };
}

export function startUsageScheduler(file) {
  const helper = process.env.VK_USAGE_SCHEDULE_ADMISSION_HELPER;
  const scheduler = openScheduler(
    file,
    readObservation,
    api,
    helper === undefined ? undefined : reserveAdmission(helper),
  );
  const poll = () =>
    scheduler
      .tick()
      .catch(() => console.warn("Usage scheduler check unavailable"));
  setInterval(poll, 10_000).unref();
  poll();
  return (req, res) => serveUsageScheduler(req, res, scheduler);
}

export async function serveUsageScheduler(req, res, scheduler) {
  res.setHeader("Cache-Control", "no-store");
  res.setHeader("Content-Type", "application/json");
  const h = req.headers;
  if (
    req.method !== "POST" ||
    !["127.0.0.1", "10.0.0.97"].includes(req.socket.remoteAddress) ||
    h.host !== "vibe.local" ||
    h.origin !== "https://vibe.local" ||
    h["x-forwarded-proto"] !== "https" ||
    h["sec-fetch-site"] !== "same-origin" ||
    h["x-vk-scheduler"] !== "1" ||
    h["content-type"] !== "application/json" ||
    h["transfer-encoding"] ||
    !(Number(h["content-length"]) > 0)
  )
    return res.writeHead(403).end("null");
  if (Number(h["content-length"]) > maxBytes)
    return res.writeHead(413).end("null");
  try {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    const result = scheduler.handle(
      JSON.parse(Buffer.concat(chunks).toString()),
    );
    res.writeHead(result ? 200 : 409).end(JSON.stringify(result));
  } catch {
    res.writeHead(503).end("null");
  }
}
