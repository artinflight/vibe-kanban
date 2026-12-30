import assert from 'node:assert/strict';
import { test } from 'node:test';
import type { WorkspaceSummary } from 'shared/types';
import { workspaceSidebarSections } from '../../../../ui/src/lib/workspaceSidebarSections.ts';
import {
  isWorkspaceQueued,
  visibleSummary,
  showInQueued,
  type QueueSnapshot,
} from './workspaceQueue.ts';

const completed = '2026-12-28T14:00:00.123456+00:00';
const queue = new Map([['w', { id: 'w', session: 's', completed }]]);
const summary = {
  workspace_id: 'w',
  latest_session_id: 's',
  latest_process_status: 'completed',
  latest_process_completed_at: '2026-12-28T14:00:00.123456Z',
  has_unseen_turns: true,
  has_pending_approval: false,
} as WorkspaceSummary;

test('wait is tied to latest session and completion', () => {
  assert.ok(isWorkspaceQueued(summary, queue));
  for (const change of [
    { latest_session_id: 'other' },
    { latest_process_completed_at: '2026-12-28T14:05:00Z' },
    { has_pending_approval: true },
    { active_subagent_count: 1 },
    { unresolved_subagent_count: 1 },
    { latest_process_status: 'running' as const },
  ]) {
    assert.ok(!isWorkspaceQueued({ ...summary, ...change }, queue));
  }
  assert.ok(!isWorkspaceQueued(summary, new Map()));
});

test('verified wait defers older badges, keeps the bookmark and restores history', () => {
  const current: QueueSnapshot = new Map(queue);
  const attention = {
    id: 'wakewatch:w',
    session: 's',
    completed,
    status: 'completed',
    quiet: true,
    onlyRoutineUnread: false,
    deferEarlierUnread: true,
  };
  current.set(attention.id, attention);

  const row = (
    snapshot: QueueSnapshot,
    native = summary,
    unread = 0,
    needs = 0
  ) => {
    const visible = visibleSummary(native, snapshot);
    const isQueued = showInQueued(
      { ...visible, isQueued: isWorkspaceQueued(native, snapshot) },
      false,
      { unread_count: unread, needs_attention_count: needs }
    );
    return {
      readLater: true,
      isQueued,
      hasUnseenActivity: visible.has_unseen_turns,
    };
  };
  const waiting = row(current);
  const sections = workspaceSidebarSections([waiting]);
  assert.deepEqual(sections.queuedWorkspaces, [waiting]);
  assert.deepEqual(sections.readLaterWorkspaces, []);
  assert.equal(waiting.hasUnseenActivity, false);
  assert.equal(waiting.readLater, true);
  assert.equal(summary.has_unseen_turns, true);

  const restored = row(new Map());
  assert.equal(restored.hasUnseenActivity, true);
  assert.deepEqual(workspaceSidebarSections([restored]).readLaterWorkspaces, [
    restored,
  ]);
  assert.equal(row(current, summary, 1).isQueued, false);
  assert.equal(row(current, summary, 0, 1).isQueued, false);
  assert.equal(
    showInQueued({ isQueued: true, has_unseen_turns: false }, true),
    false
  );

  for (const changed of [
    { latest_session_id: 'other' },
    { latest_process_completed_at: '2026-12-28T14:05:00Z' },
    { has_pending_approval: true },
    { active_subagent_count: 1 },
    { unresolved_subagent_count: 1 },
  ]) {
    assert.equal(
      row(current, { ...summary, ...changed }).hasUnseenActivity,
      true
    );
  }
  for (const change of [
    { intervention: true },
    { deferEarlierUnread: false },
    { quiet: false },
  ]) {
    current.set(attention.id, { ...attention, ...change });
    assert.equal(row(current).isQueued, false);
    assert.equal(row(current).hasUnseenActivity, true);
  }
  current.delete('w');
  current.set(attention.id, attention);
  assert.equal(row(current).hasUnseenActivity, true);
});
