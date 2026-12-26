import { forwardRef, type ReactNode } from "react";

export const state = {
  workspaceId: "a" as string | null,
  workspace: { id: "a" } as { id: string } | undefined,
  loading: false,
  createIssue: false,
  createWorkspace: false,
  calls: [] as string[],
  fail: false,
  pause: undefined as Promise<void> | undefined,
  navigations: [] as string[][],
};
export const workspacesApi = {
  markSeen: async (id: string) => {
    state.calls.push(id);
    await state.pause;
    if (state.fail) throw new Error("offline");
  },
};
export const workspaceSummaryKeys = { all: ["workspace-summaries"] };
export const useTranslation = () => ({ t: (key: string) => key });
const navigation = {
  goToProject() {},
  goToProjectIssueWorkspace: (...args: string[]) =>
    state.navigations.push(args),
};
export const useAppNavigation = () => navigation;
export const useProjectContext = () => ({
  projectId: "p",
  getIssue: () => null,
  issuesById: new Map(),
  isLoading: false,
});
export const useUserContext = () => ({ workspaces: [] });
export const useWorkspaceContext = () => ({
  activeWorkspaces: [],
  archivedWorkspaces: [],
});
export const useCurrentKanbanRouteState = () => ({
  projectId: "p",
  isCreateMode: state.createIssue,
  workspaceId: state.workspaceId,
  issueId: state.workspaceId ? "issue" : null,
  draftId: "draft",
  isWorkspaceCreateMode: state.createWorkspace,
});
export const useWorkspaceRecord = () => ({
  data: state.workspace,
  isLoading: state.loading,
});
export const useWorkspaceSessions = () => ({
  sessions: [],
  selectedSessionId: "session",
});
export const useKanbanIssueComposer = () => (state.createIssue ? {} : null);
export const buildKanbanIssueComposerKey = () => "key";
export const closeKanbanIssueComposer = () => {};
export const createWorkspaceWithSession = (workspace: unknown) => workspace;
export const usePinConversationToBottomOnChatBoxResize = () => {};
const Wrapper = ({ children }: { children?: ReactNode }) => <>{children}</>;
const Empty = forwardRef(() => null);
export {
  Wrapper as ExecutionProcessesProvider,
  Wrapper as ApprovalFeedbackProvider,
  Wrapper as EntriesProvider,
  Wrapper as MessageEditProvider,
  Wrapper as CreateModeProvider,
  Wrapper as RetryUiProvider,
  Empty as SessionChatBoxContainer,
  Empty as CreateChatBoxContainer,
  Empty as KanbanIssuePanelContainer,
  Empty as ConversationList,
  Empty as ArrowDownIcon,
  Empty as ArrowsOutIcon,
  Empty as XIcon,
};

export const useDiffStats = () => ({ files_changed: 0, lines_added: 0, lines_removed: 0 });
export const forwardWheelToScroller = () => {};
export const ContextBarContainer = () => null;
export const useIsMobile = () => false;

export const WorkspacesMain = ({ conversationContent, chatBoxContent }: { conversationContent?: ReactNode; chatBoxContent?: ReactNode }) => <>{conversationContent}{chatBoxContent}</>;
