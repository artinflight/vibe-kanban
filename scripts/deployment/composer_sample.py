"""Prepare one non-interactive sample per Codex completion on Green.

Only accepts Vibe IDs. Does not accept prompts, launch arguments, paths,
provider settings or native thread IDs from the request.
"""
import http.client
import json
import os
from pathlib import Path
import re
import select
import sqlite3
import subprocess
import sys
import tempfile
import time
from uuid import UUID

HOME = Path('/home/mcp')
DATA = HOME / '.local/share/vibe-kanban-green-xdg/vibe-kanban/db.v2.sqlite'
CODEX = HOME / '.local/share/vibe-kanban-green-codex-home'
SSD = Path('/mnt/vk-storage')
LAUNCHER = SSD / 'vk-model-autoswitch-v1/integration/runtime/codex.mjs'
# Resolve once per counted generator so a concurrent switch cannot mix versions.
RELEASE = (SSD / 'vk-codex-release-report/current').resolve()
UNIT = 'vk-exec-codex-composer.service'
STORE = SSD / 'vk-composer-predictions'
PROMPT = (
    'Predict the next message the user is likely to send, in their language and style. '
    'Return only their message, or NO_PREDICTION if there is no likely follow-up. '
    'Do not perform the task or use tools.'
)


# The trace never accepts payloads, error strings or free-form metadata.
RETENTION_MS = 7 * 86400 * 1000
# Codex enforces its own 30s limit on thread/sample. Allow for setup and
# resume, reserving time for stop_client (up to 2.5s) and the cache write.
UNIT_BUDGET = 45
CLEANUP_RESERVE = 3
UI_EVENTS = set("""
    blocked_subagent blocked_approval blocked_queue blocked_busy blocked_stream
    blocked_loading blocked_draft blocked_review blocked_attachment blocked_component
    blocked_send_error hidden request pending received empty invalid http_error
    offline timeout cancelled visible accepted_tab accepted_space dismissed unmounted
""".split())
SERVER_EVENTS = set("""
    completed queued recovered waiting_capacity dispatched claimed duplicate
    skipped_stale skipped_archived skipped_capacity skipped_binding skipped_disabled
    skipped_executor skipped_running goal_not_complete paused_goal_changed turn_mismatch changed_during_sample
    unverified_origin
    stored no_prediction store_error stale_result
    lookup_draft lookup_pending lookup_hit lookup_empty lookup_busy
    lookup_invalid lookup_cancelled helper_error helper_timeout unit_failed
    served server_busy
""".split())
RPC_STAGES = set("""starting initialize account/read config/read thread/read
    thread/goal/get thread/resume thread/sample abstained validation""".split())


class Diagnostics:
    """Best-effort local metadata. Never lock or migrate the prediction store."""
    def __init__(self):
        self.db = None
        self.last_prune = 0

    def open(self, directory):
        try:
            self.db = sqlite3.connect(directory / 'diagnostics.sqlite', timeout=0.025)
            self.db.execute('PRAGMA secure_delete=ON')
            # Bound disk use even if a broken client floods the trace.
            pages = 8 * 1024 * 1024 // self.db.execute('PRAGMA page_size').fetchone()[0]
            self.db.execute(f'PRAGMA max_page_count={pages}')
            self.db.execute("""CREATE TABLE IF NOT EXISTS events(
                at_ms INTEGER NOT NULL, session BLOB NOT NULL, execution BLOB NOT NULL,
                view TEXT NOT NULL, event TEXT NOT NULL, elapsed_ms INTEGER)""")
            self.db.execute('CREATE INDEX IF NOT EXISTS events_time ON events(at_ms)')
        except (OSError, sqlite3.Error):
            self.db = None

    def prune(self):
        now = time.time_ns() // 1000000
        if self.db is None or now - self.last_prune < 60000:
            return
        try:
            with self.db:
                self.db.execute('DELETE FROM events WHERE at_ms < ?', (now - RETENTION_MS,))
            self.last_prune = now
        except sqlite3.Error:
            pass

    def record(self, session, execution, event, view='', elapsed=None):
        if self.db is None:
            return
        kind, _, stage = event.partition(':')
        if event not in SERVER_EVENTS and not (
                kind in ('timeout', 'rpc_error', 'rejected', 'rpc_start') and stage in RPC_STAGES):
            return
        self.write(session, execution, view, [event], elapsed)

    def write(self, session, execution, view, events, elapsed=None):
        if self.db is None or not isinstance(view, str) or (view and not re.fullmatch('[0-9a-f]{8}', view)):
            return
        now = time.time_ns() // 1000000
        try:
            with self.db:
                self.db.executemany('INSERT INTO events VALUES(?,?,?,?,?,?)',
                    ((now, session.bytes, execution.bytes, view, event, elapsed) for event in events))
        except sqlite3.Error:
            pass

    def ingest(self, db, line):
        try:
            data = json.loads(line)
            session, execution = UUID(data['session']), UUID(data['execution'])
            view, events = data['view'], data.get('events')
            if 'server' in data:
                if data['server'] in ('served', 'server_busy', 'helper_error', 'helper_timeout', 'lookup_cancelled'):
                    self.record(session, execution, data['server'], view)
                return
            if not (isinstance(view, str) and re.fullmatch('[0-9a-f]{8}', view)
                    and isinstance(events, list) and 1 <= len(events) <= 8
                    and all(isinstance(e, str) and e in UI_EVENTS for e in events)):
                return
            # A browser never chooses a server-side outcome or arbitrary binding.
            if enabled(db) and db.execute("""SELECT 1 FROM execution_processes
                    WHERE id=? AND session_id=? AND run_reason='codingagent'""",
                    (execution.bytes, session.bytes)).fetchone():
                self.write(session, execution, view, events)
                return session.bytes, execution.bytes, view, events
        except (ValueError, KeyError, TypeError, AttributeError, sqlite3.Error):
            pass


trace = Diagnostics()


def report(session=None):
    # Local only. Count executions independently of tabs and duplicate reads.
    path = (STORE / 'diagnostics.sqlite').as_uri() + '?mode=ro'
    with sqlite3.connect(path, uri=True) as db:
        cutoff = time.time_ns() // 1000000 - RETENTION_MS
        if session:
            rows = db.execute("""SELECT strftime('%Y-%m-%dT%H:%M:%fZ',at_ms/1000.0,'unixepoch'),
                lower(substr(hex(execution),1,8)),view,event,elapsed_ms FROM events
                WHERE at_ms>=? AND session=? ORDER BY at_ms,rowid""", (cutoff, UUID(session).bytes))
            print('UTC\treply\tview\tevent\tms')
        else:
            rows = db.execute("""SELECT event,count(DISTINCT execution),count(*) FROM events
                WHERE at_ms>=? GROUP BY event ORDER BY event""", (cutoff,))
            print('event\tunique_replies\tevents')
        for row in rows:
            print(*('' if value is None else value for value in row), sep='\t')


def blocked_reason(db, session, execution):
    if not enabled(db):
        return 'skipped_disabled'
    row = db.execute("""SELECT e.id,e.status,w.archived OR w.worktree_deleted,
        json_extract(e.executor_action,'$.typ.capacity') IS NOT NULL,s.executor
        FROM execution_processes e JOIN sessions s ON s.id=e.session_id
        JOIN workspaces w ON w.id=s.workspace_id
        WHERE e.session_id=? AND e.dropped=0 AND e.run_reason='codingagent'
        ORDER BY e.created_at DESC LIMIT 1""", (session.bytes,)).fetchone()
    if not row or row[0] != execution.bytes:
        return 'skipped_stale'
    if row[1] == 'running':
        return 'skipped_running'
    if row[2]:
        return 'skipped_archived'
    if row[3]:
        return 'skipped_capacity'
    if row[4] != 'CODEX':
        return 'skipped_executor'
    return 'skipped_binding'


class RpcError(Exception):
    pass


class Rejected(ValueError):
    pass


def check(condition):
    if not condition:
        raise ValueError('unavailable')


def source(db, session, execution):
    # Read only the binding for the latest qualifying Vibe process. No
    # conversation, raw log, user prompt, draft or attachment payload leaves SQL.
    row = db.execute("""
        WITH latest AS (
          SELECT * FROM execution_processes WHERE session_id=? AND dropped=0
          AND run_reason='codingagent' ORDER BY created_at DESC, rowid DESC LIMIT 1
        )
        SELECT coalesce(t.agent_session_id, json_extract(e.executor_action,'$.typ.session_id')),
               unixepoch(e.started_at), unixepoch(e.completed_at)
        FROM latest e JOIN coding_agent_turns t ON t.execution_process_id=e.id
        JOIN sessions s ON s.id=e.session_id JOIN workspaces w ON w.id=s.workspace_id
        WHERE e.id=? AND e.status IN ('completed','failed','killed') AND s.executor='CODEX'
        AND w.archived=0 AND w.worktree_deleted=0
        AND json_extract(e.executor_action,'$.typ.type') IN
            ('CodingAgentInitialRequest','CodingAgentFollowUpRequest')
        AND json_extract(e.executor_action,'$.typ.executor_config.executor')='CODEX'
        AND json_extract(e.executor_action,'$.typ.capacity') IS NULL
        AND EXISTS (SELECT 1 FROM scratch WHERE scratch_type='UI_PREFERENCES'
            AND id=X'000000000000000000000000000000c9'
            AND json_extract(payload,'$.data.expanded."native-composer-predictions"')=1)
    """, (session.bytes, execution.bytes)).fetchone()
    check(row and isinstance(row[0], str) and str(UUID(row[0])) == row[0]
          and row[1] is not None and row[2] is not None and row[1] <= row[2])
    return row


def owns_legacy_thread(db, session, execution, thread):
    # A follow-up can name a thread even when Vibe never started it. Require
    # the original recorded binding in this session as independent evidence.
    return bool(db.execute("""
        SELECT 1 FROM execution_processes e
        JOIN execution_processes original ON original.session_id=e.session_id
        JOIN coding_agent_turns t ON t.execution_process_id=original.id
        WHERE e.id=? AND e.session_id=? AND e.dropped=0
          AND json_extract(e.executor_action,'$.typ.type')='CodingAgentFollowUpRequest'
          AND json_extract(e.executor_action,'$.typ.session_id')=?
          AND original.created_at < e.created_at AND original.dropped=0
          AND original.run_reason='codingagent' AND original.status='completed'
          AND json_extract(original.executor_action,'$.typ.type')='CodingAgentInitialRequest'
          AND json_extract(original.executor_action,'$.typ.executor_config.executor')='CODEX'
          AND t.agent_session_id=? LIMIT 1
    """, (execution.bytes, session.bytes, thread, thread)).fetchone())


def backend_allows_prediction_slot(port):
    # Ask the local writer directly. An older backend may inherit a new
    # setting on rollback without understanding separate admission.
    if not port.isdigit() or not 0 < int(port) <= 65535:
        return False
    conn = http.client.HTTPConnection('127.0.0.1', int(port), timeout=0.5)
    try:
        conn.request('GET', '/api/health')
        response = conn.getresponse()
        return response.status == 200 and response.getheader('X-VK-Composer-Capacity') == '1'
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def capacity(preflight=False, *, admitted=False, dispatching=False):
    def system(*args):
        return subprocess.check_output(['systemctl', '--user', *args], timeout=1, text=True)
    units = system('list-units', 'vk-exec-codex-*.service', '--state=running',
                   '--no-legend', '--no-pager', '--plain').splitlines()
    # Both modes use one fixed unit. Never let a second sampler start, or
    # allow the generator to work without its own counted unit.
    samplers = sum(line.split()[0] == UNIT for line in units if line.strip())
    check(samplers == (0 if preflight else 1))
    workspaces = len(units) - samplers
    check(workspaces <= 8)
    pid = int(system('show', 'vibe-kanban-native-review-20261015', '-p', 'MainPID', '--value'))
    check(pid > 1)
    # Only compare the writer's deployment guards. Never copy its environment.
    keys = {b'VK_CODEX_BASE_COMMAND', b'VK_CODEX_MAX_ACTIVE_EXECUTIONS', b'CODEX_HOME',
            b'VK_CODEX_MAX_ACTIVE_PREDICTIONS', b'VK_USE_SYSTEMD_RUN', b'BACKEND_PORT',
            b'VK_DISABLE_CODEX_EXECUTIONS', b'VK_LAB_DISABLE_CODEX_EXECUTIONS'}
    guards = {key: val for raw in Path(f'/proc/{pid}/environ').read_bytes().split(b'\0')
              for key, _, val in [raw.partition(b'=')] if key in keys and val}
    budget = guards.pop(b'VK_CODEX_MAX_ACTIVE_PREDICTIONS', None)
    systemd = guards.pop(b'VK_USE_SYSTEMD_RUN', None)
    port = guards.pop(b'BACKEND_PORT', b'')
    check(guards == {b'VK_CODEX_BASE_COMMAND': bytes(LAUNCHER), b'CODEX_HOME': bytes(CODEX),
                     b'VK_CODEX_MAX_ACTIVE_EXECUTIONS': b'8'})
    check(budget in (None, b'0', b'1'))
    # Shared admission reserves the last slot for a foreground job. An
    # admitted sample may finish after that job starts.
    if workspaces <= (7 if admitted and not preflight else 6):
        return
    # Release probes also use capacity(preflight=True). Only the monitor
    # dispatching the fixed unit may request the additional reservation.
    check(not preflight or dispatching)
    check(budget == b'1' and systemd == b'1' and backend_allows_prediction_slot(port))


def launch(work):
    flags = ('shell_tool unified_exec apply_patch_freeform js_repl code_mode apps plugins '
             'remote_plugin hooks plugin_hooks multi_agent multi_agent_v2 browser_use '
             'computer_use in_app_browser tool_search tool_suggest skill_search memories '
             'skill_mcp_dependency_install request_permissions_tool search_tool sleep_tool').split()
    config = {'features.' + flag: False for flag in flags}
    config.update({'features.goals': True, 'project_doc_max_bytes': 0, 'web_search': 'disabled',
                   'features.skip_host_skill_discovery': True, 'skills.include_instructions': False,
                   'features.view_image': False})
    with (CODEX / 'config.toml').open() as file:
        for line in file:
            name = re.match(r'^\s*\[mcp_servers\.([a-zA-Z0-9_-]+)\]', line)
            if name:
                config[f'mcp_servers.{name[1]}.enabled'] = False
    sampler = RELEASE / 'launcher/codex.mjs'
    args = [str(sampler), 'app-server', '--log-dir', work]
    for key, value in config.items():
        args.extend(['-c', f'{key}={json.dumps(value)}'])
    return subprocess.Popen(args, cwd=work, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, env=dict(HOME=str(HOME), CODEX_HOME=str(CODEX),
                            PATH='/home/mcp/.local/bin:/usr/bin:/bin', TMPDIR=work))


class Client:
    def __init__(self, process, started):
        self.stage = "starting"
        self.process = process
        self.buf = b''
        self.started = started
        self.deadline = started + UNIT_BUDGET - CLEANUP_RESERVE
        self.ids = None
        self.check_owner = None

    def send(self, **data):
        self.process.stdin.write(json.dumps(data).encode() + b'\n')
        self.process.stdin.flush()

    def call(self, method, **params):
        check(method in ('initialize', 'config/read', 'account/read', 'thread/read',
                         'thread/resume', 'thread/goal/get', 'thread/sample'))
        check(not select.select([0], [], [], 0)[0])
        # A loaded prediction owns a real native writer. Yield to a new
        # Vibe execution even while the child is silent or streaming events.
        guard = self.check_owner if method.startswith('thread/') else None
        if guard:
            guard()
        self.stage = method
        if self.ids:
            trace.record(*self.ids, 'rpc_start:' + method,
                         elapsed=int((time.monotonic() - self.started) * 1000))
        self.send(id=method, method=method, params=params)
        next_check = time.monotonic() + 0.1
        while True:
            now = time.monotonic()
            try:
                if now >= self.deadline:
                    raise TimeoutError()
                if guard and now >= next_check:
                    guard()
                    next_check = now + 0.1
                if b'\n' not in self.buf:
                    until = min(self.deadline, next_check) if guard else self.deadline
                    ready = select.select([0, self.process.stdout], [], [], max(0, until - now))[0]
                    if not ready and until < self.deadline:
                        continue
                    if not ready or 0 in ready:
                        raise TimeoutError()
            except (Rejected, TimeoutError):
                if method == 'thread/sample':
                    self.send(id='stop', method='thread/sample/cancel', params={'requestId': method})
                raise
            if b'\n' not in self.buf:
                chunk = os.read(self.process.stdout.fileno(), 65536)
                check(chunk and len(self.buf) < 2**20)
                self.buf += chunk
                continue
            raw, self.buf = self.buf.split(b'\n', 1)
            msg = json.loads(raw)
            check(msg.get('method') not in ('turn/started', 'model/rerouted'))
            if 'id' in msg:
                check('method' not in msg and msg['id'] == method)
                if 'error' in msg:
                    raise RpcError()
                return msg['result']


def suggest(rpc, binding, recheck, *, legacy_owner=None):
    thread, start, end = binding
    init = rpc.call('initialize', clientInfo=dict(name='vk_composer', version='1'),
                    capabilities=dict(experimentalApi=True))
    check(init['userAgent'].split()[0].endswith('/' + RELEASE.name))
    rpc.send(method='initialized')
    check(rpc.call('account/read')['account']['type'] == 'chatgpt')
    config = rpc.call('config/read', includeLayers=False)['config']
    check(all(s.get('enabled') is False for s in (config.get('mcp_servers') or {}).values()))
    check(all(config['features'].get(k) is False for k in ('view_image','shell_tool','hooks','plugins','multi_agent')))
    meta = rpc.call('thread/read', threadId=thread, includeTurns=False)['thread']
    check(meta['id'] == thread
          and meta['modelProvider'] == 'openai' and not meta.get('parentThreadId')
          and not meta.get('attachedToThreadId') and not meta.get('ephemeral'))
    if meta['originator'] != 'vibe-codex-executor':
        if meta['originator'] != 'codex-tui' or not legacy_owner or not legacy_owner():
            raise Rejected('unverified_origin')
    model = meta['model']
    check(re.fullmatch(r'gpt-[a-zA-Z0-9.-]+', model))
    # Goal reads require goals enabled on the app-server. Disable execution
    # on the loaded thread itself, including if another client activates a
    # paused goal between this read and thread/resume.
    goal = rpc.call('thread/goal/get', threadId=thread)['goal']
    if goal is not None and goal.get('status') not in ('complete', 'paused'):
        raise Rejected('goal_not_complete')

    def check_paused_goal():
        if goal and goal['status'] == 'paused':
            if rpc.call('thread/goal/get', threadId=thread)['goal'] != goal:
                raise Rejected('paused_goal_changed')

    resumed = rpc.call('thread/resume', threadId=thread, excludeTurns=True,
                       config={'features.goals': False},
                       model=model, modelProvider='openai', serviceTier=None,
                       initialTurnsPage=dict(limit=1, sortDirection='desc', itemsView='notLoaded'))
    check(resumed['thread']['id'] == thread and not resumed['thread']['turns']
          and resumed['model'] == model and resumed['modelProvider'] == 'openai'
          and resumed.get('serviceTier') in (None, 'default'))
    turn, = resumed['initialTurnsPage']['data']
    if (turn['status'] not in ('completed', 'failed', 'interrupted')
            or not turn.get('completedAt') or not start - 1 <= turn['completedAt'] <= end + 1):
        raise Rejected('turn_mismatch')
    check_paused_goal()
    recheck()
    result = rpc.call('thread/sample', threadId=thread, expectedTurnId=turn['id'], prompt=PROMPT,
                      effort='low', threadSource='composer_predictions', turnTrigger='composer_predictions',
                      responsesapiClientMetadata={'generation_trigger': 'composer_prediction'},
                      disableMcp=True, interruptOnCancel=True)
    check(result.get('sourceTurnId') == turn['id'] and result.get('responseId'))
    text = (result.get('text') or '').strip()
    rpc.stage = 'abstained' if not text or text == 'NO_PREDICTION' else 'validation'
    check(0 < len(text) <= 1000 and text != 'NO_PREDICTION'
          and all(ch.isprintable() or ch == '\n' for ch in text))
    check_paused_goal()
    recheck()
    return text


def stop_client(process):
    # Only this sample's child. A slow shutdown must not discard its result.
    try:
        process.stdin.close()
    except BrokenPipeError:
        pass
    try:
        process.wait(timeout=1.5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=1)


def open_store():
    check(SSD.is_mount())
    STORE.mkdir(mode=0o700, exist_ok=True)
    info = STORE.lstat()
    check(not STORE.is_symlink() and info.st_uid == os.getuid() and not info.st_mode & 0o077)
    cache = sqlite3.connect(STORE / 'latest.sqlite', timeout=1, isolation_level=None)
    prepare(cache)
    return cache


def prepare(cache):
    # A committed claim survives restarts and concurrent readers. No expiry.
    cache.execute("""CREATE TABLE IF NOT EXISTS predictions(
        session BLOB PRIMARY KEY, execution BLOB NOT NULL, state TEXT NOT NULL,
        suggestion TEXT)""")


def enabled(db):
    return bool(db.execute("""SELECT 1 FROM scratch WHERE scratch_type='UI_PREFERENCES'
        AND id=X'000000000000000000000000000000c9'
        AND json_extract(payload,'$.data.expanded."native-composer-predictions"')=1""").fetchone())


def enqueue(db, cache, session, execution):
    # Serialize a read racing a completion. Never replace a newer reply.
    # The connection context rolls back on failed COMMIT as well as on
    # body errors. Otherwise SQLITE_BUSY can leave the monitor holding
    # a pending write lock across subsequent iterations.
    with cache:
        cache.execute('BEGIN IMMEDIATE')
        source(db, session, execution)
        cache.execute("""INSERT INTO predictions VALUES(?,?,'waiting',NULL)
            ON CONFLICT(session) DO UPDATE SET execution=excluded.execution,
            state='waiting', suggestion=NULL WHERE execution<>excluded.execution""",
            (session.bytes, execution.bytes))


def lookup(db, cache, session, execution, view=''):
    source(db, session, execution)
    if db.execute("""SELECT 1 FROM scratch WHERE scratch_type='DRAFT_FOLLOW_UP'
          AND id=? AND length(json_extract(payload,'$.data.message'))>0""",
                  (session.bytes,)).fetchone():
        trace.record(session, execution, 'lookup_draft', view)
        return {}
    row = cache.execute('SELECT state,suggestion FROM predictions WHERE session=? AND execution=?',
                        (session.bytes, execution.bytes)).fetchone()
    if row is None:
        # Recover a completion missed while the frontend service was stopped.
        enqueue(db, cache, session, execution)
        trace.record(session, execution, 'recovered', view)
        return {'pending': True}
    if row[0] in ('waiting', 'started'):
        return {'pending': True}
    return {'text': row[1]} if row[1] else {}


def claim(cache, session, execution):
    return cache.execute("""UPDATE predictions SET state='started'
        WHERE session=? AND execution=? AND state='waiting'""",
        (session.bytes, execution.bytes)).rowcount == 1


def finish(cache, session, execution, suggestion=None):
    return cache.execute("""UPDATE predictions SET state='done',suggestion=?
        WHERE session=? AND execution=? AND state='started'""",
        (suggestion, session.bytes, execution.bytes)).rowcount == 1


def generate(db, cache, session, execution):
    started = time.monotonic()
    binding = source(db, session, execution)

    def check_owner():
        try:
            check(source(db, session, execution) == binding)
        except (ValueError, sqlite3.Error):
            raise Rejected('changed_during_sample') from None

    def recheck():
        capacity(admitted=True)
        check_owner()

    capacity()
    check_owner()
    if not claim(cache, session, execution):
        trace.record(session, execution, 'duplicate')
        return 'claimed'
    trace.record(session, execution, 'claimed')
    text = None
    try:
        # Honour claims from the previous, on-demand version during rollout.
        legacy = Path('/run/user') / str(os.getuid()) / 'vk-composer' / (execution.hex + '.claim')
        if legacy.exists():
            trace.record(session, execution, 'duplicate')
            return 'claimed'
        with tempfile.TemporaryDirectory(dir=SSD, prefix='vk-composer-active-') as work:
            process = launch(work)
            try:
                rpc = Client(process, started)
                rpc.ids = (session, execution)
                rpc.check_owner = check_owner
                try:
                    text = suggest(rpc, binding, recheck,
                                   legacy_owner=lambda: owns_legacy_thread(
                                       db, session, execution, binding[0]))
                except Exception as exc:
                    if isinstance(exc, Rejected):
                        outcome = str(exc)
                    elif isinstance(exc, TimeoutError):
                        outcome = 'timeout:' + rpc.stage
                    elif isinstance(exc, RpcError):
                        outcome = 'rpc_error:' + rpc.stage
                    else:
                        outcome = 'rejected:' + rpc.stage
                    trace.record(session, execution, outcome,
                                 elapsed=int((time.monotonic() - started) * 1000))
                    return rpc.stage
            finally:
                stop_client(process)
        return 'prepared'
    finally:
        try:
            saved = finish(cache, session, execution, text)
        except sqlite3.Error:
            trace.record(session, execution, 'store_error')
            raise
        event = ('stored' if text else 'no_prediction') if saved else 'stale_result'
        trace.record(session, execution, event, elapsed=int((time.monotonic() - started) * 1000))


def dispatch(session, execution):
    # The same fixed unit is counted by both the shared and separate policies.
    return subprocess.Popen([
        '/usr/bin/systemd-run', '--user', '--pipe', '--wait', '--quiet', '--collect',
        '--unit=' + UNIT, f'--property=RuntimeMaxSec={UNIT_BUDGET}', '--property=MemoryMax=1G',
        '--property=TasksMax=128', '--property=TimeoutStopSec=2', '--property=UMask=0077',
        '--property=Nice=10', '--property=KillMode=control-group',
        '/usr/bin/python3', '-I', '-B', str(Path(__file__).resolve()),
        '--generate', str(session), str(execution)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)


class Completions:
    """Track indexed running IDs and new rows, never replay the historical backlog."""
    def __init__(self, db):
        self.cursor = db.execute('SELECT coalesce(max(rowid),0) FROM execution_processes').fetchone()[0]
        self.running = set()
        self.version = None

    def scan(self, db, cache):
        version = db.execute('PRAGMA data_version').fetchone()[0]
        if self.version == version:
            return
        current = db.execute('SELECT coalesce(max(rowid),0) FROM execution_processes').fetchone()[0]
        if not enabled(db):
            cache.execute("DELETE FROM predictions WHERE state='waiting'")
            self.running = set()
        else:
            running = set(db.execute("""SELECT session_id,id FROM execution_processes
                WHERE status='running' AND run_reason='codingagent' AND dropped=0"""))
            added = set(db.execute("""SELECT session_id,id FROM execution_processes
                WHERE rowid>? AND rowid<=? AND run_reason='codingagent' AND dropped=0""",
                (self.cursor, current)))
            for session, execution in (self.running ^ running) | added:
                if (session, execution) in running:
                    cache.execute('DELETE FROM predictions WHERE session=? AND execution<>?',
                                  (session, execution))
                    continue
                ids = UUID(bytes=session), UUID(bytes=execution)
                trace.record(*ids, 'completed')
                try:
                    enqueue(db, cache, *ids)
                    trace.record(*ids, 'queued')
                except ValueError:
                    trace.record(*ids, blocked_reason(db, *ids))
            self.running = running
        self.cursor, self.version = current, version


def allow_concurrent_reads(cache):
    # Only the private store. Vibe's primary database remains read-only.
    check(cache.execute('PRAGMA journal_mode=WAL').fetchone()[0] == 'wal')


class ReaderPriority:
    """Prefer current readers at dispatch, without claiming or creating work."""
    def __init__(self):
        self.readers = {}
        self.promoted = 0

    def observe(self, frame):
        if not frame:
            return
        session, execution, view, events = frame
        key = session, execution, view
        for event in events:
            if event == 'request':
                # A visible empty composer repeats a pending lookup about
                # every ten seconds. Lost cancel events must age out.
                self.readers.pop(key, None)
                if len(self.readers) >= 64:
                    self.readers.pop(next(iter(self.readers)))
                self.readers[key] = time.monotonic() + 15
            elif event != 'pending':
                self.readers.pop(key, None)

    def choose(self, cache):
        now = time.monotonic()
        self.readers = {k: v for k, v in self.readers.items() if v > now}
        rows = cache.execute("""SELECT session,execution FROM predictions
            WHERE state='waiting' ORDER BY rowid""")
        oldest = rows.fetchone()
        if not oldest or not self.readers or self.promoted >= 3:
            return oldest, False
        active = {key[:2] for key in self.readers}
        if oldest not in active:
            for row in rows:
                if row in active:
                    return row, True
        return oldest, False

    def dispatched(self, promoted):
        # Reserve every fourth dispatch for queue order under continuous use.
        self.promoted = self.promoted + 1 if promoted else 0


def watch(db, cache):
    import fcntl
    lock = (STORE / 'watch.lock').open('a')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    allow_concurrent_reads(cache)
    # A crash after claiming must never cause a second inference. A unit
    # still running owns its result until it exits.
    if cache.execute("SELECT 1 FROM predictions WHERE state='started'").fetchone():
        status = subprocess.check_output(['systemctl', '--user', 'show', UNIT,
            '-p', 'ActiveState', '--value'], text=True, timeout=2).strip()
        check(status in ('inactive', 'failed'))
        cache.execute("UPDATE predictions SET state='done' WHERE state='started'")
    tracker = Completions(db)
    priority = ReaderPriority()
    job = None
    print('ready', flush=True)
    buffered = b''
    next_scan = 0
    deferred = None
    while True:
        # The frontend sends bounded metadata frames on the existing pipe.
        # EOF still shuts this monitor down when the frontend exits.
        if select.select([0], [], [], max(0, next_scan - time.monotonic()))[0]:
            chunk = os.read(0, 8192)
            if not chunk:
                break
            *lines, buffered = (buffered + chunk).split(b'\n')
            if len(buffered) > 1024:
                buffered = b''
            for line in lines:
                priority.observe(trace.ingest(db, line))
        if time.monotonic() < next_scan:
            continue
        next_scan = time.monotonic() + 0.8
        trace.prune()
        try:
            tracker.scan(db, cache)
            if job is not None:
                if job.poll() is None:
                    continue
                stage = job.stdout.read(64).decode().strip()
                if job.returncode or not stage:
                    trace.record(session, execution, 'unit_failed',
                                 elapsed=int((time.monotonic() - dispatched) * 1000))
                job.stdin.close()
                job.stdout.close()
                job = None
                # The helper prints a fixed stage only, never the suggestion.
                print(stage or 'unavailable', flush=True)
                finish(cache, session, execution)
            row, promoted = priority.choose(cache)
            if not row:
                continue
            session, execution = map(lambda b: UUID(bytes=b), row)
            try:
                source(db, session, execution)
            except ValueError:
                trace.record(session, execution, blocked_reason(db, session, execution))
                cache.execute("DELETE FROM predictions WHERE session=? AND execution=? AND state='waiting'", row)
                continue
            try:
                capacity(preflight=True, dispatching=True)
            except (ValueError, OSError, subprocess.SubprocessError):
                if deferred != execution:
                    trace.record(session, execution, 'waiting_capacity')
                    deferred = execution
                continue
            deferred = None
            dispatched = time.monotonic()
            job = dispatch(session, execution)
            priority.dispatched(promoted)
            trace.record(session, execution, 'dispatched')
        except sqlite3.Error:
            # Do not leave an open transaction on the long-lived connection.
            cache.rollback()
            print('store-busy', flush=True)
            continue
        except (ValueError, OSError, subprocess.SubprocessError):
            # Retain queued work during temporary capacity holds or database contention.
            continue
    if job is not None:
        job.stdin.close()


def main():
    os.umask(0o077)
    mode = sys.argv[1]
    if mode == '--report':
        return report(*sys.argv[2:])
    with sqlite3.connect(DATA.as_uri() + '?mode=ro', uri=True, timeout=0.15) as db, open_store() as cache:
        db.execute('PRAGMA query_only=ON')
        trace.open(STORE)
        if mode == '--watch':
            return watch(db, cache)
        session, execution = map(UUID, sys.argv[2:4])
        if mode == '--read':
            view = sys.argv[4] if len(sys.argv) > 4 else ''
            started = time.monotonic()
            outcome = 'lookup_invalid'
            try:
                result = lookup(db, cache, session, execution, view)
                while result.get('pending') and time.monotonic() < started + 9:
                    if select.select([0], [], [], 0.25)[0]:
                        outcome = 'lookup_cancelled'
                        return
                    result = lookup(db, cache, session, execution, view)
                outcome = ('lookup_pending' if result.get('pending') else
                           'lookup_hit' if result.get('text') else 'lookup_empty')
                print(json.dumps(result, ensure_ascii=False))
            except ValueError:
                outcome = blocked_reason(db, session, execution)
                print('{}')
            except sqlite3.OperationalError:
                outcome = 'lookup_busy'
                raise
            finally:
                trace.record(session, execution, outcome, view, int((time.monotonic() - started) * 1000))
        elif mode == '--generate':
            print(generate(db, cache, session, execution))


if __name__ == '__main__':
    try:
        main()
    except sqlite3.OperationalError as error:
        if ('--read' in sys.argv and
                getattr(error, 'sqlite_errorcode', 0) & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)):
            print(json.dumps(dict(pending=True)))
        else:
            sys.exit(1)
    except Exception:
        # Fail closed without exposing private metadata, messages or diagnostics.
        sys.exit(1)
