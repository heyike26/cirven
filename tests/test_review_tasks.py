"""Exercise precise review messages and unchanged approval enforcement."""
import pytest

from packages.dynamic_workflow.stage_assertions import SUITE_RESULT_UNCONFIRMED
from test_container_workflow_rerun import prepare_interrupted_suite
from test_stage_workflow_runs import ROOT, action, ok

SUITE_ISSUE = f"TC-1 / suite {SUITE_RESULT_UNCONFIRMED}"
MARKER_ISSUE = "TC-1 / marker 尚缺最新的对应通过回执"


@pytest.mark.parametrize(("omit_marker", "expect"), [
    (False, [SUITE_ISSUE]),
    (True, [SUITE_ISSUE, MARKER_ISSUE]),
], ids=["current-rerun-only", "independent-missing-file-check"])
def test_review_tasks_report_each_missing_action_once(client, monkeypatch, omit_marker, expect):
    owner, run, original, marker, checks, calls = prepare_interrupted_suite(
        client, monkeypatch, omit_marker=omit_marker)
    reviewed = run["stages"][1]
    assert reviewed["approval_issues"] == expect
    assert reviewed["test_input_issues"] == {"TC-1": [SUITE_ISSUE]}
    route = ROOT + "/runs/" + run["id"]
    denied = action(client, owner, run, "deny-old-evidence", "approve")
    assert denied.status_code == 409 and SUITE_ISSUE in denied.text
    assert client.get(ROOT + "/transition-receipts/deny-old-evidence", params=owner).status_code == 404
    current = ok(client.get(route, params=owner))
    assert current["revision"] == run["revision"] and current["stages"][1]["approval_issues"] == expect
    assert calls == ["capture", "interrupted"]
    repaired = ok(action(client, owner, current, "recover-suite", "execute"))
    assert repaired["stages"][1]["approval_issues"] == []
    assert ok(action(client, owner, repaired, "approve-retest", "approve"))["active_node_id"] == "Z"
    assert checks["marker"] == marker and checks["suite"]["id"] != original["id"]


def test_unknown_reference_is_an_independent_blocker(client, monkeypatch):
    owner, run, _, _, _, _ = prepare_interrupted_suite(
        client, monkeypatch, extra_ref="foreign-evidence")
    issues = run["stages"][1]["approval_issues"]
    assert issues.count(SUITE_ISSUE) == 1
    assert any(issue.startswith("TC-1 有回执无法核对") for issue in issues)
    denied = action(client, owner, run, "deny-missing-reference", "approve")
    assert denied.status_code == 409
    assert client.get(ROOT + "/transition-receipts/deny-missing-reference", params=owner).status_code == 404
