import {createEffect,createMemo,createSignal,For,onCleanup,Show} from 'solid-js';
import {WorkflowIcon} from './WorkflowIcon';
import WorkflowHardwareReadback,{WorkflowDeviceTransition} from './WorkflowHardwareReadback';
import type {Definition,DeliveryObservation,DeviceTransitionEvidence,HardwareReadback,SimulatorEvidence} from './stage-workflows';
import {ObservationFiles} from './WorkflowManualFiles';
import WorkflowSimulatorEvidence from './WorkflowSimulatorEvidence';

export type RuntimeBinding={
 path:string;sha256:string;locations:string[][];test_receipt_ids:string[];
};
export type ReleaseReplay={
 test_receipt_id:string;receipt_id:string;root:string[];image_id:string;input_file_count:number;
 exit_code:number;control_exit_code:number|null;source_manifest_sha256:string;observed_output_sha256:string|null;
 empty_directories?:string[];
};
type DeliveryCheck=SimulatorEvidence&{
 action_id?:string|null;source:string;receipt_id?:string;hardware_readback?:HardwareReadback;
 transition_evidence?:DeviceTransitionEvidence;reconciles_dispatch_id?:string;reconciles_operation_id?:string;
};
export type DeliveryTestResult={case_id?:string;status?:string;approval_sha256?:string;checks:DeliveryCheck[]};
type EvidenceReceipt={approvals:unknown[];runtime_output_bindings?:RuntimeBinding[];release_replays?:ReleaseReplay[];test_results:DeliveryTestResult[]};

const digest=(value:unknown)=>typeof value==='string'&&/^[a-f0-9]{64}$/.test(value);
const text=(value:unknown):value is string=>typeof value==='string'&&value.length>0;
function paths(value:unknown,min:number,max:number):value is string[]{
 return Array.isArray(value)&&value.length>=min&&value.length<=max&&value.every(text);
}
function testActions(results:DeliveryTestResult[]){
 return results.flatMap(result=>text(result.case_id)&&(result.status===undefined||result.status==='passed')
  ?result.checks.filter(check=>check&&text(check.receipt_id)&&text(check.source))
   .map(check=>({caseId:result.case_id!,approval:result.approval_sha256,check}))
  :[]);
}

function testOriginLabels(approvals:unknown[],definition:Definition,versions:Set<string|undefined>){
 const nodes=new Map(definition.nodes.filter(node=>node.kind==='testing').map(node=>[node.id,node.name]));
 const origins=new Map<string,{node:string;name:string}>();
 for(const entry of approvals){
  if(!entry||typeof entry!=='object')continue;
  const {approval_sha256,kind,node_id}=entry as Record<string,unknown>;
  if(kind==='testing'&&typeof approval_sha256==='string'&&digest(approval_sha256)&&
     versions.has(approval_sha256)&&text(node_id)){
   origins.set(approval_sha256,{node:node_id,name:nodes.get(node_id)||node_id});
  }
 }
 const usedNames=new Map<string,number>();
 for(const {name} of origins.values())usedNames.set(name,(usedNames.get(name)??0)+1);
 return new Map([...origins].map(([approval,{node,name}])=>[
  approval,(usedNames.get(name)??0)>1&&name!==node?name+' · '+node:name,
 ]));
}

export function deliveryEvidenceCount(receipt:EvidenceReceipt){
 return (receipt.runtime_output_bindings?.length??0)+(receipt.release_replays?.length??0)+testActions(receipt.test_results).length;
}

function validReadback(value:HardwareReadback|undefined){
 return !!value&&value.source==='connector_reported'&&text(value.device_id)&&text(value.sampled_at)&&
  text(value.dispatched_at)&&text(value.received_at)&&(value.observed_preview===undefined||typeof value.observed_preview==='string');
}

function transitionDetails(value:DeviceTransitionEvidence|undefined){
 const cmd=value?.command;
 return value&&validReadback(value.before)&&validReadback(value.after)&&cmd&&text(cmd.tool)&&text(cmd.request_id)&&
  text(cmd.dispatched_at)&&(cmd.received_at===undefined||text(cmd.received_at))&&
  (cmd.accepted===true||cmd.accepted===null)?value:undefined;
}

export function validDeliveryEvidence(receipt:EvidenceReceipt){
 const originals=new Set(receipt.test_results.flatMap(test=>test.checks.map(check=>check?.receipt_id)));
 const bindings=receipt.runtime_output_bindings,replays=receipt.release_replays;
 return (bindings===undefined||(Array.isArray(bindings)&&bindings.length<=16384&&bindings.every(row=>
  row&&text(row.path)&&digest(row.sha256)&&Array.isArray(row.locations)&&row.locations.length>0&&
  row.locations.every(path=>paths(path,1,9)&&path.at(-1)===row.path)&&paths(row.test_receipt_ids,1,1024)&&
  row.test_receipt_ids.every(id=>originals.has(id)))))&&
  (replays===undefined||(Array.isArray(replays)&&replays.length<=32&&replays.every(row=>
   row&&paths(row.root,0,8)&&text(row.receipt_id)&&originals.has(row.test_receipt_id)&&
   typeof row.image_id==='string'&&/^sha256:[a-f0-9]{64}$/.test(row.image_id)&&
   Number.isSafeInteger(row.input_file_count)&&row.input_file_count>0&&row.input_file_count<=1024&&
   row.exit_code===0&&(row.control_exit_code===null||Number.isInteger(row.control_exit_code))&&
   digest(row.source_manifest_sha256)&&(row.observed_output_sha256===null||digest(row.observed_output_sha256))&&
   (row.empty_directories===undefined||(row.root.length>0&&paths(row.empty_directories,1,8192)&&
    new Set(row.empty_directories).size===row.empty_directories.length)))));
}

type Translate=(zh:string,en:string)=>string;

type ObservationRead=(id:string,signal:AbortSignal)=>Promise<DeliveryObservation>;
type ObservationAttachment=(id:string,file:string)=>string;

function ManualObservation(p:{id:string;caseId:string;actionId?:string|null;read:ObservationRead;
 attachment:ObservationAttachment;t:Translate}){
 const [value,setValue]=createSignal<DeliveryObservation>(),[failed,setFailed]=createSignal(false);
 let active:AbortController|undefined;
 const t=p.t;
 function load(){
  active?.abort();
  const request=new AbortController();
  active=request;
  setValue(undefined);setFailed(false);
  void p.read(p.id,request.signal).then(result=>{
   if(request.signal.aborted)return;
   if(result?.id!==p.id||result.case_id!==p.caseId||result.action_id!==p.actionId||
      !text(result.environment)||!text(result.observation)||!text(result.at)){
    setFailed(true);return;
   }
   setValue(result);
  },()=>{if(!request.signal.aborted)setFailed(true);});
 }
 createEffect(load);
 onCleanup(()=>active?.abort());
 return <Show when={value()} fallback={<Show when={failed()} fallback={<p role="status">{t('正在读取原实测…','Reading the original observation…')}</p>}>
  <p role="alert">{t('无法读取原实测回执。','Could not read the original observation.')}</p>
  <button type="button" class="wf-link" onClick={load}>{t('重试读取','Retry reading')}</button>
 </Show>}>{result=>
  <dl class="wf-subfields">
   <dt>{t('实测环境','Environment')}</dt><dd>{result().environment}</dd>
   <dt>{t('实测观察','Actual observation')}</dt><dd>{result().observation}</dd>
   <dt>{t('登记时间','Recorded at')}</dt><dd><time dateTime={result().at}>{result().at}</time></dd>
   <Show when={result().attachments?.length}><dt>{t('实测附件','Observation attachments')}</dt>
    <dd><ObservationFiles files={result().attachments} href={file=>p.attachment(p.id,file)} t={t}/></dd>
   </Show>
  </dl>
 }</Show>;
}

function ReplayDirectories(p:{paths:string[];t:Translate}){
 const size=6;
 const [page,setPage]=createSignal(0);
 const start=()=>page()*size;
 const end=()=>Math.min(start()+size,p.paths.length);
 const t=p.t;
 return <>
  <small>{t('复测补入的目录','Directories included in replay')}</small>
  <For each={p.paths.slice(start(),end())}>{path=><code dir="ltr">{path}</code>}</For>
  <Show when={p.paths.length>size}>
   <div class="wf-actions">
    <button type="button" class="wf-link" aria-disabled={page()===0}
     onClick={()=>{if(page()>0)setPage(page()-1);}}>{t('上一组目录','Previous directories')}</button>
    <small aria-live="polite">{start()+1}–{end()} / {p.paths.length}</small>
    <button type="button" class="wf-link" aria-disabled={end()>=p.paths.length}
     onClick={()=>{if(end()<p.paths.length)setPage(page()+1);}}>{t('下一组目录','Next directories')}</button>
   </div>
  </Show>
 </>;
}

export default function WorkflowDeliveryEvidence(p:{receipt:EvidenceReceipt;definition:Definition;limit:number;t:Translate;
 readObservation:ObservationRead;observationAttachment:ObservationAttachment}){
 const tests=()=>new Map(p.receipt.test_results.flatMap(test=>
  test.checks.map(check=>[check.receipt_id,test.case_id] as const)));
 const bindings=()=>p.receipt.runtime_output_bindings??[];
 const replays=()=>(p.receipt.release_replays??[]).slice(0,Math.max(0,p.limit-bindings().length));
 const allActions=createMemo(()=>testActions(p.receipt.test_results));
 const versions=createMemo(()=>new Set(allActions().map(row=>row.approval)));
 const origins=createMemo(()=>testOriginLabels(p.receipt.approvals,p.definition,versions()));
 const actions=()=>allActions().slice(0,Math.max(0,p.limit-bindings().length-replays().length));
 const t=p.t;
 const sourceLabel=(check:DeliveryCheck)=>check.source==='manual_observation'?t('人工实测','Manual observation'):
  check.source==='hmi_simulator'?t('HMI 模拟器','HMI simulator'):
  check.source==='connector_response'?transitionDetails(check.transition_evidence)?t('设备转换','Device transition'):
   validReadback(check.hardware_readback)?t('设备回读','Device readback'):t('连接器响应','Connector response'):
  check.source==='automated_check'?t('自动检查','Automated check'):t('验收回执','Check receipt');
 return <>
  <Show when={bindings().length}>
   <h4 class="wf-delivery-evidence-label">{t('运行生成文件','Files from the test run')}</h4>
   <For each={bindings().slice(0,p.limit)}>{row=><details>
    <summary><WorkflowIcon name="file" size={16}/>
     <span class="wf-delivery-file-path">{row.path}
      <small>{t('对应测试','Source test')} · {Array.from(new Set(row.test_receipt_ids.map(id=>tests().get(id)||id))).join(' · ')}</small>
     </span>
     <WorkflowIcon name="chevron" size={13}/>
    </summary>
    <div class="wf-delivery-file-digest">
     <small>{t('交付位置','Delivery location')}</small>
     <For each={row.locations}>{parts=><code>{parts.join(' › ')}</code>}</For>
     <small>SHA-256</small><code>{row.sha256}</code>
     <small>{t('原测试回执','Original test receipt')}</small>
     <For each={row.test_receipt_ids}>{id=><code>{id}</code>}</For>
    </div>
   </details>}</For>
  </Show>
  <Show when={replays().length}>
   <h4 class="wf-delivery-evidence-label">{t('交付包复测','Packaged runtime checks')}</h4>
   <For each={replays()}>{row=><details>
    <summary><WorkflowIcon name="box" size={16}/>
     <span class="wf-delivery-file-path">{row.root.join(' › ')||t('松散文件','Standalone files')}
      <small>{tests().get(row.test_receipt_id)||row.test_receipt_id} · {row.input_file_count} {t('个输入文件','input files')}
       <Show when={row.empty_directories?.length}>{count=><> · {t('复测目录','Replay directories')} {count()}</>}</Show>
      </small>
     </span>
     <small class="wf-delivery-file-size">{t('通过','Passed')}</small>
     <WorkflowIcon name="chevron" size={13}/>
    </summary>
    <div class="wf-delivery-file-digest">
     <small>{t('正常运行退出码','Normal exit code')}</small><code>{row.exit_code}</code>
     <Show when={row.control_exit_code!==null}>
      <small>{t('对照运行退出码','Control exit code')}</small><code>{row.control_exit_code}</code>
     </Show>
     <Show when={row.empty_directories}>{paths=><ReplayDirectories paths={paths()} t={t}/>}</Show>
     <small>{t('输入文件清单 SHA-256','Input file manifest SHA-256')}</small><code>{row.source_manifest_sha256}</code>
     <Show when={row.observed_output_sha256}>{value=><>
      <small>{t('标准输出 SHA-256','Standard output SHA-256')}</small><code>{value()}</code>
     </>}</Show>
     <small>{t('容器镜像','Container image')}</small><code>{row.image_id}</code>
     <small>{t('原测试回执','Original test receipt')}</small><code>{row.test_receipt_id}</code>
     <small>{t('本次复测回执','Package check receipt')}</small><code>{row.receipt_id}</code>
    </div>
   </details>}</For>
  </Show>
  <Show when={actions().length}>
   <h4 class="wf-delivery-evidence-label">{t('原测试动作','Original test actions')}</h4>
   <For each={actions()}>{({caseId,approval,check})=>{
    const [expanded,setExpanded]=createSignal(false);
    const origin=()=>approval?origins().get(approval):undefined;
    return <details onToggle={event=>setExpanded(event.currentTarget.open)}>
    <summary><WorkflowIcon name="check" size={16}/>
     <span class="wf-delivery-file-path">{[caseId,check.action_id].filter(Boolean).join(' · ')}
      <small>
       <Show when={versions().size>1}>
        <span class="wf-delivery-test-origin">{origin()??t('来源不可核对','Source unavailable')}</span>{' · '}
       </Show>{sourceLabel(check)}
      </small>
     </span>
     <small class="wf-delivery-file-size">{t('通过','Passed')}</small>
     <WorkflowIcon name="chevron" size={13}/>
    </summary>
    <div class="wf-delivery-file-digest">
     <small>{t('原测试回执','Original test receipt')}</small><code>{check.receipt_id}</code>
     <Show when={text(check.reconciles_operation_id)}><small>{t('原下发操作','Original dispatch operation')}</small>
      <code>{check.reconciles_operation_id}</code></Show>
     <Show when={text(check.reconciles_dispatch_id)}><small>{t('原下发回执','Original dispatch receipt')}</small>
      <code>{check.reconciles_dispatch_id}</code></Show>
     <Show when={transitionDetails(check.transition_evidence)}>{value=>
      <WorkflowDeviceTransition value={value()} status="passed" embedded t={t}/>
     }</Show>
     <WorkflowSimulatorEvidence evidence={check} t={t}/>
     <Show when={check.hardware_readback&&validReadback(check.hardware_readback)}><dl class="wf-subfields">
      <WorkflowHardwareReadback value={check.hardware_readback!} t={t}/>
     </dl></Show>
     <Show when={expanded()&&check.source==='manual_observation'&&check.receipt_id}>{id=>
      <ManualObservation id={id()} caseId={caseId} actionId={check.action_id}
       read={p.readObservation} attachment={p.observationAttachment} t={t}/>
     }</Show>
    </div>
   </details>;
   }}</For>
  </Show>
 </>;
}
