"""Use the real workflow API and ledger with a controlled container capture."""
from copy import deepcopy
import os

import pytest

from packages.dynamic_workflow import stage_suite, stage_workspace
from test_engineering_stage_contracts import APPROVED
from test_stage_workflow_runs import ROOT, action, define, node, ok, scope, start


IMAGE = "sha256:" + "1" * 64
PLAN = {
    "id": "suite", "method": "container_suite", "argv": ["./probe"], "image_id": IMAGE,
    "timeout_seconds": 15, "expected_output": "ready",
}
MARKER = {"id": "marker", "method": "text_equals", "path": "marker.txt", "expected": "marker"}
BASELINE = os.getenv("CIRVEN_QA521_BASELINE") == "1"


def prepare_interrupted_suite(client, monkeypatch, *, title="容器复测需要当前结果",
                              omit_marker=False, extra_ref=None, operation_prefix="", revise_result=None):
    stage_calls, checks = [], {}
    owner = scope(client, title)
    definition = operation_prefix + "Custom"
    define(client, owner, [{**node("C"), "kind": "cases"},
                           {**node("T", ["C"]), "kind": "testing", "capabilities": {"tools": ["run_check"]}},
                           node("Z", ["T"])], name=definition)
    run = start(client, owner, definition=definition, op=operation_prefix+"run")
    monkeypatch.setattr(stage_suite, "_admin", lambda: ("docker", IMAGE))
    monkeypatch.setattr(stage_suite, "_image", lambda *_: None)
    monkeypatch.setattr(stage_suite, "_owned_cleanup", lambda *_: True)

    def capture(*_, **__):
        stage_calls.append("capture")
        return stage_suite._Captured(0, b"ready", None, False, b"", False)

    def interrupted(*_, **__):
        stage_calls.append("interrupted")
        raise ValueError("容器复测已经启动，采集器中断")

    case_artifact = deepcopy(APPROVED["cases"])
    case_artifact["items"][0].update(requirement_ids=[], coverage=["runtime"],
                                    actions=[PLAN, MARKER],
                                    coverage_refs=[{"coverage": "runtime", "action_id": "suite"}])

    def executor(ctx):
        if ctx["kind"] == "cases":
            return {"artifact": case_artifact}
        op = ctx["operation_id"].removeprefix(operation_prefix)
        if op == "first-suite":
            stage_workspace.file_write(ctx, "marker.txt", "marker", "")
            checks["marker"] = stage_workspace.check(ctx, "TC-1", "marker.txt", "text_equals", "marker")
        if op in ("first-suite", "recover-suite"):
            with monkeypatch.context() as patch:
                patch.setattr(stage_suite, "_capture_cli", capture)
                checks["suite"] = stage_suite.run_suite(ctx, "TC-1", PLAN["argv"], PLAN["timeout_seconds"])
        if op == "omit-interruption":
            with monkeypatch.context() as patch:
                patch.setattr(stage_suite, "_capture_cli", interrupted)
                with pytest.raises(ValueError, match="采集器中断"):
                    stage_suite.run_suite(ctx, "TC-1", PLAN["argv"], PLAN["timeout_seconds"])
        artifact = deepcopy(APPROVED["testing"])
        refs = [r["id"] for key, r in checks.items() if op != "omit-interruption" or not (omit_marker and key == "marker")]
        if op == "omit-interruption" and extra_ref:
            refs.append(extra_ref)
        artifact["items"][0].update(status="passed", rework=[], evidence_refs=refs)
        if revise_result and op == "omit-interruption":
            revise_result(artifact["items"][0], checks)
        return {"artifact": artifact, "verified_evidence": stage_workspace.operation_receipts(ctx)}

    client.app.state.stage_workflows.executor = executor
    def perform(state, op, kind="execute"):
        return ok(action(client, owner, state, operation_prefix+op, kind))

    run = perform(run, "draft-cases")
    run = perform(run, "approve-cases", "approve")
    run = perform(run, "first-suite")
    assert not run["stages"][1]["approval_issues"]
    original_suite = checks["suite"]
    marker = checks["marker"]
    run = perform(run, "summary-only")
    assert not run["stages"][1]["approval_issues"]
    assert stage_calls == ["capture"]
    run = perform(run, "omit-interruption")
    return owner, run, original_suite, marker, checks, stage_calls


def test_interrupted_suite_cannot_be_approved_using_earlier_pass(client, monkeypatch):
    owner, run, original_suite, marker, checks, stage_calls = prepare_interrupted_suite(client, monkeypatch)
    original_case = run["stages"][0]["approval_sha256"]
    test_session = run["stages"][1]["stage_session_id"]
    approval = action(client, owner, run, "approve-old-suite", "approve")
    if BASELINE:
        advanced = ok(approval)
        assert advanced["active_node_id"] == "Z" and stage_calls == ["capture", "interrupted"]
        print("QA520 approved an earlier container pass after a newer capture started, failed, and was omitted.")
        return

    assert approval.status_code == 409, approval.text
    assert client.get(ROOT + "/transition-receipts/approve-old-suite", params=owner).status_code == 404
    route = ROOT + "/runs/" + run["id"]
    current = ok(client.get(route, params=owner))
    assert current["revision"] == run["revision"] and current["active_node_id"] == "T"
    assert "suite" in " ".join(current["stages"][1]["approval_issues"])
    assert "marker" not in " ".join(current["stages"][1]["approval_issues"])
    receipt = ok(client.get(route + "/stages/T/execution-record", params={
        **owner, "conversation_id": test_session, "operation_id": "omit-interruption",
    }))
    assert [row["status"] for row in receipt["evidence"] if row.get("action_id") == "suite"] == ["unconfirmed"]
    run = ok(action(client, owner, current, "recover-suite", "execute"))
    run = ok(action(client, owner, run, "approve-recovered-suite", "approve"))
    assert run["active_node_id"] == "Z" and run["stages"][1]["stage_session_id"] == test_session
    assert run["stages"][0]["approval_sha256"] == original_case
    assert checks["suite"]["id"] != original_suite["id"] and checks["marker"] == marker
    assert stage_calls == ["capture", "interrupted", "capture"]
