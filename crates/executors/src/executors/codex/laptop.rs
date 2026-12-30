//! A deployment may pin one previously unused Vibe session to the Laptop.
//! Only the server's job identity selects this transport. Profile variables,
//! prompts and routing suggestions cannot request a different execution host.
use super::*;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Pilot {
    project: Uuid,
    repository: String,
    pub(super) commit: String,
    account_fingerprint: String,
    bridge: PathBuf,
}

fn hold(reason: &str) -> ExecutorError {
    std::io::Error::other(format!("Laptop Codex pilot held: {reason}")).into()
}

impl Pilot {
    // Vibe allocates workspace and session UUIDs *inside* the atomic start.
    // Resolve one preselected request from the writer's own immutable receipt.
    // No pin means no additional database work. Never consult profile variables.
    pub async fn for_session(
        pool: &sqlx::SqlitePool,
        workspace: Uuid,
        session: Uuid,
    ) -> Result<Option<Self>, ExecutorError> {
        let Some(value) = std::env::var_os("VK_CODEX_LAPTOP_PILOT") else {
            return Ok(None);
        };
        Self::select(&value.to_string_lossy(), pool, workspace, session).await
    }

    async fn select(
        value: &str,
        pool: &sqlx::SqlitePool,
        workspace: Uuid,
        session: Uuid,
    ) -> Result<Option<Self>, ExecutorError> {
        let (owner, json) = value.split_once('=').unwrap_or((value, ""));
        let Ok(request) = Uuid::parse_str(owner) else {
            return Ok(None);
        };
        // A mismatched link must hold the selected session, never reclassify
        // it as an ordinary server turn. Other sessions still use normal lanes.
        let receipt: Option<(Uuid, Uuid, bool)> = sqlx::query_as(
            "SELECT i.workspace_id, i.project_id,
                i.operation='start' AND i.chat_completed=1
                AND i.phase IN ('launching','started')
                AND EXISTS (SELECT 1 FROM sessions s
                  JOIN workspaces w ON w.id=s.workspace_id
                  JOIN tasks t ON t.id=w.task_id
                  WHERE s.id=i.session_id AND s.executor='CODEX'
                    AND w.id=i.workspace_id AND t.id=i.issue_id AND t.project_id=i.project_id
                    AND COALESCE((SELECT revision FROM workspace_issue_link_revisions
                                  WHERE workspace_id=w.id),0)=i.link_revision)
             FROM issue_workflows i WHERE i.request_id=? AND i.session_id=?",
        )
        .bind(request)
        .bind(session)
        .fetch_optional(pool)
        .await
        .map_err(|_| hold("workflow identity unavailable"))?;
        let Some((actual, project, eligible)) = receipt else {
            return Ok(None);
        };
        let pin: Self = serde_json::from_str(json).map_err(|_| hold("invalid pin"))?;
        if !eligible || workspace != actual || project != pin.project || request.is_nil() {
            return Err(hold("workflow ownership changed"));
        }
        let repos: Vec<Option<String>> = sqlx::query_scalar(
            "SELECT r.path FROM workspace_repos wr LEFT JOIN repos r ON r.id=wr.repo_id
             WHERE wr.workspace_id=? LIMIT 2",
        )
        .bind(workspace)
        .fetch_all(pool)
        .await
        .map_err(|_| hold("repository unavailable"))?;
        if !matches!(repos.as_slice(), [Some(path)] if path == &pin.repository) {
            return Err(hold("pilot repository changed"));
        }
        Ok(Some(pin))
    }

    pub(super) async fn for_job(env: &ExecutionEnv) -> Result<Option<Self>, ExecutorError> {
        match &env.job_admission {
            Some(job) => Self::for_session(&job.pool, job.workspace, job.session).await,
            None => Ok(None),
        }
    }

    pub(super) fn command(
        &self,
        codex: &Codex,
        env: &ExecutionEnv,
        cwd: &Path,
    ) -> Result<Vec<String>, ExecutorError> {
        let job = env
            .job_admission
            .as_ref()
            .ok_or_else(|| hold("missing job"))?;
        let [repo] = &env.repo_context.repo_paths()[..] else {
            return Err(hold("one repository required"));
        };
        let (Some(model), false) = resolve_model(codex.model.as_deref()) else {
            return Err(hold("explicit standard model required"));
        };
        let effort = codex
            .model_reasoning_effort
            .as_ref()
            .ok_or_else(|| hold("explicit reasoning effort required"))?;
        let root = env.repo_context.workspace_root.canonicalize()?;
        if !systemd_run::enabled()
            || repo.canonicalize()?.parent() != Some(root.as_path())
            || repo.is_symlink()
            || env.capacity.is_some()
            || env.original_worker.is_some()
            || codex.profile.is_some()
            || codex.cmd.base_command_override.is_some()
            || codex.cmd.additional_params.is_some()
            || codex.cmd.env.is_some()
            || codex.oss.unwrap_or(false)
            || codex
                .model_provider
                .as_deref()
                .is_some_and(|p| p != "openai")
            || !(codex.plan || codex.sandbox == Some(SandboxMode::ReadOnly))
            || cwd.canonicalize()? != repo.canonicalize()?
            || !self.bridge.is_absolute()
        {
            return Err(hold(
                "requires ordinary read-only chat at the repository root with the standard launcher",
            ));
        }
        Ok(vec![
            "-I".into(),
            self.bridge
                .to_str()
                .ok_or_else(|| hold("invalid bridge"))?
                .into(),
            "relay".into(),
            job.workspace.to_string(),
            job.session.to_string(),
            job.execution.to_string(),
            repo.to_str()
                .ok_or_else(|| hold("invalid repository"))?
                .into(),
            env.get("VK_WORKSPACE_BRANCH")
                .ok_or_else(|| hold("missing branch"))?
                .clone(),
            self.commit.clone(),
            self.account_fingerprint.clone(),
            model.to_owned(),
            effort.as_ref().to_string(),
        ])
    }
}

pub(super) fn eight_distinct_turns(
    laptop: &str,
    before: &HashMap<Uuid, String>,
    after: &HashMap<Uuid, String>,
) -> bool {
    before.len() == 8
        && before == after
        && before
            .values()
            .collect::<std::collections::HashSet<_>>()
            .len()
            == 8
        && before.values().all(|id| !id.is_empty() && id != laptop)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn overlap_requires_eight_stable_distinct_other_native_turns() {
        let mut server = HashMap::new();
        for i in 0..8 {
            assert!(!eight_distinct_turns("laptop", &server, &server));
            server.insert(Uuid::new_v4(), i.to_string());
        }
        assert!(eight_distinct_turns("laptop", &server, &server));
        assert!(!eight_distinct_turns("1", &server, &server));
        let mut changed = server.clone();
        *changed.values_mut().find(|id| id.as_str() == "1").unwrap() = "other".to_string();
        assert!(!eight_distinct_turns("laptop", &server, &changed));
        *changed
            .values_mut()
            .find(|id| id.as_str() == "other")
            .unwrap() = "2".to_string();
        assert!(!eight_distinct_turns("laptop", &changed, &changed));
    }

    #[tokio::test]
    async fn only_the_atomic_request_can_select_the_exact_owned_session() {
        let pool = sqlx::sqlite::SqlitePoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        sqlx::raw_sql("
            CREATE TABLE issue_workflows(request_id,workspace_id,session_id,project_id,issue_id,operation,chat_completed,phase,link_revision);
            CREATE TABLE sessions(id,workspace_id,executor);
            CREATE TABLE workspaces(id,task_id);
            CREATE TABLE tasks(id,project_id);
            CREATE TABLE workspace_issue_link_revisions(workspace_id,revision);
            CREATE TABLE workspace_repos(workspace_id,repo_id);
            CREATE TABLE repos(id,path);
            INSERT INTO repos VALUES(1,'/fixture');
        ").execute(&pool).await.unwrap();
        let [request, workspace, session, project] = std::array::from_fn(|_| Uuid::new_v4());
        let config = serde_json::json!({
            "project":project,"repository":"/fixture","commit":"test",
            "account_fingerprint":"test","bridge":"/bridge.py"
        });
        let pin = format!("{request}={config}");
        let select = || Pilot::select(&pin, &pool, workspace, session);
        assert!(select().await.unwrap().is_none());
        sqlx::query("INSERT INTO issue_workflows VALUES(?,?,?,?,1,'start',1,'launching',0)")
            .bind(request)
            .bind(workspace)
            .bind(session)
            .bind(project)
            .execute(&pool)
            .await
            .unwrap();
        sqlx::query("INSERT INTO sessions VALUES(?,?,'CODEX')")
            .bind(session)
            .bind(workspace)
            .execute(&pool)
            .await
            .unwrap();
        sqlx::query("INSERT INTO workspaces VALUES(?,1)")
            .bind(workspace)
            .execute(&pool)
            .await
            .unwrap();
        sqlx::query("INSERT INTO tasks VALUES(1,?)")
            .bind(project)
            .execute(&pool)
            .await
            .unwrap();
        sqlx::query("INSERT INTO workspace_repos VALUES(?,1)")
            .bind(workspace)
            .execute(&pool)
            .await
            .unwrap();
        assert!(select().await.unwrap().is_some());
        assert!(
            Pilot::select(&pin, &pool, workspace, Uuid::new_v4())
                .await
                .unwrap()
                .is_none()
        );
        assert!(
            Pilot::select(&pin, &pool, Uuid::new_v4(), session)
                .await
                .is_err()
        );
        assert!(
            Pilot::select(&format!("{request}={{"), &pool, workspace, session)
                .await
                .is_err()
        );
        sqlx::query("UPDATE issue_workflows SET phase='started'")
            .execute(&pool)
            .await
            .unwrap();
        assert!(select().await.unwrap().is_some());
        sqlx::query("UPDATE repos SET path='/other'")
            .execute(&pool)
            .await
            .unwrap();
        assert!(select().await.is_err());
        sqlx::query("UPDATE repos SET path='/fixture'")
            .execute(&pool)
            .await
            .unwrap();
        sqlx::query("INSERT INTO workspace_issue_link_revisions VALUES(?,1)")
            .bind(workspace)
            .execute(&pool)
            .await
            .unwrap();
        assert!(select().await.is_err());
        let mut env = ExecutionEnv::new(Default::default(), false, String::new());
        env.insert("VK_CODEX_LAPTOP_PILOT", pin);
        assert!(Pilot::for_job(&env).await.unwrap().is_none());
    }
}
