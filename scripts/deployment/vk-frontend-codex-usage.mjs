const monitor = "http://127.0.0.1:4177/api/mobile/control";
const maxAge = 60_000;
// The mobile control response includes telemetry history in addition to limits.
const maxBytes = 1024 * 1024;

function readLimit(limit, now) {
  const expiresAt = Date.parse(limit?.resetsAt);
  const used = limit?.usedPercent;
  if (
    expiresAt <= now ||
    !Number.isFinite(expiresAt) ||
    !Number.isFinite(used) ||
    used < 0 ||
    used > 100
  )
    return null;
  return { expiresAt, remainingPercent: 100 - used };
}

export function quotaObservation(view, now = Date.now()) {
  const account =
    typeof view?.cycle === "string" && view.cycle.split(":", 1)[0];
  const observedAt = Date.parse(view?.checkedAt);
  if (
    view?.fresh !== true ||
    !account ||
    !view.cycle.includes(":") ||
    !/^[a-f0-9]{64}$/i.test(account) ||
    !Number.isFinite(observedAt) ||
    observedAt > now ||
    now - observedAt >= maxAge ||
    !Number.isInteger(view.weekly?.windowMinutes) ||
    view.weekly.windowMinutes < 10_080
  )
    return null;
  const weekly = readLimit(view.weekly, now);
  if (!weekly) return null;
  const result = {
    account,
    observedAt,
    expiresAt: Math.min(weekly.expiresAt, observedAt + maxAge),
    remainingPercent: weekly.remainingPercent,
  };
  if (view.shortWindowStatus === "not_reported" && view.shortWindow == null)
    return result;
  const minutes = view.shortWindow?.windowMinutes;
  if (
    view.shortWindowStatus !== "reported" ||
    !Number.isInteger(minutes) ||
    minutes < 1 ||
    minutes >= 1440
  )
    return null;
  const short = readLimit(view.shortWindow, now);
  if (!short) return null;
  return {
    ...result,
    expiresAt: Math.min(result.expiresAt, short.expiresAt),
    remainingPercent: Math.min(result.remainingPercent, short.remainingPercent),
  };
}

export async function readObservation() {
  const response = await fetch(monitor, {
    redirect: "error",
    signal: AbortSignal.timeout(2_000),
  });
  if (!response.ok || !response.body) return null;
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let bytes = 0;
  let text = "";
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      bytes += value.byteLength;
      if (bytes > maxBytes) return null;
      text += decoder.decode(value, { stream: true });
    }
    return quotaObservation(JSON.parse(text + decoder.decode()));
  } finally {
    await reader.cancel();
  }
}

export async function serveScheduleUsage(req, res) {
  res.setHeader("Cache-Control", "no-store");
  res.setHeader("Content-Type", "application/json; charset=utf-8");
  if (req.method !== "GET") {
    res.writeHead(405, { Allow: "GET" });
    res.end(JSON.stringify({ error: "Method not allowed" }));
    return;
  }
  // Once the background worker owns usage launches, older tabs must stop
  // receiving dispatchable samples. A refresh transfers their pending rows.
  if (process.env.VK_USAGE_SCHEDULE_DB && req.headers["x-vk-scheduler"] !== "1") {
    res.end(JSON.stringify({ observation: null }));
    return;
  }
  const observation = await readObservation().catch(() => null);
  res.end(JSON.stringify({ observation }));
}
