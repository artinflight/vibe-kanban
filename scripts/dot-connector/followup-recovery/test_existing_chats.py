"""Exercise real registered worktrees and rollback without a running Vibe."""
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import tempfile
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
                                                       before_head_commit,after_head_commit,updated_at);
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
        from datetime import datetime, timezone
        def stamp(delta):
            return datetime.fromtimestamp(self.path.lstat().st_ctime + delta, timezone.utc).isoformat()
        self.eid = eid
        self.db.execute("""INSERT INTO execution_processes VALUES(?,?,'completed',0,0,?,?,'codingagent',?)""",
                        (key(eid), key(SID), stamp(1), stamp(-1), stamp(-1)))
        self.db.execute("INSERT INTO coding_agent_turns VALUES(?,'done')", (key(eid),))
        self.db.execute("INSERT INTO execution_process_repo_states VALUES(?,?,?,?,?)",
                        (key(eid), key(RID), before, after, stamp(2)))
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
        from datetime import datetime, timezone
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
