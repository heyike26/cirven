"""The installed original CLIs talk to a controlled loopback model; no company credentials."""
import asyncio
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from queue import Queue
import sys
import threading
import time

import psutil
import pytest

from packages.domain.store import Conflict, InvalidInput
from packages.dynamic_workflow import kernel_settings as settings
from packages.dynamic_workflow import stage_kernel as kernel
from packages.dynamic_workflow import stage_workspace as files
from packages.dynamic_workflow.stage_assertions import action_digest, count_passing_cases


def stage(tmp_path,engine,tools=()):
    return dict(_data_dir=tmp_path,project_id="project",run_id="run",stage_session_id="node-1",
                operation_id="operation",kind="init",kernel=engine,max_subagents=0,
                capabilities={"tools":list(tools),"mcp":[],"skills":[]},approved_evidence=[],
                approved_by_kind={},user_input={"background":"test"},annotations=[],prior_artifact=None)


def _response():
    return {"summary":"需要补充执行环境","items":[],"questions":["目标执行环境是什么？"]}


def test_testing_progress_needs_all_latest_bound_actions():
    first = {"id":"json","method":"json_valid","path":"result.json"}
    manual = {"id":"device","method":"manual_observation","instruction":"observe"}
    case = {"id":"TC-1","actions":[first, manual]}
    head = {"path":first["path"],"sha256":"a"*64}
    automated = {"kind":"check","case_id":case["id"],"action_id":first["id"],
                 "action_sha256":action_digest(first),"status":"passed","exit_code":0,**head}
    observation = {"kind":"manual_check","case_id":case["id"],"action_id":manual["id"],
                   "action_sha256":action_digest(manual),"case_sha256":action_digest(case),
                   "status":"passed","source":"local_user","environment":"lab","observation":"observed"}
    def count(cases, records):
        return count_passing_cases(cases, records, (), lambda: [head])
    assert count([case], [automated]) == 0
    assert count([case], [automated, {**observation, "case_sha256":"stale"}]) == 0
    assert count([case], [automated, observation]) == 1
    assert count([case], [automated, observation, {**automated, "status":"failed","exit_code":1}]) == 0
    assert count([case, case], [automated, observation]) == 0


def test_test_progress_matches_exact_target_or_container_snapshot(tmp_path):
    initial = stage(tmp_path, 'opencode')
    source = files.file_write(initial,'src/result.json','{}','')
    ctx = {**initial,'kind':'testing','stage_session_id':'testing','approved_evidence':[source]}
    direct = {'id':'read','method':'json_valid','path':source['path'],'expected':''}
    suite = {'id':'suite','method':'container_suite','argv':['true'],'image_id':'sha256:'+'1'*64,'timeout_seconds':20}
    cases = [{'id':'TC-1','actions':[direct]}, {'id':'TC-2','actions':[suite]}]
    ctx['approved_by_kind'] = {'cases':{'items':cases}}
    checked = files.check(ctx,'TC-1',source['path'],'json_valid','')
    receipt = {'kind':'check','case_id':'TC-2','action_id':suite['id'],
               'action_sha256':action_digest(suite),'exit_code':0,'status':'passed',
               'input_file_count':1,'source_manifest_sha256':action_digest([[source['path'],source['sha256']]])}
    def count(*records):
        return count_passing_cases(cases,records,[source],lambda: files.file_list(ctx))
    assert count(checked,receipt)==2
    extra = files.file_write(ctx,'fixtures/expected.json','{}','')
    assert count(checked,receipt)==1
    shadow = files.file_write(ctx,source['path'],'[]',source['sha256'])
    shadow_check = files.check(ctx,'TC-1',source['path'],'json_valid','')
    assert count(checked,receipt,shadow_check)==0
    files.file_write(ctx,source['path'],'{}',shadow['sha256'])
    final = files.check(ctx,'TC-1',source['path'],'json_valid','')
    expected_inputs = [[extra['path'],extra['sha256']],[source['path'],source['sha256']]]
    renewed = {**receipt,'input_file_count':2,'source_manifest_sha256':action_digest(expected_inputs)}
    assert count(checked,receipt,final,renewed)==2


def test_delivery_reviews_nested_bytes_and_preserves_new_material(tmp_path):
    from io import BytesIO
    from zipfile import ZipFile
    from packages.dynamic_workflow.stage_delivery import review_delivery_members

    original = files.file_write(stage(tmp_path,'opencode'),'src/status.txt','tested','')
    ctx = {**stage(tmp_path,'opencode'),'stage_session_id':'deliver'}
    test = {'kind':'check','method':'text_equals','status':'passed','exit_code':0,
            'path':original['path'],'sha256':original['sha256']}
    def archive(entries):
        buffer = BytesIO()
        with ZipFile(buffer,'w') as out:
            for name,data in entries:
                out.writestr(name,data)
        return buffer.getvalue()
    def review(name,data):
        file = files.file_write_bytes(ctx,name,data,'')
        output = {'items':[{'id':'PKG','path':file['path'],'sha256':file['sha256']}]}
        return review_delivery_members(tmp_path,output,[file],[test])
    assert review('release.zip',archive([('bundle.zip',archive([
        ('src/status.txt',b'tested'),('notes.txt',b'new instructions')]))]))['PKG'][0]['members'][0]['sha256']==original['sha256']
    with pytest.raises(ValueError,match='changed.zip!/bundle.zip!/SRC/status.txt'):
        review('changed.zip',archive([('bundle.zip',archive([('SRC/status.txt',b'changed')]))]))
    with pytest.raises(ValueError,match='已审或已测'):
        review('src/status.txt',b'replaced directly')
    with pytest.raises(ValueError,match='重复'):
        review('collision.zip',archive([('note',b'a'),('NOTE',b'b')]))
    with pytest.raises(ValueError,match='ZIP 内容无法核对'):
        review('malformed.zip',b'invalid ZIP')


def test_development_progress_tracks_current_workspace_versions(tmp_path,monkeypatch):
    done = tmp_path/'model-done'
    result = json.dumps({'type':'text','part':{'text':'finished'}})
    script = ('from pathlib import Path; import sys,time\n'
              'while not Path(sys.argv[1]).exists(): time.sleep(.05)\n'
              'print(sys.argv[2])')
    monkeypatch.setattr(settings,'runtime',lambda *args:(sys.executable,{'credential_env':''},0))
    monkeypatch.setattr(kernel,'_command',lambda *args:[sys.executable,'-c',script,str(done),result])
    ctx = stage(tmp_path,'opencode',['workspace_write'])
    ctx.update(kind='development',approved_by_kind={'design':{'items':[{'id':'DS-1'},{'id':'DS-2'}]}})
    observations = Queue()
    ctx['_progress'] = lambda completed,total,message: observations.put((completed,total))
    with ThreadPoolExecutor(max_workers=1) as pool:
        active = pool.submit(kernel._launch,ctx,'controlled stage')
        try:
            assert observations.get(timeout=6)==(0,2)
            original = files.file_write(ctx,'src/first.txt','original','')
            assert observations.get(timeout=6)==(0,2)
            files.complete_design_item(ctx,'DS-1',[original['id']])
            assert observations.get(timeout=6)==(1,2)
            other = files.file_write(ctx,'src/second.txt','independent','')
            assert observations.get(timeout=6)==(1,2)
            files.complete_design_item(ctx,'DS-2',[other['id']])
            assert observations.get(timeout=6)==(2,2)
            replacement = files.file_write(ctx,'src/first.txt','changed',original['sha256'])
            assert observations.get(timeout=6)==(1,2)
            files.complete_design_item(ctx,'DS-1',[replacement['id']])
            assert observations.get(timeout=6)==(2,2)
        finally:
            done.touch()
        assert active.result(timeout=8)=='finished'


def test_kernel_stops_owned_process_when_requested(tmp_path,monkeypatch):
    marker=tmp_path/'owned-pid'
    command=[sys.executable,'-c','from pathlib import Path; import os,sys,time; '
             'Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(20)',str(marker)]
    monkeypatch.setattr(settings,'runtime',lambda *args:(sys.executable,{'credential_env':''},0))
    monkeypatch.setattr(kernel,'_command',lambda *args:command)
    context=stage(tmp_path,'opencode')
    def request_stop():
        return marker.is_file() and bool(marker.read_text())
    context['_stop_requested']=request_stop
    started=time.monotonic()
    with pytest.raises(ValueError,match='已停止本次执行'):
        kernel._launch(context,'test')
    assert marker.exists() and not psutil.pid_exists(int(marker.read_text()))
    assert time.monotonic()-started<10


@contextmanager
def local_gateway(respond=None):
    seen=[]
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_POST(self):
            raw=self.rfile.read(int(self.headers.get("Content-Length","0")))
            if self.headers.get("Content-Encoding")=="gzip":raw=gzip.decompress(raw)
            data=json.loads(raw)
            seen.append({"path":self.path,"model":data.get("model"),"stream":data.get("stream"),
                         "tools":[t.get("name") or t.get("function",{}).get("name") for t in data.get("tools",[])],
                         "authorized":self.headers.get("x-api-key")=="test-local" or
                                      self.headers.get("Authorization")=="Bearer test-local"})
            if self.path.endswith("count_tokens"):
                self.send_response(200);self.end_headers();self.wfile.write(b'{"input_tokens":200}');return
            value=respond(data) if respond else _response()
            tool=value.get("_call") if isinstance(value,dict) else None
            answer=value if isinstance(value,str) else json.dumps(value,ensure_ascii=False)
            usage={"input_tokens":100,"output_tokens":20}
            if "/v1/messages" in self.path:
                msg={"id":"msg_cirven","type":"message","role":"assistant","model":data["model"],
                     "content":[],"stop_reason":None,"stop_sequence":None,"usage":usage}
                if not data.get("stream"):
                    msg.update(content=[dict(type="text",text=answer)],stop_reason="end_turn")
                    self.send_response(200);self.send_header("Content-Type","application/json");self.end_headers()
                    self.wfile.write(json.dumps(msg).encode());return
                events=[{"type":"message_start","message":msg},
                        {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}},
                        {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":answer}},
                        {"type":"content_block_stop","index":0},
                        {"type":"message_delta","delta":{"stop_reason":"end_turn","stop_sequence":None},"usage":usage},
                        {"type":"message_stop"}]
                if tool:
                    events[1]["content_block"]={"type":"tool_use","id":"call_"+str(len(seen)),"name":tool[0],"input":{}}
                    events[2]["delta"]={"type":"input_json_delta","partial_json":json.dumps(tool[1])}
                    events[4]["delta"]["stop_reason"]="tool_use"
                stream="".join("event: "+e["type"]+"\ndata: "+json.dumps(e)+"\n\n" for e in events)
            elif "/chat/completions" in self.path:
                def chunk(delta,finish):
                    return dict(id="chatcmpl-cirven",object="chat.completion.chunk",created=100,model=data["model"],
                                choices=[dict(index=0,delta=delta,finish_reason=finish)])
                delta={"role":"assistant","content":answer}
                finish="stop"
                if tool:
                    delta={"role":"assistant","tool_calls":[{"index":0,"id":"call_"+str(len(seen)),
                           "type":"function","function":{"name":tool[0],"arguments":json.dumps(tool[1])}}]}
                    finish="tool_calls"
                stream="".join("data: "+json.dumps(v)+"\n\n" for v in
                    [chunk(delta,None),chunk({},finish)])+"data: [DONE]\n\n"
            else:
                self.send_error(404);return
            self.send_response(200);self.send_header("Content-Type","text/event-stream");self.end_headers()
            self.wfile.write(stream.encode())
    server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
    thread=threading.Thread(target=server.serve_forever,daemon=True)
    thread.start()
    try:yield "http://127.0.0.1:"+str(server.server_port),seen
    finally:server.shutdown();server.server_close();thread.join(2)


@pytest.mark.parametrize("engine",["opencode","claude-code"])
@pytest.mark.parametrize("variant",["omitted","duplicate-observation","cross-requirement"])
def test_original_kernels_cannot_approve_an_omitted_acceptance_criterion(client,monkeypatch,engine,variant):
    from copy import deepcopy
    from urllib.parse import urlsplit
    from test_engineering_stage_contracts import APPROVED, INPUT, add_log_acceptance, add_specialty_actions
    from test_stage_workflow_runs import action, define, node, ok, scope, start

    if not settings.bundled(engine):
        pytest.skip("No native workflow kernel installed for this platform")
    service=client.app.state.stage_workflows
    monkeypatch.setattr(kernel,"TIME_LIMIT",45)
    owner=scope(client,'Native kernel acceptance audit')
    define(client,owner,[{**node('R'),'kind':'requirements'},{**node('C',['R']),'kind':'cases'}])
    run=start(client,owner)
    requirements=deepcopy(APPROVED["requirements"])
    remaining = "OR-2 第 1 条" if variant=="cross-requirement" else "OR-1 第 2 条"
    if variant!="cross-requirement":
        requirements["items"][0]["acceptance"].append("首次失败时显示可观察的错误提示")
    service.executor=lambda _: {"artifact":requirements}
    run=ok(action(client,owner,run,'requirements-execute','execute',{'user_input':INPUT}))
    run=ok(action(client,owner,run,'requirements-approve','approve'))
    complete=False
    received_feedback=[]
    def reply(body):
        artifact=deepcopy(APPROVED["cases"])
        case=artifact["items"][0]
        if variant=="duplicate-observation":
            original = {"id":"observe","method":"container_suite","argv":["./controller"],
                        "image_id":"sha256:"+"1"*64,"timeout_seconds":10,"expected_output":"ready"}
            case["actions"] = [original]
            copied = deepcopy(case)
            copied.update(id="TC-2",requirement_ids=["OR-1"],coverage=[])
            copied["actions"] = [{**original,"id":"observe-error","timeout_seconds":30}]
            copied["acceptance_refs"] = [{"requirement_id":"OR-1","criterion":2,"action_id":"observe-error"}]
            artifact["items"].append(copied)
        add_log_acceptance(case)
        if variant=="cross-requirement" and not complete:
            case["acceptance_refs"][1]["action_id"] = "observe"
        if complete:
            prompt = json.dumps(body,ensure_ascii=False)
            received_feedback.append(remaining+"通过标准尚缺验收动作" in prompt and
                                     (variant=="omitted" or "复用同一观察" in prompt))
            if variant=="duplicate-observation":
                copied["actions"][0].update(argv=["./controller","--simulate-start-failure"],expected_output="startup error")
            elif variant=="omitted":
                case["actions"].append({"id":"observe-error","method":"manual_observation",
                                        "instruction":"引发启动失败","expected":"看到可观察的错误提示"})
                case["acceptance_refs"].append({"requirement_id":"OR-1","criterion":2,"action_id":"observe-error"})
        add_specialty_actions(case)
        return artifact
    service.executor=kernel.execute_stage
    with local_gateway(reply) as (url,seen):
        settings.save_route(service.data_dir,engine,0,dict(endpoint=url+("/v1" if engine=="opencode" else ""),
            model="cirven-coverage-fixture",credential_env="",allow_http=False))
        run=ok(action(client,owner,run,'pin-native','configure',{'kernel':engine}))
        skipped=ok(action(client,owner,run,'native-omit','execute'))
        issues = skipped['stages'][-1]['approval_issues']
        assert remaining+"通过标准尚缺验收动作" in issues
        if variant=="duplicate-observation":
            assert any("TC-2 / observe-error" in issue and "TC-1 / observe" in issue for issue in issues)
        elif variant=="cross-requirement":
            assert any("OR-1 第 1 条" in issue and "OR-2 第 1 条" in issue and "复用同一观察" in issue
                       for issue in issues)
        assert action(client,owner,skipped,'native-false-pass','approve').status_code==409
        with service.store.connect() as db:
            assert not db.execute("SELECT 1 FROM stage_workflow_operations WHERE operation_id='native-false-pass'").fetchone()
        complete=True
        corrected=ok(action(client,owner,skipped,'native-correct','execute'))
        assert not corrected['stages'][-1]['approval_issues']
        assert corrected['stages'][-1]['stage_session_id']==skipped['stages'][-1]['stage_session_id']
        assert ok(action(client,owner,corrected,'native-approved','approve'))['status']=='completed'
    assert received_feedback and all(received_feedback)
    messages=[row for row in seen if urlsplit(row["path"]).path.endswith(("messages","chat/completions"))]
    assert len(messages)>=2 and all(row["model"]=="cirven-coverage-fixture" for row in messages)


@pytest.mark.parametrize("engine", ["opencode", "claude-code"])
def test_original_kernel_cannot_cover_grouped_requirements_by_labels(client, monkeypatch, engine):
    from copy import deepcopy
    from test_engineering_stage_contracts import INPUT, REQ
    from test_stage_workflow_runs import action, define, node, ok, scope, start

    if not settings.bundled(engine):
        pytest.skip("No native workflow kernel installed for this platform")
    monkeypatch.setattr(kernel,"TIME_LIMIT",45)
    service = client.app.state.stage_workflows
    service.executor = kernel.execute_stage
    owner = scope(client, 'Native source coverage audit')
    define(client,owner,[{**node('R'),'kind':'requirements'}])
    run = start(client,owner)
    repaired = False
    feedback = []

    def reply(body):
        artifact = deepcopy(REQ)
        row = artifact["items"][0]
        row["source_ur"] = ["UR-001","UR-002"]
        artifact["items"] = [row]
        if repaired:
            feedback.append("合并多条原文" in json.dumps(body,ensure_ascii=False))
            row["acceptance"].append("启动日志含本次启动记录")
            row["source_acceptance"] = [{"source_id":"UR-001","criteria":[1]},
                                        {"source_id":"UR-002","criteria":[2]}]
        return artifact

    with local_gateway(reply) as (url, _):
        settings.save_route(service.data_dir,engine,0,dict(endpoint=url+("/v1" if engine=="opencode" else ""),
            model="cirven-source-criteria-fixture",credential_env="",allow_http=False))
        run = ok(action(client,owner,run,'pin-native-sources','configure',{'kernel':engine}))
        run = ok(action(client,owner,run,'native-label-only','execute',{'user_input':INPUT}))
        assert any("合并多条原文" in issue for issue in run['stages'][0]['approval_issues'])
        assert action(client,owner,run,'native-label-denied','approve').status_code==409
        session = run['stages'][0]['stage_session_id']
        repaired = True
        run = ok(action(client,owner,run,'native-map-sources','execute'))
        assert run['stages'][0]['stage_session_id']==session
        assert ok(action(client,owner,run,'native-map-approved','approve'))['status']=='completed'
    assert feedback and all(feedback)


@pytest.mark.parametrize("engine", ["opencode", "claude-code"])
def test_original_kernel_cannot_omit_a_registered_requirement_in_revision(client, monkeypatch, engine):
    from copy import deepcopy
    from test_engineering_stage_contracts import APPROVED, INPUT
    from test_stage_workflow_runs import action, define, node, ok, scope, start

    if not settings.bundled(engine):
        pytest.skip("No native workflow kernel installed for this platform")
    monkeypatch.setattr(kernel,"TIME_LIMIT",45)
    service = client.app.state.stage_workflows
    service.executor = kernel.execute_stage
    owner = scope(client,'Native retained requirement review')
    define(client,owner,[{**node('R'),'kind':'requirements'}])
    run = start(client,owner)
    original = {**owner,'conversation_id':run['stages'][0]['stage_session_id']}
    requirement = '导出文件要保留原审核人姓名'
    attempts = []
    emit_requirement = True

    def reply(body):
        attempts.append(json.dumps(body,ensure_ascii=False))
        artifact = deepcopy(APPROVED['requirements'])
        if emit_requirement:
            artifact['items'].append({**artifact['items'][1],'id':'OR-3','source_ur':['UR-A001'],
                                      'acceptance':['导出文件保留原审核人姓名']})
        return artifact

    with local_gateway(reply) as (url, _):
        settings.save_route(service.data_dir,engine,0,dict(endpoint=url+('/v1' if engine=='opencode' else ''),
            model='cirven-retained-requirement-fixture',credential_env='',allow_http=False))
        run = ok(action(client,original,run,'pin-native-revision','configure',{'kernel':engine}))
        run = ok(action(client,original,run,'register-native-source','supplement',
                        {'text':requirement,'source_type':'requirement'}))
        run = ok(action(client,original,run,'native-baseline','execute',{'user_input':INPUT}))
        run = ok(action(client,original,run,'approve-native-baseline','approve'))
        run = ok(action(client,original,run,'revise-native','revise',{'text':'复核导出格式'},node_id='R'))
        revised = {**owner,'conversation_id':run['stages'][0]['stage_session_id']}
        assert revised!=original
        emit_requirement = False
        run = ok(action(client,revised,run,'native-revision-omits-source','execute'))
        assert not run['stages'][0].get('error')
        assert any('UR-A001' in issue for issue in run['stages'][0]['approval_issues'])
        assert action(client,revised,run,'approve-native-omission','approve').status_code==409
        emit_requirement = True
        run = ok(action(client,revised,run,'native-revision-restores-source','execute'))
        assert ok(action(client,revised,run,'approve-native-revision','approve'))['status']=='completed'
    assert len(attempts)>=3 and all(requirement in prompt for prompt in attempts)


@pytest.mark.parametrize("engine", ["opencode", "claude-code"])
def test_original_kernel_cannot_reuse_a_retired_original_requirement_id(client, monkeypatch, engine):
    from copy import deepcopy
    from test_engineering_stage_contracts import APPROVED, INPUT, source_urs
    from test_stage_workflow_runs import action, define, node, ok, scope, start

    if not settings.bundled(engine):
        pytest.skip("No native workflow kernel installed for this platform")
    monkeypatch.setattr(kernel,"TIME_LIMIT",45)
    service = client.app.state.stage_workflows
    service.executor = kernel.execute_stage
    owner = scope(client,'Native original requirement identities')
    define(client,owner,[{**node('R'),'kind':'requirements'}])
    run = start(client,owner)
    original = {**owner,'conversation_id':run['stages'][0]['stage_session_id']}
    expected = source_urs(INPUT)
    expected['UR-003'] = '导出保留审批人全名'
    current = expected.copy()
    received = []

    def reply(body):
        received.append(json.dumps(body,ensure_ascii=False))
        row = APPROVED['requirements']['items'][0]
        return {'summary':'已整理需求','items':[
            {**deepcopy(row),'id':f'OR-{ident[3:]}','title':text,'source_ur':[ident],'acceptance':[text]}
            for ident,text in current.items()]}

    with local_gateway(reply) as (url, _):
        settings.save_route(service.data_dir,engine,0,dict(endpoint=url+('/v1' if engine=='opencode' else ''),
            model='cirven-original-id-fixture',credential_env='',allow_http=False))
        run = ok(action(client,original,run,'pin-native-baseline','configure',{'kernel':engine}))
        run = ok(action(client,original,run,'native-baseline','execute',
                        {'user_input':{'ur':'\n'.join(expected.values())}}))
        run = ok(action(client,original,run,'approve-native-baseline','approve'))
        run = ok(action(client,original,run,'revise-native-ids','revise',{'text':'核对编号'},node_id='R'))
        revision = {**owner,'conversation_id':run['stages'][0]['stage_session_id']}
        run = ok(action(client,revision,run,'retire-one','change_original_requirement',{
            'source_id':'UR-002','before':expected['UR-002'],'after':None,'reason':'改由运维记录处理',
        }))
        current = {'UR-001':expected['UR-001'],'UR-002':expected['UR-003']}
        run = ok(action(client,revision,run,'reused-id','execute'))
        errors = ' '.join(run['stages'][0]['approval_issues'])
        assert 'UR-002' in errors and 'UR-003' in errors
        assert action(client,revision,run,'reject-reuse','approve').status_code==409
        current = {key:value for key,value in expected.items() if key!='UR-002'}
        run = ok(action(client,revision,run,'preserved-ids','execute'))
        assert ok(action(client,revision,run,'approve-preserved','approve'))['status']=='completed'
    assert len(received)>=3 and all('UR-003' in request for request in received)


@pytest.mark.parametrize("engine", ["opencode", "claude-code"])
def test_original_kernel_requires_matching_criterion_decisions_at_both_approvals(client, monkeypatch, engine):
    from copy import deepcopy
    from test_engineering_stage_contracts import INPUT, decision_workflow_fixture
    from test_stage_workflow_runs import action, define, node, ok, scope, start

    if not settings.bundled(engine):
        pytest.skip("No native workflow kernel installed for this platform")
    monkeypatch.setattr(kernel,"TIME_LIMIT",45)
    store = client.app.state.stage_workflows
    artifacts = decision_workflow_fixture()
    owner = scope(client,"Native criterion decisions")
    nodes = [{**node("R"),"kind":"requirements"},{**node("A",["R"]),"kind":"alternatives"},
             {**node("C",["R"]),"kind":"cases"},{**node("D",["R","A","C"]),"kind":"design"}]
    define(client,owner,nodes)
    run = start(client,owner)
    store.executor = lambda context: {"artifact":artifacts[context["kind"]]}
    run = ok(action(client,owner,run,"requirements","execute",{"user_input":INPUT}))
    run = ok(action(client,owner,run,"approve-requirements","approve"))

    proposal = deepcopy(artifacts["alternatives"])
    proposal["items"].pop()
    received = []

    def reply(body):
        received.append(json.dumps(body,ensure_ascii=False))
        return proposal

    with local_gateway(reply) as (url, _):
        settings.save_route(store.data_dir,engine,0,dict(endpoint=url+("/v1" if engine=="opencode" else ""),
            model="cirven-decision-criteria-fixture",credential_env="",allow_http=False))
        store.executor = kernel.execute_stage
        run = ok(action(client,owner,run,"pin-alternatives","configure",{"kernel":engine}))
        run = ok(action(client,owner,run,"omit-one","execute"))
        assert any("OR-1 第 2 条" in issue and "三级方案" in issue for issue in run["stages"][1]["approval_issues"])
        assert action(client,owner,run,"reject-omission","approve").status_code==409
        proposal = deepcopy(artifacts["alternatives"])
        candidate_a,_,candidate_c = proposal["items"][0]["candidates"]
        candidate_c["evaluations"] = {key:value+"！" for key,value in candidate_a["evaluations"].items()}
        run = ok(action(client,owner,run,"copy-evaluations","execute"))
        assert any("a、c 的全部评价重复" in issue for issue in run["stages"][1]["approval_issues"])
        blocked = action(client,owner,run,"reject-copy","approve")
        assert blocked.status_code==409 and "a、c 的全部评价重复" in blocked.text
        current = ok(client.get("/api/stage-workflows/runs/"+run["id"],params=owner))
        assert current["revision"]==run["revision"] and current["active_node_id"]=="A"
        assert current["stages"][1]["status"]=="review" and "approval_sha256" not in current["stages"][1]
        with store.store.connect() as db:
            assert db.execute("SELECT 1 FROM stage_workflow_operations WHERE operation_id='reject-copy'").fetchone() is None
        proposal = artifacts["alternatives"]
        run = ok(action(client,owner,run,"complete-criteria","execute"))
        run = ok(action(client,owner,run,"approve-alternatives","approve"))
        store.executor = lambda context: {"artifact":artifacts[context["kind"]]}
        run = ok(action(client,owner,run,"cases","execute"))
        run = ok(action(client,owner,run,"approve-cases","approve"))

        proposal = deepcopy(artifacts["design"])
        first,second = (item["behavior_scenarios"] for item in proposal["items"])
        first[0],second[0] = second[0],first[0]
        store.executor = kernel.execute_stage
        run = ok(action(client,owner,run,"pin-design","configure",{"kernel":engine}))
        run = ok(action(client,owner,run,"swap-scenarios","execute"))
        assert any("DS-1 / S-3" in issue for issue in run["stages"][3]["approval_issues"])
        assert action(client,owner,run,"reject-swap","approve").status_code==409
        proposal = artifacts["design"]
        run = ok(action(client,owner,run,"use-correct-leaves","execute"))
        assert ok(action(client,owner,run,"approve-design","approve"))["status"]=="completed"
    assert any("尚未落实到三级方案" in prompt for prompt in received)
    assert any("a、c 的全部评价重复" in prompt for prompt in received)
    assert any("未采用覆盖该标准" in prompt for prompt in received)


@pytest.mark.parametrize("engine", ["opencode", "claude-code"])
def test_native_requirement_plan_needs_a_local_source_review(client, monkeypatch, engine):
    from test_stage_workflow_runs import REVIEW_UR, action, define, node, ok, scope, source_review_artifact, start

    if not settings.bundled(engine):
        pytest.skip("No native workflow kernel installed for this platform")
    monkeypatch.setattr(kernel,"TIME_LIMIT",45)
    owner = scope(client)
    define(client,owner,[{**node('R'),'kind':'requirements'}])
    run = start(client,owner)
    store = client.app.state.stage_workflows
    proposal = source_review_artifact()
    with local_gateway(lambda body:proposal) as (url, _):
        settings.save_route(store.data_dir,engine,0,dict(endpoint=url+("/v1" if engine=="opencode" else ""),
            model="cirven-approval-fixture",credential_env="",allow_http=False))
        store.executor = kernel.execute_stage
        run = ok(action(client,owner,run,'pin-review-engine','configure',{'kernel':engine}))
        run = ok(action(client,owner,run,'first-native-plan','execute',{'user_input':{'ur':'\n'.join(REVIEW_UR)}}))
        stage = run['stages'][0]
        assert not stage['approval_issues'] and not stage['source_clauses']
        old_basis = stage['source_review']
        assert action(client,owner,run,'no-local-review','approve',{}).status_code==409
        proposal = source_review_artifact(revised=True)
        run = ok(action(client,owner,run,'revised-native-plan','execute'))
        assert action(client,owner,run,'stale-local-review','approve',{'source_review':old_basis}).status_code==409
        basis = run['stages'][0]['source_review']
        run = ok(action(client,owner,run,'current-local-review','approve',{'source_review':basis}))
        assert run['status']=='completed'
        assert run['stages'][0]['source_review_receipt']['basis_sha256']==basis['basis_sha256']


@pytest.mark.parametrize("engine", ["opencode", "claude-code"])
def test_original_kernel_cannot_approve_a_compound_request_with_a_missing_clause(client, monkeypatch, engine):
    from test_stage_workflow_runs import COMPOUND_PARTS, COMPOUND_UR, action, compound_requirement_artifact, define, node, ok, scope, start

    if not settings.bundled(engine):
        pytest.skip("No native workflow kernel installed for this platform")
    monkeypatch.setattr(kernel,"TIME_LIMIT",45)
    owner = scope(client)
    define(client,owner,[{**node('R'),'kind':'requirements'}])
    run = start(client,owner)
    store = client.app.state.stage_workflows
    received = []
    proposal = compound_requirement_artifact('partial-clause')

    def reply(body):
        received.append(json.dumps(body,ensure_ascii=False))
        return proposal

    with local_gateway(reply) as (url, _):
        settings.save_route(store.data_dir,engine,0,dict(endpoint=url+("/v1" if engine=="opencode" else ""),
            model="cirven-source-clause-fixture",credential_env="",allow_http=False))
        store.executor = kernel.execute_stage
        run = ok(action(client,owner,run,'pin-source-engine','configure',{'kernel':engine}))
        run = ok(action(client,owner,run,'ignore-second-clause','execute',{'user_input':{'ur':COMPOUND_UR}}))
        assert run['stages'][0]['source_clauses']==COMPOUND_PARTS
        assert any('缺少通过标准的分项：2' in issue for issue in run['stages'][0]['approval_issues'])
        assert action(client,owner,run,'reject-second-clause','approve').status_code==409
        proposal = compound_requirement_artifact('complete-clauses')
        run = ok(action(client,owner,run,'include-second-clause','execute'))
        assert ok(action(client,owner,run,'approve-both-clauses','approve'))['status']=='completed'
    assert len(received)>=2 and all('source_clauses' in payload and '保存启动日志' in payload for payload in received)
    assert any('缺少通过标准的分项：2' in payload for payload in received)


@pytest.mark.parametrize("engine", ["opencode", "claude-code"])
def test_original_kernel_cannot_approve_a_delivery_with_a_missing_required_file(client, monkeypatch, engine):
    from packages.dynamic_workflow.stage_contracts import CONTRACT_VERSION
    from test_stage_workflow_runs import DELIVERY_GUIDE, action, ok, prepare_required_delivery

    if not settings.bundled(engine):
        pytest.skip("No native workflow kernel installed for this platform")
    monkeypatch.setattr(kernel,"TIME_LIMIT",45)
    owner,run,package = prepare_required_delivery(client,CONTRACT_VERSION)
    store = client.app.state.stage_workflows
    proposal = None
    received = []

    def reply(body):
        received.append(json.dumps(body,ensure_ascii=False))
        return proposal

    def execute(context):
        nonlocal proposal
        proposal = package(context)["artifact"]
        return kernel.execute_stage(context)

    with local_gateway(reply) as (url, _):
        settings.save_route(store.data_dir,engine,0,dict(endpoint=url+("/v1" if engine=="opencode" else ""),
            model="cirven-delivery-path-fixture",credential_env="",allow_http=False))
        store.executor = execute
        run = ok(action(client,owner,run,"pin-delivery-engine","configure",{"kernel":engine}))
        run = ok(action(client,owner,run,"omit-guide","execute"))
        assert any("缺少必交文件 "+DELIVERY_GUIDE in issue for issue in run["stages"][-1]["approval_issues"])
        assert action(client,owner,run,"reject-missing-guide","approve").status_code==409
        run = ok(action(client,owner,run,"ambiguous-package","execute"))
        assert any("可移植格式下冲突" in issue for issue in run["stages"][-1]["approval_issues"])
        assert action(client,owner,run,"reject-ambiguous-package","approve").status_code==409
        run = ok(action(client,owner,run,"complete-package","execute"))
        assert ok(action(client,owner,run,"approve-complete-delivery","approve"))["status"]=="completed"
    assert len(received)>=3 and all(DELIVERY_GUIDE in request for request in received)
    assert any("缺少必交文件" in request for request in received)
    assert any("可移植格式下冲突" in request for request in received)


@pytest.mark.parametrize("engine", ["opencode", "claude-code"])
def test_specialty_labels_and_incomplete_receipts_cannot_pass_with_native_kernels(client, monkeypatch, engine):
    from copy import deepcopy
    from packages.dynamic_workflow.stage_contracts import CONTRACT_VERSION
    from test_engineering_stage_contracts import APPROVED, INPUT, add_log_acceptance, add_specialty_actions
    from test_stage_workflow_runs import action, define, node, ok, scope, start

    if not settings.bundled(engine):
        pytest.skip("No native workflow kernel installed for this platform")
    service = client.app.state.stage_workflows
    monkeypatch.setattr(kernel, "TIME_LIMIT", 45)
    owner = scope(client, "Specialty coverage and observations")
    define(client, owner, [{**node('R'),'kind':'requirements'}, {**node('C',['R']),'kind':'cases'},
                           {**node('T',['C']),'kind':'testing'}])
    run = start(client, owner)
    assert run['contract_version'] == CONTRACT_VERSION
    requirements = deepcopy(APPROVED['requirements'])
    requirements['items'][0]['surfaces'].append('hardware')
    service.executor = lambda _: {'artifact':requirements}
    run = ok(action(client,owner,run,'execute-req','execute',{'user_input':INPUT}))
    run = ok(action(client,owner,run,'approve-req','approve'))
    corrected = False
    retry_prompts = []

    def reply(body):
        artifact = deepcopy(APPROVED['cases'])
        case = artifact['items'][0]
        case['coverage'].append('hardware')
        if corrected:
            retry_prompts.append(json.dumps(body,ensure_ascii=False))
            case['actions'] = []
            add_specialty_actions(case)
            add_log_acceptance(case,"specialty-runtime")
        else:
            case['actions'] = [{'id':'file','method':'text_equals','path':'status.txt','expected':'ready'}]
            case['coverage_refs'] = [{'coverage':kind,'action_id':'file'} for kind in case['coverage']]
        return artifact

    service.executor = kernel.execute_stage
    with local_gateway(reply) as (url, _):
        settings.save_route(service.data_dir,engine,0,dict(endpoint=url+("/v1" if engine=="opencode" else ""),
            model="cirven-specialty-fixture",credential_env="",allow_http=False))
        run = ok(action(client,owner,run,'use-native','configure',{'kernel':engine}))
        run = ok(action(client,owner,run,'fabricated-coverage','execute'))
        blocked = "TC-1 / file 的方法无法核验硬件联动专项"
        assert any(blocked in detail for detail in run['stages'][1]['approval_issues'])
        assert action(client,owner,run,'reject-specialty-labels','approve').status_code==409
        corrected = True
        run = ok(action(client,owner,run,'concrete-coverage','execute'))
        assert not run['stages'][1]['approval_issues']
        assert any(blocked in prompt for prompt in retry_prompts)
        run = ok(action(client,owner,run,'approve-specialty-plan','approve'))

    case = run['stages'][1]['artifact']['items'][0]
    child = {**owner,'conversation_id':run['stages'][2]['stage_session_id']}

    def observe(current, item):
        return ok(action(client,child,current,'record-'+item['id'],'record_manual_check',{
            'case_id':case['id'],'action_id':item['id'],'status':'passed',
            'environment':'受控测试夹具','observation':item['expected']}))

    for check in case['actions'][:-1]:
        run = observe(run,check)
    assert run['stages'][2]['artifact']['items'][0]['status']=='not_run'
    assert action(client,owner,run,'reject-unobserved-specialty','approve').status_code==409
    run = observe(run,case['actions'][-1])
    assert run['stages'][2]['artifact']['items'][0]['status']=='passed'
    assert not run['stages'][2]['approval_issues']
    assert ok(action(client,owner,run,'approve-all-specialties','approve'))['status']=='completed'


@pytest.mark.parametrize("engine", ["opencode", "claude-code"])
def test_native_kernels_get_readback_but_cannot_override_sample_time(tmp_path, monkeypatch, engine):
    from copy import deepcopy
    from packages.domain.native_capabilities import NativeCapabilities
    from packages.domain.store import Store
    from packages.dynamic_workflow.stage_assertions import case_receipt_issues
    from packages.dynamic_workflow.stage_contracts import CONTRACT_VERSION
    from test_engineering_stage_contracts import APPROVED
    from test_stage_connector_calls import install_readback_meter, readback_action

    if not settings.bundled(engine):
        pytest.skip("No native workflow kernel installed for this platform")
    monkeypatch.setattr(kernel, "TIME_LIMIT", 45)
    mode, _ = install_readback_meter(tmp_path, NativeCapabilities(Store(tmp_path/"register.sqlite3"), tmp_path))
    action = readback_action()
    base = {**stage(tmp_path,engine), "kind":"testing", "contract_version":CONTRACT_VERSION,
            "approved_by_kind":{"cases":{"items":[{"id":"TC-1","actions":[action]}]}}}
    base["capabilities"]["mcp"] = ["meter"]
    tool = ("cirven_" if engine=="opencode" else "mcp__cirven__")+"call_connector"
    payload = {"case_id":"TC-1", "server":"meter", "tool":"measure", "arguments":action["arguments"],
               "check_pointer":action["pointer"],"expected_json":action["expected_json"]}
    returned = []

    def reply(body):
        names = {item.get("name") or item.get("function",{}).get("name") for item in body.get("tools",[])}
        if tool not in names:
            return "Cirven test"
        records = files.operation_receipts(ctx)
        if not records:
            return {"_call":(tool,payload)}
        record, = records
        messages = json.dumps(body.get("messages",[]),ensure_ascii=False)
        returned.append(record["id"] in messages and "hardware_readback" in messages and "DUT-07" in messages)
        artifact = deepcopy(APPROVED["testing"])
        artifact["items"][0].update(status="passed",evidence_refs=[record["id"]],rework=[])
        return artifact

    with local_gateway(reply) as (url, _):
        settings.save_route(tmp_path,engine,0,dict(endpoint=url+("/v1" if engine=="opencode" else ""),
            model="cirven-hardware-fixture",credential_env="",allow_http=False))
        for variant in ("cached","fresh"):
            ctx = {**base,"operation_id":"read-"+variant}
            mode.write_text(variant)
            result = kernel.execute_stage(ctx)
            record, = result["verified_evidence"]
            assert (record["status"]=="passed") == (variant=="fresh")
            errors = case_receipt_issues(result["artifact"],base["approved_by_kind"],[record])
            assert bool(errors) == (variant=="cached")
    assert returned and all(returned)


@pytest.mark.parametrize("engine",["opencode","claude-code"])
@pytest.mark.parametrize("variant",["exact-output","contrast-input","direct-program","stderr-only"])
def test_native_kernels_receive_and_cannot_override_container_observation(tmp_path,monkeypatch,engine,variant):
    from copy import deepcopy
    from packages.dynamic_workflow.stage_assertions import case_receipt_issues
    from packages.dynamic_workflow.stage_contracts import CONTRACT_VERSION
    from test_engineering_stage_contracts import APPROVED

    if os.name!="posix" or not settings.bundled(engine):
        pytest.skip("Requires a native kernel and the test-owned POSIX OCI driver")
    paired = variant in ("contrast-input","direct-program")
    direct = variant=="direct-program"
    image = "sha256:"+"1"*64
    driver = tmp_path/"docker"
    driver.write_text(f"#!{sys.executable}\n"
        "import csv, json, pathlib, subprocess, sys, tempfile\n"
        "if sys.argv[1]=='image':\n"
        "    print(json.dumps([{'Id':sys.argv[-1],'Os':'linux','Config':{}}]))\n"
        "elif sys.argv[1]=='run':\n"
        "    mode=pathlib.Path(__file__).with_name('observed.txt').read_bytes()\n"
        "    boot=sys.argv[sys.argv.index('-c')+1]\n"
        "    if 'Approved program digest mismatch' in boot and mode!=b'constant':\n"
        "        descriptor=next(csv.reader([sys.argv[sys.argv.index('--mount')+1]]))\n"
        "        source=next(item.removeprefix('source=') for item in descriptor if item.startswith('source='))\n"
        "        boot,label,delay,_,_,path,sha,marker,*args=sys.argv[sys.argv.index('-c')+1:]\n"
        "        with tempfile.TemporaryDirectory() as work:\n"
        "            code=subprocess.run(['/bin/sh','-c',boot,label,delay,source,str(pathlib.Path(work)/'run'),path,sha,marker,*args],input=sys.stdin.buffer.read()).returncode\n"
        "        sys.exit(code)\n"
        "    elif '--interactive' not in sys.argv:\n"
        "        if mode==b'stderr-only': sys.stderr.buffer.write(b'status=ready\\n')\n"
        "        else: sys.stdout.buffer.write(mode)\n"
        "    elif sys.stdin.buffer.read()==b'BAD\\n' and mode!=b'constant':\n"
        "        print('status=retry'); sys.exit(2)\n"
        "    else:\n"
        "        print('status=ready')\n",
        encoding="utf-8")
    driver.chmod(0o700)
    observed = tmp_path/"observed.txt"
    monkeypatch.setenv("CIRVEN_WORKFLOW_CONTAINER_EXE",str(driver))
    monkeypatch.setenv("CIRVEN_WORKFLOW_CONTAINER_IMAGE",image)
    monkeypatch.setattr(kernel,"TIME_LIMIT",45)
    case = {"id":"TC-1","actions":[{"id":"status","method":"container_suite","argv":["./approved-status"],
             "timeout_seconds":15,"image_id":image,"expected_output":"status=ready\n"}]}
    if paired:
        case["actions"][0]["input_pair"] = {"normal_stdin":"READY\n","control_stdin":"BAD\n",
            "control_expected_output":"status=retry\n","control_exit_code":2}
    base = {**stage(tmp_path,engine,["run_check"]),"kind":"testing","contract_version":CONTRACT_VERSION,
            "approved_by_kind":{"cases":{"items":[case]}}}
    command = ["./approved-status"]
    if direct:
        subject = files.file_write({**base,"stage_session_id":"development"},"dist/status",
            '#!/bin/sh\nread -r input\nif [ "$input" = READY ]; then echo status=ready; else echo status=retry; exit 2; fi\n',"")
        identity = {"path":subject["path"],"sha256":subject["sha256"],"file_receipt_id":subject["id"],
                    "node_id":"dev","stage_session_id":"development","approval_sha256":"a"*64}
        base.update(approved_evidence=[subject],approved_subjects={subject["path"]:identity},
                    require_runtime_target=True)
        case["coverage_refs"] = [{"coverage":"runtime","action_id":"status"}]
        command = ["./dist/status"]
        case["actions"][0].update(argv=command,subject_path=subject["path"])
    tool=("cirven_" if engine=="opencode" else "mcp__cirven__")+"run_suite"
    received = []
    def reply(body):
        names = {item.get("name") or item.get("function",{}).get("name") for item in body.get("tools",[])}
        if tool not in names:
            return "Cirven test"
        records = files.operation_receipts(ctx)
        if not records:
            return {"_call":(tool,{"case_id":"TC-1","argv":command,"timeout_seconds":15})}
        record, = records
        messages = json.dumps(body.get("messages",[]),ensure_ascii=False)
        received.append(record["id"] in messages and "output_matches" in messages and "stderr" in messages
                        and (not paired or "expected_exit_code" in messages))
        artifact = deepcopy(APPROVED["testing"])
        artifact["items"][0].update(status="passed",evidence_refs=[record["id"]],rework=[])
        return artifact
    with local_gateway(reply) as (gateway,seen):
        settings.save_route(tmp_path,engine,0,dict(endpoint=gateway+("/v1" if engine=="opencode" else ""),
            model="cirven-observation-fixture",credential_env="",allow_http=False))
        for index,actual in enumerate([b"",b"status=ready\n"]):
            ctx = {**base,"operation_id":f"tested-{index}"}
            bad_output = b"constant" if paired else b"stderr-only" if variant=="stderr-only" else b""
            observed.write_bytes(bad_output if index==0 else actual)
            result = kernel.execute_stage(ctx)
            record, = result["verified_evidence"]
            assert record["exit_code"]==0
            if paired:
                assert record["output_matches"] and record["control"]["output_matches"]==bool(actual)
                assert record["control"]["exit_code"]==(2 if actual else 0)
            else:
                assert record["output_matches"]==bool(actual)
            if variant=="stderr-only":
                assert record["stderr"]["matches"]==bool(actual)
            if direct:
                assert record.get("subject")== (identity if actual else None)
            assert bool(case_receipt_issues(result["artifact"],base["approved_by_kind"],[record],
                                            require_streams=True))!=bool(actual)
    assert len(received)>=2 and all(received)
    assert any(tool in row["tools"] for row in seen)


@pytest.mark.parametrize("engine",["opencode","claude-code"])
def test_original_kernel_registers_only_complete_design_files(tmp_path,monkeypatch,engine):
    from copy import deepcopy
    from packages.dynamic_workflow.stage_runs import StageRuns
    from packages.dynamic_workflow.stage_assertions import count_complete_design_items
    from packages.dynamic_workflow.stage_contracts import CONTRACT_VERSION
    from test_engineering_stage_contracts import APPROVED

    if not settings.bundled(engine):
        pytest.skip("No native workflow kernel installed for this platform")
    monkeypatch.setattr(kernel,"TIME_LIMIT",45)
    ctx=stage(tmp_path,engine,["workspace_write"])
    first=files.file_write({**ctx,"stage_session_id":"last-approved"},"src/start.py","previous implementation","")
    second=files.file_write(ctx,"src/recover.py","fixed implementation","")
    design={"id":"DS-1","directory":"src","implementation_files":[first["path"],second["path"]]}
    ctx.update(kind="development",contract_version=CONTRACT_VERSION,approved_evidence=[first],
               prior_evidence=[first,second],approved_by_kind={"design":{"items":[design]}})
    tool=("cirven_" if engine=="opencode" else "mcp__cirven__")+"complete_design_item"
    feedback=[]
    for corrected in (False,True):
        submitted=False
        refs=[first["id"],second["id"]] if corrected else [first["id"]]
        def reply(body):
            nonlocal submitted
            names = {item.get("name") or item.get("function",{}).get("name") for item in body.get("tools",[])}
            if tool not in names:
                return "Cirven design review"
            if not submitted:
                submitted=True
                return {"_call":(tool,{"design_id":"DS-1","file_receipts":refs})}
            artifact = deepcopy(APPROVED["development"])
            if not corrected:
                feedback.append("缺少必交文件的当前回执：src/recover.py" in json.dumps(body,ensure_ascii=False))
            elif records := files.operation_receipts(attempt):
                artifact["items"][0]["evidence_refs"] = [records[0]["id"]]
            return artifact
        attempt={**ctx,"operation_id":"complete" if corrected else "skip-file"}
        with local_gateway(reply) as (url,seen):
            settings.save_route(tmp_path,engine,int(corrected),dict(endpoint=url+("/v1" if engine=="opencode" else ""),
                model="cirven-design-files-fixture",credential_env="",allow_http=False))
            output=kernel.execute_stage(attempt)
        assert any(tool in row["tools"] for row in seen)
        assert output["artifact"]["items"][0]["status"]=="done"
        current=output["verified_evidence"]
        assert len(current)==int(corrected)
        evidence=[*ctx["prior_evidence"],*current]
        assert count_complete_design_items([design],evidence,require_design_output=True)==int(corrected)
        assert bool(StageRuns._evidence_issues("development",output["artifact"],evidence,
                                              designs={design["id"]:design}))!=corrected
        if corrected:
            assert current[0]["file_refs"]==refs
    assert feedback and all(feedback)


@pytest.mark.parametrize("engine",["opencode","claude-code"])
def test_original_kernel_stops_repeated_rejected_writes_and_preserves_receipt(tmp_path,monkeypatch,engine):
    if not settings.bundled(engine):
        pytest.skip("No native workflow kernel installed for this platform")
    monkeypatch.setattr(kernel,"TIME_LIMIT",35)
    ctx=stage(tmp_path,engine,["workspace_write"])
    tool=("cirven_" if engine=="opencode" else "mcp__cirven__")+"workspace_write"
    attempts=[]
    def reply(_):
        attempts.append(tool)
        if len(attempts)>12:
            return _response()
        return {"_call":(tool,{"path":"src/status.json","content":"{}","expected_sha256":""})}
    with local_gateway(reply) as (url,seen):
        settings.save_route(tmp_path,engine,0,dict(endpoint=url+("/v1" if engine=="opencode" else ""),
            model="cirven-loop-fixture",credential_env="",allow_http=False))
        with pytest.raises(ValueError,match="同一工具操作连续失败"):
            kernel.execute_stage(ctx)
    assert 4<=len(attempts)<=12,len(attempts)
    assert any(tool in row["tools"] for row in seen)
    file,=files.operation_receipts(ctx)
    assert (file["kind"],file["path"])==("file","src/status.json")
    assert files.read_evidence_file(tmp_path,file)==("status.json",b"{}")


def test_tool_failure_streak_changes_with_arguments_or_a_success(tmp_path):
    from packages.dynamic_workflow.stage_tool_server import ToolError, _ToolBudget, _guard

    marker=tmp_path/"node.limit"
    budget=_ToolBudget(marker)
    observed=[]
    def change(path,expected=""):
        observed.append((path,expected))
        if expected!="current":
            raise ValueError("File already exists")
        return path
    write=_guard({},change,budget)
    for path in ("first","first","second","second"):
        with pytest.raises(ToolError,match="File already exists"):
            write(path)
    assert write("second",expected="current")=="second"
    for _ in range(2):
        with pytest.raises(ToolError,match="File already exists"):
            write("second")
    assert not marker.exists()
    with pytest.raises(ToolError,match="File already exists"):
        write(path="second",expected="")
    assert marker.read_text()=="repeated-error"
    with pytest.raises(ToolError,match="停止条件"):
        write("different",expected="current")
    assert len(observed)==8


def test_tool_dispatch_budget_covers_external_calls_and_keeps_its_first_stop_reason(tmp_path,monkeypatch):
    from packages.dynamic_workflow import stage_tool_server as broker

    monkeypatch.setattr(broker,"TOOL_CALL_LIMIT",3)
    marker=tmp_path/"node.limit"
    budget=broker._ToolBudget(marker)
    seen=[]
    async def device_status():
        seen.append("poll")
        return "ready" if len(seen)==3 else "pending"
    poll=broker._guard({},device_status,budget)
    async def exercise():
        assert [await poll() for _ in range(3)]==["pending","pending","ready"]
        with pytest.raises(broker.ToolError,match="调用已达上限"):
            await poll()
        with pytest.raises(broker.ToolError,match="停止条件"):
            await poll()
    asyncio.run(exercise())
    assert len(seen)==3 and marker.read_text()=="tool-count"


@pytest.mark.parametrize("engine",["opencode","claude-code"])
def test_real_original_cli_with_only_selected_mcp_tools(tmp_path,monkeypatch,engine):
    if not settings.bundled(engine):pytest.skip("No native workflow kernel installed for this platform")
    monkeypatch.setenv("CIRVEN_STAGE_TEST_KEY","test-local")
    monkeypatch.setattr(kernel,"TIME_LIMIT",55)
    ctx=stage(tmp_path,engine,["workspace_read"])
    with local_gateway() as (base,seen):
        settings.save_route(tmp_path,engine,0,dict(endpoint=base+("/v1" if engine=="opencode" else ""),
            model="cirven-internal-qa",credential_env="CIRVEN_STAGE_TEST_KEY",allow_http=False))
        ctx["policy_pin"]=settings.freeze_policy(tmp_path,ctx)
        try:
            result=kernel.execute_stage(ctx)
        finally:
            print("WORKFLOW_ENGINE_WIRE",engine,json.dumps(seen,ensure_ascii=False))
        assert result["questions"]==_response()["questions"] and result["verified_evidence"]==[]
        generations=[s for s in seen if s["authorized"] and s["model"]=="cirven-internal-qa"]
        assert generations
        offered={t for g in generations for t in g["tools"]}
        expected=("cirven_workspace_read" if engine=="opencode" else "mcp__cirven__workspace_read")
        assert expected in offered
        assert not offered-{expected},offered
        assert not list((settings.home(tmp_path)/"sessions").iterdir())


def test_scoped_file_and_case_receipts(tmp_path):
    ctx=stage(tmp_path,"opencode")
    ctx["approved_by_kind"]={"design":{"items":[{"id":"DS-1"}]}}
    receipt=files.file_write(ctx,"src/status.json",'{"ok":true}',"")
    closed=files.complete_design_item(ctx,"DS-1",[receipt["id"]])
    assert closed["file_refs"]==[receipt["id"]]
    isolated={**ctx,"stage_session_id":"node-2","approved_by_kind":{"cases":{"items":[{"id":"TC-1","actions":[
        {"id":"contents","method":"text_equals","path":"src/status.json","expected":"no"},
        {"id":"parse","method":"json_valid","path":"src/status.json","expected":""}]}]}}}
    assert files.file_list(isolated)==[]
    isolated["approved_evidence"]=[receipt]
    bad=files.check(isolated,"TC-1","src/status.json","text_equals","no")
    good=files.check(isolated,"TC-1","src/status.json","json_valid","")
    assert bad["exit_code"]==1 and good["exit_code"]==0
    with pytest.raises(ValueError):files.check(isolated,"TC-2","src/status.json","json_valid","")
    with pytest.raises(ValueError):files.file_write(ctx,"../escape","oops","")
    with pytest.raises(ValueError):files.file_write(ctx,"src/status.json","v2","")
    assert files.read_evidence_file(tmp_path,receipt)==("status.json",b'{"ok":true}')
    with pytest.raises(ValueError):files.read_evidence_file(tmp_path,{**receipt,"path":"x"})


def test_managed_update_rollback_and_budget(tmp_path):
    ctx=stage(tmp_path,"opencode")
    with pytest.raises(ValueError):files.claim_delegate(ctx)
    ctx["max_subagents"]=1
    files.claim_delegate(ctx)
    with pytest.raises(ValueError):files.claim_delegate(ctx)
    source=tmp_path/"source.bin"
    digests=[]
    import hashlib
    for i in range(2):
        source.write_bytes(bytes([i+1]));h=hashlib.sha256(source.read_bytes()).hexdigest();digests.append(h)
        settings.install(tmp_path,"opencode",i,str(source),h,f"v{i}")
    settings.activate(tmp_path,"opencode",2,digests[0])
    assert settings.catalog(tmp_path)["kernels"][0]["active"]==digests[0]
    with pytest.raises(Conflict):settings.activate(tmp_path,"opencode",2,digests[1])
    with pytest.raises(InvalidInput):settings.install(tmp_path,"opencode",3,str(source),"f"*64,"v3")


def test_owned_native_delegate_has_no_tools_and_exhausts_node_limit(tmp_path,monkeypatch):
    engine="claude-code"
    if not settings.bundled(engine):pytest.skip("Claude Code unavailable")
    calls=[]
    def answer(data):
        text=json.dumps(data["messages"],ensure_ascii=False)
        if not data.get("tools"):
            calls.append("child")
            return {"summary":"independent answer","items":[]}
        results=[part for msg in data["messages"] if isinstance(msg.get("content"),list)
                 for part in msg["content"] if part.get("type")=="tool_result"]
        calls.append("parent")
        if len(results)<2:return {"_call":("mcp__cirven__delegate",{"question":"Read only this isolated child question."})}
        print("DELEGATE_RESULTS",json.dumps(results,ensure_ascii=False)[:1800],flush=True)
        assert "independent answer" in str(results[0]) and results[1].get("is_error") is True
        return _response()
    monkeypatch.setenv("CIRVEN_WORKFLOW_TEST_AUTH","test-local")
    ctx=stage(tmp_path,engine,["delegate"])
    ctx["max_subagents"]=1
    with local_gateway(answer) as (url,_seen):
        settings.save_route(tmp_path,engine,0,dict(endpoint=url,model="cirven-qa",credential_env="CIRVEN_WORKFLOW_TEST_AUTH",allow_http=False))
        assert kernel.execute_stage(ctx)["questions"]==_response()["questions"]
        assert calls.count("child")==1 and calls.count("parent")==3


def test_binary_batch_and_repeatable_zip(tmp_path):
    from io import BytesIO
    from zipfile import ZipFile
    ctx=stage(tmp_path,"opencode")
    one=files.file_write_bytes(ctx,"boot.bin",b"\xff\x00","")
    with pytest.raises(ValueError):
        files.file_write_batch(ctx,[("new.bin",b"new",""),("boot.bin",b"bad","")])
    assert [f["path"] for f in files.file_list(ctx)]==["boot.bin"]
    foreign={**ctx,"stage_session_id":"delivery","approved_evidence":[one]}
    archive=files.package_files(foreign,"delivery.zip",["boot.bin"])
    name,raw=files.read_evidence_file(tmp_path,archive)
    assert name=="delivery.zip" and ZipFile(BytesIO(raw)).read("boot.bin")==b"\xff\x00"
    assert files.package_files(foreign,"delivery.zip",["boot.bin"],archive["sha256"])["sha256"]==archive["sha256"]


@pytest.mark.parametrize("engine",["opencode","claude-code"])
def test_stage_question_uses_real_kernel_without_granting_stage_tools(tmp_path,monkeypatch,engine):
    if not settings.bundled(engine):
        pytest.skip("No native workflow kernel installed for this platform")
    monkeypatch.setenv("CIRVEN_STAGE_TEST_KEY","test-local")
    monkeypatch.setattr(kernel,"TIME_LIMIT",55)
    ctx=stage(tmp_path,engine,["workspace_read","workspace_write","delegate"])
    ctx.update(stage_title="需求梳理",artifact={"summary":"待审核"},approved_inputs={},history=[],
               question="查核这条的通过标准",annotation={"target":"OR-001","comment":"留存原文"})
    authored="OR-001 的通过标准需要验证导出文件中的条目编号。"
    def reply(body):
        sent=json.dumps(body["messages"],ensure_ascii=False)
        assert "只读咨询" in sent
        if "UR-A001" in sent:
            assert "保留审核时间" in sent and "已生成带审核时间的清单" in sent
        else:
            assert "OR-001" in sent and "留存原文" in sent
        return authored
    with local_gateway(reply) as (base,seen):
        settings.save_route(tmp_path,engine,0,dict(endpoint=base+("/v1" if engine=="opencode" else ""),
            model="cirven-internal-qa",credential_env="CIRVEN_STAGE_TEST_KEY",allow_http=False))
        ctx["policy_pin"]=settings.freeze_policy(tmp_path,ctx)
        assert kernel.answer_stage_question(ctx)==authored
        ctx.update(annotation=None,follow_up={'source_id':'UR-A001','text':'保留审核时间','status':'processed',
                                              'execution_summary':'已生成带审核时间的清单'})
        assert kernel.answer_stage_question(ctx)==authored
        generations=[v for v in seen if v['authorized']]
        assert generations and all(not v["tools"] for v in generations)
        assert files.operation_receipts(ctx)==[]


def test_workflow_dialogue_reuses_kernel_with_separate_operations(client, monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from test_stage_workflow_runs import ROOT, action, define, node, ok, sample, scope, start

    binary = settings.bundled("opencode")
    if not binary:
        pytest.skip("No pinned OpenCode executable")
    monkeypatch.setenv("CIRVEN_STAGE_TEST_KEY", "test-local")
    monkeypatch.setattr(kernel, "TIME_LIMIT", 55)
    state = client.app.state
    service = state.workflow_dialogue_runtime
    request = service._request
    prompts, sessions = [], []
    preparing, continue_prepare = Event(), Event()

    def model(body):
        user, = (message["content"] for message in body["messages"] if message["role"] == "user")
        if isinstance(user, list):
            user = "".join(part["text"] for part in user)
        prompts.append(json.loads(user[user.index('{"annotation":'):]))
        return "核对后的只读答复。"

    def observe(method, path, data=None, **options):
        if method == "GET" and path == "/agent":
            preparing.set()
            assert continue_prepare.wait(10)
        result = request(method, path, data, **options)
        if method == "POST" and path == "/session":
            sessions.append(result["id"])
        if method == "POST" and path.endswith("/message") and "丢失回包" in data["parts"][0]["text"]:
            import httpx
            raise httpx.ReadTimeout("The gateway ran, but its transport result was lost")
        return result

    monkeypatch.setattr(service, "_request", observe)
    state.stage_workflows.executor = lambda ctx: {"artifact": sample("仅属当前工程")}
    with local_gateway(model) as (url, seen):
        route = dict(endpoint=url + "/v1", model="cirven-stage-qa", credential_env="CIRVEN_STAGE_TEST_KEY", allow_http=False)
        settings.save_route(tmp_path, "opencode", 0, route)

        def prepare(label):
            parent = scope(client, label)
            definition = define(client, parent, [node("A"), node("B", ["A"])], name=label)
            run = start(client, parent, definition["id"], op="start-" + label)
            run = ok(action(client, parent, run, "execute-" + label, "execute"))
            child = dict(parent, conversation_id=run["stages"][0]["stage_session_id"])
            return ROOT + "/runs/" + run["id"], child

        def ask(item, op, question, node_id="A"):
            path, child = item
            result = ok(client.post(path + "/dialogue", json={**child, "node_id": node_id, "operation_id": op, "question": question}))
            stage = next(stage for stage in result["stages"] if stage["node_id"] == node_id)
            return next(row for row in stage["dialogue"] if row["id"] == op)

        first = prepare("first")
        other = prepare("other")
        path, child = first
        payload = {**child, "node_id": "A"}
        before = ok(client.get(path, params=child))
        assert client.post(path + "/dialogue-prepare", json={**payload, "node_id": "B"}).status_code == 409
        assert ok(client.post(path + "/dialogue-prepare", json=payload)) == {"status": "preparing"}
        try:
            assert preparing.wait(60)
            prepared_owner, = service.owned_processes
            assert ok(client.post(path + "/dialogue-prepare", json=payload)) == {"status": "preparing"}
            other_path, other_child = other
            assert ok(client.post(other_path + "/dialogue-prepare",
                                  json={**other_child, "node_id": "A"})) == {"status": "busy"}
            assert ok(client.get(path, params=child)) == before
            assert not seen and not sessions
            with ThreadPoolExecutor(max_workers=1) as pool:
                answer = pool.submit(ask, first, "qa-one", "只看一号项目。")
                try:
                    deadline = time.monotonic() + 8
                    while not service._waiting_for_prepare and time.monotonic() < deadline:
                        time.sleep(.01)
                    assert service._waiting_for_prepare and not seen
                finally:
                    continue_prepare.set()
                turn = answer.result(timeout=60)
        finally:
            continue_prepare.set()
        assert turn["status"] == "answered", turn
        original, = service.owned_processes
        assert original is prepared_owner and len(sessions) == 1
        assert ok(client.post(path + "/dialogue-prepare", json=payload)) == {"status": "ready"}
        assert ask(first, "qa-two", "查核已有结论。")["status"] == "answered"
        assert service.owned_processes == (original,)
        assert [row["history"] for row in prompts] == [[], [{"question":"只看一号项目。","answer":"核对后的只读答复。"}]]
        reviewed = ok(client.get(path, params=child))
        upstream = reviewed["stages"][0]["artifact"]
        next_stage = ok(action(client, child, reviewed, "approve-first", "approve"))
        downstream = dict(child, conversation_id=next_stage["stages"][1]["stage_session_id"])
        assert downstream != child and next_stage["active_node_id"] == "B"
        state.stage_workflows.executor = lambda ctx: {"artifact": sample("仅属第二阶段")}
        next_stage = ok(action(client, downstream, next_stage, "execute-B", "execute"))
        assert ok(client.post(path + "/dialogue-prepare", json={**downstream, "node_id":"B"})) == {"status":"ready"}
        later = ask((path, downstream), "qa-next", "核对第二阶段的成果。", "B")
        assert later["status"] == "answered" and service.owned_processes == (original,)
        assert prompts[-1]["history"] == [] and prompts[-1]["artifact"] == sample("仅属第二阶段")
        assert prompts[-1]["approved_inputs"] == {"custom":upstream}
        assert request("GET", "/session") == []
        assert ok(client.get(path, params=downstream))["stages"][1]["dialogue"][-1]["id"] == "qa-next"
        assert ask(other, "qa-three", "只看另一项目。")["status"] == "answered"
        assert original.poll() is not None
        second, = service.owned_processes
        assert second is not original and prompts[-1]["history"] == []
        assert ask(other, "qa-lost", "丢失回包")["status"] == "failed"
        assert second.poll() is not None and not service.owned_processes
        assert ask(other, "qa-lost", "丢失回包")["status"] == "failed"
        assert len(seen) == len(prompts) == len(set(sessions)) == 5
        assert all(row["authorized"] and not row["tools"] for row in seen)
        settings.save_route(tmp_path, "opencode", 1, route)
        assert ok(client.post(path + "/dialogue-prepare", json=payload)) == {"status": "unavailable"}
        stale = ask(first, "qa-stale", "用已改路由的旧阶段。")
        assert stale["status"] == "failed" and "变更" in stale["error"]
        assert len(seen) == 5
        fresh = prepare("fresh")
        assert ask(fresh, "qa-five", "保留在原项目中。")["status"] == "answered"
        final_owner, = service.owned_processes
        receipt = client.portal.call(state.owner_shutdown.close)
        assert receipt["status"] == "CLOSED", receipt
        owner = next(row for row in receipt["outcomes"] if row["owner_kind"] == "WORKFLOW_DIALOGUE")
        assert owner["stopped_process_count"] == 1 and final_owner.poll() is not None
        path, child = fresh
        saved = ok(client.get(path, params=child))
        assert saved["stages"][0]["dialogue"][0]["answer"] == "核对后的只读答复。"
        assert len(seen) == 6 and len(set(sessions)) == 6


def test_parallel_workflow_consultation_keeps_its_own_warm_process(client, monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from test_stage_workflow_runs import ROOT, action, define, node, ok, sample, scope, start

    if not settings.bundled("opencode"):
        pytest.skip("No pinned OpenCode executable")
    monkeypatch.setenv("CIRVEN_STAGE_TEST_KEY", "test-local")
    monkeypatch.setattr(kernel, "TIME_LIMIT", 170)
    state = client.app.state
    service = state.workflow_dialogue_runtime
    arrived, release = Event(), Event()
    messages = []

    def model(body):
        user, = [message["content"] for message in body["messages"] if message["role"] == "user"]
        if isinstance(user, list):
            user = "".join(part["text"] for part in user)
        data = json.loads(user[user.index('{"annotation":'):])
        messages.append(data)
        if data["question"] == "A 等待现场确认":
            assert data["artifact"]["summary"] == "只属于项目 A" and data["history"] == []
            arrived.set()
            assert release.wait(120)
            return "A 的现场确认完成。"
        assert data["artifact"]["summary"] == "只属于项目 B"
        return "按 B 的已审条目处理。"

    def stage_for(label):
        state.stage_workflows.executor = lambda ctx: {"artifact": sample("只属于项目 " + label)}
        parent = scope(client, "parallel-" + label)
        definition = define(client, parent, [node("A")], name="parallel-" + label)
        run = start(client, parent, definition["id"], op="start-parallel-" + label)
        run = ok(action(client, parent, run, "execute-parallel-" + label, "execute"))
        return ROOT + "/runs/" + run["id"], {
            **parent, "conversation_id": run["stages"][0]["stage_session_id"], "node_id": "A",
        }

    def ask(case, operation, question):
        path, target = case
        data = ok(client.post(path + "/dialogue", json={**target, "operation_id": operation, "question": question}))
        return next(item for item in data["stages"][0]["dialogue"] if item["id"] == operation)

    with local_gateway(model) as (url, seen):
        settings.save_route(tmp_path, "opencode", 0, dict(
            endpoint=url + "/v1", model="parallel-local", credential_env="CIRVEN_STAGE_TEST_KEY", allow_http=False))
        first, second = stage_for("A"), stage_for("B")
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(ask, first, "wait-a", "A 等待现场确认")
            try:
                assert arrived.wait(95)
                primary, = service.owned_processes
                path, target = second
                assert ok(client.post(path + "/dialogue-prepare", json=target)) == {"status": "busy"}
                assert len(service.owned_processes) == 1
                reply = ask(second, "ask-b", "B 首次核对")
                assert reply["status"] == "answered" and not pending.done()
                main, parallel = service.owned_processes
                assert main is primary and parallel.pid != primary.pid
                assert ok(client.post(path + "/dialogue-prepare", json=target)) == {"status": "ready"}
                assert ask(second, "ask-b", "B 首次核对") == reply
                assert ask(second, "follow-b", "B 继续核对")["status"] == "answered"
                assert service.owned_processes == (primary, parallel) and not pending.done()
                assert [row["history"] for row in messages] == [
                    [], [], [{"question": "B 首次核对", "answer": "按 B 的已审条目处理。"}],
                ]
                assert len(seen) == 3 and all(row["authorized"] and not row["tools"] for row in seen)
            finally:
                release.set()
            assert pending.result(timeout=20)["answer"] == "A 的现场确认完成。"
        receipt = client.portal.call(state.owner_shutdown.close)
        owner = next(row for row in receipt["outcomes"] if row["owner_kind"] == "WORKFLOW_DIALOGUE")
        assert receipt["status"] == "CLOSED" and owner["stopped_process_count"] == 2
        assert primary.poll() is not None and parallel.poll() is not None


def test_workflow_tool_free_execution_keeps_review_ready(client, monkeypatch, tmp_path):
    from test_stage_workflow_runs import ROOT, action, define, node, ok, sample, scope, start

    if not settings.bundled("opencode"):
        pytest.skip("No pinned OpenCode executable")
    monkeypatch.setenv("CIRVEN_STAGE_TEST_KEY", "test-local")
    monkeypatch.setattr(kernel, "TIME_LIMIT", 60)
    state = client.app.state
    transport = state.workflow_dialogue_runtime
    actual_request = transport._request
    approved, downstream = sample("采样范围"), sample("显示验证")
    calls, sessions = [], []

    def observe(method, path, body=None, **options):
        if method == "POST" and path.endswith(("/message", "/prompt_async")):
            sessions.append(path.split("/")[2])
        return actual_request(method, path, body, **options)

    def model(body):
        user, = [message["content"] for message in body["messages"] if message["role"] == "user"]
        if isinstance(user, list):
            user = "".join(part["text"] for part in user)
        if '{"annotation":' in user:
            data = json.loads(user[user.index('{"annotation":'):])
            assert data["history"] == [] and data["artifact"] == approved
            assert data["question"] == "核对第一阶段的采样范围"
            calls.append("consult")
            return "已核对采样范围。"
        data = json.loads(user[user.index('{"annotations":'):])
        assert "核对第一阶段的采样范围" not in user
        if not data["approved_artifacts"]:
            calls.append("execute-A")
            return approved
        assert data["approved_artifacts"] == {"custom": approved}
        calls.append("execute-B")
        return downstream

    monkeypatch.setattr(transport, "_request", observe)
    with local_gateway(model) as (url, seen):
        settings.save_route(tmp_path, "opencode", 0, dict(
            endpoint=url + "/v1", model="review-local", credential_env="CIRVEN_STAGE_TEST_KEY", allow_http=False))
        parent = scope(client, "tool-free")
        definition = define(client, parent, [node("A"), node("B", ["A"])], name="tool-free")
        run = start(client, parent, definition["id"], op="tool-free-start")
        entry = ROOT + "/runs/" + run["id"]
        child = {**parent, "conversation_id": run["stages"][0]["stage_session_id"]}
        run = ok(action(client, child, run, "tool-free-execute-A", "execute"))
        stage = run["stages"][0]
        assert stage["status"] == "review" and stage["artifact"] == approved, stage
        owner, = transport.owned_processes
        target = {**child, "node_id": "A"}
        assert ok(client.post(entry + "/dialogue-prepare", json=target)) == {"status": "ready"}
        run = ok(client.post(entry + "/dialogue", json={
            **target, "operation_id": "tool-free-look", "question": "核对第一阶段的采样范围",
        }))
        assert run["stages"][0]["dialogue"][-1]["answer"] == "已核对采样范围。"
        run = ok(action(client, child, run, "tool-free-approve-A", "approve"))
        child = {**parent, "conversation_id": run["stages"][1]["stage_session_id"]}
        original = run
        run = ok(action(client, child, original, "tool-free-execute-B", "execute"))
        stage = run["stages"][1]
        assert stage["status"] == "review" and stage["artifact"] == downstream, stage
        assert ok(action(client, child, original, "tool-free-execute-B", "execute")) == run
        assert calls == ["execute-A", "consult", "execute-B"]
        assert len(set(sessions)) == len(seen) == 3
        assert all(row["authorized"] and not row["tools"] for row in seen)
        assert transport.owned_processes == (owner,) and actual_request("GET", "/session") == []
        receipt = client.portal.call(state.owner_shutdown.close)
        assert receipt["status"] == "CLOSED" and owner.poll() is not None


def test_workflow_tool_free_stop_during_cold_start_does_not_send(client, monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from threading import Event

    from test_stage_workflow_runs import action, define, node, ok, scope, start

    if not settings.bundled("opencode"):
        pytest.skip("No pinned OpenCode executable")
    monkeypatch.setenv("CIRVEN_STAGE_TEST_KEY", "test-local")
    spawned, release = Event(), Event()
    processes = []
    launch = kernel._kernel_process

    @contextmanager
    def observe(args, **options):
        with launch(args, **options) as process:
            processes.append(process)
            spawned.set()
            assert release.wait(15)
            yield process

    monkeypatch.setattr(kernel, "_kernel_process", observe)
    with local_gateway() as (url, seen):
        settings.save_route(tmp_path, "opencode", 0, dict(
            endpoint=url + "/v1", model="stop-local", credential_env="CIRVEN_STAGE_TEST_KEY", allow_http=False))
        parent = scope(client, "stop-cold")
        definition = define(client, parent, [node("A")], name="stop-cold")
        run = start(client, parent, definition["id"], op="stop-cold-start")
        child = {**parent, "conversation_id": run["stages"][0]["stage_session_id"]}
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(action, client, child, run, "cold-work", "execute")
            try:
                assert spawned.wait(15) and not seen
                stopped = ok(action(client, child, run, "cold-stop-request", "stop", {"operation_id": "cold-work"}))
                assert stopped["stages"][0]["stop_request"]["status"] == "requested"
            finally:
                release.set()
            completed = ok(pending.result(timeout=12))
        stage = completed["stages"][0]
        assert stage["stop_request"]["status"] == "stopped" and stage["artifact"] is None
        assert len(processes) == 1 and processes[0].poll() is not None and not seen
        assert ok(action(client, child, run, "cold-work", "execute")) == completed


def test_workflow_warm_feedback_preserves_execution_and_stop_receipts(client, monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from test_stage_workflow_runs import ROOT, action, define, node, ok, sample, scope, start

    if not settings.bundled("opencode"):
        pytest.skip("No pinned OpenCode executable")
    monkeypatch.setenv("CIRVEN_STAGE_TEST_KEY", "test-local")
    monkeypatch.setattr(kernel, "TIME_LIMIT", 35)
    state = client.app.state
    actual_executor = state.stage_workflows.executor
    transport = state.workflow_dialogue_runtime
    original, proposed = sample("旧成果"), sample("已按补充要求修订")
    entered, release = Event(), Event()
    writes, prompts, engine_errors = [], [], []
    request = transport._request

    def observe(method, path, body=None, **options):
        if method == "POST" and path.endswith("/prompt_async"):
            writes.append(path)
        try:
            result = request(method, path, body, **options)
            if method == "POST" and path.endswith("/prompt_async") and len(writes) == 1:
                import httpx
                raise httpx.ReadTimeout("The original engine accepted the prompt, but the acknowledgement was lost")
            return result
        except Exception as exc:
            engine_errors.append((method, path.rsplit("/",1)[-1], type(exc).__name__, str(exc)))
            raise

    def model(body):
        user, = (item["content"] for item in body["messages"] if item["role"] == "user")
        if isinstance(user, list):
            user = "".join(part["text"] for part in user)
        prompt = json.loads(user[user.index('{"annotations":'):])
        prompts.append(prompt)
        if len(prompts) == 2:
            entered.set()
            assert release.wait(20)
        return proposed

    monkeypatch.setattr(transport, "_request", observe)
    with local_gateway(model) as (url, seen):
        settings.save_route(tmp_path, "opencode", 0, dict(
            endpoint=url+"/v1", model="feedback-local", credential_env="CIRVEN_STAGE_TEST_KEY", allow_http=False))
        parent = scope(client, "feedback")
        define(client, parent, [node("A")], name="feedback")
        run = start(client, parent, "feedback", op="feedback-run")
        state.stage_workflows.executor = lambda ctx: {"artifact":original}
        run = ok(action(client, parent, run, "feedback-seed", "execute"))
        path = ROOT+"/runs/"+run["id"]
        child = {**parent, "conversation_id":run["stages"][0]["stage_session_id"]}
        state.stage_workflows.executor = lambda ctx: {"questions":["采集频率是多少？"]}
        run = ok(action(client, child, run, "feedback-clarify", "execute"))
        assert run["stages"][0]["status"] == "needs_input"
        prepare = {**child, "node_id":"A"}
        assert ok(client.post(path+"/dialogue-prepare", json=prepare)) == {"status":"preparing"}
        worker, = transport.owned_threads
        worker.join(75)
        assert not worker.is_alive() and not seen
        assert ok(client.post(path+"/dialogue-prepare", json=prepare)) == {"status":"ready"}
        owned, = transport.owned_processes
        state.stage_workflows.executor = actual_executor
        run = ok(action(client, child, run, "feedback-answer", "supplement", {"text":"以 1 Hz 采集。"}))
        run = ok(action(client, child, run, "feedback-write", "execute"))
        stage = run["stages"][0]
        assert stage["status"] == "review" and stage["artifact"] == proposed, (
            stage.get("error"), engine_errors, len(seen), len(writes))
        assert stage["follow_ups"][0]["processed_by"] == "feedback-write"
        assert prompts[0]["user_inputs"]["user_input"]["stage_follow_ups"] == ["以 1 Hz 采集。"]
        assert transport.owned_processes == (owned,) and len(writes) == len(seen) == 1
        records = path+"/stages/A/execution-record"
        completed = ok(client.get(records, params={**child,"operation_id":"feedback-write"}))
        assert completed["status"] == "review" and not completed["live"]

        run = ok(action(client, child, run, "feedback-stop-answer", "supplement", {"text":"另外说明采集端。"}))
        with ThreadPoolExecutor(max_workers=1) as queue:
            pending = queue.submit(action, client, child, run, "feedback-stop-work", "execute")
            try:
                assert entered.wait(15)
                stopped = ok(action(client, child, run, "feedback-stop-request", "stop",
                                    {"operation_id":"feedback-stop-work"}))
                assert stopped["stages"][0]["stop_request"]["status"] == "requested"
                final = ok(pending.result(timeout=12))
                stage = final["stages"][0]
                assert stage["stop_request"]["status"] == "stopped" and stage["artifact"] == proposed
                assert not stage["follow_ups"][-1].get("processed_by")
                assert not transport.owned_processes and owned.poll() is not None
                assert len(seen) == len(set(writes)) == 2 and all(row["authorized"] and not row["tools"] for row in seen)
                assert ok(action(client, child, run, "feedback-stop-work", "execute")) == final
                assert len(seen) == 2
                record = ok(client.get(records, params={**child,"operation_id":"feedback-stop-work"}))
                assert record["status"] == "stopped" and not record["live"]
            finally:
                release.set()


def test_workflow_private_server_requires_reviewed_platform_and_executable(monkeypatch):
    from types import SimpleNamespace

    from packages.adapters.opencode_profile import CLI_SHA, VERSION
    from packages.dynamic_workflow import stage_dialogue_runtime as dialogue

    approved = "9a735720499bfaed8fc62db6f45123aebff929f33af885038068e8068da51cf5"
    scope = ("project", "run", "A", "conversation")
    context = {"kernel": "opencode", "_dialogue_scope": scope}
    for platform, digest, expected in (
        ("nt", CLI_SHA["nt"], VERSION),
        ("nt", approved, "1.19.6"),
        ("nt", "0" * 64, None),
        ("posix", approved, None),
        ("posix", CLI_SHA["posix"], VERSION),
    ):
        monkeypatch.setattr(dialogue, "os", SimpleNamespace(name=platform))
        pin = {"executable_sha256": digest, "version": "arbitrary"}
        assert dialogue.DialogueRuntime._reviewed_version({**context, "policy_pin": pin}) == expected
    assert dialogue.DialogueRuntime._reviewed_version({**context, "policy_pin": {}}) is None
    assert dialogue.DialogueRuntime._reviewed_version({**context, "kernel": "claude-code"}) is None
    assert dialogue.DialogueRuntime._reviewed_version({**context, "_dialogue_scope": None}) is None


def test_workflow_dialogue_does_not_send_after_an_unconfirmed_reservation_cleanup(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from packages.adapters.opencode_profile import CLI_SHA
    from packages.dynamic_workflow.stage_dialogue_runtime import DialogueRuntime

    service = DialogueRuntime(tmp_path)
    scope = ("project", "run", "B", "child-b")
    pin = {"executable_sha256":CLI_SHA[os.name]}
    context = {"kernel":"opencode", "_dialogue_scope":scope, "policy_pin":pin}
    binary, route = tmp_path/"kernel", {"model":"test"}
    service._identity = service._binding(context, binary, route)
    service._process = SimpleNamespace(poll=lambda: None)
    service._reserved_session = (("project", "run", "A", "child-a"), "ses_previous")
    service._sessions.add("ses_previous")
    calls = []

    def refuse_cleanup(method, path):
        calls.append((method, path))
        return False

    monkeypatch.setattr(kernel, "_validated_runtime", lambda current: (binary, route))
    monkeypatch.setattr(service, "_request", refuse_cleanup)
    with pytest.raises(ValueError, match="空会话未确认回收"):
        service.answer(context, "Never send the next-stage prompt")
    assert calls == [("DELETE", "/session/ses_previous")]
    assert not service.owned_processes and not service._sessions


def test_workflow_dialogue_idle_timeout_reaps_its_owned_process(tmp_path):
    from contextlib import ExitStack
    from packages.adapters.opencode_profile import CLI_SHA
    from packages.dynamic_workflow.stage_dialogue_runtime import DialogueRuntime

    service = DialogueRuntime(tmp_path)
    scope = {"kernel":"opencode", "_dialogue_scope":("project", "run", "A", "stage"),
             "policy_pin":{"executable_sha256":CLI_SHA[os.name]}}
    with service._lock:
        # A second admitted operation cannot borrow the busy stage's instance.
        assert service.answer(scope, "Never sent by this owner") is None
    # Another stage cannot claim the instance between preparation releasing its
    # lock and the admitted question acquiring it.
    service._waiting_for_prepare = True
    try:
        assert service.answer(scope, "Never claim an admitted turn's reservation") is None
    finally:
        service._waiting_for_prepare = False
    with ExitStack() as resources:
        process = resources.enter_context(kernel._kernel_process(
            [sys.executable, "-c", "import time; time.sleep(30)"], station=False,
        ))
        service._process = process
        service._resources = resources.pop_all()
        service.idle_seconds = .05
        try:
            assert process.poll() is None
            service._idle()
            deadline = time.monotonic() + 10
            while service.owned_processes and time.monotonic() < deadline:
                time.sleep(.01)
            assert not service.owned_processes and process.poll() is not None
        finally:
            assert service.close() == {"status":"CLOSED"}
