import {api} from './api';
import type {RunStage,StageRun} from './stage-workflows';

export type BenchRole = 'upper'|'lower';
export type BenchStepState = 'pending'|'dispatched'|'unconfirmed'|'waiting_for_operator'|'passed'|'failed'|'stopped'|'blocked';
export type BenchVerdict = 'passed'|'conditional'|'failed'|'waiting'|'incomplete'|'stopped';
export type BenchExecution = 'kernel_analysis';
export type CredentialAction = 'issue'|'revoke';
export type CredentialRequest = {
  operation_id:string;role:BenchRole;action:CredentialAction;expected_version:string|null;
};
export type CredentialReceipt = CredentialRequest & {version:string|null};
export type BenchListenerIdentity={owner:string;operation_id:string};
export type BenchListenerSetup=BenchListenerIdentity&{expected_operation_id:string|null;address:string;port:number};
export type BenchListenerView={owner:string;operation_id:string|null;origin:string|null;reason:string|null;
  state:'idle'|'starting'|'listening'|'closing'|'closed'|'failed';};
export type BenchAnalysis = {
  engine:'opencode'|'claude-code';state:'complete'|'needs_input'|'unconfirmed';
  session_sha256:string|null;text:string|null;
};
export type SerialProblem = 'configuration'|'port_unavailable'|'no_complete_frame'|'frame_too_large'|
  'invalid_utf8'|'prior_frame_unavailable'|'exchange_unconfirmed';
export type SerialCommand = {name:string;line:string};
export type SerialExchange = {command:string;command_sha256:string};

export function serialCommandDraft(value:unknown):value is SerialCommand{
  if(!value||typeof value!=='object')return false;
  const row=value as Partial<SerialCommand>;
  return typeof row.name==='string'&&row.name.length<=64&&typeof row.line==='string'&&row.line.length<=256;
}

export function validSerialCommand(command:SerialCommand){
  return /^[A-Za-z0-9_-]{1,64}$/.test(command.name)&&/^[ -~]{1,256}$/.test(command.line)&&!!command.line.trim();
}

export async function serialExchange(command:SerialCommand):Promise<SerialExchange>{
  const hash=new Uint8Array(await crypto.subtle.digest('SHA-256',new TextEncoder().encode(command.line)));
  return {command:command.name,command_sha256:Array.from(hash,byte=>byte.toString(16).padStart(2,'0')).join('')};
}
export type BenchReceipt = {value:string|null;sha256:string|null;analysis?:BenchAnalysis;
  serial_observation?:{baud:number;ending:'lf'|'crlf';exchange?:SerialExchange&{dispatch:string}};serial_problem?:SerialProblem};
export const validSerialBaud=(baud:number)=>Number.isInteger(baud)&&baud>=50&&baud<=4_000_000;
export type BenchAttempt = {
  dispatch:string;started_at?:number;finished_at:number;receipt?:BenchReceipt;reason?:string;
  outcome?:'waiting_for_operator'|'unconfirmed';question_index?:number;
};
export type LateSerialObservation = {
  dispatch:string;received_at:number;
  frame:{value:string;sha256:string;serial_observation:{baud:number;ending:'lf'|'crlf'}};
};
export type BenchAnalysisRecovery = {source_dispatch:string;at:number;resume_from?:string;frame_source_dispatch?:string};
export type BenchQuestionKind = 'resource'|'hands_on'|'analysis';
export type BenchPlannedQuestion = {
  operator:BenchRole;prompt:string;kind:BenchQuestionKind;wait_seconds?:number;fallback?:string;
};
export type BenchQuestion = {
  operator:BenchRole;prompt:string;deadline:number|null;
  fallback?:string|null;
  decision?:{kind:'answer'|'assumption';text:string;at:number;dispatched_at?:number};
};
export type BenchStep = {
  id:string;role:BenchRole;probe:string;expected:string;after:string[];state:BenchStepState;
  execution?:BenchExecution;serial_baud?:number;serial_exchange?:SerialExchange;blocked_by?:string[];reason?:string;question?:BenchQuestion;resource_wait_at?:number;
  receipt?:BenchReceipt;earlier_attempts?:BenchAttempt[];finished_at?:number;dispatch?:string;question_history?:BenchQuestion[];
  analysis_recovery_available?:true;analysis_recovery_frame_dispatch?:string;analysis_recoveries?:BenchAnalysisRecovery[];
  late_observation?:LateSerialObservation;late_review?:LateReplyReviewReceipt;
};
export type BenchRunRow = {id:string;case_id:string;started_at:number;operation_id:string|null;retest_of?:string|null};
export type SupplementReview = {operation_id:string;question_id:string;supplement_operation:string;
  disposition:'retain'|'retest';note:string};
export type SupplementReviewReceipt = SupplementReview&{at:number};
export type LateReplyReview = {
  operation_id:string;step:string;dispatch:string;frame_sha256:string;disposition:SupplementReview['disposition'];note:string;
};
export type LateReplyReviewReceipt = LateReplyReview&{at:number;retest_steps?:string[]};
export type BenchSupplement = {
  step:string;operator:BenchRole;question_id:string;operation_id:string;dispatch:string;
  prompt:string;assumption:string;text:string;at:number;review?:SupplementReviewReceipt;
};
export type BenchReport = {
  run:string;binding:{case_id:string};workflow_state:'current'|'stale';evidence_kind:'supplementary_file_snapshot';
  verdict:BenchVerdict;paired_roles:BenchRole[];participants?:BenchRole[];steps:BenchStep[];snapshot_sha256:string;
  credential_versions?:Partial<Record<BenchRole,string>>;
  credential_issues?:Partial<Record<BenchRole,string>>;
  awaiting_late_frame?:true;
  station_contacts?:Partial<Record<BenchRole,{
    state:'recent'|'quiet'|'ended';at:number;analysis_upgrade_steps?:string[];
  }>>;
  supplements?:BenchSupplement[];
  retests?:Record<string,string>;
  retest_origin?:{run:string;review_operation_id:string;step:string;dispatch:string;scope?:'affected'}&(
    {kind?:undefined;question_id:string;answer_sha256:string}|{kind:'late_reply';frame_sha256:string;source_plan_sha256:string});
  assumptions:{step:string;text:string;at:number;operator?:BenchRole;prompt?:string;dispatched_at?:number}[];
};
export type BenchPlanStep = Pick<BenchStep,'id'|'role'|'probe'|'expected'|'after'|'execution'|'serial_baud'|'serial_exchange'>&
  {question?:BenchPlannedQuestion};
export type BenchStartRequest = {
  operation_id:string;expected_revision:number;case_id:string;plan:{steps:BenchPlanStep[]};
};

export function benchClient(run:Pick<StageRun,'id'|'project_id'>,stage:Pick<RunStage,'node_id'|'stage_session_id'>){
  const path='/api/stage-workflows/runs/'+encodeURIComponent(run.id)+
    '/stages/'+encodeURIComponent(stage.node_id)+'/bench-runs';
  const scope={project_id:run.project_id,conversation_id:stage.stage_session_id!};
  const query=new URLSearchParams(scope);
  const credentials=(id:string)=>path+'/'+encodeURIComponent(id)+'/credentials';
  const listener=(id:string)=>path+'/'+encodeURIComponent(id)+'/listener';
  return {
    list(signal?:AbortSignal){
      return api.request<BenchRunRow[]>(path+'?'+query,'GET',undefined,signal);
    },
    report(id:string,signal?:AbortSignal){
      return api.request<BenchReport>(path+'/'+encodeURIComponent(id)+'?'+query,'GET',undefined,signal);
    },
    reviewSupplement(id:string,request:SupplementReview,signal?:AbortSignal){
      return api.request<SupplementReviewReceipt>(path+'/'+encodeURIComponent(id)+'/supplement-review','POST',{...scope,...request},signal);
    },
    reviewLateReply(id:string,request:LateReplyReview,signal?:AbortSignal){
      return api.request<LateReplyReviewReceipt>(path+'/'+encodeURIComponent(id)+'/late-reply-review','POST',{...scope,...request},signal);
    },
    startRetest(id:string,review:string,revision:number,signal?:AbortSignal){
      return api.request<{id:string}>(path+'/'+encodeURIComponent(id)+'/retests','POST',
        {...scope,operation_id:review,expected_revision:revision},signal);
    },
    recoverAnalysis(id:string,step:string,sourceDispatch:string,revision:number,signal?:AbortSignal){
      return api.request<BenchAnalysisRecovery>(path+'/'+encodeURIComponent(id)+'/analysis-recovery','POST',
        {...scope,step,source_dispatch:sourceDispatch,expected_revision:revision},signal);
    },
    changeCredential(id:string,request:CredentialRequest,signal?:AbortSignal){
      return api.request<CredentialReceipt>(credentials(id),'POST',{...scope,...request},signal);
    },
    readCredential(id:string,operation:string,signal?:AbortSignal){
      return api.request<CredentialReceipt>(credentials(id)+'/'+encodeURIComponent(operation)+'?'+query,'GET',undefined,signal);
    },
    downloadCredential(id:string,operation:string,signal?:AbortSignal){
      return api.request<{run:string;role:BenchRole;token:string}>(
        credentials(id)+'/'+encodeURIComponent(operation)+'/download?'+query,'GET',undefined,signal);
    },
    listener(id:string,signal?:AbortSignal){
      return api.request<BenchListenerView>(listener(id)+'?'+query,'GET',undefined,signal);
    },
    startListener(id:string,request:BenchListenerSetup,signal?:AbortSignal){
      return api.request<BenchListenerView>(listener(id)+'/start','POST',{...scope,...request},signal);
    },
    stopListener(id:string,request:BenchListenerIdentity,signal?:AbortSignal){
      return api.request<BenchListenerView>(listener(id)+'/stop','POST',{...scope,...request},signal);
    },
    listenerTrust(id:string,operation:string,signal?:AbortSignal){
      return api.request<{operation_id:string;certificate:string}>(
        listener(id)+'/'+encodeURIComponent(operation)+'/trust?'+query,'GET',undefined,signal);
    },
    start(request:BenchStartRequest,signal?:AbortSignal){
      return api.request<{id:string}>(path,'POST',{...scope,...request},signal);
    },
  };
}
