"""Green release hook. Requalify only the existing Luna classifier and Terra advice.
No user input, production threads, model policy edits or implicit proof carry-over.
"""
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import signal
import subprocess
import tempfile
import time

SSD = Path('/mnt/vk-storage')
AVAIL = SSD / 'vk-green-cutover-20261005/routing-availability.json'
MODULE = SSD / 'vk-cutover-artifacts-20261009/c3c48e63/autoswitch-module/current'
PAIRS = {'gpt-5.6-luna': 'low', 'gpt-6.1-terra': 'medium'}
PROBE = Path(__file__).with_name('codex-composer-probe.py')
if not PROBE.exists():
    PROBE = Path(__file__).resolve().parents[1] / 'testing' / PROBE.name
if hashlib.sha256(PROBE.read_bytes()).hexdigest() != 'c256723af1d5a6a5ed7b834f81bdd73fd0894d8ffe43ac47df343cce683c2a1e':
    raise RuntimeError('Review changed protocol fixture')
qa = runpy.run_path(str(PROBE))
require = qa['require']


def identity(value):
    match = re.fullmatch(r'vk_routing_probe/(\d+\.\d+\.\d+) (\([^()]+\)) [\w.\-]+ \(vk_routing_probe; 1\)', value)
    require(match, 'Unexpected native runtime identity')
    return match.groups()


def check_scope(u, previous):
    require(previous['version'] == 1 and previous['launcher'] == str(u.LAUNCHER)
            and previous['codex_home'] == os.environ['CODEX_HOME'], 'Launcher or home changed')
    manifest = json.loads((MODULE/'manifest.json').read_bytes())
    require((manifest['classifier_model'], manifest['classifier_effort']) == ('gpt-5.6-luna', 'low')
            and manifest['models_sha256'] == u.digest(MODULE/'models.json'), 'Review new classifier or policy')
    models = {m['id']: m for m in json.loads((MODULE/'models.json').read_bytes())}
    old = {m['id']: m for m in previous['models']}
    require(len(old) == len(previous['models']), 'Duplicate model')
    for model, effort in PAIRS.items():
        require(old[model]['verified_efforts'] == [effort] and old[model]['verified_at']
                and models[model]['released'] and effort in models[model]['efforts'],
                'Prior verified pair changed')
    require(all(q['status'] == 'experimental' for q in models['gpt-6.1-terra']['qualifications']),
            'Terra scope changed')
    require(not any(m in models and m not in PAIRS and row['verified_efforts']
                    for m, row in old.items()), 'Review additional active pairs')
    return u.digest(MODULE/'manifest.json')


def discover(rpc, previous, target):
    init = rpc.call('initialize', {'clientInfo': {'name': 'vk_routing_probe', 'version': '1'},
                                   'capabilities': {'experimentalApi': True}})
    runtime = init['userAgent']
    require(identity(runtime) == (target, identity(previous['runtime'])[1]), 'Native release mismatch')
    rpc.send({'method': 'initialized', 'params': {}})
    account = rpc.call('account/read', {})['account']
    require(account['type'] == 'chatgpt' and account.get('email')
            and hashlib.sha256(('chatgpt:' + account['email']).encode()).hexdigest()
            == previous['account_fingerprint'], 'Native account mismatch')
    catalog, cursor = {}, None
    for _ in range(16):
        page = rpc.call('model/list', {'includeHidden': True, 'cursor': cursor})
        for m in page['data']:
            require(m['id'] not in catalog, 'Duplicate discovery')
            catalog[m['id']] = [e['reasoningEffort'] for e in m['supportedReasoningEfforts']]
        cursor = page.get('nextCursor')
        if not cursor:
            break
    require(not cursor and all(e in catalog.get(m, []) for m, e in PAIRS.items()),
            'Incomplete or unsupported model catalog')
    return dict(previous, runtime=runtime, observed_at=int(time.time()), models=[
        dict(id=m, discovered=m in catalog, supported_efforts=catalog.get(m, []),
             verified_efforts=[], verified_at=None) for m in (r['id'] for r in previous['models'])])


@contextlib.contextmanager
def client(u, entry):
    qa['admission']()
    u.validate_host()
    capacity = runpy.run_path(str(u.HELPER))['capacity']
    capacity(preflight=True)
    with tempfile.TemporaryDirectory(dir=u.ROOT) as work:
        # Exercise the backend's actual legacy argument through the wrapper.
        # Supplying the modern spelling here would hide a broken adapter.
        flags = {f'features.{k}': False for k in qa['DISABLED'] + ['memories']}
        flags.update({'tools.view_image': False, 'include_collaboration_mode_instructions': False})
        flags.update({'project_doc_max_bytes': 0, 'web_search': 'disabled',
                      'features.skip_host_skill_discovery': True, 'skills.include_instructions': False,
                      'include_environment_context': False, 'include_apps_instructions': False})
        # As in the installed composer, read server names only to disable them.
        with (Path(os.environ['CODEX_HOME'])/'config.toml').open() as config:
            for line in config:
                match = re.match(r'^\s*\[mcp_servers\.([a-zA-Z0-9_-]+)\]', line)
                if match:
                    flags[f'mcp_servers.{match[1]}.enabled'] = False
        command = [entry, 'app-server', '--log-dir', work]
        for k, v in flags.items():
            command.extend(['-c', k+'='+json.dumps(v)])
        env = {k: os.environ[k] for k in ('PATH', 'HOME', 'CODEX_HOME')}
        proc = subprocess.Popen(command, cwd=work, env=dict(env, TMPDIR=work),
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            yield qa['Rpc'](proc), work, capacity
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=6)


def marker(rpc, work, capacity, model, claim):
    effort = PAIRS[model]
    config = rpc.call('config/read', {'includeLayers': False})['config']
    require(all(m.get('enabled') is False for m in (config.get('mcp_servers') or {}).values())
            and all(config['features'].get(k) is False for k in
                    ('shell_tool', 'hooks', 'plugins', 'multi_agent', 'view_image')), 'Unexpected native tools')
    t = rpc.call('thread/start', dict(model=model, cwd=work, ephemeral=True,
                 approvalPolicy='on-request', sandbox='read-only', serviceTier=None,
                 config={'model_reasoning_effort': effort}, allowProviderModelFallback=False,
                 developerInstructions='No tools or actions. Return exactly ROUTING_OK.'))
    require(t['model'] == model and t['modelProvider'] == 'openai'
            and t['reasoningEffort'] == effort and t.get('serviceTier') in (None, 'default')
            and t['approvalPolicy'] == 'on-request' and t['sandbox']['type'] == 'readOnly',
            'Resolved model or safeguards changed')
    windows = qa['limits'](rpc)
    require(windows and all(0 <= used < 98 and reset > time.time()
                                     for used, reset in windows.values()), 'Usage hold')
    qa['admission']()
    capacity(preflight=True)
    tid = t['thread']['id']
    claim()
    turn = rpc.call('turn/start', dict(threadId=tid, model=model, effort=effort,
                    input=[dict(type='text', text='Return exactly ROUTING_OK.', text_elements=[])]))['turn']['id']
    answers, deadline = [], time.monotonic()+90
    while True:
        event = rpc.read(deadline)
        p = event.get('params', {})
        if p.get('threadId') != tid:
            continue
        if event.get('method') == 'item/completed':
            item = p['item']
            require(p.get('turnId') == turn and item['type'] in ('userMessage', 'reasoning', 'agentMessage'),
                    'Unexpected native item')
            if item['type'] == 'agentMessage':
                answers.append(item['text'].strip())
        if event.get('method') == 'turn/completed':
            require(p['turn']['id'] == turn and p['turn']['status'] == 'completed'
                    and answers == ['ROUTING_OK'], 'Model verification failed')
            return int(time.time())


def qualify(candidate, times):
    now = int(time.time())
    require(set(times) == set(PAIRS) and all(type(t) is int and 0 <= now-t < 86400
                                             for t in times.values()), 'Missing or expired marker')
    for row in candidate['models']:
        m = row['id']
        if m in PAIRS:
            require(PAIRS[m] in row['supported_efforts'], 'Effort unavailable')
            row.update(verified_at=times[m], verified_efforts=[PAIRS[m]])
    return candidate


@contextlib.contextmanager
def lock():
    with AVAIL.with_suffix('.refresh.lock').open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(AVAIL.is_file() and not AVAIL.is_symlink() and AVAIL.stat().st_uid == os.getuid()
                and AVAIL.stat().st_mode & 0o777 == 0o600, 'Unexpected availability file')
        yield


def replace(u, before, after):
    require(AVAIL.read_text() == before, 'Concurrent catalog change')
    u.atomic(AVAIL, after)
    require(AVAIL.read_text() == after, 'Catalog readback failed')


def encode(data):
    return json.dumps(data, indent=2) + '\n'


def readback(u, target):
    """No inference. Compare the published evidence against the real launcher."""
    current = json.loads(AVAIL.read_bytes())
    require(u.active() == target, 'Unexpected active release')
    check_scope(u, current)
    with client(u, u.LAUNCHER) as (rpc, _, _):
        observed = discover(rpc, current, target)
    require(identity(current['runtime']) == identity(observed['runtime'])
            and 0 <= time.time()-current['observed_at'] < 86400, 'Stale release proof')
    for row, actual in zip(current['models'], observed['models'], strict=True):
        if row['verified_efforts']:
            require(row['id'] in PAIRS and row['discovered'] and actual['discovered']
                    and 0 < row['verified_at'] <= time.time()
                    and PAIRS[row['id']] in actual['supported_efforts']
                    and PAIRS[row['id']] in row['supported_efforts'], 'Stale verified pair')


def prepare(u, old, target):
    """Caller owns update.lock. Verify staged wrapper before moving either pointer."""
    release = u.RELEASES / target
    entry = release / 'launcher/codex.mjs'
    require(u.active() == old and old != target and not u.PENDING.exists(), 'Unexpected update')
    require((release/'ready').read_text() == u.fingerprint(release), 'Changed candidate')
    require(entry.read_bytes() == u.LAUNCHER.read_bytes().replace(bytes(u.CURRENT), bytes(release)),
            'Staged launcher mismatch')
    before = AVAIL.read_text()
    previous = json.loads(before)
    require(identity(previous['runtime'])[0] == old, 'Review previous runtime')
    scope = check_scope(u, previous)
    receipt = release/'routing-check.json'
    if receipt.exists():
        check = json.loads(receipt.read_bytes())
        require(check['before'] == before and check['scope'] == scope
                and check['build'] == u.digest(release/'ready'), 'Review staged receipt')
        qualify(json.loads(check['after']), check['times'])
        return check
    require(not (release/'routing.claim').exists(), 'Uncertain routing check, no replay')
    with client(u, entry) as (rpc, work, capacity):
        candidate = discover(rpc, previous, target)
        times = {}
        for model in PAIRS:
            def reserve():
                require(u.active() == old and u.idle() and before == AVAIL.read_text()
                        and scope == check_scope(u, previous), 'Routing admission changed')
                if not times:
                    u.atomic(release/'routing.claim', str(int(time.time())))
            times[model] = marker(rpc, work, capacity, model, reserve)
    after = encode(qualify(candidate, times))
    # Between two independent renames no execution may borrow the other
    # release's evidence. A crash at any point leaves a recoverable journal.
    guard = encode(dict(previous, models=[], observed_at=int(time.time())))
    check = dict(before=before, guard=guard, after=after, scope=scope, times=times,
                 build=u.digest(release/'ready'))
    u.atomic(receipt, encode(check))
    return check


def publish(u, old, target, check):
    """Called under both release locks. Keep the updater's existing recovery protocol."""
    with lock():
        require(check['scope'] == check_scope(u, json.loads(check['before']))
                and check['before'] == AVAIL.read_text() and u.active() == old
                and not u.PENDING.exists() and u.idle(), 'Release or catalog changed')
        u.atomic(u.PENDING, json.dumps([old, target]))
        replace(u, check['before'], check['guard'])
        u.point(old, target)
        replace(u, check['guard'], check['after'])


def restore(u, old, target):
    """Restore only our own states, including crashes on either side of point()."""
    receipt = u.RELEASES / target / 'routing-check.json'
    check = json.loads(receipt.read_bytes())
    require(identity(json.loads(check['before'])['runtime'])[0] == old
            and identity(json.loads(check['after'])['runtime'])[0] == target, 'Recovery mismatch')
    with lock():
        current = AVAIL.read_text()
        require(current in (check['before'], check['guard'], check['after'])
                and u.active() in (old, target), 'Concurrent change requires review')
        if u.active() == target:
            if current != check['guard']:
                replace(u, current, check['guard'])
                current = check['guard']
            u.point(target, old)
        if current != check['before']:
            replace(u, current, check['before'])
