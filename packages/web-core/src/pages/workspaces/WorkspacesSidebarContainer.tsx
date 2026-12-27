import { requestWorkspaceRead } from '@/shared/lib/workspaceReadIntent';
import { useState, useMemo, useCallback, useEffect } from 'react';
import { useQueries, useQuery, useQueryClient } from '@tanstack/react-query';
import { useParams } from '@tanstack/react-router';
import { useTranslation } from 'react-i18next';
import { useWorkspaceContext } from '@/shared/hooks/useWorkspaceContext';
import { useAppNavigation } from '@/shared/hooks/useAppNavigation';
import { useReadLater } from '@/shared/hooks/useReadLater';
import { ReadLaterButton } from '@vibe/ui/components/ReadLaterButton';
import { useDotNotifications } from '@/shared/hooks/useDotNotifications';
import { useDotProjectNotifications } from '@/shared/hooks/useDotNotifications';
import {
  projectDotNotices,
  openProjectDotChat,
} from '@/shared/lib/dotProjectNotices';
import { useUserContext } from '@/shared/hooks/useUserContext';
import { useScratch } from '@/shared/hooks/useScratch';
import { useAllOrganizationProjects } from '@/shared/hooks/useAllOrganizationProjects';
import { useUserOrganizations } from '@/shared/hooks/useUserOrganizations';
import { ScratchType, type DraftWorkspaceData } from 'shared/types';
import type { Project } from 'shared/remote-types';
import { splitMessageToTitleDescription } from '@/shared/lib/string';
import { cn } from '@/shared/lib/utils';
import { useIsMobile } from '@/shared/hooks/useIsMobile';
import {
  PERSIST_KEYS,
  usePersistedExpanded,
  useUiPreferencesStore,
  type WorkspacePrFilter,
  type WorkspaceSortBy,
  type WorkspaceSortOrder,
} from '@/shared/stores/useUiPreferencesStore';
import type { Workspace } from '@/shared/hooks/useWorkspaces';
import { CommandBarDialog } from '@/shared/dialogs/command-bar/CommandBarDialog';
import { SettingsDialog } from '@/shared/dialogs/settings/SettingsDialog';
import {
  WorkspacesSidebar,
  type WorkspacesSidebarPersistKeys,
} from '@vibe/ui/components/WorkspacesSidebar';
import {
  MultiSelectDropdown,
  type MultiSelectDropdownOption,
} from '@vibe/ui/components/MultiSelectDropdown';
import { PropertyDropdown } from '@vibe/ui/components/PropertyDropdown';
import { PrimaryButton } from '@vibe/ui/components/PrimaryButton';
import { IconButton } from '@vibe/ui/components/IconButton';
import { WorkspaceProjectFilter } from '@vibe/ui/components/WorkspaceProjectFilter';
import {
  WorkspaceProjectFilterChips,
  type WorkspaceProjectFilterChipOption,
} from '@vibe/ui/components/WorkspaceProjectFilterChips';
import {
  getLocalProjectColor,
  getProjectAbbreviation,
} from '@vibe/ui/lib/projectAppearance';
import {
  ButtonGroup,
  ButtonGroupItem,
} from '@vibe/ui/components/IconButtonGroup';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@vibe/ui/components/Dialog';
import {
  FunnelIcon,
  FolderIcon,
  GitPullRequestIcon,
  SortAscendingIcon,
  SortDescendingIcon,
  XIcon,
} from '@phosphor-icons/react';
import { useRemoteCloudHostsAppBarModel } from '@/shared/hooks/useRemoteCloudHosts';
import { useUserSystem } from '@/shared/hooks/useUserSystem';
import { workspaceSummaryKeys } from '@/shared/hooks/workspaceSummaryKeys';
import { workspaceRecordKeys } from '@/shared/hooks/useWorkspaceRecord';
import { projectsApi, workspacesApi } from '@/shared/lib/api';
import { paginateWorkspaceSidebar } from './workspaceSidebarPagination';
import { useLocalParticipants } from '@/shared/hooks/useLocalParticipants';
import {
  filterWorkspaceAssignments,
  workspaceAssigneesById,
  type WorkspaceAssignmentFilter,
  type WorkspaceAssignmentLink,
} from './workspaceAssignmentFilter';

export type WorkspaceLayoutMode = 'flat' | 'accordion';

// Fixed UUID for the universal workspace draft (same as in useCreateModeState.ts)
const DRAFT_WORKSPACE_ID = '00000000-0000-0000-0000-000000000001';

const PAGE_SIZE = 50;
const NO_PROJECT_ID = '__no_project__';
const DEFAULT_WORKSPACE_SORT = {
  sortBy: 'updated_at' as WorkspaceSortBy,
  sortOrder: 'desc' as WorkspaceSortOrder,
};

const PR_FILTER_OPTIONS: WorkspacePrFilter[] = ['all', 'has_pr', 'no_pr'];

const SORT_BY_OPTIONS: WorkspaceSortBy[] = ['updated_at', 'created_at'];

interface WorkspacesSidebarContainerProps {
  onScrollToBottom?: (behavior?: 'auto' | 'smooth') => void;
}

interface WorkspacesSortDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  sortBy: WorkspaceSortBy;
  sortOrder: WorkspaceSortOrder;
  onSortByChange: (sortBy: WorkspaceSortBy) => void;
  onSortOrderChange: (sortOrder: WorkspaceSortOrder) => void;
}

function WorkspacesSortDialog({
  open,
  onOpenChange,
  sortBy,
  sortOrder,
  onSortByChange,
  onSortOrderChange,
}: WorkspacesSortDialogProps) {
  const { t } = useTranslation('common');

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-md p-0">
        <div className="border-b border-border px-double pb-base pt-double">
          <DialogHeader className="space-y-half">
            <DialogTitle>
              {t('kanban.workspaceSidebar.sortDialogTitle')}
            </DialogTitle>
            <DialogDescription>
              {t('kanban.workspaceSidebar.sortDialogDescription')}
            </DialogDescription>
          </DialogHeader>
        </div>

        <div className="px-double py-double">
          <div className="flex flex-col gap-base">
            <div className="flex items-center justify-between gap-base">
              <span className="text-sm text-low">
                {t('kanban.workspaceSidebar.sortByLabel')}
              </span>
              <PropertyDropdown
                value={sortBy}
                options={SORT_BY_OPTIONS.map((option) => ({
                  value: option,
                  label:
                    option === 'updated_at'
                      ? t('kanban.workspaceSidebar.sortUpdatedAt')
                      : t('kanban.workspaceSidebar.sortCreatedAt'),
                }))}
                onChange={onSortByChange}
              />
            </div>
            <div className="flex items-center justify-between gap-base">
              <span className="text-sm text-low">
                {t('kanban.workspaceSidebar.sortOrderLabel')}
              </span>
              <ButtonGroup>
                <ButtonGroupItem
                  active={sortOrder === 'desc'}
                  onClick={() => onSortOrderChange('desc')}
                >
                  {t('kanban.sortDescending')}
                </ButtonGroupItem>
                <ButtonGroupItem
                  active={sortOrder === 'asc'}
                  onClick={() => onSortOrderChange('asc')}
                >
                  {t('kanban.sortAscending')}
                </ButtonGroupItem>
              </ButtonGroup>
            </div>
          </div>
        </div>
      </DialogContent>
    </Dialog>
  );
}

interface WorkspacesFilterDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  projectOptions: MultiSelectDropdownOption<string>[];
  projectIds: string[];
  prFilter: WorkspacePrFilter;
  hasActiveFilters: boolean;
  onProjectFilterChange: (projectIds: string[]) => void;
  onPrFilterChange: (prFilter: WorkspacePrFilter) => void;
  onClearFilters: () => void;
}

function WorkspacesFilterDialog({
  open,
  onOpenChange,
  projectOptions,
  projectIds,
  prFilter,
  hasActiveFilters,
  onProjectFilterChange,
  onPrFilterChange,
  onClearFilters,
}: WorkspacesFilterDialogProps) {
  const { t } = useTranslation('common');

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-md p-0">
        <div className="border-b border-border px-double pb-base pt-double">
          <DialogHeader className="space-y-half">
            <DialogTitle>
              {t('kanban.workspaceSidebar.filterDialogTitle')}
            </DialogTitle>
            <DialogDescription>
              {t('kanban.workspaceSidebar.filterDialogDescription')}
            </DialogDescription>
          </DialogHeader>
        </div>

        <div className="px-double py-double">
          <div className="flex flex-col items-start gap-base">
            <MultiSelectDropdown
              values={projectIds}
              options={projectOptions}
              onChange={onProjectFilterChange}
              icon={FolderIcon}
              label={t('kanban.workspaceSidebar.projectFilterLabel')}
            />
            <PropertyDropdown
              value={prFilter}
              options={PR_FILTER_OPTIONS.map((option) => ({
                value: option,
                label:
                  option === 'all'
                    ? t('kanban.workspaceSidebar.prFilterAll')
                    : option === 'has_pr'
                      ? t('kanban.workspaceSidebar.prFilterHasPr')
                      : t('kanban.workspaceSidebar.prFilterNoPr'),
              }))}
              onChange={onPrFilterChange}
              icon={GitPullRequestIcon}
              label={t('kanban.workspaceSidebar.prFilterLabel')}
            />
            {hasActiveFilters && (
              <div className="self-end">
                <PrimaryButton
                  variant="tertiary"
                  value={t('kanban.clearFilters')}
                  actionIcon={XIcon}
                  onClick={onClearFilters}
                />
              </div>
            )}
          </div>
        </div>
      </DialogContent>
    </Dialog>
  );
}

function toTimestamp(value: string | undefined): number | null {
  if (!value) {
    return null;
  }

  const timestamp = new Date(value).getTime();
  return Number.isNaN(timestamp) ? null : timestamp;
}

function getWorkspaceSortTimestamp(
  workspace: Workspace,
  sortBy: WorkspaceSortBy
): number | null {
  if (sortBy === 'updated_at') {
    return toTimestamp(workspace.latestProcessCompletedAt);
  }

  return toTimestamp(workspace.createdAt);
}

export function WorkspacesSidebarContainer({
  onScrollToBottom = () => {},
}: WorkspacesSidebarContainerProps) {
  const {
    workspaceId: selectedWorkspaceId,
    activeWorkspaces,
    archivedWorkspaces,
    isWorkspacesListLoading,
    isCreateMode,
    selectWorkspace,
    navigateToCreate,
  } = useWorkspaceContext();

  const isMobile = useIsMobile();
  const navigation = useAppNavigation();
  const projectNotifications = useDotProjectNotifications();
  const issueNotifications = useDotNotifications();
  const {
    items: readLaterItems,
    isReadLater,
    setReadLater,
    syncError,
  } = useReadLater();
  const { hosts: remoteCloudHosts } = useRemoteCloudHostsAppBarModel();
  const {
    hostId: routeHostId,
    projectId: routeProjectId,
    issueId: routeIssueId,
    workspaceId: routeWorkspaceId,
  } = useParams({ strict: false });
  const participants = useLocalParticipants();
  const localAssignmentView = participants.isLocalOnlySession && !routeHostId;
  const [assignmentFilter, setAssignmentFilter] =
    useState<WorkspaceAssignmentFilter>(() => {
      try {
        return localStorage.getItem('vk-workspace-assignment-filter') === 'all'
          ? 'all'
          : 'mine';
      } catch {
        return 'mine';
      }
    });
  const assignmentQuery = useQuery({
    queryKey: ['local-workspace-assignments'],
    queryFn: async () => {
      const response = await fetch('/v1/fallback/workspace_assignments', {
        cache: 'no-store',
      });
      if (!response.ok) throw new Error('Unable to load workspace assignments');
      const data = (await response.json()) as {
        workspace_assignments: WorkspaceAssignmentLink[];
      };
      return data.workspace_assignments;
    },
    enabled: localAssignmentView,
    staleTime: 1000,
    refetchInterval: 3000,
  });
  const assigneesById = useMemo(
    () => workspaceAssigneesById(assignmentQuery.data ?? []),
    [assignmentQuery.data]
  );
  const assignmentUserId = localAssignmentView
    ? (participants.data?.current_user_id ?? null)
    : null;
  const assignmentActiveWorkspaces = useMemo(
    () =>
      filterWorkspaceAssignments(
        activeWorkspaces,
        assignmentFilter,
        assignmentUserId,
        assigneesById
      ),
    [activeWorkspaces, assignmentFilter, assignmentUserId, assigneesById]
  );
  const assignmentArchivedWorkspaces = useMemo(
    () =>
      filterWorkspaceAssignments(
        archivedWorkspaces,
        assignmentFilter,
        assignmentUserId,
        assigneesById
      ),
    [archivedWorkspaces, assignmentFilter, assignmentUserId, assigneesById]
  );
  const setMobileActiveTab = useUiPreferencesStore((s) => s.setMobileActiveTab);
  const [searchQuery, setSearchQuery] = useState('');
  const [showArchive, setShowArchive] = usePersistedExpanded(
    PERSIST_KEYS.workspacesSidebarArchived,
    false
  );
  const [isAccordionLayout, setAccordionLayout] = usePersistedExpanded(
    PERSIST_KEYS.workspacesSidebarAccordionLayout,
    true
  );
  const [isSortDialogOpen, setIsSortDialogOpen] = useState(false);
  const [isFilterDialogOpen, setIsFilterDialogOpen] = useState(false);
  const { t } = useTranslation('common');
  const sortDialogTitle = t('kanban.workspaceSidebar.sortButtonTitle');
  const filterDialogTitle = t('kanban.workspaceSidebar.filterButtonTitle');

  const layoutMode: WorkspaceLayoutMode = isAccordionLayout
    ? 'accordion'
    : 'flat';
  const toggleLayoutMode = () => setAccordionLayout(!isAccordionLayout);

  const localProjectCustomizations = useUiPreferencesStore(
    (s) => s.localProjectCustomizations
  );

  // Workspace sidebar filters + sort
  const workspaceFilters = useUiPreferencesStore((s) => s.workspaceFilters);
  const setWorkspaceProjectFilter = useUiPreferencesStore(
    (s) => s.setWorkspaceProjectFilter
  );
  const setWorkspacePrFilter = useUiPreferencesStore(
    (s) => s.setWorkspacePrFilter
  );
  const clearWorkspaceFilters = useUiPreferencesStore(
    (s) => s.clearWorkspaceFilters
  );
  const workspaceSort = useUiPreferencesStore((s) => s.workspaceSort);
  const setWorkspaceSortBy = useUiPreferencesStore((s) => s.setWorkspaceSortBy);
  const setWorkspaceSortOrder = useUiPreferencesStore(
    (s) => s.setWorkspaceSortOrder
  );

  // Project data for the filter. Local-only sessions use the fallback project
  // API; signed-in sessions continue to use the remote organization data.
  const { workspaces: remoteWorkspaces } = useUserContext();
  const { loginStatus } = useUserSystem();
  const isLocalAuthBypassed =
    loginStatus?.status === 'loggedin' && !loginStatus.profile;
  const { data: allRemoteProjects } = useAllOrganizationProjects();
  const { data: orgsData } = useUserOrganizations();
  const organizations = useMemo(
    () => orgsData?.organizations ?? [],
    [orgsData?.organizations]
  );
  const { data: localProjects = [] } = useQuery({
    queryKey: ['local-projects'],
    queryFn: () => projectsApi.list(),
    enabled: isLocalAuthBypassed,
    staleTime: 60_000,
  });
  const rawProjectNotices = useMemo(
    () =>
      routeHostId
        ? []
        : projectDotNotices(projectNotifications, [
            ...localProjects,
            ...(allRemoteProjects ?? []),
          ]),
    [routeHostId, projectNotifications, localProjects, allRemoteProjects]
  );
  const projectNotices = useMemo(
    () =>
      rawProjectNotices.map((notice) => ({
        ...notice,
        readLater: isReadLater('project', notice.projectId),
      })),
    [rawProjectNotices, isReadLater]
  );
  const localProjectWorkspaceQueries = useQueries({
    queries: localProjects.map((project) => ({
      queryKey: ['project-workspaces', project.id],
      queryFn: () => projectsApi.listWorkspaces(project.id),
      enabled: isLocalAuthBypassed,
      staleTime: 1000,
      refetchInterval: 15_000,
    })),
  });

  // Map local workspace ID → remote project ID
  const remoteProjectByLocalId = useMemo(() => {
    const map = new Map<string, string>();
    for (const rw of remoteWorkspaces) {
      if (rw.local_workspace_id) {
        map.set(rw.local_workspace_id, rw.project_id);
      }
    }
    return map;
  }, [remoteWorkspaces]);

  const localProjectByLocalId = useMemo(() => {
    const map = new Map<string, string>();
    for (const query of localProjectWorkspaceQueries) {
      for (const workspace of query.data ?? []) {
        if (workspace.local_workspace_id) {
          map.set(workspace.local_workspace_id, workspace.project_id);
        }
      }
    }
    return map;
  }, [localProjectWorkspaceQueries]);

  const projectByLocalId = isLocalAuthBypassed
    ? localProjectByLocalId
    : remoteProjectByLocalId;

  const issueByWorkspaceId = useMemo(() => {
    const map = new Map<string, string>();
    for (const workspace of remoteWorkspaces) {
      if (workspace.local_workspace_id && workspace.issue_id)
        map.set(workspace.local_workspace_id, workspace.issue_id);
    }
    for (const query of localProjectWorkspaceQueries) {
      for (const workspace of query.data ?? []) {
        if (workspace.local_workspace_id && workspace.issue_id)
          map.set(workspace.local_workspace_id, workspace.issue_id);
      }
    }
    return map;
  }, [remoteWorkspaces, localProjectWorkspaceQueries]);
  // Build org name lookup
  const orgNameById = useMemo(() => {
    const map = new Map<string, string>();
    for (const org of organizations) {
      map.set(org.id, org.name);
    }
    return map;
  }, [organizations]);

  // Group projects by org, only including projects with linked workspaces
  const projectGroups = useMemo(() => {
    const linkedProjectIds = new Set(remoteProjectByLocalId.values());
    const relevant = allRemoteProjects.filter((p) =>
      linkedProjectIds.has(p.id)
    );

    const groupMap = new Map<string, Project[]>();
    for (const project of relevant) {
      const arr = groupMap.get(project.organization_id) ?? [];
      arr.push(project);
      groupMap.set(project.organization_id, arr);
    }

    return Array.from(groupMap.entries())
      .map(([orgId, projects]) => ({
        orgId,
        orgName: orgNameById.get(orgId) ?? 'Unknown',
        projects: projects.sort((a, b) => a.name.localeCompare(b.name)),
      }))
      .sort((a, b) => a.orgName.localeCompare(b.orgName));
  }, [allRemoteProjects, remoteProjectByLocalId, orgNameById]);

  // Build flat project options for MultiSelectDropdown
  const projectOptions = useMemo<WorkspaceProjectFilterChipOption[]>(() => {
    const linkedLocalProjectIds = new Set(localProjectByLocalId.values());

    return [
      {
        value: NO_PROJECT_ID,
        label: t('kanban.workspaceSidebar.noProject'),
      },
      ...(isLocalAuthBypassed
        ? localProjects
            .filter(
              (project) =>
                !project.archived && linkedLocalProjectIds.has(project.id)
            )
            .sort((a, b) => a.name.localeCompare(b.name))
            .map((project) => ({
              value: project.id,
              label: project.name,
              abbreviation: getProjectAbbreviation({
                name: project.name,
                abbreviation:
                  localProjectCustomizations[project.id]?.abbreviation,
              }),
              color:
                localProjectCustomizations[project.id]?.color ??
                getLocalProjectColor(project.id),
            }))
        : projectGroups.flatMap((g) =>
            g.projects.map((p) => ({
              value: p.id,
              label: p.name,
              abbreviation: getProjectAbbreviation({
                name: p.name,
                abbreviation: localProjectCustomizations[p.id]?.abbreviation,
              }),
              color: localProjectCustomizations[p.id]?.color ?? p.color,
              renderOption: () => (
                <div className="flex items-center gap-base">
                  <span
                    className="h-2 w-2 shrink-0 rounded-full"
                    style={{ backgroundColor: `hsl(${p.color})` }}
                  />
                  {p.name}
                </div>
              ),
            }))
          )),
    ];
  }, [
    isLocalAuthBypassed,
    localProjectByLocalId,
    localProjects,
    localProjectCustomizations,
    projectGroups,
    t,
  ]);

  const hasActiveFilters =
    workspaceFilters.projectIds.length > 0 ||
    workspaceFilters.prFilter !== 'all';
  const hasNonDefaultSort =
    workspaceSort.sortBy !== DEFAULT_WORKSPACE_SORT.sortBy ||
    workspaceSort.sortOrder !== DEFAULT_WORKSPACE_SORT.sortOrder;

  // Pagination state for infinite scroll
  const [displayLimit, setDisplayLimit] = useState(PAGE_SIZE);

  // Reset display limit when search, filter, or sort state changes
  useEffect(() => {
    setDisplayLimit(PAGE_SIZE);
  }, [
    searchQuery,
    showArchive,
    workspaceFilters,
    workspaceSort,
    assignmentFilter,
  ]);

  const searchLower = searchQuery.toLowerCase();
  const isSearching = searchQuery.length > 0;

  // Apply sidebar filters (project + PR), then search
  const filteredActiveWorkspaces = useMemo(() => {
    let result = assignmentActiveWorkspaces;

    // Project filter
    if (workspaceFilters.projectIds.length > 0) {
      const includeNoProject =
        workspaceFilters.projectIds.includes(NO_PROJECT_ID);
      const realProjectIds = workspaceFilters.projectIds.filter(
        (id) => id !== NO_PROJECT_ID
      );
      result = result.filter((ws) => {
        const projectId = projectByLocalId.get(ws.id);
        if (!projectId) return includeNoProject;
        return realProjectIds.includes(projectId);
      });
    }

    // PR filter
    if (workspaceFilters.prFilter === 'has_pr') {
      result = result.filter((ws) => !!ws.prStatus);
    } else if (workspaceFilters.prFilter === 'no_pr') {
      result = result.filter((ws) => !ws.prStatus);
    }

    // Search filter
    if (searchLower) {
      result = result.filter(
        (ws) =>
          ws.name.toLowerCase().includes(searchLower) ||
          ws.branch.toLowerCase().includes(searchLower)
      );
    }

    return result;
  }, [
    assignmentActiveWorkspaces,
    workspaceFilters,
    projectByLocalId,
    searchLower,
  ]);

  const filteredArchivedWorkspaces = useMemo(() => {
    let result = assignmentArchivedWorkspaces;

    if (workspaceFilters.projectIds.length > 0) {
      const includeNoProject =
        workspaceFilters.projectIds.includes(NO_PROJECT_ID);
      const realProjectIds = workspaceFilters.projectIds.filter(
        (id) => id !== NO_PROJECT_ID
      );
      result = result.filter((ws) => {
        const projectId = projectByLocalId.get(ws.id);
        if (!projectId) return includeNoProject;
        return realProjectIds.includes(projectId);
      });
    }

    if (workspaceFilters.prFilter === 'has_pr') {
      result = result.filter((ws) => !!ws.prStatus);
    } else if (workspaceFilters.prFilter === 'no_pr') {
      result = result.filter((ws) => !ws.prStatus);
    }

    if (searchLower) {
      result = result.filter(
        (ws) =>
          ws.name.toLowerCase().includes(searchLower) ||
          ws.branch.toLowerCase().includes(searchLower)
      );
    }

    return result;
  }, [
    assignmentArchivedWorkspaces,
    workspaceFilters,
    projectByLocalId,
    searchLower,
  ]);

  const sortWorkspaces = useCallback(
    (workspaces: Workspace[]) =>
      [...workspaces].sort((a, b) => {
        // Always keep pinned workspaces at the top.
        if (a.isPinned !== b.isPinned) {
          return a.isPinned ? -1 : 1;
        }

        const aTimestamp = getWorkspaceSortTimestamp(a, workspaceSort.sortBy);
        const bTimestamp = getWorkspaceSortTimestamp(b, workspaceSort.sortBy);

        // Workspaces without the selected timestamp are always sorted first.
        if (aTimestamp === null && bTimestamp === null) {
          return a.name.localeCompare(b.name);
        }
        if (aTimestamp === null) {
          return -1;
        }
        if (bTimestamp === null) {
          return 1;
        }

        if (aTimestamp === bTimestamp) {
          return a.name.localeCompare(b.name);
        }

        return workspaceSort.sortOrder === 'asc'
          ? aTimestamp - bTimestamp
          : bTimestamp - aTimestamp;
      }),
    [workspaceSort.sortBy, workspaceSort.sortOrder]
  );

  const sortedActiveWorkspaces = useMemo(
    () =>
      sortWorkspaces(filteredActiveWorkspaces).map((workspace) => ({
        ...workspace,
        readLater:
          isReadLater('workspace', workspace.id) ||
          isReadLater('issue', issueByWorkspaceId.get(workspace.id) ?? ''),
      })),
    [filteredActiveWorkspaces, sortWorkspaces, isReadLater, issueByWorkspaceId]
  );

  const sortedArchivedWorkspaces = useMemo(
    () => sortWorkspaces(filteredArchivedWorkspaces),
    [filteredArchivedWorkspaces, sortWorkspaces]
  );

  const laterIssues = Object.values(readLaterItems).filter(
    (item) =>
      item.kind === 'issue' &&
      isReadLater('issue', item.id) &&
      issueNotifications.some(
        (notice) => notice.issue_id === item.id && notice.unread_count > 0
      ) &&
      (!searchQuery || item.name?.toLowerCase().includes(searchLower)) &&
      (!workspaceFilters.projectIds.length ||
        workspaceFilters.projectIds.includes(item.projectId ?? ''))
  );
  const readLaterIssueRows = laterIssues.map((item) => (
    <div key={item.id} className="flex items-center px-base">
      <button
        type="button"
        className="min-h-11 min-w-0 flex-1 px-base py-half text-left text-normal hover:bg-tertiary focus-visible:ring-1 focus-visible:ring-brand"
        onClick={() => {
          navigation.goToProjectIssue(item.projectId!, item.id);
          if (isMobile) setMobileActiveTab('dot');
        }}
      >
        {item.name ?? item.id}
        <span className="block text-xs text-brand">
          {
            issueNotifications.find((notice) => notice.issue_id === item.id)
              ?.unread_count
          }{' '}
          unread
        </span>
      </button>
      <ReadLaterButton later onToggle={() => setReadLater(item, false)} />
    </div>
  ));
  // Keep every attention/running item available to the accordion sections.
  const paginatedActiveWorkspaces = useMemo(
    () =>
      paginateWorkspaceSidebar(
        sortedActiveWorkspaces,
        displayLimit,
        isSearching,
        isAccordionLayout
      ),
    [sortedActiveWorkspaces, displayLimit, isSearching, isAccordionLayout]
  );

  const paginatedArchivedWorkspaces = useMemo(
    () =>
      isSearching
        ? sortedArchivedWorkspaces
        : sortedArchivedWorkspaces.slice(0, displayLimit),
    [sortedArchivedWorkspaces, displayLimit, isSearching]
  );

  // Check if there are more workspaces to load
  const hasMoreWorkspaces = showArchive
    ? sortedArchivedWorkspaces.length > displayLimit
    : sortedActiveWorkspaces.length > displayLimit;

  // Handle scroll to load more
  const handleLoadMore = useCallback(() => {
    if (!isSearching && hasMoreWorkspaces) {
      setDisplayLimit((prev) => prev + PAGE_SIZE);
    }
  }, [isSearching, hasMoreWorkspaces]);

  // Read persisted draft for sidebar placeholder
  const { scratch: draftScratch } = useScratch(
    ScratchType.DRAFT_WORKSPACE,
    DRAFT_WORKSPACE_ID
  );

  // Extract draft title from persisted scratch
  const persistedDraftTitle = useMemo(() => {
    const scratchData: DraftWorkspaceData | undefined =
      draftScratch?.payload?.type === 'DRAFT_WORKSPACE'
        ? draftScratch.payload.data
        : undefined;

    if (!scratchData?.message?.trim()) return undefined;
    const { title } = splitMessageToTitleDescription(
      scratchData.message.trim()
    );
    return title || 'New Workspace';
  }, [draftScratch]);

  const queryClient = useQueryClient();
  async function markWorkspacesRead(ids: string[]) {
    const failed: string[] = [];
    // Bound concurrent writes and refresh the shared list once per batch.
    for (let i = 0; i < ids.length; i += 4) {
      await Promise.all(
        ids.slice(i, i + 4).map(async (id) => {
          try {
            await workspacesApi.markSeen(id);
          } catch {
            failed.push(id);
            return;
          }
          void queryClient.invalidateQueries({
            queryKey: workspaceRecordKeys.byId(id, routeHostId ?? null),
          });
        })
      );
    }
    void queryClient.invalidateQueries({ queryKey: workspaceSummaryKeys.all });
    return failed;
  }

  // Scroll to the bottom when re-selecting the same workspace.
  const handleSelectWorkspace = useCallback(
    (id: string) => {
      if (id === selectedWorkspaceId) {
        onScrollToBottom();
      } else {
        selectWorkspace(id);
      }
      if (isMobile) {
        setMobileActiveTab('chat');
      }
      requestWorkspaceRead(id);
    },
    [
      selectedWorkspaceId,
      selectWorkspace,
      onScrollToBottom,
      isMobile,
      setMobileActiveTab,
    ]
  );

  const handleAddWorkspace = useCallback(() => {
    navigateToCreate();
    if (isMobile) {
      setMobileActiveTab('chat');
    }
  }, [navigateToCreate, isMobile, setMobileActiveTab]);

  const handleOpenWorkspaceActions = useCallback((workspaceId: string) => {
    CommandBarDialog.show({
      page: 'workspaceActions',
      workspaceId,
    });
  }, []);

  const sidebarPersistKeys: WorkspacesSidebarPersistKeys = {
    raisedHand: PERSIST_KEYS.workspacesSidebarRaisedHand,
    readLater: 'workspaces-sidebar-read-later',
    notRunning: PERSIST_KEYS.workspacesSidebarNotRunning,
    running: PERSIST_KEYS.workspacesSidebarRunning,
  };

  const assignmentControls = localAssignmentView ? (
    <div className="flex flex-col gap-half">
      <ButtonGroup>
        {(['mine', 'all'] as const).map((filter) => (
          <button
            type="button"
            aria-pressed={assignmentFilter === filter}
            className={cn(
              'px-base py-half text-sm transition-colors',
              isMobile && 'min-h-12 min-w-16',
              assignmentFilter === filter
                ? 'bg-secondary text-normal'
                : 'text-low hover:text-normal'
            )}
            key={filter}
            onClick={() => {
              setAssignmentFilter(filter);
              try {
                localStorage.setItem('vk-workspace-assignment-filter', filter);
              } catch {
                /* Keep the current choice in memory. */
              }
            }}
          >
            {filter === 'mine'
              ? t('kanban.workspaceSidebar.assignmentMine')
              : t('kanban.workspaceSidebar.assignmentAll')}
          </button>
        ))}
      </ButtonGroup>
      {(assignmentQuery.isError || participants.isError) && (
        <span role="status" className="text-xs text-low">
          {t('kanban.workspaceSidebar.assignmentsUnavailable')}
        </span>
      )}
    </div>
  ) : null;

  const searchControls = (
    <>
      <div className="shrink-0">
        <div className="flex items-stretch">
          <IconButton
            icon={
              workspaceSort.sortOrder === 'asc'
                ? SortAscendingIcon
                : SortDescendingIcon
            }
            onClick={() => setIsSortDialogOpen(true)}
            aria-label={sortDialogTitle}
            title={sortDialogTitle}
            className={cn(
              isMobile ? '!h-12 !w-12 !p-0' : '!h-cta !px-half !py-0',
              hasNonDefaultSort && 'text-brand hover:text-brand'
            )}
            iconClassName="size-icon-lg"
          />
          <IconButton
            icon={FunnelIcon}
            onClick={() => setIsFilterDialogOpen(true)}
            aria-label={filterDialogTitle}
            title={filterDialogTitle}
            className={isMobile ? '!h-12 !w-12 !p-0' : '!h-cta !px-half !py-0'}
            iconClassName={cn('size-icon-lg', hasActiveFilters && 'text-brand')}
          />
        </div>
      </div>

      <WorkspacesSortDialog
        open={isSortDialogOpen}
        onOpenChange={setIsSortDialogOpen}
        sortBy={workspaceSort.sortBy}
        sortOrder={workspaceSort.sortOrder}
        onSortByChange={setWorkspaceSortBy}
        onSortOrderChange={setWorkspaceSortOrder}
      />

      <WorkspacesFilterDialog
        open={isFilterDialogOpen}
        onOpenChange={setIsFilterDialogOpen}
        projectOptions={projectOptions}
        projectIds={workspaceFilters.projectIds}
        prFilter={workspaceFilters.prFilter}
        hasActiveFilters={hasActiveFilters}
        onProjectFilterChange={setWorkspaceProjectFilter}
        onPrFilterChange={setWorkspacePrFilter}
        onClearFilters={clearWorkspaceFilters}
      />
    </>
  );

  const activeRemoteHost = useMemo(() => {
    if (remoteCloudHosts.length === 0 || !routeHostId) {
      return null;
    }

    return remoteCloudHosts.find((host) => host.id === routeHostId) ?? null;
  }, [routeHostId, remoteCloudHosts]);

  const handleOpenRemoteHostSettings = useCallback(() => {
    void SettingsDialog.show({
      initialSection: 'relay',
      ...(routeHostId ? { initialState: { hostId: routeHostId } } : {}),
    });
  }, [routeHostId]);

  return (
    <WorkspacesSidebar
      projectDotNotices={projectNotices}
      readLaterIssues={readLaterIssueRows}
      readLaterIssueCount={laterIssues.length}
      readLaterSyncError={!!syncError}
      onToggleProjectReadLater={(id) =>
        setReadLater({ kind: 'project', id }, !isReadLater('project', id))
      }
      onToggleWorkspaceReadLater={(id) => {
        const issueId = issueByWorkspaceId.get(id);
        const later =
          isReadLater('workspace', id) ||
          (!!issueId && isReadLater('issue', issueId));
        if (later && issueId)
          setReadLater({ kind: 'issue', id: issueId }, false);
        setReadLater({ kind: 'workspace', id }, !later);
      }}
      onOpenProjectChat={(projectId) => {
        if (isMobile) setMobileActiveTab('chat');
        openProjectDotChat(
          projectId,
          navigation.goToProject,
          !routeIssueId && !routeWorkspaceId ? routeProjectId : null
        );
      }}
      workspaces={paginatedActiveWorkspaces}
      activityWorkspaces={sortedActiveWorkspaces}
      totalWorkspacesCount={sortedActiveWorkspaces.length}
      archivedWorkspaces={paginatedArchivedWorkspaces}
      allArchivedWorkspaces={sortedArchivedWorkspaces}
      isLoading={
        isWorkspacesListLoading ||
        (localAssignmentView &&
          (assignmentQuery.isLoading || participants.isLoading))
      }
      selectedWorkspaceId={selectedWorkspaceId ?? null}
      onMarkRead={markWorkspacesRead}
      onSelectWorkspace={handleSelectWorkspace}
      searchQuery={searchQuery}
      onSearchChange={setSearchQuery}
      onAddWorkspace={handleAddWorkspace}
      isCreateMode={isCreateMode}
      draftTitle={persistedDraftTitle}
      onSelectCreate={navigateToCreate}
      showArchive={showArchive}
      onShowArchiveChange={setShowArchive}
      layoutMode={layoutMode}
      onToggleLayoutMode={toggleLayoutMode}
      onLoadMore={handleLoadMore}
      hasMoreWorkspaces={hasMoreWorkspaces && !isSearching}
      searchControls={searchControls}
      projectFilter={
        isMobile ? (
          <WorkspaceProjectFilter
            options={projectOptions}
            projectIds={workspaceFilters.projectIds}
            onChange={setWorkspaceProjectFilter}
          />
        ) : (
          <WorkspaceProjectFilterChips
            options={projectOptions}
            projectIds={workspaceFilters.projectIds}
            onChange={setWorkspaceProjectFilter}
          />
        )
      }
      assignmentControls={assignmentControls}
      onOpenWorkspaceActions={handleOpenWorkspaceActions}
      persistKeys={sidebarPersistKeys}
      activeRemoteHost={activeRemoteHost}
      onOpenRemoteHostSettings={handleOpenRemoteHostSettings}
    />
  );
}
