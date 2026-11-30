"""A declared verdict cannot replace an actual test observation."""
from copy import deepcopy
from io import BytesIO
import json
import os
from zipfile import ZipFile

import pytest

from test_delivery_coverage import CLAIMS, release_outputs
from test_engineering_stage_contracts import APPROVED, envelope
from test_stage_workflow_runs import ROOT, action, define, node, ok, scope, start

BASELINE = os.getenv("CIRVEN_QA514_BASELINE") == "1"
GOOD = "主机重新启动后，记录页仍显示重启前保存的操作记录。"


def setup_manual_release(client):
    specs = [
        ("main", "requirements", []),
        ("main-cases", "cases", ["main"]),
        ("main-test", "testing", ["main-cases"]),
        ("release", "delivery", ["main-test"]),
    ]
    owner = scope(client, "人工观察是交付证据")
    define(client, owner, [{**node(ident, inputs), "kind": kind} for ident, kind, inputs in specs])
    run = start(client, owner)
    service = client.app.state.stage_workflows
    calls = []

    def execute(ctx):
        from packages.dynamic_workflow import stage_workspace

        kind = ctx["kind"]
        calls.append(kind)
        row = deepcopy(APPROVED[kind]["items"][0])
        claim = CLAIMS["main"]
        if kind == "requirements":
            row.update(category="functional", title=claim, description=claim, acceptance=[claim], surfaces=[])
        elif kind == "cases":
            row.update(requirement_ids=["OR-1"], coverage=["runtime"],
                       coverage_refs=[{"coverage": "runtime", "action_id": "observe"}],
                       actions=[{"id": "observe", "method": "manual_observation",
                                 "instruction": "保存一条操作记录，重新启动并打开记录页", "expected": claim}])
        elif kind == "delivery":
            record = stage_workspace.file_write(ctx, "handoff.txt", "依据实际记录生成的交付文件", "")
            row.update(path=record["path"], sha256=record["sha256"])
            return {"artifact": envelope(row), "verified_evidence": stage_workspace.operation_receipts(ctx)}
        else:
            pytest.fail(f"Manual-only testing cannot dispatch a model ({kind})")
        return {"artifact": envelope(row)}

    service.executor = execute
    for key, payload in [("requirement", {"user_input": {"ur": CLAIMS["main"]}}), ("case", None)]:
        run = ok(action(client, owner, run, key + "-execute", "execute", payload))
        run = ok(action(client, owner, run, key + "-approve", "approve"))
    return owner, run, calls


def observe(client, owner, run, key, observation, *, status="passed"):
    session = run["stages"][2]["stage_session_id"]
    return action(client, {**owner, "conversation_id": session}, run, key, "record_manual_check", {
        "case_id": "TC-1", "action_id": "observe", "status": status,
        "environment": "受控主机", "observation": observation,
    })


def export(client, owner, run):
    run = ok(action(client, owner, run, "prepare-zip", "execute"))
    run = ok(action(client, owner, run, "approve-zip", "approve"))
    assert run["status"] == "completed"
    receipt, package, reference = release_outputs(client, owner, run)
    assert [response.status_code for response in (receipt, package, reference)] == [200, 200, 200]
    proof = receipt.json()
    with ZipFile(BytesIO(package.content)) as contents:
        assert json.loads(contents.read("receipt.json")) == proof
    return run, proof


def read_observation(client, owner, run, proof):
    stage = run["stages"][-1]
    check, = proof["test_results"][0]["checks"]
    assert check["source"] == "manual_observation"
    return ok(client.get(ROOT + "/runs/" + run["id"] + "/stages/release/delivery-observation",
                         params={**owner, "conversation_id": stage["stage_session_id"],
                                 "approval_sha256": stage["approval_sha256"], "receipt_id": check["receipt_id"]}))


def test_verdict_only_cannot_get_test_or_delivery_approval(client):
    owner, run, calls = setup_manual_release(client)
    if BASELINE:
        run = ok(observe(client, owner, run, "shortcut", "PASS"))
        run = ok(action(client, owner, run, "approve-tests", "approve"))
        completed, proof = export(client, owner, run)
        assert read_observation(client, owner, completed, proof)["observation"] == "PASS"
        print("旧版 PASS: 登记、测试审批、交付审批和三个交付入口均返回成功", flush=True)
        return

    shortcuts = ["PASS", "ＰＡＳＳ。\u200b", "结论：通过，符合预期。",
                 "Result: PASS. As expected.", "未执行测试", "Not run", "✅", "PASS\nPASS\nPASS"]
    for index, shortcut in enumerate(shortcuts):
        operation = f"shortcut-{index}"
        reply = observe(client, owner, run, operation, shortcut)
        assert reply.status_code == 422 and "实际看到" in reply.text, reply.text
        assert client.get(ROOT + "/transition-receipts/" + operation, params=owner).status_code == 404
    view = ok(client.get(ROOT + "/runs/" + run["id"], params=owner))
    assert view["revision"] == run["revision"] and not view["stages"][2]["verified_evidence"]
    assert calls == ["requirements", "cases"]
    assert action(client, owner, view, "approve-tests", "approve").status_code == 409
    release = view["stages"][-1]
    base = ROOT + "/runs/" + run["id"] + "/stages/release/"
    query = {**owner, "conversation_id": release["stage_session_id"], "approval_sha256": "0" * 64}
    for endpoint in ("delivery-receipt", "delivery-bundle", "delivery-bundle-reference"):
        assert client.get(base + endpoint, params=query).status_code == 404
    print(f"新版登记拒绝 {len(shortcuts)} 种只填判定的观察，修订号不变，无凭证或模型调用", flush=True)


@pytest.mark.parametrize("actual", [GOOD, "记录页显示 OK，重启前的首条操作记录仍可打开。"])
def test_concrete_observation_is_preserved_in_delivery(client, actual):
    owner, run, calls = setup_manual_release(client)
    run = ok(observe(client, owner, run, "observed", actual))
    run = ok(action(client, owner, run, "approve-tests", "approve"))
    completed, proof = export(client, owner, run)
    assert read_observation(client, owner, completed, proof)["observation"] == actual
    assert calls == ["requirements", "cases", "delivery"]


def test_previously_exported_verdict_only_observation_requires_recheck(client, monkeypatch):
    from packages.dynamic_workflow import stage_assertions, stage_runs

    owner, run, calls = setup_manual_release(client)
    with monkeypatch.context() as old:
        old.setattr(stage_assertions, "manual_observation_issue", lambda value: None)
        old.setattr(stage_runs, "manual_observation_issue", lambda value: None)
        run = ok(observe(client, owner, run, "old-observation", "符合预期"))
        run = ok(action(client, owner, run, "old-test-approval", "approve"))
        run, proof = export(client, owner, run)

    assert [response.status_code for response in release_outputs(client, owner, run)] == [409, 409, 409]
    check, = proof["test_results"][0]["checks"]
    stage = run["stages"][-1]
    details = client.get(ROOT + "/runs/" + run["id"] + "/stages/release/delivery-observation",
               params={**owner, "conversation_id": stage["stage_session_id"], "approval_sha256": stage["approval_sha256"],
                       "receipt_id": check["receipt_id"]})
    assert details.status_code == 409
    view = ok(client.get(ROOT + "/runs/" + run["id"], params=owner))
    assert view["status"] == "needs_recheck" and view["revision"] == run["revision"]
    assert {item["node_id"] for item in view["approval_recheck"]} == {"main-test", "release"}
    assert [item["approval_sha256"] for item in view["stages"]] == [
        item["approval_sha256"] for item in run["stages"]
    ]
    assert calls == ["requirements", "cases", "delivery"]


@pytest.mark.parametrize("outcome", ["failed", "blocked"])
def test_negative_manual_record_remains_writable_and_cannot_pass(client, outcome):
    owner, run, calls = setup_manual_release(client)
    updated = ok(observe(client, owner, run, "negative-check", "未执行测试", status=outcome))
    assert updated["stages"][2]["verified_evidence"][-1]["status"] == outcome
    assert action(client, owner, updated, "approve-negative", "approve").status_code == 409
    assert calls == ["requirements", "cases"]
