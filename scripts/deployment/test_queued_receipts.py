"""Local synthetic jobs, captures and Dot inventory. Never call a real publisher."""
import json
import sqlite3
import unittest
from uuid import uuid4
import test_wakewatch_attention
import workspace_queue as queue
import wakewatch_queue_notes as notes


class QueueReceiptTest(unittest.TestCase):
    def setUp(self):
        f = test_wakewatch_attention.WakeTest()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.f = f
        self.logs = f.path.parent
        self.jobs = self.logs/'jobs'
        self.job = uuid4().hex
        self.answer = '**⏳ DO NOT PROMPT — QUEUED · WAKEWATCH ARMED**\n'+self.job
        self.e = f.turn('10', self.answer, automatic=False)
        self.offer = sqlite3.connect(self.jobs)
        self.addCleanup(self.offer.close)
        self.offer.executescript('''
          CREATE TABLE jobs(id,owner,state,expires);
          CREATE TABLE production_wakes(job,binding,status,execution);
        ''')
        self.offer.execute("INSERT INTO jobs VALUES (?,?,'queued',4102444800)",(self.job,str(f.w)))
        self.offer.execute("INSERT INTO production_wakes VALUES (?,?,'armed',NULL)",(self.job,json.dumps(
            dict(workspace_id=str(f.w),session_id=str(f.s),origin=str(self.e)))))
        self.offer.commit()
        f.db.execute("CREATE TABLE workspace_review_events(workspace_id,execution_process_id,old_seen,new_seen)")

    def snapshot(self):
        return queue.snapshot(self.f.db, self.f.path, self.jobs, self.logs)

    def test_initial_and_manual_unread(self):
        wait, attention = self.snapshot()
        self.assertTrue(attention['quiet'] and attention['onlyRoutineUnread'])
        self.f.db.execute('INSERT INTO workspace_review_events VALUES (?,?,1,0)',(self.f.w.bytes,self.e.bytes))
        self.assertFalse(self.snapshot()[1]['onlyRoutineUnread'])
        self.f.turn('11','Actual completed work',automatic=False)
        self.assertEqual(self.snapshot(),[])

    def test_intervention_and_expiry(self):
        self.offer.execute("UPDATE jobs SET expires=1")
        self.offer.commit()
        self.assertTrue(self.snapshot()[0]['id'].startswith('wakewatch:'))
        self.f.db.execute("UPDATE coding_agent_turns SET summary=summary||?", ('\nHuman Needed:: Yes',))
        decision, = self.snapshot()
        self.assertTrue(decision['intervention'])
        self.assertFalse(decision['onlyRoutineUnread'])

    def test_checkpoint_then_real_final(self):
        self.f.db.execute("UPDATE coding_agent_turns SET summary='Completion:: Verified'")
        self.assertEqual(self.snapshot(),[])
        sid = str(self.f.s)
        folder = self.logs/sid[:2]/sid/'processes'
        folder.mkdir(parents=True)
        with (folder/(str(self.e)+'.jsonl')).open('w') as stream:
            for answer in (self.answer,'All files committed'):
                item = dict(type='agentMessage',phase='final_answer',text=answer)
                data = json.dumps(dict(method='turn/completed',params=dict(turn=dict(items=[item]))))
                for fragment in [data[:40],data[40:]+'\n']:
                    stream.write(json.dumps(dict(Stdout=fragment))+'\n')
                stream.flush()
                self.assertEqual(bool(self.snapshot()), answer == self.answer)

    def test_wake_actual_result_then_requeue(self):
        self.f.db.execute("UPDATE coding_agent_turns SET seen=1")
        eid = self.f.turn('11','Finished and delivered')
        self.offer.execute("UPDATE production_wakes SET execution=?,status='completed'",(str(eid),))
        self.offer.commit()
        self.assertEqual(self.snapshot(),[])
        self.f.db.execute("UPDATE coding_agent_turns SET summary=? WHERE execution_process_id=?",
                          (self.answer,eid.bytes))
        self.assertTrue(self.snapshot()[1]['quiet'])

    def test_protected_and_mismatched_state(self):
        note = dict(execution_id='e',message_id='m',thread_id='t',workspace_id='w',manual_unread=False,
                    protected_reason=None,seen=False,attention=dict(kind=None),state_token='token')
        writes = []
        def call(name,args):
            if name == 'list_workspace_dot_notifications':
                return dict(notifications=[note])
            writes.append(args)
            return dict(scope='selected_ids_only',outcomes=[dict(outcome='acknowledged')])
        rows = [('w','e','m',4)]
        for key, value in [('manual_unread',True),('seen',True),('attention',dict(kind='input')),
                           ('protected_reason','genuine_conversation'),('execution_id','other')]:
            old = note[key]
            note[key] = value
            self.assertEqual(notes.reconcile(call,rows,True),0)
            note[key] = old
        self.assertEqual(notes.reconcile(call,rows,False),1)
        self.assertEqual(writes,[])
        self.assertEqual(notes.reconcile(call,rows,True),1)
        self.assertEqual(writes,[dict(workspace_id='w',items=[dict(thread_id='t',message_id='m',state_token='token')])])

    def test_human_with_reason_wins_over_armed_job(self):
        self.f.db.execute("UPDATE coding_agent_turns SET summary=summary||?",
                          ('\nHuman Needed:: Yes — approval needed.',))
        item, = self.snapshot()
        self.assertTrue(item['intervention'])
        self.assertFalse(item['quiet'])
        self.assertEqual(queue.decision('Human Needed:: Yes — sign off.\nHuman Needed:: No  '),'no')
