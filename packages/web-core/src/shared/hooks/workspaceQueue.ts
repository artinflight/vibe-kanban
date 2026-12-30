import type { WorkspaceSummary } from 'shared/types';

type Wait = { id: string; session: string | null; completed: string | null };
type Attention = Wait & {
  status?: string;
  quiet?: boolean;
  intervention?: boolean;
  onlyRoutineUnread?: boolean;
  deferEarlierUnread?: boolean;
};
export type QueueSnapshot = Map<string, Attention>;

// Prefixed records are invisible to older queue clients. No workspace-wide
// read or inference from the wording of a manual conversation.
export function wakeAttention(summary: WorkspaceSummary, queue: QueueSnapshot) {
  const item = queue.get('wakewatch:' + summary.workspace_id);
  const completed = summary.latest_process_completed_at ?? null;
  if (
    !item ||
    item.session !== summary.latest_session_id ||
    item.status !== summary.latest_process_status ||
    (item.completed !== completed &&
      !(
        item.completed &&
        completed &&
        Date.parse(item.completed) === Date.parse(completed)
      ))
  )
    return undefined;
  return item;
}

export function visibleSummary(
  summary: WorkspaceSummary,
  queue: QueueSnapshot
) {
  const attention = wakeAttention(summary, queue);
  if (!attention) {
    // Older queue helpers only provided placement. Never infer that every
    // unread message in a queued workspace belongs to the waiting execution.
    return summary;
  }
  // Older replies stay unread in storage. Defer their badges only while
  // both records still describe the same verified, uninterrupted wait.
  const deferEarlier =
    attention.deferEarlierUnread === true &&
    attention.quiet === true &&
    isWorkspaceQueued(summary, queue);
  return {
    ...summary,
    has_unseen_turns:
      summary.has_unseen_turns &&
      (summary.has_pending_approval ||
        (!attention.onlyRoutineUnread && !deferEarlier)),
    wakeQuiet: attention.quiet === true && !summary.has_pending_approval,
    wakeIntervention: attention.intervention === true,
  };
}

// A surviving unread or Dot signal is independent of the routine wait.
export function showInQueued(
  summary: { isQueued?: boolean; has_unseen_turns: boolean } | undefined,
  running: boolean,
  dot?: { unread_count: number; needs_attention_count: number }
) {
  return (
    !!summary?.isQueued &&
    !running &&
    !summary.has_unseen_turns &&
    !dot?.unread_count &&
    !dot?.needs_attention_count
  );
}

export async function readWorkspaceQueue(): Promise<QueueSnapshot> {
  try {
    const response = await fetch('/_vk/workspace-queue', {
      headers: { 'X-VK-Queue': '1' },
      signal: AbortSignal.timeout(2000),
    });
    if (
      response.ok &&
      response.headers.get('content-type')?.includes('application/json')
    ) {
      const rows: Wait[] = await response.json();
      return new Map(rows.map((row) => [row.id, row]));
    }
  } catch {
    // A missing or unavailable Green frontend helper must never hide attention.
  }
  return new Map();
}

export function isWorkspaceQueued(
  summary: WorkspaceSummary,
  queue: QueueSnapshot
) {
  const wait = queue.get(summary.workspace_id);
  if (
    !wait ||
    wakeAttention(summary, queue)?.intervention ||
    summary.has_pending_approval ||
    summary.latest_process_status === 'running' ||
    summary.active_subagent_count > 0 ||
    summary.unresolved_subagent_count > 0
  )
    return false;
  // Reject a stale marker if a subsequent execution has already finished.
  return (
    wait.session === summary.latest_session_id &&
    (wait.completed === (summary.latest_process_completed_at ?? null) ||
      (!!wait.completed &&
        !!summary.latest_process_completed_at &&
        Date.parse(wait.completed) ===
          Date.parse(summary.latest_process_completed_at)))
  );
}
