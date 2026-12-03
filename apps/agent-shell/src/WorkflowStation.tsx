import {createSignal,For,onCleanup,onMount,Show} from 'solid-js';
import {api,ApiError,operationId} from './api';
import WorkflowDialog from './WorkflowDialog';
import WorkflowStationWorker from './WorkflowStationWorker';
import {WorkflowIcon} from './WorkflowIcon';
import './workflow-station.css';

type Translate=(zh:string,en:string)=>string;
type Question={step:string;question_id:string;prompt:string;deadline:number|null;supplement?:true};
type Station={id:string;origin:string;run:string;role:'upper'|'lower';questions:Question[]};
type Answer={step:string;question_id:string;operation_id:string;text:string;supplement?:true};
type Journal={drafts:Record<string,string>;pending?:Answer};
type Receipt='unknown'|'pending'|'closed';

const base='/api/workflow-station';
const sessionKey='cirven-station-connection-v1';
const sha=/^[a-f0-9]{64}$/;
const identifier=/^[A-Za-z0-9_-]{1,64}$/;
const connectionId=/^[a-f0-9]{32}$/;
const fresh=():Journal=>({drafts:{}});
function savedConnection(){
  try{
    const id=sessionStorage.getItem(sessionKey);
    if(id&&connectionId.test(id))return id;
  }catch{/* Reimport remains available. */}
}
const path=(id:string)=>base+'/'+encodeURIComponent(id);
const journalKey=(station:Station)=>'cirven-station-answer-v1:'+JSON.stringify([station.origin,station.run,station.role]);

function load(station:Station):Journal{
  try{
    const stored=JSON.parse(localStorage.getItem(journalKey(station))??'{}') as Partial<Journal>;
    const drafts=Object.fromEntries(Object.entries(stored.drafts??{}).filter(([id,text])=>
      sha.test(id)&&typeof text==='string'&&text.length<=512));
    const value=stored.pending;
    const pending=value&&typeof value.text==='string'&&value.text.length>0&&value.text.length<=512&&
      sha.test(value.question_id)&&identifier.test(value.operation_id)&&identifier.test(value.step)&&
      (value.supplement===undefined||value.supplement===true)?value:undefined;
    return {drafts,pending};
  }catch{return fresh();}
}

function OperatorPanel(p:{t:Translate}){
  const t=p.t;
  const previousConnection=savedConnection();
  const [restoring,setRestoring]=createSignal(!!previousConnection);
  const [origin,setOrigin]=createSignal('');
  const [credential,setCredential]=createSignal<File>();
  const [certificate,setCertificate]=createSignal<File>();
  const [station,setStation]=createSignal<Station>();
  const [picked,setPicked]=createSignal('');
  const [journal,setJournal]=createSignal<Journal>(fresh());
  const [receipt,setReceipt]=createSignal<Receipt>('unknown');
  const [busy,setBusy]=createSignal(false);
  const [refreshing,setRefreshing]=createSignal(false);
  const [refreshMessage,setRefreshMessage]=createSignal('');
  const [error,setError]=createSignal('');
  const [status,setStatus]=createSignal('');
  const question=()=>station()?.questions.find(q=>q.question_id===picked());
  let alive=true;
  let active:AbortController|undefined;
  let reading:AbortController|undefined;
  let content!:HTMLDivElement;

  function remember(id?:string){
    try{
      if(id)sessionStorage.setItem(sessionKey,id);
      else sessionStorage.removeItem(sessionKey);
    }catch{/* The live connection remains usable. */}
  }

  function apply(value:Station){
    if(station()?.id!==value.id){
      setJournal(load(value));
      setReceipt('unknown');
      setPicked(value.questions[0]?.question_id??'');
      remember(value.id);
    }else if(!value.questions.some(q=>q.question_id===picked())){
      setPicked(value.questions[0]?.question_id??'');
    }
    setStation(value);
  }

  function persist(owner:Station,value:Journal){
    localStorage.setItem(journalKey(owner),JSON.stringify(value));
    if(alive&&station()?.id===owner.id)setJournal(value);
  }

  function input(id:string,text:string){
    const value={...journal(),drafts:{...journal().drafts,[id]:text}};
    setJournal(value);
    try{persist(station()!,value);}
    catch{setError(t('本机未保存答复草稿。','Draft could not be saved on this device.'));}
  }

  function describe(cause:unknown){
    if(cause instanceof ApiError){
      if(cause.status===403)return t('工位凭据已失效或与联调不符。','The station credential is invalid for this run.');
      if(cause.status===409)return t('原联调或问题已变更。请核对当前状态。','The original run or question changed. Check its status.');
      if(cause.status===422)return t('请核对主控地址、证书、工位凭据及版本。','Check the controller address, certificate, station credential and version.');
    }
    return t('暂未取得主控确认，请检查连接后重查。','Confirmation is unavailable. Check the connection and retry the lookup.');
  }

  function read(id:string,quiet=false){
    if(busy())return;
    if(!quiet&&!restoring()){
      setRefreshMessage('');
      setRefreshing(true);
    }
    if(reading)return;
    const controller=reading=new AbortController();
    void api.request<Station>(path(id),'GET',undefined,controller.signal).then(value=>{
      if(alive&&!controller.signal.aborted&&(!station()||station()?.id===id)){
        apply(value);
        if(refreshing())setRefreshMessage(t('工位问题已刷新。','Station questions refreshed.'));
      }
    }).catch(cause=>{
      if(!alive||controller.signal.aborted)return;
      if(cause instanceof ApiError&&cause.status===404){
        setStation(undefined);
        remember();
        setError(t('本机工位连接已结束。可重新导入对应凭据。','The local connection ended. Reimport the matching credential.'));
      }else if(cause instanceof ApiError&&[403,409].includes(cause.status)){
        const current=station();
        if(current?.id===id)setStation({...current,questions:[]});
        setError(describe(cause));
      }else if(!quiet||refreshing())setError(describe(cause));
    }).finally(()=>{
      if(reading===controller)reading=undefined;
      if(alive){setRestoring(false);setRefreshing(false);}
    });
  }

  async function transact(task:(signal:AbortSignal)=>Promise<void>){
    if(busy())return;
    const controller=active=new AbortController();
    reading?.abort();
    setBusy(true);setError('');setStatus('');
    try{await task(controller.signal);}
    catch(cause){if(alive&&!controller.signal.aborted)setError(describe(cause));}
    finally{if(active===controller&&alive){active=undefined;setBusy(false);}}
  }

  async function connect(){
    const key=credential(),ca=certificate();
    if(!key||!ca||key.size>2048||ca.size>16384){
      setError(t('请选择原工位凭据和 PEM CA 文件。','Choose the issued station credential and the PEM CA file.'));
      return;
    }
    await transact(async signal=>{
      let parsed:unknown;
      try{parsed=JSON.parse(await key.text());}
      catch{if(alive)setError(t('工位凭据文件格式无效。','Invalid station credential file.'));return;}
      const value=await api.request<Station>(base,'POST',{origin:origin().trim(),credential:parsed,ca:await ca.text()},signal);
      if(!alive||signal.aborted)return;
      setCredential(undefined);setCertificate(undefined);setOrigin('');
      apply(value);
      content.scrollTop=0;
      content.querySelector<HTMLElement>('.wf-station-role strong')?.focus({preventScroll:true});
    });
  }

  function resolve(owner:Station,answer:Answer){
    const drafts={...journal().drafts};
    delete drafts[answer.question_id];
    try{persist(owner,{drafts});}
    catch{
      setError(t('主控已记录答复。本机暂未清除原提交，可再次核对。','The controller recorded the answer. You can check it again if the local entry remains.'));
      return;
    }
    setStation(current=>current?.id===owner.id?{...current,questions:current.questions.filter(q=>q.question_id!==answer.question_id)}:current);
    if(picked()===answer.question_id)setPicked(station()?.questions[0]?.question_id??'');
    setStatus(answer.supplement?t('主控已收到补充，等待复核。','Supplement recorded for controller review.')
      :t('主控已记录答复。','The controller recorded your answer.'));
    setReceipt('unknown');
  }

  async function send(){
    const owner=station();
    if(!owner||busy())return;
    let answer=journal().pending;
    if(answer&&receipt()!=='pending')return;
    if(!answer){
      const current=question();
      const text=current&&journal().drafts[current.question_id];
      if(!current||!text?.trim())return;
      answer={step:current.step,question_id:current.question_id,operation_id:operationId(),text,
        ...(current.supplement?{supplement:true}:{})};
      try{persist(owner,{...journal(),pending:answer});}
      catch{setError(t('本机未保存原提交标识。请检查本机存储。','Could not save the request identity on this device. Check storage.'));return;}
    }
    const request=answer;
    setReceipt('unknown');
    await transact(async signal=>{
      await api.request(path(owner.id)+'/answer','POST',request,signal);
      if(alive&&station()?.id===owner.id)resolve(owner,request);
    });
  }

  async function verify(){
    const owner=station(),answer=journal().pending;
    if(!owner||!answer)return;
    await transact(async signal=>{
      const {text:_,...key}=answer;
      const result=await api.request<{status:'recorded'|'pending'|'closed'}>(path(owner.id)+'/answer-status','POST',key,signal);
      if(!alive||station()?.id!==owner.id)return;
      if(result.status==='recorded')resolve(owner,answer);
      else setReceipt(result.status);
    });
  }

  async function disconnect(){
    const owner=station();
    if(!owner||busy())return;
    await transact(async signal=>{
      try{await api.request(path(owner.id),'DELETE',undefined,signal);}
      catch(cause){
        if(cause instanceof ApiError&&cause.status===409){
          if(alive)setError(t('请先暂停本机代理并核对状态。','Pause the local worker and check its status first.'));
          return;
        }
        throw cause;
      }
      if(!alive)return;
      setStation(undefined);remember();setJournal(fresh());
    });
    if(alive&&!station()){
      content.scrollTop=0;
      content.querySelector<HTMLInputElement>('input[type=url]')?.focus({preventScroll:true});
    }
  }

  onMount(()=>{
    if(previousConnection)read(previousConnection);
    const timer=setInterval(()=>{
      const current=station();
      if(current&&!document.hidden)read(current.id,true);
    },5500);
    onCleanup(()=>clearInterval(timer));
  });
  onCleanup(()=>{alive=false;active?.abort();reading?.abort();});

  return <section class="wf-station">
    <div class="wf-station-content" ref={content}>
    <Show when={station()} fallback={<Show when={!restoring()} fallback={<p role="status">{t('正在读取已接入工位…','Reading the connected station…')}</p>}><form onSubmit={event=>{event.preventDefault();void connect();}}>
      <p>{t('使用主控签发的工位凭据和 CA 证书接入联调。','Join the bench with the issued station credential and CA certificate.')}</p>
      <label>{t('主控 HTTPS 地址','Controller HTTPS address')}
        <input type="url" required maxlength={128} spellcheck={false} placeholder="https://192.168.1.10:8776"
          value={origin()} onInput={event=>setOrigin(event.currentTarget.value)} disabled={busy()}/>
      </label>
      <label>{t('工位凭据','Station credential')}
        <input type="file" accept=".json,application/json" required disabled={busy()}
          onChange={event=>setCredential(event.currentTarget.files?.[0])}/>
      </label>
      <label>{t('主控 CA 证书','Controller CA certificate')}
        <input type="file" accept=".pem,.crt,.cer" required disabled={busy()}
          onChange={event=>setCertificate(event.currentTarget.files?.[0])}/>
      </label>
      <div class="wf-station-actions">
        <button type="submit" class="wf-primary" disabled={busy()}>{busy()?t('连接中…','Connecting…'):t('连接工位','Connect station')}</button>
      </div>
    </form></Show>}>{owner=>
      <>
        <header class="wf-station-identity">
          <div class="wf-station-role">
            <WorkflowIcon name="server" size={17}/>
            <div><strong tabIndex={-1}>{owner().role==='upper'?t('上位机 A','Host A'):t('下位机 B','Device B')}</strong>
              <small>{t('联调','Run')} <code>{owner().run.slice(0,8)}</code></small></div>
          </div>
          <details class="wf-station-connection">
            <summary><WorkflowIcon name="chevron" size={13}/>{t('连接详情','Connection')}</summary>
            <small>{owner().origin}</small>
          </details>
        </header>
        <Show when={owner().id} keyed>{id=><WorkflowStationWorker path={path(id)} scope={journalKey(owner())} t={t}/>}</Show>
        <section class="wf-station-questions" aria-label={t('工位问题','Station questions')}>
          <div class="wf-station-questions-head">
            <strong>{t('工位问题','Station questions')}</strong>
            <button class="wf-station-quiet" type="button" disabled={busy()} aria-busy={refreshing()}
              onClick={()=>{if(!refreshing()){setError('');read(owner().id);}}}
              aria-label={t('刷新问题','Refresh questions')}>
              {t('刷新','Refresh')}
            </button>
            <span class="wf-station-refresh-status" role="status">{refreshMessage()}</span>
          </div>
          <Show when={journal().pending} fallback={
            <Show when={question()} fallback={<p class="wf-station-empty">{t('当前没有待答问题。','No questions await an answer.')}</p>}>{selected=>
              <form onSubmit={event=>{event.preventDefault();void send();}}>
                <Show when={owner().questions.length>1}><label>{t('选择问题','Select a question')}
                  <select value={picked()} onChange={event=>setPicked(event.currentTarget.value)}>
                    <For each={owner().questions}>{q=><option value={q.question_id}>{q.supplement?t('补充','Supplement')+' · ':''}{q.prompt}</option>}</For>
                  </select>
                </label></Show>
                <article><p>{selected().prompt}</p>
                  <Show when={selected().supplement}><small>{t('原步骤已按假设派发。补充内容将交由主控复核。','This step was dispatched with an assumption. The controller will review your supplement.')}</small></Show>
                  <Show when={selected().deadline!=null}><small>{t('等待至','Waiting until')} · {new Date(selected().deadline!*1000).toLocaleString()}</small></Show>
                </article>
                <label>{selected().supplement?t('补充答复','Supplementary answer'):t('操作员答复','Operator answer')}
                  <textarea rows={3} required maxlength={512} value={journal().drafts[selected().question_id]??''}
                    disabled={busy()} onInput={event=>input(selected().question_id,event.currentTarget.value)}/>
                </label>
                <div class="wf-station-actions"><button type="submit" class="wf-primary"
                  disabled={busy()||!journal().drafts[selected().question_id]?.trim()}>{selected().supplement
                    ?t('提交供复核','Send for review'):t('发送答复','Send answer')}</button></div>
              </form>
            }</Show>
          }>{answer=>
            <article class="wf-station-pending">
              <strong>{receipt()==='closed'?t('该问题已关闭','The original question closed'):
                receipt()==='pending'?t('原问题仍可答复','The original question is still open'):t('等待确认原答复','Check the original answer')}</strong>
              <Show when={answer().supplement}><small>{t('补充答复','Supplementary answer')}</small></Show>
              <p>{answer().text}</p>
              <div class="wf-station-actions">
                <button type="button" disabled={busy()} onClick={()=>void verify()}>{t('核对原答复','Check original answer')}</button>
                <Show when={receipt()==='pending'}><button type="button" class="wf-primary"
                  disabled={busy()} onClick={()=>void send()}>{t('重试原答复','Retry the same answer')}</button></Show>
                <Show when={receipt()==='closed'}><button type="button" disabled={busy()} onClick={()=>{
                  try{persist(owner(),{drafts:journal().drafts});setReceipt('unknown');}
                  catch{setError(t('本机未保存处理状态。','Could not save the resolved status locally.'));}
                }}>{t('返回问题列表','Return to questions')}</button></Show>
              </div>
            </article>
          }</Show>
        </section>
      </>
    }</Show>
    </div>
    <Show when={station()||error()||status()}>
      <footer>
        <Show when={error()}><p class="wf-station-error" role="alert">{error()}</p></Show>
        <Show when={status()}><p class="wf-station-status" role="status">{status()}</p></Show>
        <Show when={station()}>
          <button type="button" class="wf-station-disconnect" disabled={busy()} onClick={()=>void disconnect()}>
            {t('断开本机连接','Disconnect here')}
          </button>
        </Show>
      </footer>
    </Show>
  </section>;
}

export default function WorkflowStation(p:{locale:string;toolbar?:boolean}){
  const t=(zh:string,en:string)=>p.locale==='en'?en:zh;
  const [open,setOpen]=createSignal(false);
  return <>
    <button type="button" class={p.toolbar?'wf-toolbar-settings wf-station-trigger':'wf-station-trigger'}
      aria-haspopup="dialog" aria-label={t('工位操作','Station operator')} onClick={()=>setOpen(true)}>
      <WorkflowIcon name="clipboard" size={16}/><span class={p.toolbar?'wf-settings-label':undefined}>{t('工位操作','Station operator')}</span>
    </button>
    <WorkflowDialog open={open()} title={t('工位操作','Station operator')} size="station" locale={p.locale} childScroll onClose={()=>setOpen(false)}>
      <Show when={open()}><OperatorPanel t={t}/></Show>
    </WorkflowDialog>
  </>;
}
