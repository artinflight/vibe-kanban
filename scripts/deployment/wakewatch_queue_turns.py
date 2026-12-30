"""Settle only verified no-input queue events on the existing resource guard.

Use the existing review journal for audit and the native intent lock for races.
This never marks a workspace read, records delivery or changes any job.
"""
from contextlib import closing
from datetime import datetime, timezone
import fcntl
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import time
from uuid import UUID

import workspace_queue as queue
from wakewatch_queue_notes import reader


def candidate(db, wid, sid, eid, job):
    row = db.execute("""
        SELECT t.id,t.updated_at,t.summary,t.agent_message_id,p.completed_at,
               f.raw_bytes,f.raw_sha256,coalesce(i.version,0),
               (SELECT max(sequence) FROM workspace_review_events WHERE execution_process_id=p.id)
        FROM execution_processes p JOIN sessions s ON s.id=p.session_id
        JOIN workspaces w ON w.id=s.workspace_id
        JOIN coding_agent_turns t ON t.execution_process_id=p.id
        JOIN workspace_review_log_finalized f ON f.execution_id=p.id
        LEFT JOIN workspace_review_intent i ON i.workspace_id=s.workspace_id
        WHERE w.id=? AND s.id=? AND p.id=? AND NOT w.archived AND NOT p.dropped
          AND t.seen=0 AND p.run_reason='codingagent' AND p.status='completed'
          AND p.completed_at IS NOT NULL AND NOT coalesce(i.held,0)
          AND EXISTS (SELECT 1 FROM workspace_review_events r WHERE r.workspace_id=w.id
                      AND r.turn_id=t.id AND r.execution_process_id=p.id AND r.action='insert')
          AND NOT EXISTS (SELECT 1 FROM execution_processes x JOIN sessions y ON y.id=x.session_id
                          WHERE y.workspace_id=w.id AND NOT x.dropped AND
                          (x.status='running' OR (x.id!=p.id AND x.created_at>=p.created_at)))
          AND NOT EXISTS (SELECT 1 FROM turn_github_sync_user_queue WHERE workspace_id=w.id)
          AND NOT EXISTS (SELECT 1 FROM turn_github_sync_incoming WHERE workspace_id=w.id
                          AND state!='handled')
          AND NOT EXISTS (SELECT 1 FROM subagent_jobs a JOIN sessions b ON b.id=a.session_id
                          WHERE b.workspace_id=w.id AND a.status NOT IN ('completed','failed'))
    """, (wid, sid, eid)).fetchone()
    if not row or queue.manual_event(db, wid, eid):
        return
    text = (row[2] or '').strip()
    body, _, footer = text.partition('\n\n[Automatic GitHub checkpoint]\n')
    if footer and not any(footer.startswith(
            f'Git preservation {state}. Workspace: {UUID(bytes=wid)}. Turn: {UUID(bytes=eid)}. ')
            for state in ('pending','blocked','verified')):
        return
    if (not queue.MARKER.fullmatch(body.split('\n', 1)[0].strip())
            or job not in body or not queue.explicit_wait(body) or queue.needs_review(text)):
        return
    return row


def proof(logs, sid, eid, row):
    session = str(UUID(bytes=sid))
    path = logs / session[:2] / session / 'processes' / (str(UUID(bytes=eid))+'.jsonl')
    if not 0 < row[5] <= 64 * 1024 * 1024 or not path.is_file():
        return False
    answer = queue.terminal(logs, sid, eid).strip()
    if not answer or answer != row[2].partition('\n\n[Automatic GitHub checkpoint]\n')[0].strip():
        return False
    if path.stat().st_size != row[5]:
        return False
    with path.open('rb') as stream:
        digest = hashlib.sha256()
        for _ in range(1 + row[5] // 65536):
            digest.update(stream.read(65536))
        return digest.hexdigest() == row[6]


def active(jobs):
    return {(wid, sid, eid, job) for wid, sid, eid, job, armed, wake
            in queue.production(jobs) if armed and not wake}


def settle(db, key, before, jobs):
    # Expensive capture validation happened outside the short writer lock.
    wid, sid, eid, job = key
    db.execute('BEGIN IMMEDIATE')
    try:
        if not before or candidate(db, *key) != before or key not in active(jobs):
            return False
        now = datetime.now(timezone.utc).isoformat()
        result = db.execute("""
            UPDATE coding_agent_turns SET seen=1,updated_at=?
            WHERE id=? AND execution_process_id=? AND seen=0 AND updated_at=?
        """, (now, before[0], eid, before[1]))
        if result.rowcount != 1:
            return False
        receipt = db.execute("""
            SELECT old_seen,new_seen,old_updated_at,new_updated_at FROM workspace_review_events
            WHERE workspace_id=? AND session_id=? AND execution_process_id=? AND turn_id=?
              AND sequence>? ORDER BY sequence DESC LIMIT 1
        """, (wid, sid, eid, before[0], before[8])).fetchone()
        if receipt != (0, 1, before[1], now):
            raise ValueError('review journal did not confirm the exact marker')
        db.commit()
        return True
    finally:
        if db.in_transaction:
            db.rollback()


def admitted(config, eid, row):
    if row[4] >= config['since']:
        return True
    # Pin older handoffs to the same immutable capture, turn and intent.
    # Summary-only replay can change the event sequence and revision. The
    # current revision still has to match inside settle() after log proof.
    expected = config['backfill'].get(str(UUID(bytes=eid)))
    return expected == [row[0].hex(), row[6], row[7]]


def run(apply=False):
    root = Path(__file__).resolve().parent
    config = json.loads((root/'turns.json').read_text())
    path = queue.DATABASE.resolve(strict=True)
    if [str(path), path.stat().st_ino] != config['database']:
        raise ValueError('native database identity changed')
    holds = queue.RECEIPTS.parent/'report-receipts.sqlite'
    count = 0
    deadline = time.monotonic() + 8
    with closing(reader(path)) as initial:
        for key in sorted(active(queue.JOBS)):
            if count >= 12 or time.monotonic() >= deadline:
                break
            wid, sid, eid, job = key
            row = candidate(initial, *key)
            if not row or not admitted(config, eid, row) or not proof(queue.LOGS, sid, eid, row):
                continue
            with Path(str(holds)+'.lock').open('rb') as lock:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                with closing(reader(holds)) as review:
                    if review.execute('SELECT 1 FROM holds WHERE workspace_id=? AND held=1',
                                      (str(UUID(bytes=wid)),)).fetchone():
                        continue
                if apply:
                    with closing(sqlite3.connect(path.as_uri()+'?mode=rw', uri=True, timeout=.15)) as db:
                        if not settle(db, key, row, queue.JOBS):
                            continue
            count += 1
    return count


if __name__ == '__main__':
    apply = sys.argv[1:] == ['--apply']
    count = run(apply)
    if count or not apply:
        print('WakeWatch exact queue turns', 'settled' if apply else 'preview', count)
