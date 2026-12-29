use std::{
    collections::{HashMap, HashSet},
    path::{Path, PathBuf},
    pin::Pin,
    sync::Arc,
    task::{Context, Poll},
};

use anyhow::{Error as AnyhowError, anyhow};
use async_trait::async_trait;
use db::{
    DBService,
    models::{
        coding_agent_turn::{CodingAgentTurn, CreateCodingAgentTurn},
        execution_process::{
            CreateExecutionProcess, ExecutionContext, ExecutionProcess, ExecutionProcessError,
            ExecutionProcessRunReason, ExecutionProcessStatus,
        },
        execution_process_repo_state::{
            CreateExecutionProcessRepoState, ExecutionProcessRepoState,
        },
        merge::MergeStatus,
        pull_request::PullRequest,
        repo::Repo,
        scratch::DraftFollowUpData,
        session::{CreateSession, Session, SessionError},
        turn_github_sync::TurnGithubSync,
        workspace::{Workspace, WorkspaceError},
        workspace_repo::WorkspaceRepo,
    },
};
#[cfg(feature = "qa-mode")]
use executors::executors::qa_mock::QaMockExecutor;
#[cfg(not(feature = "qa-mode"))]
use executors::profile::ExecutorConfigs;
use executors::{
    actions::{
        ExecutorAction, ExecutorActionType,
        coding_agent_initial::CodingAgentInitialRequest,
        script::{ScriptContext, ScriptRequest, ScriptRequestLanguage},
    },
    executors::{BaseCodingAgent, ExecutorError, StandardCodingAgentExecutor},
    logs::{
        NormalizedEntry, NormalizedEntryError, NormalizedEntryType,
        utils::{
            ConversationPatch,
            patch::{fix_patch_ops, is_add_or_replace, patch_entry_path},
        },
    },
    profile::{ExecutorConfig, ExecutorProfileId},
};
use futures::{StreamExt, future, stream::BoxStream};
use git::{GitService, GitServiceError};
use json_patch::Patch;
use sqlx::Error as SqlxError;
use thiserror::Error;
use tokio::{
    sync::{RwLock, oneshot},
    task::JoinHandle,
};
use utils::{
    log_msg::LogMsg,
    msg_store::MsgStore,
    text::{git_branch_id, short_uuid},
};
use uuid::Uuid;
use worktree_manager::WorktreeError;

use crate::services::{execution_process, notification::NotificationService};
// Raw EOF ends the normalizers, not the derived patch stream. The latter
// closes only after the feeder and every normalizer release their store owner.
// Never interpret an old EOF using a later global completion flag.
fn historical_normalized_output(
    store: &Arc<MsgStore>,
) -> BoxStream<'static, Result<LogMsg, std::io::Error>> {
    let failed = store.replay_failure_flag();
    store
        .history_plus_stream_recoverable()
        .scan(HashSet::<String>::new(), move |sent_paths, msg| {
            future::ready(match msg {
                Ok(LogMsg::JsonPatch(patch)) => {
                    let patch = match patch_entry_path(&patch) {
                        Some(_) if is_add_or_replace(&patch) => fix_patch_ops(patch, sent_paths),
                        _ => patch,
                    };
                    Some(Some(Ok(LogMsg::JsonPatch(patch))))
                }
                Ok(LogMsg::Finished) => Some(None),
                Ok(_) => Some(None),
                Err(e) => Some(Some(Err(e))),
            })
        })
        .filter_map(future::ready)
        .chain(futures::stream::once(async move {
            if failed.load(std::sync::atomic::Ordering::Acquire) {
                Err(std::io::Error::other(
                    "Historical replay input was not fully consumed",
                ))
            } else {
                Ok::<_, std::io::Error>(LogMsg::Finished)
            }
        }))
        .boxed()
}

pub type ContainerRef = String;
const IMMEDIATE_PR_MERGE_CLEANUP_TARGET_BRANCH: &str = "staging";
const HISTORICAL_REPLAY_HISTORY_BYTES: usize = 4 * 1024 * 1024;
const HISTORICAL_REPLAY_CHANNEL_CAPACITY: usize = 1024;

// Raw EOF ends the normalizers, not the derived patch stream. The latter
// closes only after the feeder and every normalizer release their store owner.
// Never interpret an old EOF using a later global completion flag.

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ArchiveScriptStartOutcome {
    Started,
    NotConfigured,
    Deferred,
}

struct CancelOnDropStream {
    inner: BoxStream<'static, Result<LogMsg, std::io::Error>>,
    cancel_tx: Option<oneshot::Sender<()>>,
}

impl CancelOnDropStream {
    fn new(
        inner: BoxStream<'static, Result<LogMsg, std::io::Error>>,
        cancel_tx: oneshot::Sender<()>,
    ) -> Self {
        Self {
            inner,
            cancel_tx: Some(cancel_tx),
        }
    }
}

impl futures::Stream for CancelOnDropStream {
    type Item = Result<LogMsg, std::io::Error>;

    fn poll_next(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Option<Self::Item>> {
        self.inner.as_mut().poll_next(cx)
    }
}

fn codex_execution_limit_error_for_action(
    executor_action: &ExecutorAction,
) -> Option<ExecutorError> {
    if matches!(
        executor_action.base_executor(),
        Some(BaseCodingAgent::Codex)
    ) {
        executors::executors::codex::codex_execution_limit_error()
    } else {
        None
    }
}

impl Drop for CancelOnDropStream {
    fn drop(&mut self) {
        if let Some(cancel_tx) = self.cancel_tx.take() {
            let _ = cancel_tx.send(());
        }
    }
}

#[derive(Debug, Error)]
pub enum ContainerError {
    #[error("Storage response owner is already reserved")]
    StorageOwnerBusy,
    #[error("Storage response admission held: {0}")]
    StorageAdmissionDeferred(&'static str),
    #[error(transparent)]
    GitServiceError(#[from] GitServiceError),
    #[error(transparent)]
    Sqlx(#[from] SqlxError),
    #[error(transparent)]
    ExecutorError(#[from] ExecutorError),
    #[error(transparent)]
    Worktree(#[from] WorktreeError),
    #[error(transparent)]
    Workspace(#[from] WorkspaceError),
    #[error(transparent)]
    Session(#[from] SessionError),
    #[error(transparent)]
    ExecutionProcess(#[from] ExecutionProcessError),
    #[error("Io error: {0}")]
    Io(#[from] std::io::Error),
    #[error("Failed to kill process: {0}")]
    KillFailed(std::io::Error),
    #[error("Execution readiness blocked: {0}")]
    ReadinessBlocked(serde_json::Value),
    #[error(transparent)]
    Other(#[from] AnyhowError), // Catches any unclassified errors
}

impl ContainerError {
    pub fn is_execution_limit_reached(&self) -> bool {
        matches!(self, Self::StorageOwnerBusy)
            || matches!(self, Self::ExecutorError(err) if err.is_execution_limit_reached())
    }
}

#[async_trait]
pub trait ContainerService: Send + Sync {
    fn msg_stores(&self) -> &Arc<RwLock<HashMap<Uuid, Arc<MsgStore>>>>;

    fn db(&self) -> &DBService;

    fn git(&self) -> &GitService;

    fn notification_service(&self) -> &NotificationService;

    async fn touch(&self, workspace: &Workspace) -> Result<(), ContainerError>;

    async fn workspace_has_external_processes(&self, _workspace: &Workspace) -> bool {
        false
    }

    /// Git/ownership readiness only. Caller retains permission/toolchain/quota admission.
    /// Implementations must never start a provider while evaluating this contract.
    async fn execution_git_readiness(
        &self,
        workspace: &Workspace,
        execution: &ExecutionProcess,
        _context: serde_json::Value,
    ) -> Result<serde_json::Value, ContainerError> {
        Err(ContainerError::ReadinessBlocked(serde_json::json!({
            "version": 2, "readiness_version": 1, "state": "blocked",
            "workspace": workspace.id, "turn": execution.id,
            "code": "readiness_unsupported", "action": "adopt_matching_readiness_implementation",
            "provider_started": false, "coverage_verified": false
        })))
    }

    /// Zero-inference workspace/policy probe before semantic routing. No native
    /// history or successful admission may be invented for this proposed row.
    async fn pre_route_git_readiness(
        &self,
        workspace: &Workspace,
        _session: &Session,
        proposed_execution: Uuid,
        _executor_action: &ExecutorAction,
    ) -> Result<(), ContainerError> {
        if self.requires_git_admission_fence() {
            return Err(ContainerError::ReadinessBlocked(serde_json::json!({
                "version":2,"state":"blocked","workspace":workspace.id,"turn":proposed_execution,
                "code":"readiness_unsupported","action":"adopt_matching_readiness_implementation",
                "provider_started":false,"coverage_verified":false
            })));
        }
        Ok(())
    }

    /// Provider dispatch requires fresh existing preservation/process proof.
    /// Backends without that lifecycle support cannot silently accept the adapter.
    async fn verify_provider_checkpoint(
        &self,
        _checkpoint: &executors::provider_failover::Checkpoint,
    ) -> Result<(), ContainerError> {
        Err(ContainerError::Other(anyhow!(
            "Provider checkpoint verification unsupported"
        )))
    }

    /// Revalidate preserved source after the exact unspawned successor row exists.
    /// Unsupported backends must not ignore arbitrary running rows.
    async fn verify_provider_checkpoint_at(
        &self,
        checkpoint: &executors::provider_failover::Checkpoint,
        own: Option<Uuid>,
    ) -> Result<(), ContainerError> {
        if own.is_some() {
            return Err(ContainerError::Other(anyhow!(
                "checkpoint_successor_recheck_unsupported"
            )));
        }
        self.verify_provider_checkpoint(checkpoint).await
    }

    /// Defaults fail closed in deployments without an authoritative queue view.
    fn provider_continuation_queue_pending(&self, _session: Uuid) -> bool {
        true
    }

    /// Existing-provider continuation requires actual native/process/capture proof.
    /// Unsupported deployments fail closed rather than treating a DB idle row as proof.
    async fn verify_provider_continuation_boundary(
        &self,
        _workspace: &Workspace,
        _own: Option<Uuid>,
    ) -> Result<(), ContainerError> {
        Err(ContainerError::Other(anyhow!(
            "native_continuation_checkpoint_unsupported"
        )))
    }

    /// Trusted integration boundary. No request/model can submit successful Git,
    /// entitlement or budget booleans. Concrete Git/CU readers return
    /// known missing authoritative evidence is returned BEFORE any provider process/inference.
    async fn prepare_provider_activation(
        &self,
        execution: Uuid,
    ) -> Result<
        super::provider_failover::Activation,
        executors::provider_failover::readiness::Readiness,
    > {
        Err(super::provider_receipts::preparation(self, execution).await)
    }
    async fn prepare_provider_dispatch(
        &self,
        _work: &str,
        execution: Uuid,
    ) -> Result<
        super::provider_failover::DispatchRequest,
        executors::provider_failover::readiness::Readiness,
    > {
        Err(super::provider_receipts::preparation(self, execution).await)
    }
    async fn prepare_provider_completion(
        &self,
        execution: Uuid,
    ) -> Result<
        super::provider_failover::Completion,
        executors::provider_failover::readiness::Readiness,
    > {
        Err(super::provider_receipts::completion_preparation(self, execution).await)
    }
    async fn refresh_provider_readiness(
        &self,
        scope: &executors::provider_failover::readiness::Scope,
    ) -> Result<
        executors::provider_failover::readiness::Receipt,
        executors::provider_failover::readiness::Readiness,
    > {
        let execution = Uuid::parse_str(&scope.execution_id).map_err(|_| {
            executors::provider_failover::readiness::Readiness::Blocked {
                code: "ownership_changed".into(),
                action: "refresh_exact_owner_checkpoint".into(),
                provider_started: false,
            }
        })?;
        Err(super::provider_receipts::preparation(self, execution).await)
    }

    fn status_worktree_cleanup_enabled(&self) -> bool {
        true
    }

    fn workspace_to_current_dir(&self, workspace: &Workspace) -> PathBuf;

    async fn try_steer_active_turn(
        &self,
        _session: &Session,
        _data: &DraftFollowUpData,
    ) -> Result<bool, ContainerError> {
        Ok(false)
    }

    /// Explicit steering never selects a replacement execution or starts work.
    async fn steering_target(&self, _execution_id: Uuid) -> Option<(String, String)> {
        None
    }

    async fn steer_bound_turn(
        &self,
        _execution_id: Uuid,
        _thread_id: String,
        _turn_id: String,
        _message: String,
    ) -> Result<bool, ContainerError> {
        Ok(false)
    }

    async fn discover_executor_options(
        &self,
        executor_profile_id: ExecutorProfileId,
        session_id: Option<Uuid>,
        workspace_id: Option<Uuid>,
        repo_id: Option<Uuid>,
    ) -> Result<Option<BoxStream<'static, Patch>>, ContainerError> {
        let (workdir, repo_path) = if let Some(session_id) = session_id {
            let session = Session::find_by_id(&self.db().pool, session_id)
                .await?
                .ok_or(SqlxError::RowNotFound)?;

            if let Some(workspace_id) = workspace_id
                && session.workspace_id != workspace_id
            {
                return Err(ContainerError::Other(anyhow!(
                    "Session does not belong to workspace"
                )));
            }

            let workspace = Workspace::find_by_id(&self.db().pool, session.workspace_id)
                .await?
                .ok_or(SqlxError::RowNotFound)?;

            let container_ref = match workspace.container_ref.as_deref() {
                Some(container_ref) if !container_ref.is_empty() => container_ref,
                _ => &self.ensure_container_exists(&workspace).await?,
            };

            if container_ref.is_empty() {
                return Err(ContainerError::Other(anyhow!("Workspace path is empty")));
            }

            let workspace_path = PathBuf::from(container_ref);
            let workdir = match session.agent_working_dir.as_deref() {
                Some(dir) if !dir.is_empty() => Some(workspace_path.join(dir)),
                _ => Some(workspace_path),
            };

            let repos =
                WorkspaceRepo::find_repos_for_workspace(&self.db().pool, session.workspace_id)
                    .await
                    .unwrap_or_default();
            let repo_path = if repos.len() == 1 {
                Some(repos[0].path.clone())
            } else {
                None
            };

            (workdir, repo_path)
        } else if workspace_id.is_some() {
            return Err(ContainerError::Other(anyhow!(
                "session_id is required when workspace_id is provided"
            )));
        } else if let Some(repo_id) = repo_id {
            let repo = Repo::find_by_id(&self.db().pool, repo_id)
                .await
                .ok()
                .flatten()
                .map(|repo| repo.path);
            (None, repo)
        } else {
            (None, None)
        };

        #[cfg(feature = "qa-mode")]
        {
            let _ = executor_profile_id;
            let _ = workdir;
            let _ = repo_path;
            return Ok(None);
        }
        #[cfg(not(feature = "qa-mode"))]
        {
            let executor =
                ExecutorConfigs::get_cached().get_coding_agent_or_default(&executor_profile_id);

            // Spawn background task to refresh global cache for this executor
            let base_agent = executors::executors::BaseCodingAgent::from(&executor);
            executors::executors::utils::spawn_global_cache_refresh_for_agent(base_agent);

            let stream = executor
                .discover_options(workdir.as_deref(), repo_path.as_deref())
                .await?;
            Ok(Some(stream))
        }
    }

    async fn store_db_stream_handle(&self, id: Uuid, handle: JoinHandle<()>);

    async fn take_db_stream_handle(&self, id: &Uuid) -> Option<JoinHandle<()>>;

    async fn create(&self, workspace: &Workspace) -> Result<ContainerRef, ContainerError>;

    async fn kill_all_running_processes(&self) -> Result<(), ContainerError>;

    async fn delete_worktree(&self, workspace: &Workspace) -> Result<(), ContainerError>;

    async fn delete(&self, workspace: &Workspace) -> Result<(), ContainerError>;

    /// A context is finalized when
    /// - Always when the execution process has failed or been killed
    /// - Never when the run reason is DevServer
    /// - Never when a setup script has no next_action (parallel mode)
    /// - The next action is None (no follow-up actions)
    fn should_finalize(&self, ctx: &ExecutionContext) -> bool {
        // Never finalize DevServer processes
        if matches!(
            ctx.execution_process.run_reason,
            ExecutionProcessRunReason::DevServer
        ) {
            return false;
        }

        // Never finalize setup scripts without a next_action (parallel mode).
        // In sequential mode, setup scripts have next_action pointing to coding agent,
        // so they won't finalize anyway (handled by next_action.is_none() check below).
        let action = ctx.execution_process.executor_action().unwrap();
        if matches!(
            ctx.execution_process.run_reason,
            ExecutionProcessRunReason::SetupScript
        ) && action.next_action.is_none()
        {
            return false;
        }

        // Always finalize failed or killed executions, regardless of next action
        if matches!(
            ctx.execution_process.status,
            ExecutionProcessStatus::Failed | ExecutionProcessStatus::Killed
        ) {
            return true;
        }

        // Otherwise, finalize only if no next action
        action.next_action.is_none()
    }

    /// Finalize workspace execution by sending notifications
    async fn finalize_task(&self, ctx: &ExecutionContext) {
        // Skip notification if process was intentionally killed by user
        if matches!(ctx.execution_process.status, ExecutionProcessStatus::Killed) {
            return;
        }

        let workspace_name = ctx
            .workspace
            .name
            .as_deref()
            .unwrap_or(&ctx.workspace.branch);
        if !matches!(
            ctx.execution_process.status,
            ExecutionProcessStatus::Completed | ExecutionProcessStatus::Failed
        ) {
            tracing::warn!(
                "Tried to notify workspace completion for {} but process is still running!",
                ctx.workspace.id
            );
            return;
        }

        let latest_summary =
            match CodingAgentTurn::find_latest_by_session_id(&self.db().pool, ctx.session.id).await
            {
                Ok(turn) => turn.and_then(|turn| turn.summary),
                Err(error) => {
                    tracing::warn!(
                        execution_process_id = %ctx.execution_process.id,
                        ?error,
                        "failed to load coding agent turn summary for completion notification"
                    );
                    None
                }
            };
        let agent_label = match ExecutionProcess::latest_executor_profile_for_session(
            &self.db().pool,
            ctx.session.id,
        )
        .await
        {
            Ok(Some(profile_id)) => Some(profile_id.to_string()),
            Ok(None) => None,
            Err(error) => {
                tracing::warn!(
                    execution_process_id = %ctx.execution_process.id,
                    ?error,
                    "failed to load executor profile for completion notification"
                );
                None
            }
        };

        self.notification_service()
            .notify_workspace_turn_completion(
                workspace_name,
                &ctx.execution_process.status,
                agent_label.as_deref(),
                latest_summary.as_deref(),
                ctx.workspace.id,
            )
            .await;
    }

    async fn notify_agent_turn_completion(&self, ctx: &ExecutionContext) {
        if !matches!(
            ctx.execution_process.run_reason,
            ExecutionProcessRunReason::CodingAgent
        ) || matches!(ctx.execution_process.status, ExecutionProcessStatus::Killed)
        {
            return;
        }

        let workspace_name = ctx
            .workspace
            .name
            .as_deref()
            .unwrap_or(&ctx.workspace.branch);
        let title = format!("Agent Turn Finished: {}", workspace_name);
        let status = match ctx.execution_process.status {
            ExecutionProcessStatus::Completed => "completed",
            ExecutionProcessStatus::Failed => "failed",
            _ => return,
        };
        let message = format!(
            "Workspace: {}\nBranch: {}\nExecutor: {}\nStatus: {}\nExit code: {}",
            workspace_name,
            ctx.workspace.branch,
            ctx.session.executor.as_deref().unwrap_or("unknown"),
            status,
            ctx.execution_process
                .exit_code
                .map(|code| code.to_string())
                .unwrap_or_else(|| "none".to_string())
        );

        self.notification_service()
            .notify_turn_completion_ntfy(&title, &message)
            .await;
    }

    /// Only a concrete backend with access to the complete registry can attest absence.
    async fn worker_absence_verified(&self, _execution: Uuid, _session: Uuid) -> bool {
        false
    }

    /// Cleanup executions marked as running in the db, call at startup
    async fn cleanup_orphan_executions(&self) -> Result<(), ContainerError> {
        let running_processes = ExecutionProcess::find_running(&self.db().pool).await?;
        for process in running_processes {
            if process.run_reason == ExecutionProcessRunReason::CodingAgent
                && super::pre_worker::at_startup(self, process.id).await?
            {
                continue;
            }
            tracing::info!(
                "Found orphaned execution process {} for session {}",
                process.id,
                process.session_id
            );
            // Update the execution process status first
            if let Err(e) = ExecutionProcess::update_completion(
                &self.db().pool,
                process.id,
                ExecutionProcessStatus::Failed,
                None, // No exit code for orphaned processes
            )
            .await
            {
                tracing::error!(
                    "Failed to update orphaned execution process {} status: {}",
                    process.id,
                    e
                );
                continue;
            }
            // Capture after-head commit OID per repository
            if let Ok(ctx) = ExecutionProcess::load_context(&self.db().pool, process.id).await
                && let Some(ref container_ref) = ctx.workspace.container_ref
            {
                let workspace_root = PathBuf::from(container_ref);
                for repo in &ctx.repos {
                    let repo_path = workspace_root.join(&repo.name);
                    if let Ok(head) = self.git().get_head_info(&repo_path)
                        && let Err(err) = ExecutionProcessRepoState::update_after_head_commit(
                            &self.db().pool,
                            process.id,
                            repo.id,
                            &head.oid,
                        )
                        .await
                    {
                        tracing::warn!(
                            "Failed to update after_head_commit for repo {} on process {}: {}",
                            repo.id,
                            process.id,
                            err
                        );
                    }
                }
            }
            // Process marked as failed
            tracing::info!("Marked orphaned execution process {} as failed", process.id);
        }
        Ok(())
    }

    /// Backfill before_head_commit for legacy execution processes.
    /// Rules:
    /// - If a process has after_head_commit and missing before_head_commit,
    ///   then set before_head_commit to the previous process's after_head_commit.
    /// - If there is no previous process, set before_head_commit to the base branch commit.
    async fn backfill_before_head_commits(&self) -> Result<(), ContainerError> {
        let pool = &self.db().pool;
        let rows = ExecutionProcess::list_missing_before_context(pool).await?;
        for row in rows {
            // Skip if no after commit at all (shouldn't happen due to WHERE)
            // Prefer previous process after-commit if present
            let mut before = row.prev_after_head_commit.clone();

            // Fallback to base branch commit OID
            if before.is_none() {
                let repo_path = std::path::Path::new(row.repo_path.as_deref().unwrap_or_default());
                match self
                    .git()
                    .get_branch_oid(repo_path, row.target_branch.as_str())
                {
                    Ok(oid) => before = Some(oid),
                    Err(e) => {
                        tracing::warn!(
                            "Backfill: Failed to resolve base branch OID for workspace {} (branch {}): {}",
                            row.workspace_id,
                            row.target_branch,
                            e
                        );
                    }
                }
            }

            if let Some(before_oid) = before
                && let Err(e) = ExecutionProcessRepoState::update_before_head_commit(
                    pool,
                    row.id,
                    row.repo_id,
                    &before_oid,
                )
                .await
            {
                tracing::warn!(
                    "Backfill: Failed to update before_head_commit for process {}: {}",
                    row.id,
                    e
                );
            }
        }

        Ok(())
    }

    /// Backfill repo names that were migrated with a sentinel placeholder.
    /// Also backfills dev_script_working_dir and agent_working_dir for single-repo projects.
    async fn backfill_repo_names(&self) -> Result<(), ContainerError> {
        let pool = &self.db().pool;
        let repos = Repo::list_needing_name_fix(pool).await?;

        if repos.is_empty() {
            return Ok(());
        }

        tracing::info!("Backfilling {} repo names", repos.len());

        for repo in repos {
            let name = repo
                .path
                .file_name()
                .and_then(|n| n.to_str())
                .unwrap_or(&repo.id.to_string())
                .to_string();

            Repo::update_name(pool, repo.id, &name, &name).await?;
        }

        Ok(())
    }

    fn cleanup_actions_for_repos(&self, repos: &[Repo]) -> Option<ExecutorAction> {
        let repos_with_cleanup: Vec<_> = repos
            .iter()
            .filter(|r| r.cleanup_script.is_some())
            .collect();

        if repos_with_cleanup.is_empty() {
            return None;
        }

        let mut iter = repos_with_cleanup.iter();
        let first = iter.next()?;
        let mut root_action = ExecutorAction::new(
            ExecutorActionType::ScriptRequest(ScriptRequest {
                script: first.cleanup_script.clone().unwrap(),
                language: ScriptRequestLanguage::Bash,
                context: ScriptContext::CleanupScript,
                working_dir: Some(first.name.clone()),
            }),
            None,
        );

        for repo in iter {
            root_action = root_action.append_action(ExecutorAction::new(
                ExecutorActionType::ScriptRequest(ScriptRequest {
                    script: repo.cleanup_script.clone().unwrap(),
                    language: ScriptRequestLanguage::Bash,
                    context: ScriptContext::CleanupScript,
                    working_dir: Some(repo.name.clone()),
                }),
                None,
            ));
        }

        Some(root_action)
    }

    fn archive_actions_for_repos(&self, repos: &[Repo]) -> Option<ExecutorAction> {
        let repos_with_archive: Vec<_> = repos
            .iter()
            .filter(|r| r.archive_script.is_some())
            .collect();

        if repos_with_archive.is_empty() {
            return None;
        }

        let mut iter = repos_with_archive.iter();
        let first = iter.next()?;
        let mut root_action = ExecutorAction::new(
            ExecutorActionType::ScriptRequest(ScriptRequest {
                script: first.archive_script.clone().unwrap(),
                language: ScriptRequestLanguage::Bash,
                context: ScriptContext::ArchiveScript,
                working_dir: Some(first.name.clone()),
            }),
            None,
        );

        for repo in iter {
            root_action = root_action.append_action(ExecutorAction::new(
                ExecutorActionType::ScriptRequest(ScriptRequest {
                    script: repo.archive_script.clone().unwrap(),
                    language: ScriptRequestLanguage::Bash,
                    context: ScriptContext::ArchiveScript,
                    working_dir: Some(repo.name.clone()),
                }),
                None,
            ));
        }

        Some(root_action)
    }

    /// Attempts to run the archive script for a workspace if configured.
    async fn try_run_archive_script(
        &self,
        workspace_id: Uuid,
    ) -> Result<ArchiveScriptStartOutcome, ContainerError> {
        let pool = &self.db().pool;
        let workspace = Workspace::find_by_id(pool, workspace_id)
            .await?
            .ok_or(ContainerError::Other(anyhow!("Workspace not found")))?;
        if ExecutionProcess::has_running_non_dev_server_processes_for_workspace(pool, workspace.id)
            .await
            .unwrap_or(true)
        {
            tracing::info!(
                "Deferring archive script for workspace {} while a non-development execution is running",
                workspace.id
            );
            return Ok(ArchiveScriptStartOutcome::Deferred);
        }
        self.ensure_container_exists(&workspace).await.map_err(|error| {
            tracing::error!(
                "Could not ensure workspace {} exists before running its archive script; cleanup remains pending: {}",
                workspace.id,
                error
            );
            error
        })?;
        let repos = WorkspaceRepo::find_repos_for_workspace(pool, workspace.id).await?;
        let Some(action) = self.archive_actions_for_repos(&repos) else {
            tracing::debug!(
                "No repository archive script is configured for workspace {}",
                workspace.id
            );
            return Ok(ArchiveScriptStartOutcome::NotConfigured);
        };
        let session = match Session::find_latest_by_workspace_id(pool, workspace.id).await? {
            Some(s) => s,
            None => {
                Session::create(
                    pool,
                    &CreateSession {
                        executor: None,
                        name: None,
                    },
                    Uuid::new_v4(),
                    workspace.id,
                )
                .await?
            }
        };
        self.start_execution(
            &workspace,
            &session,
            &action,
            &ExecutionProcessRunReason::ArchiveScript,
        )
        .await?;

        tracing::info!("Started archive script for workspace {}", workspace.id);

        Ok(ArchiveScriptStartOutcome::Started)
    }

    /// Archive a workspace: set archived flag, stop running dev servers, and run archive script.
    async fn archive_workspace(&self, workspace_id: Uuid) -> Result<(), ContainerError> {
        let pool = &self.db().pool;

        Workspace::set_archived(pool, workspace_id, true).await?;

        // Stop running dev servers
        if let Ok(dev_servers) =
            ExecutionProcess::find_running_dev_servers_by_workspace(pool, workspace_id).await
        {
            for dev_server in dev_servers {
                if let Err(e) = self
                    .stop_execution(&dev_server, ExecutionProcessStatus::Killed)
                    .await
                {
                    tracing::error!(
                        "Failed to stop dev server {} for workspace {}: {}",
                        dev_server.id,
                        workspace_id,
                        e
                    );
                }
            }
        }

        // Run archive script (silently skips if not configured)
        if let Err(e) = self.try_run_archive_script(workspace_id).await {
            tracing::error!(
                "Failed to run archive script for workspace {}: {}",
                workspace_id,
                e
            );
        }

        Ok(())
    }

    /// Delete an archived workspace worktree immediately when no non-dev
    /// processes are still running.
    async fn maybe_delete_archived_worktree_if_safe(
        &self,
        workspace_id: Uuid,
    ) -> Result<(), ContainerError> {
        if !self.status_worktree_cleanup_enabled() {
            tracing::info!(
                "Status-triggered worktree cleanup is disabled for this VK instance; workspace {} remains pending",
                workspace_id
            );
            return Ok(());
        }

        let pool = &self.db().pool;
        let Some(workspace) = Workspace::find_by_id(pool, workspace_id).await? else {
            return Ok(());
        };

        if !workspace.archived || workspace.worktree_deleted {
            return Ok(());
        }

        if ExecutionProcess::has_running_non_dev_server_processes_for_workspace(pool, workspace.id)
            .await
            .unwrap_or(true)
        {
            tracing::info!(
                "Deferring archived worktree cleanup for workspace {} while a non-development execution is running",
                workspace.id
            );
            return Ok(());
        }

        if self.workspace_has_external_processes(&workspace).await {
            tracing::info!(
                "Deferring archived worktree cleanup for workspace {} because a host process is still using its path",
                workspace.id
            );
            return Ok(());
        }

        if !self.is_container_clean(&workspace).await? {
            tracing::error!(
                "Refusing to remove archived worktree for workspace {} because it contains uncommitted or untracked files; cleanup remains pending",
                workspace.id
            );
            return Ok(());
        }

        self.delete(&workspace).await?;
        Workspace::clear_worktree_cleanup_request(pool, workspace.id).await?;
        tracing::info!(
            "Successfully removed archived worktree for workspace {}",
            workspace.id
        );
        Ok(())
    }

    /// Reconsider an archived workspace after an execution finishes. Status-triggered
    /// archival can be deferred while an agent or script is active, so the final
    /// relevant process must resume the archive-script-and-delete lifecycle.
    async fn retry_archived_workspace_cleanup_after_execution(
        &self,
        workspace_id: Uuid,
        completed_run_reason: &ExecutionProcessRunReason,
    ) -> Result<(), ContainerError> {
        if !self.status_worktree_cleanup_enabled() {
            return Ok(());
        }

        let pool = &self.db().pool;
        let Some(workspace) = Workspace::find_by_id(pool, workspace_id).await? else {
            return Ok(());
        };

        if !Workspace::has_worktree_cleanup_request(pool, workspace.id).await? {
            return Ok(());
        }

        if !workspace.archived || workspace.worktree_deleted {
            return Ok(());
        }

        if ExecutionProcess::has_running_non_dev_server_processes_for_workspace(pool, workspace.id)
            .await
            .unwrap_or(true)
        {
            tracing::info!(
                "Archived workspace {} remains active after {:?} completion; cleanup will be retried by the final execution",
                workspace.id,
                completed_run_reason
            );
            return Ok(());
        }

        let repos = WorkspaceRepo::find_repos_for_workspace(pool, workspace.id).await?;
        if self.archive_actions_for_repos(&repos).is_some() {
            let latest_archive = ExecutionProcess::find_latest_by_workspace_and_run_reason(
                pool,
                workspace.id,
                &ExecutionProcessRunReason::ArchiveScript,
            )
            .await?;
            let archive_succeeded = latest_archive.as_ref().is_some_and(|process| {
                process.status == ExecutionProcessStatus::Completed
                    && process.created_at >= workspace.updated_at
            });

            if !archive_succeeded {
                if matches!(
                    completed_run_reason,
                    ExecutionProcessRunReason::ArchiveScript
                ) {
                    tracing::error!(
                        "Archive script did not complete successfully for workspace {}; worktree cleanup remains pending for periodic retry",
                        workspace.id
                    );
                    return Ok(());
                }
                if matches!(
                    self.try_run_archive_script(workspace.id).await?,
                    ArchiveScriptStartOutcome::Deferred
                ) {
                    return Ok(());
                }
                return Ok(());
            }
        }

        self.maybe_delete_archived_worktree_if_safe(workspace.id)
            .await
    }

    /// Delete the workspace worktree immediately when a merged PR into `staging`
    /// has archived the workspace and no non-dev processes are still running.
    async fn maybe_delete_archived_worktree_for_merged_staging_pr(
        &self,
        workspace_id: Uuid,
    ) -> Result<(), ContainerError> {
        let pool = &self.db().pool;
        let Some(workspace) = Workspace::find_by_id(pool, workspace_id).await? else {
            return Ok(());
        };

        let pull_requests = PullRequest::find_by_workspace_id(pool, workspace.id).await?;
        if !has_merged_pr_to_target_branch(&pull_requests, IMMEDIATE_PR_MERGE_CLEANUP_TARGET_BRANCH)
        {
            return Ok(());
        }

        self.maybe_delete_archived_worktree_if_safe(workspace_id)
            .await
    }

    fn setup_actions_for_repos(&self, repos: &[Repo]) -> Option<ExecutorAction> {
        let repos_with_setup: Vec<_> = repos.iter().filter(|r| r.setup_script.is_some()).collect();

        if repos_with_setup.is_empty() {
            return None;
        }

        let mut iter = repos_with_setup.iter();
        let first = iter.next()?;
        let mut root_action = ExecutorAction::new(
            ExecutorActionType::ScriptRequest(ScriptRequest {
                script: first.setup_script.clone().unwrap(),
                language: ScriptRequestLanguage::Bash,
                context: ScriptContext::SetupScript,
                working_dir: Some(first.name.clone()),
            }),
            None,
        );

        for repo in iter {
            root_action = root_action.append_action(ExecutorAction::new(
                ExecutorActionType::ScriptRequest(ScriptRequest {
                    script: repo.setup_script.clone().unwrap(),
                    language: ScriptRequestLanguage::Bash,
                    context: ScriptContext::SetupScript,
                    working_dir: Some(repo.name.clone()),
                }),
                None,
            ));
        }

        Some(root_action)
    }

    fn setup_action_for_repo(repo: &Repo) -> Option<ExecutorAction> {
        repo.setup_script.as_ref().map(|script| {
            ExecutorAction::new(
                ExecutorActionType::ScriptRequest(ScriptRequest {
                    script: script.clone(),
                    language: ScriptRequestLanguage::Bash,
                    context: ScriptContext::SetupScript,
                    working_dir: Some(repo.name.clone()),
                }),
                None,
            )
        })
    }

    fn build_sequential_setup_chain(
        repos: &[&Repo],
        next_action: ExecutorAction,
    ) -> ExecutorAction {
        let mut chained = next_action;
        for repo in repos.iter().rev() {
            if let Some(script) = &repo.setup_script {
                chained = ExecutorAction::new(
                    ExecutorActionType::ScriptRequest(ScriptRequest {
                        script: script.clone(),
                        language: ScriptRequestLanguage::Bash,
                        context: ScriptContext::SetupScript,
                        working_dir: Some(repo.name.clone()),
                    }),
                    Some(Box::new(chained)),
                );
            }
        }
        chained
    }

    /// Reset a session to a specific process: restore worktrees, stop processes, drop later processes.
    async fn reset_session_to_process(
        &self,
        session_id: Uuid,
        target_process_id: Uuid,
        perform_git_reset: bool,
        force_when_dirty: bool,
    ) -> Result<(), ContainerError> {
        let bound_session = Session::find_by_id(&self.db().pool, session_id)
            .await?
            .ok_or_else(|| ContainerError::Other(anyhow!("Session not found")))?;
        super::provider_admission::before_start(self, bound_session.workspace_id, session_id)
            .await?;

        let pool = &self.db().pool;

        let process = ExecutionProcess::find_by_id(pool, target_process_id)
            .await?
            .ok_or_else(|| ContainerError::Other(anyhow!("Process not found")))?;
        if process.session_id != session_id {
            return Err(ContainerError::Other(anyhow!(
                "Process does not belong to this session"
            )));
        }

        let session = Session::find_by_id(pool, session_id)
            .await?
            .ok_or_else(|| ContainerError::Other(anyhow!("Session not found")))?;
        let workspace = Workspace::find_by_id(pool, session.workspace_id)
            .await?
            .ok_or_else(|| ContainerError::Other(anyhow!("Workspace not found")))?;

        // Keep this guard even with scheduling disabled: a retained obligation
        // cannot be discarded by rollback, manual reset, or follow-up retry.
        if TurnGithubSync::has_unobserved(pool, workspace.id).await? {
            return Err(ContainerError::Other(anyhow!(
                "Completed-turn observation is unproven; original obligation retained. Reset requires scoped reconciliation."
            )));
        }

        let repos = WorkspaceRepo::find_repos_for_workspace(pool, workspace.id).await?;
        let repo_states =
            ExecutionProcessRepoState::find_by_execution_process_id(pool, target_process_id)
                .await?;

        let container_ref = self.ensure_container_exists(&workspace).await?;
        let workspace_dir = std::path::PathBuf::from(container_ref);
        let is_dirty = self
            .is_container_clean(&workspace)
            .await
            .map(|is_clean| !is_clean)
            .unwrap_or(false);

        for repo in &repos {
            let repo_state = repo_states.iter().find(|s| s.repo_id == repo.id);
            let target_oid = match repo_state.and_then(|s| s.before_head_commit.clone()) {
                Some(oid) => Some(oid),
                None => {
                    ExecutionProcess::find_prev_after_head_commit(
                        pool,
                        session_id,
                        target_process_id,
                        repo.id,
                    )
                    .await?
                }
            };

            let worktree_path = workspace_dir.join(&repo.name);
            if let Some(oid) = target_oid {
                self.git().reconcile_worktree_to_commit(
                    &worktree_path,
                    &oid,
                    git::WorktreeResetOptions::new(
                        perform_git_reset,
                        force_when_dirty,
                        is_dirty,
                        perform_git_reset,
                    ),
                );
            }
        }

        self.try_stop(&workspace, false).await;
        ExecutionProcess::drop_at_and_after(pool, session_id, target_process_id).await?;

        Ok(())
    }

    async fn try_stop(&self, workspace: &Workspace, include_dev_server: bool) {
        // stop execution processes for this workspace's sessions
        let sessions = match Session::find_by_workspace_id(&self.db().pool, workspace.id).await {
            Ok(s) => s,
            Err(_) => return,
        };

        for session in sessions {
            if let Ok(processes) =
                ExecutionProcess::find_by_session_id(&self.db().pool, session.id, false).await
            {
                for process in processes {
                    // Skip dev server processes unless explicitly included
                    if !include_dev_server
                        && process.run_reason == ExecutionProcessRunReason::DevServer
                    {
                        continue;
                    }
                    if process.status == ExecutionProcessStatus::Running {
                        self.stop_execution(&process, ExecutionProcessStatus::Killed)
                            .await
                            .unwrap_or_else(|e| {
                                tracing::debug!(
                                    "Failed to stop execution process {} for workspace {}: {}",
                                    process.id,
                                    workspace.id,
                                    e
                                );
                            });
                    }
                }
            }
        }
    }

    async fn ensure_container_exists(
        &self,
        workspace: &Workspace,
    ) -> Result<ContainerRef, ContainerError>;

    async fn is_container_clean(&self, workspace: &Workspace) -> Result<bool, ContainerError>;

    /// Keep native repository capture and protected paid spawn under one admission fence.
    fn requires_git_admission_fence(&self) -> bool {
        false
    }

    async fn start_execution_inner(
        &self,
        workspace: &Workspace,
        execution_process: &ExecutionProcess,
        executor_action: &ExecutorAction,
        pending: &mut db::models::execution_process::PendingLaunch,
    ) -> Result<(), ContainerError>;

    async fn stop_execution(
        &self,
        execution_process: &ExecutionProcess,
        status: ExecutionProcessStatus,
    ) -> Result<(), ContainerError>;

    async fn try_commit_changes(&self, ctx: &ExecutionContext) -> Result<bool, ContainerError>;

    async fn copy_project_files(
        &self,
        source_dir: &Path,
        target_dir: &Path,
        copy_files: &str,
    ) -> Result<(), ContainerError>;

    /// Stream diff updates as LogMsg for WebSocket endpoints.
    async fn stream_diff(
        &self,
        workspace: &Workspace,
        stats_only: bool,
    ) -> Result<futures::stream::BoxStream<'static, Result<LogMsg, std::io::Error>>, ContainerError>;

    /// Fetch the MsgStore for a given execution ID, panicking if missing.
    async fn get_msg_store_by_id(&self, uuid: &Uuid) -> Option<Arc<MsgStore>> {
        let map = self.msg_stores().read().await;
        map.get(uuid).cloned()
    }

    async fn git_branch_prefix(&self) -> String;

    async fn git_branch_from_workspace(&self, workspace_id: &Uuid, task_title: &str) -> String {
        let task_title_id = git_branch_id(task_title);
        let prefix = self.git_branch_prefix().await;

        if prefix.is_empty() {
            format!("{}-{}", short_uuid(workspace_id), task_title_id)
        } else {
            format!("{}/{}-{}", prefix, short_uuid(workspace_id), task_title_id)
        }
    }

    async fn stream_raw_logs(
        &self,
        id: &Uuid,
    ) -> Option<futures::stream::BoxStream<'static, Result<LogMsg, std::io::Error>>> {
        let process_status = ExecutionProcess::find_by_id(&self.db().pool, *id)
            .await
            .ok()
            .flatten()
            .map(|process| process.status);

        if let Some(store) = self.get_msg_store_by_id(id).await {
            // Keep using the live in-memory store while the process is still
            // running. Once it finishes, replay from a finite snapshot instead
            // of subscribing to a potentially stale store forever.
            if matches!(process_status, Some(ExecutionProcessStatus::Running)) {
                return Some(
                    store
                        .history_plus_stream_recoverable()
                        .filter(|msg| {
                            future::ready(matches!(
                                msg,
                                Ok(LogMsg::Stdout(..) | LogMsg::Stderr(..) | LogMsg::Finished)
                            ))
                        })
                        .boxed(),
                );
            }

            let history = store.get_history();
            if !history.is_empty() {
                let stream = futures::stream::iter(
                    history
                        .into_iter()
                        .filter(|m| matches!(m, LogMsg::Stdout(_) | LogMsg::Stderr(_)))
                        .chain(std::iter::once(LogMsg::Finished))
                        .map(Ok::<_, std::io::Error>),
                )
                .boxed();

                return Some(stream);
            }
        }

        execution_process::stream_raw_log_messages(&self.db().pool, *id)
            .await
            .map(|stream| {
                stream
                    .filter_map(|msg| async move {
                        match msg {
                            Ok(LogMsg::Stdout(content)) => Some(Ok(LogMsg::Stdout(content))),
                            Ok(LogMsg::Stderr(content)) => Some(Ok(LogMsg::Stderr(content))),
                            Ok(LogMsg::Finished) => None,
                            Ok(_) => None,
                            Err(err) => Some(Err(err)),
                        }
                    })
                    .chain(futures::stream::once(async {
                        Ok::<_, std::io::Error>(LogMsg::Finished)
                    }))
                    .boxed()
            })
    }

    async fn stream_normalized_logs(
        &self,
        id: &Uuid,
    ) -> Option<futures::stream::BoxStream<'static, Result<LogMsg, std::io::Error>>> {
        let archive_custody =
            match super::workspace_archive::runtime::execution_readable(&self.db().pool, *id).await
            {
                Ok(guard) => guard,
                Err(error) => {
                    return Some(
                        futures::stream::once(async move {
                            Err(std::io::Error::other(error.to_string()))
                        })
                        .boxed(),
                    );
                }
            };
        let process_status = ExecutionProcess::find_by_id(&self.db().pool, *id)
            .await
            .ok()
            .flatten()
            .map(|process| process.status);

        if let Some(store) = self.get_msg_store_by_id(id).await {
            // Running processes should continue streaming live normalized
            // patches. Finished processes must replay from a finite snapshot so
            // callers do not hang on a store that never closes.
            if matches!(process_status, Some(ExecutionProcessStatus::Running)) {
                return Some(
                    store
                        .history_plus_stream_recoverable() // BoxStream<Result<LogMsg, io::Error>>
                        .filter(|msg| future::ready(matches!(msg, Ok(LogMsg::JsonPatch(..)))))
                        .chain(futures::stream::once(async {
                            Ok::<_, std::io::Error>(LogMsg::Finished)
                        }))
                        .boxed(),
                );
            }

            let history = store.get_history();
            if !history.is_empty() {
                let stream = futures::stream::iter(
                    history
                        .into_iter()
                        .filter(|msg| matches!(msg, LogMsg::JsonPatch(_)))
                        .map(Ok::<_, std::io::Error>),
                )
                .chain(futures::stream::once(async {
                    Ok::<_, std::io::Error>(LogMsg::Finished)
                }))
                .boxed();

                return Some(stream);
            }
        }

        let process = match ExecutionProcess::find_by_id(&self.db().pool, *id).await {
            Ok(Some(process)) => process,
            Ok(None) => {
                tracing::error!("No execution process found for ID: {}", id);
                return None;
            }
            Err(e) => {
                tracing::error!("Failed to fetch execution process {}: {}", id, e);
                return None;
            }
        };

        // Get the workspace to determine correct directory
        let (workspace, _session) =
            match process.parent_workspace_and_session(&self.db().pool).await {
                Ok(Some((workspace, session))) => (workspace, session),
                Ok(None) => {
                    tracing::error!(
                        "No workspace/session found for session ID: {}",
                        process.session_id
                    );
                    return None;
                }
                Err(e) => {
                    tracing::error!(
                        "Failed to fetch workspace for session {}: {}",
                        process.session_id,
                        e
                    );
                    return None;
                }
            };

        let current_dir = self.workspace_to_current_dir(&workspace);

        let executor_action = if let Ok(executor_action) = process.executor_action() {
            executor_action
        } else {
            tracing::error!(
                "Failed to parse executor action: {:?}",
                process.executor_action()
            );
            return None;
        };

        let raw_stream = execution_process::stream_raw_log_messages(&self.db().pool, *id).await?;

        // Historical replays should start emitting patches immediately, but
        // they must stay bounded. Large finished transcripts can be opened from
        // several browser tabs, and an uncapped temporary store can retain
        // enough replay data to wedge the local server.
        let replay_input = executor_action.base_executor() == Some(BaseCodingAgent::Codex);
        let temp_store = Arc::new(if replay_input {
            MsgStore::with_replay_input(
                HISTORICAL_REPLAY_HISTORY_BYTES,
                HISTORICAL_REPLAY_CHANNEL_CAPACITY,
                32,
            )
        } else {
            MsgStore::with_limits(
                HISTORICAL_REPLAY_HISTORY_BYTES,
                HISTORICAL_REPLAY_CHANNEL_CAPACITY,
            )
        });
        let (cancel_tx, mut cancel_rx) = oneshot::channel::<()>();
        // Subscribe before either producer can publish or evict a patch.
        let stream = historical_normalized_output(&temp_store);

        // Spawn normalizer on populated store and collect JoinHandles
        let handles = match executor_action.typ() {
            ExecutorActionType::CodingAgentInitialRequest(request) => {
                #[cfg(feature = "qa-mode")]
                {
                    let executor = QaMockExecutor;
                    executor
                        .normalize_logs(temp_store.clone(), &request.effective_dir(&current_dir))
                }
                #[cfg(not(feature = "qa-mode"))]
                {
                    let executor = ExecutorConfigs::get_cached()
                        .get_coding_agent_or_default(&request.executor_config.profile_id());
                    executor
                        .normalize_logs(temp_store.clone(), &request.effective_dir(&current_dir))
                }
            }
            ExecutorActionType::CodingAgentFollowUpRequest(request) => {
                #[cfg(feature = "qa-mode")]
                {
                    let executor = QaMockExecutor;
                    executor
                        .normalize_logs(temp_store.clone(), &request.effective_dir(&current_dir))
                }
                #[cfg(not(feature = "qa-mode"))]
                {
                    let executor = ExecutorConfigs::get_cached()
                        .get_coding_agent_or_default(&request.executor_config.profile_id());
                    executor
                        .normalize_logs(temp_store.clone(), &request.effective_dir(&current_dir))
                }
            }
            #[cfg(feature = "qa-mode")]
            ExecutorActionType::ReviewRequest(_request) => {
                let executor = QaMockExecutor;
                executor.normalize_logs(temp_store.clone(), &current_dir)
            }
            #[cfg(not(feature = "qa-mode"))]
            ExecutorActionType::ReviewRequest(request) => {
                let executor = ExecutorConfigs::get_cached()
                    .get_coding_agent_or_default(&request.executor_config.profile_id());
                executor.normalize_logs(temp_store.clone(), &current_dir)
            }
            _ => {
                tracing::debug!(
                    "Executor action doesn't support log normalization: {:?}",
                    process.executor_action()
                );
                return None;
            }
        };

        let normalizer_owner = temp_store.clone();
        tokio::spawn(async move {
            let _archive_custody = archive_custody;
            for handle in handles {
                if handle.await.is_err() {
                    normalizer_owner
                        .replay_failure_flag()
                        .store(true, std::sync::atomic::Ordering::Release);
                }
            }
            // Keep the broadcast sender alive until all derived patches exist.
            // Receiver closure then drains queued patches before terminating.
            drop(normalizer_owner);
        });

        let temp_store_for_feed = temp_store.clone();
        tokio::spawn(async move {
            tokio::pin!(raw_stream);

            loop {
                tokio::select! {
                    _ = &mut cancel_rx => {
                        break;
                    }
                    msg = raw_stream.next() => {
                        let Some(msg) = msg else {
                            break;
                        };

                        match msg {
                            Ok(msg @ (LogMsg::Stdout(_) | LogMsg::Stderr(_) | LogMsg::JsonPatch(_))) => {
                                if replay_input {
                                    if temp_store_for_feed.feed_replay(msg).await.is_err() { break; }
                                } else { temp_store_for_feed.push(msg); }
                            }
                            Ok(LogMsg::Finished) => {}
                            Ok(_) => {}
                            Err(e) => {
                                if replay_input {
                                    temp_store_for_feed.replay_failure_flag().store(true, std::sync::atomic::Ordering::Release);
                                    break;
                                }
                                temp_store_for_feed.push(LogMsg::Stderr(format!("stream error: {e}")));
                            }
                        }
                    }
                }
            }

            if replay_input {
                let _ = temp_store_for_feed.feed_replay(LogMsg::Finished).await;
            } else {
                temp_store_for_feed.push_finished();
            }
        });

        Some(Box::pin(CancelOnDropStream::new(stream, cancel_tx)))
    }

    async fn start_workspace(
        &self,
        workspace: &Workspace,
        executor_config: ExecutorConfig,
        prompt: String,
    ) -> Result<ExecutionProcess, ContainerError> {
        // Create container
        self.create(workspace).await?;

        let workspace = Workspace::find_by_id(&self.db().pool, workspace.id)
            .await?
            .ok_or(SqlxError::RowNotFound)?;

        // Create a session for this workspace
        let session = Session::create(
            &self.db().pool,
            &CreateSession {
                executor: Some(executor_config.executor.to_string()),
                name: None,
            },
            Uuid::new_v4(),
            workspace.id,
        )
        .await?;

        self.start_workspace_session(&workspace, &session, executor_config, prompt)
            .await
    }

    /// Same setup/cleanup/native admission path with an atomically reserved
    /// session. The issue workflow prepares the container and claims launch
    /// durably first. No provider policy or ordinary-input takeover is added.
    async fn start_workspace_session(
        &self,
        workspace: &Workspace,
        session: &Session,
        executor_config: ExecutorConfig,
        prompt: String,
    ) -> Result<ExecutionProcess, ContainerError> {
        if session.workspace_id != workspace.id
            || session.executor.as_deref() != Some(executor_config.executor.to_string().as_str())
        {
            return Err(ContainerError::Other(anyhow!(
                "Reserved session binding changed"
            )));
        }
        let repos = WorkspaceRepo::find_repos_for_workspace(&self.db().pool, workspace.id).await?;
        let repos_with_setup: Vec<_> = repos.iter().filter(|r| r.setup_script.is_some()).collect();

        let all_parallel = repos_with_setup.iter().all(|r| r.parallel_setup_script);

        let cleanup_action = self.cleanup_actions_for_repos(&repos);

        let working_dir = session
            .agent_working_dir
            .as_ref()
            .filter(|dir| !dir.is_empty())
            .cloned();

        let coding_action = ExecutorAction::new(
            ExecutorActionType::CodingAgentInitialRequest(CodingAgentInitialRequest {
                prompt,
                executor_config: executor_config.clone(),
                working_dir,
            }),
            cleanup_action.map(Box::new),
        );

        let execution_process = if all_parallel {
            // All parallel: start each setup independently, then start coding agent
            for repo in &repos_with_setup {
                if let Some(action) = Self::setup_action_for_repo(repo)
                    && let Err(e) = self
                        .start_execution(
                            workspace,
                            session,
                            &action,
                            &ExecutionProcessRunReason::SetupScript,
                        )
                        .await
                {
                    tracing::warn!(?e, "Failed to start setup script in parallel mode");
                }
            }
            self.start_execution(
                workspace,
                session,
                &coding_action,
                &ExecutionProcessRunReason::CodingAgent,
            )
            .await?
        } else {
            // Any sequential: chain ALL setups → coding agent via next_action
            let main_action = Self::build_sequential_setup_chain(&repos_with_setup, coding_action);
            self.start_execution(
                workspace,
                session,
                &main_action,
                &ExecutionProcessRunReason::SetupScript,
            )
            .await?
        };

        Ok(execution_process)
    }

    async fn start_execution(
        &self,
        workspace: &Workspace,
        session: &Session,
        executor_action: &ExecutorAction,
        run_reason: &ExecutionProcessRunReason,
    ) -> Result<ExecutionProcess, ContainerError> {
        let admission = super::admission::owner(workspace.id, async {
            super::fixed_baseline::with_request(
                &self.db().pool,
                workspace.id,
                session.id,
                executor_action,
                run_reason,
                self.start_execution_admitted(workspace, session, executor_action, run_reason),
            )
            .await
            .map_err(|e| ContainerError::Other(anyhow!(e)))?
        });
        if executor_action.base_executor().is_some() {
            super::admission::locked(admission).await
        } else {
            super::admission::run(admission).await
        }
    }

    async fn start_execution_admitted(
        &self,
        workspace: &Workspace,
        session: &Session,
        executor_action: &ExecutorAction,
        run_reason: &ExecutionProcessRunReason,
    ) -> Result<ExecutionProcess, ContainerError> {
        let _archive_custody =
            super::workspace_archive::runtime::readable(&self.db().pool, workspace.id)
                .await
                .map_err(|e| ContainerError::Other(anyhow!(e)))?;
        if *run_reason != ExecutionProcessRunReason::DevServer
            && super::storage_admission::candidate_execution_id().is_none()
            && super::storage_admission::owner_reserved(&self.db().pool, workspace.id).await?
        {
            return Err(ContainerError::StorageOwnerBusy);
        }
        super::provider_admission::before_start(self, workspace.id, session.id).await?;
        super::provider_failover::before_start(self, workspace.id, session.id, executor_action)
            .await?;
        super::original_worker::before_start(session.id, executor_action)
            .await
            .map_err(|e| ContainerError::Other(anyhow!(e)))?;
        if matches!(run_reason, ExecutionProcessRunReason::CodingAgent)
            && let Some(error) = codex_execution_limit_error_for_action(executor_action)
        {
            return Err(ContainerError::ExecutorError(error));
        }

        let reserved_execution = reconcile_execution_bindings(&[
            super::storage_admission::candidate_execution_id(),
            super::workspace_archive::execution_id(workspace.id, session.id)
                .map_err(|e| ContainerError::Other(anyhow!(e)))?,
            super::provider_admission::execution_id(workspace.id, session.id)?,
            super::provider_failover::reserved_execution(
                workspace.id,
                session.id,
                executor_action,
            )?,
        ])?;
        let proposed_execution = reserved_execution.unwrap_or_else(Uuid::new_v4);
        if executor_action.base_executor().is_some() && !super::fixed_baseline::in_request() {
            self.pre_route_git_readiness(workspace, session, proposed_execution, executor_action)
                .await?;
        }

        // Route only here, after queue admission and before persisting the action.
        // A routing failure cannot reset Git or create another continuation loop.
        let mut resolved_action = super::original_worker::routing_action(executor_action);
        if executors::routing::config(&resolved_action)
            .and_then(|c| c.routing.as_ref())
            .is_some_and(|p| p.mode != executors::routing::RoutingMode::Manual)
        {
            let previous: Option<(Uuid, String, String, Option<String>)> = sqlx::query_as(
                "SELECT id, status, executor_action, CASE WHEN status = 'completed' AND exit_code = 0 THEN (SELECT substr(summary, 1, 3000) FROM coding_agent_turns WHERE execution_process_id = execution_processes.id AND summary IS NOT NULL ORDER BY created_at DESC, rowid DESC LIMIT 1) ELSE NULL END FROM execution_processes WHERE session_id = ? AND run_reason = 'codingagent' AND dropped = FALSE ORDER BY created_at DESC, rowid DESC LIMIT 1",
            ).bind(session.id).fetch_optional(&self.db().pool).await?;
            let previous_action = previous
                .as_ref()
                .map(|(_, _, json, _)| serde_json::from_str::<ExecutorAction>(json))
                .transpose()
                .map_err(|e| ContainerError::Other(anyhow!(e)))?;
            let failed = previous
                .as_ref()
                .is_some_and(|(_, status, _, _)| status == "failed");
            let completed_reply = previous.as_ref().and_then(|(_, _, _, text)| text.clone());
            let workspace_root = workspace.container_ref.clone();
            let working_dir = session.agent_working_dir.clone();
            // Bounded read-only triage must not block Tokio's execution admission thread.
            resolved_action = tokio::task::spawn_blocking(move || {
                let root = workspace_root.and_then(|root| {
                    let root = std::path::PathBuf::from(root).canonicalize().ok()?;
                    let candidate = working_dir
                        .as_ref()
                        .map_or_else(|| root.clone(), |dir| root.join(dir));
                    let candidate = candidate.canonicalize().ok()?;
                    candidate.starts_with(&root).then_some(candidate)
                });
                executors::routing::resolve_action_with_history(
                    &mut resolved_action,
                    previous_action.as_ref(),
                    failed,
                    root.as_deref(),
                    completed_reply.as_deref(),
                )?;
                Ok::<_, String>(resolved_action)
            })
            .await
            .map_err(|e| ContainerError::Other(anyhow!(e)))?
            .map_err(|e| ContainerError::Other(anyhow!(e)))?;
            if let Some(decision) = &mut resolved_action.routing_decision {
                decision.previous_execution_id =
                    previous.as_ref().map(|(id, _, _, _)| id.to_string());
            }
        } else {
            resolved_action.routing_decision = None;
        }
        super::original_worker::restore_raw_action(&mut resolved_action, executor_action)
            .map_err(|e| ContainerError::Other(anyhow!(e)))?;
        let executor_action = &resolved_action;
        let (budget_mode, grant) = match executor_action.typ() {
            ExecutorActionType::CodingAgentFollowUpRequest(req) if req.capacity.is_some() => {
                let cap = req.capacity.as_ref().unwrap();
                let id = Uuid::parse_str(&cap.id).map_err(|e| ContainerError::Other(anyhow!(e)))?;
                (
                    "start",
                    Some((id, 0, cap.expires_at_ms, cap.allocation_id.as_str())),
                )
            }
            ExecutorActionType::CodingAgentInitialRequest(req)
                if req.base_executor() == BaseCodingAgent::Codex
                    && req.prompt.starts_with("/goal-stage ") =>
            {
                ("stage", None)
            }
            _ if super::original_worker::in_dispatch()
                || super::provider_admission::in_dispatch()
                || super::storage_admission::candidate_execution_id().is_some() =>
            {
                ("automatic", None)
            }
            ExecutorActionType::CodingAgentInitialRequest(req)
                if req
                    .prompt
                    .trim_start()
                    .to_ascii_lowercase()
                    .starts_with("/goal") =>
            {
                ("automatic", None)
            }
            ExecutorActionType::CodingAgentFollowUpRequest(req)
                if req
                    .prompt
                    .trim_start()
                    .to_ascii_lowercase()
                    .starts_with("/goal") =>
            {
                ("automatic", None)
            }
            ExecutorActionType::ReviewRequest(_) => ("review", None),
            ExecutorActionType::ScriptRequest(_) => ("script", None),
            _ => ("ordinary", None),
        };
        super::agent_budget::check(&self.db().pool, session.id, budget_mode, grant)
            .await.map_err(|e| ContainerError::ReadinessBlocked(serde_json::json!({
                "version":2,"readiness_version":1,"state":"blocked","workspace":workspace.id,
                "code":"project_budget_held","reason":e.to_string(),"action":"await_authorized_capacity",
                "provider_started":false
            })))?;
        let fixed_execution =
            super::fixed_baseline::reserve_current(&self.db().pool, executor_action)
                .await
                .map_err(|e| ContainerError::Other(anyhow!(e)))?;
        let proposed_execution =
            reconcile_execution_bindings(&[fixed_execution, reserved_execution])?
                .unwrap_or(proposed_execution);
        if fixed_execution.is_some() {
            self.pre_route_git_readiness(workspace, session, proposed_execution, executor_action)
                .await?;
        }

        super::provider_admission::bind_resolved(&self.db().pool, executor_action).await?;

        // Create new execution process record
        // Capture current HEAD per repository as the "before" commit for this execution
        let repositories =
            WorkspaceRepo::find_repos_for_workspace(&self.db().pool, workspace.id).await?;
        if repositories.is_empty() {
            return Err(ContainerError::Other(anyhow!(
                "Workspace has no repositories configured"
            )));
        }

        let workspace_root = workspace
            .container_ref
            .as_ref()
            .map(std::path::PathBuf::from)
            .ok_or_else(|| ContainerError::Other(anyhow!("Container ref not found")))?;

        let mut repo_states = Vec::with_capacity(repositories.len());
        for repo in &repositories {
            let repo_path = workspace_root.join(&repo.name);
            let before_head_commit = self.git().get_head_info(&repo_path).ok().map(|h| h.oid);
            repo_states.push(CreateExecutionProcessRepoState {
                repo_id: repo.id,
                before_head_commit,
                after_head_commit: None,
                merge_commit: None,
            });
        }
        let create_execution_process = CreateExecutionProcess {
            session_id: session.id,
            executor_action: executor_action.clone(),
            run_reason: run_reason.clone(),
        };

        let execution_process = ExecutionProcess::create(
            &self.db().pool,
            &create_execution_process,
            reconcile_execution_bindings(&[
                Some(proposed_execution),
                super::storage_admission::candidate_execution_id(),
                super::provider_failover::reserved_execution(
                    workspace.id,
                    session.id,
                    executor_action,
                )?,
            ])?
            .expect("proposed execution is present"),
            &repo_states,
        )
        .await?;
        super::original_worker::record_execution(execution_process.id)
            .await
            .map_err(|e| ContainerError::Other(anyhow!(e)))?;
        if let Some(event) = executors::routing_telemetry::decision(
            executor_action,
            &execution_process.id.to_string(),
            &session.id.to_string(),
            &workspace.id.to_string(),
            workspace.task_id.map(|id| id.to_string()),
            &execution_process.created_at.to_rfc3339(),
        ) {
            executors::routing_telemetry::emit(event).await;
        }
        if *run_reason != ExecutionProcessRunReason::ArchiveScript && fixed_execution.is_none() {
            Workspace::set_archived(&self.db().pool, workspace.id, false).await?;
        }

        if let Some(prompt) = match executor_action.typ() {
            ExecutorActionType::CodingAgentInitialRequest(coding_agent_request) => {
                Some(coding_agent_request.prompt.clone())
            }
            ExecutorActionType::CodingAgentFollowUpRequest(follow_up_request) => {
                Some(follow_up_request.prompt.clone())
            }
            ExecutorActionType::ReviewRequest(review_request) => {
                Some(review_request.prompt.clone())
            }
            ExecutorActionType::ScriptRequest(_) => None,
        } {
            let create_coding_agent_turn = CreateCodingAgentTurn {
                execution_process_id: execution_process.id,
                prompt: Some(prompt),
            };

            let coding_agent_turn_id = Uuid::new_v4();

            CodingAgentTurn::create(
                &self.db().pool,
                &create_coding_agent_turn,
                coding_agent_turn_id,
            )
            .await?;
        }

        // Missing coding turns belong to pre_worker reconciliation under admission.
        // Only this launch can prove it has not yet attempted worker dispatch.
        let mut pending = db::models::execution_process::PendingLaunch::new(
            &self.db().pool,
            execution_process.id,
        );
        if let Err(start_error) = self
            .start_execution_inner(workspace, &execution_process, executor_action, &mut pending)
            .await
        {
            if let Err(update_error) =
                db::models::execution_process::PendingLaunch::fail_if_running(
                    &self.db().pool,
                    execution_process.id,
                )
                .await
            {
                tracing::error!(
                    "Failed to mark execution process {} as failed after start error: {}",
                    execution_process.id,
                    update_error
                );
            }

            pending.disarm();
            if start_error.is_execution_limit_reached() {
                if let Err(drop_error) = ExecutionProcess::drop_at_and_after(
                    &self.db().pool,
                    session.id,
                    execution_process.id,
                )
                .await
                {
                    tracing::warn!(
                        "Failed to drop capacity-blocked execution process {}: {}",
                        execution_process.id,
                        drop_error
                    );
                }
                return Err(start_error);
            }

            // Emit stderr error message
            let log_message = LogMsg::Stderr(format!("Failed to start execution: {start_error}"));
            if let Err(e) = execution_process::append_log_message(
                session.id,
                execution_process.id,
                &log_message,
            )
            .await
            {
                tracing::error!(
                    "Failed to write error log for execution {}: {}",
                    execution_process.id,
                    e
                );
            }

            // Emit NextAction with failure context for coding agent requests
            if let ContainerError::ExecutorError(ExecutorError::ExecutableNotFound { program }) =
                &start_error
            {
                let help_text = format!("The required executable `{program}` is not installed.");
                let error_message = NormalizedEntry {
                    timestamp: None,
                    entry_type: NormalizedEntryType::ErrorMessage {
                        error_type: NormalizedEntryError::SetupRequired,
                    },
                    content: help_text,
                    metadata: None,
                };
                let patch = ConversationPatch::add_normalized_entry(2, error_message);
                if let Err(e) = execution_process::append_log_message(
                    session.id,
                    execution_process.id,
                    &LogMsg::JsonPatch(patch),
                )
                .await
                {
                    tracing::error!(
                        "Failed to write setup-required log for execution {}: {}",
                        execution_process.id,
                        e
                    );
                }
            };
            return Err(start_error);
        }

        pending.disarm();
        // Start processing normalised logs for executor requests and follow ups
        let workspace_root = self.workspace_to_current_dir(workspace);
        #[cfg_attr(feature = "qa-mode", allow(unused_variables))]
        if let Some(msg_store) = self.get_msg_store_by_id(&execution_process.id).await
            && let Some((executor_profile_id, working_dir)) = match executor_action.typ() {
                ExecutorActionType::CodingAgentInitialRequest(request) => Some((
                    request.executor_config.profile_id(),
                    request.effective_dir(&workspace_root),
                )),
                ExecutorActionType::CodingAgentFollowUpRequest(request) => Some((
                    request.executor_config.profile_id(),
                    request.effective_dir(&workspace_root),
                )),
                ExecutorActionType::ReviewRequest(request) => Some((
                    request.executor_config.profile_id(),
                    request.effective_dir(&workspace_root),
                )),
                _ => None,
            }
        {
            #[cfg(feature = "qa-mode")]
            {
                let executor = QaMockExecutor;
                let _ = executor.normalize_logs(msg_store, &working_dir);
            }
            #[cfg(not(feature = "qa-mode"))]
            {
                if let Some(executor) =
                    ExecutorConfigs::get_cached().get_coding_agent(&executor_profile_id)
                {
                    let _ = executor.normalize_logs(msg_store, &working_dir);
                } else {
                    tracing::error!(
                        "Failed to resolve profile '{:?}' for normalization",
                        executor_profile_id
                    );
                }
            }
        }

        Ok(execution_process)
    }

    async fn try_start_next_action(&self, ctx: &ExecutionContext) -> Result<(), ContainerError> {
        let action = ctx.execution_process.executor_action()?;
        let next_action = if let Some(next_action) = action.next_action() {
            next_action
        } else {
            tracing::debug!("No next action configured");
            return Ok(());
        };

        // Determine the run reason of the next action
        let next_run_reason = match (action.typ(), next_action.typ()) {
            (ExecutorActionType::ScriptRequest(_), ExecutorActionType::ScriptRequest(_)) => {
                ExecutionProcessRunReason::SetupScript
            }
            (
                ExecutorActionType::CodingAgentInitialRequest(_)
                | ExecutorActionType::CodingAgentFollowUpRequest(_)
                | ExecutorActionType::ReviewRequest(_),
                ExecutorActionType::ScriptRequest(_),
            ) => ExecutionProcessRunReason::CleanupScript,
            (
                _,
                ExecutorActionType::CodingAgentFollowUpRequest(_)
                | ExecutorActionType::CodingAgentInitialRequest(_)
                | ExecutorActionType::ReviewRequest(_),
            ) => ExecutionProcessRunReason::CodingAgent,
        };

        self.start_execution(&ctx.workspace, &ctx.session, next_action, &next_run_reason)
            .await?;

        tracing::debug!("Started next action: {:?}", next_action);
        Ok(())
    }
}

fn has_merged_pr_to_target_branch(pull_requests: &[PullRequest], target_branch_name: &str) -> bool {
    pull_requests.iter().any(|pr| {
        pr.target_branch_name == target_branch_name && matches!(pr.pr_status, MergeStatus::Merged)
    })
}

#[cfg(test)]
mod tests {
    use chrono::Utc;
    use futures::StreamExt;
    use uuid::Uuid;

    use super::*;

    #[tokio::test]
    async fn cancel_on_drop_stream_signals_replay_tasks() {
        let (cancel_tx, cancel_rx) = oneshot::channel();
        let stream = futures::stream::empty().boxed();

        drop(CancelOnDropStream::new(stream, cancel_tx));

        assert!(cancel_rx.await.is_ok());
    }

    fn pr(target_branch_name: &str, pr_status: MergeStatus) -> PullRequest {
        PullRequest {
            id: Uuid::new_v4().to_string(),
            workspace_id: Some(Uuid::new_v4()),
            repo_id: Some(Uuid::new_v4()),
            pr_url: "https://example.com/pr/1".to_string(),
            pr_number: 1,
            pr_status,
            target_branch_name: target_branch_name.to_string(),
            merged_at: None,
            merge_commit_sha: None,
            created_at: Utc::now(),
            updated_at: Utc::now(),
            synced_at: None,
        }
    }

    #[test]
    fn detects_merged_staging_prs() {
        let pull_requests = vec![
            pr("main", MergeStatus::Merged),
            pr("staging", MergeStatus::Merged),
        ];

        assert!(has_merged_pr_to_target_branch(&pull_requests, "staging"));
    }

    #[test]
    fn ignores_non_merged_or_non_staging_prs() {
        let pull_requests = vec![
            pr("staging", MergeStatus::Open),
            pr("main", MergeStatus::Merged),
        ];

        assert!(!has_merged_pr_to_target_branch(&pull_requests, "staging"));
    }
}

#[cfg(test)]
mod historical_replay_output_tests {
    use std::{sync::atomic::AtomicBool, time::Duration};

    use super::*;
    fn original_output(
        store: &Arc<MsgStore>,
        output_finished: Arc<AtomicBool>,
    ) -> BoxStream<'static, Result<LogMsg, std::io::Error>> {
        store
            .history_plus_stream_recoverable()
            .scan(HashSet::<String>::new(), move |sent_paths, msg| {
                let output_finished = output_finished.clone();
                future::ready(match msg {
                    Ok(LogMsg::JsonPatch(patch)) => {
                        let patch = match patch_entry_path(&patch) {
                            Some(_) if is_add_or_replace(&patch) => {
                                fix_patch_ops(patch, sent_paths)
                            }
                            _ => patch,
                        };
                        Some(Some(Ok(LogMsg::JsonPatch(patch))))
                    }
                    Ok(LogMsg::Finished)
                        if output_finished.load(std::sync::atomic::Ordering::SeqCst) =>
                    {
                        None
                    }
                    Ok(LogMsg::Finished) => Some(None),
                    Ok(_) => Some(None),
                    Err(e) => Some(Some(Err(e))),
                })
            })
            .filter_map(future::ready)
            .chain(futures::stream::once(async {
                Ok::<_, std::io::Error>(LogMsg::Finished)
            }))
            .boxed()
    }

    fn patch(n: usize) -> LogMsg {
        LogMsg::JsonPatch(ConversationPatch::add_normalized_entry(
            n,
            NormalizedEntry {
                timestamp: None,
                entry_type: NormalizedEntryType::AssistantMessage,
                content: format!("preserved synthetic final {n}"),
                metadata: None,
            },
        ))
    }
    fn count(v: &[Result<LogMsg, std::io::Error>]) -> usize {
        v.iter()
            .filter(|x| matches!(x, Ok(LogMsg::JsonPatch(_))))
            .count()
    }
    fn run(f: impl std::future::Future<Output = ()>) {
        tokio::runtime::Builder::new_current_thread()
            .enable_time()
            .build()
            .unwrap()
            .block_on(f)
    }
    #[test]
    fn original_late_completion_flag_reproduces_dropped_final() {
        run(async {
            let s = Arc::new(MsgStore::with_limits(1024 * 1024, 32));
            s.push_finished();
            s.push(patch(0));
            s.push_finished();
            let out = original_output(&s, Arc::new(AtomicBool::new(true)));
            drop(s);
            let rows = out.collect::<Vec<_>>().await;
            assert_eq!(
                count(&rows),
                0,
                "original must reproduce the demonstrated ordering defect"
            );
        })
    }
    #[test]
    fn completed_producer_is_drained_before_eof() {
        run(async {
            let s = Arc::new(MsgStore::with_limits(1024 * 1024, 32));
            s.push_finished();
            s.push(patch(0));
            s.push_finished();
            let out = historical_normalized_output(&s);
            drop(s);
            let rows = tokio::time::timeout(Duration::from_secs(1), out.collect::<Vec<_>>())
                .await
                .unwrap();
            assert_eq!(count(&rows), 1);
            assert!(format!("{:?}", rows).contains("preserved synthetic final 0"));
            assert_eq!(
                rows.iter()
                    .filter(|x| matches!(x, Ok(LogMsg::Finished)))
                    .count(),
                1
            );
        })
    }
    #[test]
    fn raw_eof_does_not_end_delayed_normalization() {
        run(async {
            let s = Arc::new(MsgStore::with_limits(1024 * 1024, 32));
            let out = historical_normalized_output(&s);
            s.push_finished();
            let owner = s.clone();
            tokio::spawn(async move {
                tokio::time::sleep(Duration::from_millis(10)).await;
                owner.push(patch(0));
                drop(owner);
            });
            drop(s);
            let rows = tokio::time::timeout(Duration::from_secs(1), out.collect::<Vec<_>>())
                .await
                .unwrap();
            assert_eq!(count(&rows), 1);
        })
    }
    #[test]
    fn slow_output_consumer_preserves_late_final_order() {
        run(async {
            let s = Arc::new(MsgStore::with_limits(1024 * 1024, 32));
            let out = historical_normalized_output(&s);
            s.push_finished();
            s.push(patch(0));
            s.push(patch(1));
            drop(s);
            tokio::time::sleep(Duration::from_millis(10)).await;
            let rows = out.collect::<Vec<_>>().await;
            assert_eq!(count(&rows), 2);
            let a = format!("{:?}", rows);
            assert!(a.find("final 0").unwrap() < a.find("final 1").unwrap());
        })
    }
    #[test]
    fn evicted_raw_marker_does_not_hang_output() {
        run(async {
            let s = Arc::new(MsgStore::with_limits(4096, 32));
            s.push_finished();
            s.push_stdout("x".repeat(8192));
            s.push(patch(0));
            let out = historical_normalized_output(&s);
            drop(s);
            let rows = tokio::time::timeout(Duration::from_secs(1), out.collect::<Vec<_>>())
                .await
                .unwrap();
            assert_eq!(count(&rows), 1);
        })
    }
    #[test]
    fn receiver_lag_still_reports_error() {
        run(async {
            let s = Arc::new(MsgStore::with_limits(1024 * 1024, 2));
            let out = historical_normalized_output(&s);
            for i in 0..16 {
                s.push(patch(i));
            }
            drop(s);
            let rows = out.collect::<Vec<_>>().await;
            assert!(rows.iter().any(Result::is_err), "loss must remain explicit");
        })
    }
    #[test]
    fn rejected_raw_input_never_becomes_successful_eof() {
        run(async {
            let s = Arc::new(MsgStore::with_limits(1024 * 1024, 32));
            s.push(patch(0));
            s.replay_failure_flag()
                .store(true, std::sync::atomic::Ordering::Release);
            let out = historical_normalized_output(&s);
            drop(s);
            let rows = out.collect::<Vec<_>>().await;
            assert!(rows.iter().any(Result::is_err));
            assert!(!rows.iter().any(|row| matches!(row, Ok(LogMsg::Finished))));
        })
    }

    #[test]
    fn empty_replay_finishes_once_without_invented_final() {
        run(async {
            let s = Arc::new(MsgStore::with_limits(1024 * 1024, 32));
            let out = historical_normalized_output(&s);
            s.push_finished();
            drop(s);
            let rows = out.collect::<Vec<_>>().await;
            assert_eq!(count(&rows), 0);
            assert_eq!(
                rows.iter()
                    .filter(|x| matches!(x, Ok(LogMsg::Finished)))
                    .count(),
                1
            );
        })
    }
}

// Independent admission systems must agree on the execution they authorize.
// Never replace a watcher receipt's binding with another continuation's ID.
fn reconcile_execution_bindings(ids: &[Option<Uuid>]) -> Result<Option<Uuid>, ContainerError> {
    let mut selected = None;
    for id in ids.iter().flatten() {
        if selected.is_some_and(|current| current != *id) {
            return Err(ContainerError::Other(anyhow!(
                "Conflicting native execution reservations"
            )));
        }
        selected = Some(*id);
    }
    Ok(selected)
}

#[cfg(test)]
mod combined_admission_tests {
    use super::*;
    #[test]
    fn native_bindings_preserve_a_single_receipt_and_reject_conflicts() {
        let watcher = Uuid::new_v4();
        let other = Uuid::new_v4();
        assert_eq!(
            reconcile_execution_bindings(&[None, Some(watcher), None]).unwrap(),
            Some(watcher)
        );
        assert_eq!(
            reconcile_execution_bindings(&[Some(watcher), Some(watcher)]).unwrap(),
            Some(watcher)
        );
        assert_eq!(reconcile_execution_bindings(&[None, None]).unwrap(), None);
        assert!(reconcile_execution_bindings(&[Some(watcher), Some(other)]).is_err());
        assert!(reconcile_execution_bindings(&[Some(other), Some(watcher)]).is_err());
    }
}
