import {
  useEffect,
  useRef,
  useState,
  createContext,
  useContext,
  type ReactNode,
} from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useAuth } from '@/shared/hooks/auth/useAuth';
import { useAppNavigation } from '@/shared/hooks/useAppNavigation';
import { workspacesApi } from '@/shared/lib/api';
import { dispatchWorkspaceLinkRefresh } from '@/shared/lib/workspaceLinkRefresh';
import { workspaceSummaryKeys } from '@/shared/hooks/workspaceSummaryKeys';
import {
  claimBrowserSchedule,
  transferUsageSchedules,
  reconcileUsageSchedule,
  finishBrowserSchedule,
  readBrowserSchedule,
  removeBrowserSchedule,
  saveBrowserSchedule,
  subscribeBrowserSchedule,
} from './browserSchedule';
import { ScheduleDialog } from './ScheduleDialog';
import { readBrowserUsage, startScheduledWorkspace } from './scheduleApi';
import type { ScheduleDraft, ScheduleEntry, ScheduleInput } from './schedule';

const ScheduleContext = createContext<{
  open: (draft?: ScheduleDraft) => void;
  attentionCount: number;
} | null>(null);

const needsAttention = (entry: ScheduleEntry) =>
  ['due', 'started', 'review', 'dispatching', 'syncing'].includes(entry.status);

export function useTaskScheduling() {
  return useContext(ScheduleContext);
}

export function ScheduleProvider({
  children,
  notify,
}: {
  children: ReactNode;
  notify: (notice: {
    id: string;
    title: string;
    body: string;
    deeplinkPath?: string;
  }) => Promise<void>;
}) {
  const { isLoaded, userId } = useAuth();
  const storageKey = `vk.task-schedules.v1:${userId ?? 'local'}`;
  // Older open tabs process the original key as a date-only queue.
  const quotaStorageKey = `${storageKey}:quota`;
  const navigation = useAppNavigation();
  const queryClient = useQueryClient();
  const [dialog, setDialog] = useState<ScheduleDraft | null>();
  const [browserEntries, setBrowserEntries] = useState<ScheduleEntry[]>([]);
  const [browserError, setBrowserError] = useState('');
  const runningRef = useRef(false);
  const [syncError, setSyncError] = useState('');
  const hasUsageWork = browserEntries.some(
    (entry) =>
      entry.usageThreshold != null &&
      (['pending', 'syncing'].includes(entry.status) ||
        (entry.background && entry.status === 'dispatching'))
  );
  const usage = useQuery({
    queryKey: ['browser-schedule-usage'],
    queryFn: readBrowserUsage,
    enabled: isLoaded && dialog?.request?.executor_config.executor === 'CODEX',
    retry: false,
  });

  useEffect(() => {
    if (!isLoaded) return;
    const refresh = () => {
      try {
        setBrowserEntries(
          [
            ...readBrowserSchedule(storageKey),
            ...readBrowserSchedule(quotaStorageKey),
            ...readBrowserSchedule(quotaStorageKey + ':background'),
          ].sort((first, second) => first.dueAt - second.dueAt)
        );
        setBrowserError('');
      } catch {
        setBrowserEntries([]);
        setBrowserError('This browser could not read its saved schedules.');
      }
    };
    refresh();
    return subscribeBrowserSchedule(refresh);
  }, [isLoaded, storageKey, quotaStorageKey]);

  useEffect(() => {
    if (!isLoaded || !hasUsageWork || !navigator.locks) return;
    let stopped = false;
    let running = false;
    const sync = async () => {
      if (running || stopped) return;
      running = true;
      let failed = false;
      try {
        await transferUsageSchedules(quotaStorageKey);
        for (const row of readBrowserSchedule(
          quotaStorageKey + ':background'
        )) {
          if (stopped) return;
          if (!['pending', 'syncing', 'dispatching'].includes(row.status))
            continue;
          try {
            const entry = await reconcileUsageSchedule(quotaStorageKey, row.id);
            if (!entry) continue;
            void queryClient.invalidateQueries({
              queryKey: workspaceSummaryKeys.all,
            });
            void queryClient.invalidateQueries({
              queryKey: ['taskWorkspaces'],
            });
            if (entry.issue)
              dispatchWorkspaceLinkRefresh({
                projectId: entry.issue.projectId,
              });
            void notify({
              id: entry.id,
              title:
                entry.status === 'started'
                  ? 'Workspace created'
                  : 'Check scheduled workspace',
              body: entry.title,
              deeplinkPath: entry.workspaceId
                ? '/workspaces/' + entry.workspaceId
                : undefined,
            });
          } catch {
            failed = true;
          }
        }
      } catch {
        failed = true;
      } finally {
        running = false;
        if (!stopped)
          setSyncError(
            failed
              ? 'Background status unavailable. Vibe will check again.'
              : ''
          );
      }
    };
    void sync();
    const timer = window.setInterval(sync, 10_000);
    window.addEventListener('online', sync);
    return () => {
      stopped = true;
      window.clearInterval(timer);
      window.removeEventListener('online', sync);
    };
  }, [isLoaded, hasUsageWork, quotaStorageKey, queryClient, notify]);

  useEffect(() => {
    if (!isLoaded || !navigator.locks) return;
    let stopped = false;
    const tick = async () => {
      if (stopped || runningRef.current) return;
      runningRef.current = true;
      try {
        while (!stopped) {
          const entry = await claimBrowserSchedule(
            storageKey,
            navigator.onLine
          );
          if (!entry) break;
          if (entry.kind === 'reminder') {
            void notify({
              id: entry.id,
              title: 'Reminder due',
              body: entry.title,
              deeplinkPath: entry.issue
                ? `/projects/${entry.issue.projectId}/issues/${entry.issue.issueId}`
                : undefined,
            });
            continue;
          }

          let workspaceId: string | undefined;
          let started = false;
          try {
            if (entry.request) {
              const { workspace, launch } = await startScheduledWorkspace(
                entry.request,
                entry.id
              );
              workspaceId = workspace.id;
              const issue = entry.request.linked_issue;
              if (issue && !workspace.task_id) {
                await workspacesApi.linkToIssue(
                  workspace.id,
                  issue.remote_project_id,
                  issue.issue_id,
                  null
                );
              }
              started =
                (!issue ||
                  !workspace.task_id ||
                  workspace.task_id === issue.issue_id) &&
                !['failed', 'review', 'cancelled'].includes(
                  launch?.state ?? ''
                );
            }
          } catch {
            // The endpoint can fail after creating a workspace. Preserve the
            // attempted claim and never resend a request with unknown outcome.
          }

          await finishBrowserSchedule(
            storageKey,
            entry.id,
            started,
            workspaceId
          );
          void queryClient.invalidateQueries({
            queryKey: workspaceSummaryKeys.all,
          });
          void queryClient.invalidateQueries({ queryKey: ['taskWorkspaces'] });
          if (entry.issue)
            dispatchWorkspaceLinkRefresh({ projectId: entry.issue.projectId });
          void notify({
            id: entry.id,
            title: started ? 'Workspace created' : 'Check scheduled workspace',
            body: entry.title,
            deeplinkPath: workspaceId
              ? `/workspaces/${workspaceId}`
              : undefined,
          });
        }
      } catch {
        setBrowserError(
          'Vibe could not process schedules saved in this browser.'
        );
      } finally {
        runningRef.current = false;
      }
    };

    if (
      !browserEntries.some(
        (entry) => entry.status === 'pending' && entry.usageThreshold == null
      )
    )
      return;
    void tick();
    const timer = window.setInterval(tick, 1_000);
    window.addEventListener('online', tick);
    document.addEventListener('visibilitychange', tick);
    return () => {
      stopped = true;
      window.clearInterval(timer);
      window.removeEventListener('online', tick);
      document.removeEventListener('visibilitychange', tick);
    };
  }, [browserEntries, isLoaded, storageKey, queryClient, notify]);

  const save = async (input: ScheduleInput) => {
    const reading =
      input.usageThreshold == null
        ? undefined
        : (await readBrowserUsage())?.observation;
    await saveBrowserSchedule(
      input.usageThreshold == null ? storageKey : quotaStorageKey,
      input,
      reading
    );
    if (input.usageThreshold != null) {
      // The browser already owns the immutable saved request. A lost reply
      // leaves it syncing, never offer a second submission with edited settings.
      try {
        await reconcileUsageSchedule(quotaStorageKey, input.id);
      } catch {
        setSyncError(
          'Background confirmation unavailable. Vibe will check again.'
        );
      }
    }
  };

  return (
    <ScheduleContext.Provider
      value={
        isLoaded
          ? {
              open: (draft) => setDialog(draft ?? null),
              attentionCount: browserEntries.filter(needsAttention).length,
            }
          : null
      }
    >
      {children}
      {dialog !== undefined && (
        <ScheduleDialog
          draft={dialog}
          entries={browserEntries}
          usageEnabled={usage.data != null}
          storageError={browserError || (hasUsageWork ? syncError : '')}
          save={save}
          remove={async (entry) => {
            if (entry.background) {
              if (entry.status === 'pending' || entry.status === 'syncing') {
                await reconcileUsageSchedule(quotaStorageKey, entry.id, true);
              } else {
                await removeBrowserSchedule(
                  quotaStorageKey + ':background',
                  entry.id,
                  false,
                  quotaStorageKey
                );
              }
            } else {
              await removeBrowserSchedule(
                entry.usageThreshold == null ? storageKey : quotaStorageKey,
                entry.id,
                entry.status === 'pending'
              );
            }
          }}
          openTarget={(entry) => {
            setDialog(undefined);
            if (entry.workspaceId) navigation.goToWorkspace(entry.workspaceId);
            else if (entry.issue)
              navigation.goToProjectIssue(
                entry.issue.projectId,
                entry.issue.issueId
              );
          }}
          close={() => setDialog(undefined)}
        />
      )}
    </ScheduleContext.Provider>
  );
}
