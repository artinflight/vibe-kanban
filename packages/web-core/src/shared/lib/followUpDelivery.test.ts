import assert from 'node:assert/strict';
import { test } from 'node:test';
import { deliverFollowUp } from './followUpDelivery.ts';

const path = '/mnt/vk-storage/worktrees/abcd-project-chat';
const alias = '/home/mcp/code/worktrees/abcd-project-chat';
const refused = {
  workspace: 'abcd',
  code: 'ownership_changed',
  provider_started: false,
  action: 'refresh_exact_owner_checkpoint',
};

function chat() {
  const workspace = {
    id: 'abcd',
    name: 'Project::Chat',
    task_id: 'one',
    container_ref: path,
    branch: 'feature',
    archived: false,
    worktree_deleted: false,
  };
  const target = {
    session_id: 'chat',
    workspace_id: 'abcd',
    running: false,
    status: 'queued',
    queue_pending: true,
    predecessor_execution_id: 'saved',
    native_binding_sha256: 'native',
  };
  const queue = { status: 'empty' };
  const repo = {
    repo_id: 'one',
    repo_name: 'repo',
    head_oid: 'saved-head',
    target_branch_name: 'main',
    conflict_op: null as string | null,
    is_rebase_in_progress: false,
    conflicted_files: [],
  };
  const log: string[] = [];
  const fallback = {
    ...repo,
    head_oid: null,
    commits_behind: null,
    commits_ahead: null,
    has_uncommitted_changes: null,
    uncommitted_count: null,
    untracked_count: null,
    remote_commits_ahead: null,
    remote_commits_behind: null,
  };
  const state = {
    workspace,
    target,
    queue,
    repo,
    fallback,
    status: (): unknown[] => [{ ...repo }],
    log,
    prepare: () => {
      workspace.container_ref = alias;
    },
    post: (): Response => Response.json({ success: true }),
  };
  async function read<T>(url: string): Promise<T> {
    log.push(url);
    if (url === '/api/workspaces/abcd/git/status?for_send=true') {
      state.prepare();
      return state.status() as T;
    }
    if (url === '/api/workspaces/abcd') return { ...workspace } as T;
    if (url === '/api/sessions/chat/provider-admission/target')
      return { ...target } as T;
    if (url === '/api/sessions/chat/queue') return { ...queue } as T;
    throw Error('Unexpected path');
  }
  return Object.assign(state, {
    send: (wid: string | undefined = 'abcd') =>
      deliverFollowUp('chat', wid || undefined, read, async () => {
        log.push('POST');
        return state.post();
      }),
    posts: () => log.filter((item) => item === 'POST').length,
  });
}

function conflict(details: unknown = refused) {
  return Response.json(
    { success: false, error_data: details },
    { status: 409 }
  );
}

test('prepares before the first POST and after a later timer tick, save and branch switch', async () => {
  const c = chat();
  c.post = () => {
    assert.equal(c.workspace.container_ref, alias);
    return Response.json({ success: true });
  };
  await c.send();
  assert.equal(c.posts(), 1);
  c.workspace.container_ref = path;
  c.workspace.branch = 'next';
  c.target.predecessor_execution_id = 'next-turn';
  c.repo.head_oid = 'new-head';
  await c.send();
  assert.equal(c.posts(), 2);
  assert.equal(
    c.log.filter((x) => x.endsWith('git/status?for_send=true')).length,
    2
  );
});

test('also accepts a writer retaining the physical registration', async () => {
  const c = chat();
  c.prepare = () => {};
  await c.send();
  assert.equal(c.posts(), 1);
});

test('genuinely active work and queued or restoring input stop before preparation', async () => {
  for (const field of [
    'running',
    'queued',
    'restoring',
    'owner_conflict',
    'scheduled',
  ]) {
    const c = chat();
    if (field === 'running') c.target.running = true;
    else if (field === 'queued' || field === 'restoring')
      c.queue.status = field;
    else c.target.status = field;
    await assert.rejects(
      c.send(),
      /turn running|pending message|branch changed/
    );
    assert.equal(c.posts(), 0);
    assert.equal(c.workspace.container_ref, path);
  }
});

test('rejects a moved checkout, changed branch, session, native turn, new queue or mid-merge', async () => {
  for (const change of [
    (c: ReturnType<typeof chat>) => {
      c.workspace.container_ref = alias + '-other';
    },
    (c: ReturnType<typeof chat>) => {
      c.workspace.branch = 'foreign';
    },
    (c: ReturnType<typeof chat>) => {
      c.target.session_id = 'other';
    },
    (c: ReturnType<typeof chat>) => {
      c.target.predecessor_execution_id = 'unexpected';
    },
    (c: ReturnType<typeof chat>) => {
      c.target.native_binding_sha256 = 'different';
    },
    (c: ReturnType<typeof chat>) => {
      c.queue.status = 'queued';
    },
    (c: ReturnType<typeof chat>) => {
      c.repo.conflict_op = 'merge';
    },
    (c: ReturnType<typeof chat>) => {
      c.repo.head_oid = '';
    },
  ]) {
    const c = chat();
    c.prepare = () => change(c);
    await assert.rejects(c.send());
    assert.equal(c.posts(), 0);
  }
});

test('closed, restoring and non-managed workspaces and explicit resets keep their own routes', async () => {
  for (const mode of ['archived', 'deleted', 'other', 'reset']) {
    const c = chat();
    if (mode === 'archived') c.workspace.archived = true;
    if (mode === 'deleted') c.workspace.worktree_deleted = true;
    if (mode === 'other') c.workspace.container_ref = '/other/project';
    c.post = () =>
      Response.json({ success: false, error_data: { status: 'restoring' } });
    const response = await c.send(mode === 'reset' ? '' : 'abcd');
    assert.equal((await response.json()).error_data.status, 'restoring');
    assert.equal(c.posts(), 1);
    assert.ok(!c.log.some((x) => x.endsWith('git/status?for_send=true')));
  }
});

test('only a proven no-launch reply with the same workspace, action, owner and Git tips permits one retry', async () => {
  const c = chat();
  c.post = () => {
    c.workspace.container_ref = path;
    return conflict();
  };
  await assert.rejects(c.send(), /branch changed/);
  assert.equal(c.posts(), 2);
  for (const change of [
    'head',
    'branch',
    'owner',
    'workspace',
    'action',
    'busy',
  ]) {
    const c = chat();
    c.post = () => {
      if (change === 'head') c.repo.head_oid = 'other';
      if (change === 'branch') c.workspace.branch = 'other';
      if (change === 'owner') c.target.native_binding_sha256 = 'other';
      if (change === 'workspace')
        return conflict({ ...refused, workspace: 'other' });
      if (change === 'action')
        return conflict({ ...refused, action: 'unknown' });
      if (change === 'busy')
        return conflict({ ...refused, code: 'owner_busy' });
      return conflict();
    };
    await assert.rejects(c.send(), /branch changed|turn running/);
    assert.equal(c.posts(), 1);
  }
});

test('no replay on transport loss, unproven rejection, ambiguous response or other errors', async () => {
  for (const response of [
    conflict({ ...refused, provider_started: true }),
    conflict({ code: 'ownership_changed' }),
    new Response('bad', { status: 409 }),
    new Response('timeout', { status: 504 }),
  ]) {
    const c = chat();
    c.post = () => response;
    assert.equal(await c.send(), response);
    assert.equal(c.posts(), 1);
  }
  const c = chat();
  c.post = () => {
    throw Error('disconnected');
  };
  await assert.rejects(c.send(), /disconnected/);
  assert.equal(c.posts(), 1);
});

test('one missing status retries only the read with unchanged ownership', async () => {
  const c = chat();
  let reads = 0;
  c.status = () => [reads++ ? c.repo : c.fallback];
  await c.send();
  assert.equal(reads, 2);
  assert.equal(c.posts(), 1);
});

test('persistent fallback or no repositories is not reported as a Git conflict', async () => {
  for (const empty of [false, true]) {
    const c = chat();
    let reads = 0;
    c.status = () => {
      reads++;
      return empty ? [] : [c.fallback];
    };
    await assert.rejects(c.send(), /could not verify the local Git checkout/);
    assert.equal(reads, empty ? 1 : 2);
    assert.equal(c.posts(), 0);
  }
});

test('real operations and unresolved files always win over missing status', async () => {
  for (const flags of [
    { conflict_op: 'merge' },
    { conflict_op: 'cherry_pick' },
    { is_rebase_in_progress: true },
    { conflicted_files: ['file'] },
  ]) {
    const c = chat();
    let reads = 0;
    c.status = () => {
      reads++;
      return [c.fallback, { ...c.repo, repo_id: 'two', ...flags }];
    };
    await assert.rejects(c.send(), /active operation/);
    assert.equal(reads, 1);
    assert.equal(c.posts(), 0);
  }
});

test('retry cannot mask a changed checkout, conflict, new owner or queue', async () => {
  for (const change of [
    'branch',
    'head',
    'repo',
    'missing',
    'conflict',
    'owner',
    'queue',
  ]) {
    const c = chat();
    let reads = 0;
    c.status = () => {
      const known = { ...c.repo, repo_id: 'two' };
      if (!reads++) {
        if (change === 'queue') c.queue.status = 'queued';
        if (change === 'owner') c.target.predecessor_execution_id = 'other';
        return [known, c.fallback];
      }
      if (change === 'head') known.head_oid = 'other';
      if (change === 'repo') known.repo_id = 'three';
      if (change === 'branch') known.target_branch_name = 'other';
      if (change === 'conflict') known.conflict_op = 'revert';
      return change === 'missing' ? [c.repo] : [c.repo, known];
    };
    await assert.rejects(c.send());
    assert.equal(c.posts(), 0);
  }
});
