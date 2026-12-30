#!/usr/bin/env python3
"""Explicit ordinary-worker workaround, using Vibe's existing atomic workflow.

This does not intercept vk_delegate, resume an existing child, authorize a task,
change routing, or retry a failed native action. Callers retain the same request
ID and must reconcile any existing worker before assigning its work here.
"""
import argparse
from copy import deepcopy
import hashlib
import json
import os
import selectors
import shlex
from pathlib import Path
import subprocess
import sys
import time

sys.dont_write_bytecode = True

CONNECTOR = Path('/home/mcp/code/vibe-dot-connector')
SERVICE = 'vibe-kanban-native-review-20261015.service'
# December 28 release. The backend owns durable queued launches, capacity
# admission and ambiguous-dispatch recovery. Unknown binaries still hold.
BACKEND_SHA = 'dbac2e396afcf9b9314d64af46c9e78bc6c5f93f0e7e842f743b925e79dc8754'
WORKFLOW_SHA = '747cf2ce8811abbae359d0e993ede902e3a293ccaf8a77c24ba36e2c4a2463f5'
# Staging's reviewed capacity-aware receipt client (89efb243f).
CAPACITY_WORKFLOW_SHA = '3103ad99f605fed5967556f530dae9c090670333d47c10ae77184e030b2a7abc'
BACKEND_SOURCE = '2e6b23592589e9e3462d6c3716dff7a5089e6fae'
FLOORS = {'assessed': 0, 'routine': 1, 'workhorse': 2, 'frontier': 3}
BUILTIN_SHA = 'e273adcf8c01f6e506f8b6ca325db12193b31c9d627d8b5cdeee20e213a35ccd'
LIMIT = 256 * 1024


class Blocked(ValueError):
    pass


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def read_json(path):
    with open(path, 'rb') as stream:
        data = stream.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise Blocked('metadata_too_large')
    return json.loads(data)


def prepare(request, evidence, now):
    """Keep full owner configuration; never use advisory ranking as admission."""
    if not isinstance(request, dict) or set(request) != {'args', 'executor_config'}:
        raise Blocked('exact_request_required')
    config = deepcopy(request['executor_config'])
    keys = {'executor', 'variant', 'model_id', 'reasoning_id', 'permission_policy', 'agent_id', 'routing'}
    if not isinstance(config, dict) or set(config) - keys or config.get('executor') != 'CODEX':
        raise Blocked('unsupported_executor_config')
    for key in ('variant', 'model_id', 'reasoning_id'):
        if not isinstance(config.get(key), str) or not 1 <= len(config[key]) <= 100:
            raise Blocked('explicit_selected_settings_required')
    if config.get('permission_policy') not in (None, 'AUTO', 'SUPERVISED', 'PLAN'):
        raise Blocked('unsupported_permission_policy')
    policy = config.get('routing')
    if not isinstance(policy, dict) or set(policy) != {'mode', 'floor', 'denied_models', 'allow_escalation'}:
        raise Blocked('complete_owner_routing_policy_required')
    if policy['mode'] != 'shadow' or policy['floor'] not in FLOORS:
        raise Blocked('recommend_only')
    if (not isinstance(policy['denied_models'], list)
            or any(not isinstance(x, str) for x in policy['denied_models'])
            or type(policy['allow_escalation']) is not bool):
        raise Blocked('invalid_owner_constraints')
    model, effort = config['model_id'], config['reasoning_id']
    if model in policy['denied_models']:
        raise Blocked('selected_model_explicitly_excluded')
    profile = evidence['profiles'].get('executors', {}).get('CODEX', {}).get(config['variant'], {}).get('CODEX')
    if not isinstance(profile, dict):
        raise Blocked('selected_profile_unavailable')
    # These change the actual account/runtime, invalidating the native proof.
    if (profile.get('profile') or profile.get('model_provider') or profile.get('oss')
            or any(profile.get('cmd', {}).values())):
        raise Blocked('unbound_native_runtime_override')
    native = evidence['availability'].get('source') == 'native_model_list_v1'
    for catalog in evidence['catalogs']:
        selected = next((m for m in catalog if m['id'] == model), None)
        if selected is not None and not selected['released']:
            raise Blocked('selected_model_or_effort_unavailable')
        if not native and (not selected or effort not in selected['efforts']):
            raise Blocked('selected_model_or_effort_unavailable')
        # Native discovery establishes availability, not task qualification. An
        # explicit owner floor still needs catalog evidence; assessed is advice.
        if policy['floor'] != 'assessed' and (not selected or
                FLOORS[selected['floor']] < FLOORS[policy['floor']]):
            raise Blocked('explicit_owner_floor_not_met')
    available = evidence['availability']
    if (available.get('version') != 1 or not available.get('account_fingerprint')
            or available.get('codex_home') != evidence['codex_home']
            or available.get('launcher') != evidence['launcher']):
        raise Blocked('availability_runtime_binding_changed')
    observed = available.get('observed_at')
    if type(observed) is not int or not 0 <= now - observed <= (30 if native else 86400):
        raise Blocked('availability_observation_stale_or_future')
    # Model usability retains native proof. Current native discovery supplies
    # supported effort values; per-effort paid qualification is not an owner
    # permission and must not veto an otherwise supported explicit selection.
    proof = next((m for m in available['models'] if m['id'] == model), {})
    at = proof.get('verified_at')
    if native:
        if not proof.get('discovered') or effort not in proof.get('supported_efforts', []):
            raise Blocked('selected_model_or_effort_unavailable')
    elif (type(at) is not int or at > now or not proof.get('verified_efforts')
            or (proof.get('discovered') and effort not in proof.get('supported_efforts', []))
            or (not proof.get('discovered') and effort not in proof.get('verified_efforts', []))
            or not (0 <= now - at <= 86400 or (proof.get('discovered')
                    and available.get('runtime') and at <= observed))):
        raise Blocked('selected_model_effort_has_no_current_native_proof')
    args = deepcopy(request['args'])
    for key in ('executor', 'variant', 'model_id', 'reasoning_id'):
        if key in args and args[key] != config[key]:
            raise Blocked('conflicting_selected_settings')
        args[key] = config[key]
    # Profile changes must not alter permissions between prepare and dispatch.
    pin = digest({'config': config, 'profile': profile,
                  'pid': evidence['pid'], 'backend': evidence['backend_sha']})
    return args, config, pin


class PreservedConfig:
    """Wrap the real workflow; retain its auth, reservations and launch claims."""
    def __init__(self, api, request, read_evidence):
        self.api, self.request, self.read_evidence = api, request, read_evidence
        self.args, self.config, self.pin = prepare(request, read_evidence(), int(time.time()))

    def __getattr__(self, name):
        return getattr(self.api, name)

    def recommend_config(self, config):
        for key in ('executor', 'variant', 'model_id', 'reasoning_id'):
            if config.get(key) != self.config[key]:
                raise Blocked('workflow_selection_changed')
        return deepcopy(self.config)

    def post(self, path, payload):
        _, _, current = prepare(self.request, self.read_evidence(), int(time.time()))
        if current != self.pin:
            raise Blocked('profile_or_runtime_changed_before_write')
        if path == '/api/issue-workflows' or path.endswith('/launch'):
            if payload.get('start', {}).get('executor_config') != self.config:
                raise Blocked('full_config_not_preserved')
        return self.api.post(path, payload)


def live_evidence(adapter, native=None):
    pid = subprocess.check_output(['systemctl', '--user', 'show', SERVICE, '-p', 'MainPID', '--value'], text=True).strip()
    if not pid.isdigit() or pid == '0':
        raise Blocked('backend_unavailable')
    with open('/proc/' + pid + '/exe', 'rb') as stream:
        sha = hashlib.file_digest(stream, 'sha256').hexdigest()
    if sha != BACKEND_SHA:
        raise Blocked('backend_changed_review_ordinary_worker_contract')
    # Named path variables only. No credential or authentication files are read.
    names = {'VK_CODEX_ROUTING_AVAILABILITY', 'VK_CODEX_ROUTING_MODELS',
             'VK_CODEX_ROUTING_MODULE', 'VK_CODEX_BASE_COMMAND', 'CODEX_HOME'}
    raw = Path('/proc/' + pid + '/environ').read_bytes().split(b'\0')
    env = {k.decode(): v.decode() for pair in raw if b'=' in pair
           for k, v in [pair.split(b'=', 1)] if k.decode() in names}
    bundle = Path(__file__).with_name('routing_models.builtin.json')
    builtin = bundle.read_bytes() if bundle.is_file() else subprocess.check_output(
        ['git', 'show', BACKEND_SOURCE + ':crates/executors/src/routing_models.json'],
        cwd=Path(__file__).resolve().parents[1])
    if hashlib.sha256(builtin).hexdigest() != BUILTIN_SHA:
        raise Blocked('reviewed_builtin_catalog_changed')
    catalogs = [json.loads(builtin)]
    if env.get('VK_CODEX_ROUTING_MODELS'):
        catalogs.append(read_json(env['VK_CODEX_ROUTING_MODELS']))
    # Both the published catalog and fallback must permit the selected pair;
    # a rejected module cannot silently weaken an explicit selected-model guard.
    if env.get('VK_CODEX_ROUTING_MODULE'):
        catalogs.append(read_json(Path(env['VK_CODEX_ROUTING_MODULE']) / 'models.json'))
    profiles = adapter.http_get('/api/profiles')
    if profiles.get('success') is not True:
        raise Blocked('profiles_unavailable')
    return dict(pid=pid, backend_sha=sha, profiles=json.loads(profiles['data']['content']), catalogs=catalogs,
                availability=native if native is not None else read_json(env['VK_CODEX_ROUTING_AVAILABILITY']),
                codex_home=str(Path(env['CODEX_HOME']).resolve()),
                launcher=env.get('VK_CODEX_BASE_COMMAND', 'codex'))


def native_catalog(rpc, home, launcher):
    """Read availability only: no thread, turn, inference, quota or grant."""
    init = rpc('initialize', {'clientInfo': {'name': 'vk_ordinary_worker_check', 'version': '1'}})
    account = rpc('account/read', {})['account'] or {}
    if account.get('type') != 'chatgpt' or not account.get('email'):
        raise Blocked('native_subscription_identity_unavailable')
    fingerprint = hashlib.sha256(('chatgpt:' + account['email']).encode()).hexdigest()
    models, cursor, seen = [], None, set()
    for _ in range(4):
        page = rpc('model/list', {'includeHidden': True, 'cursor': cursor})
        if not isinstance(page['data'], list) or len(page['data']) > 256:
            raise Blocked('native_catalog_invalid')
        for model in page['data']:
            if model['id'] in {m['id'] for m in models}:
                raise Blocked('native_catalog_conflict')
            models.append({'id': model['id'], 'discovered': True,
                           'supported_efforts': [x['reasoningEffort'] for x in model['supportedReasoningEfforts']]})
        cursor = page.get('nextCursor')
        if not cursor:
            return dict(version=1, source='native_model_list_v1', observed_at=int(time.time()),
                        codex_home=home, launcher=launcher, runtime=init['userAgent'],
                        account_fingerprint=fingerprint, models=models)
        if cursor in seen:
            raise Blocked('native_catalog_cursor_repeated')
        seen.add(cursor)
    raise Blocked('native_catalog_page_limit')


def discover_native(evidence):
    """Bounded official app-server metadata exchange; never send work."""
    env = dict(os.environ, CODEX_HOME=evidence['codex_home'])
    child = subprocess.Popen(shlex.split(evidence['launcher']) + ['app-server'],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, env=env)
    selector, pending, sequence = selectors.DefaultSelector(), bytearray(), 0
    deadline = time.monotonic() + 15
    selector.register(child.stdout, selectors.EVENT_READ)

    def rpc(method, params):
        nonlocal sequence
        if method not in ('initialize', 'account/read', 'model/list'):
            raise Blocked('native_metadata_method_not_allowed')
        sequence += 1
        child.stdin.write((json.dumps(dict(id=sequence, method=method, params=params)) + '\n').encode())
        child.stdin.flush()
        for _ in range(256):
            while b'\n' not in pending:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise Blocked('native_catalog_timeout')
                data = os.read(child.stdout.fileno(), 65536)
                if not data:
                    raise Blocked('native_catalog_process_closed')
                pending.extend(data)
                if len(pending) > LIMIT:
                    raise Blocked('native_catalog_frame_too_large')
            line, _, rest = pending.partition(b'\n')
            pending[:] = rest
            response = json.loads(line)
            if response.get('id') == sequence:
                if 'error' in response:
                    raise Blocked('native_catalog_request_rejected')
                return response['result']
        raise Blocked('native_catalog_message_limit')

    try:
        return native_catalog(rpc, evidence['codex_home'], evidence['launcher'])
    finally:
        selector.close()
        child.stdin.close()
        try:
            child.wait(timeout=2)
        except subprocess.TimeoutExpired:
            child.terminate()
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=2)
        child.stdout.close()


def bind_existing_connector():
    """Use the already configured local connector owner, never invent a grant.

    Only non-secret identity and state locators are copied into this process.
    Shared service settings, credentials and permissions remain untouched.
    """
    pid = subprocess.check_output(['systemctl', '--user', 'show', 'vibe-dot-connector.service',
                                   '-p', 'MainPID', '--value'], text=True).strip()
    if not pid.isdigit() or pid == '0' or Path('/proc/' + pid).stat().st_uid != os.getuid():
        raise Blocked('existing_connector_owner_unavailable')
    names = {'VK_APPROVAL_PRINCIPAL', 'VK_SIDECHAT_STATE', 'VK_SIDECHAT_VIBE_DB'}
    values = {k.decode(): v.decode() for pair in Path('/proc/' + pid + '/environ').read_bytes().split(b'\0')
              if b'=' in pair for k, v in [pair.split(b'=', 1)] if k.decode() in names}
    if not values.get('VK_APPROVAL_PRINCIPAL'):
        raise Blocked('existing_connector_owner_unavailable')
    for key, value in values.items():
        if key in os.environ and os.environ[key] != value:
            raise Blocked('existing_connector_identity_or_state_conflict')
    workflow = hashlib.sha256((CONNECTOR / 'issue_workflow.py').read_bytes()).hexdigest()
    if workflow not in (WORKFLOW_SHA, CAPACITY_WORKFLOW_SHA):
        raise Blocked('workflow_client_changed_review_contract')
    os.environ.update(values)


def authorize_readonly(project):
    """Exercise the existing project's exact authorization without store writes."""
    import connector
    from browser_api import WorkspaceResolver
    from project_collaboration import ProjectCollaboration
    from sidechat import Principal, Store
    from types import SimpleNamespace
    store = Store.reader(connector.ROOT / 'threads.sqlite')
    try:
        context = SimpleNamespace(store=store, resolver=WorkspaceResolver(
            os.environ.get('VK_SIDECHAT_VIBE_DB', '/home/mcp/.local/share/vibe-kanban-green-xdg/vibe-kanban/db.v2.sqlite')))
        ProjectCollaboration.authorize(context, Principal(connector.owner(), 'dot'), project)
    finally:
        store.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('request', type=Path)
    parser.add_argument('--launch', action='store_true', help='Explicitly execute the already-authorized atomic worker request; default only validates.')
    options = parser.parse_args()
    request = read_json(options.request)
    bind_existing_connector()
    sys.path.insert(0, str(CONNECTOR))
    import adapter
    import issue_workflow
    initial, native = live_evidence(adapter), None
    try:
        prepare(request, initial, int(time.time()))
    except Blocked as error:
        if str(error) not in ('selected_model_or_effort_unavailable',
                              'availability_observation_stale_or_future',
                              'selected_model_effort_has_no_current_native_proof'):
            raise
        native = discover_native(initial)
    evidence = lambda: live_evidence(adapter, native)
    args, config, _ = prepare(request, evidence(), int(time.time()))
    args = issue_workflow.validate('create_issue_and_start_workspace', args)
    authorize_readonly(args['project_id'])
    capabilities = issue_workflow.unwrap(adapter.http_get('/api/issue-workflows/capabilities'))
    if capabilities.get('version') != 1 or any(capabilities.get(k) is not True for k in
            ('atomic_reservation', 'conditional_relink', 'durable_launch_receipts')):
        raise Blocked('atomic_backend_unavailable')
    if not options.launch:
        print(json.dumps({'status': 'configuration_validated_no_launch', 'request_id': args['request_id'],
                          'mode': config['routing']['mode'], 'model': config['model_id'],
                          'effort': config['reasoning_id'], 'variant': config['variant'],
                          'permission_policy': config.get('permission_policy'),
                          'project_authorized': True,
                          'remaining': 'Repository, ownership, spending/capacity and atomic native admission are checked at launch.'}))
        return
    runtime = issue_workflow.Runtime(adapter)
    try:
        preserved = PreservedConfig(runtime, request, evidence)
        value = issue_workflow.Workflow(preserved).call('create_issue_and_start_workspace', preserved.args)
        print(json.dumps(value))
    finally:
        runtime.close()


if __name__ == '__main__':
    try:
        main()
    except (Blocked, ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as error:
        # No raw response, profile, prompt or environment in diagnostics.
        safe = str(error) if isinstance(error, Blocked) else type(error).__name__
        print(json.dumps({'status': 'held', 'reason': safe,
                          'action': 'Preserve the request ID; inspect its native receipt before any retry.'}))
        sys.exit(1)
