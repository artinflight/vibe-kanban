"""Guarded delivery through the existing Vibe follow-up endpoint."""

from contextlib import closing, contextmanager
from datetime import datetime
import hashlib
import http.client
import json
import os
import re
from pathlib import Path
import sqlite3
import stat
import subprocess
import urllib.error
import urllib.request
import uuid

import followup_checkout


JOURNAL = Path('/home/mcp/.config/vibe-dot-connector/followup-receipts.sqlite')
UUID = {'type': 'string', 'format': 'uuid'}
RECEIPT_TOOL = {
    'name': 'get_session_follow_up_receipt',
    'description': 'Read a saved connector follow-up receipt. An unknown outcome requires checking execution and queue custody. Never resend an uncertain prompt.',
    'inputSchema': {
        'type': 'object', 'properties': {'session_id': UUID, 'request_id': UUID},
        'required': ['session_id', 'request_id'], 'additionalProperties': False,
    },
    'annotations': {'readOnlyHint': True, 'destructiveHint': False, 'openWorldHint': False},
}

READINESS = {
    'ownership_changed': 'Vibe detected a changed workspace binding. Refresh the workspace and check its worktree ownership.',
    'owner_busy': 'The workspace already has a running owner. Wait for it to become idle.',
    'observation_unproven': 'Vibe requires reconciliation of the previous turn’s Git preservation observation.',
    'source_binding_missing': 'Vibe could not verify the repository checkpoint for this session.',
    'checkpoint_source_mismatch': 'The saved repository checkpoint differs from the current worktree.',
    'git_admission_blocked': 'Vibe requires review of the workspace Git admission report.',
    'repository_unavailable': 'Restore the reviewed repository binding before requesting another turn.',
    'publication_policy_missing': 'This launch requires an approved repository publication policy.',
    'inventory_invalid': 'Reconcile the repository inventory with the registered workspace binding.',
    'source_binding_changed': 'Refresh the native repository checkpoint after the source binding change.',
    'readiness_stale': 'Refresh the Git admission checkpoint while the workspace is idle.',
    'admission_failed': 'Vibe could not verify the Git admission checkpoint.',
    'admission_changed': 'The Git admission checkpoint changed. Refresh it after the workspace is idle.',
    'permissions_required': 'Vibe requires owner approval before this provider can start.',
    'cu_observation_unavailable': 'Vibe requires a current CodexUsage account observation.',
}
REJECTIONS = {
    401: ('authentication_required', 'Vibe authentication is required.'),
    402: ('payment_required', 'Vibe requires payment or spending authorization. Confirm the active budget hold.'),
    403: ('permission_denied', 'Vibe denied this operation. Check the account and workspace permissions.'),
    404: ('session_unavailable', 'Vibe could not find the session or follow-up endpoint.'),
    413: ('payload_too_large', 'Vibe rejected the size of the follow-up.'),
    422: ('invalid_configuration', 'Vibe rejected the follow-up request or saved executor configuration.'),
}


@contextmanager
def journal(write=False):
    if not write and not JOURNAL.exists():
        yield None
        return
    try:
        if JOURNAL.parent.stat().st_mode & 0o077:
            raise OSError('Journal directory must be private')
        flags = os.O_RDWR | os.O_CREAT if write else os.O_RDONLY
        with closing(os.fdopen(os.open(JOURNAL, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600), 'rb')) as fd:
            mode = os.fstat(fd.fileno()).st_mode
            if not stat.S_ISREG(mode) or mode & 0o077:
                raise OSError('Journal must be a private regular file')
        mode = 'rw' if write else 'ro'
        with closing(sqlite3.connect(f'{JOURNAL.as_uri()}?mode={mode}', uri=True, timeout=3)) as db:
            if write:
                db.execute('''CREATE TABLE IF NOT EXISTS followups (
                    id TEXT PRIMARY KEY, session TEXT NOT NULL, digest TEXT NOT NULL,
                    receipt TEXT, uncertain INTEGER NOT NULL DEFAULT 1
                )''')
                db.execute('CREATE INDEX IF NOT EXISTS unresolved_followups ON followups(session, digest) WHERE uncertain = 1')
                db.execute('BEGIN IMMEDIATE')
            elif not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='followups'").fetchone():
                yield None
                return
            with db:
                yield db
    except (OSError, sqlite3.Error):
        raise ValueError('Connector follow-up receipt storage is unavailable. Check the session before resending.') from None


def unknown(sid, rid, reason='receipt_pending', http_status=None):
    value = {'status': 'unknown', 'reason': reason, 'session_id': sid, 'request_id': rid,
             'message': 'Delivery is uncertain. Check the execution history, queue and retained inputs. Do not resend this prompt.'}
    if http_status is not None:
        value['http_status'] = http_status
    return value


def saved_receipt(db, sid, rid, digest=None):
    if db is None:
        return None
    row = db.execute('SELECT session, digest, receipt FROM followups WHERE id=?', (rid,)).fetchone()
    if row is not None:
        if row[0] != sid or (digest is not None and row[1] != digest):
            raise ValueError('Follow-up request ID belongs to a different session or prompt.')
        return json.loads(row[2]) if row[2] else unknown(sid, rid)
    if digest is not None:
        row = db.execute('SELECT id, receipt FROM followups WHERE session=? AND digest=? AND uncertain=1 LIMIT 1',
                         (sid, digest)).fetchone()
        if row is not None:
            return json.loads(row[1]) if row[1] else unknown(sid, row[0])
    return None


def reply(api, value):
    result = api.result(value)
    result['isError'] = value['status'] in ('blocked', 'unknown', 'rejected')
    return result


def read_receipt(api, args):
    if set(args) != {'session_id', 'request_id'}:
        raise ValueError('Exact session and follow-up request ID required.')
    sid, rid = (api.valid_uuid(args[k]) for k in ('session_id', 'request_id'))
    with journal() as db:
        value = saved_receipt(db, sid, rid)
    return reply(api, value or unknown(sid, rid, 'receipt_not_found'))


def parse_response(raw, limit):
    if len(raw) > limit:
        return {}
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def timestamp(value):
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return None
    return value


def parse_receipt(api, sid, rid, status, body):
    bound = {'session_id': sid, 'request_id': rid}
    if status == 200 and body.get('success') is True:
        execution = body.get('data')
        if isinstance(execution, dict) and execution.get('session_id') == sid:
            try:
                eid = api.valid_uuid(execution.get('id'))
            except ValueError:
                return unknown(sid, rid, 'invalid_execution_receipt', status)
            metadata = {'id': eid, 'session_id': sid}
            if execution.get('status') in ('running', 'completed', 'failed', 'killed'):
                metadata['status'] = execution['status']
            for key in ('created_at', 'updated_at', 'started_at', 'completed_at'):
                if key in execution:
                    metadata[key] = timestamp(execution[key])
            return {**bound, 'status': 'started', 'execution_id': eid,
                    'execution': metadata}
    data = body.get('error_data')
    if isinstance(data, dict) and body.get('success') is False:
        if status == 200 and data.get('status') == 'queued':
            message = data.get('message')
            if isinstance(message, dict) and message.get('session_id') == sid and message.get('wait_for_capacity') is True:
                queued_at = timestamp(message.get('queued_at'))
                if queued_at is not None:
                    return {**bound, 'status': 'queued', 'reason': 'execution_capacity',
                            'execution_id': None, 'queued_at': queued_at,
                            'message': 'Vibe accepted the follow-up and is waiting for executor capacity.'}
        if status == 200 and data.get('status') == 'restoring':
            revival = data.get('revival')
            if (isinstance(revival, dict) and revival.get('request_id') == rid
                    and revival.get('session_id') == sid
                    and revival.get('state') in ('waiting_restore', 'ready', 'dispatching', 'held')):
                return {**bound, 'status': 'restoring', 'reason': revival['state'], 'execution_id': None}
        if status == 409 and data.get('state') == 'blocked' and data.get('provider_started') is False:
            code = data.get('code')
            code = code if isinstance(code, str) and code in READINESS else 'readiness_blocked'
            return {**bound, 'status': 'blocked', 'reason': code, 'http_status': status,
                    'message': READINESS.get(code, 'Vibe blocked execution before provider start. Check the workspace readiness report and retained inputs.')}
    if status == 409:
        if body.get('message') == 'Workspace ownership changed during preparation':
            return {**bound, 'status': 'blocked', 'reason': 'ownership_changed', 'http_status': status,
                    'message': READINESS['ownership_changed']}
        if body.get('message') == 'The follow-up session is no longer idle':
            return {**bound, 'status': 'blocked', 'reason': 'session_busy', 'http_status': status,
                    'message': 'The session has a running execution or queued input. Check its state before sending a new follow-up.'}
    if status in REJECTIONS:
        code, message = REJECTIONS[status]
        return {**bound, 'status': 'rejected', 'reason': code, 'http_status': status, 'message': message}
    return unknown(sid, rid, 'unconfirmed_vibe_response', status)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def post(api, sid, rid, payload):
    request = urllib.request.Request(
        f'{api.BASE}/api/sessions/{sid}/follow-up', data=json.dumps(payload).encode(), method='POST',
        headers={'Content-Type': 'application/json', 'Idempotency-Key': rid, 'X-VK-Require-Idle': '1'},
    )
    try:
        try:
            response = urllib.request.build_opener(NoRedirect).open(request, timeout=90)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            body = parse_response(response.read(api.MAX_BYTES + 1), api.MAX_BYTES)
            return parse_receipt(api, sid, rid, response.code, body)
    except (OSError, http.client.HTTPException):
        return unknown(sid, rid, 'vibe_transport_interrupted')


def draft_snapshot(api, sid):
    try:
        value = followup_checkout.read(api, 'scratch/DRAFT_FOLLOW_UP/' + sid)
    except urllib.error.HTTPError as error:
        with error:
            body = parse_response(error.read(4097), 4096)
        if error.code == 400 and body.get('message') == 'Scratch not found':
            return None
        raise ValueError('Draft unavailable. No follow-up sent.') from None
    followup_checkout.require(value.get('id') == sid and isinstance(value.get('payload'), dict)
                              and value['payload'].get('type') == 'DRAFT_FOLLOW_UP',
                              'Unrecognized saved draft. No follow-up sent.')
    return value


def preserve_draft(api, sid, original, value):
    # Vibe deletes the composer draft when an ordinary follow-up spawns.
    # Restore through the create-only route. A concurrent newer edit wins.
    if original is None or value['status'] not in ('started', 'unknown'):
        return
    try:
        current = draft_snapshot(api, sid)
        if current is None and value['status'] == 'started':
            api.post_fixed('/api/scratch/DRAFT_FOLLOW_UP/' + sid,
                           {'payload': original['payload']})
            current = draft_snapshot(api, sid)
        if current is None:
            value['draft'] = 'check_required'
        elif current['payload'] != original['payload']:
            value['draft'] = 'newer_edit_preserved'
        else:
            value['draft'] = 'preserved'
    except Exception:
        # A scratch conflict is never an excuse to retry the message.
        value['draft'] = 'check_required'


def reject_delivery_probe(prompt):
    """Reject diagnostic envelopes on every live target, even with an empty queue."""
    header = ' '.join(prompt.casefold().split())
    if re.match(r'^(?:\[verification\]|(?:dot |harmless )?(?:connector |follow[- ]up )?'
                r'(?:delivery |transport (?:recovery )?)(?:verification|validation|check|test|probe|smoke test)'
                r'(?: only\b|[.!:]|$))', header):
        raise ValueError('Delivery tests require an isolated fixture. A prompt can supersede '
                         'an armed WakeWatch reservation. No follow-up was sent.')


def dispatch(api, args):
    if set(args) - {'session_id', 'prompt', 'request_id'}:
        raise ValueError('Unknown follow-up argument.')
    sid = api.valid_uuid(args.get('session_id'))
    prompt = args.get('prompt')
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 60000:
        raise ValueError('Explicit bounded prompt required.')
    try:
        digest = hashlib.sha256(prompt.encode()).hexdigest()
    except UnicodeEncodeError:
        raise ValueError('Prompt must be valid UTF-8.') from None
    rid = (api.valid_uuid(args['request_id']) if 'request_id' in args else
           str(uuid.uuid5(uuid.UUID(sid), digest)))
    with journal() as db:
        previous = saved_receipt(db, sid, rid, digest)
    if previous is not None:
        return reply(api, previous)

    reject_delivery_probe(prompt)
    try:
        queue = api.http_get(f'/api/sessions/{sid}/queue')
        if not isinstance(queue, dict) or queue.get('success') is not True or not isinstance(queue.get('data'), dict):
            raise ValueError('Vibe queue status is unavailable. No follow-up was sent.')
        if queue['data'].get('status') != 'empty':
            raise ValueError('The session queue needs attention. No follow-up was sent.')
        config = api.resolve_followup_config(sid)
    except urllib.error.HTTPError as error:
        error.close()
        raise ValueError(f'Vibe follow-up preflight returned HTTP {error.code}. No follow-up was sent.') from None
    except (OSError, http.client.HTTPException, subprocess.TimeoutExpired, json.JSONDecodeError):
        raise ValueError('Vibe follow-up preflight could not read the saved session configuration or queue. No follow-up was sent.') from None
    except (AttributeError, KeyError, TypeError):
        raise ValueError('Vibe returned an incompatible saved session configuration or queue. No follow-up was sent.') from None

    original = draft_snapshot(api, sid) if config['executor'] == 'CODEX' else None
    with followup_checkout.prepared(api, sid, config):
        if config['executor'] == 'CODEX' and draft_snapshot(api, sid) != original:
            raise ValueError('Saved draft changed during preparation. No follow-up sent.')
        with journal(write=True) as db:
            previous = saved_receipt(db, sid, rid, digest)
            if previous is not None:
                return reply(api, previous)
            db.execute('INSERT INTO followups(id,session,digest) VALUES(?,?,?)', (rid, sid, digest))

        payload = {'prompt': prompt, 'executor_config': config, 'retry_process_id': None,
                   'force_when_dirty': None, 'perform_git_reset': None}
        value = post(api, sid, rid, payload)
        preserve_draft(api, sid, original, value)
    # An unknown response remains guarded even when a caller supplies a new ID.
    try:
        with journal(write=True) as db:
            db.execute('UPDATE followups SET receipt=?, uncertain=? WHERE id=?',
                       (json.dumps(value), value['status'] == 'unknown', rid))
    except ValueError:
        # The committed reservation still prevents another send. Keep any exact
        # execution or queue receipt the backend already returned to this call.
        value['receipt_readback'] = 'unavailable'
    return reply(api, value)
