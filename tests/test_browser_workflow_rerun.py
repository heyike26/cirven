"""Eight actual workflow approvals with a controlled generator and real browser evidence."""
from copy import deepcopy
import pytest

from test_browser_observation import BROWSER_ACTION, FILE, SOURCE
from test_browser_rerun import PROOF, no_frame
from test_engineering_stage_contracts import APPROVED, add_specialty_actions, scenario
from test_stage_workflow_runs import action, ok, scope, start


def test_workflow_refuses_rerun_that_omits_pending_receipt(client, monkeypatch):
    from packages.dynamic_workflow import stage_workspace as workspace
    from packages.dynamic_workflow import stage_browser_observation as observer
    monkeypatch.setattr(observer, "_read_browser", lambda *_:PROOF)

    owner = scope(client, "旧浏览器回执不能代替复测")
    service = client.app.state.stage_workflows
    run = start(client,owner,definition="default")
    second = "启动后保存运行日志"
    log = "view/startup.log"
    original_receipts = []

    def executor(ctx):
        kind = ctx["kind"]
        result = deepcopy(APPROVED[kind])
        row = result["items"][0]
        if kind == "requirements":
            row.update(acceptance=[SOURCE], description=SOURCE)
            result["items"][1].update(acceptance=["运行日志内容为 running"], description=second)
        elif kind == "alternatives":
            result["items"][-1]["criterion_refs"] = [
                {"requirement_id":"OR-1","criterion":1,"approach":"通过不同状态路由生成静态状态展示"},
                {"requirement_id":"OR-2","criterion":1,"approach":"在产物目录创建运行日志并提供原字节检查"}]
        elif kind == "cases":
            row["actions"] = [BROWSER_ACTION,{"id":"read-log","method":"text_equals","path":log,"expected":"running"}]
            add_specialty_actions(row)
            row["acceptance_refs"] = [
                {"requirement_id":"OR-1","criterion":1,"action_id":"observe-value"},
                {"requirement_id":"OR-2","criterion":1,"action_id":"read-log"}]
        elif kind == "design":
            observation = scenario("S-1","OR-1","observe-value")
            check = scenario("S-2","OR-2","read-log")
            check["condition"] = f'验收文件：核对文件正文 "{log}"'
            row.update(directory="view", implementation_files=[FILE,log], behavior_scenarios=[observation,check])
        elif kind == "development":
            html = workspace.file_write(ctx,FILE,'<main data-cirven-page="status"><p>READY</p></main>',"")
            boot = workspace.file_write(ctx,log,"running","")
            done = workspace.complete_design_item(ctx,"DS-1",[html["id"],boot["id"]])
            row["evidence_refs"] = [done["id"]]
        elif kind == "testing":
            if ctx["operation_id"] == "agent-omits-rerun":
                with monkeypatch.context() as patch:
                    patch.setattr(observer, "_read_browser", no_frame)
                    with pytest.raises(ValueError, match="未确认"):
                        observer.run_browser_display(ctx, "TC-1", "observe-value")
                row.update(status="passed", evidence_refs=[item["id"] for item in original_receipts], rework=[])
                return {"artifact":result, "verified_evidence":original_receipts}
            receipt = observer.run_browser_display(ctx,"TC-1","observe-value")
            assert receipt["status"] == "passed"
            check = workspace.check(ctx,"TC-1",log,"text_equals","running")
            original_receipts[:] = workspace.operation_receipts(ctx)
            row.update(status="passed", evidence_refs=[receipt["id"],check["id"]],rework=[])
        return {"artifact":result,"verified_evidence":workspace.operation_receipts(ctx)}

    service.executor = executor
    for kind in ("init","requirements","alternatives","cases","design","development"):
        payload = {"user_input":{"ur":SOURCE+"\n"+second}} if kind=="requirements" else None
        run = ok(action(client,owner,run,"draft-"+kind,"execute",payload))
        run = ok(action(client,owner,run,"approve-"+kind,"approve"))
    assert run["active_node_id"] == "testing"
    run = ok(action(client,owner,run,"execute-browser-tests","execute"))
    refused = action(client,owner,run,"approve-unrecorded-manual","approve")
    assert refused.status_code == 409
    manual = [x for x in run["stages"][3]["artifact"]["items"][0]["actions"] if x["method"]=="manual_observation"]
    for step in manual:
        child = {**owner,"conversation_id":run["stages"][6]["stage_session_id"]}
        run = ok(action(client,child,run,"record-"+step["id"],"record_manual_check",{
            "case_id":"TC-1","action_id":step["id"],"status":"passed",
            "environment":"受控 QA484 验证夹具","observation":step["expected"]}))
    run = ok(action(client,owner,run,"agent-omits-rerun","execute"))
    blocked = action(client,owner,run,"approve-stale-browser","approve")
    assert blocked.status_code == 409, blocked.text
    run = ok(action(client,owner,run,"execute-corrected-browser","execute"))
    advanced = ok(action(client,owner,run,"approve-fresh-browser","approve"))
    assert advanced["active_node_id"] == "delivery"
