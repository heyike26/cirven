import {batch,createEffect,createMemo,createSignal,For,Index,onCleanup,onMount,Show} from 'solid-js';
import {ApiError,operationId} from './api';
import {draftKey,type RunStage,type StageRun} from './stage-workflows';
import {benchClient,serialCommandDraft,serialExchange,validSerialBaud,validSerialCommand,type SerialCommand,type SerialProblem,type BenchAnalysis,type BenchAttempt,type BenchExecution,type BenchQuestionKind,type BenchPlannedQuestion,type BenchReport,type BenchRole,type BenchRunRow,type BenchStartRequest,type BenchStep} from './workflow-bench';
import WorkflowBenchCredentials from './WorkflowBenchCredentials';
import WorkflowBenchSupplement,{WorkflowBenchReview} from './WorkflowBenchSupplement';
import './workflow-bench.css';

type Translate=(zh:string,en:string)=>string;
type QuestionDraft={operator:BenchRole;kind:BenchQuestionKind;prompt:string;waitMinutes:string;fallback:string;useFallback:boolean};
type ProbeDraft={role:BenchRole;probe:string;expect:string;execution?:BenchExecution;serialBaud?:string;
  independent?:boolean;question?:QuestionDraft;serialCommand?:SerialCommand};
type Draft={caseId:string;probes:ProbeDraft[];pending?:BenchStartRequest};
const probeName=/^[A-Za-z0-9_-]{1,64}$/;
const roles=['upper','lower'] as const;
const questionKinds:Record<BenchQuestionKind,[string,string]>={
  resource:['确认资料或设备','Check documents or equipment'],
  hands_on:['现场操作协助','Hands-on assistance'],
  analysis:['分析澄清','Clarify analysis'],
};
const serialFault:Record<SerialProblem,[string,string]>={
  configuration:['工位串口配置与计划不一致。','The station serial setup does not match the plan.'],
  port_unavailable:['本机端口无法打开。请核对连接和占用情况。','The port could not be opened. Check the connection and whether it is in use.'],
  no_complete_frame:['等待时间内没有收到完整的一行。','No complete line arrived before the timeout.'],
  frame_too_large:['串口帧超过 4096 字节。','The serial frame exceeded 4,096 bytes.'],
  invalid_utf8:['串口帧不是有效的 UTF-8。','The serial frame was not valid UTF-8.'],
  exchange_unconfirmed:['未能确认指令效果。请核对设备状态。','The command outcome is uncertain. Check the device state.'],
  prior_frame_unavailable:['续接所需的原始串口帧无法读取。','The original serial frame was unavailable for continuation.'],
};
const engineText={opencode:'OpenCode','claude-code':'Claude Code'} as const;
const causeText:Record<string,[string,string]> = {
  dispatch_expired:['已下发，回执超时。','Dispatch was issued and its receipt timed out.'],
  'role unpaired':['工位凭据已撤销，请核对已下发工作。','Station credential revoked. Review the dispatched work.'],
  native_resume_observation_missing:['续接时未取得原探针观测。请在工位核对探针。','The observation was unavailable on resume. Check the probe at the station.'],
  serial_exchange_unconfirmed:['原指令可能已发出。此派发不会自动重发。','The original command may have been sent. This dispatch will not resend it automatically.'],
  serial_prerequisite_assumed:['前置步骤使用了待核实的假设。请补充答复并安排复测后再发令。','A prerequisite used an unverified assumption. Provide the missing answer and arrange a retest before sending the command.'],
  kernel_missing_after_exchange:['已收到设备回复。原派发还缺少所需的内核分析。','The device replied, but the required kernel analysis is missing for this dispatch.'],
  native_turn_unconfirmed:['工位尚未确认内核完成。请核对该工位的原会话。','The station has not confirmed kernel completion. Check its original session.'],
};
const stepText:Record<BenchStep['state'],[string,string]>={
  pending:['待执行','Queued'],dispatched:['已下发','Dispatched'],unconfirmed:['待核对','Unconfirmed'],
  waiting_for_operator:['待操作员','Waiting for operator'],passed:['已符合','Matched'],failed:['不符合','Mismatch'],stopped:['已停止','Stopped'],
  blocked:['前置步骤受阻','Prerequisite blocked'],
};
const verdictText:Record<BenchReport['verdict'],[string,string]>={
  passed:['观测符合','Observations matched'],conditional:['有条件','Conditional'],failed:['观测不符','Observation mismatch'],
  waiting:['等待处理','Waiting'],incomplete:['进行中','In progress'],stopped:['已停止','Stopped'],
};

function fresh():Draft{
  return {caseId:'',probes:roles.map(role=>({role,probe:'',expect:''}))};
}

function questionDraftValid(value:QuestionDraft){
  return value&&roles.includes(value.operator)&&typeof value.kind==='string'&&Object.hasOwn(questionKinds,value.kind)&&
    typeof value.prompt==='string'&&value.prompt.length<=512&&typeof value.fallback==='string'&&value.fallback.length<=512&&
    typeof value.waitMinutes==='string'&&value.waitMinutes.length<=8&&typeof value.useFallback==='boolean';
}

function offersFallback(row:ProbeDraft){
  return !row.serialCommand&&row.execution==='kernel_analysis'&&row.question?.kind==='analysis';
}

function canAssume(row:ProbeDraft){
  return offersFallback(row)&&row.question?.useFallback;
}

function plannedQuestion(row:ProbeDraft):BenchPlannedQuestion|undefined{
  const value=row.question;
  if(!value)return;
  return {operator:value.operator,kind:value.kind,prompt:value.prompt.trim(),
    ...(canAssume(row)?{fallback:value.fallback.trim(),wait_seconds:Number(value.waitMinutes)*60}:{})};
}

function loadDraft(key:string):Draft{
  try{
    const raw=localStorage.getItem(key);
    if(!raw)return fresh();
    const value=JSON.parse(raw) as Partial<Draft>;
    if(typeof value.caseId!=='string'||!Array.isArray(value.probes)||value.probes.length<2||value.probes.length>32||
      value.probes.some(row=>!row||!roles.includes(row.role)||typeof row.probe!=='string'||typeof row.expect!=='string'||
        (row.execution!==undefined&&row.execution!=='kernel_analysis')||
        (row.serialBaud!==undefined&&(typeof row.serialBaud!=='string'||row.serialBaud.length>8))||
        (row.serialCommand!==undefined&&!serialCommandDraft(row.serialCommand))||
        (row.independent!==undefined&&typeof row.independent!=='boolean')||
        (row.question!==undefined&&!questionDraftValid(row.question))))return fresh();
    const saved=value.pending;
    const pending=saved&&typeof saved.operation_id==='string'&&typeof saved.case_id==='string'&&
      Number.isSafeInteger(saved.expected_revision)&&Array.isArray(saved.plan?.steps)?saved:undefined;
    return {caseId:value.caseId,probes:value.probes,pending};
  }catch{return fresh();}
}

function reasonFor(step:Pick<BenchStep,'reason'>){
  const reason=step.reason;
  return reason&&Object.hasOwn(causeText,reason)?causeText[reason]:undefined;
}

function recordedEvidence(step:BenchStep){
  if(step.receipt?.value!=null)return step.receipt;
  const recovery=step.analysis_recoveries?.at(-1);
  const source=step.analysis_recovery_frame_dispatch??recovery?.frame_source_dispatch??recovery?.source_dispatch;
  return source?step.earlier_attempts?.find(attempt=>attempt.dispatch===source)?.receipt:undefined;
}

function waitingForResource(step:BenchStep){
  return step.state==='pending'&&step.resource_wait_at!=null;
}

function waitingForResume(step:BenchStep){
  return step.execution==='kernel_analysis'&&step.question?.decision?.kind==='answer'&&
    step.earlier_attempts?.at(-1)?.receipt?.analysis?.state==='needs_input';
}

function NativeAnalysis(p:{analysis:BenchAnalysis;t:Translate;history?:readonly BenchAttempt[]}){
  const resumed=()=>p.analysis.state==='complete'&&!!p.analysis.session_sha256&&
    p.history?.some(attempt=>attempt.receipt?.analysis?.state==='needs_input'&&
      attempt.receipt.analysis.engine===p.analysis.engine&&attempt.receipt.analysis.session_sha256===p.analysis.session_sha256);
  const textLabel=()=>p.analysis.state==='needs_input'?p.t('工位提问','Station question'):p.t('补充分析','Supplementary analysis');
  return <dl class="wf-bench-analysis">
    <dt>{p.t('执行内核','Kernel')}</dt><dd>{engineText[p.analysis.engine]}</dd>
    <Show when={resumed()}><dt>{p.t('续接','Continuation')}</dt><dd>{p.t('已续接原会话','Original session resumed')}</dd></Show>
    <Show when={p.analysis.text}><dt>{textLabel()}</dt><dd class="wf-bench-analysis-text">{p.analysis.text}</dd></Show>
    <Show when={p.analysis.session_sha256}><dt>{p.t('会话摘要','Session fingerprint')}</dt><dd class="wf-bench-digest">{p.analysis.session_sha256}</dd></Show>
  </dl>;
}


function DispatchAttempt(p:{attempt:BenchAttempt;step:BenchStep;number:number;t:Translate;formatTime:(time:number)=>string}){
  const [open,setOpen]=createSignal(false);
  const receipt=()=>p.attempt.receipt;
  const outcome=()=>p.attempt.outcome??(receipt()?'waiting_for_operator':'unconfirmed');
  const reason=()=>reasonFor(p.attempt);
  const answered=()=>{
    const index=p.attempt.question_index;
    const earlier=p.step.question_history??[];
    if(index===undefined||!Number.isSafeInteger(index)||index<0||index>earlier.length)return;
    const question=index===earlier.length?p.step.question:earlier[index];
    return question?.decision?.kind==='answer'?question:undefined;
  };

  return <details class="wf-bench-attempt" onToggle={event=>setOpen(event.currentTarget.open)}>
    <summary>
      <span>{p.t(`第 ${p.number} 次`,`Attempt ${p.number}`)}</span>
      <span class="wf-bench-badge" data-state={outcome()}>{outcome()==='waiting_for_operator'
        ?p.t('当时待答复','Awaited an answer'):p.t(...stepText.unconfirmed)}</span>
      <time dateTime={new Date(p.attempt.finished_at*1000).toISOString()}>{p.formatTime(p.attempt.finished_at)}</time>
      <Show when={reason()}>{text=><small>{p.t(...text())}</small>}</Show>
    </summary>
    <Show when={open()}>
      <dl>
        <dt>{p.t('派发编号','Dispatch ID')}</dt><dd class="wf-bench-digest">{p.attempt.dispatch}</dd>
        <Show when={p.attempt.started_at!=null}>
          <dt>{p.t('下发时间','Dispatched at')}</dt>
          <dd><time dateTime={new Date(p.attempt.started_at!*1000).toISOString()}>{p.formatTime(p.attempt.started_at!)}</time></dd>
        </Show>
        <Show when={receipt()} fallback={<><dt>{p.t('工位回执','Station receipt')}</dt>
          <dd>{p.t('没有已接收的回执','No accepted receipt')}</dd></>}>
          {saved=><>
            <dt>{p.t('实际文本','Observed text')}</dt>
            <dd><Show when={saved().value!=null} fallback={p.t('未取得可核验读数','No verifiable reading')}>
              {saved().value===''?p.t('空文本','Empty text'):<pre>{saved().value}</pre>}
            </Show></dd>
            <Show when={saved().sha256}><dt>SHA-256</dt><dd class="wf-bench-digest">{saved().sha256}</dd></Show>
            <Show when={saved().serial_problem}>{problem=><>
              <dt>{p.t('串口状态','Serial status')}</dt><dd>{p.t(...serialFault[problem()])}</dd>
            </>}</Show>
          </>}
        </Show>
        <Show when={answered()}>{question=><>
          <dt>{p.t('工位提问','Station question')}</dt><dd>{question().prompt}</dd>
          <dt>{p.t('操作员答复','Operator answer')}</dt><dd class="wf-bench-analysis-text">{question().decision!.text}</dd>
        </>}</Show>
      </dl>
      <Show when={receipt()?.analysis}>{analysis=><NativeAnalysis analysis={analysis()} t={p.t}/>}</Show>
    </Show>
  </details>;
}

const sameReport=(previous:BenchReport|undefined,next:BenchReport|undefined)=>
  previous?.snapshot_sha256===next?.snapshot_sha256&&previous?.awaiting_late_frame===next?.awaiting_late_frame&&
    (['upper','lower'] as const).every(role=>
    previous?.credential_versions?.[role]===next?.credential_versions?.[role]&&
    previous?.credential_issues?.[role]===next?.credential_issues?.[role]&&
    previous?.station_contacts?.[role]?.state===next?.station_contacts?.[role]?.state&&
    previous?.station_contacts?.[role]?.at===next?.station_contacts?.[role]?.at&&
    previous?.station_contacts?.[role]?.analysis_upgrade_steps?.join()===
      next?.station_contacts?.[role]?.analysis_upgrade_steps?.join());

function captureReportReading(report:HTMLElement|undefined){
  const viewport=report?.closest<HTMLElement>('.wf-dialog-body');
  if(!report?.isConnected||!viewport?.clientHeight)return;
  const bounds=viewport.getBoundingClientRect();
  const positions:{anchor:HTMLElement;offset:number}[]=[];
  function record(anchor:HTMLElement){
    const rect=anchor.getBoundingClientRect();
    if(rect.height>0&&rect.bottom>bounds.top&&rect.top<bounds.bottom)
      positions.push({anchor,offset:rect.top-bounds.top});
  }
  const focus=report.ownerDocument.activeElement;
  if(focus instanceof HTMLElement&&report.contains(focus))record(focus);
  if(!positions.length&&viewport.scrollTop<=1)return;
  for(const anchor of report.querySelectorAll<HTMLElement>(
    '.wf-bench-report-heading > strong,h3,summary,dl > :is(dt,dd),.wf-bench-question-summary > p'
  )){
    if(anchor!==focus)record(anchor);
    if(positions.length>=2)break;
  }
  return ()=>{
    if(!viewport.contains(report))return;
    for(const {anchor,offset} of positions){
      if(!report.contains(anchor))continue;
      const rect=anchor.getBoundingClientRect();
      if(!rect.height)continue;
      // The browser may already have corrected part of the shift.
      const delta=rect.top-viewport.getBoundingClientRect().top-offset;
      if(Math.abs(delta)>.5)viewport.scrollTo({top:viewport.scrollTop+delta,behavior:'instant'});
      break;
    }
  };
}

export default function WorkflowBench(p:{
  keyScope:string;run:StageRun;stage:RunStage;cases:{id:string;title?:string}[];editable:boolean;t:Translate;onTools?:()=>void;
}){
  const path=draftKey(p.run,p.stage.node_id,p.keyScope)+':bench';
  const host=benchClient(p.run,p.stage);
  const [draft,setDraft]=createSignal(loadDraft(path));
  const [rows,setRows]=createSignal<BenchRunRow[]>([]);
  const [view,setView]=createSignal<'list'|'new'|'report'>('list');
  const [report,setReport]=createSignal<BenchReport|undefined>(undefined,{equals:sameReport});
  const [selected,setSelected]=createSignal('');
  const [loading,setLoading]=createSignal(false);
  const [sending,setSending]=createSignal(false);
  const [error,setError]=createSignal('');
  const [canEditDraft,setCanEditDraft]=createSignal(false);
  const [recovering,setRecovering]=createSignal<string>();
  const [recoveryFeedback,setRecoveryFeedback]=createSignal<{step:string;dispatch:string;feedback:string}>();
  let reading:AbortController|undefined,writing:AbortController|undefined,recoveryCall:AbortController|undefined,closed=false;
  let reportHeading:HTMLElement|undefined;
  let reportElement:HTMLDivElement|undefined;
  const caseOptions=createMemo(()=>p.cases.filter(row=>p.cases.filter(other=>other.id===row.id).length===1));
  const roleName=(role:BenchRole)=>role==='upper'?p.t('上位机 A','Host A'):p.t('下位机 B','Device B');
  const formatTime=(at:number)=>new Date(at*1000).toLocaleString();
  const roleSteps=(role:BenchRole)=>report()?.steps.filter(step=>step.role===role)??[];
  function contactLabel(item:BenchReport,role:BenchRole){
    if(!item.paired_roles.includes(role))return p.t('待配对','Awaiting pairing');
    switch(item.station_contacts?.[role]?.state){
      case 'recent':return p.t('近期有回应','Recent contact');
      case 'quiet':return p.t('暂未回应','Contact overdue');
      case 'ended':return p.t('末次联络','Last contact');
      default:return item.workflow_state==='current'&&item.station_contacts&&roleSteps(role).some(
        step=>step.state==='pending'||step.state==='dispatched'||step.state==='waiting_for_operator')
        ?p.t('等待首次联络','Awaiting contact'):p.t('已发工位凭据','Credential issued');
    }
  }
  const recoveringAnalysis=(step:BenchStep)=>report()?.workflow_state==='current'&&
    (step.state==='pending'||step.state==='dispatched')&&Boolean(step.analysis_recoveries?.length);
  const needsAnalysisUpgrade=(step:BenchStep)=>recoveringAnalysis(step)&&
    report()?.station_contacts?.[step.role]?.analysis_upgrade_steps?.includes(step.id);
  const analysisWaiting=()=>p.t('待工位分析','Waiting for station analysis');
  function statusLabel(step:BenchStep){
    if(needsAnalysisUpgrade(step))
      return p.t('工位需更新','Station update needed');
    if(report()?.workflow_state==='current'&&waitingForResource(step))
      return p.t('等待设备','Waiting for equipment');
    if(report()?.workflow_state==='current'&&step.analysis_recoveries?.length){
      if(step.state==='pending')return analysisWaiting();
      if(step.state==='dispatched')return p.t('分析已派发','Analysis dispatched');
    }
    if(report()?.workflow_state==='current'&&waitingForResume(step)){
      if(step.state==='pending')return p.t('等待工位续接','Waiting for station to resume');
      if(step.state==='dispatched')return p.t('续接已下发','Resume dispatched');
    }
    return p.t(...stepText[step.state]);
  }
  const questions=()=>report()?.workflow_state==='current'?report()?.steps.filter(step=>step.question&&!step.question.decision&&
    (step.state==='waiting_for_operator'||step.state==='pending'&&step.question.deadline!=null)):[];

  function persist(value:Draft){
    localStorage.setItem(path,JSON.stringify(value));
    setDraft(value);
  }

  function update(value:Draft){
    try{persist(value);}
    catch{setError(p.t('本机无法保存台架草稿。','Could not save this bench draft locally.'));}
  }

  function changeProbe(index:number,item:Partial<ProbeDraft>){
    update({...draft(),probes:draft().probes.map((row,i)=>i===index?{...row,...item}:row)});
  }

  function changeQuestion(index:number,changes:Partial<QuestionDraft>){
    const current=draft().probes[index]?.question;
    if(current)changeProbe(index,{question:{...current,...changes}});
  }

  function updateReportReading(update:()=>void,preserve:boolean){
    const restore=preserve?captureReportReading(reportElement):undefined;
    batch(update);
    restore?.();
  }

  function read(task:(signal:AbortSignal)=>Promise<void>,quiet=false){
    reading?.abort();
    const controller=reading=new AbortController();
    if(!quiet)updateReportReading(()=>{setLoading(true);setError('');},!!error());
    void task(controller.signal).catch(()=>{
      if(!closed&&!controller.signal.aborted){
        const message=p.t('无法读取最新联调状态，可刷新重试。','Could not refresh the bench status.');
        if(error()!==message)updateReportReading(()=>setError(message),true);
      }
    }).finally(()=>{if(reading===controller){reading=undefined;setLoading(false);}});
  }

  function openReport(id:string){
    batch(()=>{setSelected(id);setReport(undefined);setView('report');});
    refreshReport();
  }

  function visitRelatedReport(id:string){
    const from=selected();
    read(async signal=>{
      const next=await host.report(id,signal);
      if(signal.aborted||closed||selected()!==from||view()!=='report')return;
      batch(()=>{setSelected(id);setReport(next);setError('');});
      reportHeading?.focus();
    },true);
  }

  function refreshReport(quiet=false){
    const id=selected();
    read(async signal=>{
      const next=await host.report(id,signal);
      if(signal.aborted||selected()!==id||closed)return;
      updateReportReading(()=>{setReport(next);setError('');},!!error()||!sameReport(report(),next));
    },quiet);
  }

  async function recoverAnalysis(step:BenchStep,focusTarget:HTMLElement){
    const id=selected(),dispatch=step.dispatch;
    if(recovering()||!dispatch||!step.analysis_recovery_available||!p.editable)return;
    const call=recoveryCall=new AbortController();
    const current=()=>!closed&&!call.signal.aborted&&selected()===id&&view()==='report';
    batch(()=>{setRecovering(step.id);setRecoveryFeedback(undefined);});
    try{
      await host.recoverAnalysis(id,step.id,dispatch,p.run.revision,call.signal);
      if(!current())return;
      focusTarget.focus({preventScroll:true});
      refreshReport(true);
    }catch(cause){
      if(!current())return;
      const definitive=cause instanceof ApiError&&[400,404,409,422].includes(cause.status)&&cause.code!=='INVALID_RESPONSE';
      const feedback=definitive&&cause instanceof Error?cause.message:p.t(
        '暂未收到确认。可再次点击核对原请求。','Confirmation is pending. Use the action again to check the original request.');
      setRecoveryFeedback({step:step.id,dispatch,feedback});
    }finally{
      if(!closed&&recoveryCall===call){recoveryCall=undefined;setRecovering(undefined);}
    }
  }

  function refreshList(){
    read(async signal=>{
      const current=await host.list(signal);
      if(signal.aborted||closed)return;
      setRows(current);
      const pending=draft().pending;
      const prior=pending&&current.find(row=>row.operation_id===pending.operation_id);
      if(prior){
        try{persist(fresh());}catch{/* The original operation can still be found in the list. */}
        openReport(prior.id);
      }
    });
  }

  function openForm(){setError('');setView('new');}
  function back(){
    recoveryCall?.abort();
    batch(()=>{setView('list');setSelected('');setReport(undefined);setRecoveryFeedback(undefined);});
    refreshList();
  }

  async function send(){
    if(sending()||!p.editable)return;
    let request=draft().pending;
    if(!request){
      const value=draft();
      if(!caseOptions().some(row=>row.id===value.caseId)||!roles.every(role=>value.probes.some(row=>row.role===role))||
        value.probes.some(row=>!probeName.test(row.probe)||!row.expect)){
        setError(p.t('请选择用例，并为两个工位填好探针名称和预期文本。','Choose a case and enter a probe name and expected text for both stations.'));
        return;
      }
      if(value.probes.some(row=>row.serialBaud!==undefined&&(
        !validSerialBaud(Number(row.serialBaud))||/[\r\n]/.test(row.expect)||new TextEncoder().encode(row.expect).length>(row.serialCommand?4061:4094)
      ))){
        setError(p.t('请填写有效波特率和一行预期文本。串口观测限 4094 字节，问答限 4061 字节。','Enter a valid baud rate and one line of expected text. Capture allows 4,094 bytes; exchange allows 4,061 bytes.'));
        return;
      }
      if(value.probes.some(row=>row.serialCommand&&!validSerialCommand(row.serialCommand))){
        setError(p.t('请核对串口指令名和指令内容。','Check the serial command name and text.'));
        return;
      }
      if(value.probes.some(row=>row.question&&(
        !row.question.prompt.trim()||(canAssume(row)&&(!row.question.fallback.trim()||
          !/^\d{1,4}$/.test(row.question.waitMinutes)||Number(row.question.waitMinutes)<1||Number(row.question.waitMinutes)>1440))
      ))){
        setError(p.t('请填写操作员问题。采用超时假设还需要填写等待时间与假设。','Enter the operator question. A fallback also needs a wait time and an assumption.'));
        return;
      }
      const revision=p.run.revision;
      batch(()=>{setSending(true);setError('');});
      let steps:BenchStartRequest['plan']['steps'];
      try{
        steps=await Promise.all(value.probes.map(async(row,i)=>{
          const {role,probe,expect,execution,serialBaud,independent,serialCommand}=row;
          const question=plannedQuestion(row);
          return {id:`observation-${i+1}`,role,probe,expected:expect,after:i&&!independent?[`observation-${i}`]:[],
            ...(execution?{execution}:{}),...(serialBaud!==undefined?{serial_baud:Number(serialBaud)}:{}),
            ...(serialCommand?{serial_exchange:await serialExchange(serialCommand)}:{}),...(question?{question}:{})};
        }));
      }catch{
        if(!closed)batch(()=>{setSending(false);setError(p.t('无法生成指令摘要。','Could not prepare the command fingerprint.'));});
        return;
      }
      if(closed)return;
      if(draft()!==value||p.run.revision!==revision||!p.editable){
        setSending(false);
        setError(p.t('计划或审核依据已变化。请核对后提交。','The plan or review basis changed. Check it and submit again.'));
        return;
      }
      request={operation_id:operationId(),expected_revision:revision,case_id:value.caseId,plan:{steps}};
      try{persist({...value,pending:request});}
      catch{
        batch(()=>{setSending(false);setError(p.t('本机无法保存提交凭证，请检查存储后再试。','Could not save the request identity locally.'));});
        return;
      }
    }
    batch(()=>{setSending(true);setError('');setCanEditDraft(false);});
    const controller=writing=new AbortController();
    try{
      const created=await host.start(request,controller.signal);
      if(closed||controller.signal.aborted)return;
      try{persist(fresh());}catch{/* Keep the request identity so the saved run is recoverable. */}
      openReport(created.id);
    }catch(cause){
      if(closed||controller.signal.aborted)return;
      const definitive=cause instanceof ApiError&&[400,404,409,422].includes(cause.status)&&cause.code!=='INVALID_RESPONSE';
      setCanEditDraft(definitive);
      setError(definitive&&cause instanceof Error?cause.message:p.t(
        '未收到确认。可查找原提交，或重试同一请求。','Confirmation was lost. Find the original submission or retry the same request.'));
    }finally{
      if(!closed)setSending(false);
    }
  }

  const reportInterval=createMemo(()=>{
    const item=report();
    if(view()!=='report'||item?.workflow_state!=='current'||item.verdict==='stopped')return;
    if(item.steps.some(step=>step.state==='pending'||step.state==='dispatched'||step.state==='waiting_for_operator')||
      item.assumptions.length>(item.supplements?.length??0))return 4000;
    if(item.awaiting_late_frame)return 12000;
  });
  onMount(refreshList);
  createEffect(()=>{
    const interval=reportInterval();
    if(!interval)return;
    let timer:number|undefined;
    const poll=()=>{if(!document.hidden&&!reading)refreshReport(true);};
    const schedule=()=>{
      window.clearInterval(timer);
      if(!document.hidden)timer=window.setInterval(poll,interval);
    };
    const visibilityChanged=()=>{schedule();poll();};
    document.addEventListener('visibilitychange',visibilityChanged);
    schedule();
    onCleanup(()=>{
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange',visibilityChanged);
    });
  });
  onCleanup(()=>{closed=true;reading?.abort();writing?.abort();recoveryCall?.abort();});

  return <section class="wf-bench" aria-label={p.t('台架运行','Bench run')}>
    <div class="wf-bench-toolbar">
      <div>
        <Show when={view()!=='list'}><button type="button" onClick={back}>{p.t('返回运行列表','Back to runs')}</button></Show>
        <Show when={view()==='list'}><Show when={p.onTools} fallback={<strong>{p.t('联调运行','Bench runs')}</strong>}>
          <button type="button" onClick={p.onTools}>{p.t('返回本步工具','Back to stage tools')}</button>
        </Show></Show>
      </div>
      <Show when={view()==='list'}><div>
        <button type="button" onClick={refreshList} disabled={loading()}>{p.t('刷新','Refresh')}</button>
        <Show when={p.editable}><button type="button" class="wf-primary" onClick={openForm}>
          {draft().pending?p.t('上次提交','Previous submission'):p.t('创建联调','New run')}</button></Show>
      </div></Show>
      <Show when={view()==='report'}><button type="button" onClick={()=>refreshReport()} disabled={loading()}>{p.t('刷新','Refresh')}</button></Show>
    </div>
    <Show when={error()}><p class="wf-bench-message" role="alert">{error()}</p></Show>
    <Show when={view()==='list'}>
      <Show when={rows().length} fallback={<p class="wf-bench-empty" role="status">{loading()?p.t('读取联调中…','Loading bench runs…'):p.t('暂无联调运行。','No bench runs yet.')}</p>}>
        <ul class="wf-bench-runs"><For each={rows()}>{row=><li><button type="button" onClick={()=>openReport(row.id)}>
          <strong>{row.case_id}{row.retest_of?' · '+p.t('复测','Retest'):''}</strong><span>{formatTime(row.started_at)}</span><span>{p.t('查看','View')}</span>
        </button></li>}</For></ul>
      </Show>
    </Show>
    <Show when={view()==='new'}>
      <form class="wf-bench-form" noValidate onSubmit={event=>{event.preventDefault();void send();}}>
        <fieldset disabled={!!draft().pending||sending()||!p.editable}>
          <legend>{p.t('设置联调','Run setup')}</legend>
          <label>{p.t('已审用例','Approved test case')}
            <select required value={draft().caseId} onChange={event=>update({...draft(),caseId:event.currentTarget.value})}>
              <option value="">{p.t('选择用例','Select a test case')}</option>
              <For each={caseOptions()}>{row=><option value={row.id}>{row.id}{row.title? ` · ${row.title}`:''}</option>}</For>
            </select>
          </label>
          <p>{p.t('步骤默认按顺序执行。预期文本需要逐字匹配。','Steps run in order by default. Expected text is matched exactly.')}</p>
          <Index each={draft().probes}>{(row,index)=><div class="wf-bench-probe">
            <label>{p.t('工位','Station')}<select value={row().role} onChange={event=>changeProbe(index,{role:event.currentTarget.value as BenchRole})}>
              <For each={roles}>{role=><option value={role}>{roleName(role)}</option>}</For>
            </select></label>
            <label>{p.t('探针名称','Probe name')}<input required maxlength={64} value={row().probe}
              onInput={event=>changeProbe(index,{probe:event.currentTarget.value})}/></label>
            <label>{p.t('预期文本','Expected text')}<textarea required maxlength={4096} rows={2} value={row().expect}
              onInput={event=>changeProbe(index,{expect:event.currentTarget.value})}/></label>
            <div class="wf-bench-mode">
              <label>{p.t('观测来源','Observation source')}
                <select value={row().serialCommand?'exchange':row().serialBaud===undefined?'file':'serial'}
                  onChange={event=>{
                    const source=event.currentTarget.value;
                    changeProbe(index,{serialBaud:source==='file'?undefined:(row().serialBaud??'115200'),
                      serialCommand:source==='exchange'?{name:'',line:''}:undefined});
                  }}>
                  <option value="file">{p.t('本机文件','Local file')}</option>
                  <option value="serial">{p.t('本机串口','Local serial port')}</option>
                  <option value="exchange">{p.t('串口问答','Serial exchange')}</option>
                </select>
              </label>
              <Show when={row().serialBaud!==undefined}><label>{p.t('计划波特率','Planned baud rate')}
                <input type="number" required min={50} max={4000000} value={row().serialBaud}
                  onInput={event=>changeProbe(index,{serialBaud:event.currentTarget.value})}/>
              </label></Show>
              <Show when={row().serialCommand}>{command=><>
                <label class="wf-bench-command-field">{p.t('指令名','Command name')}<input required maxLength={64} value={command().name}
                  onInput={event=>changeProbe(index,{serialCommand:{...command(),name:event.currentTarget.value}})}/></label>
                <label class="wf-bench-command-field">{p.t('本机登记的指令内容','Locally registered command text')}<input required maxLength={256} value={command().line}
                  onInput={event=>changeProbe(index,{serialCommand:{...command(),line:event.currentTarget.value}})}/></label>
                <p>{p.t('请与工位登记逐字一致。主控下发指令名和摘要，设备响应须回显本次派发编号。',
                  'Match the station registration exactly. The controller sends the name and fingerprint. The device must echo the dispatch ID.')}</p>
              </>}</Show>
              <label>{p.t('执行方式','Execution mode')}
                <select value={row().execution??'file'}
                  onChange={event=>changeProbe(index,{execution:event.currentTarget.value==='kernel_analysis'?'kernel_analysis':undefined})}>
                  <option value="file">{p.t('直接对比','Direct comparison')}</option>
                  <option value="kernel_analysis">{p.t('内核分析','Kernel analysis')}</option>
                </select>
              </label>
              <Show when={row().execution}><p>{p.t('使用工位本机配置的内核。预期文本仍用于判定。','Uses the kernel configured at the station. Expected text still determines the verdict.')}</p></Show>
            </div>
            <details class="wf-bench-question-settings">
              <summary>{p.t('前置与人工确认','Prerequisites and operator confirmation')}
                <Show when={row().question}><small>{p.t('已设问题','Question configured')}</small></Show>
                <Show when={row().independent}><small>{p.t('独立执行','Independent')}</small></Show>
              </summary>
              <div class="wf-bench-question-controls">
                <Show when={index>0}><label>{p.t('派发时机','Dispatch timing')}
                  <select value={row().independent?'independent':'previous'}
                    onChange={event=>changeProbe(index,{independent:event.currentTarget.value==='independent'})}>
                    <option value="previous">{p.t('上一步符合后','After the previous step matches')}</option>
                    <option value="independent">{p.t('可独立执行','Eligible independently')}</option>
                  </select>
                </label></Show>
                <label class="wf-bench-checkbox"><input type="checkbox" checked={!!row().question}
                  onChange={event=>changeProbe(index,{question:event.currentTarget.checked?{
                    operator:row().role,kind:'resource',prompt:'',waitMinutes:'15',fallback:'',useFallback:false
                  }:undefined})}/>{p.t('派发前询问操作员','Ask an operator before dispatch')}</label>
                <Show when={row().question}>{question=><>
                  <div class="wf-bench-question-pair">
                    <label>{p.t('确认类型','Confirmation type')}
                      <select value={question().kind} onChange={event=>changeQuestion(index,{kind:event.currentTarget.value as BenchQuestionKind})}>
                        <For each={Object.keys(questionKinds) as BenchQuestionKind[]}>{kind=>
                          <option value={kind}>{p.t(...questionKinds[kind])}</option>}</For>
                      </select>
                    </label>
                    <label>{p.t('答复工位','Answering station')}
                      <select value={question().operator} onChange={event=>changeQuestion(index,{operator:event.currentTarget.value as BenchRole})}>
                        <For each={roles}>{role=><option value={role}>{roleName(role)}</option>}</For>
                      </select>
                    </label>
                  </div>
                  <label>{p.t('需要确认的问题','Question to confirm')}
                    <textarea maxlength={512} rows={2} value={question().prompt}
                      onInput={event=>changeQuestion(index,{prompt:event.currentTarget.value})}/>
                  </label>
                  <Show when={offersFallback(row())}>
                    <label class="wf-bench-checkbox"><input type="checkbox" checked={question().useFallback}
                      onChange={event=>changeQuestion(index,{useFallback:event.currentTarget.checked})}/>
                      {p.t('超时后按预设假设分析','Analyze with a preset assumption after timeout')}</label>
                    <Show when={canAssume(row())}>
                      <label>{p.t('等待时间（分钟）','Wait (minutes)')}
                        <input type="number" min={1} max={1440} value={question().waitMinutes}
                          onInput={event=>changeQuestion(index,{waitMinutes:event.currentTarget.value})}/>
                      </label>
                      <label>{p.t('预设分析假设','Preset analysis assumption')}
                        <textarea maxlength={512} rows={2} value={question().fallback}
                          onInput={event=>changeQuestion(index,{fallback:event.currentTarget.value})}/>
                      </label>
                    </Show>
                  </Show>
                  <Show when={question().kind==='analysis'&&question().operator!==row().role&&row().execution==='kernel_analysis'}>
                    <small>{p.t('问题和分析答复会交给执行此步的工位。','The question and analysis response go to the station executing this step.')}</small>
                  </Show>
                </>}</Show>
              </div>
            </details>
            <Show when={draft().probes.length>2}><button type="button" onClick={()=>update({
                ...draft(),probes:draft().probes.filter((_,i)=>i!==index)
              })}>{p.t('移除此步','Remove step')}</button></Show>
          </div>}</Index>
          <button type="button" disabled={draft().probes.length>=32} onClick={()=>update({...draft(),
            probes:[...draft().probes,{role:'lower',probe:'',expect:''}]})}>{p.t('添加观测','Add observation')}</button>
        </fieldset>
        <div class="wf-bench-actions">
          <Show when={draft().pending}><button type="button" disabled={sending()} onClick={back}>{p.t('查找原提交','Find original submission')}</button></Show>
          <Show when={canEditDraft()}><button type="button" onClick={()=>{update({...draft(),pending:undefined});setCanEditDraft(false);setError('');}}>{p.t('继续编辑','Edit plan')}</button></Show>
          <button type="submit" class="wf-primary" disabled={sending()||!p.editable||!caseOptions().length}>
            {sending()?p.t('正在保存…','Saving…'):draft().pending?p.t('重试原请求','Retry same request'):p.t('创建联调','Create run')}</button>
        </div>
      </form>
    </Show>
    <Show when={view()==='report'}>
      <Show when={report()} fallback={<p class="wf-bench-empty" role="status">{loading()?p.t('读取联调中…','Loading bench run…'):p.t('暂无可读报告。','Report unavailable.')}</p>}>{item=>
        <div class="wf-bench-report" ref={reportElement}>
          <div class="wf-bench-report-heading">
            <strong ref={reportHeading} tabindex={-1}>{item().binding.case_id}</strong>
            <span class="wf-bench-badge" data-state={item().workflow_state==='stale'?'unconfirmed':item().verdict}>
              {item().workflow_state==='stale'?p.t('历史依据','Historical basis'):p.t(...verdictText[item().verdict])}</span>
          </div>
          <Show when={item().retest_origin}>{source=>
            <div class="wf-bench-retest-origin">
              <span>{source().kind==='late_reply'?p.t('迟到回帧复测','Late reply retest'):p.t('关联复测','Linked retest')}</span>
              <button type="button" onClick={()=>visitRelatedReport(source().run)}>
                {p.t('查看原联调','View original run')}
              </button>
            </div>
          }</Show>
          <Show when={questions()?.length}><section class="wf-bench-wait">
            <h3>{p.t('等待操作员','Waiting for operator')}</h3>
            <For each={questions()}>{step=><div class="wf-bench-question-summary">
              <p><strong>{roleName(step.question!.operator)}</strong> · {step.question!.prompt}</p>
              <small>{!step.serial_exchange&&step.question?.fallback&&step.question.deadline!=null
                ?Date.now()>=step.question.deadline*1000
                  ?p.t('工位领取前仍可答复','You can reply until the station claims this step')
                  :p.t('等待至','Waiting until')+' '+formatTime(step.question.deadline)
                :p.t('等待实际答复','Waiting for a reply')}</small>
            </div>}</For>
          </section></Show>
          <div class="wf-bench-lanes"><For each={roles.filter(role=>!item().participants||item().participants!.includes(role))}>{role=><article>
            <h3>{roleName(role)}</h3>
            <p>{roleSteps(role).length
              ?roleSteps(role).filter(step=>step.state==='passed').length+' / '+roleSteps(role).length+' '+p.t('观测符合','matched')
              :p.t('负责答复','Answers operator questions')}</p>
            <div class="wf-bench-contact" data-state={item().station_contacts?.[role]?.state}>
              <small>{contactLabel(item(),role)}</small>
              <span class="wf-bench-contact-time"><Show when={item().station_contacts?.[role]?.at}>{at=>
                <time dateTime={new Date(at()*1000).toISOString()} title={formatTime(at())}>
                  {new Date(at()*1000).toLocaleTimeString([], {hour:'2-digit',minute:'2-digit',second:'2-digit'})}
                </time>
              }</Show></span>
            </div>
          </article>}</For></div>
          <Show when={item().assumptions.length}><section class="wf-bench-wait">
            <h3>{p.t('派发时采用的假设','Assumptions used for dispatch')}</h3>
            <For each={item().assumptions}>{assumption=><div class="wf-bench-question-summary">
              <p>{assumption.text}</p>
              <small>{item().steps.find(step=>step.id===assumption.step)?.probe??assumption.step}
                {' · '}{formatTime(assumption.dispatched_at??assumption.at)}</small>
              <Show when={assumption.prompt}><small>{assumption.prompt}</small></Show>
            </div>}</For>
          </section></Show>
          <Show when={item().supplements?.length}><section class="wf-bench-supplements">
            <h3>{p.t('工位补充答复','Station supplements')}</h3>
            <For each={item().supplements?.map(answer=>answer.question_id)}>{id=>
              <WorkflowBenchSupplement host={host} run={item().run} scope={path} t={p.t}
                operator={roleName} label={step=>item().steps.find(row=>row.id===step)?.probe??step}
                canReview={p.editable&&item().workflow_state==='current'} revision={p.run.revision}
                answer={item().supplements!.find(answer=>answer.question_id===id)!}
                retests={item().retests} onVisit={visitRelatedReport} onRefresh={()=>refreshReport(true)}/>
            }</For>
          </section></Show>
          <section class="wf-bench-evidence"><h3>{p.t('观测证据','Observations')}</h3>
            <p>{item().steps.some(step=>step.serial_baud!==undefined)
              ?p.t('文件与串口观测 · 补充证据','File and serial observations · Supplementary evidence')
              :p.t('文件快照 · 补充证据','File snapshots · Supplementary evidence')}</p>
            <Index each={item().steps}>{step=>{
              const evidence=()=>recordedEvidence(step());
              const feedback=()=>recoveryFeedback()?.step===step().id&&recoveryFeedback()?.dispatch===step().dispatch
                ?recoveryFeedback()?.feedback:undefined;
              const canRecover=()=>item().workflow_state==='current'&&p.editable&&step().analysis_recovery_available;
              let recoveryStatus!:HTMLParagraphElement;
              return <details>
              <summary>
                <span>{roleName(step().role)} · {step().probe}</span>
                <Show when={step().serial_baud!==undefined}><span class="wf-bench-kind">{step().serial_exchange?p.t('串口问答','Serial exchange'):p.t('串口观测','Serial observation')}</span></Show>
                <Show when={step().execution==='kernel_analysis'}><span class="wf-bench-kind">{p.t('内核分析','Kernel analysis')}</span></Show>
                <span class="wf-bench-badge"
                  data-size-label={recoveringAnalysis(step())?analysisWaiting():undefined}
                  data-state={needsAnalysisUpgrade(step())?'station-upgrade':
                    item().workflow_state==='current'&&waitingForResource(step())?'resource-wait':step().state}>
                  <span>{statusLabel(step())}</span>
                </span>
              </summary>
              <dl><dt>{p.t('预期文本','Expected text')}</dt><dd><pre>{step().expected}</pre></dd>
                <Show when={step().dispatch}>
                  <dt>{p.t('当前派发编号','Current dispatch ID')}</dt><dd class="wf-bench-digest">{step().dispatch}</dd>
                </Show>
                <Show when={recoveringAnalysis(step())}>
                  <dt>{p.t('分析恢复','Analysis recovery')}</dt>
                  <dd class="wf-bench-recovery-guide">
                    <span aria-hidden={needsAnalysisUpgrade(step())?'true':undefined}>
                      {step().state==='dispatched'
                        ?p.t('分析已派发。原回帧已保留。','Analysis is dispatched. The original reply is saved.')
                        :p.t('原回帧已保留。等待工位领取并继续分析。','The original reply is saved. Waiting for the station to resume analysis.')}
                    </span>
                    <span aria-hidden={needsAnalysisUpgrade(step())?undefined:'true'}>
                      {p.t('请更新此工位的 Cirven，再启动工位代理。原回帧与答复已保留。',
                        'Update Cirven on this station and restart its worker. The original reply and operator answers are saved.')}
                    </span>
                  </dd>
                </Show>
                <Show when={evidence()}>{frame=><>
                  <dt>{p.t('实际文本','Observed text')}</dt><dd><pre>{frame().value}</pre></dd>
                  <dt>SHA-256</dt><dd class="wf-bench-digest">{frame().sha256}</dd>
                </>}</Show>
                <Show when={step().serial_exchange}>{exchange=><>
                  <dt>{p.t('登记指令','Registered command')}</dt><dd><code>{exchange().command}</code></dd>
                </>}</Show>
                <Show when={evidence()?.serial_observation}>{frame=><>
                  <dt>{p.t('波特率与结束符','Baud rate and terminator')}</dt><dd>{frame().baud} · {frame().ending.toUpperCase()}</dd>
                </>}</Show>
                <Show when={step().receipt?.serial_problem}>{problem=><>
                  <dt>{p.t('串口状态','Serial status')}</dt><dd>{p.t(...serialFault[problem()])}</dd>
                </>}</Show>
                <Show when={step().blocked_by?.length}>
                  <dt>{p.t('关联的前置步骤','Blocking prerequisites')}</dt>
                  <dd>{step().blocked_by!.map(id=>item().steps.find(candidate=>candidate.id===id)?.probe??id).join(' · ')}</dd>
                </Show>
                <Show when={item().workflow_state==='current'&&waitingForResource(step())}>
                  <dt>{p.t('设备占用','Equipment occupied')}</dt>
                  <dd>{p.t('工位上次报告设备占用，当前步骤仍待派发。','The station reported equipment in use. This step still awaits dispatch.')}</dd>
                </Show>
                <Show when={reasonFor(step())}>{reason=>
                  <><dt>{p.t('原因','Reason')}</dt><dd>{p.t(reason()[0],reason()[1])}</dd></>
                }</Show>
                <Show when={step().question?.decision}>{answer=><><dt>{answer().kind==='assumption'?p.t('超时后的预设假设','Preset assumption after timeout'):p.t('操作员答复','Operator answer')}</dt><dd>{answer().text}</dd></>}</Show>
              </dl>
              <Show when={step().late_observation}>{late=>
                <details class="wf-bench-late-reply">
                  <summary>{p.t('迟到回帧 · 补充证据','Late reply · supplementary evidence')}</summary>
                  <p>{p.t('回帧在派发超时后收到。原步骤仍待核对。','The reply arrived after the dispatch expired. The step remains unconfirmed.')}</p>
                  <dl>
                    <dt>{p.t('主控收到时间','Received by controller')}</dt><dd><time dateTime={new Date(late().received_at*1000).toISOString()}>{formatTime(late().received_at)}</time></dd>
                    <dt>{p.t('原派发编号','Original dispatch')}</dt><dd class="wf-bench-digest">{late().dispatch}</dd>
                    <dt>{p.t('回帧内容','Reply text')}</dt><dd><pre>{late().frame.value}</pre></dd>
                    <dt>SHA-256</dt><dd class="wf-bench-digest">{late().frame.sha256}</dd>
                    <dt>{p.t('波特率与结束符','Baud rate and terminator')}</dt><dd>{late().frame.serial_observation.baud} · {late().frame.serial_observation.ending.toUpperCase()}</dd>
                  </dl>
                  <Show when={step().late_review||p.editable&&item().workflow_state==='current'}>
                    <details class="wf-bench-question-settings wf-bench-late-review">
                      <summary>{p.t('复核回帧','Review reply')}</summary>
                      <WorkflowBenchReview run={item().run} canReview={p.editable&&item().workflow_state==='current'}
                        source={{step:step().id,dispatch:late().dispatch,frame_sha256:late().frame.sha256}}
                        review={step().late_review}
                        draftKey={JSON.stringify(['cirven-bench-late-review-v1',p.keyScope,item().run,step().id,late().dispatch])}
                        host={host} t={p.t} revision={p.run.revision} retests={item().retests}
                        onVisit={visitRelatedReport} onRefresh={()=>refreshReport(true)}/>
                    </details>
                  </Show>
                </details>
              }</Show>
              <Show when={canRecover()||step().analysis_recoveries?.length}>
                <div class="wf-bench-recovery">
                  <div>
                    <p ref={recoveryStatus} tabindex="-1">{canRecover()
                      ?step().analysis_recovery_frame_dispatch
                        ?p.t('原回帧已核验。沿用回帧和已有答复开启新分析，无需再次发令。',
                          'The original reply is verified. A new analysis uses that reply and existing answers without sending another command.')
                        :p.t('工位配置好内核后，可以用这次设备回帧补做分析。','Once its kernel is configured, the station can analyze this recorded device reply.')
                      :p.t('分析使用原设备回帧','Analysis uses the original device reply')}</p>
                    <span class="wf-bench-recovery-feedback" role="status">{feedback()}</span>
                  </div>
                  <Show when={canRecover()}>
                    <button type="button" aria-disabled={recovering()!=null}
                      onClick={()=>void recoverAnalysis(step(),recoveryStatus)}>{recovering()===step().id
                        ?p.t('正在确认…','Confirming…'):p.t('仅恢复分析','Recover analysis only')}</button>
                  </Show>
                </div>
              </Show>
              <Show when={step().receipt?.analysis}>{analysis=>
                <NativeAnalysis analysis={analysis()} history={step().earlier_attempts} t={p.t}/>
              }</Show>
              <Show when={!!step().earlier_attempts?.length}>
                <details class="wf-bench-history">
                  <summary>{p.t('历史派发','Earlier dispatches')} · {step().earlier_attempts!.length}</summary>
                  <Index each={step().earlier_attempts}>{(attempt,index)=><DispatchAttempt attempt={attempt()}
                    step={step()} number={index+1} t={p.t} formatTime={formatTime}/>}</Index>
                </details>
              </Show>
            </details>;}}</Index>
          </section>
          <WorkflowBenchCredentials report={item()} editable={p.editable} t={p.t}
            host={host} draftKey={path} onRefresh={()=>refreshReport(true)}/>
        </div>
      }</Show>
    </Show>
  </section>;
}
