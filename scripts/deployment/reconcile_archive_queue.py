#!/usr/bin/env python3
"""Maintain worktree registrations and release proven pre-launch revival holds.

Runs once per existing path-maintenance tick. The backend still restores payloads,
reserves executions, enforces admission, and dispatches the original requests.
"""
import argparse
from collections import Counter
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import runpy
import sqlite3
import stat
import subprocess
import uuid


OWNER_ERROR = "Ordinary admission needs attention: Execution readiness blocked: "
CAPACITY_ERROR = (
    "Ordinary admission needs attention: Conflict: "
    "Bounded continuation cannot be queued after failed admission"
)
BATCH_LIMIT = 128

WORKSPACE = """
    SELECT w.container_ref, w.archived, w.worktree_deleted, a.phase,
           EXISTS(SELECT 1 FROM workspace_archive_reads WHERE workspace_id=w.id) AS restoring,
           EXISTS(SELECT 1 FROM sessions s JOIN execution_processes e ON e.session_id=s.id
                  WHERE s.workspace_id=w.id AND e.status='running') AS running,
           EXISTS(SELECT 1 FROM workspace_archive_generations WHERE workspace_id=w.id) AS has_generation
    FROM workspaces w LEFT JOIN workspace_archive_state a ON a.workspace_id=w.id
    WHERE w.id=?
"""
HEADS = """
    SELECT i.request_id, i.session_id, i.state, i.execution_id, i.error, s.executor,
           i.updated_at
    FROM workspace_archive_inputs i JOIN sessions s ON s.id=i.session_id AND s.workspace_id=i.workspace_id
    WHERE i.workspace_id=? AND i.state NOT IN ('dispatched','cancelled')
      AND NOT EXISTS (
          SELECT 1 FROM workspace_archive_inputs older WHERE older.session_id=i.session_id
            AND older.rowid<i.rowid AND older.state NOT IN ('dispatched','cancelled')
      )
    ORDER BY i.rowid
"""
STORAGE_OWNER = """
    SELECT 1 FROM storage_alert_batches b JOIN storage_alert_attempts a ON a.attempt_id=b.latest_attempt_id
    WHERE b.workspace_id=?
      AND (a.state='in_flight' OR (a.state='accepted' AND (
          NOT EXISTS(SELECT 1 FROM execution_processes e WHERE e.id=a.execution_id)
          OR EXISTS(SELECT 1 FROM execution_processes e WHERE e.id=a.execution_id AND e.status='running')
      ))) LIMIT 1
"""


def identity(path):
    info = path.stat()
    return [info.st_dev, info.st_ino]


def preflight_paths(policy):
    alias = Path(policy["alias"])
    pool = Path(policy["pool"])
    info = alias.lstat()
    if (
        not stat.S_ISLNK(info.st_mode)
        or alias.parent.resolve(strict=True) != alias.parent
        or [info.st_dev, info.st_ino, info.st_ctime_ns] != policy["alias_identity"]
        or alias.readlink() != pool
        or pool.resolve(strict=True) != pool
        or identity(pool) != policy["pool_identity"]
    ):
        raise ValueError("Workspace pool identity changed")
    return alias, pool


def pair(raw, workspace, alias, pool):
    if not raw:
        return None
    path = Path(raw)
    if path.parent not in (alias, pool) or str(path) != raw:
        return None
    if not path.name.startswith(uuid.UUID(bytes=workspace).hex[:4] + "-"):
        return None
    serving, physical = alias / path.name, pool / path.name
    if physical.is_symlink() or serving.resolve() != physical or physical.resolve() != physical:
        return None
    if physical.exists() and (not physical.is_dir() or not serving.samefile(physical)):
        return None
    return serving, physical


def hold_kind(db, workspace, head):
    if head["state"] != "held" or not head["execution_id"]:
        return None
    if db.execute("SELECT 1 FROM execution_processes WHERE id=?", (head["execution_id"],)).fetchone():
        return None
    # A retry/reset can change the worktree before the executor admission check.
    # Leave those requests to their original owner even with a no-launch receipt.
    if db.execute(
        "SELECT 1 FROM workspace_archive_inputs WHERE request_id=? "
        "AND json_extract(payload, '$.retry_process_id') IS NULL",
        (head["request_id"],),
    ).fetchone() is None:
        return None
    error = head["error"] or ""
    if error == CAPACITY_ERROR and head["executor"] == "CODEX":
        return "capacity"
    if not error.startswith(OWNER_ERROR):
        return None
    try:
        report = json.loads(error[len(OWNER_ERROR):])
    except ValueError:
        return None
    if (
        isinstance(report, dict)
        and report.get("version") == 2
        and report.get("state") == "blocked"
        and report.get("workspace") == str(uuid.UUID(bytes=workspace))
        and report.get("turn") == str(uuid.UUID(bytes=head["execution_id"]))
        and report.get("code") == "ownership_changed"
        and report.get("action") == "refresh_exact_owner_checkpoint"
        and report.get("provider_started") is False
        and report.get("coverage_verified") is False
    ):
        return "ownership"
    return None


def select_workspaces(db, alias, excluded):
    rows = db.execute(
        """SELECT id FROM (
               SELECT w.id, 0 AS priority, min(i.rowid) AS ordinal
               FROM workspaces w JOIN workspace_archive_inputs i ON i.workspace_id=w.id
               WHERE w.archived=0 AND i.state IN ('held','ready','dispatching')
               GROUP BY w.id
               UNION ALL
               SELECT id, 1 AS priority, rowid AS ordinal FROM workspaces WHERE container_ref LIKE ?
           )
           GROUP BY id ORDER BY min(priority), min(ordinal)""",
        (str(alias) + "/%",),
    )
    return [row[0] for row in rows if row[0] not in excluded]


def decide(db, workspace, alias, pool, ownership_allowed, capacity_allowed):
    current = db.execute(WORKSPACE, (workspace,)).fetchone()
    if current is None or current["running"] or current["restoring"] or current["phase"] not in (None, "active"):
        return None
    paths = pair(current["container_ref"], workspace, alias, pool)
    if paths is None:
        return None
    serving, physical = paths
    raw = current["container_ref"]
    heads = db.execute(HEADS, (workspace,)).fetchall()
    in_flight = any(head["state"] == "dispatching" for head in heads)
    ready = any(head["state"] == "ready" for head in heads)
    eligible = not current["archived"] and not current["worktree_deleted"] and physical.is_dir()
    if eligible and not in_flight:
        for head in heads:
            kind = hold_kind(db, workspace, head)
            if (kind == "ownership" and ownership_allowed(head["request_id"])) or (
                kind == "capacity" and capacity_allowed(workspace, head["updated_at"])
            ):
                return raw, str(serving), head, kind
        if ready:
            if raw != str(serving):
                return raw, str(serving), None, "prepare"
            return None
    # Active-generation paths can safely return to the immutable physical name
    # used by the mover, after all execution and custody checks have passed.
    if raw == str(serving) and not in_flight and not ready:
        if current["has_generation"] and (current["phase"] != "active" or not physical.is_dir()):
            return None
        return raw, str(physical), None, "canonicalize"
    return None


def authorize(action, table, column, schema, trigger):
    allowed = {
        "workspaces": {"container_ref"},
        "workspace_archive_inputs": {"state", "execution_id", "error", "updated_at"},
    }
    if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_DELETE):
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_UPDATE and (schema != "main" or trigger or column not in allowed.get(table, ())):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def apply_decision(db, workspace, decision):
    previous, target, head, _ = decision
    if previous != target:
        result = db.execute(
            "UPDATE workspaces SET container_ref=? WHERE id=? AND container_ref=?",
            (target, workspace, previous),
        )
        if result.rowcount != 1:
            raise RuntimeError("Workspace registration changed")
    if head:
        result = db.execute(
            """UPDATE workspace_archive_inputs SET state='ready', execution_id=NULL, error=NULL,
                   updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
               WHERE request_id=? AND workspace_id=? AND session_id=? AND state='held'
                 AND execution_id=? AND error=?""",
            (head["request_id"], workspace, head["session_id"], head["execution_id"], head["error"]),
        )
        if result.rowcount != 1:
            raise RuntimeError("Saved input reservation changed")


def systemctl(*args):
    return subprocess.run(
        ["systemctl", "--user", *args], check=True, text=True, capture_output=True, timeout=5,
    ).stdout.strip()


def codex_slots(db, limit, running_units):
    running = db.execute(
        "SELECT count(*) FROM execution_processes e JOIN sessions s ON s.id=e.session_id "
        "WHERE e.status='running' AND s.executor='CODEX'"
    ).fetchone()[0]
    return max(running, running_units) < limit


def private_directory(path):
    info = path.lstat()
    if path.resolve(strict=True) != path or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Private recovery receipt directory required")


def record_ownership_retry(receipts, workspace, head):
    marker = receipts / str(uuid.UUID(bytes=head["request_id"]))
    data = dict(workspace=str(uuid.UUID(bytes=workspace)),
                execution=str(uuid.UUID(bytes=head["execution_id"])), reason="ownership_changed")
    # Reserve before publishing the retry. A crash in between leaves the saved
    # input held and the reason visible, so a later timer cannot replay blindly.
    fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(data, stream)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    fd = os.open(receipts, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def reconcile(db, policy, custody, busy, receipts, units, apply):
    alias, pool = preflight_paths(policy)
    excluded = {uuid.UUID(value).bytes for value in policy.get("excluded_workspaces", [])}
    totals = Counter()
    released_capacity = False
    changes = 0
    for workspace in select_workspaces(db, alias, excluded):
        def ownership_allowed(request):
            return not os.path.lexists(receipts / str(uuid.UUID(bytes=request)))

        def capacity_allowed(owner, last_attempt):
            if released_capacity or not codex_slots(db, policy["codex_limit"], units):
                return False
            if db.execute(STORAGE_OWNER, (owner,)).fetchone():
                return False
            return db.execute("SELECT julianday('now') > julianday(?) + 90.0/86400", (last_attempt,)).fetchone()[0]

        plan = decide(db, workspace, alias, pool, ownership_allowed, capacity_allowed)
        if plan is None:
            continue
        if changes >= BATCH_LIMIT:
            break
        if not apply:
            totals[plan[3]] += 1
            changes += 1
            continue
        try:
            with custody(policy["custody_root"], str(uuid.UUID(bytes=workspace)), exclusive=True) as guard:
                db.execute("BEGIN IMMEDIATE")
                try:
                    guard.check()
                    preflight_paths(policy)
                    plan = decide(db, workspace, alias, pool, ownership_allowed, capacity_allowed)
                    if plan is None:
                        db.rollback()
                        continue
                    reason = plan[3]
                    if reason == "ownership":
                        record_ownership_retry(receipts, workspace, plan[2])
                    db.set_authorizer(authorize)
                    apply_decision(db, workspace, plan)
                    db.commit()
                    totals[reason] += 1
                    changes += 1
                    released_capacity |= reason == "capacity"
                except BaseException:
                    db.rollback()
                    raise
                finally:
                    db.set_authorizer(None)
        except (busy, FileExistsError):
            totals["busy"] += 1
    return totals


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("policy", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    policy = json.loads(args.policy.read_bytes())
    path = Path(policy["database"])
    if not Path(policy["mount"]).is_mount() or path.resolve(strict=True) != path or identity(path) != policy["database_identity"]:
        raise SystemExit("Serving database identity changed")
    backend = systemctl("show", policy["backend_service"], "--property=InvocationID,ActiveState")
    expected = "InvocationID=" + policy["backend_invocation"]
    if expected not in backend.splitlines() or "ActiveState=active" not in backend.splitlines():
        raise SystemExit("Serving backend changed; requalify archive path maintenance")
    module = Path(policy["custody_module"])
    if module.resolve(strict=True) != module or hashlib.sha256(module.read_bytes()).hexdigest() != policy["custody_sha256"]:
        raise SystemExit("Qualified workspace custody module changed")
    implementation = runpy.run_path(str(module))
    receipts = Path(policy["receipts"])
    private_directory(receipts)
    units = systemctl(
        "list-units", "vk-exec-codex-*.service", "--state=running", "--no-legend", "--no-pager", "--plain",
    ).splitlines()
    mode = "rw" if args.apply else "ro"
    with closing(sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=0.5, isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        totals = reconcile(db, policy, implementation["Custody"], implementation["Busy"],
                           receipts, units=len(units), apply=args.apply)
    print(json.dumps({"applied": args.apply, **totals}, sort_keys=True), flush=True)


if __name__ == "__main__":
    main()
