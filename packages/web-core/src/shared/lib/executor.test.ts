import assert from 'node:assert/strict';
import test from 'node:test';
import type { ExecutionProcess, ExecutorConfig } from 'shared/types';
import {
  currentDraftConfig,
  latestExecutorSelection,
  updateExecutorSelection,
} from './executor.ts';

const earlier = '2026-12-17T12:00:00Z';
const now = '2026-12-18T12:00:00Z';
const later = '2026-12-19T12:00:00Z';
const high: ExecutorConfig = {
  executor: 'CODEX' as ExecutorConfig['executor'],
  variant: 'DEFAULT',
  model_id: 'gpt-6.3-astra',
  reasoning_id: 'high',
  permission_policy: 'SUPERVISED' as ExecutorConfig['permission_policy'],
  routing: {
    mode: 'shadow',
    floor: 'frontier',
    denied_models: ['excluded'],
    allow_escalation: false,
  },
};
const medium = { ...high, reasoning_id: 'medium' };

function turn(config: ExecutorConfig, session = 'chat'): ExecutionProcess {
  return {
    id: 'turn',
    session_id: session,
    created_at: now,
    dropped: false,
    executor_action: {
      typ: { type: 'CodingAgentFollowUpRequest', executor_config: config },
      next_action: null,
    },
  } as ExecutionProcess;
}

test('a different chat, script and discarded turn cannot replace High', () => {
  const last = latestExecutorSelection(
    [
      turn(medium),
      turn(high),
      { ...turn(medium), dropped: true },
      turn(medium, 'other-chat'),
      {
        ...turn(medium),
        executor_action: { typ: { type: 'ScriptRequest' }, next_action: null },
      } as ExecutionProcess,
    ],
    'chat'
  );
  assert.deepEqual(last?.config, high);
  assert.equal(latestExecutorSelection([turn(high)], 'other-chat'), null);
});

test('only a draft saved since the last request can override its settings', () => {
  const last = latestExecutorSelection([turn(high)]);
  assert.equal(currentDraftConfig(medium, earlier, last), undefined);
  assert.equal(currentDraftConfig(medium, later, last), medium);
  assert.equal(currentDraftConfig(medium, earlier, null), medium);
});

test('recover an effort-only draft on the matching model and profile', () => {
  const last = latestExecutorSelection([turn(medium)]);
  const edit = { executor: high.executor, reasoning_id: 'high' };
  assert.deepEqual(currentDraftConfig(edit, later, last), {
    ...edit,
    model_id: high.model_id,
  });
  const other = { ...edit, variant: 'PLAN' };
  assert.equal(currentDraftConfig(other, later, last), other);
  const changed = { ...edit, model_id: 'gpt-6.2-sol' };
  assert.equal(currentDraftConfig(changed, later, last), changed);
});

test('an effort edit round trips as the complete choice including permissions and routing', () => {
  const changed = updateExecutorSelection(medium, { reasoning_id: 'high' });
  assert.deepEqual(changed, high);
  assert.deepEqual(
    updateExecutorSelection(changed, { reasoning_id: 'medium' }),
    medium
  );
  assert.deepEqual(
    updateExecutorSelection(high, { model_id: high.model_id }),
    high
  );
  assert.equal(
    updateExecutorSelection(high, { model_id: 'other' }).reasoning_id,
    undefined
  );
  assert.equal(
    updateExecutorSelection(high, { model_id: 'other', reasoning_id: 'low' })
      .reasoning_id,
    'low'
  );
});

test('keep the manual lock for Auto edits, including the existing routing restrictions', () => {
  const routing = { ...high.routing!, mode: 'auto' as const };
  const changed = updateExecutorSelection(
    { ...high, routing },
    { reasoning_id: 'xhigh' }
  );
  assert.deepEqual(changed.routing, { ...routing, mode: 'manual' });
  assert.deepEqual(updateExecutorSelection(high, { ...medium, routing }), {
    ...medium,
    routing,
  });
});

test('an existing inherited profile has no implicit Astra override', () => {
  const inherited = { executor: high.executor, variant: 'DEFAULT' };
  const last = latestExecutorSelection([turn(inherited)]);
  assert.deepEqual(last?.config, inherited);
  assert.equal(
    updateExecutorSelection(inherited, { routing: high.routing }).model_id,
    undefined
  );
});
