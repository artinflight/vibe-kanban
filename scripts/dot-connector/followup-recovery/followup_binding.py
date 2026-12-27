"""Narrow local branch reconciliation for ordinary Vibe and Dot inputs.

One existing registered checkout, one successful native turn and one field.
Never edits Git, history, drafts or input/observation records. No launch API.
"""
from contextlib import closing
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import struct
import subprocess
import urllib.request
import uuid

import followup_boundary as boundary
import followup_checkout as check

SOCKET = Path('/run/user') / str(os.getuid()) / 'vk-followup-binding' / 'owner.sock'
REFUSED = 'Branch change lacks a unique completed-turn checkout binding'
SERVICE_DB = check.SERVICE_DB


class LocalAPI:
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args):
            return None

    @staticmethod
    def http_get(path):
        # All paths here are built from fixed routes and canonical UUIDs.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), LocalAPI.NoRedirect)
        with opener.open('http://127.0.0.1:4720' + path, timeout=3) as stream:
            return json.loads(stream.read(2**20))


def git(repo, *args):
    # No optional index writes, repository hooks, fsmonitor or lazy fetching.
    return subprocess.check_output(
        ['/usr/bin/git', '--no-optional-locks', '-c', 'core.fsmonitor=false',
         '-c', 'core.hooksPath=/dev/null', '-C', str(repo), *args],
        env={'PATH': '/usr/bin:/bin', 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null',
             'GIT_NO_LAZY_FETCH': '1', 'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_TERMINAL_PROMPT': '0'},
        stderr=subprocess.DEVNULL, timeout=3).decode().rstrip('\n')


def when(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()


def inventory(db, workspace, repo, path, new):
    key, rid = uuid.UUID(workspace['id']).bytes, uuid.UUID(repo['id']).bytes
    owner = db.execute("""SELECT w.branch,w.container_ref,w.archived,w.worktree_deleted,
                                r.id,r.name,r.path,wr.target_branch
                         FROM workspaces w JOIN workspace_repos wr ON w.id=wr.workspace_id
                         JOIN repos r ON r.id=wr.repo_id WHERE w.id=?""", (key,)).fetchall()
    check.require(owner == [(workspace['branch'], workspace['container_ref'], 0, 0,
                             rid, repo['name'], repo['path'], repo['target_branch'])], REFUSED)
    others = db.execute("""SELECT w.branch,w.container_ref FROM workspaces w
                           JOIN workspace_repos wr ON wr.workspace_id=w.id
                           WHERE wr.repo_id=? AND w.id!=?""", (rid, key))
    dest = path.resolve(strict=True)
    for branch, ref in others:
        check.require(branch != new, 'Another workspace owns this branch')
        if ref:
            root = Path(ref)
            other = root / repo['name']
            if root.exists():
                check.require(not root.samefile(dest) and not root.samefile(path.parent)
                              and not (other.exists() and other.samefile(dest)),
                              'Another workspace owns this checkout')


def check_alias_owner(workspace, repos, terminals):
    # Vibe's root cwd scan cannot see through a leaf symlink to a different
    # checkout. Include the physical target, even on subsequent ordinary sends.
    check.require(len(repos) == 1, 'Multiple repository aliases require review')
    repo = repos[0]
    path = check.POOL / Path(workspace['container_ref']).name / repo['name']
    with closing(sqlite3.connect(check.DATABASE.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
        db.execute('BEGIN')
        inventory(db, workspace, repo, path, workspace['branch'])
    users = boundary.host_users(workspace['id'], [path.parent, path.resolve(strict=True)], bool(terminals))
    check.require(not terminals or users == terminals, 'Integrated terminal changed during preparation')


def native_proof(db, w, sid, eid, repo, path, new, inputs):
    key = uuid.UUID(w['id']).bytes
    latest = boundary.owner_rows(db, w['id'], sid, eid)
    state = db.execute("""SELECT repo_id,before_head_commit,after_head_commit,updated_at
                          FROM execution_process_repo_states WHERE execution_process_id=?""",
                       (latest[0],)).fetchall()
    check.require(len(state) == 1 and state[0][0] == uuid.UUID(repo['id']).bytes, REFUSED)
    _, before, after, captured = state[0]
    check.require(before and after
                  and 0 <= when(captured) - when(latest[5]) <= 5, REFUSED)
    # Branch reuse after the turn, a different native session, or two active
    # producers cannot establish provenance for a changed checkout.
    overlap = db.execute("""SELECT 1 FROM execution_processes e JOIN sessions s ON s.id=e.session_id
                            WHERE s.workspace_id=? AND e.id!=? AND e.created_at<=?
                            AND (e.completed_at IS NULL OR e.completed_at>=?) LIMIT 1""",
                         (key, latest[0], captured, latest[6])).fetchone()
    turn = db.execute("""SELECT 1 FROM coding_agent_turns WHERE execution_process_id=?
                         AND length(trim(summary))>0""", (latest[0],)).fetchone()
    check.require(not overlap and turn, REFUSED)
    job = db.execute("""SELECT writer_group,observation_state,request FROM turn_github_sync
                        WHERE workspace_id=? AND execution_process_id=?""", (key, latest[0])).fetchone()
    check.require(job and job[1] in ('observed', 'failed'), REFUSED)
    request = json.loads(job[2])
    entries = request['repositories']
    check.require(request['workspace'] == w['id'] and request['turn'] == eid and request['session'] == sid
                  and len(entries) == 1 and entries[0]['id'] == repo['id']
                  and Path(entries[0]['path']) in (path, check.SERVING / path.parent.name / path.name),
                  REFUSED)
    retained = sorted(str(uuid.UUID(bytes=row[0])) for row in db.execute(
        "SELECT id FROM turn_github_sync_incoming WHERE workspace_id=? AND state='received'", (key,)))
    check.require(retained == inputs, 'Retained inputs changed')
    admin = Path(check.git_reference(path / '.git').removeprefix('gitdir: '))
    start, finish = when(latest[6]), when(captured)
    head = (admin / 'HEAD').lstat()
    changed = path.lstat() if path.is_symlink() else head
    if before == after or changed.st_ctime < start:
        # Same-tip switches and switches inside an unchanged symlink need
        # independent, worktree-local Git evidence. A matching tip alone is
        # insufficient. Read only the final bounded portion of the reflog.
        check.require(start <= head.st_ctime <= finish and changed.st_ctime <= finish, REFUSED)
        with check.open_existing(admin / 'logs/HEAD') as stream:
            stream.seek(max(0, os.fstat(stream.fileno()).st_size - 65536))
            entries = stream.read(65536).splitlines()
        message = ('checkout: moving from ' + w['branch'] + ' to ' + new).encode()
        switches = [r.partition(b'\t') for r in entries if b'\tcheckout: moving from ' in r]
        check.require(switches and switches[-1][2] == message, REFUSED)
        fields = switches[-1][0].split()
        check.require(fields[0].decode() == before and int(start) <= int(fields[-2]) <= finish, REFUSED)
        changed = head
    check.require(start <= changed.st_ctime <= finish, REFUSED)
    inventory(db, w, repo, path, new)
    return before, after, job[0], changed.st_ctime_ns


def checkout_proof(w, repo, path, new):
    check.require(new != w['branch'] and new != repo['target_branch']
                  and new not in ('main', 'master', 'staging')
                  and (not path.is_symlink() or (
                      path.resolve(strict=True).parent == check.POOL / repo['name']
                      and path.readlink() == path.resolve(strict=True))), REFUSED)
    check.checkout(dict(w, branch=new), [repo])
    common = Path(repo['path']) / '.git'
    check.require(Path(git(path, 'rev-parse', '--path-format=absolute', '--git-common-dir')).samefile(common)
                  and git(path, 'symbolic-ref', 'HEAD') == 'refs/heads/' + new, REFUSED)
    old_ref, new_ref = 'refs/heads/' + w['branch'], 'refs/heads/' + new
    for ref in (old_ref, new_ref):
        git(path, 'check-ref-format', ref)
    records = git(path, 'worktree', 'list', '--porcelain', '-z').split('\0\0')
    owners = [r.split('\0') for r in records if 'branch ' + new_ref in r.split('\0')]
    check.require(len(owners) == 1 and Path(owners[0][0].removeprefix('worktree ')).samefile(path)
                  and not any(v.startswith(('locked', 'prunable')) for v in owners[0])
                  and not any('branch ' + old_ref in r.split('\0') for r in records),
                  'Branch worktree registration is ambiguous')
    check.require(not git(path, 'status', '--porcelain=v1', '--untracked-files=normal'),
                  'Changed checkout contains uncommitted work')
    return (git(path, 'rev-parse', '--verify', old_ref + '^{commit}'),
            git(path, 'rev-parse', '--verify', new_ref + '^{commit}'))


def candidate(api, wid, sid, eid):
    w = check.read(api, 'workspaces/' + wid)
    repos = check.read(api, 'workspaces/' + wid + '/repos', list)
    check.require(w['id'] == wid and len(repos) == 1, REFUSED)
    try:
        check.checkout(w, repos)
    except check.BranchMismatch:
        pass
    else:
        return None
    repo = repos[0]
    path = check.POOL / Path(w['container_ref']).name / repo['name']
    admin = Path(check.git_reference(path / '.git').removeprefix('gitdir: '))
    ref = check.git_reference(admin / 'HEAD')
    check.require(ref.startswith('ref: refs/heads/'), REFUSED)
    new = ref.removeprefix('ref: refs/heads/')
    binding = check.checkout(dict(w, branch=new), repos)[0]
    idle = check.idle_snapshot(api, sid, wid)
    check.require(idle[2] == eid and not idle[4], REFUSED)
    boundary.no_children(api, idle[0])
    return w, repo, path, new, binding, idle


def reconcile(wid, sid, eid, apply=True):
    """Recheck under exclusive archive custody. The writer lock covers only CAS."""
    root = check.identity(check.CUSTODY)
    with check.open_existing(check.CUSTODY / (wid + '.lock')) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        check.check_lock(lock, root)
        check.check_schedule()
        proposal = candidate(LocalAPI, wid, sid, eid)
        if proposal is None:
            return 'current'
        w, repo, path, new, binding, idle = proposal
        check.require(SERVICE_DB.samefile(check.DATABASE), REFUSED)
        heads = checkout_proof(w, repo, path, new)
        with closing(sqlite3.connect(check.DATABASE.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
            db.execute('BEGIN')
            proof = native_proof(db, w, sid, eid, repo, path, new, idle[1])
            check.require(heads == proof[:2], REFUSED)
            groups = {r[0] for r in db.execute(
                'SELECT writer_group FROM turn_github_sync WHERE workspace_id=?',
                (uuid.UUID(wid).bytes,))}
        check.quiescent(groups)
        boundary.host_users(wid, [path.parent, path.resolve(strict=True)] if path.is_symlink() else [path.parent], False)
        if not apply:
            return 'proven'
        check.require(candidate(LocalAPI, wid, sid, eid) == proposal, 'Checkout or session changed')
        check.require(checkout_proof(w, repo, path, new) == heads, REFUSED)
        check.check_schedule()
        check.check_lock(lock, root)
        boundary.host_users(wid, [path.parent, path.resolve(strict=True)] if path.is_symlink() else [path.parent], False)
        check.quiescent(groups)
        # Never run external commands, wait on the backend or touch an input under
        # the SQL writer lock. Re-read identities and recheck competing owners.
        with closing(sqlite3.connect(check.DATABASE.as_uri() + '?mode=rw', uri=True, timeout=0.5)) as db:
            db.execute('BEGIN IMMEDIATE')
            check.require(native_proof(db, w, sid, eid, repo, path, new, idle[1]) == proof
                          and check.checkout(dict(w, branch=new), [repo])[0] == binding, REFUSED)
            changed = db.execute("""UPDATE workspaces SET branch=?
                                    WHERE id=? AND branch=? AND container_ref=?
                                    AND archived=0 AND worktree_deleted=0""",
                                 (new, uuid.UUID(wid).bytes, w['branch'], w['container_ref']))
            check.require(changed.rowcount == 1 and db.total_changes == 1, REFUSED)
            check.check_lock(lock, root)
            db.commit()
        print(json.dumps(dict(result='bound', workspace=wid, session=sid, predecessor=eid,
                              before=heads[0], after=heads[1])), flush=True)
        return 'bound'


def request(wid, sid, eid):
    """The connector has read-only system access. Request proof by identity only."""
    check.require(eid and SOCKET.parent.stat().st_uid == os.getuid()
                  and not SOCKET.parent.stat().st_mode & 0o077, REFUSED)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(12)
        client.connect(str(SOCKET))
        check.require(peer(client) == os.getuid(), REFUSED)
        client.sendall(b''.join(uuid.UUID(k).bytes for k in (wid, sid, eid)))
        client.shutdown(socket.SHUT_WR)
        check.require(client.recv(1) == b'1', REFUSED)


def peer(sock):
    return struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]


def handle(client):
    check.require(peer(client) == os.getuid(), REFUSED)
    client.settimeout(2)
    with client.makefile('rb') as stream:
        payload = stream.read(49)
    check.require(len(payload) == 48, REFUSED)
    keys = [str(uuid.UUID(bytes=payload[i:i + 16])) for i in range(0, 48, 16)]
    status = reconcile(*keys)
    if status == 'bound':
        # Only follow future changes for sessions which have already proved a
        # legitimate switch through Dot. No historical workspace sweep.
        remember(*keys)
    client.sendall(b'1')


def remember(wid, sid, eid):
    dest = registry() / sid
    temporary = dest.with_suffix('.new')
    temporary.write_text(json.dumps([wid, eid]))
    temporary.replace(dest)


def registry():
    return Path(os.environ['STATE_DIRECTORY'])


def completed_changes():
    """Keep a previously reconciled chat ready for its next Vibe browser send."""
    with closing(sqlite3.connect(check.DATABASE.as_uri() + '?mode=ro', uri=True, timeout=0.5)) as db:
        for entry in registry().iterdir():
            if not re.fullmatch(r'[a-f0-9-]{36}', entry.name):
                continue
            sid = str(uuid.UUID(entry.name))
            wid, previous = json.loads(entry.read_text())
            row = db.execute("""SELECT id,status,exit_code FROM execution_processes
                                WHERE session_id=? AND run_reason='codingagent' AND dropped=0
                                ORDER BY created_at DESC,rowid DESC LIMIT 1""",
                             (uuid.UUID(sid).bytes,)).fetchone()
            if row and row[1:] == ('completed', 0):
                eid = str(uuid.UUID(bytes=row[0]))
                if eid == previous:
                    continue
                # Terminal status may be exposed before repo states or the
                # preservation callback. Wait for those facts before proving.
                ready = db.execute('''SELECT 1 FROM execution_process_repo_states r
                                   JOIN turn_github_sync j USING(execution_process_id)
                                   WHERE r.execution_process_id=? AND r.after_head_commit IS NOT NULL
                                   AND j.observation_state IN ('observed','failed')''', (row[0],)).fetchone()
                if ready:
                    yield str(uuid.UUID(wid)), sid, eid


def serve():
    # Socket and registry are private directories created by the user service.
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(SOCKET))
        server.listen(4)
        server.settimeout(3)
        attempted = {}
        while True:
            try:
                client, _ = server.accept()
            except socket.timeout:
                try:
                    for wid, sid, eid in completed_changes():
                        # Do not repeatedly attempt a disputed change. A new
                        # explicit Dot send can request a fresh proof later.
                        if attempted.get(sid) == eid:
                            continue
                        attempted[sid] = eid
                        try:
                            reconcile(wid, sid, eid)
                            remember(wid, sid, eid)
                        except Exception as error:
                            print('held', wid, eid, type(error).__name__, flush=True)
                except Exception as error:
                    print('monitor unavailable', type(error).__name__, flush=True)
                continue
            with client:
                try:
                    handle(client)
                except Exception as error:
                    print('binding held', type(error).__name__, flush=True)


if __name__ == '__main__':
    serve()
