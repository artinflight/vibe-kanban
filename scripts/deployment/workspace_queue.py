"""Read only queue membership and automatic turn visibility for the Green frontend. Never emit message text."""
from contextlib import closing
import json
import time
from pathlib import Path
import re
import sqlite3
from uuid import UUID

DATABASE = Path.home() / '.local/share/vibe-kanban-green-xdg/vibe-kanban/db.v2.sqlite'
MARKER = re.compile(
    r'^(?:\*\*|__|`)?⏳\ufe0f? DO NOT PROMPT — QUEUED · WAKEWATCH ARMED(?:\*\*|__|`)?$'
)


def queued(db, handoffs=None):
    # Match the process selection used by WorkspaceSummary, including setup.
    rows = db.execute("""
        WITH ranked AS (
            SELECT s.workspace_id, p.id, p.status, p.completed_at, p.session_id,
                   row_number() OVER (PARTITION BY s.workspace_id ORDER BY p.created_at DESC, p.rowid DESC) AS n
            FROM execution_processes p JOIN sessions s ON p.session_id=s.id
            JOIN workspaces w ON w.id=s.workspace_id
            WHERE NOT w.archived AND NOT p.dropped
              AND p.run_reason IN ('codingagent','setupscript','cleanupscript')
        ), waiting AS (
            SELECT DISTINCT q.workspace_id FROM turn_github_sync_user_queue q
            LEFT JOIN workspace_launch_receipts l ON l.session_id=q.session_id
            WHERE q.state='queued' AND json_extract(q.data,'$.wait_for_capacity')=1
              AND (coalesce(json_extract(q.data,'$.workspace_launch'),0)=0
                   OR l.state IN ('pending','capacity','retrying'))
        )
        SELECT w.id, r.session_id, r.completed_at, r.id, q.workspace_id IS NOT NULL,
               (SELECT substr(t.summary,1,160) FROM coding_agent_turns t
                WHERE t.execution_process_id=r.id ORDER BY t.created_at DESC LIMIT 1)
        FROM workspaces w LEFT JOIN ranked r ON r.workspace_id=w.id AND r.n=1
        LEFT JOIN waiting q ON q.workspace_id=w.id
        WHERE NOT w.archived AND (r.status='completed' OR
            (q.workspace_id IS NOT NULL AND coalesce(r.status,'')!='running'))
    """)
    for workspace, session, completed, execution, capacity, summary in rows:
        first = (summary or '').strip().split('\n', 1)[0].strip()
        waiting = (session, execution) in handoffs if handoffs is not None else MARKER.fullmatch(first)
        if capacity or waiting:
            yield dict(id=str(UUID(bytes=workspace)),
                       session=str(UUID(bytes=session)) if session else None,
                       completed=completed)



# The connector reserves this provenance in its existing private receipt
# transaction. A workspace name or a prompt mentioning WakeWatch is not proof.
RECEIPTS = Path.home() / '.config/vibe-dot-connector/followup-receipts.sqlite'
DECISION = re.compile(r'^[ \t]*(?:\*\*)?Human Needed::[ \t]*(?:\*\*)?(yes|no)\b(?:\*\*)?(?:[ \t]*[—–:.,(-][^\n]*)?[ \t]*\r?$', re.I | re.M)


def origins(db, path):
    from contextlib import closing
    from hashlib import sha256
    ids = set()
    if path.is_file():
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=.1)) as journal:
            if journal.execute("SELECT 1 FROM sqlite_master WHERE name='wakewatch_origins'").fetchone():
                for sid, digest, raw, first in journal.execute("""
                    SELECT f.session, f.digest, f.receipt, o.reserved
                    FROM wakewatch_origins o JOIN followups f ON f.id=o.request_id
                """):
                    session = UUID(sid).bytes
                    receipt = json.loads(raw or '{}')
                    if receipt.get('session_id') != sid:
                        continue
                    if receipt.get('status') == 'started' and receipt.get('execution_id'):
                        ids.add((session, UUID(receipt['execution_id']).bytes))
                    elif receipt.get('status') in ('queued', 'restoring'):
                        # Never match a mixed manual batch or a later copied prompt.
                        candidate = db.execute("""
                            SELECT id,json_extract(executor_action,'$.typ.prompt')
                            FROM execution_processes WHERE session_id=? AND run_reason='codingagent'
                              AND julianday(created_at)>=julianday(?,'unixepoch')
                            ORDER BY created_at,rowid LIMIT 1
                        """, (session, first)).fetchone()
                        if candidate and sha256((candidate[1] or '').encode()).hexdigest() == digest:
                            ids.add((session, candidate[0]))
    # Only native acceptances since the web policy rollout count.
    ids.update(db.execute("""
        SELECT b.session_id,a.execution_id FROM storage_alert_batches b
        JOIN storage_alert_attempts a ON a.batch_id=b.batch_id
        WHERE a.state='accepted' AND a.execution_id IS NOT NULL
          AND julianday(a.created_at)>=julianday('2026-12-29T01:35:00Z')
    """))
    return ids



JOBS = Path.home() / '.local/state/aif-premiere/jobs.sqlite'
LOGS = DATABASE.parent / 'sessions'


def decision(text):
    matches = DECISION.findall(text or '')
    return matches[-1].lower() if matches else None


# A queue banner can accompany a deliverable or an independent decision.
# Preserve those even if the machine wait itself needs no input.
ACTION = re.compile(
    r'\[review\s+[^\]\n]+\]\(|'
    r'\b(?:you can review|(?:please|(?:can|could|would|will) you) (?:review|approve|confirm|choose|authorize|decide)|'
    r'(?:waiting (?:on|for)|need) your (?:input|feedback|sign[- ]off)|let me know (?:if|which|whether)|'
    r'(?:awaiting|pending|requires?|need(?:s)?) (?:your )?(?:review|approval|authorization|decision)|'
    r'(?:approval|authorization|decision) (?:is |remains )?(?:pending|required|needed)|'
    r'ready for (?:your )?review|review requested|your (?:approval|authorization|decision|input) is needed|action required)\b|'
    r'"disposition"\s*:\s*"needs_input"', re.I)
NO_INPUT = re.compile(
    r'^(?:no (?:user |human |further )?(?:input|action|permission|intervention|prompt)'
    r' (?:is )?(?:needed|required)(?: from you)?|nothing (?:is )?needed from you)[.!]?$',
    re.I)


def needs_review(text):
    body = re.sub(r'\bno (?:user |human )?action required\b', '', (text or '').replace('*', ''), flags=re.I)
    return decision(text) == 'yes' or bool(ACTION.search(body))


def explicit_wait(text):
    return not needs_review(text) and (decision(text) == 'no' or any(
        NO_INPUT.fullmatch(line.strip().strip('*_ ').strip())
        for line in re.split(r'\n|(?<=[.!])\s+', text)))


def manual_event(db, workspace, execution):
    # The native summary-change trigger sets seen=0 with the *same*
    # updated_at. A manual unread operation advances the revision, including
    # an explicit mark while already unread. Never infer intent from timing.
    try:
        return bool(db.execute("""
            SELECT 1 FROM workspace_review_events
            WHERE workspace_id=? AND execution_process_id=? AND action='update'
              AND new_seen=0 AND (old_updated_at IS NOT new_updated_at OR old_updated_at IS NULL)
            LIMIT 1""", (workspace, execution)).fetchone())
    except sqlite3.OperationalError:
        # Legacy review journals cannot distinguish a replay from a manual mark.
        return bool(db.execute("""
            SELECT 1 FROM workspace_review_events WHERE workspace_id=?
              AND execution_process_id=? AND old_seen=1 AND new_seen=0 LIMIT 1
        """, (workspace, execution)).fetchone())


def terminal(logs, sid, eid):
    # Only the last actual final answer counts. A later turn may deliver
    # finished work in this very same execution. Never search raw prompt text.
    session = str(UUID(bytes=sid))
    file = logs / session[:2] / session / 'processes' / (str(UUID(bytes=eid))+'.jsonl')
    try:
        with file.open('rb') as stream:
            size = stream.seek(0, 2)
            start = max(0, size - 196608)
            stream.seek(start)
            lines = stream.read(196608).splitlines()[int(start > 0):]
        stdout = ''.join(json.loads(line).get('Stdout', '') for line in lines)
        answer = ''
        for line in stdout.splitlines():
            if not line.startswith('{'):
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            params = event.get('params', {})
            if event.get('method') == 'turn/completed':
                items = params.get('turn', {}).get('items', [])
            elif event.get('method') == 'item/completed':
                items = [params.get('item', {})]
            else:
                continue
            for item in items:
                if item.get('type') == 'agentMessage' and item.get('phase') == 'final_answer':
                    answer = item.get('text', '')
        return answer
    except (OSError, AttributeError, ValueError, TypeError):
        return ''


def production(path):
    if not path.is_file():
        return
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=.08)) as jobs:
        for job, owner, state, expires, raw, status, resumed in jobs.execute("""
                SELECT j.id,j.owner,j.state,j.expires,w.binding,w.status,w.execution
                FROM production_wakes w JOIN jobs j ON j.id=w.job WHERE w.binding IS NOT NULL"""):
            try:
                binding = json.loads(raw)
                if owner != binding['workspace_id'] or not re.fullmatch('[0-9a-f]{32}', job):
                    continue
                yield (UUID(owner).bytes, UUID(binding['session_id']).bytes,
                       UUID(binding['origin']).bytes, job,
                       state == 'queued' and status == 'armed' and expires > time.time(),
                       UUID(resumed).bytes if resumed else None)
            except (KeyError, TypeError, AttributeError, ValueError):
                continue


def handoffs(db, jobs, logs):
    # Bind the exact session and execution, independently of who started it.
    # Historical handoffs can stay quiet without keeping the workspace queued.
    active, routine, resumed, blocked, verified = set(), set(), set(), set(), set()
    bound = {}
    try:
        for workspace, sid, eid, job, waiting, wake in production(jobs):
            bound.setdefault((workspace, sid, eid), {})[job] = waiting and not wake
            if wake:
                resumed.add((sid, wake))
    except (sqlite3.Error, OSError):
        pass
    for workspace, sid, eid, summary in db.execute("""
          WITH candidates(id) AS (
            SELECT execution_process_id FROM coding_agent_turns WHERE seen=0
            UNION
            SELECT (SELECT x.id FROM execution_processes x WHERE x.session_id=s.id
                    AND NOT x.dropped AND x.run_reason='codingagent'
                    ORDER BY x.created_at DESC, x.rowid DESC LIMIT 1)
            FROM sessions s JOIN workspaces w ON w.id=s.workspace_id WHERE NOT w.archived
          )
          SELECT s.workspace_id,p.session_id,p.id,t.summary FROM candidates c
          CROSS JOIN execution_processes p ON p.id=c.id
          JOIN sessions s ON s.id=p.session_id
          JOIN coding_agent_turns t ON t.execution_process_id=p.id
          JOIN workspaces w ON w.id=s.workspace_id
          WHERE NOT w.archived AND NOT p.dropped AND p.run_reason='codingagent'
            AND p.status='completed'
    """):
        key = sid, eid
        jobs_for_turn = bound.get((workspace, sid, eid), {})
        text = (summary or '').strip()
        if not jobs_for_turn and not MARKER.fullmatch(text.split('\n', 1)[0].strip()):
            continue
        if needs_review(text):
            blocked.add(key)
            continue
        # Git preservation and goal bookkeeping can replace the stored answer.
        if jobs_for_turn and (not text or text.startswith(('Completion::', '[Automatic GitHub checkpoint]'))):
            text = terminal(logs, sid, eid).strip()
        if needs_review(text):
            blocked.add(key)
            continue
        if not MARKER.fullmatch(text.split('\n', 1)[0].strip()):
            continue
        matched = [armed for job, armed in jobs_for_turn.items() if job in text]
        if jobs_for_turn and not matched:
            continue
        routine.add(key)
        if not jobs_for_turn or any(matched):
            active.add(key)
        # Only an explicit, current, job-bound wait can defer earlier activity.
        # A quoted banner, stale summary or an automatic resume is insufficient.
        if any(matched) and explicit_wait(text):
            body = text.partition('\n\n[Automatic GitHub checkpoint]\n')[0].strip()
            if body == terminal(logs, sid, eid).strip():
                verified.add(key)
    return active, routine, resumed, blocked, verified


def earlier_replies(db, workspace, sid, eid, unread, automatic, logs, holds):
    """Defer badges only for original replies followed up in this conversation.

    Never acknowledge these reports. Their ordinary visibility returns when
    the wait ends. Require a complete journal and exact final answers, and
    bound the work done inside a sidebar refresh.
    """
    if not unread or len(unread) > 12:
        return False
    try:
        with closing(sqlite3.connect(holds.resolve().as_uri()+'?mode=ro', uri=True, timeout=.08)) as review:
            if review.execute('SELECT 1 FROM holds WHERE workspace_id=? AND held=1',
                              (str(UUID(bytes=workspace)),)).fetchone():
                return False
        for previous in unread:
            row = db.execute("""
                SELECT t.summary, next.id FROM execution_processes p
                JOIN coding_agent_turns t ON t.execution_process_id=p.id
                JOIN execution_processes next ON next.id=(
                    SELECT x.id FROM execution_processes x
                    WHERE x.session_id=p.session_id AND NOT x.dropped
                      AND x.run_reason='codingagent' AND x.created_at>p.created_at
                    ORDER BY x.created_at,x.rowid LIMIT 1)
                WHERE p.id=? AND p.session_id=? AND NOT p.dropped
                  AND p.run_reason='codingagent' AND p.status='completed'
                  AND p.completed_at<next.created_at AND t.updated_at<next.created_at
                  AND next.created_at<=(SELECT created_at FROM execution_processes WHERE id=?)
                  AND next.status='completed'
                  AND json_extract(next.executor_action,'$.typ.type')='CodingAgentFollowUpRequest'
                  AND EXISTS (SELECT 1 FROM workspace_review_events r
                      WHERE r.workspace_id=? AND r.execution_process_id=p.id
                        AND r.turn_id=t.id AND r.action='insert' AND r.new_seen=0)
                  AND NOT EXISTS (SELECT 1 FROM workspace_review_events r
                      WHERE r.execution_process_id=p.id AND r.action!='insert')
            """, (previous, sid, eid, workspace)).fetchone()
            if not row or (sid, row[1]) in automatic or needs_review(row[0]):
                return False
            body = (row[0] or '').partition('\n\n[Automatic GitHub checkpoint]\n')[0].strip()
            if (not body or re.search(r'\?(?:\s|$)', body)
                    or body != terminal(logs, sid, previous).strip()):
                return False
        return True
    except (OSError, sqlite3.Error):
        return False


def attention(db, ids, blocked, logs, verified, automatic, holds):
    # Examine accepted automatic executions and verified handoffs. Summary
    # text is evaluated here and never sent to the browser.
    if not ids:
        return
    by_workspace = {}
    for session, execution in ids:
        row = db.execute("""
            SELECT s.workspace_id, t.summary FROM execution_processes p
            JOIN sessions s ON s.id=p.session_id
            JOIN coding_agent_turns t ON t.execution_process_id=p.id
            WHERE p.id=? AND p.session_id=? AND p.run_reason='codingagent'
              AND NOT p.dropped AND (t.seen=0 OR NOT EXISTS (
                SELECT 1 FROM execution_processes newer WHERE newer.session_id=p.session_id
                AND newer.run_reason='codingagent' AND NOT newer.dropped AND newer.created_at>p.created_at))
        """, (execution,session)).fetchone()
        if not row:
            continue
        workspace, summary = row
        if (summary or '').startswith(('Completion::', '[Automatic GitHub checkpoint]')) and not decision(summary):
            summary = terminal(logs, session, execution)
        human = (session, execution) in blocked or needs_review(summary)
        by_workspace.setdefault(workspace, {})[execution] = human
    for workspace, decisions in by_workspace.items():
        latest = db.execute("""
            SELECT p.id,p.session_id,p.status,p.completed_at,p.run_reason
            FROM sessions s JOIN execution_processes p ON p.session_id=s.id
            WHERE s.workspace_id=? AND NOT p.dropped AND
                  p.run_reason IN ('codingagent','setupscript','cleanupscript')
            ORDER BY p.created_at DESC, p.rowid DESC LIMIT 1
        """, (workspace,)).fetchone()
        if not latest:
            continue
        eid, sid, status, completed, reason = latest
        if reason == 'cleanupscript':
            prior = db.execute("""
                SELECT id FROM execution_processes WHERE session_id=? AND NOT dropped
                AND run_reason='codingagent' ORDER BY created_at DESC,rowid DESC LIMIT 1
            """, (sid,)).fetchone()
            if prior:
                eid = prior[0]
        unseen = {row[0] for row in db.execute("""
            SELECT p.id FROM sessions s JOIN execution_processes p ON p.session_id=s.id
            JOIN coding_agent_turns t ON t.execution_process_id=p.id
            WHERE s.workspace_id=? AND t.seen=0
        """, (workspace,))}
        held = db.execute("SELECT held FROM workspace_review_intent WHERE workspace_id=?", (workspace,)).fetchone()
        manual = held and held[0]
        if not manual and unseen and db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='workspace_review_events'").fetchone():
            manual = any(manual_event(db, workspace, key) for key in unseen)
        only = bool(unseen) and not manual and all(decisions.get(key) is False for key in unseen)
        # A routine latest turn can already be seen while older replies
        # still contribute to the workspace-wide unread bit.
        earlier = unseen - decisions.keys()
        defer = (not manual and (sid, eid) in verified and reason == 'codingagent'
                 and status == 'completed' and decisions.get(eid) is False
                 and not any(decisions[key] for key in unseen & decisions.keys())
                 and earlier_replies(db, workspace, sid, eid, earlier, automatic, logs, holds))
        if eid in decisions or only:
            yield dict(id='wakewatch:'+str(UUID(bytes=workspace)), session=str(UUID(bytes=sid)),
                       status=status, completed=completed, onlyRoutineUnread=only,
                       deferEarlierUnread=defer,
                       quiet=decisions.get(eid) is False, intervention=decisions.get(eid) is True)


def snapshot(db, path=RECEIPTS, jobs=JOBS, logs=LOGS):
    try:
        active, routine, resumed, blocked, verified = handoffs(db, jobs, logs)
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return list(queued(db))
    output = list(queued(db, active))
    try:
        automatic = origins(db, path)
        if not path.is_file():
            verified = set()
    except (sqlite3.Error, OSError, ValueError, TypeError):
        automatic = set()
        verified = set()
    # A production resume that actually finished the work is a real result.
    # A requeue is independently classified by its own terminal handoff.
    try:
        output.extend(attention(db, (automatic - resumed) | routine | blocked,
                                blocked, logs, verified, automatic | resumed,
                                path.parent/'report-receipts.sqlite'))
    except (sqlite3.Error, OSError, ValueError, TypeError):
        pass
    return output


def read_snapshot():
    with closing(sqlite3.connect(DATABASE.resolve(strict=True).as_uri() + '?mode=ro',
                                 uri=True, timeout=0.3)) as connection:
        connection.execute('PRAGMA query_only=ON')
        connection.execute('BEGIN')
        return snapshot(connection)


if __name__ == '__main__':
    print(json.dumps(read_snapshot()))
