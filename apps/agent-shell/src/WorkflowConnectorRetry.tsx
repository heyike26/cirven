import {createEffect,createSignal,For,onCleanup,Show} from 'solid-js';
import {stageEventText} from './StageArtifact';
import type {ConnectorRetryEvidence,ConnectorRetryRecord} from './stage-workflows';
import {WorkflowIcon} from './WorkflowIcon';

type Tr=(zh:string,en:string)=>string;
export default function WorkflowConnectorRetry(p:{
 evidence:ConnectorRetryEvidence[];
 read:(id:string,signal:AbortSignal)=>Promise<ConnectorRetryRecord>;
 cancel:()=>void;confirm:()=>void;t:Tr;
}){
 const [selection,setSelection]=createSignal<ConnectorRetryEvidence>();
 const [record,setRecord]=createSignal<ConnectorRetryRecord>();
 const [reading,setReading]=createSignal(false),[failed,setFailed]=createSignal(false);
 let request:AbortController|undefined;
 let opener:HTMLButtonElement|undefined,back:HTMLButtonElement|undefined,overview:HTMLDivElement|undefined;
 let overviewScroll=0;
 const first=()=>p.evidence.find(item=>item.tool);
 function current(item:ConnectorRetryEvidence){
  return p.evidence.some(entry=>entry.id===item.id&&entry.tool===item.tool&&entry.server===item.server&&
   entry.previous===item.previous&&entry.recorded_at===item.recorded_at&&entry.case_id===item.case_id);
 }
 function stopReading(){
  request?.abort();
  setReading(false);
 }
 onCleanup(()=>request?.abort());
 createEffect(()=>{
  const item=selection();
  if(item&&!current(item)){stopReading();setRecord(undefined);setFailed(true);}
 });

 async function read(item:ConnectorRetryEvidence){
  stopReading();setRecord(undefined);setFailed(false);
  if(!item.tool||!current(item)){setFailed(true);return;}
  const controller=request=new AbortController();
  setReading(true);
  try{
   const view=await p.read(item.id,controller.signal);
   if(controller.signal.aborted||!current(item))return;
   const original=view.evidence;
   if(!original||original.id!==item.id||original.server!==item.server||original.tool!==item.tool||
      original.recorded_at!==item.recorded_at||original.case_id!==item.case_id||
      original.status!=='unconfirmed'||view.previous!==item.previous){
    setFailed(true);
    return;
   }
   setRecord(view);
  }catch{
   if(!controller.signal.aborted)setFailed(true);
  }finally{
   if(!controller.signal.aborted)setReading(false);
  }
 }
 function inspect(item:ConnectorRetryEvidence,trigger:HTMLButtonElement){
  if(!item.tool||!current(item))return;
  opener=trigger;overviewScroll=overview?.scrollTop??0;
  setSelection(item);void read(item);
  queueMicrotask(()=>back?.focus({preventScroll:true}));
 }
 function returnToReview(){
  stopReading();setSelection(undefined);setRecord(undefined);setFailed(false);
  if(overview)overview.scrollTop=overviewScroll;
  if(opener?.isConnected)opener.focus({preventScroll:true});
  else overview?.closest('.wf-connector-retry')?.querySelector<HTMLButtonElement>('button[autofocus]')?.focus({preventScroll:true});
 }
 const callName=(item:ConnectorRetryEvidence)=>item.tool?item.server+' · '+item.tool:item.server;
 return <div class="wf-connector-retry">
  <section class="wf-connector-retry-view" hidden={!!selection()}>
   <div class="wf-connector-retry-scroll" ref={overview}>
    <p>{p.t('以下调用可能已在设备或服务上执行。请核对外部状态后再决定是否重试。',
     'These calls may already have run. Check the device or service before retrying.')}</p>
    <ul class="wf-connector-retry-list" aria-label={p.t('结果未确认的调用','Calls with unconfirmed outcomes')}>
     <For each={p.evidence}>{item=><li>
      <Show when={item.tool} fallback={<strong>{callName(item)}</strong>}>
       <button class="wf-link wf-connector-record-link" type="button"
        onClick={event=>inspect(item,event.currentTarget)}>
        <strong>{callName(item)}</strong><WorkflowIcon name="arrow" size={15}/>
       </button>
      </Show>
      <Show when={item.previous}><span>{item.tool?p.t('历史阶段会话','Previous stage session'):
       p.t('原阶段会话不可查看','Original stage session unavailable')}</span></Show>
      <Show when={item.case_id}><span>{item.case_id}</span></Show>
      <Show when={item.recorded_at}>{at=><time dateTime={at()}>{new Date(at()).toLocaleString()}</time>}</Show>
     </li>}</For>
    </ul>
   </div>
   <footer class="wf-actions wf-connector-retry-actions">
    <button autofocus type="button" onClick={event=>{
     const item=first();
     if(item)inspect(item,event.currentTarget);
     else p.cancel();
    }}>{first()?p.t('先去核对','Check first'):p.t('取消','Cancel')}</button>
    <button type="button" class="wf-primary" onClick={p.confirm}>{p.t('已核对，继续执行','Checked, start execution')}</button>
   </footer>
  </section>
  <Show when={selection()} keyed>{item=><section class="wf-connector-retry-view" aria-label={p.t('原调用记录','Original call record')}>
   <div class="wf-connector-retry-scroll" aria-busy={reading()}>
    <button ref={back} type="button" class="wf-link wf-connector-retry-back" onClick={returnToReview}>
     <WorkflowIcon name="back" size={15}/>{p.t('返回重试确认','Back to retry confirmation')}
    </button>
    <h3>{callName(item)}</h3>
    <Show when={reading()}><p role="status">{p.t('正在读取原调用记录…','Reading the original call record…')}</p></Show>
    <Show when={failed()}><p role="alert">{p.t('原调用记录暂时无法查看。','The original call record is unavailable.')}</p>
     <Show when={current(item)}><button type="button" class="wf-link" onClick={()=>void read(item)}>
      {p.t('重新读取','Try again')}
     </button></Show>
    </Show>
    <Show when={record()}>{result=><dl class="wf-connector-origin">
     <dt>{p.t('调用状态','Call status')}</dt><dd>{stageEventText(result().evidence.status,p.t)}</dd>
     <Show when={result().evidence.recorded_at}>{time=><>
      <dt>{p.t('调用时间','Call time')}</dt><dd><time dateTime={time()}>{new Date(time()).toLocaleString()}</time></dd>
     </>}</Show>
     <dt>{p.t('原执行状态','Original execution status')}</dt><dd>{stageEventText(result().execution_status,p.t)}</dd>
     <Show when={result().kernel}>{kernel=><>
      <dt>{p.t('原执行内核','Original engine')}</dt><dd>{kernel()==='opencode'?'OpenCode':'Claude Code'}</dd>
     </>}</Show>
     <Show when={result().evidence.case_id}>{id=><>
      <dt>{p.t('用例','Test case')}</dt><dd>{id()}</dd>
     </>}</Show>
    </dl>}</Show>
   </div>
  </section>}</Show>
 </div>;
}
