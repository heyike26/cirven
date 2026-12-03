"""Real router/SQLite, controlled executor. Exercise retries and review gates, never a model."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from packages.dynamic_workflow.stage_runs import StageRuns
from packages.domain.store import Conflict

ROOT = '/api/stage-workflows'


def ok(response):
    assert 200 <= response.status_code < 300, response.text
    return response.json()


def scope(client, label='Workflow'):
    pid = ok(client.post('/api/projects',json={'name':label}))['id']
    cid = ok(client.post('/api/conversations',json={'project_id':pid,'operation_id':'conversation_'+pid}))['conversation_ref']['id']
    return {'project_id':pid,'conversation_id':cid}


def node(ident, inputs=None):
    return {'id':ident,'kind':'custom','name':'审核 '+ident,'inputs':inputs or []}


def define(client, owner, nodes, rev=0, name='Custom'):
    return ok(client.post(ROOT+'/definitions',json={**owner,'operation_id':f'def_{name}_{rev}',
        'expected_revision':rev,'definition':{'id':name,'name':name,'nodes':nodes}}))


def start(client, owner, definition='Custom', op='run', *, stored_version=None):
    run = ok(client.post(ROOT+'/runs',json={**owner,'operation_id':op,'definition_id':definition}))
    if stored_version is not None:
        runtime = client.app.state.stage_workflows
        with runtime.store.connect() as db:
            run = runtime._run(db,owner['project_id'],owner['conversation_id'],run['id'])
            run['contract_version'] = stored_version
            runtime._save(db,run)
    return run


def action(client,owner,run,op,kind,payload=None,**edits):
    if kind=='approve' and payload is None:
        target = edits.get('node_id',run['active_node_id'])
        stage = next((stage for stage in run['stages'] if stage['node_id']==target),{})
        payload = {key:stage[key] for key in ('source_review','follow_up_review') if key in stage}
    body = {**owner,'operation_id':op,'expected_revision':run['revision'],'node_id':run['active_node_id'],
            'action':kind,'payload':payload or {},**edits}
    return client.post(ROOT+'/runs/'+run['id']+'/actions',json=body)


def sample(title):
    return {'summary':title,'items':[{'id':'R1','title':'范围','description':title},
                                    {'id':'R2','title':'环境','description':'保留'}]}


COMPOUND_UR = '显示运行状态；保存启动日志'
COMPOUND_PARTS = {'UR-001':['显示运行状态','保存启动日志']}


REVIEW_UR = ('掉电重启时保留上次记录并恢复输出','告警后导出事件日志')


def source_review_artifact(revised=False):
    from copy import deepcopy
    from test_engineering_stage_contracts import APPROVED

    artifact = deepcopy(APPROVED['requirements'])
    for row,title,summary,criterion in zip(artifact['items'],
            ('掉电恢复','导出告警事件'),('恢复设备输出','导出本次告警记录'),
            ('掉电重启后，设备输出恢复至断电前的状态','导出文件包含告警时间戳')):
        row.update(title=title,description=summary,surfaces=[],acceptance=[criterion])
    if revised:
        artifact['items'][0]['acceptance'].append('掉电前保存的记录在重启后可读，且值保持一致')
    return artifact


@pytest.mark.parametrize('version',['cirven.engineering-stages.v14','cirven.engineering-stages.v15'])
def test_requirement_approval_requires_exact_current_source_review(client,version):
    from packages.dynamic_workflow.stage_contracts import SOURCE_REVIEW_CONTRACT_VERSIONS

    owner = scope(client)
    define(client,owner,[{**node('R'),'kind':'requirements'},node('later',['R'])])
    run = start(client,owner,stored_version=version)
    store = client.app.state.stage_workflows
    store.executor = lambda context:{'artifact':source_review_artifact(context['operation_id']=='fix-missing-history')}
    run = ok(action(client,owner,run,'prepare-review','execute',{'user_input':{'ur':'\n'.join(REVIEW_UR)}}))
    assert not run['stages'][0]['approval_issues']
    omitted = action(client,owner,run,'attempt-with-no-review','approve',{})
    if version not in SOURCE_REVIEW_CONTRACT_VERSIONS:
        assert omitted.status_code==200
        assert 'source_review' not in run['stages'][0]
        return
    assert omitted.status_code==409 and '核对当前版本' in omitted.text
    initial = run['stages'][0]['source_review']
    assert initial['source_ids']==['UR-001','UR-002']
    for name,ids in [('empty',[]),('partial',['UR-001']),('duplicate',['UR-001','UR-001']),
                     ('foreign',['UR-001','UR-002','UR-A001'])]:
        rejected = action(client,owner,run,f'source-invalid-{name}','approve',
                          {'source_review':{**initial,'source_ids':ids}})
        assert rejected.status_code==409 and '逐条核对' in rejected.text
    assert action(client,owner,run,'fabricated-digest','approve',
                  {'source_review':{**initial,'basis_sha256':'0'*64}}).status_code==409
    # Identical generated content still represents a new review attempt.
    run = ok(action(client,owner,run,'regenerate-identical','execute'))
    new = run['stages'][0]['source_review']
    assert new['basis_sha256']!=initial['basis_sha256']
    assert action(client,owner,run,'replay-prior-basis','approve',{'source_review':initial}).status_code==409

    run = ok(action(client,owner,run,'fix-missing-history','execute'))
    new = run['stages'][0]['source_review']
    run = ok(action(client,owner,run,'confirm-corrected','approve',{'source_review':new}))
    stage = run['stages'][0]
    assert run['active_node_id']=='later' and 'source_review' not in stage
    with store.store.connect() as db:
        approval = store._approval_snapshot(db,run['id'],stage)
    receipt = stage['source_review_receipt']
    assert receipt=={**new,'operation_id':'confirm-corrected','at':approval['at']}
    assert receipt==approval['source_review']
    assert '值保持一致' in approval['artifact']['items'][0]['acceptance'][1]

    current_owner = {**owner,'conversation_id':stage['stage_session_id']}
    run = ok(action(client,current_owner,run,'revise-confirmed','revise',{'text':'增加保留范围'},node_id='R'))
    assert 'source_review_receipt' not in run['stages'][0]
    archived = ok(client.get(ROOT,params=current_owner))['historical_stage']
    assert archived['source_review_receipt']==receipt


def compound_requirement_artifact(attempt):
    from copy import deepcopy
    from test_engineering_stage_contracts import APPROVED

    artifact = deepcopy(APPROVED['requirements'])
    item = artifact['items'][0]
    artifact['items'] = [item]
    item.update(surfaces=[],title='运行状态和启动日志',acceptance=['运行时显示 READY'])
    if attempt=='partial-clause':
        item['source_clause_acceptance'] = [{'source_id':'UR-001','clause':1,'criteria':[1]}]
    if attempt in ('repeat-clause','complete-clauses'):
        criterion = '运行时显示  READY。' if attempt=='repeat-clause' else '本次启动日志包含时间戳'
        item['acceptance'].append(criterion)
        item['source_clause_acceptance'] = [
            {'source_id':'UR-001','clause':1,'criteria':[1]},
            {'source_id':'UR-001','clause':2,'criteria':[2]},
        ]
    return artifact


@pytest.mark.parametrize('version',['cirven.engineering-stages.v13','cirven.engineering-stages.v14'])
def test_one_ur_number_cannot_hide_a_missing_clause_or_downstream_check(client,version):
    from copy import deepcopy
    from packages.dynamic_workflow import stage_contracts
    from packages.dynamic_workflow.stage_contracts import SOURCE_CLAUSE_CONTRACT_VERSIONS
    from test_engineering_stage_contracts import APPROVED

    owner = scope(client)
    define(client,owner,[{**node('R'),'kind':'requirements'},{**node('T',['R']),'kind':'cases'}])
    run = start(client,owner,stored_version=version)
    runtime = client.app.state.stage_workflows

    def execute(context):
        attempt = context['operation_id']
        if context['kind']=='requirements':
            if attempt=='complete-clauses':
                assert any('各自独立的通过标准' in issue for issue in context['approval_feedback'])
            if attempt.startswith('supplement-'):
                artifact = compound_requirement_artifact('complete-clauses')
                source = next(iter(context['user_input']['stage_urs']))
                second = {**artifact['items'][0],'id':'OR-2','source_ur':[source],'acceptance':['包含结果文件'],
                      'source_clause_acceptance':[{'source_id':source,'clause':1,'criteria':[1]}]}
                if attempt=='supplement-complete':
                    second['acceptance'].append('凭证记录 SHA-256')
                    second['source_clause_acceptance'].append({'source_id':source,'clause':2,'criteria':[2]})
                artifact['items'].append(second)
                return {'artifact':artifact}
            return {'artifact':compound_requirement_artifact(attempt)}
        artifact = deepcopy(APPROVED['cases'])
        case, = artifact['items']
        case.update(requirement_ids=['OR-1'],coverage=['runtime'],
                    coverage_refs=[{'coverage':'runtime','action_id':'observe'}],
                    acceptance_refs=[{'requirement_id':'OR-1','criterion':1,'action_id':'observe'}])
        if attempt=='complete-cases':
            case['actions'].append({'id':'boot-log','method':'manual_observation',
                'instruction':'打开本次启动日志','expected':'日志有本次启动的时间戳'})
            case['acceptance_refs'].append({'requirement_id':'OR-1','criterion':2,'action_id':'boot-log'})
        return {'artifact':artifact}

    runtime.executor = execute
    if version in SOURCE_CLAUSE_CONTRACT_VERSIONS:
        assert action(client,owner,run,'forge-clauses','execute',{
            'user_input':{'ur':COMPOUND_UR,'source_clauses':{}}}).status_code==422
    run = ok(action(client,owner,run,'omit-clause','execute',{'user_input':{'ur':COMPOUND_UR}}))
    approval = action(client,owner,run,'approve-omission','approve')
    if version not in SOURCE_CLAUSE_CONTRACT_VERSIONS:
        if not hasattr(stage_contracts,'SOURCE_CLARIFICATION_V31_CONTRACT_VERSION'):
            assert approval.status_code==200
            assert 'source_clauses' not in run['stages'][0]
            return
        assert approval.status_code==409 and '缺少通过标准的分项：1、2' in approval.text
        blocked = ok(client.get(f"{ROOT}/runs/{run['id']}",params=owner))
        assert blocked['active_node_id']=='R' and not blocked['stages'][0].get('approval_sha256')
        runtime.executor = lambda _: {'artifact':compound_requirement_artifact('complete-clauses')}
        repaired = ok(action(client,owner,blocked,'repair-legacy-clauses','execute'))
        advanced = ok(action(client,owner,repaired,'approve-repaired-legacy-clauses','approve'))
        assert advanced['active_node_id']=='T' and advanced['stages'][0]['approval_sha256']
        return
    assert approval.status_code==409 and '分项：1、2' in approval.text
    assert run['stages'][0]['source_clauses']==COMPOUND_PARTS
    run = ok(action(client,owner,run,'partial-clause','execute'))
    approval = action(client,owner,run,'approve-partial','approve')
    assert approval.status_code==409 and '缺少通过标准的分项：2' in approval.text
    run = ok(action(client,owner,run,'repeat-clause','execute'))
    approval = action(client,owner,run,'approve-duplicate','approve')
    assert approval.status_code==409 and '各自独立的通过标准' in approval.text
    run = ok(action(client,owner,run,'complete-clauses','execute'))
    run = ok(action(client,owner,run,'approve-correct-clauses','approve'))
    with runtime.store.connect() as db:
        approval = runtime._approval_snapshot(db,run['id'],run['stages'][0])
    assert approval['original_urs']=={'UR-001':COMPOUND_UR}
    assert approval['source_clauses']==COMPOUND_PARTS
    run = ok(action(client,owner,run,'omit-case','execute'))
    response = action(client,owner,run,'approve-missed-case','approve')
    assert response.status_code==409 and '第 2 条通过标准' in response.text
    run = ok(action(client,owner,run,'complete-cases','execute'))
    run = ok(action(client,owner,run,'approve-complete-cases','approve'))
    assert run['status']=='completed'
    requirements_owner = {**owner,'conversation_id':run['stages'][0]['stage_session_id']}
    run = ok(action(client,requirements_owner,run,'add-compound-ur','revise',
                    {'text':'导出结果；保存校验和','source_type':'requirement'},node_id='R'))
    run = ok(action(client,owner,run,'supplement-partial','execute'))
    response = action(client,owner,run,'approve-incomplete-supplement','approve')
    assert response.status_code==409 and 'UR-A001 缺少通过标准的分项：2' in response.text
    assert run['stages'][0]['source_clauses']=={**COMPOUND_PARTS,'UR-A001':['导出结果','保存校验和']}
    run = ok(action(client,owner,run,'supplement-complete','execute'))
    assert ok(action(client,owner,run,'approve-compound-supplement','approve'))['active_node_id']=='T'


def test_planning_reuse_reads_the_frozen_clauses_from_original_approval(client,tmp_path,monkeypatch):
    from packages.domain.tasks import canonical, digest
    from packages.dynamic_workflow import kernel_settings as settings

    owner = scope(client)
    define(client,owner,[{**node('R'),'kind':'requirements'}])
    runtime = client.app.state.stage_workflows
    kernel = tmp_path/'kernel'
    kernel.write_bytes(b'deterministic kernel fixture')
    monkeypatch.setattr(settings,'bundled',lambda name:kernel)
    settings.save_route(runtime.data_dir,'opencode',0,
        {'endpoint':'http://127.0.0.1:9000','model':'qa','credential_env':'','allow_http':False})
    calls = []
    def execute(context):
        calls.append(context['operation_id'])
        return {'artifact':compound_requirement_artifact('complete-clauses')}
    runtime.executor = execute
    original = start(client,owner,op='first')
    inputs = {'user_input':{'ur':COMPOUND_UR}}
    original = ok(action(client,owner,original,'capture-clauses','execute',inputs))
    original = ok(action(client,owner,original,'approve-source','approve'))
    repeated = start(client,owner,op='second')
    repeated = ok(action(client,owner,repeated,'repeat-same-input','execute',inputs))
    stage = repeated['stages'][0]
    assert calls==['capture-clauses'] and stage['source_clauses']==COMPOUND_PARTS
    query = {**owner,'conversation_id':stage['stage_session_id'],'operation_id':stage['operation_id']}
    path = f"{ROOT}/runs/{repeated['id']}/stages/R/planning-source"
    source = ok(client.get(path,params=query))
    assert source['source_clauses']==COMPOUND_PARTS
    assert source['approval_sha256']==original['stages'][0]['approval_sha256']
    with runtime.store.connect() as db:
        altered = runtime._run(db,owner['project_id'],owner['conversation_id'],original['id'])
        altered['stages'][0]['source_urs'] = {'UR-001':'修改过的原始文字'}
        db.execute('UPDATE stage_workflow_runs SET body=?,sha256=? WHERE id=?',
                   (canonical(altered),digest(altered),original['id']))
    denied = client.get(path,params=query)
    assert denied.status_code==409
    payload = denied.json()
    assert payload['error']['code']=='REVISION_CONFLICT'
    assert '原文' in payload['error']['message'] and '与原审批' in payload['error']['message']
    assert 'artifact' not in payload


def test_unverified_plan_cannot_cross_reuse_approval_or_improvement(client,tmp_path,monkeypatch):
    from packages.domain.tasks import canonical, digest
    from packages.dynamic_workflow import kernel_settings

    owner = scope(client)
    runtime = client.app.state.stage_workflows
    kernel = tmp_path/'kernel'
    kernel.write_bytes(b'planning fixture')
    monkeypatch.setattr(kernel_settings,'bundled',lambda _:kernel)
    kernel_settings.save_route(runtime.data_dir,'opencode',0,
        {'endpoint':'http://127.0.0.1:9000','model':'qa','credential_env':'','allow_http':False})
    define(client,owner,[node('A'),{**node('R',['A']),'kind':'requirements'}])
    calls = []

    def execute(context):
        if context['node_id']=='A':
            return {'artifact':sample('同一份项目范围')}
        if context['operation_id'] in ('regenerate-fails','regenerate-pending'):
            assert context['prior_artifact'] is None and context['replace_unverified_plan'] is True
        calls.append(context['operation_id'])
        if context['operation_id']=='regenerate-fails':
            raise RuntimeError('模拟重新生成中断')
        return {'artifact':{**compound_requirement_artifact('complete-clauses'),'lessons':['保存实际输出。']}}

    def plan(name):
        run = start(client,owner,op='start-'+name)
        run = ok(action(client,owner,run,'scope-'+name,'execute'))
        run = ok(action(client,owner,run,'approve-scope-'+name,'approve'))
        return ok(action(client,owner,run,'plan-'+name,'execute',{'user_input':{'ur':COMPOUND_UR}}))

    runtime.executor = execute
    old = ok(action(client,owner,plan('source'),'approve-source','approve'))
    source = old['stages'][1]
    pending = plan('pending')
    assert pending['stages'][1]['reused_from']['approval_sha256']==source['approval_sha256']
    settled = ok(action(client,owner,plan('settled'),'close-settled','approve'))
    assert settled['status']=='completed'
    with runtime.store.connect() as db:
        lost = runtime._run(db,owner['project_id'],owner['conversation_id'],settled['id'])
        approved = runtime._approval_snapshot(db,settled['id'],lost['stages'][1])
        assert approved['planning_origin']==lost['stages'][1].pop('reused_from')
        db.execute('UPDATE stage_workflow_runs SET body=?,sha256=? WHERE id=?',
                   (canonical(lost),digest(lost),lost['id']))
    missing_binding = ok(client.get(f"{ROOT}/runs/{settled['id']}",params=owner))
    assert missing_binding['approval_recheck']==[{'node_id':'R','name':'审核 R','reason':'reuse_unverified'}]
    assert not ok(client.get(f'{ROOT}/transition-receipts/close-settled',params=owner))['target_current']
    with runtime.store.connect() as db:
        lost['stages'][1]['reused_from']=approved['planning_origin']
        db.execute('UPDATE stage_workflow_runs SET body=?,sha256=? WHERE id=?',
                   (canonical(lost),digest(lost),lost['id']))
    route = f"{ROOT}/runs/{old['id']}/stages/R/improvements"
    query = {**owner,'conversation_id':source['stage_session_id'],'approval_sha256':source['approval_sha256']}
    request = {**query,'operation_id':'save-original','source_field':'lessons','source_index':0,'target_node_id':'A',
               'category':'tools','change':'add','capability_id':'workspace_read','mode':'copy','copy_name':'有效原件'}
    saved = ok(client.post(route,json=request))

    with runtime.store.connect() as db:
        raw = runtime._run(db,owner['project_id'],owner['conversation_id'],old['id'])
        started = next(e for e in raw['stages'][1]['log'] if e['event']=='started')
        started['input_versions'].clear()
        db.execute('UPDATE stage_workflow_runs SET body=?,sha256=? WHERE id=?',
                   (canonical(raw),digest(raw),raw['id']))

    projected = ok(client.get(f"{ROOT}/runs/{pending['id']}",params=owner))
    assert projected['stages'][1]['reuse_basis_issue'] is True
    settled_view = ok(client.get(f"{ROOT}/runs/{settled['id']}",params=owner))
    assert settled_view['status']=='needs_recheck'
    assert settled_view['approval_recheck']==[{'node_id':'R','name':'审核 R','reason':'reuse_unverified'}]
    assert not ok(client.get(f'{ROOT}/transition-receipts/close-settled',params=owner))['target_current']
    assert action(client,owner,pending,'reject-approval','approve').status_code==409
    assert client.post(route,json={**request,'operation_id':'reject-copy','copy_name':'禁止写入'}).status_code==409
    assert ok(client.post(route,json=request))==saved
    assert ok(client.get(route,params=query))==[saved['receipt']]
    source_route = f"{ROOT}/runs/{pending['id']}/stages/R/planning-source"
    pending_stage = pending['stages'][1]
    reference = {**owner,'conversation_id':pending_stage['stage_session_id'],'operation_id':pending_stage['operation_id']}
    assert ok(client.get(source_route,params=reference))['approval_sha256']==source['approval_sha256']
    fresh = plan('fresh')
    assert not fresh['stages'][1]['reused_from'] and calls==['plan-source','plan-fresh']
    assert ok(action(client,owner,fresh,'approve-fresh','approve'))['status']=='completed'
    interrupted = ok(action(client,owner,projected,'regenerate-fails','execute'))
    assert interrupted['stages'][1]['status']=='failed' and interrupted['stages'][1]['reuse_basis_issue']
    assert interrupted['stages'][1]['artifact']==pending_stage['artifact']
    assert ok(client.get(source_route,params={**reference,'operation_id':'regenerate-fails'}))['approval_sha256']==source['approval_sha256']
    corrected = ok(action(client,owner,interrupted,'regenerate-pending','execute'))
    assert not corrected['stages'][1]['reused_from'] and calls[-1]=='regenerate-pending'
    completed = ok(action(client,owner,corrected,'approve-regenerated','approve'))
    assert completed['status']=='completed'
    carried_forward = plan('later')
    assert carried_forward['stages'][1]['reused_from']['approval_sha256']==completed['stages'][1]['approval_sha256']
    assert 'plan-later' not in calls


def test_approved_reuse_walk_rejects_cycles_and_checks_a_shared_source_once(monkeypatch):
    from packages.domain.tasks import digest

    store = object.__new__(StageRuns)

    def record(ident):
        return {'node_id':ident,'stage_session_id':ident,'approval_sha256':ident,'log':[],
                'planning_input_sha256':'identical input','reused_from':{'run_id':'inner','node_id':'origin',
                    'stage_session_id':'origin','approval_sha256':'origin'}}

    def run(ident, *stages):
        return {'id':ident,'definition':{'nodes':[node(s['node_id']) for s in stages]},'stages':stages}

    first, second, leaf = map(record,('first','second','leaf'))
    origin = {**record('origin'),'reused_from':None}
    outer, inner = run('outer',first,second), run('inner',leaf,origin)
    calls = []
    artifact = sample('verified origin')
    def resolve(db, selected, stage):
        calls.append(stage['node_id'])
        return inner,origin,{'artifact':artifact},True

    def snapshots(db, selected, stage, approval, **kwargs):
        return [(leaf,),(origin,)] if calls[-1]!='leaf' else [(origin,)]

    monkeypatch.setattr(store,'_planning_origin',resolve)
    monkeypatch.setattr(store,'_review_snapshots',snapshots)
    recorded = []
    store._verify_approved_reuses(None,[(outer,first),(outer,second)],set(),planning_sources=recorded)
    assert calls==['second','leaf','first']
    assert [proof['used_by']['approval_sha256'] for proof in recorded]==['second','leaf','first']
    assert [proof['source']['input_approvals'] for proof in recorded]==[['leaf'],[],['leaf']]
    assert all(proof['source']['artifact_sha256']==digest(artifact) for proof in recorded)
    monkeypatch.setattr(store,'_review_snapshots',lambda *a,**k:[(leaf,)])
    with pytest.raises(Conflict,match='循环引用'):
        store._verify_approved_reuses(None,[(outer,first)],set())
    replacement = {**origin,'stage_session_id':'replacement','log':[
        {'event':'revised','previous_session_id':origin['stage_session_id'],'review_invalidated':True},
    ]}
    inner['stages'] = leaf,replacement
    with pytest.raises(Conflict,match='复用来源无法核对') as denied:
        store._verify_approved_reuses(None,[(outer,first)],set())
    assert '原审批已撤销' in str(denied.value.__cause__)


def test_delivery_manifest_differences_follow_only_the_affected_reuse_branch():
    from packages.dynamic_workflow.stage_coverage import changed_delivery_reuse_nodes

    def proof(run, node_id, approval, source, parents=()):
        return {'used_by':{'run_id':run,'node_id':node_id,'approval_sha256':approval},
                'source':{'approval_sha256':source,'input_approvals':list(parents)}}

    left = proof('delivery','requirements','r0','p0',('a0','b0'))
    other = proof('delivery','independent','i0','e0',('b0',))
    remote = proof('source','start','a0','s0')
    unaffected = proof('source','shared','b0','b1')
    original = [left,other,remote,unaffected]
    assert changed_delivery_reuse_nodes('delivery',original,list(reversed(original))) == set()
    same_name_new_approval = proof('source','start','a0','s1')
    updated = [left,other,same_name_new_approval,unaffected]
    assert changed_delivery_reuse_nodes('delivery',original,updated) == {'requirements'}
    assert changed_delivery_reuse_nodes('delivery',original,[left,remote,unaffected]) == {'independent'}


def test_approval_requires_each_grouped_source_to_reach_its_own_test_action(client):
    from copy import deepcopy
    from test_engineering_stage_contracts import APPROVED, INPUT, add_specialty_actions

    owner = scope(client)
    define(client,owner,[{**node('R'),'kind':'requirements'},{**node('T',['R']),'kind':'cases'}])
    run = start(client,owner)
    executor = client.app.state.stage_workflows
    strengthened = False
    second_action = False

    def propose(ctx):
        artifact = deepcopy(APPROVED[ctx['kind']])
        if ctx['kind']=='requirements':
            row = artifact['items'][0]
            artifact['items'] = [row]
            row.update(source_ur=['UR-001','UR-002'],surfaces=['frontend'],acceptance=['界面显示运行状态'])
            if strengthened:
                assert any('多条原文' in issue for issue in ctx['approval_feedback'])
                row['acceptance'].append('保存独立启动日志')
                row['source_acceptance'] = [{'source_id':'UR-001','criteria':[1]}, {'source_id':'UR-002','criteria':[2]}]
        else:
            approved, = ctx['approved_by_kind']['requirements']['items']
            assert approved['source_acceptance'][1] == {'source_id':'UR-002','criteria':[2]}
            row, = artifact['items']
            row.update(requirement_ids=['OR-1'],
                       acceptance_refs=[{'requirement_id':'OR-1','criterion':1,'action_id':'observe'}])
            add_specialty_actions(row)
            if second_action:
                assert any('第 2 条通过标准' in issue for issue in ctx['approval_feedback'])
                row['actions'].append({'id':'boot-log','method':'manual_observation','instruction':'打开启动日志',
                                       'expected':'日志含启动记录'})
                row['acceptance_refs'].append({'requirement_id':'OR-1','criterion':2,'action_id':'boot-log'})
        return {'artifact':artifact}

    executor.executor = propose
    run = ok(action(client,owner,run,'group-labels','execute',{'user_input':INPUT}))
    assert action(client,owner,run,'deny-labels','approve').status_code == 409
    strengthened = True
    run = ok(action(client,owner,run,'independent-sources','execute'))
    run = ok(action(client,owner,run,'approve-sources','approve'))
    run = ok(action(client,owner,run,'leave-out-action','execute'))
    assert action(client,owner,run,'deny-incomplete-actions','approve').status_code == 409
    second_action = True
    run = ok(action(client,owner,run,'independent-actions','execute'))
    assert action(client,owner,run,'approve-actions','approve').status_code == 200


@pytest.mark.parametrize("version", ["cirven.engineering-stages.v16", None],ids=["v16","current"])
def test_coverage_and_review_require_an_observation_for_each_requirement(client, version):
    from copy import deepcopy
    from test_engineering_stage_contracts import APPROVED, INPUT, add_log_acceptance, add_specialty_actions

    owner = scope(client)
    define(client,owner,[{**node("R"),"kind":"requirements"},{**node("T",["R"]),"kind":"cases"}])
    run = start(client,owner,stored_version=version)
    requirements = {**owner,"conversation_id":run["stages"][0]["stage_session_id"]}
    store = client.app.state.stage_workflows

    def execute(context):
        artifact = deepcopy(APPROVED[context["kind"]])
        first = artifact["items"][0]
        if context["kind"] == "requirements" and version:
            first["surfaces"] = []
        elif context["kind"] == "cases":
            if version:
                first.update(coverage=["runtime"],coverage_refs=[{"coverage":"runtime","action_id":"observe"}])
            else:
                add_specialty_actions(first)
            first["acceptance_refs"] = [{"requirement_id":"OR-1","criterion":1,"action_id":"observe"}]
            if context["operation_id"] == "declare-duplicate":
                first["acceptance_refs"].append({"requirement_id":"OR-2","criterion":1,"action_id":"observe"})
            if context["operation_id"] == "independent-assertions":
                add_log_acceptance(first)
        return {"artifact":artifact}

    def read_coverage(ident):
        url = ROOT+"/runs/"+run["id"]+"/stages/R/coverage"
        result = ok(client.get(url,params={**requirements,"selector":"or","row_id":ident}))
        return result["requirements"][0]

    store.executor = execute
    run = ok(action(client,owner,run,"requirements","execute",{"user_input":INPUT}))
    run = ok(action(client,owner,run,"approve-requirements","approve"))
    run = ok(action(client,owner,run,"omit-second-assertion","execute"))
    missing = read_coverage("OR-2")
    attempted = action(client,owner,run,"approve-omitted-check","approve")
    if version:
        assert missing["criteria"][0]["actions"][0]["id"] == "observe"
        assert ok(attempted)["status"] == "completed"
        return

    assert missing["cases"] == [] and missing["criteria"][0]["actions"] == []
    assert attempted.status_code == 409 and "OR-2 绑定验收动作" in attempted.text
    run = ok(action(client,owner,run,"declare-duplicate","execute"))
    copied = action(client,owner,run,"approve-duplicate-check","approve")
    assert copied.status_code == 409 and "复用同一观察" in copied.text
    run = ok(action(client,owner,run,"independent-assertions","execute"))
    run = ok(action(client,owner,run,"approve-independent-checks","approve"))
    assert run["status"] == "completed"
    for ident, expected in (("OR-1","observe"),("OR-2","boot-log")):
        covered = read_coverage(ident)
        assert covered["cases"][0]["approved"]
        observed, = covered["criteria"][0]["actions"]
        assert observed["id"] == expected and observed["binding"] == "explicit"
    with store.store.connect() as db:
        assert not db.execute("SELECT 1 FROM stage_workflow_operations WHERE operation_id IN "
                              "('approve-omitted-check','approve-duplicate-check')").fetchone()


def design_coverage_fixtures(client, prefix="design-coverage"):
    from packages.dynamic_workflow.stage_contracts import CONTRACT_VERSION
    from test_engineering_stage_contracts import INPUT, decision_workflow_fixture, scenario
    from copy import deepcopy

    store = client.app.state.stage_workflows
    owner = scope(client,"设计逐项覆盖")
    run = start(client,owner,definition="default",op=prefix+"-run")
    assert run["contract_version"] == CONTRACT_VERSION
    stages = decision_workflow_fixture()
    stages["requirements"]["items"][1]["acceptance"] = ["启动日志含当前运行时间"]
    first, recovery = stages["alternatives"]["items"][-2:]
    first["criterion_refs"].append({**recovery["criterion_refs"][0],"approach":"核验快照校验值"})

    case = stages["cases"]["items"][0]
    case["actions"].append({"id":"verify-snapshot","method":"manual_observation",
                            "instruction":"重新启动并检查保留快照的校验值","expected":"原校验值与读出内容一致"})
    case["acceptance_refs"].append({"requirement_id":"OR-1","criterion":2,"action_id":"verify-snapshot"})
    extra = {**case,"id":"TC-extra","requirement_ids":["OR-2"],"coverage":[],"coverage_refs":[],
             "actions":[{"id":"observe","method":"manual_observation",
                         "instruction":"在备用环境打开本次启动日志","expected":"包含备用环境的启动时间"}]}
    extra.pop("acceptance_refs")
    stages["cases"]["items"].append(extra)
    design_scenarios = stages["design"]["items"][0]["behavior_scenarios"]
    design_scenarios.extend([
        {**scenario("S-extra","OR-2","observe"),"case_id":"TC-extra"},
        scenario("S-snapshot","OR-1","verify-snapshot",criterion=2,path="recovery"),
    ])
    store.executor = lambda context: {"artifact":deepcopy(stages[context["kind"]])}
    for kind in ("init","requirements","alternatives","cases"):
        run = ok(action(client,owner,run,prefix+"-prepare-"+kind,"execute",
                        {"user_input":INPUT} if kind=="requirements" else {}))
        run = ok(action(client,owner,run,prefix+"-approve-"+kind,"approve"))
    return owner,run,stages["design"]


@pytest.mark.parametrize("engine", [None,"opencode","claude-code"], ids=["direct","opencode","claude-code"])
def test_design_approval_requires_all_pinned_actions_and_leaf_criteria(client, monkeypatch, request, engine):
    from copy import deepcopy
    import os
    from pathlib import Path
    from packages.dynamic_workflow import kernel_settings, stage_kernel
    from test_stage_kernel import local_gateway

    store = client.app.state.stage_workflows
    route_revision = 0
    if engine and not kernel_settings.bundled(engine):
        source = os.getenv('CIRVEN_QA492_CLAUDE')
        if engine != 'claude-code' or not source:
            pytest.skip("Native workflow kernel is unavailable")
        checksum = 'e6652f9170a07df45f1db3e0520f1df0f7b385181ff74f70f49398a67b5fd320'
        reviewed = Path(source)
        assert kernel_settings.executable_digest(reviewed) == checksum
        binary = kernel_settings.select_binary(store.data_dir,engine,checksum)
        binary.parent.mkdir(parents=True)
        os.link(reviewed,binary)
        kernel_settings.install(store.data_dir,engine,0,source,checksum,'2.1.332')
        route_revision = 1
    owner,run,design = design_coverage_fixtures(client)
    proposal = None
    requests = []
    if engine:
        def reply(body):
            requests.append(body)
            return proposal

        gateway = local_gateway(reply)
        url, _ = gateway.__enter__()
        request.addfinalizer(lambda: gateway.__exit__(None,None,None))
        monkeypatch.setattr(stage_kernel,"TIME_LIMIT",45)
        kernel_settings.save_route(store.data_dir,engine,route_revision,dict(
            endpoint=url+("/v1" if engine=="opencode" else ""),
            model="cirven-design-coverage-fixture" if engine=="opencode" else "claude-sonnet-4-6",
            credential_env="",allow_http=False))
        run = ok(action(client,owner,run,"pin-design-kernel","configure",{"kernel":engine}))
        store.executor = stage_kernel.execute_stage
    else:
        store.executor = lambda _: {"artifact":deepcopy(proposal)}

    original_child = run["stages"][4]["stage_session_id"]
    upstream = [stage["approval_sha256"] for stage in run["stages"][:4]]
    failures = {
        "omit-implicit":"TC-extra / observe 尚无对应设计场景",
        "only-name-leaf":"三级方案 A-3 对 OR-1 第 2 条通过标准的做法尚无对应设计场景",
    }
    for operation, issue in failures.items():
        proposal = deepcopy(design)
        primary, fallback = proposal["items"]
        if operation=="omit-implicit":
            primary["behavior_scenarios"].pop(-2)
        else:
            # The design still carries both approved actions, but assigns both to B-3.
            fallback["behavior_scenarios"].append(primary["behavior_scenarios"].pop())
        run = ok(action(client,owner,run,operation,"execute"))
        stage = run["stages"][4]
        assert stage["status"]=="review" and stage["approval_issues"],stage
        assert len(stage["approval_issues"])==1 and issue in stage["approval_issues"][0]
        denied = action(client,owner,run,"reject-"+operation,"approve")
        assert denied.status_code==409 and issue in denied.text
        refreshed = ok(client.get(ROOT+"/runs/"+run["id"],params=owner))
        assert refreshed["active_node_id"]=="design" and refreshed["revision"]==run["revision"]
        assert refreshed["stages"][4]["artifact"]==proposal
        assert not refreshed["stages"][4].get("approval_sha256")
        assert refreshed["stages"][5]["stage_session_id"] is None
    proposal = deepcopy(design)
    run = ok(action(client,owner,run,"restore-design-coverage","execute"))
    assert not run["stages"][4]["approval_issues"]
    run = ok(action(client,owner,run,"approve-complete-design","approve"))
    assert run["active_node_id"]=="development" and run["stages"][4]["stage_session_id"]==original_child
    assert [stage["approval_sha256"] for stage in run["stages"][:4]]==upstream
    with store.store.connect() as db:
        assert db.execute("SELECT count(*) FROM stage_workflow_approvals WHERE run_id=? AND node_id='design'",
                          (run["id"],)).fetchone()[0]==1
        assert not db.execute("SELECT 1 FROM stage_workflow_operations WHERE operation_id LIKE 'reject-%'").fetchone()
    if engine:
        assert len(requests)>=3


def test_execution_log_identifies_when_a_new_artifact_is_visible(client):
    owner = scope(client)
    define(client, owner, [node('A')])
    run = start(client, owner)
    store = client.app.state.stage_workflows
    original = sample('可审阅成果')
    store.executor = lambda _: {'artifact': original}
    run = ok(action(client, owner, run, 'reading-original', 'execute'))

    def failed(_):
        raise RuntimeError('暂不能继续')

    for op, executor, status, writes in (
        ('reading-failed', failed, 'failed', False),
        ('reading-questions', lambda _: {'questions': ['确认格式？']}, 'needs_input', False),
        ('reading-identical', lambda _: {'artifact': original}, 'review', True),
        ('reading-partial', lambda _: {'artifact': {**original, 'questions': ['确认格式？']}}, 'needs_input', True),
    ):
        store.executor = executor
        payload = {'user_input':{'answer':'采用 ISO 8601'}} if op == 'reading-identical' else None
        run = ok(action(client, owner, run, op, 'execute', payload))
        stage = run['stages'][0]
        assert stage['status'] == status
        assert stage['log'][-1]['operation_id'] == op
        assert bool(stage['log'][-1].get('artifact_written')) == writes
        if op != 'reading-partial':
            assert stage['artifact'] == original
    staged = ok(client.get(ROOT+'/runs/'+run['id'],params=owner))['stages'][0]
    assert staged['log'][-1] == stage['log'][-1]


@pytest.mark.parametrize('choice',['answer','assumption','form'])
def test_clarification_requires_fresh_bound_input_before_repeat(client,choice):
    owner = scope(client)
    define(client,owner,[node('A'),node('B',['A'])])
    run = start(client,owner)
    service = client.app.state.stage_workflows
    original = sample('保留澄清前的稿件')
    calls = []

    def execute(ctx):
        calls.append(ctx)
        if ctx['operation_id'] in ('ask','ask-again'):
            return {'questions':['采用何种时间格式？']}
        if ctx['operation_id']=='fail-once':
            raise RuntimeError('内核暂不可用')
        return {'artifact':original}

    service.executor = execute
    run = ok(action(client,owner,run,'draft','execute',{'user_input':{'answer':'原始输入'}}))
    child = {**owner,'conversation_id':run['stages'][0]['stage_session_id']}
    run = ok(action(client,child,run,'old-requirement','supplement',{'text':'原执行应保留日志'}))
    run = ok(action(client,owner,run,'ask','execute'))
    stage = run['stages'][0]
    assert stage['status']=='needs_input' and stage['artifact']==original
    view = stage['clarification']
    assert view['question_operation_id']=='ask' and not view['follow_up_ids']
    url = ROOT+'/runs/'+run['id']

    for key, payload in {
        'blank':{},
        'cosmetic':{'user_input':{'answer':'  原始输入  ','unrelated':'不相关'}},
        'old-assumption':{'clarification_assumption':{'basis_sha256':'0'*64,'text':'采用 UTC'}},
    }.items():
        assert action(client,owner,run,key,'execute',payload).status_code==409
    assert ok(client.get(url,params=child))==run and len(calls)==2
    with service.store.connect() as db:
        assert not db.execute("SELECT 1 FROM stage_workflow_operations WHERE operation_id IN "
                              "('blank','cosmetic','old-assumption')").fetchone()

    fresh = {}
    if choice=='answer':
        run = ok(action(client,child,run,'withdraw-me','supplement',{'text':'不用这条答复'}))
        run = ok(action(client,child,run,'withdraw-answer','withdraw_supplement',{'id':'withdraw-me'}))
        assert not run['stages'][0]['clarification']['follow_up_ids']
        run = ok(action(client,child,run,'new-answer','supplement',{'text':'采用 ISO 8601'}))
    elif choice=='assumption':
        fresh = {'clarification_assumption':{'basis_sha256':view['basis_sha256'],'text':'采用 UTC'}}
    else:
        fresh = {'user_input':{'answer':'采用带时区的 ISO 8601'}}
    run = ok(action(client,owner,run,'fail-once','execute',fresh))
    assert run['stages'][0]['status']=='failed'
    assert run['stages'][0]['questions']==view['questions']
    if choice=='form':
        assert action(client,owner,run,'erase-prior-answer','execute',{'user_input':{'answer':''}}).status_code==409
    run = ok(action(client,owner,run,'ask-again','execute'))
    second = run['stages'][0]['clarification']
    assert second['basis_sha256']!=view['basis_sha256'] and not second['follow_up_ids']
    assert calls[-1]['clarification']['basis_sha256']==view['basis_sha256']
    assert action(client,owner,run,'repeat-new-question','execute').status_code==409
    if choice=='assumption':
        assert action(client,owner,run,'repeat-old-assumption','execute',fresh).status_code==409
        fresh['clarification_assumption']['basis_sha256']=second['basis_sha256']
    else:
        run = ok(action(client,child,run,'current-answer','supplement',{'text':'采用当前明确的 ISO 8601'}))
        fresh = {}
    run = ok(action(client,owner,run,'continue-current','execute',fresh))
    assert run['stages'][0]['status']=='review'
    result = ok(client.get(url+'/stages/A/execution-record',params={**child,'operation_id':'continue-current'}))
    assert result['clarification']['question_operation_id']=='ask-again'
    if choice=='assumption':
        assert result['clarification']['assumptions']==['采用 UTC']
    assert action(client,owner,run,'ignore-review','approve',{}).status_code==409
    assert ok(action(client,owner,run,'confirm-review','approve'))['active_node_id']=='B'


def test_project_owner_snapshot_review_and_stage_context(client):
    owner = scope(client)
    default = ok(client.get(ROOT,params=owner))['definitions'][0]
    assert default['name']=='默认' and len(default['nodes'])==8
    define(client,owner,[node('A'),node('B'),node('C',['A'])])
    run = start(client,owner)
    assert start(client,owner)==run
    child_a = run['stages'][0]['stage_session_id']
    assert child_a != owner['conversation_id'] and len(child_a)>64
    assert ok(client.get(ROOT,params={**owner,'conversation_id':child_a}))['runs']==[run]
    assert sum(bool(s['stage_session_id']) for s in run['stages'])==1
    assert action(client,owner,run,'bad-approve','approve').status_code==409
    define(client,owner,[node('C')],rev=1)
    assert len(ok(client.get(ROOT+'/runs/'+run['id'],params=owner))['definition']['nodes'])==3
    calls = []
    def execute(context):
        calls.append(context)
        artifact = sample(context['user_input'].get('answer','original'))
        if context['operation_id']=='revise-1':
            artifact = sample('revision0')
            artifact['items'][1]['description'] = 'revision1'
        return {'artifact':artifact}
    store = client.app.state.stage_workflows
    store.executor = execute
    first_run = run
    run = ok(action(client,owner,run,'exec-a','execute',{'user_input':{'secret':'only A'}}))
    assert run['stages'][0]['status']=='review' and not run['stages'][0]['approval_issues']
    assert calls[0]['annotations']==[] and calls[0]['inputs']=={}
    assert ok(action(client,owner,first_run,'exec-a','execute',{'user_input':{'secret':'only A'}}))==run
    assert len(calls)==1
    assert action(client,owner,first_run,'exec-a','execute',{'user_input':{'secret':'other'}}).status_code==409
    run = ok(action(client,owner,run,'mark-a','annotate',{'target':'R1','comment':'revise',
            'anchor':{'type':'stroke','points':[[0.2,0.3],[0.6,0.7]]}}))
    run = ok(action(client,owner,run,'mark-b','annotate',{'target':'R2','comment':'second'}))
    assert action(client,owner,run,'declined','approve').status_code==409
    aid,bid = [a['id'] for a in run['stages'][0]['annotations']]
    for i,ident in enumerate([aid,bid]):
        run = ok(action(client,owner,run,'revise-'+str(i),'execute',{'annotation_ids':[ident],
                         'user_input':{'answer':'revision'+str(i)}}))
        assert [a['id'] for a in calls[-1]['annotations']]==[ident]
    expected = run['stages'][0]['artifact']
    for annotation in run['stages'][0]['annotations']:
        run = ok(action(client,{**owner,'conversation_id':child_a},run,'confirm-'+annotation['id'],'confirm_annotation',
                        {'id':annotation['id'],'resolution_sha256':annotation['resolution_sha256']}))
    run = ok(action(client,owner,run,'note-a','note',{'text':'observed lesson'}))
    run = ok(action(client,owner,run,'approve-a','approve'))
    child_b = run['stages'][1]['stage_session_id']
    assert child_b not in [child_a,owner['conversation_id']] and run['active_node_id']=='B'
    assert action(client,{**owner,'conversation_id':child_a},run,'wrong-child','execute').status_code==409
    run = ok(action(client,owner,run,'exec-b','execute',{'user_input':{'private':'only B'}}))
    assert calls[-1]['inputs']=={} and calls[-1]['user_input']=={'private':'only B'}
    run = ok(action(client,owner,run,'approve-b','approve'))
    run = ok(action(client,owner,run,'exec-c','execute'))
    assert calls[-1]['inputs']=={'A':expected}
    assert calls[-1]['prior_artifact'] is None and calls[-1]['annotations']==[] and calls[-1]['user_input']=={}
    assert 'only A' not in repr(calls[-1]['approved_by_kind'])
    run = ok(action(client,owner,run,'approve-c','approve'))
    assert run['status']=='completed' and run['active_node_id'] is None
    reopened = StageRuns(store.store,store.data_dir,store.create_child,store.executor)
    assert reopened.get(owner['project_id'],owner['conversation_id'],run['id'])==run
    other = scope(client,'Other')
    assert client.get(ROOT+'/runs/'+run['id'],params=other).status_code==404
    assert client.get(ROOT,params={**owner,'project_id':other['project_id']}).status_code==404
    assert {s['stage_session_id'] for s in run['stages']} <= {r['id'] for r in ok(client.get('/api/conversations'))['items']}


def test_template_pinning_and_actual_clarification(client):
    owner = scope(client)
    template = ok(client.post(ROOT+'/template',data=owner,files={'file':('acceptance.csv','项目,通过标准'.encode(),'text/csv')}))
    assert template['format']=='csv' and template['text']=='项目,通过标准'
    define(client,owner,[node('A')])
    run = start(client,owner)
    calls = []
    def execute(context):
        calls.append(context)
        if not context['user_input'].get('answer'):
            return {'questions':['项目背景是什么？']}
        return {'artifact':sample('answer')}
    client.app.state.stage_workflows.executor = execute
    run = ok(action(client,owner,run,'template-exec','execute',{'template':{**template,'text':'forged'}}))
    assert calls[-1]['template']['text']==template['text'] and run['stages'][0]['status']=='needs_input'
    run = ok(action(client,owner,run,'clarify','execute',{'user_input':{'answer':'device'}}))
    assert run['stages'][0]['approval_issues'] # Model omitted template output.
    assert action(client,owner,run,'invalid','approve').status_code==409
    other = scope(client,'Other')
    define(client,other,[node('only')],name='Other')
    run = start(client,other,'Other','another')
    assert action(client,other,run,'foreign-template','execute',{'template':template}).status_code==404


def test_concurrent_dispatch_is_observable_and_not_replayed(client):
    owner = scope(client)
    define(client,owner,[node('A')])
    run = start(client,owner)
    store = client.app.state.stage_workflows
    entered, release, calls = Event(), Event(), []
    def execute(context):
        calls.append(context['operation_id'])
        context['_progress'](1,2,'完成第一项')
        entered.set()
        assert release.wait(8)
        return {'artifact':sample('done')}
    store.executor = execute
    args = (owner['project_id'],owner['conversation_id'],run['id'],'once',run['revision'],'A','execute',{})
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(store.action,*args)
        assert entered.wait(8)
        try:
            mid = store.action(*args)
            assert mid['stages'][0]['status']=='running' and mid['stages'][0]['progress']['completed']==1
            with pytest.raises(Conflict):
                store.action(*args[:3],'different',mid['revision'],'A','execute',{})
            with pytest.raises(Conflict):
                store.action(*args[:3],'recover',mid['revision'],'A','recover',{})
        finally:
            release.set()
        result = future.result(timeout=8)
    assert result['stages'][0]['status']=='review' and calls==['once']
    assert store.action(*args)==result


@pytest.mark.parametrize('fault', ['direct','transitive','questions','same-content-new-approval','receipt-only-error'])
def test_lost_upstream_approval_closes_inflight_attempt_without_publishing_draft(client, fault):
    from packages.domain.tasks import canonical, digest
    from packages.dynamic_workflow import stage_workspace as workspace

    owner = scope(client)
    chain = [node('A'),node('B',['A'])]
    if fault=='transitive':
        chain.append(node('C',['B']))
    define(client,owner,chain)
    run = start(client,owner)
    store = client.app.state.stage_workflows
    store.executor = lambda _: {'artifact':sample('审核前')}
    for item in chain[:-1]:
        run = ok(action(client,owner,run,'prepare-'+item['id'],'execute'))
        run = ok(action(client,owner,run,'approve-'+item['id'],'approve'))
    target = chain[-1]['id']
    run = ok(action(client,owner,run,'first-draft','execute'))
    prior = run['stages'][-1]['artifact']
    entered, release, calls = Event(), Event(), []
    candidate = sample('执行期间生成的候选')
    questions = ['这个选择怎样影响下一步？']

    def delayed(context):
        calls.append(context['operation_id'])
        receipt = workspace.file_write(context,'execution.log','attempt completed\n','')
        if fault=='receipt-only-error':
            with workspace.ledger(context['_data_dir']) as db:
                workspace._record(db,context,'connector_call',server='meter',tool='observe',status='unconfirmed')
        entered.set()
        assert release.wait(10)
        if fault=='receipt-only-error':
            raise RuntimeError('连接响应中断')
        result = {'questions':questions} if fault=='questions' else {'artifact':candidate}
        return {**result,'verified_evidence':[receipt]}

    store.executor = delayed
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(action,client,owner,run,'inflight-b','execute')
        try:
            assert entered.wait(10)
            if fault=='transitive':
                child = {**owner,'conversation_id':run['stages'][-1]['stage_session_id']}
                queued = ok(action(client,child,run,'keep-addition','supplement',{'text':'保留补充约束'},node_id=target))
                assert queued['stages'][-1]['follow_ups'][0]['text']=='保留补充约束'
            with store.store.connect() as db:
                original = db.execute("SELECT * FROM stage_workflow_approvals WHERE run_id=? AND node_id='A'",
                                      (run['id'],)).fetchone()
                if fault=='same-content-new-approval':
                    from json import loads
                    from packages.domain.tasks import now

                    previous_run = store._run(db,owner['project_id'],owner['conversation_id'],run['id'])
                    approval_op = 'approve-a-same-content'
                    revision = previous_run['revision']
                    replacement = {**loads(original['body']),'decision_operation_id':approval_op,
                                   'run_revision':revision,'at':now()}
                    sha = digest(replacement)
                    db.execute('INSERT INTO stage_workflow_approvals VALUES (?,?,?,?)',
                               (run['id'],'A',canonical(replacement),sha))
                    source = previous_run['stages'][0]
                    source['approval_sha256'] = sha
                    source['log'].append({'event':'approve','at':replacement['at'],
                                          'operation_id':approval_op,'approval_sha256':sha})
                    store._save(db,previous_run)
                    request_sha = digest(['action',owner['project_id'],owner['conversation_id'],run['id'],
                                          revision,'A','approve',{}])
                    db.execute('INSERT INTO stage_workflow_operations VALUES (?,?,?,NULL,1)',
                               (approval_op,request_sha,run['id']))
                    store._record_transition(db,previous_run,approval_op,'approve',owner['conversation_id'],
                                             'A',source['stage_session_id'],'审核 A',source_approval=sha)
                else:
                    db.execute("DELETE FROM stage_workflow_approvals WHERE run_id=? AND node_id='A'",(run['id'],))
        finally:
            release.set()
        failed = ok(future.result(timeout=10))

    stage = failed['stages'][-1]
    assert stage['status']=='failed' and stage['artifact']==prior
    assert '原审批无法核对' in stage['error']
    assert stage['log'][-1]['event']=='finished' and not stage['log'][-1].get('artifact_written')
    assert not stage['questions']
    if fault=='transitive':
        assert not stage['follow_ups'][0].get('processed_by')
    assert action(client,owner,failed,'approve-after-loss','approve').status_code==409
    assert ok(action(client,owner,run,'inflight-b','execute'))==failed
    assert calls==['inflight-b']
    with store.store.connect() as db:
        assert db.execute("SELECT completed FROM stage_workflow_operations WHERE operation_id='inflight-b'").fetchone()[0]==1
        assert db.execute("SELECT 1 FROM stage_workflow_attempts WHERE operation_id='inflight-b'").fetchone()
        if fault!='same-content-new-approval':
            db.execute('INSERT INTO stage_workflow_approvals VALUES (?,?,?,?)',tuple(original))
    base = ROOT+'/runs/'+run['id']+'/stages/'+target
    details = ok(client.get(base+'/attempts',params={**owner,'operation_id':'inflight-b'}))
    assert details['status']=='failed'
    assert details['artifact']==(None if fault in ('questions','receipt-only-error') else candidate)
    assert details['questions']==(questions if fault=='questions' else [])
    file = next(row for row in details['verified_evidence'] if row['kind']=='file')
    if fault=='receipt-only-error':
        unconfirmed = next(row for row in details['verified_evidence'] if row['kind']=='connector_call')
        assert stage['verified_evidence']==[unconfirmed]
        assert '连接响应中断' in stage['error']
    else:
        assert not stage['verified_evidence']
    retained = client.get(ROOT+'/runs/'+run['id']+'/files/'+file['id'],params=owner)
    assert retained.status_code==200 and retained.content==b'attempt completed\n'
    recovery_inputs = []
    def recovered_executor(context):
        recovery_inputs.append(context['user_input'])
        return {'artifact':sample('依据重新核对后的成果')}
    store.executor = recovered_executor
    recovered = ok(action(client,owner,failed,'run-after-restoring-proof','execute'))
    assert recovered['stages'][-1]['status']=='review'
    if fault=='transitive':
        assert recovery_inputs==[{'stage_follow_ups':['保留补充约束']}]
        assert recovered['stages'][-1]['follow_ups'][0]['processed_by']=='run-after-restoring-proof'
    if fault=='same-content-new-approval':
        started = next(row for row in reversed(recovered['stages'][-1]['log']) if row['event']=='started')
        assert started['input_versions']['A']['approval_sha256']==sha
    assert ok(action(client,owner,recovered,'approve-after-restoring-proof','approve'))['status']=='completed'


def test_stop_targets_only_the_running_attempt_and_keeps_partial_evidence(client):
    from packages.dynamic_workflow import stage_workspace
    from packages.dynamic_workflow.stage_tool_server import check_owner

    owner = scope(client)
    define(client,owner,[node('A')])
    run = start(client,owner)
    stage = run['stages'][0]
    child = {**owner,'conversation_id':stage['stage_session_id']}
    store = client.app.state.stage_workflows
    entered, release = Event(), Event()
    observed = {}
    def execute(context):
        observed['context'] = context
        observed['file'] = stage_workspace.file_write(context,'partial.txt','first result','')
        with stage_workspace.ledger(context['_data_dir']) as db:
            observed['connector'] = stage_workspace._record(db,context,'connector_call',server='meter',tool='observe',
                status='unconfirmed',arguments_sha256='a'*64,config_ref={'id':'meter','revision':1})
        context['_progress'](1,2,'完成第一项')
        entered.set()
        assert release.wait(12)
        assert context['_stop_requested']()
        with pytest.raises(ValueError,match='本次执行已结束'):
            check_owner(context)
        return {'artifact':sample('late result')}
    store.executor = execute
    args = (owner['project_id'],owner['conversation_id'],run['id'],'run-original',run['revision'],'A','execute',{})
    original = {'operation_id':'run-original'}
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(store.action,*args)
        assert entered.wait(8)
        try:
            check_owner(observed['context'])
            path=ROOT+'/runs/'+run['id']+'/stages/A/execution-record'
            audit={**child,'operation_id':'run-original'}
            live_record=ok(client.get(path,params=audit))
            assert live_record['live'] and live_record['status']=='running'
            assert live_record['started_at']==live_record['at']
            assert live_record['evidence'][0]['recorded_at']==observed['file']['recorded_at']
            assert live_record['evidence'][0]['previous_sha256'] is None
            assert live_record['evidence'][0]['sha256']==observed['file']['sha256']
            assert client.get(path,params={**owner,'operation_id':'run-original'}).status_code==404
            assert action(client,owner,run,'stop-parent','stop',original).status_code==409
            assert action(client,child,run,'stop-other','stop',{'operation_id':'another-run'}).status_code==409
            requested=ok(action(client,child,run,'stop-first','stop',original))
            assert requested['stages'][0]['stop_request']['status']=='requested'
            assert ok(action(client,child,run,'stop-racing-window','stop',original))==requested
            live=ok(client.get(ROOT+'/runs/'+run['id'],params=child))
            assert live['stages'][0]['execution_state']=='stopping'
            assert ok(client.get(path,params=audit))['status']=='stopping'
        finally:
            release.set()
        stopped=future.result(timeout=8)
    stage=stopped['stages'][0]
    assert stage['status']=='failed' and stage['stop_request']['status']=='stopped'
    assert stage['artifact'] is None and stage['verified_evidence']==[observed['file'],observed['connector']]
    assert [e['event'] for e in stage['log']].count('stop_requested')==1
    url=ROOT+'/runs/'+run['id']+'/stages/A/execution-record'
    record=ok(client.get(url,params={**child,'operation_id':'run-original'}))
    assert record['status']=='stopped' and not record['live'] and record['evidence']==live_record['evidence']
    assert stage['execution_origin']=={'operation_id':'run-original','kernel':'opencode','at':record['at']}
    assert record['kernel']=='opencode'
    assert record['evidence'][1]=={k:observed['connector'][k] for k in ('id','kind','server','tool','status','recorded_at')}
    assert ok(action(client,child,run,'stop-first','stop',original))==stopped
    assert action(client,child,stopped,'stop-late','stop',original).status_code==409
    configured=ok(action(client,child,stopped,'change-engine','configure',{'kernel':'claude-code'}))
    stage=configured['stages'][0]
    assert stage['config']['kernel']=='claude-code'
    assert stage['execution_origin']==stopped['stages'][0]['execution_origin']
    assert ok(client.get(ROOT+'/runs/'+run['id'],params=child))['stages'][0]['execution_origin']==stage['execution_origin']

    def retry(context):
        assert context['kernel']=='claude-code'
        return {'artifact':sample('explicit retry')}
    store.executor = retry
    retried=ok(action(client,child,configured,'fresh-retry','execute'))
    assert retried['stages'][0]['status']=='review' and 'stop_request' not in retried['stages'][0]
    assert ok(client.get(url,params={**child,'operation_id':'run-original'}))==record
    assert ok(client.get(url,params={**child,'operation_id':'fresh-retry'}))['kernel']=='claude-code'


def test_legacy_failure_only_infers_engine_for_matching_execution_config(client):
    from packages.domain.tasks import canonical, digest

    owner=scope(client)
    define(client,owner,[node('A')])
    run=start(client,owner)
    child={**owner,'conversation_id':run['stages'][0]['stage_session_id']}
    store=client.app.state.stage_workflows

    def fail(_):
        raise ValueError('Fixture engine unavailable')
    store.executor=fail
    failed=ok(action(client,child,run,'old-attempt','execute'))
    # Restore the format persisted before the attempt stored an explicit engine.
    with store.store.connect() as db:
        stored=store._run(db,owner['project_id'],owner['conversation_id'],run['id'])
        start_event=next(event for event in stored['stages'][0]['log'] if event['event']=='started')
        start_event.pop('kernel')
        db.execute('UPDATE stage_workflow_runs SET body=?,sha256=? WHERE id=?',
                   (canonical(stored),digest(stored),run['id']))
        raw=db.execute('SELECT body FROM stage_workflow_attempts WHERE operation_id=?',('old-attempt',)).fetchone()
        import json
        record=json.loads(raw['body'])
        record.pop('kernel')
        serialized=canonical(record)
        db.execute('UPDATE stage_workflow_attempts SET body=?,sha256=? WHERE operation_id=?',
                   (serialized,digest(record),'old-attempt'))
        db.commit()

    url=ROOT+'/runs/'+run['id']
    details=url+'/stages/A/execution-record'
    original=ok(client.get(url,params=child))['stages'][0]['execution_origin']
    assert original['kernel']=='opencode'
    assert ok(client.get(details,params={**child,'operation_id':'old-attempt'}))['kernel']=='opencode'
    configured=ok(action(client,child,failed,'new-config','configure',{'kernel':'claude-code'}))
    assert configured['stages'][0]['execution_origin']=={**original,'kernel':None}
    assert ok(client.get(details,params={**child,'operation_id':'old-attempt'}))['kernel'] is None
    with store.store.connect() as db:
        assert db.execute('SELECT body FROM stage_workflow_attempts WHERE operation_id=?',
                          ('old-attempt',)).fetchone()['body']==serialized


def register_meter(service,tmp_path):
    import hashlib
    from pathlib import Path
    import sys
    from packages.domain.native_capabilities import NativeCapabilities

    fixture = tmp_path/'meter.py'
    fixture.write_text('# Controlled stage executor records the original dispatch.\n')
    cmd = [str(Path(sys.executable).resolve()),str(fixture)]
    NativeCapabilities(service.store,service.data_dir).configure_mcp({
        'id':'meter','operation_id':'stage-retry-connector','expected_revision':0,
        'configuration':{'type':'local','enabled':True,'command':cmd,'timeout':3000,
                         'files_sha256':{p:hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in cmd}}})


def test_connector_retry_requires_the_current_evidence_acknowledgement(client,tmp_path):
    from packages.dynamic_workflow import stage_workspace

    service = client.app.state.stage_workflows
    register_meter(service,tmp_path)
    owner = scope(client)
    define(client,owner,[{**node('A'),'capabilities':{'mcp':['meter']}}])
    run = start(client,owner)
    child = {**owner,'conversation_id':run['stages'][0]['stage_session_id']}
    calls = []
    uncertain = []

    def execute(ctx):
        calls.append(ctx['operation_id'])
        if len(calls)==1:
            with stage_workspace.ledger(ctx['_data_dir']) as db:
                for tool in ('observe','snapshot'):
                    uncertain.append(stage_workspace._record(db,ctx,'connector_call',server='meter',tool=tool,
                                                             status='unconfirmed'))
            raise RuntimeError('Original connection ended before its reply')
        return {'artifact':sample('confirmed retry')}

    service.executor = execute
    failed = ok(action(client,child,run,'original','execute'))
    reading = ROOT+'/runs/'+run['id']+'/stages/A/execution-record'
    original = ok(client.get(reading,params={**child,'operation_id':'original'}))
    assert len(original['evidence'])==2
    retry_record = ROOT+'/runs/'+run['id']+'/stages/A/connector-retry-record'
    for item in uncertain:
        query = {**child,'evidence_id':item['id']}
        response = client.get(retry_record,params=query)
        actual = ok(response)
        assert response.headers['cache-control']=='no-store'
        assert actual['operation_id']=='original' and actual['execution_status']=='failed' and not actual['previous']
        assert actual['evidence']=={field:item[field] for field in ('id','server','tool','status','recorded_at')}
        assert client.get(retry_record,params={**owner,'evidence_id':item['id']}).status_code==404
        assert client.get(retry_record,params={**query,'evidence_id':'0'*32}).status_code==404
    ack = {'operation_id':'original','evidence_ids':[item['id'] for item in uncertain]}
    refused = (
        {},
        {'connector_retry_ack':{**ack,'operation_id':'different-original'}},
        {'connector_retry_ack':{**ack,'evidence_ids':ack['evidence_ids'][:1]}},
        {'connector_retry_ack':{**ack,'evidence_ids':[*ack['evidence_ids'],'extra']}},
    )
    for i,payload in enumerate(refused):
        assert action(client,child,failed,f'not-confirmed-{i}','execute',payload).status_code==409
    assert calls==['original']
    assert ok(client.get(ROOT+'/runs/'+run['id'],params=child))==failed
    request = {'connector_retry_ack':ack}
    accepted = ok(action(client,child,failed,'confirmed','execute',request))
    assert accepted['stages'][0]['status']=='review'
    assert ok(action(client,child,failed,'confirmed','execute',request))==accepted
    assert calls==['original','confirmed']
    assert client.get(retry_record,params={**child,'evidence_id':uncertain[0]['id']}).status_code==404
    started = next(event for event in accepted['stages'][0]['log'] if event['event']=='started' and event['operation_id']=='confirmed')
    assert started['connector_retry_ack']=={**ack,'evidence_ids':sorted(ack['evidence_ids'])}
    assert ok(client.get(reading,params={**child,'operation_id':'original'}))==original
    assert action(client,child,accepted,'stale-confirmation','execute',request).status_code==409
    assert ok(action(client,child,accepted,'normal-next-execution','execute'))['stages'][0]['status']=='review'
    assert calls==['original','confirmed','normal-next-execution']


def test_connector_retry_follows_a_revised_node_and_protects_original_scope(client,tmp_path):
    from packages.dynamic_workflow import stage_workspace

    service = client.app.state.stage_workflows
    register_meter(service,tmp_path)
    owner = scope(client)
    caps = {'mcp':['meter']}
    define(client,owner,[{**node('A'),'capabilities':caps},{**node('B'),'capabilities':caps}])
    run = start(client,owner)
    calls = []
    def execute(ctx):
        op = ctx['operation_id']
        calls.append(op)
        if op=='initial-tool':
            with stage_workspace.ledger(ctx['_data_dir']) as db:
                stage_workspace._record(db,ctx,'connector_call',server='meter',tool='observe',status='unconfirmed')
        else:
            assert all(item.get('tool')!='observe' for item in ctx['prior_evidence'])
        return {'artifact':sample('Exact version'),'verified_evidence':stage_workspace.operation_receipts(ctx)}

    service.executor = execute
    original_scope = {**owner,'conversation_id':run['stages'][0]['stage_session_id']}
    run = ok(action(client,original_scope,run,'initial-tool','execute'))
    operation = {**original_scope,'operation_id':'initial-tool'}
    reading = f"{ROOT}/runs/{run['id']}/stages/A/execution-record"
    original = ok(client.get(reading,params=operation))
    record, = original['evidence']
    run = ok(action(client,original_scope,run,'approve-tool-version','approve'))
    assert run['active_node_id']=='B' and 'connector_retry' not in run['stages'][1]
    run = ok(action(client,owner,run,'independent-node','execute'))
    run = ok(action(client,original_scope,run,'first-revision','revise',{'text':'Revise details'},node_id='A'))
    stage = run['stages'][0]
    assert stage['stage_session_id'] != original_scope['conversation_id'] and stage['verified_evidence']==[]
    fresh = {**owner,'conversation_id':stage['stage_session_id']}
    assert action(client,fresh,run,'no-confirmation','execute').status_code==409
    summary = {'operation_id':None,'evidence':[{
        'id':record['id'],'server':'meter','tool':'observe','previous':True,'recorded_at':record['recorded_at']}]}
    assert stage['connector_retry']==summary
    retry_record=ROOT+'/runs/'+run['id']+'/stages/A/connector-retry-record'
    query={**fresh,'evidence_id':record['id']}
    origin=ok(client.get(retry_record,params=query))
    assert origin['previous'] and origin['operation_id']=='initial-tool'
    assert origin['evidence']['id']==record['id'] and origin['evidence']['status']=='unconfirmed'
    assert client.get(retry_record,params={**original_scope,'evidence_id':record['id']}).status_code==404
    assert ok(client.get(ROOT,params=fresh))['runs'][0]==run
    assert ok(client.get(reading,params=operation))==original

    run = ok(action(client,fresh,run,'remove-meter','configure',{'capabilities':{'mcp':[]}}))
    assert 'connector_retry' not in run['stages'][0]
    run = ok(action(client,fresh,run,'run-without-meter','execute'))
    run = ok(action(client,fresh,run,'approve-second-version','approve'))
    run = ok(action(client,fresh,run,'second-revision','revise',{'text':'Add another detail'},node_id='A'))
    latest = {**owner,'conversation_id':run['stages'][0]['stage_session_id']}
    run = ok(action(client,latest,run,'add-meter-back','configure',{'capabilities':caps}))
    assert run['stages'][0]['connector_retry']==summary
    assert ok(client.get(retry_record,params={**latest,'evidence_id':record['id']}))==origin

    destination = ok(client.post('/api/projects',json={'name':'Separate history archive'}))['id']
    with service.store.connect() as db:
        db.execute('UPDATE conversation_threads SET project_id=? WHERE conversation_id=?',
                   (destination,original_scope['conversation_id']))
    assert client.get(reading,params=operation).status_code==404
    assert client.get(retry_record,params={**latest,'evidence_id':record['id']}).status_code==404
    run = ok(client.get(ROOT+'/runs/'+run['id'],params=latest))
    assert run['stages'][0]['connector_retry']=={'operation_id':None,'evidence':[{
        'id':record['id'],'server':'meter','previous':True}]}
    ack = {'operation_id':None,'evidence_ids':[record['id']]}
    for i,invalid in enumerate(({}, {'operation_id':'initial-tool','evidence_ids':[record['id']]},
                                {'evidence_ids':[record['id']]})):
        assert action(client,latest,run,f'unconfirmed-{i}','execute',{'connector_retry_ack':invalid}).status_code==409
    assert calls==['initial-tool','independent-node','run-without-meter']
    accepted = ok(action(client,latest,run,'verified-lineage','execute',{'connector_retry_ack':ack}))
    assert accepted['stages'][0]['verified_evidence']==[] and 'connector_retry' not in accepted['stages'][0]
    attempt = f"{ROOT}/runs/{run['id']}/stages/A/attempts"
    assert ok(client.get(attempt,params={**latest,'operation_id':'verified-lineage'}))['connector_retry_ack']==ack
    assert ok(action(client,latest,run,'verified-lineage','execute',{'connector_retry_ack':ack}))==accepted
    assert calls.count('verified-lineage')==1
    accepted = ok(action(client,latest,accepted,'approve-confirmed','approve'))
    accepted = ok(action(client,latest,accepted,'third-revision','revise',{'text':'Final polish'},node_id='A'))
    assert 'connector_retry' not in accepted['stages'][0]


def test_invalid_order_foreign_proof_and_failed_write(client):
    owner = scope(client)
    response = client.post(ROOT+'/definitions',json={**owner,'operation_id':'invalid','expected_revision':0,
        'definition':{'id':'broken','name':'Broken','nodes':[node('B',['A']),node('A')]}})
    assert response.status_code==422
    errs = StageRuns._evidence_issues('testing',{'items':[{'case_id':'C2','evidence_refs':['r']}]},
                        [{'id':'r','kind':'check','status':'passed','exit_code':0,'case_id':'C1'}])
    assert errs
    assert StageRuns._evidence_issues('delivery',{'items':[{'id':'d','path':'a.txt','sha256':'a'*64}]},
                            [{'id':'f','kind':'file','path':'a.txt','sha256':'b'*64}])
    define(client,owner,[node('A')])
    run = start(client,owner)
    def failed(context):
        raise RuntimeError('review output required')
    client.app.state.stage_workflows.executor=failed
    run = ok(action(client,owner,run,'failed','execute'))
    assert run['stages'][0]['status']=='failed' and run['stages'][0]['error']=='review output required'
    assert action(client,owner,run,'failed-approve','approve').status_code==409


def test_approved_lesson_applies_one_registered_capability_to_future_definitions(client):
    from packages.domain.native_capabilities import NativeCapabilities
    from packages.domain.tasks import digest

    owner=scope(client)
    alien=scope(client,'Foreign improvement')
    store=client.app.state.stage_workflows
    registry=NativeCapabilities(client.app.state.store,store.data_dir)
    skill={'operation_id':'imp-skill','id':'qa-record','expected_revision':0,'enabled':True,
        'content':'---\nname: qa-record\ndescription: Review the approved fixture.\n---\nCompare the file digest.\n'}
    skill_ref=registry.import_skill(skill)['config_ref']
    service_ref=registry.configure_mcp({'operation_id':'imp-mcp','id':'fixture-capability','expected_revision':0,
        'configuration':{'type':'remote','url':'https://mcp.example.invalid/mcp','enabled':True,'timeout':2000}})['config_ref']
    base=define(client,owner,[node('A'),node('B',['A'])],name='Improvement')
    run=start(client,owner,'Improvement','imp-original')
    quote='交付前核对文件摘要。'
    store.executor=lambda _:{'artifact':{**sample('原成果'),'lessons':[quote],
        'plugin_suggestions':['核对实际文件所用的工具。']}}
    run=ok(action(client,owner,run,'imp-exec','execute'))
    stage=run['stages'][0]
    child={**owner,'conversation_id':stage['stage_session_id']}
    url=ROOT+'/runs/'+run['id']+'/stages/A/improvements'
    query={**child,'approval_sha256':'0'*64}
    packet={**query,'operation_id':'imp-tools','source_field':'lessons','source_index':0,'target_node_id':'B',
            'category':'tools','change':'add','capability_id':'workspace_read','mode':'update'}
    assert client.post(url,json=packet).status_code==404
    run=ok(action(client,owner,run,'imp-approve','approve'))
    approval=run['stages'][0]['approval_sha256']
    query['approval_sha256']=packet['approval_sha256']=approval
    assert ok(client.get(url,params=query))==[]
    assert client.post(url,json={**packet,**alien}).status_code==404
    assert client.post(url,json={**packet,'source_index':1}).status_code==404
    assert client.post(url,json={**packet,'target_node_id':'foreign'}).status_code==404
    assert client.post(url,json={**packet,'capability_id':'unregistered'}).status_code==409
    applied=ok(client.post(url,json=packet))
    reference=applied['receipt']
    new=applied['definition']
    assert reference['source']['text_sha256']==digest(quote)
    assert reference['source']['approval_sha256']==approval
    assert new['revision']==2 and new['id']==base['id']
    assert new['nodes'][0]==base['nodes'][0]
    assert new['nodes'][1]['capabilities']['tools']==['workspace_read']
    history_url=ROOT+'/definitions/'+new['id']+'/improvements'
    def definition_history(version, caller=owner, **params):
        return ok(client.get(history_url,params={**caller,'revision':version,**params}))
    def source_version(operation, version, caller=owner):
        return client.get(history_url+'/'+operation,params={**caller,'revision':version})
    assert definition_history(1)=={'records':[],'next_before':None}
    added,=definition_history(2)['records']
    assert added=={'operation_id':'imp-tools','revision':2,'state':'matches','at':reference['at'],
        'target_name':'审核 B','category':'tools','change':'add','capability_id':'workspace_read'}
    origin=ok(source_version('imp-tools',2))
    assert origin['quote']==quote and origin['approval_sha256']==approval
    assert origin['stage_session_id']==child['conversation_id'] and origin['historical'] is False
    assert origin['stage_name']=='审核 A' and origin['field']=='lessons'
    assert source_version('imp-tools',1).status_code==404
    assert client.get(history_url,params={**owner,'revision':99}).status_code==404
    assert client.get(history_url,params={**owner,'conversation_id':alien['conversation_id'],'revision':2}).status_code==404
    ok(client.post(ROOT+'/definitions',json={**alien,'operation_id':'imp-other-same-id','definition':base,'expected_revision':0}))
    assert definition_history(1,caller=alien)['records']==[]
    assert source_version('imp-tools',1,caller=alien).status_code==404
    assert ok(client.get(ROOT,params=alien))['improved_definition_ids']==[]
    assert ok(client.get(ROOT,params=owner))['improved_definition_ids']==[new['id']]
    assert ok(client.get(ROOT+'/runs/'+run['id'],params=owner))==run
    assert client.post(url,json={**packet,'operation_id':'imp-stale','capability_id':'workspace_list'}).status_code==409
    edited=ok(client.post(ROOT+'/definitions',json={**owner,'operation_id':'imp-edit-head','definition':new,'expected_revision':2}))
    assert edited['revision']==3
    assert definition_history(3)['records']==[added]
    assert ok(source_version('imp-tools',3))==origin
    assert ok(client.post(url,json=packet))==applied
    assert client.post(url,json={**packet,'capability_id':'workspace_list'}).status_code==409

    for category,ref in [('skills',skill_ref),('mcp',service_ref)]:
        options={**packet,'operation_id':'imp-copy-'+category,'mode':'copy','copy_name':'隔离的 '+category,
                 'category':category,'capability_id':ref['id'],'capability_sha256':ref['sha256'],
                 'source_field':'plugin_suggestions'}
        assert client.post(url,json={**options,'capability_sha256':'0'*64}).status_code==409
        changed=ok(client.post(url,json=options))
        assert changed['receipt']['capability_ref']==ref
        assert changed['definition']['revision']==1 and changed['definition']['id']!=base['id']
        copied_url=ROOT+'/definitions/'+changed['definition']['id']+'/improvements'
        copied,=ok(client.get(copied_url,params={**owner,'revision':1}))['records']
        assert copied['operation_id']==options['operation_id'] and copied['state']=='matches'
        source=ok(client.get(copied_url+'/'+copied['operation_id'],params={**owner,'revision':1}))
        assert source['quote']=='核对实际文件所用的工具。' and source['stage_session_id']==child['conversation_id']
        assert source['field']=='plugin_suggestions'
        assert source_version(copied['operation_id'],3).status_code==404
        next_run=start(client,owner,changed['definition']['id'],'imp-run-'+category)
        assert next_run['stages'][0]['config']['capabilities'][category]==[]
        assert next_run['stages'][1]['policy_pin']['capability_refs'][category][ref['id']]==ref
        next_run=ok(action(client,owner,next_run,'imp-exec-a-'+category,'execute'))
        next_run=ok(action(client,owner,next_run,'imp-approve-a-'+category,'approve'))
        captured=[]
        def inspect(context):
            captured.append(context)
            return {'artifact':sample('选用后执行')}
        execute,store.executor=store.executor,inspect
        try:
            ok(action(client,owner,next_run,'imp-exec-b-'+category,'execute'))
        finally:
            store.executor=execute
        assert captured[0]['capabilities'][category]==[ref['id']]
        assert captured[0]['policy_pin']['capability_refs'][category][ref['id']]==ref

    revised=ok(action(client,child,run,'imp-revision','revise',{'text':'下一版'},node_id='A'))
    assert revised['stages'][0]['stage_session_id']!=child['conversation_id']
    records=ok(client.get(url,params=query))
    assert len(records)==3 and records[-1]==reference
    assert ok(source_version('imp-tools',3))=={**origin,'historical':True}
    assert ok(client.post(url,json=packet))==applied
    assert client.get(url,params={**query,'conversation_id':revised['stages'][0]['stage_session_id']}).status_code==404

    newest=start(client,owner,base['id'],'imp-newest')
    assert newest['stages'][1]['config']['capabilities']['tools']==['workspace_read']
    newest=ok(action(client,owner,newest,'imp-execute-newest','execute'))
    newest=ok(action(client,owner,newest,'imp-approve-newest','approve'))
    stage=newest['stages'][0]
    removed=ok(client.post(ROOT+'/runs/'+newest['id']+'/stages/A/improvements',json={
        **packet,'operation_id':'imp-remove','change':'remove','conversation_id':stage['stage_session_id'],
        'approval_sha256':stage['approval_sha256']}))
    assert removed['definition']['revision']==4 and removed['definition']['nodes'][1]['capabilities']['tools']==[]
    deleted, older=definition_history(4)['records']
    assert (deleted['revision'],deleted['state'],deleted['change'])==(4,'matches','remove')
    assert older=={**added,'state':'changed'} and definition_history(4,before=4)['records']==[older]
    assert source_version('imp-remove',3).status_code==404
    assert ok(source_version('imp-remove',4))['stage_session_id']==stage['stage_session_id']
    assert ok(client.get(ROOT+'/runs/'+newest['id'],params=owner))==newest
    fresh=start(client,owner,base['id'],'imp-without-tool')
    assert fresh['stages'][1]['config']['capabilities']['tools']==[]
    reduced={**removed['definition'],'nodes':[removed['definition']['nodes'][0]]}
    ok(client.post(ROOT+'/definitions',json={**owner,'operation_id':'imp-remove-node','definition':reduced,'expected_revision':4}))
    assert [row['state'] for row in definition_history(5)['records']]==['node_removed','node_removed']
    assert ok(source_version('imp-tools',5))['quote']==quote
    with store.store.connect() as db:
        db.execute("UPDATE conversation_threads SET deleted_at='2026-11-26T00:00:00Z' WHERE conversation_id=?",
                   (child['conversation_id'],))
    assert len(definition_history(5)['records'])==2
    assert source_version('imp-tools',5).status_code==404


@pytest.mark.parametrize("with_observation,firmware_fault", [
    (False,None),(True,None),(True,"missing-at-observe"),(True,"wrong-at-approve"),(True,"archive-evidence"),
    (False,"development-archive"),(True,"inherited-firmware"),
], ids=["automated","mixed","firmware-save","firmware-draft","firmware-archive",
        "development-archive","inherited-firmware"])
def test_default_eight_stages_actual_file_failed_check_rework_and_download(client, with_observation, firmware_fault, tmp_path):
    from copy import deepcopy
    from base64 import b64encode
    import hashlib
    from packages.domain.tasks import canonical, digest
    from packages.dynamic_workflow import stage_workspace as workspace
    from packages.dynamic_workflow.stage_contracts import SCENARIO_V4_CONTRACT_VERSION
    from test_engineering_stage_contracts import APPROVED, scenario

    intake = {'ur':'生成状态文件 status.txt\n状态内容必须是 fixed'}
    supplement = b'success'*(600_000 if with_observation else 1)
    manual = {'id':'front-panel','method':'manual_observation','instruction':'查看设备待机指示','expected':'指示灯亮绿'}
    owner = scope(client)
    if not with_observation:
        register_meter(client.app.state.stage_workflows,tmp_path)
    service = client.app.state.stage_workflows
    run = start(client,owner,definition='default',stored_version=SCENARIO_V4_CONTRACT_VERSION)
    overview_url = ROOT+'/runs/'+run['id']+'/coverage-overview'
    def overview(current, viewer=None):
        report = ok(client.get(overview_url,params=viewer or owner))
        assert report['revision']==current['revision']
        return {row['row_id']:row['states'] for row in report['rows']}
    assert overview(run)=={}
    assert ok(client.get(overview_url,params=owner))['pending_sources']==1
    assert client.get(overview_url,params=scope(client,'unrelated coverage project')).status_code==404
    change_test_input = False
    def machine(context):
        kind = context['kind']
        artifact = deepcopy(APPROVED[kind])
        if kind == 'requirements':
            for i,row in enumerate(artifact['items']):
                row.update(description=intake['ur'].splitlines()[i],surfaces=[],design_spec='文本状态文件',
                           acceptance=['输出文件包含指定文本'])
        if kind == 'cases':
            artifact['items'][0].update(content='读取文件并核对内容',method='读取阶段文件',coverage=['runtime'],
                    steps=['读取 status.txt'],checks=['与固定文本逐字节匹配'],expected='fixed',
                    actions=[{'id':'content','method':'text_equals','path':'status.txt','expected':'fixed'},
                             *([manual] if with_observation else [])])
        if kind == 'design':
            artifact['items'][0]['directory']='status.txt'
            artifact['items'][0]['behavior_scenarios']=[
                scenario('S-1','OR-1','content'),scenario('S-2','OR-2','content')]
            if context['operation_id']=='skip-design-scenario':
                artifact['items'][0]['behavior_scenarios'].pop()
        if kind == 'development':
            prior = workspace.file_list(context)
            if not prior and not with_observation:
                with workspace.ledger(context['_data_dir']) as db:
                    workspace._record(db,context,'connector_call',server='meter',tool='observe',status='unconfirmed')
            if prior:
                assert context['rework_request']['case_ids']==['TC-1']
                assert context['rework_request']['observations'][0]['status']=='failed'
            content = 'fixed' if prior else 'wrong'
            previous = next((row['sha256'] for row in prior if row['path']=='status.txt'),'')
            actual = workspace.file_write(context,'status.txt',content,previous)
            outputs = [actual['id']]
            if firmware_fault=='inherited-firmware':
                if prior:
                    fixed_firmware = next(row for row in context['approved_evidence'] if row.get('path')=='controller.bin')
                else:
                    fixed_firmware = workspace.file_write(context,'controller.bin','firmware-v1','')
                outputs.append(fixed_firmware['id'])
            close = workspace.complete_design_item(context,'DS-1',outputs)
            artifact['items'][0]['evidence_refs'] = [close['id']]
        elif kind == 'testing':
            if context['operation_id']=='retest-current-file':
                current = next(row for row in workspace.file_list(context) if row['path']=='status.txt')
                workspace.file_write(context,'status.txt','fixed',current['sha256'])
            result = workspace.check(context,'TC-1','status.txt','text_equals','fixed')
            if context['operation_id']=='test-with-late-development-loss':
                receipt = next(row for row in context['approved_evidence'] if row['kind']=='design_item')
                with workspace.ledger(context['_data_dir']) as db:
                    db.execute('DELETE FROM receipts WHERE id=?',(receipt['id'],))
            if change_test_input:
                assert result['status']=='passed'
                workspace.file_write(context,'status.txt','changed after the check',result['sha256'])
            artifact['items'][0].update(status=result['status'],evidence_refs=[result['id']],rework=[])
        elif kind == 'delivery':
            files = [r for r in context['approved_evidence'] if r.get('path')=='status.txt' and r.get('kind')=='file']
            assert len(files)==1
            target = files[0]
            if context['operation_id']=='package-changed-member':
                workspace.file_write(context,target['path'],'substituted',target['sha256'])
                changed = workspace.package_files(context,'substituted.zip',[target['path']])
                artifact['items'][0].update(path=changed['path'],sha256=changed['sha256'])
                return {'artifact':artifact,'verified_evidence':workspace.operation_receipts(context)}
            if not with_observation:
                current = workspace.file_read(context,target['path'])
                workspace.file_write(context,target['path'],'fixed',current['sha256'])
            bundle = workspace.package_files(context,'delivery.zip',[files[0]['path']])
            artifact['items'][0].update(path=bundle['path'],sha256=bundle['sha256'])
            other = workspace.file_write_bytes(context,'docs/校验数据.bin',supplement,'')
            artifact['items'].append({**artifact['items'][0],'id':'PKG-2','title':'校验数据',
                                     'path':other['path'],'sha256':other['sha256']})
        return {'artifact':artifact,'verified_evidence':workspace.operation_receipts(context)}
    client.app.state.stage_workflows.executor = machine
    for i in range(6):
        kind = run['active_node_id']
        if kind=='design':
            run = ok(action(client,owner,run,'skip-design-scenario','execute'))
            assert "OR-2 第 1 条通过标准尚未落到具体设计场景" in run['stages'][i]['approval_issues']
            assert action(client,owner,run,'reject-incomplete-design','approve').status_code==409
        if kind=='development' and not with_observation:
            run = ok(action(client,owner,run,'equip-dev','configure',{'capabilities':{
                **run['stages'][i]['config']['capabilities'],'mcp':['meter']}}))
        run = ok(action(client,owner,run,'exec-'+kind,'execute',
                        {'user_input':intake if kind=='requirements' else {}}))
        assert not run['stages'][i]['approval_issues']
        run = ok(action(client,owner,run,'approve-'+kind,'approve'))
    old_cases = deepcopy(run['stages'][3])
    old_dev = deepcopy(run['stages'][5])
    if firmware_fault=='development-archive':
        closure = next(row for row in old_dev['verified_evidence'] if row['kind']=='design_item')
        with workspace.ledger(service.data_dir) as db:
            original = db.execute('SELECT * FROM receipts WHERE id=?',(closure['id'],)).fetchone()
            db.execute('DELETE FROM receipts WHERE id=?',(closure['id'],))
        denied = action(client,owner,run,'cannot-test-unverified-development','execute')
        assert denied.status_code==409 and '原开发证据' in denied.text
        with service.store.connect() as db:
            assert not db.execute("SELECT 1 FROM stage_workflow_operations "
                                  "WHERE operation_id='cannot-test-unverified-development'").fetchone()
        blocked = ok(client.get(ROOT+'/runs/'+run['id'],params=owner))
        assert blocked['revision']==run['revision']
        assert 'DS-1' in blocked['stages'][6]['input_scope_issue']['message']
        with workspace.ledger(service.data_dir) as db:
            db.execute('INSERT INTO receipts VALUES (?,?,?,?)',tuple(original))
    expected = {'requirements':'covered','alternatives':'covered','design':'covered',
                'development':'covered','cases':'covered','testing':'missing'}
    assert overview(run,{**owner,'conversation_id':old_dev['stage_session_id']})=={'OR-1':expected,'OR-2':expected}
    design_stage = run['stages'][4]
    design_record = ok(client.get(ROOT+'/runs/'+run['id']+'/stages/design/coverage-record',params={
        **owner,'conversation_id':design_stage['stage_session_id'],'row_id':'DS-1',
        'operation_id':design_stage['operation_id']}))
    assert any(item['stage_session_id']==old_cases['stage_session_id'] for item in design_record['inputs'])
    def implementation(current):
        params = {**owner,'conversation_id':current['stages'][1]['stage_session_id'],
                  'selector':'or','row_id':'OR-1'}
        result = ok(client.get(ROOT+'/runs/'+current['id']+'/stages/requirements/coverage',params=params))
        return result['requirements'][0]['implementation']
    traced = implementation(run)
    leaf, = traced['alternatives']
    design, = traced['design']
    dev, = traced['development']
    assert design['basis_ids']==[leaf['row_id']] and dev['basis_ids']==[design['row_id']]
    assert dev['status']=='registered' and dev['stage_session_id']==old_dev['stage_session_id']
    detail_ref = ROOT+'/runs/'+run['id']+'/stages/development/coverage-record'
    detail_params = {**owner,'conversation_id':dev['stage_session_id'],
                     'row_id':dev['row_id'],'operation_id':dev['operation_id']}
    assert ok(client.get(detail_ref,params=detail_params))['inputs'][0]['stage_session_id']==design['stage_session_id']
    if firmware_fault=='development-archive':
        run = ok(action(client,owner,run,'test-with-late-development-loss','execute'))
        stage = run['stages'][6]
        assert stage['status']=='failed' and stage['artifact'] is None
        assert 'DS-1' in stage['error'] and '原开发证据' in stage['error']
        assert not stage['log'][-1].get('artifact_written')
        attempted = ok(client.get(ROOT+'/runs/'+run['id']+'/stages/testing/attempts',
                                  params={**owner,'operation_id':'test-with-late-development-loss'}))
        assert attempted['status']=='failed' and attempted['verified_evidence'][0]['kind']=='check'
        assert not stage['verified_evidence']
        assert action(client,owner,run,'reject-late-test','approve').status_code==409
        with workspace.ledger(service.data_dir) as db:
            db.execute('INSERT INTO receipts VALUES (?,?,?,?)',tuple(original))
    def manual_action(current, op, status, observation, bench=None, attachments=None):
        child={**owner,'conversation_id':current['stages'][6]['stage_session_id']}
        return action(client,child,current,op,'record_manual_check',{
            'case_id':'TC-1','action_id':manual['id'],'status':status,
            'environment':'受控验收台，版本由本工作流冻结','observation':observation,
            **({'bench':bench} if bench is not None else {}),
            **({'attachments':attachments} if attachments is not None else {})})
    def manual_download(current, receipt, ident, conversation=None):
        return client.get(ROOT+'/runs/'+current['id']+'/stages/testing/manual-files/'+receipt['id']+'/'+ident,
                          params={**owner,'conversation_id':conversation or receipt['stage_session_id']})
    def rework_evidence(current, node_id, session, **query):
        return client.get(ROOT+'/runs/'+current['id']+'/stages/'+node_id+'/rework-evidence',
                          params={**owner,'conversation_id':session,**query})
    def attachment(ident, name, content):
        return {'id':ident,'name':name,'content_base64':b64encode(content).decode('ascii')}
    def bench_files(current, conversation=None, **query):
        scope={**owner,'conversation_id':conversation or current['stages'][6]['stage_session_id']}
        return client.get(ROOT+'/runs/'+current['id']+'/stages/testing/bench-firmware',params={**scope,**query})
    retake_query={'case_id':'TC-1','action_id':manual['id']}
    if with_observation:
        starting = run
        assert manual_action(starting,'missing-observation','passed',' ').status_code==422
        assert bench_files(starting,owner['conversation_id']).status_code==404
        assert bench_files(starting,case_id='TC-1').status_code==422
        assert 'previous_bench' not in ok(bench_files(starting,**retake_query))
        initial_firmware = next(row for row in ok(bench_files(run))['files'] if row['path']=='status.txt')
        assert initial_firmware['approval_sha256']==old_dev['approval_sha256']
        assert initial_firmware['stage_session_id']==old_dev['stage_session_id']
        bench={'host':'工装软件 v2','fixture':'IO 适配器 CH-A','devices':[
            {'label':'主控 Rev.A','identity':'DUT-001','link':'COM7 / 115200',
             'firmware_label':'现场 v0.1', 'firmware_id':initial_firmware['id']},
            {'label':'采集板 Rev.B','identity':'DUT-002'}]}
        assert manual_action(starting,'forged-firmware','failed','指示灯未亮',
            {'devices':[{'label':'主控 Rev.A','firmware_id':'outside_approval'}]}).status_code==422
        old_serial=b'COM7: no handshake\r\n\x00'
        original_files=[attachment('1'*32,'串口.log',old_serial),attachment('2'*32,'scope.csv',b't,v\n0,0\n')]
        for bad_files in ([original_files[0],attachment('3'*32,'../scope.csv',b'x')],
                          [original_files[0],attachment('4'*32,'large.log',bytes(1024**2))],
                          [original_files[0],original_files[0]]):
            assert manual_action(starting,'bad-attachments','failed','指示灯未亮',attachments=bad_files).status_code==422
        with client.app.state.store.connect() as db:
            assert db.execute('SELECT count(*) FROM stage_workflow_manual_files').fetchone()[0]==0
        run = ok(manual_action(starting,'original-manual','failed','上电后指示灯未亮',bench,original_files))
        assert ok(manual_action(starting,'original-manual','failed','上电后指示灯未亮',bench,original_files))==run
        changed=[attachment('1'*32,'串口.log',b'different bytes'),original_files[1]]
        assert manual_action(starting,'original-manual','failed','上电后指示灯未亮',bench,changed).status_code==409
        assert len(run['stages'][6]['verified_evidence'])==1
        first_manual=run['stages'][6]['verified_evidence'][0]
        assert first_manual['attachments'][0]=={'id':'1'*32,'name':'串口.log','bytes':len(old_serial),
                                                 'sha256':hashlib.sha256(old_serial).hexdigest()}
        downloaded=manual_download(run,first_manual,'1'*32)
        assert downloaded.status_code==200 and downloaded.content==old_serial
        assert '%E4%B8%B2%E5%8F%A3.log' in downloaded.headers['content-disposition']
        assert downloaded.headers['x-content-type-options']=='nosniff'
        assert manual_download(run,first_manual,'1'*32,owner['conversation_id']).status_code==404
        assert run['stages'][6]['verified_evidence'][0]['input_versions']['development']['approval_sha256']==old_dev['approval_sha256']
        first_bench=run['stages'][6]['verified_evidence'][0]['bench']
        assert first_bench['devices'][0]['firmware']==initial_firmware and first_bench['devices'][1]['identity']=='DUT-002'
        assert run['stages'][6]['artifact']['items'][0]['status']=='failed'
    run = ok(action(client,owner,run,'failed-case','execute'))
    old_test = deepcopy(run['stages'][6])
    assert old_test['artifact']['items'][0]['status']=='failed'
    assert overview(run)['OR-1']=={**expected,'testing':'failed'}
    test_session=old_test['stage_session_id']
    before_rework=ok(rework_evidence(run,'testing',test_session,revision=run['revision']))
    assert before_rework['stage_session_id']==test_session and before_rework['next_offset'] is None
    automatic=[row for row in before_rework['records'] if row['kind']=='check']
    assert len(automatic)==1 and automatic[0]['exit_code']==1 and automatic[0]['path']=='status.txt'
    assert rework_evidence(run,'testing',test_session,revision=run['revision']-1).status_code==409
    assert rework_evidence(run,'testing',owner['conversation_id'],revision=run['revision']).status_code==404
    if with_observation:
        selected,=[row for row in before_rework['records'] if row['kind']=='manual_check']
        assert selected['id']==first_manual['id'] and selected['attachments']==first_manual['attachments']
        assert selected['bench']==first_bench
    assert action(client,owner,run,'denied','approve').status_code==409
    evidence = ok(client.get(ROOT+'/runs/'+run['id']+'/stages/testing/attempts',params={**owner,'operation_id':'failed-case'}))
    assert evidence['verified_evidence'][0]['exit_code']==1
    run = ok(action(client,owner,run,'back','rework',{'target_node_id':'development','reason':'Correct file','case_ids':['TC-1']}))
    development_session=run['stages'][5]['stage_session_id']
    after_rework=ok(rework_evidence(run,'development',development_session))
    assert {row['id']:row for row in after_rework['records']}=={row['id']:row for row in before_rework['records']}
    assert after_rework['stage_session_id']==test_session
    assert rework_evidence(run,'development',old_dev['stage_session_id']).status_code==404
    assert run['stages'][3]==old_cases and run['active_node_id']=='development'
    assert run['stages'][5]['stage_session_id']!=old_dev['stage_session_id']
    assert implementation(run)=={**traced,'development':[]}
    assert overview(run)['OR-1']=={**expected,'development':'stale','testing':'stale'}
    assert ok(client.get(detail_ref,params=detail_params))['historical']
    old = ok(client.get(ROOT,params={**owner,'conversation_id':old_test['stage_session_id']}))
    assert old['historical_stage']==old_test and old['historical_node_id']=='testing'
    for kind in ['development','testing','delivery']:
        assert run['active_node_id']==kind
        payload = {}
        if kind=='development' and not with_observation:
            source = next(item for item in old_dev['verified_evidence'] if item.get('server')=='meter')
            stage = run['stages'][5]
            assert stage['connector_retry']['evidence'][0]['id']==source['id']
            assert stage['connector_retry']['evidence'][0]['previous']
            assert all(record['id']!=source['id'] for record in stage['verified_evidence'])
            assert action(client,owner,run,'unchecked-rework','execute').status_code==409
            payload['connector_retry_ack'] = {'operation_id':None,'evidence_ids':[source['id']]}
        if kind=='testing' and not with_observation:
            config = run['stages'][6]['config']['capabilities']
            run = ok(action(client,owner,run,'allow-diagnostic-write','configure',{'capabilities':{
                **config,'tools':[*config['tools'],'workspace_write']}}))
            change_test_input = True
        if kind=='delivery' and not with_observation:
            config = run['stages'][7]['config']['capabilities']
            run = ok(action(client,owner,run,'allow-delivery-write','configure',{'capabilities':{
                **config,'tools':[*config['tools'],'workspace_write']}}))
            run = ok(action(client,owner,run,'package-changed-member','execute'))
            response = action(client,owner,run,'reject-substitution','approve')
            assert response.status_code==409,response.text
            assert 'substituted.zip!/status.txt' in response.text
            assert run['stages'][7]['approval_issues']
        run = ok(action(client,owner,run,'fix-'+kind,'execute',payload))
        stage = next(s for s in run['stages'] if s['node_id']==kind)
        if kind=='testing':
            assert stage['stage_session_id']!=old_test['stage_session_id']
            assert stage['verified_evidence'][0]['exit_code']==0
            if not with_observation:
                response = action(client,owner,run,'stale-file-denied','approve')
                assert response.status_code==409,response.text
                assert '复测' in response.text
                assert stage['artifact']['items'][0]['status']=='passed'
                assert 'TC-1' in stage['test_input_issues']
                req = run['stages'][1]
                path = ROOT+'/runs/'+run['id']+'/stages/requirements/coverage'
                trace_scope = {**owner,'conversation_id':req['stage_session_id'],'selector':'or',
                               'row_id':req['artifact']['items'][0]['id']}
                coverage = ok(client.get(path,params=trace_scope))
                result, = coverage['requirements'][0]['cases'][0]['results']
                assert result['status']=='unverified'
                assert overview(run)['OR-1']['testing']=='unverified'
                evidence = ok(client.get(ROOT+'/runs/'+run['id']+'/stages/testing/attempts',
                                         params={**owner,'operation_id':'fix-testing'}))
                assert evidence['artifact']['items'][0]['status']=='passed'
                assert evidence['verified_evidence'][0]==stage['verified_evidence'][0]
                change_test_input = False
                run = ok(action(client,owner,run,'retest-current-file','execute'))
                stage = run['stages'][6]
                assert 'test_input_issues' not in stage
                coverage = ok(client.get(path,params=trace_scope))
                result, = coverage['requirements'][0]['cases'][0]['results']
                assert result['status']=='passed'
                assert overview(run)['OR-1']['testing']=='review'
            if with_observation:
                assert not any(r['kind']=='manual_check' for r in stage['verified_evidence'])
                assert stage['artifact']['items'][0]['status']=='not_run'
                assert action(client,owner,run,'requires-new-manual','approve').status_code==409
                assert bench_files(run,old_test['stage_session_id']).status_code==404
                assert manual_action(run,'stale-firmware','passed','上电后指示灯亮绿',bench).status_code==422
                bench_context=ok(bench_files(run,**retake_query))
                donor=bench_context['previous_bench']
                assert donor=={'status':'failed','at':old_test['verified_evidence'][0]['at'],'setup':{
                    'host':'工装软件 v2','fixture':'IO 适配器 CH-A','devices':[
                        {'label':'主控 Rev.A','identity':'DUT-001','link':'COM7 / 115200'},
                        {'label':'采集板 Rev.B','identity':'DUT-002'}]}}
                assert 'previous_bench' not in ok(bench_files(run,case_id='TC-1',action_id='different-action'))
                origin=old_test['stage_session_id']
                new_project=ok(client.post('/api/projects',json={'name':'复测来源权限验证'}))['id']
                def move_previous(target,op):
                    header=client.app.state.conversation_threads.metadata_header(origin)
                    return ok(client.post('/api/conversations/'+origin+'/organization',json={
                        'operation_id':op,'source':header['source'],'expected_revision':header['organization']['revision'],
                        'action':'move','target_project_id':target}))
                move_previous(new_project,'move-bench-origin')
                assert ok(bench_files(run,**retake_query))=={'files':bench_context['files']}
                assert manual_download(run,first_manual,'1'*32).status_code==404
                assert rework_evidence(run,'development',development_session).status_code==404
                move_previous(owner['project_id'],'restore-bench-origin')
                assert ok(bench_files(run,**retake_query))==bench_context
                assert manual_download(run,first_manual,'1'*32).content==old_serial
                assert ok(rework_evidence(run,'development',development_session))==after_rework
                legacy=deepcopy(run)
                next(entry for entry in reversed(legacy['stages'][6]['log']) if entry['event']=='rework').pop('case_ids')
                with service.store.connect() as db:
                    assert service._previous_test_bench(db,legacy,legacy['stages'][6],legacy['definition']['nodes'][6],
                                                       'TC-1',manual['id'])==donor
                new_firmware = next(row for row in bench_context['files'] if row['path']=='status.txt')
                assert new_firmware['path']==initial_firmware['path'] and new_firmware['sha256']!=initial_firmware['sha256']
                if firmware_fault=='inherited-firmware':
                    new_firmware = next(row for row in bench_context['files'] if row['path']=='controller.bin')
                    inherited = next(row for row in old_dev['verified_evidence'] if row.get('path')=='controller.bin')
                    assert new_firmware['id']==inherited['id'] and new_firmware['stage_session_id']!=old_dev['stage_session_id']
                bench=deepcopy(donor['setup'])
                bench['devices'][0].update(firmware_id=new_firmware['id'],firmware_label='现场 v0.2')
                new_serial=b'COM7: handshake OK\r\n'
                if firmware_fault=='missing-at-observe':
                    with workspace.ledger(service.data_dir) as db:
                        content = db.execute('SELECT * FROM blobs WHERE sha=?',(new_firmware['sha256'],)).fetchone()
                        db.execute('DELETE FROM blobs WHERE sha=?',(new_firmware['sha256'],))
                    denied = manual_action(run,'missing-firmware-at-save','passed','上电后指示灯亮绿',bench)
                    assert denied.status_code==409 and '原开发证据' in denied.text
                    with service.store.connect() as db:
                        assert not db.execute("SELECT 1 FROM stage_workflow_operations WHERE operation_id="
                                              "'missing-firmware-at-save'").fetchone()
                    with workspace.ledger(service.data_dir) as db:
                        db.execute('INSERT INTO blobs VALUES (?,?)',tuple(content))
                run = ok(manual_action(run,'fixed-manual','passed','上电后指示灯亮绿',bench,
                                       [attachment('3'*32,'串口.log',new_serial),original_files[1]]))
                stage = run['stages'][6]
                assert stage['artifact']['items'][0]['status']=='passed'
                assert stage['verified_evidence'][-1]['stage_session_id']==stage['stage_session_id']
                assert stage['verified_evidence'][-1]['input_versions']['development']['approval_sha256']!=old_dev['approval_sha256']
                assert stage['verified_evidence'][-1]['bench']['devices'][0]['firmware']==new_firmware
                assert old_test['verified_evidence'][0]['bench']==first_bench
                second_manual=stage['verified_evidence'][-1]
                if firmware_fault=='wrong-at-approve':
                    with service.store.connect() as db:
                        original = service._run(db,owner['project_id'],owner['conversation_id'],run['id'])
                        altered = deepcopy(original)
                        testing = altered['stages'][6]
                        observation = testing['verified_evidence'][-1]
                        observation['bench']['devices'][0]['firmware'] = initial_firmware
                        saved_event = next(e for e in testing['log'] if e['event']=='manual_check_recorded'
                                           and e['operation_id']=='fixed-manual')
                        saved_event['receipt_sha256'] = digest(observation)
                        db.execute('UPDATE stage_workflow_runs SET body=?,sha256=? WHERE id=?',
                                   (canonical(altered),digest(altered),run['id']))
                    rejected = action(client,owner,run,'reject-firmware-from-old-development','approve')
                    assert rejected.status_code==409 and '固件' in rejected.text
                    with service.store.connect() as db:
                        db.execute('UPDATE stage_workflow_runs SET body=?,sha256=? WHERE id=?',
                                   (canonical(original),digest(original),run['id']))
                assert manual_download(run,second_manual,'3'*32).content==new_serial
                assert manual_download(run,first_manual,'1'*32,stage['stage_session_id']).status_code==404
                assert ok(rework_evidence(run,'development',development_session))==after_rework
                with client.app.state.store.connect() as db:
                    assert db.execute('SELECT count(*) FROM stage_workflow_manual_files').fetchone()[0]==3
        assert not stage['approval_issues']
        run = ok(action(client,owner,run,'confirm-'+kind,'approve'))
    assert run['status']=='completed'
    assert overview(run)=={'OR-1':{**expected,'testing':'covered'},'OR-2':{**expected,'testing':'covered'}}
    file = next(r for r in reversed(run['stages'][5]['verified_evidence']) if r.get('path')=='status.txt')
    response = client.get(ROOT+'/runs/'+run['id']+'/files/'+file['id'],params=owner)
    assert response.status_code==200 and response.content==b'fixed'
    from io import BytesIO
    from zipfile import ZipFile
    zip_receipt = next(r for r in run['stages'][7]['verified_evidence'] if r['path']=='delivery.zip')
    download = client.get(ROOT+'/runs/'+run['id']+'/files/'+zip_receipt['id'],params=owner)
    assert download.status_code==200
    with ZipFile(BytesIO(download.content)) as archive:
        assert archive.namelist()==['status.txt'] and archive.read('status.txt')==b'fixed'
    with client.app.state.store.connect() as db:
        import json
        approved_delivery=json.loads(db.execute('SELECT body FROM stage_workflow_approvals WHERE run_id=? '
            'AND node_id=?',(run['id'],'delivery')).fetchone()[0])
        assert {r['path'] for r in approved_delivery['verified_evidence']}=={'delivery.zip','docs/校验数据.bin'}
    old_file = next(r for r in old_dev['verified_evidence'] if r['kind']=='file')
    old_response = client.get(ROOT+'/runs/'+run['id']+'/files/'+old_file['id'],params=owner)
    assert old_response.status_code == 200 and old_response.content == b'wrong'
    assert client.get(ROOT+'/runs/'+run['id']+'/files/unknown',params=owner).status_code==404
    other = scope(client,'Other')
    assert client.get(ROOT+'/runs/'+run['id']+'/files/'+file['id'],params=other).status_code==404
    delivery = run['stages'][7]
    endpoint = ROOT+'/runs/'+run['id']+'/stages/delivery'
    receipt_url = endpoint+'/delivery-receipt'
    delivery_query = {**owner,'conversation_id':delivery['stage_session_id'],
                      'approval_sha256':delivery['approval_sha256']}
    response = client.get(receipt_url,params=delivery_query)
    receipt = ok(response)
    assert receipt['delivery_approval_sha256']==delivery['approval_sha256']
    assert receipt['definition']=={'id':'default','revision':run['definition']['revision']}
    assert receipt['files']==[{'item_id':delivery['artifact']['items'][0]['id'],'path':'delivery.zip',
        'sha256':hashlib.sha256(download.content).hexdigest(),'bytes':len(download.content),
        'members':[{'path':'status.txt','sha256':file['sha256'],'bytes':5}]},
        {'item_id':'PKG-2','path':'docs/校验数据.bin','sha256':hashlib.sha256(supplement).hexdigest(),'bytes':len(supplement)}]
    bundle_url=endpoint+'/delivery-bundle'
    handoff=client.get(bundle_url,params=delivery_query)
    assert handoff.status_code==200,handoff.text
    assert handoff.headers['x-cirven-delivery-approval']==delivery['approval_sha256']
    receipt_sha256=hashlib.sha256(response.content).hexdigest()
    assert handoff.headers['x-cirven-delivery-receipt']==receipt_sha256
    assert handoff.headers['cache-control']=='no-store' and int(handoff.headers['content-length'])==len(handoff.content)
    with ZipFile(BytesIO(handoff.content)) as archive:
        assert archive.namelist()==['files/delivery.zip','files/docs/校验数据.bin','receipt.json']
        assert archive.read('receipt.json')==response.content
        assert archive.read('files/delivery.zip')==download.content
        assert archive.read('files/docs/校验数据.bin')==supplement
        assert archive.testzip() is None
    assert client.get(bundle_url,params={**delivery_query,**other}).status_code==404
    assert client.get(bundle_url,params={**delivery_query,'approval_sha256':'0'*64}).status_code==404
    ref_url=endpoint+'/delivery-bundle-reference'
    reference=ok(client.get(ref_url,params=delivery_query))
    block=1024**2
    assert reference=={'run_id':run['id'],'approval_sha256':delivery['approval_sha256'],
        'receipt_sha256':receipt_sha256,'archive_sha256':hashlib.sha256(handoff.content).hexdigest(),
        'bytes':len(handoff.content),'chunk_bytes':block,
        'sha256_chunks':[hashlib.sha256(handoff.content[offset:offset+block]).hexdigest()
                         for offset in range(0,len(handoff.content),block)]}
    windows_layout = BytesIO()
    with ZipFile(BytesIO(handoff.content)) as canonical_bundle, ZipFile(windows_layout, 'w') as legacy_bundle:
        for member in canonical_bundle.infolist():
            member_bytes = canonical_bundle.read(member)
            if member.external_attr >> 16 != 0o100755:
                member.create_system = 0
            legacy_bundle.writestr(member, member_bytes)
    legacy = ok(client.get(ref_url, params={**delivery_query, 'layout': 'legacy-windows'}))
    assert legacy['archive_sha256'] == hashlib.sha256(windows_layout.getvalue()).hexdigest()
    assert legacy['archive_sha256'] != reference['archive_sha256']
    assert legacy['receipt_sha256'] == reference['receipt_sha256']
    if with_observation:
        assert len(reference['sha256_chunks']) > 1
    assert client.get(ref_url,params={**delivery_query,**other}).status_code==404
    assert client.get(ref_url,params={**delivery_query,'approval_sha256':'0'*64}).status_code==404
    file_query = {**delivery_query,'item_id':receipt['files'][0]['item_id']}
    assert client.get(endpoint+'/delivery-file',params=file_query).content==download.content
    versions = {v['node_id']:v for v in receipt['approvals']}
    assert len(versions)==8 and versions['delivery']['input_binding']=='pinned'
    assert versions['delivery']['input_approvals']==[versions[k]['approval_sha256']
        for k in run['definition']['nodes'][7]['inputs']]
    assert versions['testing']['input_approvals']==[versions[k]['approval_sha256']
        for k in run['definition']['nodes'][6]['inputs']]
    assert versions['development']['stage_session_id']!=old_dev['stage_session_id']
    assert versions['testing']['stage_session_id']!=old_test['stage_session_id']
    assert {r['case_id'] for r in receipt['test_results']}=={'TC-1'}
    assert {check['source'] for result in receipt['test_results'] for check in result['checks']}==(
        {'automated_check','manual_observation'} if with_observation else {'automated_check'})
    assert '上电后指示灯亮绿'.encode() not in response.content
    assert b'"environment"' not in response.content and b'"observation"' not in response.content
    assert client.get(receipt_url,params=delivery_query).content==response.content
    assert client.get(receipt_url,params={**delivery_query,'approval_sha256':'0'*64}).status_code==404
    assert client.get(receipt_url,params={**delivery_query,**other}).status_code==404
    assert client.get(receipt_url,params={**delivery_query,'conversation_id':run['stages'][6]['stage_session_id']}).status_code==404
    if firmware_fault=='archive-evidence':
        for fault in ('changed-bytes','missing-receipt','wrong-origin'):
            with workspace.ledger(service.data_dir) as db:
                content = db.execute('SELECT * FROM blobs WHERE sha=?',(file['sha256'],)).fetchone()
                original_file = db.execute('SELECT * FROM receipts WHERE id=?',(file['id'],)).fetchone()
                if fault=='changed-bytes':
                    db.execute('UPDATE blobs SET content=? WHERE sha=?',(b'other',file['sha256']))
                elif fault=='missing-receipt':
                    db.execute('DELETE FROM receipts WHERE id=?',(file['id'],))
                else:
                    db.execute('UPDATE receipts SET scope=? WHERE id=?',('different-origin',file['id']))
            for url in (receipt_url,bundle_url,ref_url):
                denied = client.get(url,params=delivery_query)
                assert denied.status_code==409 and '原开发证据' in denied.text
            checked = ok(client.get(ROOT+'/runs/'+run['id'],params=owner))
            assert checked['status']=='needs_recheck' and checked['revision']==run['revision']
            assert [issue['node_id'] for issue in checked['approval_recheck']]==['development','testing','delivery']
            assert manual_download(run,second_manual,'3'*32).content==new_serial
            assert client.get(endpoint+'/delivery-file',params=file_query).content==download.content
            with workspace.ledger(service.data_dir) as db:
                if fault=='changed-bytes':
                    db.execute('UPDATE blobs SET content=? WHERE sha=?',(content['content'],file['sha256']))
                else:
                    db.execute('INSERT OR REPLACE INTO receipts VALUES (?,?,?,?)',tuple(original_file))
            assert client.get(bundle_url,params=delivery_query).content==handoff.content
            assert ok(client.get(ROOT+'/runs/'+run['id'],params=owner))['status']=='completed'
    if firmware_fault in ('development-archive','inherited-firmware'):
        development = run['stages'][5]
        target = (inherited if firmware_fault=='inherited-firmware' else
                  next(r for r in reversed(development['verified_evidence']) if r['kind']=='design_item'))
        with workspace.ledger(service.data_dir) as db:
            original = db.execute('SELECT id,scope,op,record FROM receipts WHERE id=?',(target['id'],)).fetchone()
        with service.store.connect() as db:
            attempt = db.execute('SELECT * FROM stage_workflow_attempts WHERE run_id=? AND node_id=? AND operation_id=?',
                                 (run['id'],'development',original['op'])).fetchone()
            db.execute('DELETE FROM stage_workflow_attempts WHERE run_id=? AND node_id=? AND operation_id=?',
                       (run['id'],'development',original['op']))
        for url in (receipt_url,bundle_url,ref_url):
            denied = client.get(url,params=delivery_query)
            issue = '原执行结果' if firmware_fault=='development-archive' else '原开发证据'
            assert denied.status_code==409 and issue in denied.text
        checked = ok(client.get(ROOT+'/runs/'+run['id'],params=owner))
        assert checked['status']=='needs_recheck' and checked['revision']==run['revision']
        assert [issue['node_id'] for issue in checked['approval_recheck']]==['development','testing','delivery']
        entries = overview(checked)
        assert all(row['development']=='unverified' and row['testing']=='unverified' for row in entries.values())
        assert {row['status'] for row in implementation(checked)['development']}=={'unverified'}
        assert client.get(endpoint+'/delivery-file',params=file_query).content==download.content
        with service.store.connect() as db:
            db.execute('INSERT INTO stage_workflow_attempts VALUES (?,?,?,?,?)',tuple(attempt))
        assert client.get(bundle_url,params=delivery_query).content==handoff.content
        assert ok(client.get(ROOT+'/runs/'+run['id'],params=owner))['status']=='completed'
        assert all(row['development']=='covered' for row in overview(run).values())
    assert client.get(endpoint+'/delivery-file',params={**file_query,'item_id':'missing'}).status_code==404
    assert ok(client.get(ROOT+'/runs/'+run['id'],params=owner))==run

    requirements = {**owner,'conversation_id':run['stages'][1]['stage_session_id']}
    amended = ok(action(client,requirements,run,'amend-after-delivery','revise',{'text':'添加下一版本字段'},
                        node_id='requirements'))
    assert amended['active_node_id']=='requirements' and amended['stages'][7]['status']=='pending'
    assert client.get(receipt_url,params=delivery_query).content==response.content
    assert client.get(endpoint+'/delivery-file',params=file_query).content==download.content
    assert client.get(bundle_url,params=delivery_query).content==handoff.content
    assert ok(client.get(ref_url,params=delivery_query))==reference
    if firmware_fault=='development-archive':
        with workspace.ledger(service.data_dir) as db:
            db.execute('DELETE FROM receipts WHERE id=?',(target['id'],))
        for url in (receipt_url,bundle_url,ref_url):
            denied = client.get(url,params=delivery_query)
            assert denied.status_code==409 and '原开发证据' in denied.text
        with workspace.ledger(service.data_dir) as db:
            db.execute('INSERT INTO receipts VALUES (?,?,?,?)',tuple(original))
        assert client.get(bundle_url,params=delivery_query).content==handoff.content
    with workspace.ledger(client.app.state.settings.data_dir) as db:
        db.execute('UPDATE blobs SET content=? WHERE sha=?',(b'damaged supplement',hashlib.sha256(supplement).hexdigest()))
    blocked=client.get(bundle_url,params=delivery_query)
    assert blocked.status_code==409 and 'content-disposition' not in blocked.headers
    assert client.get(ref_url,params=delivery_query).status_code==409
    with workspace.ledger(client.app.state.settings.data_dir) as db:
        db.execute('UPDATE blobs SET content=? WHERE sha=?',(b'damaged copy',zip_receipt['sha256']))
    assert client.get(receipt_url,params=delivery_query).status_code==409
    assert client.get(endpoint+'/delivery-file',params=file_query).status_code==404



def test_file_download_uses_original_writer_scope_after_organization_changes(client):
    from packages.dynamic_workflow.stage_workspace import file_write, operation_receipts

    owner = scope(client)
    outside = scope(client, 'Other project')
    tester = client.app.state.stage_workflows
    define(client, owner, [node('writer'), node('reader', ['writer'])])
    run = start(client, owner)
    origin = run['stages'][0]['stage_session_id']
    expected_sha = ''

    def write_version(ctx):
        nonlocal expected_sha
        record = file_write(ctx, 'src/report.txt', ctx['operation_id'], expected_sha)
        expected_sha = record['sha256']
        return {'artifact':sample('version'), 'verified_evidence':operation_receipts(ctx)}

    tester.executor = write_version
    previous = ok(action(client, owner, run, 'original-file', 'execute'))
    latest = ok(action(client, owner, previous, 'revised-file', 'execute'))
    approved = ok(action(client, owner, latest, 'approved-files', 'approve'))
    observer = {**owner, 'conversation_id':approved['stages'][1]['stage_session_id']}
    old, new = approved['stages'][0]['verified_evidence']
    assert old['path'] == new['path'] and old['sha256'] != new['sha256']
    path = ROOT+'/runs/'+run['id']+'/files/'
    writer = {**owner, 'conversation_id':origin}

    def read(record, reference):
        return client.get(path+record['id'], params=reference)

    def organize(verb, operation, **fields):
        header = client.app.state.conversation_threads.metadata_header(origin)
        return ok(client.post('/api/conversations/'+origin+'/organization', json={
            'action':verb, 'operation_id':operation, 'source':header['source'],
            'expected_revision':header['organization']['revision'], **fields}))

    for scope_ref in (owner, writer, observer):
        assert read(old, scope_ref).content == b'original-file'
        assert read(new, scope_ref).content == b'revised-file'
    organize('archive', 'archive-file-writer')
    assert read(old, observer).content == b'original-file'
    organize('restore', 'restore-file-writer')
    organize('move', 'move-file-writer', target_project_id=outside['project_id'])
    for scope_ref in (owner, writer, observer, {**outside,'conversation_id':origin}):
        for record in (old, new):
            response = read(record, scope_ref)
            assert response.status_code == 404 and 'content-disposition' not in response.headers
    organize('move', 'return-file-writer', target_project_id=owner['project_id'])
    returned = read(old, observer)
    assert returned.content == b'original-file' and returned.headers['cache-control'] == 'no-store'
    organize('delete', 'delete-file-writer', delete_scope='CONVERSATION_ONLY_KEEP_EXECUTION_AND_FILES')
    assert all(read(record, scope_ref).status_code == 404
               for record in (old, new) for scope_ref in (owner, observer))
    projected = ok(client.get(ROOT+'/runs/'+run['id'],params=owner))
    assert projected['stages'][1].pop('input_scope_issue')['source_name']=='审核 writer'
    assert projected == approved
    with tester.store.connect() as db:
        assert tester._run(db,owner['project_id'],owner['conversation_id'],run['id']) == approved

def test_stale_design_and_unresolved_distinct_test_cannot_pass():
    one={'id':'f1','kind':'file','path':'data.txt','sha256':'a'*64}
    two={**one,'id':'f2','sha256':'b'*64}
    close={'id':'done1','kind':'design_item','design_id':'D1','file_refs':['f1']}
    artifact={'items':[{'id':'A','design_ids':['D1'],'evidence_refs':['done1']}]}
    assert not StageRuns._evidence_issues('development',artifact,[one,close])
    assert StageRuns._evidence_issues('development',artifact,[one,close,two])
    assert StageRuns._evidence_issues('development',artifact,[one])
    test={'items':[{'id':'T','case_id':'C1','evidence_refs':['ok']}]}
    bad={'id':'bad','kind':'check','case_id':'C1','method':'mcp_response','pointer':'/power','status':'failed','exit_code':1}
    passed={**bad,'pointer':'/clock','id':'ok','exit_code':0,'status':'passed'}
    assert StageRuns._evidence_issues('testing',test,[bad,passed])
    fixed={**bad,'id':'fixed','status':'passed','exit_code':0}
    test['items'][0]['evidence_refs'].append('fixed')
    assert not StageRuns._evidence_issues('testing',test,[bad,passed,fixed])


@pytest.mark.parametrize('lost_basis',[False,True],ids=['intact','missing-approval'])
def test_interrupted_dispatch_requires_explicit_recovery(client, monkeypatch, lost_basis):
    from packages.dynamic_workflow.stage_workspace import file_write

    owner=scope(client)
    define(client,owner,[node('A'),node('B',['A'])] if lost_basis else [node('A')])
    run=start(client,owner)
    store=client.app.state.stage_workflows
    if lost_basis:
        store.executor = lambda _: {'artifact':sample('审核依据')}
        run = ok(action(client,owner,run,'publish-basis','execute'))
        run = ok(action(client,owner,run,'approve-basis','approve'))
    target = run['active_node_id']
    class Interruption(BaseException):
        pass
    def interrupted(context):
        file_write(context,'src/recovery.txt','already saved','')
        raise Interruption()
    store.executor=interrupted
    args=(owner['project_id'],owner['conversation_id'],run['id'],'pending',run['revision'],target,'execute',{})
    with pytest.raises(Interruption):
        store.action(*args)
    reopened=StageRuns(store.store,store.data_dir,store.create_child,interrupted)
    pending=reopened.action(*args)
    assert pending['stages'][-1]['status']=='running'
    child = {**owner,'conversation_id':pending['stages'][-1]['stage_session_id']}
    url = ROOT+'/runs/'+run['id']
    assert ok(client.get(url,params=child))['stages'][-1]['execution_state']=='running'
    monkeypatch.setattr('packages.dynamic_workflow.stage_runs._alive',lambda owner: False)
    detected = ok(client.get(url,params=child))
    assert detected['revision']==pending['revision']
    assert detected['stages'][-1]['execution_state']=='interrupted'
    assert reopened.action(*args)==pending
    if lost_basis:
        with store.store.connect() as db:
            db.execute("DELETE FROM stage_workflow_approvals WHERE run_id=? AND node_id='A'",(run['id'],))
    recovered=reopened.action(*args[:3],'resolve',pending['revision'],target,'recover',{})
    stage = recovered['stages'][-1]
    assert stage['status']=='failed'
    if lost_basis:
        assert not stage['verified_evidence'] and '原审批无法核对' in stage['error']
    else:
        assert len(stage['verified_evidence'])==1
    assert reopened.action(*args)==recovered
    record_path = url+'/stages/'+target+'/execution-record'
    response = ok(client.get(record_path,params={**child,'operation_id':'pending'}))
    assert response['status']=='interrupted_unknown'
    assert response['kernel']=='opencode'
    assert stage['execution_origin']=={
        'operation_id':'pending','at':response['at'],'kernel':'opencode'}
    evidence, = response['evidence']
    assert evidence['kind']=='file' and evidence['path']=='src/recovery.txt'
    download = client.get(url+'/files/'+evidence['id'],params=child)
    assert download.status_code==200 and download.content==b'already saved'
    assert client.get(record_path,params={**owner,'operation_id':'pending'}).status_code==404
    assert client.get(record_path,params={**child,'operation_id':'resolve'}).status_code==404


@pytest.mark.parametrize('scenario',[
    'result','clarification','lost-basis','damaged','wrong-session','wrong-input','stopped','malformed',
])
def test_recovery_publishes_a_saved_stage_result_without_reexecuting_tools(client, monkeypatch, scenario):
    import json
    from packages.domain.tasks import canonical, digest
    from packages.dynamic_workflow.stage_workspace import file_write, operation_receipts

    owner = scope(client)
    define(client,owner,[node('A'),node('B',['A'])])
    run = start(client,owner)
    service = client.app.state.stage_workflows
    service.executor = lambda _: {'artifact':sample('上游审批')}
    run = ok(action(client,owner,run,'run-basis','execute'))
    run = ok(action(client,owner,run,'approve-basis','approve'))
    child = {**owner,'conversation_id':run['stages'][-1]['stage_session_id']}
    run = ok(action(client,child,run,'early-request','supplement',{'text':'保存采样值'}))
    executions = []

    def execute(context):
        executions.append(context['operation_id'])
        assert context['user_input']['stage_follow_ups']==['保存采样值']
        file_write(context,'result.txt','original bytes','')
        evidence = operation_receipts(context)
        if scenario=='clarification':
            return {'questions':['校验时间？'],'verified_evidence':evidence}
        artifact = sample('已完成原结果')
        if scenario=='malformed':
            artifact['items'][0]['title'] = []
        return {'artifact':artifact,'verified_evidence':evidence}

    class PublicationInterrupted(BaseException):
        pass

    save = service._save
    def interrupted_save(db, draft):
        if draft['stages'][-1]['status'] != 'running':
            raise PublicationInterrupted()
        save(db,draft)

    service.executor = execute
    invocation = (owner['project_id'],owner['conversation_id'],run['id'],'original',run['revision'],'B','execute',{})
    with monkeypatch.context() as patch:
        patch.setattr(service,'_save',interrupted_save)
        with pytest.raises(PublicationInterrupted):
            service.action(*invocation)
    path = ROOT+'/runs/'+run['id']
    pending = ok(client.get(path,params=child))
    assert pending['stages'][-1]['status']=='running' and pending['stages'][-1]['artifact'] is None
    assert action(client,child,pending,'too-early','recover').status_code==409
    pending = ok(action(client,child,pending,'late-request','supplement',{'text':'追加报警字段'}))
    if scenario=='stopped':
        pending = ok(action(client,child,pending,'stop-original','stop',{'operation_id':'original'}))
    else:
        with service.store.connect() as db:
            if scenario=='lost-basis':
                db.execute('DELETE FROM stage_workflow_approvals WHERE run_id=? AND node_id=?',(run['id'],'A'))
            elif scenario=='damaged':
                db.execute("UPDATE stage_workflow_pending_results SET sha256='invalid' WHERE operation_id='original'")
            elif scenario in ('wrong-session','wrong-input'):
                body, = db.execute("SELECT body FROM stage_workflow_pending_results WHERE operation_id='original'").fetchone()
                result = json.loads(body)
                if scenario=='wrong-session':
                    result['stage_session_id'] = run['stages'][0]['stage_session_id']
                else:
                    result['context']['input_sha256'] = 'different-input'
                db.execute("UPDATE stage_workflow_pending_results SET body=?,sha256=? WHERE operation_id='original'",
                           (canonical(result),digest(result)))
    monkeypatch.setattr('packages.dynamic_workflow.stage_runs._alive',lambda _:False)
    recovered = ok(action(client,child,pending,'recover-original','recover'))
    stage = recovered['stages'][-1]
    record = ok(client.get(path+'/stages/B/execution-record',params={**child,'operation_id':'original'}))
    assert executions==['original'] and not record['live']
    assert ok(action(client,child,pending,'recover-original','recover'))==recovered
    assert service.action(*invocation)==recovered
    assert recovered['status']=='active'
    invalid_receipt = scenario in ('damaged','wrong-session','wrong-input')
    assert record.get('recovered_result',False) == (not invalid_receipt)
    if not invalid_receipt:
        assert record['started_at'] <= record['result_received_at'] <= record['at']
    if scenario=='result':
        assert stage['status']=='review' and stage['artifact']==sample('已完成原结果')
        assert stage['follow_ups'][0]['processed_by']=='original' and not stage['follow_ups'][1].get('processed_by')
        assert record['status']=='review'
        assert action(client,child,recovered,'premature-approval','approve').status_code==409
    elif scenario=='clarification':
        assert stage['status']=='needs_input' and stage['questions']==['校验时间？'] and stage['artifact'] is None
        assert not any(item.get('processed_by') for item in stage['follow_ups'])
        assert record['status']=='needs_input'
    else:
        assert stage['status']=='failed' and stage['artifact'] is None
        assert stage['execution_origin']=={'operation_id':'original','at':record['at'],'kernel':record['kernel']}
        assert not any(item.get('processed_by') for item in stage['follow_ups'])
        if scenario=='lost-basis':
            assert '原审批无法核对' in stage['error'] and not stage['verified_evidence']
        if invalid_receipt:
            assert record['status']=='interrupted_unknown'
        if scenario=='stopped':
            assert record['status']=='stopped'
        if scenario=='malformed':
            assert '不符合节点合同' in stage['error']
    receipt, = record['evidence']
    result_file = client.get(path+'/files/'+receipt['id'],params=child)
    assert result_file.status_code==200 and result_file.content==b'original bytes'
    with service.store.connect() as db:
        found = db.execute('SELECT 1 FROM stage_workflow_pending_results WHERE operation_id=?',('original',)).fetchone()
    assert bool(found)==invalid_receipt


def test_only_matching_approved_pure_plan_in_this_conversation_can_be_reused(client,tmp_path,monkeypatch):
    from packages.dynamic_workflow import kernel_settings as settings
    from test_engineering_stage_contracts import APPROVED
    from packages.dynamic_workflow.stage_runs import planning_key

    owner=scope(client)
    store=client.app.state.stage_workflows
    binary=tmp_path/'synthetic-kernel.bin'
    binary.write_bytes(b'kernel	version 1')
    monkeypatch.setattr(settings,'bundled',lambda engine: binary)
    route={'endpoint':'http://127.0.0.1:9000','model':'qa','credential_env':'','allow_http':False}
    settings.save_route(store.data_dir,'opencode',0,route)
    calls=[]
    def execute(context):
        calls.append(context)
        return {'artifact':APPROVED['init']}
    store.executor=execute
    form={topic:'Example '+topic for topic in ('background','development_constraints','build_environment','runtime_environment')}
    def begin(owner,op):
        return start(client,owner,'default','start-'+op)
    def send(owner,run,op,values=form):
        return ok(action(client,owner,run,'exec-'+op,'execute',{'user_input':values}))
    first=send(owner,begin(owner,'one'),'one')
    before=send(owner,begin(owner,'two'),'two')
    assert not before['stages'][0]['reused_from'] and len(calls)==2
    approved=ok(action(client,owner,first,'accept-first','approve'))
    third=send(owner,begin(owner,'three'),'three')
    third_stage=third['stages'][0]
    assert len(calls)==2 and third_stage['status']=='review'
    assert third_stage['stage_session_id']!=approved['stages'][0]['stage_session_id']
    assert third_stage['reused_from']['approval_sha256']==approved['stages'][0]['approval_sha256']
    assert third_stage['artifact']==first['stages'][0]['artifact']
    source_path=f"{ROOT}/runs/{third['id']}/stages/init/planning-source"
    source_scope={**owner,'conversation_id':third_stage['stage_session_id'],'operation_id':third_stage['operation_id']}
    source=ok(client.get(source_path,params=source_scope))
    assert source['artifact']==third_stage['artifact'] and not source['historical']
    assert all(source[key]==value for key,value in third_stage['reused_from'].items())
    assert source['approved_at'] and source['stage_kind']=='init'
    assert client.get(source_path,params={**source_scope,'operation_id':'wrong-operation'}).status_code==409
    assert client.get(source_path,params={**source_scope,'conversation_id':owner['conversation_id']}).status_code==404
    assert client.get(source_path,params={**source_scope,'conversation_id':approved['stages'][0]['stage_session_id']}).status_code==404
    changed=send(owner,begin(owner,'changed'),'changed',{**form,'background':'different'})
    assert not changed['stages'][0]['reused_from'] and len(calls)==3
    second_conversation={**owner,'conversation_id':ok(client.post('/api/conversations',json={
        'project_id':owner['project_id'],'operation_id':'other-thread'}))['conversation_ref']['id']}
    other=send(second_conversation,begin(second_conversation,'other'),'other')
    assert not other['stages'][0]['reused_from'] and len(calls)==4
    original_context=calls[0]
    assert planning_key(original_context)
    for change in ({'kind':'testing'},{'kind':'custom'},{'kind':'development'},{'kind':'delivery'},
                   {'capabilities':{'tools':['workspace_read'],'skills':[],'mcp':[]}},
                   {'capabilities':{'tools':[],'skills':[],'mcp':['device']}},
                   {'prior_artifact':APPROVED['init']},{'annotations':[{'id':'ann1'}]}):
        assert planning_key({**original_context,**change}) is None
    # Archiving the source conversation revokes it as a reuse source.
    with store.store.connect() as db:
        db.execute('UPDATE conversation_organization SET archived=1 WHERE conversation_id=?',
                   (approved['stages'][0]['stage_session_id'],))
    archived=send(owner,begin(owner,'archived'),'archived')
    assert not archived['stages'][0]['reused_from'] and len(calls)==5
    with store.store.connect() as db:
        db.execute('UPDATE conversation_organization SET archived=0 WHERE conversation_id=?',
                   (approved['stages'][0]['stage_session_id'],))
    source_child={**owner,'conversation_id':approved['stages'][0]['stage_session_id']}
    revised=ok(action(client,source_child,approved,'revise-source','revise',{'text':'为下一版调整说明'},node_id='init'))
    assert revised['stages'][0]['stage_session_id']!=source_child['conversation_id']
    assert ok(client.get(source_path,params=source_scope))=={**source,'historical':True}

    replay=send(owner,begin(owner,'historical-exact'),'historical-exact')
    replay_stage=replay['stages'][0]
    assert len(calls)==5
    assert replay_stage['status']=='review' and replay_stage['artifact']==source['artifact']
    assert replay_stage['stage_session_id'] not in (source_child['conversation_id'],third_stage['stage_session_id'])
    assert replay_stage['reused_from']==third_stage['reused_from']
    replay_path=f"{ROOT}/runs/{replay['id']}/stages/init/planning-source"
    replay_scope={**owner,'conversation_id':replay_stage['stage_session_id'],'operation_id':replay_stage['operation_id']}
    assert ok(client.get(replay_path,params=replay_scope))=={
        **source,'historical':True,'operation_id':replay_stage['operation_id']}
    assert ok(action(client,owner,replay,'approve-historical-exact','approve'))['stages'][0]['status']=='approved'

    with store.store.connect() as db:
        db.execute('UPDATE conversation_organization SET archived=1 WHERE conversation_id=?',
                   (source_child['conversation_id'],))
    historical_archived=send(owner,begin(owner,'historical-archived'),'historical-archived')
    assert not historical_archived['stages'][0]['reused_from'] and len(calls)==6
    with store.store.connect() as db:
        db.execute('UPDATE conversation_organization SET archived=0 WHERE conversation_id=?',
                   (source_child['conversation_id'],))
    renamed=begin(owner,'update')
    binary.write_bytes(b'kernel version 2')
    assert not send(owner,renamed,'update')['stages'][0]['reused_from'] and len(calls)==7
    settings.save_route(store.data_dir,'opencode',1,{**route,'model':'qa2'})
    assert planning_key(original_context) is None
    binary.write_bytes(b'kernel	version 1')
    assert not send(owner,begin(owner,'route'),'route')['stages'][0]['reused_from']
    other_project=scope(client,'Other project')
    assert client.get(source_path,params={**source_scope,'project_id':other_project['project_id']}).status_code==404
    assert client.get(source_path.replace('/stages/init/','/stages/design/'),params=source_scope).status_code==404


def test_rework_preview_matches_only_the_approved_dependency_branch(client):
    owner = scope(client,'Parallel development')
    define(client,owner,[
        {**node('dev-a'),'kind':'development','name':'Develop reports'},
        {**node('dev-b'),'kind':'development','name':'Independent exporter'},
        node('bridge',['dev-a']),
        {**node('test',['bridge']),'kind':'testing','name':'Report checks'},
    ])
    run=start(client,owner)
    service=client.app.state.stage_workflows
    # Freeze a reviewed fixture with real scoped sessions and a blocked manual
    # check. No model or external tool is needed to exercise the branch move.
    with service.store.connect() as db:
        for index, stage in enumerate(run['stages']):
            service._activate(db,run,index)
            if index < 3:
                stage.update(status='approved',artifact={'summary':'Approved fixture','items':[]},
                             approval_sha256=f'{index+1:064x}')
            else:
                stage.update(status='review',artifact={'summary':'Held','items':[]},
                    verified_evidence=[{'id':f'manual-{number}','case_id':'TC-M','action_id':f'observe-{number}',
                                        'action_sha256':f'{number:064x}','kind':'manual_check','status':'blocked'}
                                       for number in range(1,14)])
        service._save(db,run)
    source={**owner,'conversation_id':run['stages'][3]['stage_session_id']}
    path=f"{ROOT}/runs/{run['id']}/stages/test/rework-preview"
    projected = ok(client.get(ROOT+'/runs/'+run['id'],params=owner))
    basis=ok(client.get(path,params=source))
    assert basis=={'revision':run['revision'],'case_ids':['TC-M'],'targets':[{'id':'dev-a','name':'Develop reports',
        'affected':[{'id':'dev-a','name':'Develop reports'},{'id':'bridge','name':'审核 bridge'},
                    {'id':'test','name':'Report checks'}]}]}
    assert client.get(path,params=owner).status_code==404
    detail=path.replace('rework-preview','rework-evidence')
    first=ok(client.get(detail,params={**source,'revision':run['revision']}))
    assert first['total']==13 and first['next_offset']==12 and len(first['records'])==12
    tail=ok(client.get(detail,params={**source,'revision':run['revision'],'offset':12}))
    assert tail['next_offset'] is None and [row['id'] for row in tail['records']]==['manual-13']
    assert ok(client.get(ROOT+'/runs/'+run['id'],params=owner))==projected
    with service.store.connect() as db:
        assert service._run(db,owner['project_id'],owner['conversation_id'],run['id'])==run
    payload={'target_node_id':'dev-a','reason':'Headless fixture cannot reach the indicator','case_ids':['TC-M']}
    assert action(client,source,run,'wrong-branch','rework',{**payload,'target_node_id':'dev-b'}).status_code==409
    assert action(client,source,run,'wrong-case','rework',{**payload,'case_ids':['TC-X']}).status_code==409
    noted=ok(action(client,source,run,'scope-note','note',{'text':'Manual observation pending'}))
    assert action(client,source,run,'stale-rework','rework',payload).status_code==409
    assert ok(client.get(path,params=source))=={**basis,'revision':noted['revision']}
    moved=ok(action(client,source,noted,'matched-rework','rework',payload))
    assert moved['active_node_id']=='dev-a' and moved['stages'][1]==run['stages'][1]
    request=moved['stages'][0]['rework_request']
    assert request['reason']==payload['reason'] and request['case_ids']==['TC-M'] and request['at']
    assert request['from_session_id']==source['conversation_id'] and request['observations'][0]['status']=='blocked'
    dev_detail=detail.replace('/test/','/dev-a/')
    dev_scope={**owner,'conversation_id':moved['stages'][0]['stage_session_id']}
    assert ok(client.get(dev_detail,params=dev_scope))==first
    assert ok(client.get(dev_detail,params={**dev_scope,'offset':12}))==tail
    receipt=ok(client.get(ROOT+'/transition-receipts/matched-rework',params=source))
    assert receipt['kind']=='rework' and receipt['source_stage_session_id']==source['conversation_id']
    assert receipt['target']=={'node_id':'dev-a','stage_session_id':moved['stages'][0]['stage_session_id'],
                              'stage_name':'Develop reports'} and receipt['target_current']
    assert client.get(path,params=source).status_code==409


def prepare_shared_development_rework(client):
    from copy import deepcopy
    from packages.dynamic_workflow import stage_workspace as files
    from test_engineering_stage_contracts import APPROVED, scenario

    owner = scope(client,'Shared development and two test branches')
    nodes = [
        {**node('R'),'kind':'requirements'},
        {**node('A',['R']),'kind':'alternatives'},
        {**node('C',['R']),'kind':'cases'},
        {**node('D',['R','A','C']),'kind':'design'},
        {**node('dev',['D']),'kind':'development','name':'共享开发'},
        {**node('bench',['C','dev']),'kind':'testing','name':'台架验证'},
        {**node('independent'),'name':'独立确认'},
        {**node('field',['C','dev']),'kind':'testing','name':'现场验证'},
        {**node('ship',['field']),'kind':'delivery','name':'现场交付'},
    ]
    define(client,owner,nodes)
    store = client.app.state.stage_workflows
    program = 'src/status.txt'
    packaged = 'release/observed.txt'

    def execute(ctx):
        kind = ctx['kind']
        if kind == 'custom':
            return {'artifact':sample('独立版本')}
        artifact = deepcopy(APPROVED[kind])
        row = artifact['items'][0]
        if kind == 'requirements':
            artifact['items'] = [row]
            row.update(surfaces=[],acceptance=['程序进入就绪状态'])
        elif kind == 'alternatives':
            for decision in artifact['items']:
                decision['requirement_ids'] = ['OR-1']
            artifact['items'][-1]['criterion_refs'] = [
                {'requirement_id':'OR-1','criterion':1,'approach':'从启动入口发出并记录就绪状态'},
            ]
        elif kind == 'cases':
            row.update(requirement_ids=['OR-1'],coverage=['runtime'],
                       coverage_refs=[{'coverage':'runtime','action_id':'observe'}],
                       acceptance_refs=[{'requirement_id':'OR-1','criterion':1,'action_id':'observe'}],
                       actions=[{'id':'observe','method':'manual_observation',
                                 'instruction':'启动程序并检查就绪信号','expected':'程序进入就绪状态'}])
        elif kind == 'design':
            row.update(requirement_ids=['OR-1'],directory=program,implementation_files=[program],
                       behavior_scenarios=[scenario('S-1','OR-1','observe')])
        elif kind == 'development':
            before = next((item['sha256'] for item in files.file_list(ctx) if item['path']==program),'')
            receipt = files.file_write(ctx,program,ctx['operation_id'],before)
            done = files.complete_design_item(ctx,'DS-1',[receipt['id']])
            row['evidence_refs'] = [done['id']]
        elif kind == 'testing':
            row.update(status='not_run',evidence_refs=[],rework=[])
        elif kind == 'delivery':
            observed, = [e['observation'] for e in ctx['approved_evidence'] if e['kind']=='manual_check']
            receipt = files.file_write(ctx,packaged,observed,'')
            row.update(path=packaged,sha256=receipt['sha256'])
        return {'artifact':artifact,'verified_evidence':files.operation_receipts(ctx)}

    store.executor = execute
    run = start(client,owner)

    def stage(run, ident):
        return next(item for item in run['stages'] if item['node_id']==ident)

    def observe(run, ident, operation, status, text):
        child = {**owner,'conversation_id':stage(run,ident)['stage_session_id']}
        return action(client,child,run,operation,'record_manual_check',{
            'case_id':'TC-1','action_id':'observe','status':status,'environment':'受控台架','observation':text,
        })

    for ident in ['R','A','C','D','dev']:
        fields = {'user_input':{'ur':'程序进入就绪状态'}} if ident=='R' else {}
        run = ok(action(client,owner,run,'original-'+ident,'execute',fields))
        run = ok(action(client,owner,run,'approve-'+ident,'approve'))
    run = ok(observe(run,'bench','initial-bench','passed','台架原观察'))
    run = ok(action(client,owner,run,'approve-original-bench','approve'))
    run = ok(action(client,owner,run,'run-independent','execute'))
    run = ok(action(client,owner,run,'approve-independent','approve'))
    run = ok(observe(run,'field','initial-field','passed','现场原观察'))
    run = ok(action(client,owner,run,'approve-original-field','approve'))
    run = ok(action(client,owner,run,'original-ship','execute'))
    original = ok(action(client,owner,run,'approve-original-ship','approve'))
    assert original['status']=='completed'
    bench = {**owner,'conversation_id':stage(original,'bench')['stage_session_id']}
    run = ok(action(client,bench,original,'recheck-bench','revise',{'text':'重测台架启动'},node_id='bench'))
    failed = ok(observe(run,'bench','repeat-bench-failure','failed','重新测试出现异常'))
    return owner,original,failed,stage,observe


def test_rework_can_rebuild_without_inheriting_a_missing_original_result(client):
    owner, original, failed, stage, _ = prepare_shared_development_rework(client)
    service = client.app.state.stage_workflows
    source = {**owner,'conversation_id':stage(failed,'bench')['stage_session_id']}
    run = ok(action(client,source,failed,'return-to-dev','rework',{
        'target_node_id':'dev','reason':'修正启动流程','case_ids':['TC-1'],
    }))
    with service.store.connect() as db:
        db.execute("DELETE FROM stage_workflow_attempts WHERE operation_id='original-dev'")
    run = ok(client.get(ROOT+'/runs/'+run['id'],params=owner))
    assert '原执行结果' in stage(run,'dev')['prior_artifact_issue']
    original_ids = {receipt['id'] for receipt in stage(original,'dev')['verified_evidence']}
    executor = service.executor

    def rebuild(context):
        assert context['prior_artifact'] is None
        assert not original_ids & {receipt['id'] for receipt in context['approved_evidence']+context['prior_evidence']}
        return executor(context)

    service.executor = rebuild
    regenerated = ok(action(client,owner,run,'rebuild-dev','execute'))
    assert stage(regenerated,'dev')['status']=='review' and 'rework_basis' not in stage(regenerated,'dev')
    approved = ok(action(client,owner,regenerated,'approve-rebuilt-dev','approve'))
    assert approved['active_node_id']=='bench' and stage(approved,'independent')==stage(original,'independent')
    historical = ok(client.get(ROOT,params={**owner,'conversation_id':stage(original,'dev')['stage_session_id']}))
    assert historical['historical_stage']['artifact']==stage(original,'dev')['artifact']


@pytest.mark.parametrize('legacy_state',[False,True],ids=['current','interrupted-legacy'])
def test_rework_reopens_later_dependent_tests_and_delivery(client,monkeypatch,legacy_state):
    from io import BytesIO
    from zipfile import ZipFile

    owner, original, failed, stage, observe = prepare_shared_development_rework(client)
    assert stage(failed,'field') == stage(original,'field')
    assert stage(failed,'ship') == stage(original,'ship')
    path = ROOT+'/runs/'+original['id']+'/stages/'
    source = {**owner,'conversation_id':stage(failed,'bench')['stage_session_id']}
    preview = ok(client.get(path+'bench/rework-preview',params=source))
    assert preview['revision']==failed['revision'] and preview['case_ids']==['TC-1']
    target, = preview['targets']
    assert target['id']=='dev'
    with monkeypatch.context() as patch:
        if legacy_state:
            store = client.app.state.stage_workflows
            current_targets = store._rework_targets
            patch.setattr(store,'_rework_targets',lambda run,index:{
                name:(i,[j for j in affected if j<=index])
                for name,(i,affected) in current_targets(run,index).items()
            })
        run = ok(action(client,source,failed,'return-to-shared-dev','rework',{
            'target_node_id':'dev','reason':'更正共享启动程序','case_ids':['TC-1'],
        }))
    assert stage(run,'independent') == stage(original,'independent')
    if legacy_state:
        projected = dict(stage(run,'field'))
        original_field = dict(stage(original,'field'))
        assert projected.pop('test_input_issues')=={'TC-1':['TC-1 的已审测试依据待复核']}
        if 'test_verdicts' in original_field:
            assert original_field.pop('test_verdicts') == {'TC-1':'passed'}
            assert projected.pop('test_verdicts') == {'TC-1':'stale'}
        assert projected==original_field and stage(run,'ship')==stage(original,'ship')
    else:
        assert stage(run,'field')['status']==stage(run,'ship')['status']=='pending'
    run = ok(action(client,owner,run,'repair-shared-dev','execute'))
    run = ok(action(client,owner,run,'approve-repaired-dev','approve'))
    run = ok(action(client,owner,run,'prepare-repaired-bench','execute'))
    run = ok(observe(run,'bench','repaired-bench-pass','passed','台架复测通过'))
    run = ok(action(client,owner,run,'approve-repaired-bench','approve'))
    assert run['active_node_id']=='field' and run['status']=='active', {
        'status':run['status'],'active_node':run['active_node_id'],'preview':target['affected'],
        'old_field_still_current':stage(run,'field')==stage(original,'field'),
        'old_delivery_still_current':stage(run,'ship')==stage(original,'ship'),
    }
    assert [row['id'] for row in target['affected']] == ['dev','bench','field','ship']

    old_field = stage(original,'field')
    assert stage(run,'field')['stage_session_id'] != old_field['stage_session_id']
    assert stage(run,'field')['status']=='ready' and stage(run,'field')['verified_evidence']==[]
    assert stage(run,'ship')['status']=='pending'
    old_scope = {**owner,'conversation_id':old_field['stage_session_id']}
    assert ok(client.get(ROOT,params=old_scope))['historical_stage']==old_field
    assert action(client,old_scope,run,'retarget-original-field','record_manual_check',{
        'case_id':'TC-1','action_id':'observe','status':'passed','environment':'旧台架','observation':'不应写入',
    }).status_code==409
    assert action(client,owner,run,'approve-without-retest','approve').status_code==409
    run = ok(observe(run,'field','repaired-field-pass','passed','现场新观察'))
    new_record, = stage(run,'field')['verified_evidence']
    assert new_record['input_versions']['dev']['approval_sha256']==stage(run,'dev')['approval_sha256']
    assert new_record['id'] != old_field['verified_evidence'][0]['id']
    run = ok(action(client,owner,run,'approve-repaired-field','approve'))
    run = ok(action(client,owner,run,'repaired-ship','execute'))
    finished = ok(action(client,owner,run,'approve-repaired-ship','approve'))
    assert finished['status']=='completed' and stage(finished,'independent')==stage(original,'independent')

    for snapshot, expected in [(original,'现场原观察'),(finished,'现场新观察')]:
        delivery = stage(snapshot,'ship')
        scope_for_export = {**owner,'conversation_id':delivery['stage_session_id'],
                            'approval_sha256':delivery['approval_sha256']}
        bundle = client.get(path+'ship/delivery-bundle',params=scope_for_export)
        assert bundle.status_code==200, bundle.text
        with ZipFile(BytesIO(bundle.content)) as archive:
            assert archive.read('files/release/observed.txt').decode()==expected
        receipt = ok(client.get(path+'ship/delivery-receipt',params=scope_for_export))
        approvals = {entry['node_id']:entry['approval_sha256'] for entry in receipt['approvals']}
        for ident in ('dev','field','ship'):
            assert approvals[ident]==stage(snapshot,ident)['approval_sha256']


@pytest.mark.parametrize('legacy_closed',[False,True],ids=['current','legacy-closed'])
def test_approving_a_later_revision_resumes_earlier_unapproved_work(client,legacy_closed):
    owner = scope(client)
    define(client,owner,[node('earlier'),node('later')])
    run = start(client,owner)
    client.app.state.stage_workflows.executor = lambda ctx: {'artifact':sample(ctx['operation_id'])}
    for ident in ('earlier','later'):
        run = ok(action(client,owner,run,'first-'+ident,'execute'))
        run = ok(action(client,owner,run,'approve-'+ident,'approve'))

    earlier,later = ({**owner,'conversation_id':state['stage_session_id']} for state in run['stages'])
    run = ok(action(client,earlier,run,'revise-earlier','revise',{'text':'复核较早阶段'},node_id='earlier'))
    run = ok(action(client,owner,run,'draft-earlier','execute'))
    draft = run['stages'][0]
    run = ok(action(client,later,run,'revise-later','revise',{'text':'复核独立的较后阶段'},node_id='later'))
    run = ok(action(client,owner,run,'draft-later','execute'))
    later_current = {**owner,'conversation_id':run['stages'][1]['stage_session_id']}
    run = ok(action(client,later_current,run,'approve-revised-later','approve'))
    assert run['status']=='active' and run['active_node_id']=='earlier', {
        'status':run['status'],'active_node':run['active_node_id'],'stages':[item['status'] for item in run['stages']],
    }
    assert run['stages'][0]==draft
    receipt = ok(client.get(ROOT+'/transition-receipts/approve-revised-later',params=later_current))
    assert receipt['target']['stage_session_id']==draft['stage_session_id']
    if legacy_closed:
        from packages.domain.tasks import canonical, digest
        store = client.app.state.stage_workflows.store
        with store.connect() as db:
            saved = {**run,'status':'completed','active_node_id':None}
            db.execute('UPDATE stage_workflow_runs SET body=?,sha256=? WHERE id=?',
                       (canonical(saved),digest(saved),run['id']))
        assert ok(client.get(ROOT+'/runs/'+run['id'],params=owner))==run
        assert ok(client.get(ROOT,params=owner))['runs']==[run]
        with store.connect() as db:
            assert db.execute('SELECT sha256 FROM stage_workflow_runs WHERE id=?',
                              (run['id'],)).fetchone()['sha256']==digest(saved)
    run = ok(action(client,owner,run,'approve-revised-earlier','approve'))
    assert run['status']=='completed'


@pytest.mark.parametrize('mode,affected',[
    ('same-approval',{}),('changed-approval',{1:'stale',2:'downstream'}),
    ('changed-legacy-content',{1:'stale',2:'downstream'}),('missing-pin',{1:'unverified',2:'downstream'}),
    ('contradictory-digest',{1:'unverified',2:'downstream'}),('no-log',{1:'unverified',2:'downstream'}),
    ('legacy-unique-current',{}),('legacy-time-selects-current',{}),
    ('legacy-same-content-old',{1:'stale',2:'downstream'}),
    ('legacy-ambiguous',{1:'unverified',2:'downstream'}),('legacy-no-time',{1:'unverified',2:'downstream'}),
    ('legacy-inherited-approval',{1:'unverified',2:'downstream'}),
])
def test_closed_recheck_uses_approval_identity_and_legacy_content(mode,affected):
    from packages.domain.tasks import digest
    from packages.dynamic_workflow.stage_coverage import StageTrace, review_issues

    earlier, middle, later = ('2026-01-01T00:00:00+00:00','2026-01-02T00:00:00+00:00','2026-01-03T00:00:00+00:00')
    source = {'node_id':'dev','stage_session_id':'new-dev','approval_sha256':'new-approval',
              'status':'approved','artifact':sample('相同内容'),'log':[{'event':'approve','at':middle}]}
    check = {'node_id':'test','stage_session_id':'test-v1','approval_sha256':'test-approval','error':None,
             'status':'approved','operation_id':'test-op','artifact':sample('通过'),
             'log':[{'event':'manual_results_started','operation_id':'test-op','at':later,'inputs':{
                 'dev':digest(source['artifact'])}}]}
    receipt = {'node_id':'delivery','stage_session_id':'delivery-v1','approval_sha256':'delivery-approval',
               'status':'approved','operation_id':'delivery-op','artifact':sample('交付'),
               'log':[{'event':'manual_results_started','operation_id':'delivery-op','at':later,
                       'inputs':{'test':digest(check['artifact'])},
                       'input_versions':{'test':{'stage_session_id':check['stage_session_id'],
                                                 'approval_sha256':check['approval_sha256']}}}]}
    event = check['log'][0]
    archives = []
    if mode == 'changed-legacy-content':
        event['inputs']['dev'] = digest(sample('旧内容'))
    elif mode == 'missing-pin':
        event['input_versions'] = {}
    elif mode == 'no-log':
        check['log'].clear()
    elif mode.startswith('legacy-'):
        if mode not in ('legacy-unique-current','legacy-no-time','legacy-inherited-approval'):
            archives.append({**source,'stage_session_id':'old-dev','approval_sha256':'old-approval',
                             'log':[{'event':'approve','at':earlier}]})
        if mode in ('legacy-time-selects-current','legacy-same-content-old'):
            source['log'].insert(0,{'event':'revised','at':middle,'previous_session_id':'old-dev'})
        if mode == 'legacy-same-content-old':
            event['at'] = earlier
        if mode == 'legacy-no-time':
            event.pop('at')
        if mode == 'legacy-inherited-approval':
            source['log'] = [{'event':'approve','at':earlier},
                             {'event':'revised','at':middle,'previous_session_id':'old-dev'}]
    else:
        event['input_versions'] = {'dev':{'stage_session_id':source['stage_session_id'],
                                          'approval_sha256':'old-approval' if mode=='changed-approval' else 'new-approval'}}
        if mode == 'contradictory-digest':
            event['inputs']['dev'] = digest(sample('旧内容'))
    independent = {**receipt,'node_id':'independent','stage_session_id':'branch-v1'}
    run = {'status':'completed','definition':{'nodes':[node('dev'),node('test',['dev']),
            node('delivery',['test']),node('independent')]},'stages':[source,check,receipt,independent]}
    assert review_issues(run,digest,lambda:archives) == affected
    if mode == 'legacy-no-time':
        trace = StageTrace(run,archives,digest)
        assert trace.inputs(check)['dev'] is source
        assert trace.inputs(check,require_approval_time=True)['dev'] is None


def test_legacy_close_matches_same_content_by_recorded_approval_time(client):
    from copy import deepcopy

    from packages.domain.tasks import canonical, digest

    owner = scope(client)
    define(client,owner,[node('source'),node('consumer',['source'])])
    run = start(client,owner)
    store = client.app.state.stage_workflows
    store.executor = lambda _: {'artifact':sample('identical output')}
    for ident in ('source','consumer'):
        run = ok(action(client,owner,run,'initial-'+ident,'execute'))
        run = ok(action(client,owner,run,'review-initial-'+ident,'approve'))

    def started(stage):
        return next(e for e in stage['log'] if e.get('operation_id')==stage['operation_id'] and e['event']=='started')

    original = run
    child = {**owner,'conversation_id':run['stages'][0]['stage_session_id']}
    run = ok(action(client,child,run,'reopen-source','revise',{'text':'重新审核'},node_id='source'))
    for ident in ('source','consumer'):
        run = ok(action(client,owner,run,'current-'+ident,'execute'))
        run = ok(action(client,owner,run,'review-current-'+ident,'approve'))
    assert run['status']=='completed'
    assert run['stages'][0]['artifact']==original['stages'][0]['artifact']
    assert run['stages'][0]['approval_sha256']!=original['stages'][0]['approval_sha256']
    legacy = deepcopy(run)
    start_event = started(legacy['stages'][1])
    start_event.pop('input_versions')
    path = ROOT+'/runs/'+run['id']
    consumer_name = run['definition']['nodes'][1]['name']
    for state, stamp, reason in (
        ('completed',start_event['at'],None),
        ('needs_recheck',started(original['stages'][1])['at'],'stale'),
        ('needs_recheck',None,'unverified'),
    ):
        start_event['at'] = stamp
        checksum = digest(legacy)
        with store.store.connect() as db:
            db.execute('UPDATE stage_workflow_runs SET body=?,sha256=? WHERE id=?',
                       (canonical(legacy),checksum,run['id']))
        result = ok(client.get(path,params=owner))
        assert result['status']==state
        assert result.get('approval_recheck') == (
            None if reason is None else [{'node_id':'consumer','name':consumer_name,'reason':reason}])
        with store.store.connect() as db:
            assert db.execute('SELECT sha256 FROM stage_workflow_runs WHERE id=?',(run['id'],)).fetchone()['sha256']==checksum


def test_closed_review_checks_every_stage_in_a_sixty_four_node_run():
    from packages.domain.tasks import digest
    from packages.dynamic_workflow.stage_coverage import review_issues

    artifact = sample('相同内容')
    checksum = digest(artifact)
    nodes, stages, ancestors = [], [], []
    for index in range(64):
        inputs = set()
        if index >= 2:
            inputs.add(index//2)
        if index >= 7 and not index % 7:
            inputs.add(index-7)
        ancestors.append(inputs | {item for parent in inputs for item in ancestors[parent]})
        nodes.append(node(str(index),[str(i) for i in sorted(inputs)]))
        op = f'exec-{index}'
        stages.append({'node_id':str(index),'stage_session_id':f'session-{index}',
                       'approval_sha256':f'approval-{index}','operation_id':op,
                       'status':'approved','artifact':artifact,'log':[{
                           'event':'started','operation_id':op,'inputs':{str(i):checksum for i in inputs},
                           'input_versions':{str(i):{'stage_session_id':stages[i]['stage_session_id'],
                                                     'approval_sha256':stages[i]['approval_sha256']} for i in inputs},
                       },{'event':'finished','operation_id':op,'status':'review'}]})
    run = {'status':'completed','definition':{'nodes':nodes},'stages':stages}
    assert review_issues(run,digest,list)=={}
    for missing in range(len(nodes)):
        def read_approval(stage):
            return 'approval_unverified' if stage['node_id']==str(missing) else None

        observed = review_issues(run,digest,list,approval_issue=read_approval)
        assert observed == {missing:'approval_unverified',**{
            index:'downstream' for index, parents in enumerate(ancestors) if missing in parents}}


@pytest.mark.parametrize('missing_trace',[False,True],ids=['stale','unverified'])
def test_last_approval_cannot_close_with_a_stale_independent_branch(client,monkeypatch,missing_trace):
    owner = scope(client)
    define(client,owner,[node('upstream'),node('consumer',['upstream']),node('other')])
    run = start(client,owner)
    store = client.app.state.stage_workflows
    store.executor = lambda _: {'artifact':sample('identical output')}
    for ident in ('upstream','consumer','other'):
        run = ok(action(client,owner,run,'first-'+ident,'execute'))
        run = ok(action(client,owner,run,'first-review-'+ident,'approve'))
    upstream, consumer, other = run['stages']

    with monkeypatch.context() as legacy:
        legacy.setattr(StageRuns,'_dependent_stages',staticmethod(lambda nodes,index:[index]))
        legacy.setattr(StageRuns,'_recheck_stages',lambda self,db,run,**options:{})
        source = {**owner,'conversation_id':upstream['stage_session_id']}
        run = ok(action(client,source,run,'open-legacy-source','revise',{'text':'新版上游'},node_id='upstream'))
        run = ok(action(client,owner,run,'execute-new-source','execute'))
        run = ok(action(client,owner,run,'approve-new-source','approve'))
        assert run['status']=='completed' and run['stages'][1]==consumer
        independent = {**owner,'conversation_id':other['stage_session_id']}
        run = ok(action(client,independent,run,'open-independent','revise',{'text':'独立修订'},node_id='other'))

    if missing_trace:
        import json

        from packages.domain.tasks import canonical, digest

        with store.store.connect() as db:
            saved = json.loads(db.execute('SELECT body FROM stage_workflow_runs WHERE id=?',(run['id'],)).fetchone()['body'])
            old_stage = saved['stages'][1]
            started = next(e for e in old_stage['log'] if e.get('operation_id')==old_stage['operation_id'] and e['event']=='started')
            started.pop('input_versions')
            started['inputs'].clear()
            db.execute('UPDATE stage_workflow_runs SET body=?,sha256=? WHERE id=?',
                       (canonical(saved),digest(saved),run['id']))

    draft = ok(action(client,owner,run,'draft-independent','execute'))
    blocked = action(client,owner,draft,'premature-close','approve')
    issue = '缺少可核对的上游审核依据' if missing_trace else '旧版上游审核'
    assert blocked.status_code == 409 and issue in blocked.text
    assert ok(client.get(ROOT+'/runs/'+run['id'],params=owner)) == draft
    assert client.get(ROOT+'/transition-receipts/premature-close',params=owner).status_code==404

    stale = {**owner,'conversation_id':consumer['stage_session_id']}
    run = ok(action(client,stale,draft,'open-stale-consumer','revise',{'text':'核对新版上游'},node_id='consumer'))
    assert run['stages'][2] == draft['stages'][2]
    run = ok(action(client,owner,run,'execute-new-consumer','execute'))
    run = ok(action(client,owner,run,'approve-new-consumer','approve'))
    assert run['active_node_id'] == 'other' and run['stages'][2] == draft['stages'][2]
    finished = ok(action(client,owner,run,'close-on-current-approvals','approve'))
    assert finished['status']=='completed' and 'approval_recheck' not in finished


@pytest.mark.parametrize('mode',['pinned','legacy-time','missing-pin','malformed-pin'])
def test_active_review_requires_the_upstream_approval_used_by_its_draft(client,monkeypatch,mode):
    owner = scope(client)
    define(client,owner,[node('A'),node('B',['A']),node('C',['B'])])
    run = start(client,owner)
    store = client.app.state.stage_workflows
    operations = []

    def execute(context):
        operations.append(context['operation_id'])
        return {'artifact':sample('同一内容')}

    store.executor = execute
    run = ok(action(client,owner,run,'first-a','execute'))
    run = ok(action(client,owner,run,'approve-a','approve'))
    upstream = run['stages'][0]
    run = ok(action(client,owner,run,'first-b','execute'))
    draft = run['stages'][1]

    with monkeypatch.context() as legacy:
        legacy.setattr(StageRuns,'_dependent_stages',staticmethod(lambda nodes,index:[index]))
        source = {**owner,'conversation_id':upstream['stage_session_id']}
        run = ok(action(client,source,run,'legacy-edit-a','revise',{'text':'换一轮审批'},node_id='A'))
        run = ok(action(client,owner,run,'replacement-a','execute'))
        run = ok(action(client,owner,run,'approve-replacement-a','approve'))

    assert run['stages'][0]['artifact']==upstream['artifact']
    assert run['stages'][0]['approval_sha256']!=upstream['approval_sha256']
    if mode!='pinned':
        from packages.domain.tasks import canonical, digest

        with store.store.connect() as db:
            saved = store._run(db,owner['project_id'],owner['conversation_id'],run['id'])
            started = next(e for e in saved['stages'][1]['log'] if e.get('operation_id')=='first-b' and e['event']=='started')
            if mode=='legacy-time':
                started.pop('input_versions')
            elif mode=='missing-pin':
                started['input_versions'].clear()
            else:
                started['input_versions'] = None
            db.execute('UPDATE stage_workflow_runs SET body=?,sha256=? WHERE id=?',
                       (canonical(saved),digest(saved),run['id']))
    reason = '无法唯一核对' if mode in ('missing-pin','malformed-pin') else '旧版审核'
    path = ROOT+'/runs/'+run['id']
    blocked = action(client,owner,run,'blocked-draft-approval','approve')
    assert blocked.status_code==409 and reason in blocked.text, (blocked.status_code, blocked.text[:500])
    reviewed = ok(client.get(path,params=owner))
    assert reviewed['active_node_id']=='B' and reviewed['revision']==run['revision']
    assert reviewed['stages'][1]['artifact']==draft['artifact']
    assert reviewed['stages'][1]['operation_id']=='first-b'
    assert any(reason in issue for issue in reviewed['stages'][1]['approval_issues'])
    assert 'input_scope_issue' not in reviewed['stages'][1]
    history_params = {**owner,'conversation_id':draft['stage_session_id'],'operation_id':'first-b'}
    original = ok(client.get(f"{path}/stages/B/execution-record",params=history_params))
    if mode in ('missing-pin','malformed-pin'):
        assert original['inputs']==[]
    assert client.get(ROOT+'/transition-receipts/blocked-draft-approval',params=owner).status_code==404
    with store.store.connect() as db:
        assert not db.execute("SELECT 1 FROM stage_workflow_operations WHERE operation_id='blocked-draft-approval'").fetchone()
        assert not db.execute("SELECT 1 FROM stage_workflow_approvals WHERE run_id=? AND node_id='B'",(run['id'],)).fetchone()

    updated = ok(action(client,owner,reviewed,'replacement-b','execute'))
    stage = updated['stages'][1]
    assert stage['stage_session_id']==draft['stage_session_id'] and not stage['approval_issues']
    attempt = ok(client.get(f"{path}/stages/B/execution-record", params={
        **owner,'conversation_id':stage['stage_session_id'],'operation_id':'replacement-b'}))
    assert attempt['inputs']==[{'node_id':'A','stage_session_id':updated['stages'][0]['stage_session_id'],
                                       'approval_sha256':updated['stages'][0]['approval_sha256']}]
    finished = ok(action(client,owner,updated,'approve-replacement-b','approve'))
    assert finished['active_node_id']=='C'
    assert operations==['first-a','first-b','replacement-a','replacement-b']


@pytest.mark.parametrize('fault, damaged, expected',[
    ('missing','source',['source','consumer']),
    ('missing','consumer',['consumer']),
    ('wrong-session','consumer',['consumer']),
    ('wrong-artifact','consumer',['consumer']),
    ('wrong-checksum','consumer',['consumer']),
    ('broken-json','consumer',['consumer']),
    ('invalid-evidence-shape','consumer',['consumer']),
])
def test_completion_requires_every_exact_approval_snapshot(client, fault, damaged, expected):
    from packages.domain.tasks import canonical, digest

    owner = scope(client)
    define(client,owner,[node('source'),node('consumer',['source']),node('stable'),node('last')])
    run = start(client,owner)
    service = client.app.state.stage_workflows
    service.executor = lambda _: {'artifact':sample('相同内容')}
    for ident in ('source','consumer','stable','last'):
        run = ok(action(client,owner,run,ident+'-execute','execute'))
        run = ok(action(client,owner,run,ident+'-approve','approve'))
    assert run['status']=='completed'
    path = ROOT+'/runs/'+run['id']
    assert ok(client.get(path,params=owner))==run

    stage = next(s for s in run['stages'] if s['node_id']==damaged)
    original_sha = stage['approval_sha256']
    active_sha = original_sha
    with service.store.connect() as db:
        original_body = db.execute('SELECT body FROM stage_workflow_approvals '
            'WHERE run_id=? AND node_id=? AND sha256=?',(run['id'],damaged,original_sha)).fetchone()['body']

    def change(current, broken):
        nonlocal active_sha
        from json import loads
        body, sha = original_body, original_sha
        if broken:
            payload = loads(body)
            if fault=='wrong-session':
                payload['stage_session_id'] = current['stages'][2]['stage_session_id']
            if fault in ('wrong-artifact','wrong-checksum'):
                payload['artifact'] = sample('被替换的成果')
            if fault=='invalid-evidence-shape':
                payload['verified_evidence'] = None
            body = '{' if fault=='broken-json' else canonical(payload)
            if fault in ('wrong-session','wrong-artifact','invalid-evidence-shape'):
                sha = digest(payload)
        with service.store.connect() as db:
            db.execute('DELETE FROM stage_workflow_approvals WHERE run_id=? AND node_id=? AND sha256=?',
                       (run['id'],damaged,active_sha))
            active_sha = sha
            if not (broken and fault=='missing'):
                db.execute('INSERT INTO stage_workflow_approvals VALUES (?,?,?,?)',(run['id'],damaged,body,sha))
            if fault in ('wrong-session','wrong-artifact','invalid-evidence-shape'):
                state = service._run(db,owner['project_id'],owner['conversation_id'],run['id'])
                item = next(s for s in state['stages'] if s['node_id']==damaged)
                item['approval_sha256'] = sha
                db.execute('UPDATE stage_workflow_runs SET body=?,sha256=? WHERE id=?',
                           (canonical(state),digest(state),run['id']))

    change(run,True)
    closed = ok(client.get(path,params=owner))
    listed, = ok(client.get(ROOT,params=owner))['runs']
    assert closed['status']==listed['status']=='needs_recheck', (fault,closed['status'],listed['status'])
    assert [(r['node_id'],r['reason']) for r in closed['approval_recheck']]==[
        (ident,'approval_unverified' if ident==damaged else 'downstream') for ident in expected]
    assert closed['stages'][2:]==run['stages'][2:]
    assert closed['revision']==run['revision']
    assert not ok(client.get(ROOT+'/transition-receipts/last-approve',params=owner))['target_current']
    change(run,False)

    child = {**owner,'conversation_id':run['stages'][-1]['stage_session_id']}
    run = ok(action(client,child,run,'open-independent-last','revise',{'text':'核对独立阶段'},node_id='last'))
    draft = ok(action(client,owner,run,'prepare-last','execute'))
    change(draft,True)
    blocked = action(client,owner,draft,'try-final-approval','approve')
    assert blocked.status_code==409, (fault,blocked.status_code,blocked.text[:350])
    assert client.get(ROOT+'/transition-receipts/try-final-approval',params=owner).status_code==404
    with service.store.connect() as db:
        assert not db.execute("SELECT 1 FROM stage_workflow_operations WHERE operation_id='try-final-approval'").fetchone()
    unchanged = ok(client.get(path,params=owner))
    assert unchanged['revision']==draft['revision']
    assert unchanged['stages'][-1]==draft['stages'][-1]
    change(draft,False)
    recovered = ok(action(client,owner,draft,'approve-after-proof-restored','approve'))
    assert recovered['status']=='completed' and recovered['stages'][2]==draft['stages'][2]
    assert recovered['stages'][-1]['operation_id']=='prepare-last'


def test_unverified_approval_reopens_only_the_affected_branch(client):
    owner = scope(client)
    define(client,owner,[node('source'),node('consumer',['source']),node('independent')])
    run = start(client,owner)
    service = client.app.state.stage_workflows
    service.executor = lambda _: {'artifact':sample('相同内容')}
    run = ok(action(client,owner,run,'prepare-source','execute'))
    run = ok(action(client,owner,run,'approve-source','approve'))
    run = ok(action(client,owner,run,'prepare-consumer','execute'))
    run = ok(action(client,owner,run,'approve-consumer','approve'))
    draft = ok(action(client,owner,run,'prepare-independent','execute'))
    with service.store.connect() as db:
        backup = db.execute("SELECT * FROM stage_workflow_approvals WHERE run_id=? AND node_id='source'",
                            (run['id'],)).fetchone()
        db.execute("DELETE FROM stage_workflow_approvals WHERE run_id=? AND node_id='source'",(run['id'],))
    rejected = action(client,owner,draft,'final-on-missing-source','approve')
    assert rejected.status_code==409, (rejected.status_code,rejected.text[:350])
    unchanged = ok(client.get(ROOT+'/runs/'+run['id'],params=owner))
    assert unchanged['revision']==draft['revision'] and unchanged['stages']==draft['stages']

    with service.store.connect() as db:
        db.execute('INSERT INTO stage_workflow_approvals VALUES (?,?,?,?)',tuple(backup))
    finished = ok(action(client,owner,draft,'approve-independent','approve'))
    assert finished['status']=='completed'
    with service.store.connect() as db:
        db.execute("DELETE FROM stage_workflow_approvals WHERE run_id=? AND node_id='source'",(run['id'],))
    original_sessions = [item['stage_session_id'] for item in finished['stages']]
    source_scope = {**owner,'conversation_id':original_sessions[0]}
    preview = ok(client.get(ROOT+'/runs/'+run['id'],params=owner))
    assert action(client,source_scope,preview,'missing-confirmation','revise',
                  {'recheck_stale':True},node_id='source').status_code==409
    repaired = ok(action(client,source_scope,preview,'reopen-affected','revise',
                         {'recheck_stale':True,'recheck_sha256':preview['approval_recheck_sha256']},node_id='source'))
    assert repaired['active_node_id']=='source'
    assert repaired['stages'][2]==finished['stages'][2]
    for ident in ('source','consumer'):
        repaired = ok(action(client,owner,repaired,ident+'-replacement','execute'))
        repaired = ok(action(client,owner,repaired,ident+'-replacement-approval','approve'))
    assert repaired['status']=='completed' and repaired['stages'][2]==finished['stages'][2]
    for previous, stage in zip(original_sessions[:2],repaired['stages']):
        assert stage['stage_session_id']!=previous
        historical = ok(client.get(ROOT,params={**owner,'conversation_id':previous}))['historical_stage']
        assert historical['stage_session_id']==previous
        assert historical['artifact']==stage['artifact']


@pytest.mark.parametrize('case',['dependent','independent','changed-scope','restored','running'])
def test_active_recheck_preserves_unaffected_work_and_requires_current_scope(client, case):
    owner = scope(client)
    define(client,owner,[node('A'),node('X'),node('B',['A']),node('C',['B'] if case=='dependent' else []),
                         node('future',['C'])])
    run = start(client,owner)
    service = client.app.state.stage_workflows
    called = []

    def execute(context):
        called.append(context['node_id'])
        return {'artifact':sample(context['node_id'])}

    service.executor = execute
    for ident in ('A','X','B'):
        run = ok(action(client,owner,run,'produce-'+ident,'execute'))
        run = ok(action(client,owner,run,'approve-'+ident,'approve'))
    run = ok(action(client,owner,run,'produce-C','execute'))
    child = {**owner,'conversation_id':run['stages'][3]['stage_session_id']}
    run = ok(action(client,child,run,'user-draft','supplement',{'text':'保留人工输入'}))
    original = run['stages']
    path = ROOT+'/runs/'+run['id']

    def drop(stage):
        with service.store.connect() as db:
            row = db.execute('SELECT * FROM stage_workflow_approvals WHERE run_id=? AND node_id=?',
                             (run['id'],stage)).fetchone()
            db.execute('DELETE FROM stage_workflow_approvals WHERE run_id=? AND node_id=?',(run['id'],stage))
        return tuple(row)

    original_a = drop('A')
    preview = ok(client.get(path,params=owner))
    assert preview['status']=='active' and preview['active_node_id']=='C'
    assert preview['revision']==run['revision']
    assert [(item['node_id'],item['reason']) for item in preview.get('approval_recheck',[])]==[
        ('A','approval_unverified'),('B','downstream'),*([('C','downstream')] if case=='dependent' else [])]
    assert preview['approval_recheck_sha256']
    assert preview['stages'][1]==original[1]
    assert preview['stages'][3]['artifact']==original[3]['artifact']
    assert preview['stages'][3]['follow_ups']==original[3]['follow_ups']
    payload = {'recheck_stale':True,'recheck_sha256':preview['approval_recheck_sha256']}
    assert action(client,child,preview,'missing-preview','revise',{'recheck_stale':True}).status_code==409

    if case=='running':
        entered, release = Event(), Event()
        def delayed(context):
            entered.set()
            assert release.wait(15)
            return execute(context)
        service.executor = delayed
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(action,client,owner,preview,'parallel-C','execute')
            try:
                assert entered.wait(10)
                current = ok(client.get(path,params=owner))
                assert current['stages'][3]['status']=='running'
                denied = action(client,child,current,'no-reopen-while-running','revise',payload)
                assert denied.status_code==409 and '执行' in denied.text
            finally:
                release.set()
            completed = ok(future.result(timeout=20))
        assert completed['stages'][3]['stage_session_id']==child['conversation_id']
        assert completed['stages'][3]['status']=='review'
        return
    if case=='changed-scope':
        original_x = drop('X')
        denied = action(client,child,preview,'scope-drift','revise',payload)
        assert denied.status_code==409 and '范围' in denied.text
        expanded = ok(client.get(path,params=owner))
        assert expanded['approval_recheck_sha256']!=preview['approval_recheck_sha256']
        assert [item['node_id'] for item in expanded['approval_recheck']]==['A','X','B']
        assert expanded['stages'][1]==original[1]
        assert expanded['revision']==run['revision']
        with service.store.connect() as db:
            assert not db.execute("SELECT 1 FROM stage_workflow_operations WHERE operation_id='scope-drift'").fetchone()
            db.execute('INSERT INTO stage_workflow_approvals VALUES (?,?,?,?)',original_x)
    if case=='restored':
        with service.store.connect() as db:
            db.execute('INSERT INTO stage_workflow_approvals VALUES (?,?,?,?)',original_a)
        denied = action(client,child,preview,'restored-before-confirm','revise',payload)
        assert denied.status_code==409
        assert ok(client.get(path,params=owner))==run
        return

    reopened = ok(action(client,child,preview,'reopen-preview','revise',payload))
    assert reopened['active_node_id']=='A' and reopened['stages'][1]==original[1]
    assert reopened['stages'][-1]==original[-1]
    assert 'approval_recheck' not in reopened
    assert called==['A','X','B','C']
    assert ok(action(client,child,preview,'reopen-preview','revise',payload))==reopened
    receipt = ok(client.get(ROOT+'/transition-receipts/reopen-preview',params=child))
    assert receipt['target_current'] and receipt['target']['node_id']=='A'
    for i in range(2 if case=='dependent' else 1):
        previous = original[2+i]['stage_session_id']
        history = ok(client.get(ROOT,params={**owner,'conversation_id':previous}))['historical_stage']
        assert history==original[2+i]
    if case!='dependent':
        assert reopened['stages'][3]==original[3]
    else:
        assert reopened['stages'][3]['stage_session_id'] is None
        assert reopened['stages'][3]['follow_ups']==original[3]['follow_ups']
    for ident in ('A','B'):
        reopened = ok(action(client,owner,reopened,'repeat-'+ident,'execute'))
        reopened = ok(action(client,owner,reopened,'finalize-'+ident,'approve'))
    assert reopened['active_node_id']=='C'
    if case=='dependent':
        assert reopened['stages'][3]['stage_session_id']!=child['conversation_id']
    else:
        assert reopened['stages'][3]==original[3] and called.count('C')==1


@pytest.mark.parametrize('mode',['reanchor','withdraw','moved','repeat','archive-changed','pending-edit'])
def test_rechecking_a_stage_keeps_unresolved_annotations(client, mode):
    from json import loads
    from packages.domain.tasks import canonical, digest

    owner = scope(client)
    define(client,owner,[node('A'),node('B',['A'])])
    run = start(client,owner)
    service = client.app.state.stage_workflows
    contexts = []

    def execute(context):
        contexts.append(context)
        artifact = sample(context['node_id'])
        if context['operation_id']=='change-before-recheck':
            artifact['items'][0]['title'] = '范围。'
        elif context['annotations']:
            artifact['items'][1]['description'] = '补上阈值和单位'
        return {'artifact':artifact}

    service.executor = execute
    run = ok(action(client,owner,run,'start-upstream','execute'))
    run = ok(action(client,owner,run,'approve-upstream','approve'))
    run = ok(action(client,owner,run,'draft-before-recheck','execute'))
    old_scope = {**owner,'conversation_id':run['stages'][1]['stage_session_id']}
    run = ok(action(client,old_scope,run,'reviewer-comment','annotate',
                    {'target':'R1','comment':'补上阈值和单位','anchor':{'field':'title','quote':'范围'}}))
    original = run['stages'][1]['annotations'][0]
    ident = original['id']
    if mode=='pending-edit':
        run = ok(action(client,owner,run,'change-before-recheck','execute',{'annotation_ids':[ident]}))
        original, = run['stages'][1]['annotations']
        assert original['status']=='proposed'
    with service.store.connect() as db:
        db.execute("DELETE FROM stage_workflow_approvals WHERE run_id=? AND node_id='A'",(run['id'],))
    path = ROOT+'/runs/'+run['id']
    preview = ok(client.get(path,params=owner))
    run = ok(action(client,old_scope,preview,'reopen-with-comment','revise',
                    {'recheck_stale':True,'recheck_sha256':preview['approval_recheck_sha256']}))
    carried, = run['stages'][1]['annotations']
    assert carried['id']==ident and carried['status']=='carried'
    assert carried['origin']['stage_session_id']==old_scope['conversation_id']
    assert carried['comment']==original['comment'] and carried['anchor']==original['anchor']
    assert ok(client.get(ROOT,params=old_scope))['historical_stage']['annotations']==[original]
    run = ok(action(client,owner,run,'retry-upstream','execute'))
    run = ok(action(client,owner,run,'approve-retry','approve'))
    current = {**owner,'conversation_id':run['stages'][1]['stage_session_id']}
    assert current!=old_scope
    if mode=='reanchor':
        premature = action(client,current,run,'no-draft-yet','reanchor_annotation',{'id':ident,'target':'R2'})
        assert premature.status_code==409
    run = ok(action(client,owner,run,'generate-fresh','execute'))
    assert contexts[-1]['annotations']==[]
    assert action(client,owner,run,'skip-carried','approve').status_code==409
    assert action(client,owner,run,'force-old-anchor','execute',{'annotation_ids':[ident]}).status_code==409
    if mode=='repeat':
        upstream = {**owner,'conversation_id':run['stages'][0]['stage_session_id']}
        run = ok(action(client,upstream,run,'third-version','revise',{'text':'补充环境说明'},node_id='A'))
        assert run['stages'][1]['annotations']==[carried]
        assert ok(client.get(ROOT,params=current))['historical_stage']['annotations']==[carried]
        return
    if mode in ('moved','archive-changed'):
        if mode=='moved':
            outside = scope(client,'Other project')
            move_workflow_test_session(client,old_scope['conversation_id'],outside['project_id'],'move-source-comment')
        else:
            with service.store.connect() as db:
                original_record = db.execute('SELECT body,sha256 FROM stage_workflow_stage_history WHERE conversation_id=?',
                                             (old_scope['conversation_id'],)).fetchone()
                altered = loads(original_record['body'])
                altered['annotations'][0]['comment'] = '另一个批注'
                db.execute('UPDATE stage_workflow_stage_history SET body=?,sha256=? WHERE conversation_id=?',
                           (canonical(altered),digest(altered),old_scope['conversation_id']))
        run = ok(client.get(path,params=current))
        hidden, = run['stages'][1]['annotations']
        assert not hidden['source_available'] and not hidden.get('comment') and not hidden.get('anchor')
        blocked = action(client,current,run,'reanchor-hidden','reanchor_annotation',{'id':ident,'target':'R2'})
        assert blocked.status_code==409
        if mode=='moved':
            move_workflow_test_session(client,old_scope['conversation_id'],owner['project_id'],'return-source-comment')
        else:
            with service.store.connect() as db:
                db.execute('UPDATE stage_workflow_stage_history SET body=?,sha256=? WHERE conversation_id=?',
                           (*original_record,old_scope['conversation_id']))
        run = ok(client.get(path,params=current))
        assert run['stages'][1]['annotations']==[carried]
    if mode=='withdraw':
        assert action(client,current,run,'unexplained','withdraw_carried_annotation',{'id':ident,'reason':' '}).status_code==422
        run = ok(action(client,current,run,'withdraw-stale','withdraw_carried_annotation',
                        {'id':ident,'reason':'本版已取消这项输出'}))
        assert run['stages'][1]['annotations'][0]['status']=='withdrawn'
        assert run['stages'][1]['annotations'][0]['withdraw_reason']=='本版已取消这项输出'
    else:
        assert action(client,current,run,'wrong-target','reanchor_annotation',{'id':ident,'target':'removed'}).status_code==422
        assert action(client,current,run,'wrong-field','reanchor_annotation',
                      {'id':ident,'target':'R2','field':'removed'}).status_code==422
        run = ok(action(client,current,run,'place-on-current','reanchor_annotation',
                        {'id':ident,'target':'R2','field':'description'}))
        rebound, = run['stages'][1]['annotations']
        assert rebound['status']=='open' and rebound['target']=='R2' and rebound['anchor']=={'field':'description'}
        assert rebound['origin']==carried['origin'] and rebound['comment']==original['comment']
        run = ok(action(client,owner,run,'apply-current-comment','execute',{'annotation_ids':[ident]}))
        assert contexts[-1]['annotations']==[rebound]
        proposal, = run['stages'][1]['annotations']
        assert proposal['status']=='proposed'
        assert action(client,owner,run,'agent-claims-done','approve').status_code==409
        run = ok(action(client,current,run,'confirm-current-comment','confirm_annotation',
                        {'id':ident,'resolution_sha256':proposal['resolution_sha256']}))
        assert run['stages'][1]['annotations'][0]['status']=='applied'
    run = ok(action(client,owner,run,'approve-after-comments','approve'))
    assert run['status']=='completed'
    assert ok(client.get(ROOT,params=old_scope))['historical_stage']['annotations']==[original]


def test_agent_comment_change_requires_a_current_human_confirmation(client):
    from copy import deepcopy
    from json import loads

    owner = scope(client)
    define(client,owner,[node('A')])
    run = start(client,owner)
    child = {**owner,'conversation_id':run['stages'][0]['stage_session_id']}
    service = client.app.state.stage_workflows

    def execute(context):
        if context['operation_id']=='retry-failed':
            return {'error':'本次修改执行失败'}
        artifact = deepcopy(context['prior_artifact']) or sample('采集响应')
        if context['operation_id']=='punctuation-only':
            artifact['items'][0]['description'] += '。'
        if context['operation_id'] in ('repair-threshold','repair-threshold-again'):
            artifact['items'][0]['description'] = '超过 200 毫秒时报告超时'
        if context['operation_id']=='repair-retry':
            artifact['items'][1]['description'] = '仅在网络恢复时重试一次'
        if context['operation_id']=='regenerate-fault':
            artifact['items'][0]['description'] = '凭经验判断超时'
        return {'artifact':artifact}

    service.executor = execute
    run = ok(action(client,owner,run,'draft','execute'))
    for target,comment in [('R1','写明阈值及单位'),('R2','写明重试的上限和触发条件')]:
        run = ok(action(client,child,run,'review-'+target,'annotate',
                        {'target':target,'comment':comment,'anchor':{'field':'description'}}))
    first,second = [a['id'] for a in run['stages'][0]['annotations']]
    run = ok(action(client,owner,run,'punctuation-only','execute',{'annotation_ids':[first]}))
    weak = run['stages'][0]['annotations'][0]
    assert weak['status']=='proposed'
    assert action(client,owner,run,'claim-solved','approve').status_code==409
    run = ok(action(client,owner,run,'retry-failed','execute',{'annotation_ids':[first]}))
    assert run['stages'][0]['status']=='failed' and run['stages'][0]['annotations'][0]['status']=='open'
    run = ok(action(client,owner,run,'retry-no-change','execute',{'annotation_ids':[first]}))
    assert run['stages'][0]['annotations'][0]['status']=='open'
    assert action(client,owner,run,'approve-unchanged-retry','approve').status_code==409
    run = ok(action(client,owner,run,'repair-threshold','execute',{'annotation_ids':[first]}))
    strong = run['stages'][0]['annotations'][0]
    assert strong['resolution_sha256']!=weak['resolution_sha256']

    def confirm(view, current, operation, approver=child):
        return action(client,approver,view,operation,'confirm_annotation',
                      {'id':current['id'],'resolution_sha256':current['resolution_sha256']})

    assert confirm(run,weak,'stale-confirmation').status_code==409
    assert confirm(run,strong,'wrong-session',owner).status_code==409
    before = run
    run = ok(confirm(run,strong,'confirm-threshold'))
    assert ok(confirm(before,strong,'confirm-threshold'))==run
    assert action(client,owner,run,'ignore-second','approve').status_code==409
    run = ok(action(client,owner,run,'repair-retry','execute',{'annotation_ids':[second]}))
    statuses = [a['status'] for a in run['stages'][0]['annotations']]
    assert statuses==['applied','proposed']
    run = ok(confirm(run,run['stages'][0]['annotations'][1],'confirm-retry'))
    run = ok(action(client,owner,run,'regenerate-fault','execute'))
    assert [a['status'] for a in run['stages'][0]['annotations']]==['open','applied']
    assert action(client,owner,run,'approve-after-regression','approve').status_code==409
    run = ok(action(client,owner,run,'repair-threshold-again','execute',{'annotation_ids':[first]}))
    assert run['stages'][0]['annotations'][0]['status']=='proposed'
    run = ok(confirm(run,run['stages'][0]['annotations'][0],'confirm-threshold-again'))
    assert ok(action(client,owner,run,'all-confirmed','approve'))['status']=='completed'
    with service.store.connect() as db:
        body, = db.execute('SELECT body FROM stage_workflow_approvals WHERE run_id=? AND node_id=?',
                          (run['id'],'A')).fetchone()
        reviewed = {entry['id']:entry for entry in loads(body)['annotation_reviews']}
    assert reviewed[first]['operation_id']=='confirm-threshold-again'
    assert reviewed[second]['operation_id']=='confirm-retry'


@pytest.mark.parametrize('when',['draft','approved','approved-planning'])
def test_missing_annotation_confirmation_requires_review(client, when):
    from copy import deepcopy
    from test_engineering_stage_contracts import APPROVED

    owner = scope(client)
    planning = when=='approved-planning'
    target, field = ('background','detail') if planning else ('R1','description')
    root = {**node('A'),'kind':'init'} if planning else node('A')
    define(client,owner,[root,node('Independent'),node('B',['A'])])
    run = start(client,owner)
    service = client.app.state.stage_workflows

    def execute(context):
        artifact = deepcopy(APPROVED['init']) if context['kind']=='init' else sample(context['node_id'])
        if context['annotations']:
            artifact['items'][0][field] = '超过 200 毫秒报告超时'
        return {'artifact':artifact}

    service.executor = execute
    run = ok(action(client,owner,run,'draft','execute'))
    child = {**owner,'conversation_id':run['stages'][0]['stage_session_id']}
    run = ok(action(client,child,run,'capture-reviewer-comment','annotate',
                    {'target':target,'comment':'写清阈值和单位','anchor':{'field':field}}))
    ident = run['stages'][0]['annotations'][0]['id']
    run = ok(action(client,owner,run,'revise-comment','execute',{'annotation_ids':[ident]}))
    proposed = run['stages'][0]['annotations'][0]
    confirmation = {'id':ident,'resolution_sha256':proposed['resolution_sha256']}
    run = ok(action(client,child,run,'confirm-original','confirm_annotation',confirmation))
    if when!='draft':
        run = ok(action(client,owner,run,'approve-a','approve'))
        run = ok(action(client,owner,run,'draft-independent','execute'))
        run = ok(action(client,owner,run,'approve-independent','approve'))

    with service.store.connect() as db:
        row = db.execute('SELECT * FROM stage_workflow_operations WHERE operation_id=?',('confirm-original',)).fetchone()
        db.execute('DELETE FROM stage_workflow_operations WHERE operation_id=?',('confirm-original',))
    path = ROOT+'/runs/'+run['id']
    current = ok(client.get(path,params=owner))
    if when=='draft':
        assert current['stages'][0]['annotations'][0]['status']=='proposed'
        assert action(client,owner,current,'approve-with-missing-review','approve').status_code==409
        run = ok(action(client,child,current,'confirm-again','confirm_annotation',confirmation))
        with service.store.connect() as db:
            replacement = db.execute('SELECT request_sha256 FROM stage_workflow_operations WHERE operation_id=?',
                                     ('capture-reviewer-comment',)).fetchone()[0]
            previous = db.execute('SELECT request_sha256 FROM stage_workflow_operations WHERE operation_id=?',
                                  ('confirm-again',)).fetchone()[0]
            db.execute('UPDATE stage_workflow_operations SET request_sha256=? WHERE operation_id=?',
                       (replacement,'confirm-again'))
        assert ok(client.get(path,params=owner))['stages'][0]['annotations'][0]['status']=='proposed'
        assert action(client,owner,run,'approve-with-other-request','approve').status_code==409
        with service.store.connect() as db:
            db.execute('UPDATE stage_workflow_operations SET request_sha256=? WHERE operation_id=?',
                       (previous,'confirm-again'))
            saved = service._run(db,owner['project_id'],owner['conversation_id'],run['id'])
            saved['stages'][0]['annotations'][0]['comment'] = '改写后的要求'
            service._save(db,saved)
        wrong_comment = ok(client.get(path,params=owner))
        assert wrong_comment['stages'][0]['annotations'][0]['status']=='proposed'
        assert action(client,owner,wrong_comment,'approve-with-other-comment','approve').status_code==409
        with service.store.connect() as db:
            saved = service._run(db,owner['project_id'],owner['conversation_id'],run['id'])
            stage = saved['stages'][0]
            stage['annotations'][0]['comment'] = proposed['comment']
            event = next(e for e in stage['log'] if e.get('operation_id')=='confirm-again')
            event['annotation_review']['id'] = 'different-note'
            service._save(db,saved)
        wrong_event = ok(client.get(path,params=owner))
        assert wrong_event['stages'][0]['annotations'][0]['status']=='proposed'
        assert action(client,owner,wrong_event,'approve-with-other-event','approve').status_code==409
        with service.store.connect() as db:
            saved = service._run(db,owner['project_id'],owner['conversation_id'],run['id'])
            stage = saved['stages'][0]
            # Earlier copies wrote the confirmation event without the audit details.
            stage['annotations'][0].pop('confirmation_revision')
            next(e for e in stage['log'] if e.get('operation_id')=='confirm-again').pop('annotation_review')
            service._save(db,saved)
        run = ok(client.get(path,params=owner))
        assert run['stages'][0]['annotations'][0]['status']=='applied'
        assert ok(action(client,owner,run,'approve-after-confirming','approve'))['active_node_id']=='Independent'
        return

    assert [item['node_id'] for item in current['approval_recheck']]==['A','B']
    assert current['approval_recheck'][0]['reason']=='approval_unverified'
    withheld = action(client,owner,current,'use-incomplete-approval','execute')
    assert withheld.status_code==409 and '批注确认' in withheld.text
    with service.store.connect() as db:
        db.execute('INSERT INTO stage_workflow_operations VALUES (?,?,?,?,?)',tuple(row))
    restored = ok(client.get(path,params=owner))
    assert restored==run
    with service.store.connect() as db:
        db.execute('DELETE FROM stage_workflow_operations WHERE operation_id=?',('confirm-original',))
    actor = {**owner,'conversation_id':run['stages'][2]['stage_session_id']}
    restarted = ok(action(client,actor,current,'reopen-unconfirmed','revise',
                    {'recheck_stale':True,'recheck_sha256':current['approval_recheck_sha256']}))
    assert restarted['active_node_id']=='A' and restarted['stages'][1]==run['stages'][1]
    pending, = restarted['stages'][0]['annotations']
    assert pending['id']==ident and pending['status']=='carried' and pending['comment']==proposed['comment']
    previous = ok(client.get(ROOT,params=child))['historical_stage']
    assert previous['annotations']==run['stages'][0]['annotations']
    current_child = {**owner,'conversation_id':restarted['stages'][0]['stage_session_id']}
    restarted = ok(action(client,owner,restarted,'build-reopened-draft','execute'))
    assert action(client,owner,restarted,'skip-reopened-review','approve').status_code==409
    restarted = ok(action(client,current_child,restarted,'bind-current-review','reanchor_annotation',
                          {'id':ident,'target':target,'field':field}))
    restarted = ok(action(client,owner,restarted,'update-reopened-draft','execute',{'annotation_ids':[ident]}))
    restarted = ok(action(client,current_child,restarted,'confirm-reopened-draft','confirm_annotation',confirmation))
    restarted = ok(action(client,owner,restarted,'approve-reopened-draft','approve'))
    assert restarted['active_node_id']=='B' and restarted['stages'][1]==run['stages'][1]


def test_transition_receipts_are_scoped_and_keep_the_original_target(client):
    owner=scope(client,'Durable transitions')
    service=client.app.state.stage_workflows
    service.executor=lambda _: {'artifact':sample('Verified fixture')}
    define(client,owner,[node('A'),node('B',['A'])])
    def read(op,scope=owner):
        return client.get(ROOT+'/transition-receipts/'+op,params=scope)
    assert read('original-start').status_code==404
    run=start(client,owner,op='original-start')
    source=run['stages'][0]['stage_session_id']
    beginning=ok(read('original-start'))
    assert beginning['kind']=='start' and beginning['source_node_id'] is None
    assert beginning['target']['stage_session_id']==source and beginning['target_current'] and not beginning['target_historical']
    child={**owner,'conversation_id':source}
    assert read('original-start',child).status_code==404
    outsider={**owner,'conversation_id':ok(client.post('/api/conversations',json={
        'project_id':owner['project_id'],'operation_id':'independent-parent'}))['conversation_ref']['id']}
    assert read('original-start',outsider).status_code==404
    run=ok(action(client,owner,run,'execute-a','execute'))
    assert read('execute-a').status_code==404
    failed=action(client,owner,run,'stale-confirm','approve',expected_revision=run['revision']-1)
    assert failed.status_code==409 and read('stale-confirm').status_code==404
    approved=ok(action(client,owner,run,'approve-a','approve'))
    original=ok(read('approve-a'))
    assert original['source_stage_session_id']==source and original['run_revision']==approved['revision']
    assert original['target']['stage_session_id']==approved['stages'][1]['stage_session_id'] and original['target_current']
    revised=ok(action(client,child,approved,'revise-a','revise',{'text':'Update the basis'},node_id='A'))
    revised_a=ok(read('revise-a',child))
    assert read('revise-a').status_code==404
    assert revised_a['source_stage_session_id']==source and revised_a['target']['stage_session_id']==revised['stages'][0]['stage_session_id']
    assert ok(read('original-start'))=={**beginning,'target_current':False,'target_historical':True}
    assert ok(read('approve-a'))=={**original,'target_current':False,'target_historical':True}
    destination={**owner,'conversation_id':original['target']['stage_session_id']}
    assert ok(client.get(ROOT,params=destination))['historical_stage']['stage_session_id']==destination['conversation_id']
    assert start(client,owner,op='original-start')==revised
    run=ok(action(client,owner,revised,'execute-a-again','execute'))
    run=ok(action(client,owner,run,'approve-a-again','approve'))
    run=ok(action(client,owner,run,'execute-b','execute'))
    completed=ok(action(client,owner,run,'approve-b','approve'))
    final=ok(read('approve-b'))
    assert final['target'] is None and final['target_current'] and not final['target_historical'] and completed['status']=='completed'
    assert ok(read('approve-b'))==final
    assert ok(client.get(ROOT+'/runs/'+run['id'],params=owner))==completed
    with service.store.connect() as db:
        db.execute("UPDATE conversation_threads SET deleted_at='2026-11-26T15:00:00Z' WHERE conversation_id=?",
                   (destination['conversation_id'],))
    assert client.get(ROOT,params=destination).status_code==404
    assert ok(read('approve-a'))=={**original,'target_current':False,'target_historical':False}


@pytest.mark.parametrize('fault', [
    'upstream-snapshot','upstream-decision','historical-upstream','destination-input','unrelated-branch',
])
def test_intermediate_approval_resume_revalidates_its_route(client, fault):
    owner = scope(client)
    service = client.app.state.stage_workflows
    service.executor = lambda context: {'artifact':sample(context['node_id'])}
    depends_on_a = fault not in ('destination-input','unrelated-branch')
    define(client,owner,[node('A'),node('B',['A'] if depends_on_a else []),
                         node('C',['B'] if fault=='unrelated-branch' else ['A','B'])])
    run = start(client,owner)
    for name in ('A','B'):
        run = ok(action(client,owner,run,'make-'+name,'execute'))
        run = ok(action(client,owner,run,'approve-'+name,'approve'))
    receipt_path = ROOT+'/transition-receipts/approve-B'
    receipt = ok(client.get(receipt_path,params=owner))
    assert receipt['target_current'] and receipt['target']['node_id']=='C'
    if fault=='historical-upstream':
        child = {**owner,'conversation_id':run['stages'][0]['stage_session_id']}
        run = ok(action(client,child,run,'revise-A','revise',{'text':'调整 A 的前置条件'},node_id='A'))
        receipt = ok(client.get(receipt_path,params=owner))
        assert receipt['target_historical'] and not receipt['target_current']
    destination = {**owner,'conversation_id':receipt['target']['stage_session_id'],
                   'approval_operation_id':'approve-B','approval_view':'historical' if fault=='historical-upstream' else 'active'}
    eligible = ok(client.get(ROOT,params=destination))
    with service.store.connect() as db:
        if fault=='upstream-decision':
            db.execute("UPDATE stage_workflow_operations SET completed=0 WHERE operation_id='approve-A'")
        else:
            saved = db.execute("SELECT * FROM stage_workflow_approvals WHERE run_id=? AND node_id='A'",(run['id'],)).fetchone()
            db.execute("DELETE FROM stage_workflow_approvals WHERE run_id=? AND node_id='A'",(run['id'],))
    blocked = ok(client.get(receipt_path,params=owner))
    if fault=='unrelated-branch':
        assert blocked==receipt
        assert client.get(ROOT,params=destination).status_code==200
    else:
        assert blocked=={**receipt,'target_current':False,'target_historical':False,'review_required':True}
        denied = client.get(ROOT,params=destination)
        assert denied.status_code==409 and denied.json()['error']['code']=='WORKFLOW_APPROVAL_REVIEW_REQUIRED'
    with service.store.connect() as db:
        if fault=='upstream-decision':
            db.execute("UPDATE stage_workflow_operations SET completed=1 WHERE operation_id='approve-A'")
        else:
            db.execute('INSERT INTO stage_workflow_approvals VALUES (?,?,?,?)',tuple(saved))
        assert db.execute("SELECT COUNT(*) FROM stage_workflow_operations WHERE operation_id='approve-B'").fetchone()[0]==1
    assert ok(client.get(receipt_path,params=owner))==receipt
    assert ok(client.get(ROOT,params=destination))==eligible


def test_guarded_approval_navigation_binds_target_and_requested_view(client):
    owner = scope(client)
    service = client.app.state.stage_workflows
    service.executor = lambda context: {'artifact':sample(context['node_id'])}
    define(client,owner,[node('A'),node('B',['A']),node('C',['B']),node('D',['C'])])
    run = start(client,owner)
    for name in ('A','B'):
        run = ok(action(client,owner,run,'make-'+name,'execute'))
        run = ok(action(client,owner,run,'approve-'+name,'approve'))
    destination = {**owner,'conversation_id':run['stages'][2]['stage_session_id'],'approval_operation_id':'approve-B'}
    allowed = ok(client.get(ROOT,params=destination))
    assert allowed['runs'][0]['active_node_id']=='C' and not allowed['historical_stage']
    for invalid in ({'approval_operation_id':'approve-A'},{'approval_operation_id':'run'},owner):
        assert client.get(ROOT,params={**destination,**invalid}).status_code==404
    run = ok(action(client,owner,run,'make-C','execute'))
    run = ok(action(client,owner,run,'approve-C','approve'))
    denied = client.get(ROOT,params=destination)
    assert denied.status_code==409 and denied.json()['error']['code']=='WORKFLOW_APPROVAL_DESTINATION_CHANGED'
    assert ok(client.get(ROOT,params={**destination,'approval_view':'current'}))['runs'][0]['active_node_id']=='D'
    source = {**owner,'conversation_id':run['stages'][1]['stage_session_id']}
    ok(action(client,source,run,'revise-B-route','revise',{'text':'重新查证'},node_id='B'))
    assert client.get(ROOT,params={**destination,'approval_view':'current'}).status_code==409
    archived = ok(client.get(ROOT,params={**destination,'approval_view':'historical'}))['historical_stage']
    assert archived['node_id']=='C' and archived['stage_session_id']==destination['conversation_id']


def test_company_routing_changes_new_default_preserving_existing_snapshot(client):
    from packages.dynamic_workflow.kernel_settings import set_company
    owner = scope(client)
    service = client.app.state.stage_workflows
    normal = start(client,owner,'default','normal')
    assert {n['kernel'] for n in normal['definition']['nodes']}=={'opencode'}
    set_company(service.data_dir,0,True)
    current = ok(client.get(ROOT,params=owner))['definitions'][0]
    assert {n['kernel'] for n in current['nodes']}=={'claude-code'}
    assert client.post(ROOT+'/runs',json={**owner,'definition_id':'default','operation_id':'stale-default',
                      'expected_definition_revision':normal['definition']['revision']}).status_code==409
    company = start(client,owner,'default','company')
    assert {s['config']['kernel'] for s in company['stages']}=={'claude-code'}
    assert ok(client.get(ROOT+'/runs/'+normal['id'],params=owner))['definition']==normal['definition']


def test_exact_build_recipe_and_latest_outputs_required():
    from packages.domain.tasks import digest
    from packages.dynamic_workflow.stage_assertions import count_complete_design_items
    recipe={'image_id':'sha256:'+'a'*64,'argv':['make','test'],'timeout_seconds':80,'outputs':['out/test.bin']}
    approved={'design':{'items':[{'id':'D1','build':recipe}]}}
    file={'id':'f','kind':'file','path':'out/test.bin','sha256':'e'*64}
    close={'id':'d','kind':'design_item','design_id':'D1','file_refs':['f']}
    build={'id':'b','kind':'build','design_id':'D1','status':'passed','exit_code':0,'descriptor_sha256':digest(recipe),
           'image_id':recipe['image_id'],'argv_sha256':digest(recipe['argv']),'file_refs':['f'],
           'source_manifest_sha256':digest([]),'source_files':[],
           'outputs':[{k:file[k] for k in ['id','path','sha256']}]}
    assert not StageRuns._build_issues(approved,[file,close,build])
    designs=approved['design']['items']
    assert count_complete_design_items(designs,[file,close,build])==1
    for mutation in [{'descriptor_sha256':'0'*64},{'image_id':'sha256:'+'0'*64},{'argv_sha256':'1'*64},
                     {'outputs':[]},{'file_refs':[]},{'exit_code':1},{'status':'failed'}]:
        assert StageRuns._build_issues(approved,[file,close,build,{**build,**mutation}])
        assert count_complete_design_items(designs,[file,close,build,{**build,**mutation}])==0
    assert StageRuns._build_issues(approved,[file,{**close,'file_refs':['unrelated']},build])
    assert StageRuns._build_issues(approved,[file,close])
    changed_source = [['src/data.txt','1'*64]]
    assert StageRuns._build_issues(approved,[file,close,{**build,'source_files':changed_source,
                        'source_manifest_sha256':digest(changed_source)}])
    compiled = {**build,'source_files':changed_source,'source_manifest_sha256':digest(changed_source)}
    upstream = {'id':'source','kind':'file','path':'src/data.txt','sha256':'1'*64}
    assert count_complete_design_items(designs,[file,close,compiled],[upstream])==1
    changed = {**upstream,'id':'altered','path':'src/DATA.txt','sha256':'2'*64}
    assert StageRuns._build_issues(approved,[file,close,compiled,changed],[upstream])
    assert count_complete_design_items(designs,[file,close,compiled,changed],[upstream])==0


def move_workflow_test_session(client, session, destination, operation):
    header = client.app.state.conversation_threads.metadata_header(session)
    return ok(client.post('/api/conversations/'+session+'/organization',json={
        'target_project_id':destination,'action':'move','operation_id':operation,'source':header['source'],
        'expected_revision':header['organization']['revision'],
    }))


def test_closed_workflow_rechecks_used_approval_conversation_scope(client):
    owner, outside = scope(client), scope(client,'Separate project')
    client.app.state.stage_workflows.executor = lambda context: {'artifact':sample(context['node_id'])}
    define(client,owner,[node('A'),node('B',['A'])])
    run = start(client,owner)
    for name in ('A','B'):
        run = ok(action(client,owner,run,'make-'+name,'execute'))
        run = ok(action(client,owner,run,'approve-'+name,'approve'))
    receipt_path = ROOT+'/transition-receipts/approve-B'
    receipt = ok(client.get(receipt_path,params=owner))
    source = run['stages'][0]['stage_session_id']
    move_workflow_test_session(client,source,outside['project_id'],'move-used-approval')
    projected = ok(client.get(ROOT+'/runs/'+run['id'],params=owner))
    assert projected['revision']==run['revision'] and projected['status']=='needs_recheck'
    assert [(row['node_id'],row['reason']) for row in projected['approval_recheck']]==[
        ('A','unavailable'),('B','downstream')]
    assert ok(client.get(receipt_path,params=owner))=={**receipt,'target_current':False,'review_required':True}
    move_workflow_test_session(client,source,owner['project_id'],'restore-used-approval')
    assert ok(client.get(ROOT+'/runs/'+run['id'],params=owner))==run
    assert ok(client.get(receipt_path,params=owner))==receipt


@pytest.mark.parametrize('hidden_node',['A','B'],ids=['indirect','direct'])
def test_unavailable_workflow_input_blocks_execute_dialogue_and_approval(client, hidden_node):
    owner = scope(client)
    outside = scope(client,'Separate project')
    define(client,owner,[node('A'),node('B',['A']),node('S'),node('C',['B'])])
    run = start(client,owner)
    service = client.app.state.stage_workflows
    executions, questions = [], []

    def execute(context):
        executions.append((context['node_id'],context['operation_id'],set(context['inputs'])))
        return {'artifact':sample(context['node_id'])}

    service.executor = execute
    service.dialogue_executor = lambda context: questions.append(context) or '独立说明'
    for ident in ('A','B','S'):
        run = ok(action(client,owner,run,'execute-'+ident,'execute'))
        run = ok(action(client,owner,run,'approve-'+ident,'approve'))
    ready = ok(action(client,owner,run,'review-C','execute'))
    visible = {stage['node_id']:stage for stage in ready['stages']}
    child = {**owner,'conversation_id':visible['C']['stage_session_id']}
    move_workflow_test_session(client,visible['S']['stage_session_id'],outside['project_id'],'outside-unrelated')
    clean_scope = ok(client.get(ROOT+'/runs/'+run['id'],params=owner))
    assert not clean_scope['stages'][-1]['approval_issues']
    moved = visible[hidden_node]['stage_session_id']
    move_workflow_test_session(client,moved,outside['project_id'],'outside-required')

    refused_run = action(client,owner,ready,'blocked-execute','execute')
    dialogue_url = ROOT+'/runs/'+ready['id']+'/dialogue'
    refused_ask = client.post(dialogue_url,json={**child,'node_id':'C','operation_id':'blocked-dialogue','question':'说明上游依据'})
    review = ok(client.get(ROOT+'/runs/'+ready['id'],params=owner))
    refused_close = action(client,owner,review,'blocked-approval','approve')
    assert [item.status_code for item in (refused_run,refused_ask,refused_close)]==[409,409,409]
    assert all(f'「审核 {hidden_node}」审核会话已不可访问' in item.text for item in (refused_run,refused_ask,refused_close))
    assert len(executions)==4 and not questions
    blocked = ok(client.get(ROOT+'/runs/'+ready['id'],params=owner))
    assert blocked['revision']==ready['revision'] and blocked['stages'][-1]['operation_id']=='review-C'
    assert any(hidden_node in issue for issue in blocked['stages'][-1]['approval_issues'])
    replay = ok(action(client,owner,run,'review-C','execute'))
    assert replay['stages'][-1]['operation_id']=='review-C' and len(executions)==4

    move_workflow_test_session(client,moved,owner['project_id'],'restore-required')
    restored = ok(client.get(ROOT+'/runs/'+ready['id'],params=owner))
    assert not restored['stages'][-1]['approval_issues']
    assert restored['stages'][-1]['artifact']==ready['stages'][-1]['artifact']
    assert ok(action(client,owner,restored,'approve-original','approve'))['status']=='completed'
    assert executions[-1]==('C','review-C',{'B'}) and len(executions)==4


def test_workflow_scope_change_during_execution_preserves_original_attempt(client):
    owner = scope(client)
    outside = scope(client,'Other project')
    define(client,owner,[node('A'),node('B',['A'])])
    run = start(client,owner)
    service = client.app.state.stage_workflows
    service.executor = lambda _: {'artifact':sample('上游原成果')}
    run = ok(action(client,owner,run,'produce-A','execute'))
    run = ok(action(client,owner,run,'approve-A','approve'))
    source = run['stages'][0]['stage_session_id']
    entered, release = Event(), Event()
    inputs = []

    def execute(context):
        inputs.append(context['inputs'])
        entered.set()
        assert release.wait(20)
        return {'artifact':sample('原执行完成')}

    service.executor = execute
    with ThreadPoolExecutor(max_workers=1) as pool:
        attempt = pool.submit(action,client,owner,run,'running-once','execute')
        try:
            assert entered.wait(20)
            move_workflow_test_session(client,source,outside['project_id'],'move-after-dispatch')
        finally:
            release.set()
        review = ok(attempt.result(timeout=20))
    stage = review['stages'][-1]
    assert stage['status']=='review' and stage['operation_id']=='running-once'
    assert '不可访问' in '\n'.join(stage['approval_issues'])
    assert stage['artifact']==sample('原执行完成')
    assert action(client,owner,review,'reject-unavailable-source','approve').status_code==409
    move_workflow_test_session(client,source,owner['project_id'],'restore-after-run')
    restored = ok(client.get(ROOT+'/runs/'+run['id'],params=owner))
    assert not restored['stages'][-1]['approval_issues']
    done = ok(action(client,owner,restored,'approve-once','approve'))
    assert done['status']=='completed' and done['stages'][-1]['operation_id']=='running-once'
    assert inputs==[{'A':sample('上游原成果')}]


def test_manual_workflow_observation_requires_the_original_case_scope(client):
    from copy import deepcopy
    from test_engineering_stage_contracts import APPROVED

    owner = scope(client)
    outside = scope(client,'Other project')
    define(client,owner,[{**node('C'),'kind':'cases'}, {**node('T',['C']),'kind':'testing'}])
    run = start(client,owner)
    artifact = deepcopy(APPROVED['cases'])
    case = artifact['items'][0]
    case.pop('acceptance_refs',None)
    case.update(requirement_ids=[],coverage=['runtime'],coverage_refs=[{'coverage':'runtime','action_id':'observe'}])
    client.app.state.stage_workflows.executor = lambda _: {'artifact':artifact}
    run = ok(action(client,owner,run,'prepare-cases','execute'))
    run = ok(action(client,owner,run,'approve-cases','approve'))
    original = run['stages'][0]['stage_session_id']
    child = {**owner,'conversation_id':run['stages'][1]['stage_session_id']}
    observed = {'case_id':case['id'],'action_id':'observe','status':'passed','environment':'受控装置','observation':'正常启动'}
    move_workflow_test_session(client,original,outside['project_id'],'hide-manual-case')
    response = action(client,child,run,'unavailable-observation','record_manual_check',observed)
    assert response.status_code==409 and '「审核 C」审核会话已不可访问' in response.text
    waiting = ok(client.get(ROOT+'/runs/'+run['id'],params=child))
    assert waiting['stages'][-1]['status']=='ready' and not waiting['stages'][-1]['verified_evidence']
    blocker = waiting['stages'][-1]['input_scope_issue']
    assert blocker['source_name']=='审核 C' and '审核会话已不可访问' in blocker['message']
    assert waiting['revision']==run['revision']
    move_workflow_test_session(client,original,owner['project_id'],'restore-manual-case')
    restored = ok(client.get(ROOT+'/runs/'+run['id'],params=child))
    assert 'input_scope_issue' not in restored['stages'][-1] and restored['revision']==waiting['revision']
    checked = ok(action(client,child,restored,'original-observation','record_manual_check',observed))
    receipt, = checked['stages'][-1]['verified_evidence']
    assert receipt['input_versions']['C']['stage_session_id']==original
    assert receipt['operation_id']=='original-observation'
    assert ok(action(client,owner,checked,'approve-original-observation','approve'))['status']=='completed'


@pytest.mark.parametrize('replace_unverified',[False,True],ids=['stale-inputs','unverified-result'])
def test_manual_only_stale_draft_requires_all_observations_for_the_new_approval(client,monkeypatch,replace_unverified):
    from copy import deepcopy
    from test_engineering_stage_contracts import APPROVED, add_log_acceptance

    owner = scope(client)
    define(client,owner,[{**node('C'),'kind':'cases'}, {**node('T',['C']),'kind':'testing'},node('Z',['T'])])
    run = start(client,owner)
    artifact = deepcopy(APPROVED['cases'])
    case, = artifact['items']
    add_log_acceptance(case)
    case['acceptance_refs'] = []
    case.update(requirement_ids=[],coverage=['runtime'],coverage_refs=[{'coverage':'runtime','action_id':'observe'}])
    store = client.app.state.stage_workflows
    executions = []

    def execute(context):
        executions.append(context['kind'])
        return {'artifact':artifact}

    store.executor = execute
    run = ok(action(client,owner,run,'initial-cases','execute'))
    run = ok(action(client,owner,run,'initial-approval','approve'))
    original = run['stages'][0]
    child = {**owner,'conversation_id':run['stages'][1]['stage_session_id']}

    def observe(current, op, check):
        return ok(action(client,child,current,op,'record_manual_check',{
            'case_id':case['id'],'action_id':check,'status':'passed','environment':'受控装置',
            'observation':'本次装置观察 '+op,
        }))

    run = observe(run,'old-observe','observe')
    run = observe(run,'old-log','boot-log')
    old_results = run['stages'][1]['verified_evidence']
    assert not run['stages'][1]['approval_issues']
    with monkeypatch.context() as legacy:
        legacy.setattr(StageRuns,'_dependent_stages',staticmethod(lambda nodes,index:[index]))
        source = {**owner,'conversation_id':original['stage_session_id']}
        run = ok(action(client,source,run,'legacy-edit-cases','revise',{'text':'复核测试规程'},node_id='C'))
        run = ok(action(client,owner,run,'current-cases','execute'))
        run = ok(action(client,owner,run,'current-approval','approve'))
    assert action(client,owner,run,'old-test-signoff','approve').status_code==409

    run = observe(run,'new-observe','observe')
    draft = run['stages'][1]
    assert draft['stage_session_id']==child['conversation_id']
    assert draft['operation_id']=='new-observe'
    assert draft['verified_evidence'][:2]==old_results
    assert draft['artifact']['items'][0]['status']=='not_run'
    assert draft['artifact']['items'][0]['evidence_refs']==[draft['verified_evidence'][-1]['id']]
    assert action(client,owner,run,'partial-new-signoff','approve').status_code==409

    run = observe(run,'new-log','boot-log')
    last_observation = 'new-log'
    if replace_unverified:
        with store.store.connect() as db:
            changed = store._run(db,owner['project_id'],owner['conversation_id'],run['id'])
            changed['stages'][1]['artifact']['summary'] = '与观测不符的结果'
            store._save(db,changed)
        assert action(client,owner,changed,'invalid-manual-signoff','approve').status_code==409
        run = observe(changed,'restore-log','boot-log')
        assert run['stages'][1]['artifact']['summary'] != '与观测不符的结果'
        assert run['stages'][1]['operation_id']=='restore-log'
        last_observation = 'restore-log'
    finished = ok(action(client,owner,run,'valid-new-signoff','approve'))
    assert finished['active_node_id']=='Z' and executions==['cases','cases']
    approved = finished['stages'][1]
    with store.store.connect() as db:
        snapshot = store._approval_snapshot(db,run['id'],approved)
    assert [r['operation_id'] for r in snapshot['verified_evidence']]==['new-observe',last_observation]
    assert all(r['input_versions']['C']['approval_sha256']==finished['stages'][0]['approval_sha256']
               for r in snapshot['verified_evidence'])


@pytest.mark.parametrize('method',['file','suite'])
def test_automatic_result_cannot_reuse_a_receipt_from_an_older_upstream_approval(client,monkeypatch,method):
    from copy import deepcopy

    from packages.dynamic_workflow import stage_suite, stage_workspace as workspace
    from packages.dynamic_workflow.stage_contracts import SCENARIO_V4_CONTRACT_VERSION
    from test_engineering_stage_contracts import APPROVED

    owner = scope(client)
    define(client,owner,[{**node('C'),'kind':'cases'},
                          {**node('T',['C']),'kind':'testing','capabilities':{'tools':['run_check']}},
                          node('Z',['T'])])
    run = start(client,owner,stored_version=SCENARIO_V4_CONTRACT_VERSION if method=='file' else None)
    service = client.app.state.stage_workflows
    artifact = deepcopy(APPROVED['cases'])
    case, = artifact['items']
    case.update(requirement_ids=[],coverage=['runtime'])
    if method=='file':
        case['actions'] = [{'id':'check','method':'text_equals','path':'probe.txt','expected':'ready'}]
    else:
        image = 'sha256:'+'1'*64
        case['actions'] = [{'id':'check','method':'container_suite','argv':['./probe'],'image_id':image,
                            'timeout_seconds':15,'expected_output':'ready'}]
        case['coverage_refs'] = [{'coverage':'runtime','action_id':'check'}]
        monkeypatch.setattr(stage_suite,'_admin',lambda:('/usr/bin/docker',image))
        monkeypatch.setattr(stage_suite,'_image',lambda *_:None)
        monkeypatch.setattr(stage_suite,'_owned_cleanup',lambda *_:True)
        monkeypatch.setattr(stage_suite,'_capture_cli',lambda *_,**kw:stage_suite._Captured(0,b'ready',None,False,b'',False))
    executed, supplied = [], {}
    old = None

    def executor(context):
        nonlocal old
        if context['kind']=='cases':
            return {'artifact':artifact}
        op = context['operation_id']
        supplied[op] = [r['id'] for r in context['prior_evidence'] if r['kind']=='check']
        synthetic = []
        if op in ('first-test','fresh-test'):
            if method=='file':
                if not workspace.file_list(context):
                    workspace.file_write(context,'probe.txt','ready','')
                observed = workspace.check(context,'TC-1','probe.txt','text_equals','ready')
            else:
                observed = stage_suite.run_suite(context,'TC-1',['./probe'],15)
            executed.append(observed['id'])
            if old is None:
                old = observed
        elif op=='clone-test':
            observed = {**old,'id':'unobserved-claim'}
            synthetic.append(observed)
        else:
            observed = old
        output = deepcopy(APPROVED['testing'])
        output['items'][0].update(status='passed',evidence_refs=[observed['id']],rework=[])
        return {'artifact':output,'verified_evidence':[*workspace.operation_receipts(context),*synthetic]}

    service.executor = executor
    run = ok(action(client,owner,run,'first-cases','execute'))
    run = ok(action(client,owner,run,'first-cases-approval','approve'))
    source_stage = run['stages'][0]
    run = ok(action(client,owner,run,'first-test','execute'))
    original = run['stages'][1]
    assert not original['approval_issues']
    run = ok(action(client,owner,run,'same-basis-summary','execute'))
    assert not run['stages'][1]['approval_issues'] and supplied['same-basis-summary']==[old['id']]
    assert executed==[old['id']]
    with monkeypatch.context() as legacy:
        legacy.setattr(StageRuns,'_dependent_stages',staticmethod(lambda nodes,index:[index]))
        source = {**owner,'conversation_id':source_stage['stage_session_id']}
        run = ok(action(client,source,run,'legacy-revise','revise',{'text':'用例重新审核'},node_id='C'))
        run = ok(action(client,owner,run,'current-cases','execute'))
        run = ok(action(client,owner,run,'current-cases-approval','approve'))
    assert run['stages'][0]['artifact']==source_stage['artifact']
    assert run['stages'][0]['approval_sha256']!=source_stage['approval_sha256']

    run = ok(action(client,owner,run,'copy-old-check','execute'))
    blocked = action(client,owner,run,'bad-test-approval','approve')
    assert blocked.status_code==409 and '本轮上游审批' in blocked.text,(blocked.status_code,blocked.text[:600])
    assert supplied['copy-old-check']==[] and executed==[old['id']]
    path = f"{ROOT}/runs/{run['id']}"
    assert client.get(ROOT+'/transition-receipts/bad-test-approval',params=owner).status_code==404
    run = ok(client.get(path,params=owner))
    assert 'TC-1' in run['stages'][1]['test_input_issues']
    assert run['active_node_id']=='T'
    assert run['stages'][1]['stage_session_id']==original['stage_session_id']
    assert run['stages'][1]['verified_evidence'][:len(original['verified_evidence'])]==original['verified_evidence']
    assert any(row['id']==old['id'] for row in ok(client.get(path+'/stages/T/execution-record',params={
        **owner,'conversation_id':original['stage_session_id'],'operation_id':'first-test'}))['evidence'])

    run = ok(action(client,owner,run,'clone-test','execute'))
    assert action(client,owner,run,'forged-test-approval','approve').status_code==409
    assert supplied['clone-test']==[] and executed==[old['id']]
    run = ok(action(client,owner,run,'fresh-test','execute'))
    assert not run['stages'][1]['approval_issues'] and 'test_input_issues' not in run['stages'][1]
    finished = ok(action(client,owner,run,'current-test-approval','approve'))
    assert finished['active_node_id']=='Z' and len(executed)==2
    with service.store.connect() as db:
        snapshot = service._approval_snapshot(db,run['id'],finished['stages'][1])
    assert [r['id'] for r in snapshot['verified_evidence'] if r['kind']=='check']==[executed[-1]]


@pytest.mark.parametrize('mode',['old-check','old-legacy-check','missing-check','legacy-valid','downstream-use'])
def test_issued_delivery_checks_the_original_automatic_test_receipt(client,monkeypatch,tmp_path,mode):
    from copy import deepcopy
    from io import BytesIO
    from zipfile import ZipFile
    from packages.domain.tasks import canonical, digest
    from packages.dynamic_workflow import stage_workspace as workspace
    from packages.dynamic_workflow.stage_contracts import SCENARIO_V4_CONTRACT_VERSION
    from test_engineering_stage_contracts import APPROVED

    owner = scope(client)
    define(client,owner,[node('I'),{**node('C'),'kind':'cases'},
                          {**node('T',['C']),'kind':'testing'}, {**node('D',['T']),'kind':'delivery'}])
    run = start(client,owner,stored_version=SCENARIO_V4_CONTRACT_VERSION)
    service = client.app.state.stage_workflows
    automatic = {}

    def execute(ctx):
        if ctx['kind']=='custom':
            return {'artifact':sample('独立审批')}
        artifact = deepcopy(APPROVED[ctx['kind']])
        item, = artifact['items']
        op = ctx['operation_id']
        if ctx['kind']=='cases':
            item.update(requirement_ids=[],coverage=['runtime'],actions=[
                {'id':'check','method':'text_equals','path':'status.txt','expected':'ready'}])
        elif ctx['kind']=='testing':
            if op in ('legacy-summary','valid-summary'):
                receipt = automatic['first-check']
            else:
                workspace.file_write(ctx,'status.txt','ready','')
                receipt = workspace.check(ctx,'TC-1','status.txt','text_equals','ready')
                automatic[op] = receipt
            item.update(status='passed',evidence_refs=[receipt['id']],rework=[])
        else:
            written = workspace.file_write(ctx,'release/status.txt','ready','')
            item.update(path=written['path'],sha256=written['sha256'])
        return {'artifact':artifact,'verified_evidence':workspace.operation_receipts(ctx)}

    def run_action(current, op, name, payload=None):
        return ok(action(client,owner,current,op,name,payload))

    def make_inputs_legacy(current, operations):
        with service.store.connect() as db:
            stored = service._run(db,owner['project_id'],owner['conversation_id'],current['id'])
            for event in stored['stages'][2]['log']:
                if event['event']=='started' and event['operation_id'] in operations:
                    del event['input_versions']
            db.execute('UPDATE stage_workflow_runs SET body=?,sha256=? WHERE id=?',
                       (canonical(stored),digest(stored),current['id']))

    service.executor = execute
    for ident in ('I','C'):
        run = run_action(run,'prepare-'+ident,'execute')
        run = run_action(run,'approve-'+ident,'approve')
    old_case = run['stages'][1]
    run = run_action(run,'first-check','execute')
    assert not run['stages'][2]['approval_issues']

    older_approval = mode in ('old-check','old-legacy-check','downstream-use')
    with monkeypatch.context() as legacy:
        if older_approval:
            # Recreate a saved run from before dependent drafts were invalidated.
            legacy.setattr(StageRuns,'_dependent_stages',staticmethod(lambda nodes,index:[index]))
            child = {**owner,'conversation_id':old_case['stage_session_id']}
            run = ok(action(client,child,run,'revise-cases','revise',{'text':'重复批准同一用例'},node_id='C'))
            run = run_action(run,'new-cases','execute')
            run = run_action(run,'approve-new-cases','approve')
            assert run['stages'][1]['artifact']==old_case['artifact']
            assert run['stages'][1]['approval_sha256']!=old_case['approval_sha256']
        if older_approval or mode=='legacy-valid':
            # Recreate the old scope rule with the real original receipt and file checks.
            verify_checks = workspace.verified_check_receipts

            def verify_historical_receipt(data, scope, records, operations, *, require_latest=False, cases=None):
                if cases is None:
                    return verify_checks(data,scope,records,[*operations,'first-check'])
                return verify_checks(data,scope,records,[*operations,'first-check'],cases=cases)

            legacy.setattr(workspace,'verified_check_receipts',verify_historical_receipt)
            run = run_action(run,'legacy-summary' if older_approval else 'valid-summary','execute')
        if mode=='legacy-valid':
            make_inputs_legacy(run,{'first-check','valid-summary'})
        elif mode=='old-legacy-check':
            make_inputs_legacy(run,{'first-check'})
        run = run_action(run,'issue-test','approve')
        if mode!='downstream-use':
            run = run_action(run,'prepare-delivery','execute')
            run = run_action(run,'issue-delivery','approve')

    path = ROOT+'/runs/'+run['id']
    if mode=='downstream-use':
        blocked = action(client,owner,run,'consume-invalid-test','execute')
        assert blocked.status_code==409 and '原测试回执' in blocked.text
        active = ok(client.get(path,params=owner))
        assert active['active_node_id']=='D' and active['stages'][3]['status']=='ready'
        assert '原测试回执' in active['stages'][3]['input_scope_issue']['message']
        with service.store.connect() as db:
            assert not db.execute("SELECT 1 FROM stage_workflow_operations WHERE operation_id='consume-invalid-test'").fetchone()
        child = {**owner,'conversation_id':active['stages'][2]['stage_session_id']}
        run = ok(action(client,child,active,'request-retest','revise',{'text':'按当前审批复测'},node_id='T'))
        for ident in ('T','D'):
            run = run_action(run,'prepare-current-'+ident,'execute')
            run = run_action(run,'approve-current-'+ident,'approve')
        assert run['status']=='completed' and run['stages'][:2]==active['stages'][:2]
        return
    assert run['status']=='completed'
    original = run
    prefix = path+'/stages/D/'

    def delivery_scope(current):
        stage = current['stages'][-1]
        return {**owner,'conversation_id':stage['stage_session_id'],'approval_sha256':stage['approval_sha256']}

    issued = delivery_scope(run)
    (tmp_path/'old-release-identity.json').write_text(canonical({'run':original['id'],'query':issued,'owner':owner}))
    file_query = {**issued,'item_id':'PKG-1'}
    operations = ('delivery-receipt','delivery-bundle','delivery-bundle-reference')
    if mode=='legacy-valid':
        before = client.get(prefix+'delivery-bundle',params=issued)
        assert before.status_code==200, before.text[:600]
        (tmp_path/'healthy-legacy.zip').write_bytes(before.content)
        receipt = ok(client.get(prefix+'delivery-receipt',params=issued))
        tested, = [item for item in receipt['approvals'] if item['node_id']=='T']
        assert tested['input_binding']=='legacy_artifact_digest'
        test, = receipt['test_results']
        assert test['checks'][0]['receipt_id']==automatic['first-check']['id']
        test_scope = {**owner,'conversation_id':original['stages'][2]['stage_session_id']}
        run = ok(action(client,test_scope,run,'new-test-version','revise',{'text':'另行复测新版'},node_id='T'))
        assert run['active_node_id']=='T'
        assert client.get(prefix+'delivery-bundle',params=issued).content==before.content
        assert ok(client.get(prefix+'delivery-receipt',params=issued))==receipt
        return
    if mode=='missing-check':
        before = client.get(prefix+'delivery-bundle',params=issued)
        assert before.status_code==200, before.text[:600]
        (tmp_path/'healthy-pinned.zip').write_bytes(before.content)
        with workspace.ledger(service.data_dir) as db:
            stored = db.execute('SELECT * FROM receipts WHERE id=?',(automatic['first-check']['id'],)).fetchone()
            db.execute('DELETE FROM receipts WHERE id=?',(stored['id'],))

    statuses = [client.get(prefix+name,params=issued) for name in operations]
    assert [status.status_code for status in statuses]==[409,409,409]
    assert all('原测试回执' in status.text for status in statuses)
    review = ok(client.get(path,params=owner))
    assert review['status']=='needs_recheck'
    assert [(item['node_id'],item['reason']) for item in review['approval_recheck']]==[
        ('T','approval_unverified'),('D','downstream')]
    assert 'TC-1' in review['stages'][2]['test_input_issues']
    assert review['revision']==original['revision']
    old_receipt = ok(client.get(ROOT+'/transition-receipts/issue-delivery',params=owner))
    assert not old_receipt['target_current']
    assert client.get(prefix+'delivery-file',params=file_query).content==b'ready'
    execution = ok(client.get(path+'/stages/T/execution-record',params={
        **owner,'conversation_id':original['stages'][2]['stage_session_id'],'operation_id':'first-check'}))
    assert automatic['first-check']['id'] in [item['id'] for item in execution['evidence']]
    if mode=='missing-check':
        with workspace.ledger(service.data_dir) as db:
            db.execute('INSERT INTO receipts VALUES(?,?,?,?)',tuple(stored))
        assert client.get(prefix+'delivery-bundle',params=issued).content==before.content
        assert ok(client.get(path,params=owner))['status']=='completed'
        return

    run = ok(action(client,{**owner,'conversation_id':issued['conversation_id']},review,'reopen-tested-branch',
                    'revise',{'recheck_stale':True,'recheck_sha256':review['approval_recheck_sha256']},node_id='D'))
    assert run['active_node_id']=='T' and run['stages'][:2]==original['stages'][:2]
    for ident in ('T','D'):
        run = run_action(run,'recheck-'+ident,'execute')
        run = run_action(run,'approve-recheck-'+ident,'approve')
    assert run['status']=='completed' and run['stages'][:2]==original['stages'][:2]
    clean = delivery_scope(run)
    receipt = ok(client.get(prefix+'delivery-receipt',params=clean))
    assert receipt['test_results'][0]['checks'][0]['receipt_id']==automatic['recheck-T']['id']
    output = client.get(prefix+'delivery-bundle',params=clean)
    assert output.status_code==200
    with ZipFile(BytesIO(output.content)) as package:
        assert package.read('files/release/status.txt')==b'ready'
    assert client.get(prefix+'delivery-bundle',params=issued).status_code==409


@pytest.mark.parametrize('fault',['missing-case','missing-check','missing-manual'])
def test_issued_delivery_rejects_incomplete_test_coverage(client, monkeypatch, fault):
    from copy import deepcopy
    from packages.dynamic_workflow import stage_delivery, stage_runs, stage_workspace as workspace
    from packages.dynamic_workflow.stage_contracts import SCENARIO_V4_CONTRACT_VERSION
    from test_engineering_stage_contracts import APPROVED

    owner = scope(client)
    define(client,owner,[node('I'),{**node('C'),'kind':'cases'},
                          {**node('T',['C']),'kind':'testing'}, {**node('D',['T']),'kind':'delivery'}])
    run = start(client,owner,stored_version=SCENARIO_V4_CONTRACT_VERSION)
    service = client.app.state.stage_workflows
    first = {'id':'observe','method':'text_equals','path':'status.txt','expected':'ready'}
    second = {'id':'contrast','method':'text_equals','path':'contrast.txt','expected':'blocked'}
    manual = {'id':'contrast','method':'manual_observation','instruction':'取消任务并核实状态',
              'expected':'状态显示已取消'}

    def execute(ctx):
        kind, operation = ctx['kind'],ctx['operation_id']
        if kind=='custom':
            return {'artifact':sample('独立审批')}
        artifact = deepcopy(APPROVED[kind])
        item, = artifact['items']
        if kind=='cases':
            item.update(requirement_ids=[],coverage=['runtime'],actions=[first])
            if fault=='missing-case':
                artifact['items'].append({**item,'id':'TC-2','actions':[second],'coverage':[]})
            else:
                item['actions'].append(manual if fault=='missing-manual' else second)
        elif kind=='testing':
            workspace.file_write(ctx,'status.txt','ready','')
            initial = workspace.check(ctx,'TC-1','status.txt','text_equals','ready')
            item.update(status='passed',evidence_refs=[initial['id']],rework=[])
            if operation=='test-complete':
                if fault=='missing-manual':
                    item['status']='not_run'
                else:
                    case_id = 'TC-2' if fault=='missing-case' else 'TC-1'
                    workspace.file_write(ctx,'contrast.txt','blocked','')
                    receipt = workspace.check(ctx,case_id,'contrast.txt','text_equals','blocked')
                    if fault=='missing-case':
                        artifact['items'].append({**item,'id':'TEST-2','case_id':case_id,'evidence_refs':[receipt['id']]})
                    else:
                        item['evidence_refs'].append(receipt['id'])
        elif kind=='delivery':
            file = workspace.file_write(ctx,'release/status.txt','ready','')
            item.update(path=file['path'],sha256=file['sha256'])
        return {'artifact':artifact,'verified_evidence':workspace.operation_receipts(ctx)}

    def apply(current, op, kind, payload=None, **edits):
        return ok(action(client,owner,current,op,kind,payload,**edits))

    service.executor = execute
    for ident in ('I','C'):
        run = apply(run,'prepare-'+ident,'execute')
        run = apply(run,'approve-'+ident,'approve')
    gate = service._issues
    with monkeypatch.context() as importer:
        # Simulate an imported approval with incomplete case coverage and real receipts.
        importer.setattr(service,'_issues',lambda db,state,index,*args,**kwargs:
                         [] if state['stages'][index]['node_id']=='T' else gate(db,state,index,*args,**kwargs))
        importer.setattr(service,'_require_approved_test_receipts',lambda *_args,**_kwargs:None)
        if fault=='missing-manual':
            importer.setattr(stage_runs,'apply_manual_checks',lambda *_args,**_kwargs:None)
        run = apply(run,'test-incomplete','execute')
        run = apply(run,'approve-incomplete-test','approve')
        if fault=='missing-case':
            rejected = action(client,owner,run,'reject-missing-case-before-delivery','execute')
            assert rejected.status_code==409 and 'TC-2' in rejected.text
            # The historical fixture represents a package issued before this intake gate.
            importer.setattr(stage_delivery,'require_delivery_test_coverage',lambda *_args:None)
        run = apply(run,'prepare-delivery','execute')
        run = apply(run,'issue-delivery','approve')

    root = ROOT+'/runs/'+run['id']
    test, delivery = run['stages'][2:]
    query = {**owner,'conversation_id':delivery['stage_session_id'],'approval_sha256':delivery['approval_sha256']}
    prefix = root+'/stages/D/'
    for route in ('delivery-receipt','delivery-bundle','delivery-bundle-reference'):
        refused = client.get(prefix+route,params=query)
        assert refused.status_code==409 and '原测试覆盖' in refused.text
        assert ('TC-2' if fault=='missing-case' else 'TC-1 / contrast') in refused.text
    assert client.get(prefix+'delivery-file',params={**query,'item_id':'PKG-1'}).content==b'ready'
    reviewed = ok(client.get(root,params=owner))
    assert reviewed['status']=='needs_recheck' and reviewed['revision']==run['revision']
    assert [issue['node_id'] for issue in reviewed['approval_recheck']]==['T','D']
    assert reviewed['stages'][2]['test_input_issues']

    run = ok(action(client,{**owner,'conversation_id':delivery['stage_session_id']},reviewed,
                    'recheck-test-coverage','revise',
                    {'recheck_stale':True,'recheck_sha256':reviewed['approval_recheck_sha256']},node_id='D'))
    assert run['active_node_id']=='T' and run['stages'][:2]==reviewed['stages'][:2]
    run = apply(run,'test-complete','execute')
    if fault=='missing-manual':
        assert action(client,owner,run,'reject-no-manual','approve').status_code==409
        run = ok(action(client,{**owner,'conversation_id':run['stages'][2]['stage_session_id']},run,
                        'observe-cancellation','record_manual_check',{'case_id':'TC-1','action_id':'contrast',
                        'status':'passed','environment':'本机测试','observation':'实际状态显示已取消'}))
    run = apply(run,'approve-complete-test','approve')
    run = apply(run,'prepare-complete-delivery','execute')
    run = apply(run,'issue-complete-delivery','approve')
    assert run['status']=='completed'
    assert run['stages'][2]['approval_sha256']!=test['approval_sha256']
    updated = run['stages'][-1]
    receipt = ok(client.get(prefix+'delivery-receipt',params={**owner,
        'conversation_id':updated['stage_session_id'],'approval_sha256':updated['approval_sha256']}))
    assert {(row['case_id'],check['action_id']) for row in receipt['test_results'] for check in row['checks']}=={
        ('TC-1','observe'),('TC-2' if fault=='missing-case' else 'TC-1','contrast')}
    assert client.get(prefix+'delivery-bundle',params=query).status_code==409


@pytest.mark.parametrize('fault',['older-inputs','missing-operation','missing-event','changed-record','changed-digest',
                                 'before-approval','legacy'])
def test_issued_manual_observation_requires_its_original_record(client, monkeypatch, fault):
    from copy import deepcopy
    from packages.domain.tasks import canonical, digest
    from packages.dynamic_workflow import stage_workspace as workspace
    from packages.dynamic_workflow.stage_contracts import SCENARIO_V4_CONTRACT_VERSION
    from test_engineering_stage_contracts import APPROVED

    owner = scope(client)
    define(client,owner,[node('I'),{**node('C'),'kind':'cases'},
                          {**node('T',['C']),'kind':'testing'}, {**node('D',['T']),'kind':'delivery'}])
    run = start(client,owner,stored_version=SCENARIO_V4_CONTRACT_VERSION)
    service = client.app.state.stage_workflows

    def execute(ctx):
        kind = ctx['kind']
        if kind=='custom':
            return {'artifact':sample('独立审批')}
        artifact = deepcopy(APPROVED[kind])
        item, = artifact['items']
        if kind=='cases':
            item.update(requirement_ids=[],coverage=['runtime'])
        else:
            file = workspace.file_write(ctx,'release/status.txt','ready','')
            item.update(path=file['path'],sha256=file['sha256'])
        return {'artifact':artifact,'verified_evidence':workspace.operation_receipts(ctx)}

    def apply(current, op, kind, payload=None, **edits):
        return ok(action(client,owner,current,op,kind,payload,**edits))

    def record(current, op):
        child = {**owner,'conversation_id':current['stages'][2]['stage_session_id']}
        return ok(action(client,child,current,op,'record_manual_check',{
            'case_id':'TC-1','action_id':'observe','status':'passed',
            'environment':'本机工作台','observation':'观察到 READY '+op,
        }))

    def write_run(db,value):
        db.execute('UPDATE stage_workflow_runs SET body=?,sha256=? WHERE id=?',
                   (canonical(value),digest(value),value['id']))

    service.executor = execute
    for ident in ('I','C'):
        run = apply(run,'prepare-'+ident,'execute')
        run = apply(run,'approve-'+ident,'approve')
    run = record(run,'original-observation')
    old_manual, = run['stages'][2]['verified_evidence']
    if fault=='before-approval':
        with service.store.connect() as db:
            saved = db.execute("SELECT * FROM stage_workflow_operations WHERE operation_id='original-observation'").fetchone()
            db.execute("DELETE FROM stage_workflow_operations WHERE operation_id='original-observation'")
        refreshed = ok(client.get(ROOT+'/runs/'+run['id'],params=owner))
        denied = action(client,owner,refreshed,'reject-unverified-observation','approve')
        assert denied.status_code==409 and '原人工实测' in denied.text
        assert refreshed['stages'][2]['test_input_issues']
        with service.store.connect() as db:
            assert not db.execute("SELECT 1 FROM stage_workflow_operations WHERE operation_id='reject-unverified-observation'").fetchone()
            db.execute('INSERT INTO stage_workflow_operations VALUES (?,?,?,?,?)',tuple(saved))
        done = apply(refreshed,'approve-restored-observation','approve')
        assert done['active_node_id']=='D'
        return
    replacement = fault=='older-inputs'
    if replacement:
        with monkeypatch.context() as legacy:
            legacy.setattr(StageRuns,'_dependent_stages',staticmethod(lambda nodes,index:[index]))
            old_cases = run['stages'][1]
            run = ok(action(client,{**owner,'conversation_id':old_cases['stage_session_id']},run,
                            'replace-cases','revise',{'text':'使用相同的说明重新批准'},node_id='C'))
            run = apply(run,'prepare-same-cases','execute')
            run = apply(run,'approve-same-cases','approve')
            assert run['stages'][1]['artifact']==old_cases['artifact']
            assert run['stages'][1]['approval_sha256']!=old_cases['approval_sha256']
        run = record(run,'new-observation')
        with service.store.connect() as db:
            stored = service._run(db,owner['project_id'],owner['conversation_id'],run['id'])
            stage = stored['stages'][2]
            stage['artifact']['items'][0]['evidence_refs'] = [old_manual['id']]
            stage.pop('artifact_publication')
            for event in stage['log']:
                event.pop('published_artifact_sha256',None)
                event.pop('artifact_publication_required',None)
            write_run(db,stored)
    gate = service._issues
    with monkeypatch.context() as importer:
        if replacement:
            importer.setattr(service,'_issues',lambda db,state,index,*args,**kwargs:
                             [] if state['stages'][index]['node_id']=='T' else gate(db,state,index,*args,**kwargs))
            importer.setattr(service,'_require_approved_test_receipts',lambda *_args,**_kwargs:None)
        run = apply(run,'approve-observation','approve')
        run = apply(run,'prepare-delivery','execute')
        run = apply(run,'approve-delivery','approve')

    root = ROOT+'/runs/'+run['id']
    prefix = root+'/stages/D/'
    delivery = run['stages'][3]
    query = {**owner,'conversation_id':delivery['stage_session_id'],'approval_sha256':delivery['approval_sha256']}
    bundle = client.get(prefix+'delivery-bundle',params=query) if not replacement else None
    if bundle is not None:
        assert bundle.status_code==200
        with service.store.connect() as db:
            original_run = service._run(db,owner['project_id'],owner['conversation_id'],run['id'])
            changed = deepcopy(original_run)
            stage = changed['stages'][2]
            event, = [item for item in stage['log'] if item['event']=='manual_check_recorded']
            if fault=='missing-operation':
                operation = db.execute('SELECT * FROM stage_workflow_operations WHERE operation_id=?',
                                       (old_manual['operation_id'],)).fetchone()
                db.execute('DELETE FROM stage_workflow_operations WHERE operation_id=?',(old_manual['operation_id'],))
            elif fault=='missing-event':
                stage['log'].remove(event)
                write_run(db,changed)
            elif fault=='changed-record':
                stage['verified_evidence'][0]['observation'] = '另一份观察'
                write_run(db,changed)
            elif fault=='changed-digest':
                assert event['receipt_sha256']==digest(old_manual) and event['receipt_id']==old_manual['id']
                event['receipt_sha256'] = '0'*64
                write_run(db,changed)
            else:
                event.pop('receipt_id',None)
                event.pop('receipt_sha256',None)
                write_run(db,changed)

    if fault=='legacy':
        assert client.get(prefix+'delivery-bundle',params=query).content==bundle.content
        return
    for route in ('delivery-receipt','delivery-bundle','delivery-bundle-reference'):
        failed = client.get(prefix+route,params=query)
        assert failed.status_code==409 and '原测试回执' in failed.text
    projected = ok(client.get(root,params=owner))
    assert projected['status']=='needs_recheck' and projected['revision']==run['revision']
    assert [stage['node_id'] for stage in projected['approval_recheck']]==['T','D']
    assert 'TC-1 / observe' in str(projected['stages'][2]['test_input_issues'])
    assert client.get(prefix+'delivery-file',params={**query,'item_id':'PKG-1'}).content==b'ready'
    if replacement:
        run = ok(action(client,{**owner,'conversation_id':delivery['stage_session_id']},projected,
                        'reopen-manual-observation','revise',
                        {'recheck_stale':True,'recheck_sha256':projected['approval_recheck_sha256']},node_id='D'))
        assert run['active_node_id']=='T' and run['stages'][:2]==projected['stages'][:2]
        run = record(run,'repeat-observation')
        run = apply(run,'approve-repeated-observation','approve')
        run = apply(run,'prepare-new-delivery','execute')
        run = apply(run,'approve-new-delivery','approve')
        assert run['status']=='completed'
        new = run['stages'][3]
        receipt = ok(client.get(prefix+'delivery-receipt',params={**owner,'conversation_id':new['stage_session_id'],
                                                                 'approval_sha256':new['approval_sha256']}))
        assert receipt['test_results'][0]['checks'][0]['receipt_id']!=old_manual['id']
        assert client.get(prefix+'delivery-bundle',params=query).status_code==409
    else:
        with service.store.connect() as db:
            if fault=='missing-operation':
                db.execute('INSERT INTO stage_workflow_operations VALUES (?,?,?,?,?)',tuple(operation))
            else:
                write_run(db,original_run)
        assert client.get(prefix+'delivery-bundle',params=query).content==bundle.content
        assert ok(client.get(root,params=owner))['status']=='completed'


@pytest.mark.parametrize('issued,damage',[(False,'missing'),(False,'altered'),(True,'missing'),(True,'altered'),
                                         (False,'latest')],
                         ids=['draft-missing','draft-altered','issued-missing','issued-altered','latest-unreadable'])
def test_manual_attachment_requires_original_bytes_for_approval_and_export(client, issued, damage):
    from base64 import b64encode
    from copy import deepcopy
    from hashlib import sha256
    from packages.dynamic_workflow import stage_workspace as workspace
    from packages.dynamic_workflow.stage_contracts import SCENARIO_V4_CONTRACT_VERSION
    from test_engineering_stage_contracts import APPROVED

    owner = scope(client)
    define(client,owner,[{**node('C'),'kind':'cases'},{**node('T',['C']),'kind':'testing'},
                         {**node('D',['T']),'kind':'delivery'}])
    run = start(client,owner,stored_version=SCENARIO_V4_CONTRACT_VERSION)
    service = client.app.state.stage_workflows
    serial = b'COM7 READY\r\n\x00'
    file_id = 'a'*32
    checksum = sha256(serial).hexdigest()

    def execute(ctx):
        artifact = deepcopy(APPROVED[ctx['kind']])
        item, = artifact['items']
        if ctx['kind']=='cases':
            item.update(requirement_ids=[],coverage=['runtime'])
        elif ctx['kind']=='testing':
            item.update(evidence_refs=[],rework=[])
        else:
            file = workspace.file_write(ctx,'release/status.txt','ready','')
            item.update(path=file['path'],sha256=file['sha256'])
        return {'artifact':artifact,'verified_evidence':workspace.operation_receipts(ctx)}

    def step(current,op,kind):
        return ok(action(client,owner,current,op,kind))

    def record(current,op,content=serial,status='passed'):
        child = {**owner,'conversation_id':current['stages'][1]['stage_session_id']}
        upload = {'id':file_id,'name':'串口.log','content_base64':b64encode(content).decode('ascii')}
        return ok(action(client,child,current,op,'record_manual_check',{
            'case_id':'TC-1','action_id':'observe','status':status,'environment':'COM7',
            'observation':'串口观察到 READY' if status=='passed' else '串口观察到 FAIL','attachments':[upload],
        }))

    service.executor = execute
    run = step(run,'prepare-cases','execute')
    run = step(run,'approve-cases','approve')
    run = record(run,'first-observation')
    tested = run['stages'][1]
    original, = tested['verified_evidence']
    root = ROOT+'/runs/'+run['id']
    attachment_url = f"{root}/stages/T/manual-files/{original['id']}/{file_id}"
    test_scope = {**owner,'conversation_id':tested['stage_session_id']}
    assert client.get(attachment_url,params=test_scope).content==serial
    if damage=='latest':
        latest = b'COM7 FAIL'
        run = record(run,'later-failed-observation',latest,status='failed')
        with service.store.connect() as db:
            db.execute('DELETE FROM stage_workflow_manual_files WHERE run_id=? AND sha256=?',
                       (run['id'],sha256(latest).hexdigest()))
        summary = step(run,'refresh-summary','execute')
        result, = summary['stages'][1]['artifact']['items']
        assert result['status']=='not_run' and not result['evidence_refs']
        assert action(client,owner,summary,'approve-older-pass','approve').status_code==409
        assert client.get(attachment_url,params=test_scope).content==serial
        repaired = record(summary,'new-current-observation')
        assert step(repaired,'approve-newest-observation','approve')['active_node_id']=='D'
        return
    if issued:
        for key,kind in [('approve-test','approve'),('prepare-delivery','execute'),('issue-delivery','approve')]:
            run = step(run,key,kind)
        delivery = run['stages'][2]
        prefix = root+'/stages/D/'
        query = {**owner,'conversation_id':delivery['stage_session_id'],'approval_sha256':delivery['approval_sha256']}
        original_bundle = client.get(prefix+'delivery-bundle',params=query)
        assert original_bundle.status_code==200
    with service.store.connect() as db:
        if damage=='missing':
            db.execute('DELETE FROM stage_workflow_manual_files WHERE run_id=? AND sha256=?',(run['id'],checksum))
        else:
            db.execute('UPDATE stage_workflow_manual_files SET content=? WHERE run_id=? AND sha256=?',
                       (bytes(len(serial)),run['id'],checksum))
    assert client.get(attachment_url,params=test_scope).status_code==404
    refreshed = ok(client.get(root,params=owner))
    if issued:
        for route in ('delivery-receipt','delivery-bundle','delivery-bundle-reference'):
            rejection = client.get(prefix+route,params=query)
            assert rejection.status_code==409 and '附件' in rejection.text
        assert refreshed['status']=='needs_recheck'
        assert [entry['node_id'] for entry in refreshed['approval_recheck']]==['T','D']
        assert client.get(prefix+'delivery-file',params={**query,'item_id':'PKG-1'}).content==b'ready'
        run = ok(action(client,{**owner,'conversation_id':delivery['stage_session_id']},refreshed,
                        'reopen-test','revise',
                        {'recheck_stale':True,'recheck_sha256':refreshed['approval_recheck_sha256']},node_id='D'))
        assert run['active_node_id']=='T' and run['stages'][0]==refreshed['stages'][0]
    else:
        rejection = action(client,owner,refreshed,'approve-without-original','approve')
        assert rejection.status_code==409 and '附件' in rejection.text
        assert refreshed['revision']==run['revision'] and refreshed['stages'][1]['test_input_issues']
        assert not refreshed['stages'][1].get('approval_sha256')
        with service.store.connect() as db:
            assert not db.execute("SELECT 1 FROM stage_workflow_operations WHERE operation_id='approve-without-original'").fetchone()
    if issued and damage=='altered':
        run = record(run,'different-file-in-same-name',b'Replacement!')
        assert client.get(attachment_url,params=test_scope).status_code==404
        assert client.get(prefix+'delivery-bundle',params=query).status_code==409
    run = record(run,'restore-first-file')
    assert client.get(attachment_url,params=test_scope).content==serial
    with service.store.connect() as db:
        assert db.execute('SELECT bytes,content FROM stage_workflow_manual_files WHERE run_id=? AND sha256=?',
                          (run['id'],checksum)).fetchone()[:] == (len(serial),serial)
    if issued:
        assert client.get(prefix+'delivery-bundle',params=query).content==original_bundle.content
    run = step(run,'approve-after-restore','approve')
    assert run['active_node_id']=='D' and run['stages'][0]==refreshed['stages'][0]


@pytest.mark.parametrize('missing',['automatic','manual'])
def test_coverage_keeps_each_approved_observation_bound_to_its_own_real_receipt(client,tmp_path,missing):
    from copy import deepcopy
    import json
    from pathlib import Path
    import sqlite3

    from packages.dynamic_workflow import stage_workspace as workspace
    from test_engineering_stage_contracts import APPROVED

    owner = scope(client)
    define(client,owner,[{**node('R'),'kind':'requirements'}, {**node('C',['R']),'kind':'cases'},
                          {**node('T',['C']),'kind':'testing'}, {**node('D',['T']),'kind':'delivery'}])
    run = start(client,owner)
    service = client.app.state.stage_workflows
    check_receipt = None

    def execute(ctx):
        nonlocal check_receipt
        kind = ctx['kind']
        artifact = deepcopy(APPROVED[kind])
        item = artifact['items'][0]
        check = {'id':'check','method':'text_equals','path':'status.txt','expected':'ready'}
        if kind=='requirements':
            for row, criterion in zip(artifact['items'], ['本地运行记录为 ready','程序正常启动']):
                row.update(title=criterion,description=criterion,acceptance=[criterion],surfaces=[])
        elif kind=='cases':
            manual = {'id':'observe','method':'manual_observation',
                      'instruction':'启动程序并观察其就绪信号','expected':'程序正常启动'}
            item.update(coverage=['runtime'],coverage_refs=[{'coverage':'runtime','action_id':'observe'}],
                        acceptance_refs=[{'requirement_id':'OR-1','criterion':1,'action_id':'check'},
                                         {'requirement_id':'OR-2','criterion':1,'action_id':'observe'}],
                        actions=[check,manual])
        elif kind=='testing':
            workspace.file_write(ctx,'status.txt','ready','')
            check_receipt = workspace.check(ctx,'TC-1','status.txt','text_equals','ready')
            item.update(status='passed',evidence_refs=[check_receipt['id']],rework=[])
        elif kind=='delivery':
            material = workspace.file_write(ctx,'release/status.txt','ready','')
            item.update(path=material['path'],sha256=material['sha256'])
        return {'artifact':artifact,'verified_evidence':workspace.operation_receipts(ctx)}

    service.executor = execute
    for ident in ('R','C'):
        source = {'ur':'读取本地运行记录\n验证程序能够启动'}
        run = ok(action(client,owner,run,'prepare-'+ident,'execute',{'user_input':source} if ident=='R' else {}))
        run = ok(action(client,owner,run,'approve-'+ident,'approve'))
    run = ok(action(client,owner,run,'actual-file-check','execute'))
    req = {**owner,'conversation_id':run['stages'][0]['stage_session_id']}
    tested = {**owner,'conversation_id':run['stages'][2]['stage_session_id']}
    run = ok(action(client,tested,run,'observe-device','record_manual_check',{
        'case_id':'TC-1','action_id':'observe','status':'passed','environment':'受控装置','observation':'装置正常启动',
    }))
    run = ok(action(client,owner,run,'test-approved','approve'))
    assert run['active_node_id']=='D'
    path = ROOT+'/runs/'+run['id']
    coverage_path = path+'/stages/R/coverage'
    record_query = {**tested,'operation_id':'actual-file-check','row_id':'TEST-1'}

    def read_proofs():
        values = {}
        for key in ('OR-1','OR-2'):
            item = ok(client.get(coverage_path,params={**req,'selector':'or','row_id':key}))['requirements'][0]
            proof, = item['criteria'][0]['actions'][0]['results']
            values[key] = (proof['proof'],item['cases'][0]['results'][0]['status'])
        return values

    def remove():
        if missing=='manual':
            with service.store.connect() as db:
                stored = db.execute("SELECT * FROM stage_workflow_operations WHERE operation_id='observe-device'").fetchone()
                db.execute("DELETE FROM stage_workflow_operations WHERE operation_id='observe-device'")
            return tuple(stored)
        with workspace.ledger(service.data_dir) as db:
            stored = db.execute('SELECT * FROM receipts WHERE id=?',(check_receipt['id'],)).fetchone()
            db.execute('DELETE FROM receipts WHERE id=?',(check_receipt['id'],))
        return tuple(stored)

    def restore(stored):
        if missing=='manual':
            with service.store.connect() as db:
                db.execute('INSERT INTO stage_workflow_operations VALUES(?,?,?,?,?)',stored)
            return
        with workspace.ledger(service.data_dir) as db:
            db.execute('INSERT INTO receipts VALUES(?,?,?,?)',stored)

    expected = {'OR-1':('stale','unverified'),'OR-2':('verified','unverified')}
    if missing=='manual':
        expected = {'OR-1':('verified','unverified'),'OR-2':('stale','unverified')}
    healthy = {'OR-1':('verified','passed'),'OR-2':('verified','passed')}
    assert read_proofs()==healthy
    stored = remove()
    active = ok(client.get(path,params=owner))
    assert active['status']=='active' and active['stages'][3]['input_scope_issue']
    overview = ok(client.get(path+'/coverage-overview',params=owner))
    evidence = {
        'active':read_proofs(),
        'overview':{r['row_id']:r['states']['testing'] for r in overview['rows'] if r['row_id'] in expected},
        'active_test_page':bool(active['stages'][2].get('test_input_issues')),
        'active_detail':bool(ok(client.get(path+'/stages/T/coverage-record',params=record_query))['stage']
                             .get('test_input_issues')),
    }
    isolated = tmp_path/'active-proof'
    isolated.mkdir()
    workspace.home(isolated).mkdir()
    for origin,target in ((service.store.database,isolated/'eeas.sqlite3'),
                          (workspace.home(service.data_dir)/'artifacts.sqlite3',workspace.home(isolated)/'artifacts.sqlite3')):
        with sqlite3.connect(Path(origin).resolve().as_uri()+'?mode=ro',uri=True) as current, sqlite3.connect(target) as backup:
            current.backup(backup)
    (isolated/'read-scope.json').write_text(json.dumps({'run':run['id'],'owner':owner,'requirement':req,'tested':tested}))
    restore(stored)
    run = ok(action(client,owner,run,'prepare-delivery','execute'))
    run = ok(action(client,owner,run,'issue-delivery','approve'))
    assert run['status']=='completed'
    issued = run['stages'][3]
    delivery = {**owner,'conversation_id':issued['stage_session_id'],'approval_sha256':issued['approval_sha256']}
    prefix = path+'/stages/D/delivery-'
    clean = client.get(prefix+'bundle',params=delivery)
    assert clean.status_code==200

    remove()
    evidence['closed'] = read_proofs()
    closed = ok(client.get(path,params=owner))
    assert closed['status']=='needs_recheck' and closed['revision']==run['revision']
    assert client.get(prefix+'bundle',params=delivery).status_code==409
    restore(stored)
    assert read_proofs()==healthy
    assert client.get(prefix+'bundle',params=delivery).content==clean.content
    run = ok(action(client,req,run,'archive-tested-branch','revise',{'text':'准备新版本'},node_id='R'))
    assert run['active_node_id']=='R'
    assert read_proofs()==healthy
    remove()
    def stored_history():
        with service.store.connect() as db:
            stored = db.execute('SELECT body,sha256 FROM stage_workflow_stage_history WHERE conversation_id=?',
                                (tested['conversation_id'],)).fetchone()
        return tuple(stored)

    archive_before_read = stored_history()
    evidence['historical'] = read_proofs()
    evidence['historical_detail'] = bool(ok(client.get(path+'/stages/T/coverage-record',params=record_query))['stage']
                                         .get('test_input_issues'))
    history = ok(client.get(ROOT,params=tested))['historical_stage']
    evidence['historical_test_page'] = bool(history.get('test_input_issues'))
    assert history['artifact']['items'][0]['status']=='passed'
    assert stored_history()==archive_before_read
    assert client.get(prefix+'bundle',params=delivery).status_code==409
    (tmp_path/'proof-status.json').write_text(json.dumps(evidence,ensure_ascii=False,indent=2))
    assert evidence=={
        'active':expected,'closed':expected,'historical':expected,
        'overview':{'OR-1':'unverified','OR-2':'unverified'},
        'active_test_page':True,'active_detail':True,'historical_detail':True,'historical_test_page':True,
    }


def test_workflow_follow_up_during_execution_reopens_review_without_replaying(client):
    owner = scope(client)
    define(client,owner,[node('A'),node('B',['A'])])
    start_run = start(client,owner)
    child = {**owner,'conversation_id':start_run['stages'][0]['stage_session_id']}
    entered,release = Event(),Event()
    contexts = []

    def execute(context):
        contexts.append(context['user_input'])
        if len(contexts)==1:
            entered.set()
            assert release.wait(15)
        return {'artifact':sample('ready')}

    client.app.state.stage_workflows.executor=execute
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(action,client,owner,start_run,'busy-run','execute')
        try:
            assert entered.wait(15)
            running = ok(client.get(ROOT+'/runs/'+start_run['id'],params=child))
            assert running['stages'][0]['status']=='running'
            queued = ok(action(client,child,start_run,'queue-1','supplement',{'text':'新要求'}))
            assert queued['stages'][0]['follow_ups'][0]['text']=='新要求'
            assert ok(action(client,child,queued,'queue-1','supplement',{'text':'新要求'}))==queued
            assert action(client,owner,queued,'wrong-authority','supplement',{'text':'拒绝'}).status_code==409
        finally:
            release.set()
        reviewed = ok(future.result(timeout=15))
    assert contexts==[{}]
    assert action(client,owner,reviewed,'skip-queue','approve').status_code==409
    withdrawn = ok(action(client,child,reviewed,'queue-2','supplement',{'text':'已过时'}))
    withdrawn = ok(action(client,owner,withdrawn,'withdraw-2','withdraw_supplement',{'id':'queue-2'}))
    reviewed = ok(action(client,owner,withdrawn,'updated-run','execute'))
    assert contexts[-1]=={'stage_follow_ups':['新要求']}
    first,second=reviewed['stages'][0]['follow_ups']
    assert first['processed_by']=='updated-run' and second['withdrawn_at']
    assert reviewed['stages'][0]['follow_up_review']['follow_up_ids']==['queue-1']
    assert action(client,owner,reviewed,'skip-follow-up-review','approve',{}).status_code==409
    next_stage = ok(action(client,owner,reviewed,'approve-updated','approve'))
    next_stage = ok(action(client,owner,next_stage,'run-b','execute'))
    assert contexts[-1]=={}
    assert next_stage['stages'][1]['status']=='review'


def test_approval_requires_every_follow_up_on_the_current_draft(client):
    owner = scope(client)
    define(client,owner,[node('A'),node('B',['A'])])
    run = start(client,owner)
    child = {**owner,'conversation_id':run['stages'][0]['stage_session_id']}
    service = client.app.state.stage_workflows
    artifact = sample('没有改动的原稿')
    service.executor = lambda _: {'artifact':artifact}
    run = ok(action(client,owner,run,'draft','execute'))
    for ident, request in [('request-first','增加断电恢复'),('request-second','输出恢复时间')]:
        run = ok(action(client,child,run,ident,'supplement',{'text':request}))
    run = ok(action(client,owner,run,'agent-ignored-input','execute'))
    stage = run['stages'][0]
    assert stage['artifact']==artifact and all(row['processed_by'] for row in stage['follow_ups'])
    basis = stage['follow_up_review']
    path = ROOT+'/runs/'+run['id']

    assert action(client,owner,run,'omit-review','approve',{}).status_code==409
    for n,ids in enumerate([[],['request-first'],['request-first']*2,['request-first','unrelated-review']]):
        supplied = {**basis,'follow_up_ids':ids}
        fault = action(client,owner,run,f'partial-review-{n}','approve',{'follow_up_review':supplied})
        assert fault.status_code==409 and '逐条核对' in fault.text
    assert ok(client.get(path,params=child))==run
    run = ok(action(client,owner,run,'same-output-new-run','execute'))
    assert run['stages'][0]['artifact']==artifact
    assert run['stages'][0]['follow_up_review']['basis_sha256']!=basis['basis_sha256']
    assert action(client,owner,run,'use-old-review','approve',{'follow_up_review':basis}).status_code==409
    run = ok(action(client,owner,run,'review-all','approve'))
    approval_id = run['stages'][0]['approval_sha256']
    approval_receipt = run['stages'][0]['follow_up_review_receipt']
    assert approval_receipt['operation_id']=='review-all' and approval_receipt['follow_up_ids']==['request-first','request-second']

    for fault in ('changed-text','missing-receipt'):
        with service.store.connect() as db:
            saved = service._run(db,owner['project_id'],owner['conversation_id'],run['id'])
            stage = saved['stages'][0]
            if fault=='changed-text':
                stage['follow_ups'][0]['text'] = '范围已改变'
            else:
                stage.pop('follow_up_review_receipt')
            service._save(db,saved)
        current = ok(client.get(path,params=owner))
        blocked = action(client,owner,current,'consume-'+fault,'execute')
        assert blocked.status_code==409 and '原审批核对记录' in blocked.text
        with service.store.connect() as db:
            saved = service._run(db,owner['project_id'],owner['conversation_id'],run['id'])
            saved['stages'][0]['follow_ups'][0]['text'] = '增加断电恢复'
            saved['stages'][0]['follow_up_review_receipt'] = approval_receipt
            service._save(db,saved)
    restored = ok(client.get(path,params=owner))
    assert restored['stages'][0]['approval_sha256']==approval_id and 'approval_recheck' not in restored
    run = ok(action(client,owner,restored,'consume-restored-review','execute'))
    assert run['stages'][1]['status']=='review'


def test_revise_approved_stage_preserves_historical_approvals_and_independent_stage(client):
    owner = scope(client)
    define(client,owner,[node('A'),node('Independent'),node('B',['A']),node('C',['B'])])
    run = start(client,owner)
    store = client.app.state.stage_workflows
    old_a = sample('A')
    stable = {'id':'stable','title':'持续约束','description':'一直保留'}
    old_a['items'].append(stable)
    store.executor=lambda context: {'artifact':old_a if context['node_id']=='A' else sample(context['node_id'])}
    for name in ['A','Independent','B','C']:
        run = ok(action(client,owner,run,'run-'+name,'execute'))
        run = ok(action(client,owner,run,'approve-'+name,'approve'))

    original = run['stages']
    child = {**owner,'conversation_id':original[0]['stage_session_id']}
    revised = ok(action(client,child,run,'revise-a','revise',{'text':'调整范围'},node_id='A'))
    assert revised['active_node_id']=='A'
    assert [s['status'] for s in revised['stages']]==['ready','approved','pending','pending']
    assert revised['stages'][1]==original[1]
    assert revised['stages'][0]['stage_session_id']!=child['conversation_id']
    assert revised['stages'][0]['artifact']==original[0]['artifact']
    assert revised['stages'][0]['follow_ups'][0]['text']=='调整范围'
    for index in [0,2,3]:
        historical = ok(client.get(ROOT,params={**owner,'conversation_id':original[index]['stage_session_id']}))
        assert historical['historical_stage']==original[index]
    assert ok(action(client,child,revised,'revise-a','revise',{'text':'调整范围'},node_id='A'))==revised
    assert action(client,child,revised,'stale-a','supplement',{'text':'旧会话'},node_id='A').status_code==409
    head_scope={**owner,'conversation_id':revised['stages'][0]['stage_session_id']}
    comparison=ROOT+'/runs/'+run['id']+'/stages/A/revision-difference'
    def difference(version,caller=head_scope,**params):
        return client.get(comparison,params={**caller,'revision':version,**params})
    assert difference(revised['revision']).status_code==409
    next_rows=[{'id':f'new-{i:02}','title':f'新增条目 {i}','description':'新增'} for i in range(31)]
    store.executor=lambda _: {'artifact':{'summary':'更新后的审核范围','items':[
        stable,{**old_a['items'][0],'description':'只核对新范围'},*next_rows]}}
    older_revision=revised['revision']
    revised = ok(action(client,owner,revised,'new-a','execute'))
    version=revised['revision']
    assert difference(older_revision).status_code==409
    assert difference(version,caller=owner).status_code==404
    assert difference(version,caller=child).status_code==404
    assert difference(version,caller={**head_scope,'project_id':scope(client,'Foreign comparison')['project_id']}).status_code==404
    first=ok(difference(version))
    assert first['previous_status']=='approved' and first['current_status']=='review'
    assert first['counts']=={'added':31,'modified':1,'removed':1} and first['artifact_changes']==1 and first['reordered']
    assert first['rows'][0]=={'id':'R1','title':'范围','change':'modified'} and first['next_offset']==30
    last=ok(difference(version,offset=30))
    assert last['next_offset'] is None and [row['id'] for row in last['rows']]==['new-29','new-30','R2']
    assert ok(difference(version,group='row',row_id='R1'))=={'fields':[
        {'field':'description','before':{'present':True,'value':'A'},'after':{'present':True,'value':'只核对新范围'}}]}
    assert ok(difference(version,group='artifact'))=={'fields':[
        {'field':'summary','before':{'present':True,'value':'A'},'after':{'present':True,'value':'更新后的审核范围'}}]}
    assert all(not field['after']['present'] for field in ok(difference(version,group='row',row_id='R2'))['fields'])
    assert difference(version,group='row',row_id='missing').status_code==404
    assert difference(version,group='row').status_code==422
    assert ok(client.get(ROOT+'/runs/'+run['id'],params=head_scope))==revised
    revised = ok(action(client,owner,revised,'approve-new-a','approve'))
    assert ok(difference(revised['revision']))['current_status']=='approved'
    assert revised['active_node_id']=='B'
    assert revised['stages'][1]==original[1]


@pytest.mark.parametrize('fault', [
    None,'closure-missing','file-origin','operation-origin','earlier-operation','file-bytes','closure-body','attempt-body',
    'file-numeric-type',
], ids=['valid','closure-missing','file-origin','operation-origin','earlier-operation','file-bytes','closure-body',
        'attempt-body','file-numeric-type'])
def test_adversarial_development_cannot_close_with_an_unrelated_file(client, fault):
    from copy import deepcopy
    from packages.domain.tasks import canonical, digest
    from packages.dynamic_workflow import stage_workspace as workspace
    from packages.dynamic_workflow.stage_contracts import READBACK_V6_CONTRACT_VERSION
    from test_engineering_stage_contracts import APPROVED, INPUT

    owner=scope(client,'Development evidence review')
    define(client,owner,[
        {**node('R'),'kind':'requirements'},
        {**node('A',['R']),'kind':'alternatives'},
        {**node('D',['R','A']),'kind':'design'},
        {**node('B',['D']),'kind':'development'},
    ])
    run=start(client,owner,stored_version=READBACK_V6_CONTRACT_VERSION)
    service=client.app.state.stage_workflows
    def perform(context):
        kind=context['kind']
        artifact=deepcopy(APPROVED[kind])
        if kind!='development':
            return {'artifact':artifact}
        if context['operation_id']=='count-on-unrelated':
            file=workspace.file_write(context,'README.txt','There is an entry point','')
            with pytest.raises(ValueError,match='缺少设计落点'):
                workspace.complete_design_item(context,'DS-1',[file['id']])
            # Exercise the approval boundary even if a malformed trusted tool
            # had emitted a real receipt with a convincing completion label.
            with workspace.ledger(context['_data_dir']) as db:
                receipt=workspace._record(db,context,'design_item',design_id='DS-1',file_refs=[file['id']])
        else:
            file=workspace.file_write(context,'src/ui/status.py','def status(value):\n    return str(value)\n','')
            file=workspace.file_write(context,file['path'],'def status(value):\n    return str(value).strip()\n',file['sha256'])
            receipt=workspace.complete_design_item(context,'DS-1',[file['id']])
        artifact['items'][0]['evidence_refs']=[receipt['id']]
        return {'artifact':artifact,'verified_evidence':workspace.operation_receipts(context)}
    service.executor=perform
    for index,node_id in enumerate(('R','A','D')):
        run=ok(action(client,owner,run,'develop-'+node_id,'execute',{'user_input':INPUT} if index==0 else {}))
        run=ok(action(client,owner,run,'approve-'+node_id,'approve'))
    run=ok(action(client,owner,run,'count-on-unrelated','execute'))
    assert run['stages'][-1]['artifact']['items'][0]['status']=='done'
    assert 'DS-1 缺少设计落点 src/ui/status.py 的实际输出文件' in run['stages'][-1]['approval_issues']
    assert action(client,owner,run,'reject-unrelated','approve').status_code==409
    run=ok(action(client,owner,run,'actual-output','execute'))
    assert not run['stages'][-1]['approval_issues']
    dev=run['stages'][-1]['stage_session_id']
    details=ok(client.get(ROOT+'/runs/'+run['id']+'/stages/B/execution-record',params={
        **owner,'conversation_id':dev,'operation_id':'actual-output'}))
    files=[item for item in details['evidence'] if item['kind']=='file']
    assert files[1]['previous_sha256']==files[0]['sha256']
    assert details['inputs'][0]['approval_sha256']==run['stages'][2]['approval_sha256']
    file = files[-1]
    closure, = [item for item in details['evidence'] if item['kind']=='design_item']
    with workspace.ledger(service.data_dir) as db:
        originals = {row['id']:tuple(row) for row in db.execute(
            'SELECT id,scope,op,record FROM receipts WHERE id IN (?,?)',(file['id'],closure['id']))}
        blob, = db.execute('SELECT content FROM blobs WHERE sha=?',(file['sha256'],)).fetchone()
    with service.store.connect() as db:
        attempt = db.execute("SELECT * FROM stage_workflow_attempts WHERE run_id=? AND node_id='B' "
                             "AND operation_id='actual-output'",(run['id'],)).fetchone()

    def damage():
        if fault=='attempt-body':
            import json
            changed = json.loads(attempt['body'])
            changed['approval_issues'] = ['替换了原执行记录']
            with service.store.connect() as db:
                db.execute('UPDATE stage_workflow_attempts SET body=?,sha256=? WHERE run_id=? AND operation_id=?',
                           (canonical(changed),digest(changed),run['id'],'actual-output'))
            return
        with workspace.ledger(service.data_dir) as db:
            if fault=='closure-missing':
                db.execute('DELETE FROM receipts WHERE id=?',(closure['id'],))
            elif fault=='file-origin':
                db.execute('UPDATE receipts SET scope=? WHERE id=?',('other-stage',file['id']))
            elif fault=='operation-origin':
                db.execute('UPDATE receipts SET op=? WHERE id=?',('unrecorded-operation',closure['id']))
            elif fault=='earlier-operation':
                db.execute('UPDATE receipts SET op=? WHERE id=?',('count-on-unrelated',closure['id']))
            elif fault=='file-bytes':
                db.execute('UPDATE blobs SET content=? WHERE sha=?',(b'x'*len(blob),file['sha256']))
            elif fault=='closure-body':
                db.execute("UPDATE receipts SET record=json_set(record,'$.design_id','DS-other') WHERE id=?",
                           (closure['id'],))
            elif fault=='file-numeric-type':
                db.execute("UPDATE receipts SET record=json_set(record,'$.size',CAST(json_extract(record,'$.size') AS REAL))"
                           " WHERE id=?",(file['id'],))

    def restore():
        if fault=='attempt-body':
            with service.store.connect() as db:
                db.execute('UPDATE stage_workflow_attempts SET body=?,sha256=? WHERE run_id=? AND operation_id=?',
                           (attempt['body'],attempt['sha256'],run['id'],'actual-output'))
            return
        with workspace.ledger(service.data_dir) as db:
            db.executemany('INSERT OR REPLACE INTO receipts VALUES (?,?,?,?)',originals.values())
            db.execute('UPDATE blobs SET content=? WHERE sha=?',(blob,file['sha256']))

    url = ROOT+'/runs/'+run['id']
    if fault:
        damage()
        rejected = action(client,owner,run,'reject-unverified-development','approve')
        issue = '原执行结果' if fault=='attempt-body' else '原开发证据'
        assert rejected.status_code==409 and issue in rejected.text
        current = ok(client.get(url,params=owner))
        assert current['revision']==run['revision'] and current['stages'][-1]['status']=='review'
        assert any('DS-1' in issue and '原开发证据' in issue for issue in current['stages'][-1]['approval_issues'])
        restore()
        assert not ok(client.get(url,params=owner))['stages'][-1]['approval_issues']
    run=ok(action(client,owner,run,'approve-real','approve'))
    assert run['status']=='completed'
    if fault:
        damage()
        current = ok(client.get(url,params=owner))
        assert current['revision']==run['revision'] and current['status']=='needs_recheck'
        assert [item['node_id'] for item in current['approval_recheck']]==['B']
        restore()
        assert ok(client.get(url,params=owner))==run


@pytest.mark.parametrize('history', ['stored-approval', 'legacy-approval', 'legacy-withdrawal'])
def test_revision_cannot_drop_an_approved_registered_requirement(client, history):
    from copy import deepcopy
    from test_engineering_stage_contracts import APPROVED, INPUT, source_urs

    owner = scope(client)
    define(client,owner,[{**node('R'),'kind':'requirements'}])
    run = start(client,owner)
    initial_scope = {**owner,'conversation_id':run['stages'][0]['stage_session_id']}
    first = {'text':'导出时保留审核人姓名','source_type':'requirement'}
    later = {'text':'导出时保留审核部门','source_type':'requirement'}
    run = ok(action(client,initial_scope,run,'first-source','supplement',first))

    store = client.app.state.stage_workflows
    include_approved = True
    observed_inputs = []

    def execute(context):
        observed_inputs.append(source_urs(context['user_input']))
        artifact = deepcopy(APPROVED['requirements'])
        if include_approved:
            artifact['items'].append({**artifact['items'][1],'id':'OR-3','source_ur':['UR-A001'],
                                      'acceptance':['导出文件包含审核人姓名']})
        return {'artifact':artifact}

    store.executor = execute
    run = ok(action(client,initial_scope,run,'first-result','execute',{'user_input':INPUT}))
    run = ok(action(client,initial_scope,run,'first-review','approve'))
    original = run['stages'][0]
    committed_at = original['follow_ups'][0]['committed_at']
    if history!='stored-approval':
        with store.store.connect() as db:
            saved = store._run(db,owner['project_id'],owner['conversation_id'],run['id'])
            saved['stages'][0]['follow_ups'][0].pop('committed_at')
            store._save(db,saved)
            run['revision'] = saved['revision']
        original['follow_ups'][0].pop('committed_at')

    run = ok(action(client,initial_scope,run,'revision','revise',later,node_id='R'))
    current_scope = {**owner,'conversation_id':run['stages'][0]['stage_session_id']}
    if history=='legacy-withdrawal':
        from packages.dynamic_workflow.stage_runs import now

        withdrawal = now()
        with store.store.connect() as db:
            saved = store._run(db,owner['project_id'],owner['conversation_id'],run['id'])
            saved['stages'][0]['follow_ups'][0]['withdrawn_at'] = withdrawal
            store._save(db,saved)
        run = ok(client.get(ROOT+'/runs/'+run['id'],params=current_scope))
        assert run['stages'][0]['follow_ups'][0]['superseded_withdrawal_at']==withdrawal
    old_item, new_item = run['stages'][0]['follow_ups']
    assert old_item['committed_at']==committed_at and 'processed_by' not in old_item
    assert new_item['source_id']=='UR-A002' and 'committed_at' not in new_item
    rejected = action(client,current_scope,run,'hide-approved-source','withdraw_supplement',{'id':'first-source'})
    assert rejected.status_code==409
    unchanged = ok(client.get(ROOT+'/runs/'+run['id'],params=current_scope))
    assert unchanged['revision']==run['revision']
    assert not unchanged['stages'][0]['follow_ups'][0].get('withdrawn_at')

    run = ok(action(client,current_scope,run,'withdraw-unreviewed','withdraw_supplement',{'id':'revision'}))
    if history=='legacy-withdrawal':
        with store.store.connect() as db:
            saved = store._run(db,owner['project_id'],owner['conversation_id'],run['id'])
            saved_stage = saved['stages'][0]
            saved_stage['status'] = 'review'
            saved_stage['artifact']['items'].pop()
            saved_item = saved_stage['follow_ups'][0]
            saved_item.pop('committed_at')
            saved_item['withdrawn_at'] = saved_item.pop('superseded_withdrawal_at')
            store._save(db,saved)
            run['revision'] = saved['revision']
        rejected = action(client,current_scope,run,'reject-legacy-review','approve')
        assert rejected.status_code==409 and '仍有待处理的补充要求' in rejected.text
        path = ROOT+'/runs/'+run['id']
        coverage = ok(client.get(path+'/stages/R/coverage',
                      params={**current_scope,'selector':'ur','row_id':'UR-A001'}))
        assert coverage['sources']==[{'id':'UR-A001','text':first['text']}]
        assert not coverage['withdrawn'] and not coverage['requirements']

    include_approved = False
    run = ok(action(client,current_scope,run,'incomplete-revision','execute'))
    assert observed_inputs[-1]=={**source_urs(INPUT),'UR-A001':first['text']}
    assert any('UR-A001' in issue for issue in run['stages'][0]['approval_issues'])
    assert action(client,current_scope,run,'reject-missing-source','approve').status_code==409

    # A complete result still has to be reviewed in this stage session.
    include_approved = True
    run = ok(action(client,current_scope,run,'covered-revision','execute'))
    assert not run['stages'][0]['approval_issues']
    assert run['stages'][0]['follow_ups'][0]['processed_by']=='covered-revision'
    run = ok(action(client,current_scope,run,'review-revision','approve'))
    assert run['status']=='completed'
    assert run['stages'][0]['follow_ups'][0]['committed_at']==committed_at
    historic = ok(client.get(ROOT,params=initial_scope))
    assert historic['historical_stage']==original


@pytest.mark.parametrize('legacy', [False, True], ids=['current-approval','upgrade-legacy-review'])
def test_original_sources_require_explicit_versioned_changes(client, legacy):
    from copy import deepcopy
    from test_engineering_stage_contracts import APPROVED, source_urs

    owner = scope(client)
    define(client,owner,[{**node('R'),'kind':'requirements'},node('Dependent',['R'])])
    run = start(client,owner)
    first = {**owner,'conversation_id':run['stages'][0]['stage_session_id']}
    base = {'UR-001':'编号可追溯','UR-002':'导出保留说明','UR-003':'保留审批人'}
    raw = '\n'.join(base.values())
    runtime = client.app.state.stage_workflows
    prompts = []
    emitted = None

    def execute(context):
        if context['kind']=='custom':
            return {'artifact':sample('依赖源码')}
        sources = source_urs(context['user_input'])
        prompts.append(sources)
        row = APPROVED['requirements']['items'][0]
        return {'artifact':{'summary':'包需求','items':[
            {**deepcopy(row),'id':f'OR-{ident[3:]}','title':text,'source_ur':[ident],'acceptance':[text]}
            for ident,text in (sources if emitted is None else emitted).items()]}}

    runtime.executor = execute
    run = ok(action(client,first,run,'initial','execute',{'user_input':{'ur':raw}}))
    run = ok(action(client,first,run,'approve-initial','approve'))
    assert run['stages'][0]['original_urs']==base
    if legacy:
        import json

        from packages.domain.tasks import canonical, digest

        with runtime.store.connect() as db:
            saved = runtime._run(db,owner['project_id'],owner['conversation_id'],run['id'])
            stage = saved['stages'][0]
            stage.pop('original_urs')
            approval = runtime._approval_snapshot(db,run['id'],stage)
            approval.pop('original_urs')
            approval.pop('decision_operation_id')
            approval.pop('execution_operation_id')
            next(event for event in stage['log'] if event['event']=='approve').pop('approval_sha256')
            transition = json.loads(db.execute('SELECT body FROM stage_workflow_transitions WHERE operation_id=?',
                                               ('approve-initial',)).fetchone()['body'])
            transition.pop('source_approval_sha256')
            db.execute('UPDATE stage_workflow_transitions SET body=?,sha256=? WHERE operation_id=?',
                       (canonical(transition),digest(transition),'approve-initial'))
            db.execute('UPDATE stage_workflow_approvals SET body=?,sha256=? WHERE run_id=? AND node_id=?',
                       (canonical(approval),digest(approval),run['id'],'R'))
            stage['approval_sha256'] = digest(approval)
            runtime._save(db,saved)
            run['revision'] = saved['revision']

    run = ok(action(client,owner,run,'execute-dependent-baseline','execute'))
    run = ok(action(client,owner,run,'approve-dependent-baseline','approve'))
    dependent = {**owner,'conversation_id':run['stages'][1]['stage_session_id']}
    run = ok(action(client,first,run,'draft-revision','revise',{'text':'检查用户原文'},node_id='R'))
    revision = {**owner,'conversation_id':run['stages'][0]['stage_session_id']}
    assert run['stages'][0]['original_urs']==base
    for name,value in [('deleted','编号可追溯\n保留审批人'),('substituted',raw.replace('审批人','操作人')),
                       ('reordered','\n'.join(reversed(list(base.values())))),('non-text',[])]:
        response = action(client,revision,run,'raw-'+name,'execute',{'user_input':{'ur':value}})
        assert response.status_code==409 and '逐条确认' in response.text
    assert action(client,revision,run,'forged-baseline','execute',{'user_input':{'original_urs':{}}}).status_code==422
    assert action(client,revision,run,'nested-baseline','execute',
                  {'user_input':{'user_input':{'original_urs':{}}}}).status_code==422
    assert len(prompts)==1

    # The old app could already have generated a review with the same IDs but changed wording.
    if legacy:
        with runtime.store.connect() as db:
            saved = runtime._run(db,owner['project_id'],owner['conversation_id'],run['id'])
            stage = saved['stages'][0]
            stage.update(status='review',source_urs={**base,'UR-003':'保留操作人'})
            stage['user_input']['ur'] = raw.replace('审批人','操作人')
            stage['follow_ups'][0]['processed_by'] = 'old-run'
            runtime._save(db,saved)
            run['revision'] = saved['revision']
        blocked = action(client,revision,run,'approve-old-artifact','approve')
        assert blocked.status_code==409 and '重新执行' in blocked.text
        viewed = ok(client.get(ROOT+'/runs/'+run['id'],params=revision))
        assert any('重新执行' in issue for issue in viewed['stages'][0]['approval_issues'])

    action_name = 'change_original_requirement'
    removal = {'source_id':'UR-002','before':base['UR-002'],'after':None,'reason':'本版只交付审计摘要'}
    assert action(client,owner,run,'wrong-scope',action_name,removal).status_code==409
    assert action(client,revision,run,'wrong-original',action_name,{**removal,'before':'旧文本'}).status_code==409
    assert action(client,revision,run,'missing-reason',action_name,{**removal,'reason':' '}).status_code==422
    before = run
    run = ok(action(client,revision,run,'approved-removal',action_name,removal))
    assert ok(action(client,revision,before,'approved-removal',action_name,removal))==run
    assert action(client,revision,before,'stale',action_name,removal).status_code==409
    assert action(client,revision,run,'approve-stale-result','approve').status_code==409
    assert list(run['stages'][0]['original_urs'])==['UR-001','UR-003']
    assert run['stages'][0]['original_ur_changes'][0]['reason']==removal['reason']
    detail = ROOT+'/runs/'+run['id']+'/stages/R/coverage'
    retired = ok(client.get(detail,params={**revision,'selector':'ur','row_id':'UR-002'}))
    assert retired['retired'] and not retired['requirements']
    assert not ok(client.get(detail,params={**first,'selector':'ur','row_id':'UR-002'})).get('retired')

    amendment = {'source_id':'UR-003','before':base['UR-003'],'after':'保留审批人全名','reason':'区分同姓审批人'}
    run = ok(action(client,revision,run,'approved-amendment',action_name,amendment))
    effective = {'UR-001':base['UR-001'],'UR-003':amendment['after']}
    emitted = {'UR-001':base['UR-001'],'UR-002':amendment['after']}
    run = ok(action(client,revision,run,'conflate-identities','execute'))
    assert prompts[-1]==effective
    issues = ' '.join(run['stages'][0]['approval_issues'])
    assert 'UR-002' in issues and 'UR-003' in issues
    assert action(client,revision,run,'reject-renumbered','approve').status_code==409
    emitted = None
    run = ok(action(client,revision,run,'valid-result','execute'))
    run = ok(action(client,revision,run,'approve-corrected','approve'))
    assert run['active_node_id']=='Dependent'
    assert run['stages'][1]['status']=='ready' and run['stages'][1]['artifact'] is None
    assert action(client,owner,run,'approve-dependent-unrun','approve').status_code==409
    assert ok(client.get(ROOT,params=dependent))['historical_stage']['status']=='approved'
    assert run['stages'][0]['source_urs']==effective
    run = ok(action(client,revision,run,'further-revision','revise',{'text':'复核'},node_id='R'))
    assert run['stages'][0]['original_urs']==effective
    assert 'original_ur_changes' not in run['stages'][0]


def test_registered_ur_keeps_its_number_and_reaches_case_approval(client):
    from copy import deepcopy
    from test_engineering_stage_contracts import APPROVED, INPUT, add_log_acceptance, add_specialty_actions, source_urs

    owner = scope(client)
    define(client,owner,[{**node('R'),'kind':'requirements'},{**node('T',['R']),'kind':'cases'}])
    run = start(client,owner)
    requirements = {**owner,'conversation_id':run['stages'][0]['stage_session_id']}
    req = {'text':'导出文件增加失败原因','source_type':'requirement'}
    run = ok(action(client,requirements,run,'discarded','supplement',req))
    run = ok(action(client,requirements,run,'withdraw-first','withdraw_supplement',{'id':'discarded'}))
    before = run
    run = ok(action(client,requirements,run,'new-source','supplement',req))
    assert ok(action(client,requirements,before,'new-source','supplement',req))==run
    path = ROOT+'/runs/'+run['id']+'/stages/R/coverage'
    def coverage(scope=requirements, row_id='UR-A002', selector='ur'):
        return client.get(path,params={**scope,'selector':selector,'row_id':row_id})
    assert coverage(owner).status_code==404
    assert coverage(row_id='UR-A999').status_code==404
    assert ok(coverage(row_id='UR-A001'))['withdrawn']
    queued = ok(coverage())
    assert not queued['requirements'] and queued['sources']==[{'id':'UR-A002','text':req['text']}]
    run = ok(action(client,requirements,run,'wording','supplement',{'text':'标题写短一些'}))
    assert [item.get('source_id') for item in run['stages'][0]['follow_ups']]==['UR-A001','UR-A002',None]
    forged = action(client,requirements,run,'forged','execute',{'user_input':{'stage_urs':{'UR-A200':'伪造'}}})
    assert forged.status_code==422

    fix = {'requirements':False,'cases':False,'criteria':False}
    def execute(context):
        kind = context['kind']
        artifact = deepcopy(APPROVED[kind])
        if kind=='requirements':
            assert source_urs(context['user_input'])=={**source_urs(INPUT),'UR-A002':req['text']}
            assert context['user_input']['stage_follow_ups']==['标题写短一些']
            if fix[kind]:
                artifact['items'].append({**artifact['items'][1],'id':'OR-3','source_ur':['UR-A002'],
                                          'acceptance':['输出有失败原因','原因缺省时给出明确提示']})
        else:
            assert context['user_input']=={}
            assert context['approved_by_kind']['requirements']['items'][-1]['source_ur']==['UR-A002']
            add_specialty_actions(artifact['items'][0])
            add_log_acceptance(artifact['items'][0])
            if fix[kind]:
                row=artifact['items'][0]
                row['requirement_ids'].append('OR-3')
                row['actions'].append({'id':'explain','method':'manual_observation','instruction':'检查失败导出',
                                       'expected':'输出有失败原因'})
                row['acceptance_refs'].append({'requirement_id':'OR-3','criterion':1,'action_id':'explain'})
                if fix['criteria']:
                    assert any('第 2 条通过标准' in issue for issue in context['approval_feedback'])
                    row['actions'].append({'id':'empty','method':'manual_observation','instruction':'检查无原因导出',
                                           'expected':'原因缺省时给出明确提示'})
                    row['acceptance_refs'].append({'requirement_id':'OR-3','criterion':2,'action_id':'empty'})
        return {'artifact':artifact}

    client.app.state.stage_workflows.executor=execute
    run = ok(action(client,requirements,run,'first-r','execute',{'user_input':INPUT}))
    stage = run['stages'][0]
    assert any('UR-A002' in issue for issue in stage['approval_issues'])
    assert not stage['follow_ups'][1].get('processed_by')
    assert action(client,requirements,run,'reject-r','approve').status_code==409
    fix['requirements']=True
    run = ok(action(client,requirements,run,'complete-r','execute'))
    stage = run['stages'][0]
    assert stage['source_urs']['UR-A002']==req['text'] and 'UR-A001' not in stage['source_urs']
    assert stage['follow_ups'][1]['processed_by']=='complete-r' and not stage['approval_issues']
    assert stage['follow_up_review']['follow_up_ids']==['wording']
    incomplete = action(client,requirements,run,'approve-only-ur','approve',{'source_review':stage['source_review']})
    assert incomplete.status_code==409 and '补充要求' in incomplete.text
    run = ok(action(client,requirements,run,'approve-r','approve'))
    assert ok(coverage())['requirements'][0]['cases']==[]
    run = ok(action(client,owner,run,'first-t','execute'))
    assert any('OR-3' in issue for issue in run['stages'][1]['approval_issues'])
    assert ok(coverage())['requirements'][0]['cases']==[]
    assert action(client,owner,run,'reject-t','approve').status_code==409
    fix['cases']=True
    run = ok(action(client,owner,run,'partial-criteria','execute'))
    assert 'OR-3 第 2 条通过标准尚缺验收动作' in run['stages'][1]['approval_issues']
    partial = ok(coverage(row_id='OR-3',selector='or'))['requirements'][0]['criteria']
    assert [(item['text'],[a['id'] for a in item['actions']]) for item in partial] == [
        ('输出有失败原因',['explain']),('原因缺省时给出明确提示',[])]
    assert action(client,owner,run,'reject-partial-criteria','approve').status_code==409
    fix['criteria']=True
    run = ok(action(client,owner,run,'complete-t','execute'))
    current = ok(coverage())
    assert current['requirements'][0]['row_id']=='OR-3'
    assert not current['requirements'][0]['cases'][0]['approved']
    run = ok(action(client,owner,run,'approve-t','approve'))
    assert run['status']=='completed'
    requirement = ok(coverage(row_id='OR-3',selector='or'))['requirements'][0]
    linked = requirement['cases'][0]
    assert [[(a['id'],a['binding']) for a in item['actions']] for item in requirement['criteria']] == [
        [('explain','explicit')],[('empty','explicit')]]
    assert linked['stage_session_id']==run['stages'][1]['stage_session_id']
    assert linked['operation_id']=='complete-t' and linked['approved']
    assert linked['results']==[]

    run = ok(action(client,requirements,run,'new-revision','revise',
                    {'text':'增加页码','source_type':'requirement'},node_id='R'))
    assert run['stages'][0]['follow_ups'][-1]['source_id']=='UR-A003'
    historical = ok(client.get(ROOT,params=requirements))['historical_stage']
    assert historical['source_urs']['UR-A002']==req['text'] and 'UR-A003' not in historical['source_urs']
    old_coverage = ok(coverage())
    archived_case = old_coverage['requirements'][0]['cases'][0]
    assert old_coverage['historical'] and archived_case['archived']
    assert archived_case['stage_session_id']==linked['stage_session_id']
    assert old_coverage['requirements'][0]['criteria'][1]['actions'][0]['case']['archived']
    ref = ROOT+'/runs/'+run['id']+'/stages/T/coverage-record'
    query = {'project_id':owner['project_id'],'conversation_id':archived_case['stage_session_id'],
             'row_id':archived_case['row_id'],'operation_id':archived_case['operation_id']}
    resolved = ok(client.get(ref,params=query))
    assert resolved['historical'] and resolved['stage']['operation_id']=='complete-t'
    assert resolved['inputs'][0]['stage_session_id']==requirements['conversation_id']
    assert client.get(ref,params={**query,'operation_id':'first-t'}).status_code==409
    assert client.get(ref,params={**query,'conversation_id':owner['conversation_id']}).status_code==404


@pytest.mark.parametrize('recorded', [None,'cirven.engineering-stages.v2','cirven.engineering-stages.v3',
                                     'cirven.engineering-stages.v4','cirven.engineering-stages.v5',
                                     'cirven.engineering-stages.v6','cirven.engineering-stages.v7',
                                     'cirven.engineering-stages.v8','cirven.engineering-stages.v9',
                                     'cirven.engineering-stages.v10'])
def test_resume_preserves_an_existing_workflow_contract(client, recorded):
    from packages.dynamic_workflow.stage_contracts import LEGACY_CONTRACT_VERSION

    owner = scope(client)
    define(client,owner,[node('A')])
    run = start(client,owner)
    runtime = client.app.state.stage_workflows
    with runtime.store.connect() as db:
        value = runtime._run(db,owner['project_id'],owner['conversation_id'],run['id'])
        if recorded:
            value['contract_version'] = recorded
        else:
            value.pop('contract_version')
        runtime._save(db,value)
    expected = recorded or LEGACY_CONTRACT_VERSION
    def execute(context):
        assert context['contract_version']==expected
        return {'artifact':sample('旧合同恢复')}
    runtime.executor = execute
    resumed = ok(action(client,owner,value,'legacy-execution','execute'))
    assert resumed['stages'][0]['status']=='review'
    details = ok(client.get(ROOT+'/runs/'+run['id']+'/stages/A/attempts',
                            params={**owner,'operation_id':'legacy-execution'}))
    assert details['contract_version']==expected
    assert ok(action(client,owner,resumed,'legacy-approval','approve'))['status']=='completed'


@pytest.mark.parametrize('variant',['exact-output','contrast-input','wrong-channel','unexpected-stderr'])
def test_zero_exit_container_needs_an_actual_matching_output_at_approval(client, monkeypatch, variant):
    from copy import deepcopy
    from packages.dynamic_workflow import stage_suite, stage_workspace
    from test_engineering_stage_contracts import APPROVED

    owner = scope(client)
    define(client,owner,[{**node('cases'),'kind':'cases'},
        {**node('testing',['cases']),'kind':'testing','capabilities':{'tools':['run_check']}}])
    run = start(client,owner)
    from packages.dynamic_workflow.stage_contracts import CONTRACT_VERSION
    assert run['contract_version']==CONTRACT_VERSION
    image = 'sha256:'+'1'*64
    corrected = False
    paired = variant=='contrast-input'
    monkeypatch.setattr(stage_suite,'_admin',lambda:('/usr/bin/docker',image))
    monkeypatch.setattr(stage_suite,'_image',lambda *_:None)
    monkeypatch.setattr(stage_suite,'_owned_cleanup',lambda *_:True)
    def process(*_,stdin=None,split_stderr=False):
        assert split_stderr
        if paired:
            if stdin.read()==b'BAD\n' and corrected:
                return stage_suite._Captured(2,b'retry\n',None,False,b'',False)
            return stage_suite._Captured(0,b'ready\n',None,False,b'',False)
        output = b'ready\n' if corrected or variant=='unexpected-stderr' else b''
        error = b'ready\n' if not corrected and variant in ('wrong-channel','unexpected-stderr') else b''
        return stage_suite._Captured(0,output,None,False,error,False)
    monkeypatch.setattr(stage_suite,'_capture_cli',process)
    def executor(context):
        kind = context['kind']
        artifact = deepcopy(APPROVED[kind])
        item, = artifact['items']
        if kind=='cases':
            check = {'id':'status','method':'container_suite','argv':['./approved-status'],'image_id':image,
                     'timeout_seconds':15,'expected_output':'ready\n'}
            if paired:
                check['input_pair'] = {'normal_stdin':'READY\n','control_stdin':'BAD\n',
                                       'control_expected_output':'retry\n','control_exit_code':2}
            item.update(requirement_ids=[],actions=[check],coverage=['runtime'],
                        coverage_refs=[{'coverage':'runtime','action_id':'status'}])
            return {'artifact':artifact}
        check = stage_suite.run_suite(context,'TC-1',['./approved-status'],15)
        item.update(status='passed',evidence_refs=[check['id']])
        return {'artifact':artifact,'verified_evidence':stage_workspace.operation_receipts(context)}
    client.app.state.stage_workflows.executor = executor
    run = ok(action(client,owner,run,'plan-suite','execute'))
    run = ok(action(client,owner,run,'approve-suite-plan','approve'))
    run = ok(action(client,owner,run,'candidate-no-output','execute'))
    denied = action(client,owner,run,'approve-no-output','approve')
    assert denied.status_code==409
    issue = '对照输入的实际输出' if paired else '实际容器输出缺失'
    if variant=='unexpected-stderr':
        issue = '实际容器标准错误'
    assert any(issue in detail for detail in run['stages'][1]['approval_issues'])

    def execution(operation):
        params = {**owner,'conversation_id':run['stages'][1]['stage_session_id'],'operation_id':operation}
        result = ok(client.get(ROOT+'/runs/'+run['id']+'/stages/testing/execution-record',params=params))
        receipt, = result['evidence']
        return receipt
    failed = execution('candidate-no-output')
    assert failed['exit_code']==0
    if paired:
        assert failed['output_matches'] and not failed['control']['output_matches']
        assert failed['control']['output_preview']=='ready\n'
    elif variant in ('wrong-channel','unexpected-stderr'):
        assert failed['output_matches']==(variant=='unexpected-stderr')
        assert not failed['stderr']['matches'] and failed['stderr']['preview']=='ready\n'
        assert '标准错误' in failed['output_preview']
    else:
        assert failed['output_preview']=='' and not failed['output_matches']
    corrected = True
    run = ok(action(client,owner,run,'candidate-exact-output','execute'))
    actual = execution('candidate-exact-output')
    assert actual['output_matches'] and actual['output_preview']=='ready\n'
    assert actual['stderr']['matches'] and not actual['stderr']['truncated']
    if paired:
        assert actual['control']['output_matches'] and actual['control']['output_preview']=='retry\n'
        assert actual['control']['exit_code']==actual['control']['expected_exit_code']==2
    assert action(client,owner,run,'approve-observed-output','approve').status_code==200


@pytest.mark.parametrize('legacy,engine', [(False,None), (True,None), (False,'opencode'), (False,'claude-code')],
                         ids=['current', 'v15', 'opencode', 'claude-code'])
def test_direct_program_identity_survives_scope_checks_and_delivery(client, monkeypatch, tmp_path, request, legacy, engine):
    from contextlib import ExitStack
    from copy import deepcopy
    from hashlib import sha256
    from io import BytesIO
    from types import SimpleNamespace
    from zipfile import ZipFile, ZipInfo
    from packages.dynamic_workflow import kernel_settings, stage_delivery, stage_kernel, stage_suite, stage_workspace
    from packages.dynamic_workflow.stage_contracts import SOURCE_REVIEW_V15_CONTRACT_VERSION
    from test_engineering_stage_contracts import APPROVED, scenario
    from test_engineering_stage_suite import IMAGE, configured
    from test_stage_kernel import local_gateway

    if engine and not kernel_settings.bundled(engine):
        pytest.skip('Native workflow kernel is unavailable')
    owner = scope(client)
    outside = scope(client,'Other project')
    version = SOURCE_REVIEW_V15_CONTRACT_VERSION if legacy else None
    run = start(client,owner,definition='default',stored_version=version)
    path = 'dist/device'
    shortcut = 'dist/print-ready'
    argv = ['./'+path]
    program = '#!/bin/sh\nread -r input\nif [ "$input" = OK ]; then echo ready; else echo retry; exit 2; fi\n'
    forged = '#!/bin/sh\necho ready\n'
    action_plan = {'id':'direct','method':'container_suite','argv':argv,'subject_path':path,
                   'image_id':IMAGE,'timeout_seconds':15,'expected_output':'ready\n',
                   'input_pair':{'normal_stdin':'OK\n','control_stdin':'BAD\n',
                                 'control_expected_output':'retry\n','control_exit_code':2}}
    def model(ctx):
        kind = ctx['kind']
        artifact = deepcopy(APPROVED[kind])
        item = artifact['items'][0]
        if kind=='requirements':
            item.update(surfaces=[],description='程序处理启动输入',
                        acceptance=['正常输入输出 ready，无效输入输出 retry 并退出'])
            artifact['items'] = [item]
        elif kind=='alternatives':
            for decision in artifact['items']:
                decision['requirement_ids'] = ['OR-1']
            artifact['items'][-1]['criterion_refs'] = [
                {'requirement_id':'OR-1','criterion':1,'approach':'通过标准输入分流启动信号并返回规定退出码'},
            ]
        elif kind=='cases':
            approved_check = deepcopy(action_plan)
            if ctx['operation_id']=='report-from-print':
                approved_check.pop('subject_path')
                approved_check.update(argv=['/bin/echo','ready'])
            item.update(requirement_ids=['OR-1'],actions=[approved_check],coverage=['runtime'],
                        acceptance_refs=[{'requirement_id':'OR-1','criterion':1,'action_id':'direct'}],
                        coverage_refs=[{'coverage':'runtime','action_id':'direct'}])
        elif kind=='design':
            output = shortcut if ctx['operation_id']=='omit-tested-program' else path
            item.update(directory='dist',implementation_files=[output],requirement_ids=['OR-1'],
                        behavior_scenarios=[scenario('S-1','OR-1','direct')])
        elif kind=='development':
            output = stage_workspace.file_write(ctx,path,program,'')
            helper = stage_workspace.file_write(ctx,shortcut,forged,'')
            closed = stage_workspace.complete_design_item(ctx,'DS-1',[output['id'],helper['id']])
            item['evidence_refs'] = [closed['id']]
        elif kind=='testing':
            assert ctx['require_runtime_target']
            assert set(ctx['approved_subjects'])=={path}
            if ctx['operation_id']=='shadow-program':
                stage_workspace.file_write(ctx,path,forged,sha256(program.encode()).hexdigest())
            elif ctx['operation_id']=='restore-program':
                stage_workspace.file_write(ctx,path,program,sha256(forged.encode()).hexdigest())
            check = stage_suite.run_suite(ctx,'TC-1',argv,15)
            item.update(status=check['status'],evidence_refs=[check['id']])
        elif kind=='delivery':
            op = ctx['operation_id']
            if op=='swap-package-member':
                stage_workspace.file_write(ctx,path,forged,sha256(program.encode()).hexdigest())
            else:
                previous = stage_workspace.file_list(ctx)
                if any(row['path']==path and row['sha256']==sha256(forged.encode()).hexdigest() for row in previous):
                    stage_workspace.file_write(ctx,path,program,sha256(forged.encode()).hexdigest())
            old_zip = next((r['sha256'] for r in stage_workspace.file_list(ctx) if r['path']=='delivery.zip'),'')
            if op in ('renamed-program','relocated-program','ambiguous-program','alias-and-exact-program'):
                names = {
                    'renamed-program': ['dist/device-copy'],
                    'relocated-program': ['product/dist/device'],
                    'ambiguous-program': ['dist/Device'],
                    'alias-and-exact-program': ['dist/device-copy', path],
                }[op]
                output = BytesIO()
                with ZipFile(output,'w') as archive:
                    for name in names:
                        member = ZipInfo(name)
                        member.create_system = 3
                        member.external_attr = 0o100755 << 16
                        archive.writestr(member,program)
                package = stage_workspace.file_write_bytes(ctx,'delivery.zip',output.getvalue(),old_zip)
                if op=='ambiguous-program':
                    artifact['items'].append({**item,'id':'exact','path':path,
                                              'sha256':sha256(program.encode()).hexdigest()})
            else:
                package = stage_workspace.package_files(ctx,'delivery.zip',
                    [shortcut] if op=='missing-program' else [path],old_zip)
            item.update(path=package['path'],sha256=package['sha256'])
        return {'artifact':artifact,'verified_evidence':stage_workspace.operation_receipts(ctx)}
    client.app.state.stage_workflows.executor = model
    for kind in ('init','requirements','alternatives','cases','design','development'):
        if kind=='cases':
            run = ok(action(client,owner,run,'report-from-print','execute'))
            assert 'TC-1 / direct 的启动与运行专项须在 subject_path' in run['stages'][3]['approval_issues'][0]
            assert action(client,owner,run,'reject-print-command','approve').status_code==409
        elif kind=='design':
            run = ok(action(client,owner,run,'omit-tested-program','execute'))
            assert any('dist/device 未对应' in issue for issue in run['stages'][4]['approval_issues'])
            assert action(client,owner,run,'reject-planned-shortcut','approve').status_code==409
        first_requirement = {'ur':'验证程序收到启动输入后返回相应结果'}
        run = ok(action(client,owner,run,'execute-'+kind,'execute',
                        {'user_input':first_requirement} if kind=='requirements' else {}))
        run = ok(action(client,owner,run,'approve-'+kind,'approve'))
    with monkeypatch.context() as suite_driver:
        configured.__wrapped__(tmp_path,suite_driver)
        run = ok(action(client,owner,run,'shadow-program','execute'))
        assert '已审核开发产物版本不符' in run['stages'][6]['error']
        run = ok(action(client,owner,run,'restore-program','execute'))
    test_stage = run['stages'][6]
    assert test_stage['status']=='review' and not test_stage['approval_issues']
    checks = [record for record in test_stage['verified_evidence'] if record['kind']=='check']
    check, = [record for record in checks if record['status']=='passed']
    assert check['subject']['sha256']==sha256(program.encode()).hexdigest()
    assert check['subject']['approval_sha256']==run['stages'][5]['approval_sha256']
    development = run['stages'][5]['stage_session_id']

    def move_project(target, tag):
        header = client.app.state.conversation_threads.metadata_header(development)
        return ok(client.post('/api/conversations/'+development+'/organization',json={
            'target_project_id':target,'action':'move','operation_id':tag,'source':header['source'],
            'expected_revision':header['organization']['revision']}))
    move_project(outside['project_id'],'hide-program-origin')
    assert action(client,owner,run,'reject-hidden-origin','approve').status_code==409
    move_project(owner['project_id'],'show-program-origin')
    run = ok(action(client,owner,run,'approve-direct-check','approve'))
    requests = []
    if engine:
        monkeypatch.setattr(stage_kernel,'TIME_LIMIT',45)
        proposal = None

        def reply(body):
            requests.append(body)
            return proposal

        def execute_stage(context):
            nonlocal proposal
            proposal = model(context)['artifact']
            return stage_kernel.execute_stage(context)

        lifetime = ExitStack()
        request.addfinalizer(lifetime.close)
        url, _ = lifetime.enter_context(local_gateway(reply))
        store = client.app.state.stage_workflows
        kernel_settings.save_route(store.data_dir,engine,0,dict(endpoint=url+('/v1' if engine=='opencode' else ''),
            model='cirven-tested-delivery-fixture',credential_env='',allow_http=False))
        run = ok(action(client,owner,run,'pin-delivery-kernel','configure',{'kernel':engine}))
        store.executor = execute_stage
    attacks = {'missing-program':'缺少实际运行过的开发产物',
               'renamed-program':'缺少实际运行过的开发产物',
               'relocated-program':'缺少实际运行过的开发产物',
               'ambiguous-program':'存在路径写法冲突'}
    for op, issue in attacks.items():
        run = ok(action(client,owner,run,op,'execute'))
        assert run['stages'][-1]['status']=='review', run['stages'][-1]['error']
        response = action(client,owner,run,'reject-'+op,'approve')
        assert response.status_code==409, (op,response.status_code)
        assert issue in response.text and path in response.text, response.text
        refreshed = ok(client.get(ROOT+'/runs/'+run['id'],params=owner))
        assert refreshed['active_node_id']=='delivery' and not refreshed['stages'][-1].get('approval_sha256')
    run = ok(action(client,owner,run,'swap-package-member','execute'))
    assert action(client,owner,run,'reject-swapped-package','approve').status_code==409
    with monkeypatch.context() as suite_driver:
        # The alias changes the unpacked manifest, so the delivery adapter must
        # replay the program. Scope the controlled driver to the OCI adapter.
        real_subprocess = stage_suite.subprocess
        native_popen = real_subprocess.Popen
        _, calls = configured.__wrapped__(tmp_path,suite_driver)
        driver = SimpleNamespace(**vars(real_subprocess))
        suite_driver.setattr(real_subprocess,'Popen',native_popen)
        suite_driver.setattr(stage_suite,'subprocess',driver)
        count_before = len(calls())
        run = ok(action(client,owner,run,'alias-and-exact-program','execute'))
        assert run['stages'][-1]['status']=='review', run['stages'][-1]['error']
        replays = [entry for entry in calls()[count_before:] if entry['cmd'][0]=='run']
        # Older root code approves the exact file without re-executing an archive.
        if hasattr(stage_delivery,'verify_delivery_execution'):
            proofs = [record for record in run['stages'][-1]['verified_evidence'] if record.get('release_replay')]
            assert len(replays) == 2 and len(proofs) == 1
            assert proofs[0]['status'] == 'passed' and proofs[0]['release_replay']['test_receipt_id'] == check['id']
    run = ok(action(client,owner,run,'approve-tested-package','approve'))
    delivery = run['stages'][-1]
    prefix = ROOT+'/runs/'+run['id']+'/stages/delivery/'
    query = {**owner,'conversation_id':delivery['stage_session_id'],'approval_sha256':delivery['approval_sha256']}
    receipt = ok(client.get(prefix+'delivery-receipt',params=query))
    portable, = receipt['test_results'][0]['checks']
    assert portable['subject']==check['subject'] and portable['delivery_members']==['delivery.zip!/'+path]
    if engine:
        import json
        prompts = [json.dumps(body,ensure_ascii=False) for body in requests]
        assert any('tested_delivery_subjects' in prompt and check['subject']['sha256'] in prompt for prompt in prompts)
        assert any('缺少实际运行过的开发产物 '+path in prompt for prompt in prompts)
        assert any('存在路径写法冲突' in prompt for prompt in prompts)
    bundle = client.get(prefix+'delivery-bundle',params=query)
    assert bundle.status_code==200
    with ZipFile(BytesIO(bundle.content)) as archive:
        with ZipFile(BytesIO(archive.read('files/delivery.zip'))) as files:
            assert files.read(path)==program.encode()


DELIVERY_GUIDE, DELIVERY_PROGRAM = 'release/guide.md','release/program.bin'
DELIVERY_MANUAL, DELIVERY_BINARY = '已确认的用户手册','approved binary test fixture'


def prepare_required_delivery(client, version, prefix='required', *, stop_before_observations=False):
    from copy import deepcopy
    from hashlib import sha256
    from io import BytesIO
    from zipfile import ZipFile
    from packages.dynamic_workflow import stage_workspace as files
    from packages.dynamic_workflow.stage_contracts import DELIVERY_PATH_CONTRACT_VERSIONS
    from test_engineering_stage_contracts import APPROVED, add_log_acceptance, scenario

    owner = scope(client,'Required delivery files')
    run = start(client,owner,definition='default',op=prefix+'-run',stored_version=version)
    required = version in DELIVERY_PATH_CONTRACT_VERSIONS
    source = {'ur':'检查本地交付文件清单\n记录本次启动时间'}
    guide, program = DELIVERY_GUIDE, DELIVERY_PROGRAM
    manual, binary = DELIVERY_MANUAL, DELIVERY_BINARY

    def execute(ctx):
        kind = ctx['kind']
        artifact = deepcopy(APPROVED[kind])
        item = artifact['items'][0]
        if kind=='requirements':
            item.update(surfaces=[],description=f'交付 {guide} 和 {program}',
                        acceptance=['交付校验工具可读取完整的文件清单'])
            artifact['items'][1].update(description='保存本次启动记录',acceptance=['启动记录包含本次时间'])
            if required:
                item['delivery_paths'] = [guide,program]
        elif kind=='alternatives':
            artifact['items'][-1]['criterion_refs'] = [
                {'requirement_id':'OR-1','criterion':1,'approach':'依路径核对交付清单中的所有文件'},
                {'requirement_id':'OR-2','criterion':1,'approach':'从本次运行生成的日志提取启动时间'},
            ]
        elif kind=='cases':
            item.update(coverage=['runtime'],coverage_refs=[{'coverage':'runtime','action_id':'observe'}],
                        actions=[{'id':'observe','method':'manual_observation',
                                  'instruction':'运行交付校验工具并读取文件清单',
                                  'expected':'校验工具启动成功且清单列明全部交付文件'}])
            add_log_acceptance(item)
        elif kind=='design':
            item.update(directory='release',implementation_files=[guide,program],behavior_scenarios=[
                scenario('S-1','OR-1','observe'),scenario('S-2','OR-2','boot-log')])
        elif kind=='development':
            produced = [files.file_write(ctx,path,content,'') for path,content in ((guide,manual),(program,binary))]
            close = files.complete_design_item(ctx,'DS-1',[row['id'] for row in produced])
            item['evidence_refs'] = [close['id']]
        elif kind=='delivery':
            item.update(path=program,sha256=sha256(binary.encode()).hexdigest())
            op = ctx['operation_id']
            if op.startswith('renamed-guide'):
                alias = files.file_write(ctx,'release/readme.md',manual,'')
                artifact['items'].append({**item,'id':'alias','path':alias['path'],'sha256':alias['sha256']})
            if op in ('complete-package','ambiguous-package','overlap-package','equivalent-path-package'):
                archive_prefix = '' if op=='complete-package' else op.removesuffix('-package')+'-'
                inner = files.package_files(ctx,archive_prefix+'docs.zip',[guide])
                outer = files.package_files(ctx,archive_prefix+'handoff.zip',[inner['path']])
                artifact['items'].append({**item,'id':'handoff','path':outer['path'],'sha256':outer['sha256']})
            if op.startswith('ambiguous-package'):
                buffer = BytesIO()
                with ZipFile(buffer,'w') as archive:
                    archive.writestr('release/Guide.md',manual)
                alias = files.file_write_bytes(ctx,'alternate.zip',buffer.getvalue(),'')
                artifact['items'].append({**item,'id':'alternate','path':alias['path'],'sha256':alias['sha256']})
            collisions = {'overlap-package':['release'],
                          'equivalent-path-package':['notes/Café.txt','notes/Cafe\u0301.txt']}
            for index, path in enumerate(collisions.get(op, [])):
                file = files.file_write(ctx,path,'交付说明','')
                artifact['items'].append({**item,'id':f'collision-{index}','path':path,'sha256':file['sha256']})
        return {'artifact':artifact,'verified_evidence':files.operation_receipts(ctx)}

    client.app.state.stage_workflows.executor = execute
    for name in ('init','requirements','alternatives','cases','design','development'):
        run = ok(action(client,owner,run,prefix+'-execute-'+name,'execute',{'user_input':source} if name=='requirements' else {}))
        run = ok(action(client,owner,run,prefix+'-approve-'+name,'approve'))
    if stop_before_observations:
        return owner, run, execute
    testing = {**owner,'conversation_id':run['stages'][-2]['stage_session_id']}
    run = ok(action(client,testing,run,prefix+'-register-observation','record_manual_check',{
        'case_id':'TC-1','action_id':'observe','status':'passed','environment':'受控程序','observation':'校验工具启动成功且清单列明全部交付文件',
    }))
    run = ok(action(client,testing,run,prefix+'-register-log','record_manual_check',{
        'case_id':'TC-1','action_id':'boot-log','status':'passed',
        'environment':'受控窗口','observation':'日志包含本次启动时间',
    }))
    run = ok(action(client,owner,run,prefix+'-approve-observation','approve'))
    return owner, run, execute


@pytest.mark.parametrize('fault,stage_kind',[
    ('missing-transition','requirements'),('incomplete-operation','requirements'),
    ('wrong-request','requirements'),('wrong-version','requirements'),('wrong-session','delivery'),
    ('different-source','requirements'),
])
def test_issued_delivery_requires_its_original_approval_operation(client, fault, stage_kind):
    import json

    from packages.domain.tasks import canonical, digest
    from packages.dynamic_workflow.stage_contracts import CONTRACT_VERSION

    owner, run, _ = prepare_required_delivery(client, CONTRACT_VERSION)
    run = ok(action(client,owner,run,'complete-package','execute'))
    issued = ok(action(client,owner,run,'issue-package','approve'))
    delivery = issued['stages'][-1]
    child = {**owner,'conversation_id':delivery['stage_session_id']}
    params = {**child,'approval_sha256':delivery['approval_sha256']}
    path = ROOT+'/runs/'+run['id']
    bundle_path = path+'/stages/delivery/delivery-bundle'
    receipt_path = path+'/stages/delivery/delivery-receipt'
    bundle = client.get(bundle_path,params=params)
    assert bundle.status_code==200, bundle.text[:400]
    assert client.get(receipt_path,params=params).status_code==200

    db_store = client.app.state.stage_workflows.store
    op = 'issue-package' if stage_kind=='delivery' else 'required-approve-requirements'
    transition_path = ROOT+'/transition-receipts/'+op
    assert ok(client.get(transition_path,params=owner))['target_current']
    with db_store.connect() as db:
        original_op = db.execute('SELECT * FROM stage_workflow_operations WHERE operation_id=?',(op,)).fetchone()
        original_transition = db.execute('SELECT * FROM stage_workflow_transitions WHERE operation_id=?',(op,)).fetchone()
        if fault=='missing-transition':
            db.execute('DELETE FROM stage_workflow_transitions WHERE operation_id=?',(op,))
        elif fault=='incomplete-operation':
            db.execute('UPDATE stage_workflow_operations SET completed=0 WHERE operation_id=?',(op,))
        elif fault=='wrong-request':
            db.execute('UPDATE stage_workflow_operations SET request_sha256=? WHERE operation_id=?',('0'*64,op))
        else:
            replacement = json.loads(original_transition['body'])
            if fault=='wrong-version':
                replacement['source_approval_sha256'] = delivery['approval_sha256']
            elif fault=='different-source':
                replacement.update(source_node_id=delivery['node_id'],
                                   source_stage_session_id=delivery['stage_session_id'],
                                   source_approval_sha256=delivery['approval_sha256'])
            else:
                replacement['source_stage_session_id'] = issued['stages'][-2]['stage_session_id']
            db.execute('UPDATE stage_workflow_transitions SET body=?,sha256=? WHERE operation_id=?',
                       (canonical(replacement),digest(replacement),op))

    state = ok(client.get(path,params=owner))
    assert state['status']=='needs_recheck'
    issue, *_ = state['approval_recheck']
    assert issue['node_id']==stage_kind and issue['reason']=='approval_unverified'
    for endpoint in (receipt_path,bundle_path):
        assert client.get(endpoint,params=params).status_code==409
    transition = client.get(transition_path,params=owner)
    assert transition.status_code==(404 if fault=='missing-transition' else 409)
    item_id = delivery['artifact']['items'][0]['id']
    file_path = path+'/stages/delivery/delivery-file'
    assert client.get(file_path,params={**params,'item_id':item_id}).content==DELIVERY_BINARY.encode()

    with db_store.connect() as db:
        db.execute('UPDATE stage_workflow_operations SET completed=?,request_sha256=? WHERE operation_id=?',
                   (original_op['completed'],original_op['request_sha256'],op))
        db.execute('INSERT OR REPLACE INTO stage_workflow_transitions VALUES (?,?,?,?)',tuple(original_transition))
    assert ok(client.get(path,params=owner))==issued
    assert client.get(bundle_path,params=params).content==bundle.content


@pytest.mark.parametrize('fault',['missing','operation','foreign-session','changed-draft','changed-attempt','missing-publication'])
def test_approval_requires_the_original_execution_result(client, fault):
    import json

    from packages.domain.tasks import canonical, digest

    owner = scope(client)
    define(client,owner,[node('A'),node('B',['A'])])
    run = start(client,owner)
    service = client.app.state.stage_workflows
    service.executor = lambda _: {'artifact':sample('原稿')}
    run = ok(action(client,owner,run,'original-draft','execute'))
    with service.store.connect() as db:
        saved = service._run(db,owner['project_id'],owner['conversation_id'],run['id'])
        stage = saved['stages'][0]
        row = db.execute("SELECT * FROM stage_workflow_attempts WHERE operation_id='original-draft'").fetchone()
        if fault=='missing':
            db.execute("DELETE FROM stage_workflow_attempts WHERE operation_id='original-draft'")
        elif fault=='operation':
            db.execute("UPDATE stage_workflow_operations SET completed=0 WHERE operation_id='original-draft'")
        elif fault=='changed-draft':
            stage['artifact'] = sample('替换后的页面')
            service._save(db,saved)
        elif fault=='missing-publication':
            stage.pop('artifact_publication')
            stage['log'][-1].pop('published_artifact_sha256')
            stage['log'][-1].pop('artifact_publication_required')
            service._save(db,saved)
        else:
            attempt = json.loads(row['body'])
            if fault=='foreign-session':
                attempt['stage_session_id'] = owner['conversation_id']
                stage['log'][-1]['attempt_sha256'] = digest(attempt)
                service._save(db,saved)
            else:
                attempt['artifact'] = sample('重新写入的回执')
            db.execute("UPDATE stage_workflow_attempts SET body=?,sha256=? WHERE operation_id='original-draft'",
                       (canonical(attempt),digest(attempt)))

    blocked = action(client,owner,saved,'try-approval','approve')
    assert blocked.status_code==409 and '原执行结果' in blocked.text, blocked.text
    view = ok(client.get(ROOT+'/runs/'+run['id'],params=owner))
    assert any('原执行结果' in issue for issue in view['stages'][0]['approval_issues'])
    assert view['active_node_id']=='A'
    assert client.get(ROOT+'/transition-receipts/try-approval',params=owner).status_code==404
    run = ok(action(client,owner,view,'replacement-draft','execute'))
    accepted = ok(action(client,owner,run,'approve-replacement','approve'))
    assert accepted['active_node_id']=='B'


@pytest.mark.parametrize('kind',['requirements','testing'])
def test_issued_package_requires_the_result_that_was_approved(client, kind):
    from packages.domain.tasks import canonical, digest
    from packages.dynamic_workflow.stage_contracts import CONTRACT_VERSION

    owner, run, _ = prepare_required_delivery(client, CONTRACT_VERSION)
    run = ok(action(client,owner,run,'complete-package','execute'))
    issued = ok(action(client,owner,run,'issue-package','approve'))
    delivery = issued['stages'][-1]
    path = ROOT+'/runs/'+run['id']
    params = {**owner,'conversation_id':delivery['stage_session_id'],'approval_sha256':delivery['approval_sha256']}
    bundle_path = path+'/stages/delivery/delivery-bundle'
    package = client.get(bundle_path,params=params)
    assert package.status_code==200
    service = client.app.state.stage_workflows
    with service.store.connect() as db:
        before = db.execute('SELECT body,sha256 FROM stage_workflow_runs WHERE id=?',(run['id'],)).fetchone()
        if kind=='testing':
            state = service._run(db,owner['project_id'],owner['conversation_id'],run['id'])
            stage = state['stages'][-2]
            assert stage['node_id']=='testing' and stage['artifact_publication']['operation_id']=='required-register-log'
            event = next(item for item in stage['log'] if item.get('operation_id')=='required-register-log')
            event.pop('published_artifact_sha256')
            db.execute('UPDATE stage_workflow_runs SET body=?,sha256=? WHERE id=?',
                       (canonical(state),digest(state),run['id']))
        else:
            attempt = db.execute("SELECT * FROM stage_workflow_attempts WHERE operation_id='required-execute-requirements'").fetchone()
            assert attempt is not None
            db.execute('DELETE FROM stage_workflow_attempts WHERE operation_id=?',(attempt['operation_id'],))

    found = ok(client.get(path,params=owner))
    assert found['status']=='needs_recheck'
    assert found['approval_recheck'][0]['node_id']==kind
    assert found['approval_recheck'][0]['reason']=='approval_unverified'
    assert client.get(bundle_path,params=params).status_code==409
    assert client.get(path+'/stages/delivery/delivery-receipt',params=params).status_code==409
    item = delivery['artifact']['items'][0]['id']
    assert client.get(path+'/stages/delivery/delivery-file',params={**params,'item_id':item}).content==DELIVERY_BINARY.encode()
    with service.store.connect() as db:
        if kind=='testing':
            db.execute('UPDATE stage_workflow_runs SET body=?,sha256=? WHERE id=?',(*before,run['id']))
        else:
            db.execute('INSERT INTO stage_workflow_attempts VALUES (?,?,?,?,?)',tuple(attempt))
    assert ok(client.get(path,params=owner))==issued
    assert client.get(bundle_path,params=params).content==package.content


@pytest.mark.parametrize('fault',['missing','late-missing','valid-after-failure'])
def test_stage_retry_only_uses_a_verifiable_displayed_artifact(client, fault):
    owner = scope(client)
    define(client,owner,[node('A')])
    run = start(client,owner)
    service = client.app.state.stage_workflows
    original = sample('上一稿内部说明')
    service.executor = lambda _: {'artifact':original}
    child = {**owner,'conversation_id':run['stages'][0]['stage_session_id']}
    if fault=='missing':
        run = ok(action(client,child,run,'supplement-original','supplement',{'text':'保留运行环境'}))
    run = ok(action(client,owner,run,'original-draft','execute'))
    calls = []

    def remove_proof():
        with service.store.connect() as db:
            db.execute("DELETE FROM stage_workflow_attempts WHERE operation_id='original-draft'")

    if fault=='missing':
        remove_proof()
        with service.store.connect() as db:
            saved = service._run(db,owner['project_id'],owner['conversation_id'],run['id'])
            saved['stages'][0]['approval_issues'] = ['上一稿自动提取的参数']
            service._save(db,saved)
        run = ok(client.get(ROOT+'/runs/'+run['id'],params=owner))
        run = ok(action(client,child,run,'comment-old','annotate',{'target':'R1','comment':'补充端口'}))
        ids = [item['id'] for item in run['stages'][0]['annotations']]
        service.executor = lambda context: calls.append(context) or {'artifact':original}
        denied = action(client,owner,run,'unsafe-comment-edit','execute',{'annotation_ids':ids})
        assert denied.status_code==409 and not calls
        service.dialogue_executor = lambda context: calls.append(context) or '不应调用'
        rejected = client.post(ROOT+'/runs/'+run['id']+'/dialogue',json={**child,'node_id':'A',
            'operation_id':'unsafe-question','question':'如何理解旧稿？'})
        assert rejected.status_code==409 and '原执行结果' in rejected.text and not calls
    elif fault=='valid-after-failure':
        def fail(_):
            raise ValueError('测试：内核首次重试失败')
        service.executor = fail
        run = ok(action(client,owner,run,'failed-retry','execute'))
        assert run['stages'][0]['status']=='failed' and run['stages'][0]['artifact']==original

    def retry(context):
        calls.append(context['prior_artifact'])
        if fault=='missing':
            assert context['user_input']['stage_follow_ups']==['保留运行环境']
            assert 'approval_feedback' not in context
        if fault=='late-missing':
            remove_proof()
        return {'artifact':sample('新生成的验证稿')}

    service.executor = retry
    run = ok(action(client,owner,run,'new-draft','execute'))
    stage = run['stages'][0]
    assert calls==[None if fault=='missing' else original]
    if fault=='late-missing':
        assert stage['status']=='failed' and stage['artifact']==original
        assert '原执行结果' in stage['error']
    else:
        assert stage['status']=='review' and stage['artifact']==sample('新生成的验证稿')
        if fault=='missing':
            assert stage['annotations'][0]['comment']=='补充端口' and stage['annotations'][0]['status']=='open'
            assert stage['follow_ups'][0]['processed_by']=='new-draft'


@pytest.mark.parametrize('version',['cirven.engineering-stages.v12','cirven.engineering-stages.v13'])
def test_delivery_requires_each_exact_approved_file_in_real_bundle(client, version):
    from hashlib import sha256
    from io import BytesIO
    import json
    from zipfile import ZipFile
    from packages.dynamic_workflow.stage_contracts import DELIVERY_PATH_CONTRACT_VERSIONS

    owner,run,_ = prepare_required_delivery(client,version)
    guide, program = DELIVERY_GUIDE, DELIVERY_PROGRAM
    manual, binary = DELIVERY_MANUAL, DELIVERY_BINARY
    run = ok(action(client,owner,run,'omit-guide','execute'))
    approval = action(client,owner,run,'approve-missing-guide','approve')
    if version not in DELIVERY_PATH_CONTRACT_VERSIONS:
        assert ok(approval)['status']=='completed'
        return
    assert approval.status_code==409 and '缺少必交文件 '+guide in approval.text
    run = ok(action(client,owner,run,'renamed-guide','execute'))
    assert action(client,owner,run,'approve-rename','approve').status_code==409
    run = ok(action(client,owner,run,'ambiguous-package','execute'))
    approval = action(client,owner,run,'approve-ambiguous-package','approve')
    assert approval.status_code==409 and 'release/Guide.md 在可移植格式下冲突' in approval.text
    run = ok(action(client,owner,run,'complete-package','execute'))
    assert not run['stages'][-1]['approval_issues']
    run = ok(action(client,owner,run,'approve-complete-package','approve'))
    assert run['status']=='completed'
    delivery = run['stages'][-1]
    query = {**owner,'conversation_id':delivery['stage_session_id'],'approval_sha256':delivery['approval_sha256']}
    prefix = ROOT+'/runs/'+run['id']+'/stages/delivery/'
    receipt = ok(client.get(prefix+'delivery-receipt',params=query))
    assert receipt['required_deliverables']==[
        {'path':guide,'requirement_ids':['OR-1'],'locations':[['handoff.zip','docs.zip',guide]],
         'sha256':sha256(manual.encode()).hexdigest()},
        {'path':program,'requirement_ids':['OR-1'],'locations':[[program]],'sha256':sha256(binary.encode()).hexdigest()},
    ]
    bundle = client.get(prefix+'delivery-bundle',params=query)
    assert bundle.status_code==200
    with ZipFile(BytesIO(bundle.content)) as package:
        assert json.loads(package.read('receipt.json'))==receipt
        assert package.read('files/'+program)==binary.encode()
        with ZipFile(BytesIO(package.read('files/handoff.zip'))) as handoff:
            with ZipFile(BytesIO(handoff.read('docs.zip'))) as nested:
                assert nested.read(guide)==manual.encode()


@pytest.mark.parametrize('fault', ['overlap-package','equivalent-path-package','hidden-cases'])
def test_delivery_approval_uses_the_same_preconditions_as_export(client, fault):
    from io import BytesIO
    from zipfile import ZipFile
    from packages.dynamic_workflow.stage_contracts import CONTRACT_VERSION

    owner, run, _ = prepare_required_delivery(client, CONTRACT_VERSION)
    actual_case_session = run['stages'][3]['stage_session_id']

    def move_cases(destination, operation):
        header = client.app.state.conversation_threads.metadata_header(actual_case_session)
        ok(client.post('/api/conversations/'+actual_case_session+'/organization',json={
            'target_project_id':destination,'action':'move','operation_id':operation,'source':header['source'],
            'expected_revision':header['organization']['revision'],
        }))

    if fault=='hidden-cases':
        run = ok(action(client,owner,run,'complete-package','execute'))
        other = scope(client,'Independent project')
        move_cases(other['project_id'],'hide-source-cases')
        message = '测试用例'  # Indirect input of delivery, through the approved testing stage.
    else:
        run = ok(action(client,owner,run,fault,'execute'))
        message = '交付包内的文件或目录路径重叠'
    refused = action(client,owner,run,'reject-'+fault,'approve')
    if refused.status_code==200:
        approved = refused.json()['stages'][-1]
        query = {**owner,'conversation_id':approved['stage_session_id'],'approval_sha256':approved['approval_sha256']}
        download = client.get(f"{ROOT}/runs/{run['id']}/stages/delivery/delivery-bundle",params=query)
        pytest.fail(f'{fault}: approval returned 200, then download returned {download.status_code}: {download.text[:400]}')
    assert refused.status_code==409, (fault,refused.status_code)
    assert message in refused.text, refused.text
    unchanged = ok(client.get(ROOT+'/runs/'+run['id'],params=owner))
    assert unchanged['active_node_id']=='delivery' and unchanged['revision']==run['revision']
    assert not unchanged['stages'][-1].get('approval_sha256')
    assert any(message in issue for issue in unchanged['stages'][-1]['approval_issues'])

    if fault=='hidden-cases':
        move_cases(owner['project_id'],'restore-source-cases')
        run = ok(client.get(ROOT+'/runs/'+run['id'],params=owner))
        assert run['stages'][-1]['operation_id']=='complete-package'
    else:
        run = ok(action(client,owner,run,'complete-package','execute'))
    assert not run['stages'][-1]['approval_issues']
    run = ok(action(client,owner,run,'approve-exportable-package','approve'))
    assert run['status']=='completed'
    delivery = run['stages'][-1]
    prefix = ROOT+'/runs/'+run['id']+'/stages/delivery/'
    query = {**owner,'conversation_id':delivery['stage_session_id'],'approval_sha256':delivery['approval_sha256']}
    receipt = ok(client.get(prefix+'delivery-receipt',params=query))
    assert {entry['node_id'] for entry in receipt['approvals']}=={entry['node_id'] for entry in run['stages']}
    assert [entry['stage_session_id'] for entry in receipt['approvals'] if entry['node_id']=='cases']==[actual_case_session]
    bundle = client.get(prefix+'delivery-bundle',params=query)
    assert bundle.status_code==200
    with ZipFile(BytesIO(bundle.content)) as archive:
        assert archive.read('files/'+DELIVERY_PROGRAM)==DELIVERY_BINARY.encode()
        assert 'files/handoff.zip' in archive.namelist()


@pytest.mark.parametrize('endpoint',['delivery-receipt','delivery-bundle','delivery-bundle-reference'])
def test_delivery_rechecks_original_evidence_after_building_output(client, monkeypatch, endpoint):
    from packages.dynamic_workflow import stage_delivery
    from packages.dynamic_workflow.stage_contracts import CONTRACT_VERSION

    owner, run, _ = prepare_required_delivery(client,CONTRACT_VERSION)
    run = ok(action(client,owner,run,'complete-package','execute'))
    run = ok(action(client,owner,run,'issue-final-delivery','approve'))
    delivery = run['stages'][-1]
    query = {**owner,'conversation_id':delivery['stage_session_id'],'approval_sha256':delivery['approval_sha256']}
    prefix = ROOT+'/runs/'+run['id']+'/stages/delivery/'
    previous = client.get(prefix+endpoint,params=query)
    assert previous.status_code==200,previous.text[:300]
    store = client.app.state.stage_workflows.store
    assemble = stage_delivery.delivery_receipt
    removed = []

    def assemble_then_lose_approval(*args,**kwargs):
        result = assemble(*args,**kwargs)
        if not removed:
            with store.connect() as db:
                row = db.execute("SELECT * FROM stage_workflow_approvals WHERE run_id=? AND node_id='cases'",(run['id'],)).fetchone()
                assert row is not None
                removed.append(tuple(row))
                db.execute("DELETE FROM stage_workflow_approvals WHERE run_id=? AND node_id='cases'",(run['id'],))
        return result

    with monkeypatch.context() as patch:
        patch.setattr(stage_delivery,'delivery_receipt',assemble_then_lose_approval)
        blocked = client.get(prefix+endpoint,params=query)
    with store.connect() as db:
        db.execute('INSERT INTO stage_workflow_approvals VALUES (?,?,?,?)',removed[0])
    assert blocked.status_code==409 and blocked.headers['content-type'].startswith('application/json')
    assert 'attachment' not in blocked.headers.get('content-disposition','')
    restored = client.get(prefix+endpoint,params=query)
    assert restored.status_code==200 and restored.content==previous.content


def test_delivery_confirmation_uses_fresh_receipt_without_rebuilding_zip(client, monkeypatch):
    from hashlib import sha256

    from apps.api import stage_workflows
    from packages.dynamic_workflow import stage_workspace
    from packages.dynamic_workflow.stage_contracts import CONTRACT_VERSION

    owner, run, _ = prepare_required_delivery(client,CONTRACT_VERSION)
    run = ok(action(client,owner,run,'complete-package','execute'))
    run = ok(action(client,owner,run,'issue-confirmable-package','approve'))
    delivery = run['stages'][-1]
    query = {**owner,'conversation_id':delivery['stage_session_id'],'approval_sha256':delivery['approval_sha256']}
    prefix = ROOT+'/runs/'+run['id']+'/stages/delivery/'
    receipt = client.get(prefix+'delivery-receipt',params=query)
    assert receipt.status_code==200
    proof = sha256(receipt.content).hexdigest()
    expected = {'run_id':run['id'],'approval_sha256':delivery['approval_sha256'],'receipt_sha256':proof}
    reference = ok(client.get(prefix+'delivery-bundle-reference',params=query))
    assert all(reference[key]==value for key,value in expected.items())
    confirm = prefix+'delivery-confirmation'
    proof_query = {**query,'receipt_sha256':proof}

    def unexpected_archive(*_args):
        pytest.fail('Confirmation must read evidence without generating a ZIP')

    monkeypatch.setattr(stage_workflows,'_delivery_archive',unexpected_archive)
    response = client.get(confirm,params=proof_query)
    assert ok(response)==expected and response.headers['cache-control']=='no-store'
    assert client.get(confirm,params={**proof_query,'receipt_sha256':'0'*64}).status_code==409
    outside = scope(client,'Separate project')
    assert client.get(confirm,params={**proof_query,'project_id':outside['project_id']}).status_code==404
    upstream = run['stages'][3]['stage_session_id']
    move_workflow_test_session(client,upstream,outside['project_id'],'move-confirmation-source')
    assert client.get(confirm,params=proof_query).status_code==409
    move_workflow_test_session(client,upstream,owner['project_id'],'restore-confirmation-source')
    assert ok(client.get(confirm,params=proof_query))==expected
    handoff = next(item for item in delivery['artifact']['items'] if item['path']=='handoff.zip')
    data_dir = client.app.state.stage_workflows.data_dir
    with stage_workspace.ledger(data_dir) as db:
        archived, = db.execute('SELECT content FROM blobs WHERE sha=?',(handoff['sha256'],)).fetchone()
        db.execute('UPDATE blobs SET content=? WHERE sha=?',(b'Corrupted archive fixture',handoff['sha256']))
    failure = client.get(confirm,params=proof_query)
    assert failure.status_code==409 and '获批文件无法校验' in failure.text
    with stage_workspace.ledger(data_dir) as db:
        db.execute('UPDATE blobs SET content=? WHERE sha=?',(archived,handoff['sha256']))
    assert ok(client.get(confirm,params=proof_query))==expected


def test_issued_delivery_requires_its_original_annotation_confirmation(client):
    from packages.dynamic_workflow.stage_contracts import CONTRACT_VERSION

    owner, run, _ = prepare_required_delivery(client,CONTRACT_VERSION)
    service = client.app.state.stage_workflows
    run = ok(action(client,owner,run,'complete-package','execute'))
    draft = run['stages'][-1]
    child = {**owner,'conversation_id':draft['stage_session_id']}
    run = ok(action(client,child,run,'annotate-delivery','annotate',
                    {'target':'summary','comment':'标明包中的原用户手册'}))
    ident = run['stages'][-1]['annotations'][0]['id']
    service.executor = lambda _: {'artifact':{**draft['artifact'],'summary':'包中包含已确认的用户手册'}}
    run = ok(action(client,child,run,'revise-delivery-note','execute',{'annotation_ids':[ident]}))
    note = run['stages'][-1]['annotations'][0]
    run = ok(action(client,child,run,'confirm-delivery-note','confirm_annotation',
                    {'id':ident,'resolution_sha256':note['resolution_sha256']}))
    run = ok(action(client,owner,run,'issue-delivery','approve'))
    assert run['status']=='completed'
    prefix = ROOT+'/runs/'+run['id']+'/stages/delivery/'
    delivery = run['stages'][-1]
    query = {**child,'approval_sha256':delivery['approval_sha256']}
    item = delivery['artifact']['items'][0]['id']
    original = client.get(prefix+'delivery-bundle',params=query)
    assert original.status_code==200,original.text
    assert ok(client.get(prefix+'delivery-receipt',params=query))['approvals']
    with service.store.connect() as db:
        row = db.execute('SELECT * FROM stage_workflow_operations WHERE operation_id=?',('confirm-delivery-note',)).fetchone()
        db.execute('UPDATE stage_workflow_operations SET completed=0 WHERE operation_id=?',('confirm-delivery-note',))

    for endpoint in ('delivery-bundle','delivery-receipt'):
        result = client.get(prefix+endpoint,params=query)
        assert result.status_code==409 and '批注确认' in result.text
    assert client.get(prefix+'delivery-file',params={**query,'item_id':item}).content==DELIVERY_BINARY.encode()
    current = ok(client.get(ROOT+'/runs/'+run['id'],params=owner))
    assert [entry['node_id'] for entry in current['approval_recheck']]==['delivery']
    with service.store.connect() as db:
        db.execute('UPDATE stage_workflow_operations SET completed=? WHERE operation_id=?',(row['completed'],row['operation_id']))
    restored = client.get(prefix+'delivery-bundle',params=query)
    assert restored.status_code==200 and restored.content==original.content


def test_failed_contrast_is_preserved_when_returned_to_development(client, monkeypatch):
    from copy import deepcopy
    from packages.dynamic_workflow import stage_suite, stage_workspace
    from packages.dynamic_workflow.stage_contracts import DESIGN_FILES_V7_CONTRACT_VERSION
    from test_engineering_stage_contracts import APPROVED, INPUT, scenario

    owner = scope(client)
    run = start(client,owner,definition='default',stored_version=DESIGN_FILES_V7_CONTRACT_VERSION)
    image = 'sha256:'+'1'*64
    action_plan = {'id':'status','method':'container_suite','argv':['./status'],'image_id':image,
                   'timeout_seconds':15,'expected_output':'ready\n',
                   'input_pair':{'normal_stdin':'OK\n','control_stdin':'BAD\n',
                                 'control_expected_output':'retry\n','control_exit_code':2}}
    monkeypatch.setattr(stage_suite,'_admin',lambda:('/usr/bin/docker',image))
    monkeypatch.setattr(stage_suite,'_image',lambda *_:None)
    monkeypatch.setattr(stage_suite,'_owned_cleanup',lambda *_:True)
    monkeypatch.setattr(stage_suite,'_cli',lambda *_,**_options:(0,b'ready\n',None,False))
    dispatch = []
    def model(ctx):
        kind = ctx['kind']
        artifact = deepcopy(APPROVED[kind])
        if kind=='requirements':
            artifact['items'][0]['surfaces'] = []
        elif kind=='cases':
            artifact['items'][0].update(actions=[action_plan],coverage=['runtime'],
                                        coverage_refs=[{'coverage':'runtime','action_id':'status'}])
        elif kind=='design':
            artifact['items'][0].update(directory='status.txt',implementation_files=['status.txt'],behavior_scenarios=[
                scenario('S-1','OR-1','status'),scenario('S-2','OR-2','status')])
        elif kind=='development':
            if rework := ctx.get('rework_request'):
                dispatch.extend(rework['observations'])
            previous = stage_workspace.file_list(ctx)
            file = stage_workspace.file_write(ctx,'status.txt','status route',previous[0]['sha256'] if previous else '')
            close = stage_workspace.complete_design_item(ctx,'DS-1',[file['id']])
            artifact['items'][0]['evidence_refs'] = [close['id']]
        elif kind=='testing':
            receipt = stage_suite.run_suite(ctx,'TC-1',['./status'],15)
            artifact['items'][0].update(status='failed',evidence_refs=[receipt['id']])
        return {'artifact':artifact,'verified_evidence':stage_workspace.operation_receipts(ctx)}
    client.app.state.stage_workflows.executor = model
    for kind in ('init','requirements','alternatives','cases','design','development'):
        run = ok(action(client,owner,run,'prepare-'+kind,'execute',
                        {'user_input':INPUT} if kind=='requirements' else {}))
        run = ok(action(client,owner,run,'accept-'+kind,'approve'))
    run = ok(action(client,owner,run,'try-constant','execute'))
    source = run['stages'][6]['stage_session_id']
    base = ROOT+'/runs/'+run['id']+'/stages/'
    def evidence(node, session, **query):
        return ok(client.get(base+node+'/rework-evidence',params={
            **owner,'conversation_id':session,**query}))
    before, = evidence('testing',source,revision=run['revision'])['records']
    contrast = before['control']
    assert before['exit_code']==0 and contrast['exit_code']==0 and contrast['expected_exit_code']==2
    assert contrast['output_matches'] is False and contrast['output_preview']=='ready\n'
    run = ok(action(client,owner,run,'rework-contrast','rework',
        {'target_node_id':'development','case_ids':['TC-1'],'reason':'按原对照输出来修复'}))
    after, = evidence('development',run['stages'][5]['stage_session_id'])['records']
    assert after==before
    ok(action(client,owner,run,'prepare-repair','execute'))
    assert dispatch[0]['id']==before['id'] and dispatch[0]['control']==contrast


def test_hardware_readback_is_current_in_testing_rework_and_delivery(client, tmp_path):
    import asyncio
    from copy import deepcopy
    from packages.domain.native_capabilities import NativeCapabilities
    from packages.dynamic_workflow import stage_connectors, stage_kernel, stage_workspace
    from packages.dynamic_workflow.stage_contracts import CONTRACT_VERSION
    from test_engineering_stage_contracts import APPROVED, scenario
    from test_stage_connector_calls import install_readback_meter, readback_action

    service = client.app.state.stage_workflows
    mode, _ = install_readback_meter(tmp_path, NativeCapabilities(service.store, service.data_dir))
    owner = scope(client, 'Device feedback workflow')
    run = start(client, owner, 'default')
    assert run['contract_version']==CONTRACT_VERSION
    action_plan = readback_action()
    runtime = {'id':'runtime','method':'manual_observation',
               'instruction':'启动状态采集程序并查看就绪画面','expected':'出现就绪画面'}
    path = 'controller.txt'

    def executor(ctx):
        kind = ctx['kind']
        artifact = deepcopy(APPROVED[kind])
        row = artifact['items'][0]
        if kind=='requirements':
            row.update(title='读取指定控制器',surfaces=['hardware'],acceptance=['设备回读 17.25'])
            artifact['items'][1].update(title='采集程序启动',acceptance=['出现就绪画面'])
        elif kind=='alternatives':
            artifact['items'][-1]['criterion_refs'] = [
                {'requirement_id':'OR-1','criterion':1,'approach':'向指定控制器读取设备数值'},
                {'requirement_id':'OR-2','criterion':1,'approach':'启动采集并等待就绪画面'},
            ]
        elif kind=='cases':
            instrument = dict(action_plan)
            if ctx['operation_id']=='claim-ack-as-device':
                instrument.pop('hardware_readback')
                instrument.update(pointer='/sent',expected_json='true')
            row.update(coverage=['hardware','runtime'],actions=[instrument,runtime],coverage_refs=[
                {'coverage':'hardware','action_id':'read-meter'}, {'coverage':'runtime','action_id':'runtime'}])
            row['acceptance_refs'] = [
                {'requirement_id':'OR-1','criterion':1,'action_id':'read-meter'},
                {'requirement_id':'OR-2','criterion':1,'action_id':'runtime'},
            ]
        elif kind=='design':
            row.update(directory=path,implementation_files=[path],behavior_scenarios=[
                scenario('S-1','OR-1','read-meter'),scenario('S-2','OR-2','runtime')])
        elif kind=='development':
            previous = next((f['sha256'] for f in stage_workspace.file_list(ctx) if f['path']==path),'')
            file = stage_workspace.file_write(ctx,path,'controlled '+ctx['operation_id'],previous)
            close = stage_workspace.complete_design_item(ctx,'DS-1',[file['id']])
            row['evidence_refs'] = [close['id']]
        elif kind=='testing':
            connector_context, _ = stage_kernel.prepare_stage_prompt(ctx)
            value = asyncio.run(stage_connectors.call_connector(connector_context,'meter','measure',action_plan['arguments'],
                 'TC-1',action_plan['pointer'],action_plan['expected_json']))
            row.update(status='passed',evidence_refs=[value['receipt']['id']])
        elif kind=='delivery':
            bundle = stage_workspace.package_files(ctx,'controller.zip',[path])
            row.update(path=bundle['path'],sha256=bundle['sha256'])
        return {'artifact':artifact,'verified_evidence':stage_workspace.operation_receipts(ctx)}

    service.executor = executor
    for kind in ('init','requirements','alternatives','cases','design','development'):
        if kind=='cases':
            run = ok(action(client,owner,run,'claim-ack-as-device','execute'))
            assert any('硬件联动专项尚缺已审设备编号' in issue for issue in run['stages'][3]['approval_issues'])
            assert action(client,owner,run,'reject-ack-plan','approve').status_code==409
        user_input = {'ur':'读取目标控制器的真实读数\n采集程序能够启动'} if kind=='requirements' else {}
        run = ok(action(client,owner,run,'execute-'+kind,'execute',{'user_input':user_input}))
        run = ok(action(client,owner,run,'app-'+kind,'approve'))

    def testing_stage(current):
        return current['stages'][6]

    api = ROOT+'/runs/'+run['id']+'/stages/'
    def linked_action(requirement_id):
        report = ok(client.get(api+'requirements/coverage',params={**owner,
            'conversation_id':run['stages'][1]['stage_session_id'],'selector':'or','row_id':requirement_id}))
        criterion, = report['requirements'][0]['criteria']
        bound, = criterion['actions']
        return criterion['text'],bound

    config = testing_stage(run)['config']['capabilities']
    run = ok(action(client,owner,run,'configure-meter','configure',{'capabilities':{**config,'mcp':['meter']}}))
    mode.write_text('cached')
    run = ok(action(client,owner,run,'cached-board','execute'))
    assert action(client,owner,run,'reject-old-sample','approve').status_code==409
    old_scope = {**owner,'conversation_id':testing_stage(run)['stage_session_id']}
    before = ok(client.get(api+'testing/execution-record',params={**old_scope,'operation_id':'cached-board'}))
    stale, = before['evidence']
    assert stale['readback_issue']=='outside_dispatch' and stale['hardware_readback']['observed_preview']=='17.25'
    _,bound = linked_action('OR-1')
    assert bound['id']=='read-meter' and bound['scenarios'][0]['scenario_id']=='S-1'
    assert bound['results'][0]['receipt_id']==stale['id'] and bound['results'][0]['proof']=='failed'
    run = ok(action(client,owner,run,'back-to-development','rework',{
        'reason':'设备连接器读到了缓存','target_node_id':'development','case_ids':['TC-1']}))
    dev_scope = {**owner,'conversation_id':run['stages'][5]['stage_session_id']}
    history = ok(client.get(api+'development/rework-evidence',params=dev_scope))['records']
    assert history[0]['hardware_readback']==stale['hardware_readback'] and history[0]['readback_issue']==stale['readback_issue']
    assert ok(client.get(api+'testing/execution-record',params={**old_scope,'operation_id':'cached-board'}))==before
    run = ok(action(client,owner,run,'fix-device-handler','execute'))
    run = ok(action(client,owner,run,'approve-updated-device-handler','approve'))
    mode.write_text('fresh')
    run = ok(action(client,owner,run,'fresh-board','execute'))
    assert testing_stage(run)['stage_session_id']!=old_scope['conversation_id']
    assert action(client,owner,run,'reject-missing-runtime','approve').status_code==409
    new_scope = {**owner,'conversation_id':testing_stage(run)['stage_session_id']}
    success, = ok(client.get(api+'testing/execution-record',params={**new_scope,'operation_id':'fresh-board'}))['evidence']
    assert success['status']=='passed' and 'readback_issue' not in success
    text,bound = linked_action('OR-1')
    assert text=='设备回读 17.25' and bound['binding']=='explicit'
    assert bound['results'][0]['receipt_id']==success['id'] and bound['results'][0]['proof']=='verified'
    _,bound = linked_action('OR-2')
    assert bound['id']=='runtime' and bound['scenarios'][0]['scenario_id']=='S-2'
    assert bound['results'][0]['proof']=='missing' and 'receipt_id' not in bound['results'][0]
    run = ok(action(client,new_scope,run,'observe-runtime','record_manual_check',{'case_id':'TC-1',
        'action_id':'runtime','status':'passed','environment':'受控夹具','observation':'出现就绪画面'}))
    run = ok(action(client,owner,run,'approve-current-sample','approve'))
    _,bound = linked_action('OR-2')
    assert bound['results'][0]['stage_session_id']==new_scope['conversation_id']
    assert bound['results'][0]['proof']=='verified' and bound['results'][0]['at']
    run = ok(action(client,owner,run,'prepare-package','execute'))
    run = ok(action(client,owner,run,'approve-package','approve'))
    delivery = run['stages'][7]
    receipt = ok(client.get(api+'delivery/delivery-receipt',params={**owner,
         'conversation_id':delivery['stage_session_id'],'approval_sha256':delivery['approval_sha256']}))
    readback, = [check for result in receipt['test_results'] for check in result['checks']
                 if 'hardware_readback' in check]
    assert readback['source']=='connector_response' and readback['receipt_id']==success['id']
    assert readback['hardware_readback']==success['hardware_readback']


def test_approved_design_requires_every_current_implementation_file(client):
    from copy import deepcopy
    from packages.dynamic_workflow import stage_workspace as files
    from packages.dynamic_workflow.stage_assertions import count_complete_design_items
    from packages.dynamic_workflow.stage_contracts import CONTRACT_VERSION
    from test_engineering_stage_contracts import APPROVED, add_log_acceptance, scenario

    owner = scope(client,'Coverage of required files')
    run = start(client,owner,'default')
    assert run['contract_version']==CONTRACT_VERSION
    main = 'src/controller/status.py'
    recovery = 'src/controller/recovery-after-repeated-interruptions.py'
    paths = [main,recovery,*[f'src/controller/module-{i:02}.py' for i in range(10)]]
    receipt_ids = []

    def executor(ctx):
        kind = ctx['kind']
        artifact = deepcopy(APPROVED[kind])
        item = artifact['items'][0]
        if kind=='requirements':
            item.update(surfaces=[],description='核对控制程序启动',acceptance=['启动后进入就绪状态'])
            artifact['items'][1].update(description='记录本次启动时间',acceptance=['日志包含本次启动时间'])
        elif kind=='alternatives':
            artifact['items'][-1]['criterion_refs'] = [
                {'requirement_id':'OR-1','criterion':1,'approach':'从控制器入口读取就绪信号'},
                {'requirement_id':'OR-2','criterion':1,'approach':'在启动路径追加本次时间'},
            ]
        elif kind=='cases':
            item.update(actions=[{'id':'startup','method':'manual_observation',
                                  'instruction':'启动并复位程序','expected':'进入就绪'}],
                        coverage=['runtime'],coverage_refs=[{'coverage':'runtime','action_id':'startup'}])
            add_log_acceptance(item,'startup')
        elif kind=='design':
            item.update(directory='src/controller',behavior_scenarios=[
                scenario('S-1','OR-1','startup'),scenario('S-2','OR-2','boot-log')])
            if ctx['operation_id']!='omit-files':
                item['implementation_files'] = paths
        elif kind=='development':
            if ctx['operation_id']=='submit-partial':
                for path in (main,'src/controller/README.md'):
                    receipt_ids.append(files.file_write(ctx,path,'partial','')['id'])
                with pytest.raises(ValueError,match=recovery):
                    files.complete_design_item(ctx,'DS-1',receipt_ids)
                # Independently test the approval gate using an injected partial
                # ledger record as if an older client had registered it.
                with files.ledger(ctx['_data_dir']) as db:
                    close=files._record(db,ctx,'design_item',design_id='DS-1',file_refs=receipt_ids)
            elif ctx['operation_id']=='record-before-edit':
                assert any(recovery in issue for issue in ctx['approval_feedback'])
                receipt_ids.pop()  # The unrelated README is outside the approved deliverables.
                recovery_index = len(receipt_ids)
                for path in paths[1:]:
                    receipt_ids.append(files.file_write(ctx,path,'implementation','')['id'])
                close = files.complete_design_item(ctx,'DS-1',receipt_ids)
                before = files.file_read(ctx,recovery)
                current = files.file_write(ctx,recovery,'updated behavior',before['sha256'])
                receipt_ids[recovery_index] = current['id']
            else:
                close = files.complete_design_item(ctx,'DS-1',receipt_ids)
            item['evidence_refs'] = [close['id']]
            records = files.operation_receipts(ctx)
            designs = ctx['approved_by_kind']['design']['items']
            assert count_complete_design_items(designs,[*ctx['prior_evidence'],*records],
                require_design_output=True) == (1 if ctx['operation_id']=='record-all' else 0)
        return {'artifact':artifact,'verified_evidence':files.operation_receipts(ctx)}

    client.app.state.stage_workflows.executor = executor
    for kind in ('init','requirements','alternatives','cases','design'):
        if kind=='design':
            run = ok(action(client,owner,run,'omit-files','execute'))
            assert any('必须列明' in issue for issue in run['stages'][4]['approval_issues'])
            assert action(client,owner,run,'reject-omitted-list','approve').status_code==409
        user_input = {'user_input':{'ur':'核对控制程序启动\n记录本次启动时间'}} if kind=='requirements' else {}
        run = ok(action(client,owner,run,'run-'+kind,'execute',user_input))
        run = ok(action(client,owner,run,'approve-'+kind,'approve'))
    run = ok(action(client,owner,run,'submit-partial','execute'))
    assert any(recovery in issue for issue in run['stages'][5]['approval_issues'])
    assert action(client,owner,run,'reject-partial','approve').status_code==409
    run = ok(action(client,owner,run,'record-before-edit','execute'))
    assert any('文件已变化' in issue for issue in run['stages'][5]['approval_issues'])
    assert action(client,owner,run,'reject-stale-version','approve').status_code==409
    run = ok(action(client,owner,run,'record-all','execute'))
    approved = ok(action(client,owner,run,'approve-current-files','approve'))
    assert approved['active_node_id']=='testing'


def test_coverage_overview_locates_unmapped_user_requirement_and_respects_source_scope(client):
    from copy import deepcopy
    from test_engineering_stage_contracts import APPROVED, INPUT

    owner = scope(client)
    other = scope(client, 'Other requirements project')
    define(client, owner, [{**node('R'), 'kind':'requirements'}, {**node('C',['R']), 'kind':'cases'},
                           {**node('R2'), 'kind':'requirements'}])
    run = start(client, owner)
    client.app.state.stage_workflows.executor = lambda _: {'artifact':deepcopy(APPROVED['requirements'])}
    run = ok(action(client, owner, run, 'partial-requirements', 'execute',
                    {'user_input':{'ur':INPUT['ur']+'\n断电后恢复上一状态'}}))
    url = ROOT+'/runs/'+run['id']+'/coverage-overview'
    report = ok(client.get(url, params=owner))
    assert report['phases']==['cases'] and report['pending_sources']==1
    raw, = [row for row in report['rows'] if row['selector']=='ur']
    assert raw['row_id']=='UR-003' and raw['title']=='断电后恢复上一状态' and raw['states']=={'requirements':'missing'}
    assert report['rows'][1]['states']=={'requirements':'review','cases':'missing'}
    session = raw['stage_session_id']
    assert ok(client.get(ROOT+'/runs/'+run['id']+'/stages/R/coverage',params={
        **owner,'conversation_id':session,'selector':'ur','row_id':raw['row_id']}))['requirements']==[]

    def move(project, op):
        header = client.app.state.conversation_threads.metadata_header(session)
        ok(client.post('/api/conversations/'+session+'/organization',json={
            'operation_id':op,'source':header['source'],'expected_revision':header['organization']['revision'],
            'action':'move','target_project_id':project}))
    move(other['project_id'], 'move-coverage-source')
    unavailable = ok(client.get(url, params=owner))
    assert unavailable['unavailable_sources']==1 and unavailable['pending_sources']==1 and not unavailable['rows']
    move(owner['project_id'], 'restore-coverage-source')
    assert ok(client.get(url, params=owner))==report


def test_coverage_projects_only_verifiable_approvals_and_preserves_the_original_links(client):
    from packages.dynamic_workflow.stage_contracts import CONTRACT_VERSION

    owner, run, execute = prepare_required_delivery(client,CONTRACT_VERSION)
    service = client.app.state.stage_workflows
    stages = {item['node_id']:item for item in run['stages']}
    root = ROOT+'/runs/'+run['id']

    def detail():
        return ok(client.get(root+'/stages/requirements/coverage',params={**owner,
            'conversation_id':stages['requirements']['stage_session_id'],'selector':'or','row_id':'OR-1'}))

    def summary():
        report = ok(client.get(root+'/coverage-overview',params=owner))
        return next(row['states'] for row in report['rows'] if row['row_id']=='OR-1')

    def remove_approval(node_id):
        with service.store.connect() as db:
            saved = db.execute('SELECT * FROM stage_workflow_approvals WHERE run_id=? AND node_id=?',
                               (run['id'],node_id)).fetchone()
            db.execute('DELETE FROM stage_workflow_approvals WHERE run_id=? AND node_id=?',(run['id'],node_id))
        return tuple(saved)

    def restore_approval(saved):
        with service.store.connect() as db:
            db.execute('INSERT INTO stage_workflow_approvals VALUES (?,?,?,?)',saved)

    before = detail()
    covered = summary()
    assert set(covered.values())=={'covered'},covered
    assert before['requirements'][0]['cases'][0]['results'][0]['status']=='passed'
    missing = remove_approval('requirements')
    assert set(summary().values())=={'unverified'}
    current = detail()['requirements'][0]
    assert not current['approved'] and current['review_required']
    assert all(links and all(link['status']=='review_required' or link.get('review_required') for link in links)
               for links in current['implementation'].values())
    case = current['cases'][0]
    assert not case['approved'] and case['review_required'] and case['results'][0]['status']=='unverified'
    assert current['criteria'][0]['actions'][0]['results'][0]['proof']=='stale'
    design = current['implementation']['design'][0]
    target = ok(client.get(root+'/stages/design/coverage-record',params={**owner,
        'conversation_id':design['stage_session_id'],'operation_id':design['operation_id'],'row_id':design['row_id']}))
    assert target['stage']['coverage_review_required'] and target['stage']['artifact']==stages['design']['artifact']
    restore_approval(missing)
    assert summary()==covered and detail()==before

    other = scope(client,'Outside the current workflow project')
    session = stages['alternatives']['stage_session_id']
    move_workflow_test_session(client,session,other['project_id'],'move-alternatives-out')
    hidden = summary()
    assert hidden['alternatives']=='unavailable' and hidden['design']=='unverified' and hidden['cases']=='covered'
    move_workflow_test_session(client,session,owner['project_id'],'restore-alternatives')
    assert summary()==covered

    entered, release = Event(), Event()
    def hold(context):
        entered.set()
        assert release.wait(30)
        return execute(context)

    service.executor = hold
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(action,client,owner,run,'complete-package','execute')
        try:
            assert entered.wait(15)
            paused = ok(client.get(root,params=owner))
            assert paused['stages'][-1]['status']=='running'
            temporarily_missing = remove_approval('requirements')
            try:
                assert set(summary().values())=={'unverified'}
                assert detail()['requirements'][0]['review_required']
            finally:
                restore_approval(temporarily_missing)
        finally:
            release.set()
        run = ok(future.result(timeout=30))
    assert run['stages'][-1]['status']=='review' and summary()==covered

    old_requirements = {**owner,'conversation_id':stages['requirements']['stage_session_id']}
    run = ok(action(client,old_requirements,run,'revise-original-requirements','revise',
                    {'text':'下一版补充导出格式'},node_id='requirements'))
    saved_version = detail()
    assert saved_version['historical'] and saved_version['requirements'][0]['approved']
    disappeared = remove_approval('alternatives')
    historical = detail()['requirements'][0]
    assert historical['approved'] and historical['cases'][0]['approved']
    assert historical['implementation']['alternatives'][0]['status']=='review_required'
    assert historical['implementation']['design'][0]['status']=='review_required'
    assert historical['implementation']['development'][0]['review_required']
    assert historical['cases'][0]['results'][0]['status']=='unverified'
    restore_approval(disappeared)
    assert detail()==saved_version


def test_coverage_rejects_unconfirmed_results_and_ambiguous_links():
    from packages.dynamic_workflow.stage_assertions import action_digest
    from packages.dynamic_workflow.stage_coverage import coverage_overview, requirement_coverage
    from packages.dynamic_workflow.stage_runs import digest

    check = {'id':'content','method':'text_equals','path':'src/report.txt','expected':'ok'}
    req = {'id':'OR-1','title':'导出','source_ur':['UR-001'],'acceptance':['导出结果内容正确']}
    case = {'id':'TC-1','title':'校验导出','requirement_ids':['OR-1'],'actions':[check]}
    result = {'id':'TEST-1','title':'已执行','case_id':'TC-1','status':'passed','evidence_refs':['check-1']}
    nodes = [
        {**node('R'),'kind':'requirements'},{**node('R2'),'kind':'requirements'},
        {**node('C',['R']),'kind':'cases'},{**node('T',['C']),'kind':'testing'},
    ]
    def stage(ident, row, dependencies, *, status='approved'):
        return {'node_id':ident,'stage_session_id':'session-'+ident,'operation_id':'op-'+ident,
                'status':status,'approval_sha256':'approved' if status=='approved' else None,
                'artifact':{'items':[row]},'verified_evidence':[],
                'log':[{'event':'started','operation_id':'op-'+ident,
                        'inputs':{item['node_id']:digest(item['artifact']) for item in dependencies}},
                       {'event':'finished','operation_id':'op-'+ident,'status':'review'}]}
    requirements = stage('R',req,[])
    requirements['source_urs'] = {'UR-001':'导出文件'}
    duplicate = stage('R2',req,[])
    plan = stage('C',case,[requirements,duplicate])
    test = stage('T',result,[plan],status='review')
    run = {'revision':1,'definition':{'nodes':nodes},'stages':[requirements,duplicate,plan,test]}
    def coverage(*, hidden=(), historical=False):
        return requirement_coverage(run,requirements,'ur','UR-001',historical=historical,
                                    digest=digest,evidence_issues=StageRuns._evidence_issues,
                                    visible=lambda session: session not in hidden)
    def summary_row():
        overview = coverage_overview(run,archives=[],digest=digest,
                                     evidence_issues=StageRuns._evidence_issues,visible=lambda _: True)
        return next(item for item in overview['rows'] if item['node_id']=='R')
    def first_summary():
        return summary_row()['states']
    def proof():
        return coverage()['requirements'][0]['criteria'][0]['actions'][0]['results'][0]
    assert coverage()['requirements'][0]['cases'][0]['results'][0]['status']=='unverified'
    assert proof()['proof']=='missing' and 'receipt_id' not in proof()
    assert coverage()['requirements'][0]['criteria'][0]['recovery_stages']==[
        {'phase':'testing','node_id':'T','stage_name':'审核 T','status':'review','stage_session_id':'session-T',
         'operation_id':'op-T','approval_sha256':None}]
    test['verified_evidence'].append({'id':'check-1','kind':'check','case_id':'TC-1','action_id':'content',
                                     'action_sha256':action_digest(check),'status':'passed','exit_code':0})
    assert coverage()['requirements'][0]['cases'][0]['results'][0]['status']=='passed'
    assert proof()['proof']=='verified'
    test['test_input_issues'] = {'TC-1':['TC-1 / content 被测文件已变化']}
    assert proof()['proof']=='stale'
    test.pop('test_input_issues')
    test['verified_evidence'].append({**test['verified_evidence'][0],'id':'new-failure','status':'failed','exit_code':1})
    assert proof()['proof']=='failed' and proof()['receipt_id']=='new-failure'
    assert summary_row()['criterion_gaps']==[{'index':1,'testing':'failed'}]
    test['verified_evidence'][-1].update(id='new-pass',status='passed',exit_code=0)
    assert proof()['proof']=='unconfirmed' and proof()['receipt_id']=='new-pass'
    test['verified_evidence'].pop()
    assert first_summary()['testing']=='review'
    test.update(status='approved',approval_sha256='approved')
    assert first_summary()['testing']=='covered'
    assert 'recovery_stages' not in coverage()['requirements'][0]['criteria'][0]

    req['acceptance'].append('重新打开后保留上次位置')
    case['acceptance_refs'] = [{'criterion':1,'action_id':'content','requirement_id':'OR-1'}]
    plan['log'][0]['inputs']['R'] = digest(requirements['artifact'])
    test['log'][0]['inputs']['C'] = digest(plan['artifact'])
    assert not coverage()['requirements'][0]['criteria'][1]['actions']
    offered = coverage()
    assert offered['revision']==1
    assert offered['requirements'][0]['criteria'][1]['recovery_stages']==[
        {'phase':'cases','node_id':'C','stage_name':'审核 C','status':'approved','stage_session_id':'session-C',
         'operation_id':'op-C','approval_sha256':'approved'}]
    assert 'revision' not in coverage(hidden=('session-C',))
    assert 'revision' not in coverage(historical=True)
    partial = summary_row()
    assert partial['states']['cases']=='missing' and partial['states']['testing']=='missing', partial
    assert partial['criterion_gaps']==[{'index':2,'cases':'missing','testing':'missing'}]

    second = {**check,'id':'reopen','path':'src/reopened.txt'}
    case['actions'].append(second)
    case['acceptance_refs'].append({'criterion':2,'action_id':'reopen','requirement_id':'OR-1'})
    test['log'][0]['inputs']['C'] = digest(plan['artifact'])
    planned = summary_row()
    assert planned['states']['cases']=='covered'
    assert planned['criterion_gaps']==[{'index':2,'testing':'missing'}]
    assert [target['node_id'] for target in coverage()['requirements'][0]['criteria'][1]['recovery_stages']]==['T']
    assert 'revision' not in coverage(hidden=('session-T',))
    test['verified_evidence'].append({'id':'check-2','kind':'check','case_id':'TC-1','action_id':'reopen',
                                     'action_sha256':action_digest(second),'status':'passed','exit_code':0})
    result['evidence_refs'].append('check-2')
    assert not summary_row().get('criterion_gaps')
    assert first_summary()['testing']=='covered'
    assert 'revision' not in coverage()

    result['evidence_refs'].pop()
    test['verified_evidence'].pop()
    case['actions'].pop()
    req['acceptance'].pop()
    case.pop('acceptance_refs')
    plan['log'][0]['inputs']['R'] = digest(requirements['artifact'])
    test['log'][0]['inputs']['C'] = digest(plan['artifact'])
    assert not summary_row().get('criterion_gaps')
    nodes.append({**node('T2',['C']),'kind':'testing'})
    run['stages'].append({'node_id':'T2','stage_session_id':None,'status':'pending','log':[]})
    assert first_summary()['testing']=='missing'
    test['log'][0]['inputs']['C']='stale-fingerprint'
    assert coverage()['requirements'][0]['cases'][0]['results']==[]
    nodes[2]['inputs'].append('R2')
    ambiguous = coverage()
    assert ambiguous['ambiguous'] and ambiguous['requirements'][0]['cases']==[]
    assert 'revision' not in ambiguous
    assert first_summary()['trace']=='unverified'


def test_implementation_trace_requires_matching_leaf_scope_and_registered_output():
    from copy import deepcopy
    from packages.dynamic_workflow.stage_coverage import requirement_coverage
    from packages.dynamic_workflow.stage_runs import digest

    nodes = [{**node(ident,[s for s in inputs]),'kind':kind} for ident,kind,inputs in [
        ('R','requirements',()),('A','alternatives',('R',)),
        ('D','design',('R','A')),('I','development',('D',)),
        ('extra','development',()),
    ]]
    def stage(ident, rows, parents=(), *, session=None):
        session = session or ident
        return {'node_id':ident,'status':'approved','stage_session_id':session,'approval_sha256':session+'-approved',
                'operation_id':'op-'+session,'artifact':{'items':rows},'verified_evidence':[],
                'log':[{'event':'started','operation_id':'op-'+session,
                        'inputs':{item['node_id']:digest(item['artifact']) for item in parents},
                        'input_versions':{item['node_id']:{k:item[k] for k in ('stage_session_id','approval_sha256')}
                                          for item in parents}},
                       {'event':'finished','operation_id':'op-'+session,'status':'review'}]}
    reqs = stage('R',[{'id':'OR-1','title':'导出'},{'id':'OR-2','title':'导入'}])
    choices = stage('A',[{'id':'A-1','title':'导出方案','level':3,'requirement_ids':['OR-1']},
                         {'id':'A-2','title':'导入方案','level':3,'requirement_ids':['OR-2']}],[reqs])
    design = {'id':'DS-1','title':'输出文件','directory':'src/out','requirement_ids':['OR-1'],'decision_ids':['A-2']}
    planned = stage('D',[design],[reqs,choices])
    report = {'id':'DEV-1','title':'登记输出','design_ids':['DS-1'],'status':'done','evidence_refs':['close']}
    development = stage('I',[report],[planned])
    run = {'definition':{'nodes':nodes},'stages':[reqs,choices,planned,development]}

    def trace(hidden=()):
        result = requirement_coverage(run,reqs,'or','OR-1',historical=False,digest=digest,
                  evidence_issues=StageRuns._evidence_issues,visible=lambda key:key not in hidden)
        return result['requirements'][0]['implementation']

    swapped = trace()
    assert [entry['row_id'] for entry in swapped['alternatives']]==['A-1']
    assert swapped['design']==swapped['development']==[]
    design['decision_ids']=['A-1']
    development['log'][0]['inputs']['D']=digest(planned['artifact'])
    development['verified_evidence']=[
        {'id':'f','kind':'file','path':'README.md','sha256':'first'},
        {'id':'close','kind':'design_item','design_id':'DS-1','file_refs':['f']}]
    assert trace()['development'][0]['status']=='unverified'
    development['verified_evidence'][0]['path']='src/out/app.py'
    accepted = trace()
    assert accepted['development'][0]['status']=='registered'
    assert accepted['development'][0]['basis_ids']==['DS-1']
    assert trace(hidden=['A'])=={'alternatives':[],'design':[],'development':[]}

    replacement = deepcopy(planned)
    replacement.update(stage_session_id='new-design',approval_sha256='new-approved')
    run['stages'][2] = replacement
    stale = trace()
    assert stale['design'][0]['stage_session_id']=='new-design'
    assert stale['development']==[]


def test_history_distinguishes_equal_output_using_pins_and_legacy_intervals():
    from copy import deepcopy
    from packages.dynamic_workflow.stage_coverage import requirement_coverage
    from packages.dynamic_workflow.stage_runs import digest

    old = {'node_id':'R','stage_session_id':'r1','approval_sha256':'r1-approved','status':'approved',
           'operation_id':'old-r','artifact':{'items':[{'id':'OR-1','title':'原需求','source_ur':['UR-001']}]},
           'log':[{'event':'approve','at':'2026-11-26T01:00:00+00:00'}]}
    current = {**deepcopy(old),'stage_session_id':'r2','approval_sha256':'r2-approved','operation_id':'new-r'}
    current['log'] += [{'event':'revised','previous_session_id':'r1','at':'2026-11-26T02:00:00+00:00'},
                       {'event':'approve','at':'2026-11-26T02:10:00+00:00'}]
    def plan(session, instant):
        return {'node_id':'C','stage_session_id':session,'status':'approved','operation_id':'op-'+session,
                'approval_sha256':session+'-approved',
                'artifact':{'items':[{'id':'TC-1','title':'重名的用例','requirement_ids':['OR-1']}]},
                'log':[{'event':'started','operation_id':'op-'+session,'at':instant,'inputs':{'R':digest(old['artifact'])}},
                       {'event':'finished','operation_id':'op-'+session,'status':'review'}]}
    prior_case = plan('c1','2026-11-26T01:10:00+00:00')
    current_case = plan('c2','2026-11-26T02:20:00+00:00')
    run = {'definition':{'nodes':[{**node('R'),'kind':'requirements'},{**node('C',['R']),'kind':'cases'}]},
           'stages':[current,current_case]}
    def coverage():
        return requirement_coverage(run,old,'or','OR-1',archives=[old,prior_case],historical=True,
                                    digest=digest,evidence_issues=StageRuns._evidence_issues)
    assert [c['stage_session_id'] for c in coverage()['requirements'][0]['cases']]==['c1']
    del prior_case['log'][0]['at']
    assert coverage()['version_uncertain'] and coverage()['requirements'][0]['cases']==[]
    pin = {'stage_session_id':'r1','approval_sha256':'r1-approved'}
    prior_case['log'][0]['input_versions']={'R':pin}
    assert [c['stage_session_id'] for c in coverage()['requirements'][0]['cases']]==['c1']
    pin['approval_sha256']='unrelated-approval'
    assert coverage()['version_uncertain'] and not coverage()['requirements'][0]['cases']


def test_stage_dialogue_recovers_multi_turn_context_and_uses_page_annotation(client):
    owner = scope(client)
    define(client,owner,[node('A'),node('B',['A'])])
    run = start(client,owner)
    stage = run['stages'][0]['stage_session_id']
    child = {**owner,'conversation_id':stage}
    runtime = client.app.state.stage_workflows
    runtime.executor = lambda _: {'artifact':sample('current')}
    run = ok(action(client,owner,run,'build-contract','execute'))
    annotated = {'target':'R1','comment':'说明通过标准','anchor':{'kind':'text','quote':'范围','field':'title'}}
    original = run
    run = ok(action(client,owner,original,'comment-source','annotate',annotated))
    annotation = run['stages'][0]['annotations'][0]
    assert annotation['created_operation_id']=='comment-source'
    other = ok(action(client,owner,run,'other-comment-source','annotate',{'target':'R1','comment':'其他问题'}))
    replayed = ok(action(client,owner,original,'comment-source','annotate',annotated))
    assert replayed['stages'][0]['annotations']==other['stages'][0]['annotations']
    assert replayed['stages'][0]['annotations'][1]['created_operation_id']=='other-comment-source'
    contexts = []
    def dialogue(context):
        contexts.append(context)
        return '来自本阶段的说明。'
    runtime.dialogue_executor = dialogue
    path = ROOT+'/runs/'+run['id']+'/dialogue'
    def ask(op, text, artifact=annotation['id'], target=child, node_id='A'):
        return client.post(path,json={**target,'node_id':node_id,'operation_id':op,'question':text,'annotation_id':artifact})
    first = ok(ask('readiness','这条为什么要审核？'))
    assert first['stages'][0]['dialogue'][0]['answer']=='来自本阶段的说明。'
    assert first['stages'][0]['artifact']==run['stages'][0]['artifact']
    assert first['stages'][0]['status']=='review'
    assert contexts[0]['annotation']==annotation and contexts[0]['history']==[]
    assert 'screenshot' not in contexts[0]
    assert ok(ask('readiness','这条为什么要审核？'))==first
    assert ask('fake','缺少授权',target=owner).status_code==404
    assert ask('unknown','找不到批注',artifact='ann_'+'0'*32).status_code==404
    second = ok(ask('followup','具体要读什么？'))
    assert contexts[1]['history']==[{'question':'这条为什么要审核？','answer':'来自本阶段的说明。'}]
    assert contexts[1]['annotation']==annotation
    again = ok(client.get(ROOT,params=child))['runs'][0]
    assert again['stages'][0]['dialogue']==second['stages'][0]['dialogue']
    assert again['stages'][1].get('dialogue') is None
    items = ok(client.get('/api/conversations',params={'scope':'project','project_id':owner['project_id']}))['items']
    directory_entry = next(item for item in items if item['id']==stage)
    assert directory_entry['title']=='审核 A' and directory_entry['project_id']==owner['project_id']


@pytest.mark.parametrize('change', [
    'same-context','draft','same-draft-content','failed-retry','withdrawn','lost-ancestor','same-content-approval',
    'archived','archived-lost-ancestor','moved-stage','own-approval-missing','annotation-changed','result-proof-lost',
])
def test_late_stage_dialogue_is_bound_to_the_original_context(client, change):
    from json import loads
    from packages.domain.tasks import canonical, digest

    owner = scope(client)
    define(client,owner,[node('A'),node('B',['A']),node('C',['B'])])
    run = start(client,owner)
    service = client.app.state.stage_workflows
    service.executor = lambda context: {'artifact':sample(context['node_id'])}
    for node_id in ('A','B'):
        run = ok(action(client,owner,run,'make-'+node_id,'execute'))
        run = ok(action(client,owner,run,'approve-'+node_id,'approve'))
    run = ok(action(client,owner,run,'make-C','execute'))
    child = {**owner,'conversation_id':run['stages'][-1]['stage_session_id']}
    archived = change.startswith('archived')
    follow_up = 'quoted' if change=='withdrawn' else None
    if archived or change=='own-approval-missing':
        run = ok(action(client,owner,run,'approve-C','approve'))
    if follow_up:
        run = ok(action(client,child,run,follow_up,'supplement',{'text':'保留原参数'}))
    annotation_id = None
    if change=='annotation-changed':
        run = ok(action(client,child,run,'comment-C','annotate',{'target':'R1','comment':'原批注'}))
        annotation_id = run['stages'][-1]['annotations'][0]['id']
    path = ROOT+'/runs/'+run['id']
    entered, release = Event(), Event()
    contexts = []

    def ask(operation, reference=None):
        return client.post(path+'/dialogue',json={**child,'node_id':'C','operation_id':operation,
            'question':'原先的审批结论是什么？',
            **({'follow_up_id':reference} if reference else {}),
            **({'annotation_id':annotation_id} if annotation_id else {})})

    def reply(context):
        contexts.append(context)
        if len(contexts)==2:
            entered.set()
            assert release.wait(20)
        return '原稿上的答复'

    service.dialogue_executor = reply
    warmed = ok(ask('earlier',follow_up))
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(ask,'late',follow_up)
        try:
            assert entered.wait(15)
            current = ok(client.get(path,params=owner))
            if change=='same-context':
                replay = ok(ask('late'))
                assert replay['stages'][-1]['dialogue'][-1]['status']=='pending' and len(contexts)==2
                ok(action(client,child,current,'unrelated-request','supplement',{'text':'另外检查导出目录'}))
            elif change=='draft':
                service.executor = lambda _: {'artifact':sample('新版本')}
                ok(action(client,owner,current,'replace-draft','execute'))
            elif change=='same-draft-content':
                replaced = ok(action(client,owner,current,'replace-identical-draft','execute'))
                assert replaced['stages'][-1]['artifact']==current['stages'][-1]['artifact']
            elif change=='failed-retry':
                def fail(_):
                    raise ValueError('测试：重试失败')
                service.executor = fail
                failed = ok(action(client,owner,current,'fail-preserving-draft','execute'))
                assert failed['stages'][-1]['status']=='failed' and failed['stages'][-1]['artifact']==current['stages'][-1]['artifact']
            elif change=='withdrawn':
                ok(action(client,child,current,'withdraw-ref','withdraw_supplement',{'id':follow_up}))
            elif archived:
                earlier = {**owner,'conversation_id':run['stages'][0]['stage_session_id']}
                ok(action(client,earlier,current,'open-revision','revise',{'text':'新版本'},node_id='A'))
            elif change=='moved-stage':
                outside = scope(client,'Other project')
                move_workflow_test_session(client,child['conversation_id'],outside['project_id'],'move-original-turn')
            elif change=='own-approval-missing':
                with service.store.connect() as db:
                    db.execute("DELETE FROM stage_workflow_approvals WHERE run_id=? AND node_id='C'",(run['id'],))
            elif change=='result-proof-lost':
                with service.store.connect() as db:
                    db.execute("DELETE FROM stage_workflow_attempts WHERE operation_id='make-C'")
            elif change=='annotation-changed':
                with service.store.connect() as db:
                    saved = service._run(db,owner['project_id'],owner['conversation_id'],run['id'])
                    saved['stages'][-1]['annotations'][0]['status'] = 'applied'
                    service._save(db,saved)
            if change in ('lost-ancestor','archived-lost-ancestor','same-content-approval'):
                with service.store.connect() as db:
                    if change=='same-content-approval':
                        old = db.execute("SELECT body FROM stage_workflow_approvals WHERE run_id=? AND node_id='B'",
                                         (run['id'],)).fetchone()
                        replacement = {**loads(old['body']),'replacement':True}
                        saved = service._run(db,owner['project_id'],owner['conversation_id'],run['id'])
                        checksum = digest(replacement)
                        db.execute('INSERT INTO stage_workflow_approvals VALUES (?,?,?,?)',
                                   (run['id'],'B',canonical(replacement),checksum))
                        saved['stages'][1]['approval_sha256'] = checksum
                        service._save(db,saved)
                    else:
                        db.execute("DELETE FROM stage_workflow_approvals WHERE run_id=? AND node_id='A'",(run['id'],))
        finally:
            release.set()
        finished = ok(future.result(timeout=20))
    if archived:
        assert not finished['stages'][-1].get('dialogue')
        original = ok(client.get(ROOT,params=child))['historical_stage']
    else:
        original = finished['stages'][-1]
    earlier, late = original['dialogue']
    assert {key:value for key,value in earlier.items() if key!='earlier_context'}==warmed['stages'][-1]['dialogue'][0]
    assert earlier.get('earlier_context',False)==(change in ('draft','same-draft-content'))
    assert len(contexts[1]['history'])==1
    if change in ('same-context','archived','failed-retry'):
        assert late['status']=='answered' and late['answer']=='原稿上的答复'
    else:
        assert late['status']=='failed' and 'answer' not in late
        assert '重新提问' in late['error']
    if change in ('draft','same-draft-content','withdrawn','same-context','failed-retry','annotation-changed'):
        assert ok(ask('late',follow_up))==finished and len(contexts)==2
        ok(ask('new-question'))
        assert len(contexts[-1]['history'])==(2 if change in ('same-context','failed-retry') else 0)
    elif change in ('lost-ancestor','same-content-approval','own-approval-missing','result-proof-lost'):
        assert ask('cannot-mix-bases').status_code==409 and len(contexts)==2


def test_dialogue_keeps_legacy_answers_visible_but_excludes_unpinned_context(client):
    owner = scope(client)
    define(client,owner,[node('A')])
    run = start(client,owner)
    service = client.app.state.stage_workflows
    service.executor = lambda _: {'artifact':sample('重复的正文')}
    contexts = []
    service.dialogue_executor = lambda context: contexts.append(context) or '原始答复'
    run = ok(action(client,owner,run,'original-result','execute'))
    child = {**owner,'conversation_id':run['stages'][0]['stage_session_id']}
    path = ROOT+'/runs/'+run['id']

    def ask(op):
        return ok(client.post(path+'/dialogue',json={**child,'node_id':'A','operation_id':op,'question':'当前如何处理？'}))

    old_answer = ask('old-reply')['stages'][0]['dialogue'][0]
    with service.store.connect() as db:
        saved = service._run(db,owner['project_id'],owner['conversation_id'],run['id'])
        old_turn = saved['stages'][0]['dialogue'][0]
        assert old_turn.pop('artifact_basis') == old_answer['artifact_basis']
        service._save(db,saved)
    projected, current = ask('current-reply')['stages'][0]['dialogue']
    assert projected['answer']==old_answer['answer'] and projected['unverified_context'] is True
    assert not projected.get('earlier_context') and not current.get('unverified_context')
    assert contexts[-1]['history']==[]
    ask('current-followup')
    assert contexts[-1]['history']==[{'question':current['question'],'answer':current['answer']}]
    with service.store.connect() as db:
        saved = service._run(db,owner['project_id'],owner['conversation_id'],run['id'])
        old_turn = saved['stages'][0]['dialogue'][0]
        assert 'artifact_basis' not in old_turn and 'unverified_context' not in old_turn


def test_dialogue_references_exact_follow_up_without_executing_it(client):
    owner = scope(client)
    define(client,owner,[node('A'),node('B',['A'])])
    run = start(client,owner)
    child = {**owner,'conversation_id':run['stages'][0]['stage_session_id']}
    run = ok(action(client,child,run,'source-a','supplement',{'text':'保留审核日期'}))
    run = ok(action(client,child,run,'source-b','supplement',{'text':'保留旧名称'}))
    path = ROOT+'/runs/'+run['id']+'/dialogue'
    contexts = []
    runtime = client.app.state.stage_workflows
    runtime.dialogue_executor = lambda context: contexts.append(context) or '阶段说明'

    def ask(op, source='source-a', target=child, node_id='A', **reference):
        return client.post(path,json={**target,'node_id':node_id,'operation_id':op,
                           'question':'这条会怎样处理？','follow_up_id':source,**reference})

    assert ask('invalid-both',annotation_id='ann_'+'a'*32).status_code==422
    assert ask('unknown-source','unknown').status_code==404
    queued = ok(ask('ask-queued'))
    assert queued['stages'][0]['status']=='ready' and not queued['stages'][0]['artifact']
    assert contexts[-1]['follow_up']['text']=='保留审核日期'
    assert contexts[-1]['follow_up']['status']=='queued'
    assert queued['stages'][0]['dialogue'][0]['follow_up_status']=='queued'
    assert ok(ask('ask-queued'))==queued and len(contexts)==1
    assert ask('ask-queued','source-b').status_code==409

    entered, release = Event(), Event()
    def execute(context):
        assert context['user_input']['stage_follow_ups']==['保留审核日期']
        entered.set()
        assert release.wait(20)
        return {'artifact':sample('阶段已生成更新稿')}
    runtime.executor = execute
    withdrawn = ok(action(client,owner,queued,'withdraw-source','withdraw_supplement',{'id':'source-b'}))
    ok(ask('ask-withdrawn','source-b'))
    assert contexts[-1]['follow_up']['status']=='withdrawn'
    ready = ok(client.get(ROOT+'/runs/'+run['id'],params=child))
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(action,client,owner,ready,'apply-source','execute')
        try:
            assert entered.wait(15)
            ok(ask('ask-running'))
            assert contexts[-1]['follow_up']['status']=='running'
        finally:
            release.set()
        review = ok(future.result(timeout=15))
    processed = ok(ask('ask-processed'))
    assert contexts[-1]['follow_up']['status']=='processed'
    assert contexts[-1]['follow_up']['execution_summary']=='阶段已生成更新稿'
    assert processed['stages'][0]['artifact']==review['stages'][0]['artifact']
    assert [turn['follow_up_status'] for turn in processed['stages'][0]['dialogue']]==['queued','withdrawn','running','processed']
    approved = ok(action(client,owner,processed,'approve-a','approve'))
    other_node = {**owner,'conversation_id':approved['stages'][1]['stage_session_id']}
    assert ask('other-stage',target=other_node,node_id='B').status_code==404
    reloaded = ok(client.get(ROOT,params=child))['runs'][0]
    assert reloaded['stages'][0]['dialogue'][-1]['follow_up_id']=='source-a'
