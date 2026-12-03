CREATE TABLE stage_workflow_clarification_waits (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES stage_workflow_runs(id),
    node_id TEXT NOT NULL,
    stage_session_id TEXT NOT NULL REFERENCES conversation_threads(conversation_id),
    basis_sha256 TEXT NOT NULL,
    configuration_sha256 TEXT NOT NULL,
    due_at INTEGER NOT NULL,
    assumption TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('waiting','cancelled','answered','superseded','launched','blocked'))
);
CREATE UNIQUE INDEX stage_workflow_wait_one_active
    ON stage_workflow_clarification_waits(stage_session_id) WHERE state='waiting';
CREATE INDEX stage_workflow_wait_due
    ON stage_workflow_clarification_waits(due_at,id) WHERE state='waiting';
CREATE INDEX stage_workflow_wait_run
    ON stage_workflow_clarification_waits(run_id,stage_session_id);
