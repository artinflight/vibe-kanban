"""Offline checks for the MCP error contract and native execution evidence."""
import io
import json
import unittest
from unittest.mock import Mock, patch
import urllib.error
import uuid

import issue_workflow as workflow

PID, RID, REPO, DOT, WID, IID, SID, EID = [str(uuid.UUID(int=i)) for i in range(1, 9)]
START = 'create_issue_and_start_workspace'
SCOPE = dict(project_id=PID, request_id=RID)
ARGS = dict(SCOPE, title='Dedicated', description='private', status_id='todo',
            name='Workspace', prompt='private', executor='CODEX',
            repositories=[dict(repo_id=REPO, branch='staging')])
CAPS = dict(version=1, atomic_reservation=True, conditional_relink=True, durable_launch_receipts=True)


def envelope(data):
    return dict(success=True, data=data)


def execution(**changes):
    return dict(dict(id=EID, status='running', run_reason='codingagent', dropped=False), **changes)


def row(**changes):
    return dict(dict(SCOPE, operation='start', phase='started', request_hash='a' * 64,
                     issue_id=IID, dot_user_id=DOT, workspace_id=WID, session_id=SID,
                     current_link=True, assignment_verified=True, link_revision=0,
                     chat_completed=True, execution_process_id=EID, executions=[execution()]), **changes)


class Contract(unittest.TestCase):
    def setUp(self):
        self.adapter = Mock()
        self.adapter.result = lambda data: {'content': [{'type': 'text', 'text': json.dumps(data)}]}
        self.api = Mock()
        self.api.authorize.return_value = 'owner'
        self.api.recommend_config.side_effect = lambda cfg: dict(cfg, routing={'mode': 'shadow'})
        self.api.close.side_effect = OSError('private')
        runtime = patch.object(workflow, 'Runtime', return_value=self.api)
        self.open = runtime.start()
        self.addCleanup(runtime.stop)

    def invoke(self, name=START, args=ARGS, failed=True):
        result = workflow.call(self.adapter, name, args)
        self.assertEqual(result['isError'], failed)
        data = json.loads(result['content'][0]['text'])
        if failed:
            self.assertEqual(data, result['structuredContent'])
        self.assertNotIn('private', json.dumps(result))
        return data

    def test_reject_invalid_input_before_opening_storage(self):
        for changes, field in [
            (dict(request_id='private'), 'request_id'),
            (dict(request_id=str(uuid.UUID(int=0))), 'request_id'),
            (dict(project_id='private'), 'project_id'),
            (dict(repositories=[dict(branch='main', repo_id='private')]), 'repositories[0].repo_id'),
            (dict(prompt=''), 'prompt'),
        ]:
            with self.subTest(field=field):
                error = self.invoke(args=dict(ARGS, **changes))
                self.assertEqual(error['field'], field)
                self.assertFalse(error['write_attempted'])
        self.open.assert_not_called()

    def test_authorization_and_capability_errors_cannot_write(self):
        self.api.authorize.side_effect = PermissionError('private')
        self.assertEqual(self.invoke()['stage'], 'authorization')
        self.api.authorize.side_effect = None
        self.api.get.return_value = envelope(dict(CAPS, version=2))
        self.assertEqual(self.invoke()['stage'], 'capabilities')
        self.api.post.assert_not_called()

    def test_uncertain_responses_redact_and_never_auto_retry(self):
        for code, body in [(409, b'private'), (400, b'[]'), (409, b' ' * 5000),
                           (500, b'{"success":false,"message":"Repository outside project"}'),
                           (409, b'{"success":false,"message":"private"}')]:
            with self.subTest(code=code):
                self.api.get.side_effect = [envelope(CAPS), envelope(None)]
                self.api.post.reset_mock()
                self.api.post.side_effect = urllib.error.HTTPError(
                    'http://private', code, 'private', {}, io.BytesIO(body))
                error = self.invoke()
                self.assertEqual(error['reason'], 'reservation_unknown')
                self.assertIn('get_issue_workflow_receipt', error['next_step'])
                self.api.post.assert_called_once()

    def test_receipt_absence_is_explicit_and_read_only(self):
        self.api.get.return_value = envelope(None)
        value = self.invoke('get_issue_workflow_receipt', SCOPE, failed=False)
        self.assertEqual(value['status'], 'no_reservation_observed')
        self.api.post.assert_not_called()

    def test_changed_chat_ack_cannot_launch(self):
        self.api.get.side_effect = [envelope(CAPS), envelope(None)]
        self.api.post.side_effect = [envelope(row(phase='reserved', chat_completed=False,
                                                 execution_process_id=None, executions=[])),
                                     envelope(row(session_id=RID))]
        self.api.chat_scope.return_value = dict(project_id=PID, issue_id=IID, workspace_id=WID, thread_id=RID)
        self.assertEqual(self.invoke()['stage'], 'chat_ready')
        self.assertEqual(self.api.post.call_count, 2)

    def test_false_positive_launch_receipts(self):
        for change in [dict(phase='launching'), dict(phase='settled'), dict(assignment_verified=False),
                       dict(current_link=False), dict(chat_completed=False), dict(executions=[]),
                       dict(executions=[execution(dropped=True)]), dict(executions=[execution(id=RID)]),
                       dict(executions=[execution(run_reason='setupscript')]),
                       dict(executions=[execution(status='failed')]), dict(executions=[execution(status='killed')])]:
            with self.subTest(change=change):
                outcome = workflow.verify_agent(self.api, row(**change))
                self.assertNotEqual(outcome['status'], 'started')
                self.assertIsNone(outcome['agent_started'])
        self.api.get.assert_not_called()

    def test_read_requires_exact_native_turn_and_never_returns_private_binding(self):
        session = dict(id=SID, workspace_id=WID, executor='CODEX')
        target = dict(session_id=SID, execution_id=EID, status='ready',
                      thread_id='private', turn_id='private')
        for change in [dict(status='not_ready'), dict(turn_id=''), dict(thread_id=None),
                       dict(execution_id=RID), dict(session_id=RID), {}]:
            self.api.get.side_effect = [envelope(row()), envelope(session), envelope(dict(target, **change))]
            value = self.invoke('get_issue_workflow_receipt', SCOPE, failed=False)
            self.assertEqual(value['agent_started'] is True, not change)
        self.api.post.assert_not_called()

    def test_completed_agent_requires_successful_exit_and_exact_session(self):
        session = dict(id=SID, workspace_id=WID, executor='CODEX')
        process = execution(status='completed', session_id=SID, exit_code=0)
        for change in [dict(session_id=RID), dict(exit_code=1), dict(dropped=True), {}]:
            self.api.get.side_effect = [envelope(session), envelope(dict(process, **change))]
            result = workflow.verify_agent(self.api, row(executions=[execution(status='completed')]))
            self.assertEqual(result['agent_started'] is True, not change)

    def test_success_preserves_recommend_and_tolerates_optional_delivery_failure(self):
        self.api.get.side_effect = [envelope(CAPS), envelope(None),
                                    envelope(dict(id=SID, workspace_id=WID, executor='CODEX')),
                                    envelope(dict(session_id=SID, execution_id=EID, status='ready',
                                                  thread_id='private', turn_id='private'))]
        reserved = row(phase='reserved', execution_process_id=None, executions=[])
        self.api.post.side_effect = [envelope(dict(reserved, chat_completed=False)), envelope(reserved), envelope(row())]
        self.api.chat_scope.return_value = dict(project_id=PID, issue_id=IID, workspace_id=WID, thread_id=RID)
        self.api.note.side_effect = RuntimeError('private')
        self.api.notifications.side_effect = TimeoutError('private')
        settings = dict(model_id='selected', reasoning_id='high', variant='chosen')
        outcome = self.invoke(args=dict(ARGS, **settings), failed=False)
        self.assertTrue(outcome['agent_started'])
        self.assertEqual(outcome['notifications']['delivery'], 'not_confirmed')
        config = self.api.post.call_args.args[1]['start']['executor_config']
        self.assertEqual(config, dict(settings, executor='CODEX', routing=dict(mode='shadow')))


    def test_capacity_is_a_successful_receipt_not_an_execution(self):
        reserved = row(phase='reserved', execution_process_id=None, executions=[])
        queued = dict(reserved, phase='launching', launch=dict(
            state='capacity', detail='Workspace created. Waiting for execution capacity (8/8).'))
        self.api.get.side_effect = [envelope(CAPS), envelope(None)]
        self.api.post.side_effect = [envelope(reserved), envelope(queued)]
        self.api.chat_scope.return_value = dict(project_id=PID, issue_id=IID, workspace_id=WID, thread_id=RID)
        self.api.notifications.return_value = {}
        outcome = self.invoke(failed=False)
        self.assertEqual(outcome['status'], 'waiting_for_capacity')
        self.assertFalse(outcome['agent_started'])
        self.assertIn('8/8', outcome['message'])
        self.api.note.assert_not_called()

    def test_poll_is_read_only_for_all_delivery_states(self):
        for state, expected in [('pending', 'launch_pending'), ('capacity', 'waiting_for_capacity'),
                                ('retrying', 'launch_pending'), ('review', 'operator_required'),
                                ('failed', 'launch_failed'), ('setup', 'preparing'),
                                ('dispatching', 'launch_unknown'), ('cancelled', 'launch_cancelled')]:
            self.api.get.return_value = envelope(row(phase='launching', executions=[],
                execution_process_id=None, launch=dict(state=state, detail='Check the queue.')))
            result = self.invoke('get_issue_workflow_receipt', SCOPE, failed=False)
            self.assertEqual(result['status'], expected)
            self.assertFalse(result['agent_started'])
        self.api.post.assert_not_called()

    def test_manual_execution_does_not_prove_original_delivery(self):
        for launch in [None, dict(state='capacity', detail='Waiting')]:
            result = workflow.verify_agent(self.api, row(phase='launching', launch=launch,
                execution_process_id=None, executions=[execution(status='completed')]))
            self.assertEqual(result['status'], 'operator_required')
            self.assertIsNone(result['agent_started'])
            self.api.post.assert_not_called()
