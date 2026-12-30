-- A manual branch, task or repository change invalidates a delayed launch.
-- Compare the persisted selection again under admission after preparation.
SELECT json_object(
    'workspace',hex(w.id),'task',hex(w.task_id),'branch',w.branch,
    'working_dir',s.agent_working_dir,'executor',s.executor,
    'repos',(SELECT json_group_array(json_array(repo_id,target_branch)) FROM (
        SELECT hex(wr.repo_id) AS repo_id,wr.target_branch
        FROM workspace_repos wr WHERE wr.workspace_id=w.id ORDER BY wr.repo_id
    ))
)
FROM sessions s JOIN workspaces w ON w.id=s.workspace_id WHERE s.id=?
