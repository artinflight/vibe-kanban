import type { UsageObservation } from './scheduleApi';
import type { ScheduleEntry, ScheduleInput } from './schedule';

const changeEvent = 'vk-schedule-change';

export function readBrowserSchedule(key: string): ScheduleEntry[] {
  return JSON.parse(localStorage.getItem(key) ?? '[]') as ScheduleEntry[];
}

export function subscribeBrowserSchedule(callback: () => void) {
  window.addEventListener('storage', callback);
  window.addEventListener(changeEvent, callback);
  return () => {
    window.removeEventListener('storage', callback);
    window.removeEventListener(changeEvent, callback);
  };
}

async function update<T, Row = ScheduleEntry>(
  key: string,
  change: (entries: Row[]) => T
): Promise<T> {
  if (!navigator.locks) {
    throw new Error(
      'Browser scheduling requires Web Locks. Open Vibe over HTTPS in a supported browser.'
    );
  }

  return navigator.locks.request(key, () => {
    const entries = JSON.parse(localStorage.getItem(key) ?? '[]') as Row[];
    const before = JSON.stringify(entries);
    const result = change(entries);
    const after = JSON.stringify(entries);
    if (before !== after) {
      localStorage.setItem(key, after);
      window.dispatchEvent(new Event(changeEvent));
    }
    return result;
  });
}

function isCurrent(reading: UsageObservation, now: number) {
  return (
    reading.observedAt <= now &&
    now - reading.observedAt < 60_000 &&
    reading.expiresAt > now
  );
}

export async function saveBrowserSchedule(
  key: string,
  input: ScheduleInput,
  reading?: UsageObservation
) {
  const { dueAt, usageThreshold } = input;
  if (usageThreshold != null) {
    if (input.request?.executor_config.executor !== 'CODEX') {
      throw new Error('A usage threshold is available for Codex workspaces.');
    }
    if (!reading || !isCurrent(reading, Date.now())) {
      throw new Error(
        'Wait for a fresh reading from usage.local and try again.'
      );
    }
  } else if (dueAt === null) {
    throw new Error('Choose a date and time.');
  }
  await update(key, (entries) => {
    if (entries.some((entry) => entry.id === input.id)) return;
    entries.push({
      ...input,
      dueAt: dueAt ?? 0,
      usageAccount: usageThreshold == null ? undefined : reading?.account,
      kind: input.request ? 'workspace' : 'reminder',
      status: 'pending',
    });
  });
}

export async function removeBrowserSchedule(
  key: string,
  id: string,
  pending: boolean
) {
  await update(key, (entries) => {
    const index = entries.findIndex((entry) => entry.id === id);
    if (index < 0 || (entries[index]?.status === 'pending') !== pending) {
      throw new Error('The schedule changed. Review its current status.');
    }
    entries.splice(index, 1);
  });
}

export async function claimBrowserSchedule(
  key: string,
  online: boolean,
  reading?: UsageObservation
) {
  return update(key, (entries) => {
    const now = Date.now();
    const quotaKey = reading && `${key}:last-reading:${reading.account}`;
    const lastUsed = quotaKey ? Number(localStorage.getItem(quotaKey)) : 0;
    const current = online && reading && isCurrent(reading, now);
    const entry = entries
      .filter((item) => item.status === 'pending' && item.dueAt <= now)
      .filter((item) => item.kind === 'reminder' || online)
      .filter(
        (item) =>
          item.usageThreshold == null ||
          (current &&
            item.usageAccount === reading.account &&
            reading.observedAt > lastUsed &&
            reading.remainingPercent > item.usageThreshold)
      )
      .sort((a, b) => a.dueAt - b.dueAt)[0];
    if (!entry) return null;

    // Consume the reading before saving the dispatch claim, under the same
    // cross-tab lock. A storage failure may skip a reading but cannot reuse it.
    if (entry.usageThreshold != null && quotaKey && reading) {
      localStorage.setItem(quotaKey, String(reading.observedAt));
    }
    const claimed = { ...entry };
    entry.status = entry.kind === 'reminder' ? 'due' : 'dispatching';
    delete entry.request;
    return claimed;
  });
}

export async function finishBrowserSchedule(
  key: string,
  id: string,
  started: boolean,
  workspaceId?: string
) {
  await update(key, (entries) => {
    const entry = entries.find((item) => item.id === id);
    if (entry?.status === 'dispatching') {
      entry.status = started ? 'started' : 'review';
      entry.workspaceId = workspaceId;
    }
  });
}
