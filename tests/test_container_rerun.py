"""Check durable container starts independently of the workflow executor."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import json

import pytest

from packages.dynamic_workflow import stage_suite, stage_workspace
from packages.dynamic_workflow.stage_contracts import CONTRACT_VERSION
from test_container_workflow_rerun import IMAGE, PLAN


@pytest.fixture
def configured_suite(tmp_path, monkeypatch):
    monkeypatch.setattr(stage_suite, "_admin", lambda: ("docker", IMAGE))
    monkeypatch.setattr(stage_suite, "_image", lambda *_: None)
    monkeypatch.setattr(stage_suite, "_owned_cleanup", lambda *_: True)
    case = {"id": "TC-1", "actions": [PLAN]}
    ctx = {
        "_data_dir": tmp_path, "kind": "testing", "project_id": "p", "run_id": "r",
        "stage_session_id": "testing", "operation_id": "observe",
        "capabilities": {"tools": ["run_check"]}, "contract_version": CONTRACT_VERSION,
        "approved_by_kind": {"cases": {"items": [case]}},
    }
    return ctx, case


def execute(ctx):
    return stage_suite.run_suite(ctx, "TC-1", PLAN["argv"], PLAN["timeout_seconds"])


def current(ctx, case, receipts, operations):
    return stage_workspace.verified_check_receipts(
        ctx["_data_dir"], stage_workspace.stage_scope("p", "r", "testing"),
        {row["id"]: row for row in receipts}, operations, require_latest=True, cases=[case],
    )


def passed_capture(*_, **__):
    return stage_suite._Captured(0, b"ready", None, False, b"", False)


def test_durable_start_supersedes_earlier_pass_and_does_not_replay(configured_suite, monkeypatch):
    ctx, case = configured_suite
    monkeypatch.setattr(stage_suite, "_capture_cli", passed_capture)
    first = execute(ctx)
    assert first["status"] == "passed" and current(ctx, case, [first], ["observe"]) == {first["id"]}
    retry = {**ctx, "operation_id": "interrupted"}
    call_count = 0

    def stop_before_capture_returns(*_, **__):
        nonlocal call_count
        call_count += 1
        [unconfirmed] = stage_workspace.operation_receipts(retry, read_only=True)
        assert unconfirmed["status"] == "unconfirmed" and unconfirmed["action_id"] == PLAN["id"]
        raise SystemExit

    monkeypatch.setattr(stage_suite, "_capture_cli", stop_before_capture_returns)
    with pytest.raises(SystemExit):
        execute(retry)
    [pending] = stage_workspace.operation_receipts(retry, read_only=True)
    assert call_count == 1 and pending["exit_code"] is None
    assert current(ctx, case, [first], ["observe", "interrupted"]) == set()
    assert current(ctx, case, [first, pending], ["observe", "interrupted"]) == {pending["id"]}
    assert call_count == 1
    monkeypatch.setattr(stage_suite, "_capture_cli", passed_capture)
    latest = execute({**ctx, "operation_id": "recovered"})
    assert current(ctx, case, [first, pending, latest], ["observe", "interrupted", "recovered"]) == {latest["id"]}


def test_late_first_completion_does_not_replace_newer_failure(configured_suite, monkeypatch):
    ctx, case = configured_suite
    entered, finish = Event(), Event()

    def first_waits(*_, **__):
        entered.set()
        assert finish.wait(12)
        return passed_capture()

    monkeypatch.setattr(stage_suite, "_capture_cli", first_waits)
    with ThreadPoolExecutor(max_workers=1) as worker:
        earlier = worker.submit(execute, ctx)
        try:
            assert entered.wait(12)
            monkeypatch.setattr(stage_suite, "_capture_cli",
                                lambda *_, **__: stage_suite._Captured(7, b"broken", None, False, b"", False))
            recent = execute(ctx)
        finally:
            finish.set()
        first = earlier.result(12)
    assert first["status"] == "passed" and recent["status"] == "failed"
    assert stage_workspace.operation_receipts(ctx) == [first, recent]
    assert current(ctx, case, [first, recent], ["observe"]) == {recent["id"]}
    assert current(ctx, case, [recent, first], ["observe"]) == {recent["id"]}
    assert current(ctx, case, [first], ["observe"]) == set()


def test_terminal_receipt_needs_original_dispatch(configured_suite, monkeypatch):
    ctx, case = configured_suite
    monkeypatch.setattr(stage_suite, "_capture_cli", passed_capture)
    result = execute(ctx)
    assert current(ctx, case, [result], ["observe"]) == {result["id"]}
    with stage_workspace.ledger(ctx["_data_dir"]) as db:
        db.execute("DELETE FROM receipts WHERE id=?", (result["suite_dispatch_id"],))
    assert current(ctx, case, [result], ["observe"]) == set()


def test_legacy_receipt_without_dispatch_field_remains_readable(configured_suite, monkeypatch):
    ctx, case = configured_suite
    monkeypatch.setattr(stage_suite, "_capture_cli", passed_capture)
    result = execute(ctx)
    # Recreate only the storage format used before dispatches were introduced.
    with stage_workspace.ledger(ctx["_data_dir"]) as db:
        dispatch = result.pop("suite_dispatch_id")
        db.execute("DELETE FROM receipts WHERE id=?", (dispatch,))
        db.execute("UPDATE receipts SET record=? WHERE id=?", (json.dumps(result), result["id"]))
    assert current(ctx, case, [result], ["observe"]) == {result["id"]}
