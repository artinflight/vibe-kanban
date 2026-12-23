import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  BaseCodingAgent,
  type ExecutorConfig,
  type ExecutorProfile,
  type ExecutorProfileId,
} from 'shared/types';
import { getVariantOptions } from '@/shared/lib/executor';
import { usePresetOptions } from '@/shared/hooks/usePresetOptions';
import {
  DEFAULT_CODEX_MODEL_ID,
  DEFAULT_CODEX_REASONING_ID,
  applyFrontendCodexDefault,
} from '@/shared/lib/codexModelSelector';

function getProfileKey(
  executor: BaseCodingAgent | null,
  variant: string | null
): string | null {
  if (!executor) return null;
  return `${executor}:${variant ?? 'DEFAULT'}`;
}

const OVERRIDE_FIELDS = [
  'model_id',
  'agent_id',
  'reasoning_id',
  'permission_policy',
  'routing',
] as const;

const DEFAULT_CODEX_OVERRIDES: Partial<ExecutorConfig> = {
  model_id: DEFAULT_CODEX_MODEL_ID,
  reasoning_id: 'high',
};

export function getDefaultExecutorOverride(
  executor: BaseCodingAgent,
  field: (typeof OVERRIDE_FIELDS)[number],
  modelId?: string | null
): ExecutorConfig[(typeof OVERRIDE_FIELDS)[number]] | undefined {
  if (executor !== BaseCodingAgent.CODEX) return undefined;
  if (field === 'reasoning_id' && modelId === DEFAULT_CODEX_MODEL_ID) {
    return DEFAULT_CODEX_REASONING_ID;
  }
  return DEFAULT_CODEX_OVERRIDES[field];
}

/**
 * Resolves effective executor.
 * userSelections.executor → scratch → lastUsedConfig → configDefault → first available
 */
function useEffectiveExecutor(
  userSelections: Partial<ExecutorConfig>,
  profiles: Record<string, ExecutorProfile> | null,
  scratchConfig: ExecutorConfig | null | undefined,
  lastUsedConfig: ExecutorConfig | null,
  configExecutorProfile: ExecutorProfileId | null | undefined
) {
  const options = useMemo(
    () => Object.keys(profiles ?? {}) as BaseCodingAgent[],
    [profiles]
  );

  const effective = useMemo(
    () =>
      userSelections.executor ??
      scratchConfig?.executor ??
      lastUsedConfig?.executor ??
      configExecutorProfile?.executor ??
      options[0] ??
      null,
    [
      userSelections.executor,
      scratchConfig,
      lastUsedConfig,
      configExecutorProfile,
      options,
    ]
  );

  return { effective, options };
}

/**
 * Resolves effective variant.
 * userSelections.variant → scratch (if same executor) → lastUsedConfig (if same executor)
 * → configDefault → DEFAULT/first
 */
function useEffectiveVariant(
  userSelections: Partial<ExecutorConfig>,
  effectiveExecutor: BaseCodingAgent | null,
  profiles: Record<string, ExecutorProfile> | null,
  scratchConfig: ExecutorConfig | null | undefined,
  lastUsedConfig: ExecutorConfig | null,
  configExecutorProfile: ExecutorProfileId | null | undefined
) {
  const options = useMemo(
    () => getVariantOptions(effectiveExecutor, profiles),
    [effectiveExecutor, profiles]
  );

  const wasUserSelected = 'variant' in userSelections;

  const resolved = useMemo(() => {
    if (wasUserSelected) return userSelections.variant ?? null;

    if (
      scratchConfig !== undefined &&
      scratchConfig?.executor === effectiveExecutor &&
      scratchConfig?.variant !== undefined
    ) {
      return scratchConfig.variant ?? null;
    }

    if (lastUsedConfig?.executor === effectiveExecutor) {
      return lastUsedConfig.variant ?? null;
    }

    if (configExecutorProfile?.executor === effectiveExecutor) {
      return configExecutorProfile.variant ?? null;
    }

    return (options.includes('DEFAULT') ? 'DEFAULT' : options[0]) ?? null;
  }, [
    wasUserSelected,
    userSelections.variant,
    scratchConfig,
    effectiveExecutor,
    lastUsedConfig,
    configExecutorProfile,
    options,
  ]);

  return { resolved, options, wasUserSelected };
}

/**
 * Resolves each override field independently through the fallback chain:
 * userSelections[field] → scratch[field] → lastUsed[field] → preset[field]
 */
function useEffectiveOverrides(
  effectiveExecutor: BaseCodingAgent | null,
  resolvedVariant: string | null,
  userSelections: Partial<ExecutorConfig>,
  scratchConfig: ExecutorConfig | null | undefined,
  lastUsedConfig: ExecutorConfig | null,
  variantWasUserSelected: boolean,
  presetOptions: ExecutorConfig | null | undefined,
  preferPresetOverrides: boolean,
  sessionConfig: ExecutorConfig | null | undefined,
  isNewSession: boolean
) {
  return useMemo((): ExecutorConfig | null => {
    if (!effectiveExecutor) return null;

    const profileKey = getProfileKey(effectiveExecutor, resolvedVariant);
    const scratchMatches = scratchConfig
      ? getProfileKey(scratchConfig.executor, scratchConfig.variant ?? null) ===
        profileKey
      : false;
    const lastUsedMatches = lastUsedConfig
      ? getProfileKey(
          lastUsedConfig.executor,
          lastUsedConfig.variant ?? null
        ) === profileKey
      : false;

    const defaultCodexVariant =
      effectiveExecutor === BaseCodingAgent.CODEX &&
      (resolvedVariant === null || resolvedVariant === 'DEFAULT');

    const resolved: ExecutorConfig = {
      executor: effectiveExecutor,
      variant: resolvedVariant,
    };

    for (const field of OVERRIDE_FIELDS) {
      if (field === 'routing') {
        // Restore this chat's explicit choice first. New Codex chats default to
        // recommendations only; never inherit routing from an unrelated chat.
        resolved.routing =
          userSelections.routing ??
          (scratchMatches ? scratchConfig?.routing : undefined) ??
          (sessionConfig &&
          getProfileKey(
            sessionConfig.executor,
            sessionConfig.variant ?? null
          ) === profileKey
            ? sessionConfig.routing
            : undefined) ??
          (isNewSession && effectiveExecutor === BaseCodingAgent.CODEX
            ? {
                mode: 'shadow',
                floor: 'assessed',
                denied_models: [],
                allow_escalation: false,
              }
            : undefined);
        continue;
      }
      const modelMustMatch = field === 'reasoning_id';
      const scratchModelMatches =
        !modelMustMatch || scratchConfig?.model_id === resolved.model_id;
      const lastUsedModelMatches =
        !modelMustMatch || lastUsedConfig?.model_id === resolved.model_id;

      const draftValue =
        scratchMatches && scratchModelMatches
          ? scratchConfig?.[field]
          : undefined;
      const savedDraftSelection =
        isNewSession &&
        defaultCodexVariant &&
        (field === 'model_id' || modelMustMatch) &&
        draftValue != null;
      const presetValue =
        defaultCodexVariant &&
        modelMustMatch &&
        resolved.model_id !== DEFAULT_CODEX_MODEL_ID
          ? undefined
          : presetOptions?.[field];

      const value =
        field in userSelections
          ? userSelections[field]
          : savedDraftSelection
            ? draftValue
            : preferPresetOverrides && presetValue !== undefined
              ? presetValue
              : (draftValue ??
                (lastUsedMatches && lastUsedModelMatches
                  ? lastUsedConfig?.[field]
                  : undefined) ??
                (variantWasUserSelected ? presetValue : undefined) ??
                getDefaultExecutorOverride(
                  effectiveExecutor,
                  field,
                  resolved.model_id
                ));
      if (value !== undefined) {
        (resolved as Record<string, unknown>)[field] = value;
      }
    }

    return resolved;
  }, [
    effectiveExecutor,
    resolvedVariant,
    userSelections,
    scratchConfig,
    lastUsedConfig,
    presetOptions,
    preferPresetOverrides,
    sessionConfig,
    isNewSession,
    variantWasUserSelected,
  ]);
}

interface UseExecutorConfigOptions {
  profiles: Record<string, ExecutorProfile> | null;
  lastUsedConfig: ExecutorConfig | null;
  scratchConfig?: ExecutorConfig | null;
  /** Latest execution in this chat only; never a previous/unrelated session. */
  sessionConfig?: ExecutorConfig | null;
  configExecutorProfile?: ExecutorProfileId | null;
  persistenceKey?: string | null;
  onPersist?: (config: ExecutorConfig) => void;
  preferPresetOverrides?: boolean;
  /** Apply recommendation defaults only when creating a new chat. */
  isNewSession?: boolean;
}

interface UseExecutorConfigResult {
  executorConfig: ExecutorConfig | null;
  effectiveExecutor: BaseCodingAgent | null;
  selectedVariant: string | null;
  executorOptions: BaseCodingAgent[];
  variantOptions: string[];
  presetOptions: ExecutorConfig | null | undefined;
  setExecutor: (executor: BaseCodingAgent) => void;
  setVariant: (variant: string | null) => void;
  setOverrides: (partial: Partial<ExecutorConfig>) => void;
}

const STORAGE_PREFIX = 'vk-executor-config-selection';

function storageKey(key: string): string {
  return `${STORAGE_PREFIX}:${key}`;
}

function canUseStorage(): boolean {
  if (typeof window === 'undefined') return false;
  try {
    return !!window.localStorage;
  } catch {
    return false;
  }
}

function readPersistedSelections(
  key: string | null | undefined
): Partial<ExecutorConfig> {
  if (!key || !canUseStorage()) return {};
  try {
    const raw = window.localStorage.getItem(storageKey(key));
    if (!raw) return {};
    const parsed = JSON.parse(raw) as Partial<ExecutorConfig>;
    return parsed && typeof parsed === 'object' ? parsed : {};
  } catch {
    return {};
  }
}

function writePersistedSelections(
  key: string | null | undefined,
  selections: Partial<ExecutorConfig>
): void {
  if (!key || !canUseStorage()) return;
  try {
    if (Object.keys(selections).length === 0) {
      window.localStorage.removeItem(storageKey(key));
      return;
    }
    window.localStorage.setItem(storageKey(key), JSON.stringify(selections));
  } catch {
    // Ignore storage failures; scratch/server persistence still applies.
  }
}

/** Unified executor + variant + model selector overrides management. */
export function useExecutorConfig({
  profiles,
  lastUsedConfig,
  scratchConfig,
  sessionConfig,
  configExecutorProfile,
  persistenceKey,
  onPersist,
  preferPresetOverrides = false,
  isNewSession = false,
}: UseExecutorConfigOptions): UseExecutorConfigResult {
  const [userSelections, setUserSelections] = useState<Partial<ExecutorConfig>>(
    () => readPersistedSelections(persistenceKey)
  );

  useEffect(() => {
    setUserSelections(readPersistedSelections(persistenceKey));
  }, [persistenceKey]);

  const executor = useEffectiveExecutor(
    userSelections,
    profiles,
    scratchConfig,
    lastUsedConfig,
    configExecutorProfile
  );

  const variant = useEffectiveVariant(
    userSelections,
    executor.effective,
    profiles,
    scratchConfig,
    lastUsedConfig,
    configExecutorProfile
  );

  const { data: presetOptions } = usePresetOptions(
    executor.effective,
    variant.resolved
  );
  const frontendPresetOptions = applyFrontendCodexDefault(
    executor.effective,
    variant.resolved,
    presetOptions
  );

  const executorConfig = useEffectiveOverrides(
    executor.effective,
    variant.resolved,
    userSelections,
    scratchConfig,
    lastUsedConfig,
    variant.wasUserSelected,
    frontendPresetOptions,
    preferPresetOverrides,
    sessionConfig,
    isNewSession
  );

  const profileKey = getProfileKey(executor.effective, variant.resolved);
  const prevProfileKeyRef = useRef<string | null>(profileKey);
  useEffect(() => {
    const prev = prevProfileKeyRef.current;
    prevProfileKeyRef.current = profileKey;
    if (prev !== null && prev !== profileKey) {
      setUserSelections((s) => {
        const { executor, variant, ...rest } = s;
        if (Object.keys(rest).length === 0) return s;
        const next = { executor, variant };
        writePersistedSelections(persistenceKey, next);
        return next;
      });
    }
  }, [persistenceKey, profileKey]);

  const onPersistRef = useRef(onPersist);
  onPersistRef.current = onPersist;

  const persist = useCallback((config: ExecutorConfig | null) => {
    if (config) onPersistRef.current?.(config);
  }, []);

  // Setting executor → replaces entire selections with just { executor }.
  // Clears variant + all override fields.
  const setExecutor = useCallback(
    (exec: BaseCodingAgent) => {
      const next = { executor: exec };
      setUserSelections(next);
      writePersistedSelections(persistenceKey, next);
      // Persist with auto-resolved variant (no overrides)
      const newVariants = getVariantOptions(exec, profiles);
      const newVariant = newVariants[0] ?? null;
      persist({ executor: exec, variant: newVariant });
    },
    [persistenceKey, profiles, persist]
  );

  // Setting variant → keeps executor, sets variant, clears all override fields.
  // Since 'variant' is in userSelections → variantWasUserSelected=true
  // → override fields fall through to preset options for the new variant.
  const setVariant = useCallback(
    (v: string | null) => {
      setUserSelections((prev) => {
        const next = { executor: prev.executor, variant: v };
        writePersistedSelections(persistenceKey, next);
        return next;
      });
      if (executor.effective) {
        persist({ executor: executor.effective, variant: v });
      }
    },
    [executor.effective, persistenceKey, persist]
  );

  // Model selector updates individual override fields (merge into existing).
  // Changing model clears reasoning selection; other overrides are independent.
  const setOverrides = useCallback(
    (partial: Partial<ExecutorConfig>) => {
      setUserSelections((prev) => {
        const next = { ...prev, ...partial };
        if (
          ('model_id' in partial || 'reasoning_id' in partial) &&
          !('routing' in partial)
        ) {
          const routing = prev.routing ?? executorConfig?.routing;
          next.routing = {
            floor: 'assessed',
            denied_models: [],
            allow_escalation: false,
            ...routing,
            // Shadow compares against the selected settings; editing those
            // settings must keep recommendations on. Auto still locks manually.
            mode: routing?.mode === 'shadow' ? 'shadow' : 'manual',
          };
        }
        if ('model_id' in partial && !('reasoning_id' in partial)) {
          delete next.reasoning_id;
        }
        const persistedConfig = executor.effective
          ? {
              ...next,
              executor: executor.effective,
              variant: variant.resolved,
            }
          : null;
        // Persist with current effective executor/variant
        if (persistedConfig) {
          persist(persistedConfig);
        }
        writePersistedSelections(persistenceKey, next);
        return next;
      });
    },
    [
      executor.effective,
      executorConfig?.routing,
      persistenceKey,
      variant.resolved,
      persist,
    ]
  );

  return {
    executorConfig,
    effectiveExecutor: executor.effective,
    selectedVariant: variant.resolved,
    executorOptions: executor.options,
    variantOptions: variant.options,
    presetOptions: frontendPresetOptions,
    setExecutor,
    setVariant,
    setOverrides,
  };
}
