"""Read-only post-release evidence. Never launch, replay, or inspect a prompt."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import uuid


def reader(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    db.execute("PRAGMA query_only=ON")
    return closing(db)


def key(value):
    return str(uuid.UUID(bytes=value))


def registered(db):
    for repo, path in db.execute("SELECT id,path FROM repos"):
        yield key(repo), "base", Path(path)
    for repo, tree, root, name in db.execute("""
            SELECT r.id,w.id,w.container_ref,r.name FROM workspaces w
            JOIN workspace_repos wr ON wr.workspace_id=w.id JOIN repos r ON r.id=wr.repo_id
            WHERE w.container_ref IS NOT NULL AND NOT w.archived AND NOT w.worktree_deleted"""):
        if not name or Path(name).name != name or name in (".", ".."):
            raise ValueError("invalid repository name")
        yield key(repo), key(tree), Path(root) / name


def report(cache, database, since):
    source = Path(__file__).resolve().parents[1] / "crates/executors/src/graphify"
    matches = all((cache / name).read_bytes() == (source / name).read_bytes()
                  for name in ("worker.py", "requirements.txt"))
    with reader(database) as db:
        roots = list(registered(db))
        # Exclude pre-cutover and still-running executions. Keep the denominator
        # independent of whether Graphify recorded an observation.
        turns = defaultdict(set)
        for execution, repo in db.execute("""
                SELECT e.id,wr.repo_id FROM execution_processes e
                JOIN sessions s ON s.id=e.session_id
                JOIN workspace_repos wr ON wr.workspace_id=s.workspace_id
                WHERE e.status='completed' AND e.run_reason='codingagent'
                  AND julianday(e.started_at)>=julianday(?)""", (since.isoformat(),)):
            turns[key(execution)].add(key(repo))
    with reader(cache / "graphs.sqlite") as db:
        health = {(repo, tree): (state, nodes, checked)
                  for repo, tree, state, nodes, checked in db.execute("""
            SELECT repo,tree,state,nodes,checked FROM health LEFT JOIN graphs USING(repo,digest)""")}
        delivery = db.execute("SELECT 1 FROM sqlite_master WHERE name='delivery'").fetchone()
        sql = """SELECT execution,repo,injected,inputs,cached,queried,answered,state
                 FROM runs LEFT JOIN delivery USING(repo,execution)""" if delivery else (
            "SELECT execution,repo,injected,inputs,cached,NULL,NULL,NULL FROM runs")
        by_turn = defaultdict(dict)
        for execution, repo, *row in db.execute(sql + " WHERE created>=?", (int(since.timestamp()),)):
            if repo in turns.get(execution, ()):
                by_turn[execution][repo] = row
    coverage = {"bases": Counter(), "worktrees": Counter()}
    for repo, tree, path in roots:
        state, nodes, checked = health.get((repo, tree), ("unseen", None, 0))
        if not (path / ".git").exists():
            state = "absent"
        elif checked < int(since.timestamp()):
            state = "awaiting_scan"
        elif state == "ready" and nodes is None:
            state = "evicted"
        elif state == "ready" and not nodes:
            state = "empty"
        coverage["bases" if tree == "base" else "worktrees"][state] += 1
    stats = Counter(completed=len(turns), recorded=len(by_turn), inline=0, instrumented=0)
    reasons = Counter()
    for execution, repos in turns.items():
        rows = by_turn.get(execution, {})
        stats["missing_repo_records"] += len(repos - rows.keys())
        stats["inline"] += any(r[0] for r in rows.values())
        if any(r[5] is not None for r in rows.values()):
            stats["instrumented"] += 1
            stats["queried"] += any(r[3] for r in rows.values())
            stats["answered"] += any(r[4] for r in rows.values())
        reasons.update(r[5] or "unobserved" for r in rows.values())
        # Multi-repo executions repeat the same provider counters in each row.
        if rows:
            _, inputs, cached, *_ = next(iter(rows.values()))
            if inputs is not None:
                stats["measured"] += 1
                stats["inputs"] += inputs
                stats["cached"] += cached or 0
    return dict(since=since.isoformat(), adapter_matches=matches, coverage=coverage,
                executions=stats, repository_delivery=reasons)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--since", type=datetime.fromisoformat, required=True)
    args = parser.parse_args()
    if args.since.tzinfo is None:
        parser.error("supply the writer start timestamp with timezone")
    print(json.dumps(report(args.cache, args.database, args.since.astimezone(timezone.utc)),
                     indent=2, sort_keys=True))
