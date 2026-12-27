import copy
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import log_dedup as logs
import packed_resume as recovery
from packed_controller import execute
import reclaim
import test_packed_controller as controller


class ResumeTests(unittest.TestCase):
    pin = controller.ControllerTests.pin
    run_it = controller.ControllerTests.run_it
    def setUp(self):
        controller.ControllerTests.setUp(self)
        groups = {}
        for row in self.t.plan['files']:
            plan = dict(self.t.plan, files=[row])
            key = logs.sha(reclaim.canonical(plan))
            groups[key] = dict(plan_sha256=key, plan=plan, files=plan['files'], prepared=str(self.t.prepared))
        self.mapping['groups'] = groups
        self.pin()
        fixture = self.t
        class Adapter(controller.FixtureAdapter):
            fail_once = True
            def convert(self, group, journal, progress):
                self.calls += 1
                batch = fixture.make(plan=group['plan'], journal=str(journal))
                def checkpoint(phase, path):
                    if self.calls == 2 and self.fail_once and phase == 'original_retained':
                        self.fail_once = False
                        raise InterruptedError('transport disconnected before replacement')
                    progress(phase, path)
                with batch.fence.held():
                    batch.publish(checkpoint)
                    return batch.retire(progress)
        self.adapter = Adapter(fixture)
    def interrupted(self):
        with self.assertRaises(InterruptedError):
            self.run_it()
        self.assertEqual(len(list(self.folder.glob('BATCH-*.json'))), 1)
        self.attempt = self.t.base/'recovery'; self.attempt.mkdir()
        self.review = recovery.inspect(self.reference, self.folder, self.adapter)
        p = self.attempt/'REVIEW.json'; p.write_text(json.dumps(self.review)); p.chmod(0o600)
        self.review_ref = dict(path=str(p), sha256=reclaim.file_hash(p))
        self.old_failure = (self.folder/'FAILURE.json').read_bytes()
    def resume(self):
        return recovery.resume(self.reference, self.folder, self.lock, self.adapter,
                               self.review_ref, self.attempt, maximum_seconds=60)
    def test_only_partial_batch_resumed_and_old_failure_preserved(self):
        self.interrupted()
        done = (self.folder/'BATCH-0000.json').read_bytes()
        result = self.resume()
        self.assertTrue(result['complete']); self.assertEqual(self.adapter.calls, 3)
        self.assertEqual((self.folder/'BATCH-0000.json').read_bytes(), done)
        self.assertEqual((self.folder/'FAILURE.json').read_bytes(), self.old_failure)
        self.t.exact()
        with self.assertRaises(ValueError): self.resume()
    def test_changed_completed_receipt_refuses_before_resume(self):
        self.interrupted()
        (self.folder/'BATCH-0000.json').write_text('{}')
        with self.assertRaises(ValueError): self.resume()
        self.assertEqual(self.adapter.calls, 2)
    def test_ambiguous_dispatch_or_extra_receipt_is_not_retried(self):
        self.interrupted()
        (self.folder/'INTENT-0002.json').write_text('{}')
        with self.assertRaises(ValueError): self.resume()
        self.assertFalse((self.attempt/'RESUME_INTENT.json').exists())
    def test_unknown_retained_file_preserved_and_refused(self):
        self.interrupted()
        original = next(self.t.root.rglob('*.old'))
        stranger = original.parent/'foreign'; stranger.write_text('keep')
        with self.assertRaises(ValueError): self.resume()
        self.assertEqual(stranger.read_text(), 'keep')
    def test_uncertain_resume_intent_is_never_replayed(self):
        self.interrupted()
        (self.attempt/'RESUME_INTENT.json').write_text('{}')
        with self.assertRaises(FileExistsError): self.resume()
        self.assertEqual(self.adapter.calls, 2)


class PrepublicationResumeTests(unittest.TestCase):
    pin = controller.ControllerTests.pin
    run_it = controller.ControllerTests.run_it
    def setUp(self):
        ResumeTests.setUp(self)
        fixture = self.t
        class Adapter(controller.FixtureAdapter):
            def convert(inner, group, journal, progress):
                inner.calls += 1
                batch = fixture.make(plan=group['plan'], journal=str(journal))
                with batch.fence.held():
                    if inner.calls == 2:
                        with batch.locked():
                            raise InterruptedError('resource hold before sealing')
                    batch.publish(progress)
                    return batch.retire(progress)
        self.adapter = Adapter(fixture)
        self.run_it = ResumeTests.run_it.__get__(self)
        self.pin = ResumeTests.pin.__get__(self)
        ResumeTests.interrupted(self)
        self.journal = self.folder/'batch-0001'
        self.group = self.mapping['groups'][sorted(self.mapping['groups'])[1]]
    def test_empty_journal_resumes_only_untouched_batch(self):
        self.assertEqual(self.review['partial']['stage'], 'prepublication')
        done = (self.folder/'BATCH-0000.json').read_bytes()
        self.assertTrue(ResumeTests.resume(self)['complete'])
        self.assertEqual(self.adapter.calls, 3)
        self.assertEqual((self.folder/'BATCH-0000.json').read_bytes(), done)
        self.assertEqual((self.folder/'FAILURE.json').read_bytes(), self.old_failure)
        self.t.exact()
    def test_unrecorded_journal_or_retained_staging_is_preserved(self):
        stranger = self.journal/'foreign'; stranger.write_text('keep')
        with self.assertRaisesRegex(ValueError, 'unrecorded'): ResumeTests.resume(self)
        self.assertEqual(stranger.read_text(), 'keep')
        stranger.unlink()
        parent = (self.t.root/self.group['plan']['files'][0]['path']).parent
        retained = parent/('.log-retained-'+self.group['plan_sha256']); retained.mkdir()
        with self.assertRaisesRegex(ValueError, 'retained staging'): ResumeTests.resume(self)
        self.assertTrue(retained.exists())
        self.assertFalse((self.attempt/'RESUME_INTENT.json').exists())
    def test_changed_original_refuses_before_resume(self):
        p = self.t.root/self.group['plan']['files'][0]['path']
        p.write_bytes(p.read_bytes())
        with self.assertRaisesRegex(ValueError, 'source changed'): ResumeTests.resume(self)
        self.assertEqual(self.adapter.calls, 2)


class RetirementResumeTests(unittest.TestCase):
    pin = controller.ControllerTests.pin
    run_it = controller.ControllerTests.run_it
    def setUp(self):
        ResumeTests.setUp(self)
        for store in self.t.root.rglob('.log-objects'):
            store.chmod(0o700)
        fixture = self.t
        class RetirementAdapter(controller.FixtureAdapter):
            continued = 0
            def convert(self, group, journal, progress):
                self.calls += 1
                batch = fixture.make(plan=group['plan'], journal=str(journal))
                def stop(phase, path):
                    if self.calls == 2 and phase == 'object_retired':
                        raise TimeoutError('reviewed deadline')
                    progress(phase, path)
                with batch.fence.held():
                    batch.publish(progress)
                    proof = self.verify(group, journal)
                    proof.update(raw_bytes=sum(r['raw_bytes'] for r in group['plan']['files']),
                        versions={str(fixture.root/r['path']):logs.version((fixture.root/r['path']).stat())
                                  for r in group['plan']['files']}, production_reader_builds=2)
                    recovery.write_new(Path(journal)/'READER_EOF.json', proof)
                    return batch.retire(stop)
            def continue_retirement(self, group, journal, progress):
                self.continued += 1
                batch = fixture.make(plan=group['plan'], journal=str(journal))
                return recovery.retire_verified(batch, group, progress, reader_builds=2)
        self.adapter = RetirementAdapter(fixture)
        with self.assertRaises(TimeoutError): self.run_it()
        self.attempt = self.t.base/'retirement-recovery';self.attempt.mkdir()
        self.journal = self.folder/'batch-0001'
        self.eof = (self.journal/'READER_EOF.json').read_bytes()
        self.old_failure = (self.folder/'FAILURE.json').read_bytes()
    def review(self, failure_reference=None):
        value = recovery.inspect(self.reference, self.folder, self.adapter,
                                 failure_reference=failure_reference)
        p = self.attempt/'REVIEW.json';p.write_text(json.dumps(value));p.chmod(0o600)
        return dict(path=str(p),sha256=reclaim.file_hash(p)),value
    def resume(self, reference):
        return recovery.resume(self.reference, self.folder, self.lock, self.adapter,
                               reference, self.attempt, maximum_seconds=60)
    def test_partial_unlink_resumes_without_republication_or_eof_rewrite(self):
        ref,review = self.review()
        self.assertEqual(review['partial']['stage'],'retirement')
        self.assertGreater(review['partial']['objects_already_removed'],0)
        self.assertTrue(self.resume(ref)['complete'])
        self.assertEqual(self.adapter.calls,2);self.assertEqual(self.adapter.continued,1)
        self.assertEqual((self.journal/'READER_EOF.json').read_bytes(),self.eof)
        self.assertEqual((self.folder/'FAILURE.json').read_bytes(),self.old_failure)
        self.t.exact()
    def test_changed_eof_inode_is_refused_before_any_further_unlink(self):
        ref,_ = self.review()
        row = json.loads(self.eof)['versions']
        p = Path(next(iter(row)))
        p.write_bytes(p.read_bytes())
        with self.assertRaisesRegex(ValueError,'changed after verified EOF'): self.resume(ref)
        self.assertEqual(self.adapter.continued,0)
        self.assertTrue(list(self.t.root.rglob('*.old')))
    def test_foreign_unlink_intent_preserved_and_refused(self):
        p=self.journal/'RETIREMENT.json';v=json.loads(p.read_text())
        v['objects']['f'*64]=dict(identity=[],sha256='f'*64);p.write_text(json.dumps(v))
        with self.assertRaisesRegex(ValueError,'differs from retained originals'):self.review()
        self.assertEqual(self.adapter.continued,0)
    def test_later_pinned_failure_can_advance_original_failed_cursor(self):
        original=json.loads(self.old_failure);original['completed']=0
        (self.folder/'FAILURE.json').write_text(json.dumps(original))
        latest=self.attempt/'LATER_FAILURE.json'
        latest.write_text(json.dumps(dict(completed=1,error_type='TimeoutError',replay_allowed=False)))
        latest.chmod(0o600)
        with self.assertRaises(ValueError):self.review()
        ref,review=self.review(dict(path=str(latest),sha256=reclaim.file_hash(latest)))
        self.assertEqual(review['completed'],1)
        self.assertTrue(self.resume(ref)['complete'])



class ReadUnitTests(unittest.TestCase):
    def test_transport_query_retry_returns_fresh_state(self):
        bad = SimpleNamespace(returncode=1, stdout='', stderr='Failed to get properties: Transport endpoint is not connected\n')
        good = SimpleNamespace(returncode=0, stdout='MainPID=72\nInvocationID=new\n', stderr='')
        with patch.object(recovery.subprocess, 'run', side_effect=[bad, good]) as call, patch.object(recovery.time, 'sleep'):
            self.assertEqual(recovery.read_unit('reader.service')['InvocationID'], 'new')
            self.assertEqual(call.call_count, 2)
            self.assertEqual(call.call_args.args[0][2], 'show')
    def test_other_error_is_not_retried_and_disconnect_is_bounded(self):
        for text, calls in [('Access denied', 1), ('Failed to get properties: Transport endpoint is not connected', 3)]:
            bad = SimpleNamespace(returncode=1, stdout='', stderr=text)
            with patch.object(recovery.subprocess, 'run', return_value=bad) as call, patch.object(recovery.time, 'sleep'):
                with self.assertRaises(subprocess.CalledProcessError): recovery.read_unit('reader.service')
                self.assertEqual(call.call_count, calls)


if __name__ == '__main__': unittest.main()
