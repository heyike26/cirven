from copy import deepcopy
import os

import pytest

from test_engineering_stage_contracts import APPROVED, add_specialty_actions, envelope
from test_stage_workflow_runs import ROOT, action, define, node, ok, scope, start


SOURCE = "状态页显示上次保存的工作状态"
CORRECT = "状态页面应展示上一次保存的运行状态"
NEGATIVE = "在状态页上不得显示完整令牌"


def requirement(criterion):
    row = deepcopy(APPROVED["requirements"]["items"][0])
    row.update(description=criterion, acceptance=[criterion], source_ur=["UR-001"], surfaces=["frontend"])
    return row


def plan(client, text, criterion, *, with_cases=True):
    owner = scope(client, "画面行为可追溯")
    definition = [{**node("requirements"), "kind":"requirements"}]
    if with_cases:
        definition.append({**node("cases", ["requirements"]), "kind":"cases"})
    define(client, owner, definition)
    run = start(client, owner)
    service = client.app.state.stage_workflows
    service.executor = lambda _: {"artifact":envelope(requirement(criterion))}
    run = ok(action(client, owner, run, "draft-source", "execute", {"user_input":{"ur":text}}))
    return owner, run


def cases(observation):
    row = deepcopy(APPROVED["cases"]["items"][0])
    row.update(requirement_ids=["OR-1"], actions=[], coverage=[
        "runtime", "layout", "motion", "interaction", "accessibility"],
        acceptance_refs=[{"requirement_id":"OR-1","criterion":1,"action_id":"observe-value"}])
    add_specialty_actions(row)
    row["actions"].append({"id":"observe-value", **observation})
    return envelope(row)


@pytest.mark.parametrize("source,wrong,correct", [
    (SOURCE,"运行日志可以解码",CORRECT),
    (SOURCE,"设置页显示上次保存的工作状态",CORRECT),
    (SOURCE,"状态页显示当前工作状态",CORRECT),
    (NEGATIVE,"状态页显示完整令牌","状态页面不能显示完整令牌"),
    ('The status page shall display "READY"', 'The status screen shows "ready"', 'The status screen shall show "READY"'),
])
def test_requirements_approval_preserves_visible_behavior(client, source, wrong, correct):
    owner, run = plan(client, source, wrong, with_cases=False)
    response = action(client, owner, run, "approve-replacement", "approve")
    if os.getenv("CIRVEN_EXPECT_QA480"):
        assert ok(response)["status"] == "completed"
        return
    assert response.status_code == 409 and all(s in response.text for s in ("UR-001","OR-1","显示行为")), response.text
    assert any("显示行为" in issue for issue in run["stages"][0]["approval_issues"])
    current = ok(client.get(f"{ROOT}/runs/{run['id']}", params=owner))
    assert current["revision"] == run["revision"] and not current["stages"][0].get("approval_sha256")
    client.app.state.stage_workflows.executor = lambda _: {"artifact":envelope(requirement(correct))}
    run = ok(action(client, owner, current, "draft-restored-behavior", "execute"))
    assert ok(action(client, owner, run, "approve-correct-behavior", "approve"))["status"] == "completed"


@pytest.mark.parametrize("text,observation", [
    (SOURCE, {"method":"text_equals","path":"app.log","expected":"ready"}),
    (SOURCE, {"method":"manual_observation","instruction":"打开设置页", "expected":"显示上次保存的工作状态"}),
    (SOURCE, {"method":"manual_observation","instruction":"观察状态页", "expected":"显示当前工作状态"}),
    (NEGATIVE, {"method":"manual_observation","instruction":"打开状态页", "expected":"显示完整令牌"}),
])
def test_case_approval_uses_bound_observation_of_same_behavior(client, text, observation):
    owner, run = plan(client, text, text)
    run = ok(action(client, owner, run, "approve-source", "approve"))
    requirement_hash = run["stages"][0]["approval_sha256"]
    artifact = cases(observation)
    client.app.state.stage_workflows.executor = lambda _: {"artifact":artifact}
    run = ok(action(client, owner, run, "draft-replacement-observation", "execute"))
    response = action(client, owner, run, "approve-replacement-observation", "approve")
    if os.getenv("CIRVEN_EXPECT_QA480"):
        assert ok(response)["status"] == "completed"
        return
    assert response.status_code == 409 and all(s in response.text for s in ("OR-1", "显示行为")), response.text
    assert any("显示行为" in issue for issue in run["stages"][1]["approval_issues"])
    expected = "不得显示完整令牌" if text == NEGATIVE else "展示上一次保存的运行状态"
    artifact = cases({"method":"manual_observation","instruction":"打开状态页并观察显示", "expected":expected})
    run = ok(action(client, owner, run, "draft-verified-observation", "execute"))
    corrected = ok(action(client, owner, run, "approve-verified-observation", "approve"))
    assert corrected["status"] == "completed" and corrected["stages"][0]["approval_sha256"] == requirement_hash


def test_container_plan_must_observe_named_page_and_expected_content(client):
    import json

    text = 'The status page shall display "READY"'
    owner, run = plan(client, text, text)
    run = ok(action(client, owner, run, "approve-source", "approve"))
    observation = {"method":"container_suite", "argv":["./bin/gui-test"], "subject_path":"bin/gui-test",
                   "image_id":"sha256:" + "2" * 64, "timeout_seconds":20}
    artifact = None
    client.app.state.stage_workflows.executor = lambda _: {"artifact":artifact}
    for idx, output in enumerate((
        {"page":"settings","visible_text":["READY"]},
        {"page":"status","visible_text":["ready"]},
        {"page":"status","visible_text":["READY"]},
    )):
        artifact = cases({**observation, "expected_output":json.dumps(output)})
        run = ok(action(client, owner, run, f"draft-container-{idx}", "execute"))
        if idx < 2:
            rejected = action(client, owner, run, f"approve-container-{idx}", "approve")
            if os.getenv("CIRVEN_EXPECT_QA480"):
                assert ok(rejected)["status"] == "completed"
                return
            assert rejected.status_code == 409 and "显示行为" in rejected.text, rejected.text
        else:
            rejected = action(client, owner, run, "reject-untrusted-page", "approve")
            assert rejected.status_code == 409 and "显示行为" in rejected.text, rejected.text
    artifact = cases({"method":"browser_display","path":"view/status.html","page":"status",
                      "expected":"READY","expected_visible":True})
    run = ok(action(client, owner, run, "draft-host-page", "execute"))
    assert ok(action(client, owner, run, "approve-actual-page", "approve"))["status"] == "completed"


def test_manually_citing_page_without_opening_it_is_insufficient():
    if os.getenv("CIRVEN_EXPECT_QA480"):
        return
    from packages.dynamic_workflow.stage_display_behavior import display_behavior, observes_display

    expected = display_behavior(SOURCE)
    wrong = {"method":"manual_observation","instruction":"不要打开状态页，只检查日志",
             "expected":"显示上次保存的工作状态"}
    assert not observes_display(wrong, expected)
    assert display_behavior("记录文本「状态页显示上次保存的工作状态」") is None
    assert display_behavior("状态页应当显示上次保存的工作状态，否则显示警告") is None
