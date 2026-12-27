"""Ordinary follow-up ownership facts shared by the connector and local reconciler."""
from contextlib import closing
import hashlib
import json
import os
import socket
import struct
import sys
import subprocess
from pathlib import Path
import re
import sqlite3
import uuid

import followup_checkout as check

WRITER = 'vibe-kanban-native-review-20261015.service'


def process_state(process):
    fields = (process / 'stat').read_text().rsplit(') ', 1)[1].split()
    return (fields[0], *map(int, fields[1:6]), int(fields[19]))


def idle_terminal(process, database):
    """Positive identification of an idle integrated terminal, never arbitrary shells."""
    pid = int(process.name)
    state, parent, group, session, tty, foreground, start = process_state(process)
    if (state != 'S' or not tty or (group, session, foreground) != (pid, pid, pid)
            or process.stat().st_uid != os.getuid()
            or (process / 'cmdline').read_bytes() not in (b'/bin/bash\0', b'/usr/bin/bash\0')
            or not (process / 'exe').samefile('/usr/bin/bash')
            or (process / 'wchan').read_text().strip() != 'do_select'
            or (process / 'task' / str(pid) / 'children').read_text().strip()):
        return None
    owner = process.parent / str(parent)
    cgroup = (owner / 'cgroup').read_text()
    if (not cgroup.strip().endswith('/' + WRITER)
            or (process / 'cgroup').read_text() != cgroup
            or owner.stat().st_uid != os.getuid()
            or (owner / 'exe').readlink().name != 'server'):
        return None
    terminal = (process / 'fd/0').readlink()
    if (not re.fullmatch(r'/dev/pts/[0-9]+', str(terminal))
            or terminal.stat().st_rdev != tty
            or not all(fd.readlink() == terminal for fd in (process / 'fd').iterdir())):
        return None
    # Match the writer's actual DB descriptor and corresponding PTY master.
    bound, master = False, False
    for fd in (owner / 'fd').iterdir():
        try:
            link = fd.readlink()
            if link == database and fd.samefile(database):
                bound = True
            if link.name == 'ptmx':
                info = (owner / 'fdinfo' / fd.name).read_text().splitlines()
                master |= any(line.split() == ['tty-index:', terminal.name] for line in info)
        except FileNotFoundError:
            continue
    if bound and master and process_state(process) == (state, parent, group, session, tty, foreground, start):
        return pid, start, parent, tty
    return None


def path_users(roots, allow_terminal):
    terminals = []
    for p in check.PROC.iterdir():
        if not p.name.isdigit():
            continue
        try:
            cwd = (p / 'cwd').readlink()
        except FileNotFoundError:
            continue
        except PermissionError:
            # Match Vibe's visible cwd inventory. Never infer an idle terminal
            # from a hidden process, or ignore an unreadable Vibe child.
            if (p / 'cgroup').read_text().strip().endswith('/' + WRITER):
                raise
            continue
        if any(cwd.is_relative_to(root) for root in roots):
            terminal = idle_terminal(p, check.DATABASE) if allow_terminal else None
            check.require(terminal, 'A process is using the workspace')
            terminals.append(terminal)
    return sorted(terminals)


# The connector and binding service have private mount namespaces. Neither
# can attribute a host PTY. Ask a socket-activated same-user reader for a
# digest bound to the exact physical roots. Never accept paths over IPC.
OBSERVER = Path('/run/user') / str(os.getuid()) / 'vk-followup-observer' / 'check.sock'


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, default=str).encode()).digest()


def host_users(wid, roots, allow_terminal):
    check.require(OBSERVER.parent.stat().st_uid == os.getuid()
                  and not OBSERVER.parent.stat().st_mode & 0o077, 'Process reader unavailable')
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(5)
        client.connect(str(OBSERVER))
        uid = struct.unpack('3i', client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]
        check.require(uid == os.getuid(), 'Process reader owner changed')
        client.sendall(uuid.UUID(wid).bytes + bytes([allow_terminal]))
        client.shutdown(socket.SHUT_WR)
        with client.makefile('rb') as stream:
            result = stream.read(65)
    check.require(len(result) == 64 and result[:32] == fingerprint(sorted(set(roots))),
                  'Workspace process or checkout ownership requires review')
    return result[32:]


def observe(client):
    uid = struct.unpack('3i', client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]
    check.require(uid == os.getuid(), 'Wrong user')
    client.settimeout(2)
    with client.makefile('rb') as stream:
        data = stream.read(18)
    check.require(len(data) == 17 and data[-1] in (0, 1), 'Wrong request')
    allow_terminal = bool(data[-1])
    with closing(sqlite3.connect(check.DATABASE.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
        rows = db.execute('''SELECT w.container_ref,r.name FROM workspaces w
                             JOIN workspace_repos wr ON w.id=wr.workspace_id
                             JOIN repos r ON wr.repo_id=r.id
                             WHERE w.id=? AND w.archived=0 AND w.worktree_deleted=0''',
                          (data[:16],)).fetchall()
    check.require(rows, 'Missing owner')
    root = Path(rows[0][0]).resolve(strict=True)
    check.require(root.parent == check.POOL, 'Unexpected workspace path')
    roots = {root}
    for _, name in rows:
        check.require(name and Path(name).name == name and name not in ('.', '..'), 'Invalid repository')
        leaf = root / name
        if leaf.is_symlink():
            target = leaf.resolve(strict=True)
            check.require(target.is_relative_to(check.POOL) and target != check.POOL, 'Unexpected checkout')
            roots.add(target)
    terminals = path_users(roots, allow_terminal)
    check.require(bool(terminals) == allow_terminal, 'Unattributed conflict')
    client.sendall(fingerprint(sorted(roots)) + fingerprint(terminals))


def owner_rows(db, wid, sid, previous):
    """A queued target can mask other states. Verify actual owners independently."""
    key = uuid.UUID(wid).bytes
    latest = db.execute("""
        SELECT e.id, e.session_id, e.status, e.exit_code, e.dropped, e.completed_at,
               e.started_at, e.run_reason
        FROM execution_processes e JOIN sessions s ON s.id=e.session_id
        WHERE s.workspace_id=? ORDER BY e.created_at DESC,e.rowid DESC LIMIT 1
    """, (key,)).fetchone()
    check.require(previous and latest and latest[:5] == (
        uuid.UUID(previous).bytes, uuid.UUID(sid).bytes, 'completed', 0, 0)
        and latest[5] and latest[6] and latest[7] == 'codingagent',
        'Latest completed turn does not own this checkout')
    busy = db.execute("""
        SELECT EXISTS(SELECT 1 FROM execution_processes e JOIN sessions s ON s.id=e.session_id
                       WHERE s.workspace_id=:wid AND e.status='running')
        OR EXISTS(SELECT 1 FROM subagent_jobs j JOIN sessions s ON s.id=j.session_id
                   WHERE s.workspace_id=:wid AND j.status NOT IN ('completed','failed'))
        OR EXISTS(SELECT 1 FROM turn_github_sync_user_queue WHERE workspace_id=:wid)
        OR EXISTS(SELECT 1 FROM provider_continuation_receipts WHERE workspace_id=:wid AND ownership='held')
        OR EXISTS(SELECT 1 FROM provider_handoff_reservations WHERE workspace_id=:wid AND state!='released')
        OR EXISTS(SELECT 1 FROM provider_failover_activations WHERE workspace_id=:wid AND state!='released')
    """, {"wid": key}).fetchone()[0]
    check.require(not busy, 'Workspace has an active owner, job or queue')
    return latest


def no_children(api, ids):
    for session in ids:
        jobs = check.read(api, 'execution-processes/subagents/session?session_id=' + session, list)
        check.require(all(j['session_id'] == session and j['status'] in ('completed', 'failed')
                          for j in jobs), 'Workspace has an active or unresolved child job')


# These are terminal capture failures. Missing evidence, an in-flight
# observation and a failed publication/owner check are different states.
RETAINED_FAILURES = {
    'preservation IO or contract failure',
    'affected repository inventory differs from admitted turn',
    'completion observation has no matching original obligation',
}


def retained_originals(db, workspace, failures):
    """Read contemporaneous native HEADs, never reconstruct a past HEAD from today.

    This proves local objects still exist for interactive input only. It neither
    changes an observation nor grants remote coverage, handoff or cleanup.
    """
    from followup_binding import when, git
    key = uuid.UUID(workspace['id']).bytes
    repos = {str(uuid.UUID(bytes=rid)): (Path(path), name) for rid, path, name in db.execute(
        """SELECT r.id,r.path,r.name FROM repos r JOIN workspace_repos wr ON r.id=wr.repo_id
           WHERE wr.workspace_id=?""", (key,))}
    originals = {rid: set() for rid in repos}
    reason = 'Failed Git observation lacks matching original commits. Review the saved turn'
    for execution in failures:
        eid = str(uuid.UUID(bytes=execution))
        row = db.execute("""SELECT j.request,j.observation_report,e.completed_at,e.session_id
                            FROM turn_github_sync j JOIN execution_processes e ON e.id=j.execution_process_id
                            JOIN sessions s ON s.id=e.session_id AND s.workspace_id=j.workspace_id
                            WHERE j.execution_process_id=? AND j.workspace_id=? AND e.dropped=0
                            AND e.status='completed' AND e.exit_code=0 AND j.state!='verified'""",
                         (execution, key)).fetchone()
        check.require(row and row[1] and row[2], reason)
        request, report = json.loads(row[0]), json.loads(row[1])
        check.require(all(r.get('workspace') == workspace['id'] and r.get('turn') == eid
                          for r in (request, report))
                      and request.get('session') == str(uuid.UUID(bytes=row[3]))
                      and report.get('version') == 2 and report.get('state') == 'blocked'
                      and report.get('reason') in RETAINED_FAILURES, reason)
        states = db.execute("""SELECT repo_id,before_head_commit,after_head_commit,updated_at
                               FROM execution_process_repo_states WHERE execution_process_id=?""",
                            (execution,)).fetchall()
        requested = request['repositories']
        check.require(repos and len(states) == len(requested) == len(repos)
                      and {r['id'] for r in requested} == set(repos)
                      and {str(uuid.UUID(bytes=r[0])) for r in states} == set(repos), reason)
        for item in requested:
            _, name = repos[item['id']]
            check.require(Path(item['path']) in (
                check.POOL / Path(workspace['container_ref']).name / name,
                check.SERVING / Path(workspace['container_ref']).name / name), reason)
        for rid, before, after, captured in states:
            check.require(0 <= when(captured) - when(row[2]) <= 5
                          and all(re.fullmatch('[0-9a-f]{40}|[0-9a-f]{64}', c or '')
                                  for c in (before, after)), reason)
            originals[str(uuid.UUID(bytes=rid))].update((before, after))
    for rid, commits in originals.items():
        for commit in commits:
            try:
                exists = git(repos[rid][0], 'rev-parse', '--verify', commit + '^{commit}') == commit
            except (OSError, subprocess.SubprocessError):
                exists = False
            check.require(exists, reason)


def ordinary_boundary(api, sid, wid, ids, target, custody):
    """Green permits ordinary input while retaining historical uncertainty.

    Provider handoff, publication and cleanup still require full preservation.
    The same rules apply with a terminal open, a retained input or neither.
    """
    workspace = check.read(api, 'workspaces/' + wid)
    check.require(workspace['id'] == wid, 'Workspace identity changed')
    no_children(api, ids)
    with closing(sqlite3.connect(check.DATABASE.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
        db.execute('BEGIN')
        latest = owner_rows(db, wid, sid, target['predecessor_execution_id'])
        key = uuid.UUID(wid).bytes
        check.require(db.execute('SELECT branch,container_ref FROM workspaces WHERE id=?', (key,)).fetchone()
                      == (workspace['branch'], workspace['container_ref']), 'Workspace binding changed')
        records = db.execute("""SELECT execution_process_id,writer_group,observation_state
                                FROM turn_github_sync WHERE workspace_id=?
                                ORDER BY created_at DESC,rowid DESC LIMIT 4097""", (key,)).fetchall()
        visible = [(r['execution_process_id'], r['observation_state']) for r in custody['checkpoints']]
        check.require(records and len(records) <= 4096 and records[0][0] == latest[0]
                      and [(str(uuid.UUID(bytes=r[0])), r[2]) for r in records[:64]] == visible,
                      'Native Git observations changed. Refresh the workspace')
        check.require(all(row[2] in ('observed', 'failed') for row in records),
                      'Git observation is pending or incomplete. Wait for the writer to finish')
        check.quiescent({row[1] for row in records})
        failed = [row[0] for row in records if row[2] == 'failed']
        if failed:
            retained_originals(db, workspace, failed)
    if target['conflicting_jobs']:
        root = Path(workspace['container_ref']).resolve(strict=True)
        roots = [root]
        for repo in check.read(api, 'workspaces/' + wid + '/repos', list):
            leaf = root / repo['name']
            if leaf.is_symlink():
                roots.append(leaf.resolve(strict=True))
        return host_users(wid, roots, True)
    return []


if __name__ == '__main__':
    # One request on a systemd-owned local socket. No network, writes or subprocesses.
    with socket.socket(fileno=0) as connection:
        try:
            observe(connection)
        except Exception as error:
            print('process check held', type(error).__name__, file=sys.stderr)
