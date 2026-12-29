import { syncUsageSchedule, type UsageObservation } from './scheduleApi';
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
  change: (entries: Row[]) => T,
  lockKey = key
): Promise<T> {
  if (!navigator.locks) {
    throw new Error(
      'Browser scheduling requires Web Locks. Open Vibe over HTTPS in a supported browser.'
    );
  }

  return navigator.locks.request(lockKey, () => {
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
  await update(
    usageThreshold == null ? key : key + ':background',
    (entries) => {
      if (entries.some((entry) => entry.id === input.id)) return;
      entries.push({
        ...input,
        dueAt: dueAt ?? 0,
        usageAccount: usageThreshold == null ? undefined : reading?.account,
        kind: input.request ? 'workspace' : 'reminder',
        background: usageThreshold != null,
        status: usageThreshold == null ? 'pending' : 'syncing',
      });
    },
    key
  );
}

export async function removeBrowserSchedule(
  key: string,
  id: string,
  pending: boolean,
  lockKey = key
) {
  await update(
    key,
    (entries) => {
      const index = entries.findIndex((entry) => entry.id === id);
      if (index < 0 || (entries[index]?.status === 'pending') !== pending) {
        throw new Error('The schedule changed. Review its current status.');
      }
      entries.splice(index, 1);
    },
    lockKey
  );
}

export async function claimBrowserSchedule(key: string, online: boolean) {
  return update(key, (entries) => {
    const now = Date.now();
    const entry = entries
      .filter((item) => item.status === 'pending' && item.dueAt <= now)
      .filter((item) => item.kind === 'reminder' || online)
      .filter((item) => item.usageThreshold == null)
      .sort((a, b) => a.dueAt - b.dueAt)[0];
    if (!entry) return null;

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

// Share the legacy quota lock with old tabs. First disarm their pending rows
// synchronously, then move them into a key those clients never dispatch from.
// Every intermediate state survives a close, storage error or lost response.
export async function transferUsageSchedules(key: string) {
  await update(key, (entries) => {
    for (const entry of entries) {
      if (entry.status === 'pending') entry.status = 'syncing';
    }
  });
  await update(key, (entries) => {
    const moving = entries.filter((entry) => entry.status === 'syncing');
    if (!moving.length) return;
    const target = key + ':background';
    const saved = readBrowserSchedule(target);
    for (const entry of moving) {
      if (!saved.some((item) => item.id === entry.id))
        saved.push({ ...entry, background: true });
    }
    localStorage.setItem(target, JSON.stringify(saved));
    entries.splice(
      0,
      entries.length,
      ...entries.filter((entry) => entry.status !== 'syncing')
    );
  });
}

export async function reconcileUsageSchedule(
  key: string,
  id: string,
  cancel = false
) {
  return navigator.locks.request(key, async () => {
    const target = key + ':background';
    const saved = readBrowserSchedule(target);
    const entry = saved.find((item) => item.id === id);
    if (!entry) return;
    const pending = entry.status === 'syncing' || entry.status === 'pending';
    if (cancel && !pending)
      throw new Error('The schedule changed. Review its current status.');
    if (!pending && entry.status !== 'dispatching') return;
    const action = cancel
      ? 'cancel'
      : entry.status === 'syncing'
        ? 'save'
        : 'status';
    const receipt = await syncUsageSchedule(
      action,
      entry,
      Number(localStorage.getItem(key + ':last-reading:' + entry.usageAccount))
    );
    if (receipt.state === 'cancelled') {
      saved.splice(saved.indexOf(entry), 1);
    } else {
      if (entry.status === receipt.state) return;
      entry.status = receipt.state;
      entry.workspaceId = receipt.workspaceId ?? undefined;
      if (entry.status === 'started') delete entry.request;
    }
    localStorage.setItem(target, JSON.stringify(saved));
    window.dispatchEvent(new Event(changeEvent));
    if (receipt.state === 'started' || receipt.state === 'review') return entry;
  });
}
