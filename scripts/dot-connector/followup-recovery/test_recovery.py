import copy
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch
import uuid

import followup_checkout as checkout
import followup_dispatch as dispatch

SID, WID, EID, RID = [str(uuid.uuid4()) for _ in range(4)]


class Recovery(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.database = self.root / 'db.sqlite'
        with sqlite3.connect(self.database) as db:
            db.executescript('''CREATE TABLE workspaces(id BLOB,branch TEXT,container_ref TEXT);
                CREATE TABLE sessions(id BLOB,workspace_id BLOB);
                CREATE TABLE execution_processes(id BLOB,session_id BLOB,status TEXT,run_reason TEXT,dropped INTEGER,created_at TEXT,exit_code,started_at,completed_at);
                CREATE TABLE turn_github_sync(execution_process_id BLOB,writer_group INTEGER,observation_state TEXT,workspace_id,created_at);
                CREATE TABLE subagent_jobs(session_id,status);
                CREATE TABLE turn_github_sync_user_queue(workspace_id);
                CREATE TABLE provider_continuation_receipts(workspace_id,ownership);
                CREATE TABLE provider_handoff_reservations(workspace_id,state);
                CREATE TABLE provider_failover_activations(workspace_id,state);''')
            db.execute('INSERT INTO workspaces VALUES(?,?,?)', (uuid.UUID(WID).bytes, 'vk/test', '/workspace'))
            db.execute('INSERT INTO sessions VALUES(?,?)', (uuid.UUID(SID).bytes, uuid.UUID(WID).bytes))
            db.execute('INSERT INTO execution_processes VALUES(?,?,?,?,?,?,0,1,2)', (uuid.UUID(EID).bytes, uuid.UUID(SID).bytes, 'completed', 'codingagent', 0, '2026-12-18'))
            db.execute('INSERT INTO turn_github_sync VALUES(?,?,?,?,1)', (uuid.UUID(EID).bytes, 1234, 'observed',uuid.UUID(WID).bytes))
        self.proc = self.root / 'proc'
        self.proc.mkdir()
        self.target = dict(workspace_id=WID, session_id=SID, executor='CODEX', running=False,
                           conflicting_jobs=False, status='checkpoint_required',
                           blocker_code='native_terminal_capture_unverified', queue_pending=False,
                           predecessor_execution_id=EID, native_binding_sha256='a' * 64,
                           checkpoint_receipt=None, available_checkpoint_receipt=None)
        self.custody = dict(checkpoints=[dict(execution_process_id=EID, observation_state='observed', state='waiting')],
                            pending_input_ids=[], pending_queue_session_ids=[])
        self.responses = {
            f'/api/sessions/{SID}/provider-admission/target': self.target,
            '/api/sessions?workspace_id=' + WID: [dict(id=SID, workspace_id=WID)],
            f'/api/sessions/{SID}/queue': dict(status='empty'),
            f'/api/workspaces/{WID}/github-sync': self.custody,
            f'/api/workspaces/{WID}': dict(id=WID, branch='vk/test', container_ref='/workspace'),
            '/api/execution-processes/subagents/session?session_id=' + SID: [],
        }
        self.api = Mock()
        self.api.http_get.side_effect = lambda p: dict(success=True, data=copy.deepcopy(self.responses[p]))
        self.addCleanup(patch.stopall)
        patch.object(checkout, 'SERVICE_DB', self.database).start()
        patch.object(checkout, 'DATABASE', self.database).start()
        patch.object(checkout, 'PROC', self.proc).start()

    def update(self, statement):
        with sqlite3.connect(self.database) as db:
            db.execute(statement)

    def idle(self):
        return checkout.idle_snapshot(self.api, SID, WID)

    def test_observed_unpublished_ordinary_send_is_ready_without_writes(self):
        before = self.database.read_bytes()
        self.assertEqual(self.idle()[2], EID)
        self.assertEqual(self.database.read_bytes(), before)
        self.api.post_fixed.assert_not_called()

    def test_real_ownership_and_busy_blocks_remain(self):
        for key, value in [('running', True), ('conflicting_jobs', True), ('executor', 'CLAUDE_CODE'),
                           ('workspace_id', str(uuid.uuid4())), ('status', 'owner_conflict'),
                           ('status', 'scheduled'), ('blocker_code', 'trusted_checkpoint_missing_stale_or_unfenced'),
                           ('available_checkpoint_receipt', 'real-handoff')]:
            with self.subTest(key=key, value=value):
                original = self.target[key]
                self.target[key] = value
                with self.assertRaises(checkout.Hold):
                    self.idle()
                self.target[key] = original

    def test_unobserved_or_queued_input_is_preserved(self):
        for state in ('failed', 'pending'):
            self.custody['checkpoints'][0]['observation_state'] = state
            with self.assertRaisesRegex(checkout.Hold, 'observations'):
                self.idle()
        self.custody['checkpoints'][0]['observation_state'] = 'observed'
        self.custody['pending_input_ids'] = [RID]
        with self.assertRaises(checkout.Hold):
            self.idle()
        self.assertEqual(self.custody['pending_input_ids'], [RID])

    def test_sibling_queue_blocks(self):
        other = str(uuid.uuid4())
        self.responses['/api/sessions?workspace_id=' + WID].append(dict(id=other, workspace_id=WID))
        self.responses[f'/api/sessions/{other}/queue'] = dict(status='queued')
        with self.assertRaisesRegex(checkout.Hold, 'queued'):
            self.idle()

    def test_native_database_evidence_must_match(self):
        statements = ["UPDATE workspaces SET branch='other'",
                      "UPDATE execution_processes SET id=randomblob(16)",
                      "UPDATE execution_processes SET status='running'",
                      "UPDATE turn_github_sync SET observation_state='failed'",
                      "UPDATE turn_github_sync SET writer_group=NULL",
                      "DELETE FROM turn_github_sync"]
        for statement in statements:
            with self.subTest(statement=statement):
                snapshot = self.database.read_bytes()
                self.update(statement)
                with self.assertRaises(checkout.Hold):
                    self.idle()
                self.database.write_bytes(snapshot)

    def process(self, state='S', group=1234):
        directory = self.proc / '888'
        directory.mkdir(exist_ok=True)
        (directory / 'stat').write_text(f'888 (name with ) spaces) {state} 1 {group} 0 0')

    def test_live_native_group_blocks_even_if_database_is_terminal(self):
        self.process()
        with self.assertRaisesRegex(checkout.Hold, 'still active'):
            self.idle()

    def test_zombie_and_unrelated_groups_do_not_claim_live_writers(self):
        self.process(state='Z')
        self.idle()
        self.process(group=5678)
        self.idle()

    def test_unreadable_process_evidence_fails_closed(self):
        self.process()
        with patch.object(Path, 'read_text', side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                self.idle()

    def test_missing_database_is_not_created(self):
        self.database.unlink()
        with self.assertRaisesRegex(checkout.Hold, 'database changed'):
            self.idle()
        self.assertFalse(self.database.exists())

    def test_redirected_repo_leaf_remains_blocked_and_intact(self):
        target = self.root / 'actual'
        target.mkdir()
        leaf = self.root / 'example-repo'
        leaf.symlink_to(target)
        with self.assertRaisesRegex(checkout.Hold, 'redirected; reconcile'):
            checkout.identity(leaf)
        self.assertEqual(leaf.readlink(), target)
        self.assertTrue(target.is_dir())

    def test_missing_directory_has_specific_reason(self):
        with self.assertRaisesRegex(checkout.Hold, 'missing; restore'):
            checkout.identity(self.root / 'absent')


class Aliases(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.pool = root / 'pool'
        self.pool.mkdir()
        serving = root / 'serving'
        serving.symlink_to(self.pool)
        self.workspace = dict(id=WID, name='Test', branch='vk/test', task_id=RID,
                              archived=False, worktree_deleted=False,
                              container_ref=str(self.pool / (WID[:4] + '-test')))
        self.physical = Path(self.workspace['container_ref'])
        self.physical.mkdir()
        canonical = root / 'canonical'
        self.admin = canonical / '.git/worktrees/current'
        self.admin.mkdir(parents=True)
        self.actual = self.pool / 'repository/current'
        self.actual.mkdir(parents=True)
        self.marker = self.actual / '.git'
        self.marker.write_text('gitdir: ' + str(self.admin) + '\n')
        (self.admin / 'gitdir').write_text(str(self.marker) + '\n')
        (self.admin / 'HEAD').write_text('ref: refs/heads/vk/test\n')
        self.leaf = self.physical / 'repo'
        self.leaf.symlink_to(self.actual)
        self.repos = [dict(id=RID, name='repo', path=str(canonical))]
        self.addCleanup(patch.stopall)
        patch.object(checkout, 'POOL', self.pool).start()
        patch.object(checkout, 'SERVING', serving).start()

    def test_registered_managed_alias_preserves_exact_owner(self):
        binding, _, _ = checkout.checkout(self.workspace, self.repos)
        self.assertEqual(binding[-1][2][0], 'alias')
        self.assertEqual(self.leaf.resolve(), self.actual)

    def test_wrong_branch_still_refused(self):
        (self.admin / 'HEAD').write_text('ref: refs/heads/other\n')
        with self.assertRaisesRegex(checkout.Hold, 'owner changed'):
            checkout.checkout(self.workspace, self.repos)

    def test_outside_pool_alias_refused(self):
        self.leaf.unlink()
        outside = self.pool.parent / 'outside'
        outside.mkdir()
        self.leaf.symlink_to(outside)
        with self.assertRaisesRegex(checkout.Hold, 'leaves the managed'):
            checkout.checkout(self.workspace, self.repos)

    def test_retargeting_alias_changes_snapshot(self):
        before = checkout.repository_directory(self.leaf)
        self.leaf.unlink()
        other = self.pool / 'repository/other'
        other.mkdir()
        self.leaf.symlink_to(other)
        self.assertNotEqual(checkout.repository_directory(self.leaf), before)

    def test_foreign_registration_refused(self):
        other = self.pool / 'foreign-gitdir'
        other.mkdir()
        self.marker.write_text('gitdir: ' + str(other) + '\n')
        with self.assertRaisesRegex(checkout.Hold, 'owner changed'):
            checkout.checkout(self.workspace, self.repos)

    def test_wrong_backlink_refused(self):
        other = self.actual / 'foreign-marker'
        other.write_text('not ours')
        (self.admin / 'gitdir').write_text(str(other) + '\n')
        with self.assertRaisesRegex(checkout.Hold, 'owner changed'):
            checkout.checkout(self.workspace, self.repos)


class Receipts(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        root.chmod(0o700)
        self.addCleanup(patch.stopall)
        patch.object(dispatch, 'JOURNAL', root / 'journal.sqlite').start()
        self.api = Mock(BASE='http://localhost', MAX_BYTES=4096)
        self.api.valid_uuid.side_effect = lambda v: str(uuid.UUID(v))
        self.api.result.side_effect = lambda v: v
        self.api.http_get.return_value = dict(success=True, data=dict(status='empty'))
        self.api.resolve_followup_config.return_value = dict(executor='CODEX', routing=dict(mode='shadow'))
        self.args = dict(session_id=SID, request_id=RID, prompt='Use no tools. Reply DOT_RECOVERY_OK.')
        self.draft = patch.object(dispatch, 'draft_snapshot', return_value=None).start()
        self.prepared = patch.object(dispatch.followup_checkout, 'prepared').start()
        self.post = patch.object(dispatch, 'post', return_value=dict(status='started', session_id=SID,
                                                                  request_id=RID, execution_id=EID)).start()

    def test_no_live_delivery_checks_even_when_vibe_queue_empty(self):
        for prompt in ('Dot connector delivery verification only. Reply with exactly TEST.',
                       '  DOT follow-up\n delivery VERIFICATION only. Reply with TEST.',
                       'Harmless delivery validation only. No tools.',
                       'Harmless delivery check only. Reply with TEST.',
                       'Transport recovery check only. Reply with TEST.',
                       '[verification] check'):
            with self.subTest(prompt=prompt), self.assertRaisesRegex(ValueError, 'isolated fixture'):
                dispatch.dispatch(self.api, dict(self.args, prompt=prompt))
        self.api.http_get.assert_not_called()
        self.prepared.assert_not_called()
        self.post.assert_not_called()
        self.assertFalse(dispatch.JOURNAL.exists())

    def test_probe_receipt_reconciliation_still_precedes_guard(self):
        prompt = 'Dot connector delivery verification only. Reply with exactly TEST.'
        with patch.object(dispatch, 'saved_receipt', return_value=dispatch.unknown(SID, RID)):
            result = dispatch.dispatch(self.api, dict(self.args, prompt=prompt))
        self.assertEqual(result['status'], 'unknown')
        self.api.http_get.assert_not_called()
        self.post.assert_not_called()

    def test_real_work_and_production_wake_are_not_probes(self):
        for prompt in ('Investigate the "Delivery check only" rejection.',
                       'Delivery check failed, please investigate.',
                       '[storage-response id] [Production queue] Check aif-production status id'):
            dispatch.reject_delivery_probe(prompt)

    def test_edit_during_preparation_prevents_submission(self):
        self.draft.side_effect = [dict(payload={'data': 'one'}), dict(payload={'data': 'two'})]
        with self.assertRaisesRegex(ValueError, 'draft changed'):
            dispatch.dispatch(self.api, self.args)
        self.post.assert_not_called()
        self.assertFalse(dispatch.JOURNAL.exists())

    def test_repeat_reads_same_receipt_with_one_post(self):
        first = dispatch.dispatch(self.api, self.args)
        second = dispatch.dispatch(self.api, self.args)
        self.assertEqual(first, second)
        self.post.assert_called_once()
        self.prepared.assert_called_once()

    def test_uncertain_delivery_never_retries_under_new_id(self):
        self.post.return_value = dispatch.unknown(SID, RID)
        first = dispatch.dispatch(self.api, self.args)
        changed = dict(self.args, request_id=str(uuid.uuid4()))
        self.assertEqual(dispatch.dispatch(self.api, changed), first)
        self.post.assert_called_once()

    def test_changed_prompt_cannot_reuse_request(self):
        dispatch.dispatch(self.api, self.args)
        with self.assertRaisesRegex(ValueError, 'different session or prompt'):
            dispatch.dispatch(self.api, dict(self.args, prompt='different'))
        self.post.assert_called_once()

    def test_preflight_refusal_never_reserves_or_posts(self):
        self.prepared.side_effect = checkout.Hold('Ownership changed')
        with self.assertRaises(checkout.Hold):
            dispatch.dispatch(self.api, self.args)
        self.post.assert_not_called()
        with dispatch.journal() as db:
            self.assertIsNone(db)


if __name__ == '__main__':
    unittest.main()
