import assert from 'node:assert/strict';
import { test } from 'node:test';
import {
  completedReply,
  hasPredictionRoom,
  predictFollowUp,
} from '../../packages/web-core/src/features/workspace-chat/model/composerPrediction.ts';

test('uses the concrete action, including Vibe completion summaries', () => {
  assert.equal(
    predictFollowUp('Done. Would you like me to add tests for empty queues?'),
    'Please add tests for empty queues.'
  );
  assert.equal(
    predictFollowUp(
      "### What's next\nVerify mobile scrolling.\n\nPR:: Not opened yet\nHuman Needed:: No"
    ),
    'Please verify mobile scrolling.'
  );
  assert.equal(
    predictFollowUp('**Next step:** Investigate the login timeout.'),
    'Please investigate the login timeout.'
  );
  assert.equal(
    predictFollowUp('The routing tests still failed.'),
    'Please investigate why the routing tests failed.'
  );
  assert.equal(
    predictFollowUp(
      'The routing tests failed. All tests passed after the fix.'
    ),
    null
  );
  assert.match(
    predictFollowUp('Two integration tests failed.'),
    /failing tests/
  );
  assert.match(predictFollowUp('Tests were not run.'), /verify/);
  assert.match(
    predictFollowUp('Which do you prefer, SQLite or PostgreSQL?'),
    /trade-offs/
  );
});

test('abstains for weak, sensitive, quoted or ambiguous signals', () => {
  for (const reply of [
    '',
    'All tests passed.',
    'No tests failed.',
    '0 tests failed.',
    'No more work is needed.',
    'I can fix it.',
    'Should I deploy to production?',
    'Should I add access to the admin account?',
    'I can add tests and push the branch.',
    'I can implement this or that.',
    'I can add tests.\nHuman Needed:: Yes',
    'Should I run `deploy.sh`?',
    '~~~\nI can add a new test.\n~~~',
    '> I can test the login page.',
    'I can check https://example.com.',
    'I can add ' + 'a'.repeat(50000),
  ])
    assert.equal(predictFollowUp(reply), null, reply.slice(0, 100));
});

const process = {
  id: 'p',
  session_id: 'a',
  run_reason: 'codingagent',
  status: 'completed',
};
function entry(type, fields = {}) {
  return {
    executionProcessId: 'p',
    patchKey: 'p:1',
    type: 'NORMALIZED_ENTRY',
    content: {
      entry_type: { type, ...fields },
      content: 'I can check the results.',
    },
  };
}
const answer = entry('assistant_message');
const end = entry('next_action', { failed: false, needs_setup: false });

test('requires the settled final reply of this session and execution', () => {
  const entries = [answer, entry('token_usage_info'), end];
  assert.deepEqual(completedReply('a', [process], entries), {
    key: 'p:1',
    text: answer.content.content,
  });
  assert.equal(completedReply('b', [process], entries), null);
  for (const status of ['failed', 'killed', 'running', 'completed']) {
    assert.equal(
      completedReply(
        'a',
        [process, { ...process, id: 'new', status }],
        entries
      ),
      null
    );
  }
  assert.equal(
    completedReply('a', [{ ...process, dropped: true }], entries),
    null
  );
  assert.equal(completedReply('a', [process], [answer]), null);
  assert.equal(
    completedReply(
      'a',
      [process],
      [answer, entry('next_action', { failed: true })]
    ),
    null
  );
  for (const type of [
    'user_message',
    'user_feedback',
    'tool_use',
    'loading',
    'error_message',
  ]) {
    assert.equal(
      completedReply('a', [process], [answer, entry(type), end]),
      null
    );
  }
});

test('sizes a long conversation against the reported context window', () => {
  const usage = (total_tokens, model_context_window) => ({
    total_tokens,
    model_context_window,
  });
  assert.equal(hasPredictionRoom(usage(150000, 258400)), true);
  assert.equal(hasPredictionRoom(usage(150000, 128000)), false);
  assert.equal(hasPredictionRoom(usage(257377, 258400)), false);
  assert.equal(hasPredictionRoom(usage(257376, 258400)), true);
  assert.equal(hasPredictionRoom(usage(0, 258400)), false);
  assert.equal(hasPredictionRoom(null), false);
});
