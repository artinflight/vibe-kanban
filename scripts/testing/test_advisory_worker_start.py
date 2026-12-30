"""Offline checks. Fake transport exercises the staged and installed atomic workflow clients.

No provider calls, native threads, production writes or security mutations.
"""
from copy import deepcopy
import importlib.util
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
SOURCE = Path(__file__).resolve().parents[1] / 'advisory_worker_start.py'
spec = importlib.util.spec_from_file_location('advisory_worker_start', SOURCE)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

ID = '11111111-1111-4111-8111-111111111111'
OTHER = '22222222-2222-4222-8222-222222222222'


def fixture():
    now = int(time.time())
    config = dict(executor='CODEX', variant='OWNER', model_id='gpt-6.1-sol', reasoning_id='medium',
                  permission_policy='SUPERVISED', agent_id=None,
                  routing=dict(mode='shadow', floor='workhorse', denied_models=['gpt-6-astra'], allow_escalation=False))
    request = dict(executor_config=config, args=dict(request_id=ID, project_id=OTHER,
                   title='Bounded authorized work', description='Scope retained', status_id='todo',
                   name='Worker', prompt='Work only on the authorized repository.',
                   repositories=[dict(repo_id=ID, branch='owner-branch')]))
    evidence = dict(pid='42', backend_sha=m.BACKEND_SHA, codex_home='/native-home', launcher='official-native',
                    profiles={'executors': {'CODEX': {'OWNER': {'CODEX': {
                        'sandbox': 'workspace-write', 'ask_for_approval': 'on-request',
                        'append_prompt': 'Existing restrictions unchanged'}}}}},
                    catalogs=[[dict(id='gpt-6.1-sol', floor='workhorse', released=True, efforts=['medium'])]],
                    availability=dict(version=1, observed_at=now, runtime='native', codex_home='/native-home',
                                      launcher='official-native', account_fingerprint='fixture-account', models=[
                                          dict(id='gpt-6.1-sol', discovered=True, verified_at=now-100000,
                                               verified_efforts=['medium'], supported_efforts=['medium'])]))
    return request, evidence, now


class Guards(unittest.TestCase):
    def test_bundled_catalog_matches_reviewed_worker_contract(self):
        catalog = SOURCE.parents[1] / 'crates/executors/src/routing_models.json'
        self.assertEqual(m.hashlib.sha256(catalog.read_bytes()).hexdigest(), m.BUILTIN_SHA)

    def test_writable_and_readonly_preserve_full_config_with_stronger_advice(self):
        for sandbox in ('workspace-write', 'read-only', 'danger-full-access'):
            with self.subTest(sandbox=sandbox):
                req, ev, now = fixture()
                ev['profiles']['executors']['CODEX']['OWNER']['CODEX']['sandbox'] = sandbox
                ev['advisory_recommendation'] = {'model': 'gpt-6-astra', 'reason': 'protected work'}
                before = deepcopy((req, ev))
                args, config, pin = m.prepare(req, ev, now)
                self.assertEqual(config, req['executor_config'])
                self.assertEqual(args['model_id'], 'gpt-6.1-sol')
                self.assertEqual(args['reasoning_id'], 'medium')
                self.assertEqual((req, ev), before)
                self.assertEqual(len(pin), 64)

    def test_no_recommendation_or_rejected_module_is_not_a_veto(self):
        req, ev, now = fixture()
        ev['advisory_recommendation'] = None
        ev['module_warning'] = 'update_rejected'
        self.assertEqual(m.prepare(req, ev, now)[1], req['executor_config'])

    def test_real_restrictions_block(self):
        mutations = {
            'owner_exclusion': lambda r,e: r['executor_config']['routing']['denied_models'].append('gpt-6.1-sol'),
            'owner_floor': lambda r,e: r['executor_config']['routing'].update(floor='frontier'),
            'auto': lambda r,e: r['executor_config']['routing'].update(mode='auto'),
            'stale': lambda r,e: e['availability'].update(observed_at=0),
            'future': lambda r,e: e['availability'].update(observed_at=int(time.time())+1000),
            'account': lambda r,e: e['availability'].update(account_fingerprint=''),
            'launcher': lambda r,e: e['availability'].update(launcher='other'),
            'home': lambda r,e: e['availability'].update(codex_home='/other'),
            'effort': lambda r,e: e['availability']['models'][0].update(verified_efforts=[]),
            'release': lambda r,e: e['catalogs'][0][0].update(released=False),
            'profile': lambda r,e: e['profiles']['executors']['CODEX'].clear(),
            'provider_override': lambda r,e: e['profiles']['executors']['CODEX']['OWNER']['CODEX'].update(model_provider='other'),
            'conflict': lambda r,e: r['args'].update(model_id='gpt-6-astra'),
        }
        for name, mutate in mutations.items():
            with self.subTest(name=name):
                req, ev, now = fixture()
                mutate(req, ev)
                with self.assertRaises(m.Blocked):
                    m.prepare(req, ev, now)

    def test_native_supported_owner_effort_does_not_require_paid_per_effort_trial(self):
        req, ev, now = fixture()
        req['executor_config']['reasoning_id'] = 'high'
        ev['catalogs'][0][0]['efforts'].append('high')
        ev['availability']['models'][0]['supported_efforts'].append('high')
        self.assertEqual(m.prepare(req, ev, now)[1]['reasoning_id'], 'high')
        ev['availability']['models'][0]['supported_efforts'].remove('high')
        with self.assertRaises(m.Blocked):
            m.prepare(req, ev, now)

    def test_staged_connector_passes_exact_binding_but_changed_bytes_fail(self):
        from types import SimpleNamespace
        client = (SOURCE.parent / 'dot-connector' / 'issue_workflow.py').read_bytes()
        env = b'VK_APPROVAL_PRINCIPAL=fixture-owner\0'
        with patch.object(m.subprocess, 'check_output', return_value='42'), \
                patch.object(m.Path, 'stat', return_value=SimpleNamespace(st_uid=m.os.getuid())), \
                patch.object(m.Path, 'read_bytes', side_effect=[env, client, env, client + b' ']), \
                patch.dict(m.os.environ, {}, clear=True):
            m.bind_existing_connector()
            with self.assertRaisesRegex(m.Blocked, 'workflow_client_changed_review_contract'):
                m.bind_existing_connector()

    def test_existing_connector_binding_does_not_copy_credentials_or_replace_identity(self):
        from types import SimpleNamespace
        env = b'VK_APPROVAL_PRINCIPAL=fixture-owner\0SECRET_TOKEN=must-not-copy\0VK_SIDECHAT_STATE=/existing/state\0'
        def read(path):
            return env if str(path).endswith('/environ') else b'workflow'
        with patch.object(m.subprocess, 'check_output', return_value='42\n'), \
                patch.object(m.Path, 'stat', return_value=SimpleNamespace(st_uid=m.os.getuid())), \
                patch.object(m.Path, 'read_bytes', read), \
                patch.object(m, 'WORKFLOW_SHA', m.hashlib.sha256(b'workflow').hexdigest()), \
                patch.dict(m.os.environ, {}, clear=True):
            m.bind_existing_connector()
            self.assertEqual(dict(m.os.environ), {'VK_APPROVAL_PRINCIPAL': 'fixture-owner', 'VK_SIDECHAT_STATE': '/existing/state'})
            m.os.environ['VK_APPROVAL_PRINCIPAL'] = 'different-owner'
            with self.assertRaisesRegex(m.Blocked, 'identity_or_state_conflict'):
                m.bind_existing_connector()
            self.assertEqual(m.os.environ['VK_APPROVAL_PRINCIPAL'], 'different-owner')

    def test_full_config_injected_without_permission_or_policy_defaults(self):
        req, ev, _ = fixture()
        wrapper = m.PreservedConfig(object(), req, lambda: ev)
        minimal = {k: wrapper.args[k] for k in ('executor', 'variant', 'model_id', 'reasoning_id')}
        self.assertEqual(wrapper.recommend_config(minimal), req['executor_config'])
        minimal['model_id'] = 'gpt-6-astra'
        with self.assertRaises(m.Blocked):
            wrapper.recommend_config(minimal)

    def test_unreviewed_backend_stops_before_metadata_or_api_reads(self):
        from io import BytesIO
        from unittest.mock import Mock
        api = Mock()
        with patch.object(m.subprocess, 'check_output', return_value='42\n'), \
                patch('builtins.open', return_value=BytesIO(b'unreviewed binary')), \
                patch.object(m.Path, 'read_bytes') as metadata:
            with self.assertRaisesRegex(m.Blocked, 'backend_changed_review_ordinary_worker_contract'):
                m.live_evidence(api)
        metadata.assert_not_called()
        api.http_get.assert_not_called()

    def test_reviewed_backend_reaches_normal_metadata_validation(self):
        from io import BytesIO
        from unittest.mock import Mock
        api = Mock()
        binary = b'reviewed fixture'
        with patch.object(m.subprocess, 'check_output', return_value='42\n'), \
                patch('builtins.open', return_value=BytesIO(binary)), \
                patch.object(m, 'BACKEND_SHA', m.hashlib.sha256(binary).hexdigest()), \
                patch.object(m.Path, 'read_bytes', side_effect=m.Blocked('fixture_metadata_boundary')) as metadata:
            with self.assertRaisesRegex(m.Blocked, 'fixture_metadata_boundary'):
                m.live_evidence(api)
        metadata.assert_called_once()
        api.http_get.assert_not_called()

    def test_runtime_change_after_prepare_stops_before_any_write(self):
        for key, value in (('pid', '43'), ('backend_sha', 'unreviewed')):
            with self.subTest(changed=key):
                req, ev, _ = fixture()
                api = Transport()
                wrapper = m.PreservedConfig(api, req, lambda: ev)
                ev[key] = value
                with self.assertRaisesRegex(m.Blocked, 'profile_or_runtime_changed_before_write'):
                    wrapper.post('/api/issue-workflows', {'start': {'executor_config': req['executor_config']}})
                self.assertEqual(api.writes, [])

    def test_changed_permissions_stop_before_mutation(self):
        req, ev, _ = fixture()
        api = Transport()
        wrapper = m.PreservedConfig(api, req, lambda: ev)
        ev['profiles']['executors']['CODEX']['OWNER']['CODEX']['sandbox'] = 'danger-full-access'
        with self.assertRaisesRegex(m.Blocked, 'changed_before_write'):
            wrapper.post('/api/issue-workflows', {'start': {'executor_config': req['executor_config']}})
        self.assertEqual(api.writes, [])

    def test_config_cannot_be_dropped_before_reserve_or_launch(self):
        req, ev, _ = fixture()
        api = Transport()
        wrapper = m.PreservedConfig(api, req, lambda: ev)
        for path in ('/api/issue-workflows', '/api/issue-workflows/'+ID+'/launch'):
            with self.assertRaises(m.Blocked):
                wrapper.post(path, {'start': {'executor_config': {}}})
        self.assertEqual(api.writes, [])


class NativeDiscovery(unittest.TestCase):
    def catalog(self, method, params):
        self.methods.append(method)
        if method == 'initialize':
            return {'userAgent': 'fixture-native/0.166.0'}
        if method == 'account/read':
            return {'account': {'type': 'chatgpt', 'email': 'fixture@example.invalid'}}
        return {'data': [{'id': 'gpt-6.2-sol', 'supportedReasoningEfforts': [{'reasoningEffort': 'high'}]}], 'nextCursor': None}

    def evidence(self):
        self.methods = []
        req, ev, now = fixture()
        req['executor_config'].update(model_id='gpt-6.2-sol', reasoning_id='high')
        req['executor_config']['routing']['floor'] = 'assessed'
        ev['availability'] = m.native_catalog(self.catalog, ev['codex_home'], ev['launcher'])
        return req, ev, now

    def test_fresh_native_selected_new_model_does_not_need_advisory_catalog(self):
        req, ev, now = self.evidence()
        before = deepcopy(req)
        self.assertEqual(m.prepare(req, ev, now)[1], req['executor_config'])
        self.assertEqual(req, before)
        self.assertEqual(self.methods, ['initialize', 'account/read', 'model/list'])
        self.assertNotIn('fixture@example.invalid', str(ev))

    def test_native_discovery_does_not_override_real_restrictions(self):
        changes = {
            'unknown_model': lambda r,e: e['availability'].update(models=[]),
            'unsupported_effort': lambda r,e: r['executor_config'].update(reasoning_id='ultra'),
            'explicit_floor': lambda r,e: r['executor_config']['routing'].update(floor='workhorse'),
            'excluded': lambda r,e: r['executor_config']['routing']['denied_models'].append('gpt-6.2-sol'),
            'stale': lambda r,e: e['availability'].update(observed_at=int(time.time())-31),
            'future': lambda r,e: e['availability'].update(observed_at=int(time.time())+10),
            'wrong_home': lambda r,e: e['availability'].update(codex_home='/other'),
            'wrong_launcher': lambda r,e: e['availability'].update(launcher='other'),
            'no_account': lambda r,e: e['availability'].update(account_fingerprint=''),
        }
        for name, change in changes.items():
            with self.subTest(name=name):
                req, ev, now = self.evidence()
                change(req, ev)
                with self.assertRaises(m.Blocked):
                    m.prepare(req, ev, now)

    def test_api_account_or_missing_subscription_never_qualifies(self):
        for account in (None, {'type': 'apiKey'}, {'type': 'chatgpt'}):
            self.methods = []
            def rpc(method, params):
                return {'account': account} if method == 'account/read' else self.catalog(method, params)
            with self.assertRaisesRegex(m.Blocked, 'subscription_identity_unavailable'):
                m.native_catalog(rpc, '/native-home', 'official-native')
            self.assertNotIn('model/list', self.methods)

    def test_duplicate_models_and_repeated_cursor_fail_closed(self):
        for duplicate in (True, False):
            self.methods = []
            def rpc(method, params):
                result = self.catalog(method, params)
                if method == 'model/list':
                    result['nextCursor'] = 'again'
                    if not duplicate:
                        result['data'] = []
                return result
            with self.assertRaisesRegex(m.Blocked, 'native_catalog_(conflict|cursor_repeated)'):
                m.native_catalog(rpc, '/native-home', 'official-native')

    def test_actual_metadata_pipe_sends_no_thread_or_turn_and_closes(self):
        import json
        import tempfile
        from shlex import quote
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'fixture.py'
            methods = Path(directory) / 'methods.json'
            script.write_text("""import json,sys
methods=[]
for line in sys.stdin:
 r=json.loads(line); m=r['method']; methods.append(m)
 if m=='initialize': result={'userAgent':'fixture-native'}
 elif m=='account/read': result={'account':{'type':'chatgpt','email':'fixture@example.invalid'}}
 elif m=='model/list': result={'data':[{'id':'gpt-6.2-sol','supportedReasoningEfforts':[{'reasoningEffort':'high'}]}]}
 else: raise RuntimeError('inference forbidden')
 print(json.dumps({'id':r['id'],'result':result}),flush=True)
open(sys.argv[1],'w').write(json.dumps(methods))
""")
            command = ' '.join(map(quote, (sys.executable, str(script), str(methods))))
            evidence = m.discover_native({'codex_home': directory, 'launcher': command})
            self.assertEqual(evidence['models'][0]['id'], 'gpt-6.2-sol')
            self.assertEqual(json.loads(methods.read_text()), ['initialize','account/read','model/list'])

    def test_closed_native_process_is_a_hold(self):
        from shlex import quote
        command = quote(sys.executable) + " -c 'import sys; sys.stdin.readline()'"
        with self.assertRaisesRegex(m.Blocked, 'native_catalog_process_closed'):
            m.discover_native({'codex_home': '/unused-fixture', 'launcher': command})


class Transport:
    def __init__(self):
        self.writes, self.launch_count, self.saved, self.failure = [], 0, None, None
        self.value = dict(project_id=OTHER, request_id=ID, issue_id=ID, dot_user_id=ID,
                          operation='start', phase='reserved', request_hash='a'*64,
                          current_link=True, assignment_verified=True, chat_completed=False,
                          workspace_id=ID, session_id=ID, link_revision=0, executions=[])

    def authorize(self, project):
        if self.failure == 'permission':
            raise m.Blocked('permission_denied')
        return ID

    def get(self, path):
        if path == '/api/sessions/'+ID:
            return dict(success=True, data=dict(id=ID, executor='CODEX', workspace_id=ID))
        if path == '/api/sessions/'+ID+'/steer/target?execution_id='+OTHER:
            return dict(success=True, data=dict(session_id=ID, execution_id=ID if self.failure == 'mismatch' else OTHER,
                        thread_id='fixture', turn_id='fixture', status='ready'))
        data = dict(version=1, atomic_reservation=True, conditional_relink=True, durable_launch_receipts=True) if path.endswith('/capabilities') else (deepcopy(self.value) if self.saved else None)
        return dict(success=True, data=data)

    def post(self, path, payload):
        self.writes.append((path, deepcopy(payload)))
        if path == '/api/issue-workflows':
            if self.saved is not None and self.saved != payload:
                raise m.Blocked('request_identity_changed')
            self.saved = deepcopy(payload)
        elif path.endswith('/chat-ready'):
            self.value['chat_completed'] = True
        elif path.endswith('/launch') and self.value['phase'] == 'reserved':
            if self.failure in ('capacity', 'spending', 'ownership'):
                raise m.Blocked(self.failure)
            self.value['phase'] = 'launching'
            self.launch_count += 1
            if self.failure == 'queued':
                self.value['launch'] = dict(state='capacity', attempts=0, detail='Waiting for capacity')
                return dict(success=True, data=deepcopy(self.value))
            if self.failure == 'uncertain':
                raise OSError('timeout')
            self.value.update(phase='started', execution_process_id=OTHER,
                              executions=[dict(id=OTHER, status='running', run_reason='codingagent', dropped=False)])
        return dict(success=True, data=deepcopy(self.value))

    def chat_scope(self, owner, value, read):
        return dict(project_id=OTHER, issue_id=ID, workspace_id=ID, thread_id=ID)

    def note(self, args, value):
        return value

    def notifications(self, chat):
        return {'status': 'unchanged'}


class StagedWorkflow(unittest.TestCase):
    client = SOURCE.parent / 'dot-connector' / 'issue_workflow.py'
    queued_status = 'waiting_for_capacity'
    queued_started = False
    uncertain_status = 'operator_required'

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location('actual_issue_workflow', cls.client)
        cls.code = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.code)

    def run_request(self, api, request, evidence):
        wrapper = m.PreservedConfig(api, request, lambda: evidence)
        return self.code.Workflow(wrapper).call('create_issue_and_start_workspace', wrapper.args)

    def test_actual_workflow_preserves_complete_writable_and_readonly_payload(self):
        for sandbox in ('workspace-write', 'read-only'):
            req, ev, _ = fixture()
            ev['profiles']['executors']['CODEX']['OWNER']['CODEX']['sandbox'] = sandbox
            api = Transport()
            value = self.run_request(api, req, ev)
            self.assertEqual(value['status'], 'started')
            self.assertEqual(api.launch_count, 1)
            for path, payload in api.writes:
                if 'start' in payload:
                    self.assertEqual(payload['start']['executor_config'], req['executor_config'])
                    self.assertEqual(payload['start']['repositories'], [{'repo_id': ID, 'target_branch': 'owner-branch'}])

    def test_new_native_model_preserves_config_and_duplicate_claim(self):
        req, ev, _ = NativeDiscovery().evidence()
        original = deepcopy(req)
        api = Transport()
        self.assertEqual(self.run_request(api, req, ev)['status'], 'started')
        self.run_request(api, req, ev)
        self.assertEqual(api.launch_count, 1)
        self.assertEqual(req, original)
        for _, payload in api.writes:
            if 'start' in payload:
                self.assertEqual(payload['start']['executor_config'], original['executor_config'])

    def test_queued_launch_remains_unconfirmed_and_has_one_claim(self):
        req, ev, _ = fixture()
        api = Transport()
        api.failure = 'queued'
        for _ in range(2):
            value = self.run_request(api, req, ev)
            self.assertEqual(value['status'], self.queued_status)
            self.assertIs(value['agent_started'], self.queued_started)
        self.assertEqual(api.launch_count, 1)

    def test_completed_worker_requires_exact_process_and_zero_exit_without_resubmission(self):
        req, ev, _ = fixture()
        api = Transport()
        self.run_request(api, req, ev)
        api.value['executions'][0]['status'] = 'completed'
        api.value['launch'] = dict(state='started', execution_id=OTHER, attempts=1)
        expected = dict(id=OTHER, session_id=ID, run_reason='codingagent',
                        dropped=False, status='completed', exit_code=0)
        original, writes = api.get, deepcopy(api.writes)
        for change in ({}, dict(exit_code=1), dict(exit_code=False), dict(id=ID),
                       dict(session_id=OTHER), dict(dropped=True), dict(run_reason='setupscript')):
            with self.subTest(change=change):
                def read(path):
                    if path == '/api/execution-processes/' + OTHER:
                        return dict(success=True, data=dict(expected, **change))
                    return original(path)
                api.get = read
                result = self.code.verify_agent(api, deepcopy(api.value))
                self.assertIs(result.get('agent_started'), None if change else True)
                self.assertEqual(result.get('evidence') == 'completed_coding_agent', not change)
                self.assertEqual(api.writes, writes)
                self.assertEqual(api.launch_count, 1)

    def test_mismatched_execution_is_not_success(self):
        req, ev, _ = fixture()
        api = Transport()
        api.failure = 'mismatch'
        self.assertEqual(self.run_request(api, req, ev)['status'], 'launch_unknown')
        self.assertEqual(api.launch_count, 1)

    def test_repeat_uses_same_native_receipt_without_duplicate_start(self):
        req, ev, _ = fixture()
        api = Transport()
        self.run_request(api, req, ev)
        self.run_request(api, req, ev)
        self.assertEqual(api.launch_count, 1)

    def test_uncertain_native_result_is_not_blindly_relaunched(self):
        req, ev, _ = fixture()
        api = Transport()
        api.failure = 'uncertain'
        with self.assertRaises(OSError):
            self.run_request(api, req, ev)
        value = self.run_request(api, req, ev)
        self.assertEqual(value['status'], self.uncertain_status)
        self.assertEqual(api.launch_count, 1)

    def test_native_denials_are_not_retried_or_bypassed(self):
        for failure in ('permission', 'capacity', 'spending', 'ownership'):
            with self.subTest(failure=failure):
                req, ev, _ = fixture()
                api = Transport()
                api.failure = failure
                with self.assertRaises(m.Blocked):
                    self.run_request(api, req, ev)
                self.assertEqual(api.launch_count, 0)

    def test_changed_request_same_id_rejected_by_native_contract(self):
        req, ev, _ = fixture()
        api = Transport()
        self.run_request(api, req, ev)
        req['args']['prompt'] = 'Different task'
        with self.assertRaisesRegex(m.Blocked, 'identity_changed'):
            self.run_request(api, req, ev)
        self.assertEqual(api.launch_count, 1)


@unittest.skipUnless((m.CONNECTOR/'issue_workflow.py').is_file(), 'installed native workflow client not present')
class InstalledWorkflow(StagedWorkflow):
    client = m.CONNECTOR / 'issue_workflow.py'

    @classmethod
    def setUpClass(cls):
        digest = m.hashlib.sha256(cls.client.read_bytes()).hexdigest()
        if digest == m.WORKFLOW_SHA:
            cls.queued_status = 'launch_unknown'
            cls.queued_started = None
            cls.uncertain_status = 'launch_unknown'
        elif digest != m.CAPACITY_WORKFLOW_SHA:
            raise RuntimeError('Unexpected workflow build')
        super().setUpClass()


if __name__ == '__main__':
    unittest.main()
