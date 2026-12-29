"""Offline monitor -> worker -> app-server pipe tests, using only synthetic data."""
import datetime as dt
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import composer_sample as sample
import test_composer_sample as fixtures


def child(role, directory):
    return subprocess.Popen(
        [sys.executable, '-I', '-B', str(Path(__file__).resolve()), role, str(directory)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=directory)


def native_limits():
    return dict(ordinaryUsageAllowed=True, rateLimits=dict(planType='pro', spendControlReached=False,
                primary=dict(usedPercent=55, windowDurationMins=10080, resetsAt=int(time.time())+600)))


def fake_app(root):
    """Reject cross-thread reuse, changed models, duplicate request IDs and turns."""
    calls = root / 'calls'
    models = json.loads((root / 'models').read_text())
    active = None
    seen = set()
    initialized = False
    for line in sys.stdin:
        message = json.loads(line)
        method = message['method']
        if method == 'initialized':
            continue
        assert message['id'] not in seen
        seen.add(message['id'])
        with calls.open('a') as file:
            print(os.getpid(), method, file=file)
        params = message['params']
        thread = params.get('threadId')
        if method == 'initialize':
            assert not initialized
            initialized = True
            result = dict(userAgent='codex/' + sample.RELEASE.name)
        elif method == 'account/read':
            result = dict(account=dict(type='chatgpt'))
        elif method == 'account/rateLimits/read':
            assert params == dict(excludeResetCreditDetails=True, supportsLunaReserve=False)
            result = native_limits()
            if (root / 'ordinary-unknown').exists():
                result['ordinaryUsageAllowed'] = None
        elif method == 'config/read':
            result = dict(config=dict(features=dict(view_image=False, shell_tool=False,
                                                    hooks=False, plugins=False, multi_agent=False)))
        elif method == 'thread/read':
            assert active is None
            result = dict(thread=dict(id=thread, originator='vibe-codex-executor',
                                      modelProvider='openai', model=models[thread]))
        elif method == 'thread/goal/get':
            result = dict(goal=dict(status='paused', updatedAt=123))
        elif method == 'thread/resume':
            assert params['model'] == models[thread] and active is None
            assert params['config'] == {'features.goals': False}
            active = thread
            turn = dict(id=thread + '-turn', status='completed', completedAt=int((root/'end').read_text()))
            result = dict(thread=dict(id=thread, turns=[]), model=models[thread],
                          modelProvider='openai', initialTurnsPage=dict(data=[turn]))
        elif method == 'thread/sample':
            assert active == thread and params['expectedTurnId'] == thread + '-turn'
            assert params['disableMcp'] and params['threadSource'] == 'composer_predictions'
            if (root / 'silent').exists():
                continue
            if (root / 'foreground').exists():
                (root / 'seven').touch()
            result = dict(sourceTurnId=thread + '-turn', responseId='ok', text=models[thread])
        elif method == 'thread/sample/cancel':
            return
        elif method == 'thread/unsubscribe':
            assert active == thread
            active = None
            result = dict(status='unsubscribed')
            if (root / 'wrong-close').exists():
                thread = 'unrelated'
            closed = dict(method='thread/closed', params=dict(threadId=thread))
            if thread == next(iter(models)):
                print(json.dumps(closed), flush=True)
        else:
            raise AssertionError(method)
        print(json.dumps(dict(id=message['id'], result=result)), flush=True)
        if method == 'thread/unsubscribe' and thread != next(iter(models)):
            print(json.dumps(closed), flush=True)


def run_fixture(role, root):
    if role == 'app':
        return fake_app(root)
    assert role in ('worker', 'monitor', 'host', 'batch')
    sample.SSD = sample.STORE = root
    sample.HOST_SOCKET = root / 'host.sock'
    def budget_deadline():
        if (root / 'budget-held').exists() or (root / (role + '-budget-held')).exists():
            raise sample.Rejected('host_budget_lost')
        return time.monotonic() + 0.25
    sample.host_budget_deadline = budget_deadline
    sample.owner_reserve = lambda: 17
    # Simulate only the manager identity and service properties. The socket,
    # monitor credential, kernel flock, worker pipes and queue are real.
    if role == 'monitor' and (root / 'host').exists():
        sample.peer = lambda channel: (1, 0)
    if role == 'host':
        sample.verify_host_service = lambda: sample.check((root / 'granted').exists())
    sample.worker_revision = lambda: (sample.RELEASE, 1, 1)
    sample.backend_allows_prediction_slot = lambda port: (root / 'enabled').exists()

    def inventory(command, **kwargs):
        if command[2] == 'show':
            return '123'
        count = 9 if (root / 'ninth').exists() else 8
        if (root / 'shared').exists():
            count = 7 if (root / 'seven').exists() else 6
        units = [f'vk-exec-codex-{i}.service' for i in range(count)]
        if role in ('worker', 'batch') or (root / 'running').exists():
            units.append(sample.UNIT)
        return '\n'.join(units)

    def dispatch(session, execution, *, persistent=False, shared_batch=False):
        assert persistent
        assert shared_batch == (root / 'shared').exists()
        (root / 'running').touch()
        return child('batch' if shared_batch else 'worker', root)

    def launch(work, *, persistent=False):
        assert persistent
        return child('app', root)

    sample.dispatch = dispatch
    sample.launch = launch
    guards = b'\0'.join([b'VK_CODEX_BASE_COMMAND=' + bytes(sample.LAUNCHER),
                         b'CODEX_HOME=' + bytes(sample.CODEX), b'VK_CODEX_MAX_ACTIVE_EXECUTIONS=8',
                         b'VK_USE_SYSTEMD_RUN=1', b'BACKEND_PORT=5621',
                         b'' if (root / 'host').exists() or (root / 'shared').exists()
                         else b'VK_CODEX_MAX_ACTIVE_PREDICTIONS=1'])
    sample.trace.open(root)
    cgroup = '0::/test/' + sample.UNIT
    read = Path.read_text
    def read_text(path, *args, **kwargs):
        if path == Path('/proc/self/cgroup'):
            return cgroup
        return read(path, *args, **kwargs)
    with sqlite3.connect(root / 'source') as db, \
            sqlite3.connect(root / 'cache', isolation_level=None) as cache, \
            patch.object(Path, 'read_text', read_text), \
            patch.object(Path, 'read_bytes', return_value=guards), \
            patch.object(subprocess, 'check_output', side_effect=inventory):
        db.execute('PRAGMA query_only=ON')
        if role == 'batch':
            try:
                sample.worker_loop(db, cache, shared_batch=True)
            finally:
                (root / 'running').unlink()
        elif role in ('worker', 'host'):
            sample.worker_loop(db, cache, host=role == 'host')
        else:
            sample.watch(db, cache)


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.now = dt.datetime.now(dt.timezone.utc)
        self.stamp = dict(fresh=True, observedAt=self.now.isoformat(),
                          expiresAt=(self.now + dt.timedelta(seconds=30)).isoformat())
        self.body = dict(**self.stamp, contractVersion='account-credit-budget-v1',
                         scope='all-account-use', unit='credit',
                         weeklyCredits=dict(**self.stamp, unit='credit',
                             contractVersion='weekly-credit-allocation-v1'),
                         normalAllowance=dict(fresh=True, weekly=dict(usedPercent=52)),
                         admission=dict(stopLaunchingMoreTurns=False))
        self.week = self.body['normalAllowance']['weekly']
        self.week.update(windowMinutes=10080, resetsAt=(self.now+dt.timedelta(days=1)).isoformat())
        self.body['normalAllowance']['shortWindowStatus'] = 'not_reported'

    def test_owner_reserve_applies_to_included_usage_independent_of_scheduler(self):
        self.body.update(fresh=False, expiresAt=None)
        self.body['weeklyCredits'].update(fresh=False, status='unknown')
        self.body['admission']['stopLaunchingMoreTurns'] = None
        with patch.object(sample, 'owner_reserve', return_value=20), \
                patch.object(sample, 'cu_observation', return_value=self.body) as read:
            self.week['usedPercent'] = 79
            self.assertGreater(sample.host_budget_deadline(), time.monotonic())
            read.assert_called_once_with('/api/credits/budget')
            self.week['usedPercent'] = 80
            with self.assertRaises(sample.Rejected):
                sample.host_budget_deadline()

    def test_no_invented_reserve_when_missing(self):
        with patch.object(sample, 'OWNER_POLICY', Path('/nonexistent/vk-composer-test')), \
                patch.object(sample, 'cu_observation') as read:
            with self.assertRaises(sample.Rejected):
                sample.host_budget_deadline()
            read.assert_not_called()

    def test_existing_owner_policy_is_read_only_and_no_writable_override(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'policy.json'
            with patch.object(sample, 'OWNER_POLICY', path):
                for reserve in (2000, 1250):
                    path.write_text(json.dumps(dict(version=1, reserveBp=reserve)))
                    path.chmod(0o600)
                    self.assertEqual(sample.owner_reserve(), reserve / 100)
                for reserve in (True, -1, 10001, '0'):
                    path.write_text(json.dumps(dict(version=1, reserveBp=reserve)))
                    with self.assertRaises(ValueError):
                        sample.owner_reserve()
                path.write_text('{"version":1,"reserveBp":2000}')
                path.chmod(0o666)
                with self.assertRaises(ValueError):
                    sample.owner_reserve()
                link = path.with_suffix('.link')
                link.symlink_to(path)
                with patch.object(sample, 'OWNER_POLICY', link), self.assertRaises(OSError):
                    sample.owner_reserve()

    def test_native_account_must_confirm_included_usage_even_with_credits(self):
        now = time.time()
        sample.verify_included_usage(native_limits(), 17, now)
        for permission in (None, False, 1):
            report = native_limits()
            report['ordinaryUsageAllowed'] = permission
            report['rateLimits']['credits'] = dict(hasCredits=True, balance='1000')
            with self.assertRaises(ValueError):
                sample.verify_included_usage(report, 17, now)
        for changes in (dict(spendControlReached=True), dict(spendControlReached=None),
                        dict(rateLimitReachedType='rate_limit_reached'), dict(primary=None),
                        dict(planType='self_serve_business_usage_based'),
                        dict(individualLimit=dict(remainingPercent=0, resetsAt=now+60)),
                        dict(secondary=dict(windowDurationMins=300, usedPercent=100, resetsAt=now+60))):
            report = native_limits()
            report['rateLimits'].update(changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                sample.verify_included_usage(report, 17, now)
        for changes in (dict(usedPercent=83), dict(usedPercent=100), dict(resetsAt=now-1)):
            report = native_limits()
            report['rateLimits']['primary'].update(changes)
            with self.assertRaises(ValueError):
                sample.verify_included_usage(report, 17, now)

    def test_budget_cannot_outlive_shortest_observation(self):
        self.assertEqual(sample.budget_valid_for(self.body, self.now, 3), 5)
        night = dict(**self.stamp, contractVersion='overnight-credit-checkpoint-v1',
                     stopLaunchingMoreTurns=False)
        self.body['weeklyCredits']['overnight'] = night
        night['expiresAt'] = (self.now + dt.timedelta(seconds=2)).isoformat()
        self.assertEqual(sample.budget_valid_for(self.body, self.now, 3), 2)
        night['stopLaunchingMoreTurns'] = True
        with self.assertRaises(ValueError):
            sample.budget_valid_for(self.body, self.now, 3)

    def test_stale_unknown_or_exhausted_allowance_is_a_hold(self):
        with patch.object(sample, 'owner_reserve', return_value=3), \
                patch.object(sample.http.client, 'HTTPConnection') as http:
            response = http.return_value.getresponse.return_value
            response.status = 200
            normal = self.body['normalAllowance']
            for changes in (dict(normalAllowance=normal | dict(fresh=False)),
                            dict(admission=dict(stopLaunchingMoreTurns=True)),
                            dict(observedAt=(self.now - dt.timedelta(seconds=60)).isoformat()),
                            dict(normalAllowance=normal | dict(weekly=self.week | dict(usedPercent=97))),
                            dict(normalAllowance=normal | dict(shortWindowStatus='unknown')),
                            dict(normalAllowance=normal | dict(shortWindow=self.week | dict(usedPercent=100)))):
                response.read.return_value = json.dumps(self.body | changes).encode()
                with self.subTest(changes=changes), self.assertRaises(sample.Rejected):
                    sample.host_budget_deadline()
            for raw in (b'{', b'{}', b'x' * 65537):
                response.read.return_value = raw
                with self.assertRaises(sample.Rejected):
                    sample.host_budget_deadline()
            http.return_value.request.side_effect = TimeoutError()
            with self.assertRaises(sample.Rejected):
                sample.host_budget_deadline()


class WorkerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        fixture = fixtures.BindingTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.db = sqlite3.connect(self.root / 'source', isolation_level=None)
        self.addCleanup(self.db.close)
        fixture.db.commit()
        fixture.db.backup(self.db)
        self.cache = sqlite3.connect(self.root / 'cache', isolation_level=None)
        self.addCleanup(self.cache.close)
        sample.prepare(self.cache)
        self.ids = fixture.session, fixture.execution
        self.thread = fixture.thread
        self.models = {self.thread: 'gpt-6.1-sol'}
        (self.root / 'end').write_text(str(fixture.binding()[2]))
        sample.enqueue(self.db, self.cache, *self.ids)

    def start(self):
        (self.root / 'models').write_text(json.dumps(self.models))
        self.monitor = child('monitor', self.root)
        self.addCleanup(self.stop)

    def stop(self):
        self.monitor.stdin.close()
        self.monitor.wait(timeout=8)
        self.monitor.stdout.close()
        self.assertEqual(self.monitor.returncode, 0)

    def wait(self, predicate):
        deadline = time.monotonic() + 12
        while not predicate():
            self.assertIsNone(self.monitor.poll())
            self.assertLess(time.monotonic(), deadline, self.calls())
            time.sleep(.04)

    def calls(self):
        path = self.root / 'calls'
        return path.read_text().splitlines() if path.exists() else []

    def events(self):
        if not (self.root / 'diagnostics.sqlite').exists():
            return []
        db = sqlite3.connect(self.root / 'diagnostics.sqlite')
        try:
            return [row[0] for row in db.execute('SELECT event FROM events ORDER BY rowid')]
        except sqlite3.OperationalError:
            return []
        finally:
            db.close()

    def listen(self):
        (self.root / 'host').touch()
        path = self.root / 'host.sock'
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.addCleanup(listener.close)
        listener.bind(str(path))
        path.chmod(0o600)
        listener.listen(1)
        listener.settimeout(5)
        return listener

    def accept(self, listener):
        channel, _ = listener.accept()
        with channel:
            process = subprocess.Popen(
                [sys.executable, '-I', '-B', str(Path(__file__).resolve()), 'host', str(self.root)],
                stdin=channel, stdout=channel, cwd=self.root)
        self.addCleanup(self.retire, process)
        return process

    def retire(self, process):
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=5)

    def test_host_only_grant_at_eight_preserves_queue_while_denied(self):
        listener = self.listen()
        (self.root / 'ninth').touch()
        self.start()
        self.wait(lambda: 'waiting_capacity' in self.events())
        (self.root / 'ninth').unlink()
        denied = self.accept(listener)
        self.assertNotEqual(denied.wait(timeout=5), 0)
        self.assertEqual(sample.lookup(self.db, self.cache, *self.ids), {'pending': True})
        self.assertFalse(self.calls())
        (self.root / 'granted').touch()
        self.accept(listener)
        self.wait(lambda: 'stored' in self.events())
        self.assertEqual(self.events().count('host_admitted'), 1)
        self.assertFalse((self.root / 'running').exists())
        self.assertEqual(sample.lookup(self.db, self.cache, *self.ids), {'text': self.models[self.thread]})
        self.assertFalse(sample.claim(self.cache, *self.ids))

    def test_monitor_holds_before_socket_and_worker_rechecks_before_claim(self):
        listener = self.listen()
        (self.root / 'granted').touch()
        (self.root / 'budget-held').touch()
        self.start()
        self.wait(lambda: 'waiting_budget' in self.events())
        listener.settimeout(0.2)
        with self.assertRaises(TimeoutError):
            listener.accept()
        (self.root / 'host-budget-held').touch()
        (self.root / 'budget-held').unlink()
        listener.settimeout(8)
        self.assertEqual(self.accept(listener).wait(timeout=5), 0)
        self.assertGreaterEqual(self.events().count('waiting_budget'), 2)
        self.assertFalse(self.calls())
        self.assertNotIn('claimed', self.events())
        self.assertEqual(sample.lookup(self.db, self.cache, *self.ids), {'pending': True})

    def test_missing_included_permission_at_eight_never_loads_or_claims_thread(self):
        listener = self.listen()
        (self.root / 'granted').touch()
        (self.root / 'ordinary-unknown').touch()
        self.start()
        self.assertEqual(self.accept(listener).wait(timeout=6), 0)
        self.assertEqual([line.split()[1] for line in self.calls()],
                         ['initialize', 'account/read', 'account/rateLimits/read'])
        self.assertIn('waiting_budget', self.events())
        self.assertNotIn('claimed', self.events())
        self.assertEqual(sample.lookup(self.db, self.cache, *self.ids), {'pending': True})

    def test_budget_revocation_cancels_without_replay(self):
        listener = self.listen()
        (self.root / 'granted').touch()
        (self.root / 'silent').touch()
        self.start()
        self.accept(listener)
        self.wait(lambda: any(line.endswith(' thread/sample') for line in self.calls()))
        (self.root / 'budget-held').touch()
        self.wait(lambda: 'host_budget_lost' in self.events())
        self.wait(lambda: any(line.endswith(' thread/sample/cancel') for line in self.calls()))
        self.assertNotIn('stored', self.events())
        self.assertFalse(sample.claim(self.cache, *self.ids))

    def test_revoked_host_socket_cancels_silent_sample(self):
        listener = self.listen()
        (self.root / 'granted').touch()
        (self.root / 'silent').touch()
        self.start()
        self.accept(listener)
        self.wait(lambda: any(line.endswith(' thread/sample') for line in self.calls()))
        (self.root / 'host.sock').unlink()
        self.wait(lambda: 'host_revoked' in self.events())
        self.wait(lambda: any(line.endswith(' thread/sample/cancel') for line in self.calls()))
        self.assertNotIn('stored', self.events())
        self.assertFalse(sample.claim(self.cache, *self.ids))

    def test_host_rejects_non_monitor_and_concurrent_sampler(self):
        listener = self.listen()
        (self.root / 'granted').touch()
        (self.root / 'watch.lock').touch()
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
            client.connect(str(self.root / 'host.sock'))
            self.assertNotEqual(self.accept(listener).wait(timeout=5), 0)
        with patch.object(sample, 'STORE', self.root), sample.exclusive('sample.lock'):
            self.start()
            self.assertNotEqual(self.accept(listener).wait(timeout=5), 0)
            self.assertNotIn('claimed', self.events())
        self.accept(listener)
        self.wait(lambda: 'stored' in self.events())
        self.assertEqual(self.events().count('claimed'), 1)

    def test_monitor_refuses_user_owned_listener_and_honours_writer_policy(self):
        self.listen()
        with patch.object(sample, 'HOST_SOCKET', self.root / 'host.sock'), \
                patch.object(sample, 'inventory') as inventory:
            for setting in (b'1', b'0'):
                inventory.return_value = (8, setting, b'1', b'5621')
                self.assertIsNone(sample.host_preflight())
            inventory.return_value = (8, None, b'0', b'5621')
            with self.assertRaises(ValueError):
                sample.host_preflight()
            inventory.return_value = (8, None, b'1', b'5621')
            with self.assertRaises(ValueError):
                sample.HostConnection(sample.host_preflight())
            sample.HOST_SOCKET.chmod(0o666)
            with self.assertRaises(ValueError):
                sample.host_preflight()

    def test_system_manager_must_attest_worker_identity_and_limits(self):
        group = '/system.slice/vk-composer-prediction@0-123.service'
        facts = dict(FragmentPath='/etc/systemd/system/vk-composer-prediction@.service',
                     ControlGroup=group, MainPID=str(os.getpid()), ActiveState='active',
                     User='mcp', KillMode='control-group', MemoryMax='1073741824',
                     TasksMax='128', CPUQuotaPerSecUSec='1s', NoNewPrivileges='yes')
        with patch.object(Path, 'read_text', return_value='0::' + group), \
                patch.object(subprocess, 'check_output') as query:
            query.return_value = '\n'.join(f'{k}={v}' for k,v in facts.items())
            sample.verify_host_service()
            self.assertEqual(query.call_args.args[0][:3], ['/usr/bin/systemctl', '--system', 'show'])
            for key in facts:
                with self.subTest(key=key), self.assertRaises(ValueError):
                    query.return_value = '\n'.join(f'{k}={v}' for k,v in facts.items() if k != key)
                    sample.verify_host_service()

    def second_completion(self):
        session, execution, thread = uuid4(), uuid4(), str(uuid4())
        self.models[thread] = 'gpt-6.3-astra'
        self.db.execute('INSERT INTO sessions VALUES(?,1,"CODEX")', (session.bytes,))
        self.db.execute('INSERT INTO coding_agent_turns VALUES(?,?)', (execution.bytes, thread))
        self.db.execute("""INSERT INTO execution_processes SELECT ?,?,0,run_reason,2,
            started_at,completed_at,status,executor_action FROM execution_processes""",
            (execution.bytes, session.bytes))
        sample.enqueue(self.db, self.cache, session, execution)
        return session, execution, thread

    def test_shared_backlog_reuses_then_releases_the_counted_slot(self):
        session, execution, thread = self.second_completion()
        (self.root / 'shared').touch()
        self.start()
        self.wait(lambda: self.events().count('stored') == 2)
        self.wait(lambda: not (self.root / 'running').exists())
        self.assertEqual(self.events().count('shared_batch'), 1)
        self.assertEqual(self.events().count('worker_reused'), 1)
        self.assertEqual(len({line.split()[0] for line in self.calls()}), 1)
        self.assertEqual(sum(line.endswith(' thread/sample') for line in self.calls()), 2)
        self.assertEqual(sample.lookup(self.db, self.cache, session, execution),
                         {'text': self.models[thread]})

    def test_shared_backlog_yields_to_foreground_between_claims(self):
        session, execution, _ = self.second_completion()
        (self.root / 'shared').touch()
        (self.root / 'foreground').touch()
        self.start()
        self.wait(lambda: 'stored' in self.events())
        self.wait(lambda: 'waiting_capacity' in self.events() and not (self.root / 'running').exists())
        self.assertEqual(self.events().count('claimed'), 1)
        self.assertEqual(sample.lookup(self.db, self.cache, session, execution), {'pending': True})

    def test_eight_busy_lanes_wait_for_approval_then_reuse_with_different_models(self):
        session, execution, thread = self.second_completion()
        self.start()
        self.wait(lambda: 'waiting_capacity' in self.events())
        self.assertFalse(self.calls())
        self.assertEqual(self.cache.execute("SELECT count(*) FROM predictions WHERE state='waiting'").fetchone()[0], 2)
        (self.root / 'enabled').touch()
        self.wait(lambda: self.events().count('stored') == 2)
        self.assertEqual(len({line.split()[0] for line in self.calls()}), 1)
        methods = [line.split()[1] for line in self.calls()]
        self.assertEqual(methods.count('initialize'), 1)
        self.assertEqual(methods.count('account/rateLimits/read'), 2)
        self.assertEqual(self.events().count('dedicated_admitted'), 2)
        self.assertEqual(methods.count('thread/sample'), 2)
        self.assertEqual(methods.count('thread/unsubscribe'), 2)
        self.assertEqual(self.events().count('worker_reused'), 1)
        for ids, model in [(self.ids, self.models[self.thread]), ((session, execution), self.models[thread])]:
            for _ in range(2):
                self.assertEqual(sample.lookup(self.db, self.cache, *ids), {'text': model})
            self.assertFalse(sample.claim(self.cache, *ids))

    def test_writer_slot_honours_local_reserve_before_dispatch(self):
        (self.root / 'enabled').touch()
        (self.root / 'budget-held').touch()
        self.start()
        self.wait(lambda: 'waiting_budget' in self.events())
        self.assertFalse(self.calls())
        self.assertEqual(sample.lookup(self.db, self.cache, *self.ids), {'pending': True})
        (self.root / 'budget-held').unlink()
        self.wait(lambda: 'stored' in self.events())
        self.assertEqual(self.events().count('dedicated_admitted'), 1)

    def test_writer_slot_holds_before_loading_when_included_permission_unknown(self):
        (self.root / 'enabled').touch()
        (self.root / 'ordinary-unknown').touch()
        self.start()
        self.wait(lambda: 'waiting_budget' in self.events())
        self.assertEqual([line.split()[1] for line in self.calls()],
                         ['initialize', 'account/read', 'account/rateLimits/read'])
        self.assertNotIn('claimed', self.events())
        self.assertEqual(sample.lookup(self.db, self.cache, *self.ids), {'pending': True})

    def test_reservation_lost_between_dispatch_and_claim_preserves_waiting_job(self):
        (self.root / 'running').touch()
        with child('worker', self.root) as process:
            process.stdin.write(b''.join(item.bytes for item in self.ids))
            process.stdin.flush()
            self.assertNotEqual(process.wait(timeout=6), 0)
        self.assertEqual(sample.lookup(self.db, self.cache, *self.ids), {'pending': True})
        self.assertFalse(self.calls())
        self.assertNotIn('claimed', self.events())

    def test_unrelated_unit_cannot_serve_requests(self):
        with patch.object(Path, 'read_text', return_value='0::/user.slice/other.service'), \
                patch.object(sample, 'launch') as launch:
            with self.assertRaises(ValueError):
                sample.worker_loop(self.db, self.cache)
            launch.assert_not_called()

    def test_wrong_close_retires_child_and_keeps_validated_result_without_replay(self):
        (self.root / 'enabled').touch()
        (self.root / 'wrong-close').touch()
        self.start()
        self.wait(lambda: 'stored' in self.events())
        self.assertIn('worker_retired', self.events())
        self.assertIn('timeout:thread/unsubscribe', self.events())
        self.assertEqual(sample.lookup(self.db, self.cache, *self.ids), {'text': self.models[self.thread]})
        self.assertFalse(sample.claim(self.cache, *self.ids))

    def test_new_writer_cancels_inflight_sample(self):
        (self.root / 'enabled').touch()
        (self.root / 'silent').touch()
        self.start()
        self.wait(lambda: any(line.endswith(' thread/sample') for line in self.calls()))
        self.db.execute("UPDATE execution_processes SET status='running'")
        self.wait(lambda: 'changed_during_sample' in self.events())
        self.assertTrue(any(line.endswith(' thread/sample/cancel') for line in self.calls()))
        self.assertNotIn('stored', self.events())


if __name__ == '__main__':
    try:
        run_fixture(sys.argv[1], Path(sys.argv[2]))
    except BlockingIOError:
        if sys.argv[1] != 'host':
            raise
        sys.exit(2)
    except ValueError as error:
        if str(error) != 'unavailable':
            raise
        sys.exit(1)
