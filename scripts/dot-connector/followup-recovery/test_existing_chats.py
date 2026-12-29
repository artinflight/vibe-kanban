"""Exercise real registered worktrees and rollback without a running Vibe."""
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
import uuid

import followup_binding as binding
import followup_boundary as boundary
import followup_checkout as check
import followup_dispatch as dispatch

WID, SID, EID, RID, INPUT = [str(uuid.uuid4()) for _ in range(5)]


def key(value):
    return uuid.UUID(value).bytes


class ExistingChat(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(patch.stopall)
        root = Path(temp.name).resolve()
        self.pool = root / 'pool'
        self.actual = self.pool / 'repo' / 'current'
        self.actual.parent.mkdir(parents=True)
        self.serving = root / 'serving'
        self.serving.symlink_to(self.pool)
        self.workspace = self.pool / (WID[:4] + '-test')
        self.workspace.mkdir()
        self.path = self.workspace / 'repo'
        self.path.symlink_to(self.actual)
        main = root / 'main'
        main.mkdir()
        self.git(main, 'init', '-b', 'main')
        self.git(main, 'commit', '--allow-empty', '-m', 'base')
        self.git(main, 'branch', 'prior')
        self.git(main, 'worktree', 'add', '-b', 'current', str(self.actual))
        self.git(self.actual, 'commit', '--allow-empty', '-m', 'new')
        before = binding.git(main, 'rev-parse', 'prior')
        after = binding.git(main, 'rev-parse', 'current')

        self.custody = root / 'locks'
        self.custody.mkdir(mode=0o700)
        (self.custody / (WID + '.lock')).touch(mode=0o600)
        controller = root / 'controller'
        controller.touch(mode=0o600)
        controller.write_text('{"version":2,"goals":{}}')
        db_path = root / 'test.sqlite'
        for name, value in dict(POOL=self.pool, SERVING=self.serving, CUSTODY=self.custody,
                                CONTROLLER=controller, DATABASE=db_path).items():
            patch.object(check, name, value).start()
        patch.object(check, 'SERVICE_DB', db_path).start()
        patch.object(binding, 'SERVICE_DB', db_path).start()
        patch.object(dispatch, 'JOURNAL', root / 'journal.sqlite').start()
        patch.object(dispatch, 'draft_snapshot', return_value=None).start()
        self.post = patch.object(dispatch, 'post', return_value={'status': 'started'}).start()
        self.api = Mock()
        self.api.http_get.side_effect = self.get
        self.api.valid_uuid.side_effect = lambda s: str(uuid.UUID(s))
        self.api.resolve_followup_config.return_value = dict(executor='CODEX', routing={'mode': 'shadow'})
        self.api.result.side_effect = lambda v: v
        patch.object(binding, 'LocalAPI', self.api).start()
        # Only replace socket transport. Run both sides of the normal dispatch.
        patch.object(boundary, 'host_users',
                     side_effect=lambda wid, roots, allow: boundary.path_users(roots, allow)).start()
        self.request = patch.object(binding, 'request', side_effect=binding.reconcile).start()
        self.db = sqlite3.connect(db_path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE workspaces(id,branch,container_ref,archived,worktree_deleted);
            CREATE TABLE sessions(id,workspace_id);
            CREATE TABLE repos(id,name,path);
            CREATE TABLE workspace_repos(workspace_id,repo_id,target_branch);
            CREATE TABLE execution_processes(id,session_id,status,exit_code,dropped,completed_at,
                                             started_at,run_reason,created_at);
            CREATE TABLE execution_process_repo_states(execution_process_id,repo_id,
                                                       before_head_commit,after_head_commit,updated_at,created_at);
            CREATE TABLE coding_agent_turns(execution_process_id,summary);
            CREATE TABLE turn_github_sync(workspace_id,execution_process_id,writer_group,observation_state,request,created_at,state,observation_report);
            CREATE TABLE turn_github_sync_incoming(workspace_id,id,state);
            CREATE TABLE subagent_jobs(session_id,status);
            CREATE TABLE turn_github_sync_user_queue(workspace_id);
            CREATE TABLE provider_continuation_receipts(workspace_id,ownership);
            CREATE TABLE provider_handoff_reservations(workspace_id,state);
            CREATE TABLE provider_failover_activations(workspace_id,state);
        """)
        self.repo = dict(id=RID, name='repo', path=str(main), target_branch='main')
        self.db.execute("INSERT INTO workspaces VALUES(?,'prior',?,0,0)", (key(WID), str(self.workspace)))
        self.db.execute("INSERT INTO sessions VALUES(?,?)", (key(SID), key(WID)))
        self.db.execute("INSERT INTO repos VALUES(?,'repo',?)", (key(RID), str(main)))
        self.db.execute("INSERT INTO workspace_repos VALUES(?,?,'main')", (key(WID), key(RID)))
        self.db.execute("INSERT INTO turn_github_sync_incoming VALUES(?,?,'received')",
                        (key(WID), key(INPUT)))
        self.add_turn(EID, before, after)

    @staticmethod
    def git(path, *args):
        subprocess.run(['git', '-C', str(path), '-c', 'user.name=Test', '-c', 'user.email=test@localhost',
                        '-c', 'commit.gpgSign=false', '-c', 'core.hooksPath=/dev/null', *args],
                       capture_output=True, check=True, timeout=5)

    def add_turn(self, eid, before, after):
        def stamp(delta):
            return datetime.fromtimestamp(self.path.lstat().st_ctime + delta, timezone.utc).isoformat()
        self.eid = eid
        self.db.execute("""INSERT INTO execution_processes VALUES(?,?,'completed',0,0,?,?,'codingagent',?)""",
                        (key(eid), key(SID), stamp(1), stamp(-1), stamp(-1)))
        self.db.execute("INSERT INTO coding_agent_turns VALUES(?,'done')", (key(eid),))
        self.db.execute("INSERT INTO execution_process_repo_states VALUES(?,?,?,?,?,?)",
                        (key(eid), key(RID), before, after, stamp(2), stamp(-1)))
        req = dict(workspace=WID, session=SID, turn=eid, repositories=[dict(id=RID, path=str(self.path))])
        self.db.execute("INSERT INTO turn_github_sync VALUES(?,?,4000000000,'failed',?,?,'waiting',?)",
                        (key(WID), key(eid), json.dumps(req), stamp(-1), json.dumps(
                            dict(version=2, state='blocked', workspace=WID, turn=eid,
                                 reason='affected repository inventory differs from admitted turn'))))

    def get(self, url):
        base = '/api/workspaces/' + WID
        session = '/api/sessions/' + SID
        branch, ref = self.db.execute('SELECT branch,container_ref FROM workspaces WHERE id=?',
                                      (key(WID),)).fetchone()
        if url == base + '/integration/editor/path':
            self.assertEqual('refs/heads/' + branch, binding.git(self.path, 'symbolic-ref', 'HEAD'))
            dest = self.serving / self.workspace.name
            self.db.execute('UPDATE workspaces SET container_ref=? WHERE id=?', (str(dest), key(WID)))
            return dict(success=True, data=dict(workspace_path=str(dest / 'repo')))
        chat = dict(id=SID, workspace_id=WID, executor='CODEX')
        target = dict(workspace_id=WID, session_id=SID, executor='CODEX', running=False,
                      conflicting_jobs=False, status='queued', blocker_code=None, queue_pending=True,
                      predecessor_execution_id=self.eid, native_binding_sha256='a' * 64)
        routes = {
            base: dict(id=WID, name='Test', branch=branch, task_id=None, archived=False,
                       worktree_deleted=False, container_ref=ref),
            base + '/repos': [self.repo], session: chat, session + '/queue': dict(status='empty'),
            session + '/provider-admission/target': target, '/api/sessions?workspace_id=' + WID: [chat],
            base + '/github-sync': dict(pending_input_ids=[INPUT], pending_queue_session_ids=[],
                checkpoints=[dict(execution_process_id=str(uuid.UUID(bytes=r[0])), observation_state=r[1])
                             for r in self.db.execute('SELECT execution_process_id, observation_state FROM turn_github_sync ORDER BY created_at DESC, rowid DESC LIMIT 64')]),
            '/api/execution-processes/subagents/session?session_id=' + SID: [],
        }
        return dict(success=True, data=routes[url])

    def send(self):
        dispatch.dispatch(self.api, dict(session_id=SID, prompt='Reply only with OK.'))

    def branch(self):
        return self.db.execute("SELECT branch FROM workspaces WHERE id=?", (key(WID),)).fetchone()[0]

    def test_identity_only_process_reader_rejects_missing_terminal_and_other_owner(self):
        for wid, allow in [(WID, False), (WID, True), (INPUT, False)]:
            client, server = socket.socketpair()
            with client, server:
                client.sendall(key(wid) + bytes([allow]))
                client.shutdown(socket.SHUT_WR)
                if wid != WID or allow:
                    with self.assertRaises(check.Hold):
                        boundary.observe(server)
                else:
                    boundary.observe(server)
                    self.assertEqual(client.recv(64), boundary.fingerprint(sorted([self.workspace, self.actual]))
                                     + boundary.fingerprint([]))

    def test_pre_worker_failure_keeps_prior_git_owner_for_ordinary_input_only(self):
        self.db.executescript("""
            CREATE TABLE pre_worker_failures(execution_id,session_id,workspace_id,input_id,started_at,recorded_at);
            CREATE TABLE execution_process_logs(execution_id);
            UPDATE execution_processes SET created_at='2025-01-01',started_at='2025-01-01',completed_at='2025-01-02';
        """)
        orphan = str(uuid.uuid4())
        self.db.execute("""INSERT INTO execution_processes VALUES(?,?,'failed',NULL,0,
                        '2025-01-04','2025-01-03','codingagent','2025-01-03')""", (key(orphan), key(SID)))
        self.db.execute("""INSERT INTO execution_process_repo_states SELECT ?,repo_id,
                        after_head_commit,NULL,'2025-01-03','2025-01-03' FROM execution_process_repo_states""",
                        (key(orphan),))
        self.db.execute("INSERT INTO pre_worker_failures VALUES(?,?,?,?,'2025-01-03','2025-01-04')",
                        (key(orphan), key(SID), key(WID), key(INPUT)))
        row = dict(execution_id=orphan,session_id=SID,input_id=INPUT,recorded_at='2025-01-04',
                   reason='failed_before_worker_start')
        def owner(ordinary=True, receipt=row):
            return boundary.owner_rows(self.db, WID, SID, orphan, ordinary=ordinary, receipts=[receipt])
        self.assertEqual(owner()[0], key(EID))
        with self.assertRaises(check.Hold):
            owner(False)
        with self.assertRaises(check.Hold):
            owner(receipt=dict(row,input_id=EID))
        self.db.execute("UPDATE execution_process_repo_states SET before_head_commit='different' WHERE execution_process_id=?", (key(orphan),))
        with self.assertRaises(check.Hold):
            owner()

    def test_normal_send_binds_once_and_preserves_old_inputs(self):
        self.send()
        self.send()
        self.request.assert_called_once_with(WID, SID, EID)
        self.post.assert_called_once()
        self.assertEqual(self.branch(), 'current')
        self.assertEqual(self.db.execute('SELECT * FROM turn_github_sync_incoming').fetchall(),
                         [(key(WID), key(INPUT), 'received')])
        self.assertEqual(self.path.readlink(), self.actual)
        self.assertEqual(binding.reconcile(WID, SID, EID), 'current')

    def test_prepared_physical_path_keeps_one_receipt(self):
        def physical(url):
            if url.endswith('/integration/editor/path'):
                return dict(success=True, data=dict(workspace_path=str(self.path)))
            return self.get(url)
        self.api.http_get.side_effect = physical
        self.send()
        self.send()
        self.post.assert_called_once()
        self.assertEqual(self.branch(), 'current')

    def test_returned_editor_path_must_match_prepared_registration(self):
        def changed(url):
            if url.endswith('/integration/editor/path'):
                return dict(success=True, data=dict(workspace_path=str(self.actual)))
            return self.get(url)
        self.api.http_get.side_effect = changed
        with self.assertRaisesRegex(check.Hold, 'Unexpected prepared checkout'):
            self.send()
        self.post.assert_not_called()

    def test_conflicting_workspace_stops_before_post_and_reservation(self):
        self.db.execute("INSERT INTO workspaces VALUES(?,'current',NULL,0,0)", (key(INPUT),))
        self.db.execute("INSERT INTO workspace_repos VALUES(?,?,'main')", (key(INPUT), key(RID)))
        with self.assertRaisesRegex(check.Hold, 'Another workspace owns'):
            self.send()
        self.assertEqual(self.branch(), 'prior')
        self.post.assert_not_called()
        self.assertFalse(dispatch.JOURNAL.exists())

    def test_live_process_in_aliased_checkout_blocks(self):
        with subprocess.Popen(['sleep', '15'], cwd=self.actual) as process:
            try:
                with self.assertRaisesRegex(check.Hold, 'process is using'):
                    self.send()
            finally:
                process.terminate()
        self.post.assert_not_called()

    def test_nonterminal_jobs_or_wrong_turn_proof_hold(self):
        for query in ["INSERT INTO subagent_jobs SELECT id,'running' FROM sessions",
                      "INSERT INTO provider_handoff_reservations SELECT id,'held' FROM workspaces",
                      "UPDATE execution_process_repo_states SET after_head_commit='different'",
                      "UPDATE execution_processes SET status='running'",
                      "UPDATE execution_processes SET started_at='2099-01-01T00:00:00Z'",
                      "UPDATE turn_github_sync_incoming SET state='acknowledged'"]:
            with self.subTest(query=query):
                snapshot = check.DATABASE.read_bytes()
                self.db.execute(query)
                with self.assertRaises(check.Hold):
                    self.send()
                self.assertEqual(self.branch(), 'prior')
                self.db.close()
                check.DATABASE.write_bytes(snapshot)
                self.db = sqlite3.connect(check.DATABASE, isolation_level=None)
                self.addCleanup(self.db.close)
        self.post.assert_not_called()

    def test_io_failure_with_attributed_terminal_preserves_the_failed_record(self):
        self.db.execute('UPDATE turn_github_sync SET observation_report=?', (json.dumps(
            dict(version=2, state='blocked', workspace=WID, turn=EID,
                 reason='preservation IO or contract failure')),))
        prior = check.DATABASE.read_bytes()
        def with_terminal(url):
            value = self.get(url)
            if url.endswith('/target'):
                value['data']['conflicting_jobs'] = True
            return value
        self.api.http_get.side_effect = with_terminal
        with patch.object(boundary, 'host_users', return_value=b'proof') as inspect:
            self.assertEqual(check.idle_snapshot(self.api, SID, WID)[4], b'proof')
            inspect.assert_called_once()
        self.assertEqual(prior, check.DATABASE.read_bytes())

    def test_pending_or_unrecognized_failure_never_posts(self):
        for state in ('pending', 'observing', 'failed'):
            self.db.execute("UPDATE turn_github_sync SET observation_state=?,observation_report='{}'", (state,))
            with self.assertRaisesRegex(check.Hold, 'pending|lacks matching'):
                self.send()
        self.post.assert_not_called()

    def test_missing_commit_stays_held_even_after_current_head_is_clean(self):
        self.db.execute("UPDATE execution_process_repo_states SET before_head_commit=?", ('1' * 40,))
        with self.assertRaisesRegex(check.Hold, 'original commits'):
            self.send()
        self.post.assert_not_called()

    def test_index_lock_and_unfinished_merge_block_even_on_the_recorded_branch(self):
        self.db.execute("UPDATE workspaces SET branch='current'")
        admin = Path(binding.git(self.path, 'rev-parse', '--absolute-git-dir'))
        for marker in ('index.lock', 'MERGE_HEAD'):
            (admin / marker).touch()
            with self.assertRaisesRegex(check.Hold, 'mid-operation'):
                self.send()
            (admin / marker).unlink()
        self.post.assert_not_called()

    def test_same_commit_requires_the_exact_worktree_checkout_reflog(self):
        def timestamp(value):
            return datetime.fromtimestamp(value, timezone.utc).isoformat()
        self.db.execute("UPDATE workspaces SET branch='current'")
        self.git(self.actual, 'switch', '-c', 'same-tip')
        admin = Path(binding.git(self.path, 'rev-parse', '--absolute-git-dir'))
        instant = (admin / 'HEAD').stat().st_ctime
        self.db.execute('UPDATE execution_processes SET started_at=?,completed_at=?',
                        (timestamp(instant-1), timestamp(instant+1)))
        self.db.execute('UPDATE execution_process_repo_states SET before_head_commit=after_head_commit,updated_at=?',
                        (timestamp(instant+2),))
        self.assertEqual(binding.reconcile(WID, SID, EID, apply=False), 'proven')
        (admin / 'logs/HEAD').write_text('unrelated')
        with self.assertRaises(check.Hold):
            self.send()
        self.post.assert_not_called()

    def test_dirty_checkout_preserved(self):
        note = self.actual / 'note'
        note.write_text('preserve')
        with self.assertRaisesRegex(check.Hold, 'uncommitted'):
            self.send()
        self.assertEqual(note.read_text(), 'preserve')
        self.post.assert_not_called()

    def test_monitor_tracks_only_proven_session_and_proves_next_change(self):
        registry = self.pool.parent / 'registry'
        registry.mkdir()
        patch.object(binding, 'registry', return_value=registry).start()
        self.assertEqual(list(binding.completed_changes()), [])
        self.send()
        binding.remember(WID, SID, EID)
        self.assertEqual(list(binding.completed_changes()), [])
        self.db.execute("UPDATE execution_processes SET completed_at='2020-01-01',created_at='2020-01-01'")
        self.db.execute("UPDATE execution_process_repo_states SET updated_at='2020-01-01'")
        self.db.execute("UPDATE execution_process_repo_states SET updated_at='2020-01-01'")
        previous = binding.git(self.path, 'rev-parse', 'HEAD')
        self.git(self.actual, 'switch', '-c', 'next')
        self.git(self.actual, 'commit', '--allow-empty', '-m', 'next')
        self.path.unlink()
        self.path.symlink_to(self.actual)
        eid = str(uuid.uuid4())
        self.add_turn(eid, previous, binding.git(self.path, 'rev-parse', 'HEAD'))
        (keys,) = list(binding.completed_changes())
        self.assertEqual(keys, (WID, SID, eid))
        self.assertEqual(binding.reconcile(*keys), 'bound')
        self.assertEqual(self.branch(), 'next')
        self.post.assert_called_once()

    def fresh_monitor(self):
        # Ordinary Vibe checkout, not the linked-repository fixture.
        self.path.unlink()
        self.git(self.actual, 'worktree', 'move', str(self.actual), str(self.path))
        self.actual = self.path
        self.db.executescript("""
            ALTER TABLE workspaces ADD COLUMN name DEFAULT 'Test';
            ALTER TABLE workspaces ADD COLUMN task_id;
            ALTER TABLE sessions ADD COLUMN executor DEFAULT 'CODEX';
            UPDATE workspaces SET branch='current';
            UPDATE execution_processes SET created_at='2020-01-01',completed_at='2020-01-01';
            UPDATE execution_process_repo_states SET updated_at='2020-01-01';
        """)
        self.registry = self.pool.parent / 'registry'
        self.registry.mkdir()
        patch.object(binding, 'registry', return_value=self.registry).start()
        return binding.TurnMonitor()

    def switch_turn(self, *, commit=True, branch='gallery'):
        # Let real filesystem timestamps separate the old bundles from the switch.
        time.sleep(0.015)
        started = datetime.now(timezone.utc).isoformat()
        before = binding.git(self.path, 'rev-parse', 'HEAD')
        if commit:
            self.git(self.path, 'switch', '-c', branch, 'main')
            self.git(self.path, 'commit', '--allow-empty', '-m', 'fix')
        else:
            self.git(self.path, 'switch', '-c', branch)
        after = binding.git(self.path, 'rev-parse', 'HEAD')
        finished = datetime.now(timezone.utc).isoformat()
        self.add_turn(str(uuid.uuid4()), before, after)
        self.db.execute('UPDATE execution_processes SET started_at=?,created_at=?,completed_at=? WHERE id=?',
                        (started, started, finished, key(self.eid)))
        self.db.execute('UPDATE execution_process_repo_states SET updated_at=? WHERE execution_process_id=?',
                        (finished, key(self.eid)))
        return before, after

    def old_bundle(self, number=0):
        file = self.path / 'frontend/dist/assets' / f'index-{number}.js'
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(f'export default {number};')
        self.git(self.path, 'hash-object', '-w', '--no-filters', str(file))
        return file

    def history(self, status='killed', *, legacy=True, successor=True, lag=7, epoch=1700000000):
        self.fresh_monitor()
        root = self.pool.parent / 'ledger'
        (root / WID).mkdir(mode=0o700, parents=True)
        root.chmod(0o700)
        patch.object(boundary, 'LEDGER', root).start()
        before, after = self.db.execute(
            'SELECT before_head_commit,after_head_commit FROM execution_process_repo_states').fetchone()
        # Only modify disposable native records. The real switch, objects and
        # checkout still go through the normal Git and receipt readers.
        def moment(seconds):
            return datetime.fromtimestamp(epoch + seconds, timezone.utc).isoformat()
        self.db.execute("""UPDATE execution_processes SET created_at=?,started_at=?,completed_at=?,
                           status=?,exit_code=?""", (moment(0), moment(0), moment(60), status,
                                                    {'killed': None, 'completed': 0, 'failed': 1}[status]))
        self.db.execute("UPDATE execution_process_repo_states SET created_at=?,updated_at=?",
                        (moment(0), moment(60+lag)))
        request = dict(workspace=WID, turn=EID, outcome='running', writers_fenced=False,
                       repositories=[dict(id=RID, path=str(self.path))])
        held = dict(version=2, workspace=WID, turn=EID, state='blocked', reason=boundary.RETAINED)
        record = dict(held, obligations={RID: dict(path=str(self.path), commits=[before])})
        if not legacy:
            request['session'] = record['session'] = SID
            record['inventory_version'] = 1
            record['observation_inventory'] = request['repositories']
        path = root / WID / (EID + '.json')
        path.write_text(json.dumps(record))
        path.chmod(0o600)
        obs = 'pending' if status == 'killed' else 'failed'
        report = None if status == 'killed' else json.dumps(dict(
            held, reason=boundary.INVENTORY, repositories=request['repositories']))
        self.db.execute("""UPDATE turn_github_sync SET request=?,state='blocked',created_at=?,
                         observation_state=?,observation_report=?""", (json.dumps(request), moment(0), obs, report))
        if successor:
            self.add_turn(str(uuid.uuid4()), after, after)
            self.db.execute("""UPDATE turn_github_sync SET observation_state='observed',
                               observation_report=NULL WHERE execution_process_id!=?""", (key(EID),))
        self.db.execute('ALTER TABLE turn_github_sync ADD COLUMN report')
        self.db.execute('UPDATE turn_github_sync SET report=? WHERE execution_process_id=?',
                        (json.dumps(held), key(EID)))
        return path

    def changed_baseline_history(self):
        file = self.history(legacy=False)
        record = json.loads(file.read_bytes())
        reason = 'reviewed baseline symlink or target tree changed'
        record.update(reason=reason, admission_failure=reason, repositories=[])
        head = record['obligations'][RID]['commits'][0]
        file.write_text(json.dumps(record))
        self.db.execute("UPDATE turn_github_sync SET state='waiting',report=NULL WHERE execution_process_id=?",
                        (key(EID),))
        self.db.execute('UPDATE execution_process_repo_states SET before_head_commit=?,after_head_commit=?',
                        (head, head))
        self.db.execute('UPDATE workspaces SET container_ref=?', (str(self.serving / self.workspace.name),))
        return file, boundary.read_ledger(WID, EID)[1], head

    def test_reviewed_interruption_allows_one_ordinary_request_only(self):
        file, digest, head = self.changed_baseline_history()
        original = (check.DATABASE.read_bytes(), file.read_bytes())
        with patch.dict(boundary.INTERRUPTED_ADMISSIONS, {digest: hashlib.sha256(f'{self.eid}:{head}'.encode()).hexdigest()}, clear=True):
            workspace = self.get('/api/workspaces/' + WID)['data']
            result = boundary.retained_originals(self.db, workspace, [key(EID)])
            self.assertFalse(result['observation_repaired'])
            self.assertEqual(result['turns'][0]['witness'], 'next_start')
            self.send()
            self.send()
        self.post.assert_called_once()
        self.assertEqual((check.DATABASE.read_bytes(), file.read_bytes()), original)

    def test_changed_baseline_requires_review_and_observed_same_session_successor(self):
        file, digest, head = self.changed_baseline_history()
        workspace = self.get('/api/workspaces/' + WID)['data']

        def refuse():
            with self.assertRaises(check.Hold):
                boundary.retained_originals(self.db, workspace, [key(EID)])

        refuse()
        for witness in [(EID, head), (self.eid, '0' * 40)]:
            with patch.dict(boundary.INTERRUPTED_ADMISSIONS, {digest: hashlib.sha256(':'.join(witness).encode()).hexdigest()}, clear=True):
                refuse()
        with patch.dict(boundary.INTERRUPTED_ADMISSIONS, {digest: hashlib.sha256(f'{self.eid}:{head}'.encode()).hexdigest()}, clear=True):
            for mutation in ["UPDATE turn_github_sync SET observation_state='pending' WHERE execution_process_id=?",
                             "UPDATE execution_processes SET session_id=NULL WHERE id=?",
                             "UPDATE execution_processes SET status='failed' WHERE id=?",
                             "UPDATE execution_process_repo_states SET before_head_commit='changed' WHERE execution_process_id=?"]:
                self.db.execute('SAVEPOINT trial')
                self.db.execute(mutation, (key(self.eid),))
                refuse()
                self.db.execute('ROLLBACK TO trial')
                self.db.execute('RELEASE trial')
            file.write_bytes(file.read_bytes() + b' ')
            refuse()
        self.post.assert_not_called()

    def test_old_interrupted_capture_admits_one_new_request_without_changing_history(self):
        file = self.history()
        # Begin at the serving alias so the mock editor route does not
        # perform its unrelated, normal workspace path migration.
        self.db.execute('UPDATE workspaces SET container_ref=?', (str(self.serving / self.workspace.name),))
        original = (check.DATABASE.read_bytes(), file.read_bytes())
        self.send()
        self.send()
        self.post.assert_called_once()
        self.assertEqual((check.DATABASE.read_bytes(), file.read_bytes()), original)
        self.assertEqual(self.branch(), 'current')
        self.assertEqual(self.db.execute('SELECT state FROM turn_github_sync_incoming').fetchone(),
                         ('received',))

    def test_legacy_late_completed_capture_has_separate_unproven_disposition(self):
        self.history('completed')
        workspace = self.get('/api/workspaces/' + WID)['data']
        result = boundary.retained_originals(self.db, workspace, [key(EID)])
        self.assertFalse(result['observation_repaired'])
        self.assertEqual(result['turns'][0]['witness'], 'next_start')
        self.assertEqual(result['turns'][0]['observation'], 'failed')
        self.send()
        self.post.assert_called_once()

    def test_legacy_failed_owner_no_longer_poisonous(self):
        self.history('failed', lag=2)
        self.send()
        self.post.assert_called_once()

    def test_latest_killed_owner_can_receive_but_cannot_authorize_branch_move(self):
        self.history(legacy=False, successor=False, lag=2)
        with self.assertRaises(check.Hold):
            boundary.owner_rows(self.db, WID, SID, EID)
        self.send()
        self.post.assert_called_once()

    def test_latest_late_interruption_requires_contemporaneous_head_reflog(self):
        self.history(legacy=False, successor=False)
        # Initially the worktree reflog postdates the simulated historical
        # interruption. Even an identical current tip cannot prove that capture.
        with self.assertRaises(check.Hold):
            self.send()
        self.post.assert_not_called()
        now = time.time()
        def moment(offset):
            return datetime.fromtimestamp(now + offset, timezone.utc).isoformat()
        self.db.execute('UPDATE execution_processes SET created_at=?,started_at=?,completed_at=?',
                        (moment(-10), moment(-10), moment(0)))
        self.db.execute('UPDATE execution_process_repo_states SET created_at=?,updated_at=?',
                        (moment(-10), moment(7)))
        with patch.object(boundary.time, 'time', return_value=now+8):
            self.send()
        self.post.assert_called_once()

    def refused_attempt(self, epoch=1700000000):
        previous = self.history('completed', legacy=False, successor=False, lag=1, epoch=epoch)
        record = json.loads(previous.read_text())
        head = binding.git(self.path, 'rev-parse', 'HEAD')
        record['obligations'][RID]['commits'] = [head]
        previous.write_text(json.dumps(record))
        self.db.executescript("""
            ALTER TABLE execution_processes ADD COLUMN executor_action;
            ALTER TABLE turn_github_sync ADD COLUMN attempts DEFAULT 0;
            ALTER TABLE turn_github_sync ADD COLUMN updated_at;
            ALTER TABLE coding_agent_turns ADD COLUMN id;
            ALTER TABLE coding_agent_turns ADD COLUMN prompt;
            ALTER TABLE coding_agent_turns ADD COLUMN agent_session_id;
            ALTER TABLE coding_agent_turns ADD COLUMN agent_message_id;
            CREATE TABLE execution_process_logs(execution_id);
        """)
        action = json.dumps(dict(typ=dict(type='CodingAgentFollowUpRequest', session_id='thread',
                            executor_config=dict(executor='CODEX', model_id='saved'), prompt='fixture')))
        refusal, replacement = str(uuid.uuid4()), str(uuid.uuid4())
        for eid, offset, dropped in [(refusal, 100, 1), (replacement, 120, 0)]:
            start, end, captured = [datetime.fromtimestamp(epoch + offset + delta,
                timezone.utc).isoformat() for delta in (0, 2, 3)]
            self.db.execute("""INSERT INTO execution_processes VALUES
                (?,?,?,?,?,?,?,'codingagent',?,?)""", (key(eid), key(SID),
                'failed' if dropped else 'completed', None if dropped else 0, dropped, end,
                start, start, action))
            self.db.execute("INSERT INTO coding_agent_turns(execution_process_id,id,prompt) VALUES(?,?,'fixture')",
                            (key(eid), key(str(uuid.uuid4()))))
            self.db.execute("INSERT INTO execution_process_repo_states VALUES(?,?,?,?,?,?)",
                            (key(eid), key(RID), head, None if dropped else head,
                             start if dropped else captured, start))
            self.db.execute("""INSERT INTO turn_github_sync SELECT workspace_id,?,?,?,
                json_set(request,'$.turn',?),?,'waiting',CASE WHEN ? THEN NULL ELSE
                json_set(observation_report,'$.turn',?) END,NULL,0,?
                FROM turn_github_sync WHERE execution_process_id=?""",
                (key(eid), None if dropped else 4000000001, 'pending' if dropped else 'failed',
                 eid, start, dropped, eid, start, key(EID)))
        file = previous.with_name(refusal + '.json')
        file.write_text(json.dumps(dict(record, turn=refusal, reason='capture blocked')))
        file.chmod(0o600)
        self.eid = replacement
        workspace = self.get('/api/workspaces/' + WID)['data']
        paths = {RID: (self.path, self.serving / self.workspace.name / 'repo')}
        pin, _, _ = boundary.nonstart_evidence(self.db, workspace, key(refusal), paths)
        return key(refusal), key(replacement), pin, file

    def interrupted_interval(self, *, delayed=False):
        # Place the synthetic interval after the real worktree's first reflog entry.
        epoch = int(time.time()) + 2
        gap, successor, _, file = self.refused_attempt(epoch)
        patch.object(boundary.time, 'time', return_value=epoch + 150).start()
        head = binding.git(self.path, 'rev-parse', 'HEAD')
        self.db.executescript("""
            ALTER TABLE turn_github_sync_incoming ADD COLUMN session_id;
            ALTER TABLE turn_github_sync_incoming ADD COLUMN data;
            CREATE TABLE execution_stop_requests(request_id,execution_id,session_id,workspace_id,
                expected_created_at,created_at,status);
            CREATE TABLE execution_stop_claims(request_id,execution_id);
            UPDATE execution_processes SET dropped=0,executor_action=(
                SELECT executor_action FROM execution_processes WHERE status='failed');
            UPDATE coding_agent_turns SET prompt='fixture';
        """)
        self.db.execute("""UPDATE turn_github_sync_incoming SET session_id=?,data=?""",
                        (key(SID), json.dumps(dict(kind='follow_up', payload=dict(prompt='fixture')))))
        self.db.execute("""INSERT INTO execution_stop_requests SELECT 1,id,session_id,?,
            created_at,started_at,'unknown' FROM execution_processes WHERE id=?""", (key(WID), gap))
        self.db.execute("INSERT INTO execution_stop_claims VALUES(1,?)", (gap,))
        self.db.execute("UPDATE execution_process_repo_states SET before_head_commit=?", (head,))
        record = json.loads(file.read_bytes())
        for execution in (key(EID), successor):
            turn = str(uuid.UUID(bytes=execution))
            neighbor = dict(record, turn=turn, observation_complete=True,
                            terminal_inventory=record['observation_inventory'],
                            terminal_sources=[dict(id=RID, path=str(self.path), head=head, branch='current')])
            path = file.with_name(turn + '.json')
            path.write_text(json.dumps(neighbor))
            path.chmod(0o600)
            self.db.execute("""UPDATE turn_github_sync SET observation_state='observed',
                observation_report=? WHERE execution_process_id=?""", (json.dumps(neighbor), execution))
        if delayed:
            record['reason'] = boundary.RETAINED
            file.write_text(json.dumps(record))
            self.db.execute("UPDATE execution_processes SET status='completed' WHERE id=?", (gap,))
            self.db.execute("""UPDATE turn_github_sync SET writer_group=4000000002,state='blocked',
                report=? WHERE execution_process_id=?""", (json.dumps(record), gap))
            self.db.execute("""UPDATE execution_process_repo_states SET after_head_commit=?,
                updated_at=(SELECT completed_at FROM execution_processes WHERE id=?)
                WHERE execution_process_id=?""", (head, gap, gap))
        else:
            file.unlink()  # No begin ledger for this synthetic interrupted setup.
        workspace = self.get('/api/workspaces/' + WID)['data']
        paths = {RID: (self.path, self.serving / self.workspace.name / 'repo')}
        proof = boundary.delayed_evidence if delayed else boundary.gap_evidence
        pin, _, _ = proof(self.db, workspace, gap, paths)
        return gap, successor, pin, file

    def test_closed_interruption_only_allows_a_new_ordinary_message(self):
        gap, _, pin, file = self.interrupted_interval()
        with self.assertRaisesRegex(check.Hold, 'interrupted launch'):
            self.send()
        with patch.object(boundary, 'REVIEWED_GAPS', {pin}):
            self.send()
            self.send()
        self.post.assert_called_once()
        self.assertFalse(file.exists())
        self.assertEqual(self.db.execute("""SELECT writer_group,observation_state,after_head_commit
            FROM turn_github_sync JOIN execution_process_repo_states USING(execution_process_id)
            WHERE execution_process_id=?""", (gap,)).fetchone(), (None, 'pending', None))
        self.assertEqual(self.db.execute("SELECT state FROM turn_github_sync_incoming").fetchall(),
                         [('received',)])

    def test_reviewed_interruption_rechecks_all_live_evidence(self):
        gap, successor, pin, file = self.interrupted_interval()
        backup = sqlite3.connect(':memory:')
        self.addCleanup(backup.close)
        self.db.backup(backup)
        with patch.object(boundary, 'REVIEWED_GAPS', {pin}):
            for sql, args in (
                ("UPDATE turn_github_sync SET writer_group=4000001 WHERE execution_process_id=?", (gap,)),
                ("INSERT INTO execution_process_logs VALUES(?)", (gap,)),
                ("UPDATE coding_agent_turns SET summary='delivered' WHERE execution_process_id=?", (gap,)),
                ("DELETE FROM execution_stop_claims", ()),
                ("UPDATE turn_github_sync_incoming SET state='handled'", ()),
                ("UPDATE execution_process_repo_states SET after_head_commit=before_head_commit WHERE execution_process_id=?", (gap,)),
                ("UPDATE execution_process_repo_states SET before_head_commit='changed' WHERE execution_process_id=?", (successor,)),
                ("UPDATE execution_processes SET started_at=created_at, status='running' WHERE id=?", (successor,)),
                ("UPDATE execution_processes SET executor_action=json_set(executor_action,'$.typ.session_id','new') WHERE id=?", (successor,)),
                ("INSERT INTO turn_github_sync_user_queue VALUES(?)", (key(WID),)),
            ):
                with self.subTest(sql=sql):
                    self.db.execute("BEGIN")
                    self.db.execute(sql, args)
                    self.db.commit()
                    with self.assertRaises(check.Hold):
                        self.send()
                    # The dispatch reads a separate connection. Restore only the test fixture.
                    backup.backup(self.db)
            self.post.assert_not_called()

    def test_changed_reflog_and_new_path_user_block_a_reviewed_interval(self):
        _, _, pin, _ = self.interrupted_interval()
        with patch.object(boundary, 'REVIEWED_GAPS', {pin}):
            with patch.object(boundary, 'host_users', side_effect=check.Hold('active writer')):
                with self.assertRaisesRegex(check.Hold, 'active writer'):
                    self.send()
            actual = binding.git
            def changed(path, *args, **kwargs):
                if args[0] == 'reflog' and args[-1] == 'HEAD':
                    return ''
                return actual(path, *args, **kwargs)
            with patch.object(binding, 'git', side_effect=changed):
                with self.assertRaises(check.Hold):
                    self.send()
        self.post.assert_not_called()

    def test_delayed_bound_capture_needs_specific_review(self):
        gap, _, pin, _ = self.interrupted_interval(delayed=True)
        with self.assertRaises(check.Hold):
            self.send()
        with patch.object(boundary, 'REVIEWED_GAPS', {pin}):
            self.send()
        self.post.assert_called_once()
        self.assertEqual(self.db.execute('SELECT exit_code FROM execution_processes WHERE id=?',
                                         (gap,)).fetchone(), (None,))

    def test_only_the_reviewed_nonstart_can_continue_after_real_completion(self):
        refused, replacement, pin, file = self.refused_attempt()
        saved = file.read_bytes()
        with self.assertRaises(check.Hold):
            self.send()
        self.post.assert_not_called()
        with patch.object(boundary, 'REVIEWED_NONSTARTS', {pin}):
            self.send()
            self.send()
        self.post.assert_called_once()
        self.assertEqual(file.read_bytes(), saved)
        self.assertEqual(self.db.execute("""SELECT writer_group,observation_state,
            observation_report,after_head_commit FROM turn_github_sync
            JOIN execution_process_repo_states USING(execution_process_id)
            WHERE execution_process_id=?""", (refused,)).fetchone(), (None, 'pending', None, None))

    def test_nonstart_fails_closed_on_writer_delivery_or_capture_changes(self):
        refused, replacement, pin, file = self.refused_attempt()
        with patch.object(boundary, 'REVIEWED_NONSTARTS', {pin}):
            for sql, params in [
                ("UPDATE execution_processes SET status='running',completed_at=NULL WHERE id=?", (replacement,)),
                ("UPDATE execution_processes SET executor_action='{}' WHERE id=?", (replacement,)),
                ("UPDATE execution_processes SET dropped=0 WHERE id=?", (refused,)),
                ("UPDATE execution_processes SET exit_code=1 WHERE id=?", (refused,)),
                ("UPDATE coding_agent_turns SET summary='started' WHERE execution_process_id=?", (refused,)),
                ("INSERT INTO execution_process_logs VALUES(?)", (refused,)),
                ("UPDATE turn_github_sync SET writer_group=7 WHERE execution_process_id=?", (refused,)),
                ("UPDATE turn_github_sync SET writer_group=NULL WHERE execution_process_id=?", (replacement,)),
                ("UPDATE turn_github_sync SET writer_group=? WHERE execution_process_id=?", (os.getpgrp(), key(EID))),
                ("UPDATE execution_process_repo_states SET after_head_commit=NULL WHERE execution_process_id=?", (replacement,)),
                ("UPDATE execution_process_repo_states SET before_head_commit='other' WHERE execution_process_id=?", (replacement,)),
                ("UPDATE turn_github_sync SET observation_state='pending' WHERE execution_process_id=?", (replacement,)),
                ("INSERT INTO execution_processes SELECT ?,session_id,status,exit_code,1,completed_at,"
                 "started_at,run_reason,created_at,executor_action FROM execution_processes WHERE id=?",
                 (key(INPUT), refused)),
            ]:
                with self.subTest(sql=sql):
                    self.db.execute('SAVEPOINT objection')
                    self.db.execute(sql, params)
                    with self.assertRaises(check.Hold):
                        self.send()
                    self.db.execute('ROLLBACK TO objection')
                    self.db.execute('RELEASE objection')
            file.write_bytes(file.read_bytes() + b' ')
            with self.assertRaises(check.Hold):
                self.send()
        self.post.assert_not_called()
        self.assertFalse(dispatch.JOURNAL.exists())

    def test_pending_after_termination_keeps_live_writer_and_queued_work_holds(self):
        self.history(legacy=False, successor=False, lag=1)
        self.db.execute('UPDATE turn_github_sync SET writer_group=?', (os.getpgrp(),))
        with self.assertRaisesRegex(check.Hold, 'writer is still active'):
            self.send()
        self.db.execute('UPDATE turn_github_sync SET writer_group=4000000000')
        self.db.execute('INSERT INTO turn_github_sync_user_queue VALUES(?)', (key(WID),))
        with self.assertRaisesRegex(check.Hold, 'active owner, job or queue'):
            self.send()
        self.post.assert_not_called()
        self.assertFalse(dispatch.JOURNAL.exists())

    def test_latest_failed_owner_needs_same_checkout_and_no_active_producer(self):
        self.history('failed', legacy=False, successor=False, lag=2)
        self.db.execute("INSERT INTO subagent_jobs VALUES(?,'running')", (key(SID),))
        with self.assertRaises(check.Hold):
            self.send()
        self.post.assert_not_called()
        self.db.execute("DELETE FROM subagent_jobs")
        self.send()
        self.post.assert_called_once()

    def sticky_history(self, *, successor=True):
        path = self.history('completed', legacy=False, successor=successor, lag=7 if successor else 1)
        record = json.loads(path.read_text())
        head = binding.git(self.path, 'rev-parse', 'current')
        obligation = record['obligations'][RID]
        obligation.update(unverifiable=True, commits=obligation['commits'] + [head])
        record.update(observation_complete=False, terminal_inventory=record['observation_inventory'],
                      repositories=[], terminal_sources=[dict(id=RID, path=str(self.path), head=head)])
        path.write_text(json.dumps(record))
        self.db.execute("UPDATE turn_github_sync SET observation_report=? WHERE execution_process_id=?",
                        (json.dumps(dict(record, reason=boundary.HISTORY)), key(EID)))
        return path, record

    def test_sticky_unverifiable_has_separate_native_proof(self):
        path, record = self.sticky_history()
        original = path.read_bytes()
        self.send()
        self.send()
        self.post.assert_called_once()
        self.assertEqual(path.read_bytes(), original)
        self.assertTrue(record['obligations'][RID]['unverifiable'])

    def test_partial_source_list_needs_both_originals_and_successor(self):
        path, record = self.sticky_history()
        record['terminal_sources'] = []
        path.write_text(json.dumps(record))
        with self.assertRaises(check.Hold):
            self.send()  # report still disagrees
        self.db.execute("UPDATE turn_github_sync SET observation_report=? WHERE execution_process_id=?",
                        (json.dumps(dict(record, reason=boundary.HISTORY)), key(EID)))
        self.send()
        self.post.assert_called_once()

    def test_interrupted_successor_can_only_inherit_a_bound_flag(self):
        path, original = self.sticky_history()
        next_path = path.with_name(self.eid + '.json')
        carried = dict(original, turn=self.eid)
        for field in ('terminal_inventory', 'terminal_sources', 'observation_complete'):
            carried.pop(field)
        next_path.write_text(json.dumps(carried))
        next_path.chmod(0o600)
        self.db.execute("""UPDATE execution_processes SET status='killed',exit_code=NULL,
                         created_at='2024-01-01',started_at='2024-01-01',completed_at='2024-01-02'
                         WHERE id!=?""", (key(EID),))
        self.db.execute("""UPDATE execution_process_repo_states SET created_at='2024-01-01',
                         updated_at='2024-01-02' WHERE execution_process_id!=?""", (key(EID),))
        self.db.execute("""UPDATE turn_github_sync SET observation_state='pending',
                         request=json_set(request,'$.outcome','running','$.writers_fenced',json('false'))
                         WHERE execution_process_id!=?""", (key(EID),))
        carried['obligations'][RID]['commits'].append('c' * 40)
        next_path.write_text(json.dumps(carried))
        with self.assertRaises(check.Hold):
            self.send()
        carried['obligations'][RID]['commits'].pop()
        next_path.write_text(json.dumps(carried))
        self.send()
        self.post.assert_called_once()

    def test_timely_no_match_keeps_native_capture_path_for_linked_checkouts(self):
        self.db.execute("UPDATE turn_github_sync SET observation_report=json_set(observation_report,"
                        "'$.reason',?)", (boundary.NO_MATCH,))
        self.db.execute("UPDATE workspaces SET branch='current'")
        self.send()
        self.post.assert_called_once()

    def test_sticky_history_with_unrelated_or_missing_commit_holds(self):
        path, record = self.sticky_history(successor=False)
        commits = record['obligations'][RID]['commits']
        for invalid in [commits[:1], commits[1:], commits + ['d' * 40]]:
            record['obligations'][RID]['commits'] = invalid
            path.write_text(json.dumps(record))
            self.db.execute("UPDATE turn_github_sync SET observation_report=?",
                            (json.dumps(dict(record, reason=boundary.HISTORY)),))
            with self.assertRaises(check.Hold):
                self.send()
        self.post.assert_not_called()

    def moved_history(self):
        path = self.history('completed', legacy=False, lag=7)
        record = json.loads(path.read_text())
        old = str(self.pool / (WID[:4] + '-original') / 'repo')
        obligation = record['obligations'][RID]
        obligation['path'] = old
        record.update(admission_failure=boundary.MOVED)
        path.write_text(json.dumps(record))
        self.db.execute("UPDATE turn_github_sync SET observation_report=json_set(observation_report,"
                        "'$.reason',?) WHERE execution_process_id=?", (boundary.NO_MATCH, key(EID)))
        eid = str(uuid.uuid4())
        anchor = dict(record, turn=eid, observation_complete=True,
                      terminal_sources=[dict(id=RID, path=old, head=obligation['commits'][0])])
        previous = path.with_name(eid + '.json')
        previous.write_text(json.dumps(anchor))
        previous.chmod(0o600)
        self.db.execute("""INSERT INTO execution_processes SELECT ?,session_id,status,exit_code,
            dropped,'2022-01-02', '2022-01-01',run_reason,'2022-01-01'
            FROM execution_processes WHERE id=?""", (key(eid), key(EID)))
        self.db.execute("""INSERT INTO execution_process_repo_states SELECT ?,repo_id,before_head_commit,
            before_head_commit,'2022-01-02','2022-01-01' FROM execution_process_repo_states
            WHERE execution_process_id=?""", (key(eid), key(EID)))
        self.db.execute("""INSERT INTO turn_github_sync SELECT workspace_id,?,writer_group,'observed',
            json_set(request,'$.turn',?,'$.repositories[0].path',?),'2022-01-01',state,NULL,NULL
            FROM turn_github_sync WHERE execution_process_id=?""", (key(eid), eid, old, key(EID)))
        return previous, anchor

    def test_failed_resume_after_move_requires_original_observed_heads(self):
        previous, anchor = self.moved_history()
        path = previous.with_name(EID + '.json')
        record = json.loads(path.read_text())
        record.pop('observation_inventory')
        record.update(admission_failure='unproven linked checkout for original capture', repositories=[])
        head = record['obligations'][RID]['commits'][0]
        path.write_text(json.dumps(record))
        self.db.execute('UPDATE execution_process_repo_states SET before_head_commit=?, after_head_commit=?',
                        (head, head))
        self.db.execute("UPDATE execution_processes SET status='failed',exit_code=1 WHERE id=?", (key(EID),))
        self.db.execute("UPDATE turn_github_sync SET observation_report=json_set(observation_report,"
                        "'$.reason',?) WHERE execution_process_id=?", (boundary.INVENTORY, key(EID)))
        self.send()
        self.post.assert_called_once()
        previous.write_text(json.dumps(dict(anchor, observation_complete=False)))
        with self.assertRaises(check.Hold):
            check.idle_snapshot(self.api, SID, WID)

    def test_reviewed_closed_history_is_bound_to_every_original(self):
        file = self.history('completed', lag=7)
        workspace = self.get('/api/workspaces/' + WID)['data']
        paths = {RID: (self.path, self.serving / self.workspace.name / 'repo')}
        repos = {RID: (Path(self.repo['path']), self.repo['name'])}
        digest, _ = boundary.closed_history(self.db, workspace, [key(EID)], paths, repos)
        review = {hashlib.sha256(key(EID)).hexdigest(): (1, digest)}
        with patch.dict(boundary.REVIEWED_CAPTURES, review, clear=True):
            result = boundary.retained_originals(self.db, workspace, [key(EID)])
            self.assertEqual(result['turns'][0]['witness'], 'reviewed_native_captures')
            self.assertFalse(result['observation_repaired'])
            with self.assertRaises(check.Hold):
                boundary.retained_originals(self.db, dict(workspace, branch='other'), [key(EID)])
            self.db.execute('SAVEPOINT changed')
            self.db.execute("UPDATE turn_github_sync SET report=NULL")
            with self.assertRaises(check.Hold):
                boundary.retained_originals(self.db, workspace, [key(EID)])
            self.db.execute('ROLLBACK TO changed')
            file.write_bytes(file.read_bytes() + b' ')
            with self.assertRaises(check.Hold):
                boundary.retained_originals(self.db, workspace, [key(EID)])

    def test_late_capture_requires_continuous_reviewed_move_with_identical_heads(self):
        path = self.history('completed', legacy=False, successor=False)
        workspace = self.get('/api/workspaces/' + WID)['data']
        paths = {RID: (self.path, self.serving / self.workspace.name / 'repo')}
        repos = {RID: (Path(self.repo['path']), self.repo['name'])}
        head = binding.git(self.path, 'rev-parse', 'HEAD')
        old = self.pool / (WID[:4] + '-older') / 'repo'
        held = json.loads(path.read_text())
        held.update(admission_failure=boundary.MOVED)
        held['obligations'][RID].update(path=str(old), commits=[], unverifiable=True)
        path.write_text(json.dumps(held))
        self.db.execute("UPDATE execution_process_repo_states SET before_head_commit=?", (head,))
        self.db.execute("UPDATE turn_github_sync SET observation_report=json_set(observation_report,"
                        "'$.reason',?)", (boundary.NO_MATCH,))
        digest, _ = boundary.closed_history(self.db, workspace, [key(EID)], paths, repos)
        review = {hashlib.sha256(key(EID)).hexdigest(): (1, digest)}
        chain = [key(EID)]
        for offset, lag in [(100, 1), (200, 11)]:
            eid = str(uuid.uuid4())
            file = path.with_name(eid + '.json')
            file.write_text(json.dumps(dict(held, turn=eid)))
            file.chmod(0o600)
            start, end, captured = [datetime.fromtimestamp(1900000000 + offset + delta,
                                     timezone.utc).isoformat() for delta in (0, 60, 60 + lag)]
            self.db.execute("""INSERT INTO execution_processes VALUES
                (?,?,'completed',0,0,?,?,'codingagent',?)""", (key(eid), key(SID), end, start, start))
            self.db.execute("INSERT INTO execution_process_repo_states VALUES(?,?,?,?,?,?)",
                            (key(eid), key(RID), head, head, captured, start))
            self.db.execute("""INSERT INTO turn_github_sync SELECT workspace_id,?,writer_group,
                observation_state,json_set(request,'$.turn',?),?,state,
                json_set(observation_report,'$.turn',?),json_set(report,'$.turn',?)
                FROM turn_github_sync WHERE execution_process_id=?""",
                (key(eid), eid, start, eid, eid, key(EID)))
            chain.insert(0, key(eid))
        with patch.dict(boundary.REVIEWED_CAPTURES, review, clear=True), \
             patch.object(boundary.time, 'time', return_value=2000000000):
            result = boundary.retained_originals(self.db, workspace, chain)
            self.assertEqual(result['turns'][0]['prior_evidence'][RID]['turn'], EID)
            self.assertFalse(result['observation_repaired'])
            with self.assertRaises(check.Hold):
                boundary.retained_originals(self.db, workspace, chain[::2])
            for table, field, value in [('execution_process_repo_states', 'before_head_commit', 'a'*40),
                                        ('execution_processes', 'session_id', key(RID)),
                                        ('execution_processes', 'dropped', 1)]:
                self.db.execute('SAVEPOINT changed')
                column = 'id' if table == 'execution_processes' else 'execution_process_id'
                self.db.execute(f'UPDATE {table} SET {field}=? WHERE {column}=?', (value, chain[1]))
                with self.assertRaises(check.Hold):
                    boundary.retained_originals(self.db, workspace, chain)
                self.db.execute('ROLLBACK TO changed')
            file.write_text(json.dumps(dict(held, turn=eid, obligations={})))
            with self.assertRaises(check.Hold):
                boundary.retained_originals(self.db, workspace, chain)
        self.post.assert_not_called()

    def test_renamed_workspace_proves_old_obligation_even_after_new_commit(self):
        previous, anchor = self.moved_history()
        self.send()
        self.send()
        self.post.assert_called_once()
        self.assertEqual(json.loads(previous.read_text()), anchor)

    def test_rename_requires_matching_owner_path_and_native_endpoint(self):
        previous, anchor = self.moved_history()
        old = Path(anchor['obligations'][RID]['path']).parent
        old.mkdir()
        with self.assertRaises(check.Hold):
            self.send()
        old.rmdir()
        for change in [dict(session=RID), dict(observation_complete=False), dict(terminal_sources=[]),
                       dict(obligations={RID: dict(path='/unrelated', commits=[])})]:
            previous.write_text(json.dumps(dict(anchor, **change)))
            with self.assertRaises(check.Hold):
                self.send()
        self.post.assert_not_called()
        self.assertFalse(dispatch.JOURNAL.exists())

    def test_missing_or_modified_ledger_fails_closed(self):
        file = self.history()
        record = json.loads(file.read_text())
        for change in (dict(session=SID), dict(workspace=RID), dict(turn=RID),
                       dict(reason='unexpected'), dict(observation_complete=True),
                       dict(obligations={}), dict(observation_inventory=[])):
            with self.subTest(change=change):
                file.write_text(json.dumps(dict(record, **change)))
                with self.assertRaises(check.Hold):
                    self.send()
        record['obligations'][RID]['commits'].append('1' * 40)
        file.write_text(json.dumps(record))
        with self.assertRaises(check.Hold):
            self.send()
        self.post.assert_not_called()

    def overlap(self, *, lag=1, advance=False):
        """One legacy turn, a short failed attempt, and an independent successor."""
        original = self.history('completed', successor=False, lag=lag)
        tip = binding.git(self.path, 'rev-parse', 'HEAD')
        following = tip
        if advance:
            self.git(self.path, 'commit', '--allow-empty', '-m', 'between turns')
            following = binding.git(self.path, 'rev-parse', 'HEAD')
        held = json.loads(original.read_text())
        request, report = map(json.loads, self.db.execute(
            'SELECT request, observation_report FROM turn_github_sync').fetchone())

        def stamp(offset):
            return datetime.fromtimestamp(1700000000 + offset, timezone.utc).isoformat()

        peer, successor = str(uuid.uuid4()), str(uuid.uuid4())
        for eid, start, finish, head in [(EID, 0, 60, tip), (peer, 63 if lag > 5 else 20,
                                                            80 if lag > 5 else 30, tip),
                                         (successor, 100, 120, following)]:
            if eid != EID:
                self.db.execute("""INSERT INTO execution_processes
                                   VALUES(?,?,'completed',0,0,?,?,'codingagent',?)""",
                                (key(eid), key(SID), stamp(finish), stamp(start), stamp(start)))
                self.db.execute("""INSERT INTO execution_process_repo_states
                                   VALUES(?,?,?,?,?,?)""", (key(eid), key(RID), head, head,
                                                           stamp(finish + 1), stamp(start)))
                self.db.execute("""INSERT INTO turn_github_sync
                                   SELECT workspace_id,?,writer_group,observation_state,?,?,
                                          state,?,? FROM turn_github_sync WHERE execution_process_id=?""",
                                (key(eid), json.dumps(dict(request, turn=eid)), stamp(start),
                                 json.dumps(dict(report, turn=eid)),
                                 json.dumps(dict(held, turn=eid)), key(EID)))
            record = dict(held, turn=eid, repositories=[],
                          obligations={RID: dict(path=str(self.path), commits=sorted({tip, head}))})
            path = original.with_name(eid + '.json')
            path.write_text(json.dumps(record))
            path.chmod(0o600)
        self.db.execute('UPDATE execution_process_repo_states SET before_head_commit=? WHERE execution_process_id=?',
                        (tip, key(EID)))
        if lag <= 5:
            self.db.execute("UPDATE execution_processes SET status='failed',exit_code=1 WHERE id=?", (key(peer),))
        self.eid = successor
        return peer, successor

    def test_shared_terminal_heads_survive_a_later_fast_forward(self):
        peer, successor = self.overlap(advance=True)
        workspace = self.get('/api/workspaces/' + WID)['data']
        result = boundary.retained_originals(self.db, workspace, list(map(key, (peer, EID, successor))))
        self.assertFalse(result['observation_repaired'])
        self.assertEqual([(t['witness'], t['successor']) for t in result['turns'][:2]],
                         [('shared_terminal_heads', successor)] * 2)
        self.assertEqual(len(result['local_commits'][RID]), 2)
        self.send()
        self.send()
        self.post.assert_called_once()
        self.assertEqual(self.db.execute('SELECT state FROM turn_github_sync_incoming').fetchone(), ('received',))
        self.assertEqual(self.db.execute("SELECT count(*) FROM turn_github_sync WHERE observation_state='failed'").fetchone(), (3,))

    def test_delayed_capture_crossing_same_session_start_has_exact_next_head(self):
        self.overlap(lag=7)
        self.send()
        self.post.assert_called_once()

    def test_late_overlap_cannot_infer_a_changed_next_head(self):
        self.overlap(lag=7, advance=True)
        # The second turn already rejects its mismatched immediate successor.
        with self.assertRaisesRegex(check.Hold, boundary.MISSING):
            self.send()
        self.post.assert_not_called()

    def test_overlap_requires_full_same_session_legacy_group(self):
        peer, successor = self.overlap()
        other = key(str(uuid.uuid4()))
        self.db.execute("INSERT INTO sessions VALUES(?,?,'CODEX')", (other, key(WID)))
        prior = binding.git(self.path, 'rev-parse', 'prior')
        for sql, params in [
            ('UPDATE execution_processes SET session_id=? WHERE id=?', (other, key(peer))),
            ("UPDATE execution_processes SET dropped=1 WHERE id=?", (key(peer),)),
            ("UPDATE execution_processes SET status='running',completed_at=NULL WHERE id=?", (key(peer),)),
            ("UPDATE execution_processes SET run_reason='setupscript' WHERE id=?", (key(peer),)),
            ("UPDATE execution_process_repo_states SET after_head_commit=? WHERE execution_process_id=?",
             (prior, key(peer))),
            ("UPDATE turn_github_sync SET observation_state='observed' WHERE execution_process_id=?", (key(peer),)),
            ("DELETE FROM turn_github_sync WHERE execution_process_id=?", (key(successor),)),
            ("UPDATE turn_github_sync SET observation_state='observed' WHERE execution_process_id=?", (key(successor),)),
            ("UPDATE turn_github_sync SET observation_report=NULL WHERE execution_process_id=?", (key(peer),)),
        ]:
            with self.subTest(sql=sql):
                self.db.execute('SAVEPOINT change')
                try:
                    self.db.execute(sql, params)
                    with self.assertRaises(check.Hold):
                        self.send()
                finally:
                    self.db.execute('ROLLBACK TO change')
                    self.db.execute('RELEASE change')
        self.post.assert_not_called()

    def test_overlap_requires_successor_to_retain_the_shared_tip(self):
        _, successor = self.overlap(advance=True)
        path = boundary.LEDGER / WID / (successor + '.json')
        record = json.loads(path.read_text())
        record['obligations'][RID]['commits'] = [binding.git(self.path, 'rev-parse', 'HEAD')]
        path.write_text(json.dumps(record))
        with self.assertRaisesRegex(check.Hold, 'Overlapping'):
            self.send()
        self.post.assert_not_called()

    def test_overlap_rejects_known_but_rewound_successor_commit(self):
        _, successor = self.overlap()
        tip = binding.git(self.path, 'rev-parse', 'HEAD')
        prior = binding.git(self.path, 'rev-parse', 'prior')
        self.db.execute('UPDATE execution_process_repo_states SET before_head_commit=? WHERE execution_process_id=?',
                        (prior, key(successor)))
        path = boundary.LEDGER / WID / (successor + '.json')
        record = json.loads(path.read_text())
        record['obligations'][RID]['commits'] = [prior, tip]
        path.write_text(json.dumps(record))
        with self.assertRaisesRegex(check.Hold, 'Overlapping'):
            self.send()
        self.post.assert_not_called()

    def test_late_capture_cannot_use_an_overlapping_or_mismatched_successor(self):
        self.history()
        self.db.execute('UPDATE execution_process_repo_states SET before_head_commit=? WHERE execution_process_id!=?',
                        (binding.git(self.path, 'rev-parse', 'prior'), key(EID)))
        with self.assertRaises(check.Hold):
            self.send()
        self.db.execute('UPDATE execution_process_repo_states SET before_head_commit=after_head_commit WHERE execution_process_id!=?',
                        (key(EID),))
        self.db.execute('UPDATE execution_processes SET created_at=\'2023-11-14T22:14:21+00:00\' WHERE id!=?',
                        (key(EID),))
        with self.assertRaises(check.Hold):
            self.send()
        self.post.assert_not_called()

    def test_current_head_does_not_replace_missing_terminal_evidence(self):
        self.history(legacy=False, successor=False, lag=2)
        self.db.execute('UPDATE execution_process_repo_states SET after_head_commit=NULL')
        with self.assertRaises(check.Hold):
            self.send()
        self.post.assert_not_called()

    def test_pending_with_changed_session_report_or_owner_must_hold(self):
        self.history(legacy=False)
        for query in ("UPDATE turn_github_sync SET report='{}'",
                      "UPDATE turn_github_sync SET observation_report='{}'",
                      "UPDATE turn_github_sync SET request=json_set(request,'$.session','wrong')",
                      "UPDATE execution_processes SET dropped=1",
                      "UPDATE execution_processes SET status='running'",
                      "UPDATE execution_processes SET status='completed',exit_code=0",
                      "UPDATE execution_process_repo_states SET after_head_commit=''",
                      "UPDATE execution_process_repo_states SET updated_at=created_at"):
            self.db.execute('SAVEPOINT fixture')
            with self.subTest(query=query):
                self.db.execute(query)
                with self.assertRaises(check.Hold):
                    self.send()
            self.db.execute('ROLLBACK TO fixture')
            self.db.execute('RELEASE fixture')
        self.post.assert_not_called()
        self.assertFalse(dispatch.JOURNAL.exists())

    def test_first_browser_switch_after_commit_preserves_27_preexisting_bundles(self):
        monitor = self.fresh_monitor()
        files = [self.old_bundle(i) for i in range(27)]
        def snapshot():
            return [(f.read_bytes(), f.stat().st_ino, f.stat().st_ctime_ns) for f in files]
        original = snapshot()
        before, after = self.switch_turn()
        self.db.execute("UPDATE turn_github_sync SET observation_state='pending'")
        monitor.poll()
        self.assertEqual(self.branch(), 'current')
        self.db.execute("UPDATE turn_github_sync SET observation_state='observed'")
        monitor.poll()
        self.assertEqual(self.branch(), 'gallery')
        self.assertEqual(binding.git(self.path, 'rev-parse', 'current'), before)
        self.assertEqual(binding.git(self.path, 'rev-parse', 'HEAD'), after)
        self.assertEqual(snapshot(), original)
        self.assertEqual(json.loads((self.registry / SID).read_text()), [WID, self.eid])
        self.assertEqual(self.db.execute('SELECT * FROM turn_github_sync_incoming').fetchall(),
                         [(key(WID), key(INPUT), 'received')])
        self.request.assert_not_called()
        self.post.assert_not_called()
        monitor.poll()
        self.send()
        self.request.assert_not_called()
        self.post.assert_called_once()

    def test_first_same_tip_switch_waits_for_completion_then_checks_again(self):
        monitor = self.fresh_monitor()
        self.switch_turn(commit=False)
        self.db.execute("UPDATE execution_processes SET status='running' WHERE id=?", (key(self.eid),))
        monitor.poll()
        self.assertEqual(self.branch(), 'current')
        self.db.execute("UPDATE execution_processes SET status='completed' WHERE id=?", (key(self.eid),))
        monitor.poll()
        self.assertEqual(self.branch(), 'gallery')
        self.post.assert_not_called()

    def test_monitor_does_not_sweep_unregistered_history_or_touch_matching_checkout(self):
        monitor = self.fresh_monitor()
        self.switch_turn()
        binding.TurnMonitor().poll()
        self.assertEqual(self.branch(), 'current')
        self.db.execute("UPDATE workspaces SET branch='gallery'")
        monitor.poll()
        self.api.http_get.assert_not_called()
        self.assertFalse(list(self.registry.iterdir()))

    def test_first_switch_requires_original_worktree_reflog_even_after_commit(self):
        monitor = self.fresh_monitor()
        self.switch_turn()
        admin = Path(binding.git(self.path, 'rev-parse', '--absolute-git-dir'))
        (admin / 'logs/HEAD').write_text('unrelated')
        monitor.poll()
        self.assertEqual(self.branch(), 'current')
        self.post.assert_not_called()

    def test_first_switch_refuses_new_files_even_if_git_has_identical_bytes(self):
        monitor = self.fresh_monitor()
        self.switch_turn()
        new = self.old_bundle()
        monitor.poll()
        self.assertEqual(self.branch(), 'current')
        self.assertTrue(new.exists())
        self.assertFalse(list(self.registry.iterdir()))

    def test_first_switch_refuses_unpreserved_old_file(self):
        monitor = self.fresh_monitor()
        note = self.path / 'old-note'
        note.write_text('unique')
        self.switch_turn()
        monitor.poll()
        self.assertEqual(self.branch(), 'current')
        self.assertEqual(note.read_text(), 'unique')

    def test_first_switch_refuses_file_changed_during_recheck(self):
        monitor = self.fresh_monitor()
        bundle = self.old_bundle()
        self.switch_turn()
        original = binding.unchanged_files
        def change(*args):
            result = original(*args)
            bundle.write_text('newer work')
            return result
        with patch.object(binding, 'unchanged_files', side_effect=change):
            monitor.poll()
        self.assertEqual(self.branch(), 'current')
        self.assertEqual(bundle.read_text(), 'newer work')

    def test_first_switch_waits_for_short_archive_lock_before_proof(self):
        monitor = self.fresh_monitor()
        self.switch_turn()
        with (self.custody / (WID + '.lock')).open('rb') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            monitor.poll()
            self.assertEqual(self.branch(), 'current')
            self.api.http_get.assert_not_called()
        monitor.poll()
        self.assertEqual(self.branch(), 'gallery')
        self.assertFalse(monitor.contended)
        self.post.assert_not_called()

    def test_monitor_skips_dropped_failed_and_non_codex_turns(self):
        monitor = self.fresh_monitor()
        self.switch_turn()
        for query in ("UPDATE execution_processes SET dropped=1",
                      "UPDATE execution_processes SET dropped=0,status='failed'",
                      "UPDATE execution_processes SET status='completed'; UPDATE sessions SET executor='OTHER'"):
            self.db.executescript(query)
            monitor.pending.add(key(self.eid))
            monitor.poll()
            self.assertFalse(monitor.pending)
        self.api.http_get.assert_not_called()
        self.assertEqual(self.branch(), 'current')

    def test_first_switch_with_queue_cannot_bind_or_dispatch(self):
        monitor = self.fresh_monitor()
        self.switch_turn()
        self.db.execute('INSERT INTO turn_github_sync_user_queue VALUES(?)', (key(WID),))
        monitor.poll()
        self.assertEqual(self.branch(), 'current')
        self.post.assert_not_called()

    def test_first_switch_conflicting_owner_holds_once(self):
        monitor = self.fresh_monitor()
        self.switch_turn()
        self.db.execute("INSERT INTO workspaces(id,branch) VALUES(?,'gallery')", (key(INPUT),))
        self.db.execute("INSERT INTO workspace_repos VALUES(?,?,'main')", (key(INPUT), key(RID)))
        monitor.poll()
        self.assertEqual(self.branch(), 'current')
        self.db.execute("DELETE FROM workspaces WHERE id=?", (key(INPUT),))
        monitor.poll()
        self.assertEqual(self.branch(), 'current')
        self.post.assert_not_called()

    def test_first_switch_refuses_tracked_edits(self):
        monitor = self.fresh_monitor()
        self.switch_turn()
        (self.path / 'work').write_text('work')
        self.git(self.path, 'add', 'work')
        monitor.poll()
        self.assertEqual(self.branch(), 'current')
        self.assertEqual(binding.git(self.path, 'status', '--porcelain'), 'A  work')

    def test_first_switch_cannot_bind_origin_target(self):
        monitor = self.fresh_monitor()
        self.repo['target_branch'] = 'origin/release'
        self.db.execute("UPDATE workspace_repos SET target_branch='origin/release'")
        self.switch_turn(branch='release')
        monitor.poll()
        self.assertEqual(self.branch(), 'current')
        self.post.assert_not_called()


class DraftAndTerminal(unittest.TestCase):
    def test_changed_draft_is_not_overwritten(self):
        api = Mock()
        receipt = {'status': 'started'}
        with patch.object(dispatch, 'draft_snapshot', return_value={'payload': {'data': 'new'}}):
            dispatch.preserve_draft(api, SID, {'payload': {'data': 'original'}}, receipt)
        api.post_fixed.assert_not_called()
        self.assertEqual(receipt['draft'], 'newer_edit_preserved')

    def test_only_restore_missing_draft_after_start(self):
        api = Mock()
        draft = {'payload': {'type': 'DRAFT_FOLLOW_UP', 'data': {'message': 'example'}}}
        receipt = {'status': 'started'}
        with patch.object(dispatch, 'draft_snapshot', side_effect=[None, None, draft]):
            dispatch.preserve_draft(api, SID, draft, {'status': 'unknown'})
            api.post_fixed.assert_not_called()
            dispatch.preserve_draft(api, SID, draft, receipt)
        api.post_fixed.assert_called_once_with('/api/scratch/DRAFT_FOLLOW_UP/' + SID, draft)
        self.assertEqual(receipt['draft'], 'preserved')

    def test_unrelated_idle_process_never_counts_as_a_vibe_terminal(self):
        self.assertIsNone(boundary.idle_terminal(Path('/proc') / str(os.getpid()), check.DATABASE))

    def test_child_report_blocks_even_if_target_says_queued(self):
        api = Mock()
        api.http_get.return_value = dict(success=True, data=[dict(session_id=SID, status='running')])
        with self.assertRaisesRegex(check.Hold, 'child job'):
            boundary.no_children(api, [SID])
