interface WorkspaceActivity {
  readLater?: boolean;
  isQueued?: boolean;
  isRunning?: boolean;
  hasPendingApproval?: boolean;
  hasUnseenActivity?: boolean;
  dotUnreadCount?: number;
  dotNeedsAttentionCount?: number;
  activeSubagentCount?: number;
  unresolvedSubagentCount?: number;
}

export function paginateWorkspaceSidebar<T extends WorkspaceActivity>(
  workspaces: T[],
  limit: number,
  searching: boolean,
  accordion: boolean
): T[] {
  if (searching) return workspaces;

  // Idle history is paginated; actionable work must remain visible in its section.
  return workspaces.filter(
    (workspace, index) =>
      workspace.readLater ||
      index < limit ||
      (accordion &&
        (workspace.isQueued ||
          workspace.isRunning ||
          workspace.hasPendingApproval ||
          workspace.hasUnseenActivity ||
          (workspace.dotUnreadCount ?? 0) > 0 ||
          (workspace.dotNeedsAttentionCount ?? 0) > 0 ||
          (workspace.activeSubagentCount ?? 0) > 0 ||
          (workspace.unresolvedSubagentCount ?? 0) > 0))
  );
}
