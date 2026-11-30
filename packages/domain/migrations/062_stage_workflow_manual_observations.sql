CREATE TABLE stage_workflow_manual_observations (
    sequence INTEGER PRIMARY KEY,
    operation_id TEXT NOT NULL UNIQUE,
    run_id TEXT NOT NULL REFERENCES stage_workflow_runs(id),
    stage_session_id TEXT NOT NULL REFERENCES stage_workflow_children(conversation_id),
    input_sha256 TEXT NOT NULL,
    case_id TEXT NOT NULL,
    action_id TEXT NOT NULL,
    receipt_sha256 TEXT NOT NULL
);
CREATE INDEX stage_workflow_manual_observation_scope
    ON stage_workflow_manual_observations(run_id,stage_session_id,input_sha256,sequence);
