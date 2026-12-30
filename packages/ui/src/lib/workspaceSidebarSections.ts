export interface SidebarActivity {
  isRunning?: boolean;
  isQueued?: boolean;
  hasPendingApproval?: boolean;
  hasUnseenActivity?: boolean;
  dotUnreadCount?: number;
  dotNeedsAttentionCount?: number;
  activeSubagentCount?: number;
  unresolvedSubagentCount?: number;
  readLater?: boolean;
}

export const hasUnreadSidebarActivity = (workspace: SidebarActivity) =>
  !!workspace.hasUnseenActivity || (workspace.dotUnreadCount ?? 0) > 0;

export function workspaceSidebarSections<T extends SidebarActivity>(rows: T[]) {
  const collection = rows.filter((ws) => !ws.isQueued);
  const isActive = (ws: T) =>
    !!ws.isRunning ||
    (ws.activeSubagentCount ?? 0) + (ws.unresolvedSubagentCount ?? 0) > 0;
  const isDeferred = (ws: T) => !!ws.readLater;
  const needsAttention = (ws: T) =>
    (ws.dotNeedsAttentionCount ?? 0) > 0 ||
    ws.hasPendingApproval ||
    (!isActive(ws) && hasUnreadSidebarActivity(ws));
  return {
    queuedWorkspaces: rows.filter((ws) => ws.isQueued),
    raisedHandWorkspaces: collection.filter(
      (ws) => !isDeferred(ws) && needsAttention(ws)
    ),
    // Activity takes precedence over placement; keep the bookmark on the row.
    readLaterWorkspaces: collection.filter(
      (ws) => isDeferred(ws) && !isActive(ws)
    ),
    runningWorkspaces: collection.filter(isActive),
    idleWorkspaces: collection.filter(
      (ws) => !isDeferred(ws) && !isActive(ws) && !needsAttention(ws)
    ),
  };
}
