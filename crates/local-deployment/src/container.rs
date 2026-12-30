use std::{
    collections::HashMap,
    io,
    path::{Path, PathBuf},
    sync::Arc,
    time::{Duration, Instant},
};

use anyhow::anyhow;
use async_trait::async_trait;
use command_group::AsyncGroupChild;
use db::{
    DBService,
    models::{
        coding_agent_turn::CodingAgentTurn,
        execution_process::{
            ExecutionContext, ExecutionProcess, ExecutionProcessRunReason, ExecutionProcessStatus,
        },
        execution_process_repo_state::ExecutionProcessRepoState,
        repo::Repo,
        scratch::{DraftFollowUpData, Scratch, ScratchType},
        session::{Session, SessionError},
        turn_github_sync::TurnGithubSync,
        workspace::Workspace,
        workspace_repo::WorkspaceRepo,
    },
};
use executors::{
    actions::{
        Executable, ExecutorAction, ExecutorActionType,
        coding_agent_follow_up::CodingAgentFollowUpRequest,
        coding_agent_initial::CodingAgentInitialRequest,
    },
    approvals::{ExecutorApprovalService, NoopExecutorApprovalService},
    env::{ExecutionEnv, RepoContext},
    executors::{BaseCodingAgent, CancellationToken, ExecutorExitResult, ExecutorExitSignal},
    logs::{
        NormalizedEntry, NormalizedEntryError, NormalizedEntryType,
        utils::{
            EntryIndexProvider,
            patch::{ConversationPatch, extract_normalized_entry_from_patch},
        },
    },
};
use futures::{FutureExt, StreamExt, TryStreamExt, stream::select};
use git::GitService;
use serde_json::json;
use services::services::{
    analytics::AnalyticsContext,
    approvals::{Approvals, executor_approvals::ExecutorApprovalBridge},
    config::{Config, DEFAULT_COMMIT_REMINDER_PROMPT},
    container::{ContainerError, ContainerRef, ContainerService},
    diff_stream::{self, DiffStreamHandle},
    file::FileService,
    notification::NotificationService,
    queued_message::{QueuedMessage, QueuedMessageService},
    remote_client::RemoteClient,
    remote_sync, workspace_launch,
};
use tokio::{sync::RwLock, task::JoinHandle};
use tokio_util::io::ReaderStream;
use utils::{
    log_msg::LogMsg,
    msg_store::MsgStore,
    text::{git_branch_id, short_uuid, truncate_to_char_boundary},
};
use uuid::Uuid;
use workspace_manager::{RepoWorkspaceInput, WorkspaceError, WorkspaceManager};
use worktree_manager::WorktreeManager;

use crate::{command, copy};

const WORKSPACE_TOUCH_DEBOUNCE: Duration = Duration::from_mins(2);
const LIVE_EXECUTION_HISTORY_BYTES: usize = 8 * 1024 * 1024;
const LIVE_EXECUTION_CHANNEL_CAPACITY: usize = 4096;

fn process_using_path(workspace_path: &Path, proc_root: &Path) -> Option<String> {
    let workspace_path = workspace_path.canonicalize().ok()?;
    let entries = std::fs::read_dir(proc_root).ok()?;

    for entry in entries.filter_map(Result::ok) {
        if !entry
            .file_name()
            .to_string_lossy()
            .chars()
            .all(|ch| ch.is_ascii_digit())
        {
            continue;
        }
        let Ok(cwd) = std::fs::read_link(entry.path().join("cwd")) else {
            continue;
        };
        if cwd.starts_with(&workspace_path) {
            return Some(entry.file_name().to_string_lossy().to_string());
        }
    }

    None
}
const WORKSPACE_AGENT_IMAGE_SHARING_INSTRUCTIONS: &str = r#"# Vibe Kanban Workspace

## Sharing Images In Chat

When you create an image that the user should see in chat, save the file under `.vibe-attachments/` in this workspace and reference it with normal Markdown image syntax:

`![short description](.vibe-attachments/example.png)`

Create `.vibe-attachments/` if needed. Use a relative `.vibe-attachments/...` path, not an absolute filesystem path.
"#;

#[derive(Clone)]
pub struct LocalContainerService {
    db: DBService,
    child_store: Arc<RwLock<HashMap<Uuid, Arc<RwLock<AsyncGroupChild>>>>>,
    transient_unit_store: Arc<RwLock<HashMap<Uuid, String>>>,
    cancellation_tokens: Arc<RwLock<HashMap<Uuid, CancellationToken>>>,
    msg_stores: Arc<RwLock<HashMap<Uuid, Arc<MsgStore>>>>,
    /// Tracks background tasks that stream logs to the database.
    /// When stopping execution, we await these to ensure logs are fully persisted.
    db_stream_handles: Arc<RwLock<HashMap<Uuid, JoinHandle<()>>>>,
    exit_monitor_handles: Arc<RwLock<HashMap<Uuid, JoinHandle<()>>>>,
    workspace_touch_times: Arc<RwLock<HashMap<Uuid, Instant>>>,
    config: Arc<RwLock<Config>>,
    git: GitService,
    file_service: FileService,
    analytics: Option<AnalyticsContext>,
    approvals: Approvals,
    queued_message_service: QueuedMessageService,
    notification_service: NotificationService,
    remote_client: Option<RemoteClient>,
    #[cfg(test)]
    preservation_config: Option<std::path::PathBuf>,
    #[cfg(test)]
    automatic_sync_override: Option<bool>,
    #[cfg(test)]
    preservation_fixture: Option<(serde_json::Value, Arc<RwLock<Vec<String>>>)>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum QueuedFollowUpOutcome {
    NoQueuedMessage,
    Started,
    Discarded,
    FailedToStart,
}

impl QueuedFollowUpOutcome {
    fn should_finalize(self) -> bool {
        !matches!(self, Self::Started)
    }
}

impl LocalContainerService {
    #[allow(clippy::too_many_arguments)]
    pub async fn new(
        db: DBService,
        msg_stores: Arc<RwLock<HashMap<Uuid, Arc<MsgStore>>>>,
        config: Arc<RwLock<Config>>,
        git: GitService,
        file_service: FileService,
        analytics: Option<AnalyticsContext>,
        approvals: Approvals,
        queued_message_service: QueuedMessageService,
        remote_client: Option<RemoteClient>,
    ) -> Self {
        let child_store = Arc::new(RwLock::new(HashMap::new()));
        let transient_unit_store = Arc::new(RwLock::new(HashMap::new()));
        let cancellation_tokens = Arc::new(RwLock::new(HashMap::new()));
        let db_stream_handles = Arc::new(RwLock::new(HashMap::new()));
        let exit_monitor_handles = Arc::new(RwLock::new(HashMap::new()));
        let workspace_touch_times = Arc::new(RwLock::new(HashMap::new()));
        let notification_service = NotificationService::new(config.clone());

        // No startup/periodic filesystem deletion. A database row (or its absence)
        // does not establish ownership of a shared workspace after recovery.
        LocalContainerService {
            db,
            child_store,
            transient_unit_store,
            cancellation_tokens,
            msg_stores,
            db_stream_handles,
            exit_monitor_handles,
            workspace_touch_times,
            config,
            git,
            file_service,
            analytics,
            approvals,
            queued_message_service,
            notification_service,
            remote_client,
            #[cfg(test)]
            preservation_config: None,
            #[cfg(test)]
            automatic_sync_override: None,
            #[cfg(test)]
            preservation_fixture: None,
        }
    }

    fn map_workspace_manager_error(err: WorkspaceError) -> ContainerError {
        match err {
            WorkspaceError::Database(err) => ContainerError::Sqlx(err),
            WorkspaceError::Worktree(err) => ContainerError::Worktree(err),
            WorkspaceError::GitService(err) => ContainerError::GitServiceError(err),
            WorkspaceError::Io(err) => ContainerError::Io(err),
            WorkspaceError::NoRepositories => {
                ContainerError::Other(anyhow!("No repositories provided"))
            }
            WorkspaceError::Repo(err) => ContainerError::Other(anyhow!(err)),
            WorkspaceError::WorkspaceNotFound => {
                ContainerError::Other(anyhow!("Workspace not found"))
            }
            WorkspaceError::RepoAlreadyAttached => {
                ContainerError::Other(anyhow!("Repository already attached to workspace"))
            }
            WorkspaceError::BranchNotFound { repo_name, branch } => ContainerError::Other(anyhow!(
                "Branch '{}' does not exist in repository '{}'",
                branch,
                repo_name
            )),
            WorkspaceError::PartialCreation(msg) => ContainerError::Other(anyhow!(msg)),
        }
    }

    async fn workspace_repo_inputs(
        &self,
        workspace_id: Uuid,
    ) -> Result<(Vec<Repo>, Vec<RepoWorkspaceInput>), ContainerError> {
        let workspace_repos =
            WorkspaceRepo::find_by_workspace_id(&self.db.pool, workspace_id).await?;
        if workspace_repos.is_empty() {
            return Err(ContainerError::Other(anyhow!(
                "Workspace has no repositories configured"
            )));
        }

        let repositories =
            WorkspaceRepo::find_repos_for_workspace(&self.db.pool, workspace_id).await?;
        let target_branches: HashMap<_, _> = workspace_repos
            .iter()
            .map(|wr| (wr.repo_id, wr.target_branch.clone()))
            .collect();

        let workspace_inputs: Vec<RepoWorkspaceInput> = repositories
            .iter()
            .map(|repo| {
                let target_branch = target_branches.get(&repo.id).cloned().ok_or_else(|| {
                    ContainerError::Other(anyhow!(
                        "Missing target branch mapping for repo {} in workspace {}",
                        repo.id,
                        workspace_id
                    ))
                })?;
                Ok(RepoWorkspaceInput::new(repo.clone(), target_branch))
            })
            .collect::<Result<_, ContainerError>>()?;

        Ok((repositories, workspace_inputs))
    }

    async fn get_child_from_store(&self, id: &Uuid) -> Option<Arc<RwLock<AsyncGroupChild>>> {
        let map = self.child_store.read().await;
        map.get(id).cloned()
    }

    async fn add_child_to_store(&self, id: Uuid, exec: AsyncGroupChild) {
        let mut map = self.child_store.write().await;
        map.insert(id, Arc::new(RwLock::new(exec)));
    }

    async fn add_transient_unit_name(&self, id: Uuid, unit_name: String) {
        let mut map = self.transient_unit_store.write().await;
        map.insert(id, unit_name);
    }

    async fn take_transient_unit_name(&self, id: &Uuid) -> Option<String> {
        let mut map = self.transient_unit_store.write().await;
        map.remove(id)
    }

    async fn remove_child_from_store(&self, id: &Uuid) {
        let mut map = self.child_store.write().await;
        map.remove(id);
    }

    async fn add_cancellation_token(&self, id: Uuid, token: CancellationToken) {
        let mut map = self.cancellation_tokens.write().await;
        map.insert(id, token);
    }

    async fn take_cancellation_token(&self, id: &Uuid) -> Option<CancellationToken> {
        let mut map = self.cancellation_tokens.write().await;
        map.remove(id)
    }

    async fn add_db_stream_handle(&self, id: Uuid, handle: JoinHandle<()>) {
        let mut map = self.db_stream_handles.write().await;
        map.insert(id, handle);
    }

    async fn take_db_stream_handle(&self, id: &Uuid) -> Option<JoinHandle<()>> {
        let mut map = self.db_stream_handles.write().await;
        map.remove(id)
    }

    async fn add_exit_monitor_handle(&self, id: Uuid, handle: JoinHandle<()>) {
        let mut map = self.exit_monitor_handles.write().await;
        map.insert(id, handle);
    }

    async fn take_exit_monitor_handle(&self, id: &Uuid) -> Option<JoinHandle<()>> {
        let mut map = self.exit_monitor_handles.write().await;
        map.remove(id)
    }

    async fn cleanup_workspace(&self, workspace: &Workspace) -> Result<(), ContainerError> {
        let Some(container_ref) = &workspace.container_ref else {
            Workspace::mark_worktree_deleted(&self.db.pool, workspace.id).await?;
            return Ok(());
        };
        let workspace_dir = PathBuf::from(container_ref);

        let repositories =
            WorkspaceRepo::find_repos_for_workspace(&self.db.pool, workspace.id).await?;

        if repositories.is_empty() {
            tracing::warn!(
                "No repositories found for workspace {}, cleaning up workspace directory only",
                workspace.id
            );
            if workspace_dir.exists() {
                tokio::fs::remove_dir_all(&workspace_dir)
                    .await
                    .map_err(|e| {
                        tracing::error!(
                            "Failed to remove workspace directory {} for workspace {}: {}",
                            workspace_dir.display(),
                            workspace.id,
                            e
                        );
                        e
                    })?;
            }
        } else {
            WorkspaceManager::cleanup_workspace(&workspace_dir, &repositories)
                .await
                .map_err(|error| ContainerError::Other(anyhow!(error)))?;
        }

        Workspace::mark_worktree_deleted(&self.db.pool, workspace.id).await?;
        Ok(())
    }

    /// Record the current HEAD commit for each repository as the "after" state.
    /// Errors are silently ignored since this runs after the main execution completes
    /// and failure should not block process finalization.
    async fn update_after_head_commits(&self, exec_id: Uuid) {
        if let Ok(ctx) = ExecutionProcess::load_context(&self.db.pool, exec_id).await {
            let workspace_root = self.workspace_to_current_dir(&ctx.workspace);
            for repo in &ctx.repos {
                let repo_path = workspace_root.join(&repo.name);
                if let Ok(head) = self.git().get_head_info(&repo_path) {
                    let _ = ExecutionProcessRepoState::update_after_head_commit(
                        &self.db.pool,
                        exec_id,
                        repo.id,
                        &head.oid,
                    )
                    .await;
                }
            }
        }
    }

    /// Get the commit message based on the execution run reason.
    async fn get_commit_message(&self, ctx: &ExecutionContext) -> String {
        match ctx.execution_process.run_reason {
            ExecutionProcessRunReason::CodingAgent => {
                // Try to retrieve the task summary from the coding agent turn
                // otherwise fallback to default message
                match CodingAgentTurn::find_by_execution_process_id(
                    &self.db().pool,
                    ctx.execution_process.id,
                )
                .await
                {
                    Ok(Some(turn)) if turn.summary.is_some() => turn.summary.unwrap(),
                    Ok(_) => {
                        tracing::debug!(
                            "No summary found for execution process {}, using default message",
                            ctx.execution_process.id
                        );
                        format!(
                            "Commit changes from coding agent for workspace {}",
                            ctx.workspace.id
                        )
                    }
                    Err(e) => {
                        tracing::debug!(
                            "Failed to retrieve summary for execution process {}: {}",
                            ctx.execution_process.id,
                            e
                        );
                        format!(
                            "Commit changes from coding agent for workspace {}",
                            ctx.workspace.id
                        )
                    }
                }
            }
            ExecutionProcessRunReason::CleanupScript => {
                format!("Cleanup script changes for workspace {}", ctx.workspace.id)
            }
            _ => format!(
                "Changes from execution process {}",
                ctx.execution_process.id
            ),
        }
    }

    /// Check which repos have uncommitted changes. Fails if any repo is inaccessible.
    fn check_repos_for_changes(
        &self,
        workspace_root: &Path,
        repos: &[Repo],
    ) -> Result<Vec<(Repo, PathBuf)>, ContainerError> {
        let git = GitService::new();
        let mut repos_with_changes = Vec::new();

        for repo in repos {
            let worktree_path = workspace_root.join(&repo.name);

            match git.get_worktree_status(&worktree_path) {
                Ok(ws) if !ws.entries.is_empty() => {
                    repos_with_changes.push((repo.clone(), worktree_path));
                }
                Ok(_) => {
                    tracing::debug!("No changes in repo '{}'", repo.name);
                }
                Err(e) => {
                    return Err(ContainerError::Other(anyhow!(
                        "Pre-flight check failed for repo '{}': {}",
                        repo.name,
                        e
                    )));
                }
            }
        }

        Ok(repos_with_changes)
    }

    async fn has_commits_from_execution(
        &self,
        ctx: &ExecutionContext,
    ) -> Result<bool, ContainerError> {
        let workspace_root = self.workspace_to_current_dir(&ctx.workspace);

        let repo_states = ExecutionProcessRepoState::find_by_execution_process_id(
            &self.db.pool,
            ctx.execution_process.id,
        )
        .await?;

        for repo in &ctx.repos {
            let repo_path = workspace_root.join(&repo.name);
            let current_head = self.git().get_head_info(&repo_path).ok().map(|h| h.oid);

            let before_head = repo_states
                .iter()
                .find(|s| s.repo_id == repo.id)
                .and_then(|s| s.before_head_commit.clone());

            if current_head != before_head {
                return Ok(true);
            }
        }

        Ok(false)
    }

    /// Commit changes to each repo. Logs failures but continues with other repos.
    fn commit_repos(&self, repos_with_changes: Vec<(Repo, PathBuf)>, message: &str) -> bool {
        let mut any_committed = false;

        for (repo, worktree_path) in repos_with_changes {
            tracing::debug!(
                "Committing changes for repo '{}' at {:?}",
                repo.name,
                &worktree_path
            );

            match self.git().commit(&worktree_path, message) {
                Ok(true) => {
                    any_committed = true;
                    tracing::info!("Committed changes in repo '{}'", repo.name);
                }
                Ok(false) => {
                    tracing::warn!("No changes committed in repo '{}' (unexpected)", repo.name);
                }
                Err(e) => {
                    tracing::warn!("Failed to commit in repo '{}': {}", repo.name, e);
                }
            }
        }

        any_committed
    }

    // Kept outside publication inventory. Only interactive original capture may
    // follow the same logical checkout into another registered linked worktree.
    fn bind_observation_source(
        request: &mut serde_json::Value,
        workspace: &Workspace,
        repos: &[Repo],
    ) {
        request["observation_branch"] = json!(workspace.branch);
        request["observation_sources"] = json!(
            repos
                .iter()
                .map(|repo| json!({"id": repo.id, "path": &repo.path, "name": &repo.name}))
                .collect::<Vec<_>>()
        );
        if let [repo] = repos {
            request["observation_source"] = json!({"id": repo.id, "path": &repo.path});
        }
    }

    fn preservation_request(
        workspace: &Workspace,
        process: &ExecutionProcess,
        repos: &[Repo],
        writers_fenced: bool,
    ) -> serde_json::Value {
        let root = PathBuf::from(workspace.container_ref.as_deref().unwrap_or(""));
        json!({
            "workspace": workspace.id.to_string(), "turn": process.id.to_string(), "session": process.session_id.to_string(),
            "outcome": process.status, "writers_fenced": writers_fenced,
            "repositories": repos.iter().map(|repo| json!({
                "id": repo.id.to_string(), "path": root.join(&repo.name)
            })).collect::<Vec<_>>()
        })
    }

    async fn preservation_writers_fenced(&self, ctx: &ExecutionContext) -> bool {
        self.preservation_writers_fenced_excluding(ctx, None).await
    }

    async fn preservation_writers_fenced_excluding(
        &self,
        ctx: &ExecutionContext,
        own: Option<Uuid>,
    ) -> bool {
        // Check all known executions sharing these repositories, including setup/dev scripts.
        // Unknown host writers are detected by the helper's repeated snapshot checks.
        // A cutover controller must independently hold its complete writer fence.
        let Ok(running) = ExecutionProcess::find_running(&self.db.pool).await else {
            return false;
        };
        for process in running {
            if process.id == ctx.execution_process.id || Some(process.id) == own {
                continue;
            }
            let Ok(other) = ExecutionProcess::load_context(&self.db.pool, process.id).await else {
                return false;
            };
            if other
                .repos
                .iter()
                .any(|other| ctx.repos.iter().any(|repo| repo.id == other.id))
            {
                return false;
            }
        }
        true
    }

    async fn preserve_finished_turn(
        &self,
        ctx: &ExecutionContext,
        group_id: Option<u32>,
    ) -> serde_json::Value {
        if let Some(report) = self
            .workspace_observation_gate(ctx.workspace.id, ctx.execution_process.id)
            .await
        {
            let request = Self::preservation_request(
                &ctx.workspace,
                &ctx.execution_process,
                &ctx.repos,
                false,
            );
            return self.record_preservation_report(ctx, request, report).await;
        }
        let mut fenced = self.preservation_writers_fenced(ctx).await;
        // Fence residual process-group writers before reading source bytes.
        if let Some(child) = self
            .child_store
            .read()
            .await
            .get(&ctx.execution_process.id)
            .cloned()
            && command::kill_process_group(&mut *child.write().await)
                .await
                .is_err()
        {
            fenced = false;
        }
        fenced &= group_id.is_some_and(crate::turn_preservation::group_quiescent);
        self.emit_preservation_message(ctx.execution_process.id, &json!({
            "state": "pending", "workspace": ctx.workspace.id.to_string(),
            "turn": ctx.execution_process.id.to_string(), "reason": "remote preservation is in progress",
        })).await;
        let request =
            Self::preservation_request(&ctx.workspace, &ctx.execution_process, &ctx.repos, fenced);
        let report = self.invoke_preservation("end", request.clone()).await;
        self.record_preservation_report(ctx, request, report).await
    }

    async fn record_preservation_report(
        &self,
        ctx: &ExecutionContext,
        request: serde_json::Value,
        report: serde_json::Value,
    ) -> serde_json::Value {
        // Recheck before accepting a green helper receipt, including uncertainty
        // retained/created while a legacy helper was in flight.
        let report = if crate::turn_preservation::verified(&report) {
            self.workspace_observation_gate(ctx.workspace.id, ctx.execution_process.id)
                .await
                .unwrap_or(report)
        } else {
            report
        };
        let message = crate::turn_preservation::message(&report);
        // Preserve the executor outcome separately. A successful agent may still have blocked Git preservation.
        let report = match CodingAgentTurn::append_checkpoint(
            &self.db.pool,
            ctx.execution_process.id,
            &message,
        )
        .await
        {
            Ok(()) => report,
            Err(error) => {
                tracing::warn!(%error, "Could not persist checkpoint status");
                crate::turn_preservation::blocked(
                    &ctx.workspace.id.to_string(),
                    &ctx.execution_process.id.to_string(),
                    "could not persist preservation status in turn summary",
                )
            }
        };
        if !crate::turn_preservation::verified(&report)
            && !crate::turn_preservation::awaiting_policy(&report)
        {
            let mut blocked_request = request;
            blocked_request["reason"] = report["reason"].clone();
            let _ = self.invoke_preservation("block", blocked_request).await;
        }
        self.emit_preservation_message(ctx.execution_process.id, &report)
            .await;
        report
    }

    async fn emit_preservation_message(&self, execution: Uuid, report: &serde_json::Value) {
        if let Some(store) = self.msg_stores.read().await.get(&execution) {
            let entry_type =
                if report["state"] == "pending" || crate::turn_preservation::verified(report) {
                    NormalizedEntryType::SystemMessage
                } else {
                    NormalizedEntryType::ErrorMessage {
                        error_type: NormalizedEntryError::Other,
                    }
                };
            store.push_patch(ConversationPatch::add_normalized_entry(
                EntryIndexProvider::start_from(store).next(),
                NormalizedEntry {
                    timestamp: None,
                    entry_type,
                    content: crate::turn_preservation::message(report),
                    metadata: None,
                },
            ));
        }
    }

    /// Started once after startup identity/adoption, alongside existing background services.
    /// Reuses one backend poller for checkpoints and capacity-queue wakeups.
    /// No new owner turn or service is created. Restored recovery holds and all
    /// existing start/admission/preservation gates remain authoritative.
    pub fn spawn_github_sync_worker(&self, shutdown: CancellationToken) {
        let container = self.clone();
        tokio::spawn(async move {
            container
                .poll_pending_work(shutdown, Duration::from_secs(5))
                .await;
        });
    }

    async fn poll_pending_work(&self, shutdown: CancellationToken, period: Duration) {
        let mut next_reconciliation = Instant::now();
        let mut interval = tokio::time::interval(period);
        interval.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
        loop {
            tokio::select! {
                biased;
                _ = shutdown.cancelled() => break,
                _ = interval.tick() => {}
            }
            if Instant::now() >= next_reconciliation {
                next_reconciliation = Instant::now() + Duration::from_secs(60);
                if let Err(error) = services::services::pre_worker::poll(self).await {
                    tracing::warn!(%error, "Pre-worker verification unavailable; no replay");
                }
            }
            if self.automatic_sync_enabled() {
                // Keep the existing bounded checkpoint and its admission lock.
                services::services::admission::locked(self.sync_one_idle_turn()).await;
            }
            if shutdown.is_cancelled() {
                break;
            }
            // A capacity lease can expire without a local execution finishing;
            // restored work also has no old exit monitor to wake it. Retry one
            // batch through the unchanged consumer, not a direct executor call.
            let _ = self.consume_capacity_queued_follow_up().await;
        }
    }

    /// Interactive work retains the existing observation lifecycle. Missing
    /// publication approval is not a prohibition on responding to the user.
    /// Automated/checkpointed launches still require full Git readiness.
    fn observed_interactive_start(
        &self,
        workspace: Uuid,
        session: Uuid,
        action: &ExecutorAction,
    ) -> Result<bool, ContainerError> {
        let interactive = match action.typ() {
            ExecutorActionType::CodingAgentInitialRequest(_) => true,
            ExecutorActionType::CodingAgentFollowUpRequest(r) => r.capacity.is_none(),
            _ => false,
        };
        Ok(self.automatic_sync_enabled()
            && interactive
            && !services::services::provider_admission::in_dispatch()
            && !services::services::original_worker::in_dispatch()
            && !services::services::fixed_baseline::in_request()
            && services::services::storage_admission::candidate_execution_id().is_none()
            && services::services::provider_failover::reserved_execution(
                workspace, session, action,
            )?
            .is_none())
    }

    fn automatic_sync_enabled(&self) -> bool {
        #[cfg(test)]
        if let Some(enabled) = self.automatic_sync_override {
            return enabled;
        }
        services::services::admission::automatic_git_sync()
    }

    fn preservation_enabled(&self) -> bool {
        #[cfg(test)]
        if self.preservation_config.is_some() {
            return true;
        }
        crate::turn_preservation::enabled()
    }

    /// Retained uncertainty is workspace authority, independent of today's mode/policy.
    async fn workspace_observation_gate(
        &self,
        workspace: Uuid,
        execution: Uuid,
    ) -> Option<serde_json::Value> {
        match TurnGithubSync::has_unobserved(&self.db.pool, workspace).await {
            Ok(false) => None,
            _ => Some(crate::turn_preservation::blocked(
                &workspace.to_string(),
                &execution.to_string(),
                "completed-turn observation is unproven; original obligation retained; scoped reconciliation required",
            )),
        }
    }

    async fn invoke_preservation(
        &self,
        action: &str,
        request: serde_json::Value,
    ) -> serde_json::Value {
        if matches!(
            action,
            "begin" | "end" | "checkpoint" | "check" | "check-all"
        ) {
            let owners = if action == "check-all" {
                request["turns"].as_array().cloned().unwrap_or_default()
            } else {
                vec![request.clone()]
            };
            if owners.is_empty() {
                return crate::turn_preservation::blocked(
                    "unknown",
                    "unknown",
                    "missing preservation owner inventory",
                );
            }
            for owner in owners {
                let binding = owner["workspace"]
                    .as_str()
                    .and_then(|s| Uuid::parse_str(s).ok())
                    .zip(owner["turn"].as_str().and_then(|s| Uuid::parse_str(s).ok()));
                let Some((workspace, execution)) = binding else {
                    return crate::turn_preservation::blocked(
                        "unknown",
                        "unknown",
                        "invalid preservation owner binding",
                    );
                };
                if let Some(report) = self.workspace_observation_gate(workspace, execution).await {
                    return report;
                }
            }
        }
        self.invoke_preservation_helper(action, request).await
    }

    // Only scheduled begin (original capture), observation, and block bypass the
    // publication/admission gate. They cannot certify coverage or clear DB uncertainty.
    async fn invoke_preservation_helper(
        &self,
        action: &str,
        request: serde_json::Value,
    ) -> serde_json::Value {
        #[cfg(test)]
        if let Some((receipt, calls)) = &self.preservation_fixture {
            calls.write().await.push(action.to_owned());
            let mut report = receipt.clone();
            report["workspace"] = request["workspace"].clone();
            report["turn"] = request["turn"].clone();
            report["state"] = json!(match action {
                "begin" => "pending",
                "block" => "blocked",
                _ => "verified",
            });
            if action == "block" {
                report["reason"] = request["reason"].clone();
            }
            return report;
        }
        #[cfg(test)]
        if let Some(config) = &self.preservation_config {
            return crate::turn_preservation::invoke_with_config(action, request, config).await;
        }
        crate::turn_preservation::invoke(action, request).await
    }

    /// Called under admission, before exposing terminal status to resets/worker.
    /// The pre-launch pending row remains authoritative if any step cannot persist.
    async fn observe_completed_turn(&self, execution: Uuid) {
        // An observation belongs to the actual tracked completion callback,
        // never a retroactive read of today's source after restart/reset.
        if !self.child_store.read().await.contains_key(&execution) {
            return;
        }
        match TurnGithubSync::claim_observation(&self.db.pool, execution).await {
            Ok(false) => return,
            Err(error) => {
                tracing::error!(%execution, %error, "Cannot claim completion observation; pending gate retained");
                return;
            }
            Ok(true) => {}
        }
        let mut report = match ExecutionProcess::load_context(&self.db.pool, execution).await {
            Ok(ctx) => {
                let mut request = Self::preservation_request(
                    &ctx.workspace,
                    &ctx.execution_process,
                    &ctx.repos,
                    false,
                );
                Self::bind_observation_source(&mut request, &ctx.workspace, &ctx.repos);
                self.invoke_preservation("observe-finished", request).await
            }
            Err(_) => {
                json!({"version": 2, "state": "blocked", "reason": "owner context unavailable during completion; original obligation retained"})
            }
        };
        report["preservation_outcome"] = json!(if crate::turn_preservation::observed(&report) {
            "completion_captured"
        } else {
            "blocked"
        });
        report["task_success_proven"] = json!(false);
        if let Err(error) = TurnGithubSync::record_observation(
            &self.db.pool,
            execution,
            crate::turn_preservation::observed(&report),
            &report.to_string(),
        )
        .await
        {
            tracing::error!(%execution, %error, "Cannot persist completion observation; write-ahead gate retained");
        }
        self.emit_preservation_message(execution, &report).await;
    }

    async fn sync_one_idle_turn(&self) {
        let Ok(jobs) = TurnGithubSync::ready(&self.db.pool).await else {
            tracing::error!("Cannot read durable GitHub checkpoint queue");
            return;
        };
        for job in jobs {
            let Ok(ctx) =
                ExecutionProcess::load_context(&self.db.pool, job.execution_process_id).await
            else {
                let _ = job.record(&self.db.pool, "blocked", &json!({"reason": "owner context unavailable; original obligation retained"}).to_string()).await;
                continue;
            };
            // User work always has priority, including another session in this workspace.
            let Ok(running) = ExecutionProcess::find_running(&self.db.pool).await else {
                return;
            };
            let mut busy = self
                .child_store
                .read()
                .await
                .contains_key(&job.execution_process_id);
            for process in running {
                let Ok(other) = ExecutionProcess::load_context(&self.db.pool, process.id).await
                else {
                    return;
                };
                let roots = other
                    .workspace
                    .container_ref
                    .as_ref()
                    .zip(ctx.workspace.container_ref.as_ref())
                    .and_then(|(other, owner)| {
                        Path::new(other)
                            .canonicalize()
                            .ok()
                            .zip(Path::new(owner).canonicalize().ok())
                    });
                if roots.is_none_or(|(other, owner)| {
                    other.starts_with(&owner) || owner.starts_with(&other)
                }) {
                    busy = true;
                }
            }
            for session_id in self.queued_message_service.session_ids() {
                let session = match Session::find_by_id(&self.db.pool, session_id).await {
                    Ok(Some(session)) => session,
                    Ok(None) => continue, // retained private queue; no invented current owner
                    Err(_) => return,
                };
                if session.workspace_id == ctx.workspace.id {
                    busy = true;
                }
            }
            // Input is durable before waiting on this lock; shutdown cannot
            // silently discard it behind a green checkpoint.
            match QueuedMessageService::pending_incoming(&self.db.pool, ctx.workspace.id).await {
                Ok(incoming) if !incoming.is_empty() => busy = true,
                Err(_) => return,
                _ => {}
            }
            match QueuedMessageService::pending_user_queue(&self.db.pool, ctx.workspace.id).await {
                Ok(queued) if !queued.is_empty() => busy = true,
                Err(_) => return,
                _ => {}
            }
            if busy || self.workspace_has_external_processes(&ctx.workspace).await {
                let _ = job.defer(&self.db.pool).await;
                continue;
            }
            if !job
                .writer_group
                .and_then(|group| u32::try_from(group).ok())
                .is_some_and(crate::turn_preservation::group_quiescent)
            {
                if job.writer_group.is_none() {
                    let _ = job.record(&self.db.pool, "blocked", &json!({"reason": "writer group was not bound; publication requires reconciliation"}).to_string()).await;
                } else {
                    let _ = job.defer(&self.db.pool).await;
                }
                continue;
            }
            let Ok(mut request) = serde_json::from_str::<serde_json::Value>(&job.request) else {
                return;
            };
            // Bind the durable request to today's exact owner/repository paths. Missing
            // or moved worktrees stay blocked; never reconstruct a baseline after work.
            let current = Self::preservation_request(
                &ctx.workspace,
                &ctx.execution_process,
                &ctx.repos,
                true,
            );
            let report = if request["workspace"] != current["workspace"]
                || request["turn"] != current["turn"]
                || !crate::turn_preservation::same_inventory(
                    &request["repositories"],
                    &current["repositories"],
                )
                || request
                    .get("session")
                    .is_some_and(|s| s != &current["session"])
            {
                crate::turn_preservation::blocked(
                    &ctx.workspace.id.to_string(),
                    &job.execution_process_id.to_string(),
                    "owner repository binding changed",
                )
            } else {
                request["writers_fenced"] = json!(true);
                request["outcome"] = json!(ctx.execution_process.status);
                request["handoff_required"] = json!(true);
                self.invoke_preservation("checkpoint", request.clone())
                    .await
            };
            let previous = job
                .report
                .as_ref()
                .and_then(|text| serde_json::from_str::<serde_json::Value>(text).ok());
            let same_status = matches!(report["state"].as_str(), Some("blocked" | "pending"))
                && previous.as_ref().is_some_and(|old| {
                    old["state"] == report["state"] && old["reason"] == report["reason"]
                });
            let report = if same_status {
                report
            } else {
                self.record_preservation_report(&ctx, request, report).await
            };
            let state = if crate::turn_preservation::verified(&report) {
                "verified"
            } else if crate::turn_preservation::awaiting_policy(&report) {
                "waiting"
            } else {
                "blocked"
            };
            if job
                .record(&self.db.pool, state, &report.to_string())
                .await
                .is_err()
            {
                tracing::error!(execution = %job.execution_process_id, "Checkpoint receipt persistence failed; retry remains pending");
            }
            // One bounded attempt per tick. Other owners and input get the lock next.
            break;
        }
    }

    /// Spawn a background task that polls the child process for completion and
    /// cleans up the execution entry when it exits.
    fn spawn_exit_monitor(
        &self,
        exec_id: &Uuid,
        exit_signal: Option<ExecutorExitSignal>,
        group_id: Option<u32>,
        run_context: Option<crate::run_context::RunContext>,
        graphify: Option<Arc<executors::graphify::Run>>,
    ) -> JoinHandle<()> {
        let exec_id = *exec_id;
        let child_store = self.child_store.clone();
        let transient_unit_store = self.transient_unit_store.clone();
        let msg_stores = self.msg_stores.clone();
        let db = self.db.clone();
        let config = self.config.clone();
        let container = self.clone();
        let analytics = self.analytics.clone();

        let mut process_exit_rx = self.spawn_os_exit_watcher(exec_id);

        tokio::spawn(async move {
            let mut exit_signal_future = exit_signal
                .map(|rx| rx.boxed()) // wait for result
                .unwrap_or_else(|| std::future::pending().boxed()); // no signal, stall forever

            let status_result: std::io::Result<std::process::ExitStatus>;

            // Wait for process to exit, or exit signal from executor
            tokio::select! {
                // Exit signal with result.
                // Some coding agent processes do not automatically exit after processing the user request; instead the executor
                // signals when processing has finished to gracefully kill the process.
                exit_result = &mut exit_signal_future => {
                    let unit_name = {
                        let mut units = transient_unit_store.write().await;
                        units.remove(&exec_id)
                    };
                    if let Some(unit_name) = unit_name
                        && let Err(err) = command::stop_transient_unit(&unit_name).await
                    {
                        tracing::warn!("Failed to stop transient unit {unit_name}: {err}");
                    }
                    // Executor signaled completion: kill group and use the provided result
                    if let Some(child_lock) = child_store.read().await.get(&exec_id).cloned() {
                        let mut child = child_lock.write().await ;
                        if let Err(err) = command::kill_process_group(&mut child).await {
                            tracing::error!("Failed to kill process group after exit signal: {} {}", exec_id, err);
                        }
                    }

                    // Map the exit result to appropriate exit status
                    status_result = match exit_result {
                        Ok(ExecutorExitResult::Success) => Ok(success_exit_status()),
                        Ok(ExecutorExitResult::Failure) => Ok(failure_exit_status()),
                        Err(_) if crate::turn_preservation::enabled() || services::services::admission::automatic_git_sync() => Ok(failure_exit_status()),
                        Err(_) => Ok(success_exit_status()), // Legacy behavior when preservation is disabled
                    };
                }
                // Process exit
                exit_status_result = &mut process_exit_rx => {
                    status_result = exit_status_result.unwrap_or_else(|e| Err(std::io::Error::other(e)));
                }
            }

            {
                let mut units = transient_unit_store.write().await;
                units.remove(&exec_id);
            }

            let (exit_code, status) = match status_result {
                Ok(exit_status) => {
                    let code = exit_status.code().unwrap_or(-1) as i64;
                    let status = if exit_status.success() {
                        ExecutionProcessStatus::Completed
                    } else {
                        ExecutionProcessStatus::Failed
                    };
                    (Some(code), status)
                }
                Err(_) => (None, ExecutionProcessStatus::Failed),
            };

            if let Some(graph) = graphify {
                graph.finish();
            }
            // Observe before commit/cleanup/follow-up can change instruction files.
            if let Some(context) = run_context {
                let _ = tokio::task::spawn_blocking(move || context.finish()).await;
            }

            services::services::admission::run(async {
                // Durable admission, rather than the current flag, determines whether
                // this owner needs observation (also covers flags changed mid-turn).
                container.observe_completed_turn(exec_id).await;
                // Persist the reply before clients can acknowledge a settled turn.
                if let Err(e) = container.update_executor_session_summary(&exec_id).await {
                    tracing::warn!("Failed to update executor session summary: {}", e);
                }
                if !ExecutionProcess::was_stopped(&db.pool, exec_id).await
                    && let Err(e) =
                        ExecutionProcess::update_completion(&db.pool, exec_id, status, exit_code)
                            .await
                {
                    tracing::error!("Failed to update execution process completion: {}", e);
                }
            })
            .await;

            if let Ok(ctx) = ExecutionProcess::load_context(&db.pool, exec_id).await {
                // A retained scheduled owner cannot fall back to the legacy end/commit
                // hook when scheduling is disabled during its execution or rollback.
                let scheduled_sync = ctx.execution_process.run_reason
                    == ExecutionProcessRunReason::CodingAgent
                    && (container.automatic_sync_enabled()
                        || TurnGithubSync::is_scheduled(&db.pool, exec_id)
                            .await
                            .unwrap_or(true));
                let preservation = if let Some(report) = container
                    .workspace_observation_gate(ctx.workspace.id, exec_id)
                    .await
                {
                    let request = Self::preservation_request(
                        &ctx.workspace,
                        &ctx.execution_process,
                        &ctx.repos,
                        false,
                    );
                    Some(
                        container
                            .record_preservation_report(&ctx, request, report)
                            .await,
                    )
                } else if scheduled_sync {
                    Some(crate::turn_preservation::blocked(
                        &ctx.workspace.id.to_string(),
                        &ctx.execution_process.id.to_string(),
                        "GitHub checkpoint queued for the next safe idle boundary",
                    ))
                } else if container.preservation_enabled()
                    && matches!(
                        ctx.execution_process.run_reason,
                        ExecutionProcessRunReason::CodingAgent
                            | ExecutionProcessRunReason::CleanupScript
                    )
                {
                    Some(container.preserve_finished_turn(&ctx, group_id).await)
                } else {
                    None
                };
                // A native limit is not a handoff boundary. Persist existing exit,
                // group and preservation evidence only for an explicitly bound host.
                // This does not certify detached writers, side effects or admission.
                if executors::provider_failover::observer::is_registered(&exec_id.to_string()) {
                    let quiet = group_id.is_some_and(crate::turn_preservation::group_quiescent);
                    let preserved = preservation
                        .as_ref()
                        .is_some_and(crate::turn_preservation::verified);
                    let observation = executors::provider_failover::observer::ended(
                        &exec_id.to_string(),
                        exit_code,
                        quiet,
                        preserved,
                    );
                    if let Err(error) = &observation {
                        tracing::warn!(%exec_id,%error,"Provider lifecycle held; no handoff authorized");
                    }
                    if let Err(error) = db::models::provider_handoff::terminal(
                        &db.pool,
                        exec_id,
                        observation.is_ok() && quiet && preserved && exit_code.is_some(),
                    )
                    .await
                    {
                        tracing::warn!(%exec_id,%error,"Provider terminal ownership receipt unavailable; reservation retained");
                    }
                }
                let provider_owned = match services::services::provider_failover::boundary(
                    &container, exec_id,
                )
                .await
                {
                    Ok(services::services::provider_failover::Outcome::Unmanaged) => false,
                    Ok(outcome) => {
                        tracing::info!(%exec_id,?outcome,"Provider boundary disposition");
                        true
                    }
                    Err(error) => {
                        tracing::warn!(%exec_id,%error,"Provider boundary failed; durable ownership remains fenced");
                        !matches!(
                            db::models::provider_handoff::activation(&db.pool, ctx.workspace.id)
                                .await,
                            Ok(None)
                        )
                    }
                };
                // A continuation holds exclusive ownership through terminal capture;
                // do not consume user queues or run chained effects under its fence.
                let continuation_owned = !matches!(
                    db::models::provider_admission::owner(&db.pool, ctx.workspace.id).await,
                    Ok(None)
                );
                let preservation_blocked = continuation_owned
                    || provider_owned
                    || preservation
                        .as_ref()
                        .is_some_and(|report| !crate::turn_preservation::verified(report));
                if preservation_blocked {
                    tracing::warn!(workspace = %ctx.workspace.id,
                        "Turn remains blocked on Git preservation; chained actions and cleanup withheld");
                } else {
                    container.notify_agent_turn_completion(&ctx).await;
                }

                let success = matches!(
                    ctx.execution_process.status,
                    ExecutionProcessStatus::Completed
                ) && exit_code == Some(0);

                let cleanup_done = matches!(
                    ctx.execution_process.run_reason,
                    ExecutionProcessRunReason::CleanupScript
                ) && !matches!(
                    ctx.execution_process.status,
                    ExecutionProcessStatus::Running
                );

                let mut already_finalized = false;

                if !preservation_blocked && (success || cleanup_done) {
                    // Commit changes (if any) and get feedback about whether changes were made
                    let changes_committed = match preservation.as_ref() {
                        Some(report) => crate::turn_preservation::changed(report),
                        None => match container.try_commit_changes(&ctx).await {
                            Ok(committed) => committed,
                            Err(e) => {
                                tracing::error!("Failed to commit changes after execution: {}", e);
                                // Treat commit failures as if changes were made to be safe
                                true
                            }
                        },
                    };

                    let should_start_next = if matches!(
                        ctx.execution_process.run_reason,
                        ExecutionProcessRunReason::CodingAgent
                    ) {
                        // Check if agent made commits OR if we just committed uncommitted changes
                        changes_committed
                            || container
                                .has_commits_from_execution(&ctx)
                                .await
                                .unwrap_or(false)
                    } else {
                        true
                    };

                    if should_start_next {
                        // If the process exited successfully, start the next action
                        let result = if ctx.execution_process.run_reason
                            == ExecutionProcessRunReason::SetupScript
                        {
                            services::services::admission::owner(ctx.workspace.id, async {
                                if workspace_launch::after_setup(
                                    &container,
                                    &container.queued_message_service,
                                    ctx.session.id,
                                    ctx.execution_process.id,
                                )
                                .await?
                                {
                                    Ok(())
                                } else {
                                    container.try_start_next_action(&ctx).await
                                }
                            })
                            .await
                        } else {
                            container.try_start_next_action(&ctx).await
                        };
                        if let Err(e) = result {
                            tracing::error!("Failed to start next action after completion: {}", e);
                        }
                    } else {
                        tracing::info!(
                            "Skipping cleanup script for workspace {} - no changes made by coding agent",
                            ctx.workspace.id
                        );

                        // We bypass the configured cleanup action here, so consume any queued
                        // follow-up before finalizing the completed agent turn.
                        let queued_follow_up_outcome =
                            container.consume_queued_follow_up(&ctx).await;
                        if queued_follow_up_outcome.should_finalize() {
                            container.finalize_task(&ctx).await;
                        }
                        already_finalized = true;
                    }
                }

                if !preservation_blocked && !already_finalized && container.should_finalize(&ctx) {
                    let queued_follow_up_outcome = container.consume_queued_follow_up(&ctx).await;
                    if queued_follow_up_outcome.should_finalize() {
                        container.finalize_task(&ctx).await;
                    }
                }

                if scheduled_sync {
                    // Owner completion and remote coverage are separate events.
                    // A missing publication policy must not suppress the actual
                    // completion signal used by interim preservation observers.
                    container.notify_agent_turn_completion(&ctx).await;
                    container.consume_queued_follow_up(&ctx).await;
                    container.consume_capacity_queued_follow_up().await;
                }

                // When a parallel setup script finishes and no coding agent is running,
                // consume any queued message that was stuck waiting
                if matches!(
                    ctx.execution_process.run_reason,
                    ExecutionProcessRunReason::SetupScript
                ) && !container.should_finalize(&ctx)
                {
                    let has_running_agent = ExecutionProcess::has_running_coding_agent_for_session(
                        &db.pool,
                        ctx.session.id,
                    )
                    .await
                    .unwrap_or(true);

                    if !has_running_agent {
                        let queued_follow_up_outcome =
                            container.consume_queued_follow_up(&ctx).await;
                        if matches!(
                            queued_follow_up_outcome,
                            QueuedFollowUpOutcome::FailedToStart
                        ) {
                            tracing::error!(
                                "Failed to start queued follow-up from setup script completion"
                            );
                        }
                    }
                }

                if !preservation_blocked
                    && !matches!(
                        ctx.execution_process.run_reason,
                        ExecutionProcessRunReason::DevServer
                    )
                    && let Err(e) = container
                        .retry_archived_workspace_cleanup_after_execution(
                            ctx.workspace.id,
                            &ctx.execution_process.run_reason,
                        )
                        .await
                {
                    tracing::error!(
                        "Failed to resume archived workspace cleanup after {:?} execution for workspace {}: {}",
                        ctx.execution_process.run_reason,
                        ctx.workspace.id,
                        e
                    );
                }

                // Fire analytics event when CodingAgent execution has finished
                if config.read().await.analytics_enabled
                    && matches!(
                        &ctx.execution_process.run_reason,
                        ExecutionProcessRunReason::CodingAgent
                    )
                    && let Some(analytics) = &analytics
                {
                    analytics.analytics_service.track_event(&analytics.user_id, "task_attempt_finished", Some(json!({
                        "workspace_id": ctx.workspace.id.to_string(),
                        "session_id": ctx.session.id.to_string(),
                        "execution_success": matches!(ctx.execution_process.status, ExecutionProcessStatus::Completed),
                        "exit_code": ctx.execution_process.exit_code,
                    })));
                }

                if !preservation_blocked {
                    let _ = container.consume_capacity_queued_follow_up().await;
                }

                // Sync workspace to remote after CodingAgent execution
                if matches!(
                    &ctx.execution_process.run_reason,
                    ExecutionProcessRunReason::CodingAgent
                ) && let Some(client) = &container.remote_client
                {
                    let stats = diff_stream::compute_diff_stats(
                        &container.db.pool,
                        &container.git,
                        &ctx.workspace,
                    )
                    .await;
                    let workspace_name =
                        Workspace::find_by_id_with_status(&container.db.pool, ctx.workspace.id)
                            .await
                            .ok()
                            .flatten()
                            .and_then(|ws| ws.workspace.name);
                    let client = client.clone();
                    let workspace_id = ctx.workspace.id;
                    let archived = ctx.workspace.archived;
                    tokio::spawn(async move {
                        remote_sync::sync_workspace_to_remote(
                            &client,
                            workspace_id,
                            workspace_name.map(Some),
                            Some(archived),
                            stats.as_ref(),
                        )
                        .await;
                    });
                }
            }

            // Now that commit/next-action/finalization steps for this process are complete,
            // capture the HEAD OID as the definitive "after" state (best-effort).
            container.update_after_head_commits(exec_id).await;

            // Wait for DB persistence to complete before cleaning up MsgStore
            let db_stream_handle = container.take_db_stream_handle(&exec_id).await;
            if let Some(msg_arc) = msg_stores.write().await.remove(&exec_id) {
                msg_arc.push_finished();
            }
            if let Some(handle) = db_stream_handle {
                let _ = tokio::time::timeout(Duration::from_secs(5), handle).await;
            }

            // SIGKILL any orphaned children (e.g. MCP servers) still in the
            // process group. The executor itself is already done — either it
            // exited naturally or was killed in the exit-signal branch above.
            if let Some(child_lock) = child_store.read().await.get(&exec_id).cloned() {
                let mut child = child_lock.write().await;
                let _ = child.start_kill();
            }
            child_store.write().await.remove(&exec_id);
        })
    }

    fn spawn_os_exit_watcher(
        &self,
        exec_id: Uuid,
    ) -> tokio::sync::oneshot::Receiver<std::io::Result<std::process::ExitStatus>> {
        let (tx, rx) = tokio::sync::oneshot::channel::<std::io::Result<std::process::ExitStatus>>();
        let child_store = self.child_store.clone();
        tokio::spawn(async move {
            loop {
                let child_lock = {
                    let map = child_store.read().await;
                    map.get(&exec_id).cloned()
                };
                if let Some(child_lock) = child_lock {
                    let mut child_handler = child_lock.write().await;
                    match child_handler.try_wait() {
                        Ok(Some(status)) => {
                            let _ = tx.send(Ok(status));
                            break;
                        }
                        Ok(None) => {}
                        Err(e) => {
                            let _ = tx.send(Err(e));
                            break;
                        }
                    }
                } else {
                    let _ = tx.send(Err(io::Error::other(format!(
                        "Child handle missing for {exec_id}"
                    ))));
                    break;
                }
                tokio::time::sleep(Duration::from_millis(250)).await;
            }
        });
        rx
    }

    fn dir_name_from_workspace(workspace_id: &Uuid, task_title: &str) -> String {
        let task_title_id = git_branch_id(task_title);
        format!("{}-{}", short_uuid(workspace_id), task_title_id)
    }

    fn default_workspace_dir(workspace: &Workspace) -> PathBuf {
        let label = workspace.name.as_deref().unwrap_or("workspace");
        let workspace_dir_name =
            LocalContainerService::dir_name_from_workspace(&workspace.id, label);
        WorkspaceManager::get_workspace_base_dir().join(&workspace_dir_name)
    }

    async fn migrate_workspace_if_needed(
        &self,
        workspace: &Workspace,
        repositories: &[Repo],
        current_dir: &Path,
        desired_dir: &Path,
    ) -> Result<PathBuf, ContainerError> {
        // The archive reader stores a canonical path. When the configured
        // workspace parent is an alias of that same directory, rewriting the
        // registration here invalidates the owner snapshot held by Send.
        // Keep the physical binding and leave pre_route_git_readiness exact.
        if current_dir.is_symlink() || desired_dir.is_symlink() {
            return Err(ContainerError::Other(anyhow!(
                "Workspace directory is redirected. Check the registered workspace folder"
            )));
        }
        if current_dir == desired_dir {
            return Ok(current_dir.to_path_buf());
        }
        if current_dir.file_name() == desired_dir.file_name()
            && current_dir.is_dir()
            && desired_dir.exists()
        {
            if current_dir.is_absolute()
                && current_dir
                    .canonicalize()
                    .as_deref()
                    .is_ok_and(|p| p == current_dir)
                && desired_dir
                    .canonicalize()
                    .as_deref()
                    .is_ok_and(|p| p == current_dir)
            {
                return Ok(current_dir.to_path_buf());
            }
            return Err(ContainerError::Other(anyhow!(
                "Workspace folders disagree. Review checkout ownership before sending"
            )));
        }

        if !current_dir.exists() {
            return Ok(desired_dir.to_path_buf());
        }

        if let Some(parent) = desired_dir.parent() {
            tokio::fs::create_dir_all(parent).await?;
        }

        if desired_dir.exists() {
            Workspace::update_container_ref(
                &self.db.pool,
                workspace.id,
                &desired_dir.to_string_lossy(),
            )
            .await?;
            return Ok(desired_dir.to_path_buf());
        }

        if repositories.len() == 1 && current_dir.join(".git").is_file() {
            let repo = &repositories[0];
            tokio::fs::create_dir_all(desired_dir).await?;
            let desired_worktree_path = desired_dir.join(&repo.name);
            WorktreeManager::move_worktree(&repo.path, current_dir, &desired_worktree_path).await?;
        } else {
            tokio::fs::create_dir_all(desired_dir).await?;
            for repo in repositories {
                let old_worktree_path = current_dir.join(&repo.name);
                if !old_worktree_path.exists() {
                    continue;
                }

                let new_worktree_path = desired_dir.join(&repo.name);
                WorktreeManager::move_worktree(&repo.path, &old_worktree_path, &new_worktree_path)
                    .await?;
            }
        }

        if current_dir.exists() {
            let _ = tokio::fs::remove_dir_all(current_dir).await;
        }

        Workspace::update_container_ref(
            &self.db.pool,
            workspace.id,
            &desired_dir.to_string_lossy(),
        )
        .await?;

        tracing::info!(
            "Relocated workspace {} from {} to {}",
            workspace.id,
            current_dir.display(),
            desired_dir.display()
        );

        Ok(desired_dir.to_path_buf())
    }

    async fn track_child_msgs_in_store(
        &self,
        id: Uuid,
        session_id: Uuid,
        child: &mut AsyncGroupChild,
    ) {
        let store = Arc::new(MsgStore::with_durable_capture(
            LIVE_EXECUTION_HISTORY_BYTES,
            LIVE_EXECUTION_CHANNEL_CAPACITY,
            128,
        ));

        let out = child.inner().stdout.take().expect("no stdout");
        let err = child.inner().stderr.take().expect("no stderr");

        // Map stdout bytes -> LogMsg::Stdout
        let out = utils::execution_logs::decode_stdout(ReaderStream::new(out));

        // Map stderr bytes -> LogMsg::Stderr
        let err = ReaderStream::new(err)
            .map_ok(|chunk| LogMsg::Stderr(String::from_utf8_lossy(&chunk).into_owned()));

        // If you have a JSON Patch source, map it to LogMsg::JsonPatch too, then select all three.

        // Merge and forward into the store
        let merged = select(out, err); // Stream<Item = Result<LogMsg, io::Error>>
        store.clone().spawn_forwarder(merged);

        let mut map = self.msg_stores().write().await;
        map.insert(id, store.clone());
        drop(map);
        // Claim/register the single writer before the exit monitor can remove
        // the store, including a very short child or Stop during startup.
        let capture = services::services::execution_process::spawn_stream_raw_logs_to_storage(
            store,
            self.db().clone(),
            id,
            session_id,
        );
        self.add_db_stream_handle(id, capture).await;
    }

    /// Create a live diff log stream for ongoing attempts for WebSocket
    /// Returns a stream that owns the filesystem watcher - when dropped, watcher is cleaned up
    async fn create_live_diff_stream(
        &self,
        args: diff_stream::DiffStreamArgs,
    ) -> Result<DiffStreamHandle, ContainerError> {
        diff_stream::create(args)
            .await
            .map_err(|e| ContainerError::Other(anyhow!("{e}")))
    }

    /// Extract the last assistant message from the MsgStore history
    fn extract_last_assistant_message(&self, exec_id: &Uuid) -> Option<String> {
        // Get the MsgStore for this execution
        let msg_stores = self.msg_stores.try_read().ok()?;
        let msg_store = msg_stores.get(exec_id)?;

        // Get the history and scan in reverse for the last assistant message
        let history = msg_store.get_history();

        for msg in history.iter().rev() {
            if let LogMsg::JsonPatch(patch) = msg {
                // Try to extract a NormalizedEntry from the patch
                if let Some((_, entry)) = extract_normalized_entry_from_patch(patch)
                    && matches!(entry.entry_type, NormalizedEntryType::AssistantMessage)
                {
                    let content = entry.content.trim();
                    if !content.is_empty() {
                        const MAX_SUMMARY_LENGTH: usize = 4096;
                        if content.len() > MAX_SUMMARY_LENGTH {
                            let truncated = truncate_to_char_boundary(content, MAX_SUMMARY_LENGTH);
                            return Some(format!("{truncated}..."));
                        }
                        return Some(content.to_string());
                    }
                }
            }
        }

        None
    }

    /// Update the coding agent turn summary with the final assistant message
    async fn update_executor_session_summary(&self, exec_id: &Uuid) -> Result<(), anyhow::Error> {
        // Check if there's a coding agent turn for this execution process
        let turn = CodingAgentTurn::find_by_execution_process_id(&self.db.pool, *exec_id).await?;

        if let Some(turn) = turn {
            // Only update if summary is not already set
            if turn.summary.is_none() {
                if let Some(summary) = self.extract_last_assistant_message(exec_id) {
                    CodingAgentTurn::update_summary(&self.db.pool, *exec_id, &summary).await?;
                } else {
                    tracing::debug!("No assistant message found for execution {}", exec_id);
                }
            }
        }

        Ok(())
    }

    /// Copy project files and workspace attachments to the workspace.
    /// Skips files that already exist (fast no-op if all exist).
    async fn copy_files_and_images(
        &self,
        workspace_dir: &Path,
        workspace: &Workspace,
    ) -> Result<(), ContainerError> {
        let repos = WorkspaceRepo::find_repos_with_copy_files(&self.db.pool, workspace.id).await?;

        for repo in &repos {
            if let Some(copy_files) = &repo.copy_files
                && !copy_files.trim().is_empty()
            {
                let worktree_path = workspace_dir.join(&repo.name);
                self.copy_project_files(&repo.path, &worktree_path, copy_files)
                    .await
                    .unwrap_or_else(|e| {
                        tracing::warn!(
                            "Failed to copy project files for repo '{}': {}",
                            repo.name,
                            e
                        );
                    });
            }
        }

        let agent_working_dir = Session::find_latest_by_workspace_id(&self.db.pool, workspace.id)
            .await?
            .and_then(|session| session.agent_working_dir);

        if let Err(e) = self
            .file_service
            .copy_files_by_workspace_to_worktree(
                workspace_dir,
                workspace.id,
                agent_working_dir.as_deref(),
            )
            .await
        {
            tracing::warn!("Failed to copy workspace files to workspace: {}", e);
        }

        Ok(())
    }

    /// Create workspace-level CLAUDE.md and AGENTS.md files with VK workspace instructions
    /// and repo-local imports. Existing generated import-only files are upgraded in place;
    /// custom files are left untouched.
    async fn create_workspace_config_files(
        workspace_dir: &Path,
        repos: &[Repo],
    ) -> Result<(), ContainerError> {
        const CONFIG_FILES: [&str; 2] = ["CLAUDE.md", "AGENTS.md"];

        for config_file in CONFIG_FILES {
            let workspace_config_path = workspace_dir.join(config_file);

            let mut import_lines = Vec::new();
            for repo in repos {
                let repo_config_path = workspace_dir.join(&repo.name).join(config_file);
                if repo_config_path.exists() {
                    import_lines.push(format!("@{}/{}", repo.name, config_file));
                }
            }

            let content = Self::build_workspace_config_content(&import_lines);

            if workspace_config_path.exists() {
                let existing = match tokio::fs::read_to_string(&workspace_config_path).await {
                    Ok(existing) => existing,
                    Err(e) => {
                        tracing::warn!(
                            "Failed to read existing workspace config file {}: {}",
                            config_file,
                            e
                        );
                        continue;
                    }
                };

                if existing.contains("## Sharing Images In Chat") {
                    tracing::trace!(
                        "Workspace config file {} already has VK instructions",
                        config_file
                    );
                    continue;
                }

                if !Self::is_generated_workspace_config(&existing, config_file) {
                    tracing::trace!(
                        "Workspace config file {} appears custom, skipping",
                        config_file
                    );
                    continue;
                }

                if let Err(e) = tokio::fs::write(&workspace_config_path, &content).await {
                    tracing::warn!(
                        "Failed to update workspace config file {}: {}",
                        config_file,
                        e
                    );
                    continue;
                }

                tracing::info!(
                    "Updated generated workspace {} with VK instructions",
                    config_file
                );
                continue;
            }

            if let Err(e) = tokio::fs::write(&workspace_config_path, &content).await {
                tracing::warn!(
                    "Failed to create workspace config file {}: {}",
                    config_file,
                    e
                );
                continue;
            }

            tracing::info!(
                "Created workspace {} with {} import(s)",
                config_file,
                import_lines.len()
            );
        }

        Ok(())
    }

    fn build_workspace_config_content(import_lines: &[String]) -> String {
        let mut content = WORKSPACE_AGENT_IMAGE_SHARING_INSTRUCTIONS.to_string();
        if !import_lines.is_empty() {
            content.push_str("\n## Repository Instructions\n\n");
            content.push_str(&import_lines.join("\n"));
            content.push('\n');
        }
        content
    }

    fn is_generated_workspace_config(content: &str, config_file: &str) -> bool {
        let mut has_import = false;

        for line in content
            .lines()
            .map(str::trim)
            .filter(|line| !line.is_empty())
        {
            if !line.starts_with('@') || !line.ends_with(config_file) {
                return false;
            }
            has_import = true;
        }

        has_import || content.trim().is_empty()
    }

    /// Consume a queued follow-up and start it when the completed process allows it.
    async fn consume_queued_follow_up(&self, ctx: &ExecutionContext) -> QueuedFollowUpOutcome {
        services::services::admission::run(services::services::admission::owner(
            ctx.workspace.id,
            self.consume_queued_follow_up_admitted(ctx),
        ))
        .await
    }

    async fn consume_queued_follow_up_admitted(
        &self,
        ctx: &ExecutionContext,
    ) -> QueuedFollowUpOutcome {
        let automatic = services::services::admission::automatic_git_sync();
        if automatic
            && ExecutionProcess::has_running_queue_consumer_for_session(
                &self.db.pool,
                ctx.session.id,
            )
            .await
            .unwrap_or(true)
        {
            return QueuedFollowUpOutcome::NoQueuedMessage;
        }
        let Some(queued_msg) = self.queued_message_service.take_queued(ctx.session.id) else {
            return QueuedFollowUpOutcome::NoQueuedMessage;
        };
        if queued_msg.durable_capacity {
            // Capacity batches have their own FIFO wakeup even on session exit.
            self.queued_message_service.restore_message(queued_msg);
            return QueuedFollowUpOutcome::NoQueuedMessage;
        }
        if !automatic
            && matches!(
                ctx.execution_process.status,
                ExecutionProcessStatus::Failed | ExecutionProcessStatus::Killed
            )
        {
            return QueuedFollowUpOutcome::Discarded;
        }
        let queued_data = queued_msg.clone().into_follow_up_data();
        if let Err(e) = self
            .start_queued_follow_up_for_session(&ctx.workspace, &ctx.session, &queued_data, None)
            .await
        {
            if automatic {
                self.queued_message_service.restore_message(queued_msg);
                let _ = self
                    .queued_message_service
                    .persist(&self.db.pool, ctx.session.id)
                    .await;
            }
            tracing::error!("Failed to start queued follow-up: {}", e);
            return QueuedFollowUpOutcome::FailedToStart;
        }
        if let Err(e) =
            Scratch::delete(&self.db.pool, ctx.session.id, &ScratchType::DraftFollowUp).await
        {
            tracing::warn!("Failed to delete consumed scratch: {}", e);
        }

        QueuedFollowUpOutcome::Started
    }

    /// Start the oldest message that is waiting for global executor capacity.
    async fn consume_capacity_queued_follow_up(&self) -> QueuedFollowUpOutcome {
        services::services::admission::run(async {
            let Some(session_id) = self.queued_message_service.oldest_capacity_session_id() else {
                return QueuedFollowUpOutcome::NoQueuedMessage;
            };
            let session = match Session::find_by_id(&self.db.pool, session_id).await {
                Ok(Some(session)) => session,
                Ok(None) => {
                    // Preserve the existing missing-owner discard behavior so
                    // one orphan cannot starve every other capacity queue.
                    if self.queued_message_service.get_queued(session_id).is_some_and(|q| q.durable_capacity) {
                        self.queued_message_service.hold(session_id);
                        tracing::error!(%session_id, "Queued session missing. Input retained for operator review");
                        return QueuedFollowUpOutcome::FailedToStart;
                    }
                    self.queued_message_service.take_queued(session_id);
                    return QueuedFollowUpOutcome::Discarded;
                }
                Err(_) => return QueuedFollowUpOutcome::FailedToStart,
            };
            services::services::admission::owner(
                session.workspace_id,
                self.consume_capacity_queued_follow_up_admitted(session_id),
            )
            .await
        })
        .await
    }

    async fn consume_capacity_queued_follow_up_admitted(
        &self,
        session_id: Uuid,
    ) -> QueuedFollowUpOutcome {
        if !self
            .queued_message_service
            .get_queued(session_id)
            .is_some_and(|queued| queued.wait_for_capacity)
        {
            return QueuedFollowUpOutcome::NoQueuedMessage;
        }
        if self
            .queued_message_service
            .get_queued(session_id)
            .is_some_and(|q| q.workspace_launch)
        {
            return match workspace_launch::dispatch(self, &self.queued_message_service, session_id)
                .await
            {
                Ok(Some(_)) => QueuedFollowUpOutcome::Started,
                Ok(None) => QueuedFollowUpOutcome::NoQueuedMessage,
                Err(error) => {
                    tracing::error!(%session_id, %error, "Workspace launch receipt unavailable. Input retained");
                    QueuedFollowUpOutcome::FailedToStart
                }
            };
        }
        let Some(queued_msg) = self.queued_message_service.take_queued(session_id) else {
            return QueuedFollowUpOutcome::NoQueuedMessage;
        };

        let session = match Session::find_by_id(&self.db.pool, queued_msg.session_id).await {
            Ok(Some(session)) => session,
            Ok(None) => {
                tracing::warn!(
                    "Discarding capacity-queued message for missing session {}",
                    queued_msg.session_id
                );
                return QueuedFollowUpOutcome::Discarded;
            }
            Err(error) => {
                tracing::warn!(
                    session_id = %queued_msg.session_id,
                    ?error,
                    "Failed to load capacity-queued session; requeueing"
                );
                self.queued_message_service
                    .restore_message(queued_msg.clone());
                return QueuedFollowUpOutcome::FailedToStart;
            }
        };

        let workspace = match Workspace::find_by_id(&self.db.pool, session.workspace_id).await {
            Ok(Some(workspace)) => workspace,
            Ok(None) => {
                tracing::warn!(
                    "Discarding capacity-queued message for missing workspace {}",
                    session.workspace_id
                );
                return QueuedFollowUpOutcome::Discarded;
            }
            Err(error) => {
                tracing::warn!(
                    session_id = %session.id,
                    workspace_id = %session.workspace_id,
                    ?error,
                    "Failed to load capacity-queued workspace; requeueing"
                );
                self.queued_message_service
                    .restore_message(queued_msg.clone());
                return QueuedFollowUpOutcome::FailedToStart;
            }
        };

        if queued_msg.durable_capacity && (workspace.archived || workspace.worktree_deleted) {
            self.queued_message_service.hold(session_id);
            self.queued_message_service.restore_message(queued_msg);
            tracing::warn!(%session_id, "Workspace archived or removed. Capacity input retained");
            return QueuedFollowUpOutcome::FailedToStart;
        }
        if ExecutionProcess::has_running_queue_consumer_for_session(&self.db.pool, session.id)
            .await
            .unwrap_or(true)
        {
            self.queued_message_service
                .restore_message(queued_msg.clone());
            return QueuedFollowUpOutcome::NoQueuedMessage;
        }

        let queued_data = queued_msg.clone().into_follow_up_data();
        match self
            .start_queued_follow_up_for_session(
                &workspace,
                &session,
                &queued_data,
                queued_msg.durable_capacity.then_some(&queued_msg),
            )
            .await
        {
            Ok(_) => {
                if let Err(error) =
                    Scratch::delete(&self.db.pool, session.id, &ScratchType::DraftFollowUp).await
                {
                    tracing::warn!(%error, "Failed to delete consumed capacity scratch");
                }
                QueuedFollowUpOutcome::Started
            }
            Err(error) if queued_msg.durable_capacity && !error.is_execution_limit_reached() => {
                self.queued_message_service.hold(session_id);
                self.queued_message_service.restore_message(queued_msg);
                if let Err(e) = self
                    .queued_message_service
                    .begin_dispatch(&self.db.pool, session_id)
                    .await
                {
                    tracing::error!(%session_id,%e,"Could not persist recovery hold");
                }
                tracing::error!(%session_id,%error,"Follow-up needs operator review. Input retained");
                QueuedFollowUpOutcome::FailedToStart
            }
            Err(error)
                if error.is_execution_limit_reached()
                    || services::services::admission::automatic_git_sync() =>
            {
                self.queued_message_service
                    .restore_message(queued_msg.clone());
                if (queued_msg.durable_capacity
                    || services::services::admission::automatic_git_sync())
                    && let Err(error) = self
                        .queued_message_service
                        .persist(&self.db.pool, session.id)
                        .await
                {
                    self.queued_message_service.hold(session_id);
                    tracing::error!(%session_id,%error,"Capacity queue could not be rearmed. Input retained");
                }
                QueuedFollowUpOutcome::NoQueuedMessage
            }
            Err(error) => {
                tracing::error!(
                    session_id = %session.id,
                    workspace_id = %workspace.id,
                    ?error,
                    "Failed to start capacity-queued follow-up"
                );
                QueuedFollowUpOutcome::FailedToStart
            }
        }
    }

    /// Start a follow-up execution from queued data for an arbitrary session.
    async fn start_queued_follow_up_for_session(
        &self,
        workspace: &Workspace,
        session: &Session,
        queued_data: &DraftFollowUpData,
        capacity_batch: Option<&QueuedMessage>,
    ) -> Result<ExecutionProcess, ContainerError> {
        let executor_profile_id = queued_data.executor_config.profile_id();

        // Validate executor matches session if session has prior executions
        let expected_executor: Option<String> =
            ExecutionProcess::latest_executor_profile_for_session(&self.db.pool, session.id)
                .await?
                .map(|profile| profile.executor.to_string())
                .or_else(|| session.executor.clone());

        if let Some(expected) = expected_executor {
            let actual = executor_profile_id.executor.to_string();
            if expected != actual {
                return Err(SessionError::ExecutorMismatch { expected, actual }.into());
            }
        }

        if session.executor.is_none() {
            Session::update_executor(
                &self.db.pool,
                session.id,
                &executor_profile_id.executor.to_string(),
            )
            .await?;
        }

        // Get latest agent turn for session continuity (from coding agent turns)
        let latest_session_info =
            CodingAgentTurn::find_latest_session_info(&self.db.pool, session.id).await?;

        let repos = WorkspaceRepo::find_repos_for_workspace(&self.db.pool, workspace.id).await?;
        let cleanup_action = self.cleanup_actions_for_repos(&repos);

        let working_dir = session
            .agent_working_dir
            .as_ref()
            .filter(|dir| !dir.is_empty())
            .cloned();

        let action_type = if let Some(info) = latest_session_info {
            ExecutorActionType::CodingAgentFollowUpRequest(CodingAgentFollowUpRequest {
                capacity: None,
                prompt: queued_data.message.clone(),
                session_id: info.session_id,
                reset_to_message_id: capacity_batch.and_then(|q| q.reset_to_message_id.clone()),
                executor_config: queued_data.executor_config.clone(),
                working_dir: working_dir.clone(),
            })
        } else {
            ExecutorActionType::CodingAgentInitialRequest(CodingAgentInitialRequest {
                prompt: queued_data.message.clone(),
                executor_config: queued_data.executor_config.clone(),
                working_dir,
            })
        };

        let action = ExecutorAction::new(action_type, cleanup_action.map(Box::new));

        let automatic =
            capacity_batch.is_some() || services::services::admission::automatic_git_sync();
        if let Some(batch) = capacity_batch {
            self.queued_message_service
                .begin_capacity_dispatch(&self.db.pool, batch)
                .await?;
        } else if automatic {
            self.queued_message_service
                .begin_dispatch(&self.db.pool, session.id)
                .await?;
        }
        let execution = self
            .start_execution(
                workspace,
                session,
                &action,
                &ExecutionProcessRunReason::CodingAgent,
            )
            .await?;
        if automatic
            && self
                .queued_message_service
                .persist(&self.db.pool, session.id)
                .await
                .is_err()
        {
            // Execution already exists: retain the dispatching row for recovery,
            // never tell the caller to requeue and replay it automatically.
            tracing::error!(session = %session.id, "User queue acknowledgement failed; uncertain dispatch retained");
        }
        Ok(execution)
    }
}

fn failure_exit_status() -> std::process::ExitStatus {
    #[cfg(unix)]
    {
        use std::os::unix::process::ExitStatusExt;
        ExitStatusExt::from_raw(256) // Exit code 1 (shifted by 8 bits)
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::ExitStatusExt;
        ExitStatusExt::from_raw(1)
    }
}

#[async_trait]
impl ContainerService for LocalContainerService {
    fn msg_stores(&self) -> &Arc<RwLock<HashMap<Uuid, Arc<MsgStore>>>> {
        &self.msg_stores
    }

    fn db(&self) -> &DBService {
        &self.db
    }

    fn git(&self) -> &GitService {
        &self.git
    }

    fn notification_service(&self) -> &NotificationService {
        &self.notification_service
    }

    async fn touch(&self, workspace: &Workspace) -> Result<(), ContainerError> {
        let now = Instant::now();

        // We debounce touches to avoid excessive database writes, which in SQLites causes DB locks
        let should_debounce = |last_touch: &Instant| -> bool {
            now.duration_since(*last_touch) < WORKSPACE_TOUCH_DEBOUNCE
        };

        // Quick check with read lock
        if self
            .workspace_touch_times
            .read()
            .await
            .get(&workspace.id)
            .is_some_and(should_debounce)
        {
            return Ok(());
        }

        let mut map = self.workspace_touch_times.write().await;
        // Clean up stale entries older than the debounce window, reduce memory usage over time
        map.retain(|_, time| should_debounce(time));
        // check in case another thread has touched already
        if map.get(&workspace.id).is_some_and(should_debounce) {
            return Ok(());
        }
        map.insert(workspace.id, now);
        drop(map);

        Workspace::touch(&self.db.pool, workspace.id).await?;
        Ok(())
    }

    async fn workspace_has_external_processes(&self, workspace: &Workspace) -> bool {
        let Some(container_ref) = workspace.container_ref.as_ref() else {
            return false;
        };
        let workspace_path = PathBuf::from(container_ref);

        tokio::task::spawn_blocking(move || {
            if let Some(pid) = process_using_path(&workspace_path, Path::new("/proc")) {
                tracing::info!(
                    "Host process {} is using archived workspace path {}",
                    pid,
                    workspace_path.display()
                );
                true
            } else {
                false
            }
        })
        .await
        .unwrap_or(true)
    }

    fn status_worktree_cleanup_enabled(&self) -> bool {
        // Status changes and restart reconciliation cannot authorize shared-path
        // deletion. Explicit workspace deletion remains a separate user action.
        false
    }

    async fn store_db_stream_handle(&self, id: Uuid, handle: JoinHandle<()>) {
        self.add_db_stream_handle(id, handle).await;
    }

    async fn take_db_stream_handle(&self, id: &Uuid) -> Option<JoinHandle<()>> {
        LocalContainerService::take_db_stream_handle(self, id).await
    }

    async fn git_branch_prefix(&self) -> String {
        self.config.read().await.git_branch_prefix.clone()
    }

    fn workspace_to_current_dir(&self, workspace: &Workspace) -> PathBuf {
        PathBuf::from(workspace.container_ref.clone().unwrap_or_default())
    }

    async fn worker_absence_verified(&self, execution: Uuid, session: Uuid) -> bool {
        use executors::executors::codex::client::AppServerClient;
        services::services::admission::is_held()
            && !self.queued_message_service.has_queued(session)
            && !self.queued_message_service.held(session)
            && !self.child_store.read().await.contains_key(&execution)
            && !self
                .transient_unit_store
                .read()
                .await
                .contains_key(&execution)
            && !self
                .cancellation_tokens
                .read()
                .await
                .contains_key(&execution)
            && !self
                .exit_monitor_handles
                .read()
                .await
                .contains_key(&execution)
            && !self.db_stream_handles.read().await.contains_key(&execution)
            && !self.msg_stores.read().await.contains_key(&execution)
            && AppServerClient::registered_executions()
                .is_ok_and(|active| !active.contains(&execution))
    }

    async fn steering_target(&self, execution_id: Uuid) -> Option<(String, String)> {
        executors::executors::codex::client::AppServerClient::steering_target(execution_id).await
    }

    async fn steer_bound_turn(
        &self,
        execution_id: Uuid,
        thread_id: String,
        turn_id: String,
        message: String,
    ) -> Result<bool, ContainerError> {
        executors::executors::codex::client::AppServerClient::steer_bound_turn(
            execution_id,
            thread_id,
            turn_id,
            message,
        )
        .await
        .map_err(ContainerError::ExecutorError)
    }

    async fn try_steer_active_turn(
        &self,
        session: &Session,
        data: &DraftFollowUpData,
    ) -> Result<bool, ContainerError> {
        let processes =
            ExecutionProcess::find_by_session_id(&self.db.pool, session.id, false).await?;
        let Some(process) = processes.into_iter().rev().find(|process| {
            process.status == ExecutionProcessStatus::Running
                && process.run_reason == ExecutionProcessRunReason::CodingAgent
        }) else {
            return Ok(false);
        };

        let action = process.executor_action()?;
        if action.base_executor() != Some(BaseCodingAgent::Codex)
            || data.executor_config.executor != BaseCodingAgent::Codex
        {
            return Ok(false);
        }

        executors::executors::codex::client::AppServerClient::steer_execution(
            process.id,
            data.message.clone(),
        )
        .await
        .map_err(ContainerError::ExecutorError)
    }

    async fn create(&self, workspace: &Workspace) -> Result<ContainerRef, ContainerError> {
        let (repositories, workspace_inputs) = self.workspace_repo_inputs(workspace.id).await?;
        let workspace_dir = Self::default_workspace_dir(workspace);

        let created_workspace = WorkspaceManager::create_workspace(
            &workspace_dir,
            &workspace_inputs,
            &workspace.branch,
        )
        .await
        .map_err(Self::map_workspace_manager_error)?;

        // Copy project files and images to workspace
        self.copy_files_and_images(&created_workspace.workspace_dir, workspace)
            .await?;

        Self::create_workspace_config_files(&created_workspace.workspace_dir, &repositories)
            .await?;

        Workspace::update_container_ref(
            &self.db.pool,
            workspace.id,
            &created_workspace.workspace_dir.to_string_lossy(),
        )
        .await?;

        Ok(created_workspace
            .workspace_dir
            .to_string_lossy()
            .to_string())
    }

    async fn delete(&self, workspace: &Workspace) -> Result<(), ContainerError> {
        self.try_stop(workspace, true).await;
        self.cleanup_workspace(workspace).await
    }

    async fn delete_worktree(&self, workspace: &Workspace) -> Result<(), ContainerError> {
        self.cleanup_workspace(workspace).await
    }

    async fn ensure_container_exists(
        &self,
        workspace: &Workspace,
    ) -> Result<ContainerRef, ContainerError> {
        let _archive_custody =
            services::services::workspace_archive::runtime::readable(&self.db.pool, workspace.id)
                .await
                .map_err(|e| ContainerError::Other(anyhow!(e)))?;
        self.touch(workspace).await?;
        let (repositories, workspace_inputs) = self.workspace_repo_inputs(workspace.id).await?;

        let workspace_dir = if let Some(container_ref) = &workspace.container_ref {
            let current_dir = PathBuf::from(container_ref);
            self.migrate_workspace_if_needed(
                workspace,
                &repositories,
                &current_dir,
                &Self::default_workspace_dir(workspace),
            )
            .await?
        } else {
            Self::default_workspace_dir(workspace)
        };

        WorkspaceManager::ensure_workspace_exists(
            &workspace_dir,
            &workspace_inputs,
            &workspace.branch,
        )
        .await
        .map_err(Self::map_workspace_manager_error)?;

        let workspace_dir_str = workspace_dir.to_string_lossy().to_string();
        if workspace.container_ref.as_deref() != Some(workspace_dir_str.as_str()) {
            Workspace::update_container_ref(&self.db.pool, workspace.id, &workspace_dir_str)
                .await?;
        }

        if workspace.worktree_deleted {
            Workspace::clear_worktree_deleted(&self.db.pool, workspace.id).await?;
        }

        // Copy project files and images (fast no-op if already exist)
        self.copy_files_and_images(&workspace_dir, workspace)
            .await?;

        Self::create_workspace_config_files(&workspace_dir, &repositories).await?;

        Ok(workspace_dir.to_string_lossy().to_string())
    }

    async fn is_container_clean(&self, workspace: &Workspace) -> Result<bool, ContainerError> {
        let Some(container_ref) = &workspace.container_ref else {
            return Ok(true);
        };

        let workspace_dir = PathBuf::from(container_ref);
        if !workspace_dir.exists() {
            return Ok(true);
        }

        let repositories =
            WorkspaceRepo::find_repos_for_workspace(&self.db.pool, workspace.id).await?;

        for repo in &repositories {
            let worktree_path = workspace_dir.join(&repo.name);
            if worktree_path.exists() {
                let (uncommitted, untracked) =
                    self.git().get_worktree_change_counts(&worktree_path)?;
                if uncommitted > 0 || untracked > 0 {
                    return Ok(false);
                }
            }
        }

        Ok(true)
    }

    fn requires_git_admission_fence(&self) -> bool {
        self.automatic_sync_enabled() || self.preservation_enabled()
    }

    async fn pre_route_git_readiness(
        &self,
        workspace: &Workspace,
        session: &Session,
        proposed_execution: Uuid,
        executor_action: &ExecutorAction,
    ) -> Result<(), ContainerError> {
        let blocked = |code: &str, action: &str| {
            ContainerError::ReadinessBlocked(json!({
                "version":2,"state":"blocked","workspace":workspace.id,"turn":proposed_execution,
                "code":code,"action":action,"provider_started":false,"coverage_verified":false
            }))
        };
        let current_session = Session::find_by_id(&self.db.pool, session.id).await?;
        let current_workspace = Workspace::find_by_id(&self.db.pool, workspace.id).await?;
        if current_session.is_none_or(|s| s.workspace_id != workspace.id)
            || current_workspace.is_none_or(|w| {
                w.branch != workspace.branch || w.container_ref != workspace.container_ref
            })
        {
            return Err(blocked(
                "ownership_changed",
                "refresh_exact_owner_checkpoint",
            ));
        }
        if ExecutionProcess::has_other_running_workspace_owner(
            &self.db.pool,
            workspace.id,
            proposed_execution,
        )
        .await?
        {
            return Err(blocked("owner_busy", "wait_for_safe_idle_checkpoint"));
        }
        if self.observed_interactive_start(workspace.id, session.id, executor_action)? {
            // This admits an ordinary turn, not historical coverage, publication,
            // reset/cleanup, or provider continuation. Those gates stay unchanged.
            return Ok(());
        }
        if !services::services::fixed_baseline::history_exception(workspace.id, proposed_execution)
            && self
                .workspace_observation_gate(workspace.id, proposed_execution)
                .await
                .is_some()
        {
            return Err(blocked(
                "observation_unproven",
                "reconcile_exact_failed_observation",
            ));
        }
        if !self.requires_git_admission_fence() {
            return Ok(());
        }
        if services::services::fixed_baseline::history_exception(workspace.id, proposed_execution) {
            return Ok(()); // Already captured native state under the same admission lock; no publication grant.
        }
        let repos = WorkspaceRepo::find_repos_for_workspace(&self.db.pool, workspace.id).await?;
        let root = PathBuf::from(workspace.container_ref.as_deref().unwrap_or(""));
        // Read-only existing preflight, not begin/capture. This proposed execution
        // has no native row yet: no source_heads or successful checkpoint is forged.
        let request = json!({"workspace":workspace.id.to_string(),"turn":proposed_execution.to_string(),
            "session":session.id.to_string(),"expected_branch":workspace.branch,
            "repositories":repos.iter().map(|r|json!({"id":r.id.to_string(),"path":root.join(&r.name)})).collect::<Vec<_>>()});
        let report = self.invoke_preservation_helper("preflight", request).await;
        if report["version"] != 2
            || report["code"] != "git_ready"
            || report["state"] != "pending"
            || report["provider_started"] != false
            || report["coverage_verified"] != false
            || report["reusable"] != false
            || report["workspace"].as_str() != Some(workspace.id.to_string().as_str())
            || report["turn"].as_str() != Some(proposed_execution.to_string().as_str())
            || report["scope"] != "git_ownership_only"
        {
            return Err(ContainerError::ReadinessBlocked(report));
        }
        Ok(())
    }

    async fn execution_git_readiness(
        &self,
        workspace: &Workspace,
        execution: &ExecutionProcess,
        context: serde_json::Value,
    ) -> Result<serde_json::Value, ContainerError> {
        let blocked = |code: &str, action: &str| {
            ContainerError::ReadinessBlocked(json!({
                "version":2, "readiness_version":1, "state":"blocked",
                "workspace":workspace.id, "turn":execution.id,
                "code":code, "action":action, "provider_started":false, "coverage_verified":false
            }))
        };
        if execution.dropped
            || !matches!(
                execution.status,
                ExecutionProcessStatus::Running | ExecutionProcessStatus::Completed
            )
            || (execution.status == ExecutionProcessStatus::Completed
                && execution.exit_code != Some(0))
        {
            return Err(blocked(
                "execution_not_admissible",
                "retain_failure_and_select_valid_checkpoint",
            ));
        }
        let session = Session::find_by_id(&self.db.pool, execution.session_id)
            .await
            .map_err(|_| blocked("readiness_query_failed", "retry_exact_read_only_checkpoint"))?;
        let persisted = ExecutionProcess::find_by_id(&self.db.pool, execution.id)
            .await
            .map_err(|_| blocked("readiness_query_failed", "retry_exact_read_only_checkpoint"))?;
        let owner = Workspace::find_by_id(&self.db.pool, workspace.id)
            .await
            .map_err(|_| blocked("readiness_query_failed", "retry_exact_read_only_checkpoint"))?;
        if session.is_none_or(|s| s.workspace_id != workspace.id)
            || persisted.is_none_or(|e| {
                e.session_id != execution.session_id
                    || e.status != execution.status
                    || e.dropped
                    || e.run_reason != execution.run_reason
                    || e.created_at != execution.created_at
                    || json!(e.executor_action) != json!(execution.executor_action)
            })
            || owner.is_none_or(|w| {
                w.branch != workspace.branch || w.container_ref != workspace.container_ref
            })
        {
            return Err(blocked(
                "ownership_changed",
                "refresh_exact_owner_checkpoint",
            ));
        }
        if ExecutionProcess::has_other_running_workspace_owner(
            &self.db.pool,
            workspace.id,
            execution.id,
        )
        .await
        .map_err(|_| blocked("readiness_query_failed", "retry_exact_read_only_checkpoint"))?
        {
            return Err(blocked("owner_busy", "wait_for_safe_idle_checkpoint"));
        }
        if self
            .workspace_observation_gate(workspace.id, execution.id)
            .await
            .is_some()
        {
            return Err(blocked(
                "observation_unproven",
                "reconcile_exact_failed_observation",
            ));
        }
        let repos = WorkspaceRepo::find_repos_for_workspace(&self.db.pool, workspace.id)
            .await
            .map_err(|_| blocked("readiness_query_failed", "retry_exact_read_only_checkpoint"))?;
        let states =
            ExecutionProcessRepoState::find_by_execution_process_id(&self.db.pool, execution.id)
                .await
                .map_err(|_| {
                    blocked("readiness_query_failed", "retry_exact_read_only_checkpoint")
                })?;
        if states.len() != repos.len()
            || repos
                .iter()
                .any(|r| states.iter().filter(|s| s.repo_id == r.id).count() != 1)
            || states.iter().any(|s| {
                (if execution.status == ExecutionProcessStatus::Running {
                    &s.before_head_commit
                } else {
                    &s.after_head_commit
                })
                .is_none()
                    || !repos.iter().any(|r| r.id == s.repo_id)
            })
        {
            return Err(blocked(
                "source_binding_missing",
                "refresh_native_repository_checkpoint",
            ));
        }
        let mut request = Self::preservation_request(workspace, execution, &repos, false);
        request["expected_branch"] = json!(workspace.branch);
        request["source_heads"] = json!(
            states
                .into_iter()
                .map(|s| (
                    s.repo_id.to_string(),
                    json!(
                        (if execution.status == ExecutionProcessStatus::Running {
                            s.before_head_commit
                        } else {
                            s.after_head_commit
                        })
                        .unwrap()
                    )
                ))
                .collect::<serde_json::Map<String, serde_json::Value>>()
        );
        if !context["expected_source_heads"].is_null()
            && context["expected_source_heads"] != request["source_heads"]
        {
            return Err(blocked(
                "checkpoint_source_mismatch",
                "reconcile_exact_repository_binding",
            ));
        }
        request["dispatch_context"] = context["dispatch_context"].clone();
        request["require_dispatch_context"] = json!(context["require_dispatch_context"] == true);
        if !context["readiness_receipt"].is_null() {
            request["readiness_receipt"] = context["readiness_receipt"].clone();
        }
        let report = self
            .invoke_preservation_helper("preflight", request.clone())
            .await;
        if report["state"] != "pending"
            || report["code"] != "git_ready"
            || report["inventory_version"] != 1
        {
            return Err(ContainerError::ReadinessBlocked(report));
        }
        // Private internal request is returned only to trusted in-process callers.
        Ok(json!({"receipt":report, "admission_request":request}))
    }

    async fn verify_provider_checkpoint(
        &self,
        checkpoint: &executors::provider_failover::Checkpoint,
    ) -> Result<(), ContainerError> {
        self.verify_provider_checkpoint_at(checkpoint, None).await
    }

    async fn verify_provider_checkpoint_at(
        &self,
        checkpoint: &executors::provider_failover::Checkpoint,
        own: Option<Uuid>,
    ) -> Result<(), ContainerError> {
        let fail = || {
            ContainerError::Other(anyhow!(
                "Provider checkpoint/process/workspace evidence changed or unavailable"
            ))
        };
        let execution = Uuid::parse_str(&checkpoint.execution_id).map_err(|_| fail())?;
        let ctx = ExecutionProcess::load_context(&self.db.pool, execution).await?;
        if let Some(id) = own {
            // Only this task-local exact reservation may be excluded. Its native
            // worker has not spawned; unrelated scripts/jobs still block.
            let row = db::models::provider_admission::owner(&self.db.pool, ctx.workspace.id)
                .await?
                .ok_or_else(fail)?;
            if services::services::provider_admission::execution_id(
                ctx.workspace.id,
                row.session_id,
            )? != Some(id)
                || row.execution_id != id
                || !matches!(row.status.as_str(), "reserved" | "dispatching")
            {
                return Err(fail());
            }
        }
        if ctx.workspace.id.to_string() != checkpoint.workspace_id
            || ctx.workspace.branch != checkpoint.branch
            || ctx.workspace.container_ref.as_deref() != Some(checkpoint.workspace_path.as_str())
            || ctx.execution_process.status == ExecutionProcessStatus::Running
            || !self.preservation_writers_fenced_excluding(&ctx, own).await
        {
            return Err(fail());
        }
        self.verify_provider_continuation_boundary(&ctx.workspace, own)
            .await?;
        let job:TurnGithubSync=sqlx::query_as("SELECT execution_process_id,workspace_id,request,writer_group,state,attempts,report,observation_state,observation_report FROM turn_github_sync WHERE execution_process_id=? AND workspace_id=?")
            .bind(execution).bind(ctx.workspace.id).fetch_optional(&self.db.pool).await?.ok_or_else(fail)?;
        if job.state != "verified"
            || job.observation_state != "observed"
            || !job
                .writer_group
                .and_then(|g| u32::try_from(g).ok())
                .is_some_and(crate::turn_preservation::group_quiescent)
        {
            return Err(fail());
        }
        let mut request: serde_json::Value =
            serde_json::from_str(&job.request).map_err(|_| fail())?;
        request["writers_fenced"] = serde_json::Value::Bool(true);
        // Existing check never repairs/publishes; it rechecks complete workspace
        // snapshots and retained originals/remote receipts. No history reset.
        let report = self.invoke_preservation("check", request).await;
        if !crate::turn_preservation::verified(&report)
            || report["workspace"].as_str() != Some(checkpoint.workspace_id.as_str())
            || report["turn"].as_str() != Some(checkpoint.execution_id.as_str())
            || report["receipt_digest"].as_str() != Some(checkpoint.workspace_snapshot.as_str())
        {
            return Err(fail());
        }
        Ok(())
    }

    fn provider_continuation_queue_pending(&self, session: Uuid) -> bool {
        self.queued_message_service.has_queued(session)
    }

    async fn verify_provider_continuation_boundary(
        &self,
        workspace: &Workspace,
        own: Option<Uuid>,
    ) -> Result<(), ContainerError> {
        let fail = || ContainerError::Other(anyhow!("native_checkpoint_or_capture_not_terminal"));
        // One newest process per session, not a page of all historical turns.
        // Long histories must not become an arbitrary 256-turn launch limit.
        let rows:Vec<(Uuid,Uuid)>=sqlx::query_as("SELECT e.id,e.session_id FROM execution_processes e JOIN sessions s ON s.id=e.session_id WHERE s.workspace_id=? AND (? IS NULL OR e.id!=?) AND NOT EXISTS(SELECT 1 FROM execution_processes n WHERE n.session_id=e.session_id AND (? IS NULL OR n.id!=?) AND (n.created_at>e.created_at OR (n.created_at=e.created_at AND n.rowid>e.rowid))) LIMIT 129")
            .bind(workspace.id).bind(own).bind(own).bind(own).bind(own).fetch_all(&self.db.pool).await?;
        if rows.len() > 128 {
            return Err(fail());
        }
        // Check every tracked process, including older sibling scripts/drainers,
        // instead of assuming the newest database row owns all surviving writers.
        let tracked: Vec<Uuid> = self
            .child_store
            .read()
            .await
            .keys()
            .chain(
                self.db_stream_handles
                    .read()
                    .await
                    .iter()
                    .filter(|(_, h)| !h.is_finished())
                    .map(|(id, _)| id),
            )
            .copied()
            .collect();
        for id in tracked {
            if Some(id) == own {
                continue;
            }
            let ctx = ExecutionProcess::load_context(&self.db.pool, id).await?;
            if ctx.workspace.id == workspace.id {
                return Err(fail());
            }
        }
        for (id, _) in rows {
            let ctx = ExecutionProcess::load_context(&self.db.pool, id).await?;
            if ctx.execution_process.status == ExecutionProcessStatus::Running {
                return Err(fail());
            }
            let job:TurnGithubSync=sqlx::query_as("SELECT execution_process_id,workspace_id,request,writer_group,state,attempts,report,observation_state,observation_report FROM turn_github_sync WHERE execution_process_id=? AND workspace_id=?")
                .bind(id).bind(workspace.id).fetch_optional(&self.db.pool).await?.ok_or_else(fail)?;
            if job.state != "verified"
                || job.observation_state != "observed"
                || !job
                    .writer_group
                    .and_then(|g| u32::try_from(g).ok())
                    .is_some_and(crate::turn_preservation::group_quiescent)
            {
                return Err(fail());
            }
        }
        Ok(())
    }

    async fn start_execution_inner(
        &self,
        workspace: &Workspace,
        execution_process: &ExecutionProcess,
        executor_action: &ExecutorAction,
        pending: &mut db::models::execution_process::PendingLaunch,
    ) -> Result<(), ContainerError> {
        if executor_action.base_executor().is_some() {
            let background = matches!(executor_action.typ(), ExecutorActionType::CodingAgentFollowUpRequest(request) if request.capacity.is_some());
            if services::services::provider_admission::in_dispatch() {
                executors::capacity::controller::before_no_takeover_launch(
                    execution_process.session_id,
                )
                .await
            } else if services::services::original_worker::in_dispatch() {
                executors::capacity::controller::before_bounded_worker_launch().await
            } else {
                executors::capacity::controller::before_launch(
                    execution_process.session_id,
                    background,
                )
                .await
            }
            .map_err(|e| ContainerError::Other(anyhow!(e)))?;
        }
        // Get the worktree path
        let container_ref = workspace
            .container_ref
            .as_ref()
            .ok_or(ContainerError::Other(anyhow!(
                "Container ref not found for workspace"
            )))?;
        let current_dir = PathBuf::from(container_ref);

        let approvals_service: Arc<dyn ExecutorApprovalService> =
            match executor_action.base_executor() {
                Some(
                    BaseCodingAgent::Codex
                    | BaseCodingAgent::ClaudeCode
                    | BaseCodingAgent::Gemini
                    | BaseCodingAgent::Antigravity
                    | BaseCodingAgent::QwenCode
                    | BaseCodingAgent::Opencode,
                ) => ExecutorApprovalBridge::new(
                    self.approvals.clone(),
                    self.db.clone(),
                    self.notification_service.clone(),
                    execution_process.id,
                ),
                _ => Arc::new(NoopExecutorApprovalService {}),
            };

        if matches!(
            execution_process.run_reason,
            ExecutionProcessRunReason::CleanupScript
        ) {
            return Err(ContainerError::Other(anyhow!(
                "Cleanup scripts are unavailable pending recovery QA."
            )));
        }
        let repos = WorkspaceRepo::find_repos_for_workspace(&self.db.pool, workspace.id).await?;
        let paid_owner = executor_action.base_executor().is_some();
        if paid_owner && json!(execution_process.executor_action()?) != json!(executor_action) {
            return Err(ContainerError::ReadinessBlocked(json!({
                "version":2,"readiness_version":1,"state":"blocked", "workspace":workspace.id,
                "turn":execution_process.id,"code":"action_binding_changed",
                "action":"refresh_exact_owner_checkpoint", "provider_started":false,"coverage_verified":false
            })));
        }
        let graphify = executors::graphify::Run::start(
            execution_process.id,
            executor_action,
            repos
                .iter()
                .filter_map(|r| {
                    executors::graphify::Checkout::workspace(
                        r.id,
                        workspace.id,
                        &current_dir,
                        &r.name,
                        r.path.clone(),
                    )
                })
                .collect(),
            {
                let pool = self.db.pool.clone();
                let workspace_id = workspace.id;
                let session = execution_process.session_id;
                async move {
                    matches!(
                        executors::executors::codex::laptop::Pilot::for_session(
                            &pool,
                            workspace_id,
                            session
                        )
                        .await,
                        Ok(Some(_))
                    )
                }
            },
        );
        let observed_interactive = paid_owner
            && self.observed_interactive_start(
                workspace.id,
                execution_process.session_id,
                executor_action,
            )?;
        if observed_interactive {
            let session = Session::find_by_id(&self.db.pool, execution_process.session_id)
                .await?
                .ok_or_else(|| {
                    ContainerError::Other(anyhow!("Session disappeared before launch"))
                })?;
            self.pre_route_git_readiness(
                workspace,
                &session,
                execution_process.id,
                executor_action,
            )
            .await?;
            // Capture the new original obligation even when an older observation
            // or publication policy is unresolved. Neither is marked verified.
            let request = Self::preservation_request(workspace, execution_process, &repos, false);
            TurnGithubSync::enqueue(
                &self.db.pool,
                execution_process.id,
                workspace.id,
                &request.to_string(),
            )
            .await?;
            let mut capture = request;
            Self::bind_observation_source(&mut capture, workspace, &repos);
            let report = self.invoke_preservation_helper("begin", capture).await;
            self.emit_preservation_message(execution_process.id, &report)
                .await;
        }
        // Retained observations remain authoritative after disabling policy/scheduling.
        if paid_owner
            && !observed_interactive
            && !services::services::fixed_baseline::history_exception(
                workspace.id,
                execution_process.id,
            )
            && let Some(evidence) = self
                .workspace_observation_gate(workspace.id, execution_process.id)
                .await
        {
            return Err(ContainerError::ReadinessBlocked(json!({
                "version":2,"readiness_version":1,"state":"blocked", "workspace":workspace.id,
                "turn":execution_process.id,"code":"observation_unproven", "action":"reconcile_exact_failed_observation",
                "provider_started":false,"coverage_verified":false,"evidence":evidence
            })));
        }
        let mut admitted_request = None;
        if paid_owner
            && !observed_interactive
            && !services::services::fixed_baseline::history_exception(
                workspace.id,
                execution_process.id,
            )
            && (self.automatic_sync_enabled() || self.preservation_enabled())
        {
            let readiness = self
                .execution_git_readiness(workspace, execution_process, json!({}))
                .await?;
            let request = readiness["admission_request"].clone();
            let report = self
                .invoke_preservation_helper("begin", request.clone())
                .await;
            self.emit_preservation_message(execution_process.id, &report)
                .await;
            if report["state"] != "pending"
                || report["admission_failure"].is_string()
                || report["inventory_version"] != 1
                || report["admitted_inventory"] != readiness["receipt"]["inventory"]
            {
                return Err(ContainerError::ReadinessBlocked(json!({
                    "version":2,"readiness_version":1,"state":"blocked", "workspace":workspace.id,
                    "turn":execution_process.id,"code":"admission_failed", "action":"review_exact_admission_failure",
                    "provider_started":false,"coverage_verified":false,"evidence":report
                })));
            }
            admitted_request = Some(request);
        }
        // Preserve the existing non-provider script/legacy observation boundary.
        if !paid_owner
            && !self.automatic_sync_enabled()
            && matches!(
                execution_process.run_reason,
                ExecutionProcessRunReason::CodingAgent | ExecutionProcessRunReason::CleanupScript
            )
        {
            if let Some(report) = self
                .workspace_observation_gate(workspace.id, execution_process.id)
                .await
            {
                return Err(ContainerError::Other(anyhow!(
                    crate::turn_preservation::message(&report)
                )));
            }
            if self.preservation_enabled() {
                let report = self
                    .invoke_preservation(
                        "begin",
                        Self::preservation_request(workspace, execution_process, &repos, false),
                    )
                    .await;
                if report["state"] != "pending" {
                    return Err(ContainerError::Other(anyhow!(
                        crate::turn_preservation::message(&report)
                    )));
                }
            }
        }
        if let Some(run) = &graphify {
            run.recheck(executor_action);
        }
        let repo_names: Vec<String> = repos.iter().map(|r| r.name.clone()).collect();
        let repo_context = RepoContext::new(current_dir.clone(), repo_names);

        let config = self.config.read().await;
        let commit_reminder_enabled = config.commit_reminder_enabled;
        let commit_reminder_prompt = config
            .commit_reminder_prompt
            .clone()
            .unwrap_or_else(|| DEFAULT_COMMIT_REMINDER_PROMPT.to_string());
        drop(config);
        let mut env = ExecutionEnv::new(
            repo_context,
            commit_reminder_enabled,
            commit_reminder_prompt,
        );

        // Always inject workspace/session context
        env.job_admission = Some(executors::workspace_admission::JobAdmission {
            pool: self.db.pool.clone(),
            workspace: workspace.id,
            session: execution_process.session_id,
            execution: execution_process.id,
        });
        env.insert("VK_WORKSPACE_ID", workspace.id.to_string());
        env.insert("VK_SESSION_ID", execution_process.session_id.to_string());
        env.insert("VK_EXECUTION_PROCESS_ID", execution_process.id.to_string());
        env.insert("VK_WORKSPACE_BRANCH", &workspace.branch);
        env.original_worker = executors::original_worker::attach(&env).await?;
        if let Some(pin) =
            services::services::provider_admission::launch_pin(&self.db.pool, executor_action)?
        {
            if env.original_worker.is_some() {
                return Err(ContainerError::Other(anyhow!(
                    "existing_native_owner_guard"
                )));
            }
            env.original_worker = Some(pin);
        }

        // Independent of routing/AutoSwitch. Telemetry failures cannot block
        // authorized work, alter permissions, or change existing ownership gates.
        let run_context = if paid_owner {
            let (effective_dir, resumed) = match executor_action.typ() {
                ExecutorActionType::CodingAgentInitialRequest(r) => {
                    (r.effective_dir(&current_dir), false)
                }
                ExecutorActionType::CodingAgentFollowUpRequest(r) => {
                    (r.effective_dir(&current_dir), true)
                }
                ExecutorActionType::ReviewRequest(r) => {
                    (r.effective_dir(&current_dir), r.session_id.is_some())
                }
                ExecutorActionType::ScriptRequest(_) => unreachable!(),
            };
            let root = current_dir.clone();
            let roots = repos
                .iter()
                .map(|repo| current_dir.join(&repo.name))
                .collect();
            let workspace_id = workspace.id;
            let session_id = execution_process.session_id;
            let execution_id = execution_process.id;
            match tokio::task::spawn_blocking(move || {
                crate::run_context::RunContext::start(
                    root,
                    roots,
                    effective_dir,
                    workspace_id,
                    session_id,
                    execution_id,
                    resumed,
                )
            })
            .await
            {
                Ok(Ok(context)) => Some(context),
                _ => {
                    tracing::warn!(%execution_id, "Run context unavailable; audit coverage is unknown");
                    None
                }
            }
        } else {
            None
        };

        if let Some(request) = admitted_request {
            // Recheck native ownership and policy after any asynchronous setup.
            self.execution_git_readiness(workspace, execution_process, json!({}))
                .await?;
            // Last check before the only paid spawn. Never enqueue/claim a
            // completed observation for a start rejected before this boundary.
            let report = self
                .invoke_preservation_helper("validate-admission", request.clone())
                .await;
            if report["state"] != "pending"
                || report["admission_validated"] != true
                || report["inventory_version"] != 1
            {
                return Err(ContainerError::ReadinessBlocked(json!({
                    "version":2,"readiness_version":1,"state":"blocked", "workspace":workspace.id,
                    "turn":execution_process.id,"code":"admission_changed", "action":"refresh_readiness_at_idle_checkpoint",
                    "provider_started":false,"coverage_verified":false,"evidence":report
                })));
            }
            // Check both admissions before the durable launch-intent row. The
            // final cheap check below also catches expiry during that SQL await;
            // an uncertain post-intent outcome stays held, never marked observed.
            services::services::provider_failover::before_provider_spawn(
                workspace.id,
                execution_process.session_id,
                executor_action,
            )?;
            if self.automatic_sync_enabled() {
                TurnGithubSync::enqueue(
                    &self.db.pool,
                    execution_process.id,
                    workspace.id,
                    &request.to_string(),
                )
                .await?;
            }
        }

        services::services::provider_failover::before_provider_spawn(
            workspace.id,
            execution_process.session_id,
            executor_action,
        )?;

        services::services::provider_admission::before_spawn(
            self,
            workspace.id,
            execution_process.session_id,
            executor_action,
        )
        .await?;

        // The sole normal spawn consumes task-local authority once. No restart
        // restores this context; the independent spent marker remains permanent.
        let fixed_launch = services::services::fixed_baseline::before_spawn(
            &self.db.pool,
            workspace.id,
            execution_process.id,
            executor_action,
        )
        .await
        .map_err(|e| ContainerError::Other(anyhow!(e)))?;
        if fixed_launch {
            let mut request =
                Self::preservation_request(workspace, execution_process, &repos, false);
            request["fixed_baseline_launch"] =
                json!({"historical_coverage_verified":false,"publication_authorized":false});
            TurnGithubSync::enqueue(
                &self.db.pool,
                execution_process.id,
                workspace.id,
                &request.to_string(),
            )
            .await?;
        }

        services::services::fixed_baseline::issue_spawn_once(
            workspace.id,
            execution_process.id,
            executor_action,
        )
        .map_err(|e| ContainerError::Other(anyhow!(e)))?;

        if !fixed_launch && env.original_worker.is_none() {
            env.graphify = graphify;
        }
        pending.disarm();
        // Create the child and stream, add to execution tracker with timeout
        let mut spawned = tokio::time::timeout(
            Duration::from_secs(30),
            executor_action.spawn(&current_dir, approvals_service, &env),
        )
        .await
        .map_err(|_| {
            ContainerError::Other(anyhow!(
                "Timeout: process took more than 30 seconds to start"
            ))
        })??;

        self.track_child_msgs_in_store(
            execution_process.id,
            execution_process.session_id,
            &mut spawned.child,
        )
        .await;

        if let Some(unit_name) = spawned.transient_unit_name.take() {
            self.add_transient_unit_name(execution_process.id, unit_name)
                .await;
        }

        let group_id = spawned.child.id();
        if self.automatic_sync_enabled()
            && let Some(group) = group_id
            && let Err(error) =
                TurnGithubSync::bind_group(&self.db.pool, execution_process.id, group).await
        {
            // The already spawned turn remains owned and tracked; an unbound job
            // cannot publish. Do not return here and orphan the active child.
            tracing::error!(%error, "Cannot bind checkpoint writer group; publication remains blocked");
        }
        self.add_child_to_store(execution_process.id, spawned.child)
            .await;
        if let Err(error) = services::services::fixed_baseline::after_tracked_spawn(
            &self.db.pool,
            execution_process.id,
        )
        .await
        {
            tracing::error!(%error, "Fixed child is tracked; uncertain acceptance remains held");
        }

        // Store cancellation token for graceful shutdown
        if let Some(cancel) = spawned.cancel {
            self.add_cancellation_token(execution_process.id, cancel)
                .await;
        }

        // Spawn unified exit monitor: watches OS exit and optional executor signal
        let hn = self.spawn_exit_monitor(
            &execution_process.id,
            spawned.exit_signal,
            group_id,
            run_context,
            env.graphify,
        );
        self.add_exit_monitor_handle(execution_process.id, hn).await;

        Ok(())
    }

    async fn stop_execution(
        &self,
        execution_process: &ExecutionProcess,
        status: ExecutionProcessStatus,
    ) -> Result<(), ContainerError> {
        // Persist user Stop before killing app-server, so a later ordinary
        // follow-up cannot silently reactivate the native goal.
        if let Err(error) =
            executors::executors::codex::client::AppServerClient::pause_execution_goal(
                execution_process.id,
            )
            .await
        {
            tracing::warn!(
                "Could not persist goal pause before stopping execution {}: {error}",
                execution_process.id
            );
        }
        let child = self
            .get_child_from_store(&execution_process.id)
            .await
            .ok_or_else(|| {
                ContainerError::Other(anyhow!("Child process not found for execution"))
            })?;
        let exit_code = if status == ExecutionProcessStatus::Completed {
            Some(0)
        } else {
            None
        };

        ExecutionProcess::update_completion(&self.db.pool, execution_process.id, status, exit_code)
            .await?;

        if let Some(unit_name) = self.take_transient_unit_name(&execution_process.id).await
            && let Err(e) = command::stop_transient_unit(&unit_name).await
        {
            tracing::warn!(
                "Failed to stop transient unit {} for execution {}: {}",
                unit_name,
                execution_process.id,
                e
            );
        }

        // Try graceful cancellation first, then force kill
        if let Some(cancel) = self.take_cancellation_token(&execution_process.id).await {
            cancel.cancel();

            // Wait for exit monitor to finish gracefully
            if let Some(monitor_handle) = self.take_exit_monitor_handle(&execution_process.id).await
            {
                match tokio::time::timeout(Duration::from_secs(5), monitor_handle).await {
                    Ok(_) => {
                        tracing::debug!("Process {} exited gracefully", execution_process.id);
                    }
                    Err(_) => {
                        tracing::debug!(
                            "Graceful shutdown timed out for process {}, force killing",
                            execution_process.id
                        );
                    }
                }
            }
        }

        {
            let mut child_guard = child.write().await;
            if let Err(e) = command::kill_process_group(&mut child_guard).await {
                tracing::error!(
                    "Failed to stop execution process {}: {}",
                    execution_process.id,
                    e
                );
                return Err(e);
            }
        }
        self.remove_child_from_store(&execution_process.id).await;

        // Mark the process finished in the MsgStore and wait for DB persistence
        let db_stream_handle = self.take_db_stream_handle(&execution_process.id).await;
        if let Some(msg) = self.msg_stores.write().await.remove(&execution_process.id) {
            msg.push_finished();
        }
        if let Some(handle) = db_stream_handle {
            let _ = tokio::time::timeout(Duration::from_secs(5), handle).await;
        }

        tracing::debug!(
            "Execution process {} stopped successfully",
            execution_process.id
        );

        // Record after-head commit OID (best-effort)
        self.update_after_head_commits(execution_process.id).await;

        Ok(())
    }

    async fn stream_diff(
        &self,
        workspace: &Workspace,
        stats_only: bool,
    ) -> Result<futures::stream::BoxStream<'static, Result<LogMsg, std::io::Error>>, ContainerError>
    {
        let workspace_repos =
            WorkspaceRepo::find_by_workspace_id(&self.db.pool, workspace.id).await?;
        let target_branches: HashMap<_, _> = workspace_repos
            .iter()
            .map(|wr| (wr.repo_id, wr.target_branch.clone()))
            .collect();

        let repositories =
            WorkspaceRepo::find_repos_for_workspace(&self.db.pool, workspace.id).await?;

        let mut streams = Vec::new();

        let container_ref = self.ensure_container_exists(workspace).await?;
        let workspace_root = PathBuf::from(container_ref);

        for repo in repositories {
            let worktree_path = workspace_root.join(&repo.name);
            let branch = &workspace.branch;

            let Some(target_branch) = target_branches.get(&repo.id) else {
                tracing::warn!(
                    "Skipping diff stream for repo {}: no target branch configured",
                    repo.name
                );
                continue;
            };

            let base_commit = match self
                .git()
                .get_base_commit(&repo.path, branch, target_branch)
            {
                Ok(c) => c,
                Err(e) => {
                    tracing::warn!(
                        "Skipping diff stream for repo {}: failed to get base commit: {}",
                        repo.name,
                        e
                    );
                    continue;
                }
            };

            let stream = self
                .create_live_diff_stream(diff_stream::DiffStreamArgs {
                    git_service: self.git().clone(),
                    db: self.db().clone(),
                    workspace_id: workspace.id,
                    repo_id: repo.id,
                    repo_path: repo.path.clone(),
                    worktree_path: worktree_path.clone(),
                    branch: branch.to_string(),
                    target_branch: target_branch.clone(),
                    base_commit: base_commit.clone(),
                    stats_only,
                    path_prefix: Some(repo.name.clone()),
                })
                .await?;

            streams.push(Box::pin(stream));
        }

        if streams.is_empty() {
            let idle_stream = futures::stream::once(async { Ok(LogMsg::Ready) })
                .chain(futures::stream::pending());
            return Ok(Box::pin(idle_stream));
        }

        // Merge all streams into one
        Ok(Box::pin(futures::stream::select_all(streams)))
    }

    async fn try_commit_changes(&self, ctx: &ExecutionContext) -> Result<bool, ContainerError> {
        if !matches!(
            ctx.execution_process.run_reason,
            ExecutionProcessRunReason::CodingAgent | ExecutionProcessRunReason::CleanupScript,
        ) {
            return Ok(false);
        }

        let message = self.get_commit_message(ctx).await;

        let container_ref = ctx
            .workspace
            .container_ref
            .as_ref()
            .ok_or_else(|| ContainerError::Other(anyhow!("Container reference not found")))?;
        let workspace_root = PathBuf::from(container_ref);

        let repos_with_changes = self.check_repos_for_changes(&workspace_root, &ctx.repos)?;
        if repos_with_changes.is_empty() {
            tracing::debug!("No changes to commit in any repository");
            return Ok(false);
        }

        Ok(self.commit_repos(repos_with_changes, &message))
    }

    /// Copy files from the original project directory to the worktree.
    /// Skips files that already exist at target with same size.
    async fn copy_project_files(
        &self,
        source_dir: &Path,
        target_dir: &Path,
        copy_files: &str,
    ) -> Result<(), ContainerError> {
        let source_dir = source_dir.to_path_buf();
        let target_dir = target_dir.to_path_buf();
        let copy_files = copy_files.to_string();

        tokio::time::timeout(
            std::time::Duration::from_secs(30),
            tokio::task::spawn_blocking(move || {
                copy::copy_project_files_impl(&source_dir, &target_dir, &copy_files)
            }),
        )
        .await
        .map_err(|_| ContainerError::Other(anyhow!("Copy project files timed out after 30s")))?
        .map_err(|e| ContainerError::Other(anyhow!("Copy files task failed: {e}")))?
    }

    async fn kill_all_running_processes(&self) -> Result<(), ContainerError> {
        tracing::info!("Killing all running processes");
        let running_processes = ExecutionProcess::find_running(&self.db.pool).await?;

        tracing::info!(
            "Found {} running processes to kill",
            running_processes.len()
        );

        for process in running_processes {
            tracing::info!(
                "Killing process: id={}, run_reason={:?}",
                process.id,
                process.run_reason
            );
            if let Err(error) = self
                .stop_execution(&process, ExecutionProcessStatus::Killed)
                .await
            {
                tracing::error!(
                    "Failed to cleanly kill running execution process {:?}: {:?}",
                    process,
                    error
                );
            } else {
                tracing::info!("Successfully killed process: id={}", process.id);
            }
        }

        Ok(())
    }
}
fn success_exit_status() -> std::process::ExitStatus {
    #[cfg(unix)]
    {
        use std::os::unix::process::ExitStatusExt;
        ExitStatusExt::from_raw(0)
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::ExitStatusExt;
        ExitStatusExt::from_raw(0)
    }
}

#[cfg(test)]
#[path = "github_sync_tests.rs"]
mod github_sync_tests;

#[cfg(test)]
#[path = "pre_worker_tests.rs"]
mod pre_worker_tests;

#[cfg(test)]
mod tests {
    use super::{LocalContainerService, process_using_path};

    #[test]
    fn workspace_config_content_includes_image_sharing_and_imports() {
        let imports = vec![
            "@repo-a/AGENTS.md".to_string(),
            "@repo-b/AGENTS.md".to_string(),
        ];

        let content = LocalContainerService::build_workspace_config_content(&imports);

        assert!(content.contains("## Sharing Images In Chat"));
        assert!(content.contains(".vibe-attachments/example.png"));
        assert!(content.contains("## Repository Instructions"));
        assert!(content.contains("@repo-a/AGENTS.md"));
        assert!(content.contains("@repo-b/AGENTS.md"));
    }

    #[test]
    fn detects_generated_workspace_config_without_treating_custom_files_as_generated() {
        assert!(LocalContainerService::is_generated_workspace_config(
            "@repo-a/AGENTS.md\n@repo-b/AGENTS.md\n",
            "AGENTS.md"
        ));
        assert!(LocalContainerService::is_generated_workspace_config(
            "",
            "AGENTS.md"
        ));
        assert!(!LocalContainerService::is_generated_workspace_config(
            "# Custom instructions\n@repo-a/AGENTS.md\n",
            "AGENTS.md"
        ));
        assert!(!LocalContainerService::is_generated_workspace_config(
            "@repo-a/CLAUDE.md\n",
            "AGENTS.md"
        ));
    }

    #[cfg(unix)]
    #[test]
    fn detects_process_cwd_inside_workspace_path() {
        use std::os::unix::fs::symlink;

        let temp = tempfile::tempdir().unwrap();
        let workspace = temp.path().join("workspace");
        let repo = workspace.join("repo");
        let proc_root = temp.path().join("proc");
        let process_dir = proc_root.join("1234");
        std::fs::create_dir_all(&repo).unwrap();
        std::fs::create_dir_all(&process_dir).unwrap();
        symlink(&repo, process_dir.join("cwd")).unwrap();

        assert_eq!(
            process_using_path(&workspace, &proc_root).as_deref(),
            Some("1234")
        );
    }
}
