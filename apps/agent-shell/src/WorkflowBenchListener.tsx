import {createSignal,onCleanup,onMount,Show} from 'solid-js';
import {ApiError,operationId} from './api';
import {WorkflowIcon} from './WorkflowIcon';
import {type benchClient,type BenchListenerView} from './workflow-bench';

type Translate=(zh:string,en:string)=>string;
const labels:Record<BenchListenerView['state'],[string,string]>={
  idle:['未开启','Idle'],starting:['正在开启','Starting'],listening:['监听中','Listening'],
  closing:['正在关闭','Closing'],closed:['已关闭','Closed'],failed:['待核对','Check required'],
};
const reasons:Record<string,[string,string]>={
  workflow_changed:['原联调或审核依据已变化。','The original run or review changed.'],
  scope_unavailable:['暂无法核验原联调，监听已结束。','The run could not be verified and the listener ended.'],
  start_failed:['本机监听未启动。','The local listener did not start.'],
  listener_failed:['本机监听异常退出。','The local listener ended unexpectedly.'],
};

function saved(key:string){
  try{
    const value=JSON.parse(sessionStorage.getItem(key)??'null');
    if(typeof value?.address==='string'&&typeof value?.port==='string')return value as {address:string;port:string};
  }catch{/* Default to local-only. */}
  return {address:'127.0.0.1',port:'8776'};
}

export default function WorkflowBenchListener(p:{host:ReturnType<typeof benchClient>;run:string;editable:boolean;t:Translate}){
  const t=p.t;
  const key='cirven-bench-listener-v1:'+p.run;
  const [draft,setDraft]=createSignal(saved(key));
  const [view,setView]=createSignal<BenchListenerView>();
  const [busy,setBusy]=createSignal(false);
  const [uncertain,setUncertain]=createSignal(false);
  const [error,setError]=createSignal('');
  let request:AbortController|undefined;
  let live=true;
  let settings!:HTMLDetailsElement;
  let summary!:HTMLElement;
  const status=()=>view()?.state;
  const active=()=>['starting','listening','closing'].includes(status()??'');

  function save(change:Partial<ReturnType<typeof saved>>){
    const value={...draft(),...change};
    setDraft(value);
    try{sessionStorage.setItem(key,JSON.stringify(value));}catch{/* Keep the input in this view. */}
  }

  function read(){
    void transact(signal=>p.host.listener(p.run,signal),false);
  }

  async function transact(task:(signal:AbortSignal)=>Promise<BenchListenerView|void>,action=true){
    if(request){
      if(!action||busy())return;
      request.abort();
    }
    const current=request=new AbortController();
    if(action){setBusy(true);setError('');}
    try{
      const value=await task(current.signal);
      if(live&&!current.signal.aborted&&value){
        setView(value);
        if(uncertain()){setError('');setUncertain(false);}
      }
    }catch(cause){
      if(!live||current.signal.aborted)return;
      if(action&&cause instanceof ApiError&&[400,422].includes(cause.status)&&cause.code!=='INVALID_RESPONSE'){
        setError(t('请核对监听地址、端口或本机证书记录。','Check the bind address, port and local trust files.'));
      }else if(action&&cause instanceof ApiError&&cause.status===409&&cause.code!=='INVALID_RESPONSE'){
        setError(t('无法开启或关闭监听，请核对地址、端口占用和原联调。','Check the address, whether the port is occupied, and the original run.'));
      }else{
        setUncertain(true);
        setError(t('请读取本机状态，核对原监听操作。','Read the local status to check the original listener action.'));
      }
    }finally{
      if(request===current){request=undefined;if(live)setBusy(false);}
    }
  }

  function start(){
    const current=view();
    if(!current||!p.editable||active()||uncertain())return;
    void transact(async signal=>{
      const result=await p.host.startListener(p.run,{
        owner:current.owner,operation_id:operationId(),expected_operation_id:current.operation_id,
        address:draft().address.trim(),port:Number(draft().port),
      },signal);
      if(live&&!signal.aborted){settings.open=false;summary.focus({preventScroll:true});}
      return result;
    });
  }

  function stop(){
    const current=view();
    if(!current?.operation_id||!active()||uncertain())return;
    summary.focus({preventScroll:true});
    void transact(signal=>p.host.stopListener(p.run,{owner:current.owner,operation_id:current.operation_id!},signal));
  }

  function download(){
    const id=view()?.operation_id;
    if(!id||status()!=='listening'||uncertain())return;
    void transact(async signal=>{
      const result=await p.host.listenerTrust(p.run,id,signal);
      if(!live||signal.aborted||view()?.operation_id!==id)return;
      if(result.operation_id!==id||!result.certificate.startsWith('-----BEGIN CERTIFICATE-----'))
        throw new Error('Unrecognized trust response');
      const url=URL.createObjectURL(new Blob([result.certificate],{type:'application/x-pem-file'}));
      try{
        const link=document.createElement('a');
        link.href=url;link.download='cirven-bench-trust.pem';link.click();
      }finally{window.setTimeout(()=>URL.revokeObjectURL(url),1000);}
    });
  }

  onMount(()=>{
    read();
    const timer=window.setInterval(()=>{if(!document.hidden&&active()&&!uncertain())read();},2200);
    onCleanup(()=>window.clearInterval(timer));
  });
  onCleanup(()=>{live=false;request?.abort();});
  const disabled=()=>!view()||!p.editable||active()||busy()||uncertain();
  const reason=()=>reasons[view()?.reason??''];

  return <section class="wf-bench-listener" aria-label={t('主控监听','Controller listener')}>
    <div class="wf-bench-listener-heading">
      <div><WorkflowIcon name="server" size={16}/><strong>{t('主控监听','Controller listener')}</strong>
        <span role="status" data-state={status()}>{uncertain()?t('待核对','Check required'):
          status()?t(...labels[status()!]):t('正在读取','Reading')}</span>
      </div>
      <Show when={active()}><button type="button" disabled={busy()||uncertain()||status()==='closing'} onClick={stop}>
        {t('关闭监听','Close listener')}</button></Show>
    </div>
    <Show when={status()==='listening'&&view()?.origin}>{origin=>
      <div class="wf-bench-listener-trust">
        <code>{origin()}</code><button type="button" disabled={busy()||uncertain()} onClick={download}>
          <WorkflowIcon name="download" size={14}/>{t('下载信任证书','Download trust certificate')}
        </button>
      </div>
    }</Show>
    <Show when={error()}><p class="wf-bench-listener-error" role="alert">{error()}</p></Show>
    <Show when={reason()}>{value=><p class="wf-bench-listener-error">{t(value()[0],value()[1])}</p>}</Show>
    <Show when={uncertain()}><button type="button" disabled={busy()} onClick={read}>{t('核对监听状态','Check listener status')}</button></Show>
    <details ref={settings} class="wf-bench-listener-setup">
      <summary ref={summary}><WorkflowIcon name="chevron" size={14}/>{t('监听地址与端口','Bind address and port')}</summary>
      <form onSubmit={event=>{event.preventDefault();start();}}>
        <div class="wf-bench-listener-fields">
          <label>{t('监听地址','Bind address')}
            <input required type="text" autocomplete="off" maxlength={45} placeholder="127.0.0.1"
              value={draft().address} onInput={event=>save({address:event.currentTarget.value})} disabled={disabled()}/>
          </label>
          <label>{t('端口','Port')}
            <input required type="number" min={0} max={65535} step={1}
              value={draft().port} onInput={event=>save({port:event.currentTarget.value})} disabled={disabled()}/>
          </label>
        </div>
        <p>{t('同机用 127.0.0.1。双机请填本机实验室网卡 IP。','Use 127.0.0.1 here, or this computer’s lab interface IP for another station.')}</p>
        <button type="submit" class="wf-primary" disabled={disabled()}>{t('开启监听','Start listener')}</button>
      </form>
    </details>
  </section>;
}
