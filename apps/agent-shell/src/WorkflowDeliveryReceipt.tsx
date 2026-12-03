import {ApiError} from './api';
import {createEffect,createMemo,createSignal,For,onCleanup,Show} from 'solid-js';
import {stageApi,type DeliveryBundleReference,type DeliveryPlanningSource,type StageRun,type RunStage} from './stage-workflows';
import WorkflowDialog from './WorkflowDialog';
import {WorkflowIcon} from './WorkflowIcon';
import {PlanningApprovalContent} from './WorkflowPlanningSource';
import WorkflowDeliveryEvidence,{deliveryEvidenceCount,validDeliveryEvidence,type DeliveryTestResult,type ReleaseReplay,type RuntimeBinding} from './WorkflowDeliveryEvidence';

type Receipt = {
 schema:string;run_id:string;delivery_approval_sha256:string;
 files:ReceiptFile[];approvals:unknown[];test_results:DeliveryTestResult[];
 required_deliverables?:RequiredDeliverable[];
 planning_sources?:PlanningSource[];
 runtime_output_bindings?:RuntimeBinding[];
 release_replays?:ReleaseReplay[];
};
type ReceiptFile={path:string;bytes:number;sha256:string;members?:ReceiptFile[]};
type RequiredDeliverable={path:string;sha256:string;requirement_ids:string[];locations:string[][]};
type ApprovalVersion={run_id:string;node_id:string;node_name:string;stage_session_id:string;approval_sha256:string};
type PlanningSource={used_by:ApprovalVersion;source:ApprovalVersion&{artifact_sha256:string;input_approvals:string[]}};
type SourceRead={status:'loading'}|{status:'error';message:string}|{status:'ready';approval:DeliveryPlanningSource};
type Verification={status:'match'|'mismatch'|'error';text:string};
type DigestRead={status:'loading'}|{status:'error';message:string}|{status:'ready';sha:string};
type DetailMode='all'|'required'|'sources'|'evidence'|'digest';

const chunkBytes=1024**2;
const filePage=32;
function validReceiptFiles(value:unknown):value is ReceiptFile[]{
 if(!Array.isArray(value))return false;
 const pending=[{items:value,depth:0}];
 let remaining=16384;
 while(pending.length){
  const {items,depth}=pending.pop()!;
  remaining-=items.length;
  if(remaining<0||depth>8)return false;
  for(const file of items){
   if(!file||typeof file.path!=='string'||!file.path||!Number.isSafeInteger(file.bytes)||file.bytes<0||
      typeof file.sha256!=='string'||!/^[a-f0-9]{64}$/.test(file.sha256))return false;
   if(file.members!==undefined){
    if(!Array.isArray(file.members))return false;
    pending.push({items:file.members,depth:depth+1});
   }
  }
 }
 return true;
}
function receiptEntries(files:ReceiptFile[], container=''){
 const rows:{file:ReceiptFile;container:string;search:string}[]=[];
 for(const file of files){
  rows.push({file,container,search:(container+' '+file.path+' '+file.sha256).toLowerCase()});
  if(file.members)rows.push(...receiptEntries(file.members,container?container+' › '+file.path:file.path));
 }
 return rows;
}
function validRequiredDeliverables(entries:RequiredDeliverable[]|undefined){
 return entries===undefined||(Array.isArray(entries)&&entries.length<=16384&&entries.every(entry=>entry&&typeof entry.path==='string'&&
  typeof entry.sha256==='string'&&/^[a-f0-9]{64}$/.test(entry.sha256)&&Array.isArray(entry.requirement_ids)&&
  entry.requirement_ids.length>0&&entry.requirement_ids.every(id=>typeof id==='string')&&Array.isArray(entry.locations)&&
  entry.locations.length>0&&entry.locations.every(parts=>Array.isArray(parts)&&parts.at(-1)===entry.path&&
   parts.every(path=>typeof path==='string'))));
}
const deliveryIdentity=(path:string,digest:string)=>JSON.stringify([path,digest]);
const sha256=(value:unknown)=>typeof value==='string'&&/^[a-f0-9]{64}$/.test(value);
function validPlanningSources(entries:PlanningSource[]|undefined){
 const version=(item:ApprovalVersion|undefined)=>!!item&&sha256(item.approval_sha256)&&
  [item.run_id,item.node_id,item.node_name,item.stage_session_id].every(value=>typeof value==='string'&&!!value);
 return entries===undefined||(Array.isArray(entries)&&entries.every(item=>item&&version(item.used_by)&&version(item.source)&&
  sha256(item.source.artifact_sha256)&&Array.isArray(item.source.input_approvals)&&item.source.input_approvals.every(sha256)));
}
function matchingReference(ref:DeliveryBundleReference,run:string,approval:string){
 return ref?.run_id===run&&ref.approval_sha256===approval&&ref.chunk_bytes===chunkBytes&&
  sha256(ref.receipt_sha256)&&
  Number.isSafeInteger(ref.bytes)&&ref.bytes>0&&Array.isArray(ref.sha256_chunks)&&
  ref.sha256_chunks.length===Math.ceil(ref.bytes/chunkBytes)&&ref.sha256_chunks.every(sha=>typeof sha==='string'&&/^[a-f0-9]{64}$/.test(sha));
}
async function hexSha256(bytes:ArrayBuffer){
 const hash=new Uint8Array(await crypto.subtle.digest('SHA-256',bytes));
 return Array.from(hash,byte=>byte.toString(16).padStart(2,'0')).join('');
}
async function matchesFile(file:File,reference:DeliveryBundleReference,signal:AbortSignal){
 if(file.size!==reference.bytes)return false;
 for(const [index,expected] of reference.sha256_chunks.entries()){
  if(signal.aborted)return false;
  const offset=index*chunkBytes;
  const bytes=await file.slice(offset,offset+chunkBytes).arrayBuffer();
  if(await hexSha256(bytes)!==expected)return false;
 }
 return !signal.aborted;
}

export default function WorkflowDeliveryReceipt(p:{run:StageRun;stage:RunStage;historical?:boolean;t:(zh:string,en:string)=>string;onEvidenceStatus?:(available:boolean)=>void}){
 const [open,setOpen]=createSignal(false),[busy,setBusy]=createSignal(false);
 const [failure,setFailure]=createSignal('');
 const [ready,setReady]=createSignal<Receipt>();
 const [bundling,setBundling]=createSignal(false),[actionError,setActionError]=createSignal('');
 const [checking,setChecking]=createSignal(false),[verification,setVerification]=createSignal<Verification>();
 const [retryFile,setRetryFile]=createSignal<File>();
 const [view,setView]=createSignal<DetailMode|'source'>(),[query,setQuery]=createSignal(''),[visibleLimit,setVisibleLimit]=createSignal(filePage);
 const [digestRead,setDigestRead]=createSignal<DigestRead>(),[digestFeedback,setDigestFeedback]=createSignal('');
 const [sourceTarget,setSourceTarget]=createSignal<PlanningSource>(),[sourceRead,setSourceRead]=createSignal<SourceRead>();
 let receiptArea:HTMLDivElement|undefined,fileTrigger:HTMLButtonElement|undefined,requiredTrigger:HTMLButtonElement|undefined;
 let sourcesTrigger:HTMLButtonElement|undefined,detailHeading:HTMLHeadingElement|undefined;
 let evidenceTrigger:HTMLButtonElement|undefined,digestTrigger:HTMLButtonElement|undefined;
 let fileSearch:HTMLInputElement|undefined;
 let sourceList:HTMLDivElement|undefined,sourceOpener:HTMLButtonElement|undefined,sourceScroll=0,openedVersion='';
 let fileList:HTMLDivElement|undefined, overviewScroll=0;
 let controller:AbortController|undefined,bundleRequest:AbortController|undefined,checkRequest:AbortController|undefined;
 let sourceRequest:AbortController|undefined,digestRequest:AbortController|undefined;
 let receiptProof:Promise<string|undefined>|undefined;
 let picker:HTMLInputElement|undefined,verifyEntry:HTMLButtonElement|undefined;
 const t=p.t;
 const required=createMemo(()=>new Map((ready()?.required_deliverables??[])
  .map(entry=>[deliveryIdentity(entry.path,entry.sha256),entry.requirement_ids])));
 const sources=()=>ready()?.planning_sources??[];
 const evidenceCount=()=>{const receipt=ready();return receipt?deliveryEvidenceCount(receipt):0;};
 const rows=createMemo(()=>{
  if(view()!=='all'&&view()!=='required')return [];
  return receiptEntries(ready()?.files??[]).map(entry=>({...entry,
   requirements:required().get(deliveryIdentity(entry.file.path,entry.file.sha256))??[]}))
   .filter(entry=>view()!=='required'||entry.requirements.length>0);
 });
 const filtered=createMemo(()=>{
  const term=query().trim().toLowerCase();
  return term?rows().filter(entry=>entry.search.includes(term)||
   view()==='required'&&entry.requirements.some(id=>id.toLowerCase().includes(term))):rows();
 });
 const sizeFormat=createMemo(()=>new Intl.NumberFormat(t('zh-CN','en')));
 const currentVersion=()=>JSON.stringify([p.run.project_id,p.run.id,p.stage.node_id,p.stage.stage_session_id,
  p.stage.approval_sha256,p.stage.status]);
 const sourceApproval=()=>{const result=sourceRead();return result?.status==='ready'?result.approval:undefined;};
 const sourceError=()=>{const result=sourceRead();return result?.status==='error'?result.message:undefined;};
 const digestValue=()=>{const result=digestRead();return result?.status==='ready'?result.sha:undefined;};
 const digestError=()=>{const result=digestRead();return result?.status==='error'?result.message:undefined;};
 createEffect(()=>{if(open()&&currentVersion()!==openedVersion)close();});
 onCleanup(()=>{controller?.abort();bundleRequest?.abort();checkRequest?.abort();sourceRequest?.abort();digestRequest?.abort();});

 function reportEvidenceLoss(error:unknown){
  if(error instanceof ApiError&&(error.status===409||error.status===404))p.onEvidenceStatus?.(false);
 }
 async function load(download=false){
  const sha=p.stage.approval_sha256,run=p.run,stage=p.stage;
  if(!sha||busy()||bundleRequest||checkRequest||stage.status!=='approved')return;
  const request=new AbortController();
  controller=request;
  const stillOpen=()=>!request.signal.aborted&&open()&&p.run.project_id===run.project_id&&
   p.run.id===run.id&&p.stage.stage_session_id===stage.stage_session_id&&p.stage.approval_sha256===sha;
  setBusy(true);
  if(download){setActionError('');setVerification(undefined);}
  else setFailure('');
  try{
   const bytes=await stageApi.deliveryReceipt(run,stage,sha,request.signal);
   if(!stillOpen())return;
   const receipt:Receipt=JSON.parse(new TextDecoder().decode(bytes));
   if(receipt.schema!=='cirven.workflow.delivery-receipt.v1'||receipt.run_id!==run.id||
      receipt.delivery_approval_sha256!==sha||!validReceiptFiles(receipt.files)||
      !Array.isArray(receipt.approvals)||!Array.isArray(receipt.test_results)||!validRequiredDeliverables(receipt.required_deliverables)||
      !validPlanningSources(receipt.planning_sources)||receipt.test_results.some(result=>!Array.isArray(result?.checks))||
      !validDeliveryEvidence(receipt))
    throw Error(t('返回的凭证与这一版交付不一致。','The receipt belongs to a different delivery.'));
   receiptProof=hexSha256(bytes).catch(()=>undefined);
   setReady(receipt);
   p.onEvidenceStatus?.(true);
   if(download)saveDownload(new Blob([bytes],{type:'application/json'}),sha,'json');
  }catch(error){
   if(stillOpen()){
    reportEvidenceLoss(error);
    const message=error instanceof Error?error.message:t('暂时无法核对这版交付。','Could not verify this delivery.');
    if(download)setActionError(message);
    else setFailure(message);
   }
  }finally{
   if(controller===request){controller=undefined;setBusy(false);}
  }
 }
 function close(){
  controller?.abort();
  bundleRequest?.abort();
  checkRequest?.abort();
  controller=undefined;
  bundleRequest=undefined;
  checkRequest=undefined;
  setOpen(false);setReady(undefined);setFailure('');setBusy(false);setBundling(false);setActionError('');
  setChecking(false);setRetryFile(undefined);setVerification(undefined);
  resetSource();resetDigest();receiptProof=undefined;
  setView(undefined);setQuery('');setVisibleLimit(filePage);
 }
 function resetSource(){
  sourceRequest?.abort();
  sourceRequest=undefined;
  setSourceTarget(undefined);setSourceRead(undefined);
 }
 function openSource(proof:PlanningSource,trigger:HTMLButtonElement){
  sourceOpener=trigger;
  sourceScroll=sourceList?.scrollTop??0;
  setSourceTarget(proof);
  setView('source');
  void loadSource();
 }
 async function loadSource(){
  const proof=sourceTarget(),run=p.run,stage=p.stage,version=openedVersion,sha=stage.approval_sha256;
  if(!proof||!sha||sourceRequest||view()!=='source'||version!==currentVersion()||
     ready()?.delivery_approval_sha256!==sha)return;
  const request=sourceRequest=new AbortController();
  const active=()=>!request.signal.aborted&&open()&&view()==='source'&&sourceTarget()===proof&&version===currentVersion();
  setSourceRead({status:'loading'});
  queueMicrotask(()=>{if(active())detailHeading?.focus({preventScroll:true});});
  try{
   const snapshot=await stageApi.deliveryPlanningSource(run,stage,sha,proof.used_by.approval_sha256,
    proof.source.approval_sha256,request.signal);
   if(!active())return;
   const origin=proof.source;
   if(snapshot.run_id!==origin.run_id||snapshot.node_id!==origin.node_id||snapshot.stage_session_id!==origin.stage_session_id||
      snapshot.approval_sha256!==origin.approval_sha256||snapshot.used_by_approval_sha256!==proof.used_by.approval_sha256)
    throw Error(t('返回的审批与凭证中的复用来源不一致。','The approval does not match this receipt’s source.'));
   setSourceRead({status:'ready',approval:snapshot});
  }catch(error){
   if(active())setSourceRead({status:'error',message:error instanceof Error?error.message:
    t('暂时无法读取原审批。','Could not read the original approval.')});
  }finally{
   if(sourceRequest===request)sourceRequest=undefined;
  }
 }
 function backToSources(){
  const trigger=sourceOpener,scroll=sourceScroll;
  resetSource();
  setView('sources');
  queueMicrotask(()=>{
   if(!open()||view()!=='sources')return;
   if(sourceList)sourceList.scrollTop=scroll;
   (trigger?.isConnected?trigger:detailHeading)?.focus({preventScroll:true});
  });
 }
 function openDetail(mode:DetailMode){
  const body=receiptArea?.closest('.wf-dialog-body');
  overviewScroll=body?.scrollTop??0;
  setView(mode);
  queueMicrotask(()=>{
   if(!open()||view()!==mode)return;
   if(mode==='digest'&&body)body.scrollTop=0;
   (mode==='all'||mode==='required'?fileSearch:detailHeading)?.focus({preventScroll:true});
  });
 }
 function backToReceipt(){
  const previous=view();
  if(previous==='digest')resetDigest();
  setView(undefined);setQuery('');setVisibleLimit(filePage);
  queueMicrotask(()=>{
   if(!open()||view())return;
   const body=receiptArea?.closest('.wf-dialog-body');
   if(body)body.scrollTop=overviewScroll;
   (previous==='sources'?sourcesTrigger:previous==='evidence'?evidenceTrigger:previous==='digest'?digestTrigger:previous==='required'?requiredTrigger:fileTrigger)?.focus({preventScroll:true});
  });
 }
 function resetDigest(){
  digestRequest?.abort();
  digestRequest=undefined;
  setDigestRead(undefined);setDigestFeedback('');
 }
 async function readDigest(){
  const run=p.run,stage=p.stage,approval=stage.approval_sha256,version=openedVersion;
  if(!approval||ready()?.delivery_approval_sha256!==approval||view()!=='digest'||digestRequest)return;
  const request=digestRequest=new AbortController();
  const active=()=>!request.signal.aborted&&open()&&view()==='digest'&&version===currentVersion();
  setDigestFeedback('');setDigestRead({status:'loading'});
  try{
   const proof=await receiptProof;
   if(!active())return;
   if(!proof)throw Error(t('此窗口无法核对凭证摘要。','This window could not verify the receipt digest.'));
   const reference=await stageApi.deliveryBundleReference(run,stage,approval,request.signal);
   if(!active())return;
   if(!matchingReference(reference,run.id,approval)||reference.receipt_sha256!==proof)
    throw Error(t('核验依据与此审核版本不一致。','The reference belongs to a different approval.'));
   const hash=reference.archive_sha256;
   if(!hash||!sha256(hash))
    throw Error(t('未取得此版 ZIP 的整包摘要。','The SHA-256 for this ZIP is unavailable.'));
   setDigestRead({status:'ready',sha:hash});
  }catch(error){
   if(active()){
    reportEvidenceLoss(error);
    setDigestRead({status:'error',message:error instanceof Error?error.message:
     t('暂时无法读取 ZIP 摘要。','Could not read the ZIP digest.')});
   }
  }finally{
   if(digestRequest===request)digestRequest=undefined;
  }
 }
 async function copyDigest(){
  const current=digestRead();
  if(current?.status!=='ready')return;
  let copied=false;
  try{
   await navigator.clipboard.writeText(current.sha);
   copied=true;
  }catch{/* Keep the read-only digest available for manual copying. */}
  if(view()==='digest'&&digestRead()===current)setDigestFeedback(copied?t('已复制摘要','Digest copied'):
   t('请选中摘要后手动复制。','Select the digest and copy it manually.'));
 }
 function moreFiles(){
  const start=visibleLimit();
  setVisibleLimit(start+filePage);
  queueMicrotask(()=>(view()==='sources'?sourceList:fileList)?.querySelectorAll<HTMLElement>('summary')[start]?.focus());
 }
 function saveDownload(payload:Blob,approval:string,extension:'json'|'zip'){
  const url=URL.createObjectURL(payload);
  try{
   const link=document.createElement('a');
   link.href=url;
   link.download=deliveryName(approval,extension);
   link.click();
  }finally{setTimeout(()=>URL.revokeObjectURL(url),1000);}
 }
 async function confirmDelivery(run:StageRun,stage:RunStage,approval:string,receipt:string,signal:AbortSignal){
  const current=await stageApi.deliveryConfirmation(run,stage,approval,receipt,signal);
  if(current?.run_id!==run.id||current.approval_sha256!==approval||current.receipt_sha256!==receipt)
   throw Error(t('核验依据与此审核版本不一致。','The confirmation belongs to a different approval.'));
 }
 async function saveBundle(){
  const run=p.run,stage=p.stage,approval=stage.approval_sha256;
  if(!approval||ready()?.delivery_approval_sha256!==approval||busy()||bundleRequest||checkRequest)return;
  const request=new AbortController();
  bundleRequest=request;
  setBundling(true);setActionError('');setVerification(undefined);setRetryFile(undefined);
  try{
   const response=await stageApi.deliveryBundle(run,stage,approval,request.signal);
   const proof=response.headers.get('x-cirven-delivery-receipt');
   if(response.headers.get('content-type')!=='application/zip'||response.headers.get('x-cirven-delivery-approval')!==approval||
      typeof proof!=='string'||!sha256(proof)){
    await response.body?.cancel();
    throw Error(t('返回的交付包与此审核版本不一致。','The bundle belongs to a different approval.'));
   }
   const blob=await response.blob();
   if(request.signal.aborted||p.stage.approval_sha256!==approval)return;
   await confirmDelivery(run,stage,approval,proof,request.signal);
   if(!request.signal.aborted&&p.stage.approval_sha256===approval){
    p.onEvidenceStatus?.(true);
    saveDownload(blob,approval,'zip');
   }
  }catch(error){
   if(!request.signal.aborted&&p.stage.approval_sha256===approval){
    reportEvidenceLoss(error);
    setActionError(error instanceof Error?error.message:t('暂时无法下载交付包。','Could not download the delivery bundle.'));
   }
  }finally{
   if(bundleRequest===request){bundleRequest=undefined;setBundling(false);}
  }
 }
 async function checkBundle(file:File){
  const run=p.run,stage=p.stage,approval=stage.approval_sha256;
  if(!approval||ready()?.delivery_approval_sha256!==approval||busy()||bundleRequest||checkRequest)return;
  const request=new AbortController();
  checkRequest=request;
  setChecking(true);setActionError('');setVerification(undefined);setRetryFile(undefined);
  try{
   const ref=await stageApi.deliveryBundleReference(run,stage,approval,request.signal);
   if(request.signal.aborted||p.stage.approval_sha256!==approval)return;
   if(!matchingReference(ref,run.id,approval))
    throw Error(t('核验依据与此审核版本不一致。','The reference belongs to a different approval.'));
   let match=await matchesFile(file,ref,request.signal);
   if(request.signal.aborted||p.stage.approval_sha256!==approval)return;
   if(!match&&file.size===ref.bytes){
    const legacy=await stageApi.deliveryBundleReference(run,stage,approval,request.signal,'legacy-windows');
    if(request.signal.aborted||p.stage.approval_sha256!==approval)return;
    if(!matchingReference(legacy,run.id,approval)||legacy.receipt_sha256!==ref.receipt_sha256)
     throw Error(t('核验依据与此审核版本不一致。','The reference belongs to a different approval.'));
    match=await matchesFile(file,legacy,request.signal);
    if(request.signal.aborted||p.stage.approval_sha256!==approval)return;
   }
   if(match)await confirmDelivery(run,stage,approval,ref.receipt_sha256,request.signal);
   if(request.signal.aborted||p.stage.approval_sha256!==approval)return;
   if(match)p.onEvidenceStatus?.(true);
   setVerification(match?{status:'match',text:t('核验通过。所选 ZIP 与本版交付完全一致。','Verified. This ZIP matches the approved bundle byte for byte.')}
    :{status:'mismatch',text:t('所选 ZIP 与本版交付不一致。请核对版本。','This ZIP differs from the approved bundle. Check its version.')});
  }catch(error){
   if(!request.signal.aborted&&p.stage.approval_sha256===approval){
    reportEvidenceLoss(error);
    setRetryFile(file);
    setVerification({status:'error',text:error instanceof Error?error.message:t('暂时无法核验交付包。','Could not verify this delivery bundle.')});
   }
  }finally{
   if(checkRequest===request){checkRequest=undefined;setChecking(false);}
  }
 }
 const deliveryName=(approval:string,extension:'json'|'zip')=>'cirven-delivery-'+approval.slice(0,12)+'.'+extension;
 const receiptTitle=()=>p.historical?t('历史交付凭证','Historical delivery receipt'):t('交付凭证','Delivery receipt');
 return <>
  <button type="button" class="wf-receipt-entry" data-historical={p.historical||undefined} aria-haspopup="dialog" onClick={event=>{
   event.currentTarget.focus({preventScroll:true});
   openedVersion=currentVersion();
   setOpen(true);void load();
  }}><WorkflowIcon name={p.historical?'history':'check'} size={16}/>{receiptTitle()}</button>
  <WorkflowDialog open={open()} title={receiptTitle()} size="compact" locale={t('zh-CN','en')} onClose={close}>
   <div class="wf-delivery-receipt" ref={receiptArea} data-view={view()}>
    <Show when={view()} fallback={<>
    <div>
     <p>{t('交付包含这一版获批文件和对应凭证。','The bundle contains the files and receipt for this approval.')}</p>
     <Show when={ready()} fallback={<p class="wf-receipt-feedback" role={failure()?'alert':'status'}>
      {failure()||t('正在核对已审核的文件和测试依据…','Verifying the approved files and test records…')}
     </p>}>{receipt=><>
      <dl>
       <div><dt>{t('已核对的成果物','Verified files')}</dt><dd>{receipt().files.length}</dd></div>
       <div><dt>{t('关联的审核版本','Linked approvals')}</dt><dd>{receipt().approvals.length}</dd></div>
       <div><dt>{t('通过的测试用例','Passed test cases')}</dt><dd>{receipt().test_results.length}</dd></div>
      </dl>
      <div class="wf-delivery-verify">
       <Show when={receipt().files.length}><button ref={fileTrigger} type="button" class="wf-link" onClick={()=>openDetail('all')}>
        <WorkflowIcon name="list" size={15}/>{t('查看交付文件','View delivery files')}
       </button></Show>
       <Show when={required().size}><button ref={requiredTrigger} type="button" class="wf-link" onClick={()=>openDetail('required')}>
        <WorkflowIcon name="check" size={15}/>{t('核对交付要求','Review delivery requirements')} · {required().size}
       </button></Show>
       <Show when={sources().length}><button ref={sourcesTrigger} type="button" class="wf-link" onClick={()=>openDetail('sources')}>
        <WorkflowIcon name="history" size={15}/>{t('查看复用来源','View reused sources')} · {sources().length}
       </button></Show>
       <Show when={evidenceCount()}><button ref={evidenceTrigger} type="button" class="wf-link" onClick={()=>openDetail('evidence')}>
        <WorkflowIcon name="check" size={15}/>{t('查看交付测试依据','View delivery test evidence')}
       </button></Show>
       <input type="file" accept=".zip,application/zip" ref={picker} hidden aria-label={t('选择交付 ZIP','Choose a delivery ZIP')}
        onChange={event=>{
         const file=event.currentTarget.files?.[0];event.currentTarget.value='';
         if(file)void checkBundle(file);
        }}/>
       <button ref={verifyEntry} type="button" class="wf-link" aria-disabled={busy()||checking()||bundling()} onClick={()=>{
        if(!busy()&&!checking()&&!bundling())picker?.click();
       }}><WorkflowIcon name="check" size={15}/>{t('核验本机 ZIP','Verify a local ZIP')}</button>
       <button ref={digestTrigger} type="button" class="wf-link" aria-disabled={busy()||checking()||bundling()} onClick={()=>{
        if(!busy()&&!checking()&&!bundling()){openDetail('digest');void readDigest();}
       }}><WorkflowIcon name="file" size={15}/>{t('查看 ZIP 摘要','View ZIP digest')}</button>
       <Show when={retryFile()}>{file=><button type="button" class="wf-link" aria-disabled={busy()||checking()||bundling()} onClick={()=>{
        verifyEntry?.focus({preventScroll:true});void checkBundle(file());
       }}>
        {t('重试核验','Retry verification')}</button>}</Show>
      </div>
     </>}</Show>
    </div>
    <div>
    <p class="wf-delivery-bundle-status" data-verification={verification()?.status}
     role={actionError()||verification()&&verification()?.status!=='match'?'alert':'status'}>
     {actionError()||verification()?.text||(busy()&&ready()?t('正在重新核对凭证…','Checking the receipt again…'):
      checking()?t('正在核验所选 ZIP…','Verifying the selected ZIP…'):
      bundling()?t('正在校验并打包本版成果…','Verifying and packing this delivery…'):'')}
    </p>
    <div class="wf-delivery-receipt-actions">
     <button type="button" classList={{'wf-primary':!ready()}} aria-disabled={busy()||bundling()||checking()} onClick={()=>void load(!!ready())}>
      <WorkflowIcon name={ready()?'download':'check'} size={16}/>
      {ready()?t('下载凭证','Download receipt'):busy()?t('正在核对','Verifying'):t('重新核对','Verify again')}
     </button>
     <Show when={ready()}>
      <button type="button" class="wf-primary" aria-disabled={busy()||bundling()||checking()} onClick={()=>void saveBundle()}>
       <WorkflowIcon name="download" size={16}/>{p.historical?t('下载历史交付包','Download historical bundle'):t('下载交付包','Download bundle')}
      </button>
     </Show>
    </div>
    </div>
    </>}>
     <div class="wf-delivery-file-header">
      <button type="button" class="wf-link" onClick={()=>view()==='source'?backToSources():backToReceipt()}>
       <WorkflowIcon name="back" size={15}/>{view()==='source'?t('返回复用来源','Back to reused sources'):t('返回凭证','Back to receipt')}
      </button>
      <h3 ref={detailHeading} tabindex="-1">{view()==='source'?t('原审批','Original approval'):view()==='sources'?t('复用来源','Reused sources'):
       view()==='evidence'?t('交付测试依据','Delivery test evidence'):view()==='digest'?t('ZIP 整包摘要','ZIP SHA-256'):view()==='required'?t('交付要求','Delivery requirements'):t('交付文件','Delivery files')}</h3>
     </div>
     <Show when={view()==='digest'}>
      <div class="wf-delivery-source-content wf-delivery-archive-digest">
        <Show when={digestRead()?.status==='loading'}><p role="status">{t('正在核对本版 ZIP 摘要…','Verifying the digest for this ZIP…')}</p></Show>
        <Show when={digestError()}>{message=><>
         <p role="alert">{message()}</p>
         <button type="button" class="wf-link" onClick={()=>{
          detailHeading?.focus({preventScroll:true});void readDigest();
         }}>{t('重试读取','Retry reading')}</button>
        </>}</Show>
        <Show when={digestValue()}>{digest=><>
         <p class="wf-delivery-digest-name">{deliveryName(ready()!.delivery_approval_sha256,'zip')}</p>
         <div class="wf-delivery-digest-value"><small>SHA-256</small>
          <code tabindex="0" onFocus={event=>{
           const selection=window.getSelection();
           if(!selection)return;
           const range=document.createRange();
           range.selectNodeContents(event.currentTarget);
           selection.removeAllRanges();selection.addRange(range);
          }}>{digest()}</code>
         </div>
         <button type="button" class="wf-link" onClick={()=>void copyDigest()}>{t('复制摘要','Copy digest')}</button>
         <p class="wf-delivery-digest-copy" role="status">{digestFeedback()}</p>
         <p>{t('此摘要对应本页下载的 ZIP。可与独立凭证一起通过可信途径交给收件人。',
          'This digest matches the ZIP downloaded from this receipt. Share it and the separate receipt through a trusted channel.')}</p>
        </>}</Show>
      </div>
     </Show>
     <Show when={view()!=='digest'}>
     <Show when={view()==='evidence'} fallback={<>
     <Show when={view()==='sources'||view()==='source'} fallback={<>
     <input ref={fileSearch} type="search" aria-label={view()==='required'?t('按路径或需求编号查找','Find by path or requirement ID'):t('按路径或摘要查找','Find by path or digest')}
      placeholder={view()==='required'?t('按路径或需求编号查找','Find by path or requirement ID'):t('按路径或摘要查找','Find by path or digest')}
      value={query()} onInput={event=>{
       setQuery(event.currentTarget.value);setVisibleLimit(filePage);
       if(fileList)fileList.scrollTop=0;
      }}/>
     <div ref={fileList} class="wf-delivery-file-list">
      <For each={filtered().slice(0,visibleLimit())} fallback={<p role="status">{t('没有匹配的文件。','No matching files.')}</p>}>
       {entry=><details>
        <summary><WorkflowIcon name={entry.file.members?'box':'file'} size={16}/>
         <span class="wf-delivery-file-path">{entry.file.path}
          <Show when={entry.container}><small>{t('包内','Inside')} {entry.container}</small></Show>
          <Show when={view()==='required'&&entry.requirements.length}><small>{entry.requirements.join(' · ')}</small></Show>
         </span>
         <small class="wf-delivery-file-size">{sizeFormat().format(entry.file.bytes)} B</small>
         <WorkflowIcon name="chevron" size={13}/>
        </summary>
        <div class="wf-delivery-file-digest"><small>SHA-256</small><code>{entry.file.sha256}</code></div>
       </details>}
      </For>
      <Show when={visibleLimit()<filtered().length}>
       <button type="button" class="wf-link wf-delivery-file-more" onClick={moreFiles}>{t('显示更多','Show more')}</button>
      </Show>
     </div>
     </>}>
      <div ref={sourceList} class="wf-delivery-file-list" hidden={view()!=='sources'}>
       <For each={sources().slice(0,visibleLimit())}>{proof=><details>
        <summary><WorkflowIcon name="history" size={16}/><span class="wf-delivery-file-path">{proof.used_by.node_name}
         <small>{t('原审批','Source approval')} · {proof.source.approval_sha256.slice(0,12)}</small></span><WorkflowIcon name="chevron" size={13}/></summary>
        <div class="wf-delivery-file-digest">
         <small>{t('来源阶段','Source stage')} · {proof.source.node_name}</small>
         <small>{t('来源运行','Source run')}</small><code>{proof.source.run_id}</code>
         <small>{t('原审批摘要','Source approval SHA-256')}</small><code>{proof.source.approval_sha256}</code>
         <Show when={proof.used_by.run_id!==p.run.id}>
          <small>{t('复用方运行','Consuming run')}</small><code>{proof.used_by.run_id}</code>
         </Show>
         <small>{t('复用方审批摘要','Consuming approval SHA-256')}</small><code>{proof.used_by.approval_sha256}</code>
        </div>
        <button type="button" class="wf-link wf-delivery-source-link" onClick={event=>openSource(proof,event.currentTarget)}>
         <WorkflowIcon name="file" size={15}/>{t('打开原审批','Open original approval')}
        </button>
       </details>}</For>
       <Show when={visibleLimit()<sources().length}>
        <button type="button" class="wf-link wf-delivery-file-more" onClick={moreFiles}>{t('显示更多','Show more')}</button>
       </Show>
      </div>
      <Show when={view()==='source'}>
       <div class="wf-delivery-source-content wf-planning-source">
        <Show when={sourceApproval()} fallback={<Show when={sourceError()} fallback={
         <p role="status">{t('正在读取原审批…','Reading the original approval…')}</p>
        }>{message=><div class="wf-planning-retry">
         <p class="wf-error" role="alert">{message()}</p>
         <button type="button" class="wf-link" onClick={()=>void loadSource()}>{t('重试读取','Retry reading')}</button>
        </div>}</Show>}>{approval=><PlanningApprovalContent source={approval()} t={t}/>}</Show>
       </div>
      </Show>
     </Show>
     </>}>
      <div ref={fileList} class="wf-delivery-file-list wf-delivery-evidence">
       <Show when={ready()}>{receipt=><WorkflowDeliveryEvidence receipt={receipt()} definition={p.run.definition} limit={visibleLimit()} t={t}
        readObservation={(id,signal)=>stageApi.deliveryObservation(p.run,p.stage,receipt().delivery_approval_sha256,id,signal)}
        observationAttachment={(id,file)=>stageApi.deliveryObservationAttachment(p.run,p.stage,receipt().delivery_approval_sha256,id,file)}/>}</Show>
       <Show when={visibleLimit()<evidenceCount()}>
        <button type="button" class="wf-link wf-delivery-file-more" onClick={moreFiles}>{t('显示更多','Show more')}</button>
       </Show>
      </div>
     </Show>
     </Show>
    </Show>
   </div>
  </WorkflowDialog>
 </>;
}
