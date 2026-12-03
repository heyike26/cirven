import WorkflowBenchListener from './WorkflowBenchListener';
import {createSignal,For,onCleanup,Show} from 'solid-js';
import {ApiError,operationId} from './api';
import {type benchClient,type BenchReport,type BenchRole,type CredentialAction,type CredentialReceipt,type CredentialRequest} from './workflow-bench';

type Translate=(zh:string,en:string)=>string;
const roles=['upper','lower'] as const;
const versionPattern=/^[0-9a-f]{32}$/;
const operationPattern=/^[A-Za-z0-9_-]{1,100}$/;

function readPending(key:string):CredentialRequest|undefined{
  try{
    const value=JSON.parse(localStorage.getItem(key)??'null') as CredentialRequest|null;
    if(value&&(value.role==='upper'||value.role==='lower')&&operationPattern.test(value.operation_id)&&
      (value.action==='issue'&&value.expected_version===null||
       value.action==='revoke'&&typeof value.expected_version==='string'&&versionPattern.test(value.expected_version)))return value;
  }catch{/* The report still shows committed credentials. */}
}

export default function WorkflowBenchCredentials(p:{
  report:BenchReport;editable:boolean;t:Translate;host:ReturnType<typeof benchClient>;draftKey:string;onRefresh:()=>void;
}){
  const t=p.t;
  const key=p.draftKey+':credentials:'+p.report.run;
  const [pending,setPending]=createSignal(readPending(key));
  const [confirm,setConfirm]=createSignal<{role:BenchRole;version:string}>();
  const [retry,setRetry]=createSignal(false);
  const [status,setStatus]=createSignal<{kind:'notice'|'error';text:string}>();
  const [busy,setBusy]=createSignal(false);
  let live=true;
  let request:AbortController|undefined;
  let disclosure!:HTMLDetailsElement;
  const canChange=()=>p.editable&&p.report.workflow_state==='current';
  const name=(role:BenchRole)=>role==='upper'?t('上位机 A','Host A'):t('下位机 B','Device B');
  const version=(role:BenchRole)=>p.report.credential_versions?.[role];
  const issue=(role:BenchRole)=>p.report.credential_issues?.[role];
  const note=(text:string)=>setStatus({kind:'notice',text});
  const error=(text:string)=>setStatus({kind:'error',text});

  function persist(value?:CredentialRequest){
    if(value)localStorage.setItem(key,JSON.stringify(value));
    else localStorage.removeItem(key);
    setPending(value);
  }

  function commit(receipt:CredentialReceipt,expected:CredentialRequest){
    if(receipt.operation_id!==expected.operation_id||receipt.role!==expected.role||
       receipt.action!==expected.action||receipt.expected_version!==expected.expected_version)
      throw Error('Unexpected credential operation');
    try{persist();}
    catch{
      note(t('主控已记录操作。本机仍可核对原回执。','The operation was recorded. You can check its original receipt here.'));
      p.onRefresh();
      return;
    }
    note(receipt.action==='issue'?t('凭据已签发，可下载后交给对应工位。','Credential issued. Download it for the selected station.'):
      t('凭据已撤销。该凭据无法继续回传。','Credential revoked. That credential can no longer submit results.'));
    p.onRefresh();
  }

  async function transact(action:(signal:AbortSignal)=>Promise<void>){
    if(busy())return;
    const current=request=new AbortController();
    setBusy(true);setRetry(false);setStatus(undefined);
    try{await action(current.signal);}
    catch(cause){
      if(!live||current.signal.aborted)return;
      if(cause instanceof ApiError&&cause.status===409){
        error(t('工位凭据或联调已变化，请先核对原操作。','The credential or run changed. Check the original operation.'));
      }else{
        error(t('暂未取得确认，请核对原操作。','Confirmation is unavailable. Check the original operation.'));
      }
    }finally{if(live&&request===current){request=undefined;setBusy(false);}}
  }

  function run(value:CredentialRequest){
    return transact(async signal=>{
      const receipt=await p.host.changeCredential(p.report.run,value,signal);
      if(live&&!signal.aborted)commit(receipt,value);
    });
  }

  function start(role:BenchRole,action:CredentialAction,expected_version:string|null){
    if(!canChange()||pending()||busy())return;
    const value={role,action,expected_version,operation_id:operationId()};
    try{persist(value);}
    catch{error(t('本机未保存操作标识，请检查存储。','Could not save the operation identity on this device.'));return;}
    setConfirm(undefined);
    void run(value);
  }

  function check(){
    const value=pending();
    if(!value)return;
    void transact(async signal=>{
      try{
        const receipt=await p.host.readCredential(p.report.run,value.operation_id,signal);
        if(live&&!signal.aborted)commit(receipt,value);
      }catch(cause){
        if(live&&!signal.aborted&&cause instanceof ApiError&&cause.status===404){
          setRetry(true);
          note(t('主控尚无此操作回执。','The controller has no receipt for this operation yet.'));
          return;
        }
        throw cause;
      }
    });
  }

  function download(role:BenchRole,operation:string){
    if(!canChange())return;
    const runId=p.report.run;
    void transact(async signal=>{
      try{
        const credential=await p.host.downloadCredential(runId,operation,signal);
        if(!live||signal.aborted||p.report.run!==runId||issue(role)!==operation)return;
        if(credential.run!==runId||credential.role!==role||!/^[A-Za-z0-9_-]{43}$/.test(credential.token))
          throw Error('Invalid credential identity');
        const url=URL.createObjectURL(new Blob([JSON.stringify(credential,null,2)],{type:'application/json'}));
        try{
          const link=document.createElement('a');
          link.href=url;
          link.download=`cirven-station-${role}.json`;
          link.click();
        }finally{setTimeout(()=>URL.revokeObjectURL(url),1000);}
      }catch{
        if(live&&!signal.aborted){
          error(t('暂未取得当前工位凭据，请刷新后核对。','Could not obtain this station credential. Refresh its status.'));
          p.onRefresh();
        }
      }
    });
  }

  function clearPending(){
    try{
      persist();
      setRetry(false);setStatus(undefined);p.onRefresh();
      disclosure.querySelector<HTMLElement>('summary')?.focus({preventScroll:true});
    }catch{error(t('本机未保存界面状态。','This device could not save the view state.'));}
  }

  onCleanup(()=>{live=false;request?.abort();});
  return <details class="wf-bench-connect wf-bench-credentials" ref={disclosure}>
    <summary>{t('工位接入','Connect a station')}</summary>
    <WorkflowBenchListener host={p.host} run={p.report.run} editable={canChange()} t={t}/>
    <p>{t('保存对应工位的凭据，交由该工位在 Cirven 导入。','Save the credential for the selected station and import it there in Cirven.')}</p>
    <div class="wf-bench-credential-feedback">
      <Show when={status()}>{message=><p data-kind={message().kind} role={message().kind==='error'?'alert':'status'}>{message().text}</p>}</Show>
    </div>
    <Show when={pending()}>{value=><section class="wf-bench-credential-check">
      <p>{t('原工位操作待核对','Original station operation awaiting confirmation')} · {name(value().role)}</p>
      <div>
        <button type="button" disabled={busy()} onClick={check}>{t('核对原操作','Check original operation')}</button>
        <Show when={retry()}>
          <Show when={canChange()}><button type="button" class="wf-primary" disabled={busy()} onClick={()=>void run(value())}>{t('重试原操作','Retry original operation')}</button></Show>
          <button type="button" disabled={busy()} onClick={clearPending}>{t('放下原操作','Leave original operation')}</button>
        </Show>
      </div>
    </section>}</Show>
    <div class="wf-bench-credential-roles">
      <For each={roles.filter(role=>!p.report.participants||p.report.participants.includes(role))}>{role=><section aria-label={name(role)}>
        <div class="wf-bench-credential-row">
          <div><strong>{name(role)}</strong><small>{p.report.paired_roles.includes(role)?t('凭据可用','Credential available'):t('待配对','Awaiting pairing')}</small></div>
          <Show when={canChange()}>
            <div class="wf-bench-credential-actions">
              <Show when={issue(role)}>{operation=><button type="button" disabled={busy()}
                onClick={()=>download(role,operation())}>{t('下载凭据','Download credential')}</button>}</Show>
              <Show when={version(role)} fallback={<button type="button" disabled={busy()||!!pending()||p.report.paired_roles.includes(role)}
                onClick={()=>start(role,'issue',null)}>{t('签发凭据','Issue credential')}</button>}>{active=>
                <button type="button" disabled={busy()||!!pending()} onClick={()=>setConfirm({role,version:active()})}>{t('撤销凭据','Revoke credential')}</button>
              }</Show>
            </div>
          </Show>
        </div>
        <Show when={canChange()&&confirm()?.role===role&&confirm()}>{change=><div class="wf-bench-credential-confirm">
          <p>{t('撤销后，该工位将断开。正在执行的派发将进入待核对。','Revoking disconnects this station. Active dispatches will require review.')}</p>
          <button type="button" disabled={busy()} onClick={()=>setConfirm(undefined)}>{t('取消','Cancel')}</button>
          <button type="button" disabled={busy()||!!pending()} onClick={()=>start(role,'revoke',change().version)}>{t('确认撤销','Confirm revocation')}</button>
        </div>}</Show>
      </section>}</For>
    </div>
    <dl><dt>{t('联调 ID','Run ID')}</dt><dd class="wf-bench-digest">{p.report.run}</dd></dl>
  </details>;
}
