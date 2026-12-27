import assert from "node:assert/strict";
import test from "node:test";
import { EventEmitter } from "node:events";
import { randomUUID } from "node:crypto";
import {
  createComposerRoute,
  validRequest,
} from "../deployment/composer-route.mjs";

function request(remoteAddress, headers = {}) {
  return {
    method: "POST",
    socket: { remoteAddress },
    headers: {
      host: "vibe.local",
      origin: "https://vibe.local",
      "x-forwarded-proto": "https",
      "sec-fetch-site": "same-origin",
      "content-type": "application/json",
      "content-length": "101",
      ...headers,
    },
  };
}

test("Green accepts the direct HTTPS proxy and local gateway", () => {
  for (const peer of ["10.0.0.97", "127.0.0.1"]) {
    assert.equal(validRequest(request(peer)), true);
    for (const invalid of [
      { host: "other.local" },
      { origin: "https://other.local" },
      { "x-forwarded-proto": "http" },
      { "sec-fetch-site": "cross-site" },
      { "content-type": "text/plain" },
      { "content-length": "161" },
      { "transfer-encoding": "chunked" },
    ]) {
      assert.equal(validRequest(request(peer, invalid)), false);
    }
    assert.equal(validRequest({ ...request(peer), method: "GET" }), false);
  }
});

test("forwarding headers cannot authorize another peer", () => {
  for (const peer of ["10.0.0.98", "127.0.0.2", undefined]) {
    assert.equal(
      validRequest(
        request(peer, {
          "x-forwarded-for": "10.0.0.97",
          "x-real-ip": "127.0.0.1",
        }),
      ),
      false,
    );
  }
});

function post(handle, data, url = "/_vk/composer") {
  const req = request("10.0.0.97");
  req.url = url;
  req[Symbol.asyncIterator] = async function* () {
    yield JSON.stringify(data);
  };
  const res = new EventEmitter();
  res.headers = {};
  res.setHeader = (k, v) => {
    res.headers[k] = v;
  };
  res.end = (body) => {
    res.body = body;
    res.writableEnded = true;
    res.emit("close");
  };
  res.done = handle(req, res);
  return res;
}

test("reads are reusable across devices and the response cannot be cached by the proxy", async () => {
  const ids = { session: randomUUID(), execution: randomUUID() };
  const text = "Why did the preview disappear?";
  const handle = createComposerRoute(async (data) => {
    assert.deepEqual(data, ids);
    return { text };
  });
  for (const res of [post(handle, ids), post(handle, ids)]) {
    await res.done;
    assert.equal(res.statusCode, 200);
    assert.equal(res.headers["Cache-Control"], "no-store");
    assert.deepEqual(JSON.parse(res.body), { execution: ids.execution, text });
  }
});
test("distinguishes pending and empty, and disallows browser prompts", async () => {
  const data = { session: randomUUID(), execution: randomUUID() };
  let reads = 0;
  const handle = createComposerRoute(async () => ({ pending: ++reads === 1 }));
  for (const [body, status] of [
    [{ ...data, prompt: "xyz" }, 204],
    [data, 202],
    [data, 204],
  ]) {
    const res = post(handle, body);
    await res.done;
    assert.equal(res.statusCode, status);
  }
  assert.equal(reads, 2);
});
test("a disconnected reader does not consume the prediction", async () => {
  const data = { session: randomUUID(), execution: randomUUID() };
  const wait = Promise.withResolvers();
  const ready = Promise.withResolvers();
  const handle = createComposerRoute(async (_, signal) => {
    ready.resolve(signal);
    return wait.promise;
  });
  const first = post(handle, data);
  const signal = await ready.promise;
  first.destroyed = true;
  first.emit("close");
  assert.equal(signal.aborted, true);
  wait.resolve({ text: "What happened?" });
  await first.done;
  const second = post(handle, data);
  await second.done;
  assert.equal(second.statusCode, 200);
  assert.equal(first.body, undefined);
});

test("diagnostic frames cannot initiate a lookup or add free-form fields", async () => {
  const received = [];
  let lookups = 0;
  const handle = createComposerRoute(
    async () => {
      lookups++;
      return {};
    },
    (frame) => received.push(frame),
  );
  const valid = {
    session: randomUUID(),
    execution: randomUUID(),
    view: "abcd1234",
    events: ["visible", "accepted_tab"],
  };
  for (const data of [
    valid,
    { ...valid, text: "sensitive" },
    { ...valid, server: "served" },
    { ...valid, events: ["do not retain"] },
    { ...valid, view: "bad" },
    { ...valid, events: Array(9).fill("visible") },
  ]) {
    const response = post(handle, data, "/_vk/composer/events");
    await response.done;
    assert.equal(response.statusCode, 204);
  }
  assert.equal(lookups, 0);
  assert.deepEqual(received, [valid]);
});

test("delivery metadata excludes prediction text", async () => {
  const frames = [];
  const ids = { session: randomUUID(), execution: randomUUID() };
  const handle = createComposerRoute(
    async () => ({ text: "private" }),
    (frame) => frames.push(frame),
  );
  await post(handle, ids).done;
  assert.deepEqual(frames, [{ ...ids, view: "", server: "served" }]);
});
