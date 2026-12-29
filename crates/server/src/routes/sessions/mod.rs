pub mod queue;
pub mod review;
pub mod steering;

use axum::{
    Extension, Json, Router,
    extract::{DefaultBodyLimit, Query, State},
    middleware::from_fn_with_state,
    response::Json as ResponseJson,
    routing::{get, post},
};
use db::models::{
    coding_agent_turn::CodingAgentTurn,
    execution_process::{ExecutionProcess, ExecutionProcessRunReason},
    requests::UpdateSession,
    scratch::{DraftFollowUpData, Scratch, ScratchType},
    session::{CreateSession, Session, SessionError},
    workspace::{Workspace, WorkspaceError},
    workspace_repo::WorkspaceRepo,
};
use deployment::Deployment;
use executors::{
    actions::{
        ExecutorAction, ExecutorActionType, coding_agent_follow_up::CodingAgentFollowUpRequest,
    },
    profile::ExecutorConfig,
};
use serde::Deserialize;
use services::services::{
    container::ContainerService,
    events::{execution_process_patch, workspace_patch},
    queued_message::QueueStatus,
};
use ts_rs::TS;
use utils::response::ApiResponse;
use uuid::Uuid;

use crate::{
    DeploymentImpl, error::ApiError, middleware::load_session_middleware,
    routes::workspaces::execution::RunScriptError,
};

const PROMPT_JSON_BODY_LIMIT_BYTES: usize = 100 * 1024 * 1024;

#[derive(Debug, Deserialize)]
pub struct SessionQuery {
    pub workspace_id: Uuid,
}

#[derive(Debug, Deserialize, TS)]
pub struct CreateSessionRequest {
    pub workspace_id: Uuid,
    pub executor: Option<String>,
    pub name: Option<String>,
}

pub async fn get_sessions(
    State(deployment): State<DeploymentImpl>,
    Query(query): Query<SessionQuery>,
) -> Result<ResponseJson<ApiResponse<Vec<Session>>>, ApiError> {
    let pool = &deployment.db().pool;
    let sessions = Session::find_by_workspace_id(pool, query.workspace_id).await?;
    Ok(ResponseJson(ApiResponse::success(sessions)))
}

pub async fn get_session(
    Extension(session): Extension<Session>,
) -> Result<ResponseJson<ApiResponse<Session>>, ApiError> {
    Ok(ResponseJson(ApiResponse::success(session)))
}

pub async fn create_session(
    State(deployment): State<DeploymentImpl>,
    Json(payload): Json<CreateSessionRequest>,
) -> Result<ResponseJson<ApiResponse<Session>>, ApiError> {
    let pool = &deployment.db().pool;

    // Verify workspace exists
    let _workspace = Workspace::find_by_id(pool, payload.workspace_id)
        .await?
        .ok_or(ApiError::Workspace(WorkspaceError::ValidationError(
            "Workspace not found".to_string(),
        )))?;

    let session = Session::create(
        pool,
        &CreateSession {
            executor: payload.executor,
            name: payload.name,
        },
        Uuid::new_v4(),
        payload.workspace_id,
    )
    .await?;

    Ok(ResponseJson(ApiResponse::success(session)))
}

pub async fn update_session(
    Extension(session): Extension<Session>,
    State(deployment): State<DeploymentImpl>,
    Json(request): Json<UpdateSession>,
) -> Result<ResponseJson<ApiResponse<Session>>, ApiError> {
    let pool = &deployment.db().pool;

    Session::update(pool, session.id, request.name.as_deref()).await?;

    let updated = Session::find_by_id(pool, session.id)
        .await?
        .ok_or(ApiError::Session(SessionError::NotFound))?;

    Ok(ResponseJson(ApiResponse::success(updated)))
}

#[derive(Debug, serde::Serialize, Deserialize, TS)]
pub struct CreateFollowUpAttempt {
    pub prompt: String,
    pub executor_config: ExecutorConfig,
    pub retry_process_id: Option<Uuid>,
    pub force_when_dirty: Option<bool>,
    pub perform_git_reset: Option<bool>,
}

#[derive(Debug, Deserialize, TS)]
pub struct ResetProcessRequest {
    pub process_id: Uuid,
    pub force_when_dirty: Option<bool>,
    pub perform_git_reset: Option<bool>,
}

pub async fn follow_up(
    headers: axum::http::HeaderMap,
    Extension(session): Extension<Session>,
    State(deployment): State<DeploymentImpl>,
    Json(payload): Json<CreateFollowUpAttempt>,
) -> Result<ResponseJson<ApiResponse<ExecutionProcess, QueueStatus>>, ApiError> {
    use services::services::workspace_archive as archive;
    let request = headers
        .get("Idempotency-Key")
        .map(|value| {
            value
                .to_str()
                .ok()
                .and_then(|v| Uuid::parse_str(v).ok())
                .ok_or_else(|| ApiError::BadRequest("A UUID Idempotency-Key is required".into()))
        })
        .transpose()?;
    let configured = archive::runtime::configured()
        .map_err(|e| ApiError::Conflict(e.to_string()))?
        .is_some();
    let existing = if configured && let Some(request) = request {
        sqlx::query_scalar::<_, bool>(
            "SELECT EXISTS(SELECT 1 FROM workspace_archive_inputs WHERE request_id=?)",
        )
        .bind(request)
        .fetch_one(&deployment.db().pool)
        .await?
    } else {
        false
    };
    if existing
        || archive::runtime::requires_revival(&deployment.db().pool, session.workspace_id)
            .await
            .map_err(|e| ApiError::Conflict(e.to_string()))?
    {
        let request = request.unwrap_or_else(Uuid::new_v4);
        let exact =
            serde_json::to_value(&payload).map_err(|e| ApiError::BadRequest(e.to_string()))?;
        let revival = archive::retain(
            &deployment.db().pool,
            session.workspace_id,
            session.id,
            request,
            &exact,
        )
        .await
        .map_err(|e| ApiError::Conflict(e.to_string()))?;
        if revival.state == "dispatched" {
            let execution: Uuid = sqlx::query_scalar(
                "SELECT execution_id FROM workspace_archive_inputs WHERE request_id=?",
            )
            .bind(request)
            .fetch_one(&deployment.db().pool)
            .await?;
            let process = ExecutionProcess::find_by_id(&deployment.db().pool, execution)
                .await?
                .ok_or_else(|| {
                    ApiError::Conflict("The retained execution receipt needs reconciliation".into())
                })?;
            return Ok(ResponseJson(ApiResponse::success(process)));
        }
        if revival.state == "cancelled" {
            return Err(ApiError::Conflict(
                "This saved message was cancelled".into(),
            ));
        }
        return Ok(ResponseJson(ApiResponse::error_with_data(
            QueueStatus::Restoring { revival },
        )));
    }
    // A held send must not take foreground priority from another worker,
    // reset Git, or clear a draft. Admission checks the final routed action again.
    let mode = if payload.executor_config.executor == executors::executors::BaseCodingAgent::Codex
        && payload.prompt.starts_with("/goal-stage ")
        && payload.retry_process_id.is_none()
    {
        "stage"
    } else if payload.retry_process_id.is_some()
        || payload
            .prompt
            .trim_start()
            .to_ascii_lowercase()
            .starts_with("/goal")
        || services::services::original_worker::in_dispatch()
        || services::services::provider_admission::in_dispatch()
    {
        "automatic"
    } else {
        "ordinary"
    };
    services::services::agent_budget::check(&deployment.db().pool, session.id, mode, None)
        .await
        .map_err(|e| ApiError::Conflict(e.to_string()))?;
    let _archive_custody = archive::runtime::readable(&deployment.db().pool, session.workspace_id)
        .await
        .map_err(|e| ApiError::Conflict(e.to_string()))?;
    services::services::provider_admission::before_start(
        deployment.container(),
        session.workspace_id,
        session.id,
    )
    .await?;
    let pool = deployment.db().pool.clone();
    let received = services::services::queued_message::QueuedMessageService::receive(
        &pool,
        session.id,
        serde_json::json!({"kind": "follow_up", "payload": &payload}),
    )
    .await?;
    let result = services::services::admission::run(services::services::admission::owner(
        session.workspace_id,
        follow_up_admitted(Extension(session), State(deployment), Json(payload)),
    ))
    .await;
    if result.is_ok() {
        services::services::queued_message::QueuedMessageService::acknowledge(&pool, received)
            .await?;
    }
    result
}

pub(crate) async fn follow_up_admitted<D: Deployment>(
    Extension(session): Extension<Session>,
    State(deployment): State<D>,
    Json(payload): Json<CreateFollowUpAttempt>,
) -> Result<ResponseJson<ApiResponse<ExecutionProcess, QueueStatus>>, ApiError> {
    services::services::provider_admission::before_start(
        deployment.container(),
        session.workspace_id,
        session.id,
    )
    .await?;
    let queue = deployment.queued_message_service();
    if queue.held(session.id)
        || queue
            .get_queued(session.id)
            .is_some_and(|q| q.durable_capacity)
    {
        return Err(ApiError::Conflict("This session has retained input. Check the queue and cancel it before manually submitting a replacement.".into()));
    }
    services::services::original_worker::record_input(
        &deployment.db().pool,
        session.id,
        payload.prompt.trim() == "/goal resume"
            && payload.retry_process_id.is_none()
            && payload.perform_git_reset != Some(true),
    )
    .await
    .map_err(|e| ApiError::Conflict(e.to_string()))?;
    services::services::original_worker::ordinary_input(session.id, &payload.prompt)
        .await
        .map_err(|e| ApiError::Conflict(e.to_string()))?;
    let pool = &deployment.db().pool;

    // Load workspace from session
    let workspace = Workspace::find_by_id(pool, session.workspace_id)
        .await?
        .ok_or(ApiError::Workspace(WorkspaceError::ValidationError(
            "Workspace not found".to_string(),
        )))?;

    tracing::info!("{:?}", workspace);

    deployment
        .container()
        .ensure_container_exists(&workspace)
        .await?;

    let executor_profile_id = payload.executor_config.profile_id();

    // Validate executor matches session if session has prior executions
    let expected_executor: Option<String> =
        ExecutionProcess::latest_executor_profile_for_session(pool, session.id)
            .await?
            .map(|profile| profile.executor.to_string())
            .or_else(|| session.executor.clone());

    if let Some(expected) = expected_executor {
        let actual = executor_profile_id.executor.to_string();
        if expected != actual {
            return Err(ApiError::Session(SessionError::ExecutorMismatch {
                expected,
                actual,
            }));
        }
    }

    if session.executor.is_none() {
        Session::update_executor(pool, session.id, &executor_profile_id.executor.to_string())
            .await?;
    }

    if payload.retry_process_id.is_some()
        && payload
            .executor_config
            .routing
            .as_ref()
            .is_some_and(|p| p.mode == executors::routing::RoutingMode::Auto)
    {
        return Err(ApiError::Conflict("Automatic routing uses a new follow-up without Git reset; select manual mode to retry/reset".into()));
    }
    // Give an explicit owner message priority before acquiring an executor slot
    // or resetting files. This can stop an active scheduled run of this session.
    if services::services::original_worker::in_dispatch() {
        executors::capacity::controller::before_bounded_worker_launch().await?;
    } else {
        executors::capacity::controller::before_launch(session.id, false).await?;
    }

    if let Some(proc_id) = payload.retry_process_id {
        let force_when_dirty = payload.force_when_dirty.unwrap_or(false);
        let perform_git_reset = payload.perform_git_reset.unwrap_or(true);
        deployment
            .container()
            .reset_session_to_process(session.id, proc_id, perform_git_reset, force_when_dirty)
            .await?;
    }

    let latest_session_info = CodingAgentTurn::find_latest_session_info(pool, session.id).await?;
    let interrupted_context =
        CodingAgentTurn::find_interrupted_context_since_latest_success(pool, session.id).await?;

    // Native control commands must reach the executor parser unchanged. Adding
    // recovery prose before /goal resume turns it into an ordinary user turn.
    // The native thread already retains its objective/history; ordinary prompts
    // still receive all recovered instructions below.
    let native_command = payload.executor_config.executor
        == executors::executors::BaseCodingAgent::Codex
        && (payload.prompt.starts_with("/goal-stage ")
            || executors::executors::codex::slash_commands::CodexSlashCommand::parse(
                &payload.prompt,
            )
            .is_some());
    let prompt = if native_command {
        payload.prompt.clone()
    } else {
        CodingAgentTurn::prompt_with_interrupted_context(
            payload.prompt.clone(),
            &interrupted_context,
        )
    };

    let repos = WorkspaceRepo::find_repos_for_workspace(pool, workspace.id).await?;
    let cleanup_action = deployment.container().cleanup_actions_for_repos(&repos);

    let working_dir = session
        .agent_working_dir
        .as_ref()
        .filter(|dir| !dir.is_empty())
        .cloned();

    let action_type = if let Some(info) = latest_session_info {
        let is_reset = payload.retry_process_id.is_some();
        ExecutorActionType::CodingAgentFollowUpRequest(CodingAgentFollowUpRequest {
            capacity: None,
            prompt: prompt.clone(),
            session_id: info.session_id,
            reset_to_message_id: if is_reset { info.message_id } else { None },
            executor_config: payload.executor_config.clone(),
            working_dir: working_dir.clone(),
        })
    } else {
        ExecutorActionType::CodingAgentInitialRequest(
            executors::actions::coding_agent_initial::CodingAgentInitialRequest {
                prompt: prompt.clone(),
                executor_config: payload.executor_config.clone(),
                working_dir,
            },
        )
    };

    let action = ExecutorAction::new(action_type, cleanup_action.map(Box::new));

    let execution_process = match deployment
        .container()
        .start_execution(
            &workspace,
            &session,
            &action,
            &ExecutionProcessRunReason::CodingAgent,
        )
        .await
    {
        Ok(execution_process) => execution_process,
        Err(error) if error.is_execution_limit_reached() => {
            if services::services::workspace_archive::in_dispatch()
                || services::services::original_worker::in_dispatch()
            {
                return Err(ApiError::Conflict(
                    "Bounded continuation cannot be queued after failed admission".into(),
                ));
            }
            let queued = deployment
                .queued_message_service()
                .enqueue_capacity(
                    pool,
                    session.id,
                    DraftFollowUpData {
                        message: prompt,
                        executor_config: payload.executor_config.clone(),
                    },
                    match action.typ() {
                        ExecutorActionType::CodingAgentFollowUpRequest(request) => {
                            request.reset_to_message_id.clone()
                        }
                        _ => None,
                    },
                )
                .await?;

            deployment
                .track_if_analytics_allowed(
                    "follow_up_queued_for_capacity",
                    serde_json::json!({
                        "session_id": session.id.to_string(),
                        "workspace_id": session.workspace_id.to_string(),
                    }),
                )
                .await;

            return Ok(ResponseJson(ApiResponse::error_with_data(
                QueueStatus::Queued { message: queued },
            )));
        }
        Err(error) => return Err(error.into()),
    };

    // Push immediate live updates for the session/workspace streams.
    // The DB hook path can lag or miss the very first process add on some
    // follow-up sends, which leaves the open workspace looking idle until a
    // later refresh. Emit the source-of-truth process/workspace updates here
    // right after spawn so the existing websocket subscribers update at once.
    deployment
        .events()
        .msg_store()
        .push_patch(execution_process_patch::add(&execution_process));
    if let Some(workspace_with_status) =
        Workspace::find_by_id_with_status(pool, workspace.id).await?
    {
        deployment
            .events()
            .msg_store()
            .push_patch(workspace_patch::replace(&workspace_with_status));
    }

    // Clear the draft follow-up scratch on successful spawn
    // This ensures the scratch is wiped even if the user navigates away quickly
    if let Err(e) = Scratch::delete(pool, session.id, &ScratchType::DraftFollowUp).await {
        // Log but don't fail the request - scratch deletion is best-effort
        tracing::debug!(
            "Failed to delete draft follow-up scratch for session {}: {}",
            session.id,
            e
        );
    }

    Ok(ResponseJson(ApiResponse::success(execution_process)))
}

pub async fn reset_process(
    Extension(session): Extension<Session>,
    State(deployment): State<DeploymentImpl>,
    Json(payload): Json<ResetProcessRequest>,
) -> Result<ResponseJson<ApiResponse<()>>, ApiError> {
    services::services::admission::locked(reset_process_admitted(
        Extension(session),
        State(deployment),
        Json(payload),
    ))
    .await
}

async fn reset_process_admitted(
    Extension(session): Extension<Session>,
    State(deployment): State<DeploymentImpl>,
    Json(payload): Json<ResetProcessRequest>,
) -> Result<ResponseJson<ApiResponse<()>>, ApiError> {
    services::services::provider_admission::before_start(
        deployment.container(),
        session.workspace_id,
        session.id,
    )
    .await?;
    let force_when_dirty = payload.force_when_dirty.unwrap_or(false);
    let perform_git_reset = payload.perform_git_reset.unwrap_or(true);

    deployment
        .container()
        .reset_session_to_process(
            session.id,
            payload.process_id,
            perform_git_reset,
            force_when_dirty,
        )
        .await?;

    Ok(ResponseJson(ApiResponse::success(())))
}

pub async fn run_setup_script(
    Extension(session): Extension<Session>,
    State(deployment): State<DeploymentImpl>,
) -> Result<ResponseJson<ApiResponse<ExecutionProcess, RunScriptError>>, ApiError> {
    let pool = &deployment.db().pool;

    let workspace = Workspace::find_by_id(pool, session.workspace_id)
        .await?
        .ok_or(ApiError::Workspace(WorkspaceError::ValidationError(
            "Workspace not found".to_string(),
        )))?;

    if ExecutionProcess::has_running_non_dev_server_processes_for_workspace(pool, workspace.id)
        .await?
    {
        return Ok(ResponseJson(ApiResponse::error_with_data(
            RunScriptError::ProcessAlreadyRunning,
        )));
    }

    deployment
        .container()
        .ensure_container_exists(&workspace)
        .await?;

    let repos = WorkspaceRepo::find_repos_for_workspace(pool, workspace.id).await?;
    let executor_action = match deployment.container().setup_actions_for_repos(&repos) {
        Some(action) => action,
        None => {
            return Ok(ResponseJson(ApiResponse::error_with_data(
                RunScriptError::NoScriptConfigured,
            )));
        }
    };

    let execution_process = deployment
        .container()
        .start_execution(
            &workspace,
            &session,
            &executor_action,
            &ExecutionProcessRunReason::SetupScript,
        )
        .await?;

    deployment
        .track_if_analytics_allowed(
            "setup_script_executed",
            serde_json::json!({
                "workspace_id": workspace.id.to_string(),
            }),
        )
        .await;

    Ok(ResponseJson(ApiResponse::success(execution_process)))
}

pub fn router(deployment: &DeploymentImpl) -> Router<DeploymentImpl> {
    let session_id_router = Router::new()
        .route("/", get(get_session).put(update_session))
        .route(
            "/follow-up",
            post(follow_up).layer(DefaultBodyLimit::max(PROMPT_JSON_BODY_LIMIT_BYTES)),
        )
        .route("/reset", post(reset_process))
        .route("/setup", post(run_setup_script))
        .route("/review", post(review::start_review))
        .layer(from_fn_with_state(
            deployment.clone(),
            load_session_middleware,
        ));

    let sessions_router = Router::new()
        .route("/", get(get_sessions).post(create_session))
        .nest("/{session_id}", session_id_router)
        .nest("/{session_id}/steer", steering::router(deployment))
        .nest("/{session_id}/queue", queue::router(deployment));

    Router::new().nest("/sessions", sessions_router)
}
