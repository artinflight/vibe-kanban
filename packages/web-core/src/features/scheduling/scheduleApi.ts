import type { CreateAndStartWorkspaceRequest, Workspace } from 'shared/types';
import { handleApiResponse } from '@/shared/lib/api';
import { makeLocalApiRequest } from '@/shared/lib/localApiTransport';
export type UsageObservation = {
  account: string;
  observedAt: number;
  expiresAt: number;
  remainingPercent: number;
};

export async function readBrowserUsage(): Promise<{
  observation?: UsageObservation;
} | null> {
  try {
    const response = await fetch('/_vk/schedule-usage', {
      cache: 'no-store',
      credentials: 'same-origin',
      redirect: 'error',
      signal: AbortSignal.timeout(3_000),
    });
    if (
      !response.ok ||
      !response.headers.get('content-type')?.includes('application/json')
    ) {
      return null;
    }
    const { observation } = await response.json();
    if (observation == null) return {};
    if (
      typeof observation.account !== 'string' ||
      !/^[a-f0-9]{64}$/i.test(observation.account) ||
      !Number.isSafeInteger(observation.observedAt) ||
      !Number.isSafeInteger(observation.expiresAt) ||
      !Number.isFinite(observation.remainingPercent) ||
      observation.remainingPercent < 0 ||
      observation.remainingPercent > 100
    )
      return {};
    return { observation };
  } catch {
    return null;
  }
}

export async function startScheduledWorkspace(
  data: CreateAndStartWorkspaceRequest,
  requestId: string
) {
  const response = await makeLocalApiRequest('/api/workspaces/start', {
    hostScope: 'none',
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'Idempotency-Key': requestId,
    },
    body: JSON.stringify(data),
  });
  return handleApiResponse<{
    workspace: Workspace;
    launch?: { state: string } | null;
  }>(response);
}
