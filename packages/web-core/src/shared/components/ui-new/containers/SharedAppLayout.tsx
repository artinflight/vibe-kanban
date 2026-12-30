import { useTaskScheduling } from '@/features/scheduling/ScheduleProvider';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useQueries, useQuery, useQueryClient } from '@tanstack/react-query';
import type { DropResult } from '@hello-pangea/dnd';
import { Outlet, useNavigate, useParams } from '@tanstack/react-router';
import { siDiscord, siGithub } from 'simple-icons';
import {
  PlusIcon,
  LayoutIcon,
  KanbanIcon,
  ArchiveIcon,
  CalendarBlankIcon,
} from '@phosphor-icons/react';
import { SyncErrorProvider } from '@/shared/providers/SyncErrorProvider';
import { useIsMobile } from '@/shared/hooks/useIsMobile';
import { useMobileViewport } from '@/shared/hooks/useMobileViewport';
import { useDotProjectNotifications } from '@/shared/hooks/useDotNotifications';
import { useMobileSheet } from '@/shared/hooks/useMobileSheet';
import { useUiPreferencesStore } from '@/shared/stores/useUiPreferencesStore';
import { cn } from '@/shared/lib/utils';
import { isTauriMac } from '@/shared/lib/platform';

import { NavbarContainer } from './NavbarContainer';
import {
  AppBar,
  type AppBarHostStatus,
  type AppBarProject,
  type AppBarProjectUpdate,
} from '@vibe/ui/components/AppBar';
import { MobileDrawer } from '@vibe/ui/components/MobileDrawer';
import { AppBarUserPopoverContainer } from './AppBarUserPopoverContainer';
import { useUserOrganizations } from '@/shared/hooks/useUserOrganizations';
import { useOrganizationStore } from '@/shared/stores/useOrganizationStore';
import { useAuth } from '@/shared/hooks/auth/useAuth';
import { useUserContext } from '@/shared/hooks/useUserContext';
import { useDiscordOnlineCount } from '@/shared/hooks/useDiscordOnlineCount';
import { useGitHubStars } from '@/shared/hooks/useGitHubStars';
import { useUserSystem } from '@/shared/hooks/useUserSystem';
import { useAppUpdateStore } from '@/shared/stores/useAppUpdateStore';
import { useAppNavigation } from '@/shared/hooks/useAppNavigation';
import { useCurrentAppDestination } from '@/shared/hooks/useCurrentAppDestination';
import {
  getDestinationHostId,
  getProjectDestination,
  isLocalWorkspacesDestination,
} from '@/shared/lib/routes/appNavigation';
import {
  CreateRemoteProjectDialog,
  type CreateRemoteProjectResult,
} from '@/shared/dialogs/org/CreateRemoteProjectDialog';
import { OAuthDialog } from '@/shared/dialogs/global/OAuthDialog';
import { SettingsDialog } from '@/shared/dialogs/settings/SettingsDialog';
import { CommandBarDialog } from '@/shared/dialogs/command-bar/CommandBarDialog';
import { ArchivedProjectsDialog } from '@/shared/dialogs/kanban/ArchivedProjectsDialog';
import { useCommandBarShortcut } from '@/shared/hooks/useCommandBarShortcut';
import { useWorkspaceSidebarPreviewController } from '@/shared/hooks/useWorkspaceSidebarPreviewController';
import { useShape } from '@/shared/integrations/electric/hooks';
import { sortProjectsByOrder } from '@/shared/lib/projectOrder';
import { PROJECT_MUTATION, PROJECTS_SHAPE } from 'shared/remote-types';
import { AppBarNotificationBellContainer } from '@/pages/workspaces/AppBarNotificationBellContainer';
import { WorkspacesSidebarContainer } from '@/pages/workspaces/WorkspacesSidebarContainer';
import { WorkspacesSidebarReopenTag } from '@vibe/ui/components/WorkspacesSidebar';
import { useRemoteCloudHostsAppBarModel } from '@/shared/hooks/useRemoteCloudHosts';
import { projectsApi, workspacesApi } from '@/shared/lib/api';
import { getLocalProjectColor } from '@vibe/ui/lib/projectAppearance';

import {
  readWorkspaceQueue,
  visibleSummary,
} from '@/shared/hooks/workspaceQueue';

function workspaceNeedsReview(workspace: {
  has_pending_approval?: boolean;
  has_unseen_turns?: boolean;
  latest_process_status?: string | null;
}): boolean {
  if (
    workspace.latest_process_status === 'failed' ||
    workspace.latest_process_status === 'killed'
  ) {
    return false;
  }

  if (workspace.has_pending_approval) {
    return true;
  }

  return (
    workspace.has_unseen_turns === true &&
    workspace.latest_process_status !== 'running'
  );
}

export function SharedAppLayout() {
  const scheduler = useTaskScheduling();
  const appNavigation = useAppNavigation();
  const currentDestination = useCurrentAppDestination();
  const isMobile = useIsMobile();
  const mobileShellRef = useRef<HTMLDivElement>(null);
  const [mobileNavigationSlot, setMobileNavigationSlot] =
    useState<HTMLDivElement | null>(null);
  useMobileViewport(mobileShellRef, isMobile);
  const mobileFontScale = useUiPreferencesStore((s) => s.mobileFontScale);
  const isLeftSidebarVisible = useUiPreferencesStore(
    (s) => s.isLeftSidebarVisible
  );
  const showLeftColumnLinks = false;
  const { isSignedIn } = useAuth();
  const { workspaces: userWorkspaces } = useUserContext();
  const { appVersion, loginStatus } = useUserSystem();
  const updateVersion = useAppUpdateStore((s) => s.updateVersion);
  const restartForUpdate = useAppUpdateStore((s) => s.restart);
  const { data: onlineCount } = useDiscordOnlineCount();
  const { data: starCount } = useGitHubStars();
  const projectSheet = useMobileSheet('projects');
  const [isAppBarHovered, setIsAppBarHovered] = useState(false);
  const { hosts: remoteCloudHosts } = useRemoteCloudHostsAppBarModel();
  const { hostId: routeHostId } = useParams({ strict: false });
  const isLocalAuthBypassed =
    loginStatus?.status === 'loggedin' && !loginStatus.profile;
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  // Register CMD+K shortcut globally for all routes under SharedAppLayout
  useCommandBarShortcut(() => CommandBarDialog.show());

  // Apply mobile font scale CSS variable
  useEffect(() => {
    if (!isMobile) {
      document.documentElement.style.removeProperty('--mobile-font-scale');
      return;
    }
    const scaleMap = { default: '1', small: '0.9', smaller: '0.8' } as const;
    document.documentElement.style.setProperty(
      '--mobile-font-scale',
      scaleMap[mobileFontScale]
    );
    return () => {
      document.documentElement.style.removeProperty('--mobile-font-scale');
    };
  }, [isMobile, mobileFontScale]);

  // AppBar state - organizations and projects
  const { data: orgsData } = useUserOrganizations();
  const organizations = useMemo(
    () => orgsData?.organizations ?? [],
    [orgsData?.organizations]
  );

  const selectedOrgId = useOrganizationStore((s) => s.selectedOrgId);
  const setSelectedOrgId = useOrganizationStore((s) => s.setSelectedOrgId);
  const localProjectOrder = useUiPreferencesStore((s) => s.localProjectOrder);
  const setLocalProjectOrder = useUiPreferencesStore(
    (s) => s.setLocalProjectOrder
  );
  const prevOrgIdRef = useRef<string | null>(null);

  // Auto-select first org if none selected or selection is invalid
  useEffect(() => {
    if (organizations.length === 0) return;

    const hasValidSelection = selectedOrgId
      ? organizations.some((org) => org.id === selectedOrgId)
      : false;

    if (!selectedOrgId || !hasValidSelection) {
      const firstNonPersonal = organizations.find((org) => !org.is_personal);
      setSelectedOrgId((firstNonPersonal ?? organizations[0]).id);
    }
  }, [organizations, selectedOrgId, setSelectedOrgId]);

  const { data: localProjects = [], isLoading: isLocalProjectsLoading } =
    useQuery({
      queryKey: ['local-projects'],
      queryFn: () => projectsApi.list(),
      enabled: isLocalAuthBypassed,
      staleTime: 60_000,
    });
  const projectParams = useMemo(
    () => ({ organization_id: selectedOrgId || '' }),
    [selectedOrgId]
  );
  const {
    data: orgProjects = [],
    isLoading,
    update: updateProject,
    updateMany: updateManyProjects,
  } = useShape(PROJECTS_SHAPE, projectParams, {
    enabled: !isLocalAuthBypassed && isSignedIn && !!selectedOrgId,
    mutation: PROJECT_MUTATION,
  });
  const sortedProjects = useMemo(
    () => sortProjectsByOrder(orgProjects),
    [orgProjects]
  );
  const localProjectCustomizations = useUiPreferencesStore(
    (s) => s.localProjectCustomizations
  );
  const localAppBarProjects = useMemo<AppBarProject[]>(() => {
    const orderIndex = new Map(
      localProjectOrder.map((projectId, index) => [projectId, index])
    );

    return localProjects
      .map((project) => {
        const customization = localProjectCustomizations[project.id];
        return {
          id: project.id,
          name: project.name,
          color: customization?.color ?? getLocalProjectColor(project.id),
          abbreviation: customization?.abbreviation,
          archived: project.archived,
        };
      })
      .sort((a, b) => {
        const aIndex = orderIndex.get(a.id);
        const bIndex = orderIndex.get(b.id);

        if (aIndex !== undefined && bIndex !== undefined) {
          return aIndex - bIndex;
        }
        if (aIndex !== undefined) {
          return -1;
        }
        if (bIndex !== undefined) {
          return 1;
        }
        return 0;
      });
  }, [localProjectCustomizations, localProjectOrder, localProjects]);
  const {
    data: activeWorkspaceSummaries = [],
    isLoading: isActiveWorkspaceSummariesLoading,
  } = useQuery({
    queryKey: ['workspace-summaries', 'active'],
    queryFn: async () => {
      const [summaries, queue] = await Promise.all([
        workspacesApi.listSummaries(false),
        readWorkspaceQueue(),
      ]);
      return summaries.map((summary) => visibleSummary(summary, queue));
    },
    staleTime: 1000,
    refetchInterval: 15000,
  });
  const localProjectWorkspaceQueries = useQueries({
    queries: localProjects.map((project) => ({
      queryKey: ['project-workspaces', project.id],
      queryFn: () => projectsApi.listWorkspaces(project.id),
      enabled: isLocalAuthBypassed,
      staleTime: 1000,
      refetchInterval: 15000,
    })),
  });
  const needsReviewWorkspaceIds = useMemo(
    () =>
      new Set(
        activeWorkspaceSummaries
          .filter((summary) => workspaceNeedsReview(summary))
          .map((summary) => summary.workspace_id)
      ),
    [activeWorkspaceSummaries]
  );
  const needsReviewProjectIds = useMemo(() => {
    const projectIds = new Set<string>();

    if (isLocalAuthBypassed) {
      for (const query of localProjectWorkspaceQueries) {
        for (const workspace of query.data ?? []) {
          if (
            workspace.local_workspace_id &&
            needsReviewWorkspaceIds.has(workspace.local_workspace_id)
          ) {
            projectIds.add(workspace.project_id);
          }
        }
      }

      return projectIds;
    }

    for (const workspace of userWorkspaces) {
      if (
        workspace.local_workspace_id &&
        needsReviewWorkspaceIds.has(workspace.local_workspace_id)
      ) {
        projectIds.add(workspace.project_id);
      }
    }

    return projectIds;
  }, [
    isLocalAuthBypassed,
    localProjectWorkspaceQueries,
    needsReviewWorkspaceIds,
    userWorkspaces,
  ]);
  const dotProjectNotifications = useDotProjectNotifications();
  const allAppBarProjects = useMemo(
    () =>
      (isLocalAuthBypassed ? localAppBarProjects : sortedProjects).map(
        (project) => ({
          ...project,
          abbreviation: localProjectCustomizations[project.id]?.abbreviation,
          color: localProjectCustomizations[project.id]?.color ?? project.color,
          hasNeedsReview: needsReviewProjectIds.has(project.id),
          dotUnreadCount:
            dotProjectNotifications.find(
              (item) => item.project_id === project.id
            )?.unread_count ?? 0,
          dotNeedsAttentionCount:
            dotProjectNotifications.find(
              (item) => item.project_id === project.id
            )?.needs_attention_count ?? 0,
        })
      ),
    [
      isLocalAuthBypassed,
      localAppBarProjects,
      localProjectCustomizations,
      needsReviewProjectIds,
      dotProjectNotifications,
      sortedProjects,
    ]
  );
  const archivedProjects = useMemo(
    () =>
      allAppBarProjects.filter(
        (project) => 'archived' in project && project.archived
      ),
    [allAppBarProjects]
  );
  const isProjectsLoading = isLocalAuthBypassed
    ? isLocalProjectsLoading ||
      isActiveWorkspaceSummariesLoading ||
      localProjectWorkspaceQueries.some((query) => query.isLoading)
    : isLoading || isActiveWorkspaceSummariesLoading;
  const appBarProjects = useMemo(
    () =>
      allAppBarProjects.filter(
        (project) => !('archived' in project) || !project.archived
      ),
    [allAppBarProjects]
  );
  // Only keep a separate order while a drag is being persisted. Mirroring
  // useQueries-derived arrays through an effect can loop during chat updates.
  const [optimisticProjects, setOptimisticProjects] = useState<
    AppBarProject[] | null
  >(null);
  const orderedProjects = optimisticProjects ?? appBarProjects;
  const [isSavingProjectOrder, setIsSavingProjectOrder] = useState(false);

  // Navigate to the first ordered project when org changes
  useEffect(() => {
    if (isLocalAuthBypassed) {
      return;
    }

    if (
      prevOrgIdRef.current !== null &&
      prevOrgIdRef.current !== selectedOrgId &&
      selectedOrgId &&
      !isLoading
    ) {
      if (sortedProjects.length > 0) {
        appNavigation.goToProject(sortedProjects[0].id);
      } else {
        appNavigation.goToWorkspaces();
      }
      prevOrgIdRef.current = selectedOrgId;
    } else if (prevOrgIdRef.current === null && selectedOrgId) {
      prevOrgIdRef.current = selectedOrgId;
    }
  }, [
    appNavigation,
    isLoading,
    isLocalAuthBypassed,
    selectedOrgId,
    sortedProjects,
  ]);

  // Navigation state for AppBar active indicators
  const projectDestination = useMemo(
    () => getProjectDestination(currentDestination),
    [currentDestination]
  );
  const isWorkspacesActive = isLocalWorkspacesDestination(currentDestination);
  const isExportActive = currentDestination?.kind === 'export';
  const isWorkspaceSidebarPreviewEnabled =
    !isMobile && isWorkspacesActive && !isLeftSidebarVisible;
  const routeProjectId = projectDestination?.projectId ?? null;
  const selectedProjectId = useUiPreferencesStore((s) => s.selectedProjectId);
  const activeProjectId = useMemo(() => {
    if (!isLocalAuthBypassed) {
      return routeProjectId;
    }

    if (
      routeProjectId &&
      allAppBarProjects.some((project) => project.id === routeProjectId)
    ) {
      return routeProjectId;
    }

    return selectedProjectId;
  }, [
    allAppBarProjects,
    isLocalAuthBypassed,
    routeProjectId,
    selectedProjectId,
  ]);
  const activeHostId =
    getDestinationHostId(currentDestination) ?? routeHostId ?? null;
  const sidebarPreview = useWorkspaceSidebarPreviewController({
    enabled: isWorkspaceSidebarPreviewEnabled,
    isAppBarHovered,
  });

  // Persist last selected project to scratch store
  const setSelectedProjectId = useUiPreferencesStore(
    (s) => s.setSelectedProjectId
  );
  const setLocalProjectCustomization = useUiPreferencesStore(
    (s) => s.setLocalProjectCustomization
  );
  useEffect(() => {
    if (activeProjectId) {
      setSelectedProjectId(activeProjectId);
    }
  }, [activeProjectId, setSelectedProjectId]);

  const handleWorkspacesClick = useCallback(() => {
    void navigate({ to: '/workspaces' });
  }, [navigate]);

  const handleExportClick = useCallback(() => {
    appNavigation.goToExport();
  }, [appNavigation]);

  const handleProjectClick = useCallback(
    (projectId: string) => {
      setSelectedProjectId(projectId);
      appNavigation.goToProject(projectId);
    },
    [appNavigation, setSelectedProjectId]
  );

  const handleProjectUpdate = useCallback(
    async (projectId: string, updates: AppBarProjectUpdate) => {
      const abbreviation = updates.abbreviation.trim().slice(0, 3);
      const color = updates.color;

      if (isLocalAuthBypassed) {
        await projectsApi.update(projectId, { name: updates.name });
        setLocalProjectCustomization(projectId, { abbreviation, color });
        await queryClient.invalidateQueries({ queryKey: ['local-projects'] });
        await queryClient.invalidateQueries({
          queryKey: ['local-project', projectId],
        });
        return;
      }

      const result = updateProject(projectId, {
        name: updates.name,
        color,
      });
      await result.persisted;
      setLocalProjectCustomization(projectId, { abbreviation, color });
    },
    [
      isLocalAuthBypassed,
      queryClient,
      setLocalProjectCustomization,
      updateProject,
    ]
  );

  const handleProjectsDragEnd = useCallback(
    async ({ source, destination }: DropResult) => {
      if (isSavingProjectOrder) {
        return;
      }
      if (!destination || source.index === destination.index) {
        return;
      }

      const previousOrder = orderedProjects;
      const reordered = [...orderedProjects];
      const [moved] = reordered.splice(source.index, 1);

      if (!moved) {
        return;
      }

      reordered.splice(destination.index, 0, moved);
      setOptimisticProjects(reordered);

      if (isLocalAuthBypassed) {
        setLocalProjectOrder(reordered.map((project) => project.id));
        setOptimisticProjects(null);
        return;
      }

      setIsSavingProjectOrder(true);

      try {
        if (isLocalAuthBypassed) {
          setLocalProjectOrder(reordered.map((project) => project.id));
        } else {
          await updateManyProjects(
            reordered.map((project, index) => ({
              id: project.id,
              changes: { sort_order: index },
            }))
          ).persisted;
        }
      } catch (error) {
        console.error('Failed to reorder projects:', error);
        setOptimisticProjects(previousOrder);
      } finally {
        setIsSavingProjectOrder(false);
        setOptimisticProjects(null);
      }
    },
    [
      isLocalAuthBypassed,
      isSavingProjectOrder,
      orderedProjects,
      setLocalProjectOrder,
      updateManyProjects,
    ]
  );

  const handleCreateProject = useCallback(async () => {
    if (isLocalAuthBypassed) {
      appNavigation.goToWorkspacesCreate();
      return;
    }

    if (!selectedOrgId) return;

    try {
      const result: CreateRemoteProjectResult =
        await CreateRemoteProjectDialog.show({ organizationId: selectedOrgId });

      if (result.action === 'created' && result.project) {
        appNavigation.goToProject(result.project.id);
      }
    } catch {
      // Dialog cancelled
    }
  }, [appNavigation, isLocalAuthBypassed, selectedOrgId]);

  const handleRestoreArchivedProject = useCallback(
    async (projectId: string) => {
      if (!isLocalAuthBypassed) {
        appNavigation.goToProject(projectId);
        return;
      }

      await projectsApi.update(projectId, { archived: false });
      await queryClient.invalidateQueries({ queryKey: ['local-projects'] });
      await queryClient.invalidateQueries({
        queryKey: ['local-project', projectId],
      });
      appNavigation.goToProject(projectId);
    },
    [appNavigation, isLocalAuthBypassed, queryClient]
  );

  const handleOpenArchivedProjects = useCallback(() => {
    void ArchivedProjectsDialog.show({
      projects: archivedProjects,
      onResumeProject: handleRestoreArchivedProject,
    });
  }, [archivedProjects, handleRestoreArchivedProject]);

  const handleSignIn = useCallback(async () => {
    try {
      await OAuthDialog.show({});
    } catch {
      // Dialog cancelled
    }
  }, []);

  const openRelaySettings = useCallback((hostId?: string) => {
    void SettingsDialog.show({
      initialSection: 'relay',
      ...(hostId ? { initialState: { hostId } } : {}),
    });
  }, []);

  const handleHostClick = useCallback(
    (hostId: string, status: AppBarHostStatus) => {
      if (status === 'offline') {
        return;
      }

      void navigate({
        to: '/hosts/$hostId/workspaces',
        params: { hostId },
      });
    },
    [navigate]
  );

  const handlePairHostClick = useCallback(() => {
    openRelaySettings();
  }, [openRelaySettings]);

  return (
    <SyncErrorProvider>
      <div
        ref={mobileShellRef}
        className={cn(
          'bg-primary',
          isMobile
            ? 'mobile-app-shell flex fixed inset-x-0 top-0 h-dvh'
            : 'grid grid-cols-[auto_1fr] grid-rows-[auto_minmax(0,1fr)] h-screen'
        )}
      >
        {!isMobile && (
          <>
            {/* Desktop corner spacer. */}
            <div
              data-tauri-drag-region
              className="bg-secondary"
              style={isTauriMac() ? { minWidth: 56 } : undefined}
            />
            {/* Desktop navbar. */}
            <NavbarContainer
              onOrgSelect={setSelectedOrgId}
              onOpenDrawer={projectSheet.show}
            />
            {/* Desktop AppBar sidebar. */}
            <AppBar
              projects={orderedProjects}
              hosts={remoteCloudHosts}
              activeHostId={activeHostId}
              onCreateProject={handleCreateProject}
              onOpenArchivedProjects={handleOpenArchivedProjects}
              hasArchivedProjects={archivedProjects.length > 0}
              onExportClick={handleExportClick}
              onWorkspacesClick={handleWorkspacesClick}
              showRemoteSection={showLeftColumnLinks}
              showExportButton={showLeftColumnLinks}
              showProfileButton={showLeftColumnLinks}
              showSocialLinks={showLeftColumnLinks}
              onHostClick={handleHostClick}
              onPairHostClick={handlePairHostClick}
              onProjectClick={handleProjectClick}
              onProjectsDragEnd={handleProjectsDragEnd}
              onProjectUpdate={handleProjectUpdate}
              isSavingProjectOrder={isSavingProjectOrder}
              isWorkspacesActive={isWorkspacesActive}
              isExportActive={isExportActive}
              activeProjectId={activeProjectId}
              isSignedIn={isSignedIn}
              isLoadingProjects={isProjectsLoading}
              onSignIn={handleSignIn}
              onHoverStart={() => setIsAppBarHovered(true)}
              onHoverEnd={() => setIsAppBarHovered(false)}
              notificationBell={
                (scheduler || isSignedIn) && (
                  <>
                    {scheduler && (
                      <button
                        type="button"
                        className="relative flex h-9 w-9 items-center justify-center rounded text-low hover:bg-secondary hover:text-high"
                        aria-label={
                          scheduler.attentionCount
                            ? `Schedules, ${scheduler.attentionCount} to review`
                            : 'Schedules'
                        }
                        title="Schedules"
                        onClick={() => scheduler.open()}
                      >
                        <CalendarBlankIcon size={20} />
                        {scheduler.attentionCount > 0 && (
                          <span className="absolute right-1 top-1 size-2 rounded-full bg-brand" />
                        )}
                      </button>
                    )}
                    {isSignedIn && <AppBarNotificationBellContainer />}
                  </>
                )
              }
              userPopover={
                <AppBarUserPopoverContainer
                  organizations={organizations}
                  selectedOrgId={selectedOrgId ?? ''}
                  onOrgSelect={setSelectedOrgId}
                />
              }
              starCount={starCount}
              onlineCount={onlineCount}
              appVersion={appVersion}
              updateVersion={updateVersion}
              onUpdateClick={restartForUpdate ?? undefined}
              githubIconPath={siGithub.path}
              discordIconPath={siDiscord.path}
            />
            {/* Desktop content. */}
            <div className="relative min-h-0 overflow-hidden">
              {isWorkspaceSidebarPreviewEnabled && (
                <div className="absolute inset-y-0 left-0 z-20 flex items-center">
                  <WorkspacesSidebarReopenTag
                    active={sidebarPreview.isPreviewOpen}
                    onHoverStart={sidebarPreview.handleHandleHoverStart}
                    onHoverEnd={sidebarPreview.handleHandleHoverEnd}
                    ariaLabel="Workspaces"
                  />
                </div>
              )}

              {isWorkspaceSidebarPreviewEnabled && (
                <div
                  className={cn(
                    'absolute left-0 top-0 z-30 h-full w-[300px] transition-transform duration-150 ease-out',
                    sidebarPreview.isPreviewOpen
                      ? 'translate-x-0 pointer-events-auto'
                      : '-translate-x-full pointer-events-none'
                  )}
                  onMouseEnter={sidebarPreview.handlePreviewHoverStart}
                  onMouseLeave={sidebarPreview.handlePreviewHoverEnd}
                >
                  <div className="h-full w-full overflow-hidden border-r border-border bg-secondary shadow-lg">
                    <WorkspacesSidebarContainer />
                  </div>
                </div>
              )}

              <Outlet />
            </div>
          </>
        )}

        {isMobile && (
          <div className="flex flex-col flex-1 min-w-0 overflow-hidden">
            <NavbarContainer
              mobileMode={isMobile}
              mobileNavigationSlot={mobileNavigationSlot}
              mobileProjectTitle={
                orderedProjects.find((p) => p.id === routeProjectId)?.name
              }
              onOrgSelect={setSelectedOrgId}
              onOpenDrawer={projectSheet.show}
            />
            <div className="flex-1 min-h-0 overflow-hidden">
              <Outlet />
            </div>
            <div
              id="mobile-navigation"
              ref={setMobileNavigationSlot}
              className="shrink-0"
            />
          </div>
        )}

        {/* Mobile project navigation drawer */}
        <MobileDrawer
          open={projectSheet.isOpen && isMobile}
          onClose={projectSheet.close}
          contentClassName="flex flex-col overflow-hidden"
        >
          <div className="flex min-h-0 flex-1 flex-col">
            {/* Workspaces link */}
            <button
              type="button"
              onClick={() => {
                projectSheet.run(() => {
                  useUiPreferencesStore
                    .getState()
                    .setMobileActiveTab('workspaces');
                  void navigate({ to: '/workspaces' });
                });
              }}
              className="flex items-center gap-2 px-4 py-3 text-sm text-normal hover:bg-secondary cursor-pointer"
            >
              <LayoutIcon className="h-4 w-4" />
              Workspaces
            </button>

            {scheduler && (
              <button
                type="button"
                className="flex items-center gap-2 px-4 py-3 text-sm text-normal hover:bg-secondary"
                onClick={() => projectSheet.run(() => scheduler.open())}
              >
                <CalendarBlankIcon className="h-4 w-4" />
                Schedules
                {scheduler.attentionCount > 0
                  ? ` (${scheduler.attentionCount})`
                  : ''}
              </button>
            )}
            {/* Divider */}
            <div className="border-t border-border mx-4" />

            {/* Project list */}
            <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain scrollbar-none p-2">
              {isSignedIn || isLocalAuthBypassed ? (
                <div className="space-y-3">
                  <div className="space-y-1">
                    {orderedProjects.map((project) => (
                      <button
                        type="button"
                        key={project.id}
                        onClick={() => {
                          projectSheet.run(() =>
                            handleProjectClick(project.id)
                          );
                        }}
                        aria-current={
                          project.id === routeProjectId ? 'page' : undefined
                        }
                        className={cn(
                          'flex items-center gap-3 w-full min-h-12 px-3 py-3 rounded-xl text-base text-left cursor-pointer',
                          'transition-colors',
                          project.id === activeProjectId
                            ? 'bg-brand/10 text-high'
                            : 'text-normal hover:bg-secondary'
                        )}
                      >
                        <span
                          className="h-2.5 w-2.5 rounded-full shrink-0"
                          style={{ backgroundColor: `hsl(${project.color})` }}
                        />
                        <span className="min-w-0 flex-1 truncate">
                          {project.name}
                        </span>
                        {project.hasNeedsReview && (
                          <span
                            className="h-2.5 w-2.5 shrink-0 rounded-full border border-secondary bg-brand"
                            aria-label={`${project.name} needs review`}
                            title="Needs review"
                          />
                        )}
                      </button>
                    ))}
                  </div>
                </div>
              ) : (
                <div className="px-4 py-6 text-center">
                  <KanbanIcon
                    className="h-8 w-8 mx-auto text-low"
                    weight="bold"
                  />
                  <p className="mt-3 text-sm font-medium text-high">
                    Kanban Boards
                  </p>
                  <p className="mt-1 text-xs text-low">
                    Sign in to organise your coding agents with kanban boards.
                  </p>
                  <div className="mt-4">
                    <button
                      type="button"
                      onClick={() => {
                        projectSheet.run(() => {
                          void handleSignIn();
                        });
                      }}
                      className="w-full px-3 py-2 rounded-md text-sm font-medium bg-brand text-on-brand hover:bg-brand-hover cursor-pointer"
                    >
                      Sign in
                    </button>
                  </div>
                </div>
              )}
            </div>

            {/* Create Project button */}
            {(isSignedIn || isLocalAuthBypassed) && (
              <div className="shrink-0 space-y-1 p-3 border-t border-border">
                {archivedProjects.length > 0 && (
                  <button
                    type="button"
                    data-testid="mobile-archived-projects"
                    onClick={() => {
                      projectSheet.run(handleOpenArchivedProjects);
                    }}
                    className="flex items-center gap-2 w-full px-3 py-2.5 rounded-md text-sm text-low hover:text-normal hover:bg-secondary cursor-pointer"
                  >
                    <ArchiveIcon className="h-4 w-4" />
                    Archived projects
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => {
                    projectSheet.run(() => {
                      void handleCreateProject();
                    });
                  }}
                  className="flex items-center gap-2 w-full px-3 py-2.5 rounded-md text-sm text-low hover:text-normal hover:bg-secondary cursor-pointer"
                >
                  <PlusIcon className="h-4 w-4" />
                  Create Project
                </button>
              </div>
            )}
          </div>
        </MobileDrawer>
      </div>
    </SyncErrorProvider>
  );
}
