use std::{path::Path, sync::Arc};

use async_trait::async_trait;
use enum_dispatch::enum_dispatch;
use serde::{Deserialize, Serialize};
use ts_rs::TS;

use crate::{
    actions::{
        coding_agent_follow_up::CodingAgentFollowUpRequest,
        coding_agent_initial::CodingAgentInitialRequest, review::ReviewRequest,
        script::ScriptRequest,
    },
    approvals::ExecutorApprovalService,
    env::ExecutionEnv,
    executors::{BaseCodingAgent, ExecutorError, SpawnedChild},
};
pub mod coding_agent_follow_up;
pub mod coding_agent_initial;
pub mod review;
pub mod script;

pub use review::RepoReviewContext;

#[enum_dispatch]
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, TS)]
#[serde(tag = "type")]
pub enum ExecutorActionType {
    CodingAgentInitialRequest,
    CodingAgentFollowUpRequest,
    ScriptRequest,
    ReviewRequest,
}

#[derive(Debug, Clone, Serialize, Deserialize, TS)]
pub struct ExecutorAction {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub routing_decision: Option<Box<crate::routing::RoutingDecision>>,
    pub typ: ExecutorActionType,
    pub next_action: Option<Box<ExecutorAction>>,
}

impl ExecutorAction {
    pub fn new(typ: ExecutorActionType, next_action: Option<Box<ExecutorAction>>) -> Self {
        Self {
            typ,
            next_action,
            routing_decision: None,
        }
    }
    pub fn append_action(mut self, action: ExecutorAction) -> Self {
        if let Some(next) = self.next_action {
            self.next_action = Some(Box::new(next.append_action(action)));
        } else {
            self.next_action = Some(Box::new(action));
        }
        self
    }

    pub fn typ(&self) -> &ExecutorActionType {
        &self.typ
    }

    pub fn next_action(&self) -> Option<&ExecutorAction> {
        self.next_action.as_deref()
    }

    pub fn base_executor(&self) -> Option<BaseCodingAgent> {
        match self.typ() {
            ExecutorActionType::CodingAgentInitialRequest(request) => Some(request.base_executor()),
            ExecutorActionType::CodingAgentFollowUpRequest(request) => {
                Some(request.base_executor())
            }
            ExecutorActionType::ReviewRequest(request) => Some(request.base_executor()),
            ExecutorActionType::ScriptRequest(_) => None,
        }
    }
}

#[async_trait]
#[enum_dispatch(ExecutorActionType)]
pub trait Executable {
    async fn spawn(
        &self,
        current_dir: &Path,
        approvals: Arc<dyn ExecutorApprovalService>,
        env: &ExecutionEnv,
    ) -> Result<SpawnedChild, ExecutorError>;
}

#[async_trait]
impl Executable for ExecutorAction {
    async fn spawn(
        &self,
        current_dir: &Path,
        approvals: Arc<dyn ExecutorApprovalService>,
        env: &ExecutionEnv,
    ) -> Result<SpawnedChild, ExecutorError> {
        let mut env = env.clone();
        if let Some(policy) = crate::routing::config(self).and_then(|c| c.routing.as_ref()) {
            env.insert("VK_ROUTING_POLICY", serde_json::to_string(policy)?);
        }
        if let Some(decision) = &self.routing_decision {
            env.insert("VK_ROUTING_DECISION", serde_json::to_string(decision)?);
        }
        // Keep persisted actions and slash command payloads byte-for-byte intact.
        // Codex has a separate native instruction field, including on resume.
        if self.base_executor() != Some(BaseCodingAgent::Codex)
            && let Some(run) = &env.graphify
        {
            let mut action = self.typ.clone();
            let prompt = match &mut action {
                ExecutorActionType::CodingAgentInitialRequest(r) => &mut r.prompt,
                ExecutorActionType::CodingAgentFollowUpRequest(r) => &mut r.prompt,
                ExecutorActionType::ReviewRequest(r) => &mut r.prompt,
                ExecutorActionType::ScriptRequest(_) => {
                    return self.typ.spawn(current_dir, approvals, &env).await;
                }
            };
            if !prompt.trim_start().starts_with('/')
                && let Some(context) = run.guidance()
            {
                prompt.push_str("\n\n");
                prompt.push_str(&context);
                return action.spawn(current_dir, approvals, &env).await;
            }
        }
        self.typ.spawn(current_dir, approvals, &env).await
    }
}
