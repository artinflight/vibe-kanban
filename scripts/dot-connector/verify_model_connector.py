"""Run synthetic deliveries against a prepared candidate. Never dispatch a real turn."""
import argparse
from contextlib import ExitStack, nullcontext
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--overlay', type=Path, required=True)
    args = parser.parse_args()
    sys.path[:0] = [str(args.overlay.resolve()), str(args.source.resolve())]
    import adapter
    import codex_selection
    import dot_followup_dispatch as dispatch

    for module in (adapter, dispatch, codex_selection):
        assert Path(module.__file__).parent == args.overlay.resolve()
    assert adapter.followup_dispatch is dispatch

    class Followups(unittest.TestCase):
        def setUp(self):
            stack = ExitStack()
            self.addCleanup(stack.close)
            self.sid = str(uuid.uuid4())
            self.request = dict(prompt='synthetic', session_id=self.sid, request_id=str(uuid.uuid4()))
            self.saved = dict(executor='CODEX', variant='DEFAULT', model_id='old', reasoning_id='high',
                              routing=dict(mode='shadow', denied_models=['blocked']))
            root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            stack.enter_context(patch.object(dispatch, 'JOURNAL', root / 'receipts.sqlite'))
            stack.enter_context(patch.object(adapter, 'http_get', side_effect=self.get))
            stack.enter_context(patch.object(adapter, 'resolve_followup_config', return_value=self.saved))
            self.prepared = stack.enter_context(patch.object(dispatch.followup_checkout, 'prepared',
                                                            side_effect=lambda *_: nullcontext()))
            self.draft = stack.enter_context(patch.object(dispatch, 'draft_snapshot', return_value=None))
            self.post = stack.enter_context(patch.object(dispatch, 'post', return_value={'status': 'started'}))
            stack.enter_context(patch.object(adapter, 'local_followup', side_effect=AssertionError('unguarded path')))

        def get(self, path):
            if path == '/api/sessions/' + self.sid:
                return dict(success=True, data=dict(id=self.sid, executor='CODEX'))
            self.assertEqual(path, '/api/sessions/' + self.sid + '/queue')
            return dict(success=True, data=dict(status='empty'))

        def invoke(self, tool, args):
            notes = SimpleNamespace(observe=lambda name, args, result, caller: result,
                                    current_caller=lambda: None)
            with patch.dict(sys.modules, {'dispatch_notes': notes}):
                return adapter.Adapter(None).handle(dict(jsonrpc='2.0', id=1, method='tools/call',
                                                          params=dict(name=tool, arguments=args)))['result']

        def send(self, **fields):
            reply = self.invoke('run_session_prompt', {**self.request, **fields})
            return json.loads(reply['content'][0]['text'])

        def test_both_start_paths_and_empty_session_forward_only_supplied_fields(self):
            project, issue, repo = [str(uuid.uuid4()) for _ in range(3)]
            for fields in [{}, dict(model_id='alternate'), dict(reasoning_id='low'),
                           dict(model_id='alternate', reasoning_id='high')]:
                with self.subTest(fields=fields):
                    expected = adapter.recommend_config(dict(executor='CODEX', variant='DEFAULT', **fields))
                    args = dict(project_id=project, name='fixture', prompt='fixture', executor='CODEX',
                                repositories=[dict(repo_id=repo, branch='staging')], **fields)
                    page = dict(issues=[dict(id=issue, project_id=project)])
                    with patch.object(adapter, 'http_get', return_value=page), patch.object(
                            adapter.urllib.request, 'build_opener') as opener:
                        send = opener.return_value.open
                        send.return_value.__enter__.return_value.read.return_value = b'{"success":true,"data":{}}'
                        self.invoke('start_workspace', dict(args, issue_id=issue))
                        send.assert_called_once()
                        self.assertEqual(json.loads(send.call_args.args[0].data)['executor_config'], expected)

                    api = Mock()
                    api.authorize.return_value = 'fixture'
                    api.recommend_config.side_effect = adapter.recommend_config
                    api.get.side_effect = [dict(success=True, data=dict(version=1, atomic_reservation=True,
                                           conditional_relink=True, durable_launch_receipts=True)),
                                           dict(success=True, data=None)]
                    api.post.side_effect = StopIteration()
                    with self.assertRaises(StopIteration):
                        adapter.issue_workflow.Workflow(api).call('create_issue_and_start_workspace',
                            dict(args, title='fixture', description='fixture', status_id='todo',
                                 request_id=str(uuid.uuid4())))
                    api.post.assert_called_once()
                    self.assertEqual(api.post.call_args.args[1]['start']['executor_config'], expected)

                    self.post.reset_mock()
                    with patch.object(adapter, 'resolve_followup_config', return_value=adapter.recommend_config(
                            dict(executor='CODEX', variant='DEFAULT'))):
                        self.send(request_id=str(uuid.uuid4()), **fields)
                    self.post.assert_called_once()
                    self.assertEqual(self.post.call_args.args[-1]['executor_config'], expected)

        def test_explicit_delivery_and_replay(self):
            selection = dict(variant='DEFAULT', model_id='new', reasoning_id='medium')
            self.assertEqual(self.send(**selection)['status'], 'started')
            self.prepared.assert_called_once_with(adapter, self.sid, self.saved)
            self.assertEqual(self.post.call_args.args[-1]['executor_config'], {**self.saved, **selection})
            self.assertEqual(self.send(**selection)['status'], 'started')
            with self.assertRaises(ValueError):
                self.send(model_id='changed')
            self.post.assert_called_once()

        def test_uncertain_delivery_cannot_be_bypassed_by_switching_models(self):
            self.post.return_value = dict(status='unknown')
            self.assertEqual(self.send(model_id='one')['status'], 'unknown')
            self.assertEqual(self.send(request_id=str(uuid.uuid4()), model_id='two')['status'], 'unknown')
            self.assertEqual(self.send(request_id=str(uuid.uuid4()))['status'], 'unknown')
            self.post.assert_called_once()

        def test_no_selection_and_changed_draft(self):
            self.draft.side_effect = [None, {'changed': True}]
            with self.assertRaises(ValueError):
                self.send(reasoning_id='low')
            self.post.assert_not_called()
            self.draft.side_effect = None
            self.send()
            self.assertEqual(self.post.call_args.args[-1]['executor_config'], self.saved)

        def test_no_permission_or_variant_change(self):
            for key in ('permission_policy', 'variant'):
                with self.assertRaises(ValueError):
                    self.send(**{key: 'other'})
            self.post.assert_not_called()

    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Followups)
    raise SystemExit(not unittest.TextTestRunner().run(suite).wasSuccessful())


if __name__ == '__main__':
    main()
