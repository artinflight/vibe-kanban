"""Synthetic turns and connector receipts. No Vibe writer or network."""
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from uuid import uuid4

from workspace_queue import snapshot
import test_workspace_queue


class WakeTest(unittest.TestCase):
    def setUp(self):
        fixture = test_workspace_queue.QueueTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.db, self.s, self.w = fixture.db, fixture.s, fixture.w
        self.db.executescript("""
            ALTER TABLE execution_processes ADD COLUMN executor_action;
            ALTER TABLE coding_agent_turns ADD COLUMN seen DEFAULT 0;
            CREATE TABLE workspace_review_intent(workspace_id,held);
            CREATE TABLE storage_alert_batches(session_id,batch_id);
            CREATE TABLE storage_alert_attempts(batch_id,execution_id,state,created_at);
        """)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/'journal'
        self.log = sqlite3.connect(self.path)
        self.addCleanup(self.log.close)
        self.log.executescript("""
            CREATE TABLE followups(id,session,digest,receipt);
            CREATE TABLE wakewatch_origins(request_id,reserved);
        """)

    def turn(self, name, text='', automatic=True, queued=False, prompt='same', status='completed'):
        eid = uuid4()
        self.db.execute("INSERT INTO execution_processes VALUES (?,?,?,?,?,'codingagent',0,?)",
                        (eid.bytes,self.s.bytes,status,name,'2026-12-29 02:00:'+name,json.dumps({'typ':{'prompt':prompt}})))
        self.db.execute("INSERT INTO coding_agent_turns VALUES (?,?,?,0)",(eid.bytes,text,name))
        if automatic:
            self.log.execute('INSERT INTO wakewatch_origins VALUES (?,0)',(name,))
            receipt = dict(session_id=str(self.s),status='queued' if queued else 'started',
                           execution_id=None if queued else str(eid))
            self.log.execute('INSERT INTO followups VALUES (?,?,?,?)',
                             (name,str(self.s),hashlib.sha256(b'same').hexdigest(),json.dumps(receipt)))
            self.log.commit()
        return eid

    def view(self):
        self.db.execute('PRAGMA query_only=ON')
        try:
            return snapshot(self.db,self.path,self.path.parent/"jobs",self.path.parent)
        finally:
            self.db.execute('PRAGMA query_only=OFF')

    def test_manual_then_automatic(self):
        self.turn('01', 'Human Needed:: No', False)
        self.assertFalse(self.view())
        self.turn('02','private summary text')
        row, = self.view()
        self.assertTrue(row['quiet'])
        self.assertFalse(row['onlyRoutineUnread'])
        self.assertNotIn('private summary text',json.dumps(row))
        self.assertEqual(self.db.execute("SELECT sum(seen),count(*) FROM coding_agent_turns").fetchone(),(0,2))

    def test_late_decision_and_manual_next(self):
        self.turn('01','Human Needed:: Yes\nHuman Needed:: No')
        self.assertTrue(self.view()[0]['onlyRoutineUnread'])
        self.db.execute("UPDATE coding_agent_turns SET summary='Human Needed:: Yes'")
        self.assertTrue(self.view()[0]['intervention'])
        self.assertFalse(self.view()[0]['quiet'])
        self.turn('02','copy',False)
        self.assertFalse(self.view())

    def test_manual_hold(self):
        self.turn('01',status='failed')
        self.db.execute('INSERT INTO workspace_review_intent VALUES (?,1)',(self.w.bytes,))
        self.assertFalse(self.view()[0]['onlyRoutineUnread'])
        self.assertTrue(self.view()[0]['quiet'])

    def test_queue_and_replay(self):
        self.turn('01',queued=True)
        self.assertTrue(self.view()[0]['quiet'])
        self.turn('02',automatic=False)
        self.assertFalse(self.view())

    def test_mixed_queue(self):
        self.turn('01',queued=True,prompt='same plus manual')
        self.assertFalse(self.view())

    def test_native_receipt(self):
        eid=self.turn('01',automatic=False)
        self.db.execute("INSERT INTO storage_alert_batches VALUES (?,1)",(self.s.bytes,))
        self.db.execute("INSERT INTO storage_alert_attempts VALUES (1,?,'accepted','2026-12-28')",(eid.bytes,))
        self.assertFalse(self.view())
        self.db.execute("UPDATE storage_alert_attempts SET created_at='2026-12-30'")
        self.assertTrue(self.view()[0]['quiet'])

    def test_running_then_complete(self):
        self.turn('01',status='running')
        self.assertTrue(self.view()[0]['quiet'])
        self.db.execute("UPDATE execution_processes SET status='completed'")
        self.assertTrue(self.view()[0]['onlyRoutineUnread'])

    def test_wrong_session(self):
        self.turn('01')
        self.log.execute("UPDATE followups SET session=?",(str(uuid4()),))
        self.log.commit()
        self.assertFalse(self.view())
