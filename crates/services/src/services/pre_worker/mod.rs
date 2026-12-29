//! Reconcile an interrupted ordinary follow-up, never restart or finish its task.
//! Every native start holds admission::owner through the awaited coding-turn
//! insert, Git admission, spawn and child registration. The missing prerequisite
//! is positive evidence only behind that same lock and the late-insert fence.
use chrono::{DateTime, Utc};
use db::models::execution_process::{ExecutionProcess, ExecutionProcessStatus};
use sqlx::SqlitePool;
use uuid::Uuid;

use super::{admission, container::ContainerService};

#[derive(sqlx::FromRow)]
struct Candidate {
    execution: Uuid,
    session: Uuid,
    workspace: Uuid,
    created: String,
}

const CANDIDATES: &str = "
    SELECT e.id AS execution, e.session_id AS session, s.workspace_id AS workspace,
           e.created_at AS created
    FROM execution_processes e JOIN sessions s ON s.id=e.session_id
    WHERE e.status='running' AND e.run_reason='codingagent'
      AND json_extract(e.executor_action,'$.typ.type')='CodingAgentFollowUpRequest'
      AND NOT EXISTS (SELECT 1 FROM coding_agent_turns WHERE execution_process_id=e.id)
      AND (?1 IS NULL OR e.id=?1)";

async fn record(pool: &SqlitePool, c: &Candidate) -> Result<Option<DateTime<Utc>>, sqlx::Error> {
    let mut tx = pool.begin().await?;
    let claimed = sqlx::query(include_str!("claim.sql"))
        .bind(c.execution)
        .bind(c.session)
        .bind(c.workspace)
        .bind(&c.created)
        .execute(&mut *tx)
        .await?;
    if claimed.rows_affected() != 1 {
        tx.rollback().await?;
        return Ok(None);
    }
    let changed = sqlx::query_scalar::<_, DateTime<Utc>>(
        "UPDATE execution_processes SET status='failed',
         completed_at=(SELECT recorded_at FROM pre_worker_failures WHERE execution_id=execution_processes.id)
         WHERE id=? AND session_id=? AND created_at=? AND status='running' AND dropped=0
           AND completed_at IS NULL AND exit_code IS NULL RETURNING completed_at",
    )
    .bind(c.execution)
    .bind(c.session)
    .bind(&c.created)
    .fetch_optional(&mut *tx)
    .await?;
    if changed.is_some() {
        tx.commit().await?;
    } else {
        tx.rollback().await?;
    }
    Ok(changed)
}

/// Return whether this belongs to the guarded path, including a held case.
/// No ambiguous case may fall through to startup's after-HEAD backfill.
pub(super) async fn at_startup<C: ContainerService + ?Sized>(
    container: &C,
    execution: Uuid,
) -> Result<bool, sqlx::Error> {
    let Some(c) = sqlx::query_as::<_, Candidate>(CANDIDATES)
        .bind(execution)
        .fetch_optional(&container.db().pool)
        .await?
    else {
        return Ok(false);
    };
    reconcile(container, &c).await?;
    Ok(true)
}

/// Existing pending-work poller only. A fresh launch may be visible here
/// while waiting on SQLite. Re-read under admission, never infer from age.
pub async fn poll<C: ContainerService>(container: &C) -> Result<(), sqlx::Error> {
    let candidates = sqlx::query_as::<_, Candidate>(CANDIDATES)
        .bind(None::<Uuid>)
        .fetch_all(&container.db().pool)
        .await?;
    for c in candidates {
        if let Err(error) = reconcile(container, &c).await {
            tracing::warn!(execution=%c.execution, %error, "Could not verify pre-worker admission; retaining request");
        }
    }
    Ok(())
}

async fn reconcile<C: ContainerService + ?Sized>(
    container: &C,
    c: &Candidate,
) -> Result<(), sqlx::Error> {
    let completed = admission::owner(c.workspace, async {
        if executors::workspace_admission::running_jobs(c.workspace) != Ok(false)
            || !container.worker_absence_verified(c.execution, c.session).await
        {
            tracing::warn!(execution=%c.execution, "Worker or queue ownership unverified; leave execution alone");
            return Ok(None);
        }
        record(&container.db().pool, c).await
    }).await?;
    if let Some(at) = completed {
        tracing::warn!(execution=%c.execution, session=%c.session,
            "Launch failed before worker start. Original request retained for review, no replay");
        ExecutionProcess::observe_completion(
            &container.db().pool,
            c.execution,
            ExecutionProcessStatus::Failed,
            Some(at),
        )
        .await;
    } else {
        tracing::info!(execution=%c.execution, "Admission changed or evidence incomplete. Review input and ownership before retrying");
    }
    Ok(())
}
