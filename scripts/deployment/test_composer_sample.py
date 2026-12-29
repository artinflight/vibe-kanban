"""Offline eligibility and protocol tests. No native account, files or processes."""
import json
import sqlite3
import tempfile
from pathlib import Path
import time
import unittest
from uuid import uuid4

from composer_sample import RELEASE, allow_concurrent_reads, Completions, claim, enqueue, finish, lookup, prepare, source, suggest


class BindingTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript("""
          CREATE TABLE execution_processes(id,session_id,dropped,run_reason,created_at,
            started_at,completed_at,status,executor_action);
          CREATE TABLE coding_agent_turns(execution_process_id,agent_session_id);
          CREATE TABLE sessions(id,workspace_id,executor);
          CREATE TABLE workspaces(id,archived,worktree_deleted);
          CREATE TABLE scratch(id,scratch_type,payload);
          CREATE TABLE subagent_jobs(session_id,status);
          INSERT INTO workspaces VALUES(1,0,0);
          INSERT INTO scratch VALUES(X'000000000000000000000000000000c9','UI_PREFERENCES',
            '{"data":{"expanded":{"native-composer-predictions":true}}}');
        """)
        self.session, self.execution, self.thread = uuid4(), uuid4(), str(uuid4())
        self.db.execute("INSERT INTO sessions VALUES(?,1,'CODEX')", (self.session.bytes,))
        self.db.execute("INSERT INTO coding_agent_turns VALUES(?,?)", (self.execution.bytes,self.thread))
        self.db.execute("""INSERT INTO execution_processes VALUES(?,?,0,'codingagent',1,
          datetime('now','-20 seconds'),datetime('now'),'completed',
          '{"typ":{"type":"CodingAgentInitialRequest","executor_config":{"executor":"CODEX"}}}')""",
          (self.execution.bytes, self.session.bytes))

    def binding(self):
        return source(self.db, self.session, self.execution)

    def test_legacy_followup_needs_original_vibe_binding_in_same_session(self):
        from composer_sample import owns_legacy_thread
        later = uuid4()
        self.db.execute("""INSERT INTO execution_processes SELECT ?,session_id,0,'codingagent',2,
            started_at,completed_at,status,json_set(executor_action,'$.typ.type',
            'CodingAgentFollowUpRequest','$.typ.session_id',?) FROM execution_processes""",
            (later.bytes, self.thread))
        args = self.db, self.session, later, self.thread
        self.assertTrue(owns_legacy_thread(*args))
        self.assertFalse(owns_legacy_thread(self.db, self.session, later, str(uuid4())))
        self.db.execute("UPDATE execution_processes SET session_id=? WHERE id=?",
                        (uuid4().bytes, self.execution.bytes))
        self.assertFalse(owns_legacy_thread(*args))

    def test_initial_and_resumed_binding(self):
        self.assertEqual(self.binding()[0], self.thread)
        self.db.execute('UPDATE coding_agent_turns SET agent_session_id=NULL')
        self.db.execute("""UPDATE execution_processes SET executor_action=json_set(executor_action,
            '$.typ.type','CodingAgentFollowUpRequest','$.typ.session_id',?)""", (self.thread,))
        self.assertEqual(self.binding()[0], self.thread)

    def test_return_to_active_chat_and_isolated_preference(self):
        self.db.execute("""UPDATE execution_processes SET started_at=datetime('now','-20 minutes'),
                           completed_at=datetime('now','-17 minutes')""")
        self.db.execute("""INSERT INTO scratch VALUES(X'00000000000000000000000000000001',
                         'UI_PREFERENCES','{}')""")
        self.assertEqual(self.binding()[0], self.thread)
        self.db.execute("DELETE FROM scratch WHERE id=X'000000000000000000000000000000c9'")
        with self.assertRaises(ValueError):
            self.binding()

    def test_skip_unavailable_and_stale(self):
        for change in [
            "UPDATE scratch SET payload='{}'",
            "UPDATE execution_processes SET status='running'",
            "UPDATE execution_processes SET dropped=1",
            "UPDATE sessions SET executor='other'",
            "UPDATE workspaces SET archived=1",
            """INSERT INTO execution_processes SELECT 0,session_id,0,'codingagent',2,
                  started_at,NULL,'running',executor_action FROM execution_processes""",
            """UPDATE execution_processes SET executor_action=json_set(executor_action,'$.typ.capacity','held')""",
        ]:
            with self.subTest(change=change):
                self.db.execute('SAVEPOINT original')
                self.db.execute(change)
                with self.assertRaises(ValueError):
                    self.binding()
                self.db.execute('ROLLBACK TO original')
                self.db.execute('RELEASE original')


    def cache(self):
        cache = sqlite3.connect(':memory:', isolation_level=None)
        self.addCleanup(cache.close)
        prepare(cache)
        return cache

    def test_busy_commit_rolls_back_then_monitor_can_recover(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'predictions.sqlite'
            writer = sqlite3.connect(path, isolation_level=None, timeout=0.01)
            reader = sqlite3.connect(path, isolation_level=None, timeout=0.01)
            try:
                prepare(writer)
                reader.execute('BEGIN')
                reader.execute('SELECT * FROM predictions').fetchall()
                with self.assertRaisesRegex(sqlite3.OperationalError, 'locked'):
                    enqueue(self.db, writer, self.session, self.execution)
                self.assertFalse(writer.in_transaction)
                reader.rollback()
                enqueue(self.db, writer, self.session, self.execution)
                self.assertTrue(claim(writer, self.session, self.execution))
            finally:
                writer.close()
                reader.close()

    def test_monitor_can_save_while_a_device_is_reading(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'predictions.sqlite'
            writer = sqlite3.connect(path, isolation_level=None, timeout=0.01)
            reader = sqlite3.connect(path, isolation_level=None, timeout=0.01)
            try:
                prepare(writer)
                allow_concurrent_reads(writer)
                reader.execute('BEGIN')
                reader.execute('SELECT * FROM predictions').fetchall()
                ids = self.session, self.execution
                enqueue(self.db, writer, *ids)
                self.assertTrue(claim(writer, *ids))
                finish(writer, *ids, 'Check the change.')
                reader.rollback()
                self.assertEqual(lookup(self.db, reader, *ids), {'text': 'Check the change.'})
                self.assertFalse(claim(writer, *ids))
            finally:
                writer.close()
                reader.close()

    def test_permanent_shared_preview_hidden_by_draft_and_setting(self):
        self.db.execute("""UPDATE execution_processes SET started_at=datetime('now','-91 days'),
                           completed_at=datetime('now','-90 days')""")
        c = self.cache()
        ids = self.session, self.execution
        enqueue(self.db, c, *ids)
        self.assertTrue(claim(c, *ids))
        self.assertFalse(claim(c, *ids))
        self.assertEqual(lookup(self.db, c, *ids), {'pending': True})
        finish(c, *ids, "What about mobile?")
        for _ in range(2):
            enqueue(self.db, c, *ids)
            self.assertEqual(lookup(self.db, c, *ids), {'text': 'What about mobile?'})
            self.assertFalse(claim(c, *ids))
        self.db.execute("""INSERT INTO scratch SELECT id,'DRAFT_FOLLOW_UP','{"data":{"message":"draft"}}' FROM sessions""")
        self.assertEqual(lookup(self.db, c, *ids), {})
        self.db.execute("DELETE FROM scratch WHERE scratch_type='DRAFT_FOLLOW_UP'")
        self.assertEqual(lookup(self.db, c, *ids)['text'], 'What about mobile?')
        self.db.execute("UPDATE scratch SET payload='{}'")
        with self.assertRaises(ValueError):
            lookup(self.db, c, *ids)

    def test_completion_without_browser_and_no_backfill(self):
        cache = self.cache()
        tracker = Completions(self.db)
        tracker.scan(self.db, cache)
        self.assertEqual(cache.execute('SELECT count(*) FROM predictions').fetchone()[0], 0)
        self.db.execute("UPDATE execution_processes SET status='running'")
        # A separate production writer advances data_version.
        tracker.version = None
        tracker.scan(self.db, cache)
        self.db.execute("UPDATE execution_processes SET status='completed'")
        tracker.version = None
        tracker.scan(self.db, cache)
        self.assertTrue(claim(cache, self.session, self.execution))
        self.db.execute("""INSERT INTO execution_processes SELECT ?,session_id,0,'codingagent',2,
                  started_at,NULL,'running',executor_action FROM execution_processes""", (uuid4().bytes,))
        tracker.version = None
        tracker.scan(self.db, cache)
        finish(cache, self.session, self.execution, "Stale")
        self.assertEqual(cache.execute('SELECT count(*) FROM predictions').fetchone()[0], 0)

    def test_failed_or_interrupted_and_abstention(self):
        for status in ['failed', 'killed']:
            cache = self.cache()
            self.db.execute("UPDATE execution_processes SET status=?", (status,))
            ids = self.session, self.execution
            enqueue(self.db, cache, *ids)
            self.assertTrue(claim(cache, *ids))
            finish(cache, *ids)
            self.assertEqual(lookup(self.db, cache, *ids), {})
            self.assertFalse(claim(cache, *ids))


class ReaderPriorityTests(unittest.TestCase):
    def setUp(self):
        from composer_sample import ReaderPriority
        self.queue = ReaderPriority()
        self.cache = sqlite3.connect(':memory:', isolation_level=None)
        self.addCleanup(self.cache.close)
        prepare(self.cache)
        self.rows = [(uuid4().bytes, uuid4().bytes) for _ in range(6)]
        self.cache.executemany("INSERT INTO predictions VALUES(?,?,'waiting',NULL)", self.rows)

    def observe(self, row, *events, view='12345678'):
        self.queue.observe((*row, view, events))

    def test_open_chat_only_promotes_existing_unclaimed_reply(self):
        self.observe((self.rows[2][0], uuid4().bytes), 'request')
        self.assertEqual(self.queue.choose(self.cache), (self.rows[0], False))
        self.observe(self.rows[2], 'request', 'pending')
        self.assertEqual(self.queue.choose(self.cache), (self.rows[2], True))
        self.cache.execute("UPDATE predictions SET state='started' WHERE session=?", self.rows[2][:1])
        self.assertEqual(self.queue.choose(self.cache), (self.rows[0], False))
        self.assertEqual(self.cache.execute("SELECT count(*) FROM predictions").fetchone()[0], 6)

    def test_multiple_devices_and_lost_cancellation(self):
        from unittest.mock import patch
        with patch('composer_sample.time.monotonic', return_value=100) as clock:
            self.observe(self.rows[3], 'request')
            self.observe(self.rows[3], 'request', view='abcdef12')
            self.observe(self.rows[3], 'cancelled')
            self.assertEqual(self.queue.choose(self.cache), (self.rows[3], True))
            self.observe(self.rows[3], 'hidden', view='abcdef12')
            self.assertEqual(self.queue.choose(self.cache), (self.rows[0], False))
            self.observe(self.rows[2], 'request', 'blocked_draft')
            self.assertEqual(self.queue.choose(self.cache), (self.rows[0], False))
            self.observe(self.rows[2], 'request')
            clock.return_value = 116
            self.assertEqual(self.queue.choose(self.cache), (self.rows[0], False))

    def test_capacity_hold_does_not_consume_priority_or_starve_older_replies(self):
        for row in self.rows[1:]:
            self.observe(row, 'request')
        for _ in range(20):
            self.assertEqual(self.queue.choose(self.cache), (self.rows[1], True))
        for index in [1, 2, 3, 0, 4]:
            row, promoted = self.queue.choose(self.cache)
            self.assertEqual(row, self.rows[index])
            self.queue.dispatched(promoted)
            self.cache.execute("UPDATE predictions SET state='done' WHERE session=?", row[:1])


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        now = int(time.time())
        self.binding = ('thread', now-20, now)
        self.calls = []
        self.responses = {
            'initialize': dict(userAgent='codex/' + RELEASE.name),
            'account/read': dict(account=dict(type='chatgpt')),
            'config/read': dict(config=dict(features=dict(view_image=False, shell_tool=False, plugins=False,
                                                           hooks=False, multi_agent=False))),
            'thread/read': dict(thread=dict(id='thread', originator='vibe-codex-executor',
                                             modelProvider='openai', model='gpt-6.1-sol')),
            'thread/goal/get': dict(goal=None),
            'thread/resume': dict(model='gpt-6.1-sol', modelProvider='openai',
                                  thread=dict(id='thread',turns=[]),
                                  initialTurnsPage=dict(data=[dict(id='turn', status='completed',
                                                                   completedAt=now)])),
            'thread/sample': dict(sourceTurnId='turn', responseId='response', text='Check the preview.'),
        }

    def send(self, **message):
        self.assertEqual(message, dict(method='initialized'))

    def call(self, method, **params):
        self.calls.append(method)
        if method == 'thread/resume':
            self.assertEqual(params['config'], {'features.goals': False})
        if method == 'thread/sample':
            self.assertEqual(params['expectedTurnId'], 'turn')
            self.assertEqual(params['threadSource'], 'composer_predictions')
            self.assertEqual(params['effort'], 'low')
            self.assertTrue(params['disableMcp'])
        return self.responses[method]

    def test_one_sample(self):
        self.assertEqual(suggest(self, self.binding, lambda: None), 'Check the preview.')
        self.assertEqual(self.calls.count('thread/sample'), 1)

    def test_legacy_root_requires_positive_ownership(self):
        thread = self.responses['thread/read']['thread']
        thread['originator'] = 'codex-tui'
        for origin, proof, parent in [('codex-tui', False, None), ('other', True, None),
                                      ('codex-tui', True, 'parent')]:
            thread.update(originator=origin, parentThreadId=parent)
            with self.assertRaises(ValueError):
                suggest(self, self.binding, lambda: None, legacy_owner=lambda: proof)
            self.assertNotIn('thread/resume', self.calls)
        thread.update(originator='codex-tui', parentThreadId=None)
        self.assertEqual(suggest(self, self.binding, lambda: None, legacy_owner=lambda: True),
                         'Check the preview.')
        self.assertEqual(self.calls.count('thread/sample'), 1)

    def test_mismatched_release_cannot_read_thread(self):
        self.responses['initialize']['userAgent'] = 'codex/incorrect'
        with self.assertRaises(ValueError):
            suggest(self, self.binding, lambda: None)
        self.assertEqual(self.calls, ['initialize'])

    def test_paused_goal_is_read_only_and_sampled_once(self):
        goal = {'status': 'paused', 'updatedAt': 123}
        self.responses['thread/goal/get']['goal'] = goal
        self.assertEqual(suggest(self, self.binding, lambda: None), 'Check the preview.')
        self.assertEqual(self.calls, [
            'initialize', 'account/read', 'config/read', 'thread/read',
            'thread/goal/get', 'thread/resume', 'thread/goal/get',
            'thread/sample', 'thread/goal/get',
        ])
        self.assertEqual(goal, {'status': 'paused', 'updatedAt': 123})

    def test_paused_goal_change_prevents_sampling_or_delivery(self):
        from unittest.mock import patch

        original = self.call
        for stage, changed in [('thread/resume', {'status': 'active'}),
                               ('thread/resume', None),
                               ('thread/sample', {'status': 'paused', 'updatedAt': 456})]:
            with self.subTest(stage=stage, changed=changed):
                self.calls.clear()
                self.responses['thread/goal/get']['goal'] = {'status': 'paused', 'updatedAt': 123}

                def change(method, **params):
                    if method == stage:
                        self.responses['thread/goal/get']['goal'] = changed
                    return original(method, **params)

                with patch.object(self, 'call', side_effect=change):
                    with self.assertRaisesRegex(ValueError, 'paused_goal_changed'):
                        suggest(self, self.binding, lambda: None)
                self.assertEqual(self.calls.count('thread/sample'), int(stage == 'thread/sample'))

    def test_only_complete_and_paused_goals_allow_resume(self):
        self.responses['thread/goal/get']['goal'] = {'status': 'complete'}
        self.assertEqual(suggest(self, self.binding, lambda: None), 'Check the preview.')
        for status in ('active', 'blocked', 'budgetLimited', 'unknown', None):
            with self.subTest(status=status):
                self.calls.clear()
                self.responses['thread/goal/get']['goal'] = {'status': status}
                with self.assertRaisesRegex(ValueError, 'goal_not_complete'):
                    suggest(self, self.binding, lambda: None)
                self.assertNotIn('thread/resume', self.calls)
                self.assertNotIn('thread/sample', self.calls)

    def test_suppress_non_chatgpt_and_rerouting(self):
        for field, path in [('account/read', ('account','type')), ('thread/resume', ('model',))]:
            row = self.responses[field]
            if len(path)==2:
                row = row[path[0]]
            previous = row[path[-1]]
            row[path[-1]] = 'other'
            with self.assertRaises(ValueError):
                suggest(self, self.binding, lambda: None)
            row[path[-1]] = previous
        self.assertNotIn('thread/sample', self.calls)

    def test_reject_non_predictions_and_wrong_turn(self):
        result = self.responses['thread/sample']
        for text in (None, '', 'NO_PREDICTION', 'a'*1001):
            result['text'] = text
            with self.assertRaises(ValueError):
                suggest(self, self.binding, lambda: None)
        result.update(text='Check preview', sourceTurnId='stale')
        with self.assertRaises(ValueError):
            suggest(self, self.binding, lambda: None)


class ShutdownTests(unittest.TestCase):
    def test_slow_exit_does_not_lose_the_completed_sample(self):
        from subprocess import TimeoutExpired
        from unittest.mock import Mock
        from composer_sample import stop_client

        child = Mock()
        child.wait.side_effect = [TimeoutExpired('fixture', 1.5), 0]
        stop_client(child)
        child.stdin.close.assert_called_once()
        child.kill.assert_called_once()
        self.assertEqual(child.wait.call_count, 2)


class DiagnosticTests(unittest.TestCase):
    def setUp(self):
        import composer_sample as m
        self.m = m
        self.binding = BindingTests()
        self.binding.setUp()
        self.addCleanup(self.binding.doCleanups)
        self.ids = self.binding.session, self.binding.execution
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.trace = m.Diagnostics()
        self.trace.open(Path(self.directory.name))
        self.addCleanup(self.trace.db.close)

    def events(self):
        return [r[0] for r in self.trace.db.execute('SELECT event FROM events ORDER BY rowid')]

    def test_rejects_unknown_events_and_wrong_bindings(self):
        import json
        db = self.binding.db
        frame = dict(session=str(self.ids[0]), execution=str(self.ids[1]), view='abcd1234')
        for events in [['private'], ['stored'], ['visible', 'secret'], ['visible']*9, [[]]]:
            self.trace.ingest(db, json.dumps(dict(frame, events=events)))
        self.trace.ingest(db, json.dumps(dict(frame, events=['visible'], session=str(uuid4()))))
        self.trace.record(*self.ids, 'a private message')
        self.assertEqual(self.events(), [])
        self.trace.ingest(db, json.dumps(dict(frame, events=['received','visible','accepted_tab'])))
        self.assertEqual(self.events(), ['received', 'visible', 'accepted_tab'])

    def test_seven_day_cutoff_and_separate_unique_count(self):
        from contextlib import redirect_stdout
        import io
        from unittest.mock import patch
        self.trace.record(*self.ids, 'stored')
        self.trace.db.execute('UPDATE events SET at_ms=at_ms-?', (7*86400000+1,))
        self.trace.record(*self.ids, 'served', '1234abcd')
        self.trace.record(*self.ids, 'served', 'abcd1234')
        self.trace.prune()
        self.assertEqual(self.events(), ['served', 'served'])
        out = io.StringIO()
        with patch.object(self.m,'STORE',Path(self.directory.name)), redirect_stdout(out):
            self.m.report()
        self.assertIn('served\t1\t2', out.getvalue())

    def test_successor_cancels_silent_prediction_before_its_response(self):
        from unittest.mock import Mock, patch
        m = self.m
        for method in ('thread/resume', 'thread/sample'):
            client = m.Client(Mock(), started=100)
            client.check_owner = Mock(side_effect=[None, m.Rejected('changed_during_sample')])
            with patch.object(m.time, 'monotonic', side_effect=[100, 100, 100.11]), \
                 patch.object(m.select, 'select', return_value=([], [], [])) as wait:
                with self.assertRaisesRegex(m.Rejected, 'changed_during_sample'):
                    client.call(method)
            self.assertAlmostEqual(wait.call_args.args[3], 0.1)
            sent = [json.loads(c.args[0])['method'] for c in client.process.stdin.write.call_args_list]
            self.assertEqual(sent, [method] + (['thread/sample/cancel'] if method == 'thread/sample' else []))

    def test_no_resume_after_new_writer_admission(self):
        from unittest.mock import Mock, patch
        m = self.m
        client = m.Client(Mock(), started=100)
        client.check_owner = Mock(side_effect=m.Rejected('changed_during_sample'))
        with patch.object(m.select, 'select', return_value=([], [], [])):
            with self.assertRaises(m.Rejected):
                client.call('thread/resume')
        client.process.stdin.write.assert_not_called()

    def check_capacity(self, count, *, samplers=0, settings=b'', approved=False,
                       preflight=True, admitted=False, dispatching=True, dedicated=False):
        from unittest.mock import patch
        m = self.m
        guards = b'\0'.join((b'VK_CODEX_BASE_COMMAND=' + bytes(m.LAUNCHER),
                             b'CODEX_HOME=' + bytes(m.CODEX),
                             b'VK_CODEX_MAX_ACTIVE_EXECUTIONS=8',
                             b'VK_USE_SYSTEMD_RUN=1', b'BACKEND_PORT=5621', settings))
        units = '\n'.join([m.UNIT] * samplers + ['other.service'] * count)
        with patch.object(Path, 'read_bytes', return_value=guards), \
             patch.object(m.subprocess, 'check_output', side_effect=[units, '123']), \
             patch.object(m, 'backend_allows_prediction_slot', return_value=approved):
            return m.capacity(preflight=preflight, admitted=admitted, dispatching=dispatching,
                              dedicated=dedicated)

    def test_warm_worker_requires_explicit_budget_even_with_spare_lanes(self):
        policy = dict(settings=b'VK_CODEX_MAX_ACTIVE_PREDICTIONS=1', approved=True)
        self.assertFalse(self.check_capacity(0))
        self.assertTrue(self.check_capacity(0, **policy))
        self.assertTrue(self.check_capacity(8, **policy))
        for occupied in (0, 6, 7, 8):
            worker = dict(dedicated=True, preflight=False, dispatching=False, samplers=1)
            self.assertTrue(self.check_capacity(occupied, **worker, **policy))
            for invalid in (dict(approved=False), dict(settings=b'')):
                with self.assertRaises(ValueError):
                    self.check_capacity(occupied, **worker, **(policy | invalid))
            with self.assertRaises(ValueError):
                self.check_capacity(occupied, **(worker | dict(samplers=2)), **policy)

    def test_persistent_worker_uses_existing_unit_and_isolation(self):
        from unittest.mock import patch
        m = self.m
        with patch.object(m.subprocess, 'Popen') as popen:
            m.dispatch(*self.ids, persistent=True)
        args = popen.call_args.args[0]
        self.assertIn('--unit=vk-exec-codex-composer.service', args)
        self.assertIn('--property=MemoryMax=1G', args)
        self.assertIn('--property=KillMode=control-group', args)
        self.assertIn('--property=TasksMax=128', args)
        self.assertIn('--property=RuntimeMaxSec=3600', args)
        self.assertEqual(args[-1], '--worker')
        self.assertNotIn(str(self.ids[0]), args)

    def test_reserved_slot_can_be_used_by_a_foreground_job_after_admission(self):
        self.check_capacity(6)
        self.check_capacity(6, samplers=1, preflight=False)
        self.check_capacity(7, samplers=1, preflight=False, admitted=True)
        with self.assertRaises(ValueError):
            self.check_capacity(7)
        with self.assertRaises(ValueError):
            self.check_capacity(7, samplers=1, preflight=False)
        with self.assertRaises(ValueError):
            self.check_capacity(8, samplers=1, preflight=False, admitted=True)

    def test_separate_budget_is_one_sampler_and_eight_workspaces(self):
        policy = dict(settings=b'VK_CODEX_MAX_ACTIVE_PREDICTIONS=1', approved=True)
        with self.assertRaises(ValueError):
            self.check_capacity(8, dispatching=False, **policy)
        for n in (0, 6, 7, 8):
            self.check_capacity(n, **policy)
            self.check_capacity(n, samplers=1, preflight=False, **policy)
            self.check_capacity(n, samplers=1, preflight=False, admitted=True, **policy)
            with self.assertRaises(ValueError):
                self.check_capacity(n, samplers=1, **policy)
            for invalid in (0, 2):
                with self.assertRaises(ValueError):
                    self.check_capacity(n, samplers=invalid, preflight=False, **policy)
        with self.assertRaises(ValueError):
            self.check_capacity(9, **policy)
        with self.assertRaises(ValueError):
            self.check_capacity(9, samplers=1, preflight=False, **policy)

    def test_missing_or_revoked_separate_budget_fails_closed(self):
        setting = b'VK_CODEX_MAX_ACTIVE_PREDICTIONS=1'
        for settings, approved in [(b'', True), (setting, False),
                                   (setting + b'0', True),
                                   (setting + b'\0VK_DISABLE_CODEX_EXECUTIONS=1', True)]:
            with self.assertRaises(ValueError):
                self.check_capacity(8, settings=settings, approved=approved)
            with self.assertRaises(ValueError):
                self.check_capacity(8, samplers=1, preflight=False, admitted=True,
                                    settings=settings, approved=approved)

    def test_health_probe_requires_direct_positive_confirmation(self):
        from unittest.mock import patch
        m = self.m
        with patch.object(m.http.client, 'HTTPConnection') as connect:
            self.assertFalse(m.backend_allows_prediction_slot(b''))
            self.assertFalse(m.backend_allows_prediction_slot(b'65536'))
            connect.assert_not_called()
            conn = connect.return_value
            response = conn.getresponse.return_value
            for status, header, expected in [(200, '1', True), (200, None, False),
                                             (200, '2', False), (302, '1', False)]:
                response.status = status
                response.getheader.return_value = header
                self.assertEqual(m.backend_allows_prediction_slot(b'5621'), expected)
            connect.assert_called_with('127.0.0.1', 5621, timeout=0.5)
            conn.request.assert_called_with('GET', '/api/health')
            conn.request.side_effect = TimeoutError()
            self.assertFalse(m.backend_allows_prediction_slot(b'5621'))
            self.assertEqual(conn.close.call_count, 5)

    def test_sample_deadline_and_unit_headroom(self):
        from unittest.mock import Mock, patch
        # A slow setup and resume must leave room for Codex's 30s sample.
        with patch.object(self.m.time, 'monotonic', return_value=111):
            client = self.m.Client(Mock(), started=100)
            with patch.object(self.m.select, 'select', return_value=([], [], [])) as wait:
                with self.assertRaises(TimeoutError):
                    client.call('thread/sample')
            self.assertEqual(wait.call_args.args[3], 31)
        self.assertIn(b'thread/sample/cancel', client.process.stdin.write.call_args.args[0])
        with patch.object(self.m.subprocess,'Popen') as popen:
            self.m.dispatch(*self.ids)
        self.assertIn('--property=RuntimeMaxSec=45', popen.call_args.args[0])
        self.assertEqual(45 - (client.deadline - client.started), 3)

    def test_timeout_and_rpc_error_are_distinct_and_do_not_record_content(self):
        from unittest.mock import Mock, patch
        m = self.m
        def fail(rpc, binding, recheck, *, legacy_owner):
            rpc.stage = 'thread/sample'
            raise failure('private reason')
        for failure, reason in [(TimeoutError,'timeout:thread/sample'),(m.RpcError,'rpc_error:thread/sample')]:
            cache=self.binding.cache()
            enqueue(self.binding.db,cache,*self.ids)
            with patch.object(m,'trace',self.trace), patch.object(m,'capacity'), \
                 patch.object(m,'SSD',Path(self.directory.name)), patch.object(m,'launch',return_value=Mock()), \
                 patch.object(m,'suggest',side_effect=fail):
                m.generate(self.binding.db,cache,*self.ids)
            self.assertEqual(self.events()[-2:],[reason,'no_prediction'])
