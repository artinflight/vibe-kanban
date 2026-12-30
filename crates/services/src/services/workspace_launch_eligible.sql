SELECT EXISTS (
    SELECT 1 FROM workspace_launch_receipts l
    JOIN turn_github_sync_user_queue q ON q.session_id=l.session_id AND q.workspace_id=l.workspace_id
    JOIN sessions s ON s.id=l.session_id AND s.workspace_id=l.workspace_id
    JOIN workspaces w ON w.id=l.workspace_id
    WHERE l.selection=? AND s.id=? AND s.executor=? AND w.archived=0 AND w.worktree_deleted=0
      AND q.state='dispatching' AND json_extract(q.data,'$.workspace_launch')=1
      AND EXISTS (SELECT 1 FROM workspace_repos WHERE workspace_id=w.id)
      AND NOT EXISTS (SELECT 1 FROM execution_processes e JOIN sessions other ON other.id=e.session_id
                      WHERE other.workspace_id=w.id AND (l.execution_id IS NULL OR e.session_id!=s.id
                         OR e.run_reason!='setupscript' OR e.status!='completed' OR e.exit_code IS NOT 0 OR e.dropped!=0))
      AND (l.execution_id IS NULL OR EXISTS(SELECT 1 FROM execution_processes parent
            WHERE parent.id=l.execution_id AND parent.session_id=s.id AND parent.run_reason='setupscript'))
      AND NOT EXISTS (SELECT 1 FROM turn_github_sync_user_queue other WHERE other.workspace_id=w.id AND other.session_id!=s.id)
      AND (l.request_id IS NULL OR EXISTS (
          SELECT 1 FROM issue_workflows i JOIN tasks t ON t.id=i.issue_id
          JOIN projects p ON p.id=t.project_id JOIN local_issue_assignees a ON a.issue_id=t.id
          JOIN local_participants d ON d.id=a.user_id
          WHERE i.request_id=l.request_id AND i.phase='launching' AND i.operation='start' AND i.chat_completed=1
            AND i.session_id=s.id AND i.workspace_id=w.id AND w.task_id=i.issue_id
            AND i.project_id=p.id AND p.archived=0 AND p.remote_project_id IS NULL
            AND a.user_id=i.dot_user_id AND d.username='dot'
            AND COALESCE((SELECT revision FROM workspace_issue_link_revisions WHERE workspace_id=w.id),0)=i.link_revision
            AND NOT EXISTS (SELECT 1 FROM workspace_repos wr WHERE wr.workspace_id=w.id
               AND NOT EXISTS(SELECT 1 FROM project_repos pr WHERE pr.repo_id=wr.repo_id AND pr.project_id=p.id))
      ))
)
