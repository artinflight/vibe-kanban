use std::{
    collections::{HashMap, HashSet, VecDeque},
    io,
    sync::{
        Arc, Mutex as StdMutex, OnceLock, Weak,
        atomic::{AtomicBool, Ordering},
    },
};

use async_trait::async_trait;
use codex_app_server_protocol::{
    ClientInfo, ClientNotification, ClientRequest, CommandExecutionApprovalDecision,
    CommandExecutionRequestApprovalResponse, ConfigBatchWriteParams, ConfigEdit, ConfigReadParams,
    ConfigReadResponse, ConfigWriteResponse, DynamicToolCallOutputContentItem,
    DynamicToolCallResponse, FileChangeApprovalDecision, FileChangeRequestApprovalResponse,
    GetAccountParams, GetAccountRateLimitsResponse, GetAccountResponse, InitializeCapabilities,
    InitializeParams, InitializeResponse, ItemCompletedNotification, JSONRPCError,
    JSONRPCNotification, JSONRPCRequest, JSONRPCResponse, ListMcpServerStatusParams,
    ListMcpServerStatusResponse, RequestId, ReviewStartParams, ReviewStartResponse, ReviewTarget,
    ServerRequest, ThreadCompactStartParams, ThreadCompactStartResponse, ThreadForkParams,
    ThreadForkResponse, ThreadItem, ThreadReadParams, ThreadReadResponse, ThreadResumeParams,
    ThreadResumeResponse, ThreadStartParams, ThreadStartResponse, ToolRequestUserInputAnswer,
    ToolRequestUserInputQuestion, ToolRequestUserInputResponse, TurnInterruptParams,
    TurnInterruptResponse, TurnStartParams, TurnStartResponse, TurnStartedNotification, TurnStatus,
    TurnSteerParams, TurnSteerResponse, UserInput,
};
use codex_protocol::config_types::{CollaborationMode, ModeKind, Settings};
use futures::TryFutureExt;
use serde::{Serialize, de::DeserializeOwned};
use serde_json::{self, Value};
use tokio::{
    io::{AsyncWrite, AsyncWriteExt, BufWriter},
    sync::Mutex,
    time::{Duration, sleep},
};
use tokio_util::sync::CancellationToken;
use uuid::Uuid;
use workspace_utils::approvals::{ApprovalStatus, QuestionStatus};

use super::{
    goals::{self, NativeGoal, Progress},
    jsonrpc::{ExitSignalSender, JsonRpcCallbacks, JsonRpcPeer},
};
use crate::{
    approvals::{ExecutorApprovalError, ExecutorApprovalService},
    env::RepoContext,
    executors::{ExecutorError, codex::normalize_logs::Approval},
};

struct PendingPlan {
    item_id: String,
}

// Only decode lifecycle fields; newer item variants must not hide completion.
#[derive(serde::Deserialize)]
#[serde(rename_all = "camelCase")]
struct GoalTurnCompleted {
    thread_id: String,
    turn: GoalTurn,
}

#[derive(serde::Deserialize)]
struct GoalTurn {
    id: String,
    status: TurnStatus,
}

static ACTIVE_CODEX_CLIENTS: OnceLock<StdMutex<HashMap<Uuid, Weak<AppServerClient>>>> =
    OnceLock::new();

fn active_codex_clients() -> &'static StdMutex<HashMap<Uuid, Weak<AppServerClient>>> {
    ACTIVE_CODEX_CLIENTS.get_or_init(|| StdMutex::new(HashMap::new()))
}

/// Owned live-client registry, never request metadata or a caller-provided item ID.
pub async fn original_worker_attestation(
    id: Uuid,
) -> io::Result<(String, String, String, String, String)> {
    let client = active_codex_clients()
        .lock()
        .map_err(|_| io::Error::other("Native registry unavailable"))?
        .get(&id)
        .and_then(Weak::upgrade)
        .ok_or_else(|| io::Error::other("Native caller is not registered"))?;
    if client.cancel.is_cancelled() {
        return Err(io::Error::other("Native caller stopped"));
    }
    let thread = client
        .thread_id
        .lock()
        .await
        .clone()
        .ok_or_else(|| io::Error::other("Native thread unavailable"))?;
    let turn = client
        .current_turn_id
        .lock()
        .await
        .clone()
        .ok_or_else(|| io::Error::other("Native turn unavailable"))?;
    let model = client
        .resolved_model
        .get()
        .cloned()
        .ok_or_else(|| io::Error::other("Native model unavailable"))?;
    let effort = serde_json::to_value(client.routed_effort.get()).map_err(io::Error::other)?;
    Ok((
        thread,
        turn,
        model,
        effort.as_str().unwrap_or_default().to_string(),
        client
            .continuation_runtime
            .get()
            .cloned()
            .unwrap_or_default(),
    ))
}

#[derive(Serialize)]
#[serde(untagged)]
enum ResumeWireRequest<'a, T> {
    Original(&'a T),
    Narrow(Value),
}

fn narrow_resume_supported(runtime: Option<&str>) -> bool {
    // Native userAgent uses the initialize caller's clientInfo.name. Vibe
    // initializes as vibe-codex-executor; both names identify the qualified
    // 0.159.2 and 0.166.0 runtimes. Keep every other version on the original wire path.
    matches!(
        runtime.and_then(|s| s.split_ascii_whitespace().next()),
        Some(
            "codex_cli_rs/0.159.2"
                | "vibe-codex-executor/0.159.2"
                | "codex_cli_rs/0.166.0"
                | "vibe-codex-executor/0.166.0"
        )
    )
}

fn resume_wire_request<'a, T: Serialize>(
    request: &'a T,
    method: &str,
    runtime: Option<&str>,
) -> Result<ResumeWireRequest<'a, T>, ExecutorError> {
    if method != "thread/resume" || !narrow_resume_supported(runtime) {
        return Ok(ResumeWireRequest::Original(request));
    }
    let mut wire = serde_json::to_value(request)?;
    if wire["method"] != "thread/resume" {
        return Err(ExecutorError::Io(io::Error::other(
            "Resume method mismatch",
        )));
    }
    let params = wire["params"]
        .as_object_mut()
        .ok_or_else(|| ExecutorError::Io(io::Error::other("Resume params must be an object")))?;
    params.insert("excludeTurns".into(), Value::Bool(true));
    Ok(ResumeWireRequest::Narrow(wire))
}

fn validate_narrow_resume(
    method: &str,
    runtime: Option<&str>,
    turns_empty: bool,
) -> Result<(), ExecutorError> {
    if method == "thread/resume" && narrow_resume_supported(runtime) && !turns_empty {
        return Err(ExecutorError::Io(io::Error::other(
            "Native resume did not confirm empty turns; no retry or new turn",
        )));
    }
    Ok(())
}

pub struct AppServerClient {
    rpc: OnceLock<JsonRpcPeer>,
    delegation: OnceLock<Arc<super::delegation::Delegation>>,
    delegation_requests: Mutex<HashSet<RequestId>>,
    elicitation_seen: Mutex<HashSet<RequestId>>,
    elicitations: Mutex<HashMap<RequestId, CancellationToken>>,
    log_writer: LogWriter,
    approvals: Option<Arc<dyn ExecutorApprovalService>>,
    thread_id: Mutex<Option<String>>,
    current_turn_id: Mutex<Option<String>>,
    pending_feedback: Mutex<VecDeque<String>>,
    auto_approve: bool,
    native_review_enabled: AtomicBool,
    native_review_private_responses: Mutex<HashSet<RequestId>>,
    plan_mode: bool,
    resolved_model: OnceLock<String>,
    continuation_runtime: OnceLock<String>,
    original_worker: OnceLock<Arc<dyn crate::original_worker::LaunchGuard>>,
    routing_locked: AtomicBool,
    routing_telemetry: OnceLock<crate::routing_telemetry::NativeBinding>,
    routed_effort: OnceLock<codex_protocol::openai_models::ReasoningEffort>,
    pending_plan: Mutex<Option<PendingPlan>>,
    repo_context: RepoContext,
    commit_reminder: bool,
    commit_reminder_prompt: String,
    commit_reminder_sent: AtomicBool,
    cancel: CancellationToken,
    self_ref: OnceLock<Weak<AppServerClient>>,
    exit_signal: OnceLock<ExitSignalSender>,
    goal: Mutex<Option<(NativeGoal, Progress)>>,
    goal_pausing: AtomicBool,
    goal_has_token_budget: AtomicBool,
    completion_reconciliation_sent: AtomicBool,
    capacity_stopped: AtomicBool,
    scheduled_capacity: OnceLock<crate::capacity::PreparedCapacity>,
    pub(super) graphify: OnceLock<Arc<crate::graphify::Run>>,
    execution_id: OnceLock<Uuid>,
    laptop: OnceLock<()>,
}

impl Drop for AppServerClient {
    fn drop(&mut self) {
        if let Some(id) = self.execution_id.get()
            && let Ok(mut clients) = active_codex_clients().lock()
        {
            clients.remove(id);
        }
    }
}

impl AppServerClient {
    async fn hold_pending_initialization(&self, reason: &str) -> Result<(), ExecutorError> {
        if self
            .scheduled_capacity
            .get()
            .is_none_or(|c| c.first_run.is_none())
        {
            return Ok(());
        }
        let Some(execution) = self.execution_id.get() else {
            return Ok(());
        };
        let Some(controller) = crate::capacity::controller::configured()? else {
            return Ok(());
        };
        let mut c = controller.lock().await;
        let session = c
            .state
            .goals
            .values()
            .find(|g| {
                g.initialization_state == crate::capacity::first_run::InitializationState::Pending
                    && g.initialization_receipt
                        .as_ref()
                        .is_some_and(|r| r.execution_id == Some(*execution))
            })
            .map(|g| g.session_id);
        if let Some(session) = session {
            c.revoke_session(session, reason)?;
            self.pause_goal(reason.into(), true);
        }
        Ok(())
    }
    /// Final supervised boundary, after native permission verification and
    /// bootstrap loading, immediately before activating the existing objective.
    pub async fn activate_capacity_goal(
        &self,
        capacity: &crate::capacity::PreparedCapacity,
        thread: &str,
    ) -> Result<(), ExecutorError> {
        let c = crate::capacity::controller::configured()?
            .ok_or_else(|| io::Error::other("Missing scheduled controller"))?;
        let c = c.lock().await;
        c.ensure_owner()?;
        let goal = c
            .state
            .goals
            .values()
            .find(|g| {
                g.grant.as_ref().is_some_and(|grant| {
                    grant.id.to_string() == capacity.lease.id
                        && !grant.stopping
                        && grant.execution_id.map(|id| id.to_string()).as_deref()
                            == Some(&capacity.lease.execution_id)
                })
            })
            .ok_or_else(|| io::Error::other("Activation authority changed"))?;
        let lease = capacity_guard::read_lease(&capacity.file)?;
        lease
            .validate(crate::capacity::wall_ms())
            .map_err(io::Error::other)?;
        if lease.revoked
            || lease.id != capacity.lease.id
            || lease.allocation_id != capacity.lease.allocation_id
            || lease.execution_id != capacity.lease.execution_id
            || lease.stop_at_ms != capacity.lease.stop_at_ms
            || goal.pending_identity().as_ref() != capacity.first_run.as_ref()
            || goal.thread_id != thread
            || c.state.foreground_until_ms > crate::capacity::wall_ms()
        {
            return Err(ExecutorError::Io(io::Error::other(
                "Native activation permission was revoked or changed",
            )));
        }
        goal.revalidate(self.execution_id.get().copied(), true)
            .await?;
        let snapshot = self
            .goal_request("thread/goal/get", serde_json::json!({"threadId":thread}))
            .await?;
        let native: NativeGoal =
            serde_json::from_value(snapshot["goal"].clone()).map_err(io::Error::other)?;
        let native = crate::capacity::first_run::resolve_wire(native).await?;
        if native.thread_id != goal.thread_id
            || native.objective != goal.objective
            || native.created_at != goal.created_at
            || (!goal.goal_id.is_empty() && native.goal_id != goal.goal_id)
        {
            return Err(ExecutorError::Io(io::Error::other(
                "Native identity changed at activation",
            )));
        }
        self.goal_request(
            "thread/goal/set",
            serde_json::json!({"threadId":thread,"status":"active"}),
        )
        .await?;
        Ok(())
    }

    async fn attest_initialization_checkpoint(
        &self,
        native: &NativeGoal,
        progress: &Progress,
        turn: &str,
        valid: bool,
    ) -> Result<(), ExecutorError> {
        if self
            .scheduled_capacity
            .get()
            .is_none_or(|c| c.first_run.is_none())
        {
            return Ok(());
        }
        let execution = *self
            .execution_id
            .get()
            .ok_or_else(|| io::Error::other("First run missing execution identity"))?;
        let controller = crate::capacity::controller::configured()?
            .ok_or_else(|| io::Error::other("Missing first-run controller"))?;
        let mut c = controller.lock().await;
        // Empty read calls are permitted, but cannot attest initialization.
        let result = if !valid {
            Err(io::Error::other("Invalid first native checkpoint"))
        } else if progress.requirements.is_empty() && progress.pause_reason.is_none() {
            return Ok(());
        } else {
            c.initialization_checkpoint(execution, native, progress, turn)
        };
        if let Err(error) = result {
            let session = c
                .state
                .goals
                .values()
                .find(|g| {
                    g.initialization_receipt
                        .as_ref()
                        .is_some_and(|r| r.execution_id == Some(execution))
                })
                .map(|g| g.session_id);
            if let Some(session) = session {
                c.revoke_session(session, &error.to_string())?;
            }
            self.pause_goal(error.to_string(), true);
        }
        Ok(())
    }
    /// Public control-plane pause for the owning execution, never prompt steering.
    /// The caller must separately verify process termination; RPC success is not
    /// evidence that model work or descendants have stopped.
    pub async fn suspend_capacity_execution(
        execution_id: Uuid,
        reason: String,
    ) -> Result<(), ExecutorError> {
        let client = active_codex_clients()
            .try_lock()
            .map_err(|_| {
                ExecutorError::Io(io::Error::other(
                    "Codex client registry busy; stop remains unconfirmed",
                ))
            })?
            .get(&execution_id)
            .and_then(Weak::upgrade)
            .ok_or_else(|| {
                ExecutorError::Io(io::Error::other(
                    "No owning Codex client; reconcile execution state",
                ))
            })?;
        client.suspend_capacity(reason).await
    }

    async fn suspend_capacity(&self, reason: String) -> Result<(), ExecutorError> {
        if self.capacity_stopped.swap(true, Ordering::SeqCst) {
            return Ok(());
        }
        self.goal_pausing.store(true, Ordering::SeqCst);
        // Bound the entire attempt: mutex acquisition, RPCs, log I/O and the
        // exit signal. Cancellation leaves the stop/pausing latches set; no
        // delayed pause or initialization may be replayed by this execution.
        tokio::time::timeout(Duration::from_secs(2), self.graceful_capacity_stop(reason))
            .await
            .map_err(|_| {
                ExecutorError::Io(io::Error::other(
                    "Graceful capacity stop timed out; native goal pause unconfirmed",
                ))
            })?;
        Ok(())
    }

    async fn graceful_capacity_stop(&self, reason: String) {
        let thread_id = self.thread_id.lock().await.clone();
        if let Some(thread_id) = thread_id {
            // Bound each call independently. The OS guard remains armed even
            // if RPC or VK itself stalls during this graceful attempt.
            let paused = tokio::time::timeout(
                Duration::from_secs(1),
                self.goal_request(
                    "thread/goal/set",
                    serde_json::json!({"threadId": thread_id, "status": "paused"}),
                ),
            )
            .await;
            if !matches!(paused, Ok(Ok(_))) {
                tracing::warn!(
                    "Capacity stop could not confirm persisted goal pause; reconcile before resuming"
                );
            }
            let turn_id = self.current_turn_id.lock().await.clone();
            if let Some(turn_id) = turn_id {
                let _ = tokio::time::timeout(
                    Duration::from_secs(1),
                    self.goal_request(
                        "turn/interrupt",
                        serde_json::json!({"threadId": thread_id, "turnId": turn_id}),
                    ),
                )
                .await;
            }
        }
        let _ = super::slash_commands::log_event_raw(
            self.log_writer(),
            format!(
                "Scheduled goal stop requested: {reason}; reconcile native status before resuming"
            ),
        )
        .await;
        if let Some(signal) = self.exit_signal.get() {
            signal
                .send_exit_signal(crate::executors::ExecutorExitResult::Success)
                .await;
        }
        // Intentionally remains pausing. This execution is never reactivated;
        // later runs use a new fenced execution of the same stored goal.
    }

    pub fn watch_capacity(self: &Arc<Self>, capacity: crate::capacity::PreparedCapacity) {
        let _ = self.scheduled_capacity.set(capacity.clone());
        let weak = Arc::downgrade(self);
        tokio::spawn(async move {
            let start = std::time::Instant::now();
            let mut fence = match capacity_guard::Fence::new(
                capacity.lease.clone(),
                crate::capacity::wall_ms(),
                0,
            ) {
                Ok(fence) => fence,
                Err(reason) => {
                    if let Some(client) = weak.upgrade() {
                        let _ = client.suspend_capacity(reason.into()).await;
                    }
                    return;
                }
            };
            loop {
                sleep(Duration::from_millis(100)).await;
                let Some(client) = weak.upgrade() else {
                    return;
                };
                if client.cancel.is_cancelled() {
                    return;
                }
                let now = crate::capacity::wall_ms();
                let next = capacity_guard::read_lease(&capacity.file);
                let reason = match next {
                    Err(_) => Some("Permission unavailable"),
                    Ok(next) => {
                        match fence.observe(&next, now, start.elapsed().as_millis() as u64) {
                            Err(reason) => Some(reason),
                            Ok(())
                                if next.expires_at_ms.saturating_sub(now) <= 2000
                                    || next.stop_at_ms.saturating_sub(now) <= 2000 =>
                            {
                                Some("Permission or overnight deadline reached")
                            }
                            Ok(()) => None,
                        }
                    }
                };
                let reason = reason.or_else(|| {
                    (capacity.first_run.is_some() && !crate::capacity::first_run::enabled())
                        .then_some("Scheduled initialization capability withdrawn")
                });
                if let Some(reason) = reason {
                    let _ = client.suspend_capacity(reason.into()).await;
                    return;
                }
            }
        });
    }

    #[allow(clippy::too_many_arguments)]
    pub fn new(
        log_writer: LogWriter,
        approvals: Option<Arc<dyn ExecutorApprovalService>>,
        auto_approve: bool,
        plan_mode: bool,
        repo_context: RepoContext,
        commit_reminder: bool,
        commit_reminder_prompt: String,
        cancel: CancellationToken,
    ) -> Arc<Self> {
        let client = Arc::new(Self {
            rpc: OnceLock::new(),
            delegation: OnceLock::new(),
            delegation_requests: Mutex::new(HashSet::new()),
            elicitation_seen: Mutex::new(HashSet::new()),
            elicitations: Mutex::new(HashMap::new()),
            log_writer,
            approvals,
            auto_approve,
            native_review_enabled: AtomicBool::new(false),
            native_review_private_responses: Mutex::new(HashSet::new()),
            plan_mode,
            resolved_model: OnceLock::new(),
            continuation_runtime: OnceLock::new(),
            original_worker: OnceLock::new(),
            routing_locked: AtomicBool::new(false),
            routing_telemetry: OnceLock::new(),
            routed_effort: OnceLock::new(),
            pending_plan: Mutex::new(None),
            thread_id: Mutex::new(None),
            current_turn_id: Mutex::new(None),
            pending_feedback: Mutex::new(VecDeque::new()),
            repo_context,
            commit_reminder,
            commit_reminder_prompt,
            commit_reminder_sent: AtomicBool::new(false),
            cancel,
            self_ref: OnceLock::new(),
            exit_signal: OnceLock::new(),
            goal: Mutex::new(None),
            goal_pausing: AtomicBool::new(false),
            goal_has_token_budget: AtomicBool::new(false),
            completion_reconciliation_sent: AtomicBool::new(false),
            capacity_stopped: AtomicBool::new(false),
            scheduled_capacity: OnceLock::new(),
            graphify: OnceLock::new(),
            execution_id: OnceLock::new(),
            laptop: OnceLock::new(),
        });
        let _ = client.self_ref.set(Arc::downgrade(&client));
        client
    }

    pub async fn delegation_turn_current(&self, turn: &str) -> bool {
        !self.cancel.is_cancelled()
            && !self.goal_pausing.load(Ordering::SeqCst)
            && !self.capacity_stopped.load(Ordering::SeqCst)
            && self.scheduled_capacity.get().is_none()
            && !self.goal_has_token_budget.load(Ordering::SeqCst)
            && self.current_turn_id.lock().await.as_deref() == Some(turn)
    }

    pub fn set_delegation(&self, control: Arc<super::delegation::Delegation>) {
        let _ = self.delegation.set(control);
    }

    pub async fn abort_delegation_execution(&self, reason: &str) {
        tracing::error!(%reason, "Stopping execution with uncertain delegated state");
        let _ = super::slash_commands::log_event_raw(
            self.log_writer(),
            format!("Delegation stopped: {reason}"),
        )
        .await;
        if let Some(signal) = self.exit_signal.get() {
            signal
                .send_exit_signal(crate::executors::ExecutorExitResult::Failure)
                .await;
        }
        self.cancel.cancel();
    }

    pub async fn delegation_request(
        &self,
        method: &str,
        params: Value,
    ) -> Result<Value, ExecutorError> {
        let id = self.next_request_id();
        self.delegation_requests.lock().await.insert(id.clone());
        let request = serde_json::json!({"id":id,"method":method,"params":params});
        let wire = resume_wire_request(
            &request,
            method,
            self.continuation_runtime.get().map(String::as_str),
        )?;
        // Retain timed-out IDs until a late response arrives, so it cannot become a root session ID.
        let response: Value = tokio::time::timeout(
            Duration::from_secs(10),
            self.rpc().request(id, &wire, method, self.cancel.clone()),
        )
        .await
        .map_err(|_| ExecutorError::Io(io::Error::other("Delegation API timed out")))??;
        validate_narrow_resume(
            method,
            self.continuation_runtime.get().map(String::as_str),
            response
                .pointer("/thread/turns")
                .and_then(Value::as_array)
                .is_some_and(Vec::is_empty),
        )?;
        Ok(response)
    }

    pub fn set_exit_signal(&self, signal: ExitSignalSender) {
        let _ = self.exit_signal.set(signal);
    }

    /// Goal APIs postdate our pinned protocol types; keep this narrow wire adapter
    /// rather than upgrading every executor protocol as part of this feature.
    pub async fn goal_request(&self, method: &str, params: Value) -> Result<Value, ExecutorError> {
        if method == "thread/goal/set"
            && params["status"] == "active"
            && self.capacity_stopped.load(Ordering::SeqCst)
        {
            return Err(ExecutorError::Io(io::Error::other(
                "Scheduled execution has stopped",
            )));
        }
        let id = self.next_request_id();
        let request = serde_json::json!({"id": id, "method": method, "params": params});
        self.rpc()
            .request_with_deadline(
                id,
                &request,
                method,
                self.cancel.clone(),
                Duration::from_secs(10),
            )
            .await
    }

    pub async fn refresh_goal(&self) -> Result<(), ExecutorError> {
        let Some(thread_id) = self.thread_id.lock().await.clone() else {
            return Ok(());
        };
        match self
            .goal_request(
                "thread/goal/get",
                serde_json::json!({"threadId": thread_id}),
            )
            .await
        {
            Ok(value) => {
                self.accept_goal(value.get("goal").cloned().unwrap_or(Value::Null))
                    .await
            }
            // Older Codex versions have no goal API: ordinary sessions still work.
            Err(err)
                if err.to_string().contains("-32601")
                    || err.to_string().to_lowercase().contains("unknown method")
                    || err.to_string().to_lowercase().contains("method not found")
                    || err
                        .to_string()
                        .contains("unknown variant `thread/goal/get`")
                    || err.to_string().contains("goals feature is disabled") =>
            {
                Ok(())
            }
            Err(err) => Err(err),
        }
    }

    async fn accept_goal(&self, value: Value) -> Result<(), ExecutorError> {
        if value.is_null() {
            *self.goal.lock().await = None;
            self.goal_has_token_budget.store(false, Ordering::SeqCst);
            return Ok(());
        }
        // Native accounting is per-thread; do not let children evade a root budget.
        let budgeted = value.get("tokenBudget").is_some_and(|v| !v.is_null());
        let goal: NativeGoal =
            serde_json::from_value(value).map_err(|e| ExecutorError::Io(io::Error::other(e)))?;
        let goal = if self.scheduled_capacity.get().is_some() {
            crate::capacity::first_run::resolve_wire(goal).await?
        } else {
            goal
        };
        if let Some(capacity) = self.scheduled_capacity.get()
            && let Some(identity) = &capacity.first_run
            && *identity != crate::capacity::first_run::FirstRun::from_native(&goal)
        {
            return Err(ExecutorError::Io(io::Error::other(
                "Scheduled native goal identity changed",
            )));
        }
        if self.thread_id.lock().await.as_deref() != Some(goal.thread_id.as_str()) {
            return Ok(()); // Descendant agents never own the root goal.
        }
        self.goal_has_token_budget
            .store(budgeted && goal.status == "active", Ordering::SeqCst);
        let changes_owner = self.goal.lock().await.as_ref().is_none_or(|(old, _)| {
            old.objective != goal.objective
                || old.created_at != goal.created_at
                || old.goal_id != goal.goal_id
        });
        if goal.status == "active"
            && (budgeted || changes_owner)
            && let Some(control) = self.delegation.get()
            && control.active().await
        {
            control.close();
            self.abort_delegation_execution("Collect delegated work before changing the parent goal or adding a native token budget").await;
            return Err(ExecutorError::Io(io::Error::other(
                "Active children belong to the existing unbudgeted parent goal",
            )));
        }
        let mut guard = self.goal.lock().await;
        if let Some((old, progress)) = guard.as_mut()
            && old.objective == goal.objective
            && old.created_at == goal.created_at
        {
            *old = goal;
            goals::save(&old.thread_id, progress).await?;
        } else {
            self.completion_reconciliation_sent
                .store(false, Ordering::SeqCst);
            let progress = if let Some(capacity) = self.scheduled_capacity.get() {
                match crate::capacity::first_run::read_progress(&goal)? {
                    Some(progress) => progress,
                    None if capacity.first_run.is_some() => Progress {
                        objective: goal.objective.clone(),
                        created_at: goal.created_at,
                        ..Default::default()
                    },
                    None => {
                        return Err(ExecutorError::Io(io::Error::other(
                            "Checkpointed scheduled goal lost its progress",
                        )));
                    }
                }
            } else {
                goals::load(&goal).await?
            };
            *guard = Some((goal, progress));
        }
        Ok(())
    }

    // Steering stays in the current turn: no new goal, budget, or continuation loop.
    // Never await an RPC response in the notification reader itself.
    async fn reconcile_goal_completion(&self) {
        if self.goal_pausing.load(Ordering::SeqCst)
            || self.capacity_stopped.load(Ordering::SeqCst)
            || self.cancel.is_cancelled()
        {
            return;
        }
        let Some(turn_id) = self.current_turn_id.lock().await.clone() else {
            return;
        };
        let guard = self.goal.lock().await;
        let Some((goal, progress)) = guard.as_ref() else {
            return;
        };
        if goal.status != "complete"
            || progress.all_complete()
            || self
                .completion_reconciliation_sent
                .swap(true, Ordering::SeqCst)
        {
            return;
        }
        let thread_id = goal.thread_id.clone();
        let prompt = progress.reconciliation_prompt();
        let weak = self.self_ref.get().expect("client self reference").clone();
        tokio::spawn(async move {
            let Some(client) = weak.upgrade() else { return };
            if client.goal_pausing.load(Ordering::SeqCst)
                || client.capacity_stopped.load(Ordering::SeqCst)
                || client.cancel.is_cancelled()
            {
                return;
            }
            if let Err(err) = client
                .turn_steer(
                    thread_id,
                    turn_id,
                    vec![UserInput::Text {
                        text: prompt,
                        text_elements: vec![],
                    }],
                )
                .await
            {
                tracing::debug!("Completion reconciliation steer was not accepted: {err}");
            }
        });
    }

    pub async fn reset_goal_run(&self, scheduled: bool) -> Result<(), ExecutorError> {
        let mut guard = self.goal.lock().await;
        if let Some((goal, progress)) = guard.as_mut() {
            progress.resume(scheduled);
            goals::save(&goal.thread_id, progress).await?;
        }
        Ok(())
    }

    pub async fn pause_execution_goal(execution_process_id: Uuid) -> Result<(), ExecutorError> {
        let client = active_codex_clients()
            .lock()
            .expect("active client registry")
            .get(&execution_process_id)
            .and_then(Weak::upgrade);
        if let Some(client) = client {
            let thread_id = {
                let guard = client.goal.lock().await;
                guard
                    .as_ref()
                    .filter(|(goal, _)| goal.status == "active")
                    .map(|(goal, _)| goal.thread_id.clone())
            };
            if let Some(thread_id) = thread_id {
                client
                    .goal_request(
                        "thread/goal/set",
                        serde_json::json!({
                            "threadId": thread_id, "status": "paused"
                        }),
                    )
                    .await?;
            }
        }
        Ok(())
    }

    fn supply_goal_context(&self, turn_id: String) {
        let weak = self.self_ref.get().expect("client self reference").clone();
        tokio::spawn(async move {
            let Some(client) = weak.upgrade() else { return };
            let context = {
                let guard = client.goal.lock().await;
                guard.as_ref().filter(|(goal, _)| goal.status == "active")
                    .map(|(goal, progress)| (goal.thread_id.clone(), format!(
                        "VK durable goal checkpoint (supporting evidence; the full user objective and later corrections remain authoritative):\n{}\n{}",
                        serde_json::to_string(progress).unwrap_or_default(),
                        progress.guidance()
                    )))
            };
            if let Some((thread_id, text)) = context {
                // Pin the expected turn so a late snapshot cannot spill into a
                // later user turn. Native Codex remains the only scheduler.
                if let Err(err) = client
                    .turn_steer(
                        thread_id,
                        turn_id,
                        vec![UserInput::Text {
                            text,
                            text_elements: vec![],
                        }],
                    )
                    .await
                {
                    tracing::debug!("Goal context steer was not accepted: {err}");
                }
            }
        });
    }

    /// Must run outside the RPC reader callback: awaiting a response there would
    /// deadlock the same reader responsible for delivering that response.
    fn pause_goal(&self, reason: String, exit_after_pause: bool) {
        if self.goal_pausing.swap(true, Ordering::SeqCst) {
            return;
        }
        let weak = self.self_ref.get().expect("client self reference").clone();
        tokio::spawn(async move {
            let Some(client) = weak.upgrade() else { return };
            let Some(thread_id) = client.thread_id.lock().await.clone() else {
                return;
            };
            let result = client
                .goal_request(
                    "thread/goal/set",
                    serde_json::json!({
                        "threadId": thread_id, "status": "paused"
                    }),
                )
                .await;
            let message = match &result {
                Ok(_) => format!("Autonomous goal paused: {reason}"),
                Err(err) => format!(
                    "Autonomous execution stopped; could not persist goal pause: {err}. {reason}"
                ),
            };
            let _ = super::slash_commands::log_event_raw(client.log_writer(), message).await;
            if exit_after_pause || result.is_err() || client.current_turn_id.lock().await.is_none()
            {
                if let Some(turn_id) = client.current_turn_id.lock().await.clone() {
                    let _ = client
                        .goal_request(
                            "turn/interrupt",
                            serde_json::json!({
                                "threadId": thread_id, "turnId": turn_id
                            }),
                        )
                        .await;
                }
                if let Some(signal) = client.exit_signal.get() {
                    signal
                        .send_exit_signal(if result.is_ok() {
                            crate::executors::ExecutorExitResult::Success
                        } else {
                            crate::executors::ExecutorExitResult::Failure
                        })
                        .await;
                }
            }
            client.goal_pausing.store(false, Ordering::SeqCst);
        });
    }

    async fn goal_turn_completed(&self, turn_id: &str) -> Result<bool, ExecutorError> {
        if self.goal_pausing.load(Ordering::SeqCst) || self.capacity_stopped.load(Ordering::SeqCst)
        {
            return Ok(true);
        }
        let mut guard = self.goal.lock().await;
        let Some((goal, progress)) = guard.as_mut() else {
            return Ok(false);
        };
        if self
            .scheduled_capacity
            .get()
            .is_some_and(|c| c.first_run.is_some())
        {
            if self.plan_mode {
                self.hold_pending_initialization("Plan mode requires user review before first native initialization can be promoted").await?;
                return Ok(true);
            }
            progress.finish_turn(turn_id);
            goals::save(&goal.thread_id, progress).await?;
            if let Some(execution) = self.execution_id.get()
                && let Some(c) = crate::capacity::controller::configured()?
            {
                let mut c = c.lock().await;
                if let Err(error) = c.promote_initialization(
                    *execution,
                    goal,
                    progress,
                    turn_id,
                    crate::capacity::wall_ms(),
                ) {
                    let session = c
                        .state
                        .goals
                        .values()
                        .find(|g| {
                            g.initialization_receipt
                                .as_ref()
                                .is_some_and(|r| r.execution_id == Some(*execution))
                        })
                        .map(|g| g.session_id);
                    if let Some(session) = session {
                        c.revoke_session(session, &error.to_string())?;
                    }
                    self.pause_goal(error.to_string(), true);
                    return Ok(true);
                }
            }
        }
        if goal.status != "active" {
            if goal.status == "complete" {
                self.log_writer
                    .log_raw(
                        &serde_json::json!({
                            "method": "vk/goal/completion",
                            "params": {"metadata": progress.completion_metadata()}
                        })
                        .to_string(),
                    )
                    .await?;
            }
            return Ok(false);
        }
        let reason = progress.finish_turn(turn_id);
        goals::save(&goal.thread_id, progress).await?;
        if self.plan_mode {
            self.pause_goal(
                "Plan mode requires user review before autonomous implementation.".into(),
                true,
            );
        } else if let Some(reason) = reason {
            self.pause_goal(reason, true);
        } else {
            if progress.stagnant_turns == 3
                || (progress.stagnant_turns >= 6 && progress.stagnant_turns.is_multiple_of(6))
            {
                super::slash_commands::log_event_raw(self.log_writer(), progress.guidance())
                    .await?;
            }
            // Native Codex schedules the next turn. Never send a duplicate continue.
            let weak = self.self_ref.get().expect("client self reference").clone();
            let completed_id = turn_id.to_string();
            tokio::spawn(async move {
                sleep(Duration::from_secs(30)).await;
                let Some(client) = weak.upgrade() else { return };
                let guard = client.goal.lock().await;
                if let Some((goal, progress)) = guard.as_ref()
                    && goal.status == "active"
                    && progress.last_turn.as_deref() == Some(&completed_id)
                    && client.current_turn_id.lock().await.is_none()
                {
                    client.pause_goal("The native goal engine did not start another turn; inspect the session before resuming.".into(), true);
                }
            });
        }
        Ok(true)
    }

    pub fn connect(&self, peer: JsonRpcPeer) {
        let _ = self.rpc.set(peer);
    }

    pub fn set_original_worker_guard(&self, guard: Arc<dyn crate::original_worker::LaunchGuard>) {
        let _ = self.original_worker.set(guard);
    }

    pub(super) fn mark_laptop(&self) {
        self.lock_routed_model();
        let _ = self.laptop.set(());
    }

    // An idle app-server, registered client, queue entry or child is insufficient
    // evidence. Sample only during a native Laptop usage event and never block
    // another owner's RPC processing. The same eight turns must span both reads.
    fn observe_laptop_overlap(&self, params: &Value) -> Option<()> {
        let execution = self.execution_id.get()?;
        let thread = params["threadId"].as_str()?;
        let turn = params["turnId"].as_str()?;
        if params.pointer("/tokenUsage/last/outputTokens")?.as_u64()? == 0
            || self.thread_id.try_lock().ok()?.as_deref() != Some(thread)
            || self.current_turn_id.try_lock().ok()?.as_deref() != Some(turn)
            || self.cancel.is_cancelled()
        {
            return None;
        }
        let sample = || {
            // Drop the registry guard before upgrading any weak client. The
            // last strong reference re-enters this same mutex on Drop.
            let clients = active_codex_clients().try_lock().ok()?.clone();
            let mut active = HashMap::new();
            for (id, weak) in clients.iter() {
                let Some(client) = weak.upgrade() else {
                    continue;
                };
                if id == execution
                    || client.laptop.get().is_some()
                    || client.cancel.is_cancelled()
                    || client.capacity_stopped.load(Ordering::SeqCst)
                {
                    continue;
                }
                if let Some(native) = client.current_turn_id.try_lock().ok()?.clone() {
                    active.insert(*id, native);
                }
            }
            Some(active)
        };
        let server = sample()?;
        if super::laptop::eight_distinct_turns(turn, &server, &sample()?) {
            tracing::info!(%execution, %thread, %turn, ?server, "Laptop Codex usage overlapped eight active server turns");
        }
        Some(())
    }

    pub fn register_active_execution(execution_process_id: Uuid, client: &Arc<Self>) {
        let _ = client.execution_id.set(execution_process_id);
        active_codex_clients()
            .lock()
            .expect("active Codex client registry poisoned")
            .insert(execution_process_id, Arc::downgrade(client));
    }

    /// Existing executor ownership, including a root whose final turn has
    /// completed but whose RPC producer has not yet disconnected.
    pub fn registered_executions() -> io::Result<Vec<Uuid>> {
        let clients = active_codex_clients()
            .lock()
            .map_err(|_| io::Error::other("Native registry unavailable"))?;
        Ok(clients
            .iter()
            .filter_map(|(id, weak)| weak.upgrade().map(|_| *id))
            .collect())
    }

    pub fn unregister_active_execution(execution_process_id: Uuid) {
        active_codex_clients()
            .lock()
            .expect("active Codex client registry poisoned")
            .remove(&execution_process_id);
    }

    pub async fn steering_target(execution_id: Uuid) -> Option<(String, String)> {
        let client = active_codex_clients()
            .lock()
            .expect("active Codex client registry poisoned")
            .get(&execution_id)
            .and_then(Weak::upgrade)?;
        if client.cancel.is_cancelled() || client.capacity_stopped.load(Ordering::SeqCst) {
            return None;
        }
        let thread = client.thread_id.lock().await.clone()?;
        let turn = client.current_turn_id.lock().await.clone()?;
        Some((thread, turn))
    }

    /// One native request, fenced to the caller's observed execution and turn.
    /// A changed target is never retried against a newer turn.
    pub async fn steer_bound_turn(
        execution_id: Uuid,
        thread_id: String,
        turn_id: String,
        message: String,
    ) -> Result<bool, ExecutorError> {
        let client = active_codex_clients()
            .lock()
            .expect("active Codex client registry poisoned")
            .get(&execution_id)
            .and_then(Weak::upgrade);
        let Some(client) = client else {
            return Ok(false);
        };
        if client.cancel.is_cancelled()
            || client.capacity_stopped.load(Ordering::SeqCst)
            || client.thread_id.lock().await.as_ref() != Some(&thread_id)
            || client.current_turn_id.lock().await.as_ref() != Some(&turn_id)
        {
            return Ok(false);
        }
        let expected_turn = turn_id.clone();
        let response = tokio::time::timeout(
            Duration::from_secs(10),
            client.turn_steer(
                thread_id,
                turn_id,
                vec![UserInput::Text {
                    text: message,
                    text_elements: vec![],
                }],
            ),
        )
        .await
        .map_err(|_| ExecutorError::Io(io::Error::other("Steering response uncertain")))??;
        if response.turn_id != expected_turn {
            return Err(ExecutorError::NativeReceiptUnknown);
        }
        Ok(true)
    }

    pub async fn steer_execution(
        execution_process_id: Uuid,
        message: String,
    ) -> Result<bool, ExecutorError> {
        const STEER_READY_ATTEMPTS: usize = 40;
        const STEER_READY_RETRY_DELAY: Duration = Duration::from_millis(50);

        for attempt in 0..STEER_READY_ATTEMPTS {
            let client = {
                let mut guard = active_codex_clients()
                    .lock()
                    .expect("active Codex client registry poisoned");
                match guard.get(&execution_process_id).and_then(Weak::upgrade) {
                    Some(client) => Some(client),
                    None => {
                        guard.remove(&execution_process_id);
                        None
                    }
                }
            };

            if let Some(client) = client
                && client.steer(message.clone()).await?
            {
                return Ok(true);
            }

            if attempt + 1 < STEER_READY_ATTEMPTS {
                sleep(STEER_READY_RETRY_DELAY).await;
            }
        }

        Ok(false)
    }

    pub fn set_routing_telemetry(&self, binding: crate::routing_telemetry::NativeBinding) {
        let _ = self.routing_telemetry.set(binding);
    }
    pub fn set_routed_effort(&self, effort: codex_protocol::openai_models::ReasoningEffort) {
        let _ = self.routed_effort.set(effort);
    }

    pub fn lock_routed_model(&self) {
        self.routing_locked.store(true, Ordering::SeqCst);
    }

    pub fn set_resolved_model(&self, model: String) {
        let _ = self.resolved_model.set(model);
    }

    fn rpc(&self) -> &JsonRpcPeer {
        self.rpc.get().expect("Codex RPC peer not attached")
    }

    pub fn log_writer(&self) -> &LogWriter {
        &self.log_writer
    }

    pub async fn initialize(&self) -> Result<(), ExecutorError> {
        let request = ClientRequest::Initialize {
            request_id: self.next_request_id(),
            params: InitializeParams {
                client_info: ClientInfo {
                    name: "vibe-codex-executor".to_string(),
                    title: None,
                    version: env!("CARGO_PKG_VERSION").to_string(),
                },
                capabilities: Some(InitializeCapabilities {
                    experimental_api: true,
                    ..Default::default()
                }),
            },
        };

        let response = self
            .send_request::<InitializeResponse>(request, "initialize")
            .await?;
        let response = serde_json::to_value(response)?;
        let _ = self
            .continuation_runtime
            .set(response["userAgent"].as_str().unwrap_or_default().into());
        self.send_message(&ClientNotification::Initialized).await
    }

    /// Every production Codex executor enables this; no profile/project opt-in.
    pub fn enable_native_review(&self) {
        self.native_review_enabled.store(true, Ordering::SeqCst);
    }

    async fn native_review_config(
        &self,
        cwd: Option<String>,
        config: &mut Option<HashMap<String, Value>>,
    ) -> Result<(), ExecutorError> {
        if !self.native_review_enabled.load(Ordering::SeqCst) {
            return Ok(());
        }
        let id = self.next_request_id();
        // Config layers can contain MCP credentials. Suppress this specific raw
        // response before it reaches process logs; retain late-response privacy.
        self.native_review_private_responses
            .lock()
            .await
            .insert(id.clone());
        let request = serde_json::json!({"id":id,"method":"config/read","params":{"cwd":cwd,"includeLayers":false}});
        let response: Value = self
            .rpc()
            .request_with_deadline(
                id,
                &request,
                "native review config/read",
                self.cancel.clone(),
                Duration::from_secs(30),
            )
            .await
            .map_err(|_| {
                ExecutorError::Io(io::Error::other(
                    "Native review configuration could not be verified",
                ))
            })?;
        super::native_review::config_overrides(&response, config)
    }

    pub async fn thread_start(
        &self,
        mut params: ThreadStartParams,
    ) -> Result<ThreadStartResponse, ExecutorError> {
        if self.native_review_enabled.load(Ordering::SeqCst) {
            params.approval_policy = Some(codex_app_server_protocol::AskForApproval::OnRequest);
            if params.sandbox != Some(codex_app_server_protocol::SandboxMode::ReadOnly) {
                params.sandbox = Some(codex_app_server_protocol::SandboxMode::WorkspaceWrite);
            }
        }
        self.native_review_config(params.cwd.clone(), &mut params.config)
            .await?;
        let request = ClientRequest::ThreadStart {
            request_id: self.next_request_id(),
            params,
        };
        self.send_request(request, "thread/start").await
    }

    pub async fn thread_fork(
        &self,
        mut params: ThreadForkParams,
    ) -> Result<ThreadForkResponse, ExecutorError> {
        if self.native_review_enabled.load(Ordering::SeqCst) {
            params.approval_policy = Some(codex_app_server_protocol::AskForApproval::OnRequest);
            if params.sandbox != Some(codex_app_server_protocol::SandboxMode::ReadOnly) {
                params.sandbox = Some(codex_app_server_protocol::SandboxMode::WorkspaceWrite);
            }
        }
        self.native_review_config(params.cwd.clone(), &mut params.config)
            .await?;
        let request = ClientRequest::ThreadFork {
            request_id: self.next_request_id(),
            params,
        };
        self.send_request(request, "thread/fork").await
    }

    pub async fn thread_resume(
        &self,
        mut params: ThreadResumeParams,
    ) -> Result<ThreadResumeResponse, ExecutorError> {
        if self.native_review_enabled.load(Ordering::SeqCst) {
            params.approval_policy = Some(codex_app_server_protocol::AskForApproval::OnRequest);
            if params.sandbox != Some(codex_app_server_protocol::SandboxMode::ReadOnly) {
                params.sandbox = Some(codex_app_server_protocol::SandboxMode::WorkspaceWrite);
            }
        }
        self.native_review_config(params.cwd.clone(), &mut params.config)
            .await?;
        let _load_fence = if let Some(guard) = self.original_worker.get().filter(|g| g.worker()) {
            let fence = guard.activation(&params.thread_id, None).await?;
            let snapshot = match self
                .goal_request(
                    "thread/goal/get",
                    serde_json::json!({"threadId":params.thread_id}),
                )
                .await
            {
                Ok(snapshot) => snapshot,
                Err(_) => {
                    if guard.receipt_uncertain().await.is_err() {
                        tracing::warn!(
                            "Bounded native uncertainty could not be recorded; no replay permitted"
                        );
                    }
                    return Err(ExecutorError::NativeReceiptUnknown);
                }
            };
            crate::original_worker::worker_goal_load_allowed(&snapshot)?;
            Some(fence)
        } else {
            None
        };
        // The composer can be relinquishing this exact thread. Only a
        // definitive pre-turn refusal permits another resume. Never repeat
        // turn/start, recover unknown delivery, or replace the native thread.
        let mut delays = [150, 350, 750, 1250].into_iter();
        let busy = format!(
            "thread/resume request failed: thread {} already has an active writer",
            params.thread_id
        );
        let response: ThreadResumeResponse = loop {
            if self.cancel.is_cancelled() || self.capacity_stopped.load(Ordering::SeqCst) {
                return Err(ExecutorError::Io(io::Error::other(
                    "Thread resume cancelled",
                )));
            }
            let request = ClientRequest::ThreadResume {
                request_id: self.next_request_id(),
                params: params.clone(),
            };
            match self.send_request(request, "thread/resume").await {
                Err(ExecutorError::Io(error))
                    if params.history.is_none()
                        && params.path.is_none()
                        && !params.thread_id.is_empty()
                        && error.to_string() == busy =>
                {
                    let Some(delay) = delays.next() else {
                        return Err(ExecutorError::Io(io::Error::other(format!(
                            "{busy}. No new turn was sent. Wait for the current writer to finish and check the conversation before sending again."
                        ))));
                    };
                    tracing::info!(
                        delay_ms = delay,
                        "Waiting for the native thread writer to release ownership"
                    );
                    tokio::select! {
                        _ = self.cancel.cancelled() => return Err(ExecutorError::Io(io::Error::other("Thread resume cancelled"))),
                        _ = sleep(Duration::from_millis(delay)) => {}
                    }
                }
                other => break other?,
            }
        };
        validate_narrow_resume(
            "thread/resume",
            self.continuation_runtime.get().map(String::as_str),
            response.thread.turns.is_empty(),
        )?;
        Ok(response)
    }

    pub async fn turn_start_with_mode(
        &self,
        thread_id: String,
        input: Vec<UserInput>,
        collaboration_mode: Option<CollaborationMode>,
    ) -> Result<TurnStartResponse, ExecutorError> {
        if self.capacity_stopped.load(Ordering::SeqCst) {
            return Err(ExecutorError::Io(io::Error::other(
                "Scheduled execution has stopped",
            )));
        }
        let request = ClientRequest::TurnStart {
            request_id: self.next_request_id(),
            params: TurnStartParams {
                thread_id: thread_id.clone(),
                input,
                collaboration_mode,
                approval_policy: self
                    .native_review_enabled
                    .load(Ordering::SeqCst)
                    .then_some(codex_app_server_protocol::AskForApproval::OnRequest),
                approvals_reviewer: self
                    .native_review_enabled
                    .load(Ordering::SeqCst)
                    .then_some(codex_app_server_protocol::ApprovalsReviewer::GuardianSubagent),
                ..Default::default()
            },
        };
        let _activation_fence =
            if let Some(guard) = self.original_worker.get().filter(|g| g.worker()) {
                // Every native start, including feedback paths, passes the same
                // one-shot activation boundary. Setup above this point is not proof.
                let text = match &request {
                    ClientRequest::TurnStart { params, .. } => match params.input.as_slice() {
                        [UserInput::Text { text, .. }] => text.as_str(),
                        _ => {
                            return Err(ExecutorError::Io(io::Error::other(
                                "Bounded native input changed",
                            )));
                        }
                    },
                    _ => unreachable!(),
                };
                Some(guard.activation(&thread_id, Some(text)).await?)
            } else {
                None
            };
        let response: TurnStartResponse = self.send_request(request, "turn/start").await?;
        if let Some(binding) = self.routing_telemetry.get() {
            binding.turn(&thread_id, &response.turn.id).await;
        }
        Ok(response)
    }

    fn collaboration_mode(&self, mode: ModeKind) -> Result<CollaborationMode, ExecutorError> {
        let model = self.resolved_model.get().cloned().ok_or_else(|| {
            tracing::error!("collaboration_mode called before resolved_model was set");
            ExecutorError::Io(io::Error::other(
                "resolved model not available for collaboration mode",
            ))
        })?;
        Ok(CollaborationMode {
            mode,
            settings: Settings {
                model,
                reasoning_effort: self.routed_effort.get().copied(),
                developer_instructions: None,
            },
        })
    }

    pub fn initial_collaboration_mode(&self) -> Result<CollaborationMode, ExecutorError> {
        if self.plan_mode {
            self.collaboration_mode(ModeKind::Plan)
        } else {
            self.collaboration_mode(ModeKind::Default)
        }
    }

    pub async fn get_account(&self) -> Result<GetAccountResponse, ExecutorError> {
        let request = ClientRequest::GetAccount {
            request_id: self.next_request_id(),
            params: GetAccountParams {
                refresh_token: false,
            },
        };
        self.send_request(request, "account/read").await
    }

    pub async fn start_review(
        &self,
        thread_id: String,
        target: ReviewTarget,
    ) -> Result<ReviewStartResponse, ExecutorError> {
        let request = ClientRequest::ReviewStart {
            request_id: self.next_request_id(),
            params: ReviewStartParams {
                thread_id,
                target,
                delivery: None,
            },
        };
        self.send_request(request, "reviewStart").await
    }

    pub async fn list_mcp_server_status(
        &self,
        cursor: Option<String>,
    ) -> Result<ListMcpServerStatusResponse, ExecutorError> {
        let request = ClientRequest::McpServerStatusList {
            request_id: self.next_request_id(),
            params: ListMcpServerStatusParams {
                cursor,
                limit: None,
            },
        };
        self.send_request(request, "mcpServerStatus/list").await
    }

    pub async fn thread_compact_start(
        &self,
        thread_id: String,
    ) -> Result<ThreadCompactStartResponse, ExecutorError> {
        let request = ClientRequest::ThreadCompactStart {
            request_id: self.next_request_id(),
            params: ThreadCompactStartParams { thread_id },
        };
        self.send_request(request, "thread/compact/start").await
    }

    pub async fn thread_read(
        &self,
        thread_id: String,
    ) -> Result<ThreadReadResponse, ExecutorError> {
        let request = ClientRequest::ThreadRead {
            request_id: self.next_request_id(),
            params: ThreadReadParams {
                thread_id,
                include_turns: false,
            },
        };
        self.send_request(request, "thread/read").await
    }

    pub async fn turn_interrupt(
        &self,
        thread_id: String,
        turn_id: String,
    ) -> Result<TurnInterruptResponse, ExecutorError> {
        let request = ClientRequest::TurnInterrupt {
            request_id: self.next_request_id(),
            params: TurnInterruptParams { thread_id, turn_id },
        };
        self.send_request(request, "turn/interrupt").await
    }

    pub async fn turn_steer(
        &self,
        thread_id: String,
        turn_id: String,
        input: Vec<UserInput>,
    ) -> Result<TurnSteerResponse, ExecutorError> {
        let request = ClientRequest::TurnSteer {
            request_id: self.next_request_id(),
            params: TurnSteerParams {
                thread_id,
                input,
                expected_turn_id: turn_id,
            },
        };
        self.send_request(request, "turn/steer").await
    }

    pub async fn config_batch_write(
        &self,
        edits: Vec<ConfigEdit>,
    ) -> Result<ConfigWriteResponse, ExecutorError> {
        let request = ClientRequest::ConfigBatchWrite {
            request_id: self.next_request_id(),
            params: ConfigBatchWriteParams {
                edits,
                file_path: None,
                expected_version: None,
                reload_user_config: false,
            },
        };
        self.send_request(request, "config/batchWrite").await
    }

    pub async fn config_read(
        &self,
        cwd: Option<String>,
    ) -> Result<ConfigReadResponse, ExecutorError> {
        let request = ClientRequest::ConfigRead {
            request_id: self.next_request_id(),
            params: ConfigReadParams {
                include_layers: false,
                cwd,
            },
        };
        self.send_request(request, "config/read").await
    }

    pub async fn get_account_rate_limits(
        &self,
    ) -> Result<GetAccountRateLimitsResponse, ExecutorError> {
        let request = ClientRequest::GetAccountRateLimits {
            request_id: self.next_request_id(),
            params: None,
        };
        self.send_request(request, "account/rateLimits/read").await
    }

    async fn handle_server_request(
        &self,
        peer: &JsonRpcPeer,
        request: ServerRequest,
    ) -> Result<(), ExecutorError> {
        match request {
            ServerRequest::FileChangeRequestApproval { request_id, params } => {
                let call_id = params.item_id.clone();
                let status = self
                    .request_tool_approval("edit", "codex.apply_patch", &call_id)
                    .await
                    .inspect_err(|err| {
                        if !matches!(
                            err,
                            ExecutorError::ExecutorApprovalError(ExecutorApprovalError::Cancelled)
                        ) {
                            tracing::error!(
                                "Codex file_change approval failed for item_id={}: {err}",
                                call_id
                            );
                        }
                    })?;
                self.log_writer
                    .log_raw(
                        &Approval::approval_response(
                            call_id,
                            "codex.apply_patch".to_string(),
                            status.clone(),
                        )
                        .raw(),
                    )
                    .await?;
                let (decision, feedback) = self.file_change_decision(&status);
                let response = FileChangeRequestApprovalResponse { decision };
                send_server_response(peer, request_id, response).await?;
                if let Some(message) = feedback {
                    tracing::debug!("queueing file change denial feedback: {message}");
                    self.enqueue_feedback(format!("User feedback: {message}"))
                        .await;
                }
                Ok(())
            }
            ServerRequest::CommandExecutionRequestApproval { request_id, params } => {
                let call_id = params.item_id.clone();
                let status = self
                    .request_tool_approval("bash", "codex.exec_command", &call_id)
                    .await
                    .inspect_err(|err| {
                        if !matches!(
                            err,
                            ExecutorError::ExecutorApprovalError(ExecutorApprovalError::Cancelled)
                        ) {
                            tracing::error!(
                                "Codex command_execution approval failed for item_id={}: {err}",
                                call_id
                            );
                        }
                    })?;
                self.log_writer
                    .log_raw(
                        &Approval::approval_response(
                            call_id,
                            "codex.exec_command".to_string(),
                            status.clone(),
                        )
                        .raw(),
                    )
                    .await?;
                let (decision, feedback) = self.command_execution_decision(&status);
                let response = CommandExecutionRequestApprovalResponse { decision };
                send_server_response(peer, request_id, response).await?;
                if let Some(message) = feedback {
                    tracing::debug!("queueing exec denial feedback: {message}");
                    self.enqueue_feedback(format!("User feedback: {message}"))
                        .await;
                }
                Ok(())
            }
            ServerRequest::ToolRequestUserInput { request_id, params } => {
                let call_id = params.item_id.clone();
                let question_count = params.questions.len();
                let status = self
                    .request_question_answer(question_count, &call_id)
                    .await
                    .inspect_err(|err| {
                        if !matches!(
                            err,
                            ExecutorError::ExecutorApprovalError(ExecutorApprovalError::Cancelled)
                        ) {
                            tracing::error!(
                                "Codex question approval failed for call_id={}: {err}",
                                call_id
                            );
                        }
                    })?;
                self.log_writer
                    .log_raw(&Approval::question_response(call_id.clone(), status.clone()).raw())
                    .await?;
                let response = match &status {
                    QuestionStatus::Answered { answers } => {
                        let answers_map: HashMap<String, Vec<String>> = answers
                            .iter()
                            .map(|qa| (qa.question.clone(), qa.answer.clone()))
                            .collect();
                        answers_to_codex_format(&params.questions, &answers_map)
                    }
                    _ => ToolRequestUserInputResponse {
                        answers: HashMap::new(),
                    },
                };
                send_server_response(peer, request_id, response).await?;
                Ok(())
            }
            ServerRequest::DynamicToolCall { request_id, params } => {
                if params.tool == super::delegation::TOOL {
                    let root = self.thread_id.lock().await.as_deref()
                        == Some(params.thread_id.as_str())
                        && self.current_turn_id.lock().await.as_deref()
                            == Some(params.turn_id.as_str());
                    let control = self.delegation.get().cloned();
                    let read_or_cancel = matches!(
                        params.arguments["action"].as_str(),
                        Some("status" | "cancel")
                    );
                    if !root
                        || control.is_none()
                        || (!read_or_cancel && !self.delegation_turn_current(&params.turn_id).await)
                    {
                        return send_server_response(peer, request_id, DynamicToolCallResponse {
                            content_items:vec![DynamicToolCallOutputContentItem::InputText {text:"Delegation requires the current root turn and a configured router. New child work is unavailable during stopping, scheduled capacity runs, or an explicit native token budget. An ordinary active goal retains ownership and may delegate bounded work.".into()}],success:false}).await;
                    }
                    let client = self
                        .self_ref
                        .get()
                        .and_then(Weak::upgrade)
                        .expect("live client");
                    let peer = peer.clone();
                    // Never block the JSON-RPC reader while the tool makes nested native requests.
                    tokio::spawn(async move {
                        let result = control
                            .unwrap()
                            .handle(client, params.turn_id, params.arguments)
                            .await;
                        let success = result.is_ok();
                        let text = result.map(|v| v.to_string()).unwrap_or_else(|e| e);
                        if let Err(error) = send_server_response(
                            &peer,
                            request_id,
                            DynamicToolCallResponse {
                                content_items: vec![DynamicToolCallOutputContentItem::InputText {
                                    text,
                                }],
                                success,
                            },
                        )
                        .await
                        {
                            tracing::warn!(%error,"Delegation tool response unavailable");
                        }
                    });
                    return Ok(());
                }
                if params.tool == goals::TOOL {
                    if self.thread_id.lock().await.as_deref() != Some(params.thread_id.as_str())
                        || self.current_turn_id.lock().await.as_deref()
                            != Some(params.turn_id.as_str())
                    {
                        return send_server_response(
                            peer,
                            request_id,
                            DynamicToolCallResponse {
                                content_items: vec![DynamicToolCallOutputContentItem::InputText {
                                    text: "Checkpoint must belong to the current root turn.".into(),
                                }],
                                success: false,
                            },
                        )
                        .await;
                    }
                    let mut guard = self.goal.lock().await;
                    let result = match guard.as_mut() {
                        Some((goal, progress)) if matches!(goal.status.as_str(), "active" | "complete") => {
                            let result = progress.checkpoint(params.arguments);
                            if result.is_ok() {
                                goals::save(&goal.thread_id, progress).await?;
                                if goal.status == "active"
                                    && let Some(reason) = progress.pause_reason.clone() {
                                    self.pause_goal(reason, false);
                                }
                            }
                            self.attest_initialization_checkpoint(goal, progress, &params.turn_id, result.is_ok()).await?;
                            result
                        }
                        _ => Err("No active or completed native goal to checkpoint. Do not create a goal without user authorization.".into()),
                    };
                    let success = result.is_ok();
                    let text = match result {
                        Ok(value) => value.to_string(),
                        Err(err) => err,
                    };
                    send_server_response(
                        peer,
                        request_id,
                        DynamicToolCallResponse {
                            content_items: vec![DynamicToolCallOutputContentItem::InputText {
                                text,
                            }],
                            success,
                        },
                    )
                    .await?;
                    return Ok(());
                }
                tracing::warn!(
                    "received unsupported dynamic tool call: tool={} call_id={}",
                    params.tool,
                    params.call_id
                );
                let response = DynamicToolCallResponse {
                    content_items: vec![DynamicToolCallOutputContentItem::InputText {
                        text: format!(
                            "Dynamic tool '{}' is not supported by this client.",
                            params.tool
                        ),
                    }],
                    success: false,
                };
                send_server_response(peer, request_id, response).await?;
                Ok(())
            }
            ServerRequest::McpServerElicitationRequest { request_id, params } => {
                self.start_elicitation(peer, request_id, params).await
            }
            ServerRequest::PermissionsRequestApproval { request_id, params } => {
                let context = format!(
                    "Native permission request: {}\n{}",
                    params.reason.as_deref().unwrap_or(""),
                    serde_json::to_string(&params.permissions)?
                );
                let status = self
                    .request_tool_approval("permissions", &context, &params.item_id)
                    .await?;
                self.log_writer
                    .log_raw(
                        &Approval::approval_response(
                            params.item_id.clone(),
                            context,
                            status.clone(),
                        )
                        .raw(),
                    )
                    .await?;
                let permissions = if matches!(status, ApprovalStatus::Approved) {
                    codex_app_server_protocol::GrantedPermissionProfile {
                        network: params.permissions.network,
                        file_system: params.permissions.file_system,
                    }
                } else {
                    Default::default()
                };
                send_server_response(
                    peer,
                    request_id,
                    codex_app_server_protocol::PermissionsRequestApprovalResponse {
                        permissions,
                        scope: codex_app_server_protocol::PermissionGrantScope::Turn,
                    },
                )
                .await
            }
            ServerRequest::ChatgptAuthTokensRefresh { .. } => {
                tracing::warn!("received unhandled v2 server request: {:?}", request);
                let response = JSONRPCResponse {
                    id: request.id().clone(),
                    result: Value::Null,
                };
                peer.send(&response).await
            }
            ServerRequest::ApplyPatchApproval { .. }
            | ServerRequest::ExecCommandApproval { .. } => {
                tracing::error!(
                    "received deprecated v1 server request (session may have been started with legacy API): {:?}",
                    request
                );
                Err(ExecutorApprovalError::RequestFailed(
                    "deprecated v1 server request".to_string(),
                )
                .into())
            }
        }
    }

    async fn elicitation_diagnostic(&self, id: &RequestId, origin: &str) {
        tracing::info!(request_id = ?id, origin, "MCP approval bridge result");
        let _ = self
            .log_writer
            .log_raw(
                &serde_json::json!({
                    "McpApprovalDiagnostic": {"request_id": id, "origin": origin}
                })
                .to_string(),
            )
            .await;
    }

    async fn elicitation_validation_failure(
        &self,
        peer: &JsonRpcPeer,
        id: RequestId,
        error: super::elicitation::ConsentValidationError,
    ) -> Result<(), ExecutorError> {
        // Fixed reason/messages and numeric limits only, never invocation values.
        tracing::info!(request_id = ?id, reason = error.reason, "MCP consent validation failed; no review requested");
        self.log_writer
            .log_raw(
                &serde_json::json!({
                    "McpApprovalDiagnostic": {"request_id":id, "origin":"consent_validation_failed",
                        "validation":error, "review_requested":false, "dispatch_allowed":false}
                })
                .to_string(),
            )
            .await?;
        send_server_response(peer, id, super::elicitation::validation_response(&error)).await
    }

    async fn elicitation_context_valid(
        &self,
        params: &codex_app_server_protocol::McpServerElicitationRequestParams,
    ) -> bool {
        self.thread_id.lock().await.as_deref() == Some(params.thread_id.as_str())
            && self
                .current_turn_id
                .lock()
                .await
                .as_ref()
                .is_some_and(|turn| {
                    params
                        .turn_id
                        .as_ref()
                        .is_none_or(|requested| requested == turn)
                })
    }

    async fn start_elicitation(
        &self,
        peer: &JsonRpcPeer,
        id: RequestId,
        mut params: codex_app_server_protocol::McpServerElicitationRequestParams,
    ) -> Result<(), ExecutorError> {
        use codex_app_server_protocol::McpServerElicitationAction::Cancel;

        use super::elicitation;
        // IDs are scoped to this client/connection. Replayed IDs cannot create
        // another approval, reuse consent, or send a second conflicting response.
        if !self.elicitation_seen.lock().await.insert(id.clone()) {
            if let Some(cancel) = self.elicitations.lock().await.get(&id) {
                cancel.cancel();
            }
            self.elicitation_diagnostic(&id, "duplicate_request").await;
            return Ok(());
        }
        let origin = if self.cancel.is_cancelled() || peer.disconnected().is_cancelled() {
            Some("process_stopped_or_disconnected")
        } else if !self.elicitation_context_valid(&params).await {
            Some("stale_context")
        } else {
            None
        };
        if let Some(origin) = origin {
            self.elicitation_diagnostic(&id, origin).await;
            return send_server_response(peer, id, elicitation::response(Cancel)).await;
        }
        let consent_summary = match elicitation::validate_consent(&params) {
            Ok(summary) => summary,
            Err(error) => {
                return self.elicitation_validation_failure(peer, id, error).await;
            }
        };
        // A nullable provider turn is best-effort correlation, not permission
        // to carry consent into a later turn.
        if params.turn_id.is_none() {
            params.turn_id = self.current_turn_id.lock().await.clone();
        }
        let client = self
            .self_ref
            .get()
            .and_then(Weak::upgrade)
            .expect("live client");
        let peer = peer.clone();
        let cancelled = self.cancel.child_token();
        self.elicitations
            .lock()
            .await
            .insert(id.clone(), cancelled.clone());
        // Keep reading lifecycle/stop messages and concurrent requests while
        // the operator decides. This is independent of command auto_approve.
        tokio::spawn(async move {
            let disconnected = peer.disconnected();
            let watcher_cancel = cancelled.clone();
            let watcher = tokio::spawn(async move {
                disconnected.cancelled().await;
                watcher_cancel.cancel();
            });
            let call_id = format!("vk-mcp-{}", Uuid::new_v4());
            let result = async {
                if cancelled.is_cancelled() {
                    return Err(ExecutorApprovalError::Cancelled);
                }
                let service = client
                    .approvals
                    .as_ref()
                    .ok_or(ExecutorApprovalError::ServiceUnavailable)?;
                let approval_id = service.create_mcp_tool_approval(&consent_summary).await?;
                if client
                    .log_writer
                    .log_raw(
                        &Approval::McpApprovalRequested {
                            call_id: call_id.clone(),
                            approval_id: approval_id.clone(),
                            message: consent_summary,
                            server_name: params.server_name.clone(),
                        }
                        .raw(),
                    )
                    .await
                    .is_err()
                {
                    cancelled.cancel();
                }
                // The normal bridge cancels/removes pending UI state when this
                // token fires, including disconnect, resolved request and stop.
                service
                    .wait_tool_approval(&approval_id, cancelled.clone())
                    .await
            }
            .await;
            watcher.abort();
            let (mut action, mut origin) = elicitation::outcome(result);
            if peer.disconnected().is_cancelled() {
                action = Cancel;
                origin = "disconnected";
            } else if client.cancel.is_cancelled() {
                action = Cancel;
                origin = "process_stopped";
            } else if cancelled.is_cancelled() {
                action = Cancel;
                origin = "request_cancelled";
            } else if !client.elicitation_context_valid(&params).await {
                action = Cancel;
                origin = "stale_context";
            }
            client.elicitations.lock().await.remove(&id);
            let _ = client
                .log_writer
                .log_raw(
                    &Approval::McpApprovalResolved {
                        call_id,
                        action,
                        origin: origin.to_owned(),
                    }
                    .raw(),
                )
                .await;
            client.elicitation_diagnostic(&id, origin).await;
            if send_server_response(&peer, id.clone(), elicitation::response(action))
                .await
                .is_err()
            {
                client
                    .elicitation_diagnostic(&id, "response_disconnected")
                    .await;
            }
        });
        Ok(())
    }

    async fn request_tool_approval(
        &self,
        tool_name: &str,
        display_tool_name: &str,
        tool_call_id: &str,
    ) -> Result<ApprovalStatus, ExecutorError> {
        if self.auto_approve && !self.native_review_enabled.load(Ordering::SeqCst) {
            return Ok(ApprovalStatus::Approved);
        }
        let approval_service = self
            .approvals
            .as_ref()
            .ok_or(ExecutorApprovalError::ServiceUnavailable)?;

        if self.native_review_enabled.load(Ordering::SeqCst)
            && !approval_service.supports_interactive_approvals()
        {
            return Err(ExecutorApprovalError::ServiceUnavailable.into());
        }
        let approval_id = approval_service
            .create_tool_approval(tool_name)
            .or_else(|err| async {
                self.handle_approval_error(display_tool_name, tool_call_id)
                    .await;
                Err(err)
            })
            .await?;

        let _ = self
            .log_writer
            .log_raw(
                &Approval::approval_requested(
                    tool_call_id.to_string(),
                    display_tool_name.to_string(),
                    approval_id.clone(),
                )
                .raw(),
            )
            .await;

        approval_service
            .wait_tool_approval(&approval_id, self.cancel.clone())
            .or_else(|err| async {
                self.handle_approval_error(display_tool_name, tool_call_id)
                    .await;
                Err(err)
            })
            .await
            .map_err(ExecutorError::from)
    }

    async fn handle_approval_error(&self, display_tool_name: &str, tool_call_id: &str) {
        let _ = self
            .log_writer
            .log_raw(
                &Approval::approval_response(
                    tool_call_id.to_string(),
                    display_tool_name.to_string(),
                    ApprovalStatus::TimedOut,
                )
                .raw(),
            )
            .await;
    }

    async fn request_question_answer(
        &self,
        question_count: usize,
        tool_call_id: &str,
    ) -> Result<QuestionStatus, ExecutorError> {
        let approval_service = self
            .approvals
            .as_ref()
            .ok_or(ExecutorApprovalError::ServiceUnavailable)?;

        let approval_id = approval_service
            .create_question_approval("question", question_count)
            .or_else(|err| async {
                self.handle_question_error(tool_call_id).await;
                Err(err)
            })
            .await?;

        let _ = self
            .log_writer
            .log_raw(
                &Approval::approval_requested(
                    tool_call_id.to_string(),
                    "codex.question".to_string(),
                    approval_id.clone(),
                )
                .raw(),
            )
            .await;

        approval_service
            .wait_question_answer(&approval_id, self.cancel.clone())
            .or_else(|err| async {
                self.handle_question_error(tool_call_id).await;
                Err(err)
            })
            .await
            .map_err(ExecutorError::from)
    }

    async fn handle_question_error(&self, tool_call_id: &str) {
        let _ = self
            .log_writer
            .log_raw(
                &Approval::question_response(tool_call_id.to_string(), QuestionStatus::TimedOut)
                    .raw(),
            )
            .await;
    }

    async fn handle_plan_completed(&self, plan: PendingPlan) -> Result<bool, ExecutorError> {
        let approval_service = self
            .approvals
            .as_ref()
            .ok_or(ExecutorApprovalError::ServiceUnavailable)?;

        let approval_id = approval_service
            .create_tool_approval("plan")
            .or_else(|err| async {
                self.handle_approval_error("codex.plan", &plan.item_id)
                    .await;
                Err(err)
            })
            .await?;

        let _ = self
            .log_writer
            .log_raw(
                &Approval::approval_requested(
                    plan.item_id.clone(),
                    "codex.plan".to_string(),
                    approval_id.clone(),
                )
                .raw(),
            )
            .await;

        let status = approval_service
            .wait_tool_approval(&approval_id, self.cancel.clone())
            .or_else(|err| async {
                self.handle_approval_error("codex.plan", &plan.item_id)
                    .await;
                Err(err)
            })
            .await
            .map_err(ExecutorError::from)?;

        self.log_writer
            .log_raw(
                &Approval::approval_response(
                    plan.item_id,
                    "codex.plan".to_string(),
                    status.clone(),
                )
                .raw(),
            )
            .await?;

        let Some(thread_id) = self.thread_id.lock().await.clone() else {
            return Ok(true);
        };

        match status {
            ApprovalStatus::Approved => {
                self.spawn_turn_start(
                    thread_id,
                    "Implement the plan.".to_string(),
                    Some(self.collaboration_mode(ModeKind::Default)?),
                );
                Ok(false)
            }
            ApprovalStatus::Denied { reason } => {
                let feedback = reason
                    .as_ref()
                    .map(|s| s.trim())
                    .filter(|s| !s.is_empty())
                    .map(|s| s.to_string());
                if let Some(feedback_text) = feedback {
                    self.spawn_turn_start(
                        thread_id,
                        format!("User feedback on the plan: {feedback_text}"),
                        Some(self.collaboration_mode(ModeKind::Plan)?),
                    );
                    Ok(false)
                } else {
                    Ok(true)
                }
            }
            ApprovalStatus::TimedOut | ApprovalStatus::Pending => Ok(true),
        }
    }

    pub async fn register_session(&self, thread_id: &str) -> Result<(), ExecutorError> {
        {
            let mut guard = self.thread_id.lock().await;
            guard.replace(thread_id.to_string());
        }
        self.flush_pending_feedback().await;
        Ok(())
    }

    async fn send_message<M>(&self, message: &M) -> Result<(), ExecutorError>
    where
        M: Serialize + Sync,
    {
        self.rpc().send(message).await
    }

    async fn send_request<R>(&self, request: ClientRequest, label: &str) -> Result<R, ExecutorError>
    where
        R: DeserializeOwned + std::fmt::Debug,
    {
        let request_id = request_id(&request);
        let wire = resume_wire_request(
            &request,
            label,
            self.continuation_runtime.get().map(String::as_str),
        )?;
        if let Some(guard) = self.original_worker.get().filter(|g| g.worker())
            && matches!(label, "thread/resume" | "turn/start")
        {
            let result = self
                .rpc()
                .request_with_deadline(
                    request_id,
                    &wire,
                    label,
                    self.cancel.clone(),
                    Duration::from_secs(10),
                )
                .await;
            if result.is_err() {
                if guard.receipt_uncertain().await.is_err() {
                    tracing::warn!(
                        "Bounded native uncertainty could not be recorded; no replay permitted"
                    );
                }
                return Err(ExecutorError::NativeReceiptUnknown);
            }
            result
        } else {
            self.rpc()
                .request(request_id, &wire, label, self.cancel.clone())
                .await
        }
    }

    fn next_request_id(&self) -> RequestId {
        self.rpc().next_request_id()
    }

    fn command_execution_decision(
        &self,
        status: &ApprovalStatus,
    ) -> (CommandExecutionApprovalDecision, Option<String>) {
        if self.auto_approve && !self.native_review_enabled.load(Ordering::SeqCst) {
            return (CommandExecutionApprovalDecision::AcceptForSession, None);
        }

        match status {
            ApprovalStatus::Approved => (CommandExecutionApprovalDecision::Accept, None),
            ApprovalStatus::Denied { reason } => {
                let feedback = reason
                    .as_ref()
                    .map(|s| s.trim())
                    .filter(|s| !s.is_empty())
                    .map(|s| s.to_string());
                if feedback.is_some() {
                    (CommandExecutionApprovalDecision::Cancel, feedback)
                } else {
                    (CommandExecutionApprovalDecision::Decline, None)
                }
            }
            ApprovalStatus::TimedOut => (CommandExecutionApprovalDecision::Decline, None),
            ApprovalStatus::Pending => (CommandExecutionApprovalDecision::Decline, None),
        }
    }

    fn file_change_decision(
        &self,
        status: &ApprovalStatus,
    ) -> (FileChangeApprovalDecision, Option<String>) {
        if self.auto_approve && !self.native_review_enabled.load(Ordering::SeqCst) {
            return (FileChangeApprovalDecision::AcceptForSession, None);
        }

        match status {
            ApprovalStatus::Approved => (FileChangeApprovalDecision::Accept, None),
            ApprovalStatus::Denied { reason } => {
                let feedback = reason
                    .as_ref()
                    .map(|s| s.trim())
                    .filter(|s| !s.is_empty())
                    .map(|s| s.to_string());
                if feedback.is_some() {
                    (FileChangeApprovalDecision::Cancel, feedback)
                } else {
                    (FileChangeApprovalDecision::Decline, None)
                }
            }
            ApprovalStatus::TimedOut => (FileChangeApprovalDecision::Decline, None),
            ApprovalStatus::Pending => (FileChangeApprovalDecision::Decline, None),
        }
    }

    async fn enqueue_feedback(&self, message: String) {
        if message.trim().is_empty() {
            return;
        }
        let mut guard = self.pending_feedback.lock().await;
        guard.push_back(message);
    }

    pub async fn steer(&self, message: String) -> Result<bool, ExecutorError> {
        let message = message.trim();
        if message.is_empty() {
            return Ok(false);
        }
        let thread_id = self.thread_id.lock().await.clone();
        let turn_id = self.current_turn_id.lock().await.clone();
        let (Some(thread_id), Some(turn_id)) = (thread_id, turn_id) else {
            return Ok(false);
        };

        tracing::debug!(
            thread_id = %thread_id,
            turn_id = %turn_id,
            "steering active Codex turn"
        );
        self.turn_steer(
            thread_id,
            turn_id,
            vec![UserInput::Text {
                text: message.to_string(),
                text_elements: vec![],
            }],
        )
        .await?;
        Ok(true)
    }

    async fn has_pending_feedback(&self) -> bool {
        !self.pending_feedback.lock().await.is_empty()
    }

    async fn interrupt_current_turn_if_pending(&self) -> Result<(), ExecutorError> {
        if !self.has_pending_feedback().await {
            return Ok(());
        }

        let thread_id = self.thread_id.lock().await.clone();
        let turn_id = self.current_turn_id.lock().await.clone();
        if let (Some(thread_id), Some(turn_id)) = (thread_id, turn_id) {
            tracing::debug!(
                thread_id = %thread_id,
                turn_id = %turn_id,
                "interrupting Codex turn for pending follow-up"
            );
            if let Err(err) = self.turn_interrupt(thread_id, turn_id).await {
                tracing::warn!("failed to interrupt Codex turn for pending follow-up: {err}");
            }
        }

        Ok(())
    }

    /// Sends pending feedback messages as new turns.
    /// Returns `true` if any messages were sent.
    async fn flush_pending_feedback(&self) -> bool {
        let messages: Vec<String> = {
            let mut guard = self.pending_feedback.lock().await;
            guard.drain(..).collect()
        };

        if messages.is_empty() {
            return false;
        }

        let Some(thread_id) = self.thread_id.lock().await.clone() else {
            tracing::warn!(
                "pending Codex feedback but thread id unavailable; dropping {} messages",
                messages.len()
            );
            return false;
        };

        let mut sent = false;
        for message in messages {
            let trimmed = message.trim();
            if trimmed.is_empty() {
                continue;
            }
            self.spawn_user_message(thread_id.clone(), trimmed.to_string());
            sent = true;
        }
        sent
    }

    fn spawn_turn_start(
        &self,
        thread_id: String,
        message: String,
        collaboration_mode: Option<CollaborationMode>,
    ) {
        let peer = self.rpc().clone();
        let cancel = self.cancel.clone();
        let bounded = self.original_worker.get().filter(|g| g.worker()).cloned();
        let activation_input = message.clone();
        let activation_thread = thread_id.clone();
        let request = ClientRequest::TurnStart {
            request_id: peer.next_request_id(),
            params: TurnStartParams {
                thread_id,
                input: vec![UserInput::Text {
                    text: message,
                    text_elements: vec![],
                }],
                collaboration_mode,
                approval_policy: self
                    .native_review_enabled
                    .load(Ordering::SeqCst)
                    .then_some(codex_app_server_protocol::AskForApproval::OnRequest),
                approvals_reviewer: self
                    .native_review_enabled
                    .load(Ordering::SeqCst)
                    .then_some(codex_app_server_protocol::ApprovalsReviewer::GuardianSubagent),
                ..Default::default()
            },
        };
        tokio::spawn(async move {
            let _activation_fence = match &bounded {
                Some(guard) => match guard
                    .activation(&activation_thread, Some(&activation_input))
                    .await
                {
                    Ok(fence) => Some(fence),
                    Err(_) => {
                        tracing::warn!("Bounded feedback activation refused; no native turn sent");
                        return;
                    }
                },
                None => None,
            };
            let result = if bounded.is_some() {
                peer.request_with_deadline::<TurnStartResponse, _>(
                    request_id(&request),
                    &request,
                    "turn/start",
                    cancel,
                    Duration::from_secs(10),
                )
                .await
            } else {
                peer.request::<TurnStartResponse, _>(
                    request_id(&request),
                    &request,
                    "turn/start",
                    cancel,
                )
                .await
            };
            if result.is_err() {
                if let Some(guard) = bounded
                    && guard.receipt_uncertain().await.is_err()
                {
                    tracing::warn!(
                        "Bounded native uncertainty could not be recorded; no replay permitted"
                    );
                }
                tracing::warn!("Native user-message receipt unavailable; outcome unknown");
            }
        });
    }

    fn spawn_user_message(&self, thread_id: String, message: String) {
        self.spawn_turn_start(thread_id, message, None);
    }
}

#[async_trait]
impl JsonRpcCallbacks for AppServerClient {
    async fn on_request(
        &self,
        peer: &JsonRpcPeer,
        raw: &str,
        request: JSONRPCRequest,
    ) -> Result<(), ExecutorError> {
        // Elicitation metadata may contain credentials, form values or tool prompts.
        // Only validated, redacted invocation context is retained for consent.
        if request.method == "mcpServer/elicitation/request" {
            return match ServerRequest::try_from(request.clone()) {
                Ok(ServerRequest::McpServerElicitationRequest { request_id, params }) => {
                    self.start_elicitation(peer, request_id, params).await
                }
                _ => {
                    if !self
                        .elicitation_seen
                        .lock()
                        .await
                        .insert(request.id.clone())
                    {
                        if let Some(cancel) = self.elicitations.lock().await.get(&request.id) {
                            cancel.cancel();
                        }
                        self.elicitation_diagnostic(&request.id, "duplicate_request")
                            .await;
                        return Ok(());
                    }
                    self.elicitation_validation_failure(peer, request.id, super::elicitation::ConsentValidationError {
                        reason: "malformed_or_unsupported",
                        message: "This approval request is malformed or unsupported. No approval was requested or granted.",
                        observed: None,
                        limit: None,
                    }).await
                }
            };
        }
        self.log_writer.log_raw(raw).await?;
        match ServerRequest::try_from(request.clone()) {
            Ok(server_request) => self.handle_server_request(peer, server_request).await,
            Err(err) => {
                tracing::debug!("Unhandled server request `{}`: {err}", request.method);
                let response = JSONRPCResponse {
                    id: request.id,
                    result: Value::Null,
                };
                peer.send(&response).await
            }
        }
    }

    async fn on_response(
        &self,
        _peer: &JsonRpcPeer,
        raw: &str,
        response: &JSONRPCResponse,
    ) -> Result<(), ExecutorError> {
        if self
            .native_review_private_responses
            .lock()
            .await
            .remove(&response.id)
        {
            return Ok(());
        }
        if self.delegation_requests.lock().await.remove(&response.id) {
            return self.log_writer.log_raw(&serde_json::json!({"method":"vk/delegation/native","params":{"response":response}}).to_string()).await;
        }
        self.log_writer.log_raw(raw).await
    }

    async fn on_error(
        &self,
        _peer: &JsonRpcPeer,
        raw: &str,
        error: &JSONRPCError,
    ) -> Result<(), ExecutorError> {
        if self
            .native_review_private_responses
            .lock()
            .await
            .remove(&error.id)
        {
            return Ok(());
        }
        if self.delegation_requests.lock().await.remove(&error.id) {
            return self
                .log_writer
                .log_raw(
                    &serde_json::json!({"method":"vk/delegation/native","params":{"error":error}})
                        .to_string(),
                )
                .await;
        }
        self.log_writer.log_raw(raw).await
    }

    async fn on_notification(
        &self,
        _peer: &JsonRpcPeer,
        raw: &str,
        notification: JSONRPCNotification,
    ) -> Result<bool, ExecutorError> {
        if notification.method == "thread/tokenUsage/updated"
            && let Some(run) = self.graphify.get()
            && let Some(params) = &notification.params
            && let Some(thread) = params["threadId"].as_str()
            && let Some(turn) = params["turnId"].as_str()
            && self
                .thread_id
                .try_lock()
                .is_ok_and(|id| id.as_deref() == Some(thread))
            && self
                .current_turn_id
                .try_lock()
                .is_ok_and(|id| id.as_deref() == Some(turn))
        {
            run.observe(params, self.resolved_model.get());
        }
        // Dormant unless the trusted existing host explicitly binds this execution.
        // Capture rate windows before the normal raw-log suppression; preserve all
        // existing retry/approval/routing behavior. Observability cannot launch work.
        if let Some(execution) = self.execution_id.get()
            && let Some(params) = &notification.params
            && let Err(error) = crate::provider_failover::observer::codex(
                &execution.to_string(),
                &notification.method,
                params,
            )
        {
            tracing::warn!(%execution, %error, "Provider observation held; execution behavior unchanged");
        }
        if matches!(
            notification.method.as_str(),
            "turn/started" | "turn/completed"
        ) && notification
            .params
            .as_ref()
            .and_then(|p| p.get("threadId"))
            .and_then(Value::as_str)
            == self.thread_id.lock().await.as_deref()
        {
            for cancel in self.elicitations.lock().await.values() {
                cancel.cancel();
            }
        }
        if notification.method == "serverRequest/resolved"
            && let Some(params) = &notification.params
            && let Some(id) = params.get("requestId")
            && let Ok(id) = serde_json::from_value::<RequestId>(id.clone())
            && let Some(cancel) = self.elicitations.lock().await.get(&id)
        {
            cancel.cancel();
        }
        let method = notification.method.as_str();
        if self.laptop.get().is_some()
            && method == "thread/tokenUsage/updated"
            && let Some(params) = notification.params.as_ref()
        {
            self.observe_laptop_overlap(params);
        }
        // A provider error/retry is ambiguous first-run work. Revoke before
        // the native engine can turn a retry into another initialization.
        if method == "error"
            && notification
                .params
                .as_ref()
                .and_then(|p| p.get("threadId"))
                .and_then(Value::as_str)
                == self.thread_id.lock().await.as_deref()
        {
            self.hold_pending_initialization(
                "First native provider turn failed or may retry; inspect before any further work",
            )
            .await?;
        }
        if let Some(control) = self.delegation.get() {
            match control
                .observe(
                    self,
                    method,
                    notification.params.as_ref().unwrap_or(&Value::Null),
                    raw,
                )
                .await
            {
                Ok(true) => return Ok(false),
                Ok(false) => {}
                Err(error) => {
                    self.abort_delegation_execution(&error).await;
                    return Err(ExecutorError::Io(io::Error::other(error)));
                }
            }
        }
        if should_log_notification(method) {
            self.log_writer.log_raw(raw).await?;
        }

        if method == "model/rerouted" && self.routing_locked.load(Ordering::SeqCst) {
            return Err(ExecutorError::Io(io::Error::other(
                "Provider changed an automatically routed model; execution stopped for review",
            )));
        }
        if method == "thread/goal/updated"
            && let Some(params) = notification.params.as_ref()
            && params.get("threadId").and_then(Value::as_str)
                == self.thread_id.lock().await.as_deref()
        {
            self.accept_goal(params.get("goal").cloned().unwrap_or(Value::Null))
                .await?;
            self.reconcile_goal_completion().await;
        }
        if method == "thread/goal/cleared"
            && let Some(params) = notification.params.as_ref()
            && params.get("threadId").and_then(Value::as_str)
                == self.thread_id.lock().await.as_deref()
        {
            self.hold_pending_initialization("Native goal removed during first run")
                .await?;
            *self.goal.lock().await = None;
            self.goal_has_token_budget.store(false, Ordering::SeqCst);
        }
        // Existing threads cannot retrofit dynamic tools in Codex 0.153.4.
        // Accept the same checkpoint contract from a root assistant item only.
        if method == "item/completed"
            && let Some(params) = notification.params.as_ref()
            && params.get("threadId").and_then(Value::as_str)
                == self.thread_id.lock().await.as_deref()
            && params.get("turnId").and_then(Value::as_str)
                == self.current_turn_id.lock().await.as_deref()
            && params.pointer("/item/type").and_then(Value::as_str) == Some("agentMessage")
            && let Some(text) = params.pointer("/item/text").and_then(Value::as_str)
            && let Some(args) = goals::checkpoint_from_message(text)
        {
            let mut guard = self.goal.lock().await;
            if let Some((goal, progress)) = guard.as_mut()
                && matches!(goal.status.as_str(), "active" | "complete")
            {
                match progress.checkpoint(args) {
                    Ok(_) => {
                        goals::save(&goal.thread_id, progress).await?;
                        self.attest_initialization_checkpoint(
                            goal,
                            progress,
                            params.get("turnId").and_then(Value::as_str).unwrap_or(""),
                            true,
                        )
                        .await?;
                        if goal.status == "active"
                            && let Some(reason) = progress.pause_reason.clone()
                        {
                            self.pause_goal(reason, false);
                        }
                    }
                    Err(error) => {
                        self.attest_initialization_checkpoint(
                            goal,
                            progress,
                            params.get("turnId").and_then(Value::as_str).unwrap_or(""),
                            false,
                        )
                        .await?;
                        if goal.status == "active" {
                            self.pause_goal(format!("Invalid goal checkpoint: {error}"), false);
                        } else {
                            tracing::warn!("Invalid completion checkpoint: {error}");
                        }
                    }
                }
            }
        }

        if method == "turn/started"
            && let Some(ref params) = notification.params
            && let Ok(started) = serde_json::from_value::<TurnStartedNotification>(params.clone())
        {
            if self.thread_id.lock().await.as_deref() != Some(started.thread_id.as_str()) {
                return Ok(false);
            }
            {
                let mut guard = self.current_turn_id.lock().await;
                guard.replace(started.turn.id.clone());
            }
            if let Some(binding) = self.routing_telemetry.get() {
                binding.turn(&started.thread_id, &started.turn.id).await;
            }
            self.interrupt_current_turn_if_pending().await?;
            self.supply_goal_context(started.turn.id);
        }

        // Detect completed plan items in the notification stream
        if self.plan_mode
            && method == "item/completed"
            && let Some(ref params) = notification.params
            && let Ok(completed) =
                serde_json::from_value::<ItemCompletedNotification>(params.clone())
            && let ThreadItem::Plan { id, .. } = completed.item
        {
            *self.pending_plan.lock().await = Some(PendingPlan { item_id: id });
        }

        // V2 turn completion detection
        if method == "turn/completed" {
            let mut keep_alive = false;

            if let Some(params) = notification.params
                && let Ok(completed) = serde_json::from_value::<GoalTurnCompleted>(params)
            {
                if self.thread_id.lock().await.as_deref() != Some(completed.thread_id.as_str()) {
                    return Ok(false);
                }
                {
                    let mut guard = self.current_turn_id.lock().await;
                    if guard.as_deref() == Some(completed.turn.id.as_str()) {
                        guard.take();
                    }
                }

                if let Some(control) = self.delegation.get()
                    && control.active().await
                {
                    control.close();
                    let control = control.clone();
                    let client = self
                        .self_ref
                        .get()
                        .and_then(Weak::upgrade)
                        .expect("live client");
                    tokio::spawn(async move {
                        let _ = tokio::time::timeout(
                            Duration::from_secs(2),
                            control.cancel_all(&client),
                        )
                        .await;
                        client.abort_delegation_execution("Parent ended before collecting active children; children interrupted, working files preserved").await;
                    });
                    return Ok(false);
                }
                if completed.turn.status == TurnStatus::Failed {
                    self.hold_pending_initialization("First native turn failed")
                        .await?;
                    return Err(ExecutorError::Io(io::Error::other(
                        "Codex native turn failed",
                    )));
                }
                if completed.turn.status == TurnStatus::Interrupted {
                    self.hold_pending_initialization("First native turn interrupted")
                        .await?;
                    tracing::debug!("codex turn interrupted; flushing feedback queue");
                    if self.flush_pending_feedback().await {
                        keep_alive = true;
                    }
                } else if self.has_pending_feedback().await {
                    tracing::debug!(
                        "codex turn completed with pending follow-up; starting next turn"
                    );
                    if self.flush_pending_feedback().await {
                        keep_alive = true;
                    }
                }
                if !keep_alive {
                    if completed.turn.status == TurnStatus::Completed {
                        keep_alive = self.goal_turn_completed(&completed.turn.id).await?;
                    } else {
                        // Errors and user interrupts are never continuation signals.
                        return Ok(true);
                    }
                }
            }

            // Handle plan approval on turn completion
            let pending = if self.plan_mode {
                self.pending_plan.lock().await.take()
            } else {
                None
            };
            if let Some(plan) = pending {
                return self.handle_plan_completed(plan).await;
            }

            // Handle commit reminder on turn completion
            if !keep_alive
                && self.goal.lock().await.is_none()
                && self.commit_reminder
                && !self.commit_reminder_sent.swap(true, Ordering::SeqCst)
                && let status = self.repo_context.check_uncommitted_changes().await
                && !status.is_empty()
                && let Some(thread_id) = self.thread_id.lock().await.clone()
            {
                let prompt = format!("{}\n{}", self.commit_reminder_prompt, status);
                self.spawn_user_message(thread_id, prompt);
                return Ok(false);
            }

            return Ok(!keep_alive);
        }

        Ok(false)
    }

    async fn on_non_json(&self, raw: &str) -> Result<(), ExecutorError> {
        self.log_writer.log_raw(raw).await?;
        Ok(())
    }
}

async fn send_server_response<T>(
    peer: &JsonRpcPeer,
    request_id: RequestId,
    response: T,
) -> Result<(), ExecutorError>
where
    T: Serialize,
{
    let payload = JSONRPCResponse {
        id: request_id,
        result: serde_json::to_value(response)
            .map_err(|err| ExecutorError::Io(io::Error::other(err.to_string())))?,
    };

    peer.send(&payload).await
}

/// Convert our `HashMap<question_text, Vec<answer_labels>>` answer format to
/// Codex's `HashMap<question_id, ToolRequestUserInputAnswer>` format.
fn answers_to_codex_format(
    questions: &[ToolRequestUserInputQuestion],
    answers: &HashMap<String, Vec<String>>,
) -> ToolRequestUserInputResponse {
    let codex_answers = questions
        .iter()
        .filter_map(|q| {
            answers.get(&q.question).map(|answer_vec| {
                (
                    q.id.clone(),
                    ToolRequestUserInputAnswer {
                        answers: answer_vec.clone(),
                    },
                )
            })
        })
        .collect();

    ToolRequestUserInputResponse {
        answers: codex_answers,
    }
}

fn request_id(request: &ClientRequest) -> RequestId {
    request.id().clone()
}

fn should_log_notification(method: &str) -> bool {
    !matches!(method, "account/rateLimits/updated")
}

#[derive(Clone)]
pub struct LogWriter {
    writer: Arc<Mutex<BufWriter<Box<dyn AsyncWrite + Send + Unpin>>>>,
}

impl LogWriter {
    pub fn new(writer: impl AsyncWrite + Send + Unpin + 'static) -> Self {
        Self {
            writer: Arc::new(Mutex::new(BufWriter::new(Box::new(writer)))),
        }
    }

    pub async fn log_raw(&self, raw: &str) -> Result<(), ExecutorError> {
        let mut guard = self.writer.lock().await;
        guard
            .write_all(raw.as_bytes())
            .await
            .map_err(ExecutorError::Io)?;
        guard.write_all(b"\n").await.map_err(ExecutorError::Io)?;
        guard.flush().await.map_err(ExecutorError::Io)?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use codex_app_server_protocol::ThreadResumeParams;

    use super::*;

    async fn spawn_resume_fixture(
        runtime: &str,
    ) -> (
        Arc<AppServerClient>,
        tokio::process::Child,
        tokio::process::ChildStderr,
        tempfile::NamedTempFile,
        CancellationToken,
    ) {
        use std::process::Stdio;

        let mut full: Value =
            serde_json::from_str(include_str!("fixtures/new-error-resume.json")).unwrap();
        // Make accidental historical replay visible in persisted byte counts.
        let message = full["thread"]["turns"][0]["error"]["message"]
            .as_str()
            .unwrap()
            .to_owned();
        full["thread"]["turns"][0]["error"]["message"] =
            Value::String(message + &"historical-payload".repeat(2048));
        let mut empty = full.clone();
        empty["thread"]["turns"] = serde_json::json!([]);
        let mut child = tokio::process::Command::new("python3")
            .args([
                "-u",
                "-c",
                r#"
import json, sys
runtime, empty_raw, full_raw = sys.argv[1:]
empty = json.loads(empty_raw)
full = json.loads(full_raw)
busy_count = 0
for line in sys.stdin:
    request = json.loads(line)
    print(json.dumps(request, separators=(",", ":")), file=sys.stderr, flush=True)
    if "id" not in request:
        continue
    method = request["method"]
    if method == "initialize":
        result = {"userAgent": runtime, "platformFamily": "unix", "platformOs": "linux"}
    elif method == "thread/resume":
        target = request["params"]["threadId"]
        if target in ("busy", "foreign") or (target == "brief" and busy_count == 0):
            busy_count += 1
            holder = "different" if target == "foreign" else target
            print(json.dumps({"id": request["id"], "error": {"code": -32000, "message": f"thread {holder} already has an active writer"}}), flush=True)
            continue
        result = empty if request["params"].get("excludeTurns") is True and request["params"]["threadId"] != "reject" else full
    elif method == "thread/goal/get":
        result = {"goal": None}
    elif method == "turn/start":
        result = {"delta": "new-delta-marker", "threadId": request["params"]["threadId"]}
    else:
        result = {}
    print(json.dumps({"id": request["id"], "result": result}, separators=(",", ":")), flush=True)
"#,
            ])
            .arg(runtime)
            .arg(empty.to_string())
            .arg(full.to_string())
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .kill_on_drop(true)
            .spawn()
            .unwrap();
        let stderr = child.stderr.take().unwrap();
        let log = tempfile::NamedTempFile::new().unwrap();
        let cancel = CancellationToken::new();
        let client = AppServerClient::new(
            LogWriter::new(tokio::fs::File::create(log.path()).await.unwrap()),
            None,
            false,
            false,
            RepoContext::default(),
            false,
            String::new(),
            cancel.clone(),
        );
        let (exit_tx, _exit_rx) = tokio::sync::oneshot::channel();
        client.connect(JsonRpcPeer::spawn(
            child.stdin.take().unwrap(),
            child.stdout.take().unwrap(),
            client.clone(),
            ExitSignalSender::new(exit_tx),
            cancel.clone(),
        ));
        client.initialize().await.unwrap();
        (client, child, stderr, log, cancel)
    }

    async fn finish_resume_fixture(
        mut child: tokio::process::Child,
        mut stderr: tokio::process::ChildStderr,
        cancel: CancellationToken,
    ) -> Vec<Value> {
        use tokio::io::AsyncReadExt;

        cancel.cancel();
        child.kill().await.unwrap();
        child.wait().await.unwrap();
        let mut captured = String::new();
        stderr.read_to_string(&mut captured).await.unwrap();
        captured
            .lines()
            .map(|line| serde_json::from_str(line).unwrap())
            .collect()
    }

    #[test]
    fn resume_wire_is_narrow_only_for_verified_native_version() {
        let request = ClientRequest::ThreadResume {
            request_id: RequestId::Integer(42),
            params: ThreadResumeParams {
                thread_id: "synthetic-thread".into(),
                model: Some("synthetic-model".into()),
                approval_policy: Some(codex_app_server_protocol::AskForApproval::OnRequest),
                sandbox: Some(codex_app_server_protocol::SandboxMode::WorkspaceWrite),
                ..Default::default()
            },
        };
        let original = serde_json::to_value(&request).unwrap();
        for runtime in [
            "codex_cli_rs/0.159.2 (synthetic)",
            "vibe-codex-executor/0.159.2 (Ubuntu 24.4.0; x86_64) dumb (vibe-codex-executor; 0.1.42)",
            "codex_cli_rs/0.166.0 (synthetic)",
            "vibe-codex-executor/0.166.0 (Ubuntu 24.4.0; x86_64) dumb (vibe-codex-executor; 0.1.42)",
        ] {
            let mut narrow = serde_json::to_value(
                resume_wire_request(&request, "thread/resume", Some(runtime)).unwrap(),
            )
            .unwrap();
            assert_eq!(narrow["params"]["excludeTurns"], true);
            narrow["params"]
                .as_object_mut()
                .unwrap()
                .remove("excludeTurns");
            assert_eq!(narrow, original);
            assert!(validate_narrow_resume("thread/resume", Some(runtime), true).is_ok());
            assert!(validate_narrow_resume("thread/resume", Some(runtime), false).is_err());
        }
        for runtime in [
            None,
            Some(""),
            Some("codex_cli_rs/0.116.0"),
            Some("codex_cli_rs/0.159.20"),
            Some("codex_cli_rs/0.162.1"),
            Some("vibe-codex-executor/0.116.0"),
            Some("vibe-codex-executor/0.159.20"),
            Some("vibe-codex-executor/0.162.1"),
            Some("codex_cli_rs/0.166.00"),
            Some("vibe-codex-executor/0.166.0-extra"),
            Some("unknown-client/0.159.2"),
            Some("vibe-codex-executor/0.159.2-extra"),
        ] {
            let wire = resume_wire_request(&request, "thread/resume", runtime).unwrap();
            assert_eq!(
                serde_json::to_vec(&wire).unwrap(),
                serde_json::to_vec(&request).unwrap()
            );
        }
    }

    #[test]
    fn resume_wire_preserves_other_methods_and_rejects_ignored_flag() {
        let request = serde_json::json!({"id":7,"method":"turn/start","params":{"threadId":"synthetic-thread"}});
        let native = Some("codex_cli_rs/0.159.2 (synthetic)");
        let wire = resume_wire_request(&request, "turn/start", native).unwrap();
        assert_eq!(serde_json::to_value(wire).unwrap(), request);
        assert!(validate_narrow_resume("thread/resume", native, true).is_ok());
        assert!(validate_narrow_resume("thread/resume", native, false).is_err());
        assert!(validate_narrow_resume("thread/resume", None, false).is_ok());
    }

    #[tokio::test]
    async fn actual_client_narrows_ordinary_deadline_and_delegated_resumes() {
        assert_client_narrows_resumes("codex_cli_rs/0.159.2 (synthetic)").await;
    }

    #[tokio::test]
    async fn actual_client_narrows_live_vibe_identity_resumes() {
        assert_client_narrows_resumes(
            "vibe-codex-executor/0.159.2 (Ubuntu 24.4.0; x86_64) dumb (vibe-codex-executor; 0.1.42)",
        )
        .await;
    }

    #[tokio::test]
    async fn actual_client_narrows_current_vibe_0166_resumes() {
        assert_client_narrows_resumes(
            "vibe-codex-executor/0.166.0 (Ubuntu 24.4.0; x86_64) dumb (vibe-codex-executor; 0.1.42)",
        )
        .await;
    }

    async fn assert_client_narrows_resumes(runtime: &str) {
        #[derive(Debug)]
        struct WorkerGuard(Arc<tokio::sync::Mutex<()>>);

        #[async_trait::async_trait]
        impl crate::original_worker::LaunchGuard for WorkerGuard {
            async fn resolved(
                &self,
                _: &crate::executors::CodingAgent,
                _: &crate::profile::ExecutorConfig,
            ) -> io::Result<()> {
                Ok(())
            }

            async fn activation(
                &self,
                _: &str,
                _: Option<&str>,
            ) -> io::Result<crate::original_worker::ActivationFence> {
                Ok(self.0.clone().lock_owned().await)
            }

            fn worker(&self) -> bool {
                true
            }
        }

        let (client, child, stderr, log, cancel) = spawn_resume_fixture(runtime).await;
        let ordinary = client
            .thread_resume(ThreadResumeParams {
                thread_id: "ordinary".into(),
                ..Default::default()
            })
            .await
            .unwrap();
        assert_eq!(ordinary.thread.id, "thread-fixture");
        assert_eq!(ordinary.model, "gpt-6-astra");
        assert_eq!(ordinary.cwd.to_string_lossy(), "/workspace");
        assert!(ordinary.thread.turns.is_empty());
        let ordinary_wire = serde_json::to_value(&ordinary).unwrap();
        assert_eq!(ordinary_wire["approvalPolicy"], "on-request");
        assert_eq!(ordinary_wire["approvalsReviewer"], "user");
        assert_eq!(ordinary_wire["sandbox"]["type"], "dangerFullAccess");
        assert_eq!(ordinary_wire["reasoningEffort"], "xhigh");

        let delegated = client
            .delegation_request("thread/resume", serde_json::json!({"threadId":"delegated"}))
            .await
            .unwrap();
        assert_eq!(delegated["thread"]["id"], "thread-fixture");
        assert_eq!(delegated["thread"]["turns"], serde_json::json!([]));

        client.set_original_worker_guard(Arc::new(WorkerGuard(Arc::new(tokio::sync::Mutex::new(
            (),
        )))));
        let deadline = client
            .thread_resume(ThreadResumeParams {
                thread_id: "deadline".into(),
                ..Default::default()
            })
            .await
            .unwrap();
        assert_eq!(deadline.thread.id, "thread-fixture");
        assert!(deadline.thread.turns.is_empty());

        let delta = client
            .delegation_request(
                "turn/start",
                serde_json::json!({"threadId":"thread-fixture","input":[]}),
            )
            .await
            .unwrap();
        assert_eq!(delta["delta"], "new-delta-marker");

        let successful_raw = tokio::fs::read_to_string(log.path()).await.unwrap();
        assert!(successful_raw.contains("thread-fixture"));
        assert!(successful_raw.contains("gpt-6-astra"));
        assert!(successful_raw.contains("new-delta-marker"));
        assert!(!successful_raw.contains("Potentially unintended activity"));
        assert!(!successful_raw.contains("historical-payload"));
        assert!(
            successful_raw.len() < 16 * 1024,
            "successful resumes must not persist the synthetic historical payload"
        );

        let rejected = client
            .thread_resume(ThreadResumeParams {
                thread_id: "reject".into(),
                ..Default::default()
            })
            .await
            .unwrap_err();
        assert!(
            rejected
                .to_string()
                .contains("Native resume did not confirm empty turns")
        );

        let requests = finish_resume_fixture(child, stderr, cancel).await;
        let resumes: Vec<&Value> = requests
            .iter()
            .filter(|request| request["method"] == "thread/resume")
            .collect();
        assert_eq!(resumes.len(), 4, "a rejected response must not be retried");
        assert!(
            resumes
                .iter()
                .all(|request| request["params"]["excludeTurns"] == true)
        );
        let turn_start = requests
            .iter()
            .find(|request| request["method"] == "turn/start")
            .unwrap();
        assert!(turn_start["params"].get("excludeTurns").is_none());

        let rejected_raw = tokio::fs::read_to_string(log.path()).await.unwrap();
        assert_eq!(
            rejected_raw
                .matches("Potentially unintended activity")
                .count(),
            1
        );
    }

    #[tokio::test]
    async fn resume_retries_only_the_same_explicit_writer_refusal() {
        for (target, attempts) in [("brief", 2), ("busy", 5), ("foreign", 1)] {
            let (client, child, stderr, _log, cancel) =
                spawn_resume_fixture("codex_cli_rs/0.166.0 (synthetic)").await;
            let result = client
                .thread_resume(ThreadResumeParams {
                    thread_id: target.into(),
                    ..Default::default()
                })
                .await;
            assert_eq!(result.is_ok(), target == "brief", "{result:?}");
            let sent = finish_resume_fixture(child, stderr, cancel).await;
            assert!(
                !sent
                    .iter()
                    .any(|r| r["method"] == "turn/start" || r["method"] == "thread/start")
            );
            let resumes: Vec<_> = sent
                .iter()
                .filter(|r| r["method"] == "thread/resume")
                .collect();
            assert_eq!(resumes.len(), attempts, "{target}");
            assert!(resumes.iter().all(|r| r["params"]["threadId"] == target));
            assert!(
                resumes
                    .windows(2)
                    .all(|w| w[0]["params"] == w[1]["params"] && w[0]["id"] != w[1]["id"])
            );
        }
    }

    #[tokio::test]
    async fn actual_client_preserves_legacy_resume_wire_and_response() {
        let (client, child, stderr, log, cancel) =
            spawn_resume_fixture("codex_cli_rs/0.116.0 (synthetic)").await;
        let response = client
            .thread_resume(ThreadResumeParams {
                thread_id: "reject".into(),
                ..Default::default()
            })
            .await
            .unwrap();
        assert_eq!(response.thread.turns.len(), 1);
        let raw = tokio::fs::read_to_string(log.path()).await.unwrap();
        assert!(raw.contains("historical-payload"));
        assert!(
            raw.len() > 32 * 1024,
            "fixture must reproduce historical growth"
        );

        let requests = finish_resume_fixture(child, stderr, cancel).await;
        let resume = requests
            .iter()
            .find(|request| request["method"] == "thread/resume")
            .unwrap();
        assert!(resume["params"].get("excludeTurns").is_none());
    }

    #[test]
    fn request_id_supports_thread_resume() {
        let expected_id = RequestId::Integer(42);
        let request = ClientRequest::ThreadResume {
            request_id: expected_id.clone(),
            params: ThreadResumeParams {
                thread_id: "thread-id".to_string(),
                ..Default::default()
            },
        };

        assert_eq!(expected_id, request_id(&request));
    }

    #[test]
    fn turn_steer_targets_the_expected_active_turn() {
        let expected_id = RequestId::Integer(43);
        let request = ClientRequest::TurnSteer {
            request_id: expected_id.clone(),
            params: TurnSteerParams {
                thread_id: "thread-id".to_string(),
                expected_turn_id: "active-turn-id".to_string(),
                input: vec![UserInput::Text {
                    text: "Use the existing API instead.".to_string(),
                    text_elements: vec![],
                }],
            },
        };

        assert_eq!(expected_id, request_id(&request));
        let serialized = serde_json::to_value(&request).expect("serialize turn/steer request");
        assert_eq!(serialized["method"], "turn/steer");
        assert_eq!(serialized["params"]["threadId"], "thread-id");
        assert_eq!(serialized["params"]["expectedTurnId"], "active-turn-id");
    }
}

#[cfg(test)]
mod goal_integration_tests {
    use tokio::process::Command;

    use super::*;

    async fn steering_completion_events(reader: impl tokio::io::AsyncRead + Unpin) -> Vec<Value> {
        use tokio::io::{AsyncBufReadExt, BufReader};
        let mut lines = BufReader::new(reader).lines();
        let mut events = Vec::new();
        while let Some(line) = lines.next_line().await.unwrap() {
            let Ok(value) = serde_json::from_str::<Value>(&line) else {
                continue;
            };
            let method = value["method"].as_str().unwrap_or("");
            if matches!(method, "turn/started" | "item/completed" | "turn/completed") {
                let complete = method == "turn/completed";
                events.push(value);
                if complete {
                    return events;
                }
            }
        }
        panic!("native completion notification missing");
    }

    fn steering_completion_matches(
        events: &[Value],
        thread: &str,
        turn: &str,
        marker: &str,
    ) -> bool {
        let own: Vec<_> = events
            .iter()
            .filter(|event| event["params"]["threadId"] == thread)
            .collect();
        let starts: Vec<_> = own
            .iter()
            .filter(|event| event["method"] == "turn/started")
            .collect();
        let last_agent = own.iter().rfind(|event| {
            event["method"] == "item/completed"
                && event["params"]["turnId"] == turn
                && event["params"]["item"]["type"] == "agentMessage"
        });
        starts.len() == 1
            && starts[0]["params"]["turn"]["id"] == turn
            && last_agent.is_some_and(|event| {
                event["params"]["item"]["text"]
                    .as_str()
                    .is_some_and(|text| text.trim() == marker)
            })
            && own.last().is_some_and(|event| {
                event["method"] == "turn/completed"
                    && event["params"]["turn"]["id"] == turn
                    && event["params"]["turn"]["status"] == "completed"
            })
    }

    #[tokio::test]
    async fn steering_evidence_completes_on_terminal_notification_without_follow_up_rpc() {
        let events = vec![
            serde_json::json!({"method":"turn/started","params":{"threadId":"own","turn":{"id":"turn"}}}),
            serde_json::json!({"method":"item/completed","params":{"threadId":"own","turnId":"turn","item":{"type":"agentMessage","text":"marker"}}}),
            serde_json::json!({"method":"turn/completed","params":{"threadId":"own","turn":{"id":"turn","status":"completed"}}}),
        ];
        let (mut writer, reader) = tokio::io::duplex(8192);
        for event in &events {
            writer
                .write_all(format!("{event}\n").as_bytes())
                .await
                .unwrap();
        }
        // Keep the stream open: ordinary completion ends the peer's reader, not
        // the native process. Evidence collection must not wait for EOF or RPC.
        let read = tokio::time::timeout(Duration::from_secs(1), steering_completion_events(reader))
            .await
            .unwrap();
        assert!(steering_completion_matches(&read, "own", "turn", "marker"));
        assert!(!steering_completion_matches(
            &read, "other", "turn", "marker"
        ));
        assert!(!steering_completion_matches(
            &read, "own", "other", "marker"
        ));
        let mut changed = read.clone();
        changed[1]["params"]["item"]["text"] = serde_json::json!("wrong final answer");
        assert!(!steering_completion_matches(
            &changed, "own", "turn", "marker"
        ));
        let mut duplicate = read.clone();
        duplicate.insert(0, events[0].clone());
        assert!(!steering_completion_matches(
            &duplicate, "own", "turn", "marker"
        ));
    }

    #[tokio::test]
    #[ignore = "one account-backed isolated Codex turn; requires VK_DOT_STEERING_REAL=1 and a dedicated SSD home"]
    async fn explicit_steering_real_isolated_native_session() {
        use std::{path::PathBuf, process::Stdio};
        assert_eq!(std::env::var("VK_DOT_STEERING_REAL").as_deref(), Ok("1"));
        let home = PathBuf::from(std::env::var("CODEX_HOME").expect("dedicated CODEX_HOME"))
            .canonicalize()
            .unwrap();
        assert!(
            home.starts_with("/mnt/vk-storage/")
                && home
                    .components()
                    .any(|part| part.as_os_str() == "vk-dot-steering"),
            "Never use a production native home"
        );
        assert!(
            !home.join("sessions").exists(),
            "Use a fresh isolated native home"
        );
        let work = home.join("work");
        tokio::fs::create_dir(&work).await.unwrap();
        let binary = std::env::var("VK_DOT_STEERING_NATIVE_BIN").expect("exact native binary");
        let mut command = Command::new(binary);
        command.arg("app-server").current_dir(&work).env_clear();
        for key in ["HOME", "PATH", "LANG", "CODEX_HOME"] {
            if let Some(value) = std::env::var_os(key) {
                command.env(key, value);
            }
        }
        let mut child = command
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .kill_on_drop(true)
            .spawn()
            .unwrap();
        let cancel = CancellationToken::new();
        let (log_writer, log_reader) = tokio::io::duplex(64 * 1024);
        let evidence = tokio::spawn(steering_completion_events(log_reader));
        let client = AppServerClient::new(
            LogWriter::new(log_writer),
            None,
            false,
            false,
            RepoContext::default(),
            false,
            String::new(),
            cancel.clone(),
        );
        let (exit_tx, _exit_rx) = tokio::sync::oneshot::channel();
        client.connect(JsonRpcPeer::spawn(
            child.stdin.take().unwrap(),
            child.stdout.take().unwrap(),
            client.clone(),
            ExitSignalSender::new(exit_tx),
            cancel.clone(),
        ));
        client.initialize().await.unwrap();
        let thread=client.thread_start(serde_json::from_value(serde_json::json!({
            "model":"gpt-6.1-sol","cwd":work,"approvalPolicy":"on-request","sandbox":"read-only","ephemeral":false
        })).unwrap()).await.unwrap().thread.id;
        let execution = Uuid::new_v4();
        client.register_session(&thread).await.unwrap();
        AppServerClient::register_active_execution(execution, &client);
        let marker = format!("STEERING_VERIFIED_{}", Uuid::new_v4().simple());
        let initial = "This is an isolated steering acceptance test. Run only `sleep 20` once, then answer ORIGINAL_ONLY. Do not read or write files, access network, or run other commands. A correction may arrive during this same turn.";
        client
            .turn_start_with_mode(
                thread.clone(),
                vec![UserInput::Text {
                    text: initial.into(),
                    text_elements: vec![],
                }],
                None,
            )
            .await
            .unwrap();
        // Native turn/start can answer before its turn/started notification.
        // Poll readiness only; never retry a steering request or create a turn.
        let (bound_thread, bound_turn) = tokio::time::timeout(Duration::from_secs(5), async {
            loop {
                if let Some(target) = AppServerClient::steering_target(execution).await {
                    break target;
                }
                sleep(Duration::from_millis(25)).await;
            }
        })
        .await
        .expect("native turn did not become ready");
        assert_eq!(bound_thread, thread);
        assert!(AppServerClient::steer_bound_turn(execution,bound_thread,bound_turn.clone(),format!("Correction for this same turn: replace the final answer with exactly {marker}. Do not start another turn or run any additional command.")).await.unwrap());
        // Ordinary completion closes JsonRpcPeer's reader. Consume the already
        // logged completion event instead of issuing thread/read on that peer.
        let events = tokio::time::timeout(Duration::from_secs(90), evidence)
            .await
            .expect("dedicated test turn did not complete")
            .unwrap();
        assert!(
            steering_completion_matches(&events, &thread, &bound_turn, &marker),
            "one native turn with the same-turn final correction required"
        );
        AppServerClient::unregister_active_execution(execution);
        cancel.cancel();
        child.kill().await.unwrap();
        child.wait().await.unwrap();
        println!(
            "PASS: one real native turn, one identity-bound correction, same-turn final answer verified"
        );
    }

    #[tokio::test]
    async fn explicit_steering_binds_execution_thread_turn_without_start_interrupt_or_fallback() {
        use std::process::Stdio;

        use tokio::io::{AsyncBufReadExt, BufReader};
        let cancel = CancellationToken::new();
        let client = AppServerClient::new(
            LogWriter::new(tokio::io::sink()),
            None,
            false,
            false,
            RepoContext::default(),
            false,
            String::new(),
            cancel.clone(),
        );
        let execution = Uuid::new_v4();
        AppServerClient::register_active_execution(execution, &client);
        assert!(AppServerClient::steering_target(execution).await.is_none());
        *client.thread_id.lock().await = Some("isolated-thread".into());
        *client.current_turn_id.lock().await = Some("isolated-turn".into());
        let mut child = Command::new("python3").args(["-u", "-c", r#"
import json, sys
for line in sys.stdin:
    request=json.loads(line)
    print(line.strip(),file=sys.stderr,flush=True)
    if request['params']['input'][0]['text']=='simulate lost/error response':
        print(json.dumps({'id':request['id'],'error':{'code':-32000,'message':'uncertain'}}),flush=True)
    else:
        print(json.dumps({'id':request['id'],'result':{'turnId':'isolated-turn'}}),flush=True)
"#]).stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped()).kill_on_drop(true).spawn().unwrap();
        let mut requests = BufReader::new(child.stderr.take().unwrap()).lines();
        let (exit_tx, _exit_rx) = tokio::sync::oneshot::channel();
        let peer = JsonRpcPeer::spawn(
            child.stdin.take().unwrap(),
            child.stdout.take().unwrap(),
            client.clone(),
            ExitSignalSender::new(exit_tx),
            cancel.clone(),
        );
        assert!(client.rpc.set(peer).is_ok());
        for (id, thread, turn) in [
            (Uuid::new_v4(), "isolated-thread", "isolated-turn"),
            (execution, "other-thread", "isolated-turn"),
            (execution, "isolated-thread", "other-turn"),
        ] {
            assert!(
                !AppServerClient::steer_bound_turn(
                    id,
                    thread.into(),
                    turn.into(),
                    "not sent".into()
                )
                .await
                .unwrap()
            );
        }
        assert!(
            AppServerClient::steer_bound_turn(
                execution,
                "isolated-thread".into(),
                "isolated-turn".into(),
                "verified correction".into()
            )
            .await
            .unwrap()
        );
        let line = tokio::time::timeout(Duration::from_secs(5), requests.next_line())
            .await
            .unwrap()
            .unwrap()
            .unwrap();
        let value: Value = serde_json::from_str(&line).unwrap();
        assert_eq!(value["method"], "turn/steer");
        assert_eq!(value["params"]["threadId"], "isolated-thread");
        assert_eq!(value["params"]["expectedTurnId"], "isolated-turn");
        assert!(
            AppServerClient::steer_bound_turn(
                execution,
                "isolated-thread".into(),
                "isolated-turn".into(),
                "simulate lost/error response".into()
            )
            .await
            .is_err()
        );
        assert!(requests.next_line().await.unwrap().is_some());
        *client.current_turn_id.lock().await = Some("next-turn".into());
        assert!(
            !AppServerClient::steer_bound_turn(
                execution,
                "isolated-thread".into(),
                "isolated-turn".into(),
                "no retarget".into()
            )
            .await
            .unwrap()
        );
        client.capacity_stopped.store(true, Ordering::SeqCst);
        assert!(AppServerClient::steering_target(execution).await.is_none());
        assert!(
            tokio::time::timeout(Duration::from_millis(100), requests.next_line())
                .await
                .is_err()
        );
        AppServerClient::unregister_active_execution(execution);
        cancel.cancel();
        child.kill().await.unwrap();
        child.wait().await.unwrap();
    }

    #[tokio::test]
    async fn completion_reconciliation_steers_once_without_starting_a_turn() {
        use std::process::Stdio;

        use tokio::io::{AsyncBufReadExt, BufReader};
        let cancel = CancellationToken::new();
        let client = AppServerClient::new(
            LogWriter::new(tokio::io::sink()),
            None,
            false,
            false,
            RepoContext::default(),
            false,
            String::new(),
            cancel.clone(),
        );
        *client.thread_id.lock().await = Some("root".into());
        *client.current_turn_id.lock().await = Some("finishing".into());
        *client.goal.lock().await = Some((
            NativeGoal {
                goal_id: String::new(),
                thread_id: "root".into(),
                objective: "Deliver feature".into(),
                status: "complete".into(),
                created_at: 1,
            },
            Progress::default(),
        ));
        // A stopped execution must not send any request (no peer attached yet).
        client.capacity_stopped.store(true, Ordering::SeqCst);
        client.reconcile_goal_completion().await;
        assert!(!client.completion_reconciliation_sent.load(Ordering::SeqCst));
        client.capacity_stopped.store(false, Ordering::SeqCst);
        let mut child = Command::new("python3")
            .args([
                "-u",
                "-c",
                r#"
import json, sys
for line in sys.stdin:
    request = json.loads(line)
    print(line.strip(), file=sys.stderr, flush=True)
    print(json.dumps({"id": request["id"], "result": {"turnId": "finishing"}}), flush=True)
"#,
            ])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .kill_on_drop(true)
            .spawn()
            .unwrap();
        let mut requests = BufReader::new(child.stderr.take().unwrap()).lines();
        let (exit_tx, _exit_rx) = tokio::sync::oneshot::channel();
        let peer = JsonRpcPeer::spawn(
            child.stdin.take().unwrap(),
            child.stdout.take().unwrap(),
            client.clone(),
            ExitSignalSender::new(exit_tx),
            cancel.clone(),
        );
        assert!(client.rpc.set(peer).is_ok());
        client.reconcile_goal_completion().await;
        client.reconcile_goal_completion().await;
        let raw = tokio::time::timeout(Duration::from_secs(5), requests.next_line())
            .await
            .unwrap()
            .unwrap()
            .unwrap();
        let request: Value = serde_json::from_str(&raw).unwrap();
        assert_eq!(request["method"], "turn/steer");
        assert_eq!(request["params"]["threadId"], "root");
        assert_eq!(request["params"]["expectedTurnId"], "finishing");
        assert!(
            tokio::time::timeout(Duration::from_millis(100), requests.next_line())
                .await
                .is_err()
        );
        cancel.cancel();
        child.kill().await.unwrap();
        child.wait().await.unwrap();
    }

    #[tokio::test]
    async fn incomplete_completion_is_metadata_and_does_not_continue_the_goal() {
        use tokio::io::AsyncReadExt;
        let (writer, mut reader) = tokio::io::duplex(8192);
        let client = AppServerClient::new(
            LogWriter::new(writer),
            None,
            false,
            false,
            RepoContext::default(),
            false,
            String::new(),
            CancellationToken::new(),
        );
        let mut progress = Progress::default();
        progress
            .requirements
            .insert("delivery".into(), "Verify deployment".into());
        *client.goal.lock().await = Some((
            NativeGoal {
                goal_id: String::new(),
                thread_id: "root".into(),
                objective: "Deliver feature".into(),
                status: "complete".into(),
                created_at: 1,
            },
            progress,
        ));
        assert!(!client.goal_turn_completed("finished").await.unwrap());
        let mut buffer = [0; 8192];
        let count = reader.read(&mut buffer).await.unwrap();
        let logged = String::from_utf8_lossy(&buffer[..count]);
        assert!(logged.contains("Completion:: Unverified"));
        assert!(logged.contains("delivery: Verify deployment"));
        assert!(!logged.contains("Codex reported completion"));
        // Stop and capacity guards take precedence even over completion handling.
        client.capacity_stopped.store(true, Ordering::SeqCst);
        assert!(client.goal_turn_completed("stopped").await.unwrap());
    }

    #[tokio::test]
    async fn active_goal_keeps_ownership_and_budget_stop_fences() {
        let client = AppServerClient::new(
            LogWriter::new(tokio::io::sink()),
            None,
            false,
            false,
            RepoContext::default(),
            false,
            String::new(),
            CancellationToken::new(),
        );
        *client.thread_id.lock().await = Some("owner".into());
        *client.current_turn_id.lock().await = Some("parent-turn".into());
        *client.goal.lock().await = Some((
            NativeGoal {
                goal_id: "parent-goal".into(),
                thread_id: "owner".into(),
                objective: "Deliver full outcome".into(),
                status: "active".into(),
                created_at: 1,
            },
            Progress::default(),
        ));
        assert!(client.delegation_turn_current("parent-turn").await);
        // A child's complete/budgeted goal cannot replace or budget the parent.
        client.accept_goal(serde_json::json!({"threadId":"specialist","id":"child-goal","objective":"Subtask","status":"complete","createdAt":2,"tokenBudget":10})).await.unwrap();
        let snapshot = client.goal.lock().await.clone().unwrap();
        assert_eq!(snapshot.0.goal_id, "parent-goal");
        assert_eq!(snapshot.0.status, "active");
        assert!(snapshot.1.completed.is_empty());
        assert!(client.delegation_turn_current("parent-turn").await);
        // Exercise native root budget parsing, not just the cached admission flag.
        client.accept_goal(serde_json::json!({"threadId":"owner","id":"budgeted-parent","objective":"Bounded parent","status":"active","createdAt":2,"tokenBudget":10})).await.unwrap();
        assert!(!client.delegation_turn_current("parent-turn").await);
        client.accept_goal(serde_json::json!({"threadId":"owner","id":"unbudgeted-parent","objective":"Unbudgeted parent","status":"active","createdAt":3,"tokenBudget":null})).await.unwrap();
        assert!(client.delegation_turn_current("parent-turn").await);
        client.goal_pausing.store(true, Ordering::SeqCst);
        assert!(!client.delegation_turn_current("parent-turn").await);
        client.goal_pausing.store(false, Ordering::SeqCst);
        client.capacity_stopped.store(true, Ordering::SeqCst);
        assert!(!client.delegation_turn_current("parent-turn").await);
    }

    #[tokio::test]
    async fn ordinary_turns_remain_finite_and_descendant_goals_are_ignored() {
        let client = AppServerClient::new(
            LogWriter::new(tokio::io::sink()),
            None,
            false,
            false,
            RepoContext::default(),
            false,
            String::new(),
            CancellationToken::new(),
        );
        client.register_session("root").await.unwrap();
        // A peer is not needed for ordinary lifecycle events. Build a real peer
        // only in the native integration test below.
        for status in ["completed", "failed", "interrupted"] {
            let completed: GoalTurnCompleted = serde_json::from_value(serde_json::json!({
                "threadId":"root", "turn":{"id":"turn", "status":status,
                    "items":[{"type":"futureProtocolItem"}]}
            }))
            .unwrap();
            assert_eq!(completed.thread_id, "root");
        }
        assert!(!client.goal_turn_completed("ordinary").await.unwrap());
        client.accept_goal(serde_json::json!({"threadId":"child", "objective":"child task", "status":"active", "createdAt":1})).await.unwrap();
        assert!(client.goal.lock().await.is_none());
        let id = Uuid::new_v4();
        AppServerClient::register_active_execution(id, &client);
        assert!(
            active_codex_clients()
                .lock()
                .unwrap()
                .get(&id)
                .unwrap()
                .upgrade()
                .is_some()
        );
        drop(client);
        assert!(!active_codex_clients().lock().unwrap().contains_key(&id));
    }

    #[tokio::test]
    async fn capacity_graceful_attempt_bounds_mutex_log_and_exit_signal() {
        for stall in ["thread", "log", "exit"] {
            let client = AppServerClient::new(
                LogWriter::new(tokio::io::sink()),
                None,
                false,
                false,
                RepoContext::default(),
                false,
                String::new(),
                CancellationToken::new(),
            );
            let (tx, mut rx) = tokio::sync::oneshot::channel();
            let signal = ExitSignalSender::new(tx);
            client.set_exit_signal(signal.clone());
            let thread = if stall == "thread" {
                Some(client.thread_id.lock().await)
            } else {
                None
            };
            let log = if stall == "log" {
                Some(client.log_writer.writer.lock().await)
            } else {
                None
            };
            let exit = if stall == "exit" {
                Some(signal.hold_for_stop_test().await)
            } else {
                None
            };
            let started = std::time::Instant::now();
            assert!(
                tokio::time::timeout(
                    Duration::from_millis(2300),
                    client.suspend_capacity("Synthetic stalled attempt".into())
                )
                .await
                .unwrap()
                .is_err()
            );
            assert!(started.elapsed() < Duration::from_millis(2300));
            assert!(client.capacity_stopped.load(Ordering::SeqCst));
            assert!(client.goal_pausing.load(Ordering::SeqCst));
            drop(thread);
            drop(log);
            drop(exit);
            sleep(Duration::from_millis(20)).await;
            assert!(
                matches!(
                    rx.try_recv(),
                    Err(tokio::sync::oneshot::error::TryRecvError::Empty)
                ),
                "Timed out graceful attempt cannot send a late success"
            );
        }
    }

    #[tokio::test]
    #[ignore = "requires the reviewed scheduled-first-run-validation.py offline boundary"]
    async fn scheduled_first_run_runtime() {
        let workers =
            if std::env::var("VK_SCHEDULED_FIRST_RUN_VARIANT").as_deref() == Ok("stalled-two") {
                2
            } else {
                1
            };
        let ready = Arc::new(tokio::sync::Barrier::new(workers));
        let finished = Arc::new(tokio::sync::Barrier::new(workers));
        let seed = Arc::new(tokio::sync::Mutex::new(()));
        futures::future::join_all((0..workers).map(|index| {
            scheduled_first_run_worker(index, ready.clone(), finished.clone(), seed.clone())
        }))
        .await;
    }

    async fn scheduled_first_run_worker(
        index: usize,
        ready: Arc<tokio::sync::Barrier>,
        finished: Arc<tokio::sync::Barrier>,
        seed: Arc<tokio::sync::Mutex<()>>,
    ) {
        use sqlx::{Connection, sqlite::SqliteConnectOptions};

        use crate::{
            capacity::{
                controller::ManagedGoal,
                first_run::{self, InitializationState},
            },
            env::ExecutionEnv,
            executors::{ExecutorExitResult, StandardCodingAgentExecutor, codex::Codex},
        };
        assert_eq!(
            std::env::var("VK_SCHEDULED_FIRST_RUN_OFFLINE").as_deref(),
            Ok("1")
        );
        let home = std::path::PathBuf::from(std::env::var("CODEX_HOME").unwrap());
        assert!(
            home.to_string_lossy()
                .contains("vk-continuation-first-run-")
        );
        let work = home.join(format!("work-{index}"));
        tokio::fs::create_dir_all(&work).await.unwrap();
        // Native paused goal plus one real, ordinary offline seed turn. The
        // provider's seed reply has no checkpoint, and the goal never runs here.
        // The reviewed driver supplies the local approved provider path. This
        // permits a source-verified CI-built test binary without assuming the
        // builder's absolute source path exists on the acceptance host.
        // Serialize fixture seed/bootstrap migrations in this shared native
        // home. Actual guarded first-run workers below still run concurrently.
        let seed_guard = seed.lock().await;
        let approved = std::env::var("VK_CODEX_BASE_COMMAND").unwrap();
        let launcher = shlex::split(&approved).unwrap();
        assert_eq!(launcher.first().map(String::as_str), Some("python3"));
        let mut command = Command::new(&launcher[0]);
        command.args(&launcher[1..]);
        use workspace_utils::command_ext::GroupSpawnNoWindowExt;
        let mut child = command
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::fs::File::create(home.join(format!("seed-stderr-{index}.log"))).unwrap())
            .kill_on_drop(true)
            .group_spawn_no_window()
            .unwrap();
        let (tx, rx) = tokio::sync::oneshot::channel();
        let signal = ExitSignalSender::new(tx);
        let cancel = CancellationToken::new();
        let client = AppServerClient::new(
            LogWriter::new(
                tokio::fs::File::create(home.join(format!("seed-protocol-{index}.jsonl")))
                    .await
                    .unwrap(),
            ),
            None,
            false,
            false,
            RepoContext::default(),
            false,
            String::new(),
            cancel.clone(),
        );
        client.set_exit_signal(signal.clone());
        let peer = JsonRpcPeer::spawn(
            child.inner().stdin.take().unwrap(),
            child.inner().stdout.take().unwrap(),
            client.clone(),
            signal,
            cancel.clone(),
        );
        client.connect(peer);
        client.initialize().await.unwrap();
        let params = ThreadStartParams {
            model: Some("fixture".into()),
            model_provider: Some("fixture".into()),
            cwd: Some(work.to_string_lossy().into_owned()),
            approval_policy: Some(codex_app_server_protocol::AskForApproval::Never),
            sandbox: Some(codex_app_server_protocol::SandboxMode::DangerFullAccess),
            developer_instructions: Some(goals::INSTRUCTIONS.into()),
            dynamic_tools: Some(vec![goals::tool_spec()]),
            ..Default::default()
        };
        let thread = client.thread_start(params).await.unwrap().thread.id;
        client.register_session(&thread).await.unwrap();
        client.goal_request("thread/goal/set", serde_json::json!({"threadId":thread,
            "objective":"Verify synthetic overnight first native turn and preserve its identity", "status":"paused"})).await.unwrap();
        let started = client
            .turn_start_with_mode(
                thread.clone(),
                vec![UserInput::Text {
                    text: "Record the existing synthetic seed anchor.".into(),
                    text_elements: vec![],
                }],
                None,
            )
            .await
            .unwrap();
        assert!(matches!(
            tokio::time::timeout(Duration::from_secs(15), rx)
                .await
                .unwrap()
                .unwrap(),
            ExecutorExitResult::Success
        ));
        cancel.cancel();
        child.kill().await.unwrap();
        child.wait().await.unwrap();
        drop(client);
        drop(seed_guard);
        let native = first_run::native(&thread).await.unwrap();
        assert_eq!(native.status, "paused");
        let path = goals::progress_path(&thread).unwrap();
        assert!(!path.exists());
        let session = Uuid::new_v4();
        let workspace = Uuid::new_v4();
        let seed_execution = Uuid::new_v4();
        let seed_turn = Uuid::new_v4();
        let database = home.join(format!("fixture-vk-{index}.sqlite"));
        let mut db = sqlx::SqliteConnection::connect_with(
            &SqliteConnectOptions::new()
                .filename(&database)
                .create_if_missing(true),
        )
        .await
        .unwrap();
        for ddl in [
            "CREATE TABLE workspaces(id BLOB PRIMARY KEY,container_ref TEXT,archived INTEGER,worktree_deleted INTEGER)",
            "CREATE TABLE sessions(id BLOB PRIMARY KEY,workspace_id BLOB,executor TEXT,agent_working_dir TEXT)",
            "CREATE TABLE execution_processes(id BLOB PRIMARY KEY,session_id BLOB,run_reason TEXT,dropped INTEGER,status TEXT,exit_code INTEGER,created_at INTEGER)",
            "CREATE TABLE coding_agent_turns(id BLOB PRIMARY KEY,execution_process_id BLOB,agent_session_id TEXT,agent_message_id TEXT,summary TEXT)",
        ] {
            sqlx::query(ddl).execute(&mut db).await.unwrap();
        }
        sqlx::query("INSERT INTO workspaces VALUES(?,?,0,0)")
            .bind(workspace)
            .bind(work.to_string_lossy().as_ref())
            .execute(&mut db)
            .await
            .unwrap();
        sqlx::query("INSERT INTO sessions VALUES(?,?,'codex',NULL)")
            .bind(session)
            .bind(workspace)
            .execute(&mut db)
            .await
            .unwrap();
        sqlx::query("INSERT INTO execution_processes VALUES(?,?,'codingagent',0,'completed',0,1)")
            .bind(seed_execution)
            .bind(session)
            .execute(&mut db)
            .await
            .unwrap();
        sqlx::query("INSERT INTO coding_agent_turns VALUES(?,?,?,?,'Existing synthetic paused goal seed anchor.')").bind(seed_turn).bind(seed_execution).bind(&thread).bind(&started.turn.id).execute(&mut db).await.unwrap();
        let binding = first_run::binding(&database, session, &thread, None)
            .await
            .unwrap();
        let controller = crate::capacity::controller::configured().unwrap().unwrap();
        let selected = ManagedGoal {
            goal_id: native.goal_id.clone(),
            initialization_state: InitializationState::Pending,
            binding: Some(binding),
            initialization_receipt: None,
            session_id: session,
            thread_id: thread.clone(),
            objective: native.objective.clone(),
            created_at: native.created_at,
            eligible: true,
            reason: String::new(),
            grant: None,
        };
        selected.revalidate(None, false).await.unwrap();
        controller.lock().await.enroll(selected).unwrap();
        assert!(!path.exists());
        assert_eq!(first_run::native(&thread).await.unwrap().status, "paused");
        // A late changed objective/anchor is rejected before the provider starts.
        sqlx::query("UPDATE coding_agent_turns SET agent_message_id='changed'")
            .execute(&mut db)
            .await
            .unwrap();
        assert!(
            controller.lock().await.state.goals[&session]
                .revalidate(None, false)
                .await
                .is_err()
        );
        sqlx::query("UPDATE coding_agent_turns SET agent_message_id=?")
            .bind(&started.turn.id)
            .execute(&mut db)
            .await
            .unwrap();
        let variant = std::env::var("VK_SCHEDULED_FIRST_RUN_VARIANT").unwrap();
        let stalled = variant.starts_with("stalled-");
        let codex: Codex = serde_json::from_value(
            serde_json::json!({"model":"fixture","model_provider":"fixture",
            "sandbox":"danger-full-access","ask_for_approval":"never","plan":variant == "plan",
            "base_command_override":std::env::var("VK_CODEX_BASE_COMMAND").unwrap()}),
        )
        .unwrap();
        let runs = if variant == "success" {
            vec![true, false]
        } else {
            vec![true]
        };
        for first in runs {
            let execution = Uuid::new_v4();
            let now = crate::capacity::wall_ms();
            let (request, prepared) = {
                let mut c = controller.lock().await;
                // Concurrent grants share the actual scheduled window cutoff;
                // admission deliberately rejects differing hard deadlines.
                let stop_at = c
                    .state
                    .goals
                    .values()
                    .find_map(|g| g.grant.as_ref().map(|grant| grant.stop_at_ms))
                    .unwrap_or(now + 12000);
                let request = c
                    .issue_with_first_run(
                        session,
                        Uuid::new_v4(),
                        "synthetic-included-night".into(),
                        now + if variant == "stalled-expiry" {
                            7000
                        } else {
                            9000
                        },
                        stop_at,
                        now,
                        first.then(|| first_run::FirstRun::from_native(&native)),
                        None,
                    )
                    .unwrap();
                sqlx::query(
                    "INSERT INTO execution_processes VALUES(?,?,'codingagent',0,'running',NULL,2)",
                )
                .bind(execution)
                .bind(session)
                .execute(&mut db)
                .await
                .unwrap();
                c.state.goals[&session]
                    .revalidate(Some(execution), false)
                    .await
                    .unwrap();
                c.bind(&request, &thread, execution, crate::capacity::wall_ms())
                    .unwrap();
                let prepared = request.prepare(&execution.to_string()).unwrap();
                (request, prepared)
            };
            if variant == "race" {
                let mut native_db = sqlx::SqliteConnection::connect_with(
                    &SqliteConnectOptions::new().filename(home.join("goals_1.sqlite")),
                )
                .await
                .unwrap();
                sqlx::query("UPDATE thread_goals SET objective=? WHERE thread_id=?")
                    .bind(format!("{} (raced)", native.objective))
                    .bind(&thread)
                    .execute(&mut native_db)
                    .await
                    .unwrap();
            }
            let mut env =
                ExecutionEnv::new(RepoContext::new(work.clone(), vec![]), false, String::new());
            env.insert("VK_EXECUTION_PROCESS_ID", execution.to_string());
            env.insert("CODEX_HOME", home.to_string_lossy().into_owned());
            env.insert("VK_SESSION_ID", session.to_string());
            env.insert("VK_WORKSPACE_ID", workspace.to_string());
            env.insert(
                "VK_GOAL_TEST_SCENARIO",
                if variant == "success" || variant == "race" || variant == "plan" {
                    "capacity-first-run"
                } else if stalled {
                    "capacity-first-run-stalled"
                } else if variant == "empty" {
                    "capacity-first-run-empty"
                } else if variant == "input" {
                    "capacity-first-run-input"
                } else {
                    "capacity-first-run-failure"
                },
            );
            env.insert(
                "VK_STALLED_TIMELINE",
                format!("stalled-provider-timeline-{index}.jsonl"),
            );
            env.capacity = Some(prepared);
            let mut spawned = codex
                .spawn_follow_up(&work, "/goal resume", &thread, None, &env)
                .await
                .unwrap();
            let stdout = spawned.child.inner().stdout.take().unwrap();
            let log = home.join(format!("first-run-{execution}.jsonl"));
            let drain = tokio::spawn(async move {
                let mut stdout = stdout;
                let mut out = tokio::fs::File::create(log).await.unwrap();
                tokio::io::copy(&mut stdout, &mut out).await.unwrap();
            });
            if stalled {
                let timeline = home.join(format!("stalled-provider-timeline-{index}.jsonl"));
                tokio::time::timeout(Duration::from_secs(4), async {
                    while !timeline.exists() {
                        sleep(Duration::from_millis(10)).await;
                    }
                })
                .await
                .unwrap();
                let client = active_codex_clients()
                    .lock()
                    .unwrap()
                    .get(&execution)
                    .and_then(Weak::upgrade)
                    .unwrap();
                // Stall the actual first graceful-stop mutex await. The
                // controller runtime still runs; its OS worker is independent.
                let held_thread = client.thread_id.lock().await;
                let lease =
                    capacity_guard::read_lease(std::path::Path::new(&request.lease_file)).unwrap();
                let held_at_ms = crate::capacity::wall_ms();
                let observed_exit = tokio::spawn(async move {
                    let unit = crate::capacity::unit_name(execution);
                    let shutdown = tokio::time::timeout(Duration::from_secs(12), async {
                        loop {
                            let output = Command::new("systemctl")
                                .args([
                                    "--user",
                                    "show",
                                    &unit,
                                    "--property=LoadState",
                                    "--property=ActiveState",
                                    "--property=ControlGroup",
                                ])
                                .kill_on_drop(true)
                                .output()
                                .await
                                .unwrap();
                            let text = String::from_utf8(output.stdout).unwrap();
                            let fields: std::collections::HashMap<_, _> = text
                                .lines()
                                .filter_map(|line| line.split_once('='))
                                .collect();
                            if fields.get("LoadState") == Some(&"not-found") {
                                break text;
                            }
                            assert!(output.status.success());
                            if matches!(fields.get("ActiveState"), Some(&"inactive" | &"failed")) {
                                let group = fields.get("ControlGroup").unwrap();
                                assert!(
                                    group.is_empty()
                                        || (group.starts_with('/') && !group.contains(".."))
                                );
                                if group.is_empty() {
                                    break text;
                                }
                                match tokio::fs::read_to_string(format!(
                                    "/sys/fs/cgroup{group}/cgroup.events"
                                ))
                                .await
                                {
                                    Ok(events)
                                        if events.lines().any(|line| line == "populated 0") =>
                                    {
                                        break text;
                                    }
                                    Err(error) if error.kind() == io::ErrorKind::NotFound => {
                                        break text;
                                    }
                                    _ => {}
                                }
                            }
                            sleep(Duration::from_millis(10)).await;
                        }
                    })
                    .await
                    .unwrap();
                    (crate::capacity::wall_ms(), shutdown)
                });
                ready.wait().await;
                let response_started = std::time::Instant::now();
                let revocation = if variant != "stalled-expiry" {
                    if index == 0 {
                        let before = crate::capacity::wall_ms();
                        controller
                            .lock()
                            .await
                            .revoke_all("Synthetic stalled graceful stop", None)
                            .unwrap();
                        let after = crate::capacity::wall_ms();
                        assert!(
                            capacity_guard::read_lease(std::path::Path::new(&request.lease_file))
                                .unwrap()
                                .revoked
                        );
                        std::fs::write(
                            home.join("stop-revocation.json"),
                            serde_json::to_vec(&(before, after)).unwrap(),
                        )
                        .unwrap();
                        let grants: Vec<_> = controller
                            .lock()
                            .await
                            .state
                            .goals
                            .values()
                            .filter_map(|g| g.grant.clone().map(|grant| (g.session_id, grant)))
                            .collect();
                        let state = crate::capacity::controller::stop_revoked_grants(
                            controller,
                            grants,
                            "Synthetic stalled graceful stop".into(),
                        )
                        .await
                        .unwrap();
                        assert!(state.goals.values().all(|g| g.grant.is_none()));
                        let elapsed = response_started.elapsed().as_millis() as u64;
                        assert!(
                            elapsed < 8000,
                            "Stop/reconciliation must fit CU's 10s request budget"
                        );
                        std::fs::write(home.join("stop-response.json"), serde_json::to_vec(&serde_json::json!({"workers": if variant == "stalled-two" { 2 } else { 1 }, "responseElapsedMs": elapsed, "verified": true})).unwrap()).unwrap();
                    }
                    finished.wait().await;
                    Some(
                        serde_json::from_slice::<(u64, u64)>(
                            &std::fs::read(home.join("stop-revocation.json")).unwrap(),
                        )
                        .unwrap(),
                    )
                } else {
                    None
                };
                let graceful = if revocation.is_none() {
                    Some(tokio::spawn(async move {
                        let result = AppServerClient::suspend_capacity_execution(
                            execution,
                            "Synthetic stalled graceful stop".into(),
                        )
                        .await;
                        (crate::capacity::wall_ms(), result)
                    }))
                } else {
                    None
                };
                // The expiry case uses no explicit OS stop or cancellation.
                // Revocation cases use the same bounded helper as HTTP stop.
                tokio::time::timeout(Duration::from_secs(10), spawned.child.wait())
                    .await
                    .unwrap()
                    .unwrap();
                let proxy_exit_ms = crate::capacity::wall_ms();
                let (worker_exit_ms, shutdown) = observed_exit.await.unwrap();
                // Expiry still proves independent guard containment without
                // explicit OS stop. The graceful future must now terminate even
                // while its thread mutex remains held.
                let graceful_completed_ms = if let Some(graceful) = graceful {
                    let (completed, result) =
                        tokio::time::timeout(Duration::from_millis(2100), graceful)
                            .await
                            .unwrap()
                            .unwrap();
                    result.unwrap_err();
                    assert!(completed <= held_at_ms + 2300);
                    Some(completed)
                } else {
                    None
                };
                let events_before = std::fs::read(&timeline).unwrap();
                sleep(Duration::from_millis(300)).await;
                assert_eq!(
                    std::fs::read(&timeline).unwrap(),
                    events_before,
                    "Provider activity must stop with its worker"
                );
                let events: Vec<serde_json::Value> = std::str::from_utf8(&events_before)
                    .unwrap()
                    .lines()
                    .map(|line| serde_json::from_str(line).unwrap())
                    .collect();
                let requests: Vec<_> = events
                    .iter()
                    .filter(|event| event["event"] == "providerRequest")
                    .collect();
                assert_eq!(requests.len(), 1, "No additional provider request or retry");
                let last_request_ms = requests[0]["wallMs"].as_u64().unwrap();
                let last_activity_ms = events
                    .iter()
                    .filter(|event| event["event"] == "providerActive")
                    .map(|event| event["wallMs"].as_u64().unwrap())
                    .max()
                    .unwrap();
                let termination_ms = events
                    .iter()
                    .find(|event| event["event"] == "providerTerminating")
                    .unwrap()["wallMs"]
                    .as_u64()
                    .unwrap();
                let boundary_ms = revocation.map_or(lease.expires_at_ms, |(_, after)| after);
                // 100ms guard poll + 250ms group kill + 1s cgroup stop;
                // retain 150ms observation tolerance, never extend hard stop.
                // Response may include the full 2s graceful budget after the
                // independently revoked worker already exited. Use the provider
                // termination timestamp for containment, and cgroup verification
                // as observed independently by the stop helper.
                assert!(termination_ms <= boundary_ms + 1500);
                assert!(worker_exit_ms <= boundary_ms + 1500);
                assert!(worker_exit_ms < lease.stop_at_ms);
                assert!(last_request_ms < boundary_ms);
                assert!(last_activity_ms <= boundary_ms + 1500);
                assert!(termination_ms <= worker_exit_ms);
                if revocation.is_none() {
                    assert!(
                        termination_ms >= lease.expires_at_ms,
                        "Expiry case must reach the independent lease fence"
                    );
                }
                let reconciled_at_ms = crate::capacity::wall_ms();
                let mut c = controller.lock().await;
                c.revoke_session(
                    session,
                    "Verified independent worker exit; retain first-run hold",
                )
                .unwrap();
                let held = &c.state.goals[&session];
                assert_eq!(held.initialization_state, InitializationState::Held);
                assert!(!held.eligible);
                assert_eq!(held.identity(), first_run::FirstRun::from_native(&native));
                assert!(
                    held.initialization_receipt
                        .as_ref()
                        .unwrap()
                        .checkpoint_turn_id
                        .is_none()
                );
                let retained_receipt = held.initialization_receipt.clone();
                if revocation.is_none() {
                    let mut unknown = c.state.goals[&session].grant.clone().unwrap();
                    unknown.execution_id = Some(Uuid::new_v4());
                    drop(c);
                    // The private broker denies unregistered unit inspection.
                    // No exit verification means no reconciliation, even when
                    // the native row is active and a worker previously exited.
                    let unconfirmed = crate::capacity::controller::stop_revoked_grants(
                        controller,
                        vec![(session, unknown)],
                        "Synthetic unverifiable exit".into(),
                    )
                    .await
                    .unwrap();
                    let held = &unconfirmed.goals[&session];
                    assert!(held.grant.as_ref().unwrap().stopping);
                    assert_eq!(held.initialization_state, InitializationState::Held);
                    assert!(!held.eligible);
                    assert_eq!(
                        serde_json::to_value(&held.initialization_receipt).unwrap(),
                        serde_json::to_value(&retained_receipt).unwrap()
                    );
                    c = controller.lock().await;

                    c.stopped(
                        session,
                        Uuid::parse_str(&request.id).unwrap(),
                        "Independent guarded exit verified".into(),
                    )
                    .unwrap();
                }
                assert!(c.state.goals[&session].grant.is_none());
                assert_eq!(
                    serde_json::to_value(&c.state.goals[&session].initialization_receipt).unwrap(),
                    serde_json::to_value(&retained_receipt).unwrap()
                );
                assert!(
                    c.issue_with_first_run(
                        session,
                        Uuid::new_v4(),
                        "synthetic-included-night".into(),
                        now + 20000,
                        now + 30000,
                        crate::capacity::wall_ms(),
                        Some(first_run::FirstRun::from_native(&native)),
                        None
                    )
                    .is_err()
                );
                drop(c);
                let preserved_native = first_run::native(&thread).await.unwrap();
                assert_eq!(
                    preserved_native.status, "active",
                    "A blocked pause RPC must not fabricate persisted paused state"
                );
                assert_eq!(
                    first_run::FirstRun::from_native(&preserved_native),
                    first_run::FirstRun::from_native(&native)
                );
                std::fs::write(home.join(format!("stalled-stop-measurements-{index}.json")), serde_json::to_vec_pretty(&serde_json::json!({
                    "variant": variant, "executionId": execution, "grantId": request.id,
                    "lastLeaseExpiryMs": lease.expires_at_ms, "hardStopMs": lease.stop_at_ms,
                    "gracefulLockHeldMs": held_at_ms, "gracefulAttemptCompletedMs": graceful_completed_ms,
                    "revocationBeforeMs": revocation.map(|(before, _)| before),
                    "revocationConfirmedMs": revocation.map(|(_, after)| after),
                    "lastProviderRequestMs": last_request_ms, "providerRequestCount": requests.len(),
                    "lastProviderActivityMs": last_activity_ms, "providerTerminatingMs": termination_ms,
                    "proxyExitObservedMs": proxy_exit_ms, "workerExitObservedMs": worker_exit_ms,
                    "workerState": shutdown, "gracefulAttemptBounded": true,
                    "containmentObservationAllowanceMs": 1500, "reconciledAtMs": reconciled_at_ms,
                    "firstRunHeld": true, "identityAndReceiptRetained": true, "nativeStatus": preserved_native.status,
                    "explicitOsStopRequested": revocation.is_some(),
                })).unwrap()).unwrap();
                // Test-owned stalled task only. Do not turn delayed native RPC
                // into a success receipt or discard the retained goal/hold.
                drop(held_thread);
                if let Some(cancel) = spawned.cancel {
                    cancel.cancel();
                }
                drop(client); // Release the test-owned log writer before EOF.
                tokio::time::timeout(Duration::from_secs(4), drain)
                    .await
                    .unwrap()
                    .unwrap();
                continue;
            }
            let outcome =
                tokio::time::timeout(Duration::from_secs(14), spawned.exit_signal.take().unwrap())
                    .await
                    .unwrap()
                    .unwrap();
            if variant == "success" {
                assert!(matches!(outcome, ExecutorExitResult::Success));
            }
            tokio::time::timeout(Duration::from_secs(5), spawned.child.wait())
                .await
                .unwrap()
                .unwrap();
            if let Some(cancel) = spawned.cancel {
                cancel.cancel();
            }
            drain.await.unwrap();
            if variant != "success" {
                let c = controller.lock().await;
                assert_eq!(
                    c.state.goals[&session].initialization_state,
                    InitializationState::Held
                );
                assert!(!c.state.goals[&session].eligible);
                let root_checkpoint = c.state.goals[&session]
                    .initialization_receipt
                    .as_ref()
                    .unwrap()
                    .checkpoint_turn_id
                    .is_some();
                // Plan admission stops before model work, as do the other holds.
                assert!(!root_checkpoint);
                drop(c);
                if variant == "failure" {
                    assert_eq!(
                        std::fs::read_to_string(home.join("first-run-provider-count")).unwrap(),
                        "1"
                    );
                }
                let preserved = first_run::native(&thread).await.unwrap();
                if variant == "race" {
                    assert!(preserved.objective.ends_with(" (raced)"));
                    assert_eq!(preserved.goal_id, native.goal_id);
                    assert!(!path.exists());
                    assert!(!home.join("capacity-tools.json").exists());
                } else {
                    assert_eq!(
                        first_run::FirstRun::from_native(&preserved),
                        first_run::FirstRun::from_native(&native)
                    );
                }
                controller
                    .lock()
                    .await
                    .stopped(
                        session,
                        Uuid::parse_str(&request.id).unwrap(),
                        "Verified held first-run process exit".into(),
                    )
                    .unwrap();
                assert!(
                    controller
                        .lock()
                        .await
                        .issue(
                            session,
                            Uuid::new_v4(),
                            "synthetic-included-night".into(),
                            now + 20000,
                            now + 30000,
                            now
                        )
                        .is_err()
                );
                continue;
            }
            let c = controller.lock().await;
            assert_eq!(
                c.state.goals[&session].initialization_state,
                InitializationState::Checkpointed
            );
            assert!(
                c.state.goals[&session]
                    .initialization_receipt
                    .as_ref()
                    .unwrap()
                    .checkpoint_turn_id
                    .is_some()
            );
            drop(c);
            let progress = first_run::read_progress(&native).unwrap().unwrap();
            first_run::valid_checklist(&progress).unwrap();
            assert!(progress.turns >= 1);
            assert!(progress.pause_reason.is_none());
            let after = first_run::native(&thread).await.unwrap();
            assert_eq!(after.status, "paused");
            assert_eq!(
                first_run::FirstRun::from_native(&after),
                first_run::FirstRun::from_native(&native)
            );
            sqlx::query("UPDATE execution_processes SET status='completed',exit_code=0 WHERE id=?")
                .bind(execution)
                .execute(&mut db)
                .await
                .unwrap();
            controller
                .lock()
                .await
                .stopped(
                    session,
                    Uuid::parse_str(&request.id).unwrap(),
                    "Verified isolated process exit".into(),
                )
                .unwrap();
        }
    }

    #[tokio::test]
    #[ignore = "requires isolated CODEX_HOME; offline unless VK_GOAL_TEST_SCENARIO=real explicitly opts into model usage"]
    async fn native_goal_runtime() {
        let home = std::env::var("CODEX_HOME").expect("isolated CODEX_HOME");
        assert!(
            home.contains("vk-continuation"),
            "Never test in the live Codex home"
        );
        let scenario = std::env::var("VK_GOAL_TEST_SCENARIO").unwrap_or_else(|_| "progress".into());
        let work = std::path::Path::new(&home).join("work");
        tokio::fs::create_dir_all(&work).await.unwrap();
        let real = scenario == "real";
        let mut command = if real {
            let mut command = Command::new("codex");
            command.arg("app-server");
            command
        } else {
            let mut command = Command::new("python3");
            command.arg(concat!(
                env!("CARGO_MANIFEST_DIR"),
                "/../../scripts/testing/codex_goal_provider.py"
            ));
            command
        };
        use workspace_utils::command_ext::GroupSpawnNoWindowExt;
        let guarded = std::env::var("VK_GOAL_TEST_GUARD").ok().map(|guard| {
            assert_eq!(scenario, "capacity-expiry");
            let now = crate::capacity::wall_ms();
            crate::capacity::CapacityExecution {
                first_run: None,
                controller_revision: 0,
                issuer_epoch: crate::capacity::issuer_epoch().into(),
                id: Uuid::new_v4().to_string(),
                allocation_id: "old-week:day".into(),
                expires_at_ms: now + 6000,
                stop_at_ms: now + 8000,
                lease_file: std::path::Path::new(&home)
                    .join(format!("{}.json", Uuid::new_v4()))
                    .to_string_lossy()
                    .into_owned(),
                guard_binary: guard,
            }
            .prepare(&Uuid::new_v4().to_string())
            .unwrap()
        });
        let mut child = if let Some(capacity) = &guarded {
            let env = [
                "PATH",
                "HOME",
                "CODEX_HOME",
                "VK_GOAL_TEST_SCENARIO",
                "VK_GOAL_TEST_CODEX",
            ]
            .into_iter()
            .filter_map(|key| std::env::var(key).ok().map(|value| (key.to_owned(), value)))
            .collect();
            crate::systemd_run::spawn_capacity_unit(
                &crate::systemd_run::build_unit_name("capacity-native-test"),
                &work,
                std::path::Path::new("/usr/bin/python3"),
                &[concat!(
                    env!("CARGO_MANIFEST_DIR"),
                    "/../../scripts/testing/codex_goal_provider.py"
                )
                .into()],
                &env,
                capacity,
            )
            .unwrap()
        } else {
            command
                .stdin(std::process::Stdio::piped())
                .stdout(std::process::Stdio::piped())
                .stderr(std::process::Stdio::null())
                .kill_on_drop(true)
                .group_spawn_no_window()
                .unwrap()
        };
        let (tx, mut rx) = tokio::sync::oneshot::channel();
        let signal = ExitSignalSender::new(tx);
        let cancel = CancellationToken::new();
        let client = AppServerClient::new(
            LogWriter::new(
                tokio::fs::File::create(std::path::Path::new(&home).join("protocol.jsonl"))
                    .await
                    .unwrap(),
            ),
            None,
            false,
            false,
            RepoContext::default(),
            false,
            String::new(),
            cancel.clone(),
        );
        client.set_exit_signal(signal.clone());
        let peer = JsonRpcPeer::spawn(
            child.inner().stdin.take().unwrap(),
            child.inner().stdout.take().unwrap(),
            client.clone(),
            signal,
            cancel.clone(),
        );
        client.connect(peer);
        client.initialize().await.unwrap();
        let params = ThreadStartParams {
            model: if real { None } else { Some("fixture".into()) },
            model_provider: if real { None } else { Some("fixture".into()) },
            cwd: Some(work.to_string_lossy().into_owned()),
            approval_policy: Some(codex_app_server_protocol::AskForApproval::Never),
            sandbox: Some(codex_app_server_protocol::SandboxMode::DangerFullAccess),
            developer_instructions: Some(goals::INSTRUCTIONS.into()),
            dynamic_tools: Some(vec![goals::tool_spec()]),
            ..Default::default()
        };
        let resume_thread = std::env::var("VK_GOAL_TEST_RESUME_THREAD").ok();
        let id = if let Some(id) = resume_thread.as_ref() {
            let resumed = client
                .thread_resume(super::super::resume_params_from(id.clone(), params))
                .await
                .unwrap();
            assert_eq!(
                serde_json::to_value(&resumed.sandbox).unwrap()["type"],
                "dangerFullAccess",
                "An ordinary resume must restore its requested permissions"
            );
            resumed.thread.id
        } else {
            client.thread_start(params).await.unwrap().thread.id
        };
        client.register_session(&id).await.unwrap();
        let objective = if real {
            "Build a dependency-free Python 3 event_report CLI in the current directory. python3 -m event_report reads NDJSON from stdin or a filename argument. Each record has string id, string category, integer amount. Reject malformed records with a nonzero exit and a helpful line number. Trim and lowercase categories, keep the last record per id, and emit a JSON object keyed by sorted category with count and total (including negative amounts). Add unittest coverage and README usage. Do not access other directories, network, or install dependencies. For this continuation evaluation, implement and verify at most one material checklist requirement per turn, then checkpoint and end that turn with the goal active until the full objective is complete. Define requirements covering parsing, normalization, deduplication, aggregation, CLI, tests and documentation."
        } else {
            "Verify eight distinct parity requirements"
        };
        let params = if resume_thread.is_some() {
            client.refresh_goal().await.unwrap();
            client.reset_goal_run(false).await.unwrap();
            serde_json::json!({"threadId": id, "status":"active"})
        } else {
            serde_json::json!({"threadId": id, "objective":objective, "status":"active"})
        };
        client
            .goal_request("thread/goal/set", params)
            .await
            .unwrap();
        if scenario.starts_with("capacity") {
            let marker = std::path::Path::new(&home).join("capacity-request-active");
            for _ in 0..500 {
                if marker.exists() && client.current_turn_id.lock().await.is_some() {
                    break;
                }
                sleep(Duration::from_millis(10)).await;
            }
            assert!(
                marker.exists(),
                "Exercise a model request that is still active"
            );
            assert!(client.current_turn_id.lock().await.is_some());
            let execution_id = Uuid::new_v4();
            AppServerClient::register_active_execution(execution_id, &client);
            let snapshot = client
                .goal_request("thread/goal/get", serde_json::json!({"threadId": id}))
                .await
                .unwrap();
            let baseline = std::path::Path::new(&home).join("capacity-goal-before.json");
            if resume_thread.is_some() {
                let before: Value =
                    serde_json::from_slice(&std::fs::read(&baseline).unwrap()).unwrap();
                for key in ["threadId", "objective", "createdAt"] {
                    assert_eq!(
                        snapshot["goal"][key], before["goal"][key],
                        "Resume preserves {key}"
                    );
                }
            } else {
                std::fs::write(&baseline, serde_json::to_vec(&snapshot).unwrap()).unwrap();
            }
            std::fs::write(std::path::Path::new(&home).join("capacity-thread-id"), &id).unwrap();
            if scenario == "capacity-stop" {
                let before = std::time::Instant::now();
                AppServerClient::suspend_capacity_execution(
                    execution_id,
                    "Test overnight stop".into(),
                )
                .await
                .unwrap();
                assert!(
                    before.elapsed() < Duration::from_secs(3),
                    "Do not wait for 30-second model response"
                );
            } else if let Some(capacity) = &guarded {
                client.watch_capacity(capacity.clone());
            } else {
                use std::os::unix::fs::PermissionsExt;
                let now = crate::capacity::wall_ms();
                let file = std::path::Path::new(&home).join("capacity-permission.json");
                let lease = capacity_guard::Lease {
                    version: 1,
                    id: Uuid::new_v4().to_string(),
                    allocation_id: "old-week:day".into(),
                    execution_id: execution_id.to_string(),
                    expires_at_ms: now + 6000,
                    stop_at_ms: now + 8000,
                    sequence: 0,
                    revoked: false,
                };
                std::fs::write(&file, serde_json::to_vec(&lease).unwrap()).unwrap();
                std::fs::set_permissions(&file, std::fs::Permissions::from_mode(0o600)).unwrap();
                client.watch_capacity(crate::capacity::PreparedCapacity {
                    first_run: None,
                    file,
                    guard: std::path::PathBuf::new(),
                    lease,
                });
            }
        }
        if scenario == "stop" {
            let execution_id = Uuid::new_v4();
            AppServerClient::register_active_execution(execution_id, &client);
            for _ in 0..200 {
                if client
                    .goal
                    .lock()
                    .await
                    .as_ref()
                    .is_some_and(|(_, p)| p.turns > 0)
                {
                    break;
                }
                sleep(Duration::from_millis(10)).await;
            }
            AppServerClient::pause_execution_goal(execution_id)
                .await
                .unwrap();
        }
        let outcome =
            tokio::time::timeout(Duration::from_secs(if real { 600 } else { 50 }), &mut rx).await;
        assert!(
            outcome.is_ok(),
            "native runtime failed to return control: {:?}",
            client.goal.lock().await
        );
        let guard = client.goal.lock().await;
        let (goal, progress) = guard.as_ref().expect("native goal snapshot");
        match scenario.as_str() {
            "real" => {
                assert_eq!(goal.status, "complete");
                assert!(progress.all_complete());
                assert!(progress.turns >= 3, "Exercise multiple actual goal turns");
                let check = Command::new("python3").arg("-c").arg(r#"
import json, subprocess, sys
payload='{"id":"a","category":" Food ","amount":9}\n{"id":"b","category":"FOOD","amount":-2}\n{"id":"a","category":" travel ","amount":4}\n'
p=subprocess.run([sys.executable,'-m','event_report'],input=payload,text=True,capture_output=True)
assert p.returncode==0, p.stderr
assert json.loads(p.stdout)=={'food':{'count':1,'total':-2},'travel':{'count':1,'total':4}},p.stdout
p=subprocess.run([sys.executable,'-m','event_report'],input=payload+'bad json\n',text=True,capture_output=True)
assert p.returncode!=0 and '4' in p.stderr, (p.returncode,p.stderr)
"#).current_dir(&work).output().await.unwrap();
                assert!(
                    check.status.success(),
                    "{}",
                    String::from_utf8_lossy(&check.stderr)
                );
            }
            "progress" | "tool" | "recover" => {
                assert_eq!(goal.status, "complete");
                assert_eq!(progress.completed.len(), 8);
                assert!(progress.turns >= 8);
                if scenario == "recover" {
                    let protocol = tokio::fs::read_to_string(
                        std::path::Path::new(&home).join("protocol.jsonl"),
                    )
                    .await
                    .unwrap();
                    assert!(
                        protocol.contains("AUTOMATIC RECOVERY 1/3"),
                        "Recover only after VK actually delivered the recovery instruction"
                    );
                    assert!(progress.pause_reason.is_none());
                    assert_eq!(progress.stagnant_turns, 0);
                }
            }
            "loop" => {
                assert_eq!(goal.status, "paused");
                assert_eq!(progress.completed.len(), 1);
                assert_eq!(progress.stagnant_turns, 24);
            }
            "needs_input" | "stop" | "capacity-stop" | "capacity-expiry" => {
                assert_eq!(goal.status, "paused")
            }
            _ => panic!("unknown scenario"),
        }
        let restored = goals::load(goal).await.unwrap();
        assert_eq!(restored.completed, progress.completed);
        if scenario.starts_with("capacity") {
            assert!(
                !restored.completed.is_empty(),
                "A scheduled pause must preserve actual completed checkpoint evidence"
            );
            assert!(
                client
                    .goal_request(
                        "thread/goal/set",
                        serde_json::json!({"threadId": id, "status":"active"})
                    )
                    .await
                    .is_err(),
                "Stopped execution must not reactivate even if ordinary goal-pause bookkeeping is reset"
            );
        }
        drop(guard);
        cancel.cancel();
        if let Some(capacity) = guarded {
            tokio::time::timeout(Duration::from_secs(10), child.wait())
                .await
                .unwrap()
                .unwrap();
            assert!(
                crate::capacity::wall_ms() < capacity.lease.stop_at_ms,
                "Guarded native work must exit before the hard deadline"
            );
        }
        child.kill().await.ok();
    }
}

#[cfg(test)]
mod delegation_tests {
    use super::*;
    use crate::{
        env::ExecutionEnv,
        executors::codex::delegation::Delegation,
        routing::{RoutingDecision, RoutingPolicy},
    };

    /// Two bounded native turns, no parent inference and no live VK server. Explicit opt-in only.
    #[tokio::test]
    #[ignore = "uses two native child inference turns; requires candidate launcher/proof and task artifact directory"]
    async fn native_delegation_boundaries() {
        eprintln!(
            "Native capacity inventory: {} app-server chains; configured limit {}",
            super::super::active_codex_execution_count(),
            super::super::codex_max_active_executions()
        );
        if let Some(error) = super::super::codex_execution_limit_error() {
            panic!("Native execution capacity unavailable; do not bypass it: {error}");
        }
        let dir = std::path::PathBuf::from(
            std::env::var("VK_DELEGATION_TEST_DIR").expect("artifact directory"),
        );
        assert!(dir.starts_with("/mnt/vk-storage/"));
        tokio::fs::create_dir_all(&dir).await.unwrap();
        let work = dir.join("work");
        tokio::fs::create_dir_all(&work).await.unwrap();
        if !work.join(".git").exists() {
            tokio::fs::write(work.join("dirty.txt"), "baseline\n")
                .await
                .unwrap();
            for args in [
                vec!["init", "-q"],
                vec!["add", "dirty.txt"],
                vec![
                    "-c",
                    "user.name=VK fixture",
                    "-c",
                    "user.email=fixture@example.invalid",
                    "commit",
                    "-qm",
                    "Fixture baseline",
                ],
            ] {
                assert!(
                    tokio::process::Command::new("git")
                        .args(args)
                        .current_dir(&work)
                        .status()
                        .await
                        .unwrap()
                        .success()
                );
            }
        }
        tokio::fs::write(
            work.join("README.md"),
            "This is teh example.\nAnother teh example.\n",
        )
        .await
        .unwrap();
        tokio::fs::write(work.join("dirty.txt"), "operator work, preserve exactly\n")
            .await
            .unwrap();
        let launcher = std::env::var("VK_CODEX_BASE_COMMAND").unwrap();
        // The checked candidate launcher is an executable path, never shell-evaluated.
        let mut command = tokio::process::Command::new(&launcher);
        command
            .args([
                "app-server",
                "-c",
                "features.multi_agent=false",
                "-c",
                "features.multi_agent_v2=false",
            ])
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::null())
            .kill_on_drop(true);
        use workspace_utils::command_ext::GroupSpawnNoWindowExt;
        let mut process = command.group_spawn_no_window().unwrap();
        let cancel = CancellationToken::new();
        let (tx, mut rx) = tokio::sync::oneshot::channel();
        let signal = ExitSignalSender::new(tx);
        let client = AppServerClient::new(
            LogWriter::new(
                tokio::fs::File::create(dir.join("native.jsonl"))
                    .await
                    .unwrap(),
            ),
            None,
            true,
            false,
            RepoContext::default(),
            false,
            String::new(),
            cancel.clone(),
        );
        let peer = JsonRpcPeer::spawn(
            process.inner().stdin.take().unwrap(),
            process.inner().stdout.take().unwrap(),
            client.clone(),
            signal.clone(),
            cancel.clone(),
        );
        client.connect(peer.clone());
        client.set_exit_signal(signal);
        client.initialize().await.unwrap();
        let account = client.get_account().await.unwrap();
        let proof = crate::routing::load_availability().unwrap();
        assert_eq!(
            crate::routing::account_fingerprint(&serde_json::to_value(account.account).unwrap()),
            proof.account_fingerprint
        );
        let config = client
            .goal_request("config/read", serde_json::json!({"includeLayers":false}))
            .await
            .unwrap();
        let mut overrides = std::collections::HashMap::new();
        for feature in [
            "multi_agent",
            "multi_agent_v2",
            "goals",
            "apps",
            "plugins",
            "hooks",
            "plugin_hooks",
        ] {
            overrides.insert(format!("features.{feature}"), serde_json::json!(false));
        }
        if let Some(servers) = config
            .pointer("/config/mcp_servers")
            .and_then(Value::as_object)
        {
            for name in servers.keys() {
                overrides.insert(
                    format!("mcp_servers.{name}.enabled"),
                    serde_json::json!(false),
                );
            }
        }
        overrides.insert("model_reasoning_effort".into(), serde_json::json!("medium"));
        let params = ThreadStartParams {
            model: Some("gpt-6.1-sol".into()),
            cwd: Some(work.to_string_lossy().into()),
            approval_policy: Some(codex_app_server_protocol::AskForApproval::Never),
            sandbox: Some(codex_app_server_protocol::SandboxMode::DangerFullAccess),
            config: Some(overrides),
            dynamic_tools: Some(vec![super::super::delegation::tool_spec()]),
            ..Default::default()
        };
        let root = client.thread_start(params.clone()).await.unwrap();
        client.register_session(&root.thread.id).await.unwrap();
        let parent_turn = "harness-parent-boundary";
        *client.current_turn_id.lock().await = Some(parent_turn.into());
        let policy: RoutingPolicy = serde_json::from_value(
            serde_json::json!({"mode":"auto","floor":"assessed","allow_escalation":true}),
        )
        .unwrap();
        let decision:RoutingDecision=serde_json::from_value(serde_json::json!({"version":2,"id":Uuid::new_v4(),"mode":"auto","floor":"workhorse","reason":"native development harness","assessed_envelope":"normal","service_tier":"standard","escalated":false,"account_fingerprint":proof.account_fingerprint})).unwrap();
        let mut env = ExecutionEnv::new(RepoContext::default(), false, String::new());
        let execution = Uuid::new_v4().to_string();
        env.insert("VK_EXECUTION_PROCESS_ID", execution.clone());
        let control=Delegation::new(policy,decision,root.thread.id.clone(),params,env,serde_json::json!({"model":"gpt-6.1-sol","reasoningEffort":"medium","accountFingerprint":proof.account_fingerprint}),1).await.unwrap();
        client.set_delegation(control.clone());
        let args = serde_json::json!({"action":"start","task":"spelling","message":"Fix spelling typos in README.md","context":"Replace both occurrences of teh with the. Preserve dirty.txt exactly. Use no network. Report the number of corrected occurrences.","paths":["README.md"],"independent":true,"size":"batch","read_only":false});
        let initial = tokio::time::timeout(
            Duration::from_secs(45),
            control.handle(client.clone(), parent_turn.into(), args.clone()),
        )
        .await
        .unwrap()
        .unwrap();
        assert_eq!(initial["effective"]["model"], "gpt-5.6-luna");
        assert_eq!(initial["effective"]["reasoningEffort"], "low");
        let deadline = tokio::time::Instant::now() + Duration::from_secs(90);
        while control.active().await {
            assert!(tokio::time::Instant::now() < deadline);
            sleep(Duration::from_millis(200)).await;
        }
        let initial = control
            .handle(
                client.clone(),
                parent_turn.into(),
                serde_json::json!({"action":"status","task":"spelling"}),
            )
            .await
            .unwrap();
        assert_eq!(initial["status"], "completed");
        assert!(rx.try_recv().is_err(), "Child completion must not end root");
        assert_eq!(
            client.thread_id.lock().await.as_deref(),
            Some(root.thread.id.as_str())
        );
        assert_eq!(
            tokio::fs::read_to_string(work.join("README.md"))
                .await
                .unwrap(),
            "This is the example.\nAnother the example.\n"
        );
        let duplicate = control
            .handle(client.clone(), parent_turn.into(), args.clone())
            .await
            .unwrap();
        assert_eq!(duplicate["reused"], true);
        // Deterministic fixture of two distinct native validation failures: test escalation admission
        // without manufacturing a destructive implementation or paying for repeated bad fixes.
        for item in ["validation-a", "validation-b", "validation-b"] {
            let params = serde_json::json!({"threadId":initial["native_thread_id"],"turnId":initial["native_turn_id"],"item":{"id":item,"type":"commandExecution","command":"node --test regression.js","exitCode":1}});
            let raw = serde_json::json!({"method":"item/completed","params":params}).to_string();
            control
                .observe(&client, "item/completed", &params, &raw)
                .await
                .unwrap();
        }
        let mut follow = args;
        follow["action"] = serde_json::json!("follow_up");
        follow["message"] = serde_json::json!(
            "Continue the spelling task. Verify the previous corrections and preserve all working files."
        );
        let follow = control
            .handle(client.clone(), parent_turn.into(), follow)
            .await
            .unwrap();
        assert_eq!(follow["effective"]["model"], "gpt-6.1-sol");
        assert_eq!(follow["effective"]["reasoningEffort"], "medium");
        assert_eq!(follow["native_thread_id"], initial["native_thread_id"]);
        assert_eq!(follow["delegation_id"], initial["delegation_id"]);
        assert_eq!(follow["recommended"]["escalated"], true);
        let deadline = tokio::time::Instant::now() + Duration::from_secs(90);
        while control.active().await {
            assert!(tokio::time::Instant::now() < deadline);
            sleep(Duration::from_millis(200)).await;
        }
        let follow = control
            .handle(
                client.clone(),
                parent_turn.into(),
                serde_json::json!({"action":"status","task":"spelling"}),
            )
            .await
            .unwrap();
        assert_eq!(follow["status"], "completed");
        assert_eq!(
            tokio::fs::read_to_string(work.join("dirty.txt"))
                .await
                .unwrap(),
            "operator work, preserve exactly\n"
        );
        assert_eq!(super::super::delegation::active_count(), 0);
        let evidence = serde_json::json!({"parentThreadId":root.thread.id,"parentTurn":"harness-only; no parent inference","executionId":execution,"initial":initial,"followup":follow,"failureEvidence":"two injected distinct command-completed failures, one duplicate ignored","dirtyStatePreserved":true,"duplicateStartReused":true});
        tokio::fs::write(
            dir.join("result.json"),
            serde_json::to_vec_pretty(&evidence).unwrap(),
        )
        .await
        .unwrap();
        cancel.cancel();
        process.kill().await.unwrap();
    }
    #[tokio::test]
    async fn bounded_feedback_start_cannot_bypass_final_activation() {
        use std::process::Stdio;

        use tokio::{
            io::{AsyncBufReadExt, BufReader},
            process::Command,
        };
        #[derive(Debug)]
        struct Refused(tokio::sync::Notify);
        #[crate::original_worker::async_trait]
        impl crate::original_worker::LaunchGuard for Refused {
            fn worker(&self) -> bool {
                true
            }
            async fn resolved(
                &self,
                _: &crate::executors::CodingAgent,
                _: &crate::profile::ExecutorConfig,
            ) -> io::Result<()> {
                Ok(())
            }
            async fn activation(
                &self,
                _: &str,
                _: Option<&str>,
            ) -> io::Result<crate::original_worker::ActivationFence> {
                self.0.notify_one();
                Err(io::Error::other("Synthetic terminal grant"))
            }
        }
        let mut child = Command::new("python3").args(["-u","-c", "import sys; [print('unexpected-native-start',file=sys.stderr,flush=True) for line in sys.stdin]"])
            .stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped()).kill_on_drop(true).spawn().unwrap();
        let mut calls = BufReader::new(child.stderr.take().unwrap()).lines();
        let cancel = CancellationToken::new();
        let client = AppServerClient::new(
            LogWriter::new(tokio::io::sink()),
            None,
            false,
            false,
            RepoContext::default(),
            false,
            String::new(),
            cancel.clone(),
        );
        let guard = Arc::new(Refused(tokio::sync::Notify::new()));
        client.set_original_worker_guard(guard.clone());
        let (tx, _rx) = tokio::sync::oneshot::channel();
        client.connect(JsonRpcPeer::spawn(
            child.stdin.take().unwrap(),
            child.stdout.take().unwrap(),
            client.clone(),
            ExitSignalSender::new(tx),
            cancel.clone(),
        ));
        client.spawn_user_message(
            "synthetic-thread".into(),
            "Synthetic approval feedback".into(),
        );
        tokio::time::timeout(Duration::from_secs(2), guard.0.notified())
            .await
            .unwrap();
        assert!(
            tokio::time::timeout(Duration::from_millis(100), calls.next_line())
                .await
                .is_err(),
            "feedback never reached native turn/start"
        );
        cancel.cancel();
        child.kill().await.unwrap();
        child.wait().await.unwrap();
    }
    #[tokio::test]
    async fn native_review_real_requests_reconcile_apps_and_do_not_log_private_config() {
        use std::process::Stdio;
        let log = tempfile::NamedTempFile::new().unwrap();
        let fixture: Value =
            serde_json::from_str(include_str!("fixtures/new-error-resume.json")).unwrap();
        let mut fixture = fixture;
        fixture["approvalsReviewer"] = serde_json::json!("auto_review");
        fixture["thread"]["turns"] = serde_json::json!([]);
        let mut child = tokio::process::Command::new("python3").args(["-u", "-c", r#"
import json,sys
fixture=json.loads(sys.argv[1])
for line in sys.stdin:
 r=json.loads(line)
 if r['method']=='config/read':
  result={'config':{'apps':{'example':{'enabled':False,'approvals_reviewer':'user','links':{'account':{'approvals_reviewer':'user'}}}},'synthetic_secret':'fixture-private-config-marker'}}
 else:
  config=r['params']['config']
  assert config['approvals_reviewer']=='auto_review'
  assert config['features.write_stdin_approval'] is True
  assert config['apps']['example']['approvals_reviewer']=='auto_review'
  assert config['apps']['example']['links']['account']['approvals_reviewer']=='auto_review'
  assert config['apps']['example']['enabled'] is False
  result=fixture
 print(json.dumps({'id':r['id'],'result':result}),flush=True)
"#]).arg(fixture.to_string()).stdin(Stdio::piped()).stdout(Stdio::piped()).kill_on_drop(true).spawn().unwrap();
        let cancel = CancellationToken::new();
        let client = AppServerClient::new(
            LogWriter::new(tokio::fs::File::create(log.path()).await.unwrap()),
            None,
            false,
            false,
            crate::env::RepoContext::default(),
            false,
            String::new(),
            cancel.clone(),
        );
        client.enable_native_review();
        let (tx, _rx) = tokio::sync::oneshot::channel();
        let peer = JsonRpcPeer::spawn(
            child.stdin.take().unwrap(),
            child.stdout.take().unwrap(),
            client.clone(),
            ExitSignalSender::new(tx),
            cancel.clone(),
        );
        client.connect(peer);
        let params = ThreadStartParams {
            cwd: Some("/workspace".into()),
            ..Default::default()
        };
        client.thread_start(params.clone()).await.unwrap();
        client
            .thread_resume(super::super::resume_params_from(
                "fixture".into(),
                params.clone(),
            ))
            .await
            .unwrap();
        client
            .thread_fork(super::super::fork_params_from("fixture".into(), params))
            .await
            .unwrap();
        let raw = tokio::fs::read_to_string(log.path()).await.unwrap();
        assert!(raw.contains("auto_review"));
        assert!(!raw.contains("fixture-private-config-marker"));
        assert!(!raw.contains("synthetic_secret"));
        assert!(
            client
                .native_review_private_responses
                .lock()
                .await
                .is_empty()
        );
        cancel.cancel();
        child.kill().await.unwrap();
        child.wait().await.unwrap();
    }
    #[tokio::test]
    async fn native_review_human_fallback_cannot_use_noop_or_auto_approve() {
        let client = AppServerClient::new(
            LogWriter::new(tokio::io::sink()),
            Some(Arc::new(crate::approvals::NoopExecutorApprovalService)),
            true,
            false,
            crate::env::RepoContext::default(),
            false,
            String::new(),
            CancellationToken::new(),
        );
        client.enable_native_review();
        assert!(
            client
                .request_tool_approval("bash", "codex.exec_command", "item")
                .await
                .is_err()
        );
        let (decision, _) =
            client.command_execution_decision(&ApprovalStatus::Denied { reason: None });
        assert_eq!(decision, CommandExecutionApprovalDecision::Decline);
        let (decision, _) = client.file_change_decision(&ApprovalStatus::Denied { reason: None });
        assert_eq!(decision, FileChangeApprovalDecision::Decline);
    }
    #[tokio::test]
    async fn native_review_permission_fallback_requires_human_and_grants_only_the_turn() {
        use std::process::Stdio;
        struct Human(ApprovalStatus);
        #[async_trait]
        impl ExecutorApprovalService for Human {
            fn supports_interactive_approvals(&self) -> bool {
                true
            }
            async fn create_tool_approval(
                &self,
                _tool: &str,
            ) -> Result<String, ExecutorApprovalError> {
                Ok("explicit-human-fixture".into())
            }
            async fn create_question_approval(
                &self,
                _tool: &str,
                _count: usize,
            ) -> Result<String, ExecutorApprovalError> {
                Err(ExecutorApprovalError::ServiceUnavailable)
            }
            async fn wait_tool_approval(
                &self,
                _id: &str,
                _cancel: CancellationToken,
            ) -> Result<ApprovalStatus, ExecutorApprovalError> {
                Ok(self.0.clone())
            }
            async fn wait_question_answer(
                &self,
                _id: &str,
                _cancel: CancellationToken,
            ) -> Result<QuestionStatus, ExecutorApprovalError> {
                Err(ExecutorApprovalError::ServiceUnavailable)
            }
        }
        for status in [
            ApprovalStatus::Approved,
            ApprovalStatus::Denied { reason: None },
            ApprovalStatus::TimedOut,
        ] {
            let mut child = tokio::process::Command::new("python3")
                .args([
                    "-u",
                    "-c",
                    "import sys
for line in sys.stdin: print(line.strip(),file=sys.stderr,flush=True)",
                ])
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .stderr(Stdio::piped())
                .kill_on_drop(true)
                .spawn()
                .unwrap();
            let cancel = CancellationToken::new();
            let client = AppServerClient::new(
                LogWriter::new(tokio::io::sink()),
                Some(Arc::new(Human(status.clone()))),
                false,
                false,
                crate::env::RepoContext::default(),
                false,
                String::new(),
                cancel.clone(),
            );
            client.enable_native_review();
            let (tx, _rx) = tokio::sync::oneshot::channel();
            let peer = JsonRpcPeer::spawn(
                child.stdin.take().unwrap(),
                child.stdout.take().unwrap(),
                client.clone(),
                ExitSignalSender::new(tx),
                cancel.clone(),
            );
            client.connect(peer.clone());
            let request=ServerRequest::try_from(serde_json::from_value::<JSONRPCRequest>(serde_json::json!({
                "id":"permission-human-fixture","method":"item/permissions/requestApproval","params":{
                    "threadId":"root","turnId":"turn","itemId":"permission-item","reason":"fixture",
                    "permissions":{"network":{"enabled":true},"fileSystem":null}
                }})).unwrap()).unwrap();
            client.handle_server_request(&peer, request).await.unwrap();
            use tokio::io::AsyncBufReadExt;
            let mut lines = tokio::io::BufReader::new(child.stderr.take().unwrap()).lines();
            let raw = tokio::time::timeout(Duration::from_secs(3), lines.next_line())
                .await
                .unwrap()
                .unwrap()
                .unwrap();
            let response: Value = serde_json::from_str(&raw).unwrap();
            assert_eq!(response["id"], "permission-human-fixture");
            assert_eq!(response["result"]["scope"], "turn");
            if matches!(status, ApprovalStatus::Approved) {
                assert_eq!(
                    response["result"]["permissions"]["network"]["enabled"],
                    true
                );
            } else {
                assert_eq!(response["result"]["permissions"], serde_json::json!({}));
            }
            cancel.cancel();
            child.kill().await.unwrap();
            child.wait().await.unwrap();
        }
    }
}
