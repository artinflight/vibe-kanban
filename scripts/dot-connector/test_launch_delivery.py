"""All inputs, queue rows, caller grants and POST effects are synthetic."""
from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch
import uuid

import issue_workflow as workflow
import launch_delivery as delivery
from test_issue_workflow import ARGS, CAPS, IID, PID, REPO, RID, SID, START, WID, envelope, execution, row


class LegacyDelivery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / 'green'
        self.wid, self.sid, iid, pid, repo = [uuid.UUID(k).bytes for k in (WID, SID, IID, PID, REPO)]
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executescript("""
              CREATE TABLE workspaces(id,task_id,branch,archived,worktree_deleted);
              CREATE TABLE tasks(id,project_id,status,updated_at);
              CREATE TABLE sessions(id,workspace_id,agent_working_dir,executor);
              CREATE TABLE execution_processes(session_id);
              CREATE TABLE turn_github_sync_incoming(workspace_id);
              CREATE TABLE turn_github_sync_user_queue(workspace_id,state,data);
              CREATE TABLE workspace_repos(workspace_id,repo_id,target_branch);
            """)
            db.execute("INSERT INTO workspaces VALUES(?,?,'vk/test',0,0)", (self.wid, iid))
            db.execute("INSERT INTO tasks VALUES(?,?,'todo',1)", (iid, pid))
            db.execute("INSERT INTO sessions VALUES(?,?,'repository','CODEX')", (self.sid, self.wid))
            db.execute("INSERT INTO workspace_repos VALUES(?,?,'staging')", (self.wid, repo))
        self.row = row(phase='reserved', executions=[], execution_process_id=None)
        self.api = Mock()
        self.api.authorize.return_value = 'owner'
        self.api.chat_scope.return_value = dict(thread_id=RID, project_id=PID, workspace_id=WID, issue_id=IID)
        self.api.recommend_config.side_effect = lambda cfg: dict(cfg, routing={'mode': 'shadow'})
        self.api.notifications.return_value = {}
        self.api.get.side_effect = self.read
        self.api.post.side_effect = self.post
        self.adapter = Mock()
        self.adapter.result = lambda value: {'content': [{'text': json.dumps(value)}]}
        runtime = patch.object(workflow, 'Runtime', return_value=self.api)
        runtime.start()
        self.addCleanup(runtime.stop)
        full = patch.object(delivery, 'capacity_full', return_value=True)
        self.full = full.start()
        self.addCleanup(full.stop)
        self.sent = []
        self.restart()

    def restart(self):
        self.service = delivery.Delivery(workflow, self.adapter, self.journal, self.db, 8)
        self.adapter.launch_delivery = self.service

    @contextmanager
    def journal(self, write=False):
        with closing(sqlite3.connect(self.root / 'receipts')) as db, db:
            if write:
                db.execute('BEGIN IMMEDIATE')
            yield db

    def read(self, path):
        if path.endswith('capabilities'):
            return envelope(CAPS)
        if path.endswith('/queue'):
            return envelope({'status': 'empty'})
        self.assertEqual(path, '/api/issue-workflows/' + RID + '?project_id=' + PID)
        return envelope(self.row)

    def post(self, path, payload):
        if path == '/api/issue-workflows':
            self.reservation = payload
            return envelope(self.row)
        self.assertEqual(path, '/api/issue-workflows/' + RID + '/launch')
        self.sent.append(payload)
        return envelope(row())

    def submit(self):
        result = workflow.call(self.adapter, START, dict(ARGS, variant='chosen', model_id='selected',
                                                         reasoning_id='high'))
        self.assertNotIn('private', json.dumps(result))
        return json.loads(result['content'][0]['text'])

    def receipt(self):
        result = workflow.call(self.adapter, 'get_issue_workflow_receipt', dict(project_id=PID, request_id=RID))
        self.assertNotIn('private', json.dumps(result))
        return json.loads(result['content'][0]['text'])

    def test_capacity_restart_and_exactly_one_original_post(self):
        self.assertEqual(self.submit()['status'], 'waiting_for_capacity')
        self.assertEqual(self.submit()['status'], 'waiting_for_capacity')
        self.restart()
        self.assertEqual(self.receipt()['status'], 'waiting_for_capacity')
        self.assertFalse(self.sent)
        self.full.return_value = False
        self.service.recover()
        self.restart()
        self.service.recover()
        self.assertEqual(self.sent, [self.reservation])
        self.assertEqual(self.sent[0]['start']['executor_config'], dict(
            executor='CODEX', variant='chosen', model_id='selected', reasoning_id='high', routing={'mode': 'shadow'}))
        self.assertIsNone(self.service.get(RID)['payload'])

    def test_manual_input_blocks_automatic_and_explicit_retries(self):
        self.submit()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('INSERT INTO turn_github_sync_incoming VALUES(?)', (self.wid,))
        self.full.return_value = False
        self.service.recover()
        self.assertEqual(self.submit()['status'], 'operator_required')
        self.assertFalse(self.sent)

    def test_manual_execution_or_changed_owner_prevents_dispatch(self):
        self.submit()
        self.row['executions'] = [execution()]
        self.full.return_value = False
        self.service.recover()
        self.assertEqual(self.receipt()['reason'], 'changed')
        self.assertFalse(self.sent)

    def test_owner_revoked_before_capacity_opens(self):
        self.submit()
        self.api.authorize.return_value = 'someone else'
        self.full.return_value = False
        self.service.recover()
        self.assertFalse(self.sent)
        self.assertEqual(self.service.get(RID)['state'], 'changed')

    def test_original_receipt_alone_never_enrolls_history(self):
        self.full.return_value = False
        self.assertEqual(self.receipt()['status'], 'reserved')
        self.row.update(phase='launching', executions=[execution()])
        self.assertEqual(self.receipt()['status'], 'operator_required')
        self.service.recover()
        self.assertFalse(self.sent)
        self.assertIsNone(self.service.get(RID))

    def test_native_queue_has_priority(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO turn_github_sync_user_queue VALUES(1,'queued',?)",
                       (json.dumps({'wait_for_capacity': True}),))
        self.full.return_value = False
        self.assertEqual(self.submit()['status'], 'waiting_for_capacity')
        self.assertFalse(self.sent)

    def test_uncertain_post_never_retried(self):
        self.submit()
        self.full.return_value = False
        self.api.post.side_effect = TimeoutError('private')
        self.api.post.reset_mock()
        self.service.recover()
        self.restart()
        self.service.recover()
        self.api.post.assert_called_once()
        self.assertEqual(self.receipt()['reason'], 'uncertain')
        self.api.post.side_effect = self.post
        self.assertEqual(self.submit()['status'], 'operator_required')
        self.assertFalse(self.sent)

    def test_stale_or_crashed_delivery_never_replayed(self):
        self.submit()
        with self.journal(write=True) as db:
            db.execute('UPDATE workspace_deliveries SET checked=0')
        self.full.return_value = False
        self.service.recover()
        self.assertEqual(self.receipt()['reason'], 'stale')
        self.assertFalse(self.sent)

    def test_recover_from_transient_failure_before_post(self):
        self.full.side_effect = TimeoutError()
        self.assertEqual(self.submit()['reason'], 'observation')
        self.full.side_effect = None
        self.full.return_value = False
        self.service.recover()
        self.assertEqual(self.sent, [self.reservation])

    def test_native_receipts_go_direct_to_backend(self):
        self.row['launch'] = None
        self.submit()
        self.assertEqual(self.sent, [self.reservation])
        self.assertIsNone(self.service.get(RID))

    def test_crash_after_connector_claim_cannot_reissue(self):
        self.submit()
        self.assertTrue(self.service.transition(RID, 'sending'))
        self.restart()
        self.full.return_value = False
        self.assertEqual(self.submit()['reason'], 'sending')
        self.service.recover()
        self.assertFalse(self.sent)

    def test_http_failure_keeps_code_without_body(self):
        self.submit()
        self.full.return_value = False
        self.api.post.side_effect = delivery.urllib.error.HTTPError('http://private', 409, 'private', {}, None)
        self.service.recover()
        self.assertEqual(self.receipt()['http_status'], 409)
        self.assertEqual(self.receipt()['status'], 'operator_required')
        self.assertIsNotNone(self.service.get(RID)['payload'])

    def test_capacity_denial_during_dispatch_requires_review(self):
        self.submit()
        self.full.return_value = False
        self.api.post.side_effect = None
        self.api.post.return_value = envelope(dict(self.row, phase='launching'))
        self.api.post.reset_mock()
        self.service.recover()
        self.restart()
        self.service.recover()
        self.api.post.assert_called_once()
        self.assertEqual(self.receipt()['reason'], 'uncertain')

    def test_change_to_saved_repository_blocks_recovery(self):
        self.submit()
        self.full.return_value = False
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE workspace_repos SET target_branch='other'")
        self.service.recover()
        self.assertEqual(self.receipt()['reason'], 'changed')
        self.assertFalse(self.sent)

    def test_legacy_setup_is_not_an_agent_receipt(self):
        for state, expected in [('running', 'preparing'), ('failed', 'launch_failed'),
                                ('completed', 'operator_required')]:
            self.row = row(executions=[execution(run_reason='setupscript', status=state)])
            self.assertEqual(self.receipt()['status'], expected)
            self.assertIsNone(self.receipt()['agent_started'])
