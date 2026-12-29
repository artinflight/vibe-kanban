use chrono::Utc;
use sqlx::SqlitePool;
use uuid::Uuid;

/// Protect setup after the coding turn is saved and before worker dispatch.
/// Never infer abandonment from elapsed time, missing logs or a quiet worker.
#[derive(Default)]
#[must_use]
pub struct PendingLaunch(Option<(SqlitePool, Uuid)>);

impl PendingLaunch {
    pub fn new(pool: &SqlitePool, id: Uuid) -> Self {
        Self(Some((pool.clone(), id)))
    }

    /// Call synchronously before polling spawn, even when its outcome may be uncertain.
    pub fn disarm(&mut self) {
        self.0 = None;
    }

    pub async fn fail_if_running(pool: &SqlitePool, id: Uuid) -> Result<(), sqlx::Error> {
        let at = Utc::now();
        let changed = sqlx::query(
            "UPDATE execution_processes SET status='failed', completed_at=? \
             WHERE id=? AND status='running' AND completed_at IS NULL AND dropped=0",
        )
        .bind(at)
        .bind(id)
        .execute(pool)
        .await?;
        if changed.rows_affected() == 1 {
            super::ExecutionProcess::observe_completion(
                pool,
                id,
                super::ExecutionProcessStatus::Failed,
                Some(at),
            )
            .await;
        }
        Ok(())
    }
}

impl Drop for PendingLaunch {
    fn drop(&mut self) {
        let Some((pool, id)) = self.0.take() else {
            return;
        };
        // A cancelled request cannot await cleanup. Keep the update conditional
        // in case Stop or another terminal outcome wins before we get the writer.
        let Ok(runtime) = tokio::runtime::Handle::try_current() else {
            tracing::error!(%id, "No runtime to reconcile interrupted launch");
            return;
        };
        runtime.spawn(async move {
            if let Err(error) = Self::fail_if_running(&pool, id).await {
                tracing::error!(%id, %error, "Could not reconcile interrupted launch");
            } else {
                tracing::warn!(%id, "Launch interrupted before worker dispatch");
            }
        });
    }
}

#[cfg(test)]
mod tests {
    use sqlx::sqlite::SqlitePoolOptions;

    use super::*;

    #[tokio::test]
    async fn cancellation_only_fails_the_undispatched_launch() {
        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        sqlx::query("CREATE TABLE execution_processes (id BLOB PRIMARY KEY, status TEXT, completed_at TEXT, dropped INTEGER, prompt TEXT)").execute(&pool).await.unwrap();
        let interrupted = Uuid::new_v4();
        let dispatched = Uuid::new_v4();
        let stopped = Uuid::new_v4();
        let dropped = Uuid::new_v4();
        for (id, status, hidden) in [
            (interrupted, "running", false),
            (dispatched, "running", false),
            (stopped, "killed", false),
            (dropped, "running", true),
        ] {
            sqlx::query("INSERT INTO execution_processes VALUES (?, ?, NULL, ?, 'retain me')")
                .bind(id)
                .bind(status)
                .bind(hidden)
                .execute(&pool)
                .await
                .unwrap();
        }
        let mut live = PendingLaunch::new(&pool, dispatched);
        live.disarm();
        drop(live);
        PendingLaunch::fail_if_running(&pool, stopped)
            .await
            .unwrap();
        PendingLaunch::fail_if_running(&pool, dropped)
            .await
            .unwrap();
        let pending = PendingLaunch::new(&pool, interrupted);
        let task = tokio::spawn(async move {
            let _guard = pending;
            std::future::pending::<()>().await;
        });
        task.abort();
        assert!(task.await.unwrap_err().is_cancelled());
        tokio::time::timeout(std::time::Duration::from_secs(3), async {
            while !sqlx::query_scalar::<_, bool>(
                "SELECT completed_at IS NOT NULL FROM execution_processes WHERE id=?",
            )
            .bind(interrupted)
            .fetch_one(&pool)
            .await
            .unwrap()
            {
                tokio::task::yield_now().await;
            }
        })
        .await
        .unwrap();
        let rows: Vec<(String, String)> =
            sqlx::query_as("SELECT status, prompt FROM execution_processes ORDER BY rowid")
                .fetch_all(&pool)
                .await
                .unwrap();
        assert_eq!(
            rows,
            ["failed", "running", "killed", "running"]
                .map(|status| (status.to_owned(), "retain me".to_owned()))
        );
    }
}
