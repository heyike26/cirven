"""Transactional state and review boundaries for project-owned engineering workflows."""
from collections import Counter, defaultdict
from copy import deepcopy
from functools import cache
import hashlib
import json
import math
import os
import re
import sqlite3
import time
import uuid

import psutil

from packages.domain.conversation_threads import ConversationThreads
from packages.domain.store import Conflict, InvalidInput, NotFound
from packages.domain.tasks import canonical, digest, now
from packages.dynamic_workflow.stage_assertions import (
    CHECK_KINDS, MANUAL_METHOD, SUITE_RESULT_UNCONFIRMED, DevelopmentEvidence, TestEvidence, action_digest,
    action_receipts, apply_manual_checks, build_output_paths, case_receipt_findings, case_receipt_issues,
    check_identity, manual_observation_issue, passing_check, planned_design_files,
)
from packages.dynamic_workflow.stage_contracts import (
    BOUND_SUITE_CONTRACT_VERSIONS, BUILD_INPUT_CONTRACT_VERSIONS, CASE_BINDING_CONTRACT_VERSIONS,
    CLAUSE_REVIEW_CONTRACT_VERSIONS, CONTRACT_VERSION,
    DECISION_MEASUREMENT_CONTRACT_VERSIONS, DEFAULT_STAGES, EXPLICIT_DECISION_CONTRACT_VERSIONS,
    DELIVERY_PATH_CONTRACT_VERSIONS,
    LEGACY_CONTRACT_VERSION, MCP_PROJECTION_CONTRACT_VERSIONS, PAIRED_SUITE_CONTRACT_VERSIONS,
    RUNTIME_TARGET_CONTRACT_VERSIONS, SOURCE_CLAUSE_CONTRACT_VERSIONS,
    SCENARIO_FILE_CONTRACT_VERSIONS, SCENARIO_MEASUREMENT_CONTRACT_VERSIONS,
    SOURCE_REVIEW_CONTRACT_VERSIONS, STREAM_CONTRACT_VERSIONS, TRACE_CONTRACT_VERSIONS,
    TESTING_RESULT_EVIDENCE_ISSUE, container_target_issues, continuation_contract, legacy_source_coverage_issue,
    approved_display_targets, approved_source_output_targets, case_display_issues, case_mcp_observation_issue, case_numeric_issues, case_source_output_issues, case_specialty_issues, decision_numeric_issues,
    design_mcp_observation_issue, design_numeric_issues, design_file_issues, open_criterion_issues, planning_detail_issues,
    source_clause_gaps, source_clauses, source_scope_issues, source_scope_messages, source_urs,
    testing_result_issues, validate_artifact,
)
from packages.dynamic_workflow.stage_kernel import KernelResultFormatError, TerminationUnconfirmed
from packages.dynamic_workflow.stage_manual_files import manual_files_intact, read_manual_file, save_manual_files
from packages.dynamic_workflow.stage_numeric_limits import observed_measurement
from packages.dynamic_workflow.stage_assertions import manual_measurement_limits


ID = re.compile(r'^[a-zA-Z0-9_-]{1,100}$')
CAPABILITY_KEYS = ('skills', 'tools', 'mcp')
KERNELS = ('opencode', 'claude-code')
_INPUT_NUMBER_SOURCES = {
    'alternatives': ('requirements',),
    'cases': ('requirements',),
    'design': ('requirements','alternatives','cases'),
    'development': ('design',),
    'testing': ('cases',),
}
_INPUT_NUMBER_LABELS = {'requirements':'需求','alternatives':'方案','cases':'测试用例','design':'设计'}
IMPROVEMENT_DESTINATIONS = (
    ' FROM stage_workflow_improvements i '
    'JOIN stage_workflow_operations o ON o.operation_id=i.operation_id '
    'JOIN stage_workflow_runs r ON r.id=i.run_id WHERE r.project_id=?'
)
DEFAULT_TOOLS = {
    'development': ['workspace_list', 'workspace_read', 'workspace_write', 'build_artifacts'],
    'testing': ['workspace_list', 'workspace_read', 'run_check'],
    'delivery': ['workspace_list', 'workspace_read', 'package_files'],
}


def _text(value, label, limit=8000):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise InvalidInput(f'{label}为空或超出长度限制')
    return value.strip()


def _id(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise InvalidInput('节点、工作流或操作编号无效')
    return value


def _json(value, limit=1024 * 1024):
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
        if len(encoded.encode()) > limit:
            raise ValueError()
    except (UnicodeError, ValueError, TypeError, RecursionError):
        raise InvalidInput('工作流内容超出支持范围') from None
    return value


def _fields(obj, allowed):
    if not isinstance(obj, dict) or set(obj) - set(allowed):
        raise InvalidInput('工作流字段无效')


def _manual_bench(value, firmware_files):
    _fields(value, ('devices','host','fixture'))
    devices = value.get('devices', [])
    if not isinstance(devices, list) or len(devices) > 6:
        raise InvalidInput('实测工位最多可登记六台设备')
    bench = {'devices': []}
    for field, label in (('host','上位机版本'),('fixture','夹具与接线')):
        if field in value:
            bench[field] = _text(value[field],label,300)
    for device in devices:
        _fields(device, ('label','identity','link','firmware_label','firmware_id'))
        item = {'label':_text(device.get('label'),'设备名称和板卡版本',160)}
        for field, label in (('identity','设备编号'),('link','连接方式'),('firmware_label','现场报告的固件版本')):
            if field in device:
                item[field] = _text(device[field],label,160)
        if 'firmware_id' in device:
            firmware = firmware_files.get(_id(device['firmware_id']))
            if not firmware:
                raise InvalidInput('所选固件不在当前测试的已审核开发输入中')
            item['firmware'] = firmware
        bench['devices'].append(item)
    if not bench['devices'] and len(bench) == 1:
        raise InvalidInput('工位信息为空')
    return bench


def _strings(values, *, limit=128):
    if not isinstance(values, list) or len(values) > limit:
        raise InvalidInput('清单项数无效')
    result = [_text(v, '清单项', 300) for v in values]
    if len(set(result)) != len(result):
        raise InvalidInput('清单项重复')
    return result


def _config(value):
    caps = value.get('capabilities', {})
    _fields(caps, CAPABILITY_KEYS)
    caps = {key: _strings(caps.get(key, [])) for key in CAPABILITY_KEYS}
    kernel = value.get('kernel', 'opencode')
    count = value.get('max_subagents', 0)
    if kernel not in KERNELS or type(count) is not int or not 0 <= count <= 32:
        raise InvalidInput('执行内核或子 Agent 上限无效')
    return {'capabilities': caps, 'kernel': kernel, 'max_subagents': count}


def _definition(value):
    _fields(value, ('id', 'name', 'nodes', 'revision'))
    name = _text(value.get('name'), '工作流名称', 100)
    if not isinstance(value.get('nodes'), list) or not 1 <= len(value['nodes']) <= 64:
        raise InvalidInput('工作流需要 1 至 64 个节点')
    kinds = {x['kind'] for x in DEFAULT_STAGES} | {'custom'}
    result, seen = [], set()
    for node in value['nodes']:
        _fields(node, ('id','name','kind','instructions','inputs','capabilities','kernel','max_subagents'))
        ident = _id(node.get('id'))
        kind = node.get('kind')
        reads = _strings(node.get('inputs', []), limit=63)
        if ident in seen or kind not in kinds or not set(reads) <= seen:
            raise InvalidInput('节点编号重复、类型无效或依赖未排在当前节点之前')
        instructions = node.get('instructions', '')
        if not isinstance(instructions, str) or len(instructions) > 16000:
            raise InvalidInput('节点执行说明过长')
        result.append({'id': ident, 'kind': kind, 'name': _text(node.get('name'), '节点名称', 100),
                       'instructions': instructions, 'inputs': reads, **_config(node)})
        seen.add(ident)
    return {'id': _id(value.get('id')), 'name': name, 'nodes': result}


def _default(data_dir):
    from packages.dynamic_workflow.kernel_settings import company_required
    company = company_required(data_dir)
    return {**_definition({'id':'default', 'name':'默认','nodes':[
        {'id':s['kind'], 'kind':s['kind'], 'name':s['title'],'inputs':list(s['reads']),
         'kernel':'claude-code' if company else 'opencode',
         'capabilities':{'tools':DEFAULT_TOOLS.get(s['kind'], [])}} for s in DEFAULT_STAGES]}), 'revision':4 if company else 3}


def _checked(row):
    if row is None:
        raise NotFound('找不到此项目的工作流记录')
    payload = json.loads(row['body'])
    if digest(payload) != row['sha256']:
        raise Conflict('工作流记录校验失败')
    return payload


def _runtime_owner():
    p = psutil.Process(os.getpid())
    return {'pid': p.pid, 'birth': p.create_time()}


def _alive(owner):
    try:
        return owner and psutil.Process(owner['pid']).create_time() == owner['birth']
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return True


def _engine_fingerprint(context):
    from packages.dynamic_workflow.kernel_settings import freeze_policy, runtime
    root = context['_data_dir']
    pin = freeze_policy(root,context)
    if pin != context['policy_pin']:
        return None
    _, route, revision = runtime(root,context['kernel'])
    if revision != pin['kernel_revision']:
        return None
    return {'kernel':context['kernel'],'revision':revision,'model':route['model'],'endpoint':route['endpoint'],
            'binary_sha256':pin['executable_sha256'],'capability_refs':pin['capability_refs']}


PLANNING_REUSE_KINDS = frozenset({'init','requirements','alternatives','cases','design'})


def planning_key(context):
    if (context['kind'] not in PLANNING_REUSE_KINDS
            or context['capabilities']['tools'] or context['capabilities']['mcp'] or context['max_subagents']
            or context['prior_artifact'] or context['annotations'] or context['approved_evidence']
            or context['prior_evidence'] or context.get('rework_request')):
        return None
    from packages.dynamic_workflow.stage_kernel import KERNEL_JSON_CONTRACT, prepare_stage_prompt
    try:
        engine = _engine_fingerprint(context)
        if not engine:
            return None
        _, prompt = prepare_stage_prompt(context)
        prompt_sha = hashlib.sha256(prompt.encode('utf-8')).hexdigest()
    except (OSError,ValueError,RuntimeError,InvalidInput,Conflict,NotFound):
        return None
    return digest({'contract_version':context.get('contract_version',CONTRACT_VERSION),'engine':engine,'policy_pin':context['policy_pin'],
                   'kernel_json_contract':KERNEL_JSON_CONTRACT,'prompt_sha256':prompt_sha,
                   'inputs':{k:digest(v) for k,v in context['inputs'].items()}}),prompt_sha


def _execution_start(stage, operation):
    return next((event for event in reversed(stage['log']) if event['event']=='started'
                 and event.get('operation_id')==operation),{})


def _execution_kernel(stage, start):
    engine = start.get('kernel')
    if engine is None and start.get('config_sha256') and start['config_sha256']==digest(stage['config']):
        engine = stage['config']['kernel']
    return engine if engine in KERNELS else None


def _show_failure_origin(stage):
    # Project the original failure, leaving the stored stage and its snapshots intact.
    operation = stage.get('operation_id')
    if stage['status']!='failed' or not operation:
        return
    start = _execution_start(stage,operation)
    ended = next((event for event in reversed(stage['log'])
                  if (event['event']=='finished' and event.get('operation_id')==operation)
                  or (event['event']=='recover' and event.get('original_operation_id')==operation)),{})
    stage['execution_origin'] = {'operation_id':operation,'kernel':_execution_kernel(stage,start),
                                 'at':(ended or start).get('at')}
    if ended.get('failure_reason')=='result_format':
        stage['execution_origin']['failure_reason'] = 'result_format'


def _receipt_observation(item):
    if item.get('simulator_observation') or item.get('simulator_reference_frames'):
        return {key:item[key] for key in ('simulator_observation','simulator_reference_frames',
                                         'simulator_frame_differences') if key in item}
    if item.get('method')=='mcp_transition':
        return {key:item[key] for key in ('transition_evidence','transition_issue',
                'reconciles_dispatch_id','reconciles_operation_id') if key in item}
    if item.get('method') in ('mcp_response','mcp_measurement') and item.get('hardware_readback'):
        return {key:item[key] for key in ('hardware_readback','readback_issue') if key in item}
    control = item.get('control')
    replay = {'release_replay':item['release_replay']} if item.get('release_replay') else {}
    if item.get('method')!='container_suite' or not isinstance(control,dict):
        return replay
    files = ('output_files','output_files_match')
    fields = ('exit_code','expected_exit_code','output_truncated','output_matches','limit','subject',
              'expected_output_sha256','observed_output_sha256','input_sha256','argv_sha256','stderr',*files)
    observed = control.get('detail','')
    return {**{key:item[key] for key in files if key in item},
            **replay,
            'control':{**{key:control[key] for key in fields if key in control},
                       'output_preview':observed[:1000],'output_preview_partial':len(observed)>1000}}


class UnavailableStageInput(Conflict):
    def __init__(self, stage_name, source_name):
        super().__init__(f'{stage_name}引用的「{source_name}」审核会话已不可访问。请恢复原会话后重试。')
        self.source_name = source_name


class UnverifiedAnnotationReview(Conflict):
    pass


class UnverifiedStageDecision(Conflict):
    pass


class UnverifiedSourceReview(Conflict):
    pass


class UnverifiedStageResult(Conflict):
    pass


class AmbiguousStageInput(Conflict):
    def __init__(self, node, nodes, inputs, keys, number, source_kind, *, message=None):
        first, second = (nodes[key]['name'] for key in keys)
        label = _INPUT_NUMBER_LABELS[source_kind]
        super().__init__(message or (f'「{node["name"]}」的{label}编号 {number} 无法唯一归属，'
                         f'「{first}」与「{second}」均使用该编号。请先修订其中一个{label}节点。'))
        self.ambiguous_item = {'number':number,'source_kind':source_kind,'sources':[
            {field:inputs[key][field] for field in ('node_id','stage_session_id','approval_sha256')}
            for key in keys]}


class ApprovalDestinationChanged(Conflict):
    def __init__(self, *, review_required=False):
        self.code = 'WORKFLOW_APPROVAL_REVIEW_REQUIRED' if review_required else 'WORKFLOW_APPROVAL_DESTINATION_CHANGED'
        super().__init__('审批依据需要复核。' if review_required else '原审批的目标阶段已变化。')


class StageRuns:
    def __init__(self, store, data_dir, create_child, executor):
        self.store, self.data_dir = store, data_dir
        self.create_child, self.executor = create_child, executor
        self.dialogue_executor = None
        self.clarification_proposer = None
        self.clarification_clock = time.time

    def _scope(self, db, pid, conversation, *, write=False):
        row = ConversationThreads._entity(db, conversation)
        if row['project_id'] != pid or row['deleted_at'] or pid is None:
            raise NotFound('当前项目中找不到此会话')
        if write and row['archived']:
            raise Conflict('此会话已归档')
        child = db.execute('SELECT r.conversation_id,r.id FROM stage_workflow_children c '
                           'JOIN stage_workflow_runs r ON c.run_id=r.id '
                           'WHERE c.conversation_id=? AND r.project_id=?',(conversation,pid)).fetchone()
        if child:
            parent = ConversationThreads._entity(db, child['conversation_id'])
            if parent['project_id'] != pid or parent['deleted_at'] or write and parent['archived']:
                raise Conflict('工作流所属会话已移动、删除或归档')
            return child['conversation_id'], child['id']
        return conversation, None

    def _definition(self, db, pid, ident, revision=None):
        if ident == 'default':
            return _default(self.data_dir)
        query = 'SELECT * FROM stage_workflow_definitions WHERE project_id=? AND id=?'
        if revision is not None:
            return _checked(db.execute(query+' AND revision=?',(pid,ident,revision)).fetchone())
        return _checked(db.execute(query+' ORDER BY revision DESC LIMIT 1',(pid,ident)).fetchone())

    @staticmethod
    def _resume_unfinished_run(run):
        if run['status']=='completed':
            unfinished = next((stage for stage in run['stages'] if stage['status']!='approved'),None)
            # A previously closed run can still have an open review from a
            # parallel revision. Reuse its session without a write on reads.
            if unfinished and unfinished['stage_session_id']:
                run.update(status='active',active_node_id=unfinished['node_id'])
        return run

    def _run(self, db, pid, owner, ident):
        row = db.execute('SELECT * FROM stage_workflow_runs WHERE id=? AND project_id=? AND conversation_id=?',
                         (ident,pid,owner)).fetchone()
        return self._resume_unfinished_run(_checked(row))

    def attempts(self, pid, conversation, ident, node_id, operation=None):
        run = self.get(pid,conversation,ident)
        if not any(s['node_id']==node_id for s in run['stages']):
            raise NotFound('节点不属于此工作流')
        with self.store.connect() as db:
            query = "SELECT * FROM stage_workflow_attempts WHERE run_id=? AND node_id=? AND coalesce(json_extract(body,'$.kind'),'')!='stage-dialogue'"
            if operation:
                return _checked(db.execute(query+' AND operation_id=?',(ident,node_id,operation)).fetchone())
            return [{'operation_id':r['operation_id'],'sha256':r['sha256']} for r in
                    db.execute(query+' ORDER BY rowid DESC',(ident,node_id))]

    def execution_record(self, pid, conversation, ident, node_id, operation):
        from packages.dynamic_workflow.stage_workspace import operation_receipts
        with self.store.connect() as db:
            db.execute('BEGIN')
            owner, child = self._scope(db,pid,conversation)
            if child != ident:
                raise NotFound('请从原阶段会话查看执行记录')
            run = self._run(db,pid,owner,ident)
            stage, historical = self._trace_stage(db,run,conversation,node_id)
            start = _execution_start(stage,operation)
            row = db.execute('SELECT * FROM stage_workflow_attempts WHERE run_id=? AND node_id=? AND operation_id=?',
                             (ident,node_id,operation)).fetchone()
            if row is not None:
                record = _checked(row)
                if record.get('kind')=='stage-dialogue' or record.get('stage_session_id')!=conversation:
                    raise NotFound('此执行记录不属于当前阶段版本')
            else:
                if historical or not start or stage['status']!='running' or stage['operation_id']!=operation:
                    raise NotFound('此执行记录不属于当前阶段版本')
                context = {'_data_dir':self.data_dir,'project_id':pid,'run_id':ident,
                           'stage_session_id':conversation,'operation_id':operation}
                status = ('interrupted_unknown' if not _alive(stage.get('worker')) else
                          'stopping' if stage.get('stop_request') else 'running')
                record = {'status':status,'at':start['at'],
                          'verified_evidence':operation_receipts(context,read_only=True)}
            kernel = record.get('kernel') or _execution_kernel(stage,start)
            fields = ('id','kind','path','case_id','action_id','design_id','status','server','tool','recorded_at',
                      'previous_sha256','sha256','size','exit_code','source_manifest_sha256','input_file_count',
                      'expected_output_sha256','observed_output_sha256','output_matches','output_truncated','input_sha256','subject','stderr')
            evidence = []
            for item in record.get('verified_evidence',[]):
                entry = {key:item[key] for key in fields if key in item}
                if 'expected_output_sha256' in entry:
                    observed = item.get('detail','')
                    entry.update(output_preview=observed[:1000],output_preview_partial=len(observed)>1000)
                entry.update(_receipt_observation(item))
                evidence.append(entry)
            visible = self._trace_visibility(db,run)
            pins = start.get('input_versions')
            inputs = [{'node_id':key,**value} for key,value in pins.items() if isinstance(value,dict) and
                      isinstance(value.get('stage_session_id'),str) and isinstance(value.get('approval_sha256'),str) and
                      visible(value['stage_session_id'])] if isinstance(pins,dict) else []
            return {'operation_id':operation,'status':record['status'],'at':record['at'],
                    'live':row is None,'started_at':start.get('at'),'inputs':inputs,
                    'kernel':kernel if kernel in KERNELS else None,
                    'annotation_count':len(start.get('annotation_ids',[])), 'evidence':evidence,
                    **({'clarification':start['clarification']} if 'clarification' in start else {}),
                    **{key:record[key] for key in ('result_received_at','recovered_result') if key in record}}

    def connector_retry_record(self, pid, conversation, ident, node_id, evidence_id):
        """Read only the originally dispatched receipt for a current retry decision."""
        from packages.dynamic_workflow.stage_workspace import receipt_origin, stage_scope

        unavailable = '找不到可核对的原调用记录'
        with self.store.connect() as db:
            db.execute('BEGIN')
            owner, child = self._scope(db,pid,conversation)
            if child != ident:
                raise NotFound(unavailable)
            run = self._run(db,pid,owner,ident)
            stage = next((item for item in run['stages'] if item['node_id']==node_id
                          and item['stage_session_id']==conversation),None)
            if (run['status']!='active' or run['active_node_id']!=node_id or stage is None
                    or stage['status'] not in ('ready','needs_input','review','failed')):
                raise NotFound(unavailable)
            pending = next((item for item in self._pending_connector_retry(db,run,stage)
                            if item['id']==evidence_id and item.get('tool')),None)
            if pending is None:
                raise NotFound(unavailable)
            try:
                origin = receipt_origin(self.data_dir,evidence_id)
            except (OSError,ValueError,sqlite3.Error):
                raise NotFound(unavailable) from None
            if not origin:
                raise NotFound(unavailable)
            record, scope, operation = origin
            attempt = _checked(db.execute(
                'SELECT body,sha256 FROM stage_workflow_attempts WHERE run_id=? AND node_id=? AND operation_id=?',
                (ident,node_id,operation)).fetchone())
            session = attempt.get('stage_session_id')
            if (not session or scope!=stage_scope(pid,ident,session)
                    or not self._trace_visibility(db,run)(session)):
                raise NotFound(unavailable)
            source, historical = self._trace_stage(db,run,session,node_id)
            matches = lambda rows: any(canonical(item)==canonical(record) for item in rows)
            if (historical!=pending['previous'] or record.get('status')!='unconfirmed'
                    or any(record.get(key)!=pending.get(key) for key in ('server','tool','recorded_at','case_id'))
                    or not matches(attempt.get('verified_evidence',[])) or not matches(source['verified_evidence'])):
                raise NotFound(unavailable)
            kernel = attempt.get('kernel') or _execution_kernel(source,_execution_start(source,operation))
            fields = ('id','server','tool','case_id','recorded_at','status')
            return {'operation_id':operation,'execution_status':attempt['status'],'at':attempt['at'],
                    'kernel':kernel if kernel in KERNELS else None,'previous':historical,
                    'evidence':{key:record[key] for key in fields if key in record}}

    def file_record(self, pid, conversation, ident, evidence_id):
        from packages.dynamic_workflow.stage_workspace import file_receipt_origin, stage_scope

        with self.store.connect() as db:
            db.execute('BEGIN')
            owner, child = self._scope(db,pid,conversation)
            if child and child != ident:
                raise NotFound('节点不属于此工作流')
            run = self._run(db,pid,owner,ident)
            file = file_receipt_origin(self.data_dir,evidence_id)
            if file:
                record, scope, operation = file
                row = db.execute('SELECT * FROM stage_workflow_attempts WHERE run_id=? AND operation_id=?',
                                 (ident,operation)).fetchone()
                if row:
                    attempt = _checked(row)
                    session = attempt.get('stage_session_id')
                    if (session and scope == stage_scope(pid,ident,session) and
                            record in attempt.get('verified_evidence',[]) and self._trace_visibility(db,run)(session)):
                        return record
        raise NotFound('此工作流没有可读取的文件回执')

    @staticmethod
    def _read_approval_snapshot(db, ident, stage):
        row = db.execute('SELECT * FROM stage_workflow_approvals WHERE run_id=? AND node_id=? AND sha256=?',
                         (ident,stage['node_id'],stage.get('approval_sha256'))).fetchone()
        try:
            approval = _checked(row)
        except json.JSONDecodeError as exc:
            raise Conflict('审核快照格式无效。') from exc
        if (not isinstance(approval,dict) or not stage.get('stage_session_id') or not stage.get('artifact') or
                approval.get('stage_session_id')!=stage['stage_session_id'] or
                approval.get('artifact')!=stage['artifact'] or
                not isinstance(approval.get('verified_evidence'),list)):
            raise Conflict('审核快照与阶段记录不一致。')
        return approval

    @staticmethod
    def _approval_snapshot(db, ident, stage, *, verify_annotation_reviews=True, verify_provenance=True):
        approval = StageRuns._read_approval_snapshot(db,ident,stage)
        if 'template_sha256' in approval and approval['template_sha256']!=digest(stage.get('template')):
            raise Conflict('模板与原审核固定的版本不一致，请复核原模板。')
        if 'planning_origin' in approval and approval['planning_origin']!=stage.get('reused_from'):
            raise Conflict('规划记录与审核时固定的复用来源不一致，请重新审核。')
        if verify_provenance:
            StageRuns._require_approval_decision(db,ident,stage,approval)
            StageRuns._require_artifact_publication(db,ident,stage,approval)
            StageRuns._require_source_review(stage,approval)
        if 'follow_up_review' in approval or 'follow_up_review_receipt' in stage:
            receipt = approval.get('follow_up_review')
            if (not isinstance(receipt,dict) or receipt!=stage.get('follow_up_review_receipt') or
                    {k:v for k,v in receipt.items() if k not in ('at','operation_id')}!=StageRuns._follow_up_review_basis(stage)):
                raise Conflict('补充要求与原审批核对记录不一致。')
        if verify_annotation_reviews:
            reviewed = StageRuns._confirmed_annotations(stage)
            if (approval.get('annotation_reviews',[])!=[StageRuns._annotation_review_receipt(a) for a in reviewed] or
                    StageRuns._unverified_annotation_reviews(db,ident,stage)):
                raise UnverifiedAnnotationReview('原批注确认记录无法核对，请重新审核。')
        return approval

    @staticmethod
    def _record_artifact_publication(stage, event):
        event['artifact_publication_required'] = True
        event['published_artifact_sha256'] = digest(stage['artifact'])
        stage['artifact_publication'] = {'operation_id':event['operation_id'],
                                         'kind':'manual' if event['event']=='manual_check_recorded' else 'execution',
                                         'sha256':event['published_artifact_sha256']}

    @staticmethod
    def _require_artifact_publication(db, ident, stage, approval=None, *, displayed=False):
        current_events = []
        for entry in reversed(stage['log']):
            if entry['event']=='activated':
                break
            current_events.append(entry)
        event = next((entry for entry in current_events if 'published_artifact_sha256' in entry),None)
        if (event is None and 'artifact_publication' not in stage and
                (approval is None or 'artifact_publication' not in approval) and
                not any(entry.get('artifact_publication_required') and not (
                    displayed and stage['status']=='running' and entry['event']=='started' and
                    entry.get('operation_id')==stage.get('operation_id')) for entry in current_events)):
            return  # Results published before this check retain their original format.
        operation = stage.get('operation_id')
        publication = stage.get('artifact_publication')
        if displayed and isinstance(publication,dict):
            if publication.get('kind')=='execution':
                operation = publication.get('operation_id')
            elif event is not None and event.get('operation_id')==publication.get('operation_id'):
                base = next((entry for entry in current_events[current_events.index(event)+1:]
                             if entry['event']=='manual_results_started' or
                             entry['event']=='finished' and entry.get('artifact_written') and entry.get('status')=='review'),None)
                if base is not None:
                    operation = base.get('operation_id')
        manual_origin = any(entry['event']=='manual_results_started' and entry.get('operation_id')==operation
                            for entry in current_events)
        issue = ('无法核对当前成果的原执行结果，请重新登记实测。' if manual_origin else
                 '无法核对当前成果的原执行结果，请重新生成。')
        if (not stage.get('artifact') or not isinstance(publication,dict) or
                publication.get('sha256')!=digest(stage['artifact']) or
                not isinstance(publication.get('operation_id'),str) or
                publication.get('kind') not in ('manual','execution') or
                approval is not None and publication!=approval.get('artifact_publication')):
            raise UnverifiedStageResult(issue)

        started = any(entry['event']=='started' and entry.get('operation_id')==operation for entry in current_events)
        if publication['kind']=='manual':
            matches = [entry for entry in current_events if entry['event']=='manual_check_recorded' and
                       entry.get('operation_id')==publication['operation_id']]
            if matches and (matches!=[event] or event['published_artifact_sha256']!=publication['sha256']):
                raise UnverifiedStageResult(issue)
            # Test receipt validation handles a lost observation event at action level.
            if not matches and (displayed or not any(record.get('kind')=='manual_check' and
                    record.get('operation_id')==publication['operation_id'] and
                    record.get('stage_session_id')==stage['stage_session_id'] for record in stage['verified_evidence'])):
                raise UnverifiedStageResult(issue)
            if displayed and db.execute('SELECT 1 FROM stage_workflow_operations WHERE operation_id=? '
                                        'AND entity_id=? AND completed=1',(publication['operation_id'],ident)).fetchone() is None:
                raise UnverifiedStageResult(issue)
            if not started:
                if manual_origin:
                    return
                raise UnverifiedStageResult(issue)
        elif (event is None or event['event']!='finished' or event.get('operation_id')!=operation or
              publication['operation_id']!=operation or event['published_artifact_sha256']!=publication['sha256'] or not started):
            raise UnverifiedStageResult(issue)

        finished = next((entry for entry in current_events if entry['event']=='finished' and
                         entry.get('operation_id')==operation),{})
        row = db.execute('SELECT a.body,a.sha256 FROM stage_workflow_attempts a '
                         'JOIN stage_workflow_operations o ON o.operation_id=a.operation_id AND o.entity_id=a.run_id '
                         'WHERE a.run_id=? AND a.node_id=? AND a.operation_id=? AND o.completed=1',
                         (ident,stage['node_id'],operation)).fetchone()
        try:
            attempt = _checked(row)
        except (Conflict,NotFound,ValueError,RecursionError) as exc:
            raise UnverifiedStageResult(issue) from exc
        eligible = ('review','needs_input') if displayed else ('review',)
        if (not isinstance(attempt,dict) or finished.get('attempt_sha256')!=row['sha256'] or
                finished.get('status') not in eligible or finished.get('error') or attempt.get('status')!=finished.get('status') or
                attempt.get('error') or attempt.get('stage_session_id')!=stage['stage_session_id'] or
                attempt.get('node_id')!=stage['node_id'] or attempt.get('operation_id')!=operation or
                attempt.get('published_artifact_sha256')!=finished.get('published_artifact_sha256')):
            raise UnverifiedStageResult(issue)

    def _inherited_stage_approval(self, db, run, stage):
        pin = stage.get('prior_revision')
        if not pin and not stage.get('rework_basis'):
            return None
        previous = next((event.get('previous_session_id') for event in reversed(stage['log'])
                         if event.get('previous_session_id')),None)
        session = pin['stage_session_id'] if pin else previous
        expected = pin['approval_sha256'] if pin else stage['rework_basis']
        try:
            source, archived = self._trace_stage(db,run,session,stage['node_id'])
            if (not archived or not self._trace_visibility(db,run)(session) or source['status']!='approved' or
                    source.get('approval_sha256')!=expected):
                raise Conflict('返工依据已变化')
            approval = self._approval_snapshot(db,run['id'],source)
            self._review_snapshots(db,run,source,approval,historical_inputs=True)
            return approval
        except (Conflict,NotFound) as exc:
            raise UnverifiedStageResult('无法核对历史成果的原执行结果，请重新生成。') from exc

    def _require_prior_stage_artifact(self, db, run, stage):
        if not stage.get('artifact'):
            return
        if not stage.get('artifact_publication') and (stage.get('prior_revision') or stage.get('rework_basis')):
            approval = self._inherited_stage_approval(db,run,stage)
            if approval['artifact']!=stage['artifact']:
                raise UnverifiedStageResult('无法核对历史成果的原执行结果，请重新生成。')
        else:
            self._require_artifact_publication(db,run['id'],stage,displayed=True)

    @staticmethod
    def _require_approval_decision(db, ident, stage, approval):
        event = next((item for item in reversed(stage['log']) if item['event']=='approve'),{})
        if 'decision_operation_id' not in approval and 'approval_sha256' not in event:
            return  # Historical snapshots predate the binding.
        op, revision = approval.get('decision_operation_id'), approval.get('run_revision')
        issue = '原阶段审批操作无法核对，请重新审核。'
        if (not isinstance(op,str) or type(revision) is not int or event.get('operation_id')!=op or
                event.get('approval_sha256')!=stage['approval_sha256'] or
                approval.get('execution_operation_id')!=stage.get('operation_id')):
            raise UnverifiedStageDecision(issue)
        row = db.execute('SELECT t.body,t.sha256,t.run_id,o.entity_id,o.completed,o.request_sha256,'
                         'r.project_id,r.conversation_id FROM stage_workflow_transitions t '
                         'JOIN stage_workflow_operations o USING (operation_id) '
                         'JOIN stage_workflow_runs r ON r.id=t.run_id WHERE t.operation_id=?',(op,)).fetchone()
        try:
            transition = _checked(row)
        except (Conflict,NotFound,ValueError,RecursionError) as exc:
            raise UnverifiedStageDecision(issue) from exc
        if not isinstance(transition,dict):
            raise UnverifiedStageDecision(issue)
        actor, project = transition.get('request_conversation_id'),row['project_id']
        expected = {'operation_id':op,'kind':'approve','project_id':project,'run_id':ident,
                    'run_revision':revision+1,'source_node_id':stage['node_id'],
                    'source_stage_session_id':stage['stage_session_id'],'source_approval_sha256':stage['approval_sha256']}
        payload = {}
        for key in ('source_review','follow_up_review'):
            if key in approval:
                review = approval[key]
                if not isinstance(review,dict) or review.get('operation_id')!=op or review.get('at')!=approval.get('at'):
                    raise UnverifiedStageDecision(issue)
                payload[key] = {k:v for k,v in review.items() if k not in ('operation_id','at')}
        if (row['run_id']!=ident or row['entity_id']!=ident or row['completed']!=1 or
                actor not in (row['conversation_id'],stage['stage_session_id']) or
                any(transition.get(k)!=v for k,v in expected.items()) or
                row['request_sha256']!=digest(['action',project,actor,ident,revision,stage['node_id'],'approve',payload])):
            raise UnverifiedStageDecision(issue)

    @staticmethod
    def _template_material(db, run, stage, *, plain=False):
        from packages.dynamic_workflow.stage_template_export import original_bytes

        template = stage['template']
        try:
            registered = _checked(db.execute('SELECT * FROM stage_workflow_templates WHERE project_id=? '
                'AND conversation_id=? AND id=?',(run['project_id'],run['conversation_id'],template.get('id'))).fetchone())
        except json.JSONDecodeError as exc:
            raise Conflict('原模板登记记录无法核对。') from exc
        if template!=registered:
            raise Conflict('原模板与登记的版本不一致。')
        raw = None
        if not plain and template.get('export_extension') not in (None,'.txt'):
            try:
                raw = original_bytes(db,run['project_id'],run['conversation_id'],template)
            except InvalidInput as exc:
                raise Conflict(str(exc)) from exc
        return template,raw

    def approved_template_document(self, pid, conversation, ident, node_id, session, sha, *, plain=False):
        with self.store.connect() as db:
            db.execute('BEGIN')
            owner, child = self._scope(db,pid,conversation)
            if child and child!=ident:
                raise NotFound('节点不属于此工作流')
            run = self._run(db,pid,owner,ident)
            if self._scope(db,pid,session)!=(owner,ident):
                raise NotFound('找不到原模板成果会话')
            stage,historical = self._trace_stage(db,run,session,node_id)
            if (historical and conversation!=session or stage['status']!='approved' or
                    stage.get('approval_sha256')!=sha or not stage.get('template')):
                raise NotFound('找不到所选节点这一版已审核的模板成果')
            approval = self._approval_snapshot(db,ident,stage)
            self._review_snapshots(db,run,stage,approval,historical_inputs=True)
            template,raw = self._template_material(db,run,stage,plain=plain)
            return template,approval['artifact'],raw

    def _delivery_version(self, db, pid, conversation, ident, node_id, sha, *, require_approval=True):
        owner, child = self._scope(db,pid,conversation)
        if child != ident:
            raise NotFound('请从原交付会话打开这一版凭证')
        run = self._run(db,pid,owner,ident)
        stage, _ = self._trace_stage(db,run,conversation,node_id)
        node = next(n for n in run['definition']['nodes'] if n['id']==node_id)
        if node['kind']!='delivery' or stage['status']!='approved' or stage.get('approval_sha256')!=sha:
            raise NotFound('找不到这一版已审核的交付成果')
        return run,stage,self._approval_snapshot(db,ident,stage,verify_annotation_reviews=require_approval,
                                                 verify_provenance=require_approval)

    def delivery_file_record(self, pid, conversation, ident, node_id, approval_sha256, item_id):
        from packages.dynamic_workflow.stage_delivery import approved_delivery_files
        with self.store.connect() as db:
            db.execute('BEGIN')
            _,_,approval = self._delivery_version(db,pid,conversation,ident,node_id,approval_sha256,
                                                  require_approval=False)
        row = next((item for item in approval['artifact']['items'] if item['id']==item_id),None)
        record = approved_delivery_files(approval).get((row['path'],row['sha256'])) if row else None
        if record is None:
            raise NotFound('这一版交付中没有对应的已审核文件')
        return record

    @staticmethod
    def _input_item_number_issue(node, inputs, nodes):
        scope = _INPUT_NUMBER_SOURCES.get(node['kind'])
        if scope is None:
            return None
        # These consumers reference a row by ID. Separate branches can reuse a
        # number until the consumer would have to choose between those branches.
        owners = {}
        for key, source in inputs.items():
            source_kind = nodes[key]['kind']
            if source is None or source_kind not in scope:
                continue
            for row in source['artifact']['items']:
                ident = row['id']
                identity = source_kind,ident
                if identity in owners:
                    return AmbiguousStageInput(node,nodes,inputs,(owners[identity],key),ident,source_kind)
                owners[identity] = key
        return None

    @staticmethod
    def _design_requirement_issue(node, inputs, nodes, resolve_inputs):
        """Compare approved requirement identity across design, plans and cases."""
        if node['kind'] != 'design':
            return None

        def requirements(sources):
            rows = [(row['id'],source) for key, source in sources.items()
                    if source is not None and nodes[key]['kind']=='requirements'
                    for row in source['artifact']['items']]
            indexed = dict(rows)
            # Same-kind duplicate inputs belong to the existing number guard.
            return indexed if len(indexed)==len(rows) else None

        direct = requirements(inputs)
        if not direct:
            return None
        for key, source in inputs.items():
            plan = nodes[key]
            if source is None or plan['kind'] not in ('alternatives','cases'):
                continue
            upstream = requirements(resolve_inputs(source))
            if upstream is None:
                continue
            referenced = {ident for row in source['artifact']['items'] for ident in row.get('requirement_ids', [])}
            for number in sorted(referenced & direct.keys()):
                wanted, pinned = direct[number], upstream.get(number)
                if pinned and wanted['approval_sha256']==pinned['approval_sha256']:
                    continue
                selected = nodes[wanted['node_id']]['name']
                label = _INPUT_NUMBER_LABELS[plan['kind']]
                if pinned is None:
                    return Conflict(f'「{plan["name"]}」的 {number} 缺少可核对的原需求审批。'
                                    f'请让设计和{label}采用同一份已审核需求。')
                actual = nodes[pinned['node_id']]['name']
                message = (f'「{node["name"]}」采用「{selected}」的 {number}，'
                           f'{label}「{plan["name"]}」依据「{actual}」的另一份审批。'
                           f'请让设计和{label}采用同一份已审核需求。')
                keys = wanted['node_id'], pinned['node_id']
                if keys[0]==keys[1]:
                    return Conflict(message)
                return AmbiguousStageInput(node,nodes,dict(zip(keys,(wanted,pinned))),keys,number,
                                           'requirements',message=message)

    def _review_snapshots(self, db, run, stage, approval=None, *, current_inputs=False, verify_reuse=True,
                          planning_sources=None, trace=None, unverified_test_receipts=None, execution_start=None,
                          historical_inputs=None, verify_source_coverage=False):
        from packages.dynamic_workflow.stage_coverage import StageTrace, _start

        if trace is None:
            trace = StageTrace(run,self._archived_stages(db,run['id']),digest,self._trace_visibility(db,run))
        snapshots = {}
        ancestry = {}
        stage_name = trace.nodes[stage['node_id']]['name']
        require_live = (current_inputs or approval is None) if historical_inputs is None else not historical_inputs

        def collect(source):
            sha = source.get('approval_sha256')
            if sha in snapshots:
                return ancestry[sha]
            node = trace.nodes[source['node_id']]
            if not trace.visible(source['stage_session_id']):
                raise UnavailableStageInput(stage_name,node['name'])
            snapshot = approval if source is stage else self._approval_snapshot(db,run['id'],source)
            if current_inputs and source is stage:
                inputs = {key:trace.live[key] for key in node['inputs']}
                if any(parent['status']!='approved' or not parent.get('approval_sha256') for parent in inputs.values()):
                    raise Conflict('节点依赖尚未完成本轮审核')
            else:
                inputs = trace.inputs(source,require_approval_time=True,
                                      execution_start=execution_start if source is stage else None)
            for key in node['inputs']:
                if inputs.get(key) is None:
                    name = trace.nodes[key]['name']
                    raise Conflict(f'「{node["name"]}」引用的「{name}」审核版本无法唯一核对。')
                if require_live and inputs[key] is not trace.live[key]:
                    name = trace.nodes[key]['name']
                    raise Conflict(f'「{node["name"]}」使用了「{name}」的旧版审核，请先复核。')
            upstream = set()
            for parent in inputs.values():
                upstream.update(collect(parent))
            if issue := self._input_item_number_issue(node,inputs,trace.nodes):
                raise issue
            if issue := self._design_requirement_issue(node,inputs,trace.nodes,
                    lambda parent:trace.inputs(parent,require_approval_time=True)):
                raise issue
            if node['kind']=='delivery':
                from packages.dynamic_workflow.stage_delivery import require_delivery_test_coverage

                self._require_delivery_attachment_history(db,run,node,source)
                delivery_inputs = [entry for key,entry in snapshots.items() if key in upstream]
                require_delivery_test_coverage(run,delivery_inputs,trace.nodes)
            if snapshot is not None:
                if ((require_live or verify_source_coverage) and node['kind'] in ('alternatives','design')
                        and (issues := planning_detail_issues(node['kind'],snapshot['artifact']['items']))):
                    raise Conflict(f'「{node["name"]}」待复核。{issues[0]}')
                if ((require_live or verify_source_coverage) and node['kind']=='requirements'
                        and self._legacy_requirements_need_review(run,source,snapshot)):
                    raise Conflict(f'「{node["name"]}」的原文分项待复核，请澄清原文或补齐通过标准后继续。')
                if (require_live or verify_source_coverage) and node['kind']=='cases':
                    if issue := self._approved_case_criteria_issue(db,run,snapshot,inputs,trace.nodes):
                        raise Conflict(f'「{node["name"]}」{issue}')
                if ((require_live or verify_source_coverage) and node['kind']=='alternatives'
                        and run.get('contract_version') in EXPLICIT_DECISION_CONTRACT_VERSIONS):
                    if issue := self._approved_decision_numeric_issue(snapshot,inputs,trace.nodes):
                        raise Conflict(f'「{node["name"]}」的数值判据待复核。{issue}')
                if ((require_live or verify_source_coverage) and node['kind']=='design'
                        and run.get('contract_version') in MCP_PROJECTION_CONTRACT_VERSIONS):
                    if issue := self._approved_design_scenario_issue(run,snapshot,inputs,trace.nodes):
                        raise Conflict(f'「{node["name"]}」的设计场景待复核。{issue}')
                if node['kind']=='development':
                    self._require_approved_development(db,run,source,snapshot)
                    if run.get('contract_version') in SCENARIO_FILE_CONTRACT_VERSIONS:
                        if issues := self._development_output_issues(snapshot['verified_evidence'], snapshots,
                                                                    inputs.values()):
                            raise Conflict('；'.join(issues)[:1200])
                if node['kind']=='testing':
                    self._require_approved_test_receipts(db,run,source,snapshot,inputs,lambda:trace,
                                                        unverified=unverified_test_receipts if source is stage else None)
                if node['kind']=='delivery':
                    from packages.dynamic_workflow.stage_delivery import require_approved_deliverables
                    require_approved_deliverables(self.data_dir,run,source,snapshot,
                        sorted(delivery_inputs,key=lambda entry:entry[0]['approval_sha256']),self._latest_checks,
                        require_paths=run.get('contract_version') in DELIVERY_PATH_CONTRACT_VERSIONS)
                start = _start(source) or {}
                binding = ('none' if not inputs else
                           'pinned' if 'input_versions' in start else 'legacy_artifact_digest')
                snapshots[sha] = source,snapshot,node['kind'],list(inputs.values()),binding
                upstream.add(sha)
                ancestry[sha] = upstream
            return upstream

        collect(stage)
        ordered = list(snapshots.values())
        if verify_reuse:
            self._verify_approved_reuses(db,[(run,source) for source, *_ in ordered],set(),
                                         planning_sources=planning_sources)
            if planning_sources is not None:
                planning_sources.sort(key=lambda proof: (
                    proof['used_by']['run_id'],proof['used_by']['node_id'],proof['used_by']['stage_session_id']))
        return ordered

    def _require_current_input_scope(self, db, run, stage, node, *, recorded=False, execution_start=None):
        if node['inputs'] or node['kind']=='delivery':
            try:
                self._review_snapshots(db,run,stage,current_inputs=not recorded and execution_start is None,
                                       execution_start=execution_start)
            except NotFound as exc:
                raise Conflict(str(exc)) from None

    def _delivery_test_gaps(self, db, run, issue):
        from packages.dynamic_workflow.stage_delivery import collect_delivery_test_coverage

        gaps = [dict(detail) for detail in issue.gaps]
        pending_cases, pending_criteria, reachable = {}, {}, set()
        for gap in gaps:
            if not (source := gap.get('source')):
                continue
            reachable.add(source['node_id'])
            key = source['approval_sha256'],source['number']
            if gap['kind']=='untested_case':
                pending_cases[key] = gap
            else:
                pending_criteria[(*key,gap['criterion'])] = gap
        for node, stage in zip(run['definition']['nodes'],run['stages']):
            if not pending_cases and not pending_criteria:
                break
            if not reachable.intersection(node['inputs']):
                continue
            reachable.add(node['id'])
            if node['kind']!='testing' or node['id'] in issue.scope or stage['status']!='approved':
                continue
            try:
                approval = self._approval_snapshot(db,run['id'],stage)
                snapshots = self._review_snapshots(db,run,stage,approval,historical_inputs=False)
            except (Conflict,NotFound):
                continue
            cases, criteria = collect_delivery_test_coverage(run,snapshots)
            for sha, rows in cases.items():
                for number, result in rows.items():
                    key = sha,number
                    if result['node_id'] not in issue.scope and key in pending_cases:
                        pending_cases.pop(key)['related_test'] = result
            for key in pending_criteria.keys() & criteria.keys():
                result = criteria[key]
                if result['node_id'] not in issue.scope:
                    pending_criteria.pop(key)['related_test'] = result
        return gaps

    def _require_delivery_attachment_history(self, db, run, node, stage):
        from packages.dynamic_workflow.stage_delivery import delivery_attachment_digest

        records = [record for record in run.get('delivery_test_attachments',[])
                   if record['plan']['node_id']==node['id']]
        events = [event['operation_id'] for event in stage['log'] if event['event']=='attach_delivery_tests']
        if events!=[record['operation_id'] for record in records]:
            raise Conflict('当前交付缺少原测试接入回执。')
        if not records:
            return
        inputs = records[0]['plan']['before_inputs']
        revision = 0
        message = '当前交付的原测试接入回执无法核对。'
        for record in records:
            plan, actor = record['plan'],record['actor']
            basis = record['basis_sha256']
            tests = [test['node_id'] for test in plan['tests']]
            if (plan['before_inputs']!=inputs or not tests or len(set(tests))!=len(tests) or
                    set(inputs).intersection(tests) or not revision<plan['run_revision']<run['revision'] or
                    actor not in (run['conversation_id'],plan['stage_session_id']) or
                    basis!=delivery_attachment_digest(run['id'],plan)):
                raise Conflict(message)
            checksum = digest(['action',run['project_id'],actor,run['id'],plan['run_revision'],node['id'],
                               'attach_delivery_tests',{'basis_sha256':basis}])
            registered = db.execute('SELECT * FROM stage_workflow_operations WHERE operation_id=?',
                                    (record['operation_id'],)).fetchone()
            if (registered is None or registered['request_sha256']!=checksum or
                    registered['completed']!=1 or registered['entity_id']!=run['id']):
                raise Conflict(message)
            inputs = [*inputs,*tests]
            revision = plan['run_revision']
        if inputs!=node['inputs']:
            raise Conflict(message)

    def _attach_delivery_tests(self, db, run, node, stage, op, actor, payload):
        from packages.dynamic_workflow.stage_delivery import DeliveryTestCoverageIssue, delivery_attachment_offer

        _fields(payload,('basis_sha256',))
        if node['kind']!='delivery' or stage['status']!='ready':
            raise Conflict('请从未执行的当前交付阶段核对测试接入。')
        offer = None
        try:
            self._require_current_input_scope(db,run,stage,node)
        except DeliveryTestCoverageIssue as issue:
            offer = delivery_attachment_offer(run,stage,issue.scope,self._delivery_test_gaps(db,run,issue))
        if not offer or offer['basis_sha256']!=payload.get('basis_sha256'):
            raise Conflict('可接入的测试已变化，请重新核对后确认。')
        basis = offer.pop('basis_sha256')
        node['inputs'] += [test['node_id'] for test in offer['tests']]
        stamp = now()
        run.setdefault('delivery_test_attachments',[]).append({
            'plan':offer,'basis_sha256':basis,'operation_id':op,'actor':actor,'at':stamp,
        })
        stage['log'].append({'event':'attach_delivery_tests','operation_id':op,'at':stamp})

    def _attempt_basis_issue(self, db, run, index, operation):
        node, stage = run['definition']['nodes'][index], run['stages'][index]
        try:
            self._require_current_input_scope(db,run,stage,node,
                                              execution_start=_execution_start(stage,operation))
        except UnavailableStageInput:
            # A temporarily moved conversation still gates approval.
            # The user can review the original draft after it returns.
            return None
        except Conflict as exc:
            return f'上游原审批无法核对。已保留本次执行记录。{exc}'
        return None

    @staticmethod
    def _stage_attempt_evidence(receipts, basis_issue):
        if not basis_issue:
            return receipts
        # Keep audit receipts on the attempt without making them eligible to
        # close a later draft. Unconfirmed connector effects still gate retry.
        return [r for r in receipts if r.get('kind') in ('check','connector_call')
                and r.get('status')=='unconfirmed']

    def _delivery_basis_issue(self, db, run, stage, *, planning_sources=None):
        from packages.dynamic_workflow.stage_delivery import delivery_test_results

        try:
            snapshots = self._review_snapshots(db,run,stage,planning_sources=planning_sources)
            delivery_test_results(snapshots,self._latest_checks)
        except (Conflict,NotFound) as exc:
            return str(exc)
        return None

    def delivery_receipt(self, pid, conversation, ident, node_id, approval_sha256, *, archive=None, archive_system=3):
        from packages.dynamic_workflow.stage_delivery import delivery_receipt

        with self.store.connect() as db:
            db.execute('BEGIN')
            run,stage,delivery = self._delivery_version(db,pid,conversation,ident,node_id,approval_sha256)
            snapshots = self._delivery_review(db,run,stage,delivery)
        return delivery_receipt(self.data_dir,run,stage,snapshots,self._latest_checks,
                                archive=archive,archive_system=archive_system)

    def _delivery_review(self, db, run, stage, delivery):
        planning_sources = [] if 'planning_sources' in delivery else None
        try:
            snapshots = self._review_snapshots(db,run,stage,delivery,planning_sources=planning_sources,
                                               verify_source_coverage=True)
        except NotFound as exc:
            raise Conflict('原交付所用的审批依据无法核对，请复核原审批。') from exc
        if planning_sources is not None and planning_sources != delivery['planning_sources']:
            raise Conflict('复用来源与交付审核时固定的凭证不一致，请重新审核。')
        return snapshots

    def delivery_observation(self, pid, conversation, ident, node_id, approval_sha256, receipt_id, *, file_id=None):
        from packages.dynamic_workflow.stage_delivery import delivery_test_results

        with self.store.connect() as db:
            db.execute('BEGIN')
            run,stage,delivery = self._delivery_version(db,pid,conversation,ident,node_id,approval_sha256)
            snapshots = self._delivery_review(db,run,stage,delivery)
            matches = [(result['approval_sha256'],result['case_id'],item.get('action_id'))
                       for result in delivery_test_results(snapshots,self._latest_checks)
                       for item in result['checks']
                       if item['receipt_id']==receipt_id and item['source']=='manual_observation']
            if len(matches)!=1:
                raise NotFound('此交付版本没有对应的人工实测回执')
            approval_sha, case_id, action_id = matches[0]
            records = [record for source,approval,kind,_,_ in snapshots
                       if kind=='testing' and source['approval_sha256']==approval_sha
                       for record in approval['verified_evidence']
                       if record.get('kind')=='manual_check' and record.get('id')==receipt_id
                       and record.get('case_id')==case_id and record.get('action_id')==action_id]
            if len(records)!=1:
                raise Conflict('原人工实测回执无法核对')
            record, = records
            if file_id is not None:
                files = [item for item in record.get('attachments',[]) if item['id']==file_id]
                if len(files)!=1:
                    raise NotFound('此实测回执没有对应的原文件')
                return read_manual_file(db,ident,files[0])
            fields = ('id','case_id','action_id','environment','observation','at','attachments')
            return {key:record[key] for key in fields if key in record}

    def delivery_planning_source(self, pid, conversation, ident, node_id, approval_sha256,
                                 used_by_approval_sha256, source_approval_sha256):
        with self.store.connect() as db:
            db.execute('BEGIN')
            run,stage,delivery = self._delivery_version(db,pid,conversation,ident,node_id,approval_sha256)
            matching = [proof['source'] for proof in delivery.get('planning_sources',[])
                        if proof['used_by']['approval_sha256']==used_by_approval_sha256
                        and proof['source']['approval_sha256']==source_approval_sha256]
            if len(matching)!=1:
                raise NotFound('这一版交付中没有对应的原审批')
            origin, = matching
            self._delivery_review(db,run,stage,delivery)
            owner, source_run_id = self._scope(db,pid,origin['stage_session_id'])
            if (owner,source_run_id)!=(run['conversation_id'],origin['run_id']):
                raise NotFound('找不到本会话内的原审批')
            source = self._run(db,pid,owner,source_run_id)
            approved,historical = self._trace_stage(db,source,origin['stage_session_id'],origin['node_id'])
            if approved['status']!='approved' or approved.get('approval_sha256')!=source_approval_sha256:
                raise NotFound('找不到所选版本的原审批')
            approval = self._approval_snapshot(db,source_run_id,approved)
            return {**self._planning_snapshot(source,approved,approval,historical),
                    'used_by_approval_sha256':used_by_approval_sha256}

    def _operation(self, db, op, checksum):
        _id(op)
        row = db.execute('SELECT * FROM stage_workflow_operations WHERE operation_id=?',(op,)).fetchone()
        if row and row['request_sha256'] != checksum:
            raise Conflict('此操作编号已绑定其他请求')
        return row

    @staticmethod
    def _record_transition(db, run, op, kind, actor, source_node, source_session, previous, *, source_approval=None):
        names = {n['id']:n['name'] for n in run['definition']['nodes']}
        active = run['active_node_id']
        target = next((s for s in run['stages'] if s['node_id']==active),None)
        receipt = {
            'operation_id':op,'kind':kind,'project_id':run['project_id'],'request_conversation_id':actor,
            'run_id':run['id'],'run_revision':run['revision'],'source_node_id':source_node,
            'source_stage_session_id':source_session,'previous':previous,
            'definition_id':run['definition']['id'],'definition_revision':run['definition']['revision'],
            'target':{'node_id':active,'stage_session_id':target['stage_session_id'],
                      'stage_name':names[active]} if target else None,
            'at':run['updated_at'],
        }
        if source_approval is not None:
            receipt['source_approval_sha256'] = source_approval
        db.execute('INSERT INTO stage_workflow_transitions VALUES (?,?,?,?)',
                   (op,run['id'],canonical(receipt),digest(receipt)))

    def transition_receipt(self, pid, actor, op):
        with self.store.connect() as db:
            db.execute('BEGIN')
            return self._read_transition_receipt(db,pid,actor,op)

    def _read_transition_receipt(self, db, pid, actor, op, *, destination=None):
        _id(op)
        owner, child = self._scope(db,pid,actor)
        receipt = _checked(db.execute('SELECT t.* FROM stage_workflow_transitions t '
            'JOIN stage_workflow_runs r ON r.id=t.run_id '
            'WHERE t.operation_id=? AND r.project_id=? AND r.conversation_id=?',(op,pid,owner)).fetchone())
        if receipt['request_conversation_id'] != actor or child and child != receipt['run_id']:
            raise NotFound('找不到此会话的原操作回执')
        if destination is not None and (receipt['kind']!='approve' or
                destination!=(receipt['run_id'],(receipt['target'] or {}).get('stage_session_id'))):
            raise NotFound('原审批不属于这个目标会话')
        run = self._run(db,pid,owner,receipt['run_id'])
        if receipt['kind']=='approve' or 'source_approval_sha256' in receipt:
            try:
                source, source_archived = self._trace_stage(db,run,receipt['source_stage_session_id'],receipt['source_node_id'])
                approval = self._read_approval_snapshot(db,run['id'],source)
                self._require_approval_decision(db,run['id'],source,approval)
                self._require_artifact_publication(db,run['id'],source,approval)
                if 'source_approval_sha256' in receipt or 'decision_operation_id' in approval:
                    if approval.get('decision_operation_id')!=op:
                        raise Conflict('回执与原阶段审批不一致')
            except UnverifiedStageResult:
                raise
            except (Conflict,NotFound) as exc:
                raise UnverifiedStageDecision('原阶段审批操作无法核对，请重新审核。') from exc
        target = receipt['target']
        historical = False
        if target is None:
            current = run['status']=='completed' and run['revision']==receipt['run_revision']
            if current and self._recheck_stages(db,run):
                return {**receipt,'target_current':False,'target_historical':False,'review_required':True}
        else:
            current = False
            session = target['stage_session_id']
            try:
                if self._scope(db,pid,session)==(owner,run['id']):
                    stage, archived = self._trace_stage(db,run,session,target['node_id'])
                    if stage['stage_session_id']==session and stage['node_id']==target['node_id']:
                        current, historical = not archived, archived
            except (Conflict,NotFound):
                pass
            if receipt['kind']=='approve' and (current or historical):
                try:
                    approval = self._approval_snapshot(db,run['id'],source,verify_provenance=False)
                    self._review_snapshots(db,run,source,approval,historical_inputs=source_archived)
                    if current:
                        node = next(item for item in run['definition']['nodes'] if item['id']==target['node_id'])
                        self._require_current_input_scope(db,run,stage,node)
                except (Conflict,NotFound):
                    return {**receipt,'target_current':False,'target_historical':False,'review_required':True}
        return {**receipt,'target_current':current,'target_historical':historical}

    def list(self, pid, conversation, *, approval_operation_id=None, approval_view='active'):
        with self.store.connect() as db:
            db.execute('BEGIN')
            owner, child = self._scope(db,pid,conversation)
            if approval_operation_id is not None:
                if not child:
                    raise NotFound('原审批必须打开确切的目标会话')
                try:
                    receipt = self._read_transition_receipt(db,pid,owner,approval_operation_id,destination=(child,conversation))
                except (UnverifiedStageDecision,UnverifiedStageResult) as exc:
                    raise ApprovalDestinationChanged(review_required=True) from exc
                if receipt.get('review_required'):
                    raise ApprovalDestinationChanged(review_required=True)
                if not receipt['target_historical' if approval_view=='historical' else 'target_current']:
                    raise ApprovalDestinationChanged()
            defs = db.execute('SELECT d.* FROM stage_workflow_definitions d '
                              'JOIN (SELECT id,max(revision) rev FROM stage_workflow_definitions '
                              'WHERE project_id=? GROUP BY id) h ON d.id=h.id AND d.revision=h.rev '
                              'WHERE d.project_id=? ORDER BY d.id',(pid,pid))
            if child:
                runs = [self._run(db,pid,owner,child)]
                if (approval_operation_id is not None and approval_view=='active' and
                        runs[0]['active_node_id']!=receipt['target']['node_id']):
                    raise ApprovalDestinationChanged()
            else:
                rows = db.execute('SELECT * FROM stage_workflow_runs WHERE conversation_id=? AND project_id=? ORDER BY rowid DESC',
                                  (owner,pid))
                runs = [self._resume_unfinished_run(_checked(row)) for row in rows]
            past = db.execute('SELECT * FROM stage_workflow_stage_history WHERE conversation_id=?',
                              (conversation,)).fetchone() if child else None
            for run in runs:
                for stage in run['stages']:
                    self._read_live_stage(db,run['id'],stage)
                self._run_view(db,run)
            historical = _checked(past) if past else None
            if historical:
                self._read_dialogue(db,child,historical)
                self._project_carried_annotations(db,runs[0],historical)
                _show_failure_origin(historical)
                if any(n['id']==past['node_id'] and n['kind']=='testing' for n in runs[0]['definition']['nodes']):
                    self._project_historical_test_evidence(db,runs[0],historical)
            improved = [row['entity_id'] for row in db.execute(
                'SELECT DISTINCT o.entity_id'+IMPROVEMENT_DESTINATIONS+' ORDER BY o.entity_id',(pid,))]
            return {'owner_conversation_id':owner,'definitions':[_default(self.data_dir), *(_checked(x) for x in defs)],
                    'improved_definition_ids':improved,'runs':runs,'historical_node_id':past['node_id'] if past else None,
                    'historical_stage':historical,
                    'historical_inputs':self._trace_inputs(db,runs[0],historical) if historical else []}

    def get(self, pid, conversation, ident):
        with self.store.connect() as db:
            db.execute('BEGIN')
            owner, child = self._scope(db,pid,conversation)
            if child and ident != child:
                raise NotFound('节点不属于此工作流')
            run = self._run(db,pid,owner,ident)
            for stage in run['stages']:
                self._read_live_stage(db,ident,stage)
            return self._run_view(db,run)

    def _read_live_stage(self, db, ident, stage):
        self._read_dialogue(db,ident,stage)
        if stage['status']=='running':
            stage['execution_state'] = ('interrupted' if not _alive(stage.get('worker')) else
                                        'stopping' if stage.get('stop_request') else 'running')

    @staticmethod
    def _archived_stages(db, ident):
        return [_checked(row) for row in db.execute(
            'SELECT * FROM stage_workflow_stage_history WHERE run_id=? ORDER BY rowid',(ident,))]

    def _trace_visibility(self, db, run):
        visible = {}
        def allowed(session):
            if session not in visible:
                try:
                    _, child = self._scope(db,run['project_id'],session)
                    visible[session] = child==run['id']
                except (Conflict,NotFound):
                    visible[session] = False
            return visible[session]
        return allowed

    def _trace_inputs(self, db, run, stage):
        from packages.dynamic_workflow.stage_coverage import StageTrace
        allowed = self._trace_visibility(db,run)
        trace = StageTrace(run,self._archived_stages(db,run['id']),digest)
        return [{key:input_stage[key] for key in ('node_id','stage_session_id','status','artifact')}
                for input_stage in trace.inputs(stage).values()
                if input_stage and allowed(input_stage['stage_session_id'])]

    @staticmethod
    def _trace_stage(db, run, conversation, node_id):
        stage = next((s for s in run['stages'] if s['node_id']==node_id and
                      s['stage_session_id']==conversation),None)
        if stage is not None:
            return stage,False
        archived = _checked(db.execute('SELECT * FROM stage_workflow_stage_history '
            'WHERE conversation_id=? AND run_id=? AND node_id=?',(conversation,run['id'],node_id)).fetchone())
        return archived,True

    def revision_difference(self, pid, conversation, ident, node_id, revision, *, group=None, row_id=None, offset=0):
        from packages.dynamic_workflow.stage_revision_diff import compare

        with self.store.connect() as db:
            db.execute('BEGIN')
            owner, child = self._scope(db,pid,conversation)
            if child!=ident:
                raise NotFound('请从成果所属阶段会话打开修订对比')
            run = self._run(db,pid,owner,ident)
            if run['revision']!=revision:
                raise Conflict('工作流记录已更新，请返回成果后重新打开对比')
            stage, _ = self._trace_stage(db,run,conversation,node_id)
            if stage['status'] not in ('review','approved') or not stage.get('artifact') or stage.get('error'):
                raise Conflict('本版尚未生成可审核成果')
            previous = next((entry['previous_session_id'] for entry in reversed(stage['log'])
                             if entry['event'] in ('revised','rework') and entry.get('previous_session_id')),None)
            if previous is None:
                raise NotFound('此阶段没有上一版成果')
            previous_owner, previous_run = self._scope(db,pid,previous)
            if previous_owner!=owner or previous_run!=ident:
                raise NotFound('上一版不属于此工作流')
            prior, archived = self._trace_stage(db,run,previous,node_id)
            if not archived or not prior.get('artifact'):
                raise NotFound('找不到上一版留存成果')
            before = self._approval_snapshot(db,ident,prior)['artifact'] if prior['status']=='approved' else prior['artifact']
            after = self._approval_snapshot(db,ident,stage)['artifact'] if stage['status']=='approved' else stage['artifact']
            result = compare(before,after,group=group,row_id=row_id,offset=offset)
            if group is not None:
                return {'fields':result}
            return {**result,'previous_status':prior['status'],'current_status':stage['status']}

    def coverage(self, pid, conversation, ident, node_id, selector, row_id):
        from packages.dynamic_workflow.stage_coverage import requirement_coverage

        with self.store.connect() as db:
            db.execute('BEGIN')
            owner, child = self._scope(db,pid,conversation)
            if child != ident:
                raise NotFound('请从需求阶段会话查看覆盖关系')
            run = self._run(db,pid,owner,ident)
            self._refresh_active_test_inputs(db,run)
            if not any(n['id']==node_id and n['kind']=='requirements' for n in run['definition']['nodes']):
                raise NotFound('此工作流中找不到该需求节点')
            stage,historical = self._trace_stage(db,run,conversation,node_id)
            visible = self._trace_visibility(db,run)
            if not historical:
                self._retain_approved_requirements(db,run,stage)
                self._pin_original_urs(db,run,stage)
                issues = self._coverage_review_issues(db,run,visible)
                review_issue = lambda trace,target:issues.get(target['node_id'])
            else:
                review_issue = lambda trace,target:self._historical_coverage_issue(db,run,target,trace=trace)
            return requirement_coverage(run,stage,selector,row_id,historical=historical,
                                        digest=digest,evidence_issues=self._evidence_issues,
                                        archives=self._archived_stages(db,ident),
                                        visible=visible,review_issue=review_issue,
                                        read_test_evidence=lambda trace,result:self._read_approved_test_evidence(
                                            db,run,result,trace=trace),
                                        read_development_evidence=lambda result:self._read_development_evidence(
                                            db,run,result))

    def coverage_overview(self, pid, conversation, ident):
        from packages.dynamic_workflow.stage_coverage import coverage_overview

        with self.store.connect() as db:
            db.execute('BEGIN')
            owner, child = self._scope(db,pid,conversation)
            if child and child!=ident:
                raise NotFound('节点不属于此工作流')
            run = self._run(db,pid,owner,ident)
            self._refresh_active_test_inputs(db,run)
            for stage,node in zip(run['stages'],run['definition']['nodes']):
                self._retain_approved_requirements(db,run,stage)
                if node['kind']=='requirements':
                    self._pin_original_urs(db,run,stage)
            visible = self._trace_visibility(db,run)
            issues = self._coverage_review_issues(db,run,visible)
            return coverage_overview(run,archives=self._archived_stages(db,ident),
                                     digest=digest,evidence_issues=self._evidence_issues,
                                     visible=visible,review_issue=lambda trace,target:issues.get(target['node_id']),
                                     read_test_evidence=lambda trace,result:self._read_approved_test_evidence(
                                         db,run,result,trace=trace),
                                     read_development_evidence=lambda result:self._read_development_evidence(
                                         db,run,result))

    def coverage_record(self, pid, conversation, ident, node_id, operation, row_id):
        with self.store.connect() as db:
            db.execute('BEGIN')
            owner, child = self._scope(db,pid,conversation)
            if child != ident:
                raise NotFound('此成果不属于所选工作流')
            run = self._run(db,pid,owner,ident)
            self._refresh_active_test_inputs(db,run)
            stage,historical = self._trace_stage(db,run,conversation,node_id)
            if stage.get('operation_id')!=operation:
                raise Conflict('目标成果已有新版本，请重读需求覆盖')
            matches = [row for row in (stage.get('artifact') or {}).get('items',[]) if row['id']==row_id]
            if len(matches)!=1:
                raise NotFound('该版本中找不到唯一的成果条目')
            if historical:
                issue = self._historical_coverage_issue(db,run,stage)
            else:
                issue = self._coverage_review_issues(db,run,self._trace_visibility(db,run)).get(node_id)
            if issue:
                stage['coverage_review_required'] = True
            if any(n['id']==node_id and n['kind']=='testing' for n in run['definition']['nodes']):
                if historical:
                    self._project_historical_test_evidence(db,run,stage)
                else:
                    self._read_approved_test_evidence(db,run,stage)
            self._read_dialogue(db,ident,stage)
            self._project_carried_annotations(db,run,stage)
            _show_failure_origin(stage)
            return {'stage':stage,'historical':historical,'inputs':self._trace_inputs(db,run,stage)}

    def _coverage_review_issues(self, db, run, visible):
        issues = self._recheck_stages(db,run,check_running=True,visible=visible)
        self._mark_test_approval_issues(run,issues)
        return {run['stages'][index]['node_id']:reason for index,reason in issues.items()}

    def _historical_coverage_issue(self, db, run, stage, *, trace=None):
        if stage['status']!='approved':
            return None
        try:
            approval = self._approval_snapshot(db,run['id'],stage)
            self._review_snapshots(db,run,stage,approval,trace=trace,historical_inputs=True)
        except UnavailableStageInput:
            return 'unavailable'
        except (Conflict,NotFound):
            return 'unverified'
        return None

    @staticmethod
    def _read_dialogue(db, ident, stage):
        for item in stage.get('dialogue', []):
            worker = item.pop('worker',None)
            if item['status']!='pending':
                continue
            late = db.execute('SELECT * FROM stage_workflow_attempts WHERE run_id=? AND node_id=? AND operation_id=?',
                              (ident,stage['node_id'],item['id'])).fetchone()
            if late:
                reply = _checked(late)
                if reply.get('kind')=='stage-dialogue' and reply.get('stage_session_id')==stage['stage_session_id']:
                    item.update(reply['outcome'])
                else:
                    item.update(status='failed',error='无法核对原咨询记录')
            elif not _alive(worker):
                item.update(status='failed',error='上一次咨询已中断')
        StageRuns._project_dialogue_versions(stage)

    def define(self, pid, conversation, op, expected, value):
        definition = _definition(value)
        ident = definition['id']
        if ident == 'default':
            raise Conflict('请复制默认工作流后保存自定义版本')
        checksum = digest(['define',pid,conversation,definition,expected])
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            self._scope(db,pid,conversation,write=True)
            old = self._operation(db,op,checksum)
            if old:
                return self._definition(db,pid,ident,old['definition_revision'])
            self._save_definition(db,pid,definition,expected,op,checksum)
        return definition

    @staticmethod
    def _save_definition(db, pid, definition, expected, operation, checksum):
        ident = definition['id']
        revision = db.execute('SELECT coalesce(max(revision),0) FROM stage_workflow_definitions WHERE project_id=? AND id=?',
                              (pid,ident)).fetchone()[0]
        if revision != expected:
            raise Conflict('工作流定义已更新，请重新打开配置')
        definition['revision'] = revision+1
        db.execute('INSERT INTO stage_workflow_definitions VALUES (?,?,?,?,?)',
                   (pid,ident,revision+1,canonical(definition),digest(definition)))
        db.execute('INSERT INTO stage_workflow_operations VALUES (?,?,?,?,1)',(operation,checksum,ident,revision+1))

    def _improvement_source(self, db, pid, conversation, ident, node_id, sha, *, write=False):
        owner, child = self._scope(db,pid,conversation,write=write)
        if child != ident:
            raise NotFound('请从经验所属的原阶段会话打开改进记录')
        run = self._run(db,pid,owner,ident)
        stage, _ = self._trace_stage(db,run,conversation,node_id)
        if stage['status']!='approved' or stage.get('approval_sha256')!=sha:
            raise NotFound('找不到这一版已审核的阶段经验')
        return run,stage,self._approval_snapshot(db,ident,stage)

    def improvements(self, pid, conversation, ident, node_id, sha):
        with self.store.connect() as db:
            db.execute('BEGIN')
            self._improvement_source(db,pid,conversation,ident,node_id,sha)
            return [_checked(row) for row in db.execute(
                'SELECT * FROM stage_workflow_improvements WHERE run_id=? AND node_id=? '
                'AND conversation_id=? AND approval_sha256=? ORDER BY rowid DESC LIMIT 40',
                (ident,node_id,conversation,sha))]

    def definition_improvements(self, pid, conversation, ident, revision, *, before=None, operation=None):
        with self.store.connect() as db:
            db.execute('BEGIN')
            self._scope(db,pid,conversation)
            definition = self._definition(db,pid,ident,revision)
            if definition['revision']!=revision:
                raise NotFound('找不到所选工作流定义版本')
            query = ('SELECT i.*,o.definition_revision'+IMPROVEMENT_DESTINATIONS+
                     ' AND o.entity_id=? AND o.definition_revision<=?')
            args = (pid,ident,revision)
            if operation is not None:
                row = db.execute(query+' AND i.operation_id=?',(*args,operation)).fetchone()
                receipt = _checked(row)
                if (receipt['definition']['id']!=ident or receipt['definition']['revision']!=row['definition_revision']
                        or receipt['operation_id']!=row['operation_id']):
                    raise Conflict('改进回执与工作流定义不一致')
                source = receipt['source']
                if any(source[key]!=row[column] for key,column in (
                        ('run_id','run_id'),('node_id','node_id'),('conversation_id','conversation_id'),
                        ('approval_sha256','approval_sha256'))):
                    raise Conflict('改进回执与原审核来源不一致')
                run, _, approval = self._improvement_source(db,pid,source['conversation_id'],source['run_id'],
                                                             source['node_id'],source['approval_sha256'])
                quotes = approval['artifact'].get(source['field'],[])
                index = source['index']
                if not 0<=index<len(quotes) or digest(quotes[index])!=source['text_sha256']:
                    raise Conflict('改进回执中的原文校验失败')
                node = next(n for n in run['definition']['nodes'] if n['id']==source['node_id'])
                historical = not any(s['stage_session_id']==source['conversation_id'] for s in run['stages'])
                return {'run_id':run['id'],'node_id':node['id'],'stage_name':node['name'],'stage_session_id':source['conversation_id'],
                        'approval_sha256':source['approval_sha256'],'approved_at':approval['at'],'historical':historical,
                        'field':source['field'],'quote':quotes[index]}

            if before is not None:
                query += ' AND o.definition_revision<?'
                args += (before,)
            limit = 20
            rows = db.execute(query+' ORDER BY o.definition_revision DESC LIMIT ?',(*args,limit+1)).fetchall()
            nodes = {node['id']:node for node in definition['nodes']}
            records = []
            for row in rows[:limit]:
                receipt = _checked(row)
                saved = receipt['definition']
                if saved['id']!=ident or saved['revision']!=row['definition_revision'] or receipt['operation_id']!=row['operation_id']:
                    raise Conflict('改进回执与工作流定义不一致')
                node = nodes.get(receipt['target_node_id'])
                state = 'node_removed'
                if node is not None:
                    present = receipt['capability_id'] in node['capabilities'][receipt['category']]
                    state = 'matches' if present==(receipt['change']=='add') else 'changed'
                fields = ('operation_id','at','target_name','category','change','capability_id')
                records.append({**{field:receipt[field] for field in fields},'revision':saved['revision'],'state':state})
            return {'records':records,'next_before':records[-1]['revision'] if len(rows)>limit else None}

    def apply_improvement(self, pid, conversation, ident, node_id, operation, request):
        from packages.dynamic_workflow.kernel_settings import selected_capabilities
        sha = request['approval_sha256']
        checksum = digest(['workflow-improvement',pid,conversation,ident,node_id,request])
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            run,stage,approval = self._improvement_source(db,pid,conversation,ident,node_id,sha,write=True)
            previous = self._operation(db,operation,checksum)
            if previous:
                receipt = _checked(db.execute('SELECT * FROM stage_workflow_improvements WHERE operation_id=?',
                                              (operation,)).fetchone())
                definition = self._definition(db,pid,previous['entity_id'],previous['definition_revision'])
                return {'receipt':receipt,'definition':definition}
            self._require_current_recorded_basis(db,run,stage)
            if issue := self._reused_plan_basis_issue(db,run,stage):
                raise Conflict(issue)
            key,index = request['source_field'],request['source_index']
            suggestions = approval['artifact'].get(key,[])
            if index>=len(suggestions):
                raise NotFound('这一版成果中找不到所选的经验或建议')
            basis = run['definition']
            definition = _definition(basis)
            target = next((node for node in definition['nodes'] if node['id']==request['target_node_id']),None)
            if target is None:
                raise NotFound('原工作流定义中找不到目标节点')
            category,change = request['category'],request['change']
            capability = _text(request['capability_id'],'能力编号',300)
            allowed = target['capabilities'][category]
            ref = None
            if change=='add':
                if capability in allowed:
                    raise Conflict('目标节点已经允许此能力')
                try:
                    _,_,_,refs = selected_capabilities(self.data_dir,{category:[capability]})
                except (ValueError,NotFound,Conflict) as exc:
                    raise Conflict('所选能力已变化或停用，请重新选择。') from exc
                ref = refs.get(category,{}).get(capability)
                if (ref or {}).get('sha256')!=request.get('capability_sha256'):
                    raise Conflict('所选能力版本已改变，请重新载入能力目录。')
                target['capabilities'][category] = _strings([*allowed,capability])
            else:
                if capability not in allowed:
                    raise Conflict('目标节点未允许此能力')
                target['capabilities'][category] = [item for item in allowed if item!=capability]
            if request['mode']=='copy':
                definition['id'] = 'wf-'+digest(['stage-improvement',operation])[:32]
                definition['name'] = _text(request.get('copy_name'),'工作流副本名称',100)
                expected = 0
            else:
                if basis['id']=='default':
                    raise Conflict('默认工作流请另存副本')
                expected = basis['revision']
            self._save_definition(db,pid,definition,expected,operation,checksum)
            receipt = {'operation_id':operation,'at':now(),
                'source':{'run_id':ident,'node_id':node_id,'conversation_id':conversation,
                          'approval_sha256':sha,'field':key,'index':index,'text_sha256':digest(suggestions[index])},
                'base_definition':{'id':basis['id'],'revision':basis['revision']},
                'definition':{'id':definition['id'],'name':definition['name'],'revision':definition['revision']},
                'target_node_id':target['id'],'target_name':target['name'],'category':category,'change':change,
                'capability_id':capability,'capability_ref':ref}
            db.execute('INSERT INTO stage_workflow_improvements VALUES (?,?,?,?,?,?,?)',
                       (operation,ident,node_id,conversation,sha,canonical(receipt),digest(receipt)))
        return {'receipt':receipt,'definition':definition}

    def _pin(self, config):
        from packages.dynamic_workflow.kernel_settings import freeze_policy
        try:
            return freeze_policy(self.data_dir,config)
        except (ValueError, RuntimeError) as exc:
            raise InvalidInput(str(exc)) from None

    def _reuse(self, context, key):
        pid, owner = context['project_id'],context['conversation_id']
        with self.store.connect() as db:
            db.execute('BEGIN')
            row = db.execute('SELECT * FROM stage_workflow_planning_reuse WHERE project_id=? AND '
                             'conversation_id=? AND input_sha256=?',(pid,owner,key)).fetchone()
            if row is None or row['source_run_id']==context['run_id']:
                return None
            source_id, node_id = row['source_run_id'], row['source_node_id']
            try:
                source = self._run(db,pid,owner,source_id)
                approval = _checked(db.execute('SELECT * FROM stage_workflow_approvals WHERE run_id=? AND '
                    'node_id=? AND sha256=?',(source_id,node_id,row['approval_sha256'])).fetchone())
                session = approval['stage_session_id']
                if self._scope(db,pid,session,write=True) != (owner, source_id):
                    return None
                stage, _ = self._trace_stage(db,source,session,node_id)
                self._require_current_recorded_basis(db,source,stage)
            except (Conflict,NotFound):
                return None
            # A revision creates a successor session. The cache still names
            # the distinct approval of the original planning input.
            if (stage['status']!='approved' or stage.get('approval_sha256')!=row['approval_sha256'] or stage.get('reused_from')
                    or stage.get('planning_input_sha256')!=key or stage['artifact']!=approval['artifact']):
                return None
            return {'artifact':approval['artifact'],'verified_evidence':[],
                    'reused_from':{'run_id':source_id,'node_id':node_id,
                                   'stage_session_id':session,'approval_sha256':row['approval_sha256']}}

    def _require_current_recorded_basis(self, db, run, stage):
        node = next(node for node in run['definition']['nodes'] if node['id']==stage['node_id'])
        if node['kind'] in ('requirements','alternatives','design') and stage['status']=='approved':
            approval = self._approval_snapshot(db,run['id'],stage)
            self._review_snapshots(db,run,stage,approval,historical_inputs=False)
            return
        if node['inputs']:
            self._review_snapshots(db,run,stage)

    def _planning_origin(self, db, destination, stage, *, write=False):
        origin = stage['reused_from']
        pid, owner, ident = destination['project_id'], destination['conversation_id'], destination['id']
        source_owner, source_child = self._scope(db,pid,origin['stage_session_id'],write=write)
        if source_owner != owner or source_child != origin['run_id'] or source_child == ident:
            raise NotFound('找不到本会话内的原审批')
        source = self._run(db,pid,owner,origin['run_id'])
        approved, historical = self._trace_stage(db,source,origin['stage_session_id'],origin['node_id'])
        if approved['status'] != 'approved' or approved.get('approval_sha256') != origin['approval_sha256']:
            raise NotFound('找不到所选版本的原审批')
        approval = self._approval_snapshot(db,source['id'],approved)
        if approval['artifact'] != stage['artifact']:
            raise Conflict('原审批与这一版复用成果不一致')
        return source,approved,approval,historical

    @staticmethod
    def _retired_by_recheck(run, stage):
        current = next(s for s in run['stages'] if s['node_id']==stage['node_id'])
        return any(entry.get('previous_session_id')==stage['stage_session_id'] and entry['event']=='revised'
                   and (entry.get('review_invalidated') is True or entry.get('message')=='按当前的上游审批重新核对')
                   for entry in current['log'])

    def _verify_approved_reuses(self, db, entries, verified, *, planning_sources=None):
        """Verify linked runs without adding their tests to the requesting run."""
        pending = [(run,stage,False) for run,stage in entries if stage.get('reused_from')]
        visiting = set()
        while pending:
            run, stage, resolved = pending.pop()
            identity = run['id'], stage['stage_session_id'], stage['approval_sha256']
            if resolved:
                visiting.remove(identity)
                verified.add(identity)
                continue
            if identity in verified:
                continue
            if identity in visiting:
                raise Conflict('复用审批的来源链存在循环引用')
            visiting.add(identity)
            pending.append((run,stage,True))
            try:
                original, approved, approval, historical = self._planning_origin(db,run,stage)
                key = stage.get('planning_input_sha256')
                if not key or approved.get('reused_from') or approved.get('planning_input_sha256') != key:
                    raise Conflict('复用输入依据不一致')
                if self._retired_by_recheck(original,approved):
                    raise Conflict('原审批已撤销并进入复核')
                snapshots = self._review_snapshots(db,original,approved,approval,historical_inputs=historical,
                                                   verify_reuse=False,verify_source_coverage=True)
                for parent, *_ in snapshots:
                    if self._retired_by_recheck(original,parent):
                        raise Conflict('原审批的上游已撤销并进入复核')
                    if parent.get('reused_from'):
                        pending.append((original,parent,False))
                if planning_sources is not None:
                    exact_stages = ('node_id','stage_session_id','approval_sha256')
                    name = next(node['name'] for node in run['definition']['nodes'] if node['id']==stage['node_id'])
                    source_name = next(node['name'] for node in original['definition']['nodes']
                                       if node['id']==approved['node_id'])
                    planning_sources.append({
                        'used_by':{'run_id':run['id'],'node_name':name,
                                   **{field:stage[field] for field in exact_stages}},
                        'source':{'run_id':original['id'],'node_name':source_name,
                                  **{field:approved[field] for field in exact_stages},
                                  'artifact_sha256':digest(approval['artifact']),
                                  'input_approvals':sorted(parent['approval_sha256'] for parent, *_ in snapshots
                                                           if parent is not approved)},
                    })
            except (Conflict,NotFound) as exc:
                name = next(node['name'] for node in run['definition']['nodes'] if node['id']==stage['node_id'])
                raise Conflict(f'「{name}」的复用来源无法核对，请重新审核。') from exc

    def _reused_plan_basis_issue(self, db, run, stage):
        if not stage.get('reused_from'):
            return
        try:
            if _execution_start(stage,stage.get('operation_id')).get('replace_unverified_plan'):
                raise Conflict('已开始按当前输入重新生成')
            original, approved, _, _ = self._planning_origin(db,run,stage,write=True)
            key = stage.get('planning_input_sha256')
            if not key or approved.get('reused_from') or approved.get('planning_input_sha256') != key:
                raise Conflict('复用输入依据不一致')
            self._require_current_recorded_basis(db,original,approved)
        except (Conflict,NotFound):
            return '复用来源需要复核。请重新生成本阶段成果。'

    def planning_source(self, pid, conversation, ident, node_id, operation):
        with self.store.connect() as db:
            db.execute('BEGIN')
            owner, child = self._scope(db,pid,conversation)
            if child != ident:
                raise NotFound('请从复用成果所属的原阶段会话打开审批依据')
            destination = self._run(db,pid,owner,ident)
            stage, _ = self._trace_stage(db,destination,conversation,node_id)
            if stage.get('operation_id') != operation:
                raise Conflict('当前成果版本已变化，请重新打开原审批')
            origin = stage.get('reused_from')
            if not origin or not stage.get('artifact') or stage['status'] not in {'review','approved','running','failed','needs_input'}:
                raise NotFound('该版本没有已保存的复用依据')
            source,approved,approval,historical = self._planning_origin(db,destination,stage)
            return {**self._planning_snapshot(source,approved,approval,historical),'operation_id':operation}

    @staticmethod
    def _planning_snapshot(run, stage, approval, historical):
        node = next(n for n in run['definition']['nodes'] if n['id']==stage['node_id'])
        sources = stage.get('source_urs') or approval.get('original_urs') or {}
        if 'source_review' in approval:
            sources = StageRuns._reviewed_source_texts(stage,approval)
        return {'run_id':run['id'],'node_id':stage['node_id'],'stage_session_id':stage['stage_session_id'],
                'approval_sha256':stage['approval_sha256'],'stage_kind':node['kind'],'stage_name':node['name'],
                'approved_at':approval['at'],'historical':historical,
                'artifact':approval['artifact'],'source_urs':sources,
                **({'source_clauses':approval['source_clauses']} if approval.get('source_clauses') else {})}

    def _activate(self, db, run, index):
        stage = run['stages'][index]
        if stage['stage_session_id']:
            run['active_node_id'] = stage['node_id']
            return
        node = run['definition']['nodes'][index]
        version = 1 + sum(entry['event'] in ('rework','revised') for entry in stage['log'])
        title = node['name'] if version == 1 else f"{node['name']} · v{version}"
        child = self.create_child(db, run['project_id'], title)
        child_id = child['conversation_ref']['id']
        db.execute('INSERT INTO stage_workflow_children VALUES (?,?,?)',(child_id,run['id'],node['id']))
        stage.update(stage_session_id=child_id,status='ready')
        stage['log'].append({'event':'activated','at':now()})
        run['active_node_id'] = node['id']

    def _save(self, db, run):
        run['revision'] += 1
        run['updated_at'] = now()
        db.execute('UPDATE stage_workflow_runs SET body=?,sha256=? WHERE id=?',(canonical(run), digest(run),run['id']))

    def start(self, pid, conversation, op, definition_id, expected_definition_revision=None):
        checksum = digest(['start',pid,conversation,definition_id,expected_definition_revision])
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            owner, child = self._scope(db,pid,conversation,write=True)
            if child:
                raise Conflict('请在所属会话中创建另一次工作流')
            old = self._operation(db,op,checksum)
            if old:
                return self._run_view(db,self._run(db,pid,owner,old['entity_id']))
            definition = self._definition(db,pid,definition_id)
            if expected_definition_revision is not None and expected_definition_revision != definition['revision']:
                raise Conflict('当前选择的工作流定义已更新')
            ident, stamp = 'wfr_'+uuid.uuid4().hex, now()
            run = {'id':ident,'contract_version':CONTRACT_VERSION,'revision':0,'status':'active','project_id':pid,'conversation_id':owner,
                   'created_at':stamp,'updated_at':stamp,'active_node_id':None,'definition':definition,
                   'stages':[{'node_id':n['id'],'stage_session_id':None,'status':'pending','artifact':None,
                              'verified_evidence':[],'questions':[],'annotations':[],'notes':[],'log':[],
                              'user_input':{},'template':None,'config':_config(n),'error':None} for n in definition['nodes']]}
            pins = {}
            for stage in run['stages']:
                key = digest(stage['config'])
                if key not in pins:
                    pins[key] = self._pin(stage['config'])
                stage['policy_pin'] = pins[key]
            db.execute('INSERT INTO stage_workflow_runs VALUES (?,?,?,?,?)',(ident,pid,owner,canonical(run),digest(run)))
            self._activate(db,run,0)
            self._save(db,run)
            db.execute('INSERT INTO stage_workflow_operations VALUES (?,?,?,NULL,1)',(op,checksum,ident))
            self._record_transition(db,run,op,'start',conversation,None,None,definition['name'])
            return run

    def save_template(self, pid, conversation, template, raw: bytes | None = None):
        _json(template, 2*1024*1024)
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            owner, _ = self._scope(db,pid,conversation,write=True)
            ident = digest(template)
            template = {**template, 'id':ident}
            if raw is not None:
                from packages.dynamic_workflow.stage_template_export import store_original
                store_original(db,pid,owner,template,raw)
            db.execute('INSERT OR IGNORE INTO stage_workflow_templates VALUES (?,?,?,?,?)',
                       (pid,owner,ident,canonical(template),digest(template)))
        return template

    def _approved(self, db, run, node, *, subjects=None, historical_inputs=None, case_outputs=None, case_displays=None):
        inputs, by_kind, evidence = {}, {}, {}
        nodes = {n['id']:n for n in run['definition']['nodes']}
        visible = self._trace_visibility(db,run) if subjects is not None else None
        for ident in node['inputs']:
            source = (next(s for s in run['stages'] if s['node_id']==ident) if historical_inputs is None
                      else historical_inputs.get(ident))
            if not source or source['status'] != 'approved' or not source.get('approval_sha256'):
                raise Conflict('节点依赖尚未完成本轮审核')
            record = self._approval_snapshot(db,run['id'],source)
            artifact = record['artifact']
            inputs[ident] = artifact
            kind = nodes[ident]['kind']
            if case_outputs is not None and kind=='requirements':
                case_outputs.extend(approved_source_output_targets(record))
            if (case_displays is not None and kind=='requirements'
                    and run.get('contract_version') in CASE_BINDING_CONTRACT_VERSIONS):
                case_displays.extend(approved_display_targets(record))
            records = record['verified_evidence']
            if node['kind']=='delivery' and kind=='testing':
                checks = {result['id'] for result in self._latest_checks(records)}
                records = [r for r in records if (r.get('kind') not in CHECK_KINDS or r['id'] in checks)
                           and (not r.get('runtime_output_check_id') or r['runtime_output_check_id'] in checks)]
            evidence.update({r['id']:r for r in records})
            if kind=='development' and visible and visible(source['stage_session_id']):
                self._collect_subjects(source,record,subjects,
                    pin_targets=run.get('contract_version') in RUNTIME_TARGET_CONTRACT_VERSIONS)
            if kind not in by_kind:
                by_kind[kind] = deepcopy(artifact)
            else:
                by_kind[kind]['items'].extend(deepcopy(artifact['items']))
                by_kind[kind]['summary'] += '\n'+artifact['summary']
        return inputs,by_kind,list(evidence.values())

    def _development_case_actions(self, db, run, stage, approved_designs):
        if not any(row.get('behavior_scenarios') for row in approved_designs.get('items', [])):
            return None
        snapshots = self._review_snapshots(db,run,stage,current_inputs=True)
        node = next(node for node in run['definition']['nodes'] if node['id']==stage['node_id'])
        direct = {source['node_id']:source for source in run['stages'] if source['node_id'] in node['inputs']}
        return self._project_development_actions({entry[0]['approval_sha256']:entry for entry in snapshots},
                                                 [direct[key] for key in node['inputs']])

    @staticmethod
    def _project_development_actions(snapshots, direct_sources):
        versions, actions = {}, {}

        def include(source):
            version = {key:source[key] for key in ('stage_session_id','approval_sha256')}
            if versions.setdefault(source['node_id'],version)!=version:
                raise Conflict('开发引用了同一节点的多个审批版本，请复核设计与用例。')

        for source in direct_sources:
            _, design, kind, parents, _ = snapshots[source['approval_sha256']]
            if kind!='design':
                continue
            rows = design['artifact']['items']
            if not any(row.get('behavior_scenarios') for row in rows):
                continue
            design_id = source['node_id']
            include(source)
            candidates = {}
            for case_source in parents:
                _, case_approval, case_kind, _, _ = snapshots[case_source['approval_sha256']]
                if case_kind!='cases':
                    continue
                for case in case_approval['artifact']['items']:
                    for action in case.get('actions',[]):
                        candidates.setdefault((case['id'],action['id']),[]).append((case_source,case,action))
            for row in rows:
                for scenario in row.get('behavior_scenarios',[]):
                    case_id, action_id = scenario['case_id'],scenario['action_id']
                    matched = candidates.get((case_id,action_id),[])
                    if len(matched)!=1:
                        raise Conflict(f'设计 {row["id"]} / {scenario["id"]} 的已审动作 '
                                       f'{case_id} / {action_id} 无法唯一核对，请复核设计与用例。')
                    case_source, case, action = matched[0]
                    include(case_source)
                    case_node_id = case_source['node_id']
                    record = actions.setdefault((case_node_id,case_id,action_id),{
                        'case_node_id':case_node_id,'case_id':case_id,'action':action,'scenarios':[]})
                    if 'preconditions' in case:
                        record['preconditions'] = case['preconditions']
                    record['scenarios'].append({'design_node_id':design_id,'design_id':row['id'],
                                                'scenario_id':scenario['id'],'requirement_id':scenario['requirement_id'],
                                                'criterion':scenario['criterion']})
        return {'input_versions':versions,'actions':list(actions.values())}

    def _development_output_issues(self, records, snapshots, direct_sources):
        from packages.dynamic_workflow.stage_workspace import development_file_checks, development_file_issues

        direct = list(direct_sources)
        approved = {}
        for source in direct:
            _, approval, kind, _, _ = snapshots[source['approval_sha256']]
            if kind=='design':
                approved[source['node_id']] = approval['artifact']
        if not any(row.get('behavior_scenarios') and planned_design_files(row)
                   for artifact in approved.values() for row in artifact['items']):
            return []
        handoff = self._project_development_actions(snapshots,direct)
        checks = development_file_checks(approved,handoff)
        evidence = DevelopmentEvidence(records)
        return [issue for ident,actions in checks.items()
                for issue in development_file_issues(self.data_dir,evidence,ident,actions)]

    @staticmethod
    def _collect_subjects(source, approval, subjects, *, pin_targets=False):
        if pin_targets:
            files = set(approval.get('implementation_subject_receipts',[]))
        else:
            refs = {ref for row in approval['artifact']['items'] if row.get('status')=='done'
                    for ref in row.get('evidence_refs',[])}
            files = {ref for record in approval['verified_evidence'] if record.get('kind')=='design_item'
                     and record['id'] in refs and record.get('status')!='failed'
                     for ref in record.get('file_refs',[])}
        for record in approval['verified_evidence']:
            if record.get('kind')!='file' or record['id'] not in files:
                continue
            path = record['path']
            identity = {'path':path,'sha256':record['sha256'],'file_receipt_id':record['id'],
                        'node_id':source['node_id'],'stage_session_id':source['stage_session_id'],
                        'approval_sha256':source['approval_sha256']}
            subjects[path] = identity if path not in subjects else None

    @staticmethod
    def _requires_runtime_target(run, node):
        return run.get('contract_version') in RUNTIME_TARGET_CONTRACT_VERSIONS and any(
            source['id'] in node['inputs'] and source['kind']=='development' for source in run['definition']['nodes'])

    @staticmethod
    def _input_versions(run, inputs):
        return {source['node_id']:{'stage_session_id':source['stage_session_id'],
                                   'approval_sha256':source['approval_sha256']}
                for source in run['stages'] if source['node_id'] in inputs}

    @staticmethod
    def _execution_input(stage, follow_ups):
        user_input = deepcopy(stage['user_input'])
        user_input.pop('original_urs',None)
        user_input.pop('user_input',None)
        if 'original_urs' in stage:
            originals = stage['original_urs']
            user_input['ur'] = '\n'.join(originals[ident] for ident in sorted(originals,key=lambda ident:int(ident[3:])))
            user_input['original_urs'] = originals.copy()
        instructions = [item['text'] for item in follow_ups if not item.get('source_id')]
        requirements = {item['source_id']:item['text'] for item in follow_ups if item.get('source_id')}
        if instructions:
            user_input['stage_follow_ups'] = instructions
        if requirements:
            user_input['stage_urs'] = requirements
        return user_input

    @staticmethod
    def _clarification_form(kind, source):
        fields = ['answer']
        if kind == 'init':
            fields.extend(('background','development_constraints','build_environment','runtime_environment',
                           'code_map','other_constraints'))
        if kind == 'requirements':
            fields.append('ur')
        return {key:' '.join(source[key].split()) for key in fields if isinstance(source.get(key),str)
                and source[key].strip()}

    def _clarification(self, stage, kind):
        questions = stage.get('questions')
        if not questions:
            return None
        log = stage['log']
        origin = next((i for i in range(len(log)-1,-1,-1) if log[i]['event']=='finished'
                       and log[i].get('questions')==questions),-1)
        operation = log[origin].get('operation_id') if origin >= 0 else None
        basis = digest([stage['stage_session_id'],operation,questions])
        recent = {event['operation_id'] for event in log[origin+1:] if origin >= 0 and event['event']=='supplement'}
        ready = [item['id'] for item in stage.get('follow_ups',[]) if not (
            item.get('processed_by') or item.get('withdrawn_at') or item.get('source_id')) and
            (item.get('clarification_basis_sha256')==basis or item['id'] in recent)]
        form_hash = digest(self._clarification_form(kind,stage['user_input']))
        retained = next((event['clarification']['input_fields'] for event in reversed(log[origin+1:])
                         if event['event']=='started' and event.get('clarification',{}).get('basis_sha256')==basis and
                         event['clarification'].get('input_sha256')==form_hash),[])
        return {'basis_sha256':basis,'question_operation_id':operation,
                'questions':questions,'follow_up_ids':ready,'recorded_input_fields':retained}

    def _resolve_clarification(self, stage, node, payload, op, clarification, before, annotation_ids):
        if not clarification:
            if 'clarification_assumption' in payload:
                raise Conflict('本次澄清已变更，请核对当前问题')
            return None
        after = self._clarification_form(node['kind'],stage['user_input'])
        changed = [key for key, value in after.items() if before.get(key)!=value]
        fields = sorted(changed or (clarification['recorded_input_fields'] if before==after else []))
        answer_ids = [] if annotation_ids else list(clarification['follow_up_ids'])
        selected = set(answer_ids)
        assumptions = [item['assumption'] for item in stage.get('follow_ups',[]) if item['id'] in selected
                       and item.get('assumption')]
        if 'clarification_assumption' in payload:
            assumption = payload['clarification_assumption']
            _fields(assumption,('basis_sha256','text'))
            if annotation_ids or assumption.get('basis_sha256')!=clarification['basis_sha256']:
                raise Conflict('本次澄清已变更，请核对当前问题')
            text = _text(assumption.get('text'),'采用的假设',1000)
            timeout = payload.get('_clarification_timeout',{})
            proposal = timeout.get('proposal')
            if proposal:
                summary = '到期采用模型假设：'+text+'\n拟定依据：'+proposal['rationale']
            else:
                summary = ('到期按假设继续：' if timeout else '按假设继续：')+text
            entry = self._follow_up_entry(stage,node,op,{'text':summary})
            entry.update(assumption=text,clarification_basis_sha256=clarification['basis_sha256'])
            stage.setdefault('follow_ups',[]).append(entry)
            answer_ids.append(entry['id'])
            assumptions.append(text)
        if not fields and not answer_ids:
            raise Conflict('请先补充本轮澄清问题，或明确记录采用的假设')
        return {'basis_sha256':clarification['basis_sha256'],'question_operation_id':clarification['question_operation_id'],
                'questions':clarification['questions'],'follow_up_ids':answer_ids,'input_fields':fields,
                'input_sha256':digest(after),'assumptions':assumptions}

    @staticmethod
    def _clarification_configuration(stage):
        return digest([stage['config'],stage.get('policy_pin'),stage['user_input'],stage.get('template')])

    def _schedule_clarification(self, db, run, index, op, payload):
        _fields(payload,('basis_sha256','wait_seconds','assumption','mode'))
        stage, node = run['stages'][index],run['definition']['nodes'][index]
        seconds = payload.get('wait_seconds')
        if type(seconds) is not int or not 60 <= seconds <= 7*24*3600:
            raise InvalidInput('等待时长须在 1 分钟至 7 天之间')
        mode = payload.get('mode','declared')
        if mode not in ('declared','model') or mode=='model' and 'assumption' in payload:
            raise InvalidInput('请选择一种到期继续方式')
        assumption = _text(payload.get('assumption'),'采用的假设',1000) if mode=='declared' else ''
        basis = self._clarification(stage,node['kind'])
        if (stage['status']!='needs_input' or not basis or
                payload.get('basis_sha256')!=basis['basis_sha256']):
            raise Conflict('请重新核对本轮澄清')
        if basis['follow_up_ids'] or basis['recorded_input_fields']:
            raise Conflict('本轮澄清已经收到补充，请先核对答复')
        if db.execute("SELECT 1 FROM stage_workflow_clarification_waits WHERE stage_session_id=? AND state='waiting'",
                      (stage['stage_session_id'],)).fetchone():
            raise Conflict('本轮已有等待计划，请先取消原计划')
        if self._pin(stage['config']) != stage.get('policy_pin'):
            raise Conflict('本步固定的内核或插件配置已变更。请先重新保存本步配置，再设置等待计划。')
        db.execute("INSERT INTO stage_workflow_clarification_waits "
                   "(id,run_id,node_id,stage_session_id,basis_sha256,configuration_sha256,due_at,assumption,state,mode) "
                   "VALUES (?,?,?,?,?,?,?,?,'waiting',?)",
                   (op,run['id'],node['id'],stage['stage_session_id'],basis['basis_sha256'],
                    self._clarification_configuration(stage),math.ceil(self.clarification_clock())+seconds,assumption,mode))

    @staticmethod
    def _finish_clarification_wait(db, stage, state, identifier=None):
        return db.execute("UPDATE stage_workflow_clarification_waits SET state=? WHERE stage_session_id=? "
                          "AND state='waiting' AND (? IS NULL OR id=?)",
                          (state,stage['stage_session_id'],identifier,identifier)).rowcount

    def next_clarification_due(self):
        with self.store.connect() as db:
            row = db.execute("SELECT due_at FROM stage_workflow_clarification_waits WHERE state='waiting' "
                             "ORDER BY due_at,id LIMIT 1").fetchone()
            return row['due_at'] if row else None

    def dispatch_due_clarification(self, stopped):
        if stopped():
            return False
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM stage_workflow_clarification_waits "
                             "WHERE state='waiting' AND due_at<=? ORDER BY due_at,id LIMIT 1",
                             (int(self.clarification_clock()),)).fetchone()
            if row is None:
                return False
            run = _checked(db.execute("SELECT * FROM stage_workflow_runs WHERE id=?",(row['run_id'],)).fetchone())
        identifier = row['id']
        try:
            if row['mode']=='model':
                revision = self._propose_at_deadline(run,row,stopped)
                if revision is None:
                    return False
            else:
                revision = run['revision']
            self.action(run['project_id'],row['stage_session_id'],row['run_id'],
                        'clarification-timeout-'+digest(identifier)[:48],
                        revision,row['node_id'],'execute',{},_timed_wait=identifier,_stopped=stopped)
        except (Conflict,NotFound,InvalidInput):
            if not stopped():
                with self.store.connect() as db:
                    db.execute("UPDATE stage_workflow_clarification_waits SET state='blocked' "
                               "WHERE id=? AND state='waiting'",(identifier,))
        return True

    def _current_clarification_wait(self, db, run, index, identifier, stopped):
        stage, node = run['stages'][index],run['definition']['nodes'][index]
        row = db.execute("SELECT * FROM stage_workflow_clarification_waits WHERE id=? AND state='waiting'",
                         (identifier,)).fetchone()
        basis = self._clarification(stage,node['kind'])
        if (stopped() or row is None or row['run_id']!=run['id'] or row['stage_session_id']!=stage['stage_session_id']
                or row['node_id']!=node['id'] or row['due_at']>self.clarification_clock()
                or run['status']!='active' or run['active_node_id']!=node['id']
                or stage['status']!='needs_input' or not basis or row['basis_sha256']!=basis['basis_sha256']
                or basis['follow_up_ids'] or basis['recorded_input_fields']
                or row['configuration_sha256']!=self._clarification_configuration(stage)
                or any(item['status'] in ('open','proposed','carried') for item in stage['annotations'])):
            raise Conflict('自动继续前的澄清依据已变更')
        return row

    def _clarification_proposal_inputs(self, db, run, index, wait):
        stage, node = run['stages'][index],run['definition']['nodes'][index]
        self._require_current_input_scope(db,run,stage,node)
        self._require_prior_stage_artifact(db,run,stage)
        if self._pending_connector_retry(db,run,stage):
            raise Conflict('原工具调用仍需人工核对')
        approved, _, _ = self._approved(db,run,node)
        data = {'basis_sha256':wait['basis_sha256'],'stage_title':node['name'],'questions':stage['questions'],
                'stage_input':stage['user_input'],'prior_artifact':stage['artifact'],'approved_inputs':approved,
                'approved_versions':self._input_versions(run,approved)}
        if len(canonical(data).encode('utf-8'))>128000:
            raise Conflict('澄清依据超出自动拟定的读取范围')
        return data

    @staticmethod
    def _validate_clarification_proposal(result, count):
        _fields(result,('assumption','rationale','question_numbers'))
        covered = result.get('question_numbers')
        if (not isinstance(covered,list) or any(type(number) is not int for number in covered)
                or sorted(covered)!=list(range(1,count+1))):
            raise InvalidInput('模型未覆盖全部澄清问题')
        return {'assumption':_text(result.get('assumption'),'模型假设',1000),
                'rationale':_text(result.get('rationale'),'拟定依据',1200),'question_numbers':sorted(covered)}

    def _propose_at_deadline(self, snapshot, wait, stopped):
        identifier = wait['id']
        pid, session = snapshot['project_id'],wait['stage_session_id']

        def load(db):
            parent, child = self._scope(db,pid,session,write=True)
            if child!=wait['run_id']:
                raise Conflict('原阶段会话已改变')
            run = self._run(db,pid,parent,child)
            index = next((i for i,item in enumerate(run['stages']) if item['node_id']==wait['node_id']),None)
            if index is None:
                raise Conflict('原澄清节点已改变')
            current = self._current_clarification_wait(db,run,index,identifier,stopped)
            return run,index,self._clarification_proposal_inputs(db,run,index,current)

        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            run,index,data = load(db)
            proposal = db.execute("SELECT * FROM stage_workflow_clarification_proposals WHERE wait_id=?",
                                  (identifier,)).fetchone()
            input_hash = digest(data)
            if proposal is not None:
                if proposal['input_sha256']!=input_hash:
                    raise Conflict('原模型拟定依据已改变')
                if proposal['body'] is not None:
                    return run['revision']
                if _alive(json.loads(proposal['worker'])):
                    return None
                raise Conflict('模型拟定中断，当前澄清仍待处理')
            db.execute("INSERT INTO stage_workflow_clarification_proposals VALUES (?,?,?,NULL,NULL)",
                       (identifier,canonical(_runtime_owner()),input_hash))
            stage = run['stages'][index]
            context = {**stage['config'],'policy_pin':stage.get('policy_pin'),'_data_dir':self.data_dir,
                       '_stop_requested':stopped,'clarification_inputs':data}
        try:
            if stopped() or self.clarification_proposer is None:
                raise Conflict('未启动模型拟定')
            reply = self._validate_clarification_proposal(self.clarification_proposer(context),len(data['questions']))
            with self.store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                run,_,current = load(db)
                if digest(current)!=input_hash:
                    raise Conflict('模型拟定期间澄清依据已改变')
                db.execute("UPDATE stage_workflow_clarification_proposals SET body=?,sha256=? WHERE wait_id=?",
                           (canonical(reply),digest(reply),identifier))
                return run['revision']
        except Exception:
            # A started provider call with an unknown outcome is never replayed.
            with self.store.connect() as db:
                db.execute("UPDATE stage_workflow_clarification_waits SET state='blocked' "
                           "WHERE id=? AND state='waiting'",(identifier,))
            return None

    def _claim_clarification_wait(self, db, run, index, identifier, stopped):
        stage = run['stages'][index]
        row = self._current_clarification_wait(db,run,index,identifier,stopped)
        timeout = {'id':identifier,'due_at':row['due_at']}
        assumption = row['assumption']
        if row['mode']=='model':
            stored = db.execute("SELECT * FROM stage_workflow_clarification_proposals WHERE wait_id=? AND body IS NOT NULL",
                                (identifier,)).fetchone()
            data = self._clarification_proposal_inputs(db,run,index,row)
            if stored is None or stored['input_sha256']!=digest(data):
                raise Conflict('模型拟定结果无法与当前澄清对应')
            proposal = _checked(stored)
            assumption = proposal['assumption']
            timeout['proposal'] = {**proposal,'input_sha256':stored['input_sha256'],'sha256':stored['sha256']}
        self._finish_clarification_wait(db,stage,'launched',identifier)
        return {'clarification_assumption':{'basis_sha256':row['basis_sha256'],'text':assumption},
                '_clarification_timeout':timeout}

    def _pending_connector_retry(self, db, run, stage):
        selected = set(stage['config']['capabilities']['mcp'])
        if not selected:
            return []
        acknowledged = {ident for event in stage['log'] if event['event']=='started'
                        for ident in event.get('connector_retry_ack', {}).get('evidence_ids', [])}
        reconciled = {record.get('reconciles_dispatch_id') for record in stage['verified_evidence']
                      if record.get('method')=='mcp_transition' and record.get('status')=='passed'}
        def pending(source):
            return [record for record in source['verified_evidence']
                    if record.get('kind') in ('connector_call','check') and record.get('status')=='unconfirmed'
                    and record.get('server') in selected and record.get('tool')
                    and record['id'] not in (reconciled if record.get('method')=='mcp_transition' else acknowledged)]

        fields = ('tool','case_id','recorded_at')
        entries = {}
        previous = {event['previous_session_id'] for event in stage['log']
                    if event['event'] in ('rework','revised') and event.get('previous_session_id')}
        if previous:
            archives = db.execute(
                "SELECT h.* FROM json_each(?) AS parent JOIN stage_workflow_stage_history h ON h.conversation_id=parent.value "
                "WHERE h.run_id=? AND h.node_id=? AND EXISTS (SELECT 1 FROM json_each(h.body,'$.verified_evidence') AS e "
                "WHERE json_extract(e.value,'$.status')='unconfirmed') ORDER BY h.rowid",
                (canonical(sorted(previous)),run['id'],stage['node_id']))
            visible = self._trace_visibility(db,run)
            for archived in archives:
                records = pending(_checked(archived))
                if not records:
                    continue
                allowed = visible(archived['conversation_id'])
                for record in records:
                    entries.setdefault(record['id'], {'id':record['id'],'server':record['server'],'previous':True,
                        **{key:record[key] for key in fields if allowed and key in record}})
        for record in pending(stage):
            entries.setdefault(record['id'], {'id':record['id'],'server':record['server'],'previous':False,
                **{key:record[key] for key in fields if key in record}})
        return list(entries.values())

    def _retain_approved_requirements(self, db, run, stage):
        if stage['status']=='approved':
            return
        pending = {item['id']:item for item in stage.get('follow_ups', [])
                   if item.get('source_id') and not item.get('committed_at')}
        if not pending:
            return
        previous = {event['previous_session_id'] for event in stage['log']
                    if event['event'] in ('rework','revised') and event.get('previous_session_id')}
        if not previous:
            return
        archives = db.execute(
            "SELECT h.* FROM json_each(?) AS parent JOIN stage_workflow_stage_history h ON h.conversation_id=parent.value "
            "WHERE h.run_id=? AND h.node_id=? AND json_extract(h.body,'$.status')='approved' ORDER BY h.rowid",
            (canonical(sorted(previous)),run['id'],stage['node_id']))
        for archived in archives:
            earlier = _checked(archived)
            # Recover historical input metadata for the new review. This does not admit the old approval.
            approved = self._approval_snapshot(db,run['id'],earlier,verify_annotation_reviews=False,verify_provenance=False)
            for source in earlier.get('follow_ups', []):
                item = pending.get(source['id'])
                if (item and source.get('processed_by') and not source.get('withdrawn_at')
                        and (source.get('source_id'),source['text'])==(item['source_id'],item['text'])):
                    item['committed_at'] = approved['at']
                    if item.get('withdrawn_at'):
                        item['superseded_withdrawal_at'] = item.pop('withdrawn_at')
                        item.pop('processed_by',None)
                    pending.pop(source['id'])
            if not pending:
                break

    def _pin_original_urs(self, db, run, stage):
        if 'original_urs' in stage or stage['status']=='approved':
            return
        sessions = [event['previous_session_id'] for event in stage['log']
                    if event['event'] in ('revised','rework') and event.get('previous_session_id')]
        if sessions:
            archive = db.execute(
                "SELECT h.* FROM json_each(?) AS parent JOIN stage_workflow_stage_history h ON h.conversation_id=parent.value "
                "WHERE h.run_id=? AND h.node_id=? AND json_extract(h.body,'$.status')='approved' ORDER BY h.rowid DESC LIMIT 1",
                (canonical(sessions),run['id'],stage['node_id'])).fetchone()
            if archive:
                prior = _checked(archive)
                approval = self._approval_snapshot(db,run['id'],prior,verify_annotation_reviews=False,verify_provenance=False)
                original = approval.get('original_urs')
                stage['original_urs'] = self._original_urs(prior) if original is None else original
                return
        originals = self._original_urs(stage)
        if source_scope_issues(originals):
            stage['original_urs'] = originals

    @staticmethod
    def _original_urs(stage):
        sources = stage.get('source_urs')
        if sources is None:
            return source_urs(stage['user_input'].get('ur'))
        return {ident:text for ident,text in sources.items() if re.fullmatch(r'UR-[0-9]+',ident)}

    def _original_ur_issue(self, stage):
        if 'original_urs' in stage and self._original_urs(stage)!=stage['original_urs']:
            return '待审成果的原始需求范围已变化，请重新执行'

    @staticmethod
    def _source_review_digest(stage, sources, artifact, clause_ids):
        inputs = [stage['stage_session_id'],stage.get('operation_id'),sources,artifact]
        if clause_ids is not None:
            inputs.append(clause_ids)
        return digest(inputs)

    @staticmethod
    def _requirements_input(stage):
        follow_ups = [item for item in stage.get('follow_ups',[]) if not item.get('withdrawn_at')]
        return StageRuns._execution_input(stage,follow_ups)

    @staticmethod
    def _reviewed_source_texts(stage, approval):
        receipt = approval.get('source_review')
        if isinstance(receipt,dict):
            candidates = ([approval['source_urs']] if 'source_urs' in approval else
                          [stage.get('source_urs'),source_urs(StageRuns._requirements_input(stage))])
            for texts in candidates:
                if (isinstance(texts,dict) and all(isinstance(key,str) and isinstance(value,str)
                        for key,value in texts.items()) and sorted(texts)==receipt.get('source_ids') and
                        StageRuns._source_review_digest(stage,texts,approval['artifact'],receipt.get('clause_ids'))
                        == receipt.get('basis_sha256')):
                    return texts
        raise UnverifiedSourceReview('原审批的需求原文与补充需求无法核对，请使用原审批记录复核。')

    @staticmethod
    def _require_source_review(stage, approval):
        if 'source_review' not in approval and 'source_review_receipt' not in stage:
            return
        texts = StageRuns._reviewed_source_texts(stage,approval)
        receipt = approval['source_review']
        clauses = approval.get('source_clauses',{})
        clause_ids = [f'{ident}#{index}' for ident,parts in sorted(clauses.items())
                      for index in range(1,len(parts)+1)]
        if (stage.get('source_review_receipt')!=receipt
                or texts!=source_urs(StageRuns._requirements_input(stage))
                or stage.get('source_urs',texts)!=texts
                or stage.get('source_clauses',{})!=clauses
                or 'clause_ids' in receipt and receipt['clause_ids']!=clause_ids):
            raise UnverifiedSourceReview('需求原文、补充需求或分项与原审批不一致，请重新核对。')

    def _legacy_requirements_need_review(self, run, stage, approval):
        inputs = self._requirements_input(stage)
        version = run.get('contract_version',LEGACY_CONTRACT_VERSION)
        if source_scope_issues(source_urs(inputs)):
            return True
        if stage.get('source_scope_clarified'):
            version = continuation_contract('requirements',version,inputs=inputs,clarified=True)
        return legacy_source_coverage_issue(stage,approval,inputs,version)

    def _source_review_basis(self, stage, version):
        sources = source_urs(self._requirements_input(stage))
        if not sources:
            return None
        review = {'source_ids':sorted(sources)}
        if version in CLAUSE_REVIEW_CONTRACT_VERSIONS:
            clauses = source_clauses(sources,version=version)
            review['clause_ids'] = [f'{ident}#{index}' for ident,parts in sorted(clauses.items())
                                    for index in range(1,len(parts)+1)]
        review['basis_sha256'] = self._source_review_digest(stage,sources,stage['artifact'],review.get('clause_ids'))
        return review

    def _confirmed_source_review(self, stage, payload, version):
        basis = self._source_review_basis(stage,version)
        if basis is None and 'source_review' not in payload:
            return None
        supplied = payload.get('source_review',{})
        _fields(supplied, ('basis_sha256','source_ids','clause_ids') if version in CLAUSE_REVIEW_CONTRACT_VERSIONS
                else ('basis_sha256','source_ids'))
        if not basis or supplied.get('basis_sha256')!=basis['basis_sha256']:
            raise Conflict('请重新核对当前版本的需求原文')
        if supplied.get('source_ids')!=basis['source_ids']:
            raise Conflict('请逐条核对全部需求原文后再提交审批')
        if 'clause_ids' in basis and supplied.get('clause_ids')!=basis['clause_ids']:
            raise Conflict('请逐项核对原文分项及对应通过标准后再提交审批')
        return basis

    @staticmethod
    def _follow_up_review_basis(stage):
        items = [item for item in stage.get('follow_ups',[]) if not item.get('source_id') and not item.get('withdrawn_at')]
        if not items or any(not item.get('processed_by') for item in items):
            return None
        evidence = [(item['id'],item['text'],item['processed_by']) for item in items]
        return {'basis_sha256':digest([stage['stage_session_id'],stage.get('operation_id'),stage['artifact'],evidence]),
                'follow_up_ids':[item['id'] for item in items]}

    def _confirmed_follow_up_review(self, stage, payload):
        basis = self._follow_up_review_basis(stage)
        if basis is None and 'follow_up_review' not in payload:
            return None
        supplied = payload.get('follow_up_review',{})
        _fields(supplied, ('basis_sha256','follow_up_ids'))
        if basis is None or supplied.get('basis_sha256')!=basis['basis_sha256']:
            raise Conflict('请针对当前成果核对补充要求。')
        if supplied.get('follow_up_ids')!=basis['follow_up_ids']:
            raise Conflict('请逐条核对全部补充要求后再提交审批。')
        return basis

    def _run_view(self, db, run):
        from packages.dynamic_workflow.stage_delivery import DeliveryTestCoverageIssue, delivery_attachment_offer

        # Response-only projection. Old evidence stays with the original attempt.
        self._refresh_active_test_inputs(db,run)
        waits = {}
        for wait in db.execute("SELECT w.id,w.stage_session_id,w.basis_sha256,w.due_at,w.assumption,w.state,w.mode,"
                               "p.wait_id IS NOT NULL AND p.body IS NULL AS proposing "
                               "FROM stage_workflow_clarification_waits w "
                               "LEFT JOIN stage_workflow_clarification_proposals p ON p.wait_id=w.id "
                               "WHERE w.rowid IN (SELECT MAX(rowid) FROM stage_workflow_clarification_waits "
                               "WHERE run_id=? GROUP BY stage_session_id)",(run['id'],)):
            waits[wait['stage_session_id']] = dict(wait)
        for index,(item,node) in enumerate(zip(run['stages'],run['definition']['nodes'])):
            _show_failure_origin(item)
            if clarification := self._clarification(item,node['kind']):
                item['clarification'] = clarification
                wait = waits.get(item['stage_session_id'])
                if wait and wait['basis_sha256']==clarification['basis_sha256']:
                    item['clarification_wait'] = {k:wait[k] for k in ('id','due_at','assumption','state')}
                    if wait['mode']=='model':
                        item['clarification_wait']['mode'] = 'model'
                        item['clarification_wait']['proposing'] = bool(wait['proposing'] and wait['state']=='waiting')
            self._project_dialogue_versions(item)
            if item['status']=='review':
                self._refresh_annotation_reviews(db,run['id'],item)
                if item.get('artifact') and not item.get('error') and (review := self._follow_up_review_basis(item)):
                    item['follow_up_review'] = review
            self._project_carried_annotations(db,run,item)
            self._retain_approved_requirements(db,run,item)
            if node['kind']=='requirements':
                self._pin_original_urs(db,run,item)
                if item['status'] != 'approved':
                    original_sources = source_urs(self._requirements_input(item))
                    if clarification := source_scope_issues(original_sources):
                        item['source_clarification_ids'] = sorted(clarification)
                        item['approval_issues'] = list(dict.fromkeys([
                            *item.get('approval_issues',[]), *source_scope_messages(clarification)
                        ]))
                if item['status']=='review' and (issue := self._original_ur_issue(item)):
                    item['approval_issues'] = [*item.get('approval_issues',[]),issue]
                if item['status']=='review' and item.get('artifact'):
                    inputs = self._requirements_input(item)
                    saved_version = run.get('contract_version',LEGACY_CONTRACT_VERSION)
                    version = continuation_contract('requirements',saved_version,inputs=inputs,
                                                    clarified=item.get('source_scope_clarified',False))
                    if version!=saved_version:
                        item['source_clauses'] = source_clauses(source_urs(inputs),version=version)
                        required = validate_artifact('requirements',item['artifact'],{},inputs=inputs,
                                                     template=item['template'],version=version)
                        item['approval_issues'] = list(dict.fromkeys([*item.get('approval_issues',[]),*required]))
                    if version in SOURCE_REVIEW_CONTRACT_VERSIONS:
                        if review := self._source_review_basis(item,version):
                            item['source_review'] = review
                    if item['node_id']==run['active_node_id'] and version in SOURCE_CLAUSE_CONTRACT_VERSIONS:
                        gaps = source_clause_gaps(item['artifact']['items'],item.get('source_clauses',{}),
                                                  item.get('approval_issues',[]),version=version)
                        if gaps:
                            item['source_clause_gaps'] = gaps
            if item['node_id']!=run['active_node_id']:
                continue
            reuse_issue = self._reused_plan_basis_issue(db,run,item)
            if reuse_issue:
                item['reuse_basis_issue'] = True
            if item['status'] not in ('ready','needs_input','review','failed'):
                continue
            try:
                self._require_prior_stage_artifact(db,run,item)
            except UnverifiedStageResult as exc:
                item['prior_artifact_issue'] = str(exc)
            issue = None
            reviewing = item['status']=='review' and item.get('artifact') and not item.get('error')
            if reviewing and node['kind']!='delivery':
                try:
                    self._require_current_input_scope(db,run,item,node,recorded=True)
                except Conflict as exc:
                    issue = str(exc)
            if not reviewing or issue or node['kind']=='delivery':
                try:
                    self._require_current_input_scope(db,run,item,node)
                except UnavailableStageInput as exc:
                    issue = str(exc)
                    item['input_scope_issue'] = {'message':issue,'source_name':exc.source_name}
                except AmbiguousStageInput as exc:
                    issue = str(exc)
                    item['input_scope_issue'] = {'message':issue,'ambiguous_item':exc.ambiguous_item}
                except DeliveryTestCoverageIssue as exc:
                    issue = str(exc)
                    gaps = self._delivery_test_gaps(db,run,exc)
                    item['input_scope_issue'] = {'message':issue,'delivery_test_gap':gaps[0],'delivery_test_gaps':gaps}
                    if offer := delivery_attachment_offer(run,item,exc.scope,gaps):
                        item['input_scope_issue']['delivery_test_attachment'] = offer
                except Conflict as exc:
                    issue = str(exc)
                    item['input_scope_issue'] = {'message':issue}
            if reviewing:
                revalidates_observations = (node['kind'] in ('cases','design')
                                            and run.get('contract_version') in MCP_PROJECTION_CONTRACT_VERSIONS)
                if not issue and (node['kind']=='development' or revalidates_observations):
                    item['approval_issues'] = self._issues(db,run,index)
                elif node['kind'] in ('alternatives','design'):
                    detail_issues = planning_detail_issues(node['kind'],item['artifact']['items'])
                    item['approval_issues'] = list(dict.fromkeys([*item.get('approval_issues',[]),*detail_issues]))
                try:
                    self._require_artifact_publication(db,run['id'],item)
                except UnverifiedStageResult as exc:
                    item.pop('test_verdicts',None)
                    item['approval_issues'] = [*item.get('approval_issues',[]),str(exc)]
                if any(a['status']=='carried' for a in item['annotations']):
                    item['approval_issues'] = [*item.get('approval_issues',[]),'请在「审核批注」重新定位或撤回原批注']
                if reuse_issue:
                    item['approval_issues'] = [*item.get('approval_issues',[]),reuse_issue]
                if not issue and node['kind']=='delivery':
                    issue = self._delivery_basis_issue(db,run,item)
                    if not issue and (item.get('delivery_requirements_operation')!=item['operation_id'] or
                                      item.get('delivery_test_scope_operation')!=item['operation_id']):
                        checked = self._issues(db,run,index)
                        item['approval_issues'] = list(dict.fromkeys([*item.get('approval_issues',[]),*checked]))
                if issue:
                    item.pop('test_verdicts',None)
                    item['approval_issues'] = [*item.get('approval_issues',[]),issue]
        stage = next((item for item in run['stages'] if item['node_id']==run['active_node_id']),None)
        if stage and stage['status'] in ('ready','needs_input','review','failed'):
            pending = self._pending_connector_retry(db,run,stage)
            if pending:
                stage['connector_retry'] = {'operation_id':stage.get('operation_id'),'evidence':pending}
        recheck_details = {}
        if affected := self._recheck_stages(db,run,details=recheck_details):
            nodes = run['definition']['nodes']
            if run['status']=='completed':
                run['status'] = 'needs_recheck'
            run.update(approval_recheck_sha256=self._recheck_digest(run,affected,recheck_details),approval_recheck=[
                {'node_id':nodes[i]['id'],'name':nodes[i]['name'],'reason':reason,
                 **({'delivery_issue':recheck_details[i]} if i in recheck_details else {})}
                for i,reason in affected.items()
            ])
            self._mark_test_approval_issues(run,affected)
            for index, reason in affected.items():
                if reason=='reuse_unverified':
                    run['stages'][index]['reuse_basis_issue'] = True
        for item,node in zip(run['stages'],run['definition']['nodes']):
            if node['kind']=='testing':
                self._read_approved_test_evidence(db,run,item)
        return run

    def _prepare(self, db, run, index, payload, op):
        _fields(payload, ('user_input','template','annotation_ids','connector_retry_ack','clarification_assumption',
                          '_clarification_timeout'))
        stage, node = run['stages'][index],run['definition']['nodes'][index]
        clarification = self._clarification(stage,node['kind'])
        preceding_form = self._clarification_form(node['kind'],stage['user_input']) if clarification else {}
        self._retain_approved_requirements(db,run,stage)
        if node['kind']=='requirements':
            self._pin_original_urs(db,run,stage)
        pending = {record['id'] for record in self._pending_connector_retry(db,run,stage)}
        acknowledgement = None
        if pending or 'connector_retry_ack' in payload:
            supplied = payload.get('connector_retry_ack', {})
            _fields(supplied, ('operation_id','evidence_ids'))
            evidence_ids = _strings(supplied.get('evidence_ids', []),limit=4096)
            if (not pending or 'operation_id' not in supplied or supplied['operation_id'] != stage.get('operation_id')
                    or set(evidence_ids) != pending):
                raise Conflict('请核对当前阶段未确认的连接器调用后，再确认执行')
            acknowledgement = {'operation_id':stage.get('operation_id'),'evidence_ids':sorted(pending)}
        additions = payload.get('user_input', {})
        if not isinstance(additions, dict):
            raise InvalidInput('阶段输入需要是表单字段')
        reserved = {'user_input','original_urs','stage_urs','stage_follow_ups'}
        if node['kind']=='requirements':
            reserved.add('source_clauses')
        if node['kind']=='development' and 'approved_case_handoff' in additions:
            raise InvalidInput('已审动作由当前审核版本确定，请从用例或设计阶段修改。')
        if additions.keys() & reserved:
            raise InvalidInput('请从阶段对话提交新增需求或说明')
        if 'original_urs' in stage and 'ur' in additions:
            lines = list(source_urs(additions['ur']).values())
            original = stage['original_urs']
            if not isinstance(additions['ur'],str) or lines != [original[ident] for ident in sorted(original,key=lambda ident:int(ident[3:]))]:
                raise Conflict('已审核的原始需求需要逐条确认变更')
            additions = {key:value for key,value in additions.items() if key!='ur'}
        stage['user_input'] = _json({**stage['user_input'], **additions})
        if node['kind']=='requirements' and 'original_urs' not in stage:
            originals = source_urs(stage['user_input'].get('ur'))
            if source_scope_issues(originals):
                # Preserve the triggering wording before asking a human to change it.
                stage['original_urs'] = originals
        if 'template' in payload:
            template = payload['template']
            if template is not None:
                if not isinstance(template,dict) or not isinstance(template.get('id'),str):
                    raise InvalidInput('请选择已解析的模板')
                template = _checked(db.execute('SELECT * FROM stage_workflow_templates WHERE project_id=? '
                    'AND conversation_id=? AND id=?',(run['project_id'],run['conversation_id'],template['id'])).fetchone())
            stage['template'] = template
        ids = _strings(payload.get('annotation_ids',[]))
        answer = self._resolve_clarification(stage,node,payload,op,clarification,preceding_form,ids)
        annotations = [a for a in stage['annotations'] if a['id'] in ids and a['status'] in ('open','proposed')]
        if len(annotations) != len(ids):
            raise Conflict('选中的批注已变化')
        replace_unverified_plan = bool(stage.get('require_new_plan') or self._reused_plan_basis_issue(db,run,stage))
        discard_prior = replace_unverified_plan
        try:
            self._require_prior_stage_artifact(db,run,stage)
        except UnverifiedStageResult:
            discard_prior = True
        for annotation in annotations:
            if annotation['status']=='proposed':
                annotation['status'] = 'open'
                annotation.pop('resolution_sha256')
        subjects = {} if node['kind']=='testing' else None
        case_outputs = [] if node['kind']=='cases' else None
        case_displays = [] if node['kind']=='cases' else None
        inputs,by_kind,evidence = self._approved(db,run,node,subjects=subjects,case_outputs=case_outputs,case_displays=case_displays)
        basis = None
        discard_rework = False
        if stage.get('rework_basis'):
            try:
                basis = self._inherited_stage_approval(db,run,stage)
            except UnverifiedStageResult:
                discard_rework = True
                discard_prior = True
                from packages.dynamic_workflow.stage_workspace import development_receipt_origins, stage_scope
                scope = stage_scope(run['project_id'],run['id'],stage['stage_session_id'])
                prior = {record['id']:record for record in stage['verified_evidence']}
                origins = development_receipt_origins(self.data_dir,prior)
                stage['verified_evidence'] = [record for ident,record in prior.items()
                    if record.get('kind') not in ('file','build','design_item') or
                    ident in origins and origins[ident][0]==scope]
            else:
                evidence = [*evidence,*basis['verified_evidence']]
        if discard_prior and ids:
            raise Conflict('旧稿的原执行结果无法核对，请先重新生成，批注会保留。')
        if discard_prior:
            for item in stage.get('follow_ups',[]):
                item.pop('processed_by',None)
        follow_ups = [item for item in stage.get('follow_ups', [])
                      if not item.get('withdrawn_at') and (not ids or item.get('processed_by'))]
        user_input = self._execution_input(stage,follow_ups)
        version = continuation_contract(node['kind'],run.get('contract_version',LEGACY_CONTRACT_VERSION),
                                        inputs=user_input,approved=by_kind,clarified=stage.get('source_scope_clarified',False))
        input_versions = self._input_versions(run, inputs)
        prior_evidence = [] if discard_prior else stage['verified_evidence']
        if node['kind']=='testing':
            prior_evidence = self._current_test_records(db,run,stage,inputs,by_kind.get('cases',{}).get('items',[]),
                                                       pinned=input_versions)
        context = {**stage['config'],'run_id':run['id'],'node_id':node['id'],'kind':node['kind'],
                   'project_id':run['project_id'],'conversation_id':run['conversation_id'],
                   'stage_session_id':stage['stage_session_id'],'operation_id':op,'inputs':inputs,
                   'contract_version':version,
                   'approved_by_kind':by_kind,'approved_evidence':evidence,'prior_evidence':prior_evidence,'instructions':node['instructions'],
                   'user_input':user_input,'template':stage['template'],'annotations':annotations,
                   'prior_artifact':None if discard_prior else stage['artifact'],
                   'rework_request':stage.get('rework_request'),'policy_pin':stage['policy_pin'],'_data_dir':self.data_dir}
        if case_outputs:
            context['source_output_targets'] = case_outputs
        if case_displays:
            context['source_display_targets'] = case_displays
        if node['kind']=='development':
            handoff = self._development_case_actions(db,run,stage,by_kind.get('design',{}))
            if handoff is not None:
                context['approved_case_handoff'] = handoff
        if replace_unverified_plan:
            context['replace_unverified_plan'] = True
        if discard_prior:
            context['discard_unverified_prior'] = True
        if subjects:
            context['approved_subjects'] = subjects
        if node['kind']=='testing':
            from packages.dynamic_workflow.stage_workspace import stage_scope
            context['_prior_test_operations'] = self._test_operations(
                stage,input_versions,{key:digest(value) for key,value in inputs.items()})
            context['prior_device_scopes'] = sorted({
                stage_scope(run['project_id'],run['id'],event['previous_session_id'])
                for event in stage['log'] if event['event'] in ('rework','revised') and event.get('previous_session_id')
            })
            output_paths = {output['path'] for case in by_kind.get('cases',{}).get('items',[])
                            for action in case.get('actions',[]) for output in action.get('output_files',[])}
            if output_paths:
                snapshots = self._review_snapshots(db,run,stage,current_inputs=True)
                context['retained_runtime_paths'] = sorted({
                    path for _,approval,kind,_,_ in snapshots if kind=='requirements'
                    for requirement in approval['artifact']['items'] for path in requirement.get('delivery_paths',[])
                    if path in output_paths
                })
        if node['kind']=='testing' and self._requires_runtime_target(run,node):
            context['require_runtime_target'] = True
        if node['kind']=='delivery':
            from packages.dynamic_workflow.stage_delivery import (
                delivery_requirements, delivery_test_checks, runtime_output_origins, scope_runtime_delivery_evidence,
            )
            from packages.dynamic_workflow.stage_release_replay import bound_release_checks, replay_case_bindings
            snapshots = self._review_snapshots(db,run,stage,current_inputs=True,verify_reuse=False)
            checks = delivery_test_checks(snapshots,self._latest_checks)
            context['delivery_test_checks'] = checks
            origins = runtime_output_origins(delivery_requirements(snapshots),snapshots,self._latest_checks,
                                            run.get('contract_version'))
            if origins:
                context['approved_evidence'] = scope_runtime_delivery_evidence(context['approved_evidence'],origins)
            if bound_release_checks(checks):
                context['delivery_replay_cases'] = replay_case_bindings(snapshots,self._latest_checks)
        if not discard_prior and context['contract_version'] in TRACE_CONTRACT_VERSIONS:
            feedback = stage.get('approval_issues',[])
            if node['kind']=='testing' and stage['status']=='review' and stage.get('artifact') and not stage.get('error'):
                feedback = self._testing_issues(run,node,stage,stage['artifact'],by_kind,evidence,subjects,prior_evidence,
                                                version=version,inputs=user_input)
            if feedback:
                context['approval_feedback'] = feedback
        context['_follow_up_ids'] = {item['id'] for item in follow_ups if not item.get('processed_by')}
        context['_database'] = str(self.store.database)
        context['_owner'] = _runtime_owner()
        stage.update(status='running',error=None,operation_id=op,worker=context['_owner'])
        started = {'event':'started','at':now(),'operation_id':op,'kernel':context['kernel'],'annotation_ids':ids,
                   'artifact_publication_required':True,
                   'follow_up_ids':sorted(context['_follow_up_ids']),
                   'inputs':{k:digest(v) for k,v in inputs.items()},'input_versions':input_versions,
                   'config_sha256':digest(stage['config'])}
        if answer:
            if '_clarification_timeout' in payload:
                answer['timeout'] = payload['_clarification_timeout']
            context['clarification'] = started['clarification'] = answer
        if handoff := context.get('approved_case_handoff'):
            started['approved_case_handoff'] = {
                'sha256':digest(handoff),'input_versions':handoff['input_versions'],'actions':len(handoff['actions'])}
        if replace_unverified_plan:
            started['replace_unverified_plan'] = True
        if discard_prior:
            started['discard_unverified_prior'] = True
        if acknowledgement:
            started['connector_retry_ack'] = acknowledgement
            context['connector_retry_ack'] = acknowledgement
        # Freeze only the data used to publish a response. The approval
        # snapshots themselves are reopened and checked at publication.
        terminal = {field:context[field] for field in ('kind','kernel','contract_version','policy_pin','user_input',
                    'replace_unverified_plan','connector_retry_ack','clarification') if field in context}
        if 'approved_case_handoff' in started:
            terminal['approved_case_handoff_sha256'] = started['approved_case_handoff']['sha256']
        if context['prior_artifact'] is not None:
            terminal['prior_artifact_sha256'] = digest(context['prior_artifact'])
        if basis is not None:
            terminal['used_rework_basis'] = stage['rework_basis']
        if discard_rework:
            terminal['discard_rework_basis'] = True
        terminal.update(annotations=[{'id':a['id'],'target':a['target']} for a in annotations],
                        _follow_up_ids=started['follow_up_ids'],
                        input_sha256=digest({field:context[field] for field in (
                            'instructions','inputs','user_input','template','annotations','prior_artifact',
                            'clarification') if field in context}))
        context['_terminal'] = json.loads(canonical(terminal))
        started['result_context_sha256'] = digest(context['_terminal'])
        stage['log'].append(started)
        return context

    def _progress(self, ident, op, node_id, completed, total, message):
        if (type(total) is not int or type(completed) is not int or
                not 0 <= completed <= total or total < 1):
            raise ValueError('无效的执行进度')
        event = {'completed':completed,'total':total,'message':_text(message,'进度',500),'at':now()}
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            run = _checked(db.execute('SELECT * FROM stage_workflow_runs WHERE id=?',(ident,)).fetchone())
            stage = next(s for s in run['stages'] if s['node_id'] == node_id)
            if stage.get('operation_id') != op or stage['status'] != 'running':
                raise Conflict('原阶段执行已结束')
            stage['progress'] = event
            stage['log'].append({'event':'progress','operation_id':op,**event})
            self._save(db,run)

    def _stop_requested(self, ident, op):
        with self.store.connect() as db:
            return db.execute("SELECT 1 FROM stage_workflow_runs r, json_each(r.body,'$.stages') s "
                "WHERE r.id=? AND json_extract(s.value,'$.operation_id')=? "
                "AND json_type(s.value,'$.stop_request')='object'",(ident,op)).fetchone() is not None

    @staticmethod
    def _execution_evidence(context):
        from packages.dynamic_workflow.stage_workspace import operation_receipts
        try:
            return {'verified_evidence':operation_receipts(context)}
        except (OSError, RuntimeError, sqlite3.Error):
            return {}

    @staticmethod
    def _approved_records(stage, upstream=()):
        files = {(r['path'],r['sha256']) for r in stage['artifact']['items'] if 'path' in r and 'sha256' in r}
        delivered = [r for r in upstream if r.get('kind')=='file' and (r['path'],r['sha256']) in files]
        refs = {ref for item in stage['artifact']['items'] for ref in item.get('evidence_refs',[])}
        design_ids = {ident for row in stage['artifact']['items'] for ident in row.get('design_ids',[])}
        builds = {r['design_id']:r for r in stage['verified_evidence'] if r.get('kind')=='build'}
        for ident in design_ids:
            if ident in builds:
                refs.add(builds[ident]['id'])
        for record in stage['verified_evidence']:
            if record['id'] in refs and record.get('kind') == 'design_item':
                refs.update(record.get('file_refs',[]))
        retained_outputs = {record['id'] for record in stage['verified_evidence'] if
                            record.get('kind')=='file' and record.get('runtime_output_check_id') in refs}
        # The audit ledger retains drafts. Other stages see only versions that
        # belong to the reviewed items, including the files those items close.
        return [*delivered, *(r for r in stage['verified_evidence'] if r['id'] in refs or r['id'] in retained_outputs or
                              r.get('kind')=='file' and (r['path'],r['sha256']) in files)]

    def _unverified_development_records(self, db, run, stage, selected, *, pending=None):
        from packages.dynamic_workflow.stage_workspace import development_receipt_origins, stage_scope

        records = {record['id']:record for record in selected
                   if record.get('kind') in ('design_item','build','file')}
        origins = development_receipt_origins(self.data_dir,records)
        unverified = set(records)
        inherited = set(origins)
        current = stage
        node_id = stage['node_id']
        visible = self._trace_visibility(db,run)
        seen = set()
        while inherited:
            session = current['stage_session_id']
            if session in seen or not visible(session):
                break
            seen.add(session)
            scope = stage_scope(run['project_id'],run['id'],session)
            operations = defaultdict(set)
            for ident in inherited:
                origin, operation = origins[ident]
                if origin == scope:
                    operations[operation].add(ident)
            finished = {event.get('operation_id'):event.get('attempt_sha256')
                        for event in current['log'] if event['event']=='finished'}
            for operation, idents in operations.items():
                if not _execution_start(current,operation):
                    continue
                if current is stage and operation == pending:
                    # The current result and its attempt are persisted together.
                    unverified.difference_update(idents)
                    continue
                row = db.execute('SELECT * FROM stage_workflow_attempts WHERE run_id=? AND node_id=? AND operation_id=?',
                                 (run['id'],node_id,operation)).fetchone()
                if row is None or (finished.get(operation) and finished[operation]!=row['sha256']):
                    continue
                try:
                    attempt = _checked(row)
                except (Conflict,NotFound,ValueError):
                    continue
                if (isinstance(attempt,dict) and attempt.get('stage_session_id')==session
                        and attempt.get('operation_id')==operation and attempt.get('node_id')==node_id):
                    evidence = attempt.get('verified_evidence')
                    if isinstance(evidence,list):
                        unverified.difference_update(record['id'] for record in evidence if isinstance(record,dict)
                                                     and isinstance(record.get('id'),str) and record['id'] in idents
                                                     and canonical(record)==canonical(records[record['id']]))
            inherited &= unverified
            if not inherited or not (basis := current.get('rework_basis')):
                break
            transition = next((event for event in reversed(current['log']) if event.get('previous_session_id')),None)
            if not transition:
                break
            try:
                previous, archived = self._trace_stage(db,run,transition['previous_session_id'],node_id)
                if not archived or previous['status']!='approved' or previous.get('approval_sha256')!=basis:
                    break
                approval = self._approval_snapshot(db,run['id'],previous)
            except (Conflict,NotFound,ValueError):
                break
            inherited = {record['id'] for record in approval['verified_evidence']
                         if record['id'] in inherited and canonical(record)==canonical(records[record['id']])}
            current = previous
        return [record for record in records.values() if record['id'] in unverified]

    def _development_record_issues(self, db, run, stage, records, *, pending=None):
        missing = self._unverified_development_records(db,run,stage,records,pending=pending)
        if not missing:
            return []
        designs_by_file = defaultdict(set)
        for record in records:
            if record.get('kind') in ('design_item','build'):
                for ref in record.get('file_refs',[]):
                    designs_by_file[ref].add(record['design_id'])
        issues = []
        for record in missing:
            if record['kind']=='file':
                designs = '、'.join(sorted(designs_by_file[record['id']]))
                detail = f"{designs} 实现文件「{record['path']}」".strip()
            else:
                label = '构建回执' if record['kind']=='build' else '设计项完成回执'
                detail = f"{record['design_id']} {label}"
            issues.append(f'{detail}的原开发证据无法核对，请恢复原回执或重新执行并审核。')
        return issues

    def _require_approved_development(self, db, run, stage, approval):
        records = approval['verified_evidence']
        if issues := self._development_record_issues(db,run,stage,records):
            raise Conflict('；'.join(issues)[:1200])
        if 'repair_evidence' in approval:
            request = stage.get('rework_request',{})
            proofs, issues = self._verify_rework(db,run,request,records)
            if issues or proofs!=approval['repair_evidence']:
                raise Conflict('返工审批所用的原失败及修复回执无法核对。')

    def _verify_rework(self, db, run, request, records):
        if not request.get('repair_targets'):
            return [],[]
        if not self._trace_visibility(db,run)(request['from_session_id']):
            return [],['返工引用的原测试会话暂不可读取，请恢复原会话后再审核。']
        from packages.dynamic_workflow.stage_repair_evidence import verify_repair
        try:
            return verify_repair(self.data_dir,run['project_id'],run['id'],request,records)
        except (sqlite3.Error,OSError,ValueError):
            return [],['原失败用例或修复后的文件回执无法核对。']

    def _read_development_evidence(self, db, run, stage):
        if stage['status']=='approved':
            try:
                records = self._approval_snapshot(db,run['id'],stage)['verified_evidence']
            except (Conflict,NotFound):
                return [],set()
            selected = records
        else:
            records = stage['verified_evidence']
            selected = self._approved_records(stage)
        invalid = {record['id'] for record in self._unverified_development_records(db,run,stage,selected)}
        return records,invalid

    @staticmethod
    def _latest_checks(records):
        checks = {check_identity(record): record for record in records
                  if record.get('kind') in CHECK_KINDS}
        return list(checks.values())

    @staticmethod
    def _manual_only_cases(cases):
        return bool(cases) and all(
            case.get('actions') and all(action['method']==MANUAL_METHOD for action in case['actions'])
            for case in cases)

    @staticmethod
    def _test_operations(stage, pinned, digests, legacy_matches=None):
        operations = []
        for event in stage['log']:
            if event['event']!='started' or not event.get('operation_id') or event.get('inputs')!=digests:
                continue
            if 'input_versions' in event:
                matches = event['input_versions']==pinned
            else:
                matches = legacy_matches and legacy_matches(event)
            if matches:
                operations.append(event['operation_id'])
        return operations

    def _verified_automatic_checks(self, run, stage, checks, pinned, digests, *, cases, legacy_matches=None):
        from packages.dynamic_workflow.stage_workspace import stage_scope, verified_check_receipts

        if not checks:
            return set()
        operations = self._test_operations(stage,pinned,digests,legacy_matches)
        scope = stage_scope(run['project_id'],run['id'],stage['stage_session_id'])
        return verified_check_receipts(self.data_dir,scope,checks,operations,require_latest=True,cases=cases)

    @staticmethod
    def _manual_event_matches(event, record):
        if any(event.get(key)!=record.get(key) for key in ('at','case_id','action_id','status')):
            return False
        if 'receipt_id' in event or 'receipt_sha256' in event:
            return event.get('receipt_id')==record['id'] and event.get('receipt_sha256')==digest(record)
        return True

    def _invalid_manual_checks(self, db, run, stage, checks, pinned):
        if not checks:
            return []
        originals, by_operation, events = defaultdict(list), defaultdict(list), defaultdict(list)
        latest_records, latest_events = {}, {}
        session = stage['stage_session_id']
        for record in stage['verified_evidence']:
            if isinstance(record,dict) and record.get('kind')=='manual_check':
                originals[record.get('id')].append(record)
                if record.get('stage_session_id')==session:
                    by_operation[record.get('operation_id')].append(record)
                    if record.get('input_versions')==pinned:
                        latest_records[record.get('case_id'),record.get('action_id')] = record
        for event in reversed(stage['log']):
            if event['event']=='activated':
                break
            if event['event']!='manual_check_recorded':
                continue
            operation = event.get('operation_id')
            events[operation].append(event)
            event_inputs = event.get('input_versions')
            if event_inputs is None:
                candidates = by_operation.get(operation,[])
                if len(candidates)==1 and self._manual_event_matches(event,candidates[0]):
                    event_inputs = candidates[0].get('input_versions')
            # An unscoped legacy event cannot attest a pass. It can supersede one.
            if event_inputs is None or event_inputs==pinned:
                latest_events.setdefault((event.get('case_id'),event.get('action_id')),event)
        latest_commits = {(row['case_id'],row['action_id']):row for row in db.execute(
            'SELECT * FROM stage_workflow_manual_observations '
            'WHERE run_id=? AND stage_session_id=? AND input_sha256=? ORDER BY sequence',
            (run['id'],session,digest(pinned)))}
        operations = sorted({record['operation_id'] for record in checks
                             if isinstance(record.get('operation_id'),str) and record['operation_id']})
        saved = {row[0] for row in db.execute(
            'SELECT operation_id FROM stage_workflow_operations WHERE entity_id=? AND completed=1 '
            'AND operation_id IN (SELECT value FROM json_each(?))',(run['id'],canonical(operations)))}

        invalid, checked_files, checked_firmware = [], {}, {}
        for record in checks:
            operation = record.get('operation_id')
            matches = events.get(operation,[]) if isinstance(operation,str) and operation in saved else []
            pair = record.get('case_id'),record.get('action_id')
            if (len(matches)!=1 or originals.get(record['id'])!=[record] or
                    record.get('stage_session_id')!=session or record.get('input_versions')!=pinned or
                    latest_records.get(pair)!=record or latest_events.get(pair) is not matches[0]):
                invalid.append(record)
                continue
            event, = matches
            committed = latest_commits.get(pair)
            if (not record.get('at') or not self._manual_event_matches(event,record) or
                    (committed is None and 'input_versions' in event) or
                    (committed is not None and (committed['operation_id']!=operation or
                                               committed['receipt_sha256']!=digest(record))) or
                    not manual_files_intact(db,run['id'],record.get('attachments',[]),checked_files)):
                invalid.append(record)
            elif not self._bench_firmware_intact(db,run,record.get('bench'),pinned,checked_firmware):
                invalid.append({**record,'invalid_firmware':True})
        return invalid

    def _require_approved_test_receipts(self, db, run, stage, approval, parents, load_trace, *, unverified=None):
        evidence = approval['verified_evidence']
        if any(not isinstance(record,dict) or not isinstance(record.get('id'),str) for record in evidence):
            raise Conflict('原测试回执格式异常，请复测并重新审核。')
        node_names = {node['id']:node['name'] for node in run['definition']['nodes']}
        case_nodes = {node['id'] for node in run['definition']['nodes'] if node['kind']=='cases'}
        cases = [row for key,parent in parents.items() if key in case_nodes for row in parent['artifact']['items']]
        artifact = approval['artifact']
        issues = testing_result_issues(artifact['items'],cases)
        if not issues:
            issues = case_receipt_issues(artifact,{'cases':{'items':cases}},evidence,
                                         require_streams=run.get('contract_version') in STREAM_CONTRACT_VERSIONS)
        if issues:
            name = node_names[stage['node_id']]
            raise Conflict(f'「{name}」的原测试覆盖不完整，请复测并重新审核。{issues[0]}')
        checks = {r['id']:r for r in evidence if r.get('kind')=='check'}
        manual = [r for r in evidence if r.get('kind')=='manual_check']
        pinned = {key:{field:source[field] for field in ('stage_session_id','approval_sha256')}
                  for key,source in parents.items()}
        invalid = self._invalid_manual_checks(db,run,stage,manual,pinned)
        if checks:
            digests = {key:digest(source['artifact']) for key,source in parents.items()}

            def legacy_matches(event):
                trace = load_trace()
                return all(trace._resolve(event,key,require_approval_time=True) is parent
                           for key,parent in parents.items())

            verified = self._verified_automatic_checks(run,stage,checks,pinned,digests,cases=cases,legacy_matches=legacy_matches)
            invalid.extend(record for ident,record in checks.items() if ident not in verified)
        if invalid and unverified is not None:
            unverified.extend(invalid)
        elif invalid:
            name = node_names[stage['node_id']]
            if any(record.get('invalid_firmware') for record in invalid):
                raise Conflict(f'「{name}」的原测试回执引用的固件无法核对。恢复原文件后可以重新核对。'
                               '更换版本时请复测并重新审核。')
            label = '原测试回执或附件' if any(record.get('kind')=='manual_check' for record in invalid) else '原测试回执'
            raise Conflict(f'「{name}」的{label}无法核对，请复测并重新审核。')

    @staticmethod
    def _test_receipt_issues(artifact, unverified, records, *, superseded=()):
        issues = {}
        for row in artifact['items']:
            case_id = row.get('case_id')
            for ref in row.get('evidence_refs',[]):
                if not case_id or ref not in unverified:
                    continue
                record = records.get(ref,{})
                action = record.get('action_id') if record.get('case_id')==case_id else None
                target = f'{case_id} / {action}' if action else case_id
                if (case_id,ref) in superseded:
                    message = f'{target} {SUITE_RESULT_UNCONFIRMED}'
                elif record.get('invalid_firmware'):
                    message = f'{target} 的关联固件无法核对，恢复原文件后可以重新核对'
                elif record.get('kind')=='manual_check':
                    detail = '原人工实测登记或附件'
                    if record.get('bench'):
                        detail = '原人工实测登记、附件或关联固件'
                    message = f'{target} 的{detail}无法核对，请按本轮上游审批重新登记'
                else:
                    message = f'{target} 有回执无法核对为本轮上游审批下的真实执行，请复测'
                warnings = issues.setdefault(case_id,[])
                if message not in warnings:
                    warnings.append(message)
        return issues

    @staticmethod
    def _flag_test_approval(stage):
        stage['test_input_issues'] = {
            row['case_id']:[f'{row["case_id"]} 的已审测试依据待复核']
            for row in (stage.get('artifact') or {}).get('items',[]) if row.get('case_id')
        }

    def _read_approved_test_evidence(self, db, run, stage, *, trace=None):
        if stage['status']!='approved':
            return stage['verified_evidence']
        records = stage['verified_evidence']
        unverified = []
        try:
            approval = self._approval_snapshot(db,run['id'],stage)
            records = approval['verified_evidence']
            self._review_snapshots(db,run,stage,approval,trace=trace,unverified_test_receipts=unverified)
        except (Conflict,NotFound):
            self._flag_test_approval(stage)
            return [record for record in records if isinstance(record,dict) and isinstance(record.get('id'),str)]
        if unverified:
            by_id = {record['id']:record for record in unverified}
            if issues := self._test_receipt_issues(stage['artifact'],by_id.keys(),by_id):
                stage['test_input_issues'] = issues
            else:
                self._flag_test_approval(stage)
        stage['test_verdicts'] = {
            row['id']: 'stale' if row['case_id'] in stage.get('test_input_issues',{}) else 'passed'
            for row in approval['artifact']['items'] if row['status']=='passed'
        }
        return records

    def _current_test_records(self, db, run, stage, inputs, cases, *, pinned=None):
        pinned = self._input_versions(run,inputs) if pinned is None else pinned
        records = stage['verified_evidence']
        checks = ({r['id']:r for r in records if r.get('kind')=='check'}
                  if not self._manual_only_cases(cases) else {})
        eligible = self._verified_automatic_checks(run,stage,checks,pinned,
                                                    {key:digest(value) for key,value in inputs.items()},cases=cases) if checks else set()
        # Losing the last observation must not turn an earlier pass into the current result.
        unverified_heads = {check_identity(record) for record in self._latest_checks(checks.values())
                            if record['id'] not in eligible}
        manual = self._latest_checks(r for r in records if r.get('kind')=='manual_check'
                                     and r.get('stage_session_id')==stage['stage_session_id']
                                     and r.get('input_versions')==pinned)
        invalid_manual = {r['id'] for r in self._invalid_manual_checks(db,run,stage,manual,pinned)}
        eligible_manual = {r['id'] for r in manual} - invalid_manual
        result = []
        for record in records:
            kind = record.get('kind')
            if kind=='check' and (record['id'] not in eligible or
                                  check_identity(record) in unverified_heads):
                continue
            if kind=='manual_check' and record['id'] not in eligible_manual:
                continue
            result.append(record)
        return result

    @staticmethod
    def _evidence_issues(kind, artifact, records, *, designs=None, test_findings=None):
        by_id = {r['id']:r for r in records}
        development = DevelopmentEvidence(records) if kind=='development' else None
        checks = StageRuns._latest_checks(records) if kind=='testing' else []
        covered_cases = {finding.case_id for finding in (test_findings or ())}
        covered_actions = {(finding.case_id,finding.action_id,finding.action_sha256) for finding in (test_findings or ())}
        # The testing review reports excluded references with their case/action in _test_input_issues.
        diagnose_missing_refs = kind!='testing' or test_findings is None
        for item in artifact['items']:
            refs = set(item.get('evidence_refs', []))
            if diagnose_missing_refs and refs - by_id.keys():
                return [f"{item['id']} 引用了未经核实的回执"]
            if kind == 'development':
                for design_id in item['design_ids']:
                    issue = development.completion_issue(design_id,refs,design=(designs or {}).get(design_id))
                    if issue:
                        return [issue]
            elif kind == 'testing':
                case_id = item['case_id']
                results = [r for r in checks if r.get('case_id') == case_id]
                if (not results and case_id not in covered_cases) or any(
                        r['id'] not in refs or not passing_check(r) for r in results
                        if (case_id,r.get('action_id'),r.get('action_sha256')) not in covered_actions):
                    return [f"{case_id} 尚缺该用例全部检查的最新通过回执"]
            elif kind == 'delivery':
                if not any(r.get('kind')=='file' and r.get('path')==item['path'] and
                           r.get('sha256')==item['sha256'] for r in records):
                    return [f"{item['id']} 尚缺对应文件及内容摘要的执行回执"]
        return []

    @staticmethod
    def _build_issues(approved, records, upstream=(), *, exact_inputs=False, visible=None):
        designs = approved.get('design',{}).get('items',[])
        recipes = {row['id']:row['build'] for row in designs if row.get('build')}
        if not recipes:
            return []
        evidence = DevelopmentEvidence(records,upstream,visible=visible)
        generated = build_output_paths(designs) if exact_inputs else None
        for ident, recipe in recipes.items():
            issue = evidence.build_issue(ident,recipe,generated=generated)
            if issue:
                return [issue]
        return []

    def _stage_files(self, run, stage, upstream):
        from packages.dynamic_workflow.stage_workspace import file_list
        return file_list({'_data_dir':self.data_dir,'project_id':run['project_id'],'run_id':run['id'],
                          'stage_session_id':stage['stage_session_id'],'approved_evidence':upstream})

    def _test_input_issues(self, run, stage, cases, upstream, subjects, records, artifact, *, superseded=()):
        evidence = TestEvidence(records,upstream,lambda:self._stage_files(run,stage,upstream),subjects,
                                require_streams=run.get('contract_version') in STREAM_CONTRACT_VERSIONS)
        issues = evidence.stale_cases(cases)
        eligible = {record['id'] for record in records}
        citations = {ref for row in artifact['items'] for ref in row.get('evidence_refs',[])}
        excluded = citations - eligible
        raw = {record['id']:record for record in stage['verified_evidence'] if record['id'] in excluded}
        for case_id,messages in self._test_receipt_issues(artifact,excluded,raw,superseded=superseded).items():
            issues.setdefault(case_id,[]).extend(messages)
        if issues:
            stage['test_input_issues'] = issues
        else:
            stage.pop('test_input_issues',None)
        return [issue for messages in issues.values() for issue in messages]

    def _project_historical_test_evidence(self, db, run, stage):
        if stage['status']=='approved':
            self._read_approved_test_evidence(db,run,stage)
        elif stage['status']=='review' and stage.get('artifact') and not stage.get('error'):
            from packages.dynamic_workflow.stage_coverage import StageTrace

            trace = StageTrace(run,self._archived_stages(db,run['id']),digest,self._trace_visibility(db,run))
            parents = trace.inputs(stage,require_approval_time=True)
            subjects = {}
            try:
                self._require_artifact_publication(db,run['id'],stage)
                self._review_snapshots(db,run,stage,trace=trace,historical_inputs=True)
                inputs,by_kind,upstream = self._approved(db,run,trace.nodes[stage['node_id']],
                                                          subjects=subjects,historical_inputs=parents)
            except (Conflict,NotFound):
                return
            pins = {key:{field:source[field] for field in ('stage_session_id','approval_sha256')}
                    for key,source in parents.items()}
            self._project_test_review(db,run,stage,inputs,by_kind,upstream,subjects,pinned=pins)

    def _test_verdicts(self, stage, cases, records, *, require_streams):
        rows = stage['artifact']['items']
        case_counts = Counter(case['id'] for case in cases)
        result_counts = Counter(row['case_id'] for row in rows)
        by_case = {case['id']:case for case in cases}
        records_by_case = defaultdict(list)
        records_by_id = {record['id']:record for record in records}
        for record in records:
            records_by_case[record.get('case_id')].append(record)
        verdicts = {}
        for row in rows:
            ident = row['case_id']
            verdict = 'unverified'
            if ident in stage.get('test_input_issues',{}):
                verdict = 'stale'
            elif case_counts[ident]==1 and result_counts[ident]==1:
                case = by_case[ident]
                relevant = records_by_case[ident] + [
                    records_by_id[ref] for ref in row['evidence_refs']
                    if ref in records_by_id and records_by_id[ref].get('case_id')!=ident
                ]
                statuses = {record['status'] for record in action_receipts(
                    case,relevant,require_streams=require_streams).values() if record}
                draft = {'items':[row]}
                if 'failed' in statuses:
                    verdict = 'failed'
                elif statuses.intersection(('blocked','unconfirmed')):
                    verdict = 'blocked'
                elif (row['status']=='passed' and not self._evidence_issues('testing',draft,relevant)
                      and not case_receipt_issues(draft,{'cases':{'items':[case]}},relevant,
                                                  require_streams=require_streams)):
                    verdict = 'passed'
                elif row['status']=='not_run' and not statuses:
                    verdict = 'not_run'
            verdicts[row['id']] = verdict
        return verdicts

    def _testing_issues(self, run, node, stage, artifact, by_kind, upstream, subjects, records, *, version, inputs):
        cases = by_kind.get('cases',{}).get('items',[])
        issues = validate_artifact('testing',artifact,by_kind,inputs=inputs,template=stage['template'],version=version)
        diagnose_receipts = not issues or TESTING_RESULT_EVIDENCE_ISSUE in issues
        if self._requires_runtime_target(run,node):
            contract = run.get('contract_version')
            issues.extend(container_target_issues(cases,{path for path,identity in subjects.items() if identity},
                require_bound_checks=contract in BOUND_SUITE_CONTRACT_VERSIONS,
                require_contrast=contract in PAIRED_SUITE_CONTRACT_VERSIONS))
        findings = case_receipt_findings(artifact,by_kind,records,
                    require_streams=run.get('contract_version') in STREAM_CONTRACT_VERSIONS) if diagnose_receipts else []
        pending_suites = {(finding.case_id,finding.action_id,finding.action_sha256)
                          for finding in findings if finding.unconfirmed_suite}
        superseded = set()
        if pending_suites:
            superseded = {(record['case_id'],record['id']) for record in stage['verified_evidence']
                          if record.get('kind')=='check' and record.get('method')=='container_suite'
                          and record.get('status')=='passed' and (
                              record.get('case_id'),record.get('action_id'),record.get('action_sha256')) in pending_suites}
        if TESTING_RESULT_EVIDENCE_ISSUE in issues:
            cases_with_findings = {finding.case_id for finding in findings}
            # A declared failure remains a blocker of its own. Only replace an
            # empty-reference summary when the missing checks are identifiable.
            if all(row['status']=='passed' and (row['evidence_refs'] or row['case_id'] in cases_with_findings)
                   for row in artifact['items']):
                issues.remove(TESTING_RESULT_EVIDENCE_ISSUE)
        if not issues:
            issues.extend(self._evidence_issues('testing',artifact,records,test_findings=findings))
        input_issues = self._test_input_issues(run,stage,cases,upstream,subjects,records,artifact,superseded=superseded)
        return list(dict.fromkeys([*input_issues,*(finding.message for finding in findings),*issues]))

    def _project_test_review(self, db, run, stage, inputs, by_kind, upstream, subjects, *, pinned=None):
        cases = by_kind.get('cases',{}).get('items',[])
        records = self._current_test_records(db,run,stage,inputs,cases,pinned=pinned)
        if stage['status']=='review' and not stage.get('error'):
            node = next(node for node in run['definition']['nodes'] if node['id']==stage['node_id'])
            follow_ups = [item for item in stage.get('follow_ups',[]) if not item.get('withdrawn_at')]
            user_input = self._execution_input(stage,follow_ups)
            version = continuation_contract('testing',run.get('contract_version',LEGACY_CONTRACT_VERSION),
                                            inputs=user_input,approved=by_kind)
            stage['approval_issues'] = self._testing_issues(run,node,stage,stage['artifact'],by_kind,upstream,
                                                            subjects,records,version=version,inputs=user_input)
            stage['test_verdicts'] = self._test_verdicts(stage,cases,records,
                require_streams=run.get('contract_version') in STREAM_CONTRACT_VERSIONS)
        else:
            prior = {issue for messages in stage.get('test_input_issues',{}).values() for issue in messages}
            current = self._test_input_issues(run,stage,cases,upstream,subjects,records,stage['artifact'])
            stage['approval_issues'] = current + [issue for issue in stage.get('approval_issues',[]) if issue not in prior]

    def _refresh_active_test_inputs(self, db, run):
        for node,stage in zip(run['definition']['nodes'],run['stages']):
            if (node['id']==run['active_node_id'] and node['kind']=='testing' and stage.get('artifact')
                    and stage['status'] in ('review','failed','needs_input')):
                subjects = {}
                try:
                    inputs,by_kind,upstream = self._approved(db,run,node,subjects=subjects)
                except (Conflict,NotFound):
                    # The current-input gate presents the invalid upstream approval.
                    return
                self._project_test_review(db,run,stage,inputs,by_kind,upstream,subjects)
                break

    def _issues(self, db, run, index, inputs=None, *, delivery_verification=None, repair_verification=None,
                candidate=None, pending=None):
        node, stage = run['definition']['nodes'][index], run['stages'][index]
        artifact = stage['artifact'] if candidate is None else candidate
        subjects = {} if node['kind']=='testing' else None
        case_outputs = [] if node['kind']=='cases' else None
        case_displays = [] if node['kind']=='cases' else None
        approved_inputs,by_kind,upstream = self._approved(db,run,node,subjects=subjects,case_outputs=case_outputs,case_displays=case_displays)
        if inputs is None:
            follow_ups = [item for item in stage.get('follow_ups', []) if not item.get('withdrawn_at')]
            inputs = self._execution_input(stage,follow_ups)
        version = continuation_contract(node['kind'],run.get('contract_version',LEGACY_CONTRACT_VERSION),
                                        inputs=inputs,approved=by_kind,clarified=stage.get('source_scope_clarified',False))
        if node['kind']=='testing':
            cases = by_kind.get('cases',{}).get('items',[])
            records = self._current_test_records(db,run,stage,approved_inputs,cases)
            return self._testing_issues(run,node,stage,artifact,by_kind,upstream,subjects,records,version=version,inputs=inputs)
        if node['kind']=='delivery':
            from packages.dynamic_workflow.stage_delivery import (
                FILE_CHECK_EVIDENCE_VERSION, delivery_requirements, delivery_test_checks, portable_file_check,
                review_delivery_members, verify_delivery_execution,
            )
            start = _execution_start(stage,pending) if pending else None
            snapshots = self._review_snapshots(db,run,stage,verify_reuse=False,execution_start=start)
            by_kind['testing'] = {'items':[row for _,approval,kind,_,_ in snapshots if kind=='testing'
                                          for row in approval['artifact']['items']]}
        issues = validate_artifact(node['kind'],artifact,by_kind,inputs=inputs,template=stage['template'],version=version)
        if not issues and case_outputs:
            issues = case_source_output_issues(artifact['items'],by_kind['requirements']['items'],case_outputs)
        if not issues and case_displays:
            issues = case_display_issues(artifact['items'],by_kind['requirements']['items'],case_displays)
        bound_checks = run.get('contract_version') in BOUND_SUITE_CONTRACT_VERSIONS
        contrast = run.get('contract_version') in PAIRED_SUITE_CONTRACT_VERSIONS
        if not issues and node['kind']=='cases' and any(
                target['kind']=='testing' and node['id'] in target['inputs'] and self._requires_runtime_target(run,target)
                for target in run['definition']['nodes']):
            issues.extend(container_target_issues(artifact['items'],require_bound_checks=bound_checks,require_contrast=contrast))
        records = stage['verified_evidence']
        if not issues:
            if node['kind']=='delivery':
                records = [*records,*upstream]
            designs = None
            if node['kind']=='development' and run.get('contract_version') in TRACE_CONTRACT_VERSIONS:
                designs = {row['id']:row for row in by_kind.get('design',{}).get('items',[])}
            issues.extend(self._evidence_issues(node['kind'],artifact,records,designs=designs))
            if node['kind']=='delivery' and not issues:
                try:
                    requirements = (delivery_requirements(snapshots)
                                    if version in DELIVERY_PATH_CONTRACT_VERSIONS else ())
                    checks = delivery_test_checks(snapshots,self._latest_checks)
                    members,directories = review_delivery_members(self.data_dir,artifact,stage['verified_evidence'],upstream,checks=checks)
                    required, runtime_outputs, release_replays, tested_subjects_verified = verify_delivery_execution(
                        self.data_dir,run,stage,artifact,members,requirements,checks,stage['verified_evidence'],
                        snapshots=snapshots,latest_checks=self._latest_checks,directories=directories)
                except ValueError as exc:
                    issues.append(str(exc))
                else:
                    if delivery_verification is not None:
                        if members:
                            delivery_verification['archive_members'] = members
                        if required:
                            delivery_verification['required_deliverables'] = required
                        if runtime_outputs:
                            delivery_verification['runtime_output_bindings'] = runtime_outputs
                        if release_replays:
                            delivery_verification['release_replays'] = release_replays
                        if tested_subjects_verified:
                            delivery_verification['tested_subjects_verified'] = True
                            if directories:
                                delivery_verification['archive_directories'] = directories
                        if any(portable_file_check(record) for record in checks):
                            delivery_verification['file_check_evidence_version'] = FILE_CHECK_EVIDENCE_VERSION
            if node['kind'] == 'development':
                issues.extend(self._build_issues(by_kind,records,upstream,
                    exact_inputs=run.get('contract_version') in BUILD_INPUT_CONTRACT_VERSIONS,
                    visible=lambda:self._stage_files(run,stage,upstream)))
                if not issues:
                    selected = self._approved_records({**stage,'artifact':artifact})
                    issues.extend(self._development_record_issues(db,run,stage,selected,pending=pending))
                    if (not issues and version in SCENARIO_FILE_CONTRACT_VERSIONS
                            and any(row.get('behavior_scenarios') for row in designs.values())):
                        verified = self._review_snapshots(db,run,stage,current_inputs=True)
                        snapshots = {entry[0]['approval_sha256']:entry for entry in verified}
                        direct = [source for source in run['stages'] if source['node_id'] in node['inputs']]
                        issues.extend(self._development_output_issues(selected,snapshots,direct))
                    if not issues and stage.get('rework_request'):
                        proofs, repair_issues = self._verify_rework(db,run,stage['rework_request'],selected)
                        issues.extend(repair_issues)
                        if proofs and not repair_issues and repair_verification is not None:
                            repair_verification['repair_evidence'] = proofs
        return issues

    @staticmethod
    def _implementation_subject_receipts(records, designs):
        planned = {row['id']:set(planned_design_files(row)) for row in designs}
        files = {row['id']:row['path'] for row in records if row['kind']=='file'}
        return sorted({ref for row in records if row['kind']=='design_item'
            for ref in row['file_refs'] if files.get(ref) in planned.get(row['design_id'],())})

    @staticmethod
    def _approved_decision_numeric_issue(approval, inputs, nodes):
        requirements = [row for key,source in inputs.items() if source and nodes[key]['kind']=='requirements'
                        for row in source['artifact']['items']]
        return next(iter(decision_numeric_issues(approval['artifact']['items'],requirements)),None)

    @staticmethod
    def _approved_design_scenario_issue(run, approval, inputs, nodes):
        cases = [row for key,source in inputs.items() if source and nodes[key]['kind']=='cases'
                 for row in source['artifact']['items']]
        rows = approval['artifact']['items']
        version = run.get('contract_version')
        issues = design_numeric_issues(rows,cases) if version in DECISION_MEASUREMENT_CONTRACT_VERSIONS else []
        if not issues and version in SCENARIO_MEASUREMENT_CONTRACT_VERSIONS:
            issues = design_file_issues(rows,cases)
        if not issues:
            upstream = {kind: [row for key,source in inputs.items() if source and nodes[key]['kind']==kind
                               for row in source['artifact']['items']]
                        for kind in ('alternatives','requirements')}
            return design_mcp_observation_issue(rows,cases,upstream['alternatives'],upstream['requirements'])
        return next(iter(issues),None)

    def _approved_case_criteria_issue(self, db, run, approval, inputs, nodes):
        cases = approval['artifact']['items']
        if open_issues := open_criterion_issues('cases',cases):
            return f'的通过标准待复核。{open_issues[0]}'
        records = [self._approval_snapshot(db,run['id'],source) for key,source in inputs.items()
                   if source and nodes[key]['kind']=='requirements']
        requirements = [row for record in records for row in record['artifact']['items']]
        targets = [target for record in records for target in approved_source_output_targets(record)]
        if issues := case_source_output_issues(cases,requirements,targets):
            return f'的文件目标待复核。{issues[0]}'
        if run.get('contract_version') in MCP_PROJECTION_CONTRACT_VERSIONS:
            if issue := case_mcp_observation_issue(cases,requirements):
                return f'的通过标准待复核。{issue}'
        version = run.get('contract_version')
        if version in CASE_BINDING_CONTRACT_VERSIONS:
            displays = [target for record in records for target in approved_display_targets(record)]
            if issues := case_display_issues(cases,requirements,displays):
                return f'的显示行为待复核。{issues[0]}'
        if version in CASE_BINDING_CONTRACT_VERSIONS and any(row.get('surfaces') for row in requirements):
            if issues := case_specialty_issues(cases,requirements,version=version):
                return f'的专项覆盖待复核。{issues[0]}'
        if issues := case_numeric_issues(cases,requirements,include_automatic=True,engineering=True,intervals=True,
                                         devices=True,points=True,conditions=True):
            return f'的数值判据待复核。{issues[0]}'

    @staticmethod
    def _manual_case(approved, case_id, action_id):
        cases = approved.get('cases', {}).get('items', [])
        if len({case['id'] for case in cases}) != len(cases):
            raise Conflict('测试用例编号重复，无法唯一归属人工记录')
        case = next((item for item in cases if item['id'] == case_id), None)
        action = next((item for item in (case or {}).get('actions', [])
                       if item['id'] == action_id and item['method'] == MANUAL_METHOD), None)
        if action is None:
            raise InvalidInput('请选择已审核的人工实测动作')
        return cases, case, action

    def _record_manual_check(self, db, run, index, op, payload):
        _fields(payload, ('case_id','action_id','status','environment','observation','bench','attachments'))
        node, stage = run['definition']['nodes'][index], run['stages'][index]
        if node['kind'] != 'testing' or stage['status'] not in ('ready','review'):
            raise Conflict('只能在当前待执行或待审核的测试阶段记录人工实测')
        if payload.get('status') not in ('passed','failed','blocked'):
            raise InvalidInput('请选择通过、失败或受阻')
        case_id = _text(payload.get('case_id'),'用例编号',100)
        action_id = _text(payload.get('action_id'),'验收动作编号',100)
        environment = _text(payload.get('environment'),'实测环境',500)
        observation = _text(payload.get('observation'),'实测观察',4000)
        inputs, approved, _ = self._approved(db,run,node)
        cases, case, action = self._manual_case(approved,case_id,action_id)
        status = payload['status']
        measurement = None
        if status!='blocked' and (bounds := manual_measurement_limits(action)):
            try:
                measurement,status = observed_measurement(bounds,observation)
            except ValueError as exc:
                raise InvalidInput(str(exc)) from exc
        if status=='passed':
            if issue := manual_observation_issue(observation):
                raise InvalidInput(issue)
            from packages.dynamic_workflow.stage_display_behavior import manual_display_observation_matches
            if not manual_display_observation_matches(action,observation):
                raise InvalidInput('实际观察须与已审显示判据一致。请核对页面、文字、显隐和适用的触发条件。'
                                   '如果观察到的结果不符，请登记为失败。')
        at = now()
        pinned = self._input_versions(run, inputs)
        start_observations = stage['status']=='ready'
        if not start_observations:
            if self._manual_only_cases(cases):
                try:
                    self._require_current_input_scope(db,run,stage,node,recorded=True)
                    self._require_artifact_publication(db,run['id'],stage)
                except Conflict:
                    start_observations = True
            else:
                self._require_artifact_publication(db,run['id'],stage)
        record = {'id':'manual_'+uuid.uuid4().hex,'kind':'manual_check','source':'local_user',
                  'case_id':case_id,'action_id':action_id,'action_sha256':action_digest(action),
                  'case_sha256':action_digest(case),'status':status,'environment':environment,
                  'observation':observation,'at':at,'operation_id':op,'stage_session_id':stage['stage_session_id'],
                  'input_versions':pinned}
        if measurement is not None:
            record['numeric_measurement'] = measurement
        if 'bench' in payload:
            record['bench'] = _manual_bench(payload['bench'],self._bench_firmware(db,run,node))
            if not self._bench_firmware_intact(db,run,record['bench'],pinned,{}):
                raise Conflict('所选固件的原文件无法核对，请恢复原文件后重新登记。')
        attachments = save_manual_files(db,run['id'],payload.get('attachments',[]))
        if attachments:
            record['attachments'] = attachments
        if start_observations:
            artifact = {'summary':'按已审核测试用例登记的实测结果。','items':[
                {'id':item['id'],'title':item['title'],'case_id':item['id'],'status':'not_run',
                 'evidence_refs':[],'rework':[]} for item in cases]}
            stage.update(artifact=artifact,status='review',operation_id=op,error=None)
            stage['log'].append({'event':'manual_results_started','at':at,'operation_id':op,
                                 'artifact_publication_required':True,
                                 'inputs':{key:digest(value) for key,value in inputs.items()},'input_versions':pinned})
        stage['verified_evidence'].append(record)
        receipt_sha256 = digest(record)
        db.execute('INSERT INTO stage_workflow_manual_observations '
                   '(operation_id,run_id,stage_session_id,input_sha256,case_id,action_id,receipt_sha256) '
                   'VALUES (?,?,?,?,?,?,?)',
                   (op,run['id'],stage['stage_session_id'],digest(pinned),case_id,action_id,receipt_sha256))
        stage['log'].append({'event':'manual_check_recorded','at':at,'operation_id':op,
                             'case_id':case_id,'action_id':action_id,'status':record['status'],
                             'input_versions':pinned,'receipt_id':record['id'],'receipt_sha256':receipt_sha256})
        apply_manual_checks(stage['artifact'],approved,self._current_test_records(db,run,stage,inputs,cases,pinned=pinned),
                            stage_records=stage['verified_evidence'],
                            require_streams=run.get('contract_version') in STREAM_CONTRACT_VERSIONS)
        self._record_artifact_publication(stage,stage['log'][-1])
        stage.pop('progress',None)
        stage['approval_issues'] = self._issues(db,run,index)

    def manual_file(self, pid, conversation, ident, node_id, receipt_id, file_id):
        with self.store.connect() as db:
            db.execute('BEGIN')
            owner, child = self._scope(db,pid,conversation)
            if child != ident:
                raise NotFound('请从原测试会话查看实测证据')
            run = self._run(db,pid,owner,ident)
            stage, _ = self._trace_stage(db,run,conversation,node_id)
            receipt = next((item for item in stage['verified_evidence']
                            if item['kind']=='manual_check' and item['id']==receipt_id and
                            item['stage_session_id']==conversation),None)
            file = next((item for item in (receipt or {}).get('attachments',[])
                         if item['id']==file_id),None)
            if not file:
                raise NotFound('此实测回执没有对应的原文件')
            return read_manual_file(db,ident,file)

    def _bench_firmware_intact(self, db, run, bench, pinned, checked):
        if bench is None:
            return True
        devices = bench.get('devices') if isinstance(bench,dict) else None
        if not isinstance(devices,list):
            return False
        for device in devices:
            if not isinstance(device,dict):
                return False
            if 'firmware' not in device:
                continue
            ref = device['firmware']
            if not isinstance(ref,dict) or not all(isinstance(ref.get(field),str) and ref[field] for field in
                    ('node_id','stage_session_id','approval_sha256','id','path','sha256')):
                return False
            key = canonical(ref)
            if key not in checked:
                checked[key] = self._firmware_file_intact(db,run,ref,pinned)
            if not checked[key]:
                return False
        return True

    def _firmware_file_intact(self, db, run, ref, pinned):
        node_id, session = ref['node_id'],ref['stage_session_id']
        if (pinned.get(node_id)!={'stage_session_id':session,'approval_sha256':ref['approval_sha256']} or
                not any(node['id']==node_id and node['kind']=='development' for node in run['definition']['nodes'])):
            return False
        try:
            source, _ = self._trace_stage(db,run,session,node_id)
            if source['status']!='approved' or source.get('approval_sha256')!=ref['approval_sha256']:
                return False
            approval = self._approval_snapshot(db,run['id'],source)
        except (Conflict,NotFound):
            return False
        matching = [entry for entry in approval['verified_evidence'] if entry.get('kind')=='file' and
                    all(entry.get(field)==ref[field] for field in ('id','path','sha256'))]
        if len(matching)!=1:
            return False
        return not self._unverified_development_records(db,run,source,matching)

    def _bench_firmware(self, db, run, node):
        files = {}
        visible = self._trace_visibility(db,run)
        for source_node, source_stage in zip(run['definition']['nodes'],run['stages']):
            source_id = source_node['id']
            session = source_stage['stage_session_id']
            if (source_id not in node['inputs'] or source_node['kind'] != 'development' or
                    source_stage['status'] != 'approved' or not visible(session)):
                continue
            for entry in self._approval_snapshot(db,run['id'],source_stage)['verified_evidence']:
                if entry['kind'] == 'file':
                    files[entry['id']] = {'id':entry['id'],'path':entry['path'],'sha256':entry['sha256'],
                                          'node_id':source_id,'stage_session_id':session,
                                          'approval_sha256':source_stage['approval_sha256']}
        return files

    def _previous_test_bench(self, db, run, stage, node, case_id, action_id):
        transition = next((entry for entry in reversed(stage['log'])
                           if entry['event'] in ('rework','revised')),None)
        if not transition or transition['event'] != 'rework':
            return None
        previous = transition['previous_session_id']
        selected = transition.get('case_ids')
        if selected is None:
            # Existing runs store the selected cases on the target development stage.
            request = next((item['rework_request'] for item in run['stages']
                            if item.get('rework_request',{}).get('from_session_id') == previous and
                            item['rework_request']['at'] == transition['at']),{})
            selected = request.get('case_ids',[])
        if case_id not in selected or not self._trace_visibility(db,run)(previous):
            return None
        prior, historical = self._trace_stage(db,run,previous,node['id'])
        if not historical:
            return None
        record = next((entry for entry in reversed(prior['verified_evidence'])
                       if entry['kind']=='manual_check' and entry['case_id']==case_id and
                       entry['action_id']==action_id),None)
        if (not record or not record.get('bench') or record['status'] not in ('failed','blocked') or
                record.get('stage_session_id') != previous):
            return None
        _, approved, _ = self._approved(db,run,node)
        _, case, action = self._manual_case(approved,case_id,action_id)
        if record.get('case_sha256') != action_digest(case) or record.get('action_sha256') != action_digest(action):
            return None
        bench = record['bench']
        setup = {key:bench[key] for key in ('host','fixture') if key in bench}
        setup['devices'] = [{key:item[key] for key in ('label','identity','link') if key in item}
                            for item in bench['devices']]
        return {'at':record['at'],'status':record['status'],'setup':setup}

    def bench_firmware(self, pid, conversation, ident, node_id, case_action=None):
        with self.store.connect() as db:
            db.execute('BEGIN')
            owner, child = self._scope(db,pid,conversation)
            if child != ident:
                raise NotFound('请在当前测试阶段查看工位固件')
            run = self._run(db,pid,owner,ident)
            stage, historical = self._trace_stage(db,run,conversation,node_id)
            node = next(n for n in run['definition']['nodes'] if n['id'] == stage['node_id'])
            if historical or node['kind'] != 'testing':
                raise NotFound('请在当前测试阶段查看工位固件')
            response = {'files':list(self._bench_firmware(db,run,node).values())}
            if case_action and stage['status'] in ('ready','review'):
                previous = self._previous_test_bench(db,run,stage,node,*case_action)
                if previous:
                    response['previous_bench'] = previous
            return response

    @staticmethod
    def _annotation_subject(artifact, target):
        source = artifact if target=='summary' else next((r for r in artifact['items'] if r['id']==target),None)
        if source is None:
            raise InvalidInput('批注对象不存在')
        return source

    @staticmethod
    def _annotation_value(artifact, annotation):
        if not artifact:
            return None
        target = annotation['target']
        field = annotation.get('anchor',{}).get('field')
        if target=='summary':
            return artifact.get(field or 'summary')
        row = next((row for row in artifact['items'] if row['id']==target),None)
        return row.get(field) if row is not None and field is not None else row

    def _refresh_annotation_resolutions(self, stage):
        for item in stage['annotations']:
            if (basis := item.get('resolution_sha256')) and basis!=digest(self._annotation_value(stage['artifact'],item)):
                item['status'] = 'open'
                item.pop('resolution_sha256')
                item.pop('applied_at',None)
                item.pop('confirmation_revision',None)

    @staticmethod
    def _confirmed_annotations(stage):
        return [item for item in stage['annotations'] if item['status']=='applied'
                and ('resolution_sha256' in item or 'confirmation_revision' in item)]

    @staticmethod
    def _annotation_review_receipt(item):
        receipt = {'id':item['id'],'resolution_sha256':item.get('resolution_sha256'),
                   'at':item.get('applied_at'),'operation_id':item.get('operation_id')}
        if 'confirmation_revision' in item:
            receipt.update(confirmation_revision=item['confirmation_revision'],
                           annotation_sha256=digest([item.get('target'),item.get('anchor'),item.get('comment')]))
        return receipt

    @staticmethod
    def _unverified_annotation_reviews(db, run_id, stage):
        confirmed = StageRuns._confirmed_annotations(stage)
        if not confirmed:
            return set()
        ops = [item.get('operation_id') for item in confirmed]
        records = {row['operation_id']:row for row in db.execute(
            'SELECT o.operation_id,o.request_sha256,r.project_id FROM stage_workflow_operations o '
            'JOIN stage_workflow_runs r ON r.id=o.entity_id WHERE r.id=? AND o.completed=1 AND o.definition_revision IS NULL '
            'AND o.operation_id IN (SELECT value FROM json_each(?))',(run_id,canonical(ops)))}
        events = {}
        # The stage log also shows earlier sessions. An old session's confirmation cannot carry forward.
        for event in reversed(stage['log']):
            if event['event']=='activated':
                break
            if event['event']=='confirm_annotation':
                operation = event.get('operation_id')
                events[operation] = None if operation in events else event
        unverified = set()
        for item in confirmed:
            op = item.get('operation_id')
            record, event = records.get(op), events.get(op)
            basis = item.get('resolution_sha256')
            if not record or not event or not basis or basis!=digest(StageRuns._annotation_value(stage['artifact'],item)):
                unverified.add(item['id'])
                continue
            revision = item.get('confirmation_revision')
            if 'confirmation_revision' not in item and 'annotation_review' not in event:
                continue
            expected = digest(['action',record['project_id'],stage['stage_session_id'],run_id,revision,
                stage['node_id'],'confirm_annotation',{'id':item['id'],'resolution_sha256':basis}])
            if (type(revision) is not int or revision < 1 or event.get('at')!=item.get('applied_at') or
                    event.get('annotation_review')!=StageRuns._annotation_review_receipt(item) or
                    record['request_sha256']!=expected):
                unverified.add(item['id'])
        return unverified

    def _refresh_annotation_reviews(self, db, run_id, stage):
        self._refresh_annotation_resolutions(stage)
        unverified = self._unverified_annotation_reviews(db,run_id,stage)
        for item in stage['annotations']:
            if item['id'] in unverified:
                item['status'] = 'proposed' if item.get('resolution_sha256') else 'open'
                item.pop('applied_at',None)
                item.pop('confirmation_revision',None)

    def _confirm_annotation(self, stage, payload, op, revision):
        _fields(payload, ('id','resolution_sha256'))
        ident = _id(payload.get('id'))
        item = next((item for item in stage['annotations'] if item['id']==ident and item['status']=='proposed'),None)
        if stage['status']!='review' or stage.get('error') or item is None:
            raise Conflict('待确认的批注修改已变化，请重新核对')
        basis = item['resolution_sha256']
        if basis!=payload.get('resolution_sha256') or basis!=digest(self._annotation_value(stage['artifact'],item)):
            raise Conflict('待确认的批注修改已变化，请重新核对')
        item.update(status='applied',applied_at=now(),operation_id=op,confirmation_revision=revision)
        stage['log'].append({'event':'confirm_annotation','at':item['applied_at'],'operation_id':op,
                             'annotation_review':self._annotation_review_receipt(item)})

    def _annotate(self, stage, payload, op):
        _fields(payload, ('target','comment','anchor'))
        target = _text(payload.get('target'),'批注对象',300)
        source = self._annotation_subject(stage['artifact'],target)
        anchor = payload.get('anchor',{})
        if not isinstance(anchor, dict):
            raise InvalidInput('批注定位无效')
        field = anchor.get('field')
        if field is not None:
            if not isinstance(field,str) or field not in source:
                raise InvalidInput('批注字段不存在')
        stage['annotations'].append({'id':'ann_'+uuid.uuid4().hex,'target':target,
            'comment':_text(payload.get('comment'),'批注内容'),'anchor':_json(anchor,64000),
            'status':'open','at':now(),'artifact_sha256':digest(stage['artifact']),
            'created_operation_id':op})

    def _carried_annotation_source(self, db, run, stage, annotation, visible, sources=None):
        origin = annotation['origin']
        session = origin['stage_session_id']
        if not visible(session):
            return None
        sources = {} if sources is None else sources
        if session not in sources:
            try:
                source, historical = self._trace_stage(db,run,session,stage['node_id'])
            except (Conflict,NotFound,ValueError):
                sources[session] = {}
            else:
                sources[session] = {item['id']:item for item in source['annotations']
                                    if item['status'] in ('open','proposed','applied')} if historical else {}
        item = sources[session].get(annotation['id'])
        return item if item and digest(item)==origin['sha256'] else None

    def _project_carried_annotations(self, db, run, stage):
        visible = self._trace_visibility(db,run)
        sources = {}
        for annotation in stage['annotations']:
            if annotation['status'] not in ('carried','withdrawn') or not annotation.get('origin'):
                continue
            source = self._carried_annotation_source(db,run,stage,annotation,visible,sources)
            annotation['source_available'] = source is not None
            if source:
                annotation.update({key:source[key] for key in ('target','comment','anchor')})

    def _resolve_carried_annotation(self, db, run, stage, payload, op, *, withdraw):
        _fields(payload, ('id','reason') if withdraw else ('id','target','field'))
        ident = _id(payload.get('id'))
        annotation = next((a for a in stage['annotations'] if a['id']==ident and a['status']=='carried'),None)
        if annotation is None:
            raise Conflict('这条待定位批注已变化')
        if withdraw:
            annotation.update(status='withdrawn',withdraw_reason=_text(payload.get('reason'),'撤回原因',4000),
                              withdrawn_at=now(),operation_id=op)
            return
        if stage['status']!='review' or not stage['artifact'] or stage.get('error'):
            raise Conflict('请先生成新的待审成果')
        previous = self._carried_annotation_source(db,run,stage,annotation,self._trace_visibility(db,run))
        if previous is None:
            raise Conflict('原批注暂不可核对，请检查原阶段会话')
        target = _text(payload.get('target'),'批注对象',300)
        subject = self._annotation_subject(stage['artifact'],target)
        field = payload.get('field')
        if field is not None and (not isinstance(field,str) or field not in subject):
            raise InvalidInput('批注字段不存在')
        annotation.update(status='open',target=target,comment=previous['comment'],anchor={'field':field} if field else {},
                          artifact_sha256=digest(stage['artifact']),at=now(),created_operation_id=op)

    def _rework_cases(self, source, source_node):
        if source_node['kind'] != 'testing':
            raise Conflict('请从测试阶段发起开发返工')
        failed = {r['case_id'] for r in (source['artifact'] or {}).get('items', [])
                  if r.get('status') in ('failed','blocked')}
        observed = [r for r in self._latest_checks(source['verified_evidence'])
                    if r.get('status')=='failed' or r.get('kind')=='manual_check' and r.get('status')=='blocked']
        failed.update(r['case_id'] for r in observed)
        if not failed and source['status'] != 'failed':
            raise Conflict('尚无失败或受阻的测试需要返工')
        return failed, observed

    @staticmethod
    def _dependent_stages(nodes, index):
        # Definitions are in dependency order. Include consumers anywhere in
        # the workflow, even those after the currently selected stage.
        affected = {nodes[index]['id']}
        indices = [index]
        for i in range(index + 1, len(nodes)):
            node = nodes[i]
            if affected.intersection(node['inputs']):
                affected.add(node['id'])
                indices.append(i)
        return indices

    def _recheck_stages(self, db, run, *, check_running=False, visible=None, details=None):
        from packages.dynamic_workflow.stage_coverage import StageTrace, changed_delivery_reuse_nodes, review_issues
        from packages.dynamic_workflow.stage_delivery import DeliveryApprovalIssue

        if (run['status'] not in ('active','completed') or
                not check_running and any(stage['status']=='running' for stage in run['stages'])):
            return {}

        nodes, stages = run['definition']['nodes'],run['stages']
        if visible is None and run['status']=='completed':
            inputs = {key for node in nodes for key in node['inputs']}
            input_sessions = {stage['stage_session_id'] for stage in stages if stage['node_id'] in inputs}
            scope_visible = self._trace_visibility(db,run)
            visible = lambda session: session not in input_sessions or scope_visible(session)
        indices = {node['id']:i for i,node in enumerate(nodes)}
        verified = set()

        @cache
        def history():
            return self._archived_stages(db,run['id'])

        @cache
        def trace():
            return StageTrace(run,history(),digest)

        def approval_issue(stage):
            if visible is not None and not visible(stage['stage_session_id']):
                return 'unavailable'
            node = nodes[indices[stage['node_id']]]
            planning = node['kind'] in PLANNING_REUSE_KINDS
            try:
                approval = self._approval_snapshot(db,run['id'],stage)
                if (node['kind'] in ('alternatives','design')
                        and planning_detail_issues(node['kind'],approval['artifact']['items'])):
                    return 'approval_unverified'
                if node['kind']=='requirements' and self._legacy_requirements_need_review(run,stage,approval):
                    return 'source_clauses_unverified'
                if node['kind'] in _INPUT_NUMBER_SOURCES:
                    plan_trace = trace()
                    parents = plan_trace.inputs(stage,require_approval_time=True)
                    if self._input_item_number_issue(node,parents,plan_trace.nodes):
                        return 'approval_unverified'
                    if self._design_requirement_issue(node,parents,plan_trace.nodes,
                            lambda parent:plan_trace.inputs(parent,require_approval_time=True)):
                        return 'approval_unverified'
                if node['kind']=='cases':
                    if self._approved_case_criteria_issue(db,run,approval,parents,plan_trace.nodes):
                        return 'approval_unverified'
                if node['kind']=='alternatives' and run.get('contract_version') in EXPLICIT_DECISION_CONTRACT_VERSIONS:
                    if self._approved_decision_numeric_issue(approval,parents,plan_trace.nodes):
                        return 'approval_unverified'
                if node['kind']=='design' and run.get('contract_version') in MCP_PROJECTION_CONTRACT_VERSIONS:
                    if self._approved_design_scenario_issue(run,approval,parents,plan_trace.nodes):
                        return 'approval_unverified'
                if node['kind']=='development':
                    if run.get('contract_version') in SCENARIO_FILE_CONTRACT_VERSIONS:
                        self._review_snapshots(db,run,stage,approval,trace=trace(),verify_reuse=False)
                    else:
                        recorded = {key:stages[indices[key]] for key in node['inputs']}
                        definitions = {key:nodes[indices[key]] for key in recorded}
                        if self._input_item_number_issue(node,recorded,definitions):
                            return 'approval_unverified'
                        self._require_approved_development(db,run,stage,approval)
                if node['kind']=='testing':
                    parents = {key:stages[indices[key]] for key in node['inputs']}
                    self._require_approved_test_receipts(db,run,stage,approval,parents,trace)
            except UnverifiedSourceReview:
                return 'source_clauses_unverified'
            except (UnverifiedAnnotationReview,UnverifiedStageDecision,UnverifiedStageResult):
                return 'approval_unverified'
            except (Conflict,NotFound):
                return 'reuse_unverified' if planning else 'approval_unverified'
            if stage.get('reused_from'):
                try:
                    self._verify_approved_reuses(db,[(run,stage)],verified)
                except (Conflict,NotFound):
                    return 'reuse_unverified'
            return None

        issues = review_issues(run,digest,history,approval_issue=approval_issue)

        def mark(root, reason):
            issues.setdefault(root,reason)
            for downstream in self._dependent_stages(nodes,root)[1:]:
                if stages[downstream]['stage_session_id']:
                    issues.setdefault(downstream,'downstream')

        for i, node in enumerate(nodes):
            if i in issues or node['kind']!='delivery' or stages[i]['status']!='approved':
                continue
            stage = stages[i]
            try:
                approval = self._approval_snapshot(db,run['id'],stage)
                actual = [] if 'planning_sources' in approval else None
                snapshots = self._review_snapshots(db,run,stage,approval,planning_sources=actual)
            except DeliveryApprovalIssue as exc:
                if details is not None and exc.node_id==node['id']:
                    details[i] = exc.detail
                mark(i,'unverified')
                continue
            except (Conflict,NotFound):
                mark(i,'unverified')
                continue
            if actual is None or actual == approval['planning_sources']:
                continue
            local_scope = {source['node_id'] for source, *_ in snapshots}
            changed = changed_delivery_reuse_nodes(run['id'],approval['planning_sources'],actual) & local_scope
            roots = sorted(indices[node_id] for node_id in changed)
            for root in roots or [i]:
                mark(root,'reuse_unverified')
        return dict(sorted(issues.items()))

    @staticmethod
    def _mark_test_approval_issues(run, affected):
        for index in affected:
            if run['definition']['nodes'][index]['kind']=='testing':
                StageRuns._flag_test_approval(run['stages'][index])

    @staticmethod
    def _recheck_digest(run, affected, details=None):
        stages = run['stages']
        details = details or {}
        return digest([run['id'],run['revision'],[
            [stages[i]['node_id'],stages[i]['stage_session_id'],stages[i].get('approval_sha256'),reason,
             *([details[i]] if i in details else [])]
            for i,reason in affected.items()]])

    def _reopen_stale_reviews(self, db, run, op, payload):
        if any(stage['status']=='running' for stage in run['stages']):
            raise Conflict('请等待当前阶段执行结束后再复核')
        details = {}
        affected = self._recheck_stages(db,run,details=details)
        if not affected:
            raise Conflict('当前没有需要重新打开的审核')
        if payload.get('recheck_sha256')!=self._recheck_digest(run,affected,details):
            raise Conflict('待复核范围已变化，请重新核对后确认')
        event = {'event':'revised','at':now(),'operation_id':op,
                 'message':'按当前的上游审批重新核对','review_invalidated':True}
        for i, reason in affected.items():
            stage = run['stages'][i]
            recovery = None
            if reason=='source_clauses_unverified' and stage['status']=='approved':
                approval = self._read_approval_snapshot(db,run['id'],stage)
                try:
                    self._require_source_review(stage,approval)
                except UnverifiedSourceReview:
                    self._require_approval_decision(db,run['id'],stage,approval)
                    recovery = self._reviewed_source_texts(stage,approval),approval['at']
            self._archive_for_revision(db,run,stage,event)
            if recovery:
                self._restore_reviewed_sources(stage,*recovery,event)
            if reason=='reuse_unverified' and run['definition']['nodes'][i]['kind'] in PLANNING_REUSE_KINDS:
                stage['require_new_plan'] = True
        run['status'] = 'active'
        self._activate(db,run,next(iter(affected)))

    @staticmethod
    def _restore_reviewed_sources(stage, texts, approved_at, event):
        stage['original_urs'] = {ident:value for ident,value in texts.items() if re.fullmatch(r'UR-[0-9]+',ident)}
        stage['source_urs'] = texts.copy()
        follow_ups = stage.setdefault('follow_ups',[])
        registered = {item.get('source_id'):item for item in follow_ups}
        for ident,value in texts.items():
            if not re.fullmatch(r'UR-A[0-9]+',ident):
                continue
            item = registered.get(ident)
            if item is None:
                item = {'id':'restore_'+digest([event['operation_id'],ident]),'source_id':ident,'at':event['at']}
                follow_ups.append(item)
            item.update(text=value,committed_at=approved_at)
            item.pop('withdrawn_at',None)
        stage['log'][-1]['restored_source_ids'] = sorted(texts)

    def _revision_session_writable(self, db, run, stage):
        session = stage['stage_session_id']
        if not session:
            return False
        try:
            return self._scope(db,run['project_id'],session,write=True)==(run['conversation_id'],run['id'])
        except (NotFound,Conflict):
            return False

    def _archive_for_revision(self, db, run, stage, event):
        # Every path replacing an old stage runs under the workflow write transaction.
        if not self._revision_session_writable(db,run,stage):
            name = next(node['name'] for node in run['definition']['nodes'] if node['id']==stage['node_id'])
            raise Conflict(f'受影响的阶段「{name}」会话不可修改，请先移回原项目或恢复会话')
        snapshot = deepcopy(stage)
        previous = snapshot['stage_session_id']
        db.execute('INSERT INTO stage_workflow_stage_history VALUES (?,?,?,?,?)',
                   (previous, run['id'], stage['node_id'], canonical(snapshot), digest(snapshot)))
        unverified = StageRuns._unverified_annotation_reviews(db,run['id'],snapshot)
        carried = [
            {'id':a['id'],'status':'carried','origin':{'stage_session_id':previous,'sha256':digest(a)}}
            if a['status']!='carried' else a
            for a in snapshot['annotations'] if a['status'] in ('open','proposed','carried') or a['id'] in unverified
        ]
        stage.update(status='pending',stage_session_id=None,artifact=None,verified_evidence=[],
                     questions=[],annotations=carried,error=None,approval_issues=[],dialogue=[])
        for key in ('approval_sha256','operation_id','progress','rework_basis','rework_request','stop_request',
                    'planning_input_sha256','reused_from','test_input_issues','original_ur_changes','artifact_publication',
                    'source_review_receipt','follow_up_review_receipt','require_new_plan','prior_revision'):
            stage.pop(key,None)
        for follow_up in stage.get('follow_ups', []):
            follow_up.pop('processed_by',None)
        stage['log'].append({**event, 'previous_session_id':previous})
        return snapshot

    @staticmethod
    def _rework_targets(run, index):
        nodes, stages = run['definition']['nodes'], run['stages']
        targets = {}
        for i, node in enumerate(nodes[:index]):
            if node['kind'] != 'development' or stages[i]['status'] != 'approved' or not stages[i]['stage_session_id']:
                continue
            affected = StageRuns._dependent_stages(nodes,i)
            if index in affected:
                targets[node['id']] = (i, [j for j in affected if stages[j]['stage_session_id']])
        return targets

    def rework_preview(self, pid, conversation, ident, node_id):
        with self.store.connect() as db:
            db.execute('BEGIN')
            owner, child = self._scope(db,pid,conversation)
            if child != ident:
                raise NotFound('请从原测试阶段会话核对返工范围')
            run = self._run(db,pid,owner,ident)
            nodes = run['definition']['nodes']
            index, source = self._rework_source(run,conversation,node_id)
            failed, _ = self._rework_cases(source,nodes[index])
            targets = [{'id':target_id,'name':nodes[target]['name'],
                        'affected':[{'id':nodes[j]['id'],'name':nodes[j]['name']} for j in affected]}
                       for target_id,(target,affected) in self._rework_targets(run,index).items()]
            return {'revision':run['revision'],'case_ids':sorted(failed),'targets':targets}

    @staticmethod
    def _rework_source(run, conversation, node_id):
        index = next((i for i,stage in enumerate(run['stages']) if stage['node_id']==node_id and
                      stage['stage_session_id']==conversation),None)
        if index is None or run['active_node_id']!=node_id or run['status']!='active':
            raise Conflict('当前测试阶段已变化，请打开当前版本')
        source = run['stages'][index]
        if source['status']=='running':
            raise Conflict('请等待当前节点执行结束')
        return index, source

    def rework_evidence(self, pid, conversation, ident, node_id, revision, offset):
        with self.store.connect() as db:
            db.execute('BEGIN')
            owner, child = self._scope(db,pid,conversation)
            if child != ident:
                raise NotFound('请从测试或返工开发会话查看证据')
            run = self._run(db,pid,owner,ident)
            stage, _ = self._trace_stage(db,run,conversation,node_id)
            node = next(item for item in run['definition']['nodes'] if item['id']==stage['node_id'])
            if node['kind']=='testing':
                if revision!=run['revision']:
                    raise Conflict('返工范围已有变化，请重新打开返工表单')
                _, source = self._rework_source(run,conversation,node_id)
                _, records = self._rework_cases(source,node)
            else:
                request = stage.get('rework_request')
                if node['kind']!='development' or not request or request.get('target_node_id')!=node_id:
                    raise NotFound('当前阶段没有对应的返工证据')
                origin = request['from_session_id']
                if not self._trace_visibility(db,run)(origin):
                    raise NotFound('原测试证据暂不可读取')
                source, historical = self._trace_stage(db,run,origin,request['from_node_id'])
                if not historical:
                    raise NotFound('找不到返工时的原测试记录')
                by_identity = {(item['id'],item.get('case_id')):item for item in source['verified_evidence']}
                records = [by_identity[key] for item in request.get('observations',[])
                           if (key := (item['id'],item['case_id'])) in by_identity]
            fields = ('id','kind','case_id','action_id','status','method','path','exit_code','detail','subject',
                      'environment','observation','at','recorded_at','attachments','bench','server','tool')
            end = offset + 12
            return {'node_id':source['node_id'],'stage_session_id':source['stage_session_id'],
                    'error':source.get('error'),'total':len(records),'offset':offset,
                    'next_offset':end if end<len(records) else None,
                    'records':[{**{key:item[key] for key in fields if key in item},**_receipt_observation(item)}
                               for item in records[offset:end]]}

    def _rework(self, db, run, index, payload):
        _fields(payload, ('target_node_id','reason','case_ids'))
        nodes, stages = run['definition']['nodes'], run['stages']
        source, source_node = stages[index], nodes[index]
        failed, observed = self._rework_cases(source,source_node)
        case_ids = _strings(payload['case_ids']) if 'case_ids' in payload else []
        if not case_ids:
            case_ids = sorted(failed)
        if not set(case_ids) <= failed:
            raise Conflict('所选用例没有失败或受阻记录')
        reason = _text(payload.get('reason'),'返工原因')
        target_id = _id(payload.get('target_node_id'))
        plan = self._rework_targets(run,index).get(target_id)
        if plan is None:
            raise Conflict('请选择当前测试所依赖的已审开发节点')
        target, affected = plan
        basis = stages[target]['approval_sha256']
        request = {'from_node_id':source_node['id'],'from_session_id':source['stage_session_id'],
                   'target_node_id':target_id,'reason':reason,'at':now(),'case_ids':case_ids,
                   'observations':[{**{k:r[k] for k in ('id','case_id','action_id','status','method','path','exit_code','subject',
                                                     'detail','source','environment','observation') if k in r},
                                    **_receipt_observation(r)}
                                   for r in observed if r['case_id'] in case_ids]}
        failed_actions = [record for record in observed if record['case_id'] in case_ids
                          and record.get('kind')=='check' and record.get('status')=='failed']
        if failed_actions:
            from packages.dynamic_workflow.stage_repair_evidence import repair_targets
            inputs,approved,_ = self._approved(db,run,source_node)
            cases = approved.get('cases',{}).get('items',[])
            current = {record['id'] for record in self._current_test_records(db,run,source,inputs,cases)}
            previous = self._approval_snapshot(db,run['id'],stages[target])
            _,design,_ = self._approved(db,run,nodes[target])
            repairs = repair_targets(cases,[record for record in failed_actions if record['id'] in current],
                                     previous,design.get('design',{}).get('items',[]),basis)
            if repairs:
                request['repair_targets'] = repairs
        for i in affected:
            stage = stages[i]
            event = {'event':'rework','at':request['at'],'message':reason}
            if i == index:
                event['case_ids'] = case_ids
            snapshot = self._archive_for_revision(db,run,stage,event)
            if i==target:
                stage.update(artifact=snapshot['artifact'],verified_evidence=self._approved_records(snapshot),
                             rework_basis=basis,rework_request=request,
                             prior_revision={'stage_session_id':snapshot['stage_session_id'],'approval_sha256':basis})
        self._activate(db,run,target)

    def _follow_up_entry(self, stage, node, op, payload):
        _fields(payload, ('text','source_type'))
        source_type = payload.get('source_type','instruction')
        if source_type not in ('instruction','requirement') or (source_type=='requirement' and node['kind']!='requirements'):
            raise InvalidInput('仅需求阶段可登记新增用户需求')
        follow_ups = stage.get('follow_ups', [])
        if len(follow_ups) >= 64:
            raise Conflict('本阶段补充要求已达 64 条')
        entry = {'id':op,'text':_text(payload.get('text'),'补充要求',4000),'at':now()}
        if source_type=='requirement':
            number = 1 + max((int(item['source_id'][4:]) for item in follow_ups if item.get('source_id')),default=0)
            entry['source_id'] = f'UR-A{number:03d}'
        return entry

    def _revision_targets(self, run, index):
        return [i for i in self._dependent_stages(run['definition']['nodes'],index)
                if run['stages'][i]['stage_session_id']]

    def revision_impact(self, pid, conversation, ident, node_id, revision):
        with self.store.connect() as db:
            db.execute('BEGIN')
            owner, child = self._scope(db,pid,conversation,write=True)
            if child!=ident:
                raise NotFound('请从当前阶段会话查看修订影响')
            run = self._run(db,pid,owner,ident)
            stages, nodes = run['stages'], run['definition']['nodes']
            index = next((i for i,stage in enumerate(stages) if stage['node_id']==node_id
                          and stage['stage_session_id']==conversation and stage['status']=='approved'),None)
            if index is None or run['revision']!=revision:
                raise Conflict('当前阶段或工作流版本已更新，请重新打开修订影响')
            targets = set(self._revision_targets(run,index))
            affected, retained = [], []
            for i, stage in enumerate(stages):
                if not stage['stage_session_id']:
                    continue
                item = {'id':nodes[i]['id'],'name':nodes[i]['name']}
                if i in targets:
                    affected.append({**item,'writable':self._revision_session_writable(db,run,stage)})
                else:
                    retained.append(item)
            return {'affected':affected,'retained':retained}

    def _revise(self, db, run, index, op, payload):
        stages = run['stages']
        target = stages[index]
        if target['status']!='approved' or any(s['status']=='running' for s in stages):
            raise Conflict('仅可在当前执行结束后从已审核节点创建修订')
        new_follow_up = self._follow_up_entry(target,run['definition']['nodes'][index],op,payload)
        stamp = now()
        base_artifact, base_approval = target['artifact'], target['approval_sha256']
        base_session = target['stage_session_id']
        event = {'event':'revised','at':stamp,'operation_id':op}
        for i in self._revision_targets(run,index):
            self._archive_for_revision(db,run,stages[i],event)
        target['artifact'] = base_artifact
        target['prior_revision'] = {'stage_session_id':base_session,'approval_sha256':base_approval}
        if run['definition']['nodes'][index]['kind']=='development':
            target['rework_basis'] = base_approval
        target.setdefault('follow_ups', []).append(new_follow_up)
        run['status'] = 'active'
        self._activate(db,run,index)

    def _change_original_requirement(self, db, run, index, op, payload):
        _fields(payload, ('source_id','before','after','reason'))
        stage = run['stages'][index]
        if run['definition']['nodes'][index]['kind']!='requirements' or stage['status'] in ('approved','pending','running'):
            raise Conflict('请在当前需求修订中变更原始需求')
        self._pin_original_urs(db,run,stage)
        originals = stage.get('original_urs')
        self._retain_approved_requirements(db,run,stage)
        ident = _id(payload.get('source_id'))
        current_sources = source_urs(self._requirements_input(stage))
        clarification = source_scope_issues(current_sources)
        clarified = any(change['source_id']==ident for change in stage.get('original_ur_changes',[]))
        addition = next((item for item in stage.get('follow_ups',[]) if item.get('source_id')==ident
                         and (item.get('committed_at') or ident in clarification or clarified)
                         and not item.get('withdrawn_at')),None)
        before = addition['text'] if addition else (originals or {}).get(ident)
        if before is None or before!=payload.get('before'):
            raise Conflict('原始需求已变化，请重新核对')
        if 'after' not in payload:
            raise InvalidInput('请明确修改原文或移出本版')
        after = payload['after']
        if after is not None:
            after = _text(after,'原始需求',4000 if addition else 32_768)
            if after==before or (not addition and len(after.splitlines())!=1):
                raise InvalidInput('请填写一条有变更的原始需求')
        reason = _text(payload.get('reason'),'变更理由',4000)
        stamp = now()
        if ident in clarification:
            stage['source_scope_clarified'] = True
        if addition:
            if ident in clarification:
                stage.setdefault('original_urs', source_urs(stage['user_input'].get('ur')))
            addition.pop('processed_by',None)
            if after is None:
                addition['withdrawn_at'] = stamp
            else:
                addition['text'] = after
        elif after is None:
            del originals[ident]
        else:
            originals[ident] = after
        stage.setdefault('original_ur_changes',[]).append({'source_id':ident,'before':before,'after':after,
            'reason':reason,'at':stamp,'operation_id':op})
        stage.update(status='ready',questions=[],error=None,approval_issues=[])

    def _action(self, db, run, index, op, action, payload):
        stage = run['stages'][index]
        if action == 'record_manual_check':
            self._record_manual_check(db,run,index,op,payload)
            return None
        if action == 'revise':
            if payload.get('recheck_stale') is True:
                _fields(payload,('recheck_stale','recheck_sha256'))
                self._reopen_stale_reviews(db,run,op,payload)
            else:
                if run['status']=='completed' and self._recheck_stages(db,run):
                    raise Conflict('请先重新打开需要复核上游审核的阶段')
                self._revise(db,run,index,op,payload)
            return None
        if action == 'change_original_requirement':
            self._change_original_requirement(db,run,index,op,payload)
            self._finish_clarification_wait(db,stage,'superseded')
        elif action == 'schedule_clarification':
            self._schedule_clarification(db,run,index,op,payload)
        elif action == 'cancel_clarification':
            _fields(payload,('id',))
            if not self._finish_clarification_wait(db,stage,'cancelled',_id(payload.get('id'))):
                raise Conflict('等待计划已结束，请查看当前状态')
        elif action == 'supplement':
            follow_up = self._follow_up_entry(stage,run['definition']['nodes'][index],op,payload)
            if clarification := self._clarification(stage,run['definition']['nodes'][index]['kind']):
                follow_up['clarification_basis_sha256'] = clarification['basis_sha256']
                if not follow_up.get('source_id'):
                    self._finish_clarification_wait(db,stage,'answered')
            stage.setdefault('follow_ups', []).append(follow_up)
        elif action == 'withdraw_supplement':
            _fields(payload, ('id',))
            item = next((item for item in stage.get('follow_ups', []) if item['id']==payload.get('id')),None)
            if not item or item.get('processed_by') or item.get('withdrawn_at') or stage['status']=='running':
                raise Conflict('等本次执行结束后，只可撤回仍未处理的要求')
            self._retain_approved_requirements(db,run,stage)
            if item.get('committed_at'):
                raise Conflict('这条需求已在上一版审核，当前版本仍需复核')
            item['withdrawn_at'] = now()
            if item.get('source_id') and stage['status']=='review':
                stage['approval_issues'] = self._issues(db,run,index)
        elif action == 'recover':
            _fields(payload, ())
            if stage['status'] != 'running' or _alive(stage.get('worker')):
                raise Conflict('原执行进程仍在运行，或此阶段无需恢复')
            from packages.dynamic_workflow.stage_workspace import operation_receipts
            prior_op = stage['operation_id']
            pending = db.execute('SELECT * FROM stage_workflow_pending_results WHERE operation_id=?',
                                 (prior_op,)).fetchone()
            if pending is not None:
                try:
                    result = _checked(pending)
                except (Conflict,ValueError,RecursionError):
                    result = None
                original = _execution_start(stage,prior_op)
                if (isinstance(result,dict) and result.get('run_id')==run['id'] and
                        result.get('node_id')==stage['node_id'] and result.get('operation_id')==prior_op and
                        result.get('stage_session_id')==stage['stage_session_id'] and original.get('result_context_sha256') and
                        digest(result.get('context'))==original['result_context_sha256']):
                    finished_at = self._finish_stage_attempt(db,run,index,prior_op,result,recovered=True)
                    stage['log'].append({'event':action,'at':finished_at,'operation_id':op,'original_operation_id':prior_op})
                    return None
            receipts = operation_receipts({'_data_dir':self.data_dir,'project_id':run['project_id'],
                'run_id':run['id'],'stage_session_id':stage['stage_session_id'],'operation_id':prior_op})
            basis_issue = self._attempt_basis_issue(db,run,index,prior_op) if receipts else None
            records = {r['id']:r for r in stage['verified_evidence']}
            records.update({r['id']:r for r in self._stage_attempt_evidence(receipts,basis_issue)})
            error = '原执行进程已退出，结果未确认。请先核对产物后再决定是否重新执行。'
            if basis_issue:
                error = f'{error} · {basis_issue}'[:1200]
            stage.update(status='failed',error=error,verified_evidence=list(records.values()))
            stamp = now()
            interrupted = {'operation_id':prior_op,'node_id':stage['node_id'],'stage_session_id':stage['stage_session_id'],
                           'status':'interrupted_unknown','at':stamp,'error':stage['error'],'verified_evidence':receipts}
            kernel = _execution_kernel(stage,_execution_start(stage,prior_op))
            if kernel:
                interrupted['kernel'] = kernel
            db.execute('INSERT INTO stage_workflow_attempts VALUES (?,?,?,?,?)',
                       (run['id'],stage['node_id'],prior_op,canonical(interrupted),digest(interrupted)))
            db.execute('UPDATE stage_workflow_operations SET completed=1 WHERE operation_id=?',(prior_op,))
            stage.pop('worker',None)
            if stage.get('stop_request'):
                stage['stop_request']['status'] = 'unconfirmed'
            stage['log'].append({'event':action,'at':stamp,'operation_id':op,'original_operation_id':prior_op})
            return None
        elif stage['status'] == 'running':
            raise Conflict('请等待当前节点执行结束')
        elif action == 'rework':
            self._rework(db,run,index,payload)
            return None
        elif action == 'configure':
            _fields(payload, ('kernel','max_subagents','capabilities'))
            stage['config'] = _config({**stage['config'],**payload})
            stage['policy_pin'] = self._pin(stage['config'])
        elif action == 'note':
            _fields(payload, ('text',))
            stage['notes'].append({'id':'note_'+uuid.uuid4().hex,'text':_text(payload.get('text'),'阶段笔记'),'at':now()})
        elif action == 'annotate':
            if not stage['artifact'] or stage['status'] != 'review':
                raise Conflict('请先生成本节点的待审核成果')
            self._annotate(stage,payload,op)
        elif action in ('reanchor_annotation','withdraw_carried_annotation'):
            self._resolve_carried_annotation(db,run,stage,payload,op,withdraw=action=='withdraw_carried_annotation')
        elif action == 'confirm_annotation':
            self._require_prior_stage_artifact(db,run,stage)
            self._confirm_annotation(stage,payload,op,run['revision'])
            return None
        elif action == 'approve':
            node = run['definition']['nodes'][index]
            version = run.get('contract_version',LEGACY_CONTRACT_VERSION)
            if node['kind']=='requirements':
                version = continuation_contract('requirements',version,inputs=self._requirements_input(stage),
                                                clarified=stage.get('source_scope_clarified',False))
            requires_review = node['kind']=='requirements' and version in SOURCE_REVIEW_CONTRACT_VERSIONS
            _fields(payload, ('source_review','follow_up_review') if requires_review else ('follow_up_review',))
            if stage['status'] != 'review' or not stage['artifact'] or stage.get('error') or stage.get('questions'):
                raise Conflict('本阶段成果尚未就绪')
            self._require_artifact_publication(db,run['id'],stage)
            if node['kind']!='delivery':
                self._require_current_input_scope(db,run,stage,node,recorded=True)
            if issue := self._reused_plan_basis_issue(db,run,stage):
                raise Conflict(issue)
            self._retain_approved_requirements(db,run,stage)
            if node['kind']=='requirements':
                self._pin_original_urs(db,run,stage)
                if issue := self._original_ur_issue(stage):
                    raise Conflict(issue)
            if any(a['status']=='carried' for a in stage['annotations']):
                raise Conflict('请先在「审核批注」重新定位或撤回原批注')
            if any(a['status']=='proposed' for a in stage['annotations']):
                raise Conflict('请先在「审核批注」确认每条修改是否解决原批注')
            if any(a['status']=='open' for a in stage['annotations']):
                raise Conflict('本阶段仍有待处理批注')
            if any(not item.get('processed_by') and not item.get('withdrawn_at') for item in stage.get('follow_ups', [])):
                raise Conflict('本阶段仍有待处理的补充要求')
            follow_up_review = self._confirmed_follow_up_review(stage,payload)
            delivery_verification = {}
            repair_verification = {}
            issues = self._issues(db,run,index,delivery_verification=delivery_verification,
                                  repair_verification=repair_verification)
            if not issues and node['kind']=='delivery':
                planning_sources = []
                if issue := self._delivery_basis_issue(db,run,stage,planning_sources=planning_sources):
                    issues.append(issue)
                elif planning_sources:
                    delivery_verification['planning_sources'] = planning_sources
            if issues:
                raise Conflict('；'.join(issues)[:1200])
            if stage.get('template'):
                try:
                    self._template_material(db,run,stage)
                except NotFound as exc:
                    raise Conflict(str(exc)) from exc
            confirmed = self._confirmed_source_review(stage,payload,version) if requires_review else None
            upstream = []
            if node['kind']=='delivery':
                _,_,upstream=self._approved(db,run,node)
            approval = {'artifact':stage['artifact'],'verified_evidence':self._approved_records(stage,upstream),
                        'stage_session_id':stage['stage_session_id'],'run_revision':run['revision'],'at':now(),
                        'decision_operation_id':op,'execution_operation_id':stage.get('operation_id'),
                        'template_sha256':digest(stage.get('template'))}
            if replays := delivery_verification.get('release_replays'):
                permits = {record['receipt_id'] for record in replays}
                approval['verified_evidence'].extend(record for record in stage['verified_evidence']
                                                     if record['id'] in permits)
            if 'artifact_publication' in stage:
                approval['artifact_publication'] = stage['artifact_publication']
            if reviewed := self._confirmed_annotations(stage):
                approval['annotation_reviews'] = [self._annotation_review_receipt(item) for item in reviewed]
            if follow_up_review:
                receipt = {**follow_up_review,'operation_id':op,'at':approval['at']}
                approval['follow_up_review'] = receipt
                stage['follow_up_review_receipt'] = receipt
            if node['kind'] in PLANNING_REUSE_KINDS:
                approval['planning_origin'] = stage.get('reused_from')
            if node['kind']=='requirements':
                stage.setdefault('original_urs',self._original_urs(stage))
                approval['original_urs'] = stage['original_urs']
                if version in SOURCE_CLAUSE_CONTRACT_VERSIONS:
                    stage['source_clauses'] = source_clauses(source_urs(self._requirements_input(stage)),version=version)
                if stage.get('source_clauses'):
                    approval['source_clauses'] = stage['source_clauses']
                if confirmed:
                    receipt = {**confirmed,'operation_id':op,'at':approval['at']}
                    approval['source_urs'] = source_urs(self._requirements_input(stage))
                    approval['source_review'] = receipt
                    stage['source_review_receipt'] = receipt
                if stage.get('original_ur_changes'):
                    approval['original_ur_changes'] = stage['original_ur_changes']
            if node['kind']=='development' and run.get('contract_version') in RUNTIME_TARGET_CONTRACT_VERSIONS:
                _, by_kind, _ = self._approved(db,run,node)
                approval['implementation_subject_receipts'] = self._implementation_subject_receipts(
                    approval['verified_evidence'],by_kind.get('design',{}).get('items',[]))
            approval.update(delivery_verification)
            approval.update(repair_verification)
            db.execute('INSERT INTO stage_workflow_approvals VALUES (?,?,?,?)',
                       (run['id'],stage['node_id'],canonical(approval),digest(approval)))
            stage.update(status='approved',approval_sha256=digest(approval))
            for item in stage.get('follow_ups', []):
                if item.get('source_id') and item.get('processed_by') and not item.get('withdrawn_at'):
                    item.setdefault('committed_at',approval['at'])
            key = stage.get('planning_input_sha256')
            if key and not stage.get('reused_from') and not stage['annotations'] and not stage['verified_evidence']:
                db.execute('INSERT INTO stage_workflow_planning_reuse VALUES (?,?,?,?,?,?) '
                    'ON CONFLICT(project_id,conversation_id,input_sha256) DO UPDATE SET '
                    'source_run_id=excluded.source_run_id,source_node_id=excluded.source_node_id,'
                    'approval_sha256=excluded.approval_sha256',
                    (run['project_id'],run['conversation_id'],key,run['id'],stage['node_id'],stage['approval_sha256']))
            # Older interrupted reworks may have left later consumers of
            # the replaced approval in their original sessions.
            for i in self._dependent_stages(run['definition']['nodes'],index)[1:]:
                dependent = run['stages'][i]
                if dependent['stage_session_id']:
                    self._archive_for_revision(db,run,dependent,{
                        'event':'revised','at':approval['at'],'operation_id':op,
                        'message':f'上游「{node["name"]}」已重新审核',
                    })
            next_index = next((i for i,item in enumerate(run['stages']) if item['status']!='approved'),None)
            if next_index is not None:
                self._activate(db,run,next_index)
            else:
                run.update(status='completed',active_node_id=None)
            stage['log'].append({'event':action,'at':approval['at'],'operation_id':op,
                                 'approval_sha256':stage['approval_sha256']})
            return None
        elif action == 'execute':
            stage.pop('progress',None)
            stage.pop('stop_request',None)
            return self._prepare(db,run,index,payload,op)
        else:
            raise InvalidInput('未知工作流动作')
        stage['log'].append({'event':action,'at':now(),'operation_id':op})
        return None

    @staticmethod
    def _follow_up_reference(stage, follow_up_id):
        item = next((entry for entry in stage.get('follow_ups', []) if entry['id']==follow_up_id),None)
        if not item:
            raise NotFound('此阶段版本没有对应的补充要求')
        reference = {key:item[key] for key in ('id','text','at','source_id') if key in item}
        if item.get('withdrawn_at'):
            return {**reference,'status':'withdrawn','withdrawn_at':item['withdrawn_at']}
        if operation := item.get('processed_by'):
            result = next((event for event in reversed(stage['log'])
                           if event['event']=='finished' and event['operation_id']==operation),{})
            return {**reference,'status':'processed','execution_summary':result.get('reply')}
        start = next((event for event in reversed(stage['log'])
                      if event['event']=='started' and event['operation_id']==stage.get('operation_id')),{})
        running = stage['status']=='running' and follow_up_id in start.get('follow_up_ids',[])
        return {**reference,'status':'running' if running else 'queued'}

    def _dialogue_references(self, stage, annotation_id, follow_up_id):
        annotation = next((a for a in stage['annotations'] if a['id']==annotation_id
                           and a['status'] not in ('carried','withdrawn')),None)
        if annotation_id and not annotation:
            raise NotFound('此阶段版本没有对应的批注')
        follow_up = self._follow_up_reference(stage,follow_up_id) if follow_up_id else None
        return annotation,follow_up

    @staticmethod
    def _dialogue_artifact_basis(stage):
        if not stage.get('artifact'):
            return None
        if isinstance(publication := stage.get('artifact_publication'),dict):
            return ['published',publication.get('kind'),publication.get('operation_id')]
        if isinstance(revision := stage.get('prior_revision'),dict):
            return ['inherited',revision.get('stage_session_id'),revision.get('approval_sha256')]
        for event in reversed(stage['log']):
            if event['event']=='activated':
                break
            if event['event']=='manual_check_recorded' or (
                    event['event']=='finished' and not event.get('error') and
                    event.get('artifact_written',event.get('status')=='review')):
                return ['legacy',event.get('operation_id')]
        return ['legacy-session',stage['stage_session_id']]

    @staticmethod
    def _project_dialogue_versions(stage):
        if not (dialogue := stage.get('dialogue')):
            return
        basis = StageRuns._dialogue_artifact_basis(stage)
        artifact_sha = digest(stage.get('artifact'))
        for turn in dialogue:
            if turn['status']!='answered':
                continue
            if 'artifact_basis' not in turn and (basis is not None or turn['artifact_sha256']!=artifact_sha):
                turn['unverified_context'] = True
            elif turn.get('artifact_basis')!=basis or turn['artifact_sha256']!=artifact_sha:
                turn['earlier_context'] = True

    def _dialogue_history(self, stage, artifact_sha256, artifact_basis, input_basis):
        history = []
        for turn in stage['dialogue'][-8:]:
            if (turn['status']!='answered' or turn.get('artifact_sha256')!=artifact_sha256
                    or turn.get('artifact_basis')!=artifact_basis
                    or turn.get('input_basis')!=input_basis
                    or (turn.get('approval_sha256') and turn['approval_sha256']!=stage.get('approval_sha256'))):
                continue
            try:
                refs = self._dialogue_references(stage,turn.get('annotation_id'),turn.get('follow_up_id'))
            except NotFound:
                continue
            if turn.get('reference_sha256')==digest(refs):
                history.append({'question':turn['question'],'answer':turn['answer']})
        return history

    def _require_dialogue_basis(self, db, run, stage, turn, *, historical):
        if not self._trace_visibility(db,run)(stage['stage_session_id']):
            raise Conflict('原阶段会话不可访问')
        if (digest(stage['artifact'])!=turn['artifact_sha256'] or
                turn.get('artifact_basis')!=self._dialogue_artifact_basis(stage)):
            raise Conflict('阶段成果已更新')
        refs = self._dialogue_references(stage,turn.get('annotation_id'),turn.get('follow_up_id'))
        if digest(refs)!=turn['reference_sha256']:
            raise Conflict('引用内容或处理状态已变化')
        approval = None
        if pin := turn.get('approval_sha256'):
            if pin!=stage.get('approval_sha256'):
                raise Conflict('本阶段审批已更新')
            approval = self._approval_snapshot(db,run['id'],stage)
        else:
            self._require_prior_stage_artifact(db,run,stage)
        if turn['input_basis']['inputs'] or approval is not None:
            self._review_snapshots(db,run,stage,approval,execution_start=turn['input_basis'],
                                   historical_inputs=historical)

    def _dialogue_stage(self, run, node_id, conversation):
        node = next((n for n in run['definition']['nodes'] if n['id']==node_id),None)
        stage = next((s for s in run['stages'] if s['node_id']==node_id and s['stage_session_id']==conversation),None)
        if not node or not stage:
            raise Conflict('当前阶段版本已变更')
        return node, stage

    def _check_dialogue_stage(self, db, run, node, stage):
        if stage['status']=='approved':
            try:
                approval = self._approval_snapshot(db,run['id'],stage)
                self._review_snapshots(db,run,stage,approval,historical_inputs=False)
            except NotFound as exc:
                raise Conflict(str(exc)) from None
        else:
            self._require_current_input_scope(db,run,stage,node,
                recorded=stage['status']=='review' and not stage.get('error'))
            self._require_prior_stage_artifact(db,run,stage)

    def _dialogue_runtime_context(self, pid, ident, stage):
        return {**stage['config'],'policy_pin':stage['policy_pin'],'_data_dir':self.data_dir,
                '_dialogue_scope':(pid,ident,stage['node_id'],stage['stage_session_id'])}

    def prepare_dialogue(self, pid, conversation, ident, node_id):
        with self.store.connect() as db:
            db.execute('BEGIN')
            owner, child = self._scope(db,pid,conversation,write=True)
            if child!=ident:
                raise NotFound('请在此流程的阶段会话中提问')
            run = self._run(db,pid,owner,ident)
            node, stage = self._dialogue_stage(run,node_id,conversation)
            feedback = stage['status']=='needs_input' and not any(stage['config']['capabilities'].values())
            if ((stage['status'] not in ('review','approved') and not feedback) or not stage['artifact']
                    or stage['config']['kernel']!='opencode'):
                return None
            self._check_dialogue_stage(db,run,node,stage)
            return self._dialogue_runtime_context(pid,ident,stage)

    def ask(self, pid, conversation, ident, node_id, op, question, annotation_id=None, follow_up_id=None):
        question = _text(question,'阶段问题',4000)
        if annotation_id and follow_up_id:
            raise InvalidInput('每个问题可引用一条批注或一条补充要求')
        identity = ['stage-question',pid,conversation,ident,node_id,question,annotation_id]
        if follow_up_id:
            identity.append(follow_up_id)
        checksum = digest(identity)
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            owner, child = self._scope(db,pid,conversation,write=True)
            if child!=ident:
                raise NotFound('请在此流程的阶段会话中提问')
            run = self._run(db,pid,owner,ident)
            old = self._operation(db,op,checksum)
            if old:
                return self._run_view(db,run)
            node, stage = self._dialogue_stage(run,node_id,conversation)
            self._check_dialogue_stage(db,run,node,stage)
            if follow_up_id:
                self._retain_approved_requirements(db,run,stage)
            annotation,follow_up = self._dialogue_references(stage,annotation_id,follow_up_id)
            dialogue = stage.setdefault('dialogue', [])
            for entry in dialogue:
                if entry['status']=='pending':
                    if _alive(entry.get('worker')):
                        raise Conflict('请等待本阶段正在回复的问题')
                    entry.update(status='failed',error='上一次咨询已中断')
                    entry.pop('worker',None)
                    db.execute('UPDATE stage_workflow_operations SET completed=1 WHERE operation_id=?',(entry['id'],))
            inputs, approved, _ = self._approved(db,run,node)
            input_basis = {'inputs':{key:digest(value) for key,value in inputs.items()},
                           'input_versions':self._input_versions(run,inputs)}
            artifact_sha = digest(stage['artifact'])
            artifact_basis = self._dialogue_artifact_basis(stage)
            history = self._dialogue_history(stage,artifact_sha,artifact_basis,input_basis)
            current = {'id':op,'question':question,'at':now(),'status':'pending','worker':_runtime_owner(),
                       'artifact_sha256':artifact_sha,'artifact_basis':artifact_basis,'input_basis':input_basis,
                       'reference_sha256':digest((annotation,follow_up))}
            if stage['status']=='approved':
                current['approval_sha256'] = stage['approval_sha256']
            if annotation:
                current['annotation_id'] = annotation_id
            if follow_up:
                current['follow_up_id'] = follow_up_id
                current['follow_up_status'] = follow_up['status']
            dialogue.append(current)
            self._save(db,run)
            db.execute('INSERT INTO stage_workflow_operations VALUES (?,?,?,NULL,0)',(op,checksum,ident))
            context = {**self._dialogue_runtime_context(pid,ident,stage),
                       'stage_title':node['name'],'artifact':stage['artifact'],'approved_inputs':approved,
                       'history':history,'question':question,'annotation':annotation,'follow_up':follow_up}
        try:
            response = _text(self.dialogue_executor(context),'答复',12_000)
        except (ValueError,RuntimeError,InvalidInput) as exc:
            outcome = {'status':'failed','error':str(exc)[:500]}
        except Exception:
            outcome = {'status':'failed','error':'阶段咨询中断，未取得答复'}
        else:
            outcome = {'status':'answered','answer':response}
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            run = self._run(db,pid,owner,ident)
            stage,historical = self._trace_stage(db,run,conversation,node_id)
            entry = next((item for item in stage['dialogue'] if item['id']==op),None)
            if entry is None:
                raise Conflict('找不到原阶段的咨询记录')
            if entry['status']!='pending':
                return self._run_view(db,run)
            if outcome['status']=='answered':
                try:
                    self._require_dialogue_basis(db,run,stage,entry,historical=historical)
                except (Conflict,NotFound) as exc:
                    outcome = {'status':'failed','error':f'{exc}。请在可核对的版本重新提问。'[:500]}
            if not historical:
                entry.update(**outcome)
                entry.pop('worker',None)
                self._save(db,run)
            else:
                late = {'kind':'stage-dialogue','outcome':outcome,'stage_session_id':conversation}
                db.execute('INSERT INTO stage_workflow_attempts VALUES (?,?,?,?,?)',
                           (ident,node_id,op,canonical(late),digest(late)))
            db.execute('UPDATE stage_workflow_operations SET completed=1 WHERE operation_id=?',(op,))
            db.commit()
            return self._run_view(db,run)

    def action(self, pid, conversation, ident, op, expected, node_id, action, payload, *, _timed_wait=None,
               _stopped=None):
        if '_clarification_timeout' in payload:
            raise InvalidInput('到期执行由本机调度记录')
        append = action == 'supplement'
        amend = action == 'revise'
        stop = action == 'stop'
        # An append can race progress and the execution receipt. The exact
        # child identity fences the write even if rework reopens the same node.
        checksum = digest(['action',pid,conversation,ident,None if append or amend or stop else expected,node_id,action,payload])
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            owner, child = self._scope(db,pid,conversation,write=True)
            if child and child != ident:
                raise NotFound('节点不属于此工作流')
            run = self._run(db,pid,owner,ident)
            old = self._operation(db,op,checksum)
            if old:
                return self._run_view(db,run)
            active = node_id == run['active_node_id'] and run['status']=='active'
            if (not append and not stop and expected != run['revision']) or (not amend and not active):
                raise Conflict('页面的阶段或版本已变化，请重新读取工作流')
            index = next((i for i,s in enumerate(run['stages']) if s['node_id']==node_id),None)
            if index is None:
                raise NotFound('此工作流没有对应的阶段')
            stage = run['stages'][index]
            if not stage['stage_session_id']:
                raise Conflict('此阶段尚未进入')
            stage_owner, child_run = self._scope(db,pid,stage['stage_session_id'],write=True)
            if stage_owner != owner or child_run != ident:
                raise Conflict('节点会话身份已变化')
            if (child or append or amend or stop or action in ('record_manual_check','change_original_requirement',
                    'reanchor_annotation','withdraw_carried_annotation','confirm_annotation',
                    'schedule_clarification','cancel_clarification')) and conversation != stage['stage_session_id']:
                raise Conflict('此子会话属于其他阶段')
            source_session = stage['stage_session_id']
            if stage['status']=='review':
                self._refresh_annotation_reviews(db,ident,stage)
            if stop:
                _fields(payload, ('operation_id',))
                target = _id(payload.get('operation_id'))
                if stage['status']!='running' or stage.get('operation_id')!=target or not _alive(stage.get('worker')):
                    raise Conflict('该次执行已经结束或中断，请核对当前状态')
                if stage.get('stop_request'):
                    return run
                stamp = now()
                stage['stop_request'] = {'status':'requested','operation_id':target,'request_id':op,'at':stamp}
                stage['log'].append({'event':'stop_requested','at':stamp,'operation_id':target,'request_id':op})
                context = None
            else:
                node = run['definition']['nodes'][index]
                if action in ('execute','record_manual_check'):
                    self._require_current_input_scope(db,run,stage,node)
                if _timed_wait:
                    payload = self._claim_clarification_wait(db,run,index,_timed_wait,_stopped)
                if action=='record_manual_check':
                    # The record and its operation share this transaction, including approval checks.
                    db.execute('INSERT INTO stage_workflow_operations VALUES (?,?,?,NULL,1)',(op,checksum,ident))
                if action=='attach_delivery_tests':
                    self._attach_delivery_tests(db,run,node,stage,op,conversation,payload)
                    context = None
                else:
                    context = self._action(db,run,index,op,action,payload)
                    if action=='execute' and not _timed_wait:
                        self._finish_clarification_wait(db,stage,'superseded')
            self._save(db,run)
            if action!='record_manual_check':
                db.execute('INSERT INTO stage_workflow_operations VALUES (?,?,?,NULL,?)',(op,checksum,ident,int(context is None)))
            if action in ('approve','rework','revise'):
                self._record_transition(db,run,op,action,conversation,node_id,source_session,
                                        run['definition']['nodes'][index]['name'],
                                        source_approval=stage['approval_sha256'] if action=='approve' else None)
            if action=='approve' and run['status']=='completed' and (affected := self._recheck_stages(db,run)):
                index, reason = next(iter(affected.items()))
                name = run['definition']['nodes'][index]['name']
                issue = {'stale':'仍使用旧版上游审核','reuse_unverified':'的复用来源需要复核',
                         'unavailable':'的原审批会话已不可访问，请先归位',
                         'approval_unverified':'的原审批快照无法核对',
                         'source_clauses_unverified':'的原文分项待复核'}.get(
                    reason,'缺少可核对的上游审核依据')
                raise Conflict(f'「{name}」{issue}。请从该阶段发起修订后再结案。')
            if context is None:
                db.commit()
                return self._run_view(db,run)
        context['_progress'] = lambda completed,total,message: self._progress(ident,op,node_id,completed,total,message)
        context['_stop_requested'] = lambda: bool(_stopped and _stopped()) or self._stop_requested(ident,op)
        key = None
        prompt_sha = None
        origin = None
        termination_unconfirmed = False
        failure_reason = None
        questions = []
        try:
            basis = planning_key(context)
            if basis:
                key, prompt_sha = basis
            output = self._reuse(context,key) if key and not context.get('discard_unverified_prior') else None
            if output is not None:
                origin = output['reused_from']
            if output is None:
                if _stopped and _stopped():
                    raise RuntimeError('应用已关闭自动执行，原澄清和调度记录已保留')
                output = self.executor(context)
                if key and (planning_key(context) != basis or output.get('prompt_sha256',prompt_sha)!=prompt_sha):
                    key = None
            _json(output,4*1024*1024)
            if not isinstance(output,dict):
                raise ValueError('执行内核未提供阶段输出')
            evidence = output.get('verified_evidence', [])
            if not isinstance(evidence,list) or any(not isinstance(r,dict) or not isinstance(r.get('id'),str) for r in evidence):
                raise ValueError('执行回执缺少真实编号')
            if any(r.get('kind') == 'manual_check' for r in evidence):
                raise ValueError('执行内核不能登记人工实测')
            if 'questions' in output:
                questions = output['questions']
                if not isinstance(questions,list) or not questions or len(questions)>100:
                    raise ValueError('澄清问题格式无效')
                questions = [_text(q,'问题') for q in questions]
            elif not isinstance(output.get('artifact'),dict):
                raise ValueError('内核未提供可审核的成果')
            elif context.get('delivery_replay_cases'):
                from jsonschema import Draft202012Validator
                from packages.dynamic_workflow.stage_contracts import stage_schema
                from packages.dynamic_workflow.stage_release_replay import execute_release_replays
                artifact = output['artifact']
                if Draft202012Validator(stage_schema('delivery',version=context['contract_version'])).is_valid(artifact):
                    replayed = execute_release_replays(context,artifact,evidence)
                    if replayed:
                        output['verified_evidence'] = [*evidence,*replayed]
                        _json(output,4*1024*1024)
            error = None
        except KernelResultFormatError as exc:
            output, error, failure_reason = {}, str(exc), 'result_format'
        except (ValueError,RuntimeError,InvalidInput) as exc:
            output, error = {}, str(exc)[:800] or '执行未完成'
        except TerminationUnconfirmed:
            termination_unconfirmed = True
            output, error = {}, '无法确认本机执行已完全停止。请先核对记录。'
        except Exception:
            # A process/tool may have acted before losing its response. Never
            # repeat it on reconnect or return an exception with private data.
            output, error = {}, '执行中断，原操作结果未确认。请先检查记录。'
        if error:
            # A tool can finish before its model/transport fails. Preserve real
            # receipts (including failed checks) on the original attempt.
            output = self._execution_evidence(context)
        result = {'run_id':ident,'node_id':node_id,'operation_id':op,'stage_session_id':source_session,
                  'context':context['_terminal'],'output':output,'questions':questions,'key':key,
                  'origin':origin,'prompt_sha':prompt_sha}
        if not error:
            # Commit before updating the run. Recovery can then use the exact
            # response if the host exits during the review-state transaction.
            result['received_at'] = now()
            with self.store.connect() as db:
                db.execute('INSERT INTO stage_workflow_pending_results VALUES (?,?,?)',
                           (op,canonical(result),digest(result)))
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            run = self._run(db,pid,owner,ident)
            stage = run['stages'][index]
            if stage['status']!='running' or stage.get('operation_id')!=op:
                raise Conflict('原执行已被恢复，返回结果未采用')
            self._finish_stage_attempt(db,run,index,op,result,error=error,
                                       termination_unconfirmed=termination_unconfirmed,failure_reason=failure_reason)
            self._save(db,run)
            db.commit()
            return self._run_view(db,run)

    def _finish_stage_attempt(self, db, run, index, op, result, *, error=None,
                              termination_unconfirmed=False, recovered=False, failure_reason=None):
        stage = run['stages'][index]
        context, output = result['context'], result['output']
        key, origin = result['key'], result['origin']
        stop_request = stage.get('stop_request')
        if stop_request:
            failure_reason = None
            stop_request['status'] = 'unconfirmed' if termination_unconfirmed else 'stopped'
            if not termination_unconfirmed:
                error = '已停止本次执行。已保存的文件和工具记录仍可查看。'
            if 'artifact' in output or 'questions' in output or not output.get('verified_evidence'):
                output = self._execution_evidence({'_data_dir':self.data_dir,'project_id':run['project_id'],
                    'run_id':run['id'],'stage_session_id':stage['stage_session_id'],'operation_id':op})
            key = origin = None
        basis_issue = None
        if not error or output.get('verified_evidence'):
            basis_issue = self._attempt_basis_issue(db,run,index,op)
            if not basis_issue:
                try:
                    if 'prior_artifact_sha256' in context:
                        if digest(stage.get('artifact'))!=context['prior_artifact_sha256']:
                            raise UnverifiedStageResult('旧稿的原执行结果已变化，请重新生成。')
                        self._require_prior_stage_artifact(db,run,stage)
                    if 'used_rework_basis' in context:
                        if stage.get('rework_basis')!=context['used_rework_basis']:
                            raise UnverifiedStageResult('返工的原执行结果已变化，请重新生成。')
                        self._inherited_stage_approval(db,run,stage)
                except UnverifiedStageResult as exc:
                    basis_issue = str(exc)
        if not basis_issue and origin and not error:
            basis_issue = self._reused_plan_basis_issue(db,run,{
                **stage,'artifact':output['artifact'],'reused_from':origin,'planning_input_sha256':key})
        if basis_issue:
            error = (f'{error} · {basis_issue}' if error else basis_issue)[:1200]
        event = {'event':'finished','at':now(),'operation_id':op}
        records = {r['id']:r for r in stage['verified_evidence']}
        for record in self._stage_attempt_evidence(output.get('verified_evidence',[]),basis_issue):
            old = records.get(record['id'])
            if old is not None and old != record:
                error = '执行回执编号对应的内容已变化'
                failure_reason = None
                break
            records[record['id']] = record
        stage['verified_evidence'] = list(records.values())
        if error:
            stage.update(status='failed',error=error)
            if failure_reason:
                event['failure_reason'] = failure_reason
        elif 'questions' in output:
            stage.update(status='needs_input',questions=result['questions'],error=None)
        else:
            if self._result(db,run,index,op,output,context):
                event['artifact_written'] = True
                self._record_artifact_publication(stage,event)
            if stage['status']=='review' and not stage['error']:
                referenced = {source for row in stage['artifact']['items'] for source in row.get('source_ur', [])}
                for item in stage.get('follow_ups', []):
                    if item['id'] in context['_follow_up_ids'] and (not item.get('source_id') or item['source_id'] in referenced):
                        item['processed_by'] = op
        # While the previous draft is still displayed, keep its source
        # attached so a retry cannot feed it back to the kernel.
        if not basis_issue and (event.get('artifact_written') or not context.get('replace_unverified_plan')):
            stage['planning_input_sha256'] = key
            stage['reused_from'] = origin
        if event.get('artifact_written'):
            stage.pop('require_new_plan',None)
            stage.pop('prior_revision',None)
            if context.get('discard_rework_basis'):
                stage.pop('rework_basis',None)
        attempt = {'operation_id':op,'node_id':stage['node_id'],'stage_session_id':stage['stage_session_id'],
                   'status':stage['status'],'at':event['at'],'kernel':context['kernel'],
                   'error':stage['error'],'policy_pin':context['policy_pin'],
                   'follow_up_ids':sorted(context['_follow_up_ids']),
                   'prompt_sha256':output.get('prompt_sha256') or result['prompt_sha'],'contract_version':context['contract_version'],
                   'planning_input_sha256':key,'reused_from':origin,
                   'input_sha256':context['input_sha256'],
                   'artifact':output.get('artifact'),'questions':output.get('questions',[]),
                   'verified_evidence':output.get('verified_evidence',[]),
                   'approval_issues':stage.get('approval_issues',[])}
        if 'failure_reason' in event:
            attempt['failure_reason'] = event['failure_reason']
        if result.get('received_at'):
            attempt['result_received_at'] = result['received_at']
        if 'published_artifact_sha256' in event:
            attempt['published_artifact_sha256'] = event['published_artifact_sha256']
        if recovered:
            attempt['recovered_result'] = True
        if stop_request:
            attempt.update(stop_request=stop_request,
                           status='interrupted_unknown' if termination_unconfirmed else 'stopped')
        if 'connector_retry_ack' in context:
            attempt['connector_retry_ack'] = context['connector_retry_ack']
        if 'clarification' in context:
            attempt['clarification'] = context['clarification']
        db.execute('INSERT INTO stage_workflow_attempts VALUES (?,?,?,?,?)',
                   (run['id'],stage['node_id'],op,canonical(attempt),digest(attempt)))
        event.update(status=attempt['status'],error=stage['error'],attempt_sha256=digest(attempt),
                     reused_from=origin,
                     checks=[{'case_id':r.get('case_id'),'status':r.get('status'),'id':r['id']}
                             for r in attempt['verified_evidence'] if r.get('kind')=='check'])
        if stage['status']=='needs_input':
            event['questions'] = stage['questions']
        elif stage['status']=='review' and not stage['error']:
            event['reply'] = str(stage['artifact'].get('summary',''))[:4000]
        stage['log'].append(event)
        stage.pop('worker',None)
        db.execute('UPDATE stage_workflow_operations SET completed=1 WHERE operation_id=?',(op,))
        if result.get('received_at'):
            db.execute('DELETE FROM stage_workflow_pending_results WHERE operation_id=?',(op,))
        return event['at']

    def _result(self, db, run, index, op, output, context) -> bool:
        stage = run['stages'][index]
        artifact = output['artifact']
        # Malformed field types must never reach a renderer. A well-shaped but
        # partial plan or failed case remains visible with its approval blockers.
        from jsonschema import Draft202012Validator
        from packages.dynamic_workflow.stage_contracts import stage_schema
        if not Draft202012Validator(stage_schema(context['kind'],version=context.get('contract_version',CONTRACT_VERSION))).is_valid(artifact):
            stage.update(status='failed',error='执行结果的字段不符合节点合同，已保留上一份成果')
            return False
        if context['kind'] == 'testing':
            artifact = deepcopy(artifact)
            try:
                inputs, by_kind, _ = self._approved(db,run,run['definition']['nodes'][index])
            except (Conflict,NotFound):
                stage.update(status='failed',error='上游原审批无法核对。已保留上一份成果和本次执行记录。')
                return False
            cases = by_kind.get('cases',{}).get('items',[])
            pinned = _execution_start(stage,op).get('input_versions')
            apply_manual_checks(artifact,by_kind,
                                self._current_test_records(db,run,stage,inputs,cases,pinned=pinned),
                                stage_records=stage['verified_evidence'],
                                require_streams=context.get('contract_version') in STREAM_CONTRACT_VERSIONS)
        previous = stage.get('artifact')
        targets = {a['target'] for a in context['annotations']}
        old_rows = {r['id']:r for r in previous['items']} if previous else {}
        new_rows = {r['id']:r for r in artifact['items']}
        if targets and 'summary' not in targets:
            unrelated = set(old_rows) | set(new_rows)
            if any(old_rows.get(r) != new_rows.get(r) for r in unrelated - targets):
                stage.update(status='review',error='本次返工修改了所选批注之外的条目，当前成果保留')
                return False
        try:
            issues = self._issues(db,run,index,context['user_input'],candidate=artifact,pending=op)
        except (Conflict,NotFound):
            stage.update(status='failed',error='上游原审批无法核对。已保留上一份成果和本次执行记录。')
            return False
        stage.update(artifact=artifact,status='review',error=None,questions=[],approval_issues=issues)
        if context['kind']=='delivery':
            stage['delivery_requirements_operation'] = op
            stage['delivery_test_scope_operation'] = op
        if context['kind']=='requirements':
            stage['source_urs'] = source_urs(context['user_input'])
            if context['contract_version'] in SOURCE_CLAUSE_CONTRACT_VERSIONS:
                stage['source_clauses'] = source_clauses(stage['source_urs'],version=context['contract_version'])
        if artifact.get('questions'):
            stage.update(status='needs_input',questions=artifact['questions'])
        self._refresh_annotation_resolutions(stage)
        selected = {a['id'] for a in context['annotations']}
        if selected and previous != artifact and stage['status']=='review':
            for annotation in stage['annotations']:
                if annotation['id'] not in selected:
                    continue
                before = self._annotation_value(previous,annotation)
                after = self._annotation_value(artifact,annotation)
                if before != after:
                    annotation.update(status='proposed',resolution_sha256=digest(after),operation_id=op)
        for item in artifact.get('lessons',[]):
            if not any(n.get('text')==item for n in stage['notes']):
                stage['notes'].append({'id':'note_'+uuid.uuid4().hex,'text':item,'at':now(),'operation_id':op})
        return True
