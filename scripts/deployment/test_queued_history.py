"""A settled queue handoff with earlier unread replies and Dot dispatches."""
import json
import sqlite3
import unittest
from uuid import UUID, uuid4

import test_queue_turns
import wakewatch_queue_notes as notes
import workspace_queue as queue


class QueuedHistoryTest(unittest.TestCase):
    def setUp(self):
        fixture = test_queue_turns.QueueTurnTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.f = fixture
        self.wid, self.sid, self.eid, _ = fixture.key
        self.assertTrue(fixture.settle())
        self.db = fixture.db
        self.db.executescript("""
            ALTER TABLE execution_processes ADD COLUMN executor_action TEXT
              DEFAULT '{"typ":{"type":"CodingAgentFollowUpRequest"}}';
            ALTER TABLE coding_agent_turns ADD COLUMN created_at;
            ALTER TABLE turn_github_sync_user_queue ADD COLUMN session_id;
            ALTER TABLE turn_github_sync_user_queue ADD COLUMN data;
            ALTER TABLE turn_github_sync_user_queue ADD COLUMN state;
            CREATE TABLE workspace_launch_receipts(session_id,state);
            CREATE TABLE storage_alert_batches(session_id,batch_id);
            CREATE TABLE storage_alert_attempts(batch_id,execution_id,state,created_at);
        """)
        self.journal = fixture.logs/'receipts'
        receipts = sqlite3.connect(self.journal)
        receipts.execute("CREATE TABLE followups(session,digest,uncertain,receipt)")
        receipts.close()
        self.holds = sqlite3.connect(fixture.logs/'report-receipts.sqlite', isolation_level=None)
        self.addCleanup(self.holds.close)
        self.holds.execute('CREATE TABLE holds(workspace_id,held)')

    def earlier(self, day, answer='Revision finished.', session=None):
        eid = uuid4()
        sid = session or self.sid
        date = f'2025-12-{day:02}'
        self.db.execute("""
            INSERT INTO execution_processes(id,session_id,status,completed_at,created_at,run_reason,dropped)
            VALUES (?,?,'completed',?,?,'codingagent',0)
        """, (eid.bytes, sid, date+'T10:10', date+'T10:00'))
        self.db.execute("""
            INSERT INTO coding_agent_turns(id,execution_process_id,summary,updated_at,seen)
            VALUES (?,?,?,?,0)
        """, (uuid4().bytes,eid.bytes,answer,date+'T10:11'))
        item = dict(type='agentMessage',phase='final_answer',text=answer)
        data = json.dumps(dict(method='item/completed',params=dict(item=item)))
        self.f.file.with_name(str(eid)+'.jsonl').write_text(json.dumps(dict(Stdout=data+'\n'))+'\n')
        return eid.bytes

    def view(self):
        rows = queue.snapshot(self.db, self.journal, self.f.jobs, self.f.logs)
        return next(r for r in rows if r['id'].startswith('wakewatch:'))

    def test_settled_handoff_preserves_original_replies(self):
        for day in range(1,4):
            self.earlier(day)
        self.db.execute('PRAGMA query_only=ON')
        self.assertTrue(self.view()['deferEarlierUnread'])
        self.assertFalse(self.view()['onlyRoutineUnread'])
        self.assertEqual(self.db.execute('SELECT sum(seen),count(*) FROM coding_agent_turns').fetchone(), (1,4))
        self.f.offer.execute('UPDATE jobs SET expires=1')
        self.assertFalse(self.view()['deferEarlierUnread'])

    def test_independent_review_and_other_session(self):
        self.earlier(1)
        self.earlier(2, 'Please approve the upload.')
        self.assertFalse(self.view()['deferEarlierUnread'])
        self.db.execute('UPDATE coding_agent_turns SET seen=1')
        other = uuid4().bytes
        self.db.execute('INSERT INTO sessions VALUES (?,?)', (other,self.wid))
        self.earlier(3, session=other)
        self.assertFalse(self.view()['deferEarlierUnread'])

    def test_holds_and_manual_unread_even_when_already_unread(self):
        old = self.earlier(1)
        self.holds.execute('INSERT INTO holds VALUES (?,1)',(str(UUID(bytes=self.wid)),))
        self.assertFalse(self.view()['deferEarlierUnread'])
        self.holds.execute('UPDATE holds SET held=0')
        self.db.execute('UPDATE workspace_review_intent SET held=1')
        self.assertFalse(self.view()['deferEarlierUnread'])
        self.db.execute('UPDATE workspace_review_intent SET held=0')
        self.assertTrue(self.view()['deferEarlierUnread'])
        self.db.execute("UPDATE coding_agent_turns SET seen=0,updated_at='2025-12-02' WHERE execution_process_id=?", (old,))
        self.assertFalse(self.view()['deferEarlierUnread'])

    def test_earlier_question_is_still_visible(self):
        self.earlier(1, 'Which version should I use?')
        self.assertFalse(self.view()['deferEarlierUnread'])

    def test_no_unverified_or_automatic_followup(self):
        self.earlier(1)
        self.db.execute('INSERT INTO storage_alert_batches VALUES (?,1)', (self.sid,))
        self.db.execute("INSERT INTO storage_alert_attempts VALUES (1,?,'accepted','2026-12-30')", (self.eid,))
        self.assertFalse(self.view()['deferEarlierUnread'])
        self.db.execute('DELETE FROM storage_alert_attempts')
        self.f.file.write_text('')
        self.assertFalse(self.view()['deferEarlierUnread'])

    def test_only_reviewed_followup_dispatches(self):
        self.earlier(1)
        reviewed = self.earlier(2)
        decision = self.earlier(3, 'Human Needed:: Yes — choose a version.')
        self.db.execute('UPDATE coding_agent_turns SET seen=1 WHERE execution_process_id IN (?,?)',
                        (reviewed,decision))
        self.db.execute("UPDATE workspace_review_events SET recorded_at='2025-12-10' WHERE new_seen=1")
        def targets():
            return list(notes.eligible(self.db,self.f.jobs,self.journal,self.f.logs,0))
        rows = targets()
        self.assertEqual([(r[2],r[6:]) for r in rows], [
            (str(UUID(bytes=self.eid)), ()), (str(UUID(bytes=reviewed)), ('run_session_prompt',))])
        dot = sqlite3.connect(':memory:')
        self.addCleanup(dot.close)
        dot.executescript("""
            CREATE TABLE dispatch_notes(owner,workspace,session,execution,kind,message,thread);
            CREATE TABLE messages(id,thread,workspace,role,seq,created);
            CREATE TABLE dot_reply_state(message,updated,seen,manual_unread,attention_kind);
        """)
        wid,sid,execution = rows[1][:3]
        dot.execute("INSERT INTO dispatch_notes VALUES ('owner',?,?,?,'run_session_prompt','m','t')",
                    (wid,sid,execution))
        dot.execute("INSERT INTO messages VALUES ('m','t',?,'dot',1,2)", (wid,))
        dot.execute("INSERT INTO dot_reply_state VALUES ('m',2,0,0,NULL)")
        def select():
            return list(notes.selections(dot,'owner',rows,100))
        self.assertEqual(select(),[(wid,execution,'m',1)])
        dot.execute("UPDATE dot_reply_state SET manual_unread=1")
        self.assertFalse(select())
        dot.execute("UPDATE dot_reply_state SET manual_unread=0,attention_kind='approval'")
        self.assertFalse(select())
        self.db.execute("UPDATE workspace_review_events SET recorded_at='2026-01-05' WHERE new_seen=1")
        self.assertEqual(len(targets()),1)
