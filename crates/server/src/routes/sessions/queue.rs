use axum::{
    Extension, Json, Router,
    extract::{DefaultBodyLimit, State},
    middleware::from_fn_with_state,
    response::Json as ResponseJson,
    routing::get,
};
use db::models::{
    execution_process::ExecutionProcess, scratch::DraftFollowUpData, session::Session,
};
use deployment::Deployment;
use executors::{executors::BaseCodingAgent, profile::ExecutorConfig};
use serde::Deserialize;
use services::services::{container::ContainerService, queued_message::QueueStatus};
use ts_rs::TS;
use utils::response::ApiResponse;

use crate::{DeploymentImpl, error::ApiError, middleware::load_session_middleware};

const PROMPT_JSON_BODY_LIMIT_BYTES: usize = 100 * 1024 * 1024;

/// Request body for queueing a follow-up message
#[derive(Debug, serde::Serialize, Deserialize, TS)]
pub(crate) struct QueueMessageRequest {
    pub message: String,
    pub executor_config: ExecutorConfig,
}

/// Steer an active Codex turn, or queue the message for agents without steering.
async fn queue_message(
    headers: axum::http::HeaderMap,
    Extension(session): Extension<Session>,
    State(deployment): State<DeploymentImpl>,
    Json(payload): Json<QueueMessageRequest>,
) -> Result<ResponseJson<ApiResponse<QueueStatus>>, ApiError> {
    let existing = if services::services::workspace_archive::runtime::configured()
        .map_err(|e| ApiError::Conflict(e.to_string()))?
        .is_some()
        && let Some(key) = headers
            .get("Idempotency-Key")
            .and_then(|v| v.to_str().ok())
            .and_then(|v| uuid::Uuid::parse_str(v).ok())
    {
        sqlx::query_scalar::<_, bool>(
            "SELECT EXISTS(SELECT 1 FROM workspace_archive_inputs WHERE request_id=?)",
        )
        .bind(key)
        .fetch_one(&deployment.db().pool)
        .await?
    } else {
        false
    };
    if existing
        || services::services::workspace_archive::runtime::requires_revival(
            &deployment.db().pool,
            session.workspace_id,
        )
        .await
        .map_err(|e| ApiError::Conflict(e.to_string()))?
    {
        let response = super::follow_up(
            headers,
            Extension(session),
            State(deployment),
            Json(super::CreateFollowUpAttempt {
                prompt: payload.message,
                executor_config: payload.executor_config,
                retry_process_id: None,
                force_when_dirty: None,
                perform_git_reset: None,
            }),
        )
        .await?;
        return Ok(ResponseJson(ApiResponse::success(
            response.0.into_error_data().unwrap_or(QueueStatus::Empty),
        )));
    }
    let pool = deployment.db().pool.clone();
    let received = services::services::queued_message::QueuedMessageService::receive(
        &pool,
        session.id,
        serde_json::json!({"kind": "steering", "payload": &payload}),
    )
    .await?;
    let result = services::services::admission::run(services::services::admission::owner(
        session.workspace_id,
        queue_message_admitted(Extension(session), State(deployment), Json(payload)),
    ))
    .await;
    if result.is_ok() {
        services::services::queued_message::QueuedMessageService::acknowledge(&pool, received)
            .await?;
    }
    result
}

pub(crate) async fn queue_message_admitted<D: Deployment>(
    Extension(session): Extension<Session>,
    State(deployment): State<D>,
    Json(payload): Json<QueueMessageRequest>,
) -> Result<ResponseJson<ApiResponse<QueueStatus>>, ApiError> {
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
        return Err(ApiError::Conflict(
            "Check existing queued input before sending a new message.".into(),
        ));
    }
    services::services::original_worker::record_input(&deployment.db().pool, session.id, false)
        .await
        .map_err(|e| ApiError::Conflict(e.to_string()))?;
    // Steering is an amendment even when the text resembles a native resume.
    services::services::original_worker::ordinary_input(session.id, "active_turn_steering")
        .await
        .map_err(|e| ApiError::Conflict(e.to_string()))?;
    let scheduled = if let Ok(Some(controller)) = executors::capacity::controller::configured() {
        controller
            .lock()
            .await
            .state
            .goals
            .get(&session.id)
            .is_some_and(|g| g.grant.is_some())
    } else {
        false
    };
    if scheduled {
        // The active-turn send UI uses this route. A manual message must take
        // over from scheduled work, rather than steer inside its restricted lease.
        let response = super::follow_up_admitted(
            Extension(session),
            State(deployment),
            Json(super::CreateFollowUpAttempt {
                prompt: payload.message,
                executor_config: payload.executor_config,
                retry_process_id: None,
                force_when_dirty: None,
                perform_git_reset: None,
            }),
        )
        .await?
        .0;
        return if response.is_success() {
            Ok(ResponseJson(ApiResponse::success(QueueStatus::Empty)))
        } else {
            let queued = response.into_error_data().ok_or_else(|| {
                ApiError::Conflict("Manual takeover could not be started or queued".into())
            })?;
            Ok(ResponseJson(ApiResponse::success(queued)))
        };
    }
    if !ExecutionProcess::has_running_queue_consumer_for_session(&deployment.db().pool, session.id)
        .await?
    {
        if !services::services::admission::automatic_git_sync() {
            deployment
                .queued_message_service()
                .cancel_queued(session.id);
        }
        return Err(ApiError::Conflict(
            "Cannot queue a follow-up because this session is not currently running".to_string(),
        ));
    }

    let may_fall_back_to_queue =
        should_queue_when_steer_is_unavailable(&payload.executor_config.executor);
    let data = DraftFollowUpData {
        message: payload.message,
        executor_config: payload.executor_config,
    };

    if deployment
        .container()
        .try_steer_active_turn(&session, &data)
        .await?
    {
        deployment
            .track_if_analytics_allowed(
                "active_turn_steered",
                serde_json::json!({
                    "session_id": session.id.to_string(),
                    "workspace_id": session.workspace_id.to_string(),
                }),
            )
            .await;

        return Ok(ResponseJson(ApiResponse::success(QueueStatus::Empty)));
    }

    if !may_fall_back_to_queue {
        return Err(ApiError::Conflict(
            "The active Codex turn is not ready to accept a correction. Retry while the agent is working."
                .to_string(),
        ));
    }

    let queued = deployment
        .queued_message_service()
        .queue_message(session.id, data);
    if services::services::admission::automatic_git_sync() {
        deployment
            .queued_message_service()
            .persist(&deployment.db().pool, session.id)
            .await?;
    }

    deployment
        .track_if_analytics_allowed(
            "follow_up_queued",
            serde_json::json!({
                "session_id": session.id.to_string(),
                "workspace_id": session.workspace_id.to_string(),
            }),
        )
        .await;

    Ok(ResponseJson(ApiResponse::success(QueueStatus::Queued {
        message: queued,
    })))
}

fn should_queue_when_steer_is_unavailable(executor: &BaseCodingAgent) -> bool {
    executor != &BaseCodingAgent::Codex
}

/// Cancel a queued follow-up message
async fn cancel_queued_message(
    Extension(session): Extension<Session>,
    State(deployment): State<DeploymentImpl>,
) -> Result<ResponseJson<ApiResponse<QueueStatus>>, ApiError> {
    services::services::admission::run(services::services::admission::owner(
        session.workspace_id,
        cancel_queued_message_admitted(Extension(session), State(deployment)),
    ))
    .await
}

async fn cancel_queued_message_admitted(
    Extension(session): Extension<Session>,
    State(deployment): State<DeploymentImpl>,
) -> Result<ResponseJson<ApiResponse<QueueStatus>>, ApiError> {
    if services::services::workspace_archive::runtime::configured()
        .map_err(|e| ApiError::Conflict(e.to_string()))?
        .is_some()
    {
        services::services::workspace_archive::cancel(&deployment.db().pool, session.id)
            .await
            .map_err(|e| ApiError::Conflict(e.to_string()))?;
    }
    deployment
        .queued_message_service()
        .cancel_durable(&deployment.db().pool, session.id)
        .await?;

    deployment
        .track_if_analytics_allowed(
            "follow_up_queue_cancelled",
            serde_json::json!({
                "session_id": session.id.to_string(),
                "workspace_id": session.workspace_id.to_string(),
            }),
        )
        .await;

    Ok(ResponseJson(ApiResponse::success(QueueStatus::Empty)))
}

/// Get the current queue status for a session's workspace
async fn get_queue_status(
    Extension(session): Extension<Session>,
    State(deployment): State<DeploymentImpl>,
) -> Result<ResponseJson<ApiResponse<QueueStatus>>, ApiError> {
    if services::services::workspace_archive::runtime::configured()
        .map_err(|e| ApiError::Conflict(e.to_string()))?
        .is_some()
        && let Some(revival) =
            services::services::workspace_archive::status(&deployment.db().pool, session.id).await?
    {
        return Ok(ResponseJson(ApiResponse::success(QueueStatus::Restoring {
            revival,
        })));
    }
    let status = deployment.queued_message_service().get_status(session.id);
    let queue = deployment.queued_message_service();
    let mut status = status;
    if let QueueStatus::Queued { message } = &mut status {
        message.detail = if message.workspace_launch {
            services::services::workspace_launch::status(&deployment.db().pool, session.id)
                .await?
                .map(|s| s.detail)
        } else if queue.held(session.id) {
            Some(
                "Delivery requires review. Check execution history before cancelling or resending."
                    .into(),
            )
        } else if message.wait_for_capacity {
            Some(
                "Waiting for execution capacity. Vibe will start this message automatically."
                    .into(),
            )
        } else {
            None
        };
    }
    Ok(ResponseJson(ApiResponse::success(status)))
}

pub(super) fn router(deployment: &DeploymentImpl) -> Router<DeploymentImpl> {
    Router::new()
        .route(
            "/",
            get(get_queue_status)
                .post(queue_message)
                .delete(cancel_queued_message)
                .layer(DefaultBodyLimit::max(PROMPT_JSON_BODY_LIMIT_BYTES)),
        )
        .layer(from_fn_with_state(
            deployment.clone(),
            load_session_middleware,
        ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unavailable_codex_steer_never_falls_back_to_queue() {
        assert!(!should_queue_when_steer_is_unavailable(
            &BaseCodingAgent::Codex
        ));
    }

    #[test]
    fn non_codex_follow_up_keeps_queue_fallback() {
        assert!(should_queue_when_steer_is_unavailable(
            &BaseCodingAgent::ClaudeCode
        ));
    }
}
