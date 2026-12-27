// Mounted before the SPA fallback in the Green frontend. No general RPC proxy.
import { spawn } from "node:child_process";
import { fileURLToPath } from "node:url";
const helper = fileURLToPath(new URL("./composer_sample.py", import.meta.url));
// Green's HTTPS ingress connects directly to the static server. Trust only
// its socket address and the local gateway, never a forwarded client header.
const greenHttpsProxy = "10.0.0.97";
const id = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/;

const eventPath = "/_vk/composer/events";
const viewId = /^[a-f0-9]{8}$/;
let pipe;
let windowStart = 0;
let batches = 0;

// Reuse the monitor pipe. Drop events on backpressure instead of delaying
// the editor or starting a subprocess per interaction.
function record(frame) {
  if (pipe?.writable && !pipe.writableNeedDrain) {
    pipe.write(JSON.stringify(frame) + "\n");
  }
}

export function validRequest(req) {
  const h = req.headers;
  return (
    req.method === "POST" &&
    (req.socket.remoteAddress === "127.0.0.1" ||
      req.socket.remoteAddress === greenHttpsProxy) &&
    h.host === "vibe.local" &&
    h.origin === "https://vibe.local" &&
    h["x-forwarded-proto"] === "https" &&
    h["sec-fetch-site"] === "same-origin" &&
    h["content-type"] === "application/json" &&
    !h["transfer-encoding"] &&
    Number(h["content-length"]) > 0 &&
    Number(h["content-length"]) <= (req.url === eventPath ? 512 : 160)
  );
}

// The static service owns a single monitor, independent of browser lifetimes.
// stdin closes with the parent. Only fixed stage labels go to the journal.
export function startComposer() {
  const child = spawn("/usr/bin/python3", ["-I", "-B", helper, "--watch"], {
    stdio: ["pipe", "pipe", "ignore"],
  });
  pipe = child.stdin;
  const stages = new Set([
    "ready",
    "store-busy",
    "prepared",
    "claimed",
    "unavailable",
    "starting",
    "initialize",
    "account/read",
    "config/read",
    "thread/read",
    "thread/goal/get",
    "thread/resume",
    "thread/sample",
    "abstained",
    "validation",
  ]);
  child.stdin.on("error", () => {});
  child.stdout.on("data", (chunk) => {
    for (const line of chunk.toString().split("\n")) {
      if (stages.has(line)) console.info("Composer monitor", line);
    }
  });
  child.on("error", () => {});
  child.once("close", () => {
    if (pipe === child.stdin) pipe = undefined;
    console.info("Composer monitor stopped");
    setTimeout(startComposer, 10000).unref();
  });
}

async function lookup(data, signal, view) {
  const child = spawn(
    "/usr/bin/python3",
    ["-I", "-B", helper, "--read", data.session, data.execution, view],
    {
      stdio: ["pipe", "pipe", "ignore"],
      timeout: 10500,
    },
  );
  child.stdin.on("error", () => {});
  signal.addEventListener("abort", () => child.stdin.end(), { once: true });
  let output = "";
  child.stdout.setEncoding("utf8");
  child.stdout.on("data", (chunk) => {
    if (output.length <= 8192) output += chunk;
  });
  const code = await new Promise((resolve) => {
    child.once("error", () => resolve(-1));
    child.once("close", resolve);
  });
  if (code !== 0 || !output || output.length > 8192) {
    if (!signal.aborted) {
      record({
        ...data,
        view,
        server: child.killed ? "helper_timeout" : "helper_error",
      });
      console.info("Composer lookup unavailable");
    }
    return {};
  }
  return JSON.parse(output);
}

export function createComposerRoute(read, emit = record) {
  let readers = 0;
  return async function composer(req, res) {
    res.setHeader("Cache-Control", "no-store");
    res.setHeader("X-Content-Type-Options", "nosniff");
    res.statusCode = 204;
    if (!validRequest(req)) return res.end();
    let controller;
    try {
      const eventsOnly = req.url === eventPath;
      let body = "";
      for await (const chunk of req) {
        body += chunk;
        if (body.length > (eventsOnly ? 512 : 160)) return;
      }
      const data = JSON.parse(body);
      if (
        Object.keys(data).length !== (eventsOnly ? 4 : 2) ||
        typeof data.session !== "string" ||
        !id.test(data.session) ||
        typeof data.execution !== "string" ||
        !id.test(data.execution) ||
        res.destroyed
      )
        return;
      const { session, execution } = data;
      if (eventsOnly) {
        const { view, events } = data;
        if (
          typeof view !== "string" ||
          !viewId.test(view) ||
          !Array.isArray(events) ||
          events.length < 1 ||
          events.length > 8 ||
          !events.every(
            (e) => typeof e === "string" && /^[a-z_]{1,32}$/.test(e),
          )
        )
          return;
        if (Date.now() - windowStart >= 1000) {
          windowStart = Date.now();
          batches = 0;
        }
        // The monitor validates each event against the fixed UI vocabulary
        // and the session binding. Never forward extra fields or server flags.
        if (++batches <= 20) emit({ session, execution, view, events });
        return;
      }
      const header = req.headers["x-vk-composer-view"];
      const view =
        typeof header === "string" && viewId.test(header) ? header : "";
      const report = (server) => emit({ session, execution, view, server });
      if (readers >= 6) {
        report("server_busy");
        res.statusCode = 202;
        return;
      }
      readers++;
      controller = new AbortController();
      res.once("close", () => controller.abort());
      const { pending, text } = await read(data, controller.signal, view);
      if (res.destroyed) {
        report("lookup_cancelled");
        return;
      }
      if (pending) {
        res.statusCode = 202;
        return;
      }
      if (typeof text !== "string" || !text || text.length > 1000) return;
      res.statusCode = 200;
      res.setHeader("Content-Type", "application/json");
      res.end(JSON.stringify({ execution: data.execution, text }));
      report("served");
      console.info("Composer suggestion returned");
    } catch {
      // The ordinary placeholder remains available during service failures.
    } finally {
      if (controller) readers--;
      if (!res.writableEnded && !res.destroyed) res.end();
    }
  };
}

export const composer = createComposerRoute(lookup);
