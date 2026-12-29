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
import uuid
import zlib

HOME = Path(__file__).resolve().parent
LOCK = HOME / "requirements.txt"
MAX_BYTES = 2 * 1024 * 1024
LIMIT = 160 * 1024 * 1024
SAFE_FIELD = re.compile(r"[a-zA-Z0-9_./:()-]{1,160}").fullmatch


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
        CREATE TABLE IF NOT EXISTS fingerprints(
          repo TEXT, tree TEXT, stamp TEXT, digest TEXT, PRIMARY KEY(repo,tree));
        CREATE TABLE IF NOT EXISTS health(
          repo TEXT, tree TEXT, state TEXT, checked INTEGER, digest TEXT,
          PRIMARY KEY(repo,tree));
        CREATE TABLE IF NOT EXISTS runs(
          repo TEXT, execution TEXT, created INTEGER, injected INTEGER, bytes INTEGER,
          inputs INTEGER, cached INTEGER, model TEXT, comparison TEXT, PRIMARY KEY(repo,execution));
        CREATE TABLE IF NOT EXISTS lookups(
          repo TEXT PRIMARY KEY, hits INTEGER);
        CREATE TABLE IF NOT EXISTS sources(
          repo TEXT, digest TEXT, hashes BLOB, PRIMARY KEY(repo,digest));
        CREATE TABLE IF NOT EXISTS delivery(
          repo TEXT, execution TEXT, state TEXT, queried INTEGER, answered INTEGER,
          PRIMARY KEY(repo,execution));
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
            os.environ.update(UV_CONCURRENT_INSTALLS="1", UV_CONCURRENT_DOWNLOADS="2",
                              UV_CONCURRENT_BUILDS="1", RAYON_NUM_THREADS="1", TOKIO_WORKER_THREADS="1")
            uv = os.environ.get("VK_GRAPHIFY_UV") or shutil.which("uv")
            cmd = ([uv, "--no-config", "pip", "install", "--python", sys.executable]
                   if uv else [sys.executable, "-I", "-m", "pip", "--isolated", "install"])
            subprocess.run(cmd + ["--only-binary", ":all:", "--require-hashes",
                           "--target", tmp, "-r", str(LOCK)], check=True, timeout=150,
                           stdout=subprocess.DEVNULL)
            Path(tmp).rename(target)
    if str(target) not in sys.path:
        sys.path.insert(0, str(target))


def listed(root):
    if not root.is_absolute() or not (root / ".git").exists():
        raise ValueError("missing checkout")
    return subprocess.check_output([
        "git", "-c", "core.fsmonitor=false", "-C", str(root), "ls-files",
        "--cached", "--others", "--exclude-standard", "-z"
    ], timeout=15)


def stamp(root):
    """Fast local change check. Never share stat identities across checkouts."""
    if not sys.platform.startswith("linux"):
        return None  # Windows ctime is a creation time.
    raw = listed(root)
    key = hashlib.sha256(os.fsencode(root) + b"\0" + raw)
    directories = {root}
    for name in raw.split(b"\0"):
        if not name:
            continue
        path = root / os.fsdecode(name)
        directories.add(path.parent)
        try:
            info = path.lstat()
        except FileNotFoundError:
            key.update(b"missing")
            continue
        key.update(repr((info.st_dev, info.st_ino, info.st_mode, info.st_size,
                         info.st_mtime_ns, info.st_ctime_ns)).encode())
    # Ignore files can themselves be untracked or ignored.
    seen = set()
    for directory in directories:
        while directory not in seen and directory.is_relative_to(root):
            seen.add(directory)
            if directory == root:
                break
            directory = directory.parent
    for directory in sorted(seen):
        if directory.is_symlink():
            return None
        for name in (".gitignore", ".graphifyignore", ".graphifyrc"):
            try:
                info = (directory / name).lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode):
                return None
            key.update(os.fsencode(directory / name))
            key.update(repr((info.st_ino, info.st_ctime_ns, info.st_mtime_ns)).encode())
    return key.hexdigest()


def inventory(root, hashes=None):
    # Hash actual bytes for new or changed checkouts, including staged and new files.
    raw = listed(root)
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
        fingerprint = hashlib.sha256(content).digest()
        digest.update(name + b"\0" + fingerprint)
        if hashes is not None:
            hashes[path.relative_to(root).as_posix()] = fingerprint.hex()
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
    # A killed first extraction can reuse completed per-file entries on retry.
    if not layout.exists():
        layout.write_text(shape.hexdigest())
    elif refresh:
        layout.write_text("rebuilding")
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
            if not (root / ".git").exists():
                health(db, job, "missing")
                return
            before = stamp(root)
            hit = db.execute("""SELECT digest FROM fingerprints JOIN graphs USING(repo,digest)
                                WHERE repo=? AND stamp=?""", (repo, before)).fetchone()
            low_disk = shutil.disk_usage(HOME).free < 3 * 1024**3
            if hit and (low_disk or db.execute(
                    "SELECT 1 FROM sources WHERE repo=? AND digest=?", (repo, hit[0])).fetchone()):
                health(db, job, "ready", hit[0])
                return
            try:
                install(bootstrap=not low_disk)
            except FileNotFoundError:
                if not low_disk:
                    raise
                health(db, job, "low_disk")
                return
            hashes = {}
            digest, files = inventory(root, hashes)
            if not db.execute("SELECT 1 FROM graphs WHERE repo=? AND digest=?",
                              (repo, digest)).fetchone():
                if low_disk:
                    health(db, job, "low_disk")
                    return
                health(db, job, "indexing")
                cache = HOME / "ast" / repo
                result = extract(root, files, cache)
                if (before and stamp(root) != before) or inventory(root)[0] != digest:
                    health(db, job, "changed")
                    return
                with db:
                    db.execute("INSERT OR REPLACE INTO graphs VALUES(?,?,?,?,?,?,?,?)",
                               (repo, digest, int(time.time()), len(files), *result))
            if before and stamp(root) != before:
                health(db, job, "changed")
                return
            with db:
                if not low_disk:
                    db.execute("INSERT OR IGNORE INTO sources VALUES(?,?,?)",
                               (repo, digest, zlib.compress(json.dumps(hashes).encode(), 2)))
                db.execute("INSERT OR REPLACE INTO fingerprints VALUES(?,?,?,?)",
                           (repo, job["tree"] or "base", before, digest))
                db.execute("UPDATE graphs SET created=? WHERE repo=? AND digest=?",
                           (int(time.time()), repo, digest))
                db.execute("""DELETE FROM graphs WHERE rowid IN
                    (SELECT rowid FROM graphs WHERE repo=? ORDER BY created DESC,rowid DESC
                     LIMIT -1 OFFSET 12)""", (repo,))
                db.execute("DELETE FROM health WHERE checked < unixepoch()-604800")
                db.execute("DELETE FROM runs WHERE created < unixepoch()-2592000")
                db.execute("""DELETE FROM delivery WHERE NOT EXISTS (SELECT 1 FROM runs r
                    WHERE r.repo=delivery.repo AND r.execution=delivery.execution)""")
                db.execute("""DELETE FROM sources WHERE repo=? AND digest NOT IN
                              (SELECT digest FROM graphs WHERE repo=?)""", (repo, repo))
                db.execute("""DELETE FROM fingerprints WHERE NOT EXISTS
                    (SELECT 1 FROM health h WHERE h.repo=fingerprints.repo AND h.tree=fingerprints.tree)""")
            health(db, job, "ready", digest)
        except OverflowError:
            health(db, job, "over_budget")
        except Exception:
            health(db, job, "unavailable")
            raise


def terms(value):
    return set(re.findall(r"[a-z0-9]{3,}", re.sub(r"([a-z])([A-Z])", r"\1 \2", value).lower()))


def rank(data, request, unchanged=None):
    nodes, edges = json.loads(zlib.decompress(data))
    words = terms(request)
    # Drop prose and unrenderable rows before they displace useful symbols.
    nodes = {k: v for k, v in nodes.items() if all(map(SAFE_FIELD, v))}
    relations = {rel for _, rel, _ in edges}
    allowed = {rel for rel in relations if rel != "rationale_for" and SAFE_FIELD(rel)}
    edges = (e for e in edges if e[0] in nodes and e[2] in nodes and e[1] in allowed)
    if unchanged is not None:
        # Relationships can change when other files change. Reuse only declarations
        # within a single byte-identical file, never old imports or call edges.
        declared = {b for a, rel, b in edges if rel in ("contains", "method")
                    and nodes[a][0] == nodes[b][0] and nodes[b][0] in unchanged}
        nodes = {k: v for k, v in nodes.items() if k in declared}
        edges = []
    file_scores = {path: len(words & terms(path)) for path in {v[0] for v in nodes.values()}}
    identifiers = set(re.findall(r"[a-z0-9_]{3,}", request.lower()))
    labels = {label: 12 * (label.strip(".()").lower() in identifiers)
              + 4 * len(words & terms(label)) for label in {v[1] for v in nodes.values()}}
    scores = {k: labels[label] + file_scores[path]
              for k, (path, label) in nodes.items()}
    def priority(edge):
        a, rel, b = edge
        return scores[a] + scores[b], rel != "contains", nodes[a][0] != nodes[b][0]
    rows = []
    for a, rel, b in heapq.nlargest(6, edges, key=priority):
        if not scores[a] + scores[b]:
            break
        rows.append([*nodes[a], rel, *nodes[b]])
    if not rows:
        rows = [nodes[k] for k in sorted(scores, key=scores.get, reverse=True)[:5] if scores[k]]
    return rows


def declarations(db, repo, hashes, request):
    # Bound the cold lookup even when many different worktrees share a repository.
    candidates = db.execute("""SELECT digest, hashes FROM sources JOIN graphs USING(repo,digest)
                               WHERE repo=? ORDER BY created DESC LIMIT 3""", (repo,))
    best = set()
    for digest, packed in candidates:
        previous = json.loads(zlib.decompress(packed))
        common = {p for p, h in hashes.items() if previous.get(p) == h}
        if len(common) > len(best):
            best, selected = common, digest
    if not best:
        return []
    row = db.execute("SELECT data FROM graphs WHERE repo=? AND digest=?", (repo, selected)).fetchone()
    return rank(row[0], request, best) if row else []


def verified_commit(root, paths, digest):
    """Portable hints must derive solely from code in the approved Git snapshot."""
    if len(paths) > 128:
        return None
    def git(*args):
        return subprocess.check_output(["git", "-C", str(root), *args], timeout=5)
    commit = git("rev-parse", "--verify", "HEAD").decode().strip()
    verified = hashlib.sha256()
    for path in paths:
        name = path.relative_to(root).as_posix()
        blob = git("cat-file", "blob", commit + ":" + name)
        verified.update(os.fsencode(name) + b"\0" + hashlib.sha256(blob).digest())
    return commit if verified.hexdigest() == digest else None


def query(db, job, request, portable=None, metadata=None):
    root = Path(job["path"]).resolve()
    before = stamp(root)
    hit = db.execute("SELECT digest FROM fingerprints JOIN graphs USING(repo,digest) WHERE repo=? AND stamp=?",
                     (job["repo"], before)).fetchone()
    hashes = {}
    if hit and (portable is None or listed(root).count(b"\0") > 128):
        portable = None
        digest = hit[0]
    else:
        install()
        digest, paths = inventory(root, hashes)
    if metadata is not None:
        metadata["digest"] = digest
    row = db.execute("SELECT data FROM graphs WHERE repo=? AND digest=?",
                     (job["repo"], digest)).fetchone()
    if row:
        rows = rank(row[0], request)
    else:
        rows = declarations(db, job["repo"], hashes, request)
    if metadata is not None:
        metadata["state"] = ("ready" if rows else "no_match") if row else (
            "declarations" if rows else "cold")
    changed = stamp(root) != before if before else inventory(root)[0] != digest
    if changed:
        if metadata is not None:
            metadata.pop("digest", None)
            metadata["state"] = "changed"
        return []
    if portable is not None and row:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            portable["commit"] = verified_commit(root, paths, digest)
    return rows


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
    delivery = [dict(row) for row in db.execute("""
        SELECT state, count(*) AS runs, sum(queried) AS queried, sum(answered) AS answered
        FROM delivery JOIN runs USING(repo,execution)
        WHERE repo=? AND created>=unixepoch()-2592000 GROUP BY state ORDER BY state""", (repo,))]
    matches = [dict(row) for row in db.execute("""
        WITH paired AS (
          SELECT model, comparison,
                 avg(inputs) FILTER (WHERE injected=0) AS baseline,
                 avg(inputs) FILTER (WHERE injected=1) AS assisted
          FROM runs LEFT JOIN delivery USING(repo,execution)
          WHERE repo=? AND created>=unixepoch()-2592000 AND coalesce(answered,0)=0
               AND comparison IS NOT NULL AND inputs IS NOT NULL
          GROUP BY model, comparison
        )
        SELECT model, count(*) AS tasks, round(avg(baseline-assisted)) AS difference
        FROM paired WHERE baseline IS NOT NULL AND assisted IS NOT NULL GROUP BY model
    """, (repo,))]
    return dict(trees=trees, runs=runs, comparisons=matches, delivery=delivery,
                lookups=hits[0] if hits else 0)


def receipt(repo, execution, answered):
    # Tiny, empty markers in the shared sandbox scratch area. Never use a path
    # from the repository, prompt or agent environment. No transcript data.
    if not sys.platform.startswith("linux") or not execution:
        return None
    try:
        if str(uuid.UUID(repo)) != repo or str(uuid.UUID(execution)) != execution:
            return None
    except ValueError:
        return None
    return Path("/tmp") / f"vk-graphify-{execution}-{repo}-{int(answered)}"


def note_query(repo, answered):
    path = receipt(repo, os.environ.get("VK_EXECUTION_PROCESS_ID"), answered)
    if path:
        try:
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        except FileExistsError:
            pass
        except OSError:
            return False
        return True
    return False


def consume(repo, execution, answered):
    path = receipt(repo, execution, answered)
    if path:
        with contextlib.suppress(OSError):
            info = path.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_size:
                path.unlink()
                return True
    return False


def record(db, runs):
    with db:
        for run in runs:
            db.execute("INSERT OR REPLACE INTO runs VALUES(?,?,unixepoch(),?,?,?,?,?,?)", run[:8])
            if len(run) > 8:
                repo, execution = run[:2]
                hit = consume(repo, execution, True)
                attempted = consume(repo, execution, False) or hit
                db.execute("""INSERT INTO delivery VALUES(?,?,?,?,?)
                    ON CONFLICT(repo,execution) DO UPDATE SET
                    queried=max(queried,excluded.queried), answered=max(answered,excluded.answered)""",
                           (repo, execution, run[8], attempted, hit))


def main():
    if sys.platform == "linux":
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (2 * 1024**3, 2 * 1024**3))
        resource.setrlimit(resource.RLIMIT_CPU, (360, 365))
    if hasattr(os, "nice"):
        os.nice(10)
    if len(sys.argv) > 1:
        repo = sys.argv[1]
        rows = []
        try:
            db = database(read_only=True)
            root = subprocess.check_output(["git", "rev-parse", "--show-toplevel"], text=True).strip()
            rows = query(db, {"repo": repo, "path": root}, " ".join(sys.argv[2:]))
        finally:
            noted = note_query(repo, bool(rows))
        if rows and not noted:
            with contextlib.suppress(sqlite3.Error), contextlib.closing(database()) as writer_db, writer_db:
                writer_db.execute("""INSERT INTO lookups VALUES(?,1) ON CONFLICT(repo)
                              DO UPDATE SET hits=hits+1""", (repo,))
        return rows
    db = database()
    req = json.load(sys.stdin)
    op = req["op"]
    if op == "refresh":
        refresh(db, req)
    elif op == "failed":
        health(db, req, "unavailable")
    elif op == "status":
        return status(db, req["repo"])
    elif op == "context":
        rows = []
        result = {"rows": rows, "states": []}
        portable = result if req.get("verify") and len(req["jobs"]) == 1 else None
        for job in req["jobs"]:
            info = {}
            try:
                rows.append(query(db, job, req["prompt"], portable, info) if not Path(job["path"]).is_symlink() else [])
            except (OSError, ValueError, subprocess.SubprocessError, OverflowError):
                rows.append([])
            result["states"].append(info.get("state", "unavailable"))
            if len(req["jobs"]) == 1 and "digest" in info:
                result["digest"] = info["digest"]
        return result
    elif op == "record":
        record(db, req["runs"])


def respond():
    try:
        # Graphify prints AST progress to stdout. Reserve it for one JSON value.
        with contextlib.redirect_stdout(sys.stderr):
            result = main()
        print(json.dumps(result, ensure_ascii=True))
    except Exception:
        if len(sys.argv) == 1:
            raise
        print("[]")


if __name__ == "__main__":
    respond()
