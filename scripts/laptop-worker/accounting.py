"""Durable, prompt-free Laptop usage export to CU's existing scanner."""
from contextlib import closing, contextmanager
import datetime as dt
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import sqlite3
import time
import urllib.parse
import uuid

ROOT = Path("/mnt/vk-storage/vk-laptop-2256/accounting")
CU_DB = Path("/mnt/vk-storage/codexusage-android/monitor/routing-usage.sqlite")
FIELDS = {"inputTokens": "input_tokens", "cachedInputTokens": "cached_input_tokens",
          "outputTokens": "output_tokens", "reasoningOutputTokens": "reasoning_output_tokens",
          "totalTokens": "total_tokens"}


def encode(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()


def check(ok):
    if not ok:
        raise ValueError("inconsistent native usage evidence")


def counters(value):
    result = {key: value[key] for key in FIELDS}
    check(all(type(n) is int and 0 <= n < 2**53 for n in result.values()))
    check(result["inputTokens"] + result["outputTokens"] == result["totalTokens"]
          and result["cachedInputTokens"] <= result["inputTokens"]
          and result["reasoningOutputTokens"] <= result["outputTokens"])
    return result


def native(value):
    return {name: value[key] for key, name in FIELDS.items()}


def identity(value):
    check(str(uuid.UUID(value)) == value)
    return value


def sync_directory(path):
    directory = os.open(path, os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def save(path, data):
    with path.open("xb") as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
    sync_directory(path.parent)


def private_root(root):
    if root == ROOT:
        check(os.path.ismount("/mnt/vk-storage"))
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    check(root.resolve() == root and not (root.stat().st_mode & 0o077))


@contextmanager
def pilot_lane(root=ROOT):
    # Separate from Green and Composer. This only limits an already admitted job.
    private_root(root)
    with (root / "lane").open("a") as lane:
        fcntl.flock(lane, fcntl.LOCK_EX | fcntl.LOCK_NB)
        check(not (root / "unsettled").exists())
        yield


def read_cu(ids, db=CU_DB):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
        for key in ids:
            row = conn.execute("SELECT body FROM observations WHERE id=?", (key,)).fetchone()
            if row:
                yield json.loads(row[0])


def check_store(db=CU_DB):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
        conn.execute("SELECT id, body FROM observations LIMIT 0")


def request_scan(root):
    # A scoped CU scan, never a provider refresh. CU owns its database writes.
    connection = http.client.HTTPConnection("127.0.0.1", 4177, timeout=6)
    try:
        query = urllib.parse.urlencode({"root": str(root), "days": 1})
        connection.request("GET", "/api/usage?" + query)
        response = connection.getresponse()
        check(response.status == 200)
        response.read(1024 * 1024)
    finally:
        connection.close()


class Usage:
    def __init__(self, job, root=ROOT):
        private_root(root)
        self.pending = root / "unsettled"
        check(not self.pending.exists())
        self.context = {k: identity(job[k]) for k in ("workspace", "session", "execution")}
        self.context.update(model=job["model"], effort=job["effort"])
        self.path = root / self.context["execution"]
        self.path.mkdir(mode=0o700)
        self.root = root
        self.started = self.terminal = False
        self.previous = None
        self.events = {}

    def before_send(self, frame):
        if frame.get("method") == "turn/start":
            self.context["thread"] = identity(frame["params"]["threadId"])
            save(self.pending, encode(self.context))
            self.started = True

    def receive(self, frame):
        method = frame.get("method")
        if not self.started or method not in ("turn/started", "thread/tokenUsage/updated", "turn/completed"):
            return
        p = frame["params"]
        check(not self.terminal and p["threadId"] == self.context["thread"])
        if method == "turn/started":
            self.context["turn"] = identity(p["turn"]["id"])
            save(self.path / "binding.json", encode(self.context))
            self.baseline = self.root / self.context["thread"]
            if self.baseline.exists():
                self.previous = counters(json.loads(self.baseline.read_bytes()))
            return
        if method == "turn/completed":
            check(p["turn"]["id"] == self.context["turn"])
            self.terminal = p["turn"]["status"]
            check(self.terminal in ("completed", "failed", "interrupted"))
            save(self.path / "end.json", encode({"status": self.terminal}))
            return
        check(p["turnId"] == self.context["turn"])
        total, last = (counters(p["tokenUsage"][k]) for k in ("total", "last"))
        key = hashlib.sha256(encode([p["threadId"], native(total), native(last), None])).hexdigest()
        if key in self.events:
            return
        previous = self.previous or dict.fromkeys(FIELDS, 0)
        # No estimates across gaps, context resets or changed cumulative counters.
        check(last["totalTokens"] > 0 and all(total[k] - previous[k] == last[k] for k in FIELDS))
        at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")
        event = {"timestamp": at, "type": "event_msg", "payload": {"type": "token_count",
                 "info": {"total_token_usage": native(total), "last_token_usage": native(last)}}}
        save(self.path / (key + ".json"), encode(event))
        self.previous = total
        self.events[key] = event

    def export(self):
        check(self.terminal and self.events)
        timestamp = next(iter(self.events.values()))["timestamp"]
        meta = dict(timestamp=timestamp, type="session_meta", payload=dict(
            id=self.context["thread"], source="laptop-worker", timestamp=timestamp))
        context = dict(timestamp=timestamp, type="turn_context", payload=dict(
            turn_id=self.context["turn"], model=self.context["model"],
            effort=self.context["effort"], service_tier="standard"))
        directory = self.path / "sessions"
        directory.mkdir(mode=0o700)
        filename = f'rollout-{timestamp[:19].replace(":", "-")}-{self.context["thread"]}.jsonl'
        save(directory / filename, b"".join(encode(e) + b"\n" for e in
                                          (meta, context, *self.events.values())))
        return self.path

    def confirm(self, observations):
        remaining = set(self.events)
        for row in observations:
            key = row["id"]
            check(key in remaining and row["nativeThreadId"] == self.context["thread"]
                  and row["nativeTurnId"] == self.context["turn"]
                  and row["model"] == self.context["model"]
                  and row["reasoningEffort"] == self.context["effort"]
                  and row["serviceTier"] == "standard"
                  and native(counters(row)) == self.events[key]["payload"]["info"]["last_token_usage"])
            remaining.remove(key)
        check(self.terminal and self.events and not remaining)
        check(json.loads(self.pending.read_bytes()) ==
              {k: v for k, v in self.context.items() if k != "turn"})
        save(self.path / "ack.json", encode({"ids": list(self.events), "at_ns": time.time_ns()}))
        checkpoint = self.path / "cumulative.json"
        save(checkpoint, encode(self.previous))
        os.replace(checkpoint, self.baseline)
        sync_directory(self.root)
        self.pending.unlink()
        sync_directory(self.root)

    def settle(self):
        if self.started:
            request_scan(self.export())
            self.confirm(read_cu(self.events))
