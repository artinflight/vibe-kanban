import fcntl
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
import uuid

from reconcile_archive_queue import CAPACITY_ERROR, OWNER_ERROR, identity, reconcile


class Busy(RuntimeError):
    pass


class Custody:
    def __init__(self, root, workspace, *, exclusive):
        self.path = Path(root) / (workspace + ".lock")
        self.exclusive = exclusive

    def __enter__(self):
        self.stream = self.path.open("ab")
        try:
            flag = fcntl.LOCK_EX if self.exclusive else fcntl.LOCK_SH
            fcntl.flock(self.stream, flag | fcntl.LOCK_NB)
        except BlockingIOError as error:
            self.stream.close()
            raise Busy from error
        return self

    def __exit__(self, *_):
        self.stream.close()

    def check(self):
        assert not self.stream.closed


class ArchiveQueue(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.receipts, self.pool, self.custody = root / "receipts", root / "pool", root / "custody"
        for directory in (self.receipts, self.pool, self.custody):
            directory.mkdir(mode=0o700)
        self.alias = root / "alias"
        self.alias.symlink_to(self.pool)
        info = self.alias.lstat()
        self.policy = dict(alias=str(self.alias), pool=str(self.pool),
                           alias_identity=[info.st_dev, info.st_ino, info.st_ctime_ns],
                           pool_identity=identity(self.pool), custody_root=str(self.custody),
                           codex_limit=8)
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE workspaces(id BLOB PRIMARY KEY, container_ref TEXT, archived INT, worktree_deleted INT);
            CREATE TABLE sessions(id BLOB PRIMARY KEY, workspace_id BLOB, executor TEXT);
            CREATE TABLE execution_processes(id BLOB PRIMARY KEY, session_id BLOB, status TEXT);
            CREATE TABLE workspace_archive_state(workspace_id BLOB, phase TEXT);
            CREATE TABLE workspace_archive_reads(workspace_id BLOB);
            CREATE TABLE workspace_archive_generations(workspace_id BLOB);
            CREATE TABLE workspace_archive_inputs(
                request_id BLOB PRIMARY KEY, session_id BLOB, workspace_id BLOB, state TEXT,
                execution_id BLOB, error TEXT, payload TEXT, updated_at TEXT
            );
            CREATE TABLE storage_alert_batches(workspace_id BLOB, latest_attempt_id BLOB);
            CREATE TABLE storage_alert_attempts(attempt_id BLOB, state TEXT, execution_id BLOB);
        """)

    def workspace(self, *, canonical=True, archived=0, exists=True):
        workspace, session = uuid.uuid4(), uuid.uuid4().bytes
        name = workspace.hex[:4] + "-fixture"
        if exists:
            (self.pool / name).mkdir()
        path = (self.pool if canonical else self.alias) / name
        self.db.execute("INSERT INTO workspaces VALUES (?,?,?,0)", (workspace.bytes, str(path), archived))
        self.db.execute("INSERT INTO sessions VALUES (?,?,'CODEX')", (session, workspace.bytes))
        return workspace.bytes, session

    def input(self, workspace, session, *, state="held", error="ownership", reset=False):
        request, reservation = uuid.uuid4().bytes, uuid.uuid4()
        if error == "ownership":
            error = OWNER_ERROR + json.dumps(dict(
                version=2, state="blocked", workspace=str(uuid.UUID(bytes=workspace)),
                turn=str(reservation), code="ownership_changed", action="refresh_exact_owner_checkpoint",
                provider_started=False, coverage_verified=False,
            ))
        payload = json.dumps({"prompt": "original", "executor_config": {"model": "fixture"},
                              "retry_process_id": "history" if reset else None})
        self.db.execute(
            "INSERT INTO workspace_archive_inputs VALUES (?,?,?,?,?,?,?,?)",
            (request, session, workspace, state, reservation.bytes if state == "held" else None,
             error if state == "held" else None, payload, "2000-01-01T00:00:00Z"),
        )
        return request, reservation.bytes, payload

    def read(self, request):
        return tuple(self.db.execute(
            "SELECT state, execution_id, error, payload FROM workspace_archive_inputs WHERE request_id=?",
            (request,),
        ).fetchone())

    def path(self, workspace):
        return Path(self.db.execute("SELECT container_ref FROM workspaces WHERE id=?", (workspace,)).fetchone()[0])

    def tick(self, *, units=0, apply=True):
        return reconcile(self.db, self.policy, Custody, Busy, self.receipts, units, apply)

    def test_rescues_each_workspace_and_preserves_payload_and_order(self):
        workspaces = [self.workspace() for _ in range(3)]
        for workspace, session in workspaces:
            self.input(workspace, session)
            self.input(workspace, session, error="manual review")
        self.assertEqual(self.tick(apply=False), {"ownership": 3})
        self.assertEqual(self.tick(), {"ownership": 3})
        self.assertEqual(len(list(self.receipts.iterdir())), 3)
        for workspace, _ in workspaces:
            self.assertEqual(self.path(workspace).parent, self.alias)
            rows = self.db.execute(
                "SELECT request_id FROM workspace_archive_inputs WHERE workspace_id=? ORDER BY rowid", (workspace,),
            ).fetchall()
            self.assertEqual(self.read(rows[0][0])[:3], ("ready", None, None))
            self.assertEqual(self.read(rows[1][0])[0], "held")
            self.assertEqual(json.loads(self.read(rows[0][0])[3])["executor_config"], {"model": "fixture"})
        self.assertFalse(self.tick())

    def test_ownership_receipt_consumed_once_and_uncertain_execution_preserved(self):
        workspace, session = self.workspace()
        first, reservation, payload = self.input(workspace, session)
        error = self.read(first)[2]
        self.assertEqual(self.tick(), {"ownership": 1})
        self.db.execute("UPDATE workspace_archive_inputs SET state='held',execution_id=?,error=? WHERE request_id=?",
                        (reservation, error, first))
        self.assertEqual(self.tick(), {"canonicalize": 1})
        self.assertEqual(self.read(first), ("held", reservation, error, payload))
        workspace, session = self.workspace()
        request, reservation, _ = self.input(workspace, session)
        self.db.execute("INSERT INTO execution_processes VALUES (?,?,'failed')", (reservation, session))
        self.assertFalse(self.tick())
        self.assertEqual(self.read(request)[0], "held")

    def test_capacity_and_storage_holds_release_only_when_eligible(self):
        workspace, session = self.workspace()
        request, _, _ = self.input(workspace, session, error=CAPACITY_ERROR)
        self.assertFalse(self.tick(units=8))
        owner = uuid.uuid4().bytes
        self.db.execute("INSERT INTO storage_alert_batches VALUES (?,?)", (workspace, owner))
        self.db.execute("INSERT INTO storage_alert_attempts VALUES (?,'in_flight',NULL)", (owner,))
        self.assertFalse(self.tick(units=7))
        self.db.execute("UPDATE storage_alert_attempts SET state='rejected'")
        self.assertEqual(self.tick(units=7), {"capacity": 1})
        self.assertEqual(self.read(request)[0], "ready")

    def test_archival_custody_and_running_execution_hold_path(self):
        for phase in ("preparing", "verified", "retiring", "cold", "restoring"):
            workspace, session = self.workspace()
            request, _, _ = self.input(workspace, session)
            self.db.execute("INSERT INTO workspace_archive_state VALUES (?,?)", (workspace, phase))
            self.assertFalse(self.tick())
            self.assertEqual(self.read(request)[0], "held")
        workspace, session = self.workspace()
        request, _, _ = self.input(workspace, session)
        with Custody(self.custody, str(uuid.UUID(bytes=workspace)), exclusive=False):
            self.assertEqual(self.tick(), {"busy": 1})
        self.assertEqual(self.read(request)[0], "held")
        self.db.execute("INSERT INTO execution_processes VALUES (?,?,'running')", (uuid.uuid4().bytes, session))
        self.assertFalse(self.tick())

    def test_ready_after_restore_stages_existing_checkout_then_releases_path(self):
        workspace, session = self.workspace()
        request, _, _ = self.input(workspace, session, state="waiting_restore")
        self.db.execute("INSERT INTO workspace_archive_state VALUES (?,'restoring')", (workspace,))
        self.db.execute("INSERT INTO workspace_archive_generations VALUES (?)", (workspace,))
        self.assertFalse(self.tick())
        self.db.execute("UPDATE workspace_archive_state SET phase='active'")
        self.db.execute("UPDATE workspace_archive_inputs SET state='ready' WHERE request_id=?", (request,))
        self.assertEqual(self.tick(), {"prepare": 1})
        self.assertEqual(self.path(workspace).parent, self.alias)
        self.db.execute("UPDATE workspace_archive_inputs SET state='dispatching' WHERE request_id=?", (request,))
        self.assertFalse(self.tick())
        execution = uuid.uuid4().bytes
        self.db.execute("UPDATE workspace_archive_inputs SET state='dispatched',execution_id=? WHERE request_id=?",
                        (execution, request))
        self.db.execute("INSERT INTO execution_processes VALUES (?,?,'running')", (execution, session))
        self.assertFalse(self.tick())
        self.db.execute("UPDATE execution_processes SET status='completed'")
        self.assertEqual(self.tick(), {"canonicalize": 1})
        self.assertEqual(self.path(workspace).parent, self.pool)

    def test_unrecognized_paths_and_explicit_reset_requests_stay_held(self):
        workspace, session = self.workspace(exists=False)
        self.input(workspace, session)
        self.assertFalse(self.tick())
        workspace, session = self.workspace()
        self.input(workspace, session, reset=True)
        self.assertFalse(self.tick())
        self.assertEqual(self.path(workspace).parent, self.pool)

    def test_archived_aliases_normalize_and_existing_exclusions_are_preserved(self):
        archived, _ = self.workspace(canonical=False, archived=1)
        excluded, _ = self.workspace(canonical=False)
        self.policy["excluded_workspaces"] = [str(uuid.UUID(bytes=excluded))]
        self.assertEqual(self.tick(), {"canonicalize": 1})
        self.assertEqual(self.path(archived).parent, self.pool)
        self.assertEqual(self.path(excluded).parent, self.alias)


if __name__ == "__main__":
    unittest.main()
