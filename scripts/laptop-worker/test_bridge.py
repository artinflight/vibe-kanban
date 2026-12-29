import datetime as dt
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch
import tempfile
import unittest
import uuid

import admission
import bridge


def identity():
    return str(uuid.uuid4())


class GuardTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.job = dict(execution=identity(), model="selected", effort="high",
                        fingerprint=hashlib.sha256(b"chatgpt:test@example.invalid").hexdigest())
        self.session = bridge.Session(self.path, self.job)
        self.thread, self.turn = identity(), identity()

    def request(self, method, **params):
        frame = dict(method=method, id=identity(), params=params)
        self.session.request(frame)
        return frame

    def account(self, kind="chatgpt", email="test@example.invalid"):
        frame = self.request("account/read")
        self.session.response(dict(id=frame["id"], result=dict(account=dict(type=kind, email=email))))

    def start(self, resume=False, **overrides):
        self.account()
        options = dict(model="selected", approvalPolicy="on-request", sandbox="read-only")
        if resume:
            options["threadId"] = self.thread
        frame = self.request("thread/resume" if resume else "thread/start", **options)
        self.assertEqual(frame["params"]["cwd"], str(self.path / "source"))
        result = dict(thread={"id": self.thread}, model="selected", modelProvider="openai",
                      reasoningEffort="high", sandbox={"type": "readOnly"},
                      approvalPolicy="on-request", approvalsReviewer="auto_review",
                      cwd=self.session.cwd)
        self.session.response(dict(id=frame["id"], result={**result, **overrides}))

    def dispatch(self):
        self.request("turn/start", threadId=self.thread, approvalPolicy="on-request",
                     collaborationMode={"settings": {"model": "selected", "reasoning_effort": "high"}})

    def event(self, method, status):
        self.session.response(dict(method=method, params=dict(threadId=self.thread,
                                                             turn=dict(id=self.turn, status=status))))

    def test_complete_and_follow_up(self):
        self.start()
        self.dispatch()
        self.event("turn/started", "inProgress")
        self.session.response(dict(method="thread/tokenUsage/updated", params=dict(
            threadId=self.thread, turnId=self.turn, tokenUsage={"last": {"outputTokens": 14}})))
        self.event("turn/completed", "completed")
        receipt = json.loads((self.session.receipt / "terminal").read_text())
        self.assertEqual(receipt["turn"], self.turn)
        self.assertEqual(receipt["max_reported_output_tokens"], 14)
        with self.assertRaises(bridge.Hold):
            bridge.Session(self.path, self.job)
        self.session = bridge.Session(self.path, dict(self.job, execution=identity()))
        self.start(resume=True)
        self.dispatch()

    def test_no_replay_after_disconnect_or_failed_turn(self):
        self.start()
        self.dispatch()
        self.assertRaises(bridge.Hold, self.dispatch)
        new = dict(self.job, execution=identity())
        self.assertRaises(bridge.Hold, bridge.Session, self.path, new)
        self.event("turn/started", "inProgress")
        self.event("turn/completed", "failed")
        self.assertRaises(bridge.Hold, bridge.Session, self.path, new)

    def test_no_thread_replacement(self):
        self.start()
        self.session = bridge.Session(self.path, dict(self.job, execution=identity()))
        self.assertRaises(bridge.Hold, self.start)
        self.thread = identity()
        self.assertRaises(bridge.Hold, self.start, True)

    def test_reject_wrong_model_effort_provider_tier_or_permissions(self):
        for change in (dict(model="other"), dict(reasoningEffort="low"),
                       dict(modelProvider="other"), dict(serviceTier="fast"),
                       dict(approvalPolicy="never"), dict(approvalsReviewer="user"),
                       dict(sandbox={"type": "workspaceWrite"}),
                       dict(sandbox={"type": "readOnly", "networkAccess": True})):
            with self.subTest(change=change):
                self.assertRaises(bridge.Hold, self.start, **change)
                self.assertRaises(bridge.Hold, self.dispatch)

    def test_reject_wrong_account_api_keys_and_nonchat(self):
        self.assertRaises(bridge.Hold, self.account, "apiKey")
        self.assertRaises(bridge.Hold, self.account, email="wrong@example.invalid")
        for method in ("thread/fork", "thread/goal/set", "account/login/start", "review/start"):
            self.assertRaises(bridge.Hold, self.request, method)

    def test_terminal_must_be_exact(self):
        self.start()
        self.dispatch()
        self.event("turn/started", "inProgress")
        self.turn = identity()
        self.assertRaises(bridge.Hold, self.event, "turn/completed", "completed")
        self.assertTrue(self.session.intent.exists())

    def test_git_pin_and_no_working_tree_copy(self):
        repo = self.path / "fixture"
        def git(*args):
            return subprocess.check_output(["git", "-C", repo, *args], text=True).strip()
        repo.mkdir()
        git("init", "-q", "-b", "vk/test")
        (repo / "tiny.txt").write_text("tracked")
        git("add", "tiny.txt")
        git("-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-qm", "fixture")
        head = git("rev-parse", "HEAD")
        files = bridge.snapshot(repo, "vk/test", head)
        tree = self.path / "snapshot"
        bridge.materialize(tree, files)
        self.assertEqual((tree / "tiny.txt").read_text(), "tracked")
        self.assertFalse((tree / ".git").exists())
        self.assertRaises(bridge.Hold, bridge.snapshot, repo, "vk/wrong", head)
        self.assertRaises(bridge.Hold, bridge.snapshot, repo, "vk/test", "0" * 40)
        (repo / "untracked").touch()
        self.assertRaises(bridge.Hold, bridge.snapshot, repo, "vk/test", head)

    def test_paths_and_frames(self):
        for path in ("../x", "/outside", ".git/config", "dir/.env", "a//b"):
            self.assertFalse(bridge.safe_path(path))
        with self.assertRaises(bridge.Hold):
            bridge.receive(io.BytesIO(b'{"id":1}'))

    def test_ssh_bootstrap_read_ahead_and_bidirectional_stdio(self):
        # Native stand-in echoes one initialized frame, then closes its stream.
        # Hold the upstream pipe open until the supervised child exits.
        import os
        read, write = os.pipe()
        with os.fdopen(read, "rb") as source, os.fdopen(write, "wb") as writer:
            writer.write(b'{"bootstrap":true}\n{"method":"initialized"}\n')
            writer.flush()
            self.assertTrue(bridge.receive(source)["bootstrap"])
            out = io.BytesIO()
            with patch("sys.stdout", new=type("Output", (), {"buffer": out})):
                bridge.supervise(
                    [sys.executable, "-I", "-c", "import sys;print(sys.stdin.readline().strip())"],
                    source=source, cwd=self.path, session=self.session, env={})
            self.assertEqual(json.loads(out.getvalue()), {"method": "initialized"})

    def test_child_resource_receipt(self):
        self.start()
        self.dispatch()
        self.event("turn/started", "inProgress")
        with patch.object(bridge, "pump", side_effect=lambda child, **kw: child.wait(timeout=3)):
            bridge.supervise([sys.executable, "-I", "-c", "pass"],
                             cwd=self.path, session=self.session, env={})
        data = json.loads((self.session.receipt / "resources").read_bytes())
        self.assertEqual(data["turn"], self.turn)
        self.assertGreater(data["largest_child_peak_kib"], 0)
        self.assertGreater(data["elapsed_s"], 0)
        self.assertGreaterEqual(data["child_cpu_s"], 0)

    def test_no_provider_reroute(self):
        self.assertRaises(bridge.Hold, self.session.response, {"method": "model/rerouted"})

    def test_git_symlink_rejected(self):
        repo = self.path / "linkrepo"
        repo.mkdir()
        def git(*args):
            return subprocess.check_output(["git", "-C", repo, *args], text=True).strip()
        git("init", "-q", "-b", "vk/test")
        (repo / "link").symlink_to("/nonexistent")
        git("add", "link")
        git("-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-qm", "fixture")
        self.assertRaises(bridge.Hold, bridge.snapshot, repo, "vk/test", git("rev-parse", "HEAD"))

    def test_budget_veto(self):
        now = dt.datetime.now(dt.timezone.utc)
        stamp = dict(fresh=True, observedAt=now.isoformat(),
                     expiresAt=(now + dt.timedelta(seconds=25)).isoformat())
        body = dict(**stamp, contractVersion="account-credit-budget-v1", scope="all-account-use",
                    unit="credit", weeklyCredits=dict(**stamp, unit="credit", overnight=None, contractVersion="weekly-credit-allocation-v1"),
                    normalAllowance=dict(fresh=True, weekly=dict(usedPercent=30)),
                    admission=dict(stopLaunchingMoreTurns=False))
        self.assertTrue(admission.budget_seconds(body, now, 20))
        self.assertFalse(admission.budget_seconds(body, now + dt.timedelta(seconds=60), 20))
        for decision in (True, "false", 0):
            body["admission"]["stopLaunchingMoreTurns"] = decision
            self.assertFalse(admission.budget_seconds(body, now, 20))
        self.assertFalse(admission.budget_seconds({}, now, 20))
