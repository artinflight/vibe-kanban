import { useCallback, useEffect, useMemo, useRef } from 'react';
import {
  useQuery,
  useQueryClient,
  keepPreviousData,
} from '@tanstack/react-query';
import { useJsonPatchWsStream } from '@/shared/hooks/useJsonPatchWsStream';
import { workspaceSummaryKeys } from '@/shared/hooks/workspaceSummaryKeys';
import { makeLocalApiRequest } from '@/shared/lib/localApiTransport';
import {
  useDotNotifications,
  useDotWorkspaceNotifications,
  useDotManagedWorkspaces,
} from '@/shared/hooks/useDotNotifications';
import {
  workspaceDotNotification,
  workspaceDotManaged,
  type DotNotification,
} from '@/shared/lib/dotWorkspaceActivity';
import { useHostId } from '@/shared/providers/HostIdProvider';
import type {
  WorkspaceWithStatus,
  WorkspaceSummary,
  WorkspaceSummaryResponse,
  ApiResponse,
} from 'shared/types';

import {
  readWorkspaceQueue,
  isWorkspaceQueued,
  showInQueued,
  visibleSummary,
} from './workspaceQueue';

type SidebarSummary = WorkspaceSummary & {
  isQueued?: boolean;
  wakeQuiet?: boolean;
  wakeIntervention?: boolean;
};

// UI-specific workspace type for sidebar display
export interface SidebarWorkspace {
  id: string;
  name: string;
  branch: string;
  createdAt: string;
  updatedAt: string;
  description: string;
  filesChanged?: number;
  linesAdded?: number;
  linesRemoved?: number;
  isRunning?: boolean;
  isQueued?: boolean;
  wakeQuiet?: boolean;
  wakeIntervention?: boolean;
  isPinned?: boolean;
  isArchived?: boolean;
  hasPendingApproval?: boolean;
  hasRunningDevServer?: boolean;
  hasUnseenActivity?: boolean;
  dotUnreadCount?: number;
  dotManaged?: boolean;
  dotNeedsAttentionCount?: number;
  activeSubagentCount?: number;
  unresolvedSubagentCount?: number;
  latestSessionId?: string;
  latestProcessCompletedAt?: string;
  latestProcessStatus?: 'running' | 'completed' | 'failed' | 'killed';
  prStatus?: 'open' | 'merged' | 'closed' | 'unknown';
  prNumber?: number;
  prUrl?: string;
}

// Keep the old export name for backwards compatibility
export type Workspace = SidebarWorkspace;

export interface UseWorkspacesResult {
  workspaces: SidebarWorkspace[];
  archivedWorkspaces: SidebarWorkspace[];
  isLoading: boolean;
  isConnected: boolean;
  error: string | null;
}

// State shape from the WebSocket stream
type WorkspacesState = {
  workspaces: Record<string, WorkspaceWithStatus>;
};

// Transform WorkspaceWithStatus to SidebarWorkspace, optionally merging summary data
function toSidebarWorkspace(
  ws: WorkspaceWithStatus,
  summary?: SidebarSummary,
  dot?: DotNotification,
  dotManaged = false
): SidebarWorkspace {
  const latestProcessStatus = summary?.latest_process_status ?? undefined;
  const isRunning =
    latestProcessStatus !== undefined
      ? latestProcessStatus === 'running'
      : ws.is_running;

  return {
    isQueued: showInQueued(summary, ws.is_running, dot),
    wakeQuiet: summary?.wakeQuiet,
    wakeIntervention: summary?.wakeIntervention,
    id: ws.id,
    name: ws.name ?? ws.branch, // Use name if available, fallback to branch
    branch: ws.branch,
    createdAt: ws.created_at,
    updatedAt: ws.updated_at,
    description: '',
    // Use real stats from summary if available
    filesChanged: summary?.files_changed ?? undefined,
    linesAdded: summary?.lines_added ?? undefined,
    linesRemoved: summary?.lines_removed ?? undefined,
    // Real data from stream
    isRunning,
    isPinned: ws.pinned,
    isArchived: ws.archived,
    // Additional data from summary
    hasPendingApproval: summary?.has_pending_approval,
    hasRunningDevServer: summary?.has_running_dev_server,
    hasUnseenActivity: summary?.has_unseen_turns,
    dotUnreadCount: dot?.unread_count ?? 0,
    dotManaged,
    dotNeedsAttentionCount: dot?.needs_attention_count ?? 0,
    activeSubagentCount: summary?.active_subagent_count ?? 0,
    unresolvedSubagentCount: summary?.unresolved_subagent_count ?? 0,
    latestSessionId: summary?.latest_session_id ?? undefined,
    latestProcessCompletedAt: summary?.latest_process_completed_at ?? undefined,
    latestProcessStatus,
    prStatus: summary?.pr_status ?? undefined,
    prNumber:
      summary?.pr_number != null ? Number(summary.pr_number) : undefined,
    prUrl: summary?.pr_url ?? undefined,
  };
}

export const workspaceKeys = {
  all: ['workspaces'] as const,
};

// workspaceSummaryKeys is imported from @/shared/hooks/workspaceSummaryKeys

const ACTIVE_WORKSPACE_SUMMARY_REFRESH_MS = 3000;

// Fetch workspace summaries from the API by archived status
async function fetchWorkspaceSummariesByArchived(
  archived: boolean,
  hostId: string | null
): Promise<Map<string, SidebarSummary>> {
  try {
    const basePath = hostId ? `/api/host/${hostId}` : '/api';
    const [queue, response] = await Promise.all([
      hostId ? new Map() : readWorkspaceQueue(),
      makeLocalApiRequest(`${basePath}/workspaces/summaries`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ archived }),
      }),
    ]);

    if (!response.ok) {
      console.warn('Failed to fetch workspace summaries:', response.status);
      return new Map();
    }

    const data: ApiResponse<WorkspaceSummaryResponse> = await response.json();
    if (!data.success || !data.data?.summaries) {
      return new Map();
    }

    const map = new Map<string, SidebarSummary>();
    for (const summary of data.data.summaries) {
      map.set(summary.workspace_id, {
        ...visibleSummary(summary, queue),
        isQueued: !archived && isWorkspaceQueued(summary, queue),
      });
    }
    return map;
  } catch (err) {
    console.warn('Error fetching workspace summaries:', err);
    return new Map();
  }
}

export function useWorkspaces(): UseWorkspacesResult {
  const hostId = useHostId();
  const dotNotifications = useDotNotifications();
  const dotWorkspaceNotifications = useDotWorkspaceNotifications();
  const dotManagedWorkspaces = useDotManagedWorkspaces();
  const managedByWorkspace = useMemo(
    () => new Map(dotManagedWorkspaces.map((m) => [m.workspace_id, m])),
    [dotManagedWorkspaces]
  );
  const dotByWorkspace = useMemo(
    () => new Map(dotWorkspaceNotifications.map((n) => [n.workspace_id, n])),
    [dotWorkspaceNotifications]
  );
  const dotByIssue = useMemo(
    () => new Map(dotNotifications.map((n) => [n.issue_id, n])),
    [dotNotifications]
  );
  const queryClient = useQueryClient();

  // Two separate WebSocket connections: one for active, one for archived
  // No limit param - we fetch all and slice on frontend so backfill works when archiving
  const apiBasePath = hostId ? `/api/host/${hostId}` : '/api';
  const activeEndpoint = `${apiBasePath}/workspaces/streams/ws?archived=false`;
  const archivedEndpoint = `${apiBasePath}/workspaces/streams/ws?archived=true`;

  const initialData = useCallback(
    (): WorkspacesState => ({ workspaces: {} }),
    []
  );

  const {
    data: activeData,
    isConnected: activeIsConnected,
    isInitialized: activeIsInitialized,
    error: activeError,
  } = useJsonPatchWsStream<WorkspacesState>(activeEndpoint, true, initialData);

  const {
    data: archivedData,
    isInitialized: archivedIsInitialized,
    error: archivedError,
  } = useJsonPatchWsStream<WorkspacesState>(
    archivedEndpoint,
    true,
    initialData
  );

  // Wait for both streams to be initialized before fetching summaries
  // Fetch summaries for active workspaces
  const { data: activeSummaries = new Map<string, SidebarSummary>() } =
    useQuery({
      queryKey: workspaceSummaryKeys.byArchived(false, hostId),
      queryFn: () => fetchWorkspaceSummariesByArchived(false, hostId),
      enabled: activeIsInitialized,
      staleTime: 0,
      refetchInterval: ACTIVE_WORKSPACE_SUMMARY_REFRESH_MS,
      refetchIntervalInBackground: false,
      refetchOnWindowFocus: true,
      refetchOnMount: true,
      placeholderData: keepPreviousData,
    });

  // Fetch summaries for archived workspaces
  const { data: archivedSummaries = new Map<string, SidebarSummary>() } =
    useQuery({
      queryKey: workspaceSummaryKeys.byArchived(true, hostId),
      queryFn: () => fetchWorkspaceSummariesByArchived(true, hostId),
      enabled: archivedIsInitialized,
      staleTime: 60000,
      refetchInterval: false,
      refetchOnWindowFocus: true,
      refetchOnMount: false,
      placeholderData: keepPreviousData,
    });

  const activeRefreshTimeoutRef = useRef<number | null>(null);
  const archivedRefreshTimeoutRef = useRef<number | null>(null);
  const didSeeActiveSnapshotRef = useRef(false);
  const didSeeArchivedSnapshotRef = useRef(false);

  useEffect(() => {
    if (!activeIsInitialized || !activeData) {
      return;
    }

    if (!didSeeActiveSnapshotRef.current) {
      didSeeActiveSnapshotRef.current = true;
      return;
    }

    if (activeRefreshTimeoutRef.current !== null) {
      window.clearTimeout(activeRefreshTimeoutRef.current);
    }

    activeRefreshTimeoutRef.current = window.setTimeout(() => {
      activeRefreshTimeoutRef.current = null;
      void queryClient.invalidateQueries({
        queryKey: workspaceSummaryKeys.byArchived(false, hostId),
      });
    }, 250);

    return () => {
      if (activeRefreshTimeoutRef.current !== null) {
        window.clearTimeout(activeRefreshTimeoutRef.current);
        activeRefreshTimeoutRef.current = null;
      }
    };
  }, [activeData, activeIsInitialized, hostId, queryClient]);

  useEffect(() => {
    if (!archivedIsInitialized || !archivedData) {
      return;
    }

    if (!didSeeArchivedSnapshotRef.current) {
      didSeeArchivedSnapshotRef.current = true;
      return;
    }

    if (archivedRefreshTimeoutRef.current !== null) {
      window.clearTimeout(archivedRefreshTimeoutRef.current);
    }

    archivedRefreshTimeoutRef.current = window.setTimeout(() => {
      archivedRefreshTimeoutRef.current = null;
      void queryClient.invalidateQueries({
        queryKey: workspaceSummaryKeys.byArchived(true, hostId),
      });
    }, 250);

    return () => {
      if (archivedRefreshTimeoutRef.current !== null) {
        window.clearTimeout(archivedRefreshTimeoutRef.current);
        archivedRefreshTimeoutRef.current = null;
      }
    };
  }, [archivedData, archivedIsInitialized, hostId, queryClient]);

  const workspaces = useMemo(() => {
    if (!activeData?.workspaces) return [];
    return Object.values(activeData.workspaces)
      .sort((a, b) => {
        // First sort by pinned (pinned first)
        if (a.pinned !== b.pinned) {
          return a.pinned ? -1 : 1;
        }
        // Then by created_at (newest first)
        return (
          new Date(b.created_at).getTime() - new Date(a.created_at).getTime()
        );
      })
      .map((ws) =>
        toSidebarWorkspace(
          ws,
          activeSummaries.get(ws.id),
          workspaceDotNotification(
            ws.task_id,
            ws.task_id ? dotByIssue.get(ws.task_id) : undefined,
            dotByWorkspace.get(ws.id)
          ),
          workspaceDotManaged(ws.id, ws.task_id, managedByWorkspace.get(ws.id))
        )
      );
  }, [
    activeData,
    activeSummaries,
    dotByIssue,
    dotByWorkspace,
    managedByWorkspace,
  ]);

  const archivedWorkspaces = useMemo(() => {
    if (!archivedData?.workspaces) return [];
    return Object.values(archivedData.workspaces)
      .sort((a, b) => {
        // First sort by pinned (pinned first)
        if (a.pinned !== b.pinned) {
          return a.pinned ? -1 : 1;
        }
        // Then by created_at (newest first)
        return (
          new Date(b.created_at).getTime() - new Date(a.created_at).getTime()
        );
      })
      .map((ws) =>
        toSidebarWorkspace(
          ws,
          archivedSummaries.get(ws.id),
          workspaceDotNotification(
            ws.task_id,
            ws.task_id ? dotByIssue.get(ws.task_id) : undefined,
            dotByWorkspace.get(ws.id)
          ),
          workspaceDotManaged(ws.id, ws.task_id, managedByWorkspace.get(ws.id))
        )
      );
  }, [
    archivedData,
    archivedSummaries,
    dotByIssue,
    dotByWorkspace,
    managedByWorkspace,
  ]);

  // The primary workspace list must not be blocked by archived workspace
  // initialization. Archived snapshots can be slow under load and are not
  // required to render active workspaces.
  const isLoading = !activeIsInitialized;

  // Keep active workspace connectivity independent from the optional archived
  // stream so a slow archive query does not blank the main workspace list.
  const isConnected = activeIsConnected;

  // Only surface archived stream errors after the active list has initialized.
  const error = activeError || (activeIsInitialized ? archivedError : null);

  return {
    workspaces,
    archivedWorkspaces,
    isLoading,
    isConnected,
    error,
  };
}
