import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from forward_qualification import launch_once, require_unstarted
from packed_recovery import write_new


class QualificationTests(unittest.TestCase):
    def test_running_or_changed_owner_refuses(self):
        good=dict(MainPID='0',ActiveState='failed',InvocationID='reviewed',ControlGroup='')
        require_unstarted(good,'reviewed')
        for key,value in [('MainPID','12'),('ActiveState','active'),('InvocationID','other'),('ControlGroup','/owner')]:
            with self.assertRaises(ValueError):require_unstarted(dict(good,**{key:value}),'reviewed')
    def test_uncertain_launch_cannot_be_replayed(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp);calls=[]
            def lost(command,**kwargs):
                calls.append(command);raise subprocess.TimeoutExpired(command,1)
            with self.assertRaises(subprocess.TimeoutExpired):launch_once(p,['same-unit'],write_new,lost)
            with self.assertRaises(FileExistsError):launch_once(p,['same-unit'],write_new,lost)
            self.assertEqual(len(calls),1)
    def test_terminal_failure_is_recorded_without_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)
            def failed(command,**kwargs):return subprocess.CompletedProcess(command,1,'','failed')
            with self.assertRaises(subprocess.CalledProcessError):launch_once(p,['same-unit'],write_new,failed)
            self.assertEqual(json.loads((p/'DAILY_START_RETURN.private.json').read_bytes())['returncode'],1)

if __name__=='__main__':unittest.main()
