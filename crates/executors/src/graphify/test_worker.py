"""Offline tests use the exact locked Graphify environment for real parsing."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import uuid
from unittest.mock import patch

import worker


class GraphTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cache = self.root / "cache"
        self.cache.mkdir()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        (self.repo / "caller.py").write_text("from dep import target\ndef caller():\n    return target()\n")
        (self.repo / "dep.py").write_text("def target():\n    return 7\n")
        self.git("add", ".")
        self.git("-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                 "commit", "-qm", "fixture")
        self.base = {"repo": "one", "tree": None, "path": str(self.repo)}
        home = patch.object(worker, "HOME", self.cache)
        home.start()
        self.addCleanup(home.stop)
        install = patch.object(worker, "install")
        install.start()
        self.addCleanup(install.stop)
        self.db = worker.database()
        self.addCleanup(self.db.close)

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.repo, *args])

    def test_worktree_reuse_and_isolation(self):
        other = self.root / "other"
        self.git("worktree", "add", "-qb", "feature", str(other))
        job = dict(self.base, path=str(other), tree="feature")
        worker.refresh(self.db, self.base)
        with patch.object(worker, "extract", side_effect=AssertionError):
            worker.refresh(self.db, job)
        rows = worker.query(self.db, job, "target")
        self.assertIn(["caller.py", "caller()", "calls", "dep.py", "target()"], rows)
        file = other / "dep.py"
        orig = file.stat()
        file.write_text("def edited():\n    return 8\n")
        os.utime(file, ns=(orig.st_atime_ns, orig.st_mtime_ns))
        self.assertEqual(worker.query(self.db, job, "target"), [])
        worker.refresh(self.db, job)
        self.assertIn("edited()", str(worker.query(self.db, job, "edited")))
        self.assertEqual(worker.query(self.db, self.base, "target"), rows)
        self.assertEqual(self.git("status", "--porcelain"), b"")
        self.assertEqual(len(worker.status(self.db, "one")["trees"]), 2)

    def test_live_snapshots_survive_history_trim(self):
        # More than twelve distinct branches can all be live at the same time.
        with self.db:
            for i in range(90):
                digest = f"snapshot-{i}"
                self.db.execute("INSERT INTO graphs VALUES(?,?,?,?,?,?,?,?)",
                                ("one", digest, i, 1, 1, 1, 0, b""))
                self.db.execute("INSERT INTO sources VALUES(?,?,?)", ("one", digest, b""))
                if i < 65:
                    self.db.execute("INSERT INTO health VALUES(?,?,?,unixepoch(),?)",
                                    ("one", f"tree-{i}", "ready", digest))
            worker.retain(self.db, "one")
        self.assertEqual(self.db.execute("SELECT count(*) FROM graphs").fetchone()[0], 77)
        self.assertEqual(self.db.execute("SELECT count(*) FROM sources").fetchone()[0], 77)
        self.assertTrue(all(t["state"] == "ready" for t in worker.status(self.db, "one")["trees"]))

    def test_alias_must_be_registered_by_the_same_repo(self):
        other = self.root / "registered"
        self.git("worktree", "add", "-qb", "feature", str(other))
        alias = self.root / "alias"
        alias.symlink_to(other, target_is_directory=True)
        job = dict(self.base, path=str(alias), tree="linked", registered=str(self.repo))
        worker.refresh(self.db, job)
        self.assertTrue(worker.query(self.db, job, "target"))
        alias.unlink()
        alias.symlink_to(self.cache, target_is_directory=True)
        with self.assertRaises(ValueError):
            worker.query(self.db, job, "target")
        worker.refresh(self.db, job)
        self.assertEqual(worker.status(self.db, "one")["trees"][0]["state"], "unavailable")

    def test_generic_followup_gets_real_dependencies_but_missing_symbol_stays_empty(self):
        worker.refresh(self.db, self.base)
        self.assertFalse(worker.query(self.db, self.base, "unrelated"))
        rows = worker.query(self.db, self.base, "continue", metadata={})
        self.assertTrue(rows)
        self.assertTrue(all(len(row) == 5 and row[0] != row[3] for row in rows))
        self.assertEqual(worker.query(self.db, self.base, ""), rows)

    def test_portable_verification_beyond_128_files_and_dirty_bytes(self):
        for index in range(130):
            (self.repo / f"test file {index}.py").write_text("x = 1")
        self.git("add", ".")
        self.git("-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                 "commit", "-qm", "large")
        head = self.git("rev-parse", "HEAD").decode().strip()
        blobs = ("sha1" if len(head) == 40 else "sha256", {})
        worker.inventory(self.repo, blobs=blobs)
        self.assertGreater(len(blobs[1]), 128)
        self.assertEqual(worker.verified_commit(self.repo, head, blobs[1]), head)
        (self.repo / "test file 129.py").write_text("x = 2")
        worker.inventory(self.repo, blobs=blobs)
        self.assertIsNone(worker.verified_commit(self.repo, head, blobs[1]))

    def test_staged_untracked_ignored_deleted_and_branch(self):
        worker.refresh(self.db, self.base)
        self.git("switch", "-qc", "test")
        new = self.repo / "new.py"
        new.write_text("def added():\n    pass\n")
        info = {}
        self.assertEqual(worker.query(self.db, self.base, "target", metadata=info),
                         [["dep.py", "target()"]])
        self.assertEqual(info["state"], "declarations")
        self.assertFalse(worker.query(self.db, self.base, "added"))
        worker.refresh(self.db, self.base)
        self.assertIn("added()", str(worker.query(self.db, self.base, "added")))
        self.git("add", "new.py")
        new.write_text("def newer():\n    pass\n")
        self.assertFalse(worker.query(self.db, self.base, "added"))
        worker.refresh(self.db, self.base)
        self.assertIn("newer()", str(worker.query(self.db, self.base, "newer")))
        new.unlink()
        (self.repo / ".gitignore").write_text("ignored.py\n")
        (self.repo / ".graphifyignore").write_text("private.py\n")
        for name in ["ignored.py", "private.py", "credentials.json"]:
            (self.repo / name).write_text("secret")
        (self.repo / "escape.py").symlink_to(self.root / "outside")
        (self.root / "outside").write_text("def outside(): pass")
        self.assertEqual(len(worker.inventory(self.repo)[1]), 2)
        worker.refresh(self.db, self.base)
        self.assertNotIn("newer", str(worker.query(self.db, self.base, "newer")))
        self.assertEqual(len(worker.status(self.db, "one")["trees"]), 1)

    def test_portable_rows_require_exact_commit_bytes(self):
        worker.refresh(self.db, self.base)
        verified = {}
        with patch.object(worker, "verified_commit", side_effect=AssertionError):
            self.assertTrue(worker.query(self.db, self.base, "target", verified))
        self.assertEqual(verified["commit"], self.git("rev-parse", "HEAD").decode().strip())
        self.git("-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                 "commit", "--allow-empty", "-qm", "new head")
        self.assertTrue(worker.query(self.db, self.base, "target", verified))
        self.assertIsNone(verified["commit"])
        worker.refresh(self.db, self.base)
        self.assertTrue(worker.query(self.db, self.base, "target", verified))
        self.assertEqual(verified["commit"], self.git("rev-parse", "HEAD").decode().strip())
        (self.repo / "dep.py").write_text("def private(): pass")
        worker.refresh(self.db, self.base)
        self.assertTrue(worker.query(self.db, self.base, "private", verified))
        self.assertIsNone(verified["commit"])

    def test_concurrent_change_and_lock(self):
        with worker.writer(), self.assertRaises(OSError):
            worker.refresh(self.db, self.base)
        def change(*_):
            (self.repo / "dep.py").write_text("def changed(): pass")
            return 0, 0, 0, b""
        with patch.object(worker, "extract", side_effect=change):
            worker.refresh(self.db, self.base)
        self.assertEqual(worker.status(self.db, "one")["trees"][0]["state"], "changed")
        self.assertFalse(worker.query(self.db, self.base, "target"))

    def test_low_disk_reuses_only_matching_graph(self):
        worker.refresh(self.db, self.base)
        with patch.object(worker.shutil, "disk_usage") as disk, \
                patch.object(worker, "extract", side_effect=AssertionError):
            disk.return_value.free = 0
            worker.refresh(self.db, self.base)
            self.assertEqual(worker.status(self.db, "one")["trees"][0]["state"], "ready")
            (self.repo / "dep.py").write_text("def modified(): pass")
            worker.refresh(self.db, self.base)
            self.assertEqual(worker.status(self.db, "one")["trees"][0]["state"], "low_disk")
            self.assertFalse(worker.query(self.db, self.base, "target"))
            self.assertEqual(worker.query(self.db, self.base, "caller"), [["caller.py", "caller()"]])
            (self.repo / ".graphifyignore").write_text("caller.py\n")
            self.assertFalse(worker.query(self.db, self.base, "caller"))

    def test_non_linux_receipts_use_local_worker_directory(self):
        repo, execution = str(uuid.uuid4()), str(uuid.uuid4())
        with patch.object(worker.sys, "platform", "win32"), \
                patch.dict(os.environ, VK_EXECUTION_PROCESS_ID=execution):
            self.assertTrue(worker.note_query(repo, True))
            self.assertEqual(worker.receipt(repo, execution, True).parent, self.cache)
            self.assertTrue(worker.consume(repo, execution, True))
            self.assertFalse(worker.consume(repo, execution, True))

    def test_ranking_omits_prose_and_unrelated_edges(self):
        nodes = {"a": ["a.py", "a.py"], "b": ["a.py", "target()"],
                 "c": ["a.py", "target target"], "d": ["a.py", "target"]}
        edges = [["a", "contains", "b"], ["a", "contains", "c"], ["a", "rationale_for", "d"]]
        data = worker.zlib.compress(json.dumps([nodes, edges]).encode())
        self.assertEqual(worker.rank(data, "target"), [["a.py", "a.py", "contains", "a.py", "target()"]])
        self.assertEqual(worker.rank(data, "unrelated"), [])

    @unittest.skipUnless(worker.sys.platform.startswith("linux"), "Linux sandbox receipts")
    def test_sandbox_cli_records_hit_without_opening_cache_for_write(self):
        repo, execution = str(uuid.uuid4()), str(uuid.uuid4())
        worker.refresh(self.db, dict(self.base, repo=repo))
        with patch.dict(os.environ, VK_EXECUTION_PROCESS_ID=execution), \
                patch("sys.argv", ["worker.py", repo, "target"]), \
                contextlib.chdir(self.repo), \
                patch.object(worker, "database", wraps=worker.database) as connect:
            self.assertTrue(worker.main())
            connect.assert_called_once_with(read_only=True)
        worker.record(self.db, [[repo, execution, False, 0, 200, 0, "a", None, "not_ready"]])
        self.assertEqual(worker.status(self.db, repo)["delivery"][0]["answered"], 1)

    @unittest.skipUnless(worker.sys.platform.startswith("linux"), "Linux sandbox receipts")
    def test_read_only_query_receipts_are_per_turn_and_idempotent(self):
        repo, first, second = (str(uuid.uuid4()) for _ in range(3))
        self.assertIsNone(worker.receipt("../x", first, True))
        with patch.dict(os.environ, VK_EXECUTION_PROCESS_ID=first):
            self.assertTrue(worker.note_query(repo, False))
            self.assertTrue(worker.note_query(repo, True))
            self.assertTrue(worker.note_query(repo, True))
        with patch.dict(os.environ, VK_EXECUTION_PROCESS_ID=second):
            self.assertTrue(worker.note_query(repo, False))
        runs = [[repo, first, False, 0, 400, 30, "model", "match", "cold"],
                [repo, second, True, 30, 300, 20, "model", "match", "ready"]]
        worker.record(self.db, runs)
        worker.record(self.db, runs)
        report = worker.status(self.db, repo)
        self.assertEqual(report["delivery"], [
            dict(state="cold", runs=1, queried=1, answered=1),
            dict(state="ready", runs=1, queried=1, answered=0)])
        self.assertFalse(report["comparisons"])
        self.assertFalse(worker.receipt(repo, first, True).exists())

    def test_token_differences_need_both_measured_cohorts(self):
        worker.record(self.db, [
            ["one", "1", False, 0, 100, 20, "a", "same"],
            ["one", "2", True, 30, 60, 10, "b", "same"],
            ["one", "3", True, 30, None, None, "a", "same"],
            ["one", "4", True, 30, 10, 0, "a", "other"],
        ])
        self.assertEqual(worker.status(self.db, "one")["comparisons"], [])
        run = ["one", "5", True, 30, 70, 10, "a", "same"]
        worker.record(self.db, [run, run])
        report = worker.status(self.db, "one")
        self.assertEqual(sum(r["runs"] for r in report["runs"]), 5)
        self.assertEqual(report["comparisons"], [{"model": "a", "tasks": 1, "difference": 30}])

    def test_progress_does_not_corrupt_transport(self):
        def extract_with_progress():
            print("AST cache: 1/2")
            return None
        with patch.object(worker, "main", extract_with_progress), \
                patch("sys.stdout", new_callable=io.StringIO) as output, \
                patch("sys.stderr", new_callable=io.StringIO) as diagnostics:
            worker.respond()
        self.assertIsNone(json.loads(output.getvalue()))
        self.assertIn("AST cache", diagnostics.getvalue())

    def test_fail_open_and_recovery(self):
        with patch.object(worker, "install", side_effect=OSError), self.assertRaises(OSError):
            worker.refresh(self.db, self.base)
        self.assertEqual(worker.status(self.db, "one")["trees"][0]["state"], "unavailable")
        worker.refresh(self.db, self.base)
        self.assertTrue(worker.query(self.db, self.base, "target"))
        self.assertFalse(worker.query(self.db, dict(self.base, repo="two"), "target"))
        self.assertNotIn("caller.py", json.dumps(worker.status(self.db, "one")))


if __name__ == "__main__":
    unittest.main()
