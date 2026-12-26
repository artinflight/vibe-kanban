"""Exercise a staged connector and its actual receipt store against fixtures only."""
import argparse
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--overlay', type=Path, required=True)
    args = parser.parse_args()
    sys.path[:0] = [str(args.overlay.resolve()), str(args.source.resolve())]
    import adapter
    import followup_dispatch
    import launch_delivery
    import test_recommend

    assert Path(adapter.__file__).parent == args.overlay.resolve()
    assert adapter.issue_workflow.__name__ == 'dot_issue_workflow'
    assert adapter.receipt_delivery is launch_delivery
    # The two older fixtures predate the required session ID and issue link.
    # Exercise both checks with the required evidence in the fake GETs.
    class CurrentBindings(unittest.TestCase):
        def test_draft_with_session_identity(self):
            sid, cfg = test_recommend.SID, test_recommend.CFG
            draft = dict(cfg, model_id='selected', reasoning_id='xhigh')
            reads = [dict(success=True, data=dict(id=sid, executor='CODEX')),
                     dict(success=True, data=dict(payload=dict(data=dict(executor_config=draft))))]
            with patch.object(adapter, 'http_get', side_effect=reads), patch.object(
                    adapter, 'session_configs', return_value=[dict(config=cfg)]):
                result = adapter.resolve_followup_config(sid)
                self.assertEqual(result['model_id'], 'selected')
                self.assertEqual(result['reasoning_id'], 'xhigh')
                self.assertEqual(result['routing']['denied_models'], ['blocked'])

        def test_start_with_issue_context(self):
            project = '00000000-0000-0000-0000-000000000001'
            issue = '00000000-0000-0000-0000-000000000002'
            page = {'issues': [dict(id=issue, project_id=project)]}
            with patch.object(adapter, 'http_get', return_value=page), patch.object(
                    adapter.urllib.request, 'build_opener') as opener:
                send = opener.return_value.open
                send.return_value.__enter__.return_value.read.return_value = b'{"success":true,"data":{}}'
                adapter.local_start(dict(name='mock', prompt='mock', executor='CODEX', project_id=project,
                                         issue_id=issue, model_id='chosen', reasoning_id='high',
                                         repositories=[dict(repo_id=test_recommend.SID, branch='main')]))
                send.assert_called_once()
                payload = json.loads(send.call_args.args[0].data)
                self.assertEqual(payload['linked_issue']['issue_id'], issue)
                config = payload['executor_config']
                self.assertEqual(config['routing']['mode'], 'shadow')
                self.assertEqual(config['model_id'], 'chosen')
                self.assertEqual(config['reasoning_id'], 'high')

    with tempfile.TemporaryDirectory() as tmp, patch.object(
            followup_dispatch, 'JOURNAL', Path(tmp) / 'receipts.sqlite'), patch.object(
            launch_delivery.threading, 'Thread') as thread:
        launch_delivery.install(adapter.issue_workflow, adapter, 8)
        thread.return_value.start.assert_called_once()
        assert adapter.launch_delivery.first() is None
        sys.modules['issue_workflow'] = adapter.issue_workflow
        from test_launch_delivery import LegacyDelivery

        class InstalledJournal(LegacyDelivery):
            def journal(self, write=False):
                with_journal = Path(self.root) / 'private.sqlite'
                followup_dispatch.JOURNAL = with_journal
                return followup_dispatch.journal(write)

        loader = unittest.defaultTestLoader
        suite = loader.loadTestsFromNames(['test_capacity_queue', 'test_followup_receipt', 'test_issue_workflow'])
        for name in loader.getTestCaseNames(test_recommend.Tests):
            if name not in ('test_new_start_payload_shadow', 'test_draft_wins_and_retains_limits'):
                suite.addTest(test_recommend.Tests(name))
        suite.addTests(loader.loadTestsFromTestCase(CurrentBindings))
        suite.addTests(loader.loadTestsFromTestCase(InstalledJournal))
        raise SystemExit(not unittest.TextTestRunner().run(suite).wasSuccessful())


if __name__ == '__main__':
    main()
