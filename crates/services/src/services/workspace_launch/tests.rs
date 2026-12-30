use super::*;

struct Fixture {
    pool: SqlitePool,
    queue: QueuedMessageService,
    session: Session,
    input: DraftFollowUpData,
    workflow: IssueWorkflow,
}

async fn fixture() -> Fixture {
    let pool = sqlx::sqlite::SqlitePoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .unwrap();
    for schema in [
        include_str!("../../../../db/src/models/issue_workflow_sql/test_schema.sql"),
        include_str!("../../../../db/migrations/20261013120000_turn_github_sync.sql"),
        include_str!("../../../../db/migrations/20261024180000_issue_workflows.sql"),
        include_str!("../../../../db/migrations/20261219235500_workspace_launch_receipts.sql"),
        "ALTER TABLE sessions ADD COLUMN created_at TEXT DEFAULT '2026-12-19 13:40:00';
         ALTER TABLE sessions ADD COLUMN updated_at TEXT DEFAULT '2026-12-19 13:40:00';
         ALTER TABLE sessions ADD COLUMN name TEXT;
         ALTER TABLE workspaces ADD COLUMN container_ref TEXT;
         ALTER TABLE workspaces ADD COLUMN created_at TEXT DEFAULT '2026-12-19 13:40:00';
         ALTER TABLE workspaces ADD COLUMN setup_completed_at TEXT;
         ALTER TABLE workspaces ADD COLUMN pinned INTEGER DEFAULT 0;
         ALTER TABLE execution_processes ADD COLUMN executor_action TEXT DEFAULT '{}';
         ALTER TABLE execution_processes ADD COLUMN exit_code INTEGER;
         ALTER TABLE execution_processes ADD COLUMN dropped INTEGER DEFAULT 0;
         ALTER TABLE execution_processes ADD COLUMN started_at TEXT DEFAULT '2026-12-19 13:40:00';
         ALTER TABLE execution_processes ADD COLUMN completed_at TEXT;
         ALTER TABLE execution_processes ADD COLUMN updated_at TEXT DEFAULT '2026-12-19 13:40:00';",
    ] {
        sqlx::raw_sql(schema).execute(&pool).await.unwrap();
    }
    let project = Uuid::new_v4();
    let repo = Uuid::new_v4();
    sqlx::query("INSERT INTO projects VALUES(?,0,NULL)")
        .bind(project)
        .execute(&pool)
        .await
        .unwrap();
    sqlx::query("INSERT INTO repos VALUES(?,'repo',NULL)")
        .bind(repo)
        .execute(&pool)
        .await
        .unwrap();
    sqlx::query("INSERT INTO project_repos VALUES(?,?)")
        .bind(project)
        .bind(repo)
        .execute(&pool)
        .await
        .unwrap();
    sqlx::query("INSERT INTO local_participants VALUES(?,'dot')")
        .bind(Uuid::new_v4())
        .execute(&pool)
        .await
        .unwrap();
    let id = Uuid::new_v4();
    use db::models::{
        issue_workflow::{Reservation, ReservedRepo},
        task::TaskStatus,
    };
    let workflow = IssueWorkflow::reserve(
        &pool,
        &Reservation {
            request_id: Uuid::new_v4(),
            project_id: project,
            request_hash: &"a".repeat(64),
            operation: "start",
            issue_id: Uuid::new_v4(),
            title: "Fixture",
            description: "",
            status: TaskStatus::Todo,
            workspace_id: Some(Uuid::new_v4()),
            name: Some("fixture"),
            branch: Some("vk/fixture"),
            session_id: Some(id),
            executor: Some("CODEX"),
            repos: &[ReservedRepo {
                repo_id: repo,
                target_branch: "main".into(),
            }],
            expected_issue_id: None,
            expected_link_revision: None,
            target_issue_id: None,
            chat_previous_issue_id: None,
        },
    )
    .await
    .unwrap();
    sqlx::raw_sql("UPDATE issue_workflows SET chat_completed=1; UPDATE workspaces SET updated_at=CURRENT_TIMESTAMP;").execute(&pool).await.unwrap();
    let session = Session::find_by_id(&pool, id).await.unwrap().unwrap();
    let mut config = ExecutorConfig::new(BaseCodingAgent::Codex);
    config.model_id = Some("selected".into());
    config.reasoning_id = Some("high".into());
    let input = DraftFollowUpData {
        message: "  First turn\n[attachment](files/input.txt)  ".into(),
        executor_config: config,
    };
    let queue = QueuedMessageService::new();
    assert!(
        accept(&pool, &queue, &session, input.clone(), Some(&workflow))
            .await
            .unwrap()
    );
    Fixture {
        pool,
        queue,
        session,
        input,
        workflow,
    }
}

async fn never(
    _: Workspace,
    _: Session,
    _: ExecutorConfig,
    _: String,
) -> Result<ExecutionProcess, ContainerError> {
    panic!("unexpected dispatch")
}

#[tokio::test]
async fn full_capacity_restart_available_exactly_once() {
    let Fixture {
        pool,
        queue,
        session,
        input,
        workflow,
    } = fixture().await;
    let id = session.id;
    let full = || ExecutorError::ExecutionLimitReached {
        active: 8,
        limit: 8,
    };
    dispatch_with(
        &pool,
        &queue,
        id,
        |_| Some(full()),
        async |_| panic!("setup at capacity"),
        never,
    )
    .await
    .unwrap();
    let receipt = status(&pool, id).await.unwrap().unwrap();
    assert_eq!(receipt.state, "capacity");
    assert!(receipt.detail.contains("8/8"));
    let reopened = QueuedMessageService::new();
    reopened.restore(&pool).await.unwrap();
    assert_eq!(reopened.oldest_capacity_session_id(), Some(id));
    assert!(
        !accept(&pool, &reopened, &session, input.clone(), Some(&workflow))
            .await
            .unwrap()
    );
    dispatch_with(
        &pool,
        &reopened,
        id,
        |_| None,
        async |_| Ok(()),
        async |_, _, _, _| Err(full().into()),
    )
    .await
    .unwrap();
    assert_eq!(reopened.oldest_capacity_session_id(), Some(id));
    let execution = Uuid::new_v4();
    let result = dispatch_with(
        &pool,
        &reopened,
        id,
        |_| None,
        async |_| Ok(()),
        async |_, s, config, prompt| {
            assert_eq!(s.id, id);
            assert_eq!(prompt, input.message);
            assert_eq!(config.model_id, input.executor_config.model_id);
            assert_eq!(config.reasoning_id, input.executor_config.reasoning_id);
            sqlx::query("INSERT INTO execution_processes(id,session_id) VALUES(?,?)")
                .bind(execution)
                .bind(id)
                .execute(&pool)
                .await?;
            Ok(ExecutionProcess::find_by_id(&pool, execution)
                .await?
                .unwrap())
        },
    )
    .await
    .unwrap()
    .unwrap();
    assert_eq!(result.id, execution);
    assert_eq!(
        IssueWorkflow::find(&pool, workflow.request_id)
            .await
            .unwrap()
            .unwrap()
            .execution_process_id,
        Some(execution)
    );
    let clean = QueuedMessageService::new();
    clean.restore(&pool).await.unwrap();
    assert!(!clean.has_queued(id));
    assert!(
        !accept(&pool, &clean, &session, input, Some(&workflow))
            .await
            .unwrap()
    );
    dispatch_with(&pool, &clean, id, |_| None, async |_| Ok(()), never)
        .await
        .unwrap();
}

#[tokio::test]
async fn manual_or_ownership_change_prevents_replay() {
    for sql in [
        "INSERT INTO execution_processes(id,session_id,status) SELECT randomblob(16),id,'completed' FROM sessions",
        "DELETE FROM local_issue_assignees",
        "UPDATE workspaces SET archived=1",
        "DELETE FROM project_repos",
        "UPDATE sessions SET executor='OTHER'",
        "UPDATE workspaces SET branch='changed'",
    ] {
        let Fixture {
            pool,
            queue,
            session,
            ..
        } = fixture().await;
        sqlx::query(sql).execute(&pool).await.unwrap();
        dispatch_with(&pool, &queue, session.id, |_| None, async |_| Ok(()), never)
            .await
            .unwrap();
        assert_eq!(
            status(&pool, session.id).await.unwrap().unwrap().state,
            "review"
        );
        assert!(queue.held(session.id));
        queue.cancel_durable(&pool, session.id).await.unwrap();
        assert!(!resumable(&pool, session.id).await.unwrap());
    }
}

#[tokio::test]
async fn lost_ack_and_repository_failure_are_visible_and_never_replayed() {
    let Fixture {
        pool,
        queue,
        session,
        ..
    } = fixture().await;
    for _ in 0..3 {
        dispatch_with(
            &pool,
            &queue,
            session.id,
            |_| None,
            async |_| Err(ContainerError::Io(std::io::Error::other("private"))),
            never,
        )
        .await
        .unwrap();
    }
    let failure = status(&pool, session.id).await.unwrap().unwrap();
    assert_eq!(failure.state, "failed");
    assert!(failure.detail.contains("filesystem"));
    assert!(!failure.detail.contains("private"));
    let Fixture {
        pool,
        queue,
        session,
        ..
    } = fixture().await;
    dispatch_with(
        &pool,
        &queue,
        session.id,
        |_| None,
        async |_| Ok(()),
        async |_, s, _, _| {
            sqlx::query("INSERT INTO execution_processes(id,session_id) VALUES(randomblob(16),?)")
                .bind(s.id)
                .execute(&pool)
                .await?;
            Err(ContainerError::Io(std::io::Error::other("lost ack")))
        },
    )
    .await
    .unwrap();
    let reopened = QueuedMessageService::new();
    reopened.restore(&pool).await.unwrap();
    assert!(reopened.held(session.id));
    assert!(reopened.oldest_capacity_session_id().is_none());
}

#[tokio::test]
async fn follow_up_capacity_survives_restart_without_replaying_dispatching() {
    let Fixture {
        pool,
        queue,
        session,
        input,
        ..
    } = fixture().await;
    queue.cancel_durable(&pool, session.id).await.unwrap();
    queue
        .enqueue_capacity(
            &pool,
            session.id,
            input.clone(),
            Some("reset-anchor".into()),
        )
        .await
        .unwrap();
    let reopened = QueuedMessageService::new();
    reopened.restore(&pool).await.unwrap();
    let message = reopened.take_oldest_capacity_queued().unwrap();
    assert_eq!(message.data.message, input.message);
    assert_eq!(message.reset_to_message_id.as_deref(), Some("reset-anchor"));
    reopened
        .begin_capacity_dispatch(&pool, &message)
        .await
        .unwrap();
    assert!(
        reopened
            .begin_capacity_dispatch(&pool, &message)
            .await
            .is_err()
    );
    let held = QueuedMessageService::new();
    held.restore(&pool).await.unwrap();
    assert!(held.held(session.id));
}

#[tokio::test]
async fn completed_setup_is_never_repeated_when_capacity_changes() {
    let Fixture {
        pool,
        queue,
        session,
        ..
    } = fixture().await;
    let id = session.id;
    let setup = Uuid::new_v4();
    dispatch_with(&pool,&queue,id,|_|None,async |_|Ok(()),async |_,_,_,_|{
        sqlx::query("INSERT INTO execution_processes(id,session_id,run_reason) VALUES(?,?,'setupscript')")
            .bind(setup).bind(id).execute(&pool).await?;
        Ok(ExecutionProcess::find_by_id(&pool,setup).await?.unwrap())
    }).await.unwrap();
    assert!(queue.held(id));
    assert_eq!(status(&pool, id).await.unwrap().unwrap().state, "setup");
    assert!(!release_setup(&pool, id, setup).await.unwrap());
    sqlx::query("UPDATE execution_processes SET status='completed',exit_code=0")
        .execute(&pool)
        .await
        .unwrap();
    assert!(release_setup(&pool, id, setup).await.unwrap());
    assert!(!release_setup(&pool, id, setup).await.unwrap());
    let restored = QueuedMessageService::new();
    restored.restore(&pool).await.unwrap();
    dispatch_with(
        &pool,
        &restored,
        id,
        |_| None,
        async |_| panic!("setup repeated"),
        async |_, _, _, _| {
            Err(ExecutorError::ExecutionLimitReached {
                active: 8,
                limit: 8,
            }
            .into())
        },
    )
    .await
    .unwrap();
    let receipt = status(&pool, id).await.unwrap().unwrap();
    assert_eq!(receipt.state, "capacity");
    assert_eq!(receipt.execution_id, Some(setup));
    assert_eq!(restored.oldest_capacity_session_id(), Some(id));
}

#[tokio::test]
async fn cancellation_during_an_unconfirmed_dispatch_survives_reopen() {
    let Fixture {
        pool,
        queue,
        session,
        ..
    } = fixture().await;
    let id = session.id;
    let interrupted = tokio::time::timeout(
        std::time::Duration::from_millis(200),
        dispatch_with(
            &pool,
            &queue,
            id,
            |_| None,
            async |_| Ok(()),
            async |_, _, _, _| std::future::pending().await,
        ),
    )
    .await;
    assert!(interrupted.is_err());
    assert_eq!(
        status(&pool, id).await.unwrap().unwrap().state,
        "dispatching"
    );
    let restored = QueuedMessageService::new();
    restored.restore(&pool).await.unwrap();
    assert!(restored.held(id));
    dispatch_with(&pool, &restored, id, |_| None, async |_| Ok(()), never)
        .await
        .unwrap();
}

#[tokio::test]
async fn native_retries_share_one_identity_and_reject_changed_payload() {
    let Fixture { pool, .. } = fixture().await;
    let key = Uuid::new_v4();
    let a = Uuid::new_v4();
    let b = Uuid::new_v4();
    let (one, two) = tokio::join!(
        reserve_native(&pool, key, "same", a),
        reserve_native(&pool, key, "same", b)
    );
    let original = match (one.unwrap(), two.unwrap()) {
        (None, Some((_, owner))) if owner == a => a,
        (Some((_, owner)), None) if owner == b => b,
        _ => panic!("exactly one request must own workspace creation"),
    };
    assert_eq!(
        reserve_native(&pool, key, "changed", Uuid::new_v4())
            .await
            .unwrap(),
        Some(("same".into(), original))
    );
}

#[tokio::test]
async fn failed_preparation_recovers_without_a_second_submission() {
    let Fixture {
        pool,
        queue,
        session,
        ..
    } = fixture().await;
    let id = session.id;
    dispatch_with(
        &pool,
        &queue,
        id,
        |_| None,
        async |_| Err(ContainerError::Io(std::io::Error::other("transient"))),
        never,
    )
    .await
    .unwrap();
    assert_eq!(status(&pool, id).await.unwrap().unwrap().state, "retrying");
    let restored = QueuedMessageService::new();
    restored.restore(&pool).await.unwrap();
    assert_eq!(restored.oldest_capacity_session_id(), Some(id));
    dispatch_with(
        &pool,
        &restored,
        id,
        |_| None,
        async |_| Ok(()),
        async |_, _, _, _| {
            let execution = Uuid::new_v4();
            sqlx::query("INSERT INTO execution_processes(id,session_id) VALUES(?,?)")
                .bind(execution)
                .bind(id)
                .execute(&pool)
                .await?;
            Ok(ExecutionProcess::find_by_id(&pool, execution)
                .await?
                .unwrap())
        },
    )
    .await
    .unwrap();
    let receipt = status(&pool, id).await.unwrap().unwrap();
    assert_eq!(receipt.state, "started");
    assert!(receipt.last_blocker.unwrap().contains("filesystem"));
}

#[tokio::test]
async fn intervening_manual_turn_blocks_a_durable_follow_up() {
    let Fixture {
        pool,
        queue,
        session,
        input,
        ..
    } = fixture().await;
    queue.cancel_durable(&pool, session.id).await.unwrap();
    queue
        .enqueue_capacity(&pool, session.id, input, None)
        .await
        .unwrap();
    sqlx::query("INSERT INTO execution_processes(id,session_id,status) VALUES(randomblob(16),?,'completed')")
        .bind(session.id).execute(&pool).await.unwrap();
    let restored = QueuedMessageService::new();
    restored.restore(&pool).await.unwrap();
    let queued = restored.get_queued(session.id).unwrap();
    assert!(
        restored
            .begin_capacity_dispatch(&pool, &queued)
            .await
            .is_err()
    );
}
