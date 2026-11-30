WITH RECURSIVE lineage(id) AS (
    SELECT workspace_id FROM sessions WHERE id = ?1
    UNION
    SELECT t.parent_workspace_id FROM lineage l
    JOIN workspaces w ON w.id = l.id JOIN tasks t ON t.id = w.task_id
    WHERE t.parent_workspace_id IS NOT NULL
), owners AS (
    SELECT l.id, p.id AS project FROM lineage l
    JOIN workspaces w ON w.id=l.id JOIN tasks t ON t.id=w.task_id
    JOIN projects p ON p.id=t.project_id
    UNION
    SELECT l.id, p.id FROM lineage l JOIN workspace_repos wr ON wr.workspace_id=l.id
    JOIN project_repos pr ON pr.repo_id=wr.repo_id JOIN projects p ON p.id=pr.project_id
)
SELECT DISTINCT owners.project FROM lineage LEFT JOIN owners ON owners.id=lineage.id
