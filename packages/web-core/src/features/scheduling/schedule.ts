import type { CreateAndStartWorkspaceRequest } from 'shared/types';

export type IssueLink = { projectId: string; issueId: string };

export type ScheduleDraft = {
  title: string;
  issue?: IssueLink;
  request?: CreateAndStartWorkspaceRequest;
};

export type ScheduleInput = ScheduleDraft & {
  id: ReturnType<Crypto['randomUUID']>;
  dueAt: number | null;
  usageThreshold?: number | null;
  timeZone: string;
  settings?: string;
};

export type ScheduleStatus =
  | 'syncing'
  | 'pending'
  | 'dispatching'
  | 'due'
  | 'started'
  | 'review';

export type ScheduleEntry = Omit<ScheduleInput, 'request' | 'dueAt'> & {
  dueAt: number;
  kind: 'reminder' | 'workspace';
  status: ScheduleStatus;
  workspaceId?: string;
  usageAccount?: string;
  background?: boolean;
  request?: CreateAndStartWorkspaceRequest;
};

function zonedParts(instant: number, timeZone: string) {
  const parts = new Intl.DateTimeFormat('en-GB', {
    timeZone,
    year: 'numeric',
    month: 'numeric',
    day: 'numeric',
    hour: 'numeric',
    minute: 'numeric',
    second: 'numeric',
    hourCycle: 'h23',
  }).formatToParts(instant);
  const part = (type: Intl.DateTimeFormatPartTypes) =>
    Number(parts.find((value) => value.type === type)?.value);
  return Date.UTC(
    part('year'),
    part('month') - 1,
    part('day'),
    part('hour'),
    part('minute'),
    part('second')
  );
}

export function scheduleInstant(value: string, timeZone: string): number {
  const wallClock = value.length === 16 ? value + ':00' : value;
  const wallTime = Date.parse(wallClock + 'Z');
  if (
    !Number.isFinite(wallTime) ||
    new Date(wallTime).toISOString().slice(0, 19) !== wallClock
  ) {
    throw new Error('Choose a valid date and time.');
  }

  // Sample both sides of an offset change so repeated and skipped hours can be
  // distinguished from a time with exactly one corresponding instant.
  const day = 86_400_000;
  const offsets = new Set(
    [-day, 0, day].map((delta) => {
      const sample = wallTime + delta;
      return zonedParts(sample, timeZone) - sample;
    })
  );
  const matches = [...offsets]
    .map((offset) => wallTime - offset)
    .filter((instant) => zonedParts(instant, timeZone) === wallTime);

  if (matches.length !== 1) {
    throw new Error(
      matches.length
        ? 'This time occurs twice when the clocks change. Pick another time or use UTC.'
        : 'This time is skipped when the clocks change. Pick another time.'
    );
  }

  return matches[0]!;
}

export function workspaceSettings(request: CreateAndStartWorkspaceRequest) {
  const { executor, variant, model_id, reasoning_id } = request.executor_config;
  const isFast = executor === 'CODEX' && model_id?.endsWith('-fast');
  return [
    executor,
    variant ? `Preset: ${variant}` : null,
    model_id ? `Model: ${isFast ? model_id.slice(0, -5) : model_id}` : null,
    executor === 'CODEX' && model_id
      ? isFast
        ? 'Fast tier'
        : 'Standard tier'
      : null,
    reasoning_id ? `Strength: ${reasoning_id}` : null,
    request.executor_config.routing?.mode === 'manual'
      ? 'Manual routing'
      : null,
  ]
    .filter(Boolean)
    .join(' · ');
}
