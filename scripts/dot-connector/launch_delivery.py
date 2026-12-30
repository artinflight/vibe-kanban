"""Pre-dispatch protection for the November Green issue workflow only.

Reuse the connector's private receipt journal. The only write to Vibe is its
original, authorized /launch operation. Never replay a dispatch, poll historical
reservations, start a follow-up, or allocate a slot outside native admission.
"""
from contextlib import closing
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import uuid


WAIT = ('pending', 'capacity', 'observation')
MESSAGES = {
    'pending': ('launch_pending', 'Workspace created. Checking execution capacity.'),
    'capacity': ('waiting_for_capacity', 'Workspace created. Waiting for execution capacity.'),
    'observation': ('launch_pending', 'Waiting for Vibe or capacity checks to respond. The connector will check again.'),
    'sending': ('launch_unknown', 'Launch submitted for delivery. Check the original receipt and session history.'),
    'uncertain': ('operator_required', 'Delivery is uncertain. Inspect this session and any manual submissions.'),
    'unavailable': ('operator_required', 'Repeated checks failed before dispatch. Inspect Vibe, capacity and connector health.'),
    'changed': ('operator_required', 'Workspace, access or input changed. Check manual work and the queue.'),
    'stale': ('operator_required', 'Delivery checks were interrupted for over a day. Confirm the task is still wanted.'),
    'rejected': ('operator_required', 'Vibe refused launch. Check access and repository preparation.'),
}
KEYS = ('project_id', 'request_id', 'request_hash', 'issue_id', 'dot_user_id',
        'workspace_id', 'session_id', 'link_revision')


def capacity_full(limit):
    # This is an early hold only. Native admission still counts in-process
    # delegates and enforces the actual limit inside the backend.
    units = subprocess.run(['/usr/bin/systemctl', '--user', 'list-units', 'vk-exec-codex-*.service',
                            '--state=running', '--no-legend', '--no-pager', '--plain'],
                           env={'XDG_RUNTIME_DIR': '/run/user/' + str(os.getuid()), 'LC_ALL': 'C'},
                           check=True, capture_output=True, text=True, timeout=5).stdout.splitlines()
    if any(not line.startswith('vk-exec-codex-') for line in units):
        raise ValueError('Unexpected capacity observation')
    return len(units) >= limit


def snapshot(database, row, payload):
    """Read-only local supplement to Vibe's own atomic claim and queue API."""
    wid, sid, task, pid = [uuid.UUID(row[k]).bytes for k in
                          ('workspace_id', 'session_id', 'issue_id', 'project_id')]
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
        db.execute('BEGIN')
        selection = db.execute("""
            SELECT w.branch,s.agent_working_dir,t.status,t.updated_at
            FROM workspaces w JOIN sessions s ON s.workspace_id=w.id JOIN tasks t ON w.task_id=t.id
            WHERE w.id=? AND s.id=? AND t.id=? AND t.project_id=? AND s.executor='CODEX'
              AND w.archived=0 AND w.worktree_deleted=0
              AND NOT EXISTS(SELECT 1 FROM sessions other WHERE other.workspace_id=w.id AND other.id!=s.id)
              AND NOT EXISTS(SELECT 1 FROM execution_processes e WHERE e.session_id=s.id)
              AND NOT EXISTS(SELECT 1 FROM turn_github_sync_incoming i WHERE i.workspace_id=w.id)
              AND NOT EXISTS(SELECT 1 FROM turn_github_sync_user_queue q WHERE q.workspace_id=w.id)
        """, (wid, sid, task, pid)).fetchone()
        repos = sorted((str(uuid.UUID(bytes=r)), branch) for r, branch in db.execute(
            'SELECT repo_id,target_branch FROM workspace_repos WHERE workspace_id=?', (wid,)))
    expected = sorted((r['repo_id'], r['target_branch']) for r in payload['start']['repositories'])
    if not selection or not repos or repos != expected:
        return None
    return hashlib.sha256(json.dumps([selection, repos]).encode()).hexdigest()


def native_waiting(database):
    # Give the existing native capacity poller first opportunity to dispatch.
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
        return bool(db.execute("""
          SELECT EXISTS(SELECT 1 FROM turn_github_sync_user_queue
            WHERE state='queued' AND json_extract(data,'$.wait_for_capacity')=1)
        """).fetchone()[0])


class Delivery:
    def __init__(self, workflow, adapter, journal, database, limit):
        self.workflow, self.adapter = workflow, adapter
        self.journal, self.database, self.limit = journal, database, limit
        self.lock = threading.Lock()

    def accept(self, api, owner, row, chat, payload):
        # Only the live, explicitly authorized call can insert. A read never can.
        rid = row['request_id']
        bound = {k: row[k] for k in KEYS}
        bound.update(owner=owner, thread=chat['thread_id'])
        selection = snapshot(self.database, row, payload)
        with self.journal(write=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS workspace_deliveries (
                id TEXT PRIMARY KEY, binding TEXT NOT NULL, selection TEXT, payload TEXT,
                state TEXT NOT NULL, checked INTEGER NOT NULL, http_status INTEGER, failures INTEGER NOT NULL)""")
            db.execute("""INSERT INTO workspace_deliveries VALUES(?,?,?,?,?,?,NULL,0)
                          ON CONFLICT(id) DO NOTHING""",
                       (rid, json.dumps(bound), selection, json.dumps(payload),
                        'pending' if selection else 'changed', int(time.time())))
        # Avoid overtaking an earlier pending delivery. Do not block a tool on
        # another request's network round trip.
        if self.lock.acquire(blocking=False):
            try:
                if self.first() == rid:
                    result = self.advance(api, rid)
                    if result:
                        return result
            finally:
                self.lock.release()
        return self.report(owner, row)

    def first(self):
        with self.journal() as db:
            if db is None or not db.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='workspace_deliveries'").fetchone():
                return None
            item = db.execute('SELECT id FROM workspace_deliveries WHERE state IN (?,?,?) ORDER BY rowid LIMIT 1',
                              WAIT).fetchone()
            return item[0] if item else None

    def get(self, rid):
        with self.journal() as db:
            if db is None or not db.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='workspace_deliveries'").fetchone():
                return None
            db.row_factory = sqlite3.Row
            return db.execute('SELECT * FROM workspace_deliveries WHERE id=?', (rid,)).fetchone()

    def report(self, owner, row):
        item = self.get(row['request_id'])
        if not item:
            return self.workflow.verify_agent(None, row)
        bound = json.loads(item['binding'])
        state = item['state']
        if (owner != bound['owner'] or any(row.get(k) != bound[k] for k in KEYS)
                or not row['current_link'] or not row['assignment_verified'] or row['executions']):
            state = 'changed'
        if state == 'delivered':
            # Another caller completed delivery after this caller read a reservation.
            state = 'sending'
        if state in WAIT and time.time() - item['checked'] > 86400:
            state = 'stale'
        if state == 'sending' and time.time() - item['checked'] > 120:
            state = 'uncertain'
        status, message = MESSAGES.get(state, MESSAGES['uncertain'])
        return dict(row, status=status, agent_started=False if state in WAIT else None,
                    reason=state, message=message, http_status=item['http_status'],
                    last_checked_unix=item['checked'], failed_checks=item['failures'],
                    next_step=message + ' Do not resubmit. Read the original receipt.')

    def transition(self, rid, state, previous=WAIT, code=None):
        with self.journal(write=True) as db:
            return db.execute("""UPDATE workspace_deliveries SET state=?,checked=?,http_status=?,
                 failures=CASE WHEN ?='observation' THEN failures+1 ELSE 0 END,
                 payload=CASE WHEN ?='delivered' THEN NULL ELSE payload END
                 WHERE id=? AND state IN (""" + ','.join('?' for _ in previous) + ')',
                 (state, int(time.time()), code, state, state, rid, *previous)).rowcount == 1

    def advance(self, api, rid):
        item = self.get(rid)
        if not item or item['state'] not in WAIT:
            return
        if not 0 <= time.time() - item['checked'] <= 86400:
            self.transition(rid, 'stale')
            return
        bound, payload = json.loads(item['binding']), json.loads(item['payload'])
        pid, owner = bound['project_id'], bound['owner']
        module = self.workflow
        path = '/api/issue-workflows/' + module.uid(rid)
        def read():
            return module.receipt(module.unwrap(api.get(path + '?project_id=' + pid)), pid, rid)
        def matches(row):
            return (row and row['operation'] == 'start' and row['chat_completed']
                    and row['current_link'] and row['assignment_verified']
                    and all(row.get(k) == bound[k] for k in KEYS))
        try:
            if api.authorize(pid) != owner:
                self.transition(rid, 'changed')
                return
            row = read()
            if not matches(row) or row['phase'] != 'reserved' or row['executions']:
                self.transition(rid, 'changed')
                return
            sid = row['session_id']
            queue = module.unwrap(api.get('/api/sessions/' + sid + '/queue'))
            if (queue.get('status') != 'empty' or not item['selection']
                    or snapshot(self.database, row, payload) != item['selection']):
                self.transition(rid, 'changed')
                return
            if capacity_full(self.limit) or native_waiting(self.database):
                self.transition(rid, 'capacity')
                return
            if (api.chat_scope(owner, row, read).get('thread_id') != bound['thread']
                    or api.authorize(pid) != owner
                    or snapshot(self.database, row, payload) != item['selection']):
                self.transition(rid, 'changed')
                return
        except (PermissionError, ValueError) as error:
            if isinstance(error, module.Blocked) and error.code == 'backend_unavailable':
                self.transition(rid, 'observation' if item['failures'] < 14 else 'unavailable')
                return
            self.transition(rid, 'changed')
            return
        except Exception:
            self.transition(rid, 'observation' if item['failures'] < 14 else 'unavailable')
            return
        # No second POST, including after a crash or loss of the response.
        if not self.transition(rid, 'sending'):
            return
        try:
            reply = module.receipt(module.unwrap(api.post(path + '/launch', payload)), pid, rid)
            if not matches(reply) or reply['phase'] == 'reserved':
                self.transition(rid, 'changed', ('sending',))
                return
        except urllib.error.HTTPError as exc:
            self.transition(rid, 'rejected' if 400 <= exc.code < 500 else 'uncertain', ('sending',), exc.code)
            return
        except Exception:
            self.transition(rid, 'uncertain', ('sending',))
            return
        self.transition(rid, 'delivered' if reply['phase'] == 'started' or reply.get('launch')
                        else 'uncertain', ('sending',))
        return reply

    def recover(self):
        with self.lock:
            rid = self.first()
            if rid:
                with closing(self.workflow.Runtime(self.adapter)) as api:
                    self.advance(api, rid)

    def serve(self):
        while True:
            time.sleep(8)
            try:
                self.recover()
            except Exception as error:
                print('workspace_delivery_check_failed=' + type(error).__name__, file=sys.stderr, flush=True)


def install(workflow, adapter, limit):
    import followup_dispatch
    import followup_checkout
    if type(limit) is not int or limit <= 0 or getattr(adapter, 'launch_delivery', None):
        raise ValueError('Check connector launch delivery configuration')
    service = Delivery(workflow, adapter, followup_dispatch.journal, followup_checkout.SERVICE_DB, limit)
    adapter.launch_delivery = service
    threading.Thread(target=service.serve, name='workspace-receipts', daemon=True).start()
