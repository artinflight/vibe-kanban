import assert from 'node:assert/strict';
import test from 'node:test';
import { codexSelection } from './codexSelection.ts';

const saved = { model_id: 'gpt-6.1-sol', reasoning_id: 'high' };
test('omitted fields remain absent so the backend supplies its current profile', () => {
  assert.deepEqual(codexSelection({}), {});
  assert.deepEqual(codexSelection({}, {}), {});
  assert.deepEqual(codexSelection({ model_id: 'other' }), {
    model_id: 'other',
  });
  assert.deepEqual(codexSelection({ reasoning_id: 'low' }), {
    reasoning_id: 'low',
  });
});
test('chat choices survive resume and an effort-only edit', () => {
  assert.deepEqual(codexSelection({}, saved), saved);
  assert.deepEqual(codexSelection({ reasoning_id: 'low' }, saved), {
    ...saved,
    reasoning_id: 'low',
  });
  assert.deepEqual(codexSelection({ reasoning_id: null }, saved), {
    model_id: saved.model_id,
  });
});
test('switching models drops stale effort but keeps explicit effort', () => {
  assert.deepEqual(codexSelection({ model_id: 'other' }, saved), {
    model_id: 'other',
  });
  assert.deepEqual(codexSelection({ model_id: null }, saved), {});
  const edits = { model_id: 'other', reasoning_id: 'max' };
  assert.deepEqual(codexSelection(edits, saved), edits);
});
