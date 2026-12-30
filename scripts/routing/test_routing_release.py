"""Offline tests for the paired Codex upgrade. No native work or Green writes."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import routing_release as r


def runtime(version):
    return f'vk_routing_probe/{version} (Ubuntu 24.4.0; x86_64) dumb (vk_routing_probe; 1)'


class RoutingReleaseTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        path = self.root/'live.json'
        self.enterContext(patch.object(r, 'AVAIL', path))
        self.enterContext(patch.object(r, 'check_scope', return_value='scope'))
        self.old, self.new = '0.180.0', '0.181.0'
        self.before = r.encode(dict(runtime=runtime(self.old), models=['original']))
        self.guard = r.encode(dict(runtime=runtime(self.old), models=[]))
        self.after = r.encode(dict(runtime=runtime(self.new), models=['fresh']))
        self.check = dict(before=self.before, after=self.after, guard=self.guard, scope='scope')
        self.version = self.old
        self.u = Mock(RELEASES=self.root, PENDING=self.root/'pending')
        self.u.active.side_effect = lambda: self.version
        self.u.atomic.side_effect = lambda p, value: p.write_text(value)
        self.u.point.side_effect = self.point
        (self.root/self.new).mkdir()
        (self.root/self.new/'routing-check.json').write_text(json.dumps(self.check))
        path.write_text(self.before)
        path.chmod(0o600)

    def point(self, expected, target):
        self.assertEqual(r.AVAIL.read_text(), self.guard)
        self.assertEqual(expected, self.version)
        self.version = target

    def test_publish_and_restore(self):
        r.publish(self.u, self.old, self.new, self.check)
        self.assertEqual(r.AVAIL.read_text(), self.after)
        self.assertEqual(self.version, self.new)
        self.assertEqual(json.loads(self.u.PENDING.read_text()), [self.old, self.new])
        r.restore(self.u, self.old, self.new)
        self.assertEqual(r.AVAIL.read_text(), self.before)
        self.assertEqual(self.version, self.old)

    def test_interrupted_recovery(self):
        for version, state in [(self.old, self.before), (self.old, self.guard),
                               (self.new, self.guard), (self.new, self.after)]:
            self.version = version
            r.AVAIL.write_text(state)
            r.restore(self.u, self.old, self.new)
            self.assertEqual(r.AVAIL.read_text(), self.before)
            self.assertEqual(self.version, self.old)

    def test_changed_proof_never_overwritten(self):
        r.AVAIL.write_text('another writer')
        with self.assertRaises(RuntimeError):
            r.publish(self.u, self.old, self.new, self.check)
        with self.assertRaises(RuntimeError):
            r.restore(self.u, self.old, self.new)
        self.assertEqual(r.AVAIL.read_text(), 'another writer')
        self.u.point.assert_not_called()

    def test_busy_or_locked(self):
        with r.lock(), self.assertRaises(BlockingIOError):
            r.publish(self.u, self.old, self.new, self.check)
        self.u.idle.return_value = False
        with self.assertRaises(RuntimeError):
            r.publish(self.u, self.old, self.new, self.check)
        self.u.point.assert_not_called()
        self.assertFalse(self.u.PENDING.exists())

    def catalog(self, who='fixture', target='0.181.0', omit=False):
        old = dict(runtime=runtime(self.old), account_fingerprint=hashlib.sha256(b'chatgpt:fixture').hexdigest(),
                   models=[dict(id=m, verified_efforts=['high'], verified_at=1)
                           for m in [*r.PAIRS, 'gpt-6.3-astra']])
        data = [dict(id=m, supportedReasoningEfforts=[dict(reasoningEffort=e)])
                for m, e in r.PAIRS.items()]
        rpc = Mock()
        rpc.call.side_effect = [dict(userAgent=runtime(target)), dict(account=dict(type='chatgpt', email=who)),
                                dict(data=data[:-1] if omit else data)]
        return r.discover(rpc, old, self.new)

    def test_stage_and_reuse_only_exact_receipt(self):
        from contextlib import nullcontext
        release = self.root/self.new
        (release/'routing-check.json').unlink()
        self.u.CURRENT = self.root/'current'
        self.u.LAUNCHER = self.root/'wrapper'
        self.u.LAUNCHER.write_text(str(self.u.CURRENT))
        (release/'launcher').mkdir()
        (release/'launcher/codex.mjs').write_text(str(release))
        (release/'ready').write_text('code')
        self.u.fingerprint.return_value = 'code'
        self.u.digest.return_value = 'hash'
        candidate = self.catalog()
        def probe(rpc, wd, capacity, model, reserve):
            reserve()
            return candidate['observed_at']
        with patch.object(r, 'client', return_value=nullcontext((None, None, None))), \
             patch.object(r, 'discover', return_value=candidate), \
             patch.object(r, 'marker', side_effect=probe) as send:
            first = r.prepare(self.u, self.old, self.new)
            self.assertEqual(first, r.prepare(self.u, self.old, self.new))
            self.assertEqual(send.call_count, 2)
            self.assertEqual(r.AVAIL.read_text(), self.before)
            (release/'routing-check.json').unlink()
            with self.assertRaises(RuntimeError):
                r.prepare(self.u, self.old, self.new)
            self.assertEqual(send.call_count, 2)

    def test_one_or_two_native_windows_and_no_send_on_holds(self):
        import time
        for windows, allowed in [({}, False), ({'primary': (2, time.time()+600)}, True),
                                 ({'primary': (2, time.time()+600),
                                   'secondary': (100, time.time()+900)}, False)]:
            rpc, claim = Mock(), Mock()
            features = dict.fromkeys(('shell_tool', 'hooks', 'plugins', 'multi_agent', 'view_image'), False)
            rpc.call.side_effect = [
                dict(config=dict(features=features)),
                dict(model='gpt-5.6-luna', reasoningEffort='low', modelProvider='openai',
                     sandbox=dict(type='readOnly'), approvalPolicy='on-request', thread=dict(id='t')),
                dict(turn=dict(id='a'))]
            rpc.read.side_effect = [
                dict(method='item/completed', params=dict(threadId='t', turnId='a',
                     item=dict(type='agentMessage', text='ROUTING_OK'))),
                dict(method='turn/completed', params=dict(threadId='t',
                     turn=dict(id='a', status='completed')))]
            with patch.dict(r.qa, limits=lambda rpc: windows, admission=lambda: None):
                if allowed:
                    self.assertTrue(r.marker(rpc, 'work', Mock(), 'gpt-5.6-luna', claim))
                    claim.assert_called_once()
                else:
                    with self.assertRaises(RuntimeError):
                        r.marker(rpc, 'work', Mock(), 'gpt-5.6-luna', claim)
                    claim.assert_not_called()

    def test_unknown_or_enabled_view_image_stops_before_thread_start(self):
        for value in (True, None):
            flags = dict.fromkeys(('shell_tool', 'hooks', 'plugins', 'multi_agent'), False)
            if value is not None:
                flags['view_image'] = value
            rpc = Mock()
            rpc.call.return_value = dict(config=dict(features=flags))
            with self.assertRaisesRegex(RuntimeError, 'Unexpected native tools'):
                r.marker(rpc, 'work', Mock(), 'gpt-5.6-luna', self.fail)
            rpc.call.assert_called_once_with('config/read', {'includeLayers': False})

    def test_identity_and_support(self):
        for arg in [dict(who='other'), dict(target=self.old), dict(omit=True)]:
            with self.assertRaises(RuntimeError):
                self.catalog(**arg)
        self.assertEqual(r.identity(runtime(self.new)),
                         r.identity(runtime(self.new).replace(' dumb ', ' unknown ')))

    def test_discovery_cannot_grant(self):
        candidate = self.catalog()
        self.assertTrue(all(not m['verified_efforts'] for m in candidate['models']))
        for bad in [{}, dict.fromkeys(r.PAIRS, 1)]:
            with self.assertRaises(RuntimeError):
                r.qualify(candidate, bad)
        rows = r.qualify(candidate, dict.fromkeys(r.PAIRS, candidate['observed_at']))['models']
        self.assertEqual([m['verified_efforts'] for m in rows], [['low'], ['medium'], []])


if __name__ == '__main__':
    unittest.main()
