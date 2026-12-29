//! Durable first turns. The user queue owns both the input and FIFO order.
//! A receipt identifies the dispatch boundary independently of HTTP lifetimes.
use chrono::Utc;
use db::models::{
    execution_process::{ExecutionProcess, ExecutionProcessRunReason},
    issue_workflow::{CLAIM_LAUNCH_SQL, IssueWorkflow},
    scratch::DraftFollowUpData,
    session::Session,
    workspace::Workspace,
};
use executors::{
    actions::ExecutorActionType,
    executors::{BaseCodingAgent, ExecutorError},
    profile::ExecutorConfig,
};
use serde::Serialize;
use sqlx::{Error, SqlitePool};
use uuid::Uuid;

use super::{
    container::{ContainerError, ContainerService},
    queued_message::{QueuedMessage, QueuedMessageService},
};

#[derive(Debug, Serialize, sqlx::FromRow)]
pub struct LaunchStatus {
    pub state: String,
    pub detail: String,
    pub attempts: i64,
    pub last_blocker: Option<String>,
    pub execution_id: Option<Uuid>,
    pub updated_at: String,
}

pub async fn status(pool: &SqlitePool, session: Uuid) -> Result<Option<LaunchStatus>, Error> {
    let mut result: Option<LaunchStatus> = sqlx::query_as(
        "SELECT state,detail,attempts,last_blocker,execution_id,updated_at
         FROM workspace_launch_receipts WHERE session_id=?",
    )
    .bind(session)
    .fetch_optional(pool)
    .await?;
    if let Some(receipt) = &mut result
        && receipt.state == "setup"
    {
        let setup: Option<String> = sqlx::query_scalar(
            "SELECT status FROM execution_processes WHERE id=? AND session_id=?",
        )
        .bind(receipt.execution_id)
        .bind(session)
        .fetch_optional(pool)
        .await?;
        match setup.as_deref() {
            Some("running") => (),
            Some("failed" | "killed") => {
                receipt.state = "failed".into();
                receipt.detail="Repository setup failed or stopped. Check the setup log before cancelling the launch.".into();
            }
            _ => {
                receipt.state = "review".into();
                receipt.detail="Setup ended without a confirmed handoff. Check session history. Do not resubmit.".into();
            }
        }
    }
    Ok(result)
}

pub async fn resumable(pool: &SqlitePool, session: Uuid) -> Result<bool, Error> {
    sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM workspace_launch_receipts WHERE session_id=? AND state IN ('pending','capacity','retrying'))")
        .bind(session).fetch_one(pool).await
}

/// Reserve a native request before workspace creation. On conflict return the
/// original fingerprint and workspace ID, including for a lost HTTP response.
pub async fn reserve_native(
    pool: &SqlitePool,
    key: Uuid,
    fingerprint: &str,
    workspace: Uuid,
) -> Result<Option<(String, Uuid)>, Error> {
    let inserted = sqlx::query(
        "INSERT INTO native_workspace_start_requests(request_id,request_hash,workspace_id)
         VALUES(?,?,?) ON CONFLICT(request_id) DO NOTHING",
    )
    .bind(key)
    .bind(fingerprint)
    .bind(workspace)
    .execute(pool)
    .await?;
    if inserted.rows_affected() == 1 {
        return Ok(None);
    }
    sqlx::query_as(
        "SELECT request_hash,workspace_id FROM native_workspace_start_requests WHERE request_id=?",
    )
    .bind(key)
    .fetch_one(pool)
    .await
    .map(Some)
}

/// Called under the workspace admission lock. No queue row can outlive a
/// rolled-back issue claim. Older writers see dispatching and must hold it.
pub async fn accept(
    pool: &SqlitePool,
    queue: &QueuedMessageService,
    session: &Session,
    data: DraftFollowUpData,
    workflow: Option<&IssueWorkflow>,
) -> Result<bool, Error> {
    if queue.has_queued(session.id) {
        return Ok(false);
    }
    let queued = QueuedMessage {
        session_id: session.id,
        data: data.clone(),
        messages: vec![data],
        queued_at: Utc::now(),
        wait_for_capacity: true,
        workspace_launch: true,
        durable_capacity: true,
        detail: None,
        capacity_predecessor: None,
        reset_to_message_id: None,
    };
    let encoded = serde_json::to_string(&queued)
        .map_err(|_| Error::Protocol("Invalid launch input".into()))?;
    let mut tx = pool.begin().await?;
    if let Some(row) = workflow
        && (row.session_id != Some(session.id)
            || row.workspace_id != Some(session.workspace_id)
            || sqlx::query(CLAIM_LAUNCH_SQL)
                .bind(row.request_id)
                .bind(&row.request_hash)
                .execute(&mut *tx)
                .await?
                .rows_affected()
                != 1)
    {
        return Ok(false);
    }
    let selection: String = sqlx::query_scalar(include_str!("workspace_launch_context.sql"))
        .bind(session.id)
        .fetch_one(&mut *tx)
        .await?;
    sqlx::query(
        "INSERT INTO workspace_launch_receipts(session_id,workspace_id,request_id,selection,state,detail)
         VALUES(?,?,?,?,'pending','Workspace created. Preparing the first turn.')"
    )
        .bind(session.id)
        .bind(session.workspace_id)
        .bind(workflow.map(|r| r.request_id))
        .bind(selection)
        .execute(&mut *tx).await?;
    sqlx::query("INSERT INTO turn_github_sync_user_queue(session_id,workspace_id,data,state) VALUES (?,?,?,'dispatching')")
        .bind(session.id).bind(session.workspace_id).bind(encoded).execute(&mut *tx).await?;
    tx.commit().await?;
    queue.restore_message(queued);
    Ok(true)
}

pub async fn cancel(pool: &SqlitePool, session: Uuid) -> Result<(), Error> {
    let mut tx = pool.begin().await?;
    if sqlx::query("UPDATE workspace_launch_receipts SET state='cancelled',detail='Automatic launch cancelled. Check session history before submitting manually.',updated_at=CURRENT_TIMESTAMP WHERE session_id=? AND state!='started'")
        .bind(session).execute(&mut *tx).await?.rows_affected() != 1 {
        return Err(Error::Protocol("Launch has already changed".into()));
    }
    sqlx::query("DELETE FROM turn_github_sync_user_queue WHERE session_id=? AND json_extract(data,'$.workspace_launch')=1")
        .bind(session).execute(&mut *tx).await?;
    sqlx::query("UPDATE issue_workflows SET phase='settled',updated_at=CURRENT_TIMESTAMP WHERE session_id=? AND phase='launching'")
        .bind(session).execute(&mut *tx).await?;
    tx.commit().await
}

async fn report(pool: &SqlitePool, session: Uuid, state: &str, detail: &str) -> Result<(), Error> {
    let changed = sqlx::query("UPDATE workspace_launch_receipts SET state=?1,detail=?2,last_blocker=?2,updated_at=CURRENT_TIMESTAMP WHERE session_id=?3 AND state IN ('pending','retrying','capacity','dispatching') AND (state!=?1 OR detail!=?2)")
        .bind(state).bind(detail).bind(session).execute(pool).await?;
    if changed.rows_affected() != 0 {
        tracing::info!(%session, state, detail, "Workspace launch state changed");
    }
    Ok(())
}

async fn eligible(pool: &SqlitePool, session: Uuid, executor: &str) -> Result<bool, Error> {
    let selection: Option<String> =
        sqlx::query_scalar(include_str!("workspace_launch_context.sql"))
            .bind(session)
            .fetch_optional(pool)
            .await?;
    sqlx::query_scalar(include_str!("workspace_launch_eligible.sql"))
        .bind(selection)
        .bind(session)
        .bind(executor)
        .fetch_one(pool)
        .await
}

async fn started(
    pool: &SqlitePool,
    session: Uuid,
    process: &ExecutionProcess,
) -> Result<(), Error> {
    let mut tx = pool.begin().await?;
    let (state, detail) = if process.run_reason == ExecutionProcessRunReason::CodingAgent {
        (
            "started",
            "Agent execution admitted. Check the execution for progress.",
        )
    } else {
        (
            "setup",
            "Repository setup started. Agent launch is still pending.",
        )
    };
    if sqlx::query("UPDATE workspace_launch_receipts SET state=?,detail=?,execution_id=?,updated_at=CURRENT_TIMESTAMP WHERE session_id=? AND state='dispatching' AND EXISTS(SELECT 1 FROM execution_processes WHERE id=? AND session_id=?)")
        .bind(state).bind(detail).bind(process.id).bind(session).bind(process.id).bind(session)
        .execute(&mut *tx).await?.rows_affected()!=1 {
        return Err(Error::Protocol("Launch execution binding changed".into()));
    }
    if state == "started" {
        sqlx::query("UPDATE issue_workflows SET phase='started',execution_process_id=?,updated_at=CURRENT_TIMESTAMP WHERE session_id=? AND phase='launching'")
        .bind(process.id).bind(session).execute(&mut *tx).await?;
        sqlx::query("DELETE FROM turn_github_sync_user_queue WHERE session_id=? AND json_extract(data,'$.workspace_launch')=1")
        .bind(session).execute(&mut *tx).await?;
    }
    tx.commit().await
}

fn capacity(error: &ExecutorError) -> Option<String> {
    match error {
        ExecutorError::ExecutionLimitReached { active, limit } => Some(format!(
            "Workspace created. Waiting for execution capacity ({active}/{limit}). Vibe will start it automatically."
        )),
        _ => None,
    }
}

fn classify_failure(error: &ContainerError) -> (&'static str, String) {
    let (state, detail) = match error {
        ContainerError::ExecutorError(e) => {
            if let Some(message) = capacity(e) {
                return ("capacity", message);
            }
            (
                "failed",
                "Launch failed. Check the selected executor and its configuration.",
            )
        }
        ContainerError::StorageOwnerBusy => (
            "retrying",
            "Waiting for the current workspace owner to release admission.",
        ),
        ContainerError::ReadinessBlocked(_) => (
            "failed",
            "Launch failed. Check Git readiness and workspace ownership.",
        ),
        ContainerError::Sqlx(_) => (
            "review",
            "Database failure during dispatch. Verify execution history before taking action.",
        ),
        _ => (
            "failed",
            "Launch failed before execution. Check repository preparation, routing and admission.",
        ),
    };
    (state, detail.into())
}

/// Only the normal, successful setup exit path may authorize its successor.
/// Keep the exact parent as the resume point if capacity filled during setup.
pub async fn after_setup<C: ContainerService + ?Sized>(
    container: &C,
    queue: &QueuedMessageService,
    session: Uuid,
    parent: Uuid,
) -> Result<bool, ContainerError> {
    let pool = &container.db().pool;
    let Some(receipt) = sqlx::query_as::<_, (String, Option<Uuid>)>(
        "SELECT state,execution_id FROM workspace_launch_receipts WHERE session_id=?",
    )
    .bind(session)
    .fetch_optional(pool)
    .await?
    else {
        return Ok(false);
    };
    if receipt.1 != Some(parent) {
        // The tracked chain already advanced or this is a parallel setup.
        return Ok(true);
    }
    if receipt.0 == "setup" && release_setup(pool, session, parent).await? {
        queue.resume_launch(session);
        dispatch(container, queue, session).await?;
    }
    Ok(true)
}

async fn release_setup(pool: &SqlitePool, session: Uuid, parent: Uuid) -> Result<bool, Error> {
    let changed=sqlx::query(
        "UPDATE workspace_launch_receipts
         SET state='pending',detail='Setup completed. Waiting for the next step.',updated_at=CURRENT_TIMESTAMP
         WHERE session_id=?1 AND state='setup' AND execution_id=?2
           AND EXISTS(SELECT 1 FROM execution_processes WHERE id=?2 AND session_id=?1
                      AND run_reason='setupscript' AND status='completed' AND exit_code=0 AND dropped=0)"
    ).bind(session).bind(parent).execute(pool).await?;
    Ok(changed.rows_affected() == 1)
}

/// Both the immediate HTTP path and the existing completion/lease poller hold
/// the same owner lock. Never infer a safe replay from a timeout or missing ID.
pub async fn dispatch<C: ContainerService + ?Sized>(
    container: &C,
    queue: &QueuedMessageService,
    id: Uuid,
) -> Result<Option<ExecutionProcess>, Error> {
    dispatch_with(
        &container.db().pool,
        queue,
        id,
        |executor| {
            if executor == BaseCodingAgent::Codex {
                executors::executors::codex::codex_execution_limit_error()
            } else {
                None
            }
        },
        async |workspace| {
            container
                .ensure_container_exists(&workspace)
                .await
                .map(|_| ())
        },
        async |workspace, session, config, prompt| {
            if let Some(parent) = status(&container.db().pool, id)
                .await?
                .and_then(|s| s.execution_id)
            {
                let setup = ExecutionProcess::find_by_id(&container.db().pool, parent)
                    .await?
                    .ok_or(Error::RowNotFound)?;
                let next = setup
                    .executor_action()?
                    .next_action()
                    .ok_or(Error::RowNotFound)?;
                let reason = match next.typ() {
                    ExecutorActionType::ScriptRequest(_) => ExecutionProcessRunReason::SetupScript,
                    ExecutorActionType::CodingAgentInitialRequest(request)
                        if request.prompt == prompt
                            && serde_json::to_value(&request.executor_config).ok()
                                == serde_json::to_value(&config).ok() =>
                    {
                        ExecutionProcessRunReason::CodingAgent
                    }
                    _ => {
                        return Err(ContainerError::Other(anyhow::anyhow!(
                            "Setup successor changed"
                        )));
                    }
                };
                container
                    .start_execution(&workspace, &session, next, &reason)
                    .await
            } else {
                container
                    .start_workspace_session(&workspace, &session, config, prompt)
                    .await
            }
        },
    )
    .await
}

async fn dispatch_with(
    pool: &SqlitePool,
    queue: &QueuedMessageService,
    id: Uuid,
    preflight: impl FnOnce(BaseCodingAgent) -> Option<ExecutorError>,
    prepare: impl AsyncFnOnce(Workspace) -> Result<(), ContainerError>,
    launch: impl AsyncFnOnce(
        Workspace,
        Session,
        ExecutorConfig,
        String,
    ) -> Result<ExecutionProcess, ContainerError>,
) -> Result<Option<ExecutionProcess>, Error> {
    let Some(queued) = queue.get_queued(id).filter(|q| q.workspace_launch) else {
        return Ok(None);
    };
    if !resumable(pool, id).await? {
        queue.hold(id);
        return Ok(None);
    }
    let config = queued.data.executor_config;
    if !eligible(pool, id, &config.executor.to_string()).await? {
        report(pool,id,"review","Workspace, ownership or session history changed. Inspect prior executions and queued input before cancelling. No automatic replay.").await?;
        queue.hold(id);
        return Ok(None);
    }
    let session = Session::find_by_id(pool, id)
        .await?
        .ok_or(Error::RowNotFound)?;
    let workspace_id = session.workspace_id;
    // Only the writer-owned exact pin selects the independent pool. Preserve
    // the durable FIFO and all setup, ownership and final admission checks.
    let laptop =
        match executors::executors::codex::laptop::Pilot::for_session(pool, workspace_id, id).await
        {
            Ok(None) => false,
            Ok(Some(_)) if config.executor == BaseCodingAgent::Codex => true,
            _ => {
                report(
                    pool,
                    id,
                    "review",
                    "Laptop session ownership or executor changed.",
                )
                .await?;
                queue.hold(id);
                return Ok(None);
            }
        };
    if !laptop
        && let Some(error) = preflight(config.executor)
        && let Some(detail) = capacity(&error)
    {
        report(pool, id, "capacity", &detail).await?;
        return Ok(None);
    }
    let load = || async {
        Workspace::find_by_id(pool, workspace_id)
            .await?
            .ok_or(Error::RowNotFound)
    };
    let workspace = load().await?;
    if status(pool, id)
        .await?
        .is_some_and(|s| s.execution_id.is_none())
        && let Err(error) = prepare(workspace).await
    {
        let prior = status(pool, id).await?.ok_or(Error::RowNotFound)?;
        let retry = prior.attempts < 2;
        let reason = match error {
            ContainerError::Worktree(_) => "worktree",
            ContainerError::GitServiceError(_) => "Git",
            ContainerError::Sqlx(_) => "database",
            ContainerError::Io(_) => "filesystem",
            _ => "workspace preparation",
        };
        let detail = if retry {
            format!("Repository preparation could not complete ({reason}). Retrying automatically.")
        } else {
            format!(
                "Launch failed during repository preparation ({reason}). Check repository access and the selected branch."
            )
        };
        sqlx::query("UPDATE workspace_launch_receipts SET state=?1,detail=?2,last_blocker=?2,attempts=attempts+1,updated_at=CURRENT_TIMESTAMP WHERE session_id=?3")
            .bind(if retry {"retrying"} else {"failed"}).bind(&detail).bind(id).execute(pool).await?;
        tracing::warn!(session=%id, %detail, "Workspace preparation failed");
        if !retry {
            queue.hold(id);
        }
        return Ok(None);
    }
    let workspace = load().await?;
    if !eligible(pool, id, &config.executor.to_string()).await? {
        report(
            pool,
            id,
            "review",
            "Workspace changed during preparation. Check its owner and execution history.",
        )
        .await?;
        queue.hold(id);
        return Ok(None);
    }
    let claimed=sqlx::query(
        "UPDATE workspace_launch_receipts SET state='dispatching',attempts=attempts+1,
         detail='Delivery unconfirmed. Inspect session history before intervening. Do not resend.',
         updated_at=CURRENT_TIMESTAMP WHERE session_id=? AND state IN ('pending','capacity','retrying')"
    ).bind(id).execute(pool).await?;
    if claimed.rows_affected() != 1 {
        return Ok(None);
    }
    let executor = config.executor.to_string();
    match launch(workspace, session, config, queued.data.message).await {
        Ok(process) => {
            started(pool, id, &process).await?;
            if process.run_reason == ExecutionProcessRunReason::CodingAgent {
                queue.cancel_queued(id);
            } else {
                queue.hold(id);
            }
            Ok(Some(process))
        }
        Err(error) => {
            let (state, detail) = if !eligible(pool, id, &executor).await? {
                ("review","Execution history or ownership changed during launch. Inspect the session before intervening.".to_owned())
            } else {
                classify_failure(&error)
            };
            report(pool, id, state, &detail).await?;
            if matches!(state, "failed" | "review") {
                queue.hold(id);
            }
            Ok(None)
        }
    }
}

#[cfg(test)]
#[path = "workspace_launch/tests.rs"]
mod tests;
