import assert from 'node:assert/strict';
import { test } from 'node:test';
import type { BaseCodingAgent, ModelSelectorConfig } from 'shared/types';
import { normalizeCodexModelSelector } from './codexModelSelector.ts';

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

test('adds GPT-6.3 Astra and GPT-6.2 Sol and Astra with every Vibe Codex reasoning tier', () => {
  const result = normalizeCodexModelSelector(
    codex,
    configWithModels(['gpt-5.5', 'gpt-5.6-sol', 'gpt-6.1-terra'])
  )!;

  assert.equal(result.default_model, null);
  assert.deepEqual(
    result.models.slice(0, 3).map((model) => [model.id, model.name]),
    [
      ['gpt-6.3-astra', 'GPT-6.3 Astra'],
      ['gpt-6.2-astra', 'GPT-6.2 Astra'],
      ['gpt-6.2-sol', 'GPT-6.2 Sol'],
    ]
  );
  for (const model of result.models.slice(0, 3)) {
    assert.deepEqual(
      model.reasoning_options.map((option) => option.id),
      ['low', 'medium', 'high', 'xhigh', 'max']
    );
  }
  assert.deepEqual(
    result.models.slice(3).map((model) => model.id),
    ['gpt-6.1-terra', 'gpt-6-luna']
  );
});

test('preserves discovered metadata and additional backend reasoning tiers', () => {
  const config = configWithModels(['gpt-6.2-sol']);
  config.models[0].name = 'Backend label';
  config.models[0].reasoning_options = [
    { id: 'low', label: 'Fast responses', is_default: false },
    { id: 'ultra', label: 'Ultra', is_default: true },
  ];

  const result = normalizeCodexModelSelector(codex, config)!;

  const sol = result.models.find((model) => model.id === 'gpt-6.2-sol')!;
  assert.equal(sol.name, 'GPT-6.2 Sol');
  assert.deepEqual(sol.reasoning_options[0], {
    id: 'low',
    label: 'Fast responses',
    is_default: false,
  });
  assert.equal(sol.reasoning_options.at(-1)?.id, 'ultra');
});

test('catalog augmentation never replaces a backend default', () => {
  const preset = configWithModels(['gpt-6.1-sol']);
  preset.default_model = 'gpt-6.1-sol';
  assert.equal(
    normalizeCodexModelSelector(codex, preset)?.default_model,
    preset.default_model
  );
  assert.equal(normalizeCodexModelSelector(claude, preset), preset);
});
