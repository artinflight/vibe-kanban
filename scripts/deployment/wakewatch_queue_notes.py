"""Bounded reconciliation for the existing Dot publisher. No agent or job writes."""
from contextlib import closing
import fcntl
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import sys
from uuid import UUID

import workspace_queue as queue


def reader(path):
    db = sqlite3.connect(path.resolve(strict=True).as_uri() + '?mode=ro', uri=True, timeout=.2)
    db.execute('PRAGMA query_only=ON')
    db.execute('BEGIN')
    return db


def previous_controller(db, jobs, receipts, workspace, sid, job, prompt, created):
    """A queued follow-up lacks an execution-linked note of its own.

    Match a cancelled synchronous offer only via a digest-bound receipt,
    exact job reference, same project/app, and the immediately preceding
    execution in this session. A previous result never becomes routine.
    """
    digest = sha256(prompt.encode()).hexdigest()
    matches = receipts.execute("""
        SELECT receipt FROM followups WHERE session=? AND digest=? AND NOT uncertain
    """, (str(UUID(bytes=sid)), digest)).fetchall()
    if len(matches) != 1:
        return
    receipt = json.loads(matches[0][0])
    if receipt.get('status') != 'queued' or receipt.get('session_id') != str(UUID(bytes=sid)):
        return
    prior = db.execute("""
        SELECT p.id,strftime('%s',p.created_at),strftime('%s',p.completed_at),t.summary
        FROM execution_processes p JOIN coding_agent_turns t ON t.execution_process_id=p.id
        WHERE p.session_id=? AND p.created_at<? AND p.run_reason='codingagent'
          AND NOT p.dropped ORDER BY p.created_at DESC,p.rowid DESC LIMIT 1
    """, (sid, created)).fetchone()
    if not prior or not prior[2] or queue.decision(prior[3]) == 'yes':
        return
    refs = set(re.findall(r'\b[0-9a-f]{32}\b', prompt))
    candidates = jobs.execute("""
        SELECT old.id FROM jobs old JOIN production_wakes w ON w.job=old.id
        JOIN jobs new ON new.owner=old.owner AND new.id=?
        WHERE old.owner=? AND old.state='cancelled' AND w.status='controller'
          AND old.created>=? AND old.created<? AND old.created<new.created
          AND json_extract(old.spec,'$.project')=json_extract(new.spec,'$.project')
          AND json_extract(old.spec,'$.app')=json_extract(new.spec,'$.app')
    """, (job, workspace, int(prior[1]), int(prior[2])+1)).fetchall()
    if len(candidates) == 1 and candidates[0][0] in refs:
        return prior[0]


def reviewed_dispatches(db, wid, sid, before):
    """Only dispatches whose own completed report was read before the wait."""
    rows = db.execute("""
        SELECT p.id,t.summary,
               p.id=(SELECT id FROM execution_processes WHERE session_id=p.session_id
                     AND run_reason='codingagent' AND NOT dropped
                     ORDER BY created_at,rowid LIMIT 1) AS first_turn
        FROM execution_processes p JOIN coding_agent_turns t ON t.execution_process_id=p.id
        WHERE p.session_id=? AND p.run_reason='codingagent' AND NOT p.dropped
          AND t.seen=1 AND p.status='completed' AND p.completed_at<?
          AND EXISTS (SELECT 1 FROM workspace_review_events r
              WHERE r.workspace_id=? AND r.session_id=p.session_id
                AND r.execution_process_id=p.id AND r.turn_id=t.id
                AND r.old_seen=0 AND r.new_seen=1
                AND julianday(r.recorded_at)>=julianday(p.completed_at)
                AND julianday(r.recorded_at)<julianday(?))
        ORDER BY p.created_at DESC,p.rowid DESC
    """, (sid, before, wid, before))
    for execution, summary, first in rows:
        if summary and not queue.needs_review(summary) and not queue.manual_event(db, wid, execution):
            yield execution, 'start_workspace' if first else 'run_session_prompt'


def eligible(db, jobs, receipts, logs, after):
    active, _, _, _, verified = queue.handoffs(db, jobs, logs)
    bound = {(sid, eid): (wid, job) for wid,sid,eid,job,armed,wake in queue.production(jobs) if armed and not wake}
    with closing(reader(jobs)) as offers, closing(reader(receipts)) as journal:
        for sid, eid in sorted(active):
            if (sid, eid) not in bound:
                continue
            wid, job = bound[sid, eid]
            row = db.execute("""
                SELECT p.created_at,json_extract(p.executor_action,'$.typ.prompt'),
                       f.raw_bytes,f.raw_sha256
                FROM execution_processes p JOIN sessions s ON s.id=p.session_id
                JOIN coding_agent_turns t ON t.execution_process_id=p.id
                JOIN workspace_review_log_finalized f ON f.execution_id=p.id
                LEFT JOIN workspace_review_intent i ON i.workspace_id=s.workspace_id
                WHERE p.session_id=? AND s.workspace_id=? AND p.id=?
                  AND p.status='completed' AND NOT coalesce(i.held,0)
                  AND julianday(p.completed_at)>=julianday(?,'unixepoch')
                  AND NOT EXISTS (SELECT 1 FROM execution_processes x
                    JOIN sessions y ON y.id=x.session_id WHERE y.workspace_id=s.workspace_id
                    AND NOT x.dropped AND x.run_reason IN ('codingagent','setupscript','cleanupscript')
                    AND (x.created_at>p.created_at OR x.status='running'))
            """, (sid, wid, eid, after)).fetchone()
            if not row or queue.manual_event(db, wid, eid):
                continue
            # A finalized report may still be superseded or compacted. Only
            # acknowledge an exact, bounded, immutable capture on disk.
            session = str(UUID(bytes=sid))
            file = logs / session[:2] / session / 'processes' / (str(UUID(bytes=eid))+'.jsonl')
            if not file.is_file() or file.stat().st_size != row[2]:
                continue
            answer = queue.terminal(logs, sid, eid).strip()
            if (not queue.MARKER.fullmatch(answer.split('\n',1)[0].strip()) or
                    job not in answer or queue.needs_review(answer)):
                continue
            workspace = str(UUID(bytes=wid))
            yield workspace, session, str(UUID(bytes=eid)), file, row[2], row[3]
            # Both launch and follow-up dispatches can outlive their reports.
            # Only the verified handoff may qualify an older generated notice.
            if (sid, eid) in verified:
                for old, kind in reviewed_dispatches(db, wid, sid, row[0]):
                    yield workspace, session, str(UUID(bytes=old)), file, row[2], row[3], kind
            prior = previous_controller(db, offers, journal, workspace, sid, job, row[1] or '', row[0])
            if prior:
                yield workspace, session, str(UUID(bytes=prior)), file, row[2], row[3]


def selections(db, owner, targets, after):
    for workspace, session, execution, file, size, checksum, *required_kind in targets:
        kind = required_kind[0] if required_kind else None
        row = db.execute("""
            SELECT d.message,m.seq FROM dispatch_notes d JOIN messages m
              ON m.id=d.message AND m.thread=d.thread AND m.workspace=d.workspace
            JOIN dot_reply_state s ON s.message=d.message
            WHERE d.owner=? AND d.workspace=? AND d.session=? AND d.execution=?
              AND d.kind IN ('run_session_prompt','start_workspace') AND m.role='dot'
              AND (? IS NULL OR d.kind=?) AND m.created>=?
              AND s.updated=m.created AND s.seen=0 AND s.manual_unread=0
              AND s.attention_kind IS NULL
        """, (owner, workspace, session, execution, kind, kind, 0 if kind else after)).fetchone()
        if row and 0 < size <= 64 * 1024 * 1024:
            with file.open('rb') as log:
                digest = sha256()
                for _ in range(1 + size // 65536):
                    digest.update(log.read(65536))
                if digest.hexdigest() != checksum:
                    continue
            yield workspace, execution, row[0], row[1]


def reconcile(call, rows, apply):
    count = 0
    for wid, eid, mid, seq in rows:
        if count >= 12:
            break
        page = call('list_workspace_dot_notifications',
                    dict(workspace_id=wid, after=seq-1, through=seq, limit=1))
        notes = page['notifications']
        if len(notes) != 1:
            continue
        n = notes[0]
        if (n['execution_id'] != eid or n['message_id'] != mid or n['workspace_id'] != wid or
                n['seen'] or n['manual_unread'] or n['protected_reason'] or n['attention']['kind']):
            continue
        if apply:
            selected = {k:n[k] for k in ('thread_id','message_id','state_token')}
            result = call('acknowledge_dot_dispatch_notes', dict(workspace_id=wid,items=[selected]))
            if result['scope'] != 'selected_ids_only' or result['outcomes'][0]['outcome'] != 'acknowledged':
                continue
        count += 1
    return count


def main():
    # This runs only inside the publisher's existing authenticated unit.
    sys.path.insert(0, '/home/mcp/code/vibe-dot-connector')
    import sidechat_connector
    from connector import ROOT, owner
    after = float(Path(__file__).with_name('queue-notes.start').read_text())
    apply = (sys.argv[1:] == ['--apply'] and
             Path(__file__).with_name('queue-notes.enabled').is_file())
    if not apply:
        after = 0
    with closing(reader(queue.DATABASE)) as native:
        targets = list(eligible(native, queue.JOBS, queue.RECEIPTS, queue.LOGS, after))
    with closing(reader(ROOT/'threads.sqlite')) as notes:
        rows = list(selections(notes, owner(), targets, after))
    count = 0
    # The connector's own hold ledger is independent of native review intent.
    # Any unknown or changed state keeps the generated notice visible.
    if rows:
        holds = queue.RECEIPTS.parent/'report-receipts.sqlite'
        with Path(str(holds)+'.lock').open('rb') as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            with closing(reader(holds)) as review, closing(reader(queue.DATABASE)) as db:
                current = {(r[0], r[2]) for r in eligible(
                    db, queue.JOBS, queue.RECEIPTS, queue.LOGS, after)}
                rows = [r for r in rows if (r[0], r[1]) in current and not review.execute(
                    'SELECT 1 FROM holds WHERE workspace_id=? AND held=1', (r[0],)).fetchone()]
            count = reconcile(sidechat_connector.call, rows, apply)
    if not apply or count:
        print('WakeWatch queue receipts', 'applied' if apply else 'preview', count, 'eligible', len(targets))


if __name__ == '__main__':
    main()
