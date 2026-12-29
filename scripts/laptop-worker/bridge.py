"""One Vibe-owned, read-only Codex session over the existing laptop-worker SSH route."""

import base64
from contextlib import suppress
import fcntl
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import resource
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid

ROOT = Path("/home/worker/vk-pilot-2256")
BINARIES = {
    "codex": "046cfe6da4cb02263537141873d63f8a7b457062aabc4a47d99a08c37ccec51b",
    "codex-code-mode-host": "9bfdaf2e6b076332cef23bc463e7546688400a5cb2ea9ccce45d31c0be907012",
}
SSH = [
    "/usr/bin/ssh", "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
    "-oClearAllForwardings=yes", "-oForwardAgent=no", "-oConnectTimeout=10",
    "-oServerAliveInterval=5", "-oServerAliveCountMax=2", "laptop-worker",
    "wsl --distribution VibeUbuntu --user worker --exec /usr/bin/timeout "
    "--kill-after=5s 330 /usr/bin/python3 -I -u /home/worker/vk-pilot-2256/bridge.py serve",
]
MAX_FRAME = 16 * 1024 * 1024
MAX_TREE = 256 * 1024


class Hold(Exception):
    pass


def require(ok, reason):
    if not ok:
        raise Hold(reason)


def valid_id(value):
    require(str(uuid.UUID(value)) == value, "invalid identity")
    return value


def send(stream, value):
    stream.write(json.dumps(value, separators=(",", ":")).encode() + b"\n")
    stream.flush()


def receive(stream):
    raw = stream.readline(MAX_FRAME + 1)
    if not raw:
        return None
    require(len(raw) <= MAX_FRAME and raw.endswith(b"\n"), "incomplete or oversized frame")
    msg = json.loads(raw)
    require(isinstance(msg, dict), "invalid protocol frame")
    return msg


def snapshot(repo, branch, commit):
    """Only the reviewed tiny pilot commit, never working files or .git."""
    def git(*args):
        return subprocess.check_output(
            ["/usr/bin/git", "--no-optional-locks", "-C", repo, *args],
            timeout=5, stderr=subprocess.DEVNULL)

    require(re.fullmatch("[0-9a-f]{40}", commit) and branch.startswith("vk/"),
            "unapproved source")
    require(git("symbolic-ref", "--short", "HEAD").decode().strip() == branch
            and git("rev-parse", "HEAD").decode().strip() == commit
            and not git("status", "--porcelain", "-z", "--untracked-files=all"),
            "workspace branch, commit or cleanliness changed")
    files = {}
    total = 0
    for row in git("ls-tree", "-r", "-l", "-z", commit).split(b"\0"):
        if not row:
            continue
        info, path = row.split(b"\t", 1)
        mode, kind, oid, size = info.split()
        require(mode == b"100644" and kind == b"blob", "unsupported Git entry")
        total += int(size)
        name = path.decode()
        require(total <= MAX_TREE and len(files) < 128 and safe_path(name),
                "oversize or unsupported pilot tree")
        blob = git("cat-file", "blob", oid.decode())
        require(len(blob) == int(size) and b"\0" not in blob, "unsupported blob")
        files[name] = base64.b64encode(blob).decode()
    require(files, "empty pilot tree")
    return files


def safe_path(name):
    return all(re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,100}", part)
               for part in name.split("/"))


def materialize(root, files):
    require(0 < len(files) <= 128, "tree size")
    root.mkdir(mode=0o700, exist_ok=True)
    total = 0
    for name, content in files.items():
        require(safe_path(name), "unsafe snapshot path")
        data = base64.b64decode(content, validate=True)
        total += len(data)
        require(total <= MAX_TREE, "tree too large")
        path = root / name
        require(not path.is_symlink() and path.resolve() == path, "unexpected link")
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            with path.open("xb") as out:
                out.write(data)
        require(path.read_bytes() == data, "snapshot changed")
    require({str(p.relative_to(root)) for p in root.rglob("*") if not p.is_dir()} == set(files)
            and not any(p.is_symlink() for p in root.rglob("*")), "unexpected snapshot entry")


def record(path, data):
    # Unique execution IDs and exclusive intent records fence uncertain replay.
    with path.open("xb") as out:
        send(out, data)
        os.fsync(out.fileno())
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Session:
    """Match native replies, persist affinity, and admit exactly one turn."""
    def __init__(self, directory, job):
        self.directory = directory
        self.job = job
        self.cwd = str(directory / "source")
        self.binding = directory / "thread"
        self.thread = None
        self.turn = None
        self.account = False
        self.sent = False
        self.pending = {}
        self.output_tokens = 0
        self.receipt = directory / valid_id(job["execution"])
        self.intent = directory / "inflight"
        require(not self.intent.exists() and not self.receipt.exists(),
                "unsettled or duplicate execution")
        self.receipt.mkdir()

    def request(self, msg):
        method = msg.get("method")
        if not method:  # Vibe's response to an approval or other native request
            require("id" in msg and ("result" in msg or "error" in msg), "invalid response")
            return
        require(method in {
            "initialize", "initialized", "account/read", "account/rateLimits/read",
            "config/read", "thread/start", "thread/resume", "thread/goal/get",
            "thread/read", "turn/start", "turn/interrupt", "turn/steer",
        }, "unsupported Laptop request")
        p = msg.get("params") or {}
        if method == "config/read" and p.get("cwd"):
            p["cwd"] = self.cwd
        if method in ("thread/start", "thread/resume"):
            require(self.account and not self.thread and not self.sent
                    and not {"thread/start", "thread/resume"}.intersection(self.pending.values()),
                    "account or thread hold")
            if method == "thread/resume":
                require(self.binding.is_file() and p["threadId"] == json.loads(
                    self.binding.read_text())["id"] and not p.get("path") and not p.get("history"),
                    "native thread changed")
            else:
                require(not self.binding.exists(), "refusing replacement thread")
            require(p.get("sandbox") == "read-only" and p.get("approvalPolicy") == "on-request"
                    and p.get("model") == self.job["model"] and not p.get("serviceTier")
                    and p.get("modelProvider") in (None, "openai"), "unsafe thread selection")
            p["cwd"] = self.cwd
        elif method.startswith(("thread/", "turn/")):
            require(self.thread and p.get("threadId") == self.thread, "wrong thread")
        if method == "turn/start":
            settings = (p.get("collaborationMode") or {}).get("settings", {})
            require(not self.sent and self.account and p.get("approvalPolicy") == "on-request"
                    and settings.get("model") == self.job["model"]
                    and settings.get("reasoning_effort") in (None, self.job["effort"])
                    and not any(p.get(k) for k in ("model", "serviceTier", "sandboxPolicy", "cwd")),
                    "turn changed or already dispatched")
            record(self.intent, {"execution": self.job["execution"], "thread": self.thread})
            self.sent = True
        if "id" in msg:
            require(msg["id"] not in self.pending, "duplicate RPC")
            self.pending[msg["id"]] = method

    def response(self, msg):
        method = msg.get("method")
        if not method and "id" in msg:
            request = self.pending.pop(msg["id"], None)
            result = msg.get("result")
            if request == "account/read":
                account = (result or {}).get("account") or {}
                email = account.get("email")
                require(account.get("type") == "chatgpt" and email and
                        hashlib.sha256(("chatgpt:" + email).encode()).hexdigest()
                        == self.job["fingerprint"], "worker sign-in or account mismatch")
                self.account = True
            elif request in ("thread/start", "thread/resume") and result:
                require(result["modelProvider"] == "openai" and not result.get("serviceTier")
                        and result["model"] == self.job["model"]
                        and result["reasoningEffort"] == self.job["effort"]
                        and result["cwd"] == self.cwd and result["sandbox"]["type"] == "readOnly"
                        and not result["sandbox"].get("networkAccess", False)
                        and result["approvalPolicy"] == "on-request"
                        and result["approvalsReviewer"] in ("auto_review", "guardian_subagent"),
                        "native settings changed")
                self.thread = valid_id(result["thread"]["id"])
                if request == "thread/start":
                    record(self.binding, {"id": self.thread})
                else:
                    require(json.loads(self.binding.read_text())["id"] == self.thread,
                            "native resume mismatch")
            elif request == "thread/goal/get" and result:
                require(not result.get("goal"), "goal not supported")
        require(method != "model/rerouted", "provider attempted model substitution")
        if method == "thread/tokenUsage/updated" and self.turn:
            p = msg["params"]
            if p.get("threadId") == self.thread and p.get("turnId") == self.turn:
                self.output_tokens = max(self.output_tokens, p["tokenUsage"]["last"]["outputTokens"])
        if method in ("turn/started", "turn/completed"):
            p = msg["params"]
            turn = p["turn"]
            require(self.sent and p["threadId"] == self.thread, "unowned turn")
            if method == "turn/started":
                require(not self.turn, "duplicate turn")
                self.turn = valid_id(turn["id"])
                stage = "started"
            else:
                require(self.turn and turn["id"] == self.turn, "terminal mismatch")
                stage = "terminal"
            record(self.receipt / stage, {
                "execution": self.job["execution"], "thread": self.thread,
                "turn": self.turn, "status": turn["status"], "time_ns": time.time_ns(),
                "model": self.job["model"], "effort": self.job["effort"],
                "max_reported_output_tokens": self.output_tokens,
            })
            if stage == "terminal" and turn["status"] == "completed":
                self.intent.unlink()


def pump(child, session=None, verify=None, job=None, source=None, usage=None, check=None,
         meter=None):
    if job is not None:
        send(child.stdin, job)
    # Backpressure in both directions. A lost SSH stream, stalled peer, missed
    # budget check or signal ends only this invocation's process group.
    frames = queue.Queue(maxsize=8)

    def reader(stream, inbound):
        try:
            while (msg := receive(stream)) is not None:
                frames.put((inbound, msg))
        except Exception:
            frames.put((inbound, False))
        finally:
            frames.put((inbound, None))

    # Keep a blocked reader off Python's shared stdin lock during shutdown.
    if source is None:
        source = os.fdopen(os.dup(sys.stdin.fileno()), "rb")
    for stream, inbound in ((source, True), (child.stdout, False)):
        threading.Thread(target=reader, args=(stream, inbound), daemon=True).start()
    deadline = time.monotonic() + 300
    heartbeat = time.monotonic()
    quota_id = str(uuid.uuid4())
    waiting = None
    quota_deadline = deadline
    while True:
        now = time.monotonic()
        require(now < min(deadline, quota_deadline), "pilot deadline")
        if session is None and now >= heartbeat:
            heartbeat = check()
            send(child.stdin, {"vkHeartbeat": True})
        try:
            wait = 1 if session is not None else max(0, min(1, heartbeat - time.monotonic()))
            inbound, msg = frames.get(timeout=wait)
        except queue.Empty:
            continue
        require(msg is not False, "protocol read failed")
        if msg is None:
            require(inbound or child.wait(timeout=2) == 0, "worker disconnected")
            return
        if session is not None:
            if inbound and msg == {"vkHeartbeat": True}:
                signal.alarm(15)
                continue
            (session.request if inbound else session.response)(msg)
        elif inbound and msg.get("method") == "turn/start":
            # Hold the prompt on MCP until the *same* signed-in app-server
            # confirms the CU entitlement. No extra CLI or inference request.
            require(waiting is None and not usage.started, "duplicate turn")
            heartbeat = check()
            waiting = msg
            quota_deadline = time.monotonic() + 5
            send(child.stdin, {"id": quota_id, "method": "account/rateLimits/read"})
            continue
        elif inbound and waiting is not None:
            raise Hold("request changed during allowance verification")
        elif not inbound and msg.get("id") == quota_id:
            require(waiting is not None and not msg.get("method") and "error" not in msg,
                    "native allowance unavailable")
            verify()
            heartbeat = check()
            meter.verify(msg["result"])
            require(time.monotonic() < min(heartbeat, quota_deadline), "allowance expired")
            usage.before_send(waiting)
            send(child.stdin, waiting)
            waiting = None
            quota_deadline = deadline
            continue
        elif not inbound:
            usage.receive(msg)
            if usage.terminal and msg.get("method") == "turn/completed":
                # A CU failure fences the next launch. Preserve this native reply.
                try:
                    usage.settle()
                except Hold:
                    raise
                except Exception:
                    print("Laptop usage unconfirmed, admission held", file=sys.stderr)
        send(child.stdin if inbound else sys.stdout.buffer, msg)


def supervise(command, **kwargs):
    start = time.monotonic()
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, start_new_session=True,
                             env=kwargs.pop("env"), cwd=kwargs.pop("cwd"))
    try:
        pump(child, **kwargs)
    finally:
        signal.alarm(0)
        with suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGTERM)
        with suppress(subprocess.TimeoutExpired):
            child.wait(timeout=2)
        # A native launcher may exit before the rest of its owned group.
        with suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
        child.wait()
        with suppress(BrokenPipeError):
            child.stdin.close()
        child.stdout.close()
        session = kwargs.get("session")
        if session is not None and session.turn:
            # Each WSL invocation supervises one app-server. ru_maxrss is the
            # largest child high-water mark, not simultaneous process-tree RSS.
            after = resource.getrusage(resource.RUSAGE_CHILDREN)
            record(session.receipt / "resources", {
                "turn": session.turn, "elapsed_s": time.monotonic() - start,
                "child_cpu_s": after.ru_utime - before.ru_utime + after.ru_stime - before.ru_stime,
                "largest_child_peak_kib": after.ru_maxrss,
                "major_faults": after.ru_majflt - before.ru_majflt,
            })


def serve():
    require(Path.home() == Path("/home/worker") and os.getuid() != 0, "wrong worker")
    signal.alarm(20)
    # Reuse the same buffered reader. SSH can deliver initialization and
    # the first budget heartbeat in the same read as the bootstrap frame.
    source = os.fdopen(os.dup(sys.stdin.fileno()), "rb")
    job = receive(source)
    require(job["bridge"] == hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "bridge version mismatch")
    with (ROOT / "lane").open("a") as lane:
        fcntl.flock(lane, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for name, expected in BINARIES.items():
            with (ROOT / name).open("rb") as binary:
                require(hashlib.file_digest(binary, "sha256").hexdigest() == expected,
                        "worker runtime mismatch")
        if job.get("probe") is True:
            nonce = valid_id(job["nonce"])
            with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
                tree = Path(tmp) / "source"
                materialize(tree, {"probe.txt": base64.b64encode(nonce.encode())})
                send(sys.stdout.buffer, {"probe": (tree / "probe.txt").read_text(),
                                         "runtime_verified": True, "uid": os.getuid(),
                                         "native_started": False})
            return
        directory = ROOT / valid_id(job["session"])
        directory.mkdir(exist_ok=True)
        owner = {k: job[k] for k in ("workspace", "session", "commit", "fingerprint")}
        pin = directory / "owner"
        if not pin.exists():
            record(pin, owner)
        require(json.loads(pin.read_text()) == owner, "workspace binding changed")
        materialize(directory / "source", job.pop("files"))
        session = Session(directory, job)
        home = ROOT / "codex-home"
        require(home.is_dir() and not home.is_symlink(), "private worker sign-in required")
        command = [str(ROOT / "codex"), "app-server", "--listen", "stdio://"]
        for setting in ('forced_login_method="chatgpt"', 'model_provider="openai"',
                        "features.multi_agent=false", "features.multi_agent_v2=false",
                        "agents.max_depth=0", "agents.max_concurrent_threads_per_session=1"):
            command.extend(["-c", setting])
        supervise(command, cwd=session.cwd, session=session, source=source, env={
            "HOME": str(Path.home()), "CODEX_HOME": str(home), "PATH": "/usr/bin:/bin",
            "LANG": "C.UTF-8", "USER": "worker",
        })


def relay(workspace, session, execution, repo, branch, commit, fingerprint, model, effort):
    signal.alarm(320)
    require(re.fullmatch("[0-9a-f]{64}", fingerprint), "account fingerprint required")
    # -I omits the script directory. Import only from the trusted release.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import admission
    from allowance import Meter
    from accounting import Usage, check_store, pilot_lane
    files = snapshot(repo, branch, commit)
    job = dict(workspace=valid_id(workspace), session=valid_id(session),
               execution=valid_id(execution), commit=commit, files=files,
               fingerprint=fingerprint, model=model, effort=effort,
               bridge=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())

    def verify():
        require(snapshot(repo, branch, commit) == files, "Git snapshot changed")

    with pilot_lane():
        check_store()
        meter = Meter()
        admission.check(preflight=True, meter=meter, job=job, branch=branch)
        supervise(SSH, cwd="/", env={"HOME": str(Path.home()), "PATH": "/usr/bin:/bin"},
                  verify=verify, job=job, usage=Usage(job), meter=meter,
                  check=lambda: admission.check(meter=meter, job=job, branch=branch))


def stop(*_):
    raise Hold("transport interrupted")


if __name__ == "__main__":
    os.umask(0o077)
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGALRM):
        signal.signal(sig, stop)
    try:
        if sys.argv[1:] == ["serve"]:
            serve()
        elif sys.argv[1:2] == ["relay"]:
            relay(*sys.argv[2:])
        else:
            raise Hold("invalid mode")
    except Exception as error:
        # No prompt, body, account identifier, or raw native diagnostic in logs.
        print("Laptop pilot held:", str(error) if isinstance(error, Hold)
              else type(error).__name__, file=sys.stderr)
        sys.exit(1)
