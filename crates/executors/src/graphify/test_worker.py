"""Offline tests use the exact locked Graphify environment for real parsing."""
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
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

    def test_staged_untracked_ignored_deleted_and_branch(self):
        worker.refresh(self.db, self.base)
        self.git("switch", "-qc", "test")
        new = self.repo / "new.py"
        new.write_text("def added():\n    pass\n")
        self.assertFalse(worker.query(self.db, self.base, "target"))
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
