CREATE TABLE stage_workflow_pending_results (
    operation_id TEXT PRIMARY KEY REFERENCES stage_workflow_operations(operation_id),
    body TEXT NOT NULL,
    sha256 TEXT NOT NULL
);
