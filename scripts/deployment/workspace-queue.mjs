import { execFile } from "node:child_process";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

const reader = fileURLToPath(new URL("./workspace_queue.py", import.meta.url));
let snapshot;
let refreshAt = 0;

// Share one bounded read across all open tabs.
export async function serveWorkspaceQueue(req, res) {
  res.setHeader("Cache-Control", "no-store");
  res.setHeader("Content-Type", "application/json");
  // Match Green's composer ingress. Never trust forwarded client addresses.
  const h = req.headers;
  if (
    req.method !== "GET" ||
    !["127.0.0.1", "10.0.0.97"].includes(req.socket.remoteAddress) ||
    h.host !== "vibe.local" ||
    h["x-forwarded-proto"] !== "https" ||
    h["sec-fetch-site"] !== "same-origin" ||
    h["x-vk-queue"] !== "1"
  ) {
    res.writeHead(403).end("[]");
    return;
  }
  if (!snapshot || Date.now() >= refreshAt) {
    refreshAt = Date.now() + 2000;
    snapshot = promisify(execFile)("/usr/bin/python3", ["-IB", reader], {
      timeout: 1500,
    })
      .then(({ stdout }) => stdout)
      .catch(() => null);
  }
  const body = await snapshot;
  res.writeHead(body ? 200 : 503).end(body ?? "[]");
}
