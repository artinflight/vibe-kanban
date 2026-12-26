"""Backend-owned issue lifecycle with optional legacy connector delivery protection.

Authority comes from the existing authenticated owner/project grant. Stable
request IDs bind native transactions; uncertain effects are read, never replayed.
"""
import json
import os
import time
import urllib.error
import urllib.request
import uuid

UUID = {'type': 'string', 'format': 'uuid'}
REQUEST_ID = dict(UUID, description='One nonzero UUID per operation. Retain it and the exact inputs for retries.')
FIELDS = {'request_id': REQUEST_ID, 'project_id': UUID,
          'title': {'type': 'string', 'minLength': 1, 'maxLength': 240},
          'description': {'type': 'string', 'maxLength': 20000},
          'status_id': {'type': 'string', 'minLength': 1, 'maxLength': 100,
                        'description': 'Exact project status ID, e.g. todo or in_progress. A display label can differ.'}}
START = {'name': {'type': 'string', 'minLength': 1, 'maxLength': 240},
         'prompt': {'type': 'string', 'minLength': 1, 'maxLength': 60000},
         'executor': {'type': 'string', 'enum': ['CODEX']},
         'repositories': {'type': 'array', 'minItems': 1, 'maxItems': 8,
                          'items': {'type': 'object', 'properties': {'repo_id': UUID, 'branch': {'type': 'string', 'minLength': 1, 'maxLength': 250}},
                                    'required': ['repo_id', 'branch'], 'additionalProperties': False}}}
SELECTION = {k: {'type': 'string', 'minLength': 1, 'maxLength': 100} for k in ('variant', 'model_id', 'reasoning_id')}
LINK = {'workspace_id': UUID, 'expected_issue_id': UUID,
        'expected_link_revision': {'type': 'integer', 'minimum': 0}}
CHAT_OLD = {'chat_previous_issue_id': UUID}


def tool(name, properties, description, optional=None, write=True):
    return {'name': name, 'description': description,
            'inputSchema': {'type': 'object', 'properties': dict(properties, **(optional or {})),
                            'required': list(properties), 'additionalProperties': False},
            'annotations': {'readOnlyHint': not write, 'destructiveHint': False, 'openWorldHint': write}}


TOOLS = [tool('create_issue', FIELDS,
              'Only for explicit owner authorization. Atomically create a dedicated local issue assigned to verified dot. '
              'Keep request_id and identical inputs for reconciliation. Requires current authenticated project access.'),
         tool('create_issue_and_start_workspace', dict(FIELDS, **START),
              'Only for explicit owner authorization. Atomically reserve the dedicated dot issue, linked workspace, '
              'repositories and session before guarded launch. Retain request_id and exact selections; retries read '
              'native receipts and cannot start another workspace. Only agent_started=true verifies startup. Waiting capacity is automatic. Never resend pending work. Read get_issue_workflow_receipt with the original project and UUID. Uses existing Recommend policy. '
              'Local authorised issue/chat scope is required; unavailable notifications do not block launch and delivery is reported separately.', SELECTION),
         tool('create_issue_for_workspace', dict(FIELDS, **LINK),
              'Only for explicit create/assign/relink authorization. Atomically create a dedicated dot issue and '
              'conditionally relink the selected workspace in the same project. Read get_workspace_issue_context first; '
              'provide its expected_issue_id and expected_link_revision. Preserves original chat histories. Keep request_id.', CHAT_OLD),
         tool('link_workspace_issue', dict({'project_id': UUID, 'request_id': UUID, 'issue_id': UUID}, **LINK),
              'Only for explicit owner relink authorization. Same-project revision-fenced link and verified dot assignment, '
              'with history-safe chat migration. Exact expected old issue/revision required. A same-issue link can explicitly '
              'reconcile a bootstrap chat_previous_issue_id; it cannot move across projects. Keep request_id.', CHAT_OLD),
         tool('get_issue_workflow_receipt', {'project_id': UUID, 'request_id': UUID},
              'Read current native workflow receipt after project authorization. No launch or retry. Missing/uncertain '
              'execution evidence never proves non-delivery; retain the original request ID.', write=False),
         tool('get_workspace_issue_context', {'project_id': UUID, 'workspace_id': UUID},
              'Read native current issue and monotonic link_revision in this project. Use those as expected_issue_id '
              'and expected_link_revision for an explicitly authorized relink; stale snapshots reject.', write=False)]
NAMES = {t['name'] for t in TOOLS}
SCHEMAS = {t['name']: t['inputSchema'] for t in TOOLS}


class Blocked(ValueError):
    def __init__(self, code, field=None):
        super().__init__(code)
        self.code = code
        self.field = field


def uid(value, field=None):
    if not isinstance(value, str):
        raise Blocked('invalid_uuid', field)
    try:
        parsed = uuid.UUID(value)
        if parsed.int == 0:
            raise ValueError()
        return str(parsed)
    except (ValueError, TypeError, AttributeError):
        raise Blocked('invalid_uuid', field) from None


def unwrap(value):
    if not isinstance(value, dict) or value.get('success') is not True or 'data' not in value:
        raise Blocked('backend_unavailable')
    return value['data']


def validate(name, args):
    schema = SCHEMAS.get(name)
    if schema is None or not isinstance(args, dict) or set(args) - set(schema['properties']):
        raise Blocked('exact_arguments_required')
    for key in schema['required']:
        if key not in args:
            raise Blocked('missing_argument', key)
    out = dict(args)
    for key, value in args.items():
        spec = schema['properties'][key]
        if spec.get('format') == 'uuid':
            out[key] = uid(value, key)
        elif spec['type'] == 'string':
            if not isinstance(value, str) or len(value) > spec.get('maxLength', 100000) or (spec.get('minLength') and not value.strip()):
                raise Blocked('invalid_bounded_input', key)
            if 'enum' in spec and value not in spec['enum']:
                raise Blocked('unsupported_executor', key)
        elif spec['type'] == 'integer':
            if type(value) is not int or not 0 <= value <= 2**63 - 1:
                raise Blocked('invalid_revision', key)
    if 'repositories' in out:
        repos = out['repositories']
        if not isinstance(repos, list) or not 1 <= len(repos) <= 8:
            raise Blocked('invalid_repositories', 'repositories')
        normalized = []
        for index, repo in enumerate(repos):
            if not isinstance(repo, dict) or set(repo) != {'repo_id', 'branch'} or not isinstance(repo['branch'], str) or not repo['branch'].strip() or len(repo['branch']) > 250:
                raise Blocked('invalid_repository', f'repositories[{index}]')
            normalized.append({'repo_id': uid(repo['repo_id'], f'repositories[{index}].repo_id'), 'branch': repo['branch']})
        if len({r['repo_id'] for r in normalized}) != len(normalized):
            raise Blocked('duplicate_repository', 'repositories')
        out['repositories'] = normalized
    return out


def receipt(value, project, request):
    if value is None:
        return None
    if not isinstance(value, dict) or value.get('project_id') != project or value.get('request_id') != request:
        raise Blocked('receipt_identity_mismatch')
    for key in ('issue_id', 'dot_user_id'):
        uid(value.get(key))
    if value.get('operation') not in ('create', 'start', 'relink') or value.get('phase') not in ('reserved', 'linked', 'launching', 'started', 'settled'):
        raise Blocked('receipt_phase_invalid')
    if not isinstance(value.get('request_hash'), str) or len(value['request_hash']) != 64 or any(c not in '0123456789abcdef' for c in value['request_hash']):
        raise Blocked('receipt_fingerprint_invalid')
    if any(type(value.get(k)) is not bool for k in ('current_link', 'assignment_verified', 'chat_completed')):
        raise Blocked('receipt_evidence_invalid')
    if value['operation'] != 'create':
        uid(value.get('workspace_id'))
        if type(value.get('link_revision')) is not int or value['link_revision'] < 0:
            raise Blocked('receipt_revision_invalid')
    if value['operation'] == 'start':
        if uid(value.get('session_id')) != value['session_id']:
            raise Blocked('receipt_identity_mismatch')
    if not isinstance(value.get('executions'), list) or len(value['executions']) > 100:
        raise Blocked('execution_evidence_invalid')
    for execution in value['executions']:
        if not isinstance(execution, dict):
            raise Blocked('execution_evidence_invalid')
        if uid(execution.get('id')) != execution['id']:
            raise Blocked('execution_evidence_invalid')
        if execution.get('status') not in ('running', 'completed', 'failed', 'killed') or type(execution.get('dropped')) is not bool:
            raise Blocked('execution_evidence_invalid')
    if len({e['id'] for e in value['executions']}) != len(value['executions']):
        raise Blocked('execution_evidence_invalid')
    return value


RECONCILE = ('Read get_issue_workflow_receipt with the original project_id and request_id. '
             'Keep the exact inputs. Never switch IDs or use another launch path.')


def verify_agent(api, row, wait=False):
    # A native launch receipt can refer to setup or to a process still spawning.
    # Read the exact execution's binding only. Never send a steering request.
    def pending(reason):
        return dict(row, status='launch_unknown', agent_started=None,
                    reason=reason, next_step=RECONCILE)

    if not (row['current_link'] and row['assignment_verified']):
        return pending('launch_scope_unverified')
    if row['phase'] == 'reserved':
        return dict(row, status='reserved', agent_started=None,
                    reason='ready_for_launch' if row['chat_completed'] else 'chat_pending',
                    next_step='Resume only with the original authorized request_id and exactly the same inputs.')
    if not row['chat_completed']:
        return pending('launch_scope_unverified')
    launch = row.get('launch')
    if launch is not None:
        if not isinstance(launch, dict):
            return pending('invalid_launch_receipt')
        state = launch.get('state')
        statuses = {'capacity': 'waiting_for_capacity', 'pending': 'launch_pending',
                    'retrying': 'launch_pending', 'setup': 'preparing',
                    'failed': 'launch_failed', 'review': 'operator_required',
                    'dispatching': 'launch_unknown', 'cancelled': 'launch_cancelled'}
        if state != 'started':
            if (state not in statuses or not isinstance(launch.get('detail'), str)
                    or not launch['detail'] or len(launch['detail']) > 500):
                return pending('invalid_launch_receipt')
            if state in ('pending', 'capacity', 'retrying') and any(
                    e.get('run_reason') == 'codingagent' for e in row['executions']):
                return dict(pending('conflicting_execution_history'), status='operator_required',
                            next_step='Check existing agent executions and the queue. Do not resubmit.')
            return dict(row, status=statuses[state], reason=state,
                        agent_started=False if state in ('pending', 'capacity', 'retrying') else None,
                        message=launch['detail'], next_step=launch['detail'] + ' Do not resubmit.')
        if launch.get('execution_id') != row.get('execution_process_id'):
            return pending('execution_binding_changed')
    elif row['phase'] == 'launching':
        message = ('This session already has execution history. The original launch is unconfirmed.'
                   if row['executions'] else 'Vibe claimed the launch but did not record delivery.')
        return dict(pending('legacy_unconfirmed_dispatch'), status='operator_required', message=message,
                    next_step=message + ' Inspect session history and manual submissions. Do not relaunch.')
    if row['phase'] != 'started':
        status = 'launch_settled' if row['phase'] == 'settled' else 'launch_unknown'
        return dict(pending('native_launch_' + row['phase']), status=status)
    eid, sid = row.get('execution_process_id'), row['session_id']
    execution = next((e for e in row['executions'] if e['id'] == eid), None)
    if execution and not execution['dropped'] and execution.get('run_reason') == 'setupscript':
        if execution['status'] == 'running':
            return dict(pending('setup_running'), status='preparing',
                        next_step='Repository preparation is running. Check this receipt again. Do not resubmit.')
        if execution['status'] in ('failed', 'killed'):
            return dict(pending('setup_failed'), status='launch_failed',
                        next_step='Repository preparation failed or stopped. Check the setup log before intervening.')
        return dict(pending('setup_successor_unverified'), status='operator_required',
                    next_step='Setup finished. Verify the following agent turn in this session. Do not resubmit.')
    if not execution or execution['dropped'] or execution.get('run_reason') != 'codingagent':
        return pending('coding_agent_execution_unverified')
    if execution['status'] in ('failed', 'killed'):
        return dict(pending('execution_' + execution['status']), status='launch_failed',
                    next_step='Inspect this execution and its logs. Do not launch another run.')
    try:
        session = unwrap(api.get('/api/sessions/' + sid))
        if (session.get('id'), session.get('workspace_id'), session.get('executor')) != (sid, row['workspace_id'], 'CODEX'):
            return pending('session_binding_changed')
        if execution['status'] == 'completed':
            process = unwrap(api.get('/api/execution-processes/' + eid))
            if (process.get('id') == eid and process.get('session_id') == sid
                    and process.get('run_reason') == 'codingagent' and process.get('dropped') is False
                    and process.get('status') == 'completed' and type(process.get('exit_code')) is int
                    and process['exit_code'] == 0):
                return dict(row, status='started', agent_started=True, evidence='completed_coding_agent')
            return pending('completion_unverified')
        for attempt in range(6 if wait else 1):
            if attempt:
                time.sleep(.2)
            target = unwrap(api.get(f'/api/sessions/{sid}/steer/target?execution_id={eid}'))
            if target.get('session_id') != sid or target.get('execution_id') != eid:
                return pending('execution_binding_changed')
            if target.get('status') == 'ready' and all(
                    isinstance(target.get(k), str) and target[k].strip() for k in ('thread_id', 'turn_id')):
                return dict(row, status='started', agent_started=True, evidence='native_turn')
            if target.get('status') != 'not_ready':
                break
    except Exception:
        return pending('execution_lookup_unavailable')
    return pending('native_turn_unconfirmed')


class Workflow:
    def __init__(self, api, delivery=None):
        self.api = api
        self.delivery = delivery
        self.stage = 'initialization'
        self.reservation = None

    def call(self, name, args):
        args = validate(name, args)
        return self.run(name, args)

    def run(self, name, args):
        self.stage = 'authorization'
        pid = args['project_id']
        owner = self.api.authorize(pid)
        self.owner = owner
        if not isinstance(owner, str) or not owner:
            raise Blocked('authenticated_owner_required')
        self.stage = 'receipt'
        if name == 'get_workspace_issue_context':
            value = unwrap(self.api.get('/api/issue-workflows/workspaces/' + args['workspace_id'] + '?project_id=' + pid))
            if not isinstance(value, dict) or value.get('project_id') != pid or value.get('workspace_id') != args['workspace_id']:
                raise Blocked('workspace_context_mismatch')
            uid(value.get('issue_id'))
            if type(value.get('link_revision')) is not int or value['link_revision'] < 0:
                raise Blocked('workspace_revision_invalid')
            return value
        rid = args['request_id']
        read = lambda: receipt(unwrap(self.api.get('/api/issue-workflows/' + rid + '?project_id=' + pid)), pid, rid)
        if name == 'get_issue_workflow_receipt':
            value = read()
            if value is None:
                return dict(status='no_reservation_observed', request_id=rid, project_id=pid,
                            next_step='No receipt was visible at read time. This cannot rule out an in-flight write. ' + RECONCILE)
            if value['operation'] == 'start':
                if self.delivery and value['phase'] == 'reserved':
                    value = self.delivery.report(owner, value)
                else:
                    value = verify_agent(self.api, value)
            return dict(value, notifications={
                'status': 'not_observed', 'delivery': 'not_confirmed',
                'reason': 'native_receipt_is_execution_evidence_only'})
        self.stage = 'capabilities'
        capabilities = unwrap(self.api.get('/api/issue-workflows/capabilities'))
        if not isinstance(capabilities, dict) or type(capabilities.get('version')) is not int or capabilities.get('version') != 1 or any(capabilities.get(k) is not True for k in ('atomic_reservation', 'conditional_relink', 'durable_launch_receipts')):
            raise Blocked('matching_backend_required')
        self.stage = 'receipt'
        previous = read()  # Receipt first; never infer failure from a timeout.
        self.reservation = previous
        self.stage = 'selection'
        payload = {'request_id': rid, 'project_id': pid, 'operation': 'create',
                   'title': args.get('title'), 'description': args.get('description'),
                   'status_id': args.get('status_id'), 'start': None, 'link': None}
        if name == 'create_issue_and_start_workspace':
            config = {'executor': args['executor'], 'variant': args.get('variant') or 'DEFAULT'}
            config.update({k: args[k] for k in ('model_id', 'reasoning_id') if k in args})
            payload.update(operation='start', start={
                'name': args['name'], 'prompt': args['prompt'], 'executor_config': self.api.recommend_config(config),
                'repositories': [{'repo_id': r['repo_id'], 'target_branch': r['branch']} for r in args['repositories']]})
        elif name in ('create_issue_for_workspace', 'link_workspace_issue'):
            payload.update(operation='relink', link={k: args[k] for k in LINK})
            payload['link']['target_issue_id'] = args.get('issue_id')
            payload['link']['chat_previous_issue_id'] = args.get('chat_previous_issue_id')
            if previous is None:
                self.api.chat_preflight(owner, pid, args['workspace_id'], args.get('chat_previous_issue_id') or args['expected_issue_id'])
        if self.api.authorize(pid) != owner:
            raise Blocked('authenticated_owner_changed')
        # Always send the same canonical payload to reserve: the server verifies
        # its hash even when read() found a previous receipt. It cannot create again.
        self.stage = 'reservation'
        value = receipt(unwrap(self.api.post('/api/issue-workflows', payload)), pid, rid)
        if value is None or value['operation'] != payload['operation']:
            raise Blocked('receipt_operation_mismatch')
        if previous and previous['request_hash'] != value['request_hash']:
            raise Blocked('receipt_fingerprint_changed')
        self.reservation = value
        self.stage = 'chat_scope'
        if not value['current_link'] or not value['assignment_verified']:
            raise Blocked('native_issue_link_or_assignment_changed')
        if value['operation'] == 'create':
            return dict(value, status='issue_ready')
        if self.api.authorize(pid) != owner:
            raise Blocked('authenticated_owner_changed')
        chat = self.api.chat_scope(owner, value, read)
        if (not isinstance(chat, dict) or chat.get('project_id') != pid
                or chat.get('issue_id') != value['issue_id']
                or chat.get('workspace_id') != value['workspace_id']):
            raise Blocked('local_chat_scope_not_verified')
        uid(chat.get('thread_id'))

        def checked(response):
            updated = receipt(unwrap(response), pid, rid)
            keys = ('operation', 'request_hash', 'issue_id', 'dot_user_id', 'workspace_id',
                    'session_id', 'link_revision')
            if (not updated or any(updated.get(k) != self.reservation.get(k) for k in keys)
                    or not updated['chat_completed'] or not updated['current_link']
                    or not updated['assignment_verified']):
                raise Blocked('workflow_binding_changed')
            return updated

        if not value['chat_completed']:
            self.stage = 'chat_ready'
            value = checked(self.api.post('/api/issue-workflows/' + rid + '/chat-ready',
                                          {'project_id': pid, 'request_hash': value['request_hash']}))
        if value['operation'] == 'relink':
            return self.finish(args, value, chat, 'linked')
        if self.api.authorize(pid) != owner:
            raise Blocked('authenticated_owner_changed')
        # Only the backend can claim a launch. Repeating a launching request
        # lets it reconcile terminal evidence without issuing another dispatch.
        if self.delivery and value['phase'] == 'reserved' and (
                'launch' not in value or self.delivery.get(rid)):
            self.stage = 'delivery'
            value = self.delivery.accept(self.api, owner, value, chat, payload)
            if value.get('status'):
                return self.finish(args, value, chat, value['status'])
        elif value['phase'] == 'reserved' or (value['phase'] == 'launching' and not self.delivery):
            self.stage = 'launch'
            value = checked(self.api.post('/api/issue-workflows/' + rid + '/launch', payload))
        self.stage = 'verification'
        verified = verify_agent(self.api, value, wait=True)
        return self.finish(args, verified, chat, verified['status'])

    def finish(self, args, value, chat, status):
        # Native dispatch has already returned. Optional notification work must
        # never reinterpret its receipt as a failed/unknown agent launch. Scope
        # and owner checks, chat-ready and the native launch claim remain strict.
        value = dict(value, status=status, chat=dict(chat, status='linked'))
        if status == 'started':
            try:
                value = self.api.note(args, value)
            except Exception:
                value['dispatch_note'] = {'state': 'unavailable',
                                          'reason': 'inspect_existing_dispatch_receipt'}
        try:
            value['notifications'] = self.api.notifications(chat)
        except Exception as error:
            reasons = {
                'Existing unique authorized chat subscription required; filters unchanged':
                    'no_unique_active_authorized_subscription',
                'Explicit destination migration required':
                    'explicit_destination_migration_required',
            }
            value['notifications'] = {
                'status': 'unavailable', 'delivery': 'not_confirmed',
                'reason': reasons.get(str(error), 'notification_setup_unavailable')}
        return value


class Runtime:
    def __init__(self, adapter):
        import connector
        from browser_api import WorkspaceResolver
        from project_collaboration import ProjectCollaboration
        from sidechat import Principal
        self.adapter, self.hook, self.Principal = adapter, connector, Principal
        self.store = connector.opened()
        self.resolver = WorkspaceResolver(os.environ.get('VK_SIDECHAT_VIBE_DB', '/home/mcp/.local/share/vibe-kanban-green-xdg/vibe-kanban/db.v2.sqlite'))
        self.access = ProjectCollaboration(self.store, self.resolver)

    def close(self):
        self.store.close()

    def authorize(self, project):
        owner = self.hook.owner()
        self.access.authorize(self.Principal(owner, 'dot'), project)
        return owner

    def recommend_config(self, config):
        return self.adapter.recommend_config(config)

    def get(self, path):
        return self.adapter.http_get(path)

    def post(self, path, payload):
        # Only internally constructed UUID workflow paths. No generic HTTP tool.
        if path != '/api/issue-workflows':
            parts = path.split('/')
            if len(parts) != 5 or parts[1:3] != ['api', 'issue-workflows'] or parts[4] not in ('chat-ready', 'launch') or uid(parts[3]) != parts[3]:
                raise Blocked('unsupported_write_endpoint')
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None
        request = urllib.request.Request(self.adapter.BASE + path, data=json.dumps(payload, ensure_ascii=False).encode(),
                                         headers={'Content-Type': 'application/json'}, method='POST')
        with urllib.request.build_opener(NoRedirect).open(request, timeout=90) as response:
            body = response.read(self.adapter.MAX_BYTES + 1)
        if len(body) > self.adapter.MAX_BYTES:
            raise Blocked('write_outcome_unknown')
        return json.loads(body)

    def chat_preflight(self, owner, project, workspace, previous_issue):
        old = self.store.db.execute('SELECT project,issue FROM scopes WHERE owner=? AND workspace=?', (owner, workspace)).fetchone()
        if old and (old['project'], old['issue']) != (project, previous_issue):
            raise Blocked('explicit_chat_history_catchup_required')

    def chat_scope(self, owner, value, read):
        project, issue, workspace = value['project_id'], value['issue_id'], value['workspace_id']
        if self.authorize(project) != owner:
            raise Blocked('authenticated_owner_changed')
        actual = self.resolver(workspace)
        if (actual['project'], actual['issue'], actual['workspace']) != (project, issue, workspace):
            raise Blocked('native_chat_scope_changed')
        if value['operation'] == 'relink':
            from scope_migration import migrate
            migrate(self.store, self.Principal(owner, 'dot'), value, read)
        else:
            self.store.register_scope(owner, project, issue, workspace)
            self.store.resolve(self.Principal(owner, 'owner'), project, issue, workspace)
        current = self.store.resolve(self.Principal(owner, 'owner'), project, issue, workspace)
        return {'thread_id': current['id'], 'project_id': project,
                'issue_id': issue, 'workspace_id': workspace}

    def notifications(self, chat):
        # Availability is independent of native dispatch and is not a webhook
        # delivery receipt. Existing filters/lifetimes/explicit migration apply.
        from scope_migration import delivery_binding
        owner = self.hook.owner()
        self.authorize(chat['project_id'])
        binding = delivery_binding(self.store, self.Principal(owner, 'dot'), chat['thread_id'])
        return dict(binding, status='configured', delivery='not_confirmed')

    def note(self, args, value):
        from dispatch_notes import observe, current_caller
        accepted = self.adapter.result({'workspace': {'id': value['workspace_id']},
                                        'execution_process': {'id': value['execution_process_id'], 'session_id': value['session_id']}})
        output = observe('start_workspace', dict(args, issue_id=value['issue_id']), accepted, caller=current_caller())
        for block in output.get('content', [])[1:]:
            if block.get('type') == 'text':
                note = json.loads(block['text']).get('dispatch_note')
                if note is not None:
                    value['dispatch_note'] = note
        return value


# Match only known backend rejections. Never reflect arbitrary exception text,
# prompts, supplied IDs, HTTP bodies, credentials, or another project's data.
REJECTIONS = {
    'Status unavailable in project': ('status_unavailable', 'Use an exact status_id from the selected project.'),
    'Repository outside project': ('repository_outside_project', 'Select only repositories attached to this project.'),
    'Dedicated issue title already exists; select that issue': (
        'duplicate_issue_title', 'Inspect the existing issue and its workspaces. Do not create a replacement.'),
    'Verified unique dot identity required': ('dot_identity_unavailable', 'Check the local Dot participant.'),
    'Active real local project required': ('local_project_required', 'Select an active local project.'),
    'Invalid bounded issue workflow request': ('invalid_workflow_request', 'Check field limits and CODEX selection.'),
    'Request identity changed': ('request_identity_changed', RECONCILE),
    'Request unavailable in project': ('request_project_conflict', RECONCILE),
    'Workspace link changed or is outside project': ('link_changed', 'Read get_workspace_issue_context before relinking.'),
    'Complete previous chat migration first': ('chat_migration_pending', 'Reconcile the existing chat migration first.'),
}
STAGES = {
    'initialization': ('connector_unavailable', 'Check connector and chat storage availability.'),
    'authorization': ('project_access_unverified', 'Check the authenticated owner and selected project grant.'),
    'receipt': ('receipt_unavailable', 'Check project access and retry the read-only lookup.'),
    'capabilities': ('workflow_backend_unavailable', 'Check the atomic workflow backend version and availability.'),
    'selection': ('selection_unverified', 'Check the selected profile, model, effort and project scope.'),
    'reservation': ('reservation_unknown', RECONCILE),
    'chat_scope': ('chat_scope_unverified', 'Check the issue link, assignment and authorized chat scope. ' + RECONCILE),
    'chat_ready': ('chat_acknowledgement_unknown', RECONCILE),
    'delivery': ('delivery_receipt_unavailable', 'Check connector receipt storage. ' + RECONCILE),
    'launch': ('launch_unknown', RECONCILE),
    'verification': ('verification_unavailable', RECONCILE),
}


def failure(workflow, error, args):
    if workflow is None and isinstance(error, Blocked):
        step = 'Correct the indicated field using the tool schema. No workflow request was sent.'
        if error.code == 'invalid_uuid':
            step = 'Use a nonzero UUID for this field. No workflow request was sent.'
        if error.code == 'exact_arguments_required':
            step = 'Provide only the named tool arguments. No workflow request was sent.'
        if error.field == 'request_id':
            step = ('Use one nonzero request_id UUID and keep it for retries. '
                    'For an existing operation recover its original UUID. No workflow request was sent.')
        return dict(status='rejected', stage='validation', reason=error.code,
                    field=error.field, write_attempted=False, next_step=step)

    stage = workflow.stage if workflow else 'initialization'
    reason, step = STAGES[stage]
    attempted = stage in ('reservation', 'chat_scope', 'chat_ready', 'delivery', 'launch', 'verification')
    detail = dict(stage=stage, write_attempted=attempted, status='unknown' if attempted else 'blocked')
    if isinstance(error, Blocked) and error.code == 'authenticated_owner_changed':
        reason, step = 'authenticated_owner_changed', 'Restore the original authenticated project owner. ' + RECONCILE
    if isinstance(error, urllib.error.HTTPError):
        detail['http_status'] = error.code
        if error.code in (400, 409) and stage in ('reservation', 'receipt'):
            try:
                with error:
                    raw = error.read(4097)
                body = json.loads(raw) if len(raw) <= 4096 else {}
                if (isinstance(body, dict) and body.get('success') is False
                        and body.get('message') in REJECTIONS):
                    reason, step = REJECTIONS[body['message']]
                    detail['status'] = 'rejected'
            except Exception:  # Even a truncated error stream can hide a committed write.
                pass
    if workflow and workflow.reservation:
        detail['reservation_observed'] = True
    if reason == 'status_unavailable' and stage == 'reservation':
        # Help Dot choose an exact ID even for projects with no existing issues.
        # Never silently replace the requested status or retry the mutation.
        try:
            pid = args['project_id']
            if workflow.api.authorize(pid) == workflow.owner:
                page = workflow.api.get('/v1/fallback/project_statuses?project_id=' + pid)
                detail['status_ids'] = [s['id'] for s in page['project_statuses'][:50]
                                        if s.get('project_id') == pid and isinstance(s.get('id'), str)
                                        and 0 < len(s['id']) <= 100]
        except Exception:
            pass
    return dict(detail, reason=reason, next_step=step)


def call(adapter, name, args):
    runtime = workflow = None
    try:
        args = validate(name, args)
        runtime = Runtime(adapter)
        workflow = Workflow(runtime, vars(adapter).get("launch_delivery"))
        value = workflow.run(name, args)
        failed = (name not in ('get_issue_workflow_receipt', 'get_workspace_issue_context')
                  and value.get('status') not in ('issue_ready', 'started', 'linked', 'waiting_for_capacity', 'launch_pending', 'preparing'))
    except Exception as error:
        value = failure(workflow, error, args)
        failed = True
    finally:
        if runtime is not None:
            try:
                runtime.close()
            except Exception:
                # Teardown cannot change an already observed native outcome.
                pass
    result = adapter.result(value)
    result['isError'] = failed
    if failed:
        result['structuredContent'] = value
    return result
