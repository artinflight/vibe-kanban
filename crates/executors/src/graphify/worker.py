"""Private, code-only Graphify adapter. No repository hooks or user profiles."""
import contextlib
import hashlib
import heapq
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import zlib

HOME = Path(__file__).resolve().parent
LOCK = HOME / "requirements.txt"
MAX_BYTES = 2 * 1024 * 1024
LIMIT = 160 * 1024 * 1024


def database(read_only=False):
    if read_only:
        # A sandboxed agent may read the index without creating WAL sidecars.
        return sqlite3.connect((HOME / "graphs.sqlite").as_uri() + "?mode=ro", uri=True, timeout=1)
    db = sqlite3.connect(HOME / "graphs.sqlite", timeout=1)
    db.row_factory = sqlite3.Row
    db.executescript("""
        PRAGMA journal_mode=DELETE;
        CREATE TABLE IF NOT EXISTS graphs(
          repo TEXT, digest TEXT, created INTEGER, files INTEGER, indexed INTEGER,
          nodes INTEGER, edges INTEGER, data BLOB, PRIMARY KEY(repo,digest));
        CREATE TABLE IF NOT EXISTS health(
          repo TEXT, tree TEXT, state TEXT, checked INTEGER, digest TEXT,
          PRIMARY KEY(repo,tree));
        CREATE TABLE IF NOT EXISTS runs(
          repo TEXT, execution TEXT, created INTEGER, injected INTEGER, bytes INTEGER,
          inputs INTEGER, cached INTEGER, model TEXT, PRIMARY KEY(repo,execution));
        CREATE TABLE IF NOT EXISTS lookups(
          repo TEXT PRIMARY KEY, hits INTEGER);
    """)
    return db


@contextlib.contextmanager
def writer():
    # Kernel-owned lock releases on crashes, including forced worker timeouts.
    with (HOME / "writer.lock").open("a+b") as f:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def install(bootstrap=False):
    version = hashlib.sha256(LOCK.read_bytes()).hexdigest()[:16]
    target = HOME / f"lib-{sys.implementation.cache_tag}-{version}"
    if not target.exists():
        if not bootstrap:
            raise FileNotFoundError("indexer unavailable")
        with tempfile.TemporaryDirectory(dir=HOME) as tmp:
            uv = shutil.which("uv")
            cmd = ([uv, "--no-config", "pip", "install", "--python", sys.executable]
                   if uv else [sys.executable, "-I", "-m", "pip", "--isolated", "install"])
            subprocess.run(cmd + ["--only-binary", ":all:", "--require-hashes",
                           "--target", tmp, "-r", str(LOCK)], check=True, timeout=150,
                           stdout=subprocess.DEVNULL)
            Path(tmp).rename(target)
    if str(target) not in sys.path:
        sys.path.insert(0, str(target))


def inventory(root):
    # Use the actual checkout bytes, even for staged, assume-unchanged and new files.
    if not root.is_absolute() or not (root / ".git").exists():
        raise ValueError("missing checkout")
    raw = subprocess.check_output([
        "git", "-c", "core.fsmonitor=false", "-C", str(root), "ls-files",
        "--cached", "--others", "--exclude-standard", "-z"
    ], timeout=15)
    from graphify.detect import CODE_EXTENSIONS, _is_sensitive, ignored_predicate
    ignored = ignored_predicate(root)
    paths = []
    size = 0
    digest = hashlib.sha256()
    for name in sorted(set(raw.split(b"\0")) - {b""}):
        path = root / os.fsdecode(name)
        if path.suffix.lower() not in CODE_EXTENSIONS or _is_sensitive(path):
            continue
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or path.resolve() != path:
            continue
        if info.st_size > MAX_BYTES or ignored(path):
            continue
        size += info.st_size
        if size > LIMIT or len(paths) >= 30000:
            raise OverflowError("checkout exceeds budget")
        with path.open("rb") as source:
            if not os.path.samestat(info, os.fstat(source.fileno())):
                raise ValueError("checkout changed")
            content = source.read(MAX_BYTES + 1)
        digest.update(name + b"\0" + hashlib.sha256(content).digest())
        paths.append(path)
    return digest.hexdigest(), paths


def extract(root, files, cache):
    from graphify.extract import extract as parse
    paths = files
    # Re-resolve imports on layout changes. Edits reuse Graphify's content AST cache.
    shape = hashlib.sha256(b"\0".join(os.fsencode(p.relative_to(root)) for p in paths))
    cache.mkdir(parents=True, exist_ok=True)
    layout = cache / "layout"
    refresh = not layout.exists() or layout.read_text() != shape.hexdigest()
    layout.unlink(missing_ok=True)
    # Equal size/mtime in two worktrees is not proof of equal content.
    (cache / "graphify-out/cache/stat-index.json").unlink(missing_ok=True)
    result = parse(paths, root=root, cache_root=cache, parallel=False,
                   refresh_paths=paths if refresh else None) if paths else {"nodes": [], "edges": []}
    layout.write_text(shape.hexdigest())
    # Never publish snippets, absolute paths or arbitrary graph attributes.
    allowed = {str(p.relative_to(root).as_posix()) for p in paths}
    nodes = {}
    for node in result["nodes"]:
        path = Path(node.get("source_file") or "")
        if path.is_absolute() and path.is_relative_to(root):
            path = path.relative_to(root)
        name = path.as_posix()
        if name in allowed:
            nodes[node["id"]] = [name, str(node.get("label", ""))[:100]]
    edges = [[e["source"], e["relation"], e["target"]] for e in result["edges"]
             if e["source"] in nodes and e["target"] in nodes]
    data = zlib.compress(json.dumps([nodes, edges], separators=(",", ":")).encode(), 2)
    return len({n[0] for n in nodes.values()}), len(nodes), len(edges), data


def health(db, job, state, digest=None):
    with db:
        db.execute("INSERT OR REPLACE INTO health VALUES(?,?,?,?,?)",
                   (job["repo"], job["tree"] or "base", state, int(time.time()), digest))


def refresh(db, job):
    repo = job["repo"]
    if not re.fullmatch(r"[a-zA-Z0-9-]+", repo):
        raise ValueError("invalid repository identity")
    root = Path(job["path"]).resolve()
    if job["tree"] and Path(job["path"]).is_symlink():
        health(db, job, "unavailable")
        return
    with writer():
        health(db, job, "checking")
        try:
            if shutil.disk_usage(HOME).free < 3 * 1024**3:
                health(db, job, "low_disk")
                return
            if not (root / ".git").exists():
                health(db, job, "missing")
                return
            install(bootstrap=True)
            digest, files = inventory(root)
            if not db.execute("SELECT 1 FROM graphs WHERE repo=? AND digest=?",
                              (repo, digest)).fetchone():
                health(db, job, "indexing")
                cache = HOME / "ast" / repo
                result = extract(root, files, cache)
                if inventory(root)[0] != digest:
                    health(db, job, "changed")
                    return
                with db:
                    db.execute("INSERT OR REPLACE INTO graphs VALUES(?,?,?,?,?,?,?,?)",
                               (repo, digest, int(time.time()), len(files), *result))
            with db:
                health(db, job, "ready", digest)
                db.execute("UPDATE graphs SET created=? WHERE repo=? AND digest=?",
                           (int(time.time()), repo, digest))
                db.execute("""DELETE FROM graphs WHERE rowid IN
                    (SELECT rowid FROM graphs WHERE repo=? ORDER BY created DESC,rowid DESC
                     LIMIT -1 OFFSET 12)""", (repo,))
                db.execute("DELETE FROM health WHERE checked < unixepoch()-604800")
                db.execute("DELETE FROM runs WHERE created < unixepoch()-2592000")
        except OverflowError:
            health(db, job, "over_budget")
        except Exception:
            health(db, job, "unavailable")
            raise


def terms(value):
    return set(re.findall(r"[a-z0-9]{3,}", re.sub(r"([a-z])([A-Z])", r"\1 \2", value).lower()))


def rank(data, request):
    nodes, edges = json.loads(zlib.decompress(data))
    words = terms(request)
    file_scores = {path: len(words & terms(path)) for path, _ in nodes.values()}
    scores = {k: 4 * len(words & terms(v[1])) + file_scores[v[0]]
              for k, v in nodes.items()}
    def priority(edge):
        a, rel, b = edge
        return scores[a] + scores[b], rel != "contains", nodes[a][0] != nodes[b][0]
    rows = []
    for a, rel, b in heapq.nlargest(6, edges, key=priority):
        if not scores[a] + scores[b] and rows:
            break
        rows.append([*nodes[a], rel, *nodes[b]])
    if not rows:
        rows = [nodes[k] for k in sorted(scores, key=scores.get, reverse=True)[:5]]
    return rows


def query(db, job, request):
    root = Path(job["path"]).resolve()
    install()
    digest, _ = inventory(root)
    row = db.execute("SELECT data FROM graphs WHERE repo=? AND digest=?",
                     (job["repo"], digest)).fetchone()
    if not row:
        return []
    rows = rank(row[0], request)
    return rows if inventory(root)[0] == digest else []


def status(db, repo):
    trees = [dict(row) for row in db.execute("""
        SELECT tree, CASE WHEN state='ready' AND g.digest IS NULL THEN 'evicted'
                     ELSE state END AS state, checked, files, indexed, nodes, edges
        FROM health h LEFT JOIN graphs g USING(repo,digest)
        WHERE h.repo=? ORDER BY checked DESC""", (repo,))]
    runs = [dict(row) for row in db.execute("""
        SELECT model, injected, count(*) AS runs, count(inputs) AS measured,
               round(avg(inputs)) AS avg_input, round(avg(cached)) AS avg_cached,
               sum(bytes) AS bytes FROM runs WHERE repo=? AND created>=unixepoch()-2592000
        GROUP BY model,injected""", (repo,))]
    hits = db.execute("SELECT hits FROM lookups WHERE repo=?", (repo,)).fetchone()
    return dict(trees=trees, runs=runs, lookups=hits[0] if hits else 0)


def main():
    if sys.platform == "linux":
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (2 * 1024**3, 2 * 1024**3))
        resource.setrlimit(resource.RLIMIT_CPU, (180, 185))
    if hasattr(os, "nice"):
        os.nice(10)
    if len(sys.argv) > 1:
        db = database(read_only=True)
        # Agents can only query the checkout they are currently in.
        root = subprocess.check_output(["git", "rev-parse", "--show-toplevel"], text=True).strip()
        repo = sys.argv[1]
        rows = query(db, {"repo": repo, "path": root}, " ".join(sys.argv[2:]))
        if rows:
            with contextlib.suppress(sqlite3.Error), contextlib.closing(database()) as writer_db, writer_db:
                writer_db.execute("""INSERT INTO lookups VALUES(?,1) ON CONFLICT(repo)
                              DO UPDATE SET hits=hits+1""", (repo,))
        return rows
    db = database()
    req = json.load(sys.stdin)
    op = req["op"]
    if op == "refresh":
        refresh(db, req)
    elif op == "status":
        return status(db, req["repo"])
    elif op == "context":
        rows = []
        for job in req["jobs"]:
            try:
                rows.append(query(db, job, req["prompt"]) if not Path(job["path"]).is_symlink() else [])
            except (OSError, ValueError, subprocess.SubprocessError, OverflowError):
                rows.append([])
        return rows
    elif op == "record":
        with db:
            db.executemany("INSERT OR REPLACE INTO runs VALUES(?,?,unixepoch(),?,?,?,?,?)",
                           req["runs"])


if __name__ == "__main__":
    try:
        print(json.dumps(main(), ensure_ascii=True))
    except Exception:
        if len(sys.argv) == 1:
            raise
        print("[]")
