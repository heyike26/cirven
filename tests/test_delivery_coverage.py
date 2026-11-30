"""Deliveries use test evidence from the exact case and requirement approvals."""
from copy import deepcopy
from io import BytesIO
import os
from zipfile import ZipFile

import pytest

from test_engineering_stage_contracts import APPROVED, envelope
from test_stage_workflow_runs import ROOT, action, define, node, ok, scope, start


BASELINE = os.getenv('CIRVEN_QA510_BASELINE') == '1'
CLAIMS = {'main': '启动后保留操作记录', 'device': '重启后恢复设备设定'}


def setup_release(client, topology):
    def stage(ident, kind, name, inputs=()):
        return {**node(ident,list(inputs)), 'name':name, 'kind':kind}

    nodes = [
        stage('main','requirements','主机需求'),
        stage('device','requirements','设备需求'),
        stage('main-cases','cases','主机用例',['main']),
        stage('main-test','testing','主机测试',['main-cases']),
    ]
    delivered = ['main-test']
    if topology in ('untested-requirements', 'unattached-tests'):
        delivered += ['device']
    if topology in ('untested-cases','unattached-tests','both-tested'):
        nodes += [stage('device-cases','cases','设备用例',['device'])]
    if topology == 'untested-cases':
        delivered += ['device-cases']
    if topology in ('unattached-tests','both-tested'):
        nodes += [stage('device-test','testing','设备测试',['device-cases'])]
    if topology == 'both-tested':
        delivered += ['device-test']
    nodes += [stage('release','delivery','交付',delivered)]
    owner = scope(client,'交付需求按原测试审批核对')
    define(client,owner,nodes)
    run = start(client,owner)
    service = client.app.state.stage_workflows
    calls = []

    def execute(ctx):
        from packages.dynamic_workflow import stage_workspace as files

        key, kind = ctx['node_id'],ctx['kind']
        calls.append(key)
        row = deepcopy(APPROVED[kind]['items'][0])
        if kind == 'requirements':
            claim = CLAIMS[key]
            row.update(category='functional',title=claim,description=claim,acceptance=[claim],surfaces=[])
        elif kind == 'cases':
            claim = CLAIMS[key.removesuffix('-cases')]
            row.update(requirement_ids=['OR-1'],coverage=['runtime'],
                       coverage_refs=[{'coverage':'runtime','action_id':'observe'}],
                       actions=[{'id':'observe','method':'manual_observation',
                                 'instruction':f'实际运行并观察：{claim}','expected':claim}])
        else:
            record = files.file_write(ctx,'handoff.txt','经核准的提交文件','')
            row.update(path=record['path'],sha256=record['sha256'])
            return {'artifact':envelope(row),'verified_evidence':files.operation_receipts(ctx)}
        return {'artifact':envelope(row)}

    service.executor = execute
    for position in range(len(nodes)-1):
        step = nodes[position]
        key,kind = step['id'],step['kind']
        if kind == 'testing':
            user = {**owner,'conversation_id':run['stages'][position]['stage_session_id']}
            run = ok(action(client,user,run,key+'-observation','record_manual_check',{
                'case_id':'TC-1','action_id':'observe','status':'passed','environment':'受控夹具',
                'observation':CLAIMS[key.removesuffix('-test')],
            }))
        else:
            payload = {'user_input':{'ur':CLAIMS[key]}} if kind=='requirements' else None
            run = ok(action(client,owner,run,key+'-execute','execute',payload))
        run = ok(action(client,owner,run,key+'-approve','approve'))
    return owner,run,service,calls


def release_outputs(client,owner,run):
    release = run['stages'][-1]
    query = {**owner,'conversation_id':release['stage_session_id'],'approval_sha256':release['approval_sha256']}
    prefix = ROOT+'/runs/'+run['id']+'/stages/release/'
    return [client.get(prefix+endpoint,params=query)
            for endpoint in ('delivery-receipt','delivery-bundle','delivery-bundle-reference')]


@pytest.mark.parametrize('topology,missing',[
    ('untested-requirements',('设备需求','OR-1')),
    ('untested-cases',('设备用例','TC-1')),
    ('unattached-tests',('设备需求','OR-1')),
])
def test_release_cannot_borrow_evidence_from_another_branch(client,topology,missing):
    owner,run,_,calls = setup_release(client,topology)
    before = list(calls)
    response = action(client,owner,run,'make-release','execute')
    if BASELINE:
        reviewed = ok(response)
        accepted = ok(action(client,owner,reviewed,'approve-release','approve'))
        assert accepted['status']=='completed' and calls==before+['release']
        receipt,package,reference = release_outputs(client,owner,accepted)
        assert (receipt.status_code,package.status_code,reference.status_code)==(200,200,200)
        approvals = {entry['node_id'] for entry in receipt.json()['approvals']}
        assert 'device' in approvals and 'device-test' not in approvals
        print(f'old={topology} approval=200 receipt=200 bundle=200 reference=200 has_device_test=false')
        return
    assert response.status_code==409 and all(text in response.text for text in missing),response.text
    assert calls==before
    assert client.get(ROOT+'/transition-receipts/make-release',params=owner).status_code==404
    view = ok(client.get(ROOT+'/runs/'+run['id'],params=owner))
    assert view['revision']==run['revision']
    assert all(text in view['stages'][-1]['input_scope_issue']['message'] for text in missing)


@pytest.mark.parametrize('topology', ['out-of-scope','both-tested'])
def test_release_of_complete_coverage_remains_exportable(client,topology):
    owner,run,_,_ = setup_release(client,topology)
    run = ok(action(client,owner,run,'make-release','execute'))
    run = ok(action(client,owner,run,'approve-release','approve'))
    assert run['status']=='completed'
    receipt, package, reference = release_outputs(client,owner,run)
    assert (receipt.status_code,package.status_code,reference.status_code)==(200,200,200)
    records = receipt.json()['approvals']
    covered = {row['node_id'] for row in records}
    expected = {'main','main-cases','main-test','release'}
    if topology=='both-tested':
        expected |= {'device','device-cases','device-test'}
    assert covered==expected
    tests = receipt.json()['test_results']
    assert len(tests)==(2 if topology=='both-tested' else 1)
    with ZipFile(BytesIO(package.content)) as archive:
        assert archive.read('files/handoff.txt').decode()=='经核准的提交文件'


def test_previously_approved_incomplete_release_marks_only_delivery_for_review(client,monkeypatch):
    from packages.dynamic_workflow import stage_delivery

    owner,run,_,_ = setup_release(client,'unattached-tests')
    with monkeypatch.context() as old:
        old.setattr(stage_delivery,'require_delivery_test_coverage',lambda *_:None)
        run = ok(action(client,owner,run,'old-release','execute'))
        run = ok(action(client,owner,run,'old-release-approved','approve'))
    assert run['status']=='completed'
    assert [response.status_code for response in release_outputs(client,owner,run)]==[409,409,409]
    view = ok(client.get(ROOT+'/runs/'+run['id'],params=owner))
    assert view['status']=='needs_recheck' and view['revision']==run['revision']
    assert [(item['node_id'],item['reason']) for item in view['approval_recheck']]==[('release','unverified')]
    prior = ok(client.get(ROOT+'/transition-receipts/old-release-approved',params=owner))
    assert not prior['target_current']
    reopened = ok(action(client,owner,view,'recheck-missed-device','revise',{
        'recheck_stale':True,'recheck_sha256':view['approval_recheck_sha256'],
    },node_id='release',conversation_id=view['stages'][-1]['stage_session_id']))
    assert reopened['active_node_id']=='release'
    assert [item['approval_sha256'] for item in reopened['stages'][:-1]]==[
        item['approval_sha256'] for item in run['stages'][:-1]]
    assert '设备需求' in reopened['stages'][-1]['input_scope_issue']['message']


def test_each_criterion_must_be_bound_to_an_executed_case_in_its_own_scope():
    from packages.domain.store import Conflict
    from packages.dynamic_workflow.stage_contracts import CONTRACT_VERSION
    from packages.dynamic_workflow.stage_delivery import require_delivery_test_coverage

    def record(ident,kind,items,parents=()):
        source = {'node_id':ident,'approval_sha256':ident,'stage_session_id':ident+'-session'}
        return source,{'artifact':envelope(*items)},kind,[parent[0] for parent in parents],'pinned'

    req = record('req','requirements',[{'id':'OR-1','acceptance':['状态','历史记录']}])
    case = record('case','cases',[{'id':'TC-1','requirement_ids':['OR-1'],
        'actions':[{'id':'view-state'},{'id':'view-history'}],
        'acceptance_refs':[{'requirement_id':'OR-1','criterion':1,'action_id':'view-state'}]}],[req])
    tested = record('test','testing',[{'id':'TEST-1','case_id':'TC-1','status':'passed'}],[case])
    run = {'contract_version':CONTRACT_VERSION}
    nodes = {'req':{'name':'面板需求'},'case':{'name':'面板用例'}}
    with pytest.raises(Conflict,match='OR-1 第 2 条'):
        require_delivery_test_coverage(run,[req,case,tested],nodes)
    case[1]['artifact']['items'][0]['acceptance_refs'].append({
        'requirement_id':'OR-1','criterion':2,'action_id':'view-history',
    })
    require_delivery_test_coverage(run,[req,case,tested],nodes)
