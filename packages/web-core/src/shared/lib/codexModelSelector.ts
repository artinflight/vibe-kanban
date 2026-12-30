import type {
  BaseCodingAgent,
  ExecutorConfig,
  ModelInfo,
  ModelSelectorConfig,
  ReasoningOption,
} from 'shared/types';

export const DEFAULT_CODEX_MODEL_ID = 'gpt-6.3-astra';
export const DEFAULT_CODEX_REASONING_ID = 'medium';

// Compatibility with deployed backends whose static catalog predates GPT-6.3.
// Keep this list aligned with the reasoning IDs accepted by VK's Codex
// executor. Any additional options discovered from a newer backend are also
// retained by mergeReasoningOptions.
const reasoningOptions: ReasoningOption[] = [
  { id: 'low', label: 'Low', is_default: false },
  { id: 'medium', label: 'Medium', is_default: false },
  { id: 'high', label: 'High', is_default: true },
  { id: 'xhigh', label: 'Extra High', is_default: false },
  { id: 'max', label: 'Max', is_default: false },
];

const lunaModelId = 'gpt-6-luna';

const currentModels: ModelInfo[] = [
  {
    id: DEFAULT_CODEX_MODEL_ID,
    name: 'GPT-6.3 Astra',
    provider_id: null,
    reasoning_options: reasoningOptions,
  },
  {
    id: 'gpt-6.2-sol',
    name: 'GPT-6.2 Sol',
    provider_id: null,
    reasoning_options: reasoningOptions,
  },
  {
    id: 'gpt-6.2-astra',
    name: 'GPT-6.2 Astra',
    provider_id: null,
    reasoning_options: reasoningOptions,
  },
  {
    id: 'gpt-6.1-terra',
    name: 'GPT-6.1 Terra',
    provider_id: null,
    reasoning_options: reasoningOptions.map((option) => ({
      ...option,
      is_default: option.id === 'low',
    })),
  },
  {
    id: lunaModelId,
    name: 'GPT-6 Luna',
    provider_id: null,
    reasoning_options: reasoningOptions.map((option) => ({
      ...option,
      is_default: option.id === 'medium',
    })),
  },
];

function parseCodexModel(id: string) {
  const match = /^gpt-(\d+)(?:\.(\d+))?(?:-(.+))?$/i.exec(id);
  if (!match) return null;
  return {
    major: Number(match[1]),
    minor: Number(match[2] ?? 0),
    version: match[2] === undefined ? match[1] : `${match[1]}.${match[2]}`,
    family: match[3]?.toLowerCase() ?? '',
  };
}

const codexDescriptions: Partial<Record<string, string>> = {
  'gpt-6.3-astra': 'Our most capable and intuitive model.',
  'gpt-6.2-astra':
    'Previous generation model for complex coding and professional work.',
  'gpt-6.2-sol': 'Fast, go-to model for coding and everyday work.',
  'gpt-6.1-terra':
    'Efficient model that excels at visual understanding and computer use.',
  'gpt-6.1-sol': 'Previous generation model for coding and everyday work.',
  'gpt-6-luna': 'Fast and affordable model for easier tasks.',
};

function normalizeModelDisplay(models: ModelInfo[]): ModelInfo[] {
  const familyOrder = ['astra', 'sol', 'terra', 'luna'];
  return models
    .map((model) => {
      const parsed = parseCodexModel(model.id);
      if (!parsed) return model;
      const family = parsed.family
        .split(/[-_]/)
        .filter(Boolean)
        .map((word) => word.charAt(0).toUpperCase() + word.slice(1))
        .join(' ');
      return {
        ...model,
        description: codexDescriptions[model.id.toLowerCase()],
        name: `GPT-${parsed.version}${family ? ` ${family}` : ''}`,
      };
    })
    .sort((first, second) => {
      const firstVersion = parseCodexModel(first.id);
      const secondVersion = parseCodexModel(second.id);
      if (firstVersion && secondVersion) {
        const versionOrder =
          secondVersion.major - firstVersion.major ||
          secondVersion.minor - firstVersion.minor;
        if (versionOrder) return versionOrder;
        const firstFamily = familyOrder.indexOf(firstVersion.family);
        const secondFamily = familyOrder.indexOf(secondVersion.family);
        const familyRank =
          (firstFamily < 0 ? familyOrder.length : firstFamily) -
          (secondFamily < 0 ? familyOrder.length : secondFamily);
        if (familyRank) return familyRank;
      } else if (firstVersion || secondVersion) {
        return firstVersion ? -1 : 1;
      }
      return first.name.localeCompare(second.name, undefined, {
        numeric: true,
        sensitivity: 'base',
      });
    });
}

function mergeReasoningOptions(
  required: ReasoningOption[],
  discovered: ReasoningOption[]
): ReasoningOption[] {
  const discoveredById = new Map(
    discovered.map((option) => [option.id.toLowerCase(), option])
  );
  const requiredIds = new Set(
    required.map((option) => option.id.toLowerCase())
  );
  return [
    ...required.map(
      (option) => discoveredById.get(option.id.toLowerCase()) ?? option
    ),
    ...discovered.filter((option) => !requiredIds.has(option.id.toLowerCase())),
  ];
}

export function normalizeCodexModelSelector(
  agent: BaseCodingAgent | null,
  config: ModelSelectorConfig | null
): ModelSelectorConfig | null {
  if (agent !== 'CODEX' || !config) return config;
  const models = config.models.filter((model) => {
    const version = parseCodexModel(model.id);
    return (
      model.id.toLowerCase() === lunaModelId ||
      !version ||
      version.major > 6 ||
      (version.major === 6 && version.minor > 0)
    );
  });
  const discoveredById = new Map(
    models.map((model) => [model.id.toLowerCase(), model])
  );
  const currentIds = new Set(
    currentModels.map((model) => model.id.toLowerCase())
  );
  const requiredModels = currentModels.map((required) => {
    const discovered = discoveredById.get(required.id.toLowerCase());
    const options = discovered
      ? mergeReasoningOptions(
          required.reasoning_options,
          discovered.reasoning_options
        )
      : required.reasoning_options;
    return {
      ...required,
      provider_id: discovered ? discovered.provider_id : required.provider_id,
      reasoning_options:
        required.id === DEFAULT_CODEX_MODEL_ID
          ? options.map((option) => ({
              ...option,
              is_default:
                option.id.toLowerCase() === DEFAULT_CODEX_REASONING_ID,
            }))
          : options,
    };
  });

  return {
    ...config,
    default_model: DEFAULT_CODEX_MODEL_ID,
    models: normalizeModelDisplay([
      ...requiredModels,
      ...models.filter((model) => !currentIds.has(model.id.toLowerCase())),
    ]),
  };
}

export function applyFrontendCodexDefault(
  executor: BaseCodingAgent | null,
  variant: string | null,
  presetOptions: ExecutorConfig | null | undefined
): ExecutorConfig | null | undefined {
  if (executor !== 'CODEX' || (variant !== null && variant !== 'DEFAULT')) {
    return presetOptions;
  }

  return {
    ...(presetOptions ?? { executor }),
    model_id: DEFAULT_CODEX_MODEL_ID,
    reasoning_id: DEFAULT_CODEX_REASONING_ID,
  };
}
