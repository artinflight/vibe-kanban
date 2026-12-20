-- Only new, explicitly authorized starts acquire a receipt. Never backfill an
-- old reservation or try to reconstruct its prompt from an issue description.
-- Input lives in the existing user queue. Keep diagnostics after consumption.
CREATE TABLE workspace_launch_receipts (
    session_id BLOB PRIMARY KEY NOT NULL,
    workspace_id BLOB NOT NULL UNIQUE,
    request_id BLOB UNIQUE,
    state TEXT NOT NULL CHECK(state IN
       ('pending','capacity','retrying','dispatching','setup','started','failed','review','cancelled')),
    detail TEXT NOT NULL,
    selection TEXT NOT NULL,
    last_blocker TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    execution_id BLOB,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Native clients may retry a lost response with the same key. This identity
-- survives even an interrupted workspace construction or explicit deletion.
CREATE TABLE native_workspace_start_requests (
    request_id BLOB PRIMARY KEY NOT NULL,
    request_hash TEXT NOT NULL,
    workspace_id BLOB UNIQUE NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
