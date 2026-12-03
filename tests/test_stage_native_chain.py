"""Eight API stages, original native Claude Code, loopback model and actual MCP file/check tools."""
from copy import deepcopy
import hashlib
from io import BytesIO
import json
from zipfile import ZipFile

import pytest

from test_engineering_stage_contracts import APPROVED, INPUT, scenario
from test_stage_kernel import local_gateway
from test_stage_workflow_runs import ROOT, action, ok, scope, start
from packages.dynamic_workflow import kernel_settings
from packages.dynamic_workflow.stage_contracts import CONTRACT_VERSION, SCENARIO_V4_CONTRACT_VERSION


def _extract(value):
    if isinstance(value,str):
        yield value
        try:parsed=json.loads(value)
        except ValueError:return
        if isinstance(parsed,(list,dict)):yield from _extract(parsed)
    elif isinstance(value,list):
        for part in value:yield from _extract(part)
    elif isinstance(value,dict):
        yield value
        for part in value.values():yield from _extract(part)


@pytest.mark.parametrize("version", [SCENARIO_V4_CONTRACT_VERSION,CONTRACT_VERSION])
def test_actual_eight_stage_review_and_download(client,monkeypatch,version):
    if not kernel_settings.bundled("claude-code"):pytest.skip("Native Claude Code is unavailable")
    current = version==CONTRACT_VERSION
    requirement_input = {"ur": "生成运行状态文件\n文件包含启动日志"} if current else INPUT
    model_requests=[]
    observed_ids=[]
    payload='{"ready":true}\n'
    files = {'src/status.json':payload}
    if current:
        files['src/boot.txt'] = 'BOOT supervisor=READY\n'
    project=scope(client,"Engineering case")
    def respond(data):
        bundle=None
        for text in _extract(data["messages"]):
            if isinstance(text,str) and '{"annotations":' in text:
                try:b=json.JSONDecoder().raw_decode(text[text.index('{"annotations":'):])[0]
                except ValueError:continue
                if "stage" in b:bundle=b;break
        if bundle is None:return {"summary":"auxiliary request","items":[]}
        kind=bundle["stage"]["kind"]
        model_requests.append(kind)
        result=deepcopy(APPROVED[kind])
        item=result["items"][0]
        seen=[v for v in _extract(data["messages"]) if isinstance(v,dict) and "recorded_at" in v and "kind" in v]
        def tool(name,args):return {"_call":("mcp__cirven__"+name,args)}
        if kind=="requirements" and current:
            for row,path in zip(result["items"],files):
                row.update(surfaces=[],acceptance=[f"{path} 的内容与预期完全一致"],delivery_paths=[path])
        if kind=="alternatives" and current:
            result["items"][-1]["criterion_refs"] = [
                {"requirement_id":"OR-1","criterion":1,"approach":"由状态采集流程将当前就绪值写入 JSON 状态文件"},
                {"requirement_id":"OR-2","criterion":1,"approach":"在启动流程结束后写入独立的启动标记文件"},
            ]
        if kind=="cases":
            item["actions"]=[{"id":"contents","method":"text_equals","path":"src/status.json","expected":payload}]
            if current:
                item["actions"].extend([
                    {"id":"boot","method":"text_equals","path":"src/boot.txt","expected":files["src/boot.txt"]},
                    {"id":"runtime","method":"manual_observation","instruction":"观察本次受控运行的启动标记",
                     "expected":"本次启动标记为 READY"},
                ])
                item.update(coverage=["runtime"],coverage_refs=[{"coverage":"runtime","action_id":"runtime"}],
                            acceptance_refs=[{"requirement_id":"OR-1","criterion":1,"action_id":"contents"},
                                             {"requirement_id":"OR-2","criterion":1,"action_id":"boot"}])
        if kind=="design":
            item.update(directory="src" if current else "src/status.json",behavior_scenarios=[
                scenario("S-1","OR-1","contents"),scenario("S-2","OR-2","boot" if current else "contents")])
            if current:
                item["implementation_files"] = list(files)
                for planned, path in zip(item["behavior_scenarios"], files):
                    planned["condition"] += f'\n验收文件：核对文件正文 {json.dumps(path, ensure_ascii=False)}'
        if kind=="development":
            written={r["path"]:r["id"] for r in seen if r["kind"]=="file"}
            for path,content in files.items():
                if path not in written:return tool("workspace_write",dict(path=path,content=content))
            done=next((r for r in seen if r["kind"]=="design_item"),None)
            if not done:return tool("complete_design_item",dict(design_id="DS-1",file_receipts=list(written.values())))
            item["evidence_refs"]=[*written.values(),done["id"]]
            observed_ids.extend(written.values())
        if kind=="testing":
            checks={r["path"]:r["id"] for r in seen
                    if r["kind"]=="check" and r.get("status")=="passed" and "path" in r}
            for path,expected in files.items():
                if path not in checks:return tool("run_check",dict(case_id="TC-1",path=path,mode="text_equals",expected=expected))
            item.update(evidence_refs=list(checks.values()),rework=[])
        if kind=="delivery":
            if current:
                zipped = next((r for r in seen if r["kind"]=="file" and r["path"]=="handoff.zip"),None)
                if not zipped:return tool("package_files",dict(path="handoff.zip",members=list(files)))
                item.update(path=zipped["path"],sha256=zipped["sha256"])
            else:
                item.update(path="src/status.json",sha256=hashlib.sha256(payload.encode()).hexdigest())
        return result
    monkeypatch.setenv("CIRVEN_E2E_TOKEN","test-local")
    with local_gateway(respond) as (url,seen):
        ok(client.put("/api/workflow-kernels/claude-code/route",json=dict(revision=0,endpoint=url,model="cirven-qa",credential_env="CIRVEN_E2E_TOKEN")))
        run=start(client,project,"default",stored_version=version)
        stage_sessions=[]
        for kind in APPROVED:
            assert run["active_node_id"]==kind
            run=ok(action(client,project,run,"set-"+kind,"configure",{"kernel":"claude-code"}))
            if kind=="testing" and current:
                child={**project,"conversation_id":run["stages"][-2]["stage_session_id"]}
                run=ok(action(client,child,run,"observe-runtime","record_manual_check",{
                    "case_id":"TC-1","action_id":"runtime","status":"passed","environment":"受控回执夹具",
                    "observation":"本次启动标记为 READY",
                }))
            inputs=requirement_input if kind=="requirements" else {}
            run=ok(action(client,project,run,"do-"+kind,"execute",{"user_input":inputs}))
            stage=next(s for s in run["stages"] if s["node_id"]==kind)
            print("REVIEW",kind,stage["status"],stage["approval_issues"],stage["error"],flush=True)
            assert stage["status"]=="review",stage["error"]
            assert stage["approval_issues"]==[]
            stage_sessions.append(stage["stage_session_id"])
            if kind=="requirements" and current:
                assert action(client,project,run,"no-source-review","approve",{}).status_code==409
            run=ok(action(client,project,run,"accept-"+kind,"approve"))
            if kind=="requirements" and current:
                assert run["stages"][1]["source_review_receipt"]["source_ids"]==["UR-001","UR-002"]
        assert len(set(stage_sessions))==8
        assert all(s["status"]=="approved" for s in run["stages"])
        assert len(observed_ids)==len(files)
        response=client.get(f"{ROOT}/runs/{run['id']}/files/{observed_ids[0]}",params=project)
        assert response.status_code==200 and response.content==payload.encode()
        assert seen and set(model_requests)==set(APPROVED)
        if current:
            stage=run["stages"][-1]
            query={**project,"conversation_id":stage["stage_session_id"],"approval_sha256":stage["approval_sha256"]}
            endpoint=f"{ROOT}/runs/{run['id']}/stages/delivery"
            receipt=ok(client.get(endpoint+"/delivery-receipt",params=query))
            assert {entry["path"] for entry in receipt["required_deliverables"]}==set(files)
            bundle=client.get(endpoint+"/delivery-bundle",params=query)
            assert bundle.status_code==200
            with ZipFile(BytesIO(bundle.content)) as exported:
                with ZipFile(BytesIO(exported.read("files/handoff.zip"))) as handoff:
                    assert {path:handoff.read(path) for path in handoff.namelist()}=={
                        path:text.encode() for path,text in files.items()}
