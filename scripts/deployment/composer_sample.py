"""Prepare one non-interactive sample per Codex completion on Green.

Only accepts Vibe IDs. Does not accept prompts, launch arguments, paths,
provider settings or native thread IDs from the request.
"""
import datetime as dt
import fcntl
import http.client
import json
import os
from pathlib import Path
import re
import select
import signal
import socket
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from uuid import UUID

HOME = Path('/home/mcp')
DATA = HOME / '.local/share/vibe-kanban-green-xdg/vibe-kanban/db.v2.sqlite'
CODEX = HOME / '.local/share/vibe-kanban-green-codex-home'
SSD = Path('/mnt/vk-storage')
LAUNCHER = SSD / 'vk-model-autoswitch-v1/integration/runtime/codex.mjs'
# Resolve once per counted generator so a concurrent switch cannot mix versions.
CURRENT_RELEASE = SSD / 'vk-codex-release-report/current'
RELEASE = CURRENT_RELEASE.resolve()
UNIT = 'vk-exec-codex-composer.service'
HOST_SOCKET = Path('/run/vk-composer-prediction.sock')
OWNER_POLICY = SSD / 'cu-agent-budgets/policy.json'
HOST_TEMPLATE = '/etc/systemd/system/vk-composer-prediction@.service'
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
WORKER_IDLE = 300
WORKER_LIFETIME = 3600
UI_EVENTS = set("""
    blocked_subagent blocked_approval blocked_queue blocked_busy blocked_stream
    blocked_loading blocked_draft blocked_review blocked_attachment blocked_component
    blocked_send_error hidden request pending received empty invalid http_error
    offline timeout cancelled visible accepted_tab accepted_space dismissed unmounted
""".split())
SERVER_EVENTS = set("""
    completed queued recovered waiting_capacity waiting_budget host_budget_lost dispatched claimed duplicate
    skipped_stale skipped_archived skipped_capacity skipped_binding skipped_disabled
    skipped_executor skipped_running goal_not_complete paused_goal_changed turn_mismatch changed_during_sample
    unverified_origin
    stored no_prediction store_error stale_result
    lookup_draft lookup_pending lookup_hit lookup_empty lookup_busy
    lookup_invalid lookup_cancelled helper_error helper_timeout unit_failed
    served server_busy worker_started worker_reused worker_retired host_admitted host_revoked dedicated_admitted
    shared_batch
""".split())
RPC_STAGES = set("""starting initialize account/read account/rateLimits/read config/read thread/read
    thread/goal/get thread/resume thread/sample thread/unsubscribe abstained validation""".split())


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


def inventory(preflight):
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
    return workspaces, budget, systemd, port


def capacity(preflight=False, *, admitted=False, dispatching=False, dedicated=False):
    workspaces, budget, systemd, port = inventory(preflight)
    # Shared admission reserves the last slot for a foreground job. An
    # admitted sample may finish after that job starts.
    shared = workspaces <= (7 if admitted and not preflight else 6)
    if shared and not dedicated and not dispatching:
        return False
    # Release probes also use capacity(preflight=True). Only the monitor
    # dispatching the fixed unit may request the additional reservation.
    separate = ((not preflight or dispatching) and budget == b'1' and systemd == b'1'
                and backend_allows_prediction_slot(port))
    check(separate or (shared and not dedicated))
    return separate


def exclusive(name):
    handle = (STORE / name).open('a')
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise
    return handle


def peer(channel):
    pid, uid, _ = struct.unpack('3i', channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    return pid, uid


def host_endpoint():
    # /run is root controlled. A stale socket must never become a grant.
    info = HOST_SOCKET.lstat()
    check(stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid()
          and stat.S_IMODE(info.st_mode) == 0o600)
    return info.st_dev, info.st_ino


def host_preflight():
    # No shared sampler, no explicit opt-out, and no simultaneous backend
    # reservation. All Green writer identity and disable guards still apply.
    if not HOST_SOCKET.exists():
        return None
    _, budget, systemd, _ = inventory(preflight=True)
    if budget is not None:
        return None  # The writer's explicit policy takes precedence on handover.
    check(systemd == b'1')
    return host_endpoint()


def owner_reserve():
    # Mirror the owner's protected allowance floor only. Project leases,
    # scheduler permissions and host admission remain separate controls.
    directory = OWNER_POLICY.parent.lstat()
    check(stat.S_ISDIR(directory.st_mode) and directory.st_uid == os.getuid()
          and not directory.st_mode & 0o022)
    with open(OWNER_POLICY, 'r', opener=lambda path, flags: os.open(
            path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as file:
        info = os.fstat(file.fileno())
        check(stat.S_ISREG(info.st_mode) and info.st_uid == directory.st_uid
              and not info.st_mode & 0o022 and info.st_size <= 65536)
        policy = json.load(file)
    reserve = policy['reserveBp']
    check(policy['version'] == 1 and type(reserve) is int and 0 <= reserve <= 10000)
    return reserve / 100


def budget_valid_for(body, now, reserve):
    # The ordinary allowance and paid-credit ledger have separate freshness.
    # This check is only a veto. Codex must also confirm included usage.
    allowance = body['normalAllowance']
    check(body['contractVersion'] == 'account-credit-budget-v1'
          and body['scope'] == 'all-account-use' and body['unit'] == 'credit'
          and allowance['fresh'] is True)
    stop = body['admission']['stopLaunchingMoreTurns']
    check(stop is False or stop is None)
    night = body['weeklyCredits'].get('overnight')
    if night is not None:
        check(night['contractVersion'] == 'overnight-credit-checkpoint-v1'
              and night['stopLaunchingMoreTurns'] is False and night['fresh'] is True)
    observed = dt.datetime.fromisoformat(body['observedAt'])
    age = (now - observed).total_seconds()
    check(0 <= age < 60)
    seconds = min(5, 60 - age)
    if night is not None:
        start = dt.datetime.fromisoformat(night['observedAt'])
        end = dt.datetime.fromisoformat(night['expiresAt'])
        check(start <= now < end <= start + dt.timedelta(seconds=60))
        seconds = min(seconds, (end - now).total_seconds())
    weekly = allowance['weekly']
    check(10080 <= weekly['windowMinutes'] <= 20160)
    windows = [(weekly, 100 - reserve)]
    if allowance.get('shortWindow') is not None:
        windows.append((allowance['shortWindow'], 100))
    else:
        check(allowance['shortWindowStatus'] == 'not_reported')
    for window, limit in windows:
        used = window['usedPercent']
        reset = dt.datetime.fromisoformat(window['resetsAt'])
        check(type(used) in (int, float) and 0 <= used < limit and now < reset)
        seconds = min(seconds, (reset - now).total_seconds())
    return seconds


def verify_included_usage(report, reserve, now):
    # The app-server checks ordinaryUsageAllowed against its active account.
    # Credits, reset coupons and plan names alone are never authorization.
    check(report['ordinaryUsageAllowed'] is True)
    bucket = report['rateLimits']
    check(bucket['planType'] in ('plus', 'pro', 'prolite', 'promax')
          and bucket['spendControlReached'] is False and bucket.get('rateLimitReachedType') is None)
    individual = bucket.get('individualLimit')
    if individual is not None:
        check(individual['remainingPercent'] > 0 and individual['resetsAt'] > now)
    found_weekly = False
    for key in ('primary', 'secondary'):
        window = bucket.get(key)
        if window is None:
            continue
        mins, used = window['windowDurationMins'], window['usedPercent']
        check(type(mins) is int and 0 < mins <= 20160 and window['resetsAt'] > now)
        weekly = mins >= 10080
        found_weekly |= weekly
        check(type(used) in (int, float) and 0 <= used < (100 - reserve if weekly else 100))
    check(found_weekly)


def cu_observation(path):
    # No provider refresh, redirects or wallet fallback.
    conn = http.client.HTTPConnection('127.0.0.1', 4177, timeout=0.5)
    try:
        conn.request('GET', path)
        response = conn.getresponse()
        check(response.status == 200)
        raw = response.read(65537)
        check(len(raw) <= 65536)
        return json.loads(raw)
    finally:
        conn.close()


def host_budget_deadline():
    try:
        reserve = owner_reserve()
        body = cu_observation('/api/credits/budget')
        return time.monotonic() + budget_valid_for(body, dt.datetime.now(dt.timezone.utc), reserve)
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError,
            AttributeError, OverflowError, RecursionError):
        raise Rejected('host_budget_lost') from None


class HostConnection:
    """The monitor can only connect to a socket already provisioned by PID 1."""
    def __init__(self, endpoint):
        channel = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        try:
            channel.settimeout(0.5)
            channel.connect(str(HOST_SOCKET))
            check(peer(channel) == (1, 0) and host_endpoint() == endpoint)
            channel.setblocking(True)
        except Exception:
            channel.close()
            raise
        self.stdin = self.stdout = channel
        self.endpoint = endpoint

    def poll(self):
        try:
            data = self.stdout.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT)
        except BlockingIOError:
            return None
        except OSError:
            return 1
        return None if data else 0


def monitor_owns_queue(pid):
    info = (STORE / 'watch.lock').stat()
    key = (os.major(info.st_dev), os.minor(info.st_dev), info.st_ino)
    for line in Path('/proc/locks').read_text().splitlines():
        parts = line.split()
        if parts[1:5] == ['FLOCK', 'ADVISORY', 'WRITE', str(pid)]:
            major, minor, inode = parts[5].split(':')
            if (int(major, 16), int(minor, 16), int(inode)) == key:
                return True
    return False


def verify_host_service():
    # Only the host manager can grant this budget. A user transient unit,
    # copied environment, ordinary pipe or process name is insufficient.
    group, = [line[3:] for line in Path('/proc/self/cgroup').read_text().splitlines()
              if line.startswith('0::')]
    unit = Path(group).name
    check(unit.startswith('vk-composer-prediction@') and unit.endswith('.service'))
    expected = dict(FragmentPath=HOST_TEMPLATE, ControlGroup=group, MainPID=str(os.getpid()),
                    ActiveState='active', User='mcp', KillMode='control-group',
                    MemoryMax=str(1024**3), TasksMax='128', CPUQuotaPerSecUSec='1s',
                    NoNewPrivileges='yes')
    output = subprocess.check_output(['/usr/bin/systemctl', '--system', 'show', unit,
                                      '--property=' + ','.join(expected)], text=True, timeout=1)
    check(dict(line.split('=', 1) for line in output.splitlines()) == expected)


class HostReservation:
    def __init__(self):
        with socket.fromfd(0, socket.AF_UNIX, socket.SOCK_SEQPACKET) as channel:
            check(channel.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) == socket.SOCK_SEQPACKET)
            check(channel.getsockname() == str(HOST_SOCKET))
            self.monitor, uid = peer(channel)
            check(uid == os.getuid() and self.monitor > 1)
        self.endpoint = host_endpoint()
        self.budget_deadline = 0
        self.verify()

    def present(self):
        try:
            check(host_endpoint() == self.endpoint)
        except (OSError, ValueError):
            raise Rejected('host_revoked') from None
        if time.monotonic() >= self.budget_deadline:
            self.budget_deadline = host_budget_deadline()

    def verify(self):
        verify_host_service()
        check(monitor_owns_queue(self.monitor))
        check(host_preflight() == self.endpoint)


def launch(work, *, persistent=False):
    flags = ('shell_tool unified_exec apply_patch_freeform js_repl code_mode apps plugins '
             'remote_plugin hooks plugin_hooks multi_agent multi_agent_v2 browser_use '
             'computer_use in_app_browser tool_search tool_suggest skill_search memories '
             'skill_mcp_dependency_install request_permissions_tool search_tool sleep_tool').split()
    config = {'features.' + flag: False for flag in flags}
    config.update({'features.goals': True, 'project_doc_max_bytes': 0, 'web_search': 'disabled',
                   'features.skip_host_skill_discovery': True, 'skills.include_instructions': False,
                   'features.view_image': False})
    if persistent:
        config['thread_unload_delay_secs'] = 0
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
        self.process = process
        self.buf = b''
        self.initialized = False
        self.sequence = 0
        self.begin(started)

    def begin(self, started):
        self.account_checked = False
        self.stage = "starting"
        self.started = started
        self.deadline = started + UNIT_BUDGET - CLEANUP_RESERVE
        self.ids = None
        self.check_owner = None

    def send(self, **data):
        self.process.stdin.write(json.dumps(data).encode() + b'\n')
        self.process.stdin.flush()

    def call(self, method, **params):
        check(method in ('initialize', 'config/read', 'account/read', 'account/rateLimits/read', 'thread/read',
                         'thread/resume', 'thread/goal/get', 'thread/sample', 'thread/unsubscribe'))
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
        self.sequence += 1
        request_id = f'{self.sequence}:{method}'
        self.send(id=request_id, method=method, params=params)
        closing = method == 'thread/unsubscribe'
        closed = False
        response = None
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
                    self.send(id='stop', method='thread/sample/cancel', params={'requestId': request_id})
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
                check('method' not in msg and msg['id'] == request_id and response is None)
                if 'error' in msg:
                    raise RpcError()
                response = msg['result']
                if not closing:
                    return response
                check(response['status'] == 'unsubscribed')
            elif closing and msg.get('method') == 'thread/closed':
                closed = msg['params']['threadId'] == params['threadId'] or closed
            if closing and closed and response is not None:
                return response


def initialize(rpc):
    if not getattr(rpc, 'initialized', False):
        init = rpc.call('initialize', clientInfo=dict(name='vk_composer', version='1'),
                        capabilities=dict(experimentalApi=True))
        check(init['userAgent'].split()[0].endswith('/' + RELEASE.name))
        rpc.send(method='initialized')
        rpc.initialized = True
    check(rpc.call('account/read')['account']['type'] == 'chatgpt')


def suggest(rpc, binding, recheck, *, legacy_owner=None):
    thread, start, end = binding
    if not getattr(rpc, 'account_checked', False):
        initialize(rpc)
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


class Sampler:
    """Own one private app-server and its scratch directory inside the fixed unit."""
    def __init__(self, persistent):
        self.persistent = persistent
        self.resources = ExitStack()
        self.rpc = None

    def close(self):
        self.resources.close()
        self.rpc = None

    def acquire(self, started, ids, guard):
        if self.rpc is None:
            work = self.resources.enter_context(
                tempfile.TemporaryDirectory(dir=SSD, prefix='vk-composer-active-'))
            process = launch(work, persistent=self.persistent)
            self.resources.callback(process.stdout.close)
            self.resources.callback(stop_client, process)
            self.rpc = Client(process, started)
            if self.persistent:
                trace.record(*ids, 'worker_started')
        else:
            self.rpc.begin(started)
            trace.record(*ids, 'worker_reused')
        self.rpc.ids = ids
        self.rpc.check_owner = guard
        return self.rpc


def generate(db, cache, session, execution, *, worker=None, reservation=None, shared_batch=False):
    started = time.monotonic()
    binding = source(db, session, execution)

    dedicated = worker is not None and reservation is None and not shared_batch
    refresh_at = 0

    def check_owner():
        nonlocal refresh_at
        if reservation:
            reservation.present()
        elif dedicated and time.monotonic() >= refresh_at:
            refresh_at = host_budget_deadline()
        try:
            check(source(db, session, execution) == binding)
        except (ValueError, sqlite3.Error):
            raise Rejected('changed_during_sample') from None

    def recheck(admitted=True):
        nonlocal refresh_at
        if reservation:
            reservation.verify()
            reservation.budget_deadline = host_budget_deadline()
        else:
            capacity(admitted=admitted, dedicated=dedicated)
            refresh_at = 0
        check_owner()

    try:
        recheck(admitted=False)
    except Rejected as error:
        if str(error) != 'host_budget_lost':
            raise
        trace.record(session, execution, 'waiting_budget')
        return 'waiting_budget'
    rpc = None
    if reservation or dedicated:
        # No thread is loaded and no one-shot claim is consumed until the
        # account itself confirms included capacity. The sampler lock is held.
        check(worker is not None)
        if not cache.execute("""SELECT 1 FROM predictions
                WHERE session=? AND execution=? AND state='waiting'""",
                (session.bytes, execution.bytes)).fetchone():
            return 'claimed'
        rpc = worker.acquire(started, (session, execution), check_owner)
        try:
            initialize(rpc)
            report = rpc.call('account/rateLimits/read', excludeResetCreditDetails=True,
                              supportsLunaReserve=False)
            verify_included_usage(report, owner_reserve(), time.time())
            rpc.account_checked = True
            recheck(admitted=False)
        except (OSError, ValueError, KeyError, TypeError, RpcError):
            trace.record(session, execution, 'waiting_budget')
            return 'waiting_budget'
    if not claim(cache, session, execution):
        trace.record(session, execution, 'duplicate')
        return 'claimed'
    trace.record(session, execution, 'claimed')
    if reservation:
        trace.record(session, execution, 'host_admitted')
    elif dedicated:
        trace.record(session, execution, 'dedicated_admitted')
    text = None
    sampler = worker or Sampler(persistent=False)
    try:
        # Honour claims from the previous, on-demand version during rollout.
        legacy = Path('/run/user') / str(os.getuid()) / 'vk-composer' / (execution.hex + '.claim')
        if legacy.exists():
            trace.record(session, execution, 'duplicate')
            return 'claimed'
        if rpc is None:
            rpc = sampler.acquire(started, (session, execution), check_owner)
        try:
            result = suggest(rpc, binding, recheck,
                             legacy_owner=lambda: owns_legacy_thread(
                                 db, session, execution, binding[0]))
            if worker is not None:
                # Unsubscribe alone is asynchronous. Reuse requires a matching
                # thread/closed notification as well as the successful response.
                rpc.deadline = min(rpc.deadline, time.monotonic() + 2)
                try:
                    rpc.call('thread/unsubscribe', threadId=binding[0])
                except (TimeoutError, RpcError) as error:
                    # A slow unload must not eat an already validated preview.
                    # Stop this client first, then verify the owner again.
                    reason = 'timeout' if isinstance(error, TimeoutError) else 'rpc_error'
                    trace.record(session, execution, reason + ':thread/unsubscribe')
                    sampler.close()
                    trace.record(session, execution, 'worker_retired')
                recheck()
            text = result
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
            rpc.check_owner = None
            rpc.ids = None
        return 'prepared'
    finally:
        try:
            if worker is None or text is None:
                sampler.close()
            saved = finish(cache, session, execution, text)
        except sqlite3.Error:
            trace.record(session, execution, 'store_error')
            raise
        event = ('stored' if text else 'no_prediction') if saved else 'stale_result'
        trace.record(session, execution, event, elapsed=int((time.monotonic() - started) * 1000))


def worker_revision():
    config = (CODEX / 'config.toml').stat()
    return CURRENT_RELEASE.resolve(strict=True), config.st_ino, config.st_mtime_ns


def worker_loop(db, cache, *, host=False, shared_batch=False):
    # One private pipe from the existing monitor. Each frame is exactly two
    # UUIDs, never a prompt or a model override. No pipelining or extra queue.
    check(not (host and shared_batch))
    reservation = HostReservation() if host else None
    if not reservation:
        check(any(line.startswith('0::') and line.endswith('/' + UNIT)
                  for line in Path('/proc/self/cgroup').read_text().splitlines()))
    with exclusive('sample.lock'):
        serve_worker(db, cache, reservation, shared_batch=shared_batch)


def serve_worker(db, cache, reservation, *, shared_batch=False):
    revision = worker_revision()
    check(revision[0] == RELEASE)
    expires = time.monotonic() + WORKER_LIFETIME - UNIT_BUDGET - 5
    idle_until = time.monotonic() + WORKER_IDLE
    sampler = Sampler(persistent=True)
    try:
        while time.monotonic() < min(expires, idle_until):
            # Shared capacity is only for a ready backlog. Release it promptly
            # if the monitor stalls or loses its next eligible row.
            ready = select.select([0], [], [], 2 if shared_batch else 5)[0]
            if (not enabled(db) or worker_revision() != revision
                    or (sampler.rpc and sampler.rpc.process.poll() is not None)):
                break
            if not ready:
                if shared_batch:
                    break
                if reservation:
                    reservation.verify()
                else:
                    capacity(dedicated=True)
                continue
            frame = os.read(0, 33 if reservation else 32)
            if not frame:
                break
            check(len(frame) == 32)
            session, execution = UUID(bytes=frame[:16]), UUID(bytes=frame[16:])
            # Keep the previous per-request hard limit even if a client blocks
            # outside the RPC read loop. systemd reaps this unit's children.
            signal.alarm(UNIT_BUDGET)
            result = generate(db, cache, session, execution, worker=sampler,
                              reservation=reservation, shared_batch=shared_batch)
            signal.alarm(0)
            if result == 'waiting_budget':
                os.write(1, b'0')
            if result != 'prepared':
                break
            idle_until = time.monotonic() + WORKER_IDLE
            os.write(1, b'1')
            if sampler.rpc is None or (shared_batch and not cache.execute(
                    "SELECT 1 FROM predictions WHERE state='waiting' LIMIT 1").fetchone()):
                break
    finally:
        sampler.close()


def dispatch(session, execution, *, persistent=False, shared_batch=False):
    # The same fixed unit is counted by both the shared and separate policies.
    lifetime = WORKER_LIFETIME if persistent else UNIT_BUDGET
    check(not shared_batch or persistent)
    args = ['--shared-batch' if shared_batch else '--worker'] if persistent else [
        '--generate', str(session), str(execution)]
    return subprocess.Popen([
        '/usr/bin/systemd-run', '--user', '--pipe', '--wait', '--quiet', '--collect',
        '--unit=' + UNIT, f'--property=RuntimeMaxSec={lifetime}', '--property=MemoryMax=1G',
        '--property=TasksMax=128', '--property=TimeoutStopSec=2', '--property=UMask=0077',
        '--property=Nice=10', '--property=KillMode=control-group',
        '/usr/bin/python3', '-I', '-B', str(Path(__file__).resolve()),
        *args],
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
    with exclusive('watch.lock'):
        monitor(db, cache)


def monitor(db, cache):
    allow_concurrent_reads(cache)
    # A crash after claiming must never cause a second inference. A unit
    # still running owns its result until it exits.
    if cache.execute("SELECT 1 FROM predictions WHERE state='started'").fetchone():
        with exclusive('sample.lock'):
            status = subprocess.check_output(['systemctl', '--user', 'show', UNIT,
                '-p', 'ActiveState', '--value'], text=True, timeout=2).strip()
            check(status in ('inactive', 'failed'))
            cache.execute("UPDATE predictions SET state='done' WHERE state='started'")
    tracker = Completions(db)
    priority = ReaderPriority()
    job = None
    worker = None
    shared_batch = False
    print('ready', flush=True)
    buffered = b''
    next_scan = 0
    deferred = None
    next_host_attempt = 0
    budget_hold = 0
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
            if worker is not None and job is worker:
                if select.select([worker.stdout], [], [], 0)[0]:
                    try:
                        ack = os.read(worker.stdout.fileno(), 1)
                    except ConnectionResetError:
                        ack = b''
                    if ack == b'1':
                        print('prepared', flush=True)
                        job = None
                    elif ack == b'0' and not shared_batch:
                        # Avoid polling Codex for every queued completion.
                        budget_hold = time.monotonic() + 60
                        job = None
            if worker is not None and worker.poll() is not None:
                if job is worker:
                    # Only started claims become terminal. An unclaimed frame
                    # stays waiting after a race with idle exit or admission loss.
                    finish(cache, session, execution)
                    trace.record(session, execution, 'worker_retired')
                    if isinstance(worker, HostConnection):
                        next_host_attempt = time.monotonic() + 2
                    job = None
                worker.stdin.close()
                worker.stdout.close()
                worker = None
                shared_batch = False
            if job is not None and job is worker:
                continue
            if shared_batch and worker.stdin.closed:
                continue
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
                if shared_batch:
                    worker.stdin.close()
                continue
            session, execution = map(lambda b: UUID(bytes=b), row)
            try:
                source(db, session, execution)
            except ValueError:
                trace.record(session, execution, blocked_reason(db, session, execution))
                cache.execute("DELETE FROM predictions WHERE session=? AND execution=? AND state='waiting'", row)
                continue
            try:
                endpoint = host_preflight() if worker is None or isinstance(worker, HostConnection) else None
                if isinstance(worker, HostConnection):
                    check(endpoint == worker.endpoint)
                if endpoint:
                    if time.monotonic() < budget_hold:
                        continue
                    check(time.monotonic() >= next_host_attempt)
                    try:
                        host_budget_deadline()
                    except Rejected:
                        budget_hold = time.monotonic() + 5
                        if deferred != (execution, 'budget'):
                            trace.record(session, execution, 'waiting_budget')
                            deferred = (execution, 'budget')
                        continue
                    if worker is None:
                        worker = HostConnection(endpoint)
                    separate = True
                elif worker is None:
                    separate = capacity(preflight=True, dispatching=True)
                elif shared_batch:
                    # Never take the last foreground slot for the next item,
                    # even if the previous sample could finish with seven busy.
                    check(not capacity() and not HOST_SOCKET.exists())
                    separate = False
                else:
                    separate = capacity(dedicated=True)
                if separate and not endpoint:
                    if time.monotonic() < budget_hold:
                        continue
                    try:
                        host_budget_deadline()
                    except Rejected:
                        budget_hold = time.monotonic() + 5
                        if deferred != (execution, 'budget'):
                            trace.record(session, execution, 'waiting_budget')
                            deferred = (execution, 'budget')
                        continue
            except (ValueError, OSError, subprocess.SubprocessError):
                if shared_batch:
                    worker.stdin.close()
                if deferred != (execution, 'capacity'):
                    trace.record(session, execution, 'waiting_capacity')
                    deferred = (execution, 'capacity')
                continue
            deferred = None
            dispatched = time.monotonic()
            backlog = not separate and worker is None and cache.execute(
                "SELECT 1 FROM predictions WHERE state='waiting' LIMIT 1 OFFSET 1").fetchone()
            if backlog:
                worker = dispatch(session, execution, persistent=True, shared_batch=True)
                shared_batch = True
                trace.record(session, execution, 'shared_batch')
            if separate or shared_batch:
                if worker is None:
                    worker = dispatch(session, execution, persistent=True)
                check(os.write(worker.stdin.fileno(), session.bytes + execution.bytes) == 32)
                job = worker
            else:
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
    if worker is not None:
        worker.stdin.close()
    elif job is not None:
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
        if mode in ('--worker', '--host-worker', '--shared-batch'):
            return worker_loop(db, cache, host=mode == '--host-worker',
                               shared_batch=mode == '--shared-batch')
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
            with exclusive('sample.lock'):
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
