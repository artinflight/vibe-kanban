import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import uuid

import ordinary


class OrdinaryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "fixture.sqlite"
        self.job = dict(workspace=str(uuid.uuid4()), session=str(uuid.uuid4()),
                        execution=str(uuid.uuid4()))
        self.ids = [uuid.UUID(x).bytes for x in self.job.values()]
        self.owners = sorted([str(uuid.uuid4()), str(uuid.uuid4())])
        conn = sqlite3.connect(self.db)
        self.addCleanup(conn.close)
        conn.executescript("""
            CREATE TABLE workspaces(id, task_id, branch, archived, worktree_deleted);
            CREATE TABLE projects(id, archived);
            CREATE TABLE tasks(id, project_id);
            CREATE TABLE sessions(id, workspace_id, executor);
            CREATE TABLE execution_processes(id, session_id, status, run_reason, dropped);
            CREATE TABLE workspace_repos(workspace_id, repo_id);
            CREATE TABLE project_repos(repo_id, project_id);
        """)
        w, s, e = self.ids
        for owner in self.owners:
            project = uuid.UUID(owner).bytes
            conn.execute("INSERT INTO projects VALUES(?,0)", (project,))
            conn.execute("INSERT INTO project_repos VALUES(1,?)", (project,))
        conn.execute("INSERT INTO tasks VALUES(1,?)", (project,))
        conn.execute("INSERT INTO workspaces VALUES(?,1,'vk/test',0,0)", (w,))
        conn.execute("INSERT INTO sessions VALUES(?,?,'CODEX')", (s, w))
        conn.execute("INSERT INTO execution_processes VALUES(?,?,'running','codingagent',0)", (e, s))
        conn.execute("INSERT INTO workspace_repos VALUES(?,1)", (w,))
        conn.commit()
        self.conn = conn

    def test_all_projects_and_exact_execution(self):
        self.assertEqual(ordinary.projects(self.job, "vk/test", self.db), self.owners)
        for field in self.job:
            wrong = {**self.job, field: str(uuid.uuid4())}
            self.assertRaises(RuntimeError, ordinary.projects, wrong, "vk/test", self.db)
        self.assertRaises(RuntimeError, ordinary.projects, self.job, "vk/wrong", self.db)
        self.conn.execute("UPDATE execution_processes SET status='completed'")
        self.conn.commit()
        self.assertRaises(RuntimeError, ordinary.projects, self.job, "vk/test", self.db)

    def test_unlinked_project_and_ambiguous_repo(self):
        self.conn.execute("INSERT INTO workspace_repos VALUES(?,2)", (self.ids[0],))
        self.conn.commit()
        self.assertRaises(RuntimeError, ordinary.projects, self.job, "vk/test", self.db)
        self.conn.execute("DELETE FROM workspace_repos WHERE repo_id=2")
        self.conn.execute("DELETE FROM project_repos WHERE project_id IN (SELECT project_id FROM tasks)")
        self.conn.commit()
        self.assertRaises(RuntimeError, ordinary.projects, self.job, "vk/test", self.db)

    def test_ordinary_decision_only(self):
        policy = self.root / "policy.json"
        (self.root / "agent-budget.py").touch(mode=0o600)
        with (patch.object(ordinary, "POLICY", policy),
              patch.object(ordinary, "projects", return_value=self.owners),
              patch.object(ordinary.subprocess, "check_output", return_value=b"hold") as call):
            self.assertRaises(RuntimeError, ordinary.verify, self.job, "vk/test")
            call.return_value = b"allow\n"
            ordinary.verify(self.job, "vk/test")
            args = call.call_args.args[0]
            self.assertEqual(args[5:], ["ordinary", self.job["session"], "-", "0", "0", *self.owners])

    def test_reserve_policy_trust_and_limits(self):
        policy = self.root / "policy.json"
        for bp in [True, -1, 10001, 2000.5, "2000"]:
            policy.write_text(json.dumps(dict(version=1, reserveBp=bp)))
            self.assertRaises(RuntimeError, ordinary.reserve, policy)
        policy.write_text(json.dumps(dict(version=1, reserveBp=2000)))
        policy.chmod(0o600)
        self.assertEqual(ordinary.reserve(policy), 20)
        link = self.root / "link"
        link.symlink_to(policy)
        self.assertRaises(OSError, ordinary.reserve, link)
        policy.chmod(0o666)
        self.assertRaises(RuntimeError, ordinary.reserve, policy)
