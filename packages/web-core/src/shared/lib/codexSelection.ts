import type { ExecutorConfig } from 'shared/types';

type Selection = Pick<ExecutorConfig, 'model_id' | 'reasoning_id'>;

// A model change starts with the profile's effort. A reasoning-only edit
// keeps the model selected for this chat. Null explicitly clears an override.
export function codexSelection(
  edits: Selection,
  saved?: Selection | null
): Selection {
  const model = 'model_id' in edits ? edits.model_id : saved?.model_id;
  const effort =
    'reasoning_id' in edits
      ? edits.reasoning_id
      : model === saved?.model_id
        ? saved?.reasoning_id
        : undefined;
  return {
    ...(model != null && { model_id: model }),
    ...(effort != null && { reasoning_id: effort }),
  };
}
