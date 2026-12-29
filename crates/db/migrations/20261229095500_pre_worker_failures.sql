-- No prompts or after-head guesses. One retained input can explain only one
-- failed admission. This receipt confers no authority to submit that input.
CREATE TABLE pre_worker_failures (
    execution_id BLOB PRIMARY KEY NOT NULL,
    session_id BLOB NOT NULL,
    workspace_id BLOB NOT NULL,
    input_id BLOB NOT NULL UNIQUE,
    started_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX pre_worker_failures_workspace ON pre_worker_failures(workspace_id);
CREATE INDEX incoming_session_state ON turn_github_sync_incoming(session_id,state);

-- A cancelled SQLx waiter may have already submitted a statement. If its
-- insert wins, reconciliation sees the turn. If recovery wins, fail the late
-- insert before start_execution_inner can acquire Git or launch a child.
CREATE TRIGGER prevent_late_pre_worker_turn BEFORE INSERT ON coding_agent_turns
WHEN EXISTS (SELECT 1 FROM pre_worker_failures WHERE execution_id=NEW.execution_process_id)
BEGIN
    SELECT RAISE(ABORT, 'Execution already reconciled before worker launch');
END;
