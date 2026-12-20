#![allow(clippy::collapsible_if)]

use std::collections::HashMap;

use axum::{Json, extract::State, response::Json as ResponseJson};
use db::models::{
    execution_process::ExecutionProcess,
    project::Project,
    requests::{
        CreateAndStartWorkspaceRequest, CreateWorkspaceApiRequest, LinkedIssueInfo,
        WorkspaceRepoInput,
    },
    scratch::DraftFollowUpData,
    session::{CreateSession, Session},
    task::Task,
    workspace::{CreateWorkspace, Workspace},
};
use deployment::Deployment;
use services::services::{admission, container::ContainerService, workspace_launch};
use sha2::{Digest, Sha256};
use sqlx::Error as SqlxError;
use utils::response::ApiResponse;
use uuid::Uuid;

use crate::{
    DeploymentImpl,
    error::ApiError,
    routes::workspaces::attachments::{
        ImportedIssueAttachment, import_issue_attachments_from_remote,
    },
};

pub(crate) async fn create_workspace_record(
    deployment: &DeploymentImpl,
    name: Option<String>,
    linked_issue: Option<&LinkedIssueInfo>,
) -> Result<Workspace, ApiError> {
    create_workspace_with_id(deployment, name, linked_issue, Uuid::new_v4()).await
}

async fn create_workspace_with_id(
    deployment: &DeploymentImpl,
    name: Option<String>,
    linked_issue: Option<&LinkedIssueInfo>,
    workspace_id: Uuid,
) -> Result<Workspace, ApiError> {
    let branch_label = name
        .as_deref()
        .filter(|branch_label| !branch_label.is_empty())
        .unwrap_or("workspace");
    let git_branch_name = deployment
        .container()
        .git_branch_from_workspace(&workspace_id, branch_label)
        .await;

    let workspace = Workspace::create(
        &deployment.db().pool,
        &CreateWorkspace {
            branch: git_branch_name,
            name: name.filter(|workspace_name| !workspace_name.is_empty()),
        },
        workspace_id,
    )
    .await?;

    if let Some(task_id) = resolve_local_linked_issue_task_id(deployment, linked_issue).await? {
        Workspace::update_task_id(&deployment.db().pool, workspace_id, Some(task_id)).await?;
        return Workspace::find_by_id(&deployment.db().pool, workspace_id)
            .await?
            .ok_or_else(|| {
                ApiError::BadRequest("Workspace was created but could not be reloaded".to_string())
            });
    }

    Ok(workspace)
}

async fn resolve_local_linked_issue_task_id(
    deployment: &DeploymentImpl,
    linked_issue: Option<&LinkedIssueInfo>,
) -> Result<Option<Uuid>, ApiError> {
    let Some(linked_issue) = linked_issue else {
        return Ok(None);
    };

    let project =
        match Project::find_by_id(&deployment.db().pool, linked_issue.remote_project_id).await {
            Ok(project) => project,
            Err(SqlxError::RowNotFound) => return Ok(None),
            Err(e) => return Err(e.into()),
        };

    if project.remote_project_id.is_some() {
        return Ok(None);
    }

    let task = match Task::find_by_id(&deployment.db().pool, linked_issue.issue_id).await {
        Ok(task) => task,
        Err(SqlxError::RowNotFound) => return Ok(None),
        Err(e) => return Err(e.into()),
    };

    Ok(task
        .filter(|task| task.project_id == linked_issue.remote_project_id)
        .map(|task| task.id))
}

async fn ensure_local_linked_issue_task_id(
    deployment: &DeploymentImpl,
    workspace_id: Uuid,
    linked_issue: Option<&LinkedIssueInfo>,
) -> Result<Option<Uuid>, ApiError> {
    const MAX_ATTEMPTS: usize = 8;
    const RETRY_DELAY_MS: u64 = 250;

    for attempt in 0..MAX_ATTEMPTS {
        if let Some(task_id) = resolve_local_linked_issue_task_id(deployment, linked_issue).await? {
            Workspace::update_task_id(&deployment.db().pool, workspace_id, Some(task_id)).await?;
            return Ok(Some(task_id));
        }

        if attempt + 1 < MAX_ATTEMPTS {
            tokio::time::sleep(tokio::time::Duration::from_millis(RETRY_DELAY_MS)).await;
        }
    }

    Ok(None)
}

fn unique_matching_task_id<'a>(
    tasks: impl IntoIterator<Item = (Uuid, &'a str)>,
    workspace_name: &str,
) -> Option<Uuid> {
    let mut matching_task_ids = Vec::new();
    for (task_id, title) in tasks {
        if title.trim() == workspace_name && !matching_task_ids.contains(&task_id) {
            matching_task_ids.push(task_id);
        }
    }

    match matching_task_ids.as_slice() {
        [task_id] => Some(*task_id),
        [] => None,
        _ => {
            tracing::warn!(
                "Could not infer local issue link for workspace {:?}: {} matching tasks",
                workspace_name,
                matching_task_ids.len()
            );
            None
        }
    }
}

async fn infer_local_linked_issue_task_id_from_repos(
    deployment: &DeploymentImpl,
    repos: &[WorkspaceRepoInput],
    workspace_name: Option<&str>,
) -> Result<Option<Uuid>, ApiError> {
    let Some(workspace_name) = workspace_name
        .map(str::trim)
        .filter(|name| !name.is_empty())
    else {
        return Ok(None);
    };

    let mut project_ids = Vec::new();
    for repo in repos {
        let linked_project_ids = sqlx::query_scalar::<_, Uuid>(
            r#"SELECT project_id
               FROM project_repos
               WHERE repo_id = ?"#,
        )
        .bind(repo.repo_id)
        .fetch_all(&deployment.db().pool)
        .await?;

        for project_id in linked_project_ids {
            if !project_ids.contains(&project_id) {
                project_ids.push(project_id);
            }
        }
    }

    let mut matching_tasks = Vec::new();
    for project_id in project_ids {
        let project = match Project::find_by_id(&deployment.db().pool, project_id).await {
            Ok(project) => project,
            Err(SqlxError::RowNotFound) => continue,
            Err(e) => return Err(e.into()),
        };

        if project.remote_project_id.is_some() {
            continue;
        }

        for task in Task::find_by_project(&deployment.db().pool, project_id).await? {
            matching_tasks.push((task.id, task.title));
        }
    }

    Ok(unique_matching_task_id(
        matching_tasks
            .iter()
            .map(|(task_id, title)| (*task_id, title.as_str())),
        workspace_name,
    ))
}

pub async fn create_workspace(
    State(deployment): State<DeploymentImpl>,
    Json(payload): Json<CreateWorkspaceApiRequest>,
) -> Result<ResponseJson<ApiResponse<Workspace>>, ApiError> {
    let workspace = create_workspace_record(&deployment, payload.name, None).await?;

    deployment
        .track_if_analytics_allowed(
            "workspace_created",
            serde_json::json!({
                "workspace_id": workspace.id.to_string(),
            }),
        )
        .await;

    Ok(ResponseJson(ApiResponse::success(workspace)))
}

fn normalize_prompt(prompt: &str) -> Option<String> {
    let trimmed = prompt.trim();
    if trimmed.is_empty() {
        None
    } else {
        Some(trimmed.to_string())
    }
}

fn escape_markdown_label(label: &str) -> String {
    let mut escaped = String::with_capacity(label.len());
    for ch in label.chars() {
        if matches!(ch, '[' | ']' | '\\') {
            escaped.push('\\');
        }
        escaped.push(ch);
    }
    escaped
}

fn build_workspace_attachment_markdown(
    file: &ImportedIssueAttachment,
    label: &str,
    uses_image_markdown: bool,
) -> String {
    let path = format!(".vibe-attachments/{}", file.file.file_path);
    let normalized_label = if label.trim().is_empty() {
        file.file.original_name.as_str()
    } else {
        label
    };
    let escaped_label = escape_markdown_label(normalized_label);

    if uses_image_markdown {
        format!("![{}]({})", escaped_label, path)
    } else {
        format!("[{}]({})", escaped_label, path)
    }
}

struct ParsedAttachmentMarkdown<'a> {
    attachment_id: Uuid,
    label: &'a str,
    uses_image_markdown: bool,
    end: usize,
}

fn find_unescaped_char(haystack: &str, target: char) -> Option<usize> {
    let mut escaped = false;

    for (index, ch) in haystack.char_indices() {
        if escaped {
            escaped = false;
            continue;
        }

        if ch == '\\' {
            escaped = true;
            continue;
        }

        if ch == target {
            return Some(index);
        }
    }

    None
}

fn parse_attachment_markdown_at(
    prompt: &str,
    start: usize,
) -> Option<ParsedAttachmentMarkdown<'_>> {
    let rest = prompt.get(start..)?;
    let (uses_image_markdown, label_start_offset) = if rest.starts_with("![") {
        (true, 2)
    } else if rest.starts_with('[') {
        (false, 1)
    } else {
        return None;
    };

    let label_rest = rest.get(label_start_offset..)?;
    let label_end_offset = find_unescaped_char(label_rest, ']')?;
    let label = &label_rest[..label_end_offset];

    let after_label = label_rest.get(label_end_offset + 1..)?;
    let attachment_prefix = "(attachment://";
    if !after_label.starts_with(attachment_prefix) {
        return None;
    }

    let attachment_id_start =
        start + label_start_offset + label_end_offset + 1 + attachment_prefix.len();
    let attachment_id_rest = prompt.get(attachment_id_start..)?;
    let attachment_id_end_offset = attachment_id_rest.find(')')?;
    let attachment_id = Uuid::parse_str(&attachment_id_rest[..attachment_id_end_offset]).ok()?;

    Some(ParsedAttachmentMarkdown {
        attachment_id,
        label,
        uses_image_markdown,
        end: attachment_id_start + attachment_id_end_offset + 1,
    })
}

fn rewrite_imported_issue_attachments_markdown(
    prompt: &str,
    imported_attachments: &[ImportedIssueAttachment],
) -> String {
    if imported_attachments.is_empty() {
        return prompt.to_string();
    }

    let imported_by_attachment_id = imported_attachments
        .iter()
        .map(|attachment| (attachment.attachment_id, attachment))
        .collect::<HashMap<_, _>>();
    let mut rewritten = String::with_capacity(prompt.len());
    let mut index = 0;

    while index < prompt.len() {
        if let Some(parsed) = parse_attachment_markdown_at(prompt, index)
            && let Some(attachment) = imported_by_attachment_id.get(&parsed.attachment_id)
        {
            rewritten.push_str(&build_workspace_attachment_markdown(
                attachment,
                parsed.label,
                parsed.uses_image_markdown,
            ));
            index = parsed.end;
            continue;
        }

        let Some(ch) = prompt[index..].chars().next() else {
            break;
        };
        rewritten.push(ch);
        index += ch.len_utf8();
    }

    rewritten
}

#[derive(serde::Serialize)]
pub struct WorkspaceStartResult {
    workspace: Workspace,
    session_id: Uuid,
    execution_process: Option<ExecutionProcess>,
    launch: Option<workspace_launch::LaunchStatus>,
}

pub async fn create_and_start_workspace(
    State(deployment): State<DeploymentImpl>,
    headers: axum::http::HeaderMap,
    Json(payload): Json<CreateAndStartWorkspaceRequest>,
) -> Result<ResponseJson<ApiResponse<WorkspaceStartResult>>, ApiError> {
    let key = headers
        .get("idempotency-key")
        .map(|header| {
            header
                .to_str()
                .ok()
                .and_then(|s| Uuid::parse_str(s).ok())
                .filter(|id| !id.is_nil())
                .ok_or_else(|| {
                    ApiError::BadRequest("Idempotency-Key must be a nonzero UUID".into())
                })
        })
        .transpose()?;
    tokio::spawn(create_and_start(deployment, payload, key))
        .await
        .map_err(|_| {
            ApiError::BadGateway(
                "Workspace start interrupted. Check the workspace list before resubmitting.".into(),
            )
        })?
}

async fn create_and_start(
    deployment: DeploymentImpl,
    payload: CreateAndStartWorkspaceRequest,
    key: Option<Uuid>,
) -> Result<ResponseJson<ApiResponse<WorkspaceStartResult>>, ApiError> {
    let fingerprint = format!(
        "{:x}",
        Sha256::digest(
            serde_json::to_vec(&payload)
                .map_err(|_| ApiError::BadRequest("Invalid start request".into()))?
        )
    );
    let CreateAndStartWorkspaceRequest {
        name,
        repos,
        linked_issue,
        executor_config,
        prompt,
        attachment_ids,
    } = payload;
    let workspace_name_for_link = name.clone();

    let mut workspace_prompt = normalize_prompt(&prompt).ok_or_else(|| {
        ApiError::BadRequest(
            "A workspace prompt is required. Provide a non-empty `prompt`.".to_string(),
        )
    })?;

    if repos.is_empty() {
        return Err(ApiError::BadRequest(
            "At least one repository is required".to_string(),
        ));
    }

    let workspace_id = Uuid::new_v4();
    let pool = &deployment.db().pool;
    if let Some(key) = key
        && let Some((hash, existing)) =
            workspace_launch::reserve_native(pool, key, &fingerprint, workspace_id).await?
    {
        if hash != fingerprint {
            return Err(ApiError::Conflict("Workspace start request changed".into()));
        }
        let session_id:Uuid=sqlx::query_scalar(
            "SELECT session_id FROM workspace_launch_receipts WHERE workspace_id=?"
        ).bind(existing).fetch_optional(pool).await?.ok_or_else(||{
            ApiError::Conflict(format!(
                "Workspace {existing} creation is incomplete. Check its repositories and session before intervening. Do not resubmit under another key."
            ))
        })?;
        let workspace = Workspace::find_by_id(pool, existing)
            .await?
            .ok_or_else(|| ApiError::Conflict("Original workspace no longer available".into()))?;
        let launch = workspace_launch::status(pool, session_id).await?;
        let execution_process = match launch.as_ref().and_then(|r| r.execution_id) {
            Some(id) => ExecutionProcess::find_by_id(pool, id).await?,
            None => None,
        };
        return Ok(ResponseJson(ApiResponse::success(WorkspaceStartResult {
            workspace,
            session_id,
            execution_process,
            launch,
        })));
    }

    let mut managed_workspace = deployment
        .workspace_manager()
        .load_managed_workspace(
            create_workspace_with_id(&deployment, name, linked_issue.as_ref(), workspace_id)
                .await?,
        )
        .await?;

    if linked_issue.is_some()
        && managed_workspace.workspace.task_id.is_none()
        && ensure_local_linked_issue_task_id(
            &deployment,
            managed_workspace.workspace.id,
            linked_issue.as_ref(),
        )
        .await?
        .is_some()
    {
        managed_workspace = deployment
            .workspace_manager()
            .load_managed_workspace(managed_workspace.workspace.clone())
            .await?;
    }

    for repo in &repos {
        managed_workspace
            .add_repository(repo, deployment.git())
            .await
            .map_err(ApiError::from)?;
    }

    if managed_workspace.workspace.task_id.is_none()
        && let Some(task_id) = infer_local_linked_issue_task_id_from_repos(
            &deployment,
            &repos,
            workspace_name_for_link.as_deref(),
        )
        .await?
    {
        Workspace::update_task_id(
            &deployment.db().pool,
            managed_workspace.workspace.id,
            Some(task_id),
        )
        .await?;
        managed_workspace = deployment
            .workspace_manager()
            .load_managed_workspace(managed_workspace.workspace.clone())
            .await?;
    }

    if let Some(ids) = &attachment_ids {
        managed_workspace.associate_attachments(ids).await?;
    }

    if let Some(linked_issue) = &linked_issue
        && let Ok(client) = deployment.remote_client()
    {
        match import_issue_attachments_from_remote(
            &client,
            deployment.file(),
            linked_issue.issue_id,
        )
        .await
        {
            Ok(imported_attachments) if !imported_attachments.is_empty() => {
                let imported_ids = imported_attachments
                    .iter()
                    .map(|imported| imported.file.id)
                    .collect::<Vec<_>>();

                if let Err(e) = managed_workspace.associate_attachments(&imported_ids).await {
                    tracing::warn!("Failed to associate imported files with workspace: {}", e);
                }

                workspace_prompt = rewrite_imported_issue_attachments_markdown(
                    &workspace_prompt,
                    &imported_attachments,
                );

                tracing::info!(
                    "Imported {} files from issue {}",
                    imported_ids.len(),
                    linked_issue.issue_id
                );
            }
            Ok(_) => {}
            Err(e) => {
                tracing::warn!(
                    "Failed to import issue attachments for issue {}: {}",
                    linked_issue.issue_id,
                    e
                );
            }
        }
    }

    let workspace = managed_workspace.workspace.clone();
    tracing::info!("Created workspace {}", workspace.id);

    let queue = deployment.queued_message_service();
    let (session_id, execution_process) = admission::owner(workspace.id, async {
        let session = Session::create(
            pool,
            &CreateSession {
                executor: Some(executor_config.executor.to_string()),
                name: None,
            },
            Uuid::new_v4(),
            workspace.id,
        )
        .await?;
        if !workspace_launch::accept(
            pool,
            queue,
            &session,
            DraftFollowUpData {
                message: workspace_prompt,
                executor_config: executor_config.clone(),
            },
            None,
        )
        .await?
        {
            return Err(ApiError::Conflict(
                "Workspace already has pending input".into(),
            ));
        }
        let process = workspace_launch::dispatch(deployment.container(), queue, session.id).await?;
        Ok::<_, ApiError>((session.id, process))
    })
    .await?;
    let launch = workspace_launch::status(pool, session_id).await?;
    deployment
        .track_if_analytics_allowed(
            if execution_process.is_some() {
                "workspace_created_and_started"
            } else {
                "workspace_launch_pending"
            },
            serde_json::json!({
                "executor": &executor_config.executor,
                "variant": &executor_config.variant,
                "workspace_id": workspace.id.to_string(),
            }),
        )
        .await;

    Ok(ResponseJson(ApiResponse::success(WorkspaceStartResult {
        workspace,
        session_id,
        launch,
        execution_process,
    })))
}

#[cfg(test)]
mod tests {
    use chrono::Utc;
    use db::models::file::File;
    use uuid::Uuid;

    use super::{
        ImportedIssueAttachment, rewrite_imported_issue_attachments_markdown,
        unique_matching_task_id,
    };

    fn imported_file(
        attachment_id: Uuid,
        original_name: &str,
        file_path: &str,
        mime_type: Option<&str>,
    ) -> ImportedIssueAttachment {
        ImportedIssueAttachment {
            attachment_id,
            file: File {
                id: Uuid::new_v4(),
                file_path: file_path.to_string(),
                original_name: original_name.to_string(),
                mime_type: mime_type.map(str::to_string),
                size_bytes: 123,
                hash: "hash".to_string(),
                created_at: Utc::now(),
                updated_at: Utc::now(),
            },
        }
    }

    #[test]
    fn infers_exactly_one_matching_local_issue_title() {
        let task_id = Uuid::new_v4();
        let tasks = vec![
            (Uuid::new_v4(), "Other issue"),
            (task_id, "OSTP::Deploy Ops Pb"),
        ];

        assert_eq!(
            unique_matching_task_id(tasks, "OSTP::Deploy Ops Pb"),
            Some(task_id)
        );
    }

    #[test]
    fn does_not_infer_ambiguous_local_issue_titles() {
        let tasks = vec![
            (Uuid::new_v4(), "OSTP::Deploy Ops Pb"),
            (Uuid::new_v4(), "OSTP::Deploy Ops Pb"),
        ];

        assert_eq!(unique_matching_task_id(tasks, "OSTP::Deploy Ops Pb"), None);
    }

    #[test]
    fn rewrites_imported_non_image_attachment_links() {
        let attachment_id = Uuid::new_v4();
        let prompt = format!("[proposal.pdf](attachment://{})", attachment_id);
        let imported = vec![imported_file(
            attachment_id,
            "proposal.pdf",
            "abc_proposal.pdf",
            Some("application/pdf"),
        )];

        let rewritten = rewrite_imported_issue_attachments_markdown(&prompt, &imported);

        assert_eq!(
            rewritten,
            "[proposal.pdf](.vibe-attachments/abc_proposal.pdf)"
        );
    }

    #[test]
    fn preserves_authored_image_markdown_for_imported_images() {
        let attachment_id = Uuid::new_v4();
        let prompt = format!("![diagram.png](attachment://{})", attachment_id);
        let imported = vec![imported_file(
            attachment_id,
            "diagram.png",
            "xyz_diagram.png",
            Some("image/png"),
        )];

        let rewritten = rewrite_imported_issue_attachments_markdown(&prompt, &imported);

        assert_eq!(
            rewritten,
            "![diagram.png](.vibe-attachments/xyz_diagram.png)"
        );
    }

    #[test]
    fn preserves_authored_link_markdown_for_imported_images() {
        let attachment_id = Uuid::new_v4();
        let prompt = format!("[diagram.png](attachment://{})", attachment_id);
        let imported = vec![imported_file(
            attachment_id,
            "diagram.png",
            "xyz_diagram.png",
            Some("image/png"),
        )];

        let rewritten = rewrite_imported_issue_attachments_markdown(&prompt, &imported);

        assert_eq!(
            rewritten,
            "[diagram.png](.vibe-attachments/xyz_diagram.png)"
        );
    }

    #[test]
    fn preserves_authored_image_markdown_for_imported_non_images() {
        let attachment_id = Uuid::new_v4();
        let prompt = format!("![proposal.pdf](attachment://{})", attachment_id);
        let imported = vec![imported_file(
            attachment_id,
            "proposal.pdf",
            "abc_proposal.pdf",
            Some("application/pdf"),
        )];

        let rewritten = rewrite_imported_issue_attachments_markdown(&prompt, &imported);

        assert_eq!(
            rewritten,
            "![proposal.pdf](.vibe-attachments/abc_proposal.pdf)"
        );
    }

    #[test]
    fn leaves_unknown_attachment_references_unchanged() {
        let prompt = format!("[proposal.pdf](attachment://{})", Uuid::new_v4());
        let imported = vec![imported_file(
            Uuid::new_v4(),
            "proposal.pdf",
            "abc_proposal.pdf",
            Some("application/pdf"),
        )];

        let rewritten = rewrite_imported_issue_attachments_markdown(&prompt, &imported);

        assert_eq!(rewritten, prompt);
    }

    #[test]
    fn rewrites_multiple_attachments_and_leaves_other_links_alone() {
        let image_attachment_id = Uuid::new_v4();
        let file_attachment_id = Uuid::new_v4();
        let prompt = format!(
            "See [doc.pdf](attachment://{}) and ![shot.png](attachment://{}). https://example.com",
            file_attachment_id, image_attachment_id
        );
        let imported = vec![
            imported_file(
                file_attachment_id,
                "doc.pdf",
                "doc_file.pdf",
                Some("application/pdf"),
            ),
            imported_file(
                image_attachment_id,
                "shot.png",
                "shot_file.png",
                Some("image/png"),
            ),
        ];

        let rewritten = rewrite_imported_issue_attachments_markdown(&prompt, &imported);

        assert_eq!(
            rewritten,
            "See [doc.pdf](.vibe-attachments/doc_file.pdf) and ![shot.png](.vibe-attachments/shot_file.png). https://example.com"
        );
    }
}
