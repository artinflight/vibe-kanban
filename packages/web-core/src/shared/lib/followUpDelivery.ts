import type { QueueStatus, RepoBranchStatus, Workspace } from 'shared/types';

// Green's archive mover registers the physical parent. The installed writer
// may prepare the same workspace through the configured parent alias instead.
const physical = '/mnt/vk-storage/worktrees/';
const serving = '/home/mcp/code/worktrees/';
const changed =
  'The workspace or branch changed. Refresh this chat and review the checkout before sending.';
const busy =
  'This workspace already has a turn running. Send your draft when it finishes.';

type Read = <T>(path: string) => Promise<T>;
type Target = {
  session_id: string;
  workspace_id: string;
  running: boolean;
  status: string;
  predecessor_execution_id: string | null;
  native_binding_sha256: string | null;
};

function registeredFolder(workspace: Workspace) {
  // Match LocalContainerService::default_workspace_dir and git_branch_id.
  const slug = (workspace.name ?? 'workspace')
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-|-$/g, '')
    .slice(0, 16)
    .replace(/-$/, '');
  return workspace.id.slice(0, 4) + '-' + slug;
}

async function prepare(
  read: Read,
  session: string,
  workspace: string,
  prior?: string
) {
  const path = '/api/workspaces/' + workspace;
  const chat = '/api/sessions/' + session;
  const original = await read<Workspace>(path);
  if (original.id !== workspace) throw new Error(changed);
  const ref = original.container_ref;
  if (
    original.archived ||
    original.worktree_deleted ||
    !ref ||
    !(ref.startsWith(physical) || ref.startsWith(serving))
  ) {
    if (prior) throw new Error(changed);
    return; // Leave revival, new checkouts and other installations to Vibe.
  }
  const folder = registeredFolder(original);
  const roots = [physical + folder, serving + folder];
  const verify = async (current: Workspace) => {
    if (
      current.id !== workspace ||
      current.archived ||
      current.worktree_deleted ||
      current.name !== original.name ||
      current.task_id !== original.task_id ||
      !current.branch ||
      current.branch !== original.branch ||
      !roots.includes(current.container_ref ?? '')
    )
      throw new Error(changed);
    const [target, queue] = await Promise.all([
      read<Target>(chat + '/provider-admission/target'),
      read<QueueStatus>(chat + '/queue'),
    ]);
    if (target.running) throw new Error(busy);
    if (
      target.running !== false ||
      target.session_id !== session ||
      target.workspace_id !== workspace ||
      target.status === 'owner_conflict' ||
      target.status === 'scheduled'
    )
      throw new Error(changed);
    // A provider target may say queued solely because of retained originals.
    // Only the actual composer queue indicates an outstanding user send.
    if (queue.status !== 'empty')
      throw new Error(
        'This chat has a pending message. Check the queue before sending.'
      );
    return JSON.stringify([
      current.task_id,
      current.name,
      current.branch,
      target.predecessor_execution_id,
      target.native_binding_sha256,
    ]);
  };
  const owner = await verify(original);
  if (prior && prior !== owner) throw new Error(changed);

  // Native Git status calls ensure_container_exists under Vibe's own custody.
  // Resolve the alias before submitting any input or reserving a turn.
  const repos = await read<RepoBranchStatus[]>(path + '/git/status').catch(
    () => {
      throw new Error(
        'Vibe could not verify the checkout. Check the workspace branch before sending.'
      );
    }
  );
  if (
    !repos.length ||
    repos.some(
      (r) =>
        !r.head_oid ||
        r.is_rebase_in_progress ||
        r.conflict_op ||
        r.conflicted_files.length
    )
  ) {
    throw new Error(
      'Check Git status and resolve any active merge or rebase before sending.'
    );
  }
  const prepared = await read<Workspace>(path);
  if ((await verify(prepared)) !== owner) throw new Error(changed);
  const heads = repos
    .slice()
    .sort((a, b) => a.repo_id.localeCompare(b.repo_id))
    .map((r) => [r.repo_id, r.repo_name, r.target_branch_name, r.head_oid]);
  return { owner, heads: JSON.stringify(heads), path: prepared.container_ref };
}

async function rejection(response: Response) {
  if (response.status !== 409) return;
  const body = await response
    .clone()
    .json()
    .catch(() => null);
  if (body?.success === false && body.error_data?.provider_started === false) {
    return body.error_data;
  }
}

export async function deliverFollowUp(
  session: string,
  workspace: string | undefined,
  read: Read,
  send: () => Promise<Response>
): Promise<Response> {
  const proof = workspace ? await prepare(read, session, workspace) : undefined;
  let response = await send();
  let reason = await rejection(response);
  // The timer can run between the last read and POST. Never repeat an
  // uncertain write. Even a confirmed pre-launch refusal must prove the same
  // owner and Git tips before the one allowed same-request retry.
  if (
    proof &&
    workspace &&
    reason?.code === 'ownership_changed' &&
    reason.workspace === workspace &&
    reason.action === 'refresh_exact_owner_checkpoint'
  ) {
    const current = await prepare(read, session, workspace, proof.owner);
    if (
      !current ||
      current.heads !== proof.heads ||
      current.path !== proof.path
    )
      throw new Error(changed);
    response = await send();
    reason = await rejection(response);
  }
  if (reason?.code === 'owner_busy') throw new Error(busy);
  if (reason?.code === 'ownership_changed') throw new Error(changed);
  return response;
}
