import copy
import json
from pathlib import Path
import tempfile
import unittest

from packed_completion import admit_recovered_completion, file_reference, verify_journal_recovery


class CompletionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name);self.tx=self.root/'publication/transactions';self.tx.mkdir(parents=True)
        self.recovery=self.root/'recovery';self.recovery.mkdir()
        self.batch=self.tx/'BATCH-0000.json';self.batch.write_text('{}');self.batch.chmod(0o600)
        row=dict(file_reference(self.batch),bytes=self.batch.stat().st_size)
        self.capture=dict(manifest=dict(files=[dict(source=row['path'],member=dict(bytes=row['bytes'],sha256=row['sha256']))]),manifest_sha256='manifest',index_reference={'sha256':'index'})
        self.proof=dict(independent_owner_controls_restore_verified=True,normal_leased_consumer_entrypoint_verified=True,actual_existing_B_backed_consumer_route_verified=True,manifest_sha256='manifest',files=1,raw_bytes=row['bytes'],actual_normal_reader_restore=[dict(source=row['path'],bytes=row['bytes'],sha256=row['sha256'],Linux_metadata_verified=True)])
        self.save(self.recovery/'RUN_JOURNAL_0000_INTENT.private.json',dict(files=[row]))
        self.save(self.recovery/'RUN_JOURNAL_0000_CAPTURE.private.json',self.capture)
        self.save_proof()
        self.closure=dict(files=1,independent_recovery_verified=True,checkpoints=[dict(index_reference=self.capture['index_reference'],manifest_sha256='manifest')])
        result=dict(operation='selected',complete=True,groups=1,source_files=1,actual_paired_readers=True,recovery=self.closure)
        self.save(self.root/'RESULT.private.json',result);self.save(self.root/'attempt-result.json',result)
        self.save(self.root/'FAILURE.private.json',dict(reason='preserve'))
        self.accepted=dict(format='vk-packed-finite-reconciled-v1',operation='selected',groups=1,source_files=1,current_EOF_SQL_readers_verified=True,journal_recovery=dict(actual_independent_normal_restore_verified=True),publication_result=file_reference(self.root/'RESULT.private.json'),successful_attempt_result=file_reference(self.root/'attempt-result.json'),batch_receipts=[file_reference(self.batch)],preserved_failures=[file_reference(self.root/'FAILURE.private.json')])
    def save(self,p,v):p.write_text(json.dumps(v));p.chmod(0o600)
    def save_proof(self):self.save(self.recovery/'RUN_JOURNAL_0000_VERIFIED.private.json',dict(checkpoint=self.capture,actual_independent_normal_restore=self.proof))
    def admit(self):
        p=self.root/'acceptance.json';self.save(p,self.accepted)
        return admit_recovered_completion(file_reference(p),self.root,operation='selected',groups=1,files=1)
    def test_accepts_restored_recovery_with_original_failure_intact(self):
        self.assertEqual(verify_journal_recovery(self.tx,self.recovery,self.closure)['files'],1)
        before=(self.root/'FAILURE.private.json').read_bytes();self.assertTrue(self.admit()['complete']);self.assertEqual((self.root/'FAILURE.private.json').read_bytes(),before)
    def test_missing_journal_coverage_or_changed_restored_content_refuses(self):
        extra=self.tx/'INTENT-0000.json';extra.write_text('{}')
        with self.assertRaisesRegex(ValueError,'coverage'):verify_journal_recovery(self.tx,self.recovery,self.closure)
        extra.unlink();self.batch.write_text('{"changed":true}')
        with self.assertRaisesRegex(ValueError,'content'):verify_journal_recovery(self.tx,self.recovery,self.closure)
    def test_unverified_normal_route_or_metadata_is_refused(self):
        for field in ['normal_leased_consumer_entrypoint_verified','independent_owner_controls_restore_verified']:
            self.proof[field]=False;self.save_proof()
            with self.assertRaises(ValueError):verify_journal_recovery(self.tx,self.recovery,self.closure)
            self.proof[field]=True
        self.proof['actual_normal_reader_restore'][0]['Linux_metadata_verified']=False;self.save_proof()
        with self.assertRaisesRegex(ValueError,'metadata'):verify_journal_recovery(self.tx,self.recovery,self.closure)
    def test_forward_seal_excludes_only_later_receipts(self):
        for name in ['RESULT.private.json','BATCH_RESULT_VERIFIED.private.json','RUN_JOURNAL_0000_CAPTURE.private.json']:
            (self.tx/name).write_text('{}')
        self.assertEqual(verify_journal_recovery(self.tx,self.recovery,self.closure,forward_batch=True)['files'],1)
        (self.tx/'UNEXPECTED.json').write_text('{}')
        with self.assertRaisesRegex(ValueError,'coverage'):
            verify_journal_recovery(self.tx,self.recovery,self.closure,forward_batch=True)
    def test_forward_requires_nested_records_even_with_receipt_names(self):
        nested=self.tx/'preparation';nested.mkdir()
        (nested/'RESULT.private.json').write_text('{}')
        with self.assertRaisesRegex(ValueError,'coverage'):
            verify_journal_recovery(self.tx,self.recovery,self.closure,forward_batch=True)
    def test_deleted_or_changed_failure_never_bypasses_admission(self):
        p=self.root/'FAILURE.private.json';p.write_text('{}')
        with self.assertRaisesRegex(ValueError,'changed'):self.admit()
        p.unlink()
        with self.assertRaises(FileNotFoundError):self.admit()
    def test_changed_success_or_missing_batch_is_refused(self):
        self.accepted['batch_receipts']=[]
        with self.assertRaisesRegex(ValueError,'Every completed'):self.admit()
        self.accepted['batch_receipts']=[file_reference(self.batch)]
        self.save(self.root/'RESULT.private.json',dict(complete=False))
        with self.assertRaises(ValueError):self.admit()

if __name__=='__main__':unittest.main()
