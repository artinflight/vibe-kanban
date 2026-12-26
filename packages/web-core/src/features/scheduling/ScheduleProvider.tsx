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
  ['due', 'started', 'review', 'dispatching'].includes(entry.status);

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
  const pendingUsageSchedule = browserEntries.some(
    (entry) => entry.status === 'pending' && entry.usageThreshold != null
  );
  const usage = useQuery({
    queryKey: ['browser-schedule-usage'],
    queryFn: readBrowserUsage,
    enabled:
      isLoaded &&
      (pendingUsageSchedule ||
        dialog?.request?.executor_config.executor === 'CODEX'),
    retry: false,
    refetchInterval: pendingUsageSchedule ? 10_000 : false,
    refetchIntervalInBackground: true,
  });
  const observation = usage.data?.observation;

  useEffect(() => {
    if (!isLoaded) return;
    const refresh = () => {
      try {
        setBrowserEntries(
          [
            ...readBrowserSchedule(storageKey),
            ...readBrowserSchedule(quotaStorageKey),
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
    if (!isLoaded || !navigator.locks) return;
    let stopped = false;
    const tick = async () => {
      if (stopped || runningRef.current) return;
      runningRef.current = true;
      try {
        while (!stopped) {
          const entry =
            (await claimBrowserSchedule(storageKey, navigator.onLine)) ??
            (await claimBrowserSchedule(
              quotaStorageKey,
              navigator.onLine,
              observation
            ));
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
            entry.usageThreshold == null ? storageKey : quotaStorageKey,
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

    if (!browserEntries.some((entry) => entry.status === 'pending')) return;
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
  }, [
    browserEntries,
    isLoaded,
    storageKey,
    quotaStorageKey,
    queryClient,
    notify,
    observation,
  ]);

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
          storageError={browserError}
          save={save}
          remove={(entry) =>
            removeBrowserSchedule(
              entry.usageThreshold == null ? storageKey : quotaStorageKey,
              entry.id,
              entry.status === 'pending'
            )
          }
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
