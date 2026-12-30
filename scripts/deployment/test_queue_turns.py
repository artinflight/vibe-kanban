"""Exercise real journal transitions on isolated SQLite data. No live service calls."""
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from uuid import uuid4

import wakewatch_queue_turns as turns
import wakewatch_queue_notes as notes
import workspace_queue as queue


class QueueTurnTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.logs = Path(tmp.name)
        self.jobs = self.logs/'jobs'
        self.key = wid,sid,eid,job = (uuid4().bytes,uuid4().bytes,uuid4().bytes,uuid4().hex)
        self.offer = sqlite3.connect(self.jobs, isolation_level=None)
        self.addCleanup(self.offer.close)
        self.offer.executescript("""
            CREATE TABLE jobs(id,owner,state,expires);
            CREATE TABLE production_wakes(job,binding,status,execution);
        """)
        binding = dict(workspace_id=str(turns.UUID(bytes=wid)),session_id=str(turns.UUID(bytes=sid)),
                       origin=str(turns.UUID(bytes=eid)))
        self.offer.execute("INSERT INTO jobs VALUES (?,?,'queued',4102444800)",(job,binding['workspace_id']))
        self.offer.execute("INSERT INTO production_wakes VALUES (?,?,'armed',NULL)",(job,json.dumps(binding)))
        self.db = d = sqlite3.connect(':memory:',isolation_level=None)
        self.addCleanup(d.close)
        d.executescript("""
          CREATE TABLE workspaces(id,archived);
          CREATE TABLE sessions(id,workspace_id);
          CREATE TABLE execution_processes(id,session_id,status,completed_at,created_at,run_reason,dropped);
          CREATE TABLE coding_agent_turns(id,execution_process_id,summary,updated_at,agent_message_id,seen);
          CREATE TABLE workspace_review_intent(workspace_id,held,version);
          CREATE TABLE workspace_review_log_finalized(execution_id,raw_bytes,raw_sha256);
          CREATE TABLE turn_github_sync_user_queue(workspace_id);
          CREATE TABLE turn_github_sync_incoming(workspace_id,state);
          CREATE TABLE subagent_jobs(session_id,status);
        """)
        d.executescript((Path(__file__).resolve().parents[2]/'crates/db/migrations/20261002000000_add_workspace_review_journal.sql').read_text())
        d.execute('INSERT INTO workspaces VALUES (?,0)',(wid,))
        d.execute('INSERT INTO sessions VALUES (?,?)',(sid,wid))
        d.execute("INSERT INTO execution_processes VALUES (?,?,'completed','2026-01-02','2026-01-01','codingagent',0)",(eid,sid))
        d.execute("INSERT INTO workspace_review_intent VALUES (?,0,3)",(wid,))
        self.answer = '**⏳ DO NOT PROMPT — QUEUED · WAKEWATCH ARMED**\n'+job+'\n**No input needed.**'
        self.file = self.logs/binding['session_id'][:2]/binding['session_id']/'processes'/(binding['origin']+'.jsonl')
        self.file.parent.mkdir(parents=True)
        item = dict(type='agentMessage',phase='final_answer',text=self.answer)
        data = json.dumps(dict(method='turn/completed', params=dict(turn=dict(items=[item]))))
        self.file.write_text(json.dumps(dict(Stdout=data+'\n'))+'\n')
        digest = hashlib.sha256(self.file.read_bytes()).hexdigest()
        d.execute('INSERT INTO workspace_review_log_finalized VALUES (?,?,?)',(eid,self.file.stat().st_size,digest))
        summary = self.answer+'\n\n[Automatic GitHub checkpoint]\nGit preservation pending. Workspace: '+binding['workspace_id']+'. Turn: '+binding['origin']+'. Retained.'
        d.execute("INSERT INTO coding_agent_turns VALUES (?,?,?,'initial',NULL,0)",(uuid4().bytes,eid,summary))
        self.before = turns.candidate(d,*self.key)
        self.assertTrue(turns.proof(self.logs,sid,eid,self.before))

    def settle(self):
        return turns.settle(self.db,self.key,self.before,self.jobs)

    def test_only_target_and_replay(self):
        self.db.execute("INSERT INTO coding_agent_turns VALUES (?,?, 'Other report','other',NULL,0)",(uuid4().bytes,uuid4().bytes))
        self.assertTrue(self.settle())
        self.assertFalse(self.settle())
        self.assertEqual(self.db.execute('select seen from coding_agent_turns order by rowid').fetchall(),[(1,),(0,)])

    def test_machine_reassertion_vs_manual_unread(self):
        self.assertTrue(self.settle())
        self.db.execute('UPDATE coding_agent_turns SET seen=0')
        self.before = turns.candidate(self.db,*self.key)
        self.assertIsNotNone(self.before)
        self.assertTrue(self.settle())
        self.db.execute("UPDATE coding_agent_turns SET seen=0,updated_at='human'")
        self.assertIsNone(turns.candidate(self.db,*self.key))

    def test_mark_unread_on_unread(self):
        self.db.execute("UPDATE coding_agent_turns SET seen=0,updated_at='explicit'")
        self.assertIsNone(turns.candidate(self.db,*self.key))

    def test_manual_hold_and_changes_during_proof(self):
        for sql in ["UPDATE workspace_review_intent SET held=1",
                    "UPDATE workspace_review_intent SET version=version+1",
                    "UPDATE coding_agent_turns SET summary=summary||' Please approve.'",
                    "UPDATE execution_processes SET status='running'",
                    "INSERT INTO subagent_jobs SELECT id,'unresolved' FROM sessions",
                    "INSERT INTO turn_github_sync_user_queue SELECT id FROM workspaces",
                    "INSERT INTO execution_processes SELECT randomblob(16),id,'completed','2026-01-05','2026-01-04','codingagent',0 FROM sessions"]:
            with self.subTest(sql=sql):
                self.db.execute(sql)
                self.assertFalse(self.settle())
                self.tearDownFixture()

    def tearDownFixture(self):
        self.doCleanups()
        self.setUp()

    def test_pinned_replay_never_extends_to_another_revision_or_turn(self):
        row = self.before
        eid = self.key[2]
        config = dict(since='2099', backfill={
            str(turns.UUID(bytes=eid)): [row[0].hex(), row[6], row[7]]})
        self.assertTrue(turns.admitted(config,eid,row))
        self.assertFalse(turns.admitted(config,uuid4().bytes,row))
        self.assertTrue(self.settle())
        self.db.execute('UPDATE coding_agent_turns SET seen=0')
        self.assertTrue(turns.admitted(config,eid,turns.candidate(self.db,*self.key)))
        self.db.execute('UPDATE workspace_review_intent SET version=version+1')
        self.assertFalse(turns.admitted(config,eid,turns.candidate(self.db,*self.key)))

    def test_expired_or_unbound(self):
        self.offer.execute("UPDATE jobs SET state='expired'")
        self.assertFalse(self.settle())
        self.offer.execute("UPDATE jobs SET state='queued'")
        self.offer.execute("UPDATE production_wakes SET binding=NULL")
        self.assertFalse(self.settle())

    def test_incomplete_or_changed_capture(self):
        self.file.write_bytes(self.file.read_bytes().replace(b'input',b'other'))
        self.assertFalse(turns.proof(self.logs,*self.key[1:3],self.before))

    def test_real_report_patterns(self):
        for tail in ('No action needed from you.', '**No input needed.**', 'Human Needed:: No'):
            self.assertTrue(queue.explicit_wait(tail))
            for reason in ('Human Needed:: Yes — approve', 'You can review V1 now.',
                           '[Review the draft privately](https://example.invalid/draft)',
                           'The separate upload authorization remains pending.', 'Please confirm the choice.'):
                self.assertFalse(queue.explicit_wait(tail+'\n'+reason))

    def test_launch_needs_prior_review(self):
        wid,sid,eid,_ = self.key
        def launches():
            return list(notes.reviewed_dispatches(self.db,wid,sid,'2099-01-01'))
        self.assertEqual(launches(),[])
        self.assertTrue(self.settle())
        self.assertEqual(launches(),[(eid,'start_workspace')])
        self.db.execute("UPDATE coding_agent_turns SET seen=0,updated_at='manual'")
        self.assertEqual(launches(),[])

    def test_missing_audit_rolls_back(self):
        self.db.execute('DROP TRIGGER workspace_review_update')
        with self.assertRaises(ValueError):
            self.settle()
        self.assertEqual(self.db.execute('SELECT seen FROM coding_agent_turns').fetchone(),(0,))
