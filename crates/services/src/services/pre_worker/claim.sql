-- The caller holds native admission and has checked the runtime registries.
-- Recheck every persisted prerequisite while acquiring the SQLite write lock.
INSERT INTO pre_worker_failures(execution_id,session_id,workspace_id,input_id,started_at)
SELECT e.id,s.id,w.id,i.id,e.started_at
FROM execution_processes e
JOIN sessions s ON s.id=e.session_id
JOIN workspaces w ON w.id=s.workspace_id
JOIN turn_github_sync_incoming i ON i.session_id=s.id AND i.workspace_id=w.id
WHERE e.id=?1 AND s.id=?2 AND w.id=?3 AND e.created_at=?4
  AND e.run_reason='codingagent' AND e.status='running' AND e.dropped=0
  AND e.started_at=e.created_at AND e.updated_at=e.created_at
  AND julianday(e.created_at)<=julianday('now')
  AND e.exit_code IS NULL AND e.completed_at IS NULL
  AND w.archived=0 AND w.worktree_deleted=0 AND w.container_ref IS NOT NULL
  AND json_extract(e.executor_action,'$.typ.type')='CodingAgentFollowUpRequest'
  AND json_extract(e.executor_action,'$.typ.executor_config.executor')=s.executor
  AND json_extract(e.executor_action,'$.typ.capacity') IS NULL
  AND json_extract(e.executor_action,'$.typ.reset_to_message_id') IS NULL
  AND length(json_extract(e.executor_action,'$.typ.session_id'))>0
  AND i.state='received' AND json_extract(i.data,'$.kind')='follow_up'
  AND json_extract(i.data,'$.payload.retry_process_id') IS NULL
  AND json_extract(i.data,'$.payload.perform_git_reset') IS NOT TRUE
  AND json_type(i.data,'$.payload.prompt')='text'
  AND length(json_extract(i.data,'$.payload.prompt'))>0
  AND json_extract(i.data,'$.payload.prompt')=json_extract(e.executor_action,'$.typ.prompt')
  AND json_extract(i.data,'$.payload.executor_config')=json_extract(e.executor_action,'$.typ.executor_config')
  AND NOT EXISTS (SELECT 1 FROM turn_github_sync_incoming other
      WHERE other.session_id=s.id AND other.id!=i.id AND other.state='received'
        AND json_extract(other.data,'$.payload.prompt')=json_extract(i.data,'$.payload.prompt'))
  AND NOT EXISTS (SELECT 1 FROM pre_worker_failures WHERE input_id=i.id OR execution_id=e.id)
  -- All agents must persist their coding turn before Git admission or spawn.
  AND NOT EXISTS (SELECT 1 FROM coding_agent_turns WHERE execution_process_id=e.id)
  AND NOT EXISTS (SELECT 1 FROM turn_github_sync WHERE execution_process_id=e.id)
  AND NOT EXISTS (SELECT 1 FROM execution_process_logs WHERE execution_id=e.id)
  AND NOT EXISTS (SELECT 1 FROM session_steering_receipts WHERE execution_id=e.id)
  AND NOT EXISTS (SELECT 1 FROM execution_stop_requests WHERE execution_id=e.id)
  AND NOT EXISTS (SELECT 1 FROM execution_stop_claims WHERE execution_id=e.id)
  AND NOT EXISTS (SELECT 1 FROM subagent_jobs j JOIN sessions js ON js.id=j.session_id
      WHERE j.execution_process_id=e.id OR (js.workspace_id=w.id AND j.status NOT IN ('completed','failed')))
  AND NOT EXISTS (SELECT 1 FROM watcher_job_leases
      WHERE execution_id=e.id OR (workspace_id=w.id AND closed_at IS NULL))
  -- Refuse partial starts, other owners, queued replacements and later work.
  AND EXISTS (SELECT 1 FROM workspace_repos WHERE workspace_id=w.id)
  AND NOT EXISTS (SELECT 1 FROM workspace_repos wr LEFT JOIN execution_process_repo_states r
      ON r.repo_id=wr.repo_id AND r.execution_process_id=e.id WHERE wr.workspace_id=w.id
      AND (r.before_head_commit IS NULL OR length(r.before_head_commit) NOT IN (40,64)
        OR r.before_head_commit GLOB '*[^a-f0-9]*' OR r.after_head_commit IS NOT NULL OR r.merge_commit IS NOT NULL))
  AND NOT EXISTS (SELECT 1 FROM execution_process_repo_states r WHERE r.execution_process_id=e.id
      AND NOT EXISTS (SELECT 1 FROM workspace_repos WHERE workspace_id=w.id AND repo_id=r.repo_id))
  AND NOT EXISTS (SELECT 1 FROM execution_processes x JOIN sessions xs ON xs.id=x.session_id
      WHERE xs.workspace_id=w.id AND x.id!=e.id
        AND (x.status='running' OR x.completed_at IS NULL OR julianday(x.completed_at)>=julianday(e.created_at)))
  AND NOT EXISTS (SELECT 1 FROM turn_github_sync_user_queue WHERE workspace_id=w.id)
  AND NOT EXISTS (SELECT 1 FROM storage_alert_attempts WHERE candidate_execution_id=e.id OR execution_id=e.id)
  AND NOT EXISTS (SELECT 1 FROM bounded_worker_attempts WHERE execution=e.id)
  AND NOT EXISTS (SELECT 1 FROM workspace_baseline_acceptance WHERE execution_id=e.id)
  AND NOT EXISTS (SELECT 1 FROM workspace_archive_inputs WHERE execution_id=e.id)
  AND NOT EXISTS (SELECT 1 FROM workspace_launch_receipts WHERE execution_id=e.id)
  AND NOT EXISTS (SELECT 1 FROM issue_workflows WHERE execution_process_id=e.id)
  AND NOT EXISTS (SELECT 1 FROM provider_continuation_receipts
      WHERE execution_id=e.id OR (workspace_id=w.id AND ownership='held'))
  AND NOT EXISTS (SELECT 1 FROM provider_handoff_reservations
      WHERE next_execution_id=e.id OR (workspace_id=w.id AND state!='released'))
  AND NOT EXISTS (SELECT 1 FROM provider_failover_activations WHERE workspace_id=w.id AND state!='released')
