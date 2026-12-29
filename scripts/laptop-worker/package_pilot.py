"""Stage or check one deployment-owned EnvironmentFile. Never launch or install."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import uuid

import ordinary

SOURCE = Path(__file__).resolve().parent
RUNTIME = ("bridge.py", "accounting.py", "admission.py", "allowance.py",
           "ordinary.py", "windows_capacity.py")
KEY = "VK_CODEX_LAPTOP_PILOT"
SERVICE = "vibe-kanban-native-review-20261015.service"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_source(directory):
    ordinary.trusted(directory.lstat(), stat.S_ISDIR)
    require(directory.resolve() == directory and directory.stat().st_mode & 0o077 == 0,
            "private release directory required")
    for name in RUNTIME:
        path = directory / name
        ordinary.trusted(path.lstat(), stat.S_ISREG)
        require(path.stat().st_mode & 0o222 == 0 and digest(path) == digest(SOURCE / name),
                "release differs from staging source")


def render(directory, request, project, repo, commit, fingerprint):
    require(uuid.UUID(request).int and uuid.UUID(project).int
            and str(uuid.UUID(request)) == request and str(uuid.UUID(project)) == project,
            "canonical nonzero IDs required")
    require(re.fullmatch("[0-9a-f]{40}", commit) and re.fullmatch("[0-9a-f]{64}", fingerprint),
            "invalid commit or account digest")
    for path in (directory, repo):
        require(path.is_absolute() and re.fullmatch(r"/[A-Za-z0-9_./-]+", str(path))
                and path.resolve() == path, "canonical deployment paths required")
    pin = dict(project=project, repository=str(repo), commit=commit,
               account_fingerprint=fingerprint, bridge=str(directory / "bridge.py"))
    value = request + "=" + json.dumps(pin, separators=(",", ":"))
    return f"{KEY}='{value}'\n"


def verify_scope(repo, project, request, db=ordinary.GREEN):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
        rows = conn.execute("""
            SELECT r.id FROM repos r JOIN project_repos pr ON pr.repo_id=r.id
            JOIN projects p ON p.id=pr.project_id
            WHERE p.id=? AND r.path=? AND p.archived=0 AND p.remote_project_id IS NULL
              AND COALESCE(r.default_working_dir,'')=''
        """, (uuid.UUID(project).bytes, str(repo))).fetchall()
        require(len(rows) == 1, "fixture outside active project")
        require(not conn.execute("SELECT 1 FROM issue_workflows WHERE request_id=?",
                                 (uuid.UUID(request).bytes,)).fetchone(),
                "request already reserved, reconcile its receipt")


def check(directory, live=False):
    verify_source(directory)
    file = directory / "pilot.env"
    ordinary.trusted(file.lstat(), stat.S_ISREG)
    require(file.stat().st_mode & 0o777 == 0o400, "unsafe EnvironmentFile")
    line = file.read_text()
    prefix = KEY + "='"
    require(line.startswith(prefix) and line.endswith("'\n"), "invalid EnvironmentFile")
    value = line[len(prefix):-2]
    request, raw = value.split("=", 1)
    pin = json.loads(raw)
    repo = Path(pin["repository"])
    expected = render(directory, request, pin["project"], repo, pin["commit"],
                      pin["account_fingerprint"])
    require(line == expected, "unexpected pilot settings")
    verify_scope(repo, pin["project"], request)
    ref = "refs/heads/pilot/laptop-readonly-2256"
    head = subprocess.check_output(["git", "-C", repo, "rev-parse", "--verify", ref],
                                   text=True).strip()
    require(head == pin["commit"], "fixture branch changed")
    if live:
        pid = subprocess.check_output(["systemctl", "--user", "show", SERVICE,
                                       "-p", "MainPID", "--value"], text=True).strip()
        require(pid.isdigit() and pid != "0", "writer unavailable")
        fields = (Path("/proc") / pid / "environ").read_bytes().split(b"\0")
        for name, want in ((KEY, value), ("VK_CODEX_MAX_ACTIVE_EXECUTIONS", "8")):
            entries = [v for v in fields if v.startswith((name + "=").encode())]
            require(entries == [(name + "=" + want).encode()], "writer binding mismatch")


def stage(directory, project, repo, commit, catalog):
    require(os.path.ismount("/mnt/vk-storage") and directory.is_relative_to("/mnt/vk-storage"),
            "mounted secondary storage required")
    ordinary.trusted(directory.parent.lstat(), stat.S_ISDIR)
    ordinary.trusted(catalog.lstat(), stat.S_ISREG)
    availability = json.loads(catalog.read_bytes())
    require(availability.get("version") == 1, "unknown routing catalog")
    request = str(uuid.uuid4())
    line = render(directory, request, project, repo, commit, availability["account_fingerprint"])
    verify_scope(repo, project, request)
    directory.mkdir(mode=0o700)
    for name in RUNTIME:
        with (directory / name).open("xb") as stream:
            stream.write((SOURCE / name).read_bytes())
            os.fchmod(stream.fileno(), 0o400)
            os.fsync(stream.fileno())
    with (directory / "pilot.env").open("xb") as stream:
        stream.write(line.encode())
        os.fchmod(stream.fileno(), 0o400)
        os.fsync(stream.fileno())
    check(directory)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("stage", "check", "live-check"))
    parser.add_argument("directory", type=Path)
    parser.add_argument("--project")
    parser.add_argument("--repo", type=Path)
    parser.add_argument("--commit")
    parser.add_argument("--catalog", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    if args.action == "stage":
        if not all((args.project, args.repo, args.commit, args.catalog)):
            parser.error("stage requires project, repo, commit and catalog")
        stage(args.directory, args.project, args.repo, args.commit, args.catalog)
    else:
        check(args.directory, args.action == "live-check")
    print(json.dumps(dict(verified=args.action, launch_granted=False)))
