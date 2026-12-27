import unittest
from packed_resource_wait import wait_for_admission

class Hold(Exception):
    observation = {'memory_full_avg10': .21}

class WaitTests(unittest.TestCase):
    def run_wait(self, states, maximum=40):
        now = [0]; seen = []; calls = []
        def check():
            calls.append(now[0])
            value = states(now[0])
            if value: raise value
        def sleep(n): now[0] += n
        wait_for_admission(check, Hold, maximum_seconds=maximum,
            stable_seconds=10, clock=lambda:now[0], sleep=sleep, observe=seen.append)
        return calls,seen
    def test_pressure_resets_stable_window_before_admission(self):
        calls,seen = self.run_wait(lambda t:Hold() if t in (0,15) else None)
        self.assertEqual(calls[-1],30)
        self.assertEqual(sum('observation' in row for row in seen),2)
        self.assertTrue(all(row['waiting'] for row in seen))
    def test_persistent_pressure_is_bounded(self):
        with self.assertRaisesRegex(TimeoutError,'did not clear'):
            self.run_wait(lambda t:Hold())
    def test_identity_error_is_never_retried(self):
        times=[]
        def failure(t):times.append(t);return ValueError('reader changed')
        with self.assertRaisesRegex(ValueError,'reader changed'): self.run_wait(failure)
        self.assertEqual(times,[0])
    def test_invalid_wait_refuses_before_checks(self):
        with self.assertRaises(ValueError):
            wait_for_admission(lambda:self.fail('must not run'),Hold,maximum_seconds=1801)

if __name__=='__main__':unittest.main()
