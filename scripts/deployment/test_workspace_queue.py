import sqlite3
import unittest
from uuid import uuid4

from workspace_queue import queued

MARKER = '⏳ DO NOT PROMPT — QUEUED · WAKEWATCH ARMED'


class QueueTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE workspaces(id, archived);
            CREATE TABLE sessions(id, workspace_id);
            CREATE TABLE execution_processes(id,session_id,status,completed_at,created_at,run_reason,dropped);
            CREATE TABLE coding_agent_turns(execution_process_id,summary,created_at);
            CREATE TABLE turn_github_sync_user_queue(session_id,workspace_id,state,data);
            CREATE TABLE workspace_launch_receipts(session_id,state);
        """)
        self.w, self.s = uuid4(), uuid4()
        self.db.execute('INSERT INTO workspaces VALUES (?,0)', (self.w.bytes,))
        self.db.execute('INSERT INTO sessions VALUES (?,?)', (self.s.bytes,self.w.bytes))

    def turn(self, time, summary, status='completed'):
        self.db.execute("INSERT INTO execution_processes VALUES (?,?,?,?,?,'codingagent',0)",
                        (time,self.s.bytes,status,time,time))
        self.db.execute('INSERT INTO coding_agent_turns VALUES (?,?,?)',(time,summary,time))

    def test_first_line_only_and_superseded(self):
        self.turn(1,'Example\n'+MARKER)
        self.assertFalse(list(queued(self.db)))
        self.turn(2,'**'+MARKER+'**\nprivate')
        self.assertEqual(list(queued(self.db)),[dict(id=str(self.w),session=str(self.s),completed=2)])
        self.turn(3,'Done')
        self.assertFalse(list(queued(self.db)))
        self.turn(4,MARKER,'failed')
        self.assertFalse(list(queued(self.db)))

    def test_capacity_and_holds(self):
        self.db.execute("""INSERT INTO turn_github_sync_user_queue
                         VALUES (?,?,'queued','{"wait_for_capacity":false}')""",(self.s.bytes,self.w.bytes))
        self.assertFalse(list(queued(self.db)))
        self.db.execute("""UPDATE turn_github_sync_user_queue SET data='{"wait_for_capacity":true}'""")
        self.assertEqual(len(list(queued(self.db))),1)
        self.db.execute("UPDATE turn_github_sync_user_queue SET state='dispatching'")
        self.assertFalse(list(queued(self.db)))
        self.db.execute("""UPDATE turn_github_sync_user_queue SET state='queued',
                        data='{"wait_for_capacity":true,"workspace_launch":true}'""")
        self.db.execute("INSERT INTO workspace_launch_receipts VALUES (?,'review')",(self.s.bytes,))
        self.assertFalse(list(queued(self.db)))
        self.db.execute("UPDATE workspace_launch_receipts SET state='capacity'")
        self.assertEqual(len(list(queued(self.db))),1)
        self.turn(1,MARKER,'running')
        self.assertFalse(list(queued(self.db)))
