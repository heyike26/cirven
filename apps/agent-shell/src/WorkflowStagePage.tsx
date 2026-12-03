import {batch,createEffect,createMemo,createSignal,createUniqueId,For,Index,Show,onCleanup,onMount,untrack} from 'solid-js';
import {ApiError,operationId} from './api';
import {approvedDeliverableDownload,deliveryTestGapKey,deliveryTestGaps,draftKey,stageApi,templateDownload,type Catalog,type CoverageSelector,type DialogueReference,type ExecutionRecord,type FollowUpStatus,type FollowUpType,type ManualCheck,type NodeConfig,type RevisionBasis,type RunStage,type SourceClauseGap,type StageDialogue,type StageFollowUp,type StageInputSnapshot,type StageKind,type StageNode,type StageRun,type StageTemplate} from './stage-workflows';
import StageArtifact,{RuntimeFileEvidence,stageEventText,stageFieldLabel,Values,WorkflowReadingDetail,type Mark} from './StageArtifact';
import {StagePolicy} from './StageDefinitionEditor';
import WorkflowDialog,{WorkflowDraftNotice} from './WorkflowDialog';
import WorkflowDeliveryReceipt from './WorkflowDeliveryReceipt';
import WorkflowDeliveryTestGaps from './WorkflowDeliveryTestGaps';
import WorkflowPlanningSource from './WorkflowPlanningSource';
import WorkflowTemplateInput,{type TemplateReadState} from './WorkflowTemplateInput';
import WorkflowOriginalRequirements,{type OriginalRequirementDraft} from './WorkflowOriginalRequirements';
import WorkflowRequirementReview from './WorkflowRequirementReview';
import type {AmbiguousInputKind,DeliveryRecheckIssue,DeliveryTestAttachment,FollowUpReview,RevisionImpact,SourceReview,StageInputIdentity} from './stage-workflows';
import WorkflowReworkForm,{type ReworkDraft} from './WorkflowReworkForm';
import WorkflowReworkEvidence from './WorkflowReworkEvidence';
import WorkflowHardwareReadback,{WorkflowDeviceTransition} from './WorkflowHardwareReadback';
import WorkflowSimulatorEvidence from './WorkflowSimulatorEvidence';
import WorkflowRevisionDiff from './WorkflowRevisionDiff';
import WorkflowConnectorRetry from './WorkflowConnectorRetry';
import WorkflowImprovement,{hasImprovementSource} from './WorkflowImprovement';
import WorkflowBench from './WorkflowBench';
import WorkflowManualChecks,{benchPayload,manualActions,type ManualAction,type ManualDraft} from './WorkflowManualChecks';
import type {ManualFileUpload} from './workflow-manual-files';
import {WorkflowIcon} from './WorkflowIcon';
import {nativeCollaborationBridge} from './native-collaboration';
import {stageDraftSettledEvent,type StageDraftSettled} from './workflow-transition';
import './workflow-stage-detail.css';

const deliveryRecheckLabels:Record<DeliveryRecheckIssue['code'],[string,string]>={
 missing_program:['缺少已测试的程序','Tested program missing'],
 changed_program:['程序内容与已测试版本不同','Program differs from the tested version'],
 conflicting_program:['程序路径或版本有冲突','Program path or version conflicts'],
 program_permissions:['已测程序缺少读取或执行权限','Tested program lacks read or execute permission'],
 directory_permissions:['上级目录缺少进入权限','Parent folder lacks traverse permission'],
 directory_replay_required:['归档目录缺少通过的复测','Archive directory needs a passing replay'],
};
const inputConflictTitles:Record<AmbiguousInputKind,[string,string]>={
 requirements:['需求编号冲突','Conflicting requirement ID'],
 alternatives:['方案编号冲突','Conflicting decision ID'],
 cases:['测试用例编号冲突','Conflicting test case ID'],
 design:['设计编号冲突','Conflicting design ID'],
};

type Tr=(zh:string,en:string)=>string;
type ClarificationAssumption={basis_sha256:string;text:string};
type Draft={input:Record<string,string>;template?:StageTemplate|null;mark?:Mark;basis?:string;comment?:string;note?:string;followUp?:string;followUpType?:FollowUpType;followUpEdit?:string;question?:string;questionAnnotation?:string;questionFollowUp?:string;manual?:Record<string,ManualDraft>;rework?:ReworkDraft;reworkEdit?:string;originalChange?:OriginalRequirementDraft;sourceReview?:SourceReview;sourceReviewEdit?:string;followUpReview?:FollowUpReview;followUpReviewEdit?:string;clarificationAssumption?:ClarificationAssumption};
const topics=[
 ['background','项目背景','Project background'],['development_constraints','开发约束','Development constraints'],
 ['build_environment','编译环境','Build environment'],['runtime_environment','执行环境','Runtime environment'],
 ['code_map','代码图谱（如有）','Code map (optional)'],['other_constraints','其他约束（如有）','Other constraints (optional)']
] as const;
export default function WorkflowStagePage(p:{
 run:StageRun;node:StageNode;stage:RunStage;catalog:Catalog;t:Tr;busy:boolean;completed?:boolean;executing?:boolean;sending?:boolean;asking?:boolean;dialogueReadOnly?:boolean;actionError?:string;receiptPending?:boolean;
 onAsk?:(question:string,reference?:DialogueReference)=>Promise<boolean>;observeHistoricalDialogue?:boolean;
 onStop?:(operation:string)=>Promise<void>;stopSubmitting?:boolean;
 onRecheckInputs?:(signal:AbortSignal)=>Promise<boolean>;
 onInputSource?:(source:StageInputIdentity,number:string,signal:AbortSignal,gapKey?:string)=>Promise<boolean>;
 onSupplement?:(text:string,sourceType:FollowUpType,draftEdit?:string)=>Promise<boolean>;onStageVersion?:(id:string)=>void;
 onCoverage?:(selector:CoverageSelector,id:string,opener:HTMLButtonElement)=>void;
 inputVersions?:StageInputSnapshot[];
 onManageCapabilities:()=>void;onOpenKernelSettings?:()=>void;
 improvementReadOnly:boolean;onImprovementSaved:(definition:StageRun['definition'])=>void;onOpenImprovedDefinition:(id:string)=>void;
 onAction:(action:string,payload:Record<string,unknown>,onReceipt?:(stage:RunStage,op:string)=>void,
  pending?:{revision:number;onConflict?:()=>void;onFailure?:(message:string)=>void;draftEdit?:string;identity?:Record<string,unknown>})=>Promise<boolean>;onRef:(kind:StageKind,id:string)=>void;
}){
 const storageKey=draftKey(p.run,p.node.id,p.stage.stage_session_id);
 const [comparison,setComparison]=createSignal<RevisionBasis>();
 const [feedbackOpen,setFeedbackOpen]=createSignal(false);
 const [approvalIssuesOpen,setApprovalIssuesOpen]=createSignal(false);
 const [showingInputScope,setShowingInputScope]=createSignal(false);
 const [scopeCheck,setScopeCheck]=createSignal<'idle'|'checking'|'checked'|'failed'>('idle');
 const inputScopeIssue=()=>p.stage.input_scope_issue;
 const attachmentOffer=()=>inputScopeIssue()?.delivery_test_attachment;
 const [attachmentReview,setAttachmentReview]=createSignal<DeliveryTestAttachment>();
 const [attachmentSaved,setAttachmentSaved]=createSignal(false);
 const [attachmentSubmitted,setAttachmentSubmitted]=createSignal(false);
 let attachmentHeading:HTMLHeadingElement|undefined;
 const ambiguousInput=()=>inputScopeIssue()?.ambiguous_item;
 const testGaps=()=>deliveryTestGaps(inputScopeIssue());
 const [sourceSelectionChanged,setSourceSelectionChanged]=createSignal(false);
 const [openingInputSource,setOpeningInputSource]=createSignal(false);
 let inputSourceRequest:AbortController|undefined;
 onCleanup(()=>inputSourceRequest?.abort());
 const reviewRecheck=()=>p.run.approval_recheck;
 const [unverifiedDeliveryApproval,setUnverifiedDeliveryApproval]=createSignal<string>();
 const deliveryEvidenceLost=()=>!!p.stage.approval_sha256&&unverifiedDeliveryApproval()===p.stage.approval_sha256;
 const deliveryRecheck=()=>deliveryEvidenceLost()||!!reviewRecheck()?.some(item=>item.node_id===p.node.id);
 const historicalApproval=()=>!!p.observeHistoricalDialogue||deliveryRecheck();
 let deliveryStatusRequest:AbortController|undefined;
 function updateDeliveryEvidence(available:boolean){
  const approval=p.stage.approval_sha256;
  if(!p.onRecheckInputs||!approval||available&&!deliveryRecheck())return;
  setUnverifiedDeliveryApproval(available?undefined:approval);
  deliveryStatusRequest?.abort();
  const request=deliveryStatusRequest=new AbortController();
  void p.onRecheckInputs(request.signal).finally(()=>{
   if(deliveryStatusRequest===request)deliveryStatusRequest=undefined;
  });
 }
 onCleanup(()=>deliveryStatusRequest?.abort());
 const [recheckBasis,setRecheckBasis]=createSignal<{
  revision:number;sha256?:string;items:NonNullable<StageRun['approval_recheck']>;error?:string;
 }>();
 const [recheckRefresh,setRecheckRefresh]=createSignal<'idle'|'loading'|'failed'>('idle');
 let recheckRequest:AbortController|undefined;
 let recheckScroll:HTMLDivElement|undefined;
 onCleanup(()=>recheckRequest?.abort());
 const currentRecheck=()=>({
  revision:p.run.revision,sha256:p.run.approval_recheck_sha256,items:reviewRecheck()??[],
 });
 const recheckIsStale=()=>{
  const basis=recheckBasis();
  return !!basis&&(basis.revision!==p.run.revision||basis.sha256!==p.run.approval_recheck_sha256);
 };
 const recheckAction=()=>{
  const basis=recheckBasis();
  if(!basis)return 'close';
  if(recheckIsStale()||basis.error||basis.items.some(item=>item.reason==='unavailable'))return 'refresh';
  return basis.items.length?'reopen':'close';
 };
 const recheckBusy=()=>p.busy||workflowRunning()||recheckRefresh()==='loading';
 function closeRecheck(){
  recheckRequest?.abort();
  recheckRequest=undefined;
  batch(()=>{setRecheckBasis(undefined);setRecheckRefresh('idle');});
 }
 async function refreshRecheck(){
  const old=recheckBasis();
  if(!old||!p.onRecheckInputs||recheckBusy())return;
  const request=recheckRequest=new AbortController();
  setRecheckRefresh('loading');
  const read=await p.onRecheckInputs(request.signal);
  if(request.signal.aborted||recheckRequest!==request||recheckBasis()!==old)return;
  recheckRequest=undefined;
  if(!read){setRecheckRefresh('failed');return;}
  batch(()=>{setRecheckBasis(currentRecheck());setRecheckRefresh('idle');});
  if(recheckScroll)recheckScroll.scrollTop=0;
 }
 function actOnRecheck(){
  const basis=recheckBasis();
  if(!basis||recheckBusy())return;
  const action=recheckAction();
  if(action==='close'){closeRecheck();return;}
  if(action==='refresh'){void refreshRecheck();return;}
  const submitted={...basis,error:undefined};
  setRecheckBasis(submitted);
  void p.onAction('revise',{recheck_stale:true,recheck_sha256:basis.sha256},undefined,{
   revision:basis.revision,onFailure:message=>{
    if(recheckBasis()===submitted)setRecheckBasis({...submitted,error:message});
   },
  });
 }
 let scopeCheckRequest:AbortController|undefined;
 onCleanup(()=>scopeCheckRequest?.abort());
 const [sourceReviewTarget,setSourceReviewTarget]=createSignal<string>();
 let statusControl!:HTMLButtonElement;
 const [stopTarget,setStopTarget]=createSignal<string>();
 let stopTrigger:HTMLButtonElement|undefined,stoppedRecord:HTMLButtonElement|undefined,stopHadFocus=false;
 const [draftError,setDraftError]=createSignal('');
 function restore():Draft{try{const s=localStorage.getItem(storageKey);if(s){const parsed=JSON.parse(s);if(!parsed.input||typeof parsed.input!=='object')throw Error();
  const assumption=parsed.clarificationAssumption;
  if(assumption&&(typeof assumption.basis_sha256!=='string'||!/^[a-f0-9]{64}$/.test(assumption.basis_sha256)||
    typeof assumption.text!=='string'||assumption.text.length>1000))delete parsed.clarificationAssumption;
  const change=parsed.originalChange;
  if(change&&(typeof change.id!=='string'||typeof change.before!=='string'||typeof change.text!=='string'||
    typeof change.reason!=='string'||typeof change.remove!=='boolean')){
   delete parsed.originalChange;
   setDraftError(p.t('此节点的原文变更草稿无法读取。','The original requirement change draft could not be read.'));
  }
  const review=parsed.sourceReview;
  if(review&&(!/^[a-f0-9]{64}$/.test(review.basis_sha256)||!Array.isArray(review.source_ids)||
    review.source_ids.some((id:unknown)=>typeof id!=='string'||!/^UR-A?\d+$/.test(id))||
    (review.clause_ids!==undefined&&(!Array.isArray(review.clause_ids)||
     review.clause_ids.some((id:unknown)=>typeof id!=='string'||!/^UR-A?\d+#[1-9]\d*$/.test(id)))))){
   delete parsed.sourceReview;
   delete parsed.sourceReviewEdit;
   setDraftError(p.t('原文核对草稿无法读取，请重新核对。','The source review draft could not be read. Review the sources again.'));
  }
  const supplement=parsed.followUpReview;
  if(supplement&&(!/^[a-f0-9]{64}$/.test(supplement.basis_sha256)||!Array.isArray(supplement.follow_up_ids)||
    supplement.follow_up_ids.some((id:unknown)=>typeof id!=='string'||!/^[a-zA-Z0-9_-]{1,100}$/.test(id)))){
   delete parsed.followUpReview;
   delete parsed.followUpReviewEdit;
   setDraftError(p.t('补充要求核对草稿无法读取，请重新核对。','The follow-up review draft could not be read. Review the requests again.'));
  }
  return parsed;}}catch{setDraftError(p.t('此节点的本机草稿无法读取。','This stage’s local draft could not be read.'));}
  return {input:Object.fromEntries(Object.entries(p.stage.user_input??{}).filter((x):x is [string,string]=>typeof x[1]==='string'))};}
 const purposeName=createUniqueId();
 type Panel='tools'|'settings'|'input'|'activity'|'basis'|'execution'|'comments'|'rework'|'manual'|'bench';
 const [panel,setPanel]=createSignal<Panel|null>(null),[compactTools,setCompactTools]=createSignal(false);
 const [panelFromTools,setPanelFromTools]=createSignal(false);
 let toolsButton:HTMLButtonElement|undefined;
 const panelLabels:Record<Panel,[string,string]>={tools:['本步工具','Stage tools'],settings:['本步配置','Stage settings'],input:['阶段输入与模板','Stage inputs and template'],activity:['笔记与执行记录','Notes and activity'],basis:['本步依据','Approved inputs'],execution:['本次执行记录','Execution record'],comments:['审核批注','Review comments'],rework:['返回开发返工','Return to development'],manual:['人工实测','Manual observations'],bench:['台架联调','Bench coordination']};
 const [recordTarget,setRecordTarget]=createSignal<string>(),[executionRecord,setExecutionRecord]=createSignal<ExecutionRecord>();
 const [recordError,setRecordError]=createSignal('');
 const [recordRetry,retryRecord]=createSignal(0);
 const executionEvidence=createMemo(()=>new Map(executionRecord()?.evidence.map(item=>[item.id,item])));
 const liveRecordEpoch=createMemo(()=>recordTarget()===p.stage.operation_id?
  JSON.stringify([p.stage.status,p.stage.progress?.at,p.stage.execution_state]):'');
 let retryControl:HTMLButtonElement|undefined;
 let recordReturn:{index:number;operation:string;offset:number;scroll:number}|undefined;
 createEffect(()=>{
  const op=recordTarget();
  if(panel()!=='execution'||!op||!untrack(()=>p.stage.stage_session_id))return;
  recordRetry();
  liveRecordEpoch();
  const controller=new AbortController();
  if(untrack(executionRecord)?.operation_id!==op){setExecutionRecord(undefined);setRecordError('');}
  void untrack(()=>stageApi.executionRecord(p.run,p.stage,op,controller.signal))
   .then(record=>{if(!controller.signal.aborted&&record.operation_id===op){setExecutionRecord(record);setRecordError('');}})
   .catch(e=>{if(!controller.signal.aborted)setRecordError(e instanceof Error?e.message:String(e));});
  onCleanup(()=>controller.abort());
 });
 const [followUpsOpen,setFollowUpsOpen]=createSignal(false);
 const [conversationOpen,setConversationOpen]=createSignal(false),[askingMode,setAskingMode]=createSignal(false);
 const conversationId=createUniqueId();
 let dialogueInput:HTMLTextAreaElement|undefined,supplementInput:HTMLTextAreaElement|undefined;
 let dialogueTrigger:HTMLButtonElement|undefined,conversationOpener:HTMLElement|undefined;
 const bridge=nativeCollaborationBridge(globalThis);
 const [draft,setDraft]=createSignal<Draft>(restore());
 const [marking,setMarking]=createSignal(false);
 const [templateRead,setTemplateRead]=createSignal<TemplateReadState>();
 const parseBusy=()=>templateRead()?.kind==='reading';
 let templateRequest:AbortController|undefined;
 const reworkDraft=()=>{const value=draft().rework;return value&&typeof value.reason==='string'&&
  (value.target===undefined||typeof value.target==='string')?value:{reason:''};};
 const canRework=()=>p.node.kind==='testing'&&active()&&p.run.definition.nodes.some(n=>n.kind==='development'&&
  p.run.stages.some(s=>s.node_id===n.id&&s.status==='approved'))&&(p.stage.status==='failed'||
  p.stage.artifact?.items.some(x=>x.status==='failed'||x.status==='blocked')||
  p.stage.verified_evidence.some(r=>r.kind==='manual_check'&&'status' in r&&r.status==='blocked'));
 const [policy,setPolicy]=createSignal<NodeConfig|null>(null);
 let disposed=false,commentBox:HTMLTextAreaElement|undefined,pageRoot!:HTMLElement;
 onMount(()=>{
  const container=pageRoot.closest<HTMLElement>('.wf-studio')??pageRoot;
  const update=()=>setCompactTools(container.clientWidth<=749);
  const observer=new ResizeObserver(update);observer.observe(container);update();onCleanup(()=>observer.disconnect());
 });
 onCleanup(()=>{disposed=true;templateRequest?.abort();});
 onMount(()=>{
  const stage_session_id=p.stage.stage_session_id;
  if(!stage_session_id||!bridge?.setWorkflowOrbScope)return;
  const scope={project_id:p.run.project_id,run_id:p.run.id,node_id:p.node.id,stage_session_id};
  const unsubscribe=bridge.onWorkflowConversationOpen?.(target=>{
   if(target.stage_session_id!==scope.stage_session_id||target.node_id!==scope.node_id||target.run_id!==scope.run_id||target.project_id!==scope.project_id)return;
   if(target.intent==='annotate'&&reviewing()&&editable()){
    if(conversationOpen()&&!draft().mark)closeConversation(false);
    if(!draft().mark)setMarking(true);
    else commentBox?.focus({preventScroll:true});
   }else openConversation('question');
  });
  void bridge.setWorkflowOrbScope(scope).catch(()=>{});
  onCleanup(()=>{unsubscribe?.();void bridge.setWorkflowOrbScope?.(null).catch(()=>{});});
 });
 onMount(()=>{
  function settled(event:Event){
   const {key,field,edit}=(event as CustomEvent<StageDraftSettled>).detail;
   const editField=`${field}Edit` as const;
   if(key===storageKey&&draft()[editField]===edit)setDraft(previous=>({...previous,[field]:undefined,[editField]:undefined}));
  }
  window.addEventListener(stageDraftSettledEvent,settled);
  onCleanup(()=>window.removeEventListener(stageDraftSettledEvent,settled));
 });
 function save(patch:Partial<Draft>){
  const next={...draft(),...patch};
  if('followUp' in patch||'followUpType' in patch)next.followUpEdit=operationId();
  if('rework' in patch)next.reworkEdit=operationId();
  if('sourceReview' in patch||'followUpReview' in patch){
   const edit=operationId();
   if(next.sourceReview)next.sourceReviewEdit=edit;
   if(next.followUpReview)next.followUpReviewEdit=edit;
  }
  setDraft(next);
  try{localStorage.setItem(storageKey,JSON.stringify(next));setDraftError('');}
  catch{setDraftError(p.t('本机未能保存草稿，请保留此页。','Local draft saving failed. Keep this page open.'));}
  return next;
 }
 function field(key:string,value:string){save({input:{...draft().input,[key]:value}});}
 const active=()=>p.run.active_node_id===p.node.id;
 const editable=()=>active()&&!['approved','running','pending'].includes(p.stage.status)&&!p.busy;
 const reviewing=()=>p.stage.status==='review'&&active();
 const interrupted=()=>p.stage.status==='running'&&p.stage.execution_state==='interrupted';
 const annotationsById=createMemo(()=>new Map(p.stage.annotations.map(item=>[item.id,item])));
 const notesById=createMemo(()=>new Map(p.stage.notes.map(item=>[item.id,item])));
 // Activity is append-only within this stage session. Prepending a new row in the
 // display keeps every earlier entry at its original key, even when timestamps tie.
 const activityOrder=createMemo(()=>Array.from({length:p.stage.log.length},(_,i)=>p.stage.log.length-1-i));
 const openAnnotations=()=>p.stage.annotations.filter(a=>a.status==='open');
 const carriedAnnotations=()=>p.stage.annotations.filter(a=>a.status==='carried');
 const proposedAnnotations=()=>p.stage.annotations.filter(a=>a.status==='proposed');
 const [reviewComment,setReviewComment]=createSignal<string>();
 function reviewCommentValue(annotation:RunStage['annotations'][number]){
  const field=annotation.anchor?.field;
  if(annotation.target==='summary')return p.stage.artifact?.[field??'summary'];
  const row=p.stage.artifact?.items.find(item=>item.id===annotation.target);
  return field?row?.[field]:row;
 }
 async function confirmComment(annotation:RunStage['annotations'][number]){
  if(!editable()||!reviewing()||!annotation.resolution_sha256)return;
  if(await p.onAction('confirm_annotation',{id:annotation.id,resolution_sha256:annotation.resolution_sha256})
     &&!disposed&&reviewComment()===annotation.id){
   setReviewComment(undefined);
   queueMicrotask(()=>pageRoot.querySelector<HTMLElement>(`dialog[open] [data-comment-id="${CSS.escape(annotation.id)}"]`)?.focus({preventScroll:true}));
  }
 }
 const [commentResolution,setCommentResolution]=createSignal<{
  id:string;kind:'reanchor'|'withdraw';revision:number;target:string;field:string;reason:string;
 }>();
 const resolutionFields=()=>{
  const target=commentResolution()?.target;
  if(target==='summary')return ['summary'];
  const subject=p.stage.artifact?.items.find(row=>row.id===target);
  return Object.keys(subject??{}).filter(key=>key!=='id');
 };
 function editCarriedComment(id:string,kind:'reanchor'|'withdraw'){
  setCommentResolution({id,kind,revision:p.run.revision,target:'',field:'',reason:''});
  queueMicrotask(()=>{
   if(disposed||commentResolution()?.id!==id)return;
   const field=pageRoot.querySelector<HTMLElement>('dialog[open] [data-comment-resolution] :is(select,textarea)');
   const body=field?.closest<HTMLElement>('.wf-dialog-body');
   if(!field||!body)return;
   const bounds=field.getBoundingClientRect(),frame=body.getBoundingClientRect();
   body.scrollTop+=Math.min(0,bounds.top-frame.top)+Math.max(0,bounds.bottom-frame.bottom+8);
   field.focus({preventScroll:true});
  });
 }
 async function commitCarriedComment(){
  const form=commentResolution();
  if(!form||!editable())return;
  const withdrawing=form.kind==='withdraw';
  if(withdrawing?!form.reason.trim():!reviewing()||!form.target)return;
  const payload=withdrawing?{id:form.id,reason:form.reason.trim()}:
   {id:form.id,target:form.target,...(form.field?{field:form.field}:{})};
  if(await p.onAction(withdrawing?'withdraw_carried_annotation':'reanchor_annotation',payload,undefined,{revision:form.revision})
     &&!disposed&&commentResolution()===form){
   setCommentResolution(undefined);
   queueMicrotask(()=>pageRoot.querySelector<HTMLElement>(`dialog[open] [data-comment-id="${CSS.escape(form.id)}"]`)?.focus({preventScroll:true}));
  }
 }
 const followUps=()=>p.stage.follow_ups??[];
 const pendingFollowUps=()=>followUps().filter(item=>!item.processed_by&&!item.withdrawn_at);
 const followUpType=():FollowUpType=>p.node.kind==='requirements'&&draft().followUpType==='requirement'?'requirement':'instruction';
 const inFlightFollowUps=()=>p.stage.status==='running'?
  p.stage.log.findLast(event=>event.event==='started'&&event.operation_id===p.stage.operation_id)?.follow_up_ids:undefined;
 function followUpStatus(item:StageFollowUp):FollowUpStatus{
  if(item.withdrawn_at)return 'withdrawn';
  if(item.processed_by)return 'processed';
  const inFlight=inFlightFollowUps();
  return Array.isArray(inFlight)&&inFlight.includes(item.id)?'running':'queued';
 }
 function statusText(status:FollowUpStatus){
  return {
   queued:p.t('待随下次执行处理','Queued for the next run'),
   running:p.t('本次执行中','Included in the current run'),
   processed:p.t('已纳入执行','Included in a run'),
   withdrawn:p.t('已撤回','Withdrawn'),
  }[status];
 }
 function executionSummary(item:StageFollowUp){
  const event=item.processed_by&&p.stage.log.findLast(event=>event.event==='finished'&&event.operation_id===item.processed_by);
  return event&&typeof event.reply==='string'?event.reply:'';
 }
 const executing=()=>p.executing||p.stage.status==='running';
 const priorArtifactIssue=()=>p.stage.prior_artifact_issue||(p.stage.reuse_basis_issue
  ?p.t('复用来源需要复核，请重新生成。','Regenerate to replace the unverified reused result.'):undefined);
 const regenerationLabel=()=>openAnnotations().length
  ?p.t('重新生成并保留批注','Regenerate and keep comments'):p.t('重新生成','Regenerate');
 const activeQuestion=()=>p.stage.annotations.find(item=>item.id===draft().questionAnnotation);
 const activeFollowUp=()=>followUps().find(item=>item.id===draft().questionFollowUp);
 const conversationReference=createMemo(()=>{
  const mark=draft().mark;
  if(mark&&reviewing())return mark.anchor?.quote
   ?{label:p.t('引用原文','Selected text'),text:mark.anchor.quote,removable:false}:undefined;
  if(!askingMode()||!p.onAsk)return;
  const followUp=activeFollowUp(),annotation=activeQuestion();
  if(followUp)return {label:p.t('引用补充要求','Referenced request')+(followUp.source_id?' · '+followUp.source_id:''),
   text:followUp.text,removable:true};
  if(annotation)return {label:p.t('引用批注','Referenced comment')+' · '+annotation.target,
   text:annotation.comment,removable:true};
 });
 const [historicalReplies,setHistoricalReplies]=createSignal(new Map<string,StageDialogue>());
 createEffect(()=>{
  if(!p.observeHistoricalDialogue)return;
  const original=p.stage;
  const {stage_session_id,node_id}=original;
  const pending=new Map(original.dialogue?.filter(turn=>turn.status==='pending').map(turn=>[turn.id,turn]));
  if(!stage_session_id||!pending.size)return;
  const {id,project_id,conversation_id}=untrack(()=>p.run);
  const control=new AbortController();
  let timer:ReturnType<typeof setTimeout>;
  async function checkReplies(){
   try{
    const observed=await stageApi.list({project_id,conversation_id:stage_session_id!},control.signal);
    if(control.signal.aborted||p.stage!==original||observed.owner_conversation_id!==conversation_id)return;
    const source=observed.runs.find(run=>run.id===id&&run.project_id===project_id&&run.conversation_id===conversation_id);
    if(!source)return;
    const exact=(stage:RunStage)=>stage.stage_session_id===stage_session_id&&stage.node_id===node_id;
    const latest=observed.historical_stage??source.stages.find(exact);
    if(!latest||!exact(latest))return;
    const replies=new Map<string,StageDialogue>();
    for(const turn of latest.dialogue??[]){
     const before=pending.get(turn.id);
     if(turn.status==='pending'||!before||before.question!==turn.question||before.at!==turn.at||
        before.annotation_id!==turn.annotation_id||before.follow_up_id!==turn.follow_up_id)continue;
     pending.delete(turn.id);
     replies.set(turn.id,turn);
    }
    if(replies.size)setHistoricalReplies(previous=>new Map([...previous,...replies]));
   }catch(error){
    if(error instanceof ApiError&&[401,403,404,409].includes(error.status))return;
   }
   if(!control.signal.aborted&&pending.size)timer=setTimeout(checkReplies,1400);
  }
  timer=setTimeout(checkReplies,650);
  onCleanup(()=>{control.abort();clearTimeout(timer);});
 });
 const discussion=createMemo(()=>new Map([
  ...(p.stage.dialogue??[]).map(turn=>({id:'turn:'+turn.id,at:turn.at,turn:historicalReplies().get(turn.id)??turn} as const)),
  ...p.stage.log.filter(event=>event.event==='finished'&&(event.reply||event.questions||event.error)).slice(-12)
   .map(event=>({id:'attempt:'+String(event.operation_id??event.at),at:event.at,event} as const)),
 ].sort((a,b)=>a.at.localeCompare(b.at)).map(item=>[item.id,item] as const)));
 let conversationScroll:HTMLDivElement|undefined,followLatest=true;
 function scrollToLatest(){
  if(conversationScroll&&followLatest)conversationScroll.scrollTop=conversationScroll.scrollHeight;
 }
 function scrollWithinConversation(target:HTMLElement){
  const viewport=conversationScroll;
  if(!viewport?.contains(target))return;
  const bounds=target.getBoundingClientRect(),frame=viewport.getBoundingClientRect();
  const top=frame.top+viewport.clientTop+4,bottom=frame.top+viewport.clientTop+viewport.clientHeight-4;
  if(bounds.top<top)viewport.scrollTop+=bounds.top-top;
  else if(bounds.bottom>bottom)viewport.scrollTop+=bounds.bottom-bottom;
 }
 createEffect(()=>{
  if(!conversationOpen()||!conversationScroll)return;
  const observer=new ResizeObserver(scrollToLatest);
  observer.observe(conversationScroll);
  onCleanup(()=>observer.disconnect());
 });
 createEffect(()=>{
  if(!conversationOpen())return;
  discussion();
  if(followLatest){
   const frame=requestAnimationFrame(scrollToLatest);
   onCleanup(()=>cancelAnimationFrame(frame));
  }
 });
 function rememberConversationOpener(source?:HTMLElement){
  if(source)conversationOpener=source;
  else if(!conversationOpen())conversationOpener=document.activeElement instanceof HTMLElement?document.activeElement:undefined;
 }
 function openConversation(mode:'question'|'follow-up'=p.stage.questions.length&&!activeFollowUp()?'follow-up':'question'){
  const wasOpen=conversationOpen();
  rememberConversationOpener();
  setAskingMode(!!p.onAsk&&mode==='question');
  if(!wasOpen){
   if(mode==='question')setFollowUpsOpen(false);
   followLatest=true;
  }
  setConversationOpen(true);
  queueMicrotask(()=>{
   if(!conversationOpen())return;
   const input=draft().mark&&reviewing()?commentBox:askingMode()?dialogueInput:supplementInput;
   (input??conversationScroll?.closest('.wf-conversation-float')?.querySelector<HTMLButtonElement>('.wf-conversation-heading button'))?.focus({preventScroll:true});
  });
 }
 function closeConversation(restoreFocus=true){
  setImpactOpen(false);
  setConversationOpen(false);
  setAskingMode(false);
  const opener=conversationOpener;
  conversationOpener=undefined;
  if(restoreFocus&&opener?.isConnected&&opener!==document.body)opener.focus({preventScroll:true});
  if(restoreFocus&&document.activeElement!==opener)dialogueTrigger?.focus({preventScroll:true});
 }
 function questionFromAnnotation(id:string){
  save({questionAnnotation:id,questionFollowUp:undefined});
  openConversation('question');
 }
 function questionFromFollowUp(id:string){
  save({questionFollowUp:id,questionAnnotation:undefined});
  openConversation('question');
 }
 function revealFollowUp(id:string){
  followLatest=false;
  setFollowUpsOpen(true);
  requestAnimationFrame(()=>{
   const row=Array.from(conversationScroll?.querySelectorAll<HTMLElement>('[data-follow-up]')??[])
    .find(item=>item.dataset.followUp===id);
   if(row){row.focus({preventScroll:true});scrollWithinConversation(row);}
  });
 }
 onMount(()=>{
  function restoreFollowUp(event:Event){
   const detail=(event as CustomEvent<{id:string;asking:boolean;scroll:number;executionOpen:boolean}>).detail;
   if(!followUps().some(item=>item.id===detail.id))return;
   if(!conversationOpen())rememberConversationOpener(dialogueTrigger);
   followLatest=false;
   batch(()=>{setAskingMode(detail.asking&&!!p.onAsk);setFollowUpsOpen(true);setConversationOpen(true);});
   const row=[...conversationScroll?.querySelectorAll<HTMLElement>('[data-follow-up]')??[]].find(element=>element.dataset.followUp===detail.id);
   const execution=row?.querySelector<HTMLDetailsElement>('.wf-followup-execution');
   if(execution)execution.open=detail.executionOpen;
   const opener=row?.querySelector<HTMLButtonElement>('[data-coverage-source]');
   if(conversationScroll&&opener){
    conversationScroll.scrollTop=detail.scroll;
    scrollWithinConversation(opener);
    opener.focus({preventScroll:true});
   }
  }
  pageRoot.addEventListener('workflow-restore-follow-up',restoreFollowUp);
  onCleanup(()=>pageRoot.removeEventListener('workflow-restore-follow-up',restoreFollowUp));
 });
 async function askQuestion(){
  const {question:content='',questionAnnotation:annotation,questionFollowUp:followUp}=draft();
  if(!p.onAsk||p.asking||inputScopeIssue()||priorArtifactIssue()||!content.trim())return;
  setFollowUpsOpen(false);
  followLatest=true;
  const reference=followUp?{followUpId:followUp}:annotation?{annotationId:annotation}:undefined;
  if(await p.onAsk(content.trim(),reference)&&!disposed&&content===draft().question&&annotation===draft().questionAnnotation&&followUp===draft().questionFollowUp){
   save({question:''});
  }
 }
 const amending=()=>p.stage.status==='approved'&&!reviewRecheck()&&!deliveryEvidenceLost()&&!!p.onSupplement;
 const [impactOpen,setImpactOpen]=createSignal(false);
 const [revisionImpact,setRevisionImpact]=createSignal<RevisionImpact>();
 const [impactError,setImpactError]=createSignal('');
 const showingImpact=()=>impactOpen()&&conversationOpen()&&amending();
 createEffect(()=>{
  const stageSession=p.stage.stage_session_id;
  if(!showingImpact()||!stageSession)return;
  const request=new AbortController();
  const basis={project_id:p.run.project_id,run_id:p.run.id,node_id:p.node.id,
   stage_session_id:stageSession,revision:p.run.revision};
  setRevisionImpact(undefined);
  setImpactError('');
  onCleanup(()=>request.abort());
  void stageApi.revisionImpact(basis,request.signal).then(impact=>{
   if(!request.signal.aborted)setRevisionImpact(impact);
  }).catch(error=>{
   if(!request.signal.aborted)setImpactError(error instanceof Error?error.message:String(error));
  });
 });
 const workflowRunning=()=>p.executing||p.run.stages.some(s=>s.status==='running');
 const previousVersion=()=>p.stage.log.findLast(event=>
  (event.event==='revised'||event.event==='rework')&&typeof event.previous_session_id==='string')?.previous_session_id as string|undefined;
 const hasComparison=()=>!!p.stage.stage_session_id&&!!p.stage.artifact&&!!previousVersion();
 const canCompare=()=>hasComparison()&&!p.stage.error&&(p.stage.status==='review'||p.stage.status==='approved');
 function openComparison(){
  const stageSession=p.stage.stage_session_id;
  if(!stageSession||!canCompare())return;
  setComparison({project_id:p.run.project_id,run_id:p.run.id,node_id:p.node.id,
   stage_session_id:stageSession,revision:p.run.revision});
 }
 const template=()=>draft().template===undefined?p.stage.template:draft().template;
 const activePolicy=()=>policy()??p.stage.config;
 function canSavePolicy(){
  if(!editable())return false;
  if(p.stage.status==='failed'||p.stage.status==='needs_input')return true;
  const next=policy(),saved=p.stage.config;
  if(!next)return false;
  if(next.kernel!==saved.kernel||next.max_subagents!==saved.max_subagents)return true;
  return (['skills','tools','mcp'] as const).some(category=>{
   const before=saved.capabilities[category],after=next.capabilities[category];
   return before.length!==after.length||after.some(id=>!before.includes(id));
  });
 }
 async function parseFile(file:File){
  if(!editable())return;
  const controller=new AbortController();
  templateRequest?.abort();
  templateRequest=controller;
  setTemplateRead({kind:'reading',name:file.name});
  const current=()=>!disposed&&templateRequest===controller;
  try{
   const result=await stageApi.template({project_id:p.run.project_id,conversation_id:p.run.conversation_id},file,controller.signal);
   if(!current())return;
   batch(()=>{
    if(active()&&!['approved','pending','running'].includes(p.stage.status))save({template:result});
    setTemplateRead(undefined);
   });
  }catch(error){
   if(current())setTemplateRead({kind:'failed',name:file.name,message:error instanceof Error?error.message:String(error)});
  }finally{
   if(templateRequest===controller)templateRequest=undefined;
  }
 }
 function returnToMark(id:string,field?:string){requestAnimationFrame(()=>{
  if(disposed)return;
  if(id==='summary'){
   const summary=pageRoot.querySelector<HTMLElement>('.wf-summary');
   summary?.focus({preventScroll:true});
   summary?.scrollIntoView({block:'nearest',behavior:'instant'});
  }
  else pageRoot.querySelector('.wf-artifact')?.dispatchEvent(new CustomEvent('workflow-reveal-row',{detail:{id,field}}));
 });}
 function revealReferencedMark(target:string){
  if(window.innerWidth<1250)closeConversation();
  returnToMark(target);
 }
 function dismissMark(){
  save({mark:undefined,comment:''});
  closeConversation();
 }
 function mark(value:Mark,source?:HTMLElement){
  rememberConversationOpener(source);
  setMarking(false);save({mark:value,basis:p.stage.operation_id});
  setAskingMode(!!p.onAsk);setConversationOpen(true);
  queueMicrotask(()=>commentBox?.focus({preventScroll:true}));
 }
 async function annotate(){const pending=draft(),target=pending.mark;if(!target||!pending.comment?.trim())return;
 if(pending.basis!==p.stage.operation_id){setDraftError(p.t('交付物已有新版本，请重新选择要批注的位置。原批注文字已保留。','The output changed. Select its new location to keep this comment.'));return;}
  await p.onAction('annotate',{...target,comment:pending.comment.trim()},(stage,op)=>{
   if(disposed||pending.mark!==draft().mark||pending.comment!==draft().comment||pending.basis!==draft().basis)return;
   const saved=stage.annotations.find(item=>item.created_operation_id===op);
   if(!saved){setDraftError(p.t('未能定位批注回执，文字仍保留。','Could not locate the saved comment. Your text is preserved.'));return;}
   save({mark:undefined,comment:'',questionAnnotation:saved.id,questionFollowUp:undefined});
   if(p.onAsk)openConversation('question');
   else returnToMark(target.target);
  });
 }
 async function sendFollowUp(){
  const content=draft().followUp??'';
  if(!p.onSupplement||!content.trim()||p.sending||(p.busy&&!executing())||(amending()&&workflowRunning()))return;
  const edit=draft().followUpEdit??save({followUp:content}).followUpEdit;
  if(await p.onSupplement(content.trim(),followUpType(),edit)&&!disposed&&conversationOpen()&&!askingMode()&&!draft().mark){
   setFollowUpsOpen(true);
   requestAnimationFrame(scrollToLatest);
  }
 }
 type ConnectorAcknowledgement={operation_id:string|null;evidence_ids:string[]};
 const [retryPrompt,setRetryPrompt]=createSignal<{ack:ConnectorAcknowledgement;annotationIds?:string[];assumption?:ClarificationAssumption}>();
 const clarification=()=>p.stage.clarification;
 const [clarificationError,setClarificationError]=createSignal('');
 const [waitMinutes,setWaitMinutes]=createSignal('60');
 const [waitMode,setWaitMode]=createSignal<'declared'|'model'>('declared');
 const waitModeName=createUniqueId();
 const waitPlan=()=>p.stage.clarification_wait;
 const activeWait=()=>waitPlan()?.state==='waiting'?waitPlan():undefined;
 const waitingDuration=()=>{
  const value=Number(waitMinutes());
  return Number.isSafeInteger(value)&&value>=1&&value<=10080?value*60:undefined;
 };
 let waitNotice:HTMLDivElement|undefined,waitDisclosure:HTMLElement|undefined;
 const showDeadline=(seconds:number)=>new Date(seconds*1000).toLocaleString(p.t('zh-CN','en'));
 async function editWait(next:'schedule'|'cancel'){
  const choice=clarificationDraft(),wait=activeWait(),duration=waitingDuration(),basis=clarification();
  const scheduling=next==='schedule';
  const mode=waitMode();
  if(scheduling?(!basis||!duration||!!wait||mode==='declared'&&!choice?.text.trim()):!wait)return;
  setClarificationError('');
  const payload=scheduling?{basis_sha256:basis!.basis_sha256,wait_seconds:duration,mode,
   ...(mode==='declared'?{assumption:choice!.text}:{})}:{id:wait!.id};
  if(await p.onAction(scheduling?'schedule_clarification':'cancel_clarification',payload,undefined,
      {revision:p.run.revision,onFailure:setClarificationError})&&!disposed){
   queueMicrotask(()=>{
    const target=scheduling?waitNotice:waitDisclosure;
    const body=target?.closest<HTMLElement>('.wf-dialog-body');
    if(!target?.isConnected||!body)return;
    const bounds=target.getBoundingClientRect(),frame=body.getBoundingClientRect();
    body.scrollTop+=bounds.top<frame.top?bounds.top-frame.top:
     Math.max(0,bounds.bottom-frame.bottom+8);
    target.focus({preventScroll:true});
   });
  }
 }
 const clarificationDraft=()=>{
  const value=draft().clarificationAssumption;
  return value?.basis_sha256===clarification()?.basis_sha256?value:undefined;
 };
 const clarificationReady=()=>{
  const current=clarification();
  if(!current||current.follow_up_ids.length)return true;
  const fields=['answer',...(p.node.kind==='init'?topics.map(topic=>topic[0]):
   p.node.kind==='requirements'&&!p.stage.original_urs?['ur']:[])];
  const normalized=(value:unknown)=>typeof value==='string'?value.trim().replace(/\s+/g,' '):'';
  const changed=fields.filter(key=>Object.hasOwn(draft().input,key)&&
   normalized(draft().input[key])!==normalized(p.stage.user_input[key]));
  return changed.some(key=>!!normalized(draft().input[key]))||
   changed.length===0&&current.recorded_input_fields.length>0;
 };
 createEffect(()=>{if(!feedbackOpen())setClarificationError('');});
 const pendingConnectors=()=>p.stage.connector_retry?.evidence??[];
 const retryAcknowledgement=createMemo(()=>{
  const pending=p.stage.connector_retry;
  if(pending?.evidence.length)return {operation_id:pending.operation_id,evidence_ids:pending.evidence.map(item=>item.id).sort()};
 });
 const currentRetry=()=>{
  const shown=retryPrompt(),current=retryAcknowledgement();
  if(!shown||!current||!editable()||shown.ack.operation_id!==current.operation_id)return;
  if(shown.assumption&&shown.assumption.basis_sha256!==clarification()?.basis_sha256)return;
  if(shown.ack.evidence_ids.length===current.evidence_ids.length&&
   shown.ack.evidence_ids.every((id,i)=>id===current.evidence_ids[i]))return shown;
 };
 createEffect(()=>{if(retryPrompt()&&!currentRetry())setRetryPrompt(undefined);});
 function submitExecution(ids?:string[],ack?:ConnectorAcknowledgement,assumption?:ClarificationAssumption){
  if(parseBusy()||inputScopeIssue()||ids?.length&&priorArtifactIssue())return;
  if(assumption?assumption.basis_sha256!==clarification()?.basis_sha256:!clarificationReady())return;
  const input={...draft().input};
  if(p.stage.original_urs)delete input.ur;
  const reportLocally=!!clarification()&&feedbackOpen()&&!ack;
  setClarificationError('');
  return p.onAction('execute',{user_input:input,template:template()??null,...(ids?{annotation_ids:ids}:{}),
   ...(ack?{connector_retry_ack:ack}:{}),...(assumption?{clarification_assumption:assumption}:{})},
   assumption?()=>{
    if(!disposed&&draft().clarificationAssumption===assumption)save({clarificationAssumption:undefined});
   }:undefined,reportLocally?{revision:p.run.revision,onFailure:setClarificationError}:undefined);
 }
 function execute(ids?:string[],assumption?:ClarificationAssumption){
  if(inputScopeIssue()||ids?.length&&priorArtifactIssue())return;
  const ack=retryAcknowledgement();
  if(ack){setRetryPrompt({ack,annotationIds:ids,assumption});return;}
  return submitExecution(ids,undefined,assumption);
 }
 function confirmRetry(){
  const decision=currentRetry();
  if(!decision)return;
  setRetryPrompt(undefined);
  void submitExecution(decision.annotationIds,decision.ack,decision.assumption);
 }
 const retrySelection=createMemo(()=>{
  if(priorArtifactIssue())return undefined;
  const start=p.stage.log.findLast(event=>event.event==='started'&&event.operation_id===p.stage.operation_id);
  const ids=start?.annotation_ids;
  if(!Array.isArray(ids)||!ids.length)return undefined;
  const available=new Set(openAnnotations().map(a=>a.id));
  return ids.every((id):id is string=>typeof id==='string'&&available.has(id))?ids:undefined;
 });
 function openAttempt(op:unknown,origin?:{index:number;button:HTMLButtonElement}){
  if(typeof op!=='string'||!p.stage.stage_session_id)return;
  const body=origin?.button.closest<HTMLElement>('.wf-dialog-body');
  recordReturn=panel()==='activity'&&origin&&body?{
   index:origin.index,operation:op,scroll:body.scrollTop,
   offset:origin.button.getBoundingClientRect().top-body.getBoundingClientRect().top-body.clientTop,
  }:undefined;
  setRecordTarget(op);openPanel('execution',!!recordReturn);
 }
 async function recoverAttempt(){
  const op=p.stage.operation_id;
  if(!op||!await p.onAction('recover',{})||disposed)return;
  if(feedbackAvailable())statusControl.focus({preventScroll:true});
  openAttempt(op);
 }
 function evidenceLabel(item:ExecutionRecord['evidence'][number]){
  const labels:Record<string,[string,string]>={file:['文件版本','File version'],check:['检查','Check'],
   build:['构建','Build'],design_item:['开发项','Development item'],package:['交付包','Package'],
   connector_call:['MCP 调用','MCP call']};
  return p.t(...(labels[item.kind]??['执行记录','Recorded action']));
 }
 const recoveryHref=(id:string)=>stageApi.evidenceFileHref(p.run,p.stage.stage_session_id!,id);
 const fileRecords=()=>[p.stage,...p.run.stages.filter(s=>s.status==='approved'&&p.node.inputs.includes(s.node_id))].flatMap(s=>s.verified_evidence??[]).filter(e=>e.kind==='file');
 const filenameHref=(id:string)=>fileRecords().some(e=>e.id===id)?'/api/stage-workflows/runs/'+encodeURIComponent(p.run.id)+'/files/'+encodeURIComponent(id)+'?'+new URLSearchParams({project_id:p.run.project_id,conversation_id:p.run.conversation_id}):undefined;
 const currentProgress=()=>{
  if(p.stage.coverage_review_required)return null;
  const {status,progress,error,approval_issues:issues}=p.stage;
  if(status==='running')return !interrupted()&&progress&&Number.isFinite(progress.total)&&progress.total>0?progress:null;
  if(status!=='approved'&&(status!=='review'||error||issues?.length!==0))return null;
  const source=p.node.kind==='development'?'design':p.node.kind==='testing'?'cases':undefined;
  if(!source)return null;
  const total=new Set(sameStage(source).flatMap(node=>inputStage(node.id)?.artifact?.items.map(row=>row.id)??[])).size;
  return total?{completed:total,total,message:''}:null;
 };
 const sameStage=(kind:StageKind)=>p.run.definition.nodes.filter(n=>n.kind===kind&&p.node.inputs.includes(n.id));
 const inputStage=(id:string)=>(p.inputVersions??p.run.stages).find(s=>s.node_id===id&&s.status==='approved');
 const approvedInputs=createMemo(()=>new Map(p.node.inputs.flatMap(id=>{
  const node=p.run.definition.nodes.find(n=>n.id===id),stage=inputStage(id);
  return node&&stage?[[id,{node,stage}] as const]:[];
 })));
 const hasBasis=()=>['development','delivery','custom','init'].includes(p.node.kind)&&approvedInputs().size>0;
 const upstreamCases=()=>sameStage('cases').flatMap(n=>inputStage(n.id)?.artifact?.items??[]);
 const upstreamRequirements=()=>sameStage('requirements').flatMap(n=>inputStage(n.id)?.artifact?.items??[]);
 async function readScenarioBasis(row:string,signal:AbortSignal){
  const {stage_session_id,node_id,operation_id}=p.stage;
  if(!stage_session_id)throw new Error('Design session unavailable');
  const record=await stageApi.coverageRecord({project_id:p.run.project_id,run_id:p.run.id},
   {stage_session_id,node_id,operation_id,row_id:row},signal);
  const items=(kind:StageKind)=>record.inputs.filter(source=>p.run.definition.nodes.some(node=>node.id===source.node_id&&node.kind===kind))
   .flatMap(source=>source.artifact.items);
  return {cases:items('cases'),requirements:items('requirements'),decisions:items('alternatives')};
 }
 const manualOptions=createMemo(()=>p.node.kind==='testing'?manualActions(upstreamCases()):[]);
 const manualRecords=()=>p.stage.verified_evidence.filter((item):item is ManualCheck=>item.kind==='manual_check');
 const manualOnly=()=>manualOptions().length>0&&upstreamCases().every(row=>Array.isArray(row.actions)&&
  row.actions.length>0&&row.actions.every(action=>action.method==='manual_observation'));
 const canRecordManual=()=>active()&&['ready','review'].includes(p.stage.status)&&!p.sending&&!inputScopeIssue();
 const [manualFailure,setManualFailure]=createSignal<{key:string;draft:ManualDraft;message:string}>();
 const currentManualFailure=()=>{
  const failed=manualFailure();
  return failed&&draft().manual?.[failed.key]===failed.draft?failed:undefined;
 };
 async function recordManual(action:ManualAction,value:ManualDraft,attachments:ManualFileUpload[]){
  if(inputScopeIssue())return false;
  setManualFailure(undefined);
  const revision=value.pendingRevision??p.run.revision;
  const pending=value.pendingRevision===revision?value:{...value,pendingRevision:revision};
  if(pending!==value)save({manual:{...draft().manual,[action.key]:pending}});
  let submittedDraft=pending;
  const current=()=>!disposed&&draft().manual?.[action.key]===submittedDraft;
  const fields={case_id:action.caseId,action_id:action.id,status:pending.status,
   environment:pending.environment,observation:pending.observation,bench:benchPayload(pending.bench)};
  return p.onAction('record_manual_check',attachments.length?{...fields,attachments}:fields,()=>{
    if(!current())return;
    const manual={...draft().manual};delete manual[action.key];save({manual});
  },{revision,identity:attachments.length?{...fields,attachments:attachments.map(({id,name})=>({id,name}))}:undefined,onConflict:()=>{
    if(!current())return;
    submittedDraft={...pending,pendingRevision:undefined};
    save({manual:{...draft().manual,[action.key]:submittedDraft}});
  },onFailure:message=>{
    if(current())setManualFailure({key:action.key,draft:submittedDraft,message});
  }});
 }
 const workStatus=()=>p.stage.status;
 const approvalIssues=()=>{
  const issues=reviewing()||p.stage.source_clarification_ids?.length?p.stage.approval_issues??[]:[];
  const prior=priorArtifactIssue();
  return prior&&!issues.includes(prior)?[prior,...issues]:issues;
 };
 const hasApprovalIssues=()=>!!inputScopeIssue()||approvalIssues().length>0;
 const visibleApprovalIssues=()=>showingInputScope()?approvalIssues().filter(issue=>issue!==inputScopeIssue()?.message):approvalIssues();
 const designSourceMismatch=()=>p.node.kind==='design'&&!!ambiguousInput()?.sources.some(source=>!p.node.inputs.includes(source.node_id));
 const conflictTitle=()=>designSourceMismatch()?p.t('需求来源不一致','Requirement sources differ'):
  p.t(...inputConflictTitles[ambiguousInput()?.source_kind??(p.node.kind==='development'?'design':'requirements')]);
 const deliveryTestGapTitle=()=>p.t('测试覆盖有缺项','Test coverage incomplete');
 const scopeTitle=()=>testGaps().length?deliveryTestGapTitle():ambiguousInput()?conflictTitle():p.t('上游待恢复','Waiting for upstream');
 const inputScopeTitle=()=>attachmentReview()?p.t('接入已通过测试','Attach passing tests'):testGaps().length
  ?deliveryTestGapTitle()+(testGaps().length>1?` · ${testGaps().length}`:'')
  :ambiguousInput()?conflictTitle():p.t('核查上游会话','Check upstream session');
 const inputSourceName=(id:string)=>p.run.definition.nodes.find(node=>node.id===id)?.name??id;
 const [gapTarget,setGapTarget]=createSignal<{message:string;operation?:string;scrollTop:number}>();
 let approvalIssueContent:HTMLDivElement|undefined;
 let gapHeading:HTMLHeadingElement|undefined;
 const approvalIssueScroller=()=>approvalIssueContent?.closest<HTMLElement>('.wf-dialog-body');
 const sourceGapRows=createMemo(()=>new Map(showingInputScope()?[]:(p.stage.source_clause_gaps??[])
  .filter(gap=>{
   const raw=p.stage.source_urs?.[gap.source_id],parts=p.stage.source_clauses?.[gap.source_id];
   return typeof raw==='string'&&!!parts&&gap.clauses.length>0&&gap.clauses.every(number=>typeof parts[number-1]==='string');
  }).map(gap=>[gap.message,gap])));
 const sourceGapDetail=()=>{
  const target=gapTarget();
  return target&&target.operation===p.stage.operation_id&&visibleApprovalIssues().includes(target.message)
   ?sourceGapRows().get(target.message):undefined;
 };
 function openSourceGap(gap:SourceClauseGap){
  const body=approvalIssueScroller();
  setGapTarget({message:gap.message,operation:p.stage.operation_id,scrollTop:body?.scrollTop??0});
  if(body)body.scrollTop=0;
  queueMicrotask(()=>{if(!disposed&&sourceGapDetail())gapHeading?.focus({preventScroll:true});});
 }
 function returnFromSourceGap(){
  const previous=gapTarget();
  setGapTarget(undefined);
  queueMicrotask(()=>{
   if(disposed||!approvalIssuesOpen()||!previous)return;
   const body=approvalIssueScroller();
   if(body)body.scrollTop=previous.scrollTop;
   const back=Array.from(approvalIssueContent?.querySelectorAll<HTMLButtonElement>('[data-source-gap]')??[])
    .find(button=>button.dataset.sourceGap===previous.message);
   (back??approvalIssueContent)?.focus({preventScroll:true});
  });
 }
 createEffect(()=>{if(gapTarget()&&!sourceGapDetail())returnFromSourceGap();});
 function resetInputSource(){
  inputSourceRequest?.abort();
  setOpeningInputSource(false);
  setSourceSelectionChanged(false);
 }
 function closeApprovalIssues(){
  scopeCheckRequest?.abort();
  resetInputSource();
  setGapTarget(undefined);
  setAttachmentReview(undefined);
  setAttachmentSaved(false);
  setAttachmentSubmitted(false);
  setApprovalIssuesOpen(false);
 }
 function reviewAttachment(){
  const offer=attachmentOffer();
  if(!offer||p.busy||!editable())return;
  resetInputSource();
  setAttachmentSubmitted(false);
  setAttachmentReview(offer);
  queueMicrotask(()=>{if(!disposed&&attachmentReview())attachmentHeading?.focus({preventScroll:true});});
 }
 function returnToAttachmentGaps(){
  setAttachmentReview(undefined);
  setAttachmentSubmitted(false);
  queueMicrotask(()=>approvalIssueContent?.querySelector<HTMLButtonElement>('[data-review-test-attachment]')?.focus({preventScroll:true}));
 }
 async function applyAttachment(offer:DeliveryTestAttachment){
  if(p.busy||!editable()||attachmentOffer()?.basis_sha256!==offer.basis_sha256)return;
  setAttachmentSubmitted(true);
  const applied=await p.onAction('attach_delivery_tests',{basis_sha256:offer.basis_sha256},undefined,{revision:offer.run_revision});
  if(applied&&attachmentReview()?.basis_sha256===offer.basis_sha256)setAttachmentSaved(true);
 }
 async function recheckInputScope(){
  if(!inputScopeIssue()||!p.onRecheckInputs||scopeCheck()==='checking')return;
  const request=new AbortController();
  scopeCheckRequest=request;
  setScopeCheck('checking');
  const ok=await p.onRecheckInputs(request.signal);
  if(!request.signal.aborted){
   setScopeCheck(ok?'checked':'failed');
   if(ok)setSourceSelectionChanged(false);
  }
 }
 async function openIssueSource(source:StageInputIdentity,number:string,gapKey?:string){
  if(!p.onInputSource||openingInputSource())return;
  const request=inputSourceRequest=new AbortController();
  setOpeningInputSource(true);
  const opened=await p.onInputSource(source,number,request.signal,gapKey);
  if(!request.signal.aborted){
   setOpeningInputSource(false);
   setSourceSelectionChanged(!opened);
  }
 }
 const approvalDisabled=()=>!editable()||!!p.sending||!!p.receiptPending||pendingFollowUps().length>0||
  openAnnotations().length>0||carriedAnnotations().length>0||proposedAnnotations().length>0||!!draft().mark||hasApprovalIssues()||parseBusy();
 const finishesRun=()=>p.run.stages.every(stage=>stage.node_id===p.node.id||stage.status==='approved');
 const stageReviewKey=()=>p.stage.source_review||p.stage.follow_up_review
  ?`${p.stage.source_review?.basis_sha256??''}:${p.stage.follow_up_review?.basis_sha256??''}`:undefined;
 const sourceReviewOpen=()=>reviewing()&&sourceReviewTarget()!==undefined&&sourceReviewTarget()===stageReviewKey();
 createEffect(()=>{if(sourceReviewTarget()&&!sourceReviewOpen())setSourceReviewTarget(undefined);});
 function submitSourceReview(source?:SourceReview,followUp?:FollowUpReview){
  if(!sourceReviewOpen()||approvalDisabled()||source?.basis_sha256!==p.stage.source_review?.basis_sha256||
     followUp?.basis_sha256!==p.stage.follow_up_review?.basis_sha256)return;
  return p.onAction('approve',{...(source?{source_review:source}:{}),...(followUp?{follow_up_review:followUp}:{})},undefined,
   {revision:p.run.revision,draftEdit:followUp?draft().followUpReviewEdit:draft().sourceReviewEdit});
 }
 const approvalIssueTitle=()=>p.t('审核待办','Review tasks');
 const clarificationPending=()=>!!clarification()&&['needs_input','failed'].includes(workStatus());
 const feedbackAvailable=()=>clarificationPending()||
  !!p.stage.artifact&&(workStatus()==='failed'||!!p.stage.error||p.stage.questions.length>0);
 const canOpenStageStatus=()=>!!reviewRecheck()||hasApprovalIssues()||feedbackAvailable();
 createEffect(()=>{if(!feedbackAvailable())setFeedbackOpen(false);});
 const stopping=()=>p.stage.status==='running'&&!!p.stage.stop_request&&!interrupted();
 const statusLabel=()=>interrupted()?p.t('执行中断','Interrupted'):stopping()?p.t('正在停止','Stopping')
  :p.stage.stop_request?.status==='stopped'?p.t('已停止','Stopped')
  :p.stage.stop_request?.status==='unconfirmed'?p.t('待核查','Check required')
  :p.stage.artifact&&p.stage.error&&workStatus()!=='failed'?p.t('查看反馈','View feedback'):stageEventText(workStatus(),p.t);
 const headingStatus=()=>reviewRecheck()||deliveryEvidenceLost()||p.stage.coverage_review_required?p.t('需复核','Recheck needed'):
  inputScopeIssue()?scopeTitle():hasApprovalIssues()?approvalIssueTitle():statusLabel();
 createEffect(()=>{
  if(p.stage.status==='running'||!stopHadFocus)return;
  stopHadFocus=false;
  if(document.activeElement===stopTrigger||document.activeElement===document.body)
   queueMicrotask(()=>{if(!disposed&&(document.activeElement===document.body||document.activeElement===stopTrigger))
    (feedbackAvailable()?statusControl:stoppedRecord??pageRoot.querySelector<HTMLElement>('h1'))?.focus({preventScroll:true});});
 });
 function confirmStop(){
  const op=stopTarget();
  if(!op||p.stage.operation_id!==op||workStatus()!=='running'||stopping()||interrupted())return;
  stopHadFocus=true;
  setStopTarget(undefined);
  void p.onStop?.(op);
 }
 const progressLabel=()=>p.node.kind==='testing'?p.t('测试进度','Test progress'):p.t('执行进度','Execution progress');
 const acceptsTemplate=()=>['requirements','alternatives','cases','design','custom'].includes(p.node.kind);
 const inputIsPrimary=()=>active()&&!p.stage.artifact&&!p.stage.original_urs&&(p.stage.status==='needs_input'||
  p.stage.status==='running'&&p.stage.questions.length>0||
  ['init','requirements'].includes(p.node.kind)&&['ready','running'].includes(p.stage.status));
 const kernelIssue=()=>failureOrigin()?.failure_reason!=='result_format'&&
  /内核|网关|模型|连接|kernel|gateway|model|connect|credential/i.test(p.stage.error??'');
 function engineName(kernel:ExecutionRecord['kernel']){
  if(kernel==='claude-code')return 'Claude Code';
  if(kernel==='opencode')return 'OpenCode';
  return p.t('原内核未记录','Original engine not recorded');
 }
 const failureOrigin=()=>{
  const origin=p.stage.execution_origin;
  if(origin&&origin.operation_id===p.stage.operation_id)return origin;
 };
 const stageTitles:Record<StageKind,[string,string]>={
  init:['项目要点','Project brief'],requirements:['包需求','Requirements'],alternatives:['方案比较','Design decisions'],
  cases:['用例明细','Case details'],design:['设计文档','Design documents'],development:['开发项','Development items'],
  testing:['测试结果','Test results'],delivery:['交付文件','Deliverables'],custom:['阶段交付物','Stage output']
 };
 const icons:Record<StageKind,string>={init:'target',requirements:'list',alternatives:'branch',cases:'clipboard',design:'layers',development:'code',testing:'activity',delivery:'box',custom:'file'};
 const revisionSources=()=>{
  const needsClarification=p.stage.source_clarification_ids??[];
  const originals=p.stage.original_urs??(needsClarification.length?{}:undefined);
  if(!originals)return undefined;
  const amended=new Set(p.stage.original_ur_changes?.map(item=>item.source_id));
  const registered=(p.stage.follow_ups??[]).flatMap(item=>
   item.source_id&&!item.withdrawn_at&&(item.committed_at||needsClarification.includes(item.source_id)||amended.has(item.source_id))
    ?[[item.source_id,item.text] as const]:[]);
  return {...originals,...Object.fromEntries(registered)};
 };
 function StageInput(context:{withinDialog?:boolean}){
  return <div class="wf-input-panel">
   <Show when={p.node.kind==='init'}>
    <div class="wf-initial-inputs"><For each={topics.slice(0,4)}>{([key,zh,en])=><label>{p.t(zh,en)}<textarea rows={key==='background'?3:2} disabled={!editable()} value={draft().input[key]??''} onInput={e=>field(key,e.currentTarget.value)}/></label>}</For></div>
    <details class="wf-optional-topics" open={untrack(()=>!!(draft().input.code_map||draft().input.other_constraints))}><summary>{p.t('代码图谱与其他约束（可选）','Code map and other constraints (optional)')}</summary><div class="wf-initial-inputs"><For each={topics.slice(4)}>{([key,zh,en])=><label>{p.t(zh,en)}<textarea rows="2" disabled={!editable()} value={draft().input[key]??''} onInput={e=>field(key,e.currentTarget.value)}/></label>}</For></div></details>
   </Show>
   <Show when={p.node.kind==='requirements'}>
    <Show when={revisionSources()} fallback={<label>{p.t('用户需求 UR','User requests (UR)')}<textarea rows="4" disabled={!editable()} value={draft().input.ur??''} onInput={e=>field('ur',e.currentTarget.value)} placeholder={p.t('用自己的话写下需求，每行一项。','Describe your needs in your own words, one per line.')}/></label>}>{originals=>
     <WorkflowOriginalRequirements originals={originals()} draft={draft().originalChange} editable={editable()&&!p.sending}
      preferred={p.stage.source_clarification_ids?.[0]}
      error={p.actionError} t={p.t} onDraft={value=>save({originalChange:value})} onApply={async change=>{
       const applied=await p.onAction('change_original_requirement',{source_id:change.id,before:change.before,
        after:change.remove?null:change.text,reason:change.reason});
       if(applied&&!disposed&&draft().originalChange===change)save({originalChange:undefined});
       return applied;
      }}/>
    }</Show>
   </Show>
 <Show when={acceptsTemplate()}><WorkflowTemplateInput template={template()} reader={templateRead()} editable={editable()}
  withinDialog={context.withinDialog} t={p.t}
  onChoose={file=>void parseFile(file)} onRemove={()=>{
   if(!editable()||parseBusy())return;
   batch(()=>{save({template:null});setTemplateRead(undefined);});
  }}/></Show>
 </div>;
 }
 function openPanel(next:Panel,fromMenu=false){
  batch(()=>{
   if(!panel())setPanelFromTools(next==='tools');
   setPanel(next);
  });
  if(fromMenu)queueMicrotask(()=>{
   if(panel()!==next||disposed)return;
   const dialog=pageRoot.querySelector('dialog[open]');
   const body=dialog?.querySelector<HTMLElement>('.wf-dialog-body');
   if(body)body.scrollTop=0;
   if(!dialog?.contains(document.activeElement))
    dialog?.querySelector<HTMLButtonElement>('.wf-dialog-heading button')?.focus({preventScroll:true});
  });
 }
 function returnToTools(){
  const previous=panel();
  if(previous==='comments')setReviewComment(undefined);
  const tool=previous==='execution'&&recordReturn?'activity':previous;
  recordReturn=undefined;
  setPanel('tools');
  queueMicrotask(()=>{
   if(disposed||panel()!=='tools')return;
   pageRoot.querySelector<HTMLButtonElement>(`dialog[open] [data-stage-tool="${tool}"]`)?.focus({preventScroll:true});
  });
 }
 function closePanel(){
  if(panel()==='comments')setReviewComment(undefined);
  const wasExecution=panel()==='execution';
  if(wasExecution&&recordReturn){
   const origin=recordReturn;recordReturn=undefined;setPanel('activity');
   queueMicrotask(()=>{
    if(disposed||panel()!=='activity')return;
    const dialog=pageRoot.querySelector('dialog[open]');
    const body=dialog?.querySelector<HTMLElement>('.wf-dialog-body');
    if(!body)return;
    const indexed=body.querySelector<HTMLButtonElement>(`[data-execution-event="${origin.index}"]`);
    const button=indexed?.dataset.executionRecord===origin.operation?indexed:
     body.querySelector<HTMLButtonElement>(`[data-execution-record="${CSS.escape(origin.operation)}"]`);
    if(button?.dataset.executionRecord!==origin.operation){
     body.scrollTo({top:origin.scroll,behavior:'instant'});
     dialog?.querySelector<HTMLButtonElement>('.wf-dialog-heading button')?.focus({preventScroll:true});
     return;
    }
    const bodyTop=body.getBoundingClientRect().top+body.clientTop;
    const bounds=button.getBoundingClientRect();
    const visibleOffset=Math.max(0,Math.min(origin.offset,body.clientHeight-bounds.height));
    const top=body.scrollTop+bounds.top-bodyTop-visibleOffset;
    const log=button.closest<HTMLElement>('.wf-log');
    if(log&&top>body.scrollHeight-body.clientHeight){
     // A short list had empty space below the selected entry. Keep that space
     // on this return so the browser can scroll to the original visible position.
     const end=body.scrollTop+log.getBoundingClientRect().bottom-bodyTop;
     const padding=Number.parseFloat(getComputedStyle(body).paddingBlockEnd);
     log.style.paddingBlockEnd=`${Math.max(0,Math.ceil(top+body.clientHeight-end-padding))}px`;
    }
    body.scrollTo({top,behavior:'instant'});
    button.focus({preventScroll:true});
   });
   return;
  }
  setPanel(null);
  requestAnimationFrame(()=>{
   if(disposed)return;
   const focus=document.activeElement as HTMLElement|null;
   if(!focus||focus===document.body||!focus.getClientRects().length)
    ((wasExecution?retryControl:undefined)??(compactTools()?toolsButton:pageRoot.querySelector<HTMLButtonElement>('.wf-stage-tools button')))?.focus({preventScroll:true});
  });
 }
 createEffect(()=>{if(p.receiptPending&&panel()==='rework')closePanel();});
 function ToolChoices(choice:{menu:boolean}){
  return <>
   <Show when={canInput()}><button type="button" data-stage-tool="settings" onClick={()=>openPanel('settings',choice.menu)}><WorkflowIcon name="sliders" size={16}/>{p.t(...panelLabels.settings)}</button>
    <Show when={(p.node.kind==='init'||acceptsTemplate())&&!inputIsPrimary()}><button type="button" data-stage-tool="input" onClick={()=>openPanel('input',choice.menu)}><WorkflowIcon name="pen" size={16}/>{p.t(...panelLabels.input)}</button></Show></Show>
   <Show when={hasBasis()}><button type="button" data-stage-tool="basis" aria-haspopup="dialog" onClick={()=>openPanel('basis',choice.menu)}><WorkflowIcon name="layers" size={16}/>{p.t('查看依据','View approved inputs')}</button></Show>
   <Show when={p.node.kind==='testing'&&p.stage.stage_session_id}><button type="button" data-stage-tool="bench" aria-haspopup="dialog" onClick={()=>openPanel('bench',choice.menu)}><WorkflowIcon name="layers" size={16}/>{p.t(...panelLabels.bench)}</button></Show>
   <Show when={manualOptions().length}><button type="button" data-stage-tool="manual" aria-haspopup="dialog" onClick={()=>openPanel('manual',choice.menu)}><WorkflowIcon name="check" size={16}/>{p.t(...panelLabels.manual)}</button></Show>
   <Show when={p.stage.annotations.length||p.stage.artifact&&p.onAsk}><button type="button" data-stage-tool="comments" aria-haspopup="dialog" onClick={()=>openPanel('comments',choice.menu)}><WorkflowIcon name="message" size={16}/>{p.t(...panelLabels.comments)}</button></Show>
   <button type="button" data-stage-tool="activity" onClick={()=>openPanel('activity',choice.menu)}><WorkflowIcon name="activity" size={16}/>{p.t(...panelLabels.activity)}</button>
  </>;
 }
 function BasisEntries(){
  return <For each={[...approvedInputs().keys()]}>{id=>
   <Show when={approvedInputs().get(id)}>{entry=>
    <div class="wf-basis-item"><WorkflowIcon name="file" size={18}/>
     <div><strong>{entry().node.name}</strong><Show when={entry().stage.artifact?.summary}>{summary=><p>{summary()}</p>}</Show></div>
     <Show when={entry().stage.artifact?.items[0]}>{row=>
      <button type="button" onClick={()=>{setPanel(null);p.onRef(entry().node.kind,row().id);}}>{p.t('查看','View')}<WorkflowIcon name="arrow" size={15}/></button>
     }</Show>
    </div>
   }</Show>
  }</For>;
 }
 function openSettings(){setPanel(null);p.onOpenKernelSettings?.();}
 function RunFeedback(){
  return <>
   <Show when={workStatus()==='failed'}><section class="wf-stage-failure" aria-label={p.t('执行故障','Execution issue')}><span class="wf-failure-icon"><WorkflowIcon name="alert" size={21}/></span><div>
    <h2>{p.stage.stop_request?.status==='unconfirmed'?p.t('停止结果待核查','Check whether execution stopped'):p.t('本次执行已停止','This attempt stopped')}</h2><p role="alert">{p.stage.error||p.t('此节点执行失败。','This stage failed.')}</p>
    <div class="wf-stage-run-meta"><span><WorkflowIcon name="terminal" size={15}/>{engineName(failureOrigin()?.kernel)}</span>
     <Show when={failureOrigin()?.at}>{at=><time dateTime={at()}>{new Date(at()).toLocaleString()}</time>}</Show>
    </div>
    <div class="wf-actions">
     <Show when={active()&&kernelIssue()&&p.onOpenKernelSettings}><button type="button" class="wf-primary" onClick={openSettings}><WorkflowIcon name="settings" size={16}/>{p.t('检查内核连接','Check engine connection')}</button></Show>
     <Show when={p.stage.operation_id}><button ref={stoppedRecord} type="button" onClick={()=>openAttempt(p.stage.operation_id)}><WorkflowIcon name="activity" size={16}/>{p.t('查看本次记录','View this execution')}</button></Show>
     <Show when={active()&&!clarificationPending()}><button ref={retryControl} type="button" aria-haspopup={retryAcknowledgement()?'dialog':undefined} classList={{'wf-primary':!kernelIssue()||!p.onOpenKernelSettings}} disabled={!editable()||!!inputScopeIssue()||parseBusy()||openAnnotations().length>0&&!priorArtifactIssue()&&!retrySelection()} onClick={()=>void execute(retrySelection())}><WorkflowIcon name="play" size={16}/>{priorArtifactIssue()?regenerationLabel():retrySelection()?p.t('重试原批注','Retry selected comments'):p.t('重试本步','Retry stage')}</button></Show>
    </div></div></section></Show>
   <Show when={p.stage.questions.length}><section class="wf-questions"><strong>{p.t('请补充以下信息','Clarification needed')}</strong><ul><For each={p.stage.questions}>{q=><li>{q}</li>}</For></ul></section></Show>
   <Show when={p.stage.error&&workStatus()!=='failed'}><p class="wf-error" role="alert">{p.stage.error}</p></Show>
  </>;
 }
 const canInput=()=>active()&&workStatus()!=='approved';
 const canSupplement=()=>!!p.onSupplement&&(active()||amending());
 function FollowUpList(){
  return <Show when={followUps().length}><details class="wf-followups" open={followUpsOpen()}
   onToggle={event=>setFollowUpsOpen(event.currentTarget.open)}>
   <summary>{p.t('补充要求','Follow-up requests')} · {followUps().length}<Show when={pendingFollowUps().length}> · {pendingFollowUps().length} {p.t('待处理','pending')}</Show></summary>
   <ul><Index each={followUps()}>{item=><li data-follow-up={item().id} tabIndex={-1}>
    <div class="wf-followup-status">
     <Show when={item().source_id}><strong class="wf-index-id">{item().source_id}</strong></Show>
     <small>{item().committed_at&&followUpStatus(item())==='queued'
      ?p.t('待本版复核','Needs review in this revision'):statusText(followUpStatus(item()))}</small>
    </div>
    <p>{item().text}</p>
    <Show when={executionSummary(item())}>{summary=><details class="wf-followup-execution">
     <summary onClick={event=>{
      const details=event.currentTarget.parentElement as HTMLDetailsElement;
      if(details.open)return;
      requestAnimationFrame(()=>{
       if(!details.isConnected||!details.open)return;
       const summary=details.querySelector('p');
       if(summary)scrollWithinConversation(summary);
      });
     followLatest=false;
     }}>{p.t('对应执行摘要','Associated run summary')}</summary><p>{summary()}</p>
    </details>}</Show>
    <div class="wf-followup-actions">
     <Show when={p.onAsk&&!draft().mark}><button type="button" class="wf-link" onClick={()=>questionFromFollowUp(item().id)}>{p.t('追问这条','Ask about this request')}</button></Show>
     <Show when={p.node.kind==='requirements'&&p.onCoverage&&item().source_id}>{id=>
      <button type="button" class="wf-link" data-coverage-source={id()} onClick={event=>p.onCoverage?.('ur',id(),event.currentTarget)}>{p.t('查看覆盖','View coverage')}</button>
     }</Show>
     <Show when={active()&&!executing()&&!item().committed_at&&followUpStatus(item())==='queued'}>
      <button type="button" class="wf-link" disabled={!editable()||!!p.sending} onClick={event=>{
       if(document.activeElement===event.currentTarget)event.currentTarget.closest('li')?.focus({preventScroll:true});
       void p.onAction('withdraw_supplement',{id:item().id});
      }}>{p.t('撤回','Withdraw')}</button>
     </Show>
    </div>
   </li>}</Index></ul>
  </details></Show>;
 }
 function SupplementForm(){
  return <form class="wf-composer-form" onSubmit={e=>{e.preventDefault();void sendFollowUp();}}>
    <Show when={p.node.kind==='requirements'}>
     <div class="wf-followup-purpose" role="group" aria-label={p.t('输入用途','Input purpose')}>
      <label><input type="radio" name={purposeName} checked={followUpType()==='instruction'} disabled={p.sending} onChange={()=>save({followUpType:'instruction'})}/>{p.t('修改说明','Revision note')}</label>
      <label><input type="radio" name={purposeName} checked={followUpType()==='requirement'} disabled={p.sending} onChange={()=>save({followUpType:'requirement'})}/>{p.t('新增需求','New requirement')}</label>
     </div>
    </Show>
    <label>{followUpType()==='requirement'?p.t('用户原始需求','Original user requirement'):amending()?p.t('修改这一版成果','Revise this approved output'):p.stage.status==='needs_input'?p.t('回答与补充','Answers and requests'):p.t('补充本步要求','Add a request for this stage')}
     <textarea ref={supplementInput} rows="2" maxLength="4000" value={draft().followUp??''} onInput={e=>save({followUp:e.currentTarget.value})}
      placeholder={p.t('说明你希望补充或修改的内容','Describe what to add or change')}/>
    </label>
    <div class="wf-follow-up-footer">
     <small class="wf-follow-up-status" role="status">{p.sending?p.t('正在发送…','Sending…'):amending()
      ?workflowRunning()?p.t('执行期间可以继续写草稿。','You can keep drafting while the workflow runs.')
       :p.t('创建新版本并保留原版。','Creates a new version and keeps the original.')
      :executing()?p.t('本次继续执行，下次处理补充。','This run continues. Requests apply next time.')
       :followUpType()==='requirement'?p.t('登记后纳入本阶段审批。','Registered requirements are included in this review.')
       :p.t('下次执行时处理补充。','Requests apply to the next run.')}</small>
     <div class="wf-follow-up-actions">
      <Show when={amending()}><button type="button" class="wf-link wf-revision-impact-trigger" aria-haspopup="dialog"
       onClick={()=>setImpactOpen(true)}>{p.t('查看影响范围','View revision impact')}</button></Show>
      <button class="wf-primary" type="submit" aria-disabled={p.sending||undefined}
       disabled={(p.busy&&!executing()&&!p.sending)||(amending()&&workflowRunning())||!draft().followUp?.trim()}><WorkflowIcon name="arrow" size={15}/>{amending()?p.t('创建修订','Create revision'):followUpType()==='requirement'?p.t('登记需求','Register requirement'):p.t('发送要求','Send request')}</button>
     </div>
    </div>
   </form>;
 }
 return <article ref={pageRoot} class="wf-page wf-stage-detail" data-phase={p.node.kind} data-stage-status={workStatus()}>
  <header class="wf-heading"><div class="wf-stage-identity"><span class="wf-stage-symbol" aria-hidden="true"><WorkflowIcon name={icons[p.node.kind]} size={23}/></span><div>
   <span class="wf-eyebrow">{p.t('步骤','Step')} {p.run.definition.nodes.findIndex(n=>n.id===p.node.id)+1} / {p.run.stages.length}</span>
   <h1 tabindex="-1">{p.node.name}</h1></div></div>
   <div class="wf-heading-state">
    <button ref={statusControl} type="button" class="wf-status wf-heading-status"
     data-status={reviewRecheck()||deliveryEvidenceLost()||p.stage.coverage_review_required||hasApprovalIssues()?'review-tasks':interrupted()||p.stage.error?'failed':workStatus()}
     data-input-scope={inputScopeIssue()||reviewRecheck()||deliveryEvidenceLost()?true:undefined}
     data-clickable={canOpenStageStatus()}
     tabIndex={canOpenStageStatus()?0:-1} aria-disabled={!canOpenStageStatus()} aria-haspopup={canOpenStageStatus()?'dialog':undefined}
     title={headingStatus()} onClick={()=>{
      const items=reviewRecheck();
      if(items)setRecheckBasis(currentRecheck());
      else if(hasApprovalIssues()){
       setShowingInputScope(!!inputScopeIssue());setScopeCheck('idle');setApprovalIssuesOpen(true);
      }
      else if(feedbackAvailable())setFeedbackOpen(true);
     }}>
     <span role="status">{headingStatus()}</span>
     <Show when={canOpenStageStatus()}><WorkflowIcon name="chevron" size={12}/></Show>
    </button>
    <div class="wf-heading-progress" title={currentProgress()?.message||progressLabel()}>
     <Show when={currentProgress()}>{value=><>
      <progress aria-label={progressLabel()} value={value().completed} max={value().total}/>
      <span aria-hidden="true">{value().completed} / {value().total}</span>
     </>}</Show>
    </div>
   </div>
   <WorkflowDraftNotice message={conversationOpen()||panel()||feedbackOpen()&&feedbackAvailable()?'':draftError()}/>
  </header>
  <div class="wf-stage-tools"><Show when={compactTools()} fallback={<ToolChoices menu={false}/>}>
   <button ref={toolsButton} type="button" aria-haspopup="dialog" onClick={()=>openPanel('tools')}><WorkflowIcon name="sliders" size={15}/>{p.t(...panelLabels.tools)}<WorkflowIcon name="chevron" size={13}/></button>
  </Show>
  </div>
  <div class="wf-stage-main">
  <Show when={!p.stage.artifact}><RunFeedback/></Show>
  <Show when={inputIsPrimary()}><StageInput/></Show>
 <Show when={p.stage.rework_request}>{record=><section class="wf-questions wf-rework-request">
  <strong>{p.t('测试退回开发','Returned from testing')}</strong><p>{record().reason}</p>
  <small>{record().case_ids.join(' · ')} · {new Date(record().at).toLocaleString()}</small>
  <WorkflowReworkEvidence run={p.run} stage={p.stage} t={p.t}/>
 </section>}</Show>
 <Show when={p.stage.artifact}><div class="wf-output-heading"><h2>{p.t(...stageTitles[p.node.kind])}</h2><div class="wf-actions"><Show when={active()}><button type="button" aria-pressed={marking()&&reviewing()} disabled={!editable()||!reviewing()} onClick={()=>setMarking(v=>!v)}>{p.t('圈画','Draw')}</button><button type="button" class="wf-annotation-orb" aria-label={p.t('批注','Comment')} title={p.t('批注','Comment')} disabled={!editable()||!reviewing()} data-annotating={conversationOpen()&&draft().mark?.target==='summary'} onClick={e=>mark({target:'summary'},e.currentTarget)}><WorkflowIcon name="message" size={17}/></button></Show>
 <Show when={hasComparison()}><button type="button" class="wf-link" classList={{'wf-comparison-reserved':!canCompare()}}
  aria-haspopup="dialog" disabled={!canCompare()} onClick={openComparison}>
  <WorkflowIcon name="history" size={15}/>{p.t('对比上一版','Compare previous version')}
 </button></Show>
 <Show when={p.node.kind==='delivery'&&p.stage.status==='approved'&&p.stage.approval_sha256} keyed>
  {_approval=><WorkflowDeliveryReceipt run={p.run} stage={p.stage} t={p.t} historical={historicalApproval()}
   onEvidenceStatus={updateDeliveryEvidence}/>}
 </Show></div>
 <Show when={marking()&&reviewing()}><p class="wf-marking-hint" role="status">{p.t('在摘要或展开的字段上圈画，然后填写批注。','Draw on the summary or an expanded field, then add a comment.')}</p></Show></div>
 <Show when={previousVersion()&&['ready','running'].includes(p.stage.status)}>
  <small class="wf-composer-caption">{p.stage.status==='running'?
   p.t('新版正在执行，以下为上次成果。','The new version is running. Previous output is shown below.'):
   p.t('以下是修订前的成果，供本次修改参考。','Previous output shown as a basis for this revision.')}</small>
 </Show>
 <Show when={p.stage.reused_from}><div class="wf-planning-source-note">
  <small>{p.stage.reuse_basis_issue?
   p.t('复用来源需要复核。请重新生成本阶段成果。','The reused source needs review. Regenerate this stage before approving.'):
   p.t('沿用本会话已审核的同输入成果。','Reused an approved result for identical inputs in this conversation.')}</small>
  <Show when={p.stage.operation_id} keyed>{operation=><WorkflowPlanningSource run={p.run} stage={p.stage} operation={operation} t={p.t}/>}</Show>
 </div></Show>
 <StageArtifact approvedCases={upstreamCases()} approvedRequirements={upstreamRequirements()} readScenarioBasis={p.node.kind==='design'?readScenarioBasis:undefined} stage={p.stage} kind={p.node.kind} t={p.t} marking={marking()} editable={editable()&&reviewing()} commentable={active()&&!!p.onAsk} commentTarget={conversationOpen()?draft().mark?.target:undefined} onMark={mark} onRef={p.onRef} onCoverage={p.onCoverage} fileLink={filenameHref}
  historicalDelivery={historicalApproval()} deliveryLink={row=>{
   if(p.stage.status==='approved')return approvedDeliverableDownload(p.run,p.stage,row.id);
   const file=fileRecords().find(e=>e.path===row.path&&e.sha256===row.sha256);
   return file&&filenameHref(file.id);
  }}/>
 <Show when={p.stage.artifact?.template_edits?.length}>
  <WorkflowReadingDetail title={p.t('模板填写内容','Template fields')}
   label={p.t('查看模板填写内容','View template fields')+' · '+p.stage.artifact!.template_edits!.length}
   basis={p.stage.operation_id??''} t={p.t}>
   <For each={p.stage.artifact!.template_edits}>{edit=><dl class="wf-fields"><For each={edit.values}>{(value,i)=><div><dt>{p.stage.template?.edit_targets?.find(slot=>slot.target===edit.target)?.columns[i()]??edit.target}</dt><dd>{value}</dd></div>}</For></dl>}</For>
  </WorkflowReadingDetail>
 </Show>
 <Show when={templateDownload(p.run,p.stage)}>{href=><div class="wf-actions"><a href={href()} download="">{historicalApproval()?p.t('下载历史文稿','Download historical document'):p.t('下载已审核文稿','Download approved document')} · {p.stage.template?.export_extension??'.txt'}</a><Show when={p.stage.template?.export_extension&&p.stage.template.export_extension!=='.txt'}><a href={templateDownload(p.run,p.stage,true)} download="">{p.t('下载纯文本','Download plain text')}</a></Show></div>}</Show>
 <Show when={p.node.kind==='delivery'&&p.run.stages.some(s=>templateDownload(p.run,s))}><details><summary>{p.t('已审核的阶段文稿','Approved stage documents')}</summary><ul><For each={p.run.stages.filter(s=>templateDownload(p.run,s))}>{s=><li><a href={templateDownload(p.run,s)} download="">{p.run.definition.nodes.find(n=>n.id===s.node_id)?.name} · {s.template?.export_extension??'.txt'}</a></li>}</For></ul></details></Show>
 <Show when={hasImprovementSource(p.stage)}>
  <WorkflowImprovement run={p.run} stage={p.stage} catalog={p.catalog} readOnly={p.improvementReadOnly}
   requiresRecheck={deliveryRecheck()} t={p.t}
   onManage={p.onManageCapabilities} onSaved={p.onImprovementSaved} onOpenDefinition={p.onOpenImprovedDefinition}/>
 </Show>
 </Show>
  </div>
 <WorkflowDialog open={!!recheckBasis()} title={p.t('复核审核版本','Recheck approvals')} size="compact" childScroll
  locale={p.t('zh-CN','en')} onClose={closeRecheck}>
  <Show when={recheckBasis()}>{basis=><div class="wf-stage-panel wf-approval-recheck">
   <div class="wf-recheck-scroll" ref={recheckScroll}>
   <p>{!basis().items.length?p.t('当前审核依据已恢复。','The approval evidence is available again.'):
    basis().items.some(item=>item.reason==='unavailable')
    ?p.t('将原审批会话移回此项目，再刷新工作流。','Move the original approval conversation back to this project, then refresh the workflow.')
    :p.t('以下阶段的审批依据需要复核。原阶段记录可在历史会话查看。',
      'Review the approval evidence for these stages. Previous stage records are available in conversation history.')}</p>
   <ol class="wf-revision-impact-list"><For each={basis().items}>{item=><li>
    <span class="wf-recheck-stage">{item.name}</span>
    <Show when={item.delivery_issue} fallback={<span class="wf-recheck-reason">{item.reason==='stale'?p.t('上游版本已更新','Upstream approval changed'):
     item.reason==='unverified'?p.t('上游依据不足','Upstream approval unverified'):
     item.reason==='approval_unverified'?p.t('原审批无法核对','Original approval unverified'):
     item.reason==='reuse_unverified'?p.t('复用来源待核对','Reused source needs review'):
     item.reason==='source_clauses_unverified'?p.t('原文分项待复核','Requirement clauses need review'):
     item.reason==='unavailable'?p.t('原审批会话不可访问','Approval conversation unavailable'):
     p.t('依赖待复核阶段','Depends on a stage under review')}</span>}>{issue=>
     <div class="wf-recheck-delivery">
      <span class="wf-recheck-reason">{p.t(...(deliveryRecheckLabels[issue().code]??['交付依据需复核','Delivery evidence needs review']))}</span>
      <code dir="ltr" class="wf-recheck-file">{issue().path}</code>
     </div>}
    </Show>
   </li>}</For></ol>
   </div>
   <footer class="wf-recheck-footer">
    <Show when={recheckRefresh()==='loading'} fallback={
     <Show when={recheckRefresh()==='failed'||basis().error||recheckIsStale()}>
      <p class="wf-error" role="alert">{recheckRefresh()==='failed'?p.t('暂时未能读取复核范围，可再次刷新。','The review scope could not be loaded. Try refreshing again.'):
       basis().error??p.t('待复核范围已变化，请刷新后核对。','The review scope changed. Refresh to check it.')}</p>
     </Show>
    }><p role="status">{p.t('正在读取复核范围…','Reading the review scope…')}</p></Show>
    <div class="wf-actions"><button type="button" class="wf-primary"
     aria-disabled={recheckBusy()||recheckAction()==='refresh'&&!p.onRecheckInputs||undefined}
     onKeyDown={event=>{if(event.repeat&&(event.key==='Enter'||event.key===' '))event.preventDefault();}}
     onClick={event=>{if(event.detail<=1)actOnRecheck();}}>{recheckAction()==='refresh'?p.t('刷新复核范围','Refresh review scope'):
      recheckAction()==='close'?p.t('返回本步','Return to stage'):p.t('重新打开这些阶段','Reopen these stages')}</button></div>
   </footer>
  </div>}</Show>
 </WorkflowDialog>
 <WorkflowDialog open={approvalIssuesOpen()} title={showingInputScope()?inputScopeTitle():approvalIssueTitle()} size="compact"
  locale={p.t('zh-CN','en')} onClose={closeApprovalIssues}>
  <Show when={approvalIssuesOpen()}><div class="wf-stage-panel" ref={approvalIssueContent} tabindex="-1">
   <Show when={sourceGapDetail()} fallback={<>
   <Show when={attachmentReview()} fallback={<Show when={showingInputScope()}><Show when={testGaps().length>0} fallback={<Show when={ambiguousInput()} fallback={<div class="wf-input-scope-review">
    <p class="wf-input-scope-reason"><Show when={inputScopeIssue()} fallback={p.t('已找到原审核会话。','The original approved session was found.')}>{issue=>{
     const source=()=>issue().source_name;
     return <>{source()?p.t(`请恢复「${source()}」的原审核会话，然后重新核查。`,`Restore the original approved session for “${source()}”, then check again.`):issue().message}</>;
    }}</Show></p>
    <div><button type="button" aria-disabled={scopeCheck()==='checking'} onClick={()=>{
     if(inputScopeIssue())void recheckInputScope();
     else closeApprovalIssues();
    }}>
     {inputScopeIssue()?p.t('重新核查','Check again'):p.t('返回本步','Return to stage')}
    </button></div>
    <p class="wf-input-scope-result" role="status">{scopeCheck()==='checking'?p.t('正在核查上游会话…','Checking the upstream session…'):
     scopeCheck()==='failed'?p.t('暂未查到最新状态。可以再次核查。','Could not check the latest status. Try again.'):
     !inputScopeIssue()?p.t('上游会话可用。可以返回本步。','The upstream session is available. You can return to this step.'):
     scopeCheck()==='checked'?p.t('上游会话仍不可访问。','The upstream session is still unavailable.'):''}</p>
   </div>}>{conflict=><div class="wf-input-conflict">
    <p>{p.t('编号','ID')} <code>{conflict().number}</code> {designSourceMismatch()
     ?p.t('来自不同需求审批。请让设计与方案或用例引用同一份需求。','comes from different approvals. Connect the design and its plan or test case to the same approved requirement.')
     :p.t('出现在以下两个阶段。修订其中一个编号后可以继续。','appears in both stages. Give one of the items a different ID to continue.')}</p>
    <ul class="wf-input-conflict-sources" aria-busy={openingInputSource()||undefined} aria-label={p.t('冲突来源','Conflicting sources')}>
     <For each={conflict().sources}>{source=>{
      const name=()=>inputSourceName(source.node_id);
      return <li><button type="button" data-input-source={source.node_id} disabled={!p.onInputSource}
       aria-disabled={openingInputSource()||undefined} onClick={()=>void openIssueSource(source,conflict().number)}>
       <span><strong>{name()}</strong><Show when={conflict().sources.some(item=>item.node_id!==source.node_id&&inputSourceName(item.node_id)===name())}>
       <small>{source.node_id}</small>
      </Show></span><WorkflowIcon name="arrow" size={16}/></button></li>;
     }}</For>
    </ul>
    <Show when={sourceSelectionChanged()}><p role="status">{p.t('未能核对原来源，请重新核查。','The original source could not be verified. Check the latest state.')}</p>
     <button type="button" disabled={scopeCheck()==='checking'} onClick={()=>void recheckInputScope()}>{p.t('重新核查','Check again')}</button>
    </Show>
   </div>}</Show>}><WorkflowDeliveryTestGaps gaps={testGaps()} t={p.t} sourceName={inputSourceName}
    openable={!!p.onInputSource} opening={openingInputSource()} failed={sourceSelectionChanged()} onReset={resetInputSource}
    onReviewAttachment={attachmentOffer()&&editable()?reviewAttachment:undefined}
    onOpen={(gap,source)=>void openIssueSource(source,source.number,deliveryTestGapKey(gap))}/></Show></Show>}>{offer=>
    <div class="wf-input-conflict wf-delivery-test-gap wf-delivery-attachment">
     <h3 ref={attachmentHeading} tabindex="-1">{p.t('本次交付将引用的测试','Tests for this delivery')}</h3>
     <ul class="wf-delivery-attachment-tests"><For each={offer().tests}>{test=><li>
      <strong>{inputSourceName(test.node_id)}</strong>
      <small>{[...new Set(test.gaps.map(gap=>gap.result_id))].join('、')} · {p.t(`覆盖 ${test.gaps.length} 项缺口`,`Covers ${test.gaps.length} gaps`)}</small>
     </li>}</For></ul>
     <Show when={attachmentSaved()} fallback={<>
      <p>{p.t('仅更新当前交付的测试依赖，保留原流程模板和上游审批。','Update test dependencies for this delivery and preserve the workflow template and upstream approvals.')}</p>
      <p class="wf-input-scope-result" role="status">{attachmentOffer()?.basis_sha256!==offer().basis_sha256
       ?p.t('接入依据已变化，请返回重新核对。','The attachment basis changed. Go back and review it again.')
       :attachmentSubmitted()?p.actionError??'':''}</p>
      <div class="wf-actions">
       <button type="button" disabled={p.busy} onClick={returnToAttachmentGaps}>{p.t('返回缺项','Back to gaps')}</button>
       <button type="button" class="wf-primary" disabled={p.busy||!editable()||attachmentOffer()?.basis_sha256!==offer().basis_sha256}
        onClick={()=>void applyAttachment(offer())}>{p.busy?p.t('正在核对…','Checking…'):p.t('确认接入','Confirm attachment')}</button>
      </div>
     </>}>
      <p role="status">{testGaps().length?p.t(`已接入。还有 ${testGaps().length} 项需要补齐。`,`Attached. ${testGaps().length} gaps still need evidence.`)
       :p.t('已接入，交付可以执行。','Attached. Delivery is ready to run.')}</p>
      <div><button type="button" class="wf-primary" onClick={closeApprovalIssues}>{p.t('返回交付','Return to delivery')}</button></div>
     </Show>
    </div>
   }</Show>
   <Show when={visibleApprovalIssues().length} fallback={<Show when={!showingInputScope()}><p role="status">{p.t('当前没有审核待办。','There are no current review tasks.')}</p></Show>}>
    <p>{p.t('完成以下事项后可审核通过。','Complete these tasks before approving.')}</p>
    <ul class="wf-approval-issues"><For each={visibleApprovalIssues()}>{issue=><li>
     <Show when={sourceGapRows().get(issue)} fallback={issue}>{target=>
      <div class="wf-source-gap-row">
       <span>{issue}</span>
       <button type="button" data-source-gap={issue} onClick={()=>openSourceGap(target())}>
        {target().clauses.length===1?p.t(`查看第 ${target().clauses[0]} 分项`,`View part ${target().clauses[0]}`):
         p.t('查看缺失分项','View missing parts')} <WorkflowIcon name="next" size={14}/>
       </button>
      </div>
     }</Show>
    </li>}</For></ul>
   </Show>
   <Show when={active()&&!!p.stage.source_clarification_ids?.length&&revisionSources()}>
    <button type="button" class="wf-primary" onClick={()=>{
     closeApprovalIssues();
     queueMicrotask(()=>{if(!disposed)openPanel('input');});
    }}>{p.t('澄清原文','Clarify original requirement')}</button>
   </Show>
   <Show when={feedbackAvailable()}><button type="button" class="wf-link" onClick={()=>{
    closeApprovalIssues();
    queueMicrotask(()=>{if(!disposed)setFeedbackOpen(true);});
   }}>{p.t('查看本步反馈','View stage feedback')}</button></Show>
   </>}>{target=><section class="wf-source-gap-detail">
    <button type="button" class="wf-source-gap-back" onClick={returnFromSourceGap}>
     {p.t('← 返回待办','← Back to review tasks')}
    </button>
    <h3 ref={gapHeading} tabindex="-1">{target().source_id} · {p.t('待补通过标准','Missing acceptance criteria')}</h3>
    <ol class="wf-source-gap-parts">
     <For each={target().clauses}>{number=><li>
      <span>{p.t(`第 ${number} 分项`,`Part ${number}`)}</span>
      <p>{p.stage.source_clauses?.[target().source_id]?.[number-1]}</p>
     </li>}</For>
    </ol>
    <details><summary>{p.t('完整原文','Full original requirement')}</summary>
     <p>{p.stage.source_urs?.[target().source_id]}</p>
    </details>
   </section>}</Show>
  </div></Show>
 </WorkflowDialog>
 <WorkflowDialog open={feedbackOpen()&&feedbackAvailable()} title={p.t('本步反馈','Stage feedback')}
  size={active()&&workStatus()==='needs_input'&&acceptsTemplate()?'regular':undefined}
  locale={p.t('zh-CN','en')} draftNotice={draftError()} onClose={()=>setFeedbackOpen(false)}>
  <Show when={feedbackOpen()&&feedbackAvailable()}><div class="wf-stage-panel">
   <RunFeedback/>
   <Show when={active()&&(clarificationPending()||workStatus()==='needs_input')}>
    <StageInput withinDialog/>
    <Show when={clarification()}>{current=><div class="wf-clarification-controls">
     <p role="status">{clarificationReady()
      ?p.t('已收到本轮补充，可继续执行。','Current clarification has input. You can continue.')
      :p.t('先补充本轮问题，再继续执行。','Answer the current questions before continuing.')}</p>
     <Show when={activeWait()}>{wait=><div class="wf-clarification-wait" ref={waitNotice} tabindex="-1">
      <p><strong>{wait().proposing?p.t('正在拟定假设','Drafting an assumption'):p.t('等待答复','Waiting for an answer')}</strong> · <time dateTime={new Date(wait().due_at*1000).toISOString()}>{showDeadline(wait().due_at)}</time></p>
      <p>{wait().mode==='model'?p.t('到期由模型拟定，依据不足时继续等待。','The model drafts at the deadline and keeps waiting if the evidence is insufficient.'):wait().assumption}</p>
      <button type="button" disabled={!editable()} onClick={()=>void editWait('cancel')}>{p.t('取消等待计划','Cancel waiting plan')}</button>
     </div>}</Show>
     <Show when={waitPlan()?.state==='blocked'}><p role="status">{p.t('原等待计划已停止，请重新核对当前问题与配置。','The previous timer stopped. Check the current questions and settings.')}</p></Show>
     <details><summary ref={waitDisclosure}>{p.t('按假设继续','Continue with an assumption')}</summary>
      <Show when={!activeWait()&&workStatus()==='needs_input'}>
       <fieldset class="wf-clarification-mode"><legend>{p.t('到期继续方式','At the deadline')}</legend>
        <label><input type="radio" name={waitModeName} checked={waitMode()==='declared'}
         onChange={()=>setWaitMode('declared')}/>{p.t('使用我填写的假设','Use my assumption')}</label>
        <label><input type="radio" name={waitModeName} checked={waitMode()==='model'}
         onChange={()=>setWaitMode('model')}/>{p.t('到期由模型拟定','Let the model draft at the deadline')}</label>
       </fieldset>
      </Show>
      <Show when={waitMode()==='declared'}>
      <label>{p.t('采用的假设','Assumption to use')}
       <textarea rows="2" maxLength={1000} disabled={!editable()}
        value={clarificationDraft()?.text??''}
        onInput={e=>save({clarificationAssumption:{basis_sha256:current().basis_sha256,text:e.currentTarget.value}})}/>
      </label>
      <p>{p.t('假设会随原问题保存，审批时需要核对。','The assumption is saved with the questions for approval.')}</p>
      <button type="button" disabled={!editable()||!!inputScopeIssue()||!!p.sending||parseBusy()||
       !clarificationDraft()?.text.trim()||openAnnotations().length>0&&!priorArtifactIssue()}
       onClick={()=>{const choice=clarificationDraft();if(choice?.text.trim())void execute(undefined,choice);}}>
       {p.t('确认按此假设执行','Run with this assumption')}</button>
      </Show>
      <Show when={!activeWait()&&workStatus()==='needs_input'}>
       <Show when={waitMode()==='model'}><p>{p.t('模型只读拟定。通过依据核对后继续，审批时仍需确认。','The model drafts without tools. The stage resumes after checking the evidence, and approval still requires review.')}</p></Show>
       <div class="wf-clarification-delay">
        <label>{p.t('等待分钟数','Minutes to wait')}
         <input type="number" min={1} max={10080} step={1} value={waitMinutes()} onInput={e=>setWaitMinutes(e.currentTarget.value)}/>
        </label>
        <button type="button" disabled={!editable()||clarificationReady()||!!inputScopeIssue()||!!p.sending||
         !waitingDuration()||waitMode()==='declared'&&!clarificationDraft()?.text.trim()} onClick={()=>void editWait('schedule')}>
         {waitMode()==='model'?p.t('到期由模型拟定并执行','Draft and continue at the deadline'):
          p.t('到期按此假设执行','Run with this assumption at the deadline')}</button>
       </div>
      </Show>
     </details>
    </div>}</Show>
    <Show when={clarificationError()}><p role="alert">{clarificationError()}</p></Show>
    <div class="wf-actions">
     <Show when={canSupplement()}><button type="button" onClick={()=>{
      setFeedbackOpen(false);queueMicrotask(()=>{if(!disposed)openConversation('follow-up');});
     }}>{p.t('在悬浮对话中补充','Reply in stage conversation')}</button></Show>
     <button type="button" class="wf-primary" aria-haspopup={retryAcknowledgement()?'dialog':undefined}
      disabled={!editable()||!clarificationReady()||!!inputScopeIssue()||!!p.sending||parseBusy()||openAnnotations().length>0&&!priorArtifactIssue()}
      onClick={()=>void execute()}>{p.t('提交补充并执行','Submit answers and run')}</button>
    </div>
   </Show>
  </div></Show>
 </WorkflowDialog>
 <WorkflowDialog open={!!stopTarget()&&stopTarget()===p.stage.operation_id&&workStatus()==='running'&&!stopping()&&!interrupted()} size="compact"
   title={p.t('停止本次执行？','Stop this execution?')} locale={p.t('zh-CN','en')} onClose={()=>setStopTarget(undefined)}>
  <div class="wf-stop-confirm">
   <p>{p.t('已保存的文件和工具记录会保留。外部工具已开始的操作，请按原记录核查。','Saved files and tool records are kept. Check the original records for external operations already started.')}</p>
   <div class="wf-actions">
    <button autofocus type="button" onClick={()=>setStopTarget(undefined)}>{p.t('继续执行','Keep running')}</button>
    <button type="button" class="wf-primary" onClick={confirmStop}>{p.t('停止执行','Stop execution')}</button>
   </div>
  </div>
 </WorkflowDialog>
 <WorkflowDialog open={!!currentRetry()} size="compact" childScroll title={p.t('重试前核对工具结果','Check tool outcomes before retrying')}
   locale={p.t('zh-CN','en')} onClose={()=>setRetryPrompt(undefined)}>
  <Show when={currentRetry()}>
   <WorkflowConnectorRetry evidence={pendingConnectors()} t={p.t} cancel={()=>setRetryPrompt(undefined)} confirm={confirmRetry}
    read={(id,signal)=>stageApi.connectorRetryRecord(p.run,p.stage,id,signal)}/>
  </Show>
 </WorkflowDialog>
 <WorkflowDialog open={!!comparison()} size="regular" childScroll title={p.t('修订对比','Revision comparison')}
   locale={p.t('zh-CN','en')} onClose={()=>setComparison(undefined)}>
   <Show when={comparison()} keyed>{basis=><WorkflowRevisionDiff basis={basis} t={p.t}/>}</Show>
  </WorkflowDialog>
  <WorkflowDialog open={!!panel()} size={p.stage.original_urs&&(panelFromTools()||panel()==='input')?'originals':
   panelFromTools()||panel()==='input'&&p.node.kind!=='init'&&p.node.kind!=='requirements'?'tools':
    ['basis','comments'].includes(panel()??'')?'compact':'regular'}
   side={!panelFromTools()&&(panel()==='activity'||panel()==='execution'&&!!recordReturn)} childScroll={panel()==='manual'}
   title={panel()?p.t(...panelLabels[panel()!]):''} locale={p.t('zh-CN','en')} draftNotice={draftError()} onClose={closePanel}>
   <Show when={panelFromTools()&&panel()!=='tools'&&panel()!=='bench'&&(panel()!=='execution'||!recordReturn)}>
    <button type="button" class="wf-link wf-tools-back" onClick={returnToTools}><WorkflowIcon name="back" size={15}/>{p.t('返回本步工具','Back to stage tools')}</button>
   </Show>
   <Show when={p.actionError&&(panel()==='settings'||panel()==='rework'||panel()==='activity'||panel()==='comments'&&(commentResolution()||reviewComment()))}><p class="wf-error wf-dialog-error" role="alert">{p.actionError}</p></Show>
   <Show when={panel()==='tools'}><div class="wf-stage-tool-menu"><ToolChoices menu={true}/></div></Show>
   <Show when={panel()==='basis'}><div class="wf-stage-basis"><BasisEntries/></div></Show>
   <Show when={panel()==='bench'&&p.stage.stage_session_id} keyed>{sessionId=><WorkflowBench
    keyScope={sessionId} run={p.run} stage={p.stage} onTools={panelFromTools()?returnToTools:undefined}
    cases={upstreamCases().map(row=>({id:row.id,title:typeof row.title==='string'?row.title:undefined}))}
    editable={canInput()&&!p.observeHistoricalDialogue&&['ready','review','needs_input'].includes(workStatus())} t={p.t}/>}</Show>
   <Show when={panel()==='manual'}><WorkflowManualChecks actions={manualOptions()} records={manualRecords()} drafts={draft().manual??{}}
    loadBench={(action,signal)=>stageApi.benchFirmware(p.run,p.stage,action,signal)} fileHref={recoveryHref}
    draftScope={storageKey} attachmentHref={(receipt,id)=>stageApi.manualFileHref(p.run,p.stage,receipt,id)}
    retest={p.stage.log.filter(entry=>entry.event==='rework'||entry.event==='revised').at(-1)?.event==='rework'}
    readOnly={!canRecordManual()} busy={p.busy} t={p.t} onDraft={(key,value)=>save({manual:{...draft().manual,[key]:value}})}
    onSave={recordManual} failure={currentManualFailure()}/></Show>
   <Show when={panel()==='comments'}><div class="wf-review-comments">
    <Show when={p.stage.annotations.length} fallback={<p>{p.t('此阶段暂无批注。','This stage has no comments yet.')}</p>}>
     <p role="status">{p.stage.annotations.length} {p.t('条批注',p.stage.annotations.length===1?'comment':'comments')} · {openAnnotations().length+carriedAnnotations().length+proposedAnnotations().length} {p.t('待处理','open')}</p>
     <For each={[...annotationsById().keys()]}>{id=><Show when={annotationsById().get(id)}>{annotation=><article data-comment-id={id} tabindex="-1">
      <Show when={annotation().status!=='carried'&&annotation().status!=='withdrawn'} fallback={
       <strong>{annotation().status==='carried'?p.t('待重新定位','Location pending'):p.t('已撤回','Withdrawn')}</strong>}>
       <button type="button" class="wf-link" onClick={()=>{closePanel();returnToMark(annotation().target,annotation().anchor?.field);}}>{p.t('定位','Locate')} {annotation().target==='summary'?p.t('摘要','summary'):annotation().target}</button>
      </Show>
      <Show when={annotation().status==='carried'&&annotation().source_available}>
       <small>{p.t('原位置','Original location')} · {annotation().target==='summary'?p.t('摘要','Summary'):annotation().target}
        <Show when={annotation().anchor?.field}>{field=>` · ${stageFieldLabel(field(),p.t)}`}</Show></small>
      </Show>
      <Show when={annotation().source_available===false}><p>{p.t('暂时无法核对原批注。','The original comment is unavailable.')}</p></Show>
      <Show when={annotation().anchor?.quote}>{quote=><blockquote>{quote()}</blockquote>}</Show>
      <Show when={annotation().comment}><p>{annotation().comment}</p></Show>
      <Show when={annotation().withdraw_reason}>{reason=><p>{reason()}</p>}</Show>
      <Show when={annotation().status!=='carried'||commentResolution()?.id!==id}><div class="wf-actions">
       <Show when={annotation().origin&&annotation().source_available!==false&&p.onStageVersion}>
        <button type="button" class="wf-link" onClick={()=>p.onStageVersion?.(annotation().origin!.stage_session_id)}>{p.t('查看原阶段','View original stage')}</button>
       </Show>
       <Show when={annotation().status==='carried'&&active()}>
        <Show when={annotation().source_available&&reviewing()}><button type="button" disabled={!editable()} onClick={()=>editCarriedComment(id,'reanchor')}>{p.t('重新定位','Set new location')}</button></Show>
        <button type="button" class="wf-link" disabled={!editable()} onClick={()=>editCarriedComment(id,'withdraw')}>{p.t('撤回原批注','Withdraw comment')}</button>
       </Show>
       <Show when={p.onAsk&&annotation().status!=='carried'&&annotation().status!=='withdrawn'}><button type="button" class="wf-link" onClick={()=>{closePanel();queueMicrotask(()=>{if(!disposed)questionFromAnnotation(id);});}}>{p.t('在对话中讨论','Discuss in conversation')}</button></Show>
       <Show when={annotation().status==='open'&&reviewing()}>
        <button type="button" disabled={!editable()||!!inputScopeIssue()||parseBusy()||!!priorArtifactIssue()} onClick={()=>{closePanel();void execute([id]);}}>{p.t('按此条修改','Apply this comment')}</button>
       </Show>
       <Show when={annotation().status==='proposed'&&reviewing()&&reviewComment()!==id}>
        <button type="button" aria-expanded="false" onClick={()=>{
         setReviewComment(id);
         queueMicrotask(()=>pageRoot.querySelector<HTMLElement>('dialog[open] [data-comment-review]')?.focus());
        }}>{p.t('复核本次修改','Review proposed change')}</button>
       </Show>
       <Show when={annotation().status==='applied'}><small>{stageEventText(annotation().resolution_sha256?'confirm_annotation':'applied',p.t)}</small></Show>
      </div></Show>
      <Show when={annotation().status==='proposed'&&reviewing()&&reviewComment()===id}>
       <section class="wf-comment-resolution" data-comment-review tabindex="-1" aria-label={p.t('批注修改复核','Review comment change')}>
        <strong>{p.t('修改后的内容','Updated content')}</strong>
        <Show when={reviewCommentValue(annotation())!=null} fallback={<p>{p.t('原条目或字段已删除。','The original item or field was removed.')}</p>}>
         <Values value={reviewCommentValue(annotation())} field={annotation().anchor?.field??''} t={p.t}/>
        </Show>
        <div class="wf-actions">
         <button type="button" disabled={!editable()||!!inputScopeIssue()||parseBusy()||!!priorArtifactIssue()} onClick={()=>{closePanel();void execute([id]);}}>{p.t('需要再改','Revise again')}</button>
         <button type="button" class="wf-primary" disabled={!editable()||!!priorArtifactIssue()} onClick={()=>void confirmComment(annotation())}>{p.t('确认已解决','Confirm resolution')}</button>
        </div>
       </section>
      </Show>
      <Show when={annotation().status==='carried'&&commentResolution()?.id===id&&commentResolution()}>{form=>
       <form class="wf-comment-resolution" data-comment-resolution onSubmit={e=>{e.preventDefault();void commitCarriedComment();}}>
        <Show when={form().kind==='reanchor'} fallback={
         <label>{p.t('撤回原因','Reason for withdrawal')}<textarea required rows={2} maxLength={4000} value={form().reason}
          onInput={e=>setCommentResolution({...form(),reason:e.currentTarget.value})}/></label>}>
         <label>{p.t('当前成果的条目','Item in the current result')}<select required value={form().target}
          onChange={e=>setCommentResolution({...form(),target:e.currentTarget.value,field:''})}>
          <option value="">{p.t('选择条目','Select an item')}</option><option value="summary">{p.t('阶段摘要','Stage summary')}</option>
          <For each={p.stage.artifact?.items}>{row=><option value={row.id}>{row.id} · {row.title??row.id}</option>}</For>
         </select></label>
         <Show when={resolutionFields().length}><label>{p.t('字段','Field')}<select value={form().field}
          onChange={e=>setCommentResolution({...form(),field:e.currentTarget.value})}>
          <option value="">{p.t('整项','Entire item')}</option><For each={resolutionFields()}>{key=><option value={key}>{stageFieldLabel(key,p.t)}</option>}</For>
         </select></label></Show>
        </Show>
        <div class="wf-actions"><button type="button" onClick={()=>{setCommentResolution(undefined);queueMicrotask(()=>
         pageRoot.querySelector<HTMLElement>(`dialog[open] [data-comment-id="${CSS.escape(id)}"]`)?.focus({preventScroll:true}));}}>{p.t('取消','Cancel')}</button>
         <button type="submit" class="wf-primary" disabled={!editable()||(form().kind==='withdraw'?!form().reason.trim():!form().target)}>
          {form().kind==='withdraw'?p.t('确认撤回','Confirm withdrawal'):p.t('保存新位置','Save location')}</button></div>
       </form>}
      </Show>
     </article>}</Show>}</For>
     <Show when={openAnnotations().length>1&&reviewing()}><button type="button" disabled={!editable()||!!inputScopeIssue()||parseBusy()||!!priorArtifactIssue()} onClick={()=>{closePanel();void execute(openAnnotations().map(a=>a.id));}}>{p.t('按全部待处理批注修改','Apply all open comments')}</button></Show>
    </Show>
   </div></Show>
   <Show when={panel()==='rework'}><WorkflowReworkForm run={p.run} stage={p.stage} draft={reworkDraft()} t={p.t}
    editable={editable()} onDraft={value=>save({rework:value})} onSubmit={async(revision,target,caseIds,reason)=>{
     const draftEdit=draft().reworkEdit??save({rework:reworkDraft()}).reworkEdit;
     if(await p.onAction('rework',{reason,target_node_id:target,case_ids:caseIds},undefined,{revision,draftEdit})&&!disposed)closePanel();
    }}/></Show>
   <Show when={panel()==='settings'}>
   <div class="wf-stage-panel"><div><h3>{p.t('允许读取的交付物','Approved inputs')}</h3><p>{p.node.inputs.map(id=>p.run.definition.nodes.find(n=>n.id===id)?.name??id).join(' · ')||p.t('仅本步输入','Stage input only')}</p></div>
    <StagePolicy value={activePolicy()} catalog={p.catalog} t={p.t} onChange={setPolicy}/>
    <div class="wf-actions"><button type="button" onClick={()=>{setPanel(null);p.onManageCapabilities();}}>{p.t('管理已注册的插件','Manage registered plugins')}</button>
     <button disabled={!canSavePolicy()} class="wf-primary" type="button" onClick={async()=>{if(canSavePolicy()&&await p.onAction('configure',activePolicy())&&!disposed){setPolicy(null);setPanel(null);}}}>{p.t('保存节点权限','Save stage permissions')}</button></div></div>
   </Show>
   <Show when={panel()==='input'}><StageInput withinDialog/><button type="button" classList={{'wf-primary':!p.stage.original_urs}} onClick={closePanel}>{p.t('返回本步','Return to stage')}</button></Show>
   <Show when={panel()==='activity'}><div class="wf-log wf-stage-panel">
 <Show when={notesById().size}><ul><For each={[...notesById().keys()]}>{id=>
  <Show when={notesById().get(id)}>{note=><li><time dateTime={note().at}>{new Date(note().at).toLocaleString()}</time> {note().text}</li>}</Show>
 }</For></ul></Show>
 <Show when={active()}><label>{p.t('添加笔记','Add a note')}<textarea rows="2" value={draft().note??''} onInput={e=>save({note:e.currentTarget.value})}/></label><button type="button" disabled={!editable()||!draft().note?.trim()} onClick={async()=>{const note=draft().note;if(note&&await p.onAction('note',{text:note})&&!disposed&&note===draft().note)save({note:''});}}>{p.t('保存笔记','Save note')}</button></Show>
 <ol><For each={activityOrder()}>{index=><Show when={p.stage.log[index]}>{entry=>
  <li><time dateTime={entry().at}>{new Date(entry().at).toLocaleString()}</time> {stageEventText(entry().event,p.t)}
   <Show when={p.stage.original_ur_changes?.find(item=>item.operation_id===entry().operation_id)}>{change=>
    <details class="wf-execution-basis">
     <summary>{change().source_id} · {change().after===null?p.t('移出本版','Removed from this revision'):p.t('原文已修改','Text revised')}</summary>
     <p>{p.t('变更前','Before')} · {change().before}</p>
     <Show when={change().after!==null}><p>{p.t('变更后','After')} · {change().after}</p></Show>
     <p>{p.t('理由','Reason')} · {change().reason}</p>
    </details>
   }</Show>
   <Show when={p.stage.source_review_receipt?.operation_id===entry().operation_id?p.stage.source_review_receipt:undefined}>{review=>
    <details class="wf-execution-basis">
     <summary>{p.t('已核对需求原文','Original requirements reviewed')} · {review().source_ids.length}</summary>
     <p>{review().source_ids.join('、')}</p>
     <Show when={review().clause_ids?.length}>
      <p>{p.t('已核对分项','Parts reviewed')} · {review().clause_ids!.join(' · ')}</p>
     </Show>
    </details>
   }</Show>
   <Show when={p.stage.follow_up_review_receipt?.operation_id===entry().operation_id?p.stage.follow_up_review_receipt:undefined}>{review=>
    <details class="wf-execution-basis">
     <summary>{p.t('已核对补充要求','Follow-ups reviewed')} · {review().follow_up_ids.length}</summary>
     <ul><For each={review().follow_up_ids}>{id=><li>{followUps().find(item=>item.id===id)?.text}</li>}</For></ul>
    </details>
   }</Show>
   <Show when={typeof entry().message==='string'}> · {String(entry().message)}</Show>
   <Show when={Array.isArray(entry().checks)&&Boolean((entry().checks as unknown[]).length)}>
    <ul><Index each={entry().checks as {case_id:string;status:string;id:string}[]}>{check=><li>{check().case_id} · {stageEventText(check().status,p.t)}</li>}</Index></ul>
   </Show>
   <Show when={entry().event==='finished'?entry().operation_id:
     entry().event==='started'&&p.stage.status==='running'&&entry().operation_id===p.stage.operation_id?entry().operation_id:entry().original_operation_id}>{op=>
    <button class="wf-link wf-execution-link" type="button" data-execution-record={String(op())} data-execution-event={index}
     onClick={event=>openAttempt(op(),{index,button:event.currentTarget})}>{entry().event==='started'?
      p.t('查看本次实时记录','View live execution record'):p.t('查看该次记录','View execution record')}</button>
   }</Show>
  </li>
 }</Show>}</For></ol>
 </div></Show>
 <Show when={panel()==='execution'}>
  <Show when={recordReturn}><button class="wf-link wf-execution-back" type="button" onClick={closePanel}><WorkflowIcon name="back" size={15}/>{p.t('返回执行记录列表','Back to execution history')}</button></Show>
  <Show when={recordError()}>{message=><div class="wf-actions">
   <p role="alert">{message()}</p><button type="button" onClick={()=>retryRecord(n=>n+1)}>{p.t('重新读取执行记录','Read execution record again')}</button>
  </div>}</Show>
  <Show when={executionRecord()} fallback={<Show when={!recordError()}><p role="status">{p.t('正在读取执行记录…','Reading execution record…')}</p></Show>}>{record=>
   <section class="wf-execution-record">
    <div><strong>{record().status==='interrupted_unknown'?p.t('执行已中断，整步结果未确认','Execution interrupted. Stage outcome is unconfirmed.'):
     record().status==='stopping'?p.t('正在停止','Stopping'):stageEventText(record().status,p.t)}</strong>
     <span>{engineName(record().kernel)}</span><time dateTime={record().at}>{new Date(record().at).toLocaleString()}</time></div>
    <Show when={record().annotation_count}><p>{p.t('当时选中的批注','Selected comments')} · {record().annotation_count}</p></Show>
    <Show when={record().clarification}>{entry=><details class="wf-execution-basis">
     <summary>{p.t('本次澄清依据','Clarification for this execution')}</summary>
     <Show when={entry().timeout}>{timer=><p>{p.t('等待期到期','Wait reached its deadline')} · {showDeadline(timer().due_at)}</p>}</Show>
     <Show when={entry().timeout?.proposal}>{proposal=><p><strong>{p.t('模型拟定依据','Model rationale')}</strong> {proposal().rationale}</p>}</Show>
     <ol><For each={entry().questions}>{question=><li>{question}</li>}</For></ol>
     <For each={entry().assumptions}>{text=><p><strong>{p.t('采用的假设','Assumption used')}</strong> {text}</p>}</For>
    </details>}</Show>
    <Show when={record().inputs?.length}><details class="wf-execution-basis">
     <summary>{p.t('本次采用的已审输入','Approved inputs used')} · {record().inputs!.length}</summary>
     <ul><For each={record().inputs}>{input=><li><span>{p.run.definition.nodes.find(node=>node.id===input.node_id)?.name??input.node_id}</span>
      <code>{input.approval_sha256}</code></li>}</For></ul>
    </details></Show>
    <Show when={executionEvidence().size} fallback={<p>{record().live?p.t('等待本次首条工具回执。','Waiting for the first tool receipt.'):
     p.t('这次没有保存工具回执。','This execution saved no tool receipts.')}</p>}>
     <ul><For each={[...executionEvidence().keys()]}>{id=><Show when={executionEvidence().get(id)}>{item=><li><div><small>{evidenceLabel(item())}
      <Show when={item().path&&!(item().server&&item().tool)&&item().case_id}>{caseId=><> · <span>{caseId()}</span></>}</Show>
      <Show when={item().status}> · {stageEventText(item().status!,p.t)}</Show>
      <Show when={item().output_matches===false||item().control&&item().status==='failed'}>
       · {p.t('输出待核对','Output needs review')}
      </Show></small>
      <strong>{item().simulator_observation||item().simulator_reference_frames?
       [item().case_id,item().action_id].filter(Boolean).join(' · '):
       item().server&&item().tool?[item().case_id,item().server,item().tool].filter(Boolean).join(' · '):
       item().path??item().case_id??item().design_id??evidenceLabel(item())}</strong>
      <Show when={item().recorded_at}>{at=><time dateTime={at()}>{new Date(at()).toLocaleTimeString()}</time>}</Show>
      <WorkflowSimulatorEvidence evidence={item()} t={p.t}/>
      <Show when={item().sha256||item().exit_code!==undefined||item().source_manifest_sha256||item().hardware_readback||item().transition_evidence}>
       <details class="wf-execution-facts"><summary>{p.t('核对输入输出','Inspect inputs and outputs')}</summary>
        <dl>
         <Show when={(item().simulator_observation||item().simulator_reference_frames)&&item().server&&item().tool}>
          <dt>{p.t('连接器','Connector')}</dt><dd>{item().server} · {item().tool}</dd>
         </Show>
         <Show when={item().transition_evidence}>{value=><>
          <dt>{p.t('设备状态转换','Device transition')}</dt>
          <dd><WorkflowDeviceTransition value={value()} issue={item().transition_issue} status={item().status} t={p.t}/></dd>
         </>}</Show>
         <Show when={item().hardware_readback}>{value=>
          <WorkflowHardwareReadback value={value()} issue={item().readback_issue} t={p.t}/>
         }</Show>
         <Show when={item().subject}>{subject=><>
          <dt>{p.t('经启动器核对的程序','Program verified by launcher')}</dt>
          <dd><strong>{subject().path}</strong></dd>
         </>}</Show>
         <Show when={item().expected_output_sha256}><dt>{p.t('实际输出','Observed output')}</dt><dd>
          <span>{item().output_matches?p.t('符合预期','Matches expectation'):
           item().output_truncated?p.t('输出被截断','Output truncated'):item().output_preview?p.t('与预期不符','Output differs'):p.t('没有捕获到输出','No output captured')}</span>
          <Show when={item().output_preview}><pre class="wf-execution-output">{item().output_preview}</pre></Show>
          <Show when={item().output_preview_partial}><small>{p.t('仅显示前 1000 字符。','Showing the first 1,000 characters.')}</small></Show>
         </dd></Show>
         <Show when={item().output_files}>{files=><>
          <dt>{p.t('正常运行生成文件','Files from normal execution')}</dt>
          <dd><RuntimeFileEvidence files={files()} matches={item().output_files_match} t={p.t}/></dd>
         </>}</Show>
         <Show when={item().control}>{control=><>
          <dt>{p.t('对照输入结果','Contrast result')}</dt>
          <dd>
           <span>{!control().limit&&control().output_matches&&control().output_files_match!==false&&control().exit_code===control().expected_exit_code
            ?p.t('符合对照预期','Matches contrast expectation'):p.t('与对照预期不符','Contrast result differs')}</span>
           <p>{p.t('实际退出码','Actual exit code')} {control().exit_code} · {p.t('预期','Expected')} {control().expected_exit_code}</p>
           <Show when={control().output_preview}><pre class="wf-execution-output">{control().output_preview}</pre></Show>
           <Show when={control().output_files}>{files=>
            <RuntimeFileEvidence files={files()} matches={control().output_files_match} t={p.t}/>
           }</Show>
           <Show when={control().output_truncated||control().output_preview_partial}>
            <small>{p.t('当前显示部分输出。','Showing partial output.')}</small>
           </Show>
          </dd>
         </>}</Show>
         <Show when={item().action_id}><dt>{p.t('验收动作','Check')}</dt><dd>{item().action_id}</dd></Show>
         <Show when={item().input_sha256}><dt>{p.t('正常输入摘要','Normal input digest')}</dt><dd><code>{item().input_sha256}</code></dd></Show>
         <Show when={item().previous_sha256!==undefined}><dt>{p.t('写入前摘要','Before write')}</dt>
          <dd><code>{item().previous_sha256??p.t('新建文件','New file')}</code></dd></Show>
         <Show when={item().sha256}><dt>{item().kind==='file'?p.t('写入后摘要','After write'):p.t('被测文件摘要','File under test')}</dt>
          <dd><code>{item().sha256}</code></dd></Show>
         <Show when={item().size!==undefined}><dt>{p.t('字节数','Size')}</dt><dd>{item().size} B</dd></Show>
         <Show when={item().exit_code!==undefined}><dt>{p.t('退出码','Exit code')}</dt><dd>{item().exit_code}</dd></Show>
         <Show when={item().source_manifest_sha256}><dt>{p.t('输入清单摘要','Input manifest')}</dt>
          <dd><Show when={item().kind==='build'&&item().input_file_count!==undefined}>
            <div>{item().input_file_count} {p.t('个输入文件','input files')}</div>
           </Show><code>{item().source_manifest_sha256}</code></dd></Show>
         <Show when={item().expected_output_sha256}><dt>{p.t('已审输出摘要','Approved output digest')}</dt>
          <dd><code>{item().expected_output_sha256}</code></dd></Show>
         <Show when={item().observed_output_sha256}><dt>{p.t('实际输出摘要','Observed output digest')}</dt>
          <dd><code>{item().observed_output_sha256}</code></dd></Show>
         <Show when={item().subject}>{subject=><>
          <dt>{p.t('程序摘要','Program digest')}</dt><dd><code>{subject().sha256}</code></dd>
          <dt>{p.t('来源开发审批','Development approval')}</dt><dd><code>{subject().approval_sha256}</code></dd>
         </>}</Show>
         <Show when={item().control}>{control=><>
          <Show when={control().input_sha256}><dt>{p.t('对照输入摘要','Contrast input digest')}</dt>
           <dd><code>{control().input_sha256}</code></dd></Show>
          <Show when={control().expected_output_sha256}><dt>{p.t('对照预期输出摘要','Expected contrast output digest')}</dt>
           <dd><code>{control().expected_output_sha256}</code></dd></Show>
          <Show when={control().observed_output_sha256}><dt>{p.t('对照实际输出摘要','Observed contrast output digest')}</dt>
           <dd><code>{control().observed_output_sha256}</code></dd></Show>
         </>}</Show>
        </dl>
       </details>
      </Show>
     </div>
      <Show when={!record().live&&item().kind==='file'&&item().path}><a class="wf-file-download" href={recoveryHref(id)} download="" aria-label={p.t('下载','Download')+' '+item().path}><WorkflowIcon name="download" size={15}/>{p.t('下载','Download')}</a></Show>
     </li>}</Show>}</For></ul>
    </Show>
   </section>}
  </Show>
 </Show>
 </WorkflowDialog>
 <Show when={canRework()}><div class="wf-actions"><button type="button" aria-haspopup="dialog" onClick={()=>openPanel('rework')}><WorkflowIcon name="history" size={16}/>{p.t(...panelLabels.rework)}</button></div></Show>
 <section class="wf-stage-composer" aria-label={p.t('阶段对话','Stage conversation')}>
  <div class="wf-conversation-inline" inert={conversationOpen()}>
   <button ref={dialogueTrigger} type="button" class="wf-conversation-entry" aria-controls={conversationOpen()?conversationId:undefined}
    aria-expanded={conversationOpen()} onClick={()=>openConversation()}><WorkflowIcon name="message" size={16}/>{p.t('打开阶段对话','Open stage conversation')}</button>
   <Show when={previousVersion()&&p.onStageVersion}><button type="button" class="wf-previous-version" onClick={()=>p.onStageVersion?.(previousVersion()!)}><WorkflowIcon name="history" size={15}/>{p.t('查看此阶段上一版','View previous stage version')}</button></Show>
  </div>
  <Show when={conversationOpen()}>
   <div id={conversationId} class="wf-conversation-float" data-asking={askingMode()} role="group" aria-label={p.t('阶段对话面板','Stage conversation panel')}
    onKeyDown={e=>{if(e.key==='Escape'&&!e.isComposing){e.preventDefault();closeConversation();}}}>
    <div class="wf-conversation-heading"><div><h2>{draft().mark?p.t('页面批注','Page comment'):p.t('阶段对话','Stage conversation')}</h2><span>{p.node.name}</span></div>
     <button type="button" class="wf-icon-button" aria-label={p.t('收起阶段对话','Close stage conversation')} onClick={()=>closeConversation()}><WorkflowIcon name="close" size={16}/></button>
    </div>
  <WorkflowDraftNotice message={panel()||feedbackOpen()&&feedbackAvailable()?'':draftError()}/>
  <div class="wf-conversation-history">
  <div ref={conversationScroll} class="wf-conversation-scroll" onWheel={()=>{followLatest=false;}}
   onPointerDown={()=>{followLatest=false;}} onKeyDown={event=>{
    if(['ArrowUp','ArrowDown','PageUp','PageDown','Home','End'].includes(event.key))followLatest=false;
   }} onScroll={event=>{
    const {scrollTop,scrollHeight,clientHeight}=event.currentTarget;
    if(scrollHeight-scrollTop-clientHeight<48)followLatest=true;
   }}>
    <div class="wf-conversation-log" role="log" aria-label={p.t('阶段对话记录','Stage discussion history')}>
     <For each={[...discussion().keys()]}>{id=>{
      const initial=untrack(()=>discussion().get(id)!);
      const item=()=>discussion().get(id)??initial;
      const turn=()=>{const value=item();return 'turn' in value?value.turn:undefined;};
      const event=()=>{const value=item();return 'event' in value?value.event:undefined;};
      return <Show when={turn()} fallback={<article class="wf-message-assistant">
       <Show when={typeof event()?.reply==='string'}><p>{String(event()?.reply)}</p></Show>
       <Show when={Array.isArray(event()?.questions)}><strong>{p.t('需要你确认','Please clarify')}</strong><ul><For each={event()!.questions as string[]}>{q=><li>{q}</li>}</For></ul></Show>
       <Show when={typeof event()?.error==='string'}><p>{String(event()?.error)}</p></Show>
      </article>}>{turn=><article>
      <p class="wf-message-user">{turn().question}</p>
      <Show when={!turn().earlier_context&&!turn().unverified_context&&p.stage.annotations.find(a=>a.id===turn().annotation_id)}>{reference=>
       <button type="button" class="wf-link wf-message-reference" onClick={()=>revealReferencedMark(reference().target)}>
        {p.t('定位引用','Locate reference')} · {reference().target}
       </button>
      }</Show>
      <Show when={!turn().earlier_context&&!turn().unverified_context&&followUps().find(a=>a.id===turn().follow_up_id)}>{reference=>
       <button type="button" class="wf-link wf-message-reference" onClick={()=>revealFollowUp(reference().id)}>
        {p.t('查看引用的补充要求','View referenced request')}<Show when={reference().source_id}> · {reference().source_id}</Show>
       </button>
      }</Show>
      <p class="wf-message-assistant"><Show when={turn().earlier_context||turn().unverified_context}>
       <small class="wf-composer-caption">{turn().unverified_context?p.t('历史答复 · 版本待核对','Historical answer · version unverified'):p.t('之前的阶段状态','Earlier stage context')} · </small>
      </Show>{turn().answer??turn().error??p.t('正在回答…','Working on a reply…')}</p>
     </article>}</Show>;}}</For>
    </div>
    <FollowUpList/>

  </div>
  <Show when={conversationReference()}>{reference=><div class="wf-conversation-annotation">
   <span>{reference().label}</span><p title={reference().text}>{reference().text}</p>
   <Show when={reference().removable}><button type="button" class="wf-icon-button" aria-label={p.t('移除引用','Remove reference')}
    onClick={()=>{save({questionFollowUp:undefined,questionAnnotation:undefined});dialogueInput?.focus({preventScroll:true});}}>
     <WorkflowIcon name="close" size={14}/>
    </button></Show>
  </div>}</Show>
  </div>
  <div class="wf-conversation-controls">
  <Show when={conversationOpen()&&p.onAsk&&!draft().mark&&(active()||amending())}>
   <div class="wf-conversation-modes" role="group" aria-label={p.t('对话用途','Conversation purpose')}>
    <button type="button" aria-pressed={askingMode()} onClick={()=>setAskingMode(true)}>{p.t('提问','Ask')}</button>
    <button type="button" aria-pressed={!askingMode()} onClick={()=>setAskingMode(false)}>{p.t('补充或修订','Follow up or revise')}</button>
   </div>
  </Show>
  <Show when={conversationOpen()&&askingMode()&&p.onAsk&&!draft().mark}>
   <form class="wf-composer-form" onSubmit={e=>{e.preventDefault();void askQuestion();}}>
    <label>{p.t('对当前阶段提问','Ask about this stage')}<textarea ref={dialogueInput} rows="2" maxLength={4000} value={draft().question??''}
     onInput={e=>save({question:e.currentTarget.value})}/></label>
    <div class="wf-composer-actions"><button type="submit" disabled={p.asking||p.dialogueReadOnly||!!inputScopeIssue()||!!priorArtifactIssue()||!draft().question?.trim()}>{p.asking?p.t('正在回答…','Answering…'):p.t('发送问题','Send question')}</button></div>
   </form>
  </Show>
  <Show when={canSupplement()&&(!askingMode()||draft().mark)}>
   <Show when={draft().mark&&reviewing()} fallback={<SupplementForm/>}>
    <form class="wf-composer-form" data-annotation-editor onSubmit={e=>{e.preventDefault();void annotate();}}>
     <label>{p.t('批注','Comment')} · {draft().mark!.target}<textarea ref={commentBox} value={draft().comment??''} onInput={e=>save({comment:e.currentTarget.value})} rows="2" required/></label>
     <div class="wf-composer-actions"><button type="button" onClick={dismissMark}>{p.t('取消','Cancel')}</button><button type="submit" disabled={!editable()||!draft().comment?.trim()}>{p.t('保存批注','Save comment')}</button></div>
    </form>
   </Show>
  </Show>
   </div>
  </div>
  </Show>
 </section>
 <WorkflowDialog open={showingImpact()} title={p.t('修订影响','Revision impact')} size="compact"
  locale={p.t('zh-CN','en')} onClose={()=>setImpactOpen(false)}>
  <Show when={showingImpact()}><div class="wf-stage-panel wf-revision-impact">
   <Show when={revisionImpact()} fallback={<Show when={impactError()}
    fallback={<p role="status">{p.t('正在核对受影响的阶段…','Checking affected stages…')}</p>}>
    <p role="alert">{impactError()}</p>
   </Show>}>{impact=>
    <>
     <Show when={impact().affected.some(stage=>!stage.writable)}>
      <p class="wf-revision-impact-blocked" role="alert">{p.t('请先将标记的会话移回原项目或恢复会话。','Move the marked conversations back to this project or restore them before revising.')}</p>
     </Show>
     <h3>{p.t('将重开','Reopens')}</h3>
     <ul class="wf-revision-impact-list"><For each={impact().affected}>{stage=><li>
      {stage.name}<Show when={!stage.writable}><small>{p.t('会话不可用','Conversation unavailable')}</small></Show>
     </li>}</For></ul>
     <Show when={impact().retained.length}>
      <h3>{p.t('继续保留','Stays as is')}</h3>
      <ul class="wf-revision-impact-list"><For each={impact().retained}>{stage=><li>{stage.name}</li>}</For></ul>
     </Show>
     <p class="wf-muted">{p.t('原版本仍可在会话列表中查看。','Earlier versions remain in the conversation list.')}</p>
    </>
   }</Show>
  </div></Show>
 </WorkflowDialog>
 <Show when={stageReviewKey()}>
  <WorkflowRequirementReview open={sourceReviewOpen()} basis={p.stage.source_review} followUpBasis={p.stage.follow_up_review} stage={p.stage}
   draft={draft().sourceReview} followUpDraft={draft().followUpReview}
   disabled={approvalDisabled()} error={p.actionError||draftError()||undefined} final={finishesRun()} t={p.t}
   onChange={review=>save({sourceReview:review})} onFollowUpChange={review=>save({followUpReview:review})}
   onApprove={(source,followUp)=>void submitSourceReview(source,followUp)}
   onClose={()=>setSourceReviewTarget(undefined)} onReadResult={()=>{setSourceReviewTarget(undefined);returnToMark('summary');}}/>
 </Show>
 <Show when={p.completed&&!deliveryEvidenceLost()||active()&&(workStatus()!=='failed'||!!p.stage.artifact)}><footer class="wf-footer">
 <Show when={p.completed&&!deliveryEvidenceLost()} fallback={<>
 <Show when={p.stage.status==='running'}><span role="status">{interrupted()?p.t('原执行已停止，等待核查。','The original execution stopped. Its record is ready to check.'):stopping()?p.t('已请求停止，正在收尾…','Stop requested. Finishing up…'):p.t('正在执行此节点…','Running this stage…')}</span>
 <Show when={p.onStop&&p.stage.operation_id&&!interrupted()}><button ref={stopTrigger} type="button" class="wf-stop-trigger"
   aria-haspopup="dialog" aria-disabled={stopping()||p.stopSubmitting} onClick={event=>{
    if(stopping()||p.stopSubmitting)return;
    event.currentTarget.focus({preventScroll:true});setStopTarget(p.stage.operation_id);
   }}>{p.t('停止本次执行','Stop this execution')}</button></Show>
 <Show when={interrupted()}><button type="button" disabled={p.busy} onClick={()=>void recoverAttempt()}>{p.t('核查执行状态','Check interrupted execution')}</button></Show></Show>
 <Show when={clarificationPending()||p.stage.artifact&&(workStatus()==='failed'||workStatus()==='needs_input')}
  fallback={<Show when={p.stage.status!=='running'&&(!manualOnly()||pendingFollowUps().length||p.stage.status==='needs_input')}><button class={reviewing()&&!pendingFollowUps().length?'':'wf-primary'} type="button" aria-haspopup={retryAcknowledgement()?'dialog':undefined} disabled={!editable()||!!inputScopeIssue()||!!p.sending||parseBusy()||openAnnotations().length>0&&!priorArtifactIssue()} onClick={()=>void execute()}>{priorArtifactIssue()?regenerationLabel():pendingFollowUps().length?p.t('按补充要求执行','Run with requests'):reviewing()?p.t('重新生成','Regenerate'):p.stage.status==='needs_input'?p.t('提交补充并执行','Submit answers and run'):p.t('执行此步','Run this stage')}</button></Show>}>
  <button type="button" class="wf-primary" aria-haspopup="dialog" onClick={()=>setFeedbackOpen(true)}>
   {workStatus()==='failed'?p.t('查看执行故障','View execution issue'):p.t('查看澄清问题','View clarification')}
  </button></Show>
 <Show when={reviewing()}><button class="wf-primary" type="button" title={hasApprovalIssues()?p.t('在本步标题处查看审核待办','Open review tasks at the stage heading'):undefined}
  disabled={proposedAnnotations().length?!editable():approvalDisabled()} aria-haspopup={proposedAnnotations().length||stageReviewKey()?'dialog':undefined} onClick={event=>{
   if(proposedAnnotations().length){openPanel('comments');return;}
   const basis=stageReviewKey();
   if(basis){event.currentTarget.focus({preventScroll:true});setSourceReviewTarget(basis);}
   else void p.onAction('approve',{});
  }}>{proposedAnnotations().length?p.t('复核批注修改','Review comment changes'):
     (p.stage.follow_up_review?(p.stage.source_review?p.t('核对原文与补充后审批','Review sources and follow-ups to approve'):
      p.t('核对补充后审批','Review follow-ups to approve')):p.stage.source_review?p.t('核对原文后审批','Review sources and approve'):
      finishesRun()?p.t('审核通过并完成','Approve and finish'):p.t('审核通过，进入下一步','Approve and continue'))+' →'}</button></Show>
 </>}><p class="wf-completion-message" role="status" tabindex="-1"><WorkflowIcon name="check" size={16}/>{p.t('所有节点均已审核通过。','All stages have been approved.')}</p></Show>
 </footer></Show>
 </article>;
}
