ALTER TABLE stage_workflow_clarification_waits
    ADD COLUMN mode TEXT NOT NULL DEFAULT 'declared' CHECK(mode IN ('declared','model'));

CREATE TABLE stage_workflow_clarification_proposals (
    wait_id TEXT PRIMARY KEY REFERENCES stage_workflow_clarification_waits(id),
    worker TEXT NOT NULL,
    input_sha256 TEXT NOT NULL,
    body TEXT,
    sha256 TEXT,
    CHECK ((body IS NULL AND sha256 IS NULL) OR (body IS NOT NULL AND sha256 IS NOT NULL))
);
