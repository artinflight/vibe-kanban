import type {
  BaseCodingAgent,
  ExecutorConfig,
  ExecutorConfigs,
  ExecutorProfile,
  ExecutorAction,
  ExecutionProcess,
} from 'shared/types';

const RESERVED_KEYS = new Set(['recently_used_models']);

export function getExecutorVariantKeys(
  executorProfile: ExecutorProfile | Record<string, unknown> | null | undefined
): string[] {
  return Object.keys(executorProfile || {}).filter(
    (key) => !RESERVED_KEYS.has(key)
  );
}

function sortVariantKeys(variants: string[]): string[] {
  return variants.sort((a, b) => {
    if (a === 'DEFAULT') return -1;
    if (b === 'DEFAULT') return 1;
    return a.localeCompare(b);
  });
}

export function getSortedExecutorVariantKeys(
  executorProfile: ExecutorProfile | Record<string, unknown> | null | undefined
): string[] {
  return sortVariantKeys(getExecutorVariantKeys(executorProfile));
}

/**
 * Compare two ExecutorProfileIds for equality.
 * Treats null/undefined variant as equivalent to "DEFAULT".
 */
export function areProfilesEqual(
  a: Pick<ExecutorConfig, 'executor' | 'variant'> | null | undefined,
  b: Pick<ExecutorConfig, 'executor' | 'variant'> | null | undefined
): boolean {
  if (!a || !b) return a === b;
  if (a.executor !== b.executor) return false;
  // Normalize variants: null/undefined -> 'DEFAULT'
  const variantA = a.variant ?? 'DEFAULT';
  const variantB = b.variant ?? 'DEFAULT';
  return variantA === variantB;
}

/**
 * Get variant options for a given executor from profiles.
 * Returns variants sorted: DEFAULT first, then alphabetically.
 */
export function getVariantOptions(
  executor: BaseCodingAgent | null | undefined,
  profiles: ExecutorConfigs['executors'] | null | undefined
): string[] {
  if (!executor || !profiles) return [];
  const executorProfile = profiles[executor];
  if (!executorProfile) return [];

  const variants = getExecutorVariantKeys(executorProfile);
  return sortVariantKeys(variants);
}

/**
 * Extract full ExecutorConfig from an ExecutorAction chain.
 * Traverses the action chain to find the first coding agent request.
 */
export function executorConfigFromAction(
  action: ExecutorAction | null
): ExecutorConfig | null {
  let curr: ExecutorAction | null = action;
  while (curr) {
    const typ = curr.typ;
    switch (typ.type) {
      case 'CodingAgentInitialRequest':
      case 'CodingAgentFollowUpRequest':
      case 'ReviewRequest':
        return typ.executor_config;
      case 'ScriptRequest':
      default:
        curr = curr.next_action;
        continue;
    }
  }
  return null;
}

/**
 * Get the full ExecutorConfig from the most recent execution process.
 * Searches from most recent to oldest.
 */
export function getLatestConfigFromProcesses(
  processes: ExecutionProcess[] | undefined
): ExecutorConfig | null {
  return latestExecutorSelection(processes)?.config ?? null;
}

// Processes are ordered oldest first. A script or a rolled-back turn must
// not become the owner of the composer's saved choices.
export function latestExecutorSelection(
  processes: ExecutionProcess[] | undefined,
  sessionId?: string
) {
  if (!processes) return null;
  for (let i = processes.length - 1; i >= 0; i--) {
    const process = processes[i];
    if (process.dropped || (sessionId && process.session_id !== sessionId))
      continue;
    const config = executorConfigFromAction(process.executor_action ?? null);
    if (config) return { process, config };
  }
  return null;
}

export function currentDraftConfig(
  draft: ExecutorConfig | null | undefined,
  updatedAt: string | undefined,
  last: ReturnType<typeof latestExecutorSelection>
) {
  if (!draft || !last) return draft;
  // Only the settings expire. The editor still owns the complete draft text.
  if (
    updatedAt &&
    Date.parse(updatedAt) < Date.parse(last.process.created_at)
  ) {
    return undefined;
  }
  // Older picker versions saved just the changed field. Associate a
  // reasoning-only edit with its original model before checking for a match.
  if (
    draft.model_id == null &&
    draft.reasoning_id != null &&
    areProfilesEqual(draft, last.config)
  ) {
    return { ...draft, model_id: last.config.model_id };
  }
  return draft;
}

export function updateExecutorSelection(
  config: ExecutorConfig,
  partial: Partial<ExecutorConfig>
): ExecutorConfig {
  const next = { ...config, ...partial };
  if (
    ('model_id' in partial || 'reasoning_id' in partial) &&
    !('routing' in partial)
  ) {
    next.routing = {
      floor: 'assessed',
      denied_models: [],
      allow_escalation: false,
      ...config.routing,
      // Manual edits keep recommendations enabled but lock Auto.
      mode: config.routing?.mode === 'shadow' ? 'shadow' : 'manual',
    };
  }
  if (
    'model_id' in partial &&
    partial.model_id !== config.model_id &&
    !('reasoning_id' in partial)
  ) {
    delete next.reasoning_id;
  }
  return next;
}
