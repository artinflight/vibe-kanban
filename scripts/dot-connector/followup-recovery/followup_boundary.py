"""Ordinary follow-up ownership facts shared by the connector and local reconciler."""
from contextlib import closing
from datetime import datetime, timezone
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
import stat
import time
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


def terminal(status, code):
    return ((status == 'completed' and code == 0)
            or (status == 'failed' and isinstance(code, int) and code != 0)
            or (status == 'killed' and (code is None or code != 0)))


def pre_worker_anchor(db, key, latest, receipts):
    """Only ordinary input may use the immediately preceding real Git owner."""
    from followup_binding import when
    hold = 'Launch has no verified worker receipt or matching prior Git capture. Review the retained input'
    execution, session = latest[:2]
    receipt = db.execute("""
        SELECT f.input_id,f.recorded_at FROM pre_worker_failures f
        JOIN execution_processes e ON e.id=f.execution_id
        WHERE f.execution_id=? AND f.workspace_id=? AND f.session_id=? AND f.started_at=e.started_at
          AND e.created_at=f.started_at AND e.dropped=0 AND e.run_reason='codingagent'
          AND NOT EXISTS(SELECT 1 FROM coding_agent_turns WHERE execution_process_id=e.id)
          AND NOT EXISTS(SELECT 1 FROM turn_github_sync WHERE execution_process_id=e.id)
          AND NOT EXISTS(SELECT 1 FROM execution_process_logs WHERE execution_id=e.id)
    """, (execution, key, session)).fetchone()
    check.require(receipt and any(
        r.get('execution_id') == str(uuid.UUID(bytes=execution))
        and r.get('session_id') == str(uuid.UUID(bytes=session))
        and r.get('input_id') == str(uuid.UUID(bytes=receipt[0]))
        and r.get('recorded_at') == receipt[1] and r.get('reason') == 'failed_before_worker_start'
        for r in receipts), hold)
    anchor = db.execute("""
        SELECT e.id,e.session_id,e.status,e.exit_code,e.dropped,e.completed_at,e.started_at,e.run_reason
        FROM execution_processes e JOIN sessions s ON s.id=e.session_id
        WHERE s.workspace_id=? ORDER BY e.created_at DESC,e.rowid DESC LIMIT 1 OFFSET 1
    """, (key,)).fetchone()
    check.require(anchor and anchor[1] == session and anchor[2:5] == ('completed', 0, 0)
                  and anchor[7] == 'codingagent' and when(anchor[5]) < when(latest[6])
                  <= when(latest[5]), hold)
    repos = {r[0] for r in db.execute('SELECT repo_id FROM workspace_repos WHERE workspace_id=?', (key,))}
    def heads(eid):
        return {rid: (before, after) for rid, before, after in db.execute(
            'SELECT repo_id,before_head_commit,after_head_commit FROM execution_process_repo_states WHERE execution_process_id=?',
            (eid,))}
    before, prior = heads(execution), heads(anchor[0])
    check.require(repos and repos == before.keys() == prior.keys()
                  and all(prior[r][1] and before[r] == (prior[r][1], None) for r in repos), hold)
    return anchor


def owner_rows(db, wid, sid, previous, *, ordinary=False, receipts=()):
    """A queued target can mask other states. Verify actual owners independently."""
    key = uuid.UUID(wid).bytes
    latest = db.execute("""
        SELECT e.id, e.session_id, e.status, e.exit_code, e.dropped, e.completed_at,
               e.started_at, e.run_reason
        FROM execution_processes e JOIN sessions s ON s.id=e.session_id
        WHERE s.workspace_id=? ORDER BY e.created_at DESC,e.rowid DESC LIMIT 1
    """, (key,)).fetchone()
    check.require(previous and latest and latest[:2] == (
        uuid.UUID(previous).bytes, uuid.UUID(sid).bytes)
        and (terminal(latest[2], latest[3])
             or (ordinary and receipts and latest[2:4] == ('failed', None))) and not latest[4]
        and (ordinary or latest[2] == 'completed')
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
    if latest[2:4] == ('failed', None):
        return pre_worker_anchor(db, key, latest, receipts)
    return latest


def no_children(api, ids):
    for session in ids:
        jobs = check.read(api, 'execution-processes/subagents/session?session_id=' + session, list)
        check.require(all(j['session_id'] == session and j['status'] in ('completed', 'failed')
                          for j in jobs), 'Workspace has an active or unresolved child job')


# These are terminal capture failures. Missing evidence, an in-flight
# observation and a failed publication/owner check are different states.
HISTORY = 'completed original history observation failed'
NO_MATCH = 'completion observation has no matching original obligation'
MOVED = 'original repository identity changed'
RETAINED_FAILURES = {
    HISTORY,
    NO_MATCH,
    'preservation IO or contract failure',
    'affected repository inventory differs from admitted turn',
}


# Read the writer's preserved obligations in place. This release pins the
# same root as Green's VK_TURN_GIT_PRESERVATION_CONFIG. Never update the
# writer's files, report, observation status, incoming inputs or queue.
LEDGER = Path('/mnt/vk-storage/vk-combined-safe-idle-release-20261013/'
              'release-runtime-e7d09912-20261014/github-ledger')
RETAINED = ('completed-turn observation is unproven; original obligation retained; '
            'scoped reconciliation required')
MISSING = 'The saved turn lacks matching Git evidence. Review its repository inventory and captures'
OBJECTS = 'One or more original commits are unavailable locally. Restore the exact Git objects before sending'
PENDING = 'Git observation is pending or incomplete. Wait for the writer to finish'
INVENTORY = 'affected repository inventory differs from admitted turn'


def read_ledger(wid, eid):
    root = LEDGER / wid
    check.require(root.resolve(strict=True) == root and LEDGER.stat().st_uid == os.getuid()
                  and not LEDGER.stat().st_mode & 0o077 and root.stat().st_uid == os.getuid(), MISSING)
    with check.open_existing(root / (eid + '.json')) as source:
        info = os.fstat(source.fileno())
        check.require(stat.S_ISREG(info.st_mode) and info.st_size <= 4 * 1024**2
                      and info.st_uid == os.getuid() and not info.st_mode & 0o077, MISSING)
        raw = source.read(info.st_size + 1)
        check.require(len(raw) == info.st_size and os.fstat(source.fileno()).st_ctime_ns == info.st_ctime_ns,
                      MISSING)
    record = json.loads(raw)
    check.require(record.get('workspace') == wid and record.get('turn') == eid
                  and record.get('version') == 2,
                  MISSING)
    return record, hashlib.sha256(raw).hexdigest()


def inventory_matches(items, paths):
    return (len(items) == len(paths) and {i['id'] for i in items} == set(paths)
            and all(Path(i['path']) in paths[i['id']] for i in items))


def prior_location(db, wid, execution, ident, obligation, current):
    """Bind a carried path to the last observed turn. Never open the old checkout."""
    old = Path(obligation['path'])
    check.require(old.parent.parent == check.POOL and old.name == current.name
                  and old.parent.name.startswith(wid[:4] + '-') and old != current
                  and not obligation.get('unverifiable'), MISSING)
    try:
        old.parent.lstat()
    except FileNotFoundError:
        pass
    else:
        raise check.Hold('The earlier workspace path still exists. Review both registrations')
    prior = db.execute("""
        SELECT j.execution_process_id,j.request,e.session_id,r.after_head_commit
        FROM turn_github_sync j JOIN execution_processes e ON e.id=j.execution_process_id
        JOIN sessions s ON s.id=e.session_id AND s.workspace_id=j.workspace_id
        JOIN execution_process_repo_states r ON r.execution_process_id=e.id
        WHERE j.workspace_id=? AND j.observation_state='observed' AND r.repo_id=?
          AND e.dropped=0 AND e.run_reason='codingagent'
          AND j.created_at < (SELECT created_at FROM turn_github_sync WHERE execution_process_id=?)
        ORDER BY j.created_at DESC,j.rowid DESC LIMIT 1
    """, (uuid.UUID(wid).bytes, uuid.UUID(ident).bytes, execution)).fetchone()
    check.require(prior, MISSING)
    eid = str(uuid.UUID(bytes=prior[0]))
    session = str(uuid.UUID(bytes=prior[2]))
    request = json.loads(prior[1])
    anchor, digest = read_ledger(wid, eid)
    previous = [Path(r['path']) for r in request['repositories'] if r['id'] == ident]
    check.require(request.get('turn') == eid and request.get('workspace') == wid
                  and request.get('session') == session and anchor.get('session') == session
                  and len(previous) == 1 and previous[0] in (old, check.SERVING / old.parent.name / old.name)
                  and anchor.get('observation_complete') is True
                  and anchor['obligations'][ident] == obligation
                  and prior[3] in obligation['commits']
                  and [(r['path'], r['head']) for r in anchor['terminal_sources'] if r['id'] == ident]
                  == [(str(old), prior[3])], MISSING)
    return dict(turn=eid, ledger_sha256=digest)


def inherited_flag(db, wid, execution, ident, before, obligation):
    """Prove a pending turn inherited its flag from the immediate predecessor."""
    row = db.execute("""
        SELECT j.execution_process_id,e.session_id,r.after_head_commit,j.observation_state
        FROM turn_github_sync j JOIN execution_processes e ON e.id=j.execution_process_id
        JOIN sessions s ON s.id=e.session_id AND s.workspace_id=j.workspace_id
        LEFT JOIN execution_process_repo_states r ON r.execution_process_id=e.id AND r.repo_id=?
        WHERE j.workspace_id=? AND j.created_at < (
            SELECT created_at FROM turn_github_sync WHERE execution_process_id=?)
        ORDER BY j.created_at DESC,j.rowid DESC LIMIT 1
    """, (uuid.UUID(ident).bytes, uuid.UUID(wid).bytes, execution)).fetchone()
    # ordinary_boundary also verifies every unresolved predecessor individually.
    check.require(row and row[2] == before and row[3] in ('failed', 'pending'), MISSING)
    eid = str(uuid.UUID(bytes=row[0]))
    prior, digest = read_ledger(wid, eid)
    check.require(prior.get('session') == str(uuid.UUID(bytes=row[1]))
                  and prior.get('reason') == RETAINED and prior.get('state') == 'blocked'
                  and prior['obligations'][ident] == obligation, MISSING)
    return dict(turn=eid, ledger_sha256=digest)


def verify_history(record, report, paths, states):
    # A sticky publication failure can coexist with a complete pair of
    # independently captured native endpoints. Require the original failed
    # report AND its retained ledger. Neither is a successful observation.
    heads = {str(uuid.UUID(bytes=r[0])): r[2] for r in states}
    sources = record['terminal_sources']
    check.require(record.get('observation_complete') is False
                  and inventory_matches(record['terminal_inventory'], paths)
                  and inventory_matches(record['observation_inventory'], paths)
                  and report.get('observation_complete') is False
                  and all(report.get(k) == record[k] for k in (
                      'session', 'obligations', 'observation_inventory',
                      'terminal_inventory', 'terminal_sources', 'repositories'))
                  and len({r['id'] for r in sources}) == len(sources)
                  and all(r['id'] in heads and r['head'] == heads[r['id']]
                          and Path(r['path']) in paths[r['id']] for r in sources), MISSING)


OVERLAP = ('Overlapping historical turns lack a shared Git boundary. '
           'Review their sessions, original commits and immediate successor')


def capture_groups(db, key):
    """Include every execution, even dropped, unobserved and non-agent writers."""
    from followup_binding import when
    rows = db.execute("""
        SELECT e.id,e.created_at,e.started_at,e.completed_at,max(r.updated_at)
        FROM execution_processes e JOIN sessions s ON s.id=e.session_id
        LEFT JOIN execution_process_repo_states r ON r.execution_process_id=e.id
        WHERE s.workspace_id=? GROUP BY e.id
        ORDER BY julianday(e.created_at),e.rowid LIMIT 4097
    """, (key,)).fetchall()
    check.require(len(rows) <= 4096, OVERLAP)
    group = []
    end = 0
    for execution, created, started, finished, captured in rows:
        check.require(created and started and finished, OVERLAP)
        start = when(created)
        check.require(start <= when(started) <= when(finished), OVERLAP)
        if start > end:
            if len(group) > 1:
                yield group, execution
            group = []
        group.append(execution)
        end = max(end, when(finished), when(captured or finished))
    if len(group) > 1:
        yield group, None


def verify_overlaps(db, key, eligible, outcomes, repos):
    """Prove local retention for closed legacy intervals, never writer exclusivity."""
    from followup_binding import git
    turns = {uuid.UUID(t['execution']).bytes: t for t in outcomes}
    pending = {e for e, t in turns.items() if t['witness'] == 'overlap_pending'}
    if not pending:
        return
    for group, successor in capture_groups(db, key):
        if pending.isdisjoint(group):
            continue
        # Every peer and the first later admission must have independently
        # passed the full legacy ledger, identity and native endpoint checks.
        cohort = [*group, successor]
        check.require(all(e in eligible for e in cohort)
                      and len({turns[e]['session'] for e in cohort}) == 1, OVERLAP)
        first = turns[group[0]]
        following = turns[successor]
        check.require(all(turns[e]['heads'] == first['heads'] for e in group)
                      and any(turns[e]['capture_delay'] <= 5 for e in group), OVERLAP)
        # Re-read only the successor's obligations and bind them to the
        # exact ledger verified above. Avoid retaining all historical ledgers.
        record, digest = read_ledger(str(uuid.UUID(bytes=key)), following['execution'])
        check.require(digest == following['ledger_sha256'], OVERLAP)
        for rid, (before, after) in first['heads'].items():
            admitted = following['heads'][rid][0]
            check.require(before == after and after in record['obligations'][rid]['commits'], OVERLAP)
            if after != admitted:
                # A later fast-forward is evidence only for timely, identical
                # captures. A late capture always needs the exact next head.
                check.require(all(turns[e]['capture_delay'] <= 5 for e in group)
                              and all(re.fullmatch('[0-9a-f]{40}|[0-9a-f]{64}', h)
                                      for h in (after, admitted)), OVERLAP)
                try:
                    git(repos[rid][0], 'merge-base', '--is-ancestor', after, admitted)
                except (OSError, subprocess.SubprocessError):
                    raise check.Hold(OVERLAP) from None
        for e in group:
            turns[e].update(witness='shared_terminal_heads', successor=following['execution'])
        pending.difference_update(group)
    check.require(not pending, OVERLAP)


# Reviewed version-2 admission ledger digest -> (immediate successor, unchanged HEAD).
# The digest binds workspace, session, execution, inventory and retained obligations.
# This is local continuation evidence only. The Git publication failure remains.
INTERRUPTED_ADMISSIONS = {
    'cbce261e8375dd90c12d82dc6308e400c403db4b5d8de6419b757f0b050e7765':
        '073aed59cec36740e29847ec7c73a3bb877af39fc7fa961b15546cdcb48941f4',
}


def reviewed_interruption(db, execution, session, record, expected, successor, states):
    """Corroborate a stopped writer whose original admission never completed."""
    reason = 'reviewed baseline symlink or target tree changed'
    check.require(record.get('admission_failure') == record.get('reason') == reason
                  and record.get('repositories') == [] and record.get('inventory_version') == 1
                  and record.get('session') == session and len(states) == 1
                  and record.get('observation_inventory') and successor
                  and successor[0], MISSING)
    rid, before, after, _, _ = states[0]
    obligation = record['obligations'][str(uuid.UUID(bytes=rid))]
    observed = f'{uuid.UUID(bytes=successor[0])}:{before}'
    check.require(before == after and not obligation.get('unverifiable')
                  and hashlib.sha256(observed.encode()).hexdigest() == expected, MISSING)
    pair = db.execute("""SELECT e.id, e.status, e.session_id, j.observation_state
                         FROM execution_processes e JOIN turn_github_sync j
                         ON e.id=j.execution_process_id WHERE e.id IN (?,?)
                         AND j.workspace_id=? AND e.dropped=0 AND e.completed_at IS NOT NULL""",
                      (execution, successor[0], uuid.UUID(record['workspace']).bytes)).fetchall()
    sid = uuid.UUID(session).bytes
    check.require(len(pair) == 2 and set(pair) == {
        (execution, 'killed', sid, 'pending'),
        (successor[0], 'completed', sid, 'observed')}, MISSING)


def carried_move(db, workspace, chain, session, paths, obligations):
    """Prove unchanged heads from an independently reviewed move to a late capture."""
    from followup_binding import when
    wid = workspace['id']
    anchor = chain[-1]
    check.require(len(chain) <= 4096, MISSING)
    # Check actual writer order, including dropped turns and other sessions.
    rows = db.execute("""
        SELECT e.id,e.created_at,e.started_at,e.completed_at,j.observation_state,j.observation_report,
               e.session_id,e.status,e.dropped,e.run_reason,j.request,j.state,j.report
        FROM execution_processes e JOIN sessions s ON s.id=e.session_id
        LEFT JOIN turn_github_sync j ON j.execution_process_id=e.id
        WHERE s.workspace_id=? AND julianday(e.created_at) BETWEEN
            (SELECT julianday(created_at) FROM execution_processes WHERE id=?) AND
            (SELECT julianday(created_at) FROM execution_processes WHERE id=?)
        ORDER BY julianday(e.created_at),e.rowid LIMIT 4097
    """, (uuid.UUID(wid).bytes, anchor, chain[0])).fetchall()
    check.require([r[0] for r in rows] == list(reversed(chain)), MISSING)
    expected = None
    last = 0
    for (execution, created, start, end, state, raw, owner, status, dropped, reason,
         request, job, report) in rows:
        eid = str(uuid.UUID(bytes=execution))
        record, digest = read_ledger(wid, eid)
        if execution == anchor:
            witness = dict(turn=eid, ledger_sha256=digest)
        request = json.loads(request)
        check.require(owner == uuid.UUID(session).bytes and status == 'completed'
                      and not dropped and reason == 'codingagent'
                      and request.get('session') == session and request.get('turn') == eid
                      and request.get('workspace') == wid and request.get('outcome') == 'running'
                      and request.get('writers_fenced') is False
                      and inventory_matches(request['repositories'], paths)
                      and ((job == 'waiting' and report is None)
                           or (job == 'blocked' and json.loads(report)['reason'] == RETAINED))
                      and state == 'failed' and json.loads(raw).get('reason') == NO_MATCH
                      and record.get('state') == 'blocked' and not record.get('observation_complete')
                      and record.get('session') == session and record.get('reason') == RETAINED
                      and record.get('admission_failure') == MOVED
                      and record.get('obligations') == obligations
                      and inventory_matches(record['observation_inventory'], paths)
                      and last < when(created) <= when(start) <= when(end), MISSING)
        heads = {}
        for rid, before, after, seen, captured in db.execute("""
                SELECT repo_id,before_head_commit,after_head_commit,created_at,updated_at
                FROM execution_process_repo_states WHERE execution_process_id=?""", (execution,)):
            ident = str(uuid.UUID(bytes=rid))
            check.require(ident not in heads and before and before == after
                          and 0 <= when(seen) - when(start) <= 5
                          and when(end) <= when(captured) <= time.time(), MISSING)
            heads[ident] = before
            last = max(last, when(captured))
        check.require(heads.keys() == paths.keys() and (expected is None or heads == expected), MISSING)
        expected = heads
    return witness


def corroborate(db, workspace, execution, session, start, finish, states, paths,
                request, originals, report, eligible, chain):
    """Separate proof for historical uncertainty, never a replacement observation."""
    from followup_binding import when, git
    wid = workspace['id']
    eid = str(uuid.UUID(bytes=execution))
    record, digest = read_ledger(wid, eid)
    reviewed = INTERRUPTED_ADMISSIONS.get(digest)
    check.require(record.get('state') == 'blocked' and not record.get('observation_complete')
                  and (record.get('reason') == RETAINED or reviewed is not None), MISSING)
    history = report.get('reason') == HISTORY
    if history:
        verify_history(record, report, paths, states)
    anchors = {}
    job_state, job_report = db.execute(
        'SELECT state, report FROM turn_github_sync WHERE execution_process_id=? AND workspace_id=?',
        (execution, uuid.UUID(wid).bytes)).fetchone()
    if job_state == 'blocked':
        blocked = json.loads(job_report or '{}')
        check.require(blocked.get('version') == 2 and blocked.get('turn') == eid
                      and blocked.get('workspace') == wid and blocked.get('state') == 'blocked'
                      and blocked.get('reason') == RETAINED, MISSING)
    else:
        check.require(job_state == 'waiting' and job_report is None, MISSING)
    legacy = 'session' not in request
    check.require((legacy and 'session' not in record and 'inventory_version' not in record)
                  or (not legacy and record.get('session') == session), MISSING)
    check.require(request.get('outcome') == 'running' and request.get('writers_fenced') is False
                  and set(record['obligations']) == set(paths), MISSING)
    if 'observation_inventory' in record:
        check.require(inventory_matches(record['observation_inventory'], paths), MISSING)

    # The normal proof needs a sole writer and the immediate successor.
    # Defer overlaps until all retained ledgers have been verified.
    captured = max(when(r[3]) for r in states)
    check.require(start <= finish <= captured <= time.time(), MISSING)
    others = db.execute("""SELECT e.id,e.created_at,e.completed_at,e.dropped,e.run_reason
                        FROM execution_processes e JOIN sessions s ON s.id=e.session_id
                        WHERE s.workspace_id=? AND e.id!=?
                        AND (julianday(e.completed_at) IS NULL OR julianday(e.completed_at)>=julianday(?))
                        ORDER BY julianday(e.created_at),e.rowid""",
                        (uuid.UUID(wid).bytes, execution, datetime.fromtimestamp(start, timezone.utc).isoformat()))
    successor = next(iter(others), None)
    overlap = successor is not None and when(successor[1]) <= captured
    if reviewed is not None:
        check.require(not overlap and job_state == 'waiting' and not legacy and not report, MISSING)
        reviewed_interruption(db, execution, session, record, reviewed, successor, states)
    if successor and not overlap:
        check.require(not successor[3] and successor[4] == 'codingagent', MISSING)
        next_states = db.execute("""SELECT repo_id,before_head_commit,created_at
                                  FROM execution_process_repo_states WHERE execution_process_id=?""",
                                 (successor[0],)).fetchall()
        check.require(len(next_states) == len(states)
                      and {row[0]: row[1] for row in next_states} == {r[0]: r[2] for r in states}
                      and all(0 <= when(r[2]) - when(successor[1]) <= 5 for r in next_states), MISSING)
    carried = None
    if (chain and report.get('reason') == NO_MATCH and record.get('admission_failure') == MOVED
            and any(o.get('unverifiable') for o in record['obligations'].values())):
        carried = carried_move(db, workspace, chain, session, paths, record['obligations'])
    for rid, before, after, end, created in states:
        ident = str(uuid.UUID(bytes=rid))
        obligation = record['obligations'][ident]
        commits = obligation['commits']
        check.require(0 <= when(created) - start <= 5 and when(end) >= finish
                      and isinstance(commits, list)
                      and (commits or (carried and obligation.get('unverifiable') is True)), MISSING)
        if Path(obligation['path']) not in paths[ident]:
            # A rename leaves the inherited obligation at its original path.
            # Native states still bind both endpoints to the same repo UUID.
            moved = (report.get('reason') in (NO_MATCH, None)
                     and record.get('admission_failure') == MOVED
                     and inventory_matches(record['observation_inventory'], paths))
            # A physical rename can fail linked-capture validation before
            # the admission inventory is persisted. Require the exact prior
            # observed obligation and unchanged native heads in that case.
            renamed = (report.get('reason') == INVENTORY
                       and record.get('admission_failure') == 'unproven linked checkout for original capture'
                       and record.get('repositories') == [] and 'observation_inventory' not in record
                       and before == after and before in commits
                       and inventory_matches(report.get('repositories', []), paths))
            check.require(not legacy and (moved or renamed), MISSING)
            anchors[ident] = carried or prior_location(
                db, wid, execution, ident, obligation, paths[ident][0])
        else:
            check.require(before in commits, MISSING)
            if history:
                check.require(obligation.get('unverifiable') is True and after in commits, MISSING)
            elif obligation.get('unverifiable'):
                # An interrupted successor can carry a previously proven local
                # boundary. It cannot introduce an unexplained failed capture.
                check.require(not report and not legacy and obligation['unverifiable'] is True
                              and inventory_matches(record['observation_inventory'], paths), MISSING)
                anchors[ident] = inherited_flag(db, wid, execution, ident, before, obligation)
        originals[ident].update(commits)
        if not successor:
            # The latest interrupted turn has no successor yet. Its native
            # after-HEAD must already exist and match this registered checkout.
            # Never infer a missing capture from the current checkout.
            path = paths[ident][0]
            check.require(not path.is_symlink() and git(path, 'symbolic-ref', 'HEAD') ==
                          'refs/heads/' + workspace['branch'] and git(path, 'rev-parse', 'HEAD') == after,
                          MISSING)
            if when(end) - finish > 5:
                reflog = git(path, 'reflog', '-1', '--date=unix', '--format=%H %gD', 'HEAD')
                match = re.fullmatch(re.escape(after) + r' HEAD@\{(\d+)\}', reflog)
                check.require(match and int(match[1]) <= finish, MISSING)
    if (legacy and report.get('reason') == INVENTORY and not anchors
            and record.get('repositories') == [] and 'session' not in report
            and 'observation_inventory' not in record
            and inventory_matches(report.get('repositories', []), paths)):
        eligible.add(execution)
    witness = 'next_start' if successor else 'registered_head'
    if overlap:
        check.require(execution in eligible, OVERLAP)
        witness = 'overlap_pending'
    return dict(ledger_sha256=digest, legacy_session=legacy, prior_evidence=anchors,
                witness=witness,
                successor=str(uuid.UUID(bytes=successor[0])) if successor else None)


# A closed set of independently reviewed historical records. Neither a
# workspace ID nor a commit alone confers permission. Each digest covers the
# entire set of native captures, private ledgers and registered repositories.
# New executions always take the ordinary path.
REVIEWED_CAPTURES = {
    'b53029b720b6ef5e6f8253e654f70bf520cf5327154dbf89eb13aad9eb78eb73': (
        38, '33a94c57d2eafea221a08de45a29d5c68b6b4e4d0d5a85e4d73ba7c83b6d655f'),
    '3aeb98f96840326fec16f806aca549e4f0734ecd561062742c3f20048e449660': (
        30, '3fa1d5b337680542bda1c2bc1e9211c126d21d213dd5f1a51bddb39471d2321e'),
    'd89d45c8a0fcd803f5753b429aed7a21e322516fbd465f055d5add6f870b2e2a': (
        11, '213a5de7cb2c3be5f10355bd28b179df0b4a88ea6b9b528acb75cd11a05e2feb'),
    'f10d9b180df1719789574ae0e313df9995a87ff48a0dd93c4a521722a8c267f5': (
        10, '1279141b5a906c53bf206ba10aeff67d7d6024908b619a314995ad79b6619a4a'),
    'dcb495926d88f6b6ec5ac30009c3388a5876f0272d9011d3136e8f0eefdf9a2d': (
        9, '666037721cd31d86af29fa4b8c9f3d855732f1e5a33ff3ad3bbb71d21e8706db'),
    '8ae36df57552c16ce58c3ef8b5142791edf49187102dbacf4b61e4da09a23017': (
        11, '6dbbb7c366f90d623b0868d3520299eb6cec8fc68d146402d345c78a9e59e012'),
}
REVIEW = 'Historical repository evidence changed. Review the original turns and checkout'


def closed_history(db, workspace, executions, paths, repos):
    from followup_binding import when
    key = uuid.UUID(workspace['id']).bytes
    facts = []
    commits = {rid: set() for rid in paths}
    for execution in executions:
        row = db.execute("""
            SELECT e.session_id,e.started_at,e.completed_at,e.status,e.exit_code,
                   j.request,j.observation_state,j.observation_report,j.writer_group,j.state,j.report
            FROM turn_github_sync j JOIN execution_processes e ON e.id=j.execution_process_id
            JOIN sessions s ON e.session_id=s.id AND j.workspace_id=s.workspace_id
            WHERE e.id=? AND j.workspace_id=? AND e.dropped=0 AND e.run_reason='codingagent'
              AND j.state IN ('blocked','waiting')
        """, (execution, key)).fetchone()
        check.require(row and row[1] and row[2] and terminal(row[3], row[4])
                      and when(row[1]) <= when(row[2]) <= time.time(), REVIEW)
        sid, eid = str(uuid.UUID(bytes=row[0])), str(uuid.UUID(bytes=execution))
        ledger, digest = read_ledger(workspace['id'], eid)
        request = json.loads(row[5])
        check.require(request.get('workspace') == workspace['id'] and request.get('turn') == eid
                      and request.get('session', sid) == sid and ledger.get('session', sid) == sid
                      and ledger['state'] == 'blocked' and not ledger.get('observation_complete')
                      and ledger['reason'] in (RETAINED, 'owner repository binding changed'), REVIEW)
        job = json.loads(row[10] or '{}')
        check.require((row[9] == 'waiting' and row[10] is None)
                      or (row[9] == 'blocked' and job.get('version') == 2
                          and job.get('workspace') == workspace['id'] and job.get('turn') == eid
                          and job.get('state') == 'blocked' and job.get('reason') == ledger['reason']),
                      REVIEW)
        report = json.loads(row[7] or '{}')
        check.require((row[6] == 'failed' and report.get('version') == 2
                       and report.get('state') == 'blocked' and report.get('turn') == eid
                       and report.get('workspace') == workspace['id']
                       and report.get('reason') in (INVENTORY, NO_MATCH))
                      or (row[6] == 'pending' and row[3] == 'killed' and row[7] is None), REVIEW)
        states = db.execute("""
            SELECT repo_id,before_head_commit,after_head_commit,created_at,updated_at
            FROM execution_process_repo_states WHERE execution_process_id=? ORDER BY repo_id
        """, (execution,)).fetchall()
        requested = {r['id']: Path(r['path']) for r in request['repositories']}
        check.require(states and len(states) == len(requested) == len(request['repositories'])
                      and set(requested) == set(ledger['obligations'])
                      and set(requested) == {str(uuid.UUID(bytes=r[0])) for r in states}
                      and requested.keys() <= paths.keys(), REVIEW)
        native = []
        for repo, before, after, created, captured in states:
            rid = str(uuid.UUID(bytes=repo))
            current = paths[rid][0]
            obligation = ledger['obligations'][rid]
            for path in (requested[rid], Path(obligation['path'])):
                if path not in paths[rid]:
                    check.require(path.parent.parent in (check.POOL, check.SERVING)
                                  and path.name == current.name
                                  and path.parent.name.startswith(workspace['id'][:4] + '-')
                                  and not os.path.lexists(path.parent), REVIEW)
            check.require(before and after and when(row[1]) <= when(created) <= when(row[2])
                          and when(row[2]) <= when(captured) <= time.time(), REVIEW)
            commits[rid].update([before, after, *obligation['commits']])
            native.append([rid, before, after, created, captured])
        facts.append([eid, sid, *row[1:9], digest, native])
    identity = sorted((rid, str(repo), name, str(paths[rid][0])) for rid, (repo, name) in repos.items())
    review = fingerprint([workspace['id'], workspace['branch'], identity, facts]).hex()
    return review, commits


def reviewed_captures(db, workspace, failures, paths, repos, originals):
    if not failures:
        return set()
    # ordinary_boundary supplies all non-observed turns, newest first.
    reviewed = REVIEWED_CAPTURES.get(hashlib.sha256(failures[-1]).hexdigest())
    if not reviewed:
        return set()
    count, expected = reviewed
    executions = failures[-count:]
    check.require(len(executions) == count, REVIEW)
    actual, commits = closed_history(db, workspace, executions, paths, repos)
    check.require(actual == expected, REVIEW)
    # An attested interval cannot be used to justify a branch correction.
    from followup_binding import git
    for locations in paths.values():
        check.require(not locations[0].is_symlink()
                      and git(locations[0], 'symbolic-ref', 'HEAD') ==
                      'refs/heads/' + workspace['branch'], REVIEW)
    for rid, retained in commits.items():
        originals[rid].update(retained)
    return set(executions)


# Review pins cover the dropped admission, the preceding completed capture
# and the immutable start of its replacement. The running service and unit
# history were checked separately. A missing group alone proves nothing.
REVIEWED_NONSTARTS = {
    'b95a145096b082c4d71726709c0bd340daf7e0fe411ca7a741c0ee0835c9418f',
}
UNBOUND = ('No verified writer for this Git record. Review the original admission '
           'and the next execution before sending. Do not replay the request.')


# These fingerprints are for reviewed, closed intervals only. They never
# certify a missing exit, a missing HEAD, or delivery of the retained input.
REVIEWED_GAPS = {
    'dc41972871dd4b6054a6021def294bae6600e2840a26ea3089596fe1acf3a0af',
    'd0365a6a650c115cbae2ed2e753f3395e79d5143e6e87b6c497b4a623b671298',
    'f2507ccd494aaddeca1659454a458d7878ff5ed815c39d0abc026c72e1e247cc',
    '0acd4abf7dac82f8902eb419e3cd28e928d4f9842040013bfbd9a04698e07b80',
}
GAP = ('An interrupted launch lacks a verified Git observation. Review its saved input, '
       'writer evidence and adjacent native turns before sending. Do not replay it.')


def unchanged_interval(path, branch, head, start, end):
    """Check both independent local logs. Never accept a newer matching tip alone."""
    from followup_binding import git
    ref = 'refs/heads/' + branch
    check.require(not path.is_symlink() and git(path, 'symbolic-ref', 'HEAD') == ref, GAP)
    for name in ('HEAD', ref):
        rows = git(path, 'reflog', 'show', '--format=%H %gD', '--date=unix', '-4096', name)
        for row in rows.splitlines():
            match = re.fullmatch(r'([a-f0-9]{40,64}) .+@\{([0-9]+)\}', row)
            check.require(match, GAP)
            stamp = int(match[2])
            if stamp > int(end):
                continue
            check.require(stamp < int(start) and match[1] == head, GAP)
            break
        else:
            raise check.Hold(GAP)


def observed_neighbor(db, wid, sid, turn, paths, thread):
    from followup_binding import when
    key = uuid.UUID(wid).bytes
    row = db.execute("""
        SELECT j.writer_group,j.request,j.observation_report,e.executor_action
        FROM turn_github_sync j JOIN execution_processes e ON e.id=j.execution_process_id
        JOIN coding_agent_turns t ON t.execution_process_id=e.id
        WHERE j.workspace_id=? AND e.id=? AND j.observation_state='observed'
          AND j.writer_group>0 AND t.prompt=json_extract(e.executor_action,'$.typ.prompt')
    """, (key, turn[0])).fetchone()
    check.require(row and turn[2:5] == ('completed', 0, 0) and turn[8], GAP)
    request, report, action = map(json.loads, row[1:])
    eid = str(uuid.UUID(bytes=turn[0]))
    ledger, digest = read_ledger(wid, eid)
    check.require(request['session'] == sid == ledger['session']
                  and request['workspace'] == wid == report['workspace']
                  and request['turn'] == eid == report['turn']
                  and action['typ']['session_id'] == thread
                  and action['typ']['type'] == 'CodingAgentFollowUpRequest'
                  and action['typ']['executor_config']['executor'] == 'CODEX'
                  and not action['typ'].get('reset_to_message_id')
                  and report['observation_complete'] is True
                  and ledger['observation_complete'] is True
                  and set(ledger['obligations']) == set(paths)
                  and all(inventory_matches(items, paths) for items in (
                      request['repositories'], ledger['terminal_inventory'],
                      ledger['observation_inventory'], ledger['terminal_sources'])), GAP)
    states = db.execute("""
        SELECT repo_id,before_head_commit,after_head_commit,created_at,updated_at
        FROM execution_process_repo_states WHERE execution_process_id=? ORDER BY repo_id
    """, (turn[0],)).fetchall()
    check.require(len(states) == len(paths) and all(
        before and after and when(turn[7]) <= when(created) <= when(turn[8])
        <= when(captured) <= time.time() for _, before, after, created, captured in states), GAP)
    check.require({str(uuid.UUID(bytes=r[0])) for r in states} == paths.keys(), GAP)
    return (row, digest, states), ledger


def delayed_evidence(db, workspace, execution, paths):
    """A bound writer and delayed capture. Never reinterpret a NULL exit as success."""
    from followup_binding import when
    wid, eid = workspace['id'], str(uuid.UUID(bytes=execution))
    key = uuid.UUID(wid).bytes
    previous, gap, following = adjacent_turns(db, key, execution, ('completed', None, 0))
    sid = str(uuid.UUID(bytes=gap[1]))
    row = db.execute("""
        SELECT j.writer_group,j.request,j.report,e.executor_action
        FROM turn_github_sync j JOIN execution_processes e ON e.id=j.execution_process_id
        WHERE j.workspace_id=? AND e.id=? AND j.writer_group>0 AND j.state='blocked'
          AND j.observation_state='pending' AND j.observation_report IS NULL
    """, (key, execution)).fetchone()
    check.require(row, GAP)
    request, report, action = map(json.loads, row[1:])
    record, digest = read_ledger(wid, eid)
    check.require(request['workspace'] == report['workspace'] == wid
                  and request['turn'] == report['turn'] == eid
                  and request['session'] == record['session'] == sid
                  and inventory_matches(request['repositories'], paths)
                  and record['state'] == report['state'] == 'blocked'
                  and record['reason'] == report['reason'] == RETAINED
                  and not record.get('observation_complete'), GAP)
    thread = action['typ']['session_id']
    earlier, prior = observed_neighbor(db, wid, sid, previous, paths, thread)
    later, successor = observed_neighbor(db, wid, sid, following, paths, thread)
    check.require(thread and action['typ']['type'] == 'CodingAgentFollowUpRequest'
                  and action['typ']['executor_config']['executor'] == 'CODEX'
                  and not action['typ'].get('reset_to_message_id')
                  and prior['obligations'] == record['obligations'], GAP)
    captures = db.execute("""
        SELECT repo_id,before_head_commit,after_head_commit,created_at,updated_at
        FROM execution_process_repo_states WHERE execution_process_id=? ORDER BY repo_id
    """, (execution,)).fetchall()
    check.require(len(captures) == len(paths) and paths and
                  {str(uuid.UUID(bytes=r[0])) for r in captures} == paths.keys(), GAP)
    commits = {}
    for p, m, n in zip(earlier[2], captures, later[2], strict=True):
        ident = str(uuid.UUID(bytes=m[0]))
        check.require(p[0] == m[0] == n[0] and ident in paths
                      and p[2] == m[1] == m[2] == n[1] == n[2]
                      and when(p[4]) < when(gap[6]) <= when(m[3]) <= when(gap[8])
                      <= when(m[4]) < when(following[6]), GAP)
        for ledger in (prior, successor):
            source = next(r for r in ledger['terminal_sources'] if r['id'] == ident)
            obligation = ledger['obligations'][ident]
            check.require(source['branch'] == workspace['branch'] and source['head'] == m[1]
                          and Path(obligation['path']) in paths[ident] and not obligation.get('unverifiable')
                          and m[1] in obligation['commits'], GAP)
        commits[ident] = set(prior['obligations'][ident]['commits'])
        check.require(commits[ident] == set(successor['obligations'][ident]['commits']), GAP)
        unchanged_interval(paths[ident][0], workspace['branch'], m[1], when(p[4]), when(n[3]))
    pin = fingerprint([wid, workspace['branch'], previous, gap, following, row,
                       captures, earlier, later, digest]).hex()
    return pin, sid, commits


def gap_evidence(db, workspace, execution, paths):
    """Ordinary continuation only. No admission, receipt, or Git state is changed."""
    from followup_binding import when
    wid = workspace['id']
    key = uuid.UUID(wid).bytes
    previous, gap, following, admission = admission_interval(db, key, execution, dropped=False)
    sid = str(uuid.UUID(bytes=gap[1]))
    eid = str(uuid.UUID(bytes=execution))
    action = json.loads(admission[0])['typ']
    request = json.loads(admission[1])
    check.require(request['workspace'] == wid and request['turn'] == eid
                  and request['session'] == sid and request['outcome'] == 'running'
                  and request['writers_fenced'] is False and inventory_matches(request['repositories'], paths)
                  and admission[2] == admission[3] and gap[6] == gap[7], GAP)
    stops = db.execute("""
        SELECT r.request_id,r.created_at FROM execution_stop_requests r
        JOIN execution_stop_claims c ON c.execution_id=r.execution_id AND c.request_id=r.request_id
        WHERE r.execution_id=? AND r.workspace_id=? AND r.session_id=?
          AND r.expected_created_at=? AND r.status='unknown'
    """, (execution, key, gap[1], gap[6])).fetchall()
    check.require(len(stops) == 1 and when(gap[7]) <= when(stops[0][1]) <= when(gap[8]), GAP)
    # No prompt-based choice between inputs. Bind the whole matching set and
    # leave every receipt in place, even if several requests had the same text.
    inputs = db.execute("""
        SELECT id,data FROM turn_github_sync_incoming WHERE workspace_id=? AND session_id=?
        AND state='received' AND json_extract(data,'$.kind')='follow_up'
        AND json_extract(data,'$.payload.prompt')=? ORDER BY id
    """, (key, gap[1], action['prompt'])).fetchall()
    check.require(inputs, GAP)
    earlier, prior = observed_neighbor(db, wid, sid, previous, paths, action['session_id'])
    later, successor = observed_neighbor(db, wid, sid, following, paths, action['session_id'])
    try:
        interrupted, digest = read_ledger(wid, eid)
    except FileNotFoundError:
        # Only an exact reviewed fingerprint with this file absent can match.
        digest = None
    else:
        check.require(interrupted['session'] == sid and not interrupted.get('observation_complete')
                      and interrupted['obligations'] == prior['obligations'], GAP)
    states = db.execute("""
        SELECT repo_id,before_head_commit,after_head_commit,created_at,updated_at
        FROM execution_process_repo_states WHERE execution_process_id=? ORDER BY repo_id
    """, (execution,)).fetchall()
    check.require(paths and len(states) == len(paths) and
                  {str(uuid.UUID(bytes=r[0])) for r in states} == paths.keys(), GAP)
    commits = {}
    for p, middle, n in zip(earlier[2], states, later[2], strict=True):
        rid, before, after, created, updated = middle
        ident = str(uuid.UUID(bytes=rid))
        check.require(p[0] == rid == n[0] and p[2] == before == n[1] and after is None
                      and when(p[4]) < when(gap[6]) <= when(created) <= when(gap[8])
                      and created == updated and when(n[3]) - when(following[7]) <= 5, GAP)
        for ledger, capture in ((prior, p), (successor, n)):
            source = next(r for r in ledger['terminal_sources'] if r['id'] == ident)
            obligation = ledger['obligations'][ident]
            check.require(source['branch'] == workspace['branch'] and source['head'] == capture[2]
                          and Path(obligation['path']) in paths[ident] and not obligation.get('unverifiable')
                          and {capture[1], capture[2]} <= set(obligation['commits']), GAP)
        commits[ident] = set(successor['obligations'][ident]['commits'])
        check.require(set(prior['obligations'][ident]['commits']) <= commits[ident], GAP)
        unchanged_interval(paths[ident][0], workspace['branch'], before, when(p[4]), when(n[3]))
    pin = fingerprint([wid, workspace['branch'], previous, gap, following, admission,
                       states, stops, inputs, earlier, later, digest]).hex()
    return pin, sid, commits


def adjacent_turns(db, key, execution, expected):
    from followup_binding import when
    timeline = db.execute("""
        SELECT e.id,e.session_id,e.status,e.exit_code,e.dropped,e.run_reason,
               e.created_at,e.started_at,e.completed_at
        FROM execution_processes e JOIN sessions s ON s.id=e.session_id
        WHERE s.workspace_id=? ORDER BY julianday(e.created_at),e.rowid LIMIT 4097
    """, (key,)).fetchall()
    ids = [row[0] for row in timeline]
    check.require(execution in ids and len(ids) <= 4096, UNBOUND)
    pos = ids.index(execution)
    check.require(0 < pos < len(ids)-1, UNBOUND)
    previous, refused, following = timeline[pos-1:pos+2]
    check.require(previous[2:5] == ('completed', 0, 0)
                  and refused[2:5] == expected and following[4] == 0
                  and all(e[1] == refused[1] and e[5] == 'codingagent'
                          for e in (previous, refused, following))
                  and when(previous[8]) < when(refused[6]) <= when(refused[7])
                  <= when(refused[8]) < when(following[6]) <= when(following[7])
                  and all(e[8] and when(e[8]) < when(refused[6]) for e in timeline[:pos]), UNBOUND)

    return previous, refused, following


def admission_interval(db, key, execution, *, dropped):
    previous, refused, following = adjacent_turns(db, key, execution, ('failed', None, int(dropped)))
    row = db.execute("""
        SELECT e.executor_action,j.request,j.created_at,j.updated_at,t.id
        FROM execution_processes e JOIN turn_github_sync j ON j.execution_process_id=e.id
        JOIN coding_agent_turns t ON t.execution_process_id=e.id
        WHERE e.id=? AND j.workspace_id=? AND j.state='waiting' AND j.attempts=0
          AND j.writer_group IS NULL AND j.report IS NULL
          AND j.observation_state='pending' AND j.observation_report IS NULL
          AND t.agent_session_id IS NULL AND t.agent_message_id IS NULL AND t.summary IS NULL
          AND t.prompt=json_extract(e.executor_action,'$.typ.prompt')
          AND NOT EXISTS(SELECT 1 FROM execution_process_logs WHERE execution_id=e.id)
    """, (execution, key)).fetchone()
    check.require(row, UNBOUND)
    action = json.loads(row[0])['typ']
    check.require(action['type'] == 'CodingAgentFollowUpRequest' and action['session_id']
                  and action['executor_config']['executor'] == 'CODEX'
                  and action.get('reset_to_message_id') is None, UNBOUND)
    return previous, refused, following, row


def nonstart_evidence(db, workspace, execution, paths):
    """Bind a reviewed pre-spawn refusal to the real owner and both adjacent starts."""
    from followup_binding import when, git
    wid = workspace['id']
    key = uuid.UUID(wid).bytes
    previous, refused, following, row = admission_interval(db, key, execution, dropped=True)
    sid = str(uuid.UUID(bytes=refused[1]))
    neighbors = db.execute("""
        SELECT a.writer_group,b.writer_group,a.request,b.request
        FROM turn_github_sync a JOIN turn_github_sync b ON a.workspace_id=b.workspace_id
        JOIN execution_processes x ON x.id=b.execution_process_id
        JOIN coding_agent_turns t ON t.execution_process_id=x.id
        WHERE a.workspace_id=? AND a.execution_process_id=? AND b.execution_process_id=?
          AND a.writer_group>0 AND b.writer_group>0 AND x.executor_action=?
          AND t.prompt=json_extract(x.executor_action,'$.typ.prompt')
    """, (key, previous[0], following[0], row[0])).fetchone()
    check.require(neighbors, UNBOUND)
    eid = str(uuid.UUID(bytes=execution))
    added, digest = read_ledger(wid, eid)
    prior, prior_digest = read_ledger(wid, str(uuid.UUID(bytes=previous[0])))
    check.require(added.get('session') == prior.get('session') == sid
                  and added['state'] == 'blocked' and not added.get('observation_complete')
                  and added['obligations'] == prior['obligations']
                  and set(added['obligations']) == paths.keys(), UNBOUND)
    for turn, raw in zip((previous, refused, following), (neighbors[2], row[1], neighbors[3])):
        req = json.loads(raw)
        check.require(req['turn'] == str(uuid.UUID(bytes=turn[0])) and req['workspace'] == wid
                      and req.get('session') == sid and req['outcome'] == 'running'
                      and req['writers_fenced'] is False
                      and inventory_matches(req['repositories'], paths), UNBOUND)

    captures = db.execute("""
        SELECT d.repo_id,p.after_head_commit,p.updated_at,d.before_head_commit,
               d.created_at,n.before_head_commit,n.created_at
        FROM execution_process_repo_states d
        JOIN execution_process_repo_states p ON p.repo_id=d.repo_id AND p.execution_process_id=?
        JOIN execution_process_repo_states n ON n.repo_id=d.repo_id AND n.execution_process_id=?
        WHERE d.execution_process_id=? AND d.after_head_commit IS NULL AND d.created_at=d.updated_at
        ORDER BY d.repo_id
    """, (previous[0], following[0], execution)).fetchall()
    check.require(paths and len(captures) == len(paths) and
                  {str(uuid.UUID(bytes=r[0])) for r in captures} == paths.keys(), UNBOUND)
    for rid, last, end, before, start, replacement, seen in captures:
        ident = str(uuid.UUID(bytes=rid))
        obligation = added['obligations'][ident]
        path = paths[ident][0]
        check.require(last == before == replacement and before in obligation['commits']
                      and not obligation.get('unverifiable')
                      and when(previous[8]) <= when(end) < when(refused[6])
                      and when(refused[7]) <= when(start) <= when(refused[8])
                      and 0 <= when(seen) - when(following[7]) <= 5
                      and not path.is_symlink()
                      and git(path, 'symbolic-ref', 'HEAD') == 'refs/heads/' + workspace['branch'],
                      UNBOUND)
        if Path(obligation['path']) not in paths[ident]:
            prior_location(db, wid, execution, ident, obligation, path)
    # Exclude mutable completion fields of the replacement from the pin.
    # Its independent terminal evidence remains mandatory on every send.
    pin = fingerprint([wid, workspace['branch'], previous, refused, following[:2],
                       following[5:8], row, neighbors, captures, prior_digest, digest]).hex()
    return pin, following, captures


def reviewed_nonstart(db, workspace, execution, paths, originals):
    from followup_binding import when
    pin, successor, captures = nonstart_evidence(db, workspace, execution, paths)
    check.require(pin in REVIEWED_NONSTARTS, UNBOUND)
    check.require(successor[2:5] == ('completed', 0, 0) and successor[8]
                  and when(successor[7]) <= when(successor[8]) <= time.time(), PENDING)
    # Never infer an end for the dropped row. Only the actual replacement
    # may establish what happened to the worktree after its own start.
    terminal = db.execute("""
        SELECT r.repo_id,r.after_head_commit,r.updated_at FROM execution_process_repo_states r
        JOIN turn_github_sync j ON j.execution_process_id=r.execution_process_id
        WHERE r.execution_process_id=? AND j.observation_state IN ('failed','observed')
    """, (successor[0],)).fetchall()
    check.require(len(terminal) == len(paths) and {r[0] for r in terminal} == {r[0] for r in captures}
                  and all(head and captured and when(successor[8]) <= when(captured) <= time.time()
                          for _, head, captured in terminal), PENDING)
    for rid, _, _, before, *_ in captures:
        originals[str(uuid.UUID(bytes=rid))].add(before)
    for rid, after, _ in terminal:
        originals[str(uuid.UUID(bytes=rid))].add(after)
    return dict(execution=str(uuid.UUID(bytes=execution)), witness='reviewed_pre_spawn_refusal',
                successor=str(uuid.UUID(bytes=successor[0])),
                disposition='originals_retained_observation_unproven')


def retained_originals(db, workspace, failures):
    """Return local continuation evidence. Caller separately checks the idle boundary."""
    from followup_binding import when, git
    key = uuid.UUID(workspace['id']).bytes
    repos = {str(uuid.UUID(bytes=rid)): (Path(path), name) for rid, path, name in db.execute(
        """SELECT r.id,r.path,r.name FROM repos r JOIN workspace_repos wr ON r.id=wr.repo_id
           WHERE wr.workspace_id=?""", (key,))}
    folder = Path(workspace['container_ref']).name
    paths = {rid: (check.POOL / folder / name, check.SERVING / folder / name)
             for rid, (_, name) in repos.items()}
    originals = {rid: set() for rid in repos}
    outcomes = []
    eligible = set()
    reviewed = reviewed_captures(db, workspace, failures, paths, repos, originals)
    for index, execution in enumerate(failures):
        if execution in reviewed:
            outcomes.append(dict(execution=str(uuid.UUID(bytes=execution)),
                                 witness='reviewed_native_captures',
                                 disposition='originals_retained_observation_unproven'))
            continue
        eid = str(uuid.UUID(bytes=execution))
        row = db.execute("""SELECT j.request,j.observation_report,e.completed_at,e.session_id,
                                   e.status,e.exit_code,e.started_at,j.observation_state,j.state,e.dropped
                            FROM turn_github_sync j JOIN execution_processes e ON e.id=j.execution_process_id
                            JOIN sessions s ON s.id=e.session_id AND s.workspace_id=j.workspace_id
                            WHERE j.execution_process_id=? AND j.workspace_id=?
                            AND e.run_reason='codingagent' AND j.state IN ('blocked','waiting')""",
                         (execution, key)).fetchone()
        if row and row[9] == 1 and row[7] == 'pending':
            outcomes.append(reviewed_nonstart(db, workspace, execution, paths, originals))
            continue
        if (row and row[4] in ('failed', 'completed') and row[5] is None
                and row[7] == 'pending' and row[9] == 0):
            unbound = row[4] == 'failed'
            verify = gap_evidence if unbound else delayed_evidence
            pin, session, retained = verify(db, workspace, execution, paths)
            check.require(pin in REVIEWED_GAPS, GAP)
            for rid, commits in retained.items():
                originals[rid].update(commits)
            outcomes.append(dict(execution=eid, session=session,
                                 witness='reviewed_closed_gap' if unbound else 'reviewed_delayed_capture',
                                 disposition='originals_retained_observation_unproven'))
            continue
        check.require(row and row[9] == 0 and row[2] and row[6] and terminal(row[4], row[5]),
                      'Git observation has no verified terminal execution. Check the original worker')
        request = json.loads(row[0])
        session = str(uuid.UUID(bytes=row[3]))
        check.require(request.get('workspace') == workspace['id'] and request.get('turn') == eid
                      and ('session' not in request or request['session'] == session)
                      and repos and inventory_matches(request['repositories'], paths), MISSING)
        report = {}
        if row[7] == 'pending':
            check.require(row[4] in ('killed', 'failed') and row[1] is None, PENDING)
        else:
            check.require(row[7] == 'failed' and row[1], MISSING)
            report = json.loads(row[1])
            check.require(report.get('workspace') == workspace['id'] and report.get('turn') == eid
                          and report.get('version') == 2 and report.get('state') == 'blocked'
                          and report.get('reason') in RETAINED_FAILURES
                          and (report['reason'] == HISTORY or 'repositories' not in report
                               or inventory_matches(report['repositories'], paths))
                          and ('session' in request or report['reason'] == INVENTORY), MISSING)

        states = db.execute("""SELECT repo_id,before_head_commit,after_head_commit,updated_at,created_at
                               FROM execution_process_repo_states WHERE execution_process_id=?""",
                            (execution,)).fetchall()
        check.require(len(states) == len(repos) and
                      {str(uuid.UUID(bytes=r[0])) for r in states} == set(repos), MISSING)
        finish = when(row[2])
        for rid, before, after, captured, _ in states:
            check.require(captured and when(captured) >= finish and before and after, MISSING)
            originals[str(uuid.UUID(bytes=rid))].update((before, after))
        lag = max(when(r[3]) - finish for r in states)
        proof = dict(witness='native_capture')
        # Timely native captures already bind both endpoints, including
        # linked checkouts whose ledger uses a resolved physical leaf.
        if (row[4] != 'completed' or 'session' not in request or lag > 5
                or report.get('reason') == HISTORY):
            proof = corroborate(db, workspace, execution, session, when(row[6]), finish,
                                states, paths, request, originals, report, eligible,
                                failures[index:len(failures) - len(reviewed) + 1] if reviewed else [])
        outcomes.append(dict(execution=eid, session=session, terminal=row[4], observation=row[7],
                             publication=row[8], capture_delay=lag,
                             disposition='originals_retained_observation_unproven',
                             heads={str(uuid.UUID(bytes=r[0])): [r[1], r[2]] for r in states}, **proof))

    verify_overlaps(db, key, eligible, outcomes, repos)
    for rid, commits in originals.items():
        check.require(commits and all(re.fullmatch('[0-9a-f]{40}|[0-9a-f]{64}', c) for c in commits),
                      MISSING)
        ordered = sorted(commits)
        try:
            objects = git(repos[rid][0], 'cat-file', '--batch-check=%(objectname) %(objecttype)',
                          stdin=('\n'.join(ordered) + '\n').encode()).splitlines()
        except (OSError, subprocess.SubprocessError):
            raise check.Hold('Git could not verify the original commits. Check repository access') from None
        check.require(objects == [c + ' commit' for c in ordered], OBJECTS)
    return dict(scope='ordinary_input_only', observation_repaired=False, turns=outcomes,
                local_commits={rid: sorted(commits) for rid, commits in originals.items()})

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
        latest = owner_rows(db, wid, sid, target['predecessor_execution_id'], ordinary=True,
                            receipts=custody.get('pre_worker_failures', ()))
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
        check.require(all(row[2] in ('observed', 'failed', 'pending') for row in records),
                      'Git observation is pending or incomplete. Wait for the writer to finish')
        # Check every actual writer before examining any files. A NULL
        # group requires a reviewed refusal or closed historical interval.
        check.quiescent({group for _, group, _ in records if group is not None})
        unbound = {execution for execution, group, _ in records if group is None}
        unresolved = [row[0] for row in records if row[2] != 'observed']
        exceptions = set()
        gaps = []
        if unresolved:
            evidence = retained_originals(db, workspace, unresolved)
            gaps = [turn for turn in evidence['turns'] if turn['witness'] in (
                'reviewed_closed_gap', 'reviewed_delayed_capture')]
            check.require(all(turn['session'] == sid for turn in gaps), GAP)
            exceptions = {uuid.UUID(turn['execution']).bytes for turn in evidence['turns']
                          if turn['witness'] in ('reviewed_pre_spawn_refusal', 'reviewed_closed_gap')}
        # No other unbound group is eligible, including observed records.
        check.require(unbound == exceptions, UNBOUND)
    if gaps or target['conflicting_jobs']:
        root = Path(workspace['container_ref']).resolve(strict=True)
        roots = [root]
        for repo in check.read(api, 'workspaces/' + wid + '/repos', list):
            leaf = root / repo['name']
            if leaf.is_symlink():
                roots.append(leaf.resolve(strict=True))
        # The observer requires an actual verified terminal for True,
        # and no users at all for False. Never turn a clean scan into a conflict.
        conflict = bool(target['conflicting_jobs'])
        snapshot = host_users(wid, roots, conflict)
        return snapshot if conflict else []
    return []


if __name__ == '__main__':
    # One request on a systemd-owned local socket. No network, writes or subprocesses.
    with socket.socket(fileno=0) as connection:
        try:
            observe(connection)
        except Exception as error:
            print('process check held', type(error).__name__, file=sys.stderr)
