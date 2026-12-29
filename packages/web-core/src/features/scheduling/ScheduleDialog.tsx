import { useState, type FormEvent } from 'react';
import { Button } from '@vibe/ui/components/Button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@vibe/ui/components/Dialog';
import {
  requestBrowserNotificationPermission,
  browserNotificationPermission,
} from '@/shared/lib/browserNotifications';
import {
  scheduleInstant,
  workspaceSettings,
  type ScheduleDraft,
  type ScheduleEntry,
  type ScheduleInput,
} from './schedule';

type Entry = ScheduleEntry;

const statusLabels: Record<ScheduleEntry['status'], string> = {
  syncing: 'Waiting for background confirmation',
  pending: 'Scheduled',
  dispatching: 'Dispatch requested',
  due: 'Reminder due',
  started: 'Workspace created',
  review: 'Needs review',
};

const fieldClass =
  'w-full min-w-0 rounded border bg-secondary px-base py-half text-normal';

function formatScheduleTime(entry: Entry) {
  return new Intl.DateTimeFormat(undefined, {
    timeZone: entry.timeZone,
    dateStyle: 'medium',
    timeStyle: 'medium',
  }).format(entry.dueAt);
}

export function ScheduleDialog({
  draft,
  entries,
  usageEnabled,
  storageError,
  save,
  remove,
  openTarget,
  close,
}: {
  draft: ScheduleDraft | null;
  entries: Entry[];
  usageEnabled: boolean;
  storageError: string;
  save: (input: ScheduleInput) => Promise<void>;
  remove: (entry: Entry) => Promise<void>;
  openTarget: (entry: Entry) => void;
  close: () => void;
}) {
  const localZone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  const [timeZone, setTimeZone] = useState('America/New_York');
  const [when, setWhen] = useState('');
  const [waitForUsage, setWaitForUsage] = useState(false);
  const [threshold, setThreshold] = useState('');
  const [title, setTitle] = useState(draft?.title ?? '');
  const [finished, setFinished] = useState(false);
  const [id] = useState(() => crypto.randomUUID());
  const awaitingConfirmation = entries.some(
    (entry) => entry.id === id && entry.status === 'syncing'
  );
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [permission, setPermission] = useState(browserNotificationPermission);
  const selectedRequest = draft?.request;
  const config = selectedRequest?.executor_config;
  const canUseThreshold = usageEnabled && config?.executor === 'CODEX';
  const usageTrigger = canUseThreshold && waitForUsage;
  const codexModel = config?.executor === 'CODEX' ? config.model_id : undefined;
  const [tier, setTier] = useState(
    codexModel?.endsWith('-fast') ? 'fast' : 'standard'
  );
  const request =
    selectedRequest && codexModel
      ? {
          ...selectedRequest,
          executor_config: {
            ...selectedRequest.executor_config,
            model_id:
              codexModel.replace(/-fast$/, '') +
              (tier === 'fast' ? '-fast' : ''),
          },
        }
      : selectedRequest;
  const settings = request ? workspaceSettings(request) : undefined;

  async function handleSave(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    setError('');
    setBusy(true);
    try {
      if (waitForUsage && !usageTrigger) {
        throw new Error('The CodexUsage trigger is unavailable.');
      }
      const dueAt =
        usageTrigger && when === '' ? null : scheduleInstant(when, timeZone);
      const usageThreshold = usageTrigger ? Number(threshold) : undefined;
      if (!title.trim()) throw new Error('Enter a reminder title.');
      if (dueAt !== null && dueAt <= Date.now())
        throw new Error('Choose a time in the future.');
      if (
        usageThreshold !== undefined &&
        (!threshold.trim() ||
          !Number.isInteger(usageThreshold) ||
          usageThreshold < 0 ||
          usageThreshold >= 100)
      ) {
        throw new Error('Enter a whole percentage from 0 to 99.');
      }
      await save({
        id,
        title: title.trim().slice(0, 240),
        dueAt,
        usageThreshold,
        timeZone,
        request,
        issue: draft?.issue,
        settings,
      });
      setFinished(true);
    } catch (cause) {
      setError(
        cause instanceof Error ? cause.message : 'Could not save the schedule.'
      );
    } finally {
      setBusy(false);
    }
  }

  async function handleRemove(entry: Entry) {
    setError('');
    setBusy(true);
    try {
      await remove(entry);
    } catch (cause) {
      setError(
        cause instanceof Error
          ? cause.message
          : 'Could not remove the schedule.'
      );
    } finally {
      setBusy(false);
    }
  }

  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !busy) close();
      }}
    >
      <DialogContent className="max-h-[90dvh] overflow-y-auto sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>
            {request && !finished ? 'Schedule workspace' : 'Schedules'}
          </DialogTitle>
          <DialogDescription>
            Usage-based starts run even when Vibe is closed. Keep Vibe open in
            this browser for reminders and time-only starts.
          </DialogDescription>
        </DialogHeader>
        {!finished && (
          <form
            onSubmit={(event) => void handleSave(event)}
            className="grid gap-base"
          >
            {request ? (
              <div className="min-w-0">
                <div className="break-words font-medium">{title}</div>
                <div className="break-words text-low">{settings}</div>
                <div className="text-low">
                  Starts the first agent turn when due. Your current draft stays
                  available.
                </div>
              </div>
            ) : (
              <label className="grid gap-1">
                Reminder title
                <input
                  className={fieldClass}
                  required
                  maxLength={240}
                  value={title}
                  onChange={(event) => setTitle(event.target.value)}
                />
              </label>
            )}
            {codexModel && (
              <label className="grid gap-1">
                Service tier
                <select
                  className={fieldClass}
                  value={tier}
                  onChange={(event) => setTier(event.target.value)}
                >
                  <option value="standard">Standard</option>
                  <option value="fast">Fast</option>
                </select>
              </label>
            )}
            {canUseThreshold && (
              <label className="flex items-center gap-half">
                <input
                  type="checkbox"
                  checked={usageTrigger}
                  onChange={(event) => setWaitForUsage(event.target.checked)}
                />
                Wait for available Codex usage
              </label>
            )}
            {usageTrigger && (
              <label className="grid gap-1">
                Remaining usage above (%)
                <input
                  className={fieldClass}
                  type="number"
                  min="0"
                  max="99"
                  step="1"
                  required
                  value={threshold}
                  onChange={(event) => setThreshold(event.target.value)}
                />
                <span className="text-low">
                  Both limits must qualify when Codex reports a short window and
                  a weekly limit. The local Vibe service stores the prompt and
                  settings until launch. Cancel here before clearing browser
                  data.
                </span>
              </label>
            )}
            <label className="grid gap-1">
              {usageTrigger ? 'Earliest start (optional)' : 'Date and time'}
              <input
                className={fieldClass}
                type="datetime-local"
                step="1"
                required={!usageTrigger}
                value={when}
                onChange={(event) => setWhen(event.target.value)}
              />
            </label>
            <label className="grid gap-1">
              Time zone
              <select
                className={fieldClass}
                value={timeZone}
                onChange={(event) => setTimeZone(event.target.value)}
              >
                <option value="America/New_York">Eastern Time (EST/EDT)</option>
                <option value="Etc/GMT+5">EST (UTC−05:00 year-round)</option>
                <option value="UTC">UTC</option>
                {!['America/New_York', 'Etc/GMT+5', 'UTC'].includes(
                  localZone
                ) && (
                  <option value={localZone}>Browser time ({localZone})</option>
                )}
              </select>
            </label>
            <div className="flex flex-wrap items-center justify-end gap-base">
              {permission === 'default' && (
                <Button
                  type="button"
                  variant="outline"
                  onClick={() => {
                    void requestBrowserNotificationPermission()
                      .then(setPermission)
                      .catch(() =>
                        setPermission(browserNotificationPermission())
                      );
                  }}
                >
                  Enable desktop alerts
                </Button>
              )}
              <Button type="submit" disabled={busy}>
                {request ? 'Schedule start' : 'Save reminder'}
              </Button>
            </div>
          </form>
        )}
        {finished && (
          <p role="status" className="text-success">
            {awaitingConfirmation
              ? 'Saved locally. Waiting for background confirmation.'
              : 'Schedule saved.'}
          </p>
        )}
        {(error || storageError) && (
          <p role="alert" className="text-error">
            {error || storageError}
          </p>
        )}
        {entries.length > 0 && (
          <ul
            className="divide-y rounded border px-base"
            aria-label="Saved schedules"
          >
            {entries.map((entry) => (
              <li key={entry.id} className="grid gap-half py-base">
                <div className="min-w-0 break-words font-medium">
                  {entry.title}
                </div>
                {entry.dueAt > 0 && (
                  <div className="text-low">
                    {entry.usageThreshold != null ? 'Eligible from ' : ''}
                    {formatScheduleTime(entry)} · {entry.timeZone}
                  </div>
                )}
                {entry.usageThreshold != null && (
                  <div className="text-low">
                    Above {entry.usageThreshold}% remaining in CodexUsage
                  </div>
                )}
                <div>
                  {statusLabels[entry.status]} ·{' '}
                  {entry.background && entry.status !== 'syncing'
                    ? 'Background'
                    : 'This browser'}
                </div>
                {entry.status === 'syncing' && (
                  <div className="text-low">
                    Keep Vibe open until confirmed. Do not submit a second
                    schedule.
                  </div>
                )}
                {entry.settings && (
                  <div className="break-words text-low">{entry.settings}</div>
                )}
                {(entry.status === 'review' ||
                  entry.status === 'dispatching') && (
                  <div className="text-low">
                    Check Workspaces before scheduling this start again.
                  </div>
                )}
                <div className="flex flex-wrap gap-half">
                  {(entry.workspaceId || entry.issue) && (
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      onClick={() => openTarget(entry)}
                    >
                      {entry.workspaceId ? 'Open workspace' : 'Open issue'}
                    </Button>
                  )}
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={
                      busy ||
                      (entry.background && entry.status === 'dispatching') ||
                      (!entry.background && entry.status === 'syncing')
                    }
                    onClick={() => void handleRemove(entry)}
                  >
                    {entry.status === 'pending' || entry.status === 'syncing'
                      ? 'Cancel schedule'
                      : 'Dismiss'}
                  </Button>
                </div>
              </li>
            ))}
          </ul>
        )}
      </DialogContent>
    </Dialog>
  );
}
