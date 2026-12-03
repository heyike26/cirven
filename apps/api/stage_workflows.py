"""Same-origin engineering workflow API using canonical project/conversation scope."""
import hashlib
from tempfile import SpooledTemporaryFile
from typing import Literal
from urllib.parse import quote
from uuid import uuid4
from zipfile import ZipFile

from fastapi import File, Form, Query, Response, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import Field, StrictInt

from apps.api.conversation_creation import CreateConversation
from apps.api.workflow_bench_listener import BenchListeners
from packages.domain.document_import import MAX_DOCUMENT_BYTES
from packages.domain.questions import RequestModel
from packages.domain.store import Conflict, InvalidInput, NotFound
from packages.dynamic_workflow.bench_link import DispatchId, Identifier, Plan, SHA, Text
from packages.dynamic_workflow import stage_bench
from packages.dynamic_workflow.stage_delivery import receipt_bytes
from packages.dynamic_workflow.stage_runs import ApprovalDestinationChanged, StageRuns


DELIVERY_CHUNK_BYTES = 1024**2


def _delivery_archive(owner, project_id, conversation_id, ident, node_id, approval_sha256, *, archive_system=3):
    stream = SpooledTemporaryFile(max_size=4*1024**2, dir=owner.data_dir)
    try:
        with ZipFile(stream,'w') as archive:
            receipt = owner.delivery_receipt(project_id,conversation_id,ident,node_id,approval_sha256,
                                             archive=archive,archive_system=archive_system)
        return stream, hashlib.sha256(receipt_bytes(receipt)).hexdigest()
    except OSError as exc:
        stream.close()
        raise Conflict('交付包暂时无法保存到本机，请检查剩余空间后重试。') from exc
    except BaseException:
        stream.close()
        raise


def _confirm_delivery_receipt(owner, scope, expected_sha256):
    receipt = owner.delivery_receipt(*scope)
    if hashlib.sha256(receipt_bytes(receipt)).hexdigest()!=expected_sha256:
        raise Conflict('交付凭证已变化，请重新读取后核验。')


class DeliveryArchiveResponse(StreamingResponse):
    def __init__(self, stream, approval, receipt_sha256):
        self.stream = stream
        length = stream.tell()
        stream.seek(0)
        super().__init__(iter(lambda: stream.read(DELIVERY_CHUNK_BYTES), b''), media_type='application/zip', headers={
            'Content-Disposition':f'attachment; filename="cirven-delivery-{approval[:12]}.zip"',
            'Content-Length':str(length), 'Cache-Control':'no-store',
            'X-Cirven-Delivery-Approval':approval,
            'X-Cirven-Delivery-Receipt':receipt_sha256,
        })

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.stream.close()


class WorkflowScope(RequestModel):
    project_id: str = Field(pattern=r'^[a-zA-Z0-9_-]{1,100}$')
    conversation_id: str = Field(pattern=r'^(native|original|discovery):[0-9a-f]{64}$')


class Operation(WorkflowScope):
    operation_id: str = Field(pattern=r'^[a-zA-Z0-9_-]{1,100}$')


class Define(Operation):
    definition: dict
    expected_revision: StrictInt = Field(ge=0)


class Start(Operation):
    definition_id: str = Field(pattern=r'^[a-zA-Z0-9_-]{1,100}$')
    expected_definition_revision: StrictInt | None = Field(default=None, ge=1)

class BenchSupplementReview(Operation):
    question_id: SHA
    supplement_operation: Identifier
    disposition: Literal["retain", "retest"]
    note: Text


class BenchLateReplyReview(Operation):
    step: Identifier
    dispatch: DispatchId
    frame_sha256: SHA
    disposition: Literal["retain", "retest"]
    note: Text


class BenchRetest(Operation):
    expected_revision: StrictInt = Field(ge=1)


class BenchAnalysisRecovery(RequestModel):
    project_id: str = Field(pattern=r'^[a-zA-Z0-9_-]{1,100}$')
    conversation_id: str = Field(pattern=r'^(native|original|discovery):[0-9a-f]{64}$')
    expected_revision: StrictInt = Field(ge=1)
    step: Identifier
    source_dispatch: DispatchId


class StartBench(Operation):
    expected_revision: StrictInt = Field(ge=1)
    case_id: str = Field(min_length=1, max_length=100)
    plan: Plan


class BenchCredentialOperation(Operation):
    role: Literal["upper", "lower"]
    action: Literal["issue", "revoke"]
    expected_version: str | None = Field(pattern=r"^[0-9a-f]{32}$")


class BenchListenerIdentity(Operation):
    owner: str = Field(pattern=r"^[0-9a-f]{32}$")


class BenchListenerStart(BenchListenerIdentity):
    expected_operation_id: str | None = Field(pattern=r"^[A-Za-z0-9_-]{1,100}$")
    address: str = Field(min_length=1, max_length=45)
    port: StrictInt = Field(ge=0, le=65535)


class Improvement(Operation):
    approval_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    source_field: Literal['lessons','plugin_suggestions']
    source_index: StrictInt = Field(ge=0)
    target_node_id: str = Field(pattern=r'^[a-zA-Z0-9_-]{1,100}$')
    category: Literal['skills','tools','mcp']
    change: Literal['add','remove']
    capability_id: str = Field(min_length=1,max_length=300)
    capability_sha256: str | None = Field(default=None,pattern=r'^[a-f0-9]{64}$')
    mode: Literal['copy','update']
    copy_name: str | None = Field(default=None,max_length=100)


class Action(Operation):
    node_id: str = Field(pattern=r'^[a-zA-Z0-9_-]{1,100}$')
    expected_revision: StrictInt = Field(ge=1)
    action: Literal['configure','note','annotate','approve','execute','stop','recover','rework','supplement',
                    'withdraw_supplement','revise','record_manual_check','change_original_requirement',
                    'reanchor_annotation','withdraw_carried_annotation','confirm_annotation','attach_delivery_tests',
                    'schedule_clarification','cancel_clarification']
    payload: dict = Field(default_factory=dict)

class Dialogue(Operation):
    node_id: str = Field(pattern=r'^[a-zA-Z0-9_-]{1,100}$')
    question: str = Field(min_length=1,max_length=4000)
    annotation_id: str | None = Field(default=None,pattern=r'^ann_[a-f0-9]{32}$')
    follow_up_id: str | None = Field(default=None,pattern=r'^[a-zA-Z0-9_-]{1,100}$')


class DialoguePreparation(WorkflowScope):
    node_id: str = Field(pattern=r'^[a-zA-Z0-9_-]{1,100}$')


def register_stage_workflows(app, bench_key):
    def create_child(db, pid, title):
        return app.state.conversation_creation.create_in(db,CreateConversation(project_id=pid,
            operation_id='stage_child_'+uuid4().hex,title=title))

    def execute(context):
        from packages.dynamic_workflow.stage_kernel import execute_stage
        return execute_stage(context, transport=dialogue_runtime)

    owner = app.state.stage_workflows = StageRuns(app.state.store,app.state.settings.data_dir,create_child,execute)
    from apps.api.workflow_clarification_scheduler import WorkflowClarificationScheduler
    from packages.dynamic_workflow.stage_dialogue_runtime import DialogueRuntime
    app.state.workflow_clarification_scheduler = WorkflowClarificationScheduler(app, owner)
    dialogue_runtime = app.state.workflow_dialogue_runtime = DialogueRuntime(owner.data_dir, parallel=True)
    def answer(context):
        from packages.dynamic_workflow.stage_kernel import answer_stage_question
        return answer_stage_question(context, transport=dialogue_runtime)
    owner.dialogue_executor = answer
    def propose(context):
        from packages.dynamic_workflow.stage_kernel import propose_clarification_assumption
        return propose_clarification_assumption(context)
    owner.clarification_proposer = propose
    listeners = app.state.workflow_bench_listeners = BenchListeners(owner.data_dir, owner.store.database)
    root = '/api/stage-workflows'

    @app.get(root)
    def catalog(project_id: str, conversation_id: str, approval_operation_id: str | None = None,
                approval_view: Literal['active','current','historical'] = 'active'):
        try:
            return owner.list(project_id,conversation_id,approval_operation_id=approval_operation_id,approval_view=approval_view)
        except ApprovalDestinationChanged as exc:
            return JSONResponse(status_code=409,content={'error':{'code':exc.code,'message':str(exc)}})

    @app.post(root+'/definitions')
    def define(body: Define):
        return owner.define(body.project_id,body.conversation_id,body.operation_id,
                              body.expected_revision,body.definition)

    @app.get(root+'/definitions/{ident}/improvements')
    def definition_improvements(ident: str, project_id: str, conversation_id: str,
                                revision: int = Query(ge=1,le=2**53-1),
                                before: int | None = Query(default=None,ge=1,le=2**53-1)):
        return owner.definition_improvements(project_id,conversation_id,ident,revision,before=before)

    @app.get(root+'/definitions/{ident}/improvements/{operation}')
    def definition_improvement_source(ident: str, operation: str, project_id: str, conversation_id: str,
                                      revision: int = Query(ge=1,le=2**53-1)):
        return owner.definition_improvements(project_id,conversation_id,ident,revision,operation=operation)

    @app.post(root+'/runs')
    def start(body: Start):
        return owner.start(body.project_id,body.conversation_id,body.operation_id,
                             body.definition_id,body.expected_definition_revision)

    @app.get(root+'/runs/{ident}')
    def get(ident: str, project_id: str, conversation_id: str):
        return owner.get(project_id,conversation_id,ident)

    @app.get(root+'/transition-receipts/{operation_id}')
    def transition_receipt(operation_id: str, project_id: str, conversation_id: str):
        return owner.transition_receipt(project_id,conversation_id,operation_id)

    @app.get(root+'/runs/{ident}/stages/{node_id}/planning-source')
    def planning_source(ident: str, node_id: str, project_id: str, conversation_id: str,
                        operation_id: str = Query(pattern=r'^[a-zA-Z0-9_-]{1,100}$')):
        return owner.planning_source(project_id,conversation_id,ident,node_id,operation_id)

    @app.get(root+'/runs/{ident}/stages/{node_id}/rework-preview')
    def rework_preview(ident: str, node_id: str, project_id: str, conversation_id: str):
        return owner.rework_preview(project_id,conversation_id,ident,node_id)

    @app.post(root+'/runs/{ident}/stages/{node_id}/bench-runs')
    def start_bench(ident: str, node_id: str, body: StartBench):
        return stage_bench.launch(owner, body.project_id, body.conversation_id, ident, node_id,
                                  body.operation_id, body.expected_revision, body.case_id, body.plan)

    @app.get(root+'/runs/{ident}/stages/{node_id}/bench-runs')
    def linked_bench_runs(ident: str, node_id: str, project_id: str, conversation_id: str):
        return JSONResponse(stage_bench.linked_runs(owner, project_id, conversation_id, ident, node_id),
                            headers={'Cache-Control': 'no-store'})

    @app.get(root+'/runs/{ident}/stages/{node_id}/bench-runs/{bench_id}')
    def bench_result(ident: str, node_id: str, bench_id: str, project_id: str, conversation_id: str):
        result = stage_bench.result(owner, project_id, conversation_id, ident, node_id, bench_id)
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})

    @app.post(root+'/runs/{ident}/stages/{node_id}/bench-runs/{bench_id}/supplement-review')
    def review_bench_supplement(ident: str, node_id: str, bench_id: str, body: BenchSupplementReview):
        scope = (body.project_id, body.conversation_id, ident, node_id)
        return stage_bench.review_supplement(owner, scope, bench_id, body.question_id, body.supplement_operation,
                                            body.operation_id, body.disposition, body.note)

    @app.post(root+'/runs/{ident}/stages/{node_id}/bench-runs/{bench_id}/late-reply-review')
    def review_bench_late_reply(ident: str, node_id: str, bench_id: str, body: BenchLateReplyReview):
        scope = (body.project_id, body.conversation_id, ident, node_id)
        return stage_bench.review_late_reply(owner, scope, bench_id, body.step, body.dispatch, body.frame_sha256,
                                             body.operation_id, body.disposition, body.note)

    @app.post(root+'/runs/{ident}/stages/{node_id}/bench-runs/{bench_id}/retests')
    def launch_bench_retest(ident: str, node_id: str, bench_id: str, body: BenchRetest):
        scope = (body.project_id, body.conversation_id, ident, node_id)
        return stage_bench.launch_retest(owner, scope, bench_id, body.operation_id, body.expected_revision)

    @app.post(root+'/runs/{ident}/stages/{node_id}/bench-runs/{bench_id}/analysis-recovery')
    def recover_bench_analysis(ident: str, node_id: str, bench_id: str, body: BenchAnalysisRecovery):
        scope = (body.project_id, body.conversation_id, ident, node_id)
        return stage_bench.recover_analysis(owner, scope, bench_id, body.step, body.source_dispatch, body.expected_revision)

    listener_root = root + '/runs/{ident}/stages/{node_id}/bench-runs/{bench_id}/listener'

    @app.get(listener_root)
    def read_bench_listener(ident: str, node_id: str, bench_id: str, project_id: str, conversation_id: str):
        stage_bench.listener_scope(owner, (project_id, conversation_id, ident, node_id), bench_id, live=False)
        return listeners.read(bench_id)

    @app.post(listener_root + '/start')
    def start_bench_listener(ident: str, node_id: str, bench_id: str, body: BenchListenerStart):
        scope = body.project_id, body.conversation_id, ident, node_id

        stage_bench.listener_scope(owner, scope, bench_id, live=True)
        return listeners.start(bench_id, body,
                               lambda: stage_bench.listener_current(owner.store.database, bench_id))

    @app.post(listener_root + '/stop')
    def stop_bench_listener(ident: str, node_id: str, bench_id: str, body: BenchListenerIdentity):
        stage_bench.listener_scope(owner, (body.project_id, body.conversation_id, ident, node_id), bench_id, live=False)
        return listeners.stop(bench_id, body.owner, body.operation_id)

    @app.get(listener_root + '/{operation_id}/trust')
    def download_bench_trust(ident: str, node_id: str, bench_id: str, operation_id: str,
                             project_id: str, conversation_id: str):
        stage_bench.listener_scope(owner, (project_id, conversation_id, ident, node_id), bench_id, live=True)
        return JSONResponse({"operation_id": operation_id, "certificate": listeners.certificate(bench_id, operation_id)},
                            headers={"Cache-Control": "no-store"})

    credential_root = root + '/runs/{ident}/stages/{node_id}/bench-runs/{bench_id}/credentials'

    @app.post(credential_root)
    def manage_bench_credential(ident: str, node_id: str, bench_id: str, body: BenchCredentialOperation):
        scope = body.project_id, body.conversation_id, ident, node_id
        return stage_bench.credential_operation(owner, scope, bench_id, body.operation_id, body.role,
                                                body.action, body.expected_version, bench_key)

    @app.get(credential_root+'/{operation_id}')
    def read_bench_credential_operation(ident: str, node_id: str, bench_id: str, operation_id: str,
                                        project_id: str, conversation_id: str):
        scope = project_id, conversation_id, ident, node_id
        return stage_bench.credential_receipt(owner, scope, bench_id, operation_id)

    @app.get(credential_root+'/{operation_id}/download')
    def download_bench_credential(ident: str, node_id: str, bench_id: str, operation_id: str,
                                  project_id: str, conversation_id: str):
        scope = project_id, conversation_id, ident, node_id
        content = stage_bench.credential_download(owner, scope, bench_id, operation_id, bench_key)
        filename = 'cirven-station-' + content['role'] + '.json'
        return JSONResponse(content, headers={
            'Cache-Control':'no-store',
            'Content-Disposition':f'attachment; filename="{filename}"',
        })

    @app.get(root+'/runs/{ident}/stages/{node_id}/bench-firmware')
    def bench_firmware(ident: str, node_id: str, project_id: str, conversation_id: str,
                       case_id: str | None = Query(default=None,min_length=1,max_length=100),
                       action_id: str | None = Query(default=None,min_length=1,max_length=100)):
        if (case_id is None) != (action_id is None):
            raise InvalidInput('请同时指定用例和实测动作')
        return owner.bench_firmware(project_id,conversation_id,ident,node_id,
                                    (case_id,action_id) if case_id is not None else None)

    @app.get(root+'/runs/{ident}/stages/{node_id}/improvements')
    def improvements(ident: str,node_id: str,project_id: str,conversation_id: str,
                     approval_sha256: str = Query(pattern=r'^[a-f0-9]{64}$')):
        return owner.improvements(project_id,conversation_id,ident,node_id,approval_sha256)

    @app.post(root+'/runs/{ident}/stages/{node_id}/improvements')
    def improve(ident: str,node_id: str,body: Improvement):
        request=body.model_dump(exclude={'operation_id','project_id','conversation_id'})
        return owner.apply_improvement(body.project_id,body.conversation_id,ident,node_id,body.operation_id,request)

    @app.get(root+'/runs/{ident}/stages/{node_id}/revision-impact')
    def revision_impact(ident: str, node_id: str, project_id: str, conversation_id: str,
                        revision: int = Query(ge=1,le=2**53-1)):
        impact = owner.revision_impact(project_id,conversation_id,ident,node_id,revision)
        return JSONResponse(impact,headers={'Cache-Control':'no-store'})

    @app.get(root+'/runs/{ident}/stages/{node_id}/revision-difference')
    def revision_difference(ident: str, node_id: str, project_id: str, conversation_id: str,
                            revision: int = Query(ge=1,le=2**53-1),
                            group: Literal['artifact','row'] | None = None,
                            row_id: str | None = Query(default=None,min_length=1,max_length=300),
                            offset: int = Query(default=0,ge=0,le=2**53-1)):
        if (group=='row')!=(row_id is not None) or (group is not None and offset):
            raise InvalidInput('对比请求的条目或分页条件无效')
        return owner.revision_difference(project_id,conversation_id,ident,node_id,revision,
                                         group=group,row_id=row_id,offset=offset)

    @app.get(root+'/runs/{ident}/coverage-overview')
    def coverage_overview(ident: str, project_id: str, conversation_id: str):
        return owner.coverage_overview(project_id,conversation_id,ident)

    @app.get(root+'/runs/{ident}/stages/{node_id}/coverage')
    def coverage(ident: str, node_id: str, project_id: str, conversation_id: str,
                 selector: Literal['ur','or'], row_id: str = Query(min_length=1,max_length=300)):
        return owner.coverage(project_id,conversation_id,ident,node_id,selector,row_id)

    @app.get(root+'/runs/{ident}/stages/{node_id}/rework-evidence')
    def rework_evidence(ident: str,node_id: str,project_id: str,conversation_id: str,
                        revision: int | None = Query(default=None,ge=1,le=2**53-1),
                        offset: int = Query(default=0,ge=0,le=2**53-1)):
        return owner.rework_evidence(project_id,conversation_id,ident,node_id,revision,offset)

    @app.get(root+'/runs/{ident}/stages/{node_id}/coverage-record')
    def coverage_record(ident: str, node_id: str, project_id: str, conversation_id: str,
                        row_id: str = Query(min_length=1,max_length=300), operation_id: str | None = None):
        return owner.coverage_record(project_id,conversation_id,ident,node_id,operation_id,row_id)

    @app.get(root+'/runs/{ident}/stages/{node_id}/attempts')
    def attempts(ident: str,node_id: str,project_id: str,conversation_id: str,operation_id: str | None=None):
        return owner.attempts(project_id,conversation_id,ident,node_id,operation_id)

    @app.get(root+'/runs/{ident}/stages/{node_id}/execution-record')
    def execution_record(ident: str,node_id: str,project_id: str,conversation_id: str,
                         operation_id: str = Query(pattern=r'^[a-zA-Z0-9_-]{1,100}$')):
        return owner.execution_record(project_id,conversation_id,ident,node_id,operation_id)

    @app.get(root+'/runs/{ident}/stages/{node_id}/connector-retry-record')
    def connector_retry_record(ident: str,node_id: str,project_id: str,conversation_id: str,
                               evidence_id: str = Query(pattern=r'^[a-f0-9]{32}$')):
        record = owner.connector_retry_record(project_id,conversation_id,ident,node_id,evidence_id)
        return JSONResponse(record,headers={'Cache-Control':'no-store'})

    @app.post(root+'/runs/{ident}/actions')
    def action(ident: str, body: Action):
        result = owner.action(body.project_id,body.conversation_id,ident,body.operation_id,
                              body.expected_revision,body.node_id,body.action,body.payload)
        if body.action in ('schedule_clarification','cancel_clarification'):
            app.state.workflow_clarification_scheduler.wake()
        return result

    @app.post(root+'/runs/{ident}/dialogue')
    def dialogue(ident: str, body: Dialogue):
        return owner.ask(body.project_id,body.conversation_id,ident,body.node_id,
                         body.operation_id,body.question,body.annotation_id,body.follow_up_id)

    @app.post(root+'/runs/{ident}/dialogue-prepare')
    def prepare_dialogue(ident: str, body: DialoguePreparation):
        context = owner.prepare_dialogue(body.project_id,body.conversation_id,ident,body.node_id)
        return {'status':dialogue_runtime.prepare(context) if context is not None else 'unavailable'}

    def file_attachment(name, data):
        return Response(data,media_type='application/octet-stream',
            headers={'Content-Disposition':"attachment; filename*=UTF-8''"+quote(name,safe=''),
                     'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})

    def download_record(record):
        from packages.dynamic_workflow.stage_workspace import read_evidence_file
        try:
            return file_attachment(*read_evidence_file(app.state.settings.data_dir,record))
        except (OSError,ValueError,RuntimeError):
            raise NotFound('找不到回执所对应的文件版本') from None

    @app.get(root+'/runs/{ident}/files/{evidence_id}')
    def download(ident: str,evidence_id: str,project_id: str,conversation_id: str):
        return download_record(owner.file_record(project_id,conversation_id,ident,evidence_id))

    @app.get(root+'/runs/{ident}/stages/{node_id}/manual-files/{receipt_id}/{file_id}')
    def manual_file(ident: str,node_id: str,receipt_id: str,file_id: str,project_id: str,conversation_id: str):
        return file_attachment(*owner.manual_file(project_id,conversation_id,ident,node_id,receipt_id,file_id))

    @app.get(root+'/runs/{ident}/stages/{node_id}/template-export')
    def template_export(ident: str,node_id: str,project_id: str,conversation_id: str,stage_session_id: str,
                        approval_sha256: str,format: Literal['template','text']='template'):
        from packages.dynamic_workflow.stage_template_export import export_stage_template

        scope = project_id,conversation_id,ident,node_id,stage_session_id,approval_sha256
        plain = format=='text'
        template,artifact,raw = owner.approved_template_document(*scope,plain=plain)
        try:
            filename,media,data = export_stage_template(template,artifact,raw,plain=plain)
        except (ValueError,TypeError,KeyError) as exc:
            raise InvalidInput(str(exc)) from None
        checked_template,checked_artifact,_ = owner.approved_template_document(*scope,plain=plain)
        if (checked_template,checked_artifact)!=(template,artifact):
            raise Conflict('原审核的文稿依据已变化，请重新读取。')
        return Response(data,media_type=media,headers={
            'Content-Disposition':"attachment; filename*=UTF-8''"+quote(filename,safe=''),
            'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})

    @app.get(root+'/runs/{ident}/stages/{node_id}/delivery-receipt')
    def delivery_receipt(ident: str,node_id: str,project_id: str,conversation_id: str,
                         approval_sha256: str = Query(pattern=r'^[a-f0-9]{64}$')):
        scope = project_id,conversation_id,ident,node_id,approval_sha256
        data = receipt_bytes(owner.delivery_receipt(*scope))
        _confirm_delivery_receipt(owner,scope,hashlib.sha256(data).hexdigest())
        filename = f'cirven-delivery-{approval_sha256[:12]}.json'
        return Response(data,media_type='application/json',
                        headers={'Content-Disposition':f'attachment; filename="{filename}"',
                                 'Cache-Control':'no-store'})

    @app.get(root+'/runs/{ident}/stages/{node_id}/delivery-bundle')
    def delivery_bundle(ident: str,node_id: str,project_id: str,conversation_id: str,
                        approval_sha256: str = Query(pattern=r'^[a-f0-9]{64}$')):
        scope = project_id,conversation_id,ident,node_id,approval_sha256
        stream, receipt_sha256 = _delivery_archive(owner,*scope)
        try:
            _confirm_delivery_receipt(owner,scope,receipt_sha256)
            return DeliveryArchiveResponse(stream,approval_sha256,receipt_sha256)
        except BaseException:
            stream.close()
            raise

    @app.get(root+'/runs/{ident}/stages/{node_id}/delivery-observation')
    def delivery_observation(ident: str,node_id: str,project_id: str,conversation_id: str,receipt_id: str,
                             approval_sha256: str = Query(pattern=r'^[a-f0-9]{64}$'),file_id: str | None = None):
        evidence = owner.delivery_observation(project_id,conversation_id,ident,node_id,approval_sha256,
                                              receipt_id,file_id=file_id)
        if file_id is not None:
            return file_attachment(*evidence)
        return JSONResponse(evidence,headers={'Cache-Control':'no-store'})

    @app.get(root+'/runs/{ident}/stages/{node_id}/delivery-planning-source')
    def delivery_planning_source(ident: str,node_id: str,project_id: str,conversation_id: str,
                                 approval_sha256: str = Query(pattern=r'^[a-f0-9]{64}$'),
                                 used_by_approval_sha256: str = Query(pattern=r'^[a-f0-9]{64}$'),
                                 source_approval_sha256: str = Query(pattern=r'^[a-f0-9]{64}$')):
        source = owner.delivery_planning_source(project_id,conversation_id,ident,node_id,approval_sha256,
                                                used_by_approval_sha256,source_approval_sha256)
        return JSONResponse(source,headers={'Cache-Control':'no-store'})

    @app.get(root+'/runs/{ident}/stages/{node_id}/delivery-bundle-reference')
    def delivery_bundle_reference(ident: str,node_id: str,project_id: str,conversation_id: str,
                                  approval_sha256: str = Query(pattern=r'^[a-f0-9]{64}$'),
                                  layout: Literal['canonical','legacy-windows'] = 'canonical'):
        scope = project_id,conversation_id,ident,node_id,approval_sha256
        archive_system = 0 if layout=='legacy-windows' else 3
        stream, receipt_sha256 = _delivery_archive(owner,*scope,archive_system=archive_system)
        with stream:
            size = stream.tell()
            stream.seek(0)
            archive = hashlib.sha256()
            chunks = []
            for chunk in iter(lambda: stream.read(DELIVERY_CHUNK_BYTES), b''):
                archive.update(chunk)
                chunks.append(hashlib.sha256(chunk).hexdigest())
        _confirm_delivery_receipt(owner,scope,receipt_sha256)
        return JSONResponse({'run_id':ident, 'approval_sha256':approval_sha256, 'bytes':size,
                             'chunk_bytes':DELIVERY_CHUNK_BYTES, 'sha256_chunks':chunks,
                             'archive_sha256':archive.hexdigest(),
                             'receipt_sha256':receipt_sha256},
                            headers={'Cache-Control':'no-store'})

    @app.get(root+'/runs/{ident}/stages/{node_id}/delivery-confirmation')
    def delivery_confirmation(ident: str,node_id: str,project_id: str,conversation_id: str,
                              approval_sha256: str = Query(pattern=r'^[a-f0-9]{64}$'),
                              receipt_sha256: str = Query(pattern=r'^[a-f0-9]{64}$')):
        scope = project_id,conversation_id,ident,node_id,approval_sha256
        _confirm_delivery_receipt(owner,scope,receipt_sha256)
        return JSONResponse({'run_id':ident,'approval_sha256':approval_sha256,'receipt_sha256':receipt_sha256},
                            headers={'Cache-Control':'no-store'})

    @app.get(root+'/runs/{ident}/stages/{node_id}/delivery-file')
    def delivery_file(ident: str,node_id: str,project_id: str,conversation_id: str,
                      approval_sha256: str = Query(pattern=r'^[a-f0-9]{64}$'),
                      item_id: str = Query(min_length=1,max_length=300)):
        return download_record(owner.delivery_file_record(project_id,conversation_id,ident,node_id,approval_sha256,item_id))

    @app.post(root+'/template')
    async def template(project_id: str=Form(),conversation_id: str=Form(),file: UploadFile=File()):
        from packages.dynamic_workflow.stage_templates import parse_stage_template
        from packages.dynamic_workflow.stage_template_export import describe_template
        with owner.store.connect() as db:
            owner._scope(db,project_id,conversation_id,write=True)
        try:
            content = await file.read(MAX_DOCUMENT_BYTES+1)
            parsed = describe_template(parse_stage_template(file.filename or '',content),content)
        except ValueError as exc:
            raise InvalidInput(str(exc)) from None
        finally:
            await file.close()
        return owner.save_template(project_id,conversation_id,parsed,raw=content)
