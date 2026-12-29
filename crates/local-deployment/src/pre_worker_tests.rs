//! Real migrations, local registries and admission fence. Never spawn an agent.
use db::models::{
    execution_process::CreateExecutionProcess,
    execution_process_repo_state::CreateExecutionProcessRepoState, session::CreateSession,
    workspace::CreateWorkspace, workspace_repo::CreateWorkspaceRepo,
};
use executors::profile::ExecutorConfig;
use services::services::{admission, pre_worker};

use super::*;

async fn fixture() -> (LocalContainerService, ExecutionProcess) {
    let pool = sqlx::sqlite::SqlitePoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .unwrap();
    sqlx::migrate!("../db/migrations").run(&pool).await.unwrap();
    let workspace = Workspace::create(
        &pool,
        &CreateWorkspace {
            branch: "test/interrupted".into(),
            name: None,
        },
        Uuid::new_v4(),
    )
    .await
    .unwrap();
    sqlx::query("UPDATE workspaces SET container_ref='/isolated-fixture' WHERE id=?")
        .bind(workspace.id)
        .execute(&pool)
        .await
        .unwrap();
    let repo = Repo::find_or_create(&pool, Path::new("/isolated-fixture/repo"), "fixture")
        .await
        .unwrap();
    WorkspaceRepo::create_many(
        &pool,
        workspace.id,
        &[CreateWorkspaceRepo {
            repo_id: repo.id,
            target_branch: "staging".into(),
        }],
    )
    .await
    .unwrap();
    let session = Session::create(
        &pool,
        &CreateSession {
            executor: Some("CODEX".into()),
            name: None,
        },
        Uuid::new_v4(),
        workspace.id,
    )
    .await
    .unwrap();
    let config = ExecutorConfig::new(BaseCodingAgent::Codex);
    let action = ExecutorAction::new(
        ExecutorActionType::CodingAgentFollowUpRequest(CodingAgentFollowUpRequest {
            capacity: None,
            prompt: "Retain this request".into(),
            executor_config: config.clone(),
            session_id: "native-thread".into(),
            reset_to_message_id: None,
            working_dir: None,
        }),
        None,
    );
    let data = json!({"kind":"follow_up","payload":{"prompt":"Retain this request","executor_config":config}});
    sqlx::query(
        "INSERT INTO turn_github_sync_incoming(id,session_id,workspace_id,data) VALUES(?,?,?,?)",
    )
    .bind(Uuid::new_v4())
    .bind(session.id)
    .bind(workspace.id)
    .bind(data.to_string())
    .execute(&pool)
    .await
    .unwrap();
    let process = ExecutionProcess::create(
        &pool,
        &CreateExecutionProcess {
            session_id: session.id,
            executor_action: action,
            run_reason: ExecutionProcessRunReason::CodingAgent,
        },
        Uuid::new_v4(),
        &[CreateExecutionProcessRepoState {
            repo_id: repo.id,
            before_head_commit: Some("a".repeat(40)),
            after_head_commit: None,
            merge_commit: None,
        }],
    )
    .await
    .unwrap();
    let service = LocalContainerService::new(
        DBService { pool: pool.clone() },
        Arc::new(RwLock::new(HashMap::new())),
        Arc::new(RwLock::new(Config::default())),
        GitService::new(),
        FileService::new(pool).unwrap(),
        None,
        Approvals::new(),
        QueuedMessageService::new(),
        None,
    )
    .await;
    (service, process)
}

async fn check(service: &LocalContainerService, expected: &str) {
    let (status, receipts, inputs, untouched):(String,i64,i64,i64)=sqlx::query_as(
        "SELECT status,(SELECT count(*) FROM pre_worker_failures),
         (SELECT count(*) FROM turn_github_sync_incoming WHERE state='received'
           AND json_extract(data,'$.payload.prompt')=json_extract(e.executor_action,'$.typ.prompt')),
         (SELECT count(*) FROM execution_process_repo_states WHERE after_head_commit IS NULL
           AND before_head_commit=?) FROM execution_processes e WHERE dropped=0 AND exit_code IS NULL")
        .bind("a".repeat(40)).fetch_one(&service.db.pool).await.unwrap();
    assert_eq!(status, expected);
    assert_eq!(receipts, i64::from(expected == "failed"));
    assert_eq!((inputs, untouched), (1, 1));
}

#[tokio::test]
async fn interrupted_admission_finishes_once_without_spawn_or_git_capture() {
    let (service, process) = fixture().await;
    let (a, b) = tokio::join!(pre_worker::poll(&service), pre_worker::poll(&service));
    a.unwrap();
    b.unwrap();
    service.cleanup_orphan_executions().await.unwrap();
    check(&service, "failed").await;
    let late = sqlx::query(
        "INSERT INTO coding_agent_turns(id,execution_process_id) VALUES(randomblob(16),?)",
    )
    .bind(process.id)
    .execute(&service.db.pool)
    .await
    .unwrap_err();
    assert!(late.to_string().contains("already reconciled"));
    let n: i64 = sqlx::query_scalar("SELECT count(*) FROM execution_processes")
        .fetch_one(&service.db.pool)
        .await
        .unwrap();
    assert_eq!(n, 1);
}

#[tokio::test]
async fn startup_refuses_owner_or_queue_and_never_falls_through() {
    let (service, process) = fixture().await;
    service
        .add_transient_unit_name(process.id, "owned.service".into())
        .await;
    service.cleanup_orphan_executions().await.unwrap();
    check(&service, "running").await;
    assert!(
        service
            .take_transient_unit_name(&process.id)
            .await
            .is_some()
    );
    service.queued_message_service.queue_message(
        process.session_id,
        DraftFollowUpData {
            message: "Separate request".into(),
            executor_config: ExecutorConfig::new(BaseCodingAgent::Codex),
        },
    );
    pre_worker::poll(&service).await.unwrap();
    check(&service, "running").await;
    assert!(
        service
            .queued_message_service
            .cancel_queued(process.session_id)
            .is_some()
    );
    service.cleanup_orphan_executions().await.unwrap();
    check(&service, "failed").await;
}

#[tokio::test]
async fn pending_start_owns_admission_and_turn_wins_race() {
    let (service, process) = fixture().await;
    let (start, ready) = tokio::sync::oneshot::channel();
    let other = service.clone();
    let mut poll = tokio::spawn(async move {
        ready.await.unwrap();
        pre_worker::poll(&other).await
    });
    admission::locked(async {
        start.send(()).unwrap();
        // A separate task cannot inherit the reentrant lock. Keep its handle
        // alive across the timeout so it rechecks SQLite after we release it.
        assert!(
            tokio::time::timeout(Duration::from_millis(100), &mut poll)
                .await
                .is_err()
        );
        sqlx::query(
            "INSERT INTO coding_agent_turns(id,execution_process_id,prompt)
             VALUES(randomblob(16),?,'active')",
        )
        .bind(process.id)
        .execute(&service.db.pool)
        .await
        .unwrap();
    })
    .await;
    poll.await.unwrap().unwrap();
    pre_worker::poll(&service).await.unwrap();
    check(&service, "running").await;
}

#[tokio::test]
async fn incomplete_or_conflicting_evidence_holds() {
    for statement in [
        "INSERT INTO execution_process_logs(execution_id,logs,byte_size) SELECT id,'{}',2 FROM execution_processes",
        "INSERT INTO turn_github_sync(execution_process_id,workspace_id,request) SELECT e.id,s.workspace_id,'{}' FROM execution_processes e JOIN sessions s ON s.id=e.session_id",
        "INSERT INTO turn_github_sync_user_queue SELECT session_id,workspace_id,data,'dispatching' FROM turn_github_sync_incoming",
        "INSERT INTO turn_github_sync_incoming SELECT randomblob(16),session_id,workspace_id,data,state FROM turn_github_sync_incoming",
        "UPDATE turn_github_sync_incoming SET state='handled'",
        "UPDATE turn_github_sync_incoming SET data=json_set(data,'$.payload.executor_config.variant','changed')",
        "UPDATE execution_process_repo_states SET before_head_commit=NULL",
        "UPDATE execution_process_repo_states SET after_head_commit=before_head_commit",
        "UPDATE execution_processes SET status='completed',exit_code=0",
        "INSERT INTO execution_stop_claims SELECT id,randomblob(16) FROM execution_processes",
    ] {
        let (service, _) = fixture().await;
        let pool = &service.db.pool;
        sqlx::query(statement).execute(pool).await.unwrap();
        pre_worker::poll(&service).await.unwrap();
        let n: i64 = sqlx::query_scalar("SELECT count(*) FROM pre_worker_failures")
            .fetch_one(pool)
            .await
            .unwrap();
        assert_eq!(n, 0, "{statement}");
    }
}

#[tokio::test]
async fn interrupted_write_cannot_leave_a_receipt_or_consume_input() {
    let (service, _) = fixture().await;
    sqlx::query("CREATE TRIGGER deny_close BEFORE UPDATE OF status ON execution_processes BEGIN SELECT RAISE(ABORT,'fault'); END")
        .execute(&service.db.pool).await.unwrap();
    pre_worker::poll(&service).await.unwrap();
    check(&service, "running").await;
    sqlx::query("DROP TRIGGER deny_close")
        .execute(&service.db.pool)
        .await
        .unwrap();
    pre_worker::poll(&service).await.unwrap();
    check(&service, "failed").await;
}
