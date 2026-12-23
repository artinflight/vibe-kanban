import assert from 'node:assert/strict';
import { test } from 'node:test';
import type {
  BaseCodingAgent,
  ExecutorConfig,
  ModelSelectorConfig,
} from 'shared/types';
import {
  applyFrontendCodexDefault,
  normalizeCodexModelSelector,
} from './codexModelSelector.ts';

const codex = 'CODEX' as BaseCodingAgent;
const claude = 'CLAUDE_CODE' as BaseCodingAgent;

function configWithModels(ids: string[]): ModelSelectorConfig {
  return {
    models: ids.map((id) => ({
      id,
      name: id,
      provider_id: null,
      reasoning_options: [],
    })),
    providers: [],
    default_model: null,
    default_provider: null,
    supports_routing: true,
  };
}

test('defaults to GPT-6.3 Astra and keeps Luna as the only GPT-6.0 option', () => {
  const result = normalizeCodexModelSelector(
    codex,
    configWithModels([
      'gpt-5.5',
      'gpt-5.6-sol',
      'gpt-6-astra',
      'GPT-6-SOL',
      'GPT-6-LUNA',
      'gpt-6.0-astra',
      'gpt-6.1-terra',
      'gpt-7',
    ])
  )!;

  assert.equal(result.default_model, 'gpt-6.3-astra');
  assert.equal(
    result.models[1].reasoning_options.find((option) => option.is_default)?.id,
    'medium'
  );
  assert.deepEqual(
    result.models.slice(1, 4).map((model) => [model.id, model.name]),
    [
      ['gpt-6.3-astra', 'GPT-6.3 Astra'],
      ['gpt-6.2-astra', 'GPT-6.2 Astra'],
      ['gpt-6.2-sol', 'GPT-6.2 Sol'],
    ]
  );
  for (const model of result.models.slice(1, 4)) {
    assert.deepEqual(
      model.reasoning_options.map((option) => option.id),
      ['low', 'medium', 'high', 'xhigh', 'max']
    );
  }
  assert.deepEqual(
    result.models.map((model) => model.id),
    [
      'gpt-7',
      'gpt-6.3-astra',
      'gpt-6.2-astra',
      'gpt-6.2-sol',
      'gpt-6.1-terra',
      'gpt-6-luna',
    ]
  );
});

test('preserves discovered metadata and additional backend reasoning tiers', () => {
  const config = configWithModels(['gpt-6.3-astra']);
  config.models[0].name = 'Backend label';
  config.models[0].reasoning_options = [
    { id: 'low', label: 'Fast responses', is_default: false },
    { id: 'ultra', label: 'Ultra', is_default: true },
  ];

  const result = normalizeCodexModelSelector(codex, config)!;

  const astra = result.models.filter((model) => model.id === 'gpt-6.3-astra');
  assert.equal(astra.length, 1);
  assert.equal(astra[0].name, 'GPT-6.3 Astra');
  assert.deepEqual(astra[0].reasoning_options[0], {
    id: 'low',
    label: 'Fast responses',
    is_default: false,
  });
  assert.equal(astra[0].reasoning_options.at(-1)?.id, 'ultra');
  assert.deepEqual(
    astra[0].reasoning_options
      .filter((option) => option.is_default)
      .map((option) => option.id),
    ['medium']
  );
});

test('uses GPT-6.3 Astra Medium only for the default Codex variant', () => {
  const preset: ExecutorConfig = {
    executor: codex,
    model_id: 'gpt-6.1-sol',
    reasoning_id: 'high',
  };

  assert.deepEqual(applyFrontendCodexDefault(codex, 'DEFAULT', preset), {
    ...preset,
    model_id: 'gpt-6.3-astra',
    reasoning_id: 'medium',
  });
  assert.deepEqual(applyFrontendCodexDefault(codex, null, undefined), {
    executor: codex,
    model_id: 'gpt-6.3-astra',
    reasoning_id: 'medium',
  });
  assert.equal(applyFrontendCodexDefault(codex, 'REVIEW', preset), preset);
  assert.equal(applyFrontendCodexDefault(claude, 'DEFAULT', preset), preset);
});

test('offers Terra and Luna when the backend catalog omits them', () => {
  const result = normalizeCodexModelSelector(codex, configWithModels([]))!;
  for (const [id, effort] of [
    ['gpt-6.1-terra', 'low'],
    ['gpt-6-luna', 'medium'],
  ]) {
    const model = result.models.find((entry) => entry.id === id)!;
    assert.equal(
      model.reasoning_options.find((option) => option.is_default)?.id,
      effort
    );
  }
});
