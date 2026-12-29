"""Read-only Green ownership and CU policy checks for an ordinary foreground job."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import uuid

GREEN = Path("/home/mcp/.local/share/vibe-kanban-green-xdg/vibe-kanban/db.v2.sqlite")
POLICY = Path("/mnt/vk-storage/cu-agent-budgets/policy.json")


def require(condition):
    if not condition:
        raise RuntimeError("ordinary project admission unavailable")


def trusted(info, kind):
    require(kind(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o022)


def reserve(path=POLICY):
    trusted(path.parent.lstat(), stat.S_ISDIR)
    with open(path, "rb", opener=lambda p, flags: os.open(
            p, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
        trusted(os.fstat(stream.fileno()), stat.S_ISREG)
        raw = stream.read(65537)
    require(len(raw) <= 65536)
    policy = json.loads(raw)
    bp = policy["reserveBp"]
    require(policy["version"] == 1 and type(bp) is int and 0 <= bp <= 10000)
    return bp / 100


def projects(job, branch, db=GREEN):
    # A repo can belong to more than one project. Never select the project
    # with the least restrictive policy or trust a project supplied by a prompt.
    ids = [uuid.UUID(job[k]).bytes for k in ("workspace", "session", "execution")]
    with closing(sqlite3.connect(db.as_uri()+"?mode=ro", uri=True, timeout=1)) as conn:
        rows = conn.execute("""
            SELECT wr.repo_id, t.project_id, pr.project_id
            FROM workspaces w JOIN tasks t ON t.id=w.task_id
            JOIN projects p ON p.id=t.project_id
            JOIN sessions s ON s.workspace_id=w.id
            JOIN execution_processes e ON e.session_id=s.id
            JOIN workspace_repos wr ON wr.workspace_id=w.id
            LEFT JOIN project_repos pr ON pr.repo_id=wr.repo_id
            WHERE w.id=? AND s.id=? AND e.id=? AND w.branch=?
              AND s.executor='CODEX' AND w.archived=0 AND w.worktree_deleted=0
              AND p.archived=0 AND e.dropped=0 AND e.status='running'
              AND e.run_reason='codingagent'
        """, (*ids, branch)).fetchall()
    require(len({r[0] for r in rows}) == 1 and rows[0][1] in {r[2] for r in rows})
    return sorted({str(uuid.UUID(bytes=r[2])) for r in rows})


def verify(job, branch):
    # Use the owner's existing ordinary mode. No start/renew, budget edit,
    # scheduled lease, credit allocation or mutation of Vibe's database.
    owners = projects(job, branch)
    client = POLICY.with_name("agent-budget.py")
    trusted(client.lstat(), stat.S_ISREG)
    decision = subprocess.check_output(
        ["/usr/bin/python3", "-I", "-B", client, POLICY, "ordinary",
         job["session"], "-", "0", "0", *owners], timeout=2, stderr=subprocess.DEVNULL)
    require(decision.strip() == b"allow")
