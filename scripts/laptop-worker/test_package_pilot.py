import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
import uuid

import package_pilot as package


class PackageTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = str(uuid.uuid4())
        self.request = str(uuid.uuid4())

    def test_environment_is_single_pin_and_cannot_inject_settings(self):
        args = [self.root, self.request, self.project, self.root, "a"*40, "b"*64]
        line = package.render(*args)
        self.assertEqual(line.count("\n"), 1)
        self.assertTrue(line.startswith(f"{package.KEY}='{self.request}="))
        self.assertEqual(json.loads(line.split("=", 2)[2][:-2])["project"], self.project)
        for index, value in ((3, Path("/tmp/'\nOTHER=1")), (1, str(uuid.UUID(int=0))),
                             (4, "short"), (5, "")):
            altered = args.copy()
            altered[index] = value
            self.assertRaises(ValueError, package.render, *altered)

    def test_source_drift_or_writable_script_is_rejected(self):
        for name in package.RUNTIME:
            copy = self.root / name
            copy.write_bytes((package.SOURCE / name).read_bytes())
            copy.chmod(0o400)
        package.verify_source(self.root)
        copy.chmod(0o600)
        self.assertRaises(ValueError, package.verify_source, self.root)
        copy.write_bytes(b"changed")
        copy.chmod(0o400)
        self.assertRaises(ValueError, package.verify_source, self.root)

    def test_scope_rejects_unknown_and_used_requests(self):
        db = self.root / "isolated.sqlite"
        conn = sqlite3.connect(db)
        self.addCleanup(conn.close)
        conn.executescript("""
            CREATE TABLE repos(id,path,default_working_dir);
            CREATE TABLE projects(id,archived,remote_project_id);
            CREATE TABLE project_repos(project_id,repo_id);
            CREATE TABLE issue_workflows(request_id);
        """)
        args = (self.root, self.project, self.request, db)
        self.assertRaises(ValueError, package.verify_scope, *args)
        project = uuid.UUID(self.project).bytes
        conn.execute("INSERT INTO projects VALUES(?,0,NULL)", (project,))
        conn.execute("INSERT INTO repos VALUES(1,?,NULL)", (str(self.root),))
        conn.execute("INSERT INTO project_repos VALUES(?,1)", (project,))
        conn.commit()
        package.verify_scope(*args)
        conn.execute("INSERT INTO issue_workflows VALUES(?)", (uuid.UUID(self.request).bytes,))
        conn.commit()
        self.assertRaises(ValueError, package.verify_scope, *args)
