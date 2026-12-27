//! Restore Codex choices through existing read APIs before the ordinary follow-up.
use db::models::{
    execution_process::{ExecutionProcess, ExecutionProcessRunReason},
    scratch::{Scratch, ScratchPayload},
    session::Session,
};
use executors::{
    executors::BaseCodingAgent,
    profile::ExecutorConfig,
    routing::{self, RoutingMode},
};
use serde::Deserialize;
use uuid::Uuid;

use super::{ApiResponseEnvelope, McpServer, ToolError};

#[derive(Debug, Deserialize, PartialEq)]
struct Target {
    session_id: Uuid,
    workspace_id: Uuid,
    executor: String,
    predecessor_execution_id: Option<Uuid>,
    state_token: String,
}

async fn target(server: &McpServer, session: &Session) -> Result<Target, ToolError> {
    let path = format!("/api/sessions/{}/provider-admission/target", session.id);
    let t: Target = server
        .send_json(server.client.get(server.url(&path)))
        .await?;
    if t.session_id != session.id
        || t.workspace_id != session.workspace_id
        || t.executor != session.executor.as_deref().unwrap_or_default()
        || t.state_token.is_empty()
    {
        return Err(ToolError::message(
            "Session binding changed before follow-up",
        ));
    }
    Ok(t)
}

async fn draft(server: &McpServer, session: Uuid) -> Result<Option<ExecutorConfig>, ToolError> {
    let path = format!("/api/scratch/DRAFT_FOLLOW_UP/{session}");
    let response = server
        .client
        .get(server.url(&path))
        .send()
        .await
        .map_err(|_| ToolError::message("Could not read the saved draft"))?;
    let status = response.status();
    let result = response
        .json::<ApiResponseEnvelope<Scratch>>()
        .await
        .map_err(|_| ToolError::message("Invalid saved draft response"))?;
    if status == reqwest::StatusCode::BAD_REQUEST
        && !result.success
        && result.message.as_deref() == Some("Scratch not found")
        && result.data.is_none()
    {
        return Ok(None);
    }
    if status.is_success()
        && result.success
        && let Some(Scratch {
            id,
            payload: ScratchPayload::DraftFollowUp(data),
            ..
        }) = result.data
        && id == session
    {
        return Ok(Some(data.executor_config));
    }
    Err(ToolError::message("Could not verify the saved draft"))
}

pub(super) async fn resolve(
    server: &McpServer,
    session: &Session,
    request: ExecutorConfig,
) -> Result<ExecutorConfig, ToolError> {
    let before = target(server, session).await?;
    let mut saved = ExecutorConfig::new(BaseCodingAgent::Codex);
    if let Some(id) = before.predecessor_execution_id {
        let path = format!("/api/execution-processes/{id}");
        let process: ExecutionProcess = server
            .send_json(server.client.get(server.url(&path)))
            .await?;
        if process.id != id
            || process.session_id != session.id
            || process.dropped
            || process.run_reason != ExecutionProcessRunReason::CodingAgent
        {
            return Err(ToolError::message(
                "Previous execution does not match this session",
            ));
        }
        saved = process
            .executor_action()
            .ok()
            .and_then(routing::config)
            .cloned()
            .ok_or_else(|| ToolError::message("Previous selection unavailable"))?;
    }
    if let Some(mut draft) = draft(server, session.id).await? {
        if draft.routing.is_none() {
            draft.routing = saved.routing;
        }
        saved = draft;
    }
    // Treat a concurrent draft edit or turn as a conflict, never a default.
    if target(server, session).await? != before {
        return Err(ToolError::message(
            "Session changed while reading the selection",
        ));
    }
    select(saved, request)
}

fn select(mut saved: ExecutorConfig, request: ExecutorConfig) -> Result<ExecutorConfig, ToolError> {
    if saved.executor != BaseCodingAgent::Codex || request.executor != saved.executor {
        return Err(ToolError::message("Codex session selection changed"));
    }
    // Retain the saved variant, permissions and restrictions. An automatic
    // recommendation must never replace a model explicitly requested via MCP.
    if let Some(policy) = saved.routing.as_mut() {
        policy.mode = RoutingMode::Shadow;
    }
    if request.model_id.is_some() && request.model_id != saved.model_id {
        saved.model_id = request.model_id;
        saved.reasoning_id = None;
    }
    if request.reasoning_id.is_some() {
        saved.reasoning_id = request.reasoning_id;
    }
    Ok(saved)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn native_followup_preserves_selection_and_resets_effort_on_model_change() {
        let empty = ExecutorConfig::new(BaseCodingAgent::Codex);
        assert_eq!(select(empty.clone(), empty.clone()).unwrap(), empty);
        let mut saved = empty.clone();
        saved.variant = Some("REVIEW".into());
        saved.model_id = Some("previous".into());
        saved.reasoning_id = Some("high".into());
        assert_eq!(select(saved.clone(), empty.clone()).unwrap(), saved);
        let mut request = empty;
        request.reasoning_id = Some("low".into());
        let effort_only = select(saved.clone(), request.clone()).unwrap();
        assert_eq!(effort_only.model_id, saved.model_id);
        assert_eq!(effort_only.reasoning_id, request.reasoning_id);
        request.model_id = Some("changed".into());
        let both = select(saved.clone(), request.clone()).unwrap();
        assert_eq!(both.model_id, request.model_id);
        assert_eq!(both.reasoning_id, request.reasoning_id);
        request.reasoning_id = None;
        let model_only = select(saved.clone(), request).unwrap();
        assert_eq!(model_only.variant, saved.variant);
        assert_eq!(model_only.reasoning_id, None);
    }
}
