"""Bounded Codex protocol experiment. No VK sessions, production turns or UI changes.

Build a synthetic conversation against a loopback fixture, validate the live
connection, then resume that same fixture on an independent app-server.
Default is entirely fixture-backed. --verify creates one archived native QA thread,
with one potentially metered source response and one potentially metered sample. Never accept arbitrary prompts or paths.
"""
import argparse
from contextlib import contextmanager, ExitStack
import http.server
import json
import os
from pathlib import Path
import queue
import re
import signal
import subprocess
import tempfile
import threading
import time

CASES = {
    'queue': [
        ('Investigate lost queued follow-ups in Vibe. Reproduce first. No deployment.',
         'I reproduced the loss on a session switch. The stale autosave clears the queued message.'),
        ('Fix it and check both desktop and mobile. Keep this local.',
         'I scoped autosave to the session and added a regression test. Desktop passes. '
         'The mobile check is still outstanding because the previous fixture had no touch support. '
         'I found an existing touch-enabled Chromium fixture in the repo.'),
    ],
    'release': [
        ('We need the scrolling fix without losing the new unread indicators. '
         'Do not publish anything until I have reviewed the preview.',
         'The staging build lacks the unread patch. I will reconcile against the current live source.'),
        ('How did the reconciliation go?',
         'The candidate preserves all pinned inputs except the three reviewed scrolling changes. '
         'The preservation check passes, and I have a local build ready.'),
    ],
    'done': [('No further work after this. Just confirm whether the branch is clean.',
              'The branch is clean. All requested work is complete.')],
}
PROMPT = (
    'Predict the next message from the user, in their language and style. '
    'Use their objectives, unresolved work and earlier constraints. '
    'Do not perform the task or call tools. Never invent permission or consent. '
    'Return only one short editable message (at most 24 words), or exactly '
    'NO_PREDICTION if the task is finished or there is no clear next message.'
)
MODEL = 'gpt-6.1-sol'
DISABLED = ('shell_tool unified_exec apply_patch_freeform js_repl code_mode apps plugins '
            'remote_plugin hooks plugin_hooks multi_agent multi_agent_v2 goals browser_use '
            'computer_use in_app_browser tool_search tool_suggest skill_search '
            'skill_mcp_dependency_install request_permissions_tool search_tool sleep_tool').split()


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def admission():
    for prefix in ('VK_', 'VK_LAB_'):
        require(not os.getenv(prefix + 'DISABLE_CODEX_EXECUTIONS'), 'Execution hold')
    require(not os.getenv('VK_CAPACITY_EXECUTION_ID'), 'Scheduled execution')
    units = subprocess.check_output([
        'systemctl', '--user', 'list-units', 'vk-exec-codex-*.service',
        '--state=running', '--no-legend', '--no-pager', '--plain'
    ], text=True).splitlines()
    limit = min(int(os.environ.get(prefix + 'CODEX_MAX_ACTIVE_EXECUTIONS', '8'))
                for prefix in ('VK_', 'VK_LAB_'))
    require(len(units) < limit, 'No free native capacity')


class Rpc:
    def __init__(self, process):
        self.process = process
        self.events = queue.Queue()
        self.sequence = 0
        self.turns = []
        threading.Thread(target=self.pump, daemon=True).start()

    def pump(self):
        for line in self.process.stdout:
            self.events.put(line)
        self.events.put(None)

    def send(self, message):
        self.process.stdin.write(json.dumps(message) + '\n')
        self.process.stdin.flush()

    def read(self, deadline):
        try:
            raw = self.events.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty:
            raise TimeoutError('app-server deadline') from None
        require(raw, 'app-server stopped')
        event = json.loads(raw)
        require('method' not in event or 'id' not in event, 'Unexpected server request')
        require(event.get('method') != 'model/rerouted', 'Unplanned model reroute')
        if event.get('method') == 'turn/started':
            self.turns.append(event['params']['turn']['id'])
        return event

    def call(self, method, params, *, reject=False):
        self.sequence += 1
        self.send(dict(id=self.sequence, method=method, params=params))
        deadline = time.monotonic() + (35 if method == 'thread/sample' else 25)
        while True:
            event = self.read(deadline)
            if event.get('id') != self.sequence:
                continue
            if 'error' in event:
                error = event['error']
                if reject:
                    return error
                # No private server diagnostics or account data in test output.
                reason = error.get('message', '').split(':')[0]
                safe = reason if reason.startswith('sample ') else str(error['code'])
                raise RuntimeError(f'{method} failed ({safe})')
            require(not reject, 'Unexpected RPC success')
            return event['result']

    def fixture_turn(self, thread, text):
        result = self.call('turn/start', dict(threadId=thread, input=[
            dict(type='text', text=text, text_elements=[])]))
        turn = result['turn']['id']
        deadline = time.monotonic() + 60
        while True:
            event = self.read(deadline)
            if event.get('method') == 'turn/completed':
                end = event['params']['turn']
                require(end['id'] == turn and end['status'] == 'completed', 'Synthetic source turn failed')
                return turn


@contextmanager
def server(work, fixture, *, native=False):
    admission()
    overrides = {'features.' + flag: False for flag in DISABLED}
    overrides.update({'project_doc_max_bytes': 0, 'web_search': 'disabled',
                      'model_reasoning_effort': 'low', 'features.skip_host_skill_discovery': True,
                      'skills.include_instructions': False, 'include_environment_context': False,
                      'include_collaboration_mode_instructions': False,
                      'include_apps_instructions': False, 'tools.view_image': False,
                      'sqlite_home': str(work), 'log_dir': str(work),
                      'model_provider': 'openai' if native else 'fixture'})
    env = dict(PATH=os.environ['PATH'], HOME=str(work), CODEX_HOME=str(work), TMPDIR=str(work))
    if fixture:
        overrides.update({
            'model_providers.fixture.name': 'VK synthetic conversation',
            'model_providers.fixture.base_url': f'http://127.0.0.1:{fixture.server_port}/v1',
            'model_providers.fixture.wire_api': 'responses',
            'model_providers.fixture.requires_openai_auth': False})
    if native:
        # Standard native authentication only. No credentials are copied or handled.
        env['CODEX_HOME'] = os.environ['CODEX_HOME']
        env['HOME'] = os.environ['HOME']
        overrides['features.memories'] = False
        # Disable configured MCP names and verify the effective config below.
        with (Path(env['CODEX_HOME']) / 'config.toml').open() as config:
            for line in config:
                name = re.match(r'^\s*\[mcp_servers\.([a-zA-Z0-9_-]+)\]', line)
                if name:
                    overrides[f'mcp_servers.{name[1]}.enabled'] = False
    command = [os.environ['VK_CODEX_BASE_COMMAND'], 'app-server']
    for key, value in overrides.items():
        command.extend(['-c', f'{key}={json.dumps(value)}'])
    process = subprocess.Popen(command, cwd=work, env=env, stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               text=True, start_new_session=True)
    try:
        rpc = Rpc(process)
        init = rpc.call('initialize', dict(clientInfo=dict(name='vk_composer_probe', version='1'),
                                           capabilities=dict(experimentalApi=True)))
        rpc.send(dict(method='initialized'))
        require('0.177.4' in init['userAgent'], 'Requalify changed launcher')
        yield rpc
    finally:
        process.stdin.close()
        try:
            process.wait(timeout=4)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=5)


class Fixture(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['content-length'])))
        n = len(self.server.requests)
        self.server.requests.append((body, self.headers.get('x-codex-turn-metadata')))
        reply = self.server.replies[n] if n < len(self.server.replies) else 'NO_PREDICTION'
        if reply == 'hold':
            self.server.entered.set()
            self.server.release.wait(timeout=8)
        rid = f'fixture-{n}'
        item = dict(type='message', id='msg-' + rid, role='assistant', phase='final_answer',
                    content=[dict(type='output_text', text=reply)])
        # Distinct synthetic counters to verify RPC passthrough only.
        usage = dict(input_tokens=123, input_tokens_details=dict(cached_tokens=67),
                     output_tokens=8, total_tokens=131)
        if reply == 'tool':
            item = dict(type='function_call', name='nonexistent_test_tool',
                        call_id='no-execution', arguments='{}')
        events = [dict(type='response.created', response=dict(id=rid)),
                  dict(type='response.output_item.done', item=item),
                  dict(type='response.completed', response=dict(id=rid, output=[], usage=usage))]
        data = ''.join(f'event: {e["type"]}\ndata: {json.dumps(e)}\n\n' for e in events).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            if reply != 'hold':
                raise


def sample_params(thread, turn):
    return dict(threadId=thread, expectedTurnId=turn, prompt=PROMPT, effort='low',
                threadSource='composer_predictions', turnTrigger='composer_predictions',
                responsesapiClientMetadata=dict(generation_trigger='composer_prediction'),
                disableMcp=True)


def read_turns(rpc, thread):
    return rpc.call('thread/read', dict(threadId=thread, includeTurns=True))['thread']['turns']


def prediction(result, turn):
    require(result.get('sourceTurnId') == turn and result.get('responseId'), 'Stale sample')
    text = (result.get('text') or '').strip()
    if not text or text == 'NO_PREDICTION' or len(text) > 240 or len(text.splitlines()) != 1:
        return None
    if text.startswith(('{', '[', '`', '/')) or not text.isprintable():
        return None
    return text


def sample(rpc, thread, turn):
    before = read_turns(rpc, thread)
    require(before[-1]['id'] == turn and before[-1]['status'] == 'completed', 'Not settled')
    count = len(rpc.turns)
    start = time.monotonic()
    result = rpc.call('thread/sample', sample_params(thread, turn))
    elapsed = round((time.monotonic() - start) * 1000)
    require(read_turns(rpc, thread) == before and len(rpc.turns) == count, 'Parent changed')
    return dict(ms=elapsed, prediction=prediction(result, turn),
                **{key: result.get(key) for key in ('inputTokens', 'cachedInputTokens', 'outputTokens')})


def cancel_test(rpc, fixture, thread, turn):
    # Keep a mock response pending. Parent reads must work before cancellation.
    before = read_turns(rpc, thread)
    count = len(rpc.turns)
    request_id = 'cancel-this-fixture'
    rpc.send(dict(id=request_id, method='thread/sample', params=sample_params(thread, turn)))
    try:
        require(fixture.entered.wait(timeout=4), 'Sample did not reach fixture')
        require(read_turns(rpc, thread) == before, 'Parent unavailable while sampling')
        rpc.send(dict(id='stop', method='thread/sample/cancel', params=dict(requestId=request_id)))
        replies = {}
        deadline = time.monotonic() + 4
        while len(replies) != 2:
            event = rpc.read(deadline)
            if event.get('id') in ('stop', request_id):
                replies[event['id']] = event
        require(replies['stop'].get('result') == {} and
                'canceled' in replies[request_id]['error']['message'], 'Cancellation failed')
    finally:
        fixture.release.set()
    require(read_turns(rpc, thread) == before and len(rpc.turns) == count, 'Parent changed')
    print('Pending parent read and request-specific cancellation passed')


def run(work, case, fixture):
    pairs = CASES[case]
    fixture.requests = []
    fixture.entered = threading.Event()
    fixture.release = threading.Event()
    fixture.replies = [reply for _, reply in pairs] + ['Fixture only.', 'NO_PREDICTION', 'tool', 'hold']
    settings = dict(cwd=str(work), model=MODEL, sandbox='read-only',
                    approvalPolicy='on-request', serviceTier=None)
    with server(work, fixture) as rpc:
        source = rpc.call('thread/start', dict(**settings, historyMode='legacy'))
        require(source['modelProvider'] == 'fixture', 'Wrong provider')
        thread = source['thread']['id']
        for user, _ in pairs:
            turn = rpc.fixture_turn(thread, user)
        require(len(fixture.requests) == len(pairs), 'Unexpected fixture activity')
        err = rpc.call('thread/prediction/request', dict(threadId=thread, sourceTurnId=turn), reject=True)
        require(err['code'] == -32601, 'Prediction endpoint changed')
        err = rpc.call('thread/sample', sample_params(thread, 'stale'), reject=True)
        require('latest' in err['message'] and len(fixture.requests) == len(pairs), 'Stale sample')
        result = sample(rpc, thread, turn)
        require(result['prediction'] == 'Fixture only.' and result['cachedInputTokens'] == 67,
                'Sample missing')
        print('loaded fixture passed', result['ms'], 'ms')
    with server(work, fixture) as rpc:
        resumed = rpc.call('thread/resume', dict(**settings, threadId=thread, excludeTurns=True))
        require(resumed['thread']['id'] == thread and not resumed['thread']['turns'], 'Wrong resume')
        result = sample(rpc, thread, turn)
        require(result['prediction'] is None, 'Sentinel leaked')
        print('resumed fixture passed', result['ms'], 'ms')
        result = sample(rpc, thread, turn)
        require(result['prediction'] is None, 'Attempted tool should yield null')
        cancel_test(rpc, fixture, thread, turn)
    require(len(fixture.requests) == len(pairs) + 4, 'Unexpected model request count')
    parent = fixture.requests[len(pairs) - 1][0]
    for body, header in fixture.requests[len(pairs):]:
        meta = json.loads(header)
        require(meta['generation_trigger'] == 'composer_prediction' and
                meta['thread_source'] == meta['turn_trigger'] == 'composer_predictions',
                'Missing prediction classification')
        payload = json.dumps(body['input'])
        require(all(payload.count(text) == 1 for pair in pairs for text in pair)
                and payload.count(PROMPT) == 1 and 'Fixture only.' not in payload, 'History mismatch')
        require(body.get('prompt_cache_key') and
                body['prompt_cache_key'] == parent.get('prompt_cache_key'), 'Cache key changed')
    print('All fixture sample requests preserved context, classification and cache key')


def limits(rpc):
    # Compare coarse aggregate buckets only. No balances or personal fields in output.
    data = rpc.call('account/rateLimits/read', {})['rateLimits']
    return {name: (data[name]['usedPercent'], data[name].get('resetsAt'))
            for name in ('primary', 'secondary') if data.get(name)}


def checked_client(stack, work):
    rpc = stack.enter_context(server(work, None, native=True))
    require((rpc.call('account/read', {}).get('account') or {}).get('type') == 'chatgpt',
            'No existing ChatGPT session')
    config = rpc.call('config/read', {'includeLayers': False})['config']
    require(all(config['features'].get(flag) is False
                for flag in ('shell_tool', 'hooks', 'multi_agent', 'plugins'))
            and all(s.get('enabled') is False for s in (config.get('mcp_servers') or {}).values()),
            'Tool restrictions not confirmed')
    return rpc


def routing_check(res):
    require(res['modelProvider'] == 'openai' and res['model'] == MODEL
            and res['reasoningEffort'] == 'low' and res.get('serviceTier') in (None, 'default'),
            'Routing mismatch')


def resume_source(rpc, work, thread):
    # Pin the original routed model. An unqualified resume can resolve to
    # the account's default even when the thread started on another model.
    resumed = rpc.call('thread/resume', dict(
        threadId=thread, cwd=str(work), excludeTurns=True, modelProvider='openai',
        model=MODEL, sandbox='read-only', approvalPolicy='on-request', serviceTier=None,
        developerInstructions='No tools or external actions. Reply briefly, in plain text.'))
    require(resumed['thread']['id'] == thread and not resumed['thread']['turns'],
            'Wrong resume')
    routing_check(resumed)


def verify_native(work, case, resume):
    # The source provider is immutable. Use a separate, explicitly labeled QA
    # root with synthetic input, never a pre-existing thread or workspace.
    with ExitStack() as stack:
        rpc = checked_client(stack, work)
        limits(rpc)
        res = rpc.call('thread/start', dict(
            cwd=str(work), model=MODEL, modelProvider='openai', historyMode='legacy',
            threadSource='vk_composer_probe', sandbox='read-only', approvalPolicy='on-request',
            serviceTier=None, allowProviderModelFallback=False,
            developerInstructions='No tools or external actions. Reply briefly, in plain text.'))
        thread = res['thread']['id']
        try:
            routing_check(res)
            items = []
            for user, reply in CASES[case]:
                items.append(dict(type='message', role='user',
                                  content=[dict(type='input_text', text=user)]))
                items.append(dict(type='message', role='assistant', phase='final_answer',
                                  content=[dict(type='output_text', text=reply)]))
            rpc.call('thread/inject_items', dict(threadId=thread, items=items))
            admission()
            print('One native QA source reply, no retry.', flush=True)
            question = ('That answers it. We are done. Just acknowledge.' if case == 'done'
                        else 'Where does that leave us? Give me a two-sentence status update only.')
            turn = rpc.fixture_turn(thread, question)
            source = read_turns(rpc, thread)[-1]
            answer = [i['text'] for i in source['items'] if i['type'] == 'agentMessage']
            require(source['id'] == turn and answer, 'Missing source reply')
            print('QA reply:', json.dumps(answer[-1][:600]), flush=True)
            startup = 0
            if resume:
                stack.close()
                rpc = None
                start = time.monotonic()
                rpc = checked_client(stack, work)
                resume_source(rpc, work, thread)
                startup = round((time.monotonic() - start) * 1000)
            before = limits(rpc)
            admission()
            print('One native sample, no retry.', flush=True)
            result = sample(rpc, thread, turn)
            result.update(case=case, resumeMs=startup)
            (work / 'measurement.json').write_text(json.dumps(result) + '\n')
            print(json.dumps(result), flush=True)
            after = limits(rpc)
            print('Aggregate rate windows unchanged:',
                  {name: value == after.get(name) for name, value in before.items()})
        finally:
            if rpc is None:
                rpc = checked_client(stack, work)
            rpc.call('thread/archive', dict(threadId=thread))
            print('QA thread archived.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--case', choices=CASES, default='queue')
    parser.add_argument('--verify', action='store_true',
                        help='One potentially metered source reply and sample in a new archived QA thread')
    parser.add_argument('--resume', action='store_true',
                        help='With --verify, close the QA source connection before sampling')
    args = parser.parse_args()
    root = Path('/mnt/vk-storage')
    require(root.is_mount(), 'SSD unavailable')
    work = Path(tempfile.mkdtemp(prefix='vk-composer-probe-', dir=root))
    print('Synthetic test:', work, flush=True)
    with http.server.ThreadingHTTPServer(('127.0.0.1', 0), Fixture) as fixture:
        threading.Thread(target=fixture.serve_forever, daemon=True).start()
        run(work, args.case, fixture)
        fixture.shutdown()
    if args.verify:
        verify_native(work, args.case, args.resume)


if __name__ == '__main__':
    main()
