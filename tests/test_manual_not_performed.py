"""Exercise declared non-execution from manual entry through ZIP download."""
import os

import pytest

from test_delivery_coverage import release_outputs
from test_manual_observation_evidence import GOOD, export, observe, read_observation, setup_manual_release
from test_stage_workflow_runs import ROOT, action, ok

BASELINE = os.getenv("CIRVEN_QA520_BASELINE") == "1"
NOT_PERFORMED = (
    "本次未执行测试。预期：重启后仍可查看已保存的操作记录。",
    "本次测试未执行；原因：台架电源未接通。",
    "Not run: bench disconnected. Expected result: prior records remain readable.",
    "Expected result only: previously saved records remain readable.",
    "计划：重启后打开记录页。",
    "本次未实测，台架尚未连接。",
)


def test_unperformed_manual_check_cannot_be_approved_or_delivered(client):
    owner, run, calls = setup_manual_release(client)
    if BASELINE:
        for index, text in enumerate(NOT_PERFORMED):
            run = ok(observe(client, owner, run, f"shortcut-{index}", text))
        run = ok(action(client, owner, run, "approve-tests", "approve"))
        completed, proof = export(client, owner, run)
        assert read_observation(client, owner, completed, proof)["observation"] == NOT_PERFORMED[-1]
        assert calls == ["requirements", "cases", "delivery"]
        print(f"Baseline accepted {len(NOT_PERFORMED)} observations; approved testing and exported ZIP for {NOT_PERFORMED[-1]!r}")
        return
    for index, text in enumerate(NOT_PERFORMED):
        op = f"shortcut-{index}"
        reply = observe(client, owner, run, op, text)
        assert reply.status_code == 422 and "实际看到" in reply.text, (text, reply.text)
        assert client.get(ROOT + "/transition-receipts/" + op, params=owner).status_code == 404
    current = ok(client.get(ROOT + "/runs/" + run["id"], params=owner))
    assert current["revision"] == run["revision"]
    assert not current["stages"][2]["verified_evidence"]
    assert calls == ["requirements", "cases"]
    assert action(client, owner, current, "deny-approval", "approve").status_code == 409

    current = ok(observe(client, owner, current, "blocked-bench", NOT_PERFORMED[1], status="blocked"))
    stage = current["stages"][2]
    assert stage["verified_evidence"][-1]["status"] == "blocked"
    assert action(client, owner, current, "deny-blocked", "approve").status_code == 409
    actual = "上次未执行测试。"+GOOD
    current = ok(observe(client, owner, current, "measure-retest", actual))
    current = ok(action(client, owner, current, "approve-tests", "approve"))
    completed, final = export(client, owner, current)
    assert read_observation(client, owner, completed, final)["observation"] == actual
    assert calls == ["requirements", "cases", "delivery"]


def test_already_exported_unperformed_observation_reopens_only_dependents(client, monkeypatch):
    from packages.dynamic_workflow import stage_assertions, stage_runs

    owner, run, calls = setup_manual_release(client)
    with monkeypatch.context() as prior:
        prior.setattr(stage_assertions, "manual_observation_issue", lambda _: None)
        prior.setattr(stage_runs, "manual_observation_issue", lambda _: None)
        run = ok(observe(client, owner, run, "old-observation", NOT_PERFORMED[0]))
        run = ok(action(client, owner, run, "approve-old-tests", "approve"))
        completed, proof = export(client, owner, run)
    assert [response.status_code for response in release_outputs(client, owner, completed)] == [409, 409, 409]
    stage = completed["stages"][-1]
    original, = proof["test_results"][0]["checks"]
    response = client.get(ROOT + "/runs/" + completed["id"] + "/stages/release/delivery-observation", params={
        **owner, "conversation_id": stage["stage_session_id"], "approval_sha256": stage["approval_sha256"],
        "receipt_id": original["receipt_id"],
    })
    assert response.status_code == 409
    current = ok(client.get(ROOT + "/runs/" + completed["id"], params=owner))
    assert current["status"] == "needs_recheck" and current["revision"] == completed["revision"]
    assert {item["node_id"] for item in current["approval_recheck"]} == {"main-test", "release"}
    assert [item["approval_sha256"] for item in current["stages"]] == [
        item["approval_sha256"] for item in completed["stages"]
    ]
    assert calls == ["requirements", "cases", "delivery"]

    reopened = ok(action(client, owner, current, "reopen-test", "revise", {
        "recheck_stale": True, "recheck_sha256": current["approval_recheck_sha256"],
    }, node_id="main-test", conversation_id=current["stages"][2]["stage_session_id"]))
    assert reopened["id"] == completed["id"] and reopened["active_node_id"] == "main-test"
    assert [item["approval_sha256"] for item in reopened["stages"][:2]] == [
        item["approval_sha256"] for item in completed["stages"][:2]
    ]
    corrected = ok(observe(client, owner, reopened, "recovery-observation", GOOD))
    corrected = ok(action(client, owner, corrected, "approve-retest", "approve"))
    corrected = ok(action(client, owner, corrected, "prepare-replacement-zip", "execute"))
    corrected = ok(action(client, owner, corrected, "approve-replacement-zip", "approve"))
    receipt, package, reference = release_outputs(client, owner, corrected)
    assert corrected["status"] == "completed" and [item.status_code for item in (receipt, package, reference)] == [200, 200, 200]
    assert read_observation(client, owner, corrected, receipt.json())["observation"] == GOOD
    assert calls == ["requirements", "cases", "delivery", "delivery"]


@pytest.mark.parametrize("text", [
    "预期：保留记录，重启后显示。\n计划：明天执行。",
    "原因：台架断电。",
    "本次测试尚未运行（台架未接电）",
    "Expected: prior records remain readable. Actual result: test was not executed (bench disconnected).",
    "• Ｎｏｔ ｒｕｎ：待补测。",
    "本次未\u200b执行测试。屏幕显示的内容是旧截图。",
    "The test did not run because the bench lost power.",
    "上次未执行测试。预期：保留记录。",
    "本次测试没有进行。预期输出：操作记录。",
    "已跳过本次测试：台架断电。",
    "No test was run. Bench disconnected.",
    "This test was skipped. Confirm after connecting the bench.",
    "Skipped due to lack of a working bench.",
])
def test_explicit_non_execution_and_non_observation_fields_are_not_evidence(text):
    from packages.dynamic_workflow.stage_assertions import manual_observation_issue

    assert manual_observation_issue(text)


@pytest.mark.parametrize("text", [
    "重启后未观察到额外闪烁，状态灯持续点亮。",
    "状态页对排队用例显示“未执行测试”，对已完成的用例显示历史结果。",
    "上次未执行测试。" + GOOD,
    "预期：重启记录可读；实际：重启后打开记录页，首条记录可以打开。",
    "Expected result: steady signal. Actual result: instrument read 3300 mV.",
    "本次操作日志中未执行自动重试，保存的记录仍可查看。",
    "屏幕上显示已跳过的条目，操作记录仍可打开。",
])
def test_concrete_current_observation_survives_context_and_negative_results(text):
    from packages.dynamic_workflow.stage_assertions import manual_observation_issue

    assert manual_observation_issue(text) is None
