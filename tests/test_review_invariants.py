"""Negative approvals must be noncommitting and explain every actionable gap."""
from collections import Counter

import pytest

from packages.dynamic_workflow.stage_assertions import SUITE_RESULT_UNCONFIRMED
from test_container_workflow_rerun import prepare_interrupted_suite
from test_stage_workflow_runs import ROOT, action, ok

SUITE = f"TC-1 / suite {SUITE_RESULT_UNCONFIRMED}"
MARKER = "TC-1 / marker 尚缺最新的对应通过回执"
UNKNOWN = "TC-1 有回执无法核对为本轮上游审批下的真实执行，请复测"


@pytest.mark.parametrize(("variant", "expected"), [
    ("no_citations", [SUITE, MARKER]),
    ("stale_and_unknown", [SUITE, UNKNOWN]),
    ("unknown_without_other_citations", [SUITE, MARKER, UNKNOWN]),
    ("explicit_failure_with_missing_suite", [SUITE, "每项测试均需通过并关联执行记录"]),
], ids=["omitted-all", "unknown-and-old", "unknown-only", "honest-failure"])
def test_unreviewable_draft_has_one_task_per_gap(client, monkeypatch, variant, expected):
    def revise(row, checks):
        if variant == "no_citations":
            row["evidence_refs"] = []
        elif variant == "stale_and_unknown":
            row["evidence_refs"].append("unknown-receipt")
        elif variant == "unknown_without_other_citations":
            row["evidence_refs"] = ["unknown-receipt"]
        else:
            row["status"] = "failed"

    owner, run, old_suite, marker, checks, calls = prepare_interrupted_suite(
        client, monkeypatch, revise_result=revise)
    session = run["stages"][1]["stage_session_id"]
    route = ROOT + "/runs/" + run["id"]
    denied = action(client, owner, run, "attempt-approve", "approve")
    assert denied.status_code == 409
    assert client.get(ROOT + "/transition-receipts/attempt-approve", params=owner).status_code == 404
    current = ok(client.get(route, params=owner))
    assert current["revision"] == run["revision"]
    assert current["active_node_id"] == "T"
    assert current["stages"][1]["stage_session_id"] == session
    assert calls == ["capture", "interrupted"]
    assert Counter(current["stages"][1]["approval_issues"]) == Counter(expected)
    repaired = ok(action(client, owner, current, "recover-suite", "execute"))
    assert repaired["stages"][1]["approval_issues"] == []
    assert ok(action(client, owner, repaired, "approve-repaired", "approve"))["active_node_id"] == "Z"
    assert checks["marker"] == marker and checks["suite"]["id"] != old_suite["id"]
