import {createSignal,Index,onCleanup,onMount,Show} from 'solid-js';
import {api,ApiError,operationId} from './api';
import {nativeFilePicker} from './native-picker';
import {WorkflowIcon} from './WorkflowIcon';
import {serialCommandDraft,validSerialCommand,type SerialCommand} from './workflow-bench';

type Translate=(zh:string,en:string)=>string;
type SerialDraft={port:string;baud:string;seconds:string;command?:SerialCommand};
type Probe={probe:string;file:string;resource?:string;serial?:SerialDraft};
type Kernel=''|'opencode'|'claude-code';
type State='idle'|'starting'|'running'|'reconnecting'|'pausing'|'paused'|'stopped'|'finished'|'failed';
type WorkerView={owner:string;operation_id:string|null;state:State;error:string|null;
  last_event:{step?:string;state:string;reason?:string}|null};
type Draft={kernel:Kernel;probes:Probe[];analysisOnly?:boolean};

const states:Record<State,[string,string]>={
  idle:['未启动','Idle'],starting:['启动中','Starting'],running:['运行中','Running'],
  reconnecting:['重连中','Reconnecting'],pausing:['正在暂停','Pausing'],paused:['已暂停','Paused'],
  stopped:['主控已停止联调','Controller stopped the run'],finished:['已结束','Ended'],failed:['待核对','Check required'],
};
const errors:Record<string,[string,string]>={
  already_running:['该工位已有进程，请先在原入口暂停。','Another process owns this station. Pause it from its original entry.'],
  credential_rejected:['主控已拒绝旧凭据，请重新导入有效凭据。','The controller rejected this credential. Import a valid one.'],
  station_update_required:['原领取记录已保留。请更新 Cirven 后用原配置重启本机代理。','The original claim was kept. Update Cirven and restart this worker with the same settings.'],
  native_exit_unconfirmed:['无法确认旧内核进程已结束，工位已暂停领取。请由本机操作员核对原进程和记录。','The previous kernel exit could not be verified. New work is blocked. Ask the station operator to check the original process and records.'],
  local_start_failed:['本机无法启动代理。','The worker could not start.'],
  device_binding_changed:['未确认的原派发需要之前的本机设备标识与观测配置。','An unresolved dispatch requires its original local device and observation settings.'],
  local_worker_failed:['本机代理已退出，请核对工位配置和主控状态。','The worker exited. Check the station setup and controller.'],
};
const results:Record<string,[string,string]>={
  passed:['观测符合','Observation matched'],failed:['观测不符','Observation differed'],
  waiting_for_operator:['等待答复','Waiting for an answer'],waiting_for_resource:['等待设备','Waiting for equipment'],unconfirmed:['待核对','Unconfirmed'],
  receipt_archived:['旧回执已归档','Earlier receipt archived'],
};
const blank=()=>({probe:'',file:''});

function restore(key:string):Draft{
  try{
    const data=JSON.parse(sessionStorage.getItem(key)??'null') as Draft|null;
    if(data&&['','opencode','claude-code'].includes(data.kernel)&&data.probes.length>0&&data.probes.length<=24&&
       (data.analysisOnly===undefined||typeof data.analysisOnly==='boolean'&&(!data.analysisOnly||!!data.kernel))&&
       data.probes.every(row=>typeof row.probe==='string'&&row.probe.length<=64&&typeof row.file==='string'&&row.file.length<=4096&&
         (row.resource===undefined||typeof row.resource==='string'&&row.resource.length<=64)&&
         (row.serial===undefined||row.serial&&[row.serial.port,row.serial.baud,row.serial.seconds].every(
           field=>typeof field==='string'&&field.length<=1024)&&(row.serial.command===undefined||serialCommandDraft(row.serial.command)))))
      return data;
  }catch{/* The operator can select the probe again. */}
  return {kernel:'',probes:[blank()]};
}

export default function WorkflowStationWorker(p:{path:string;scope:string;t:Translate}){
  const t=p.t;
  const key='cirven-station-probes-v1:'+p.scope;
  const [draft,setDraft]=createSignal(restore(key));
  const [view,setView]=createSignal<WorkerView>();
  const [busy,setBusy]=createSignal(false);
  const [uncertain,setUncertain]=createSignal(false);
  const [message,setMessage]=createSignal('');
  const picker=nativeFilePicker(window);
  const active=()=>['starting','running','reconnecting','pausing'].includes(view()?.state??'idle');
  const nativeUnconfirmed=()=>view()?.error==='native_exit_unconfirmed';
  let live=true;
  let pending:AbortController|undefined;
  let config!:HTMLDetailsElement;
  let summary!:HTMLElement;

  function save(value:Draft){
    setDraft(value);
    try{sessionStorage.setItem(key,JSON.stringify(value));}catch{/* Keep the draft in this dialog. */}
  }

  function edit(index:number,value:Partial<Probe>){
    save({...draft(),probes:draft().probes.map((probe,i)=>index===i?{...probe,...value}:probe)});
  }

  function changeSerial(index:number,fields:Partial<SerialDraft>){
    const current=draft().probes[index]?.serial;
    if(current)edit(index,{serial:{...current,...fields}});
  }

  async function select(index:number){
    const picked=await picker?.openFilePicker({multiple:false,title:t('选择本机观测文件','Choose a local observation file')});
    if(!picked)return;
    try{
      const file=picked.files[0];
      if(live&&picked.files.length===1&&file.path)edit(index,{file:file.path});
    }finally{if(picked.token)await picker?.releasePickedFiles?.(picked.token);}
  }

  function update(action?:{name:'start'|'pause';body:object}){
    if(pending){
      if(!action||busy())return;
      pending.abort();
    }
    const call=pending=new AbortController();
    if(action)setBusy(true);
    const url=p.path+'/worker'+(action?'/'+action.name:'');
    void api.request<WorkerView>(url,action?'POST':'GET',action?.body,call.signal).then(value=>{
      if(!live||call.signal.aborted)return;
      setView(value);setUncertain(false);setMessage('');
      if(action?.name==='start'){
        config.open=false;
        summary.focus({preventScroll:true});
      }
    }).catch(error=>{
      if(!live||call.signal.aborted)return;
      if(action&&error instanceof ApiError&&error.status===422&&error.code!=='INVALID_RESPONSE'){
        setMessage(t('请核对探针名称、本机路径或串口设置。','Check probe names and the local file or serial settings.'));
      }else if(action||!view()){
        setUncertain(true);
        setMessage(t('请读取本机状态，核对原操作。','Refresh the local status to check the original action.'));
      }
    }).finally(()=>{
      if(pending===call){pending=undefined;if(live)setBusy(false);}
    });
  }

  function start(){
    const current=view();
    if(!current||active()||uncertain()||nativeUnconfirmed())return;
    const value=draft();
    if(!value.analysisOnly&&value.probes.some(row=>row.serial?.command&&!validSerialCommand(row.serial.command))){
      setMessage(t('请核对本机串口指令名和指令内容。','Check the local serial command name and text.'));
      return;
    }
    update({name:'start',body:{owner:current.owner,operation_id:operationId().replaceAll('-',''),
      expected_operation_id:current.operation_id,kernel:value.kernel||null,
      ...(value.analysisOnly?{analysis_only:true}:{}),
      probes:value.analysisOnly?[]:value.probes.map(row=>({probe:row.probe.trim(),resource:row.resource?.trim()||null,
        ...(row.serial?{serial:{port:row.serial.port.trim(),baud:Number(row.serial.baud),timeout_seconds:Number(row.serial.seconds),
          ...(row.serial.command?{command:row.serial.command}:{})}}:
          {file:row.file})}))}});
  }

  function pause(){
    const current=view();
    if(!current?.operation_id||!active()||uncertain())return;
    summary.focus({preventScroll:true});
    update({name:'pause',body:{owner:current.owner,operation_id:current.operation_id}});
  }

  onMount(()=>{
    update();
    const timer=window.setInterval(()=>{
      if(!document.hidden&&active()&&!uncertain())update();
    },2500);
    onCleanup(()=>window.clearInterval(timer));
  });
  onCleanup(()=>{live=false;pending?.abort();});

  const available=()=>Boolean(view())&&!active()&&!busy()&&!uncertain()&&!nativeUnconfirmed();
  const last=()=>view()?.last_event;
  const lastLabel=()=>last()?.step?results[last()!.state]:undefined;
  return <section class="wf-station-worker" aria-label={t('本机代理','Local worker')}>
    <div class="wf-station-worker-heading">
      <div><WorkflowIcon name="activity" size={16}/><strong>{t('本机代理','Local worker')}</strong>
        <span role="status" data-state={view()?.state}>{view()?t(...states[view()!.state]):t('正在读取','Reading')}</span>
      </div>
      <Show when={active()}>
        <button type="button" disabled={busy()||uncertain()||view()?.state==='pausing'} onClick={pause}>
          {t('暂停本机代理','Pause local worker')}
        </button>
      </Show>
    </div>
    <Show when={message()}><p class="wf-station-worker-alert" role="alert">{message()}</p></Show>
    <Show when={uncertain()}><button type="button" disabled={busy()} onClick={()=>update()}>{t('核对本机状态','Check local status')}</button></Show>
    <Show when={view()?.error}>{code=><p class="wf-station-worker-alert">{t(...(errors[code()]??errors.local_worker_failed))}</p>}</Show>
    <Show when={lastLabel()}>
      {labels=><small>{t('最近一步','Latest step')} · <code>{last()!.step}</code> · {t(labels()[0],labels()[1])}</small>}
    </Show>
    <details ref={config} class="wf-station-worker-config">
      <summary ref={summary}><WorkflowIcon name="chevron" size={14}/>{t('探针与执行配置','Probes and kernel')}</summary>
      <form onSubmit={event=>{event.preventDefault();start();}}>
        <label>{t('工位内核','Station kernel')}
          <select value={draft().kernel} disabled={!available()} onChange={event=>{
            const kernel=event.currentTarget.value as Kernel;
            save({...draft(),kernel,analysisOnly:kernel?draft().analysisOnly:false});
          }}>
            <option value="">{t('仅观测','Observation only')}</option>
            <option value="opencode">OpenCode</option><option value="claude-code">Claude Code</option>
          </select>
        </label>
        <Show when={draft().kernel}><label class="wf-station-exchange-option">
          <input type="checkbox" checked={!!draft().analysisOnly} disabled={!available()}
            onChange={event=>save({...draft(),analysisOnly:event.currentTarget.checked})}/>
          {t('仅分析已保存的回帧','Analyze recorded replies only')}
        </label></Show>
        <Show when={!draft().analysisOnly}><Index each={draft().probes}>{(row,index)=><div class="wf-station-probe-fields">
          <label>{t('探针名称','Probe name')}
            <input required maxLength={64} pattern="[A-Za-z0-9_\-]+" value={row().probe} disabled={!available()}
              placeholder={t('按联调计划填写','As named in the plan')} onInput={event=>edit(index,{probe:event.currentTarget.value})}/>
          </label>
          <label>{t('观测来源','Observation source')}
            <select value={row().serial?'serial':'file'} disabled={!available()}
              onChange={event=>edit(index,{serial:event.currentTarget.value==='serial'?{port:'',baud:'115200',seconds:'5'}:undefined})}>
              <option value="file">{t('本机文件','Local file')}</option>
              <option value="serial">{t('本机串口','Local serial port')}</option>
            </select>
          </label>
          <Show when={row().serial} fallback={<label>{t('本机观测文件','Local observation file')}
            <input required maxLength={4096} value={row().file} disabled={!available()}
              placeholder={t('绝对路径','Absolute path')} onInput={event=>edit(index,{file:event.currentTarget.value})}/>
          </label>}>{serial=><>
            <label>{t('本机串口','Local serial port')}
              <input required maxLength={1024} value={serial().port} disabled={!available()} placeholder="COM3"
                onInput={event=>changeSerial(index,{port:event.currentTarget.value})}/>
            </label>
            <div class="wf-station-serial-grid">
              <label>{t('波特率','Baud rate')}<input type="number" required min={50} max={4000000}
                value={serial().baud} disabled={!available()} onInput={event=>changeSerial(index,{baud:event.currentTarget.value})}/></label>
              <label>{t('等待时间（秒）','Wait (seconds)')}<input type="number" required min={1} max={15}
                value={serial().seconds} disabled={!available()} onInput={event=>changeSerial(index,{seconds:event.currentTarget.value})}/></label>
            </div>
            <label class="wf-station-exchange-option"><input type="checkbox" checked={!!serial().command} disabled={!available()}
              onChange={event=>changeSerial(index,{command:event.currentTarget.checked?{name:'',line:''}:undefined})}/>
              {t('允许串口问答','Allow serial exchange')}
            </label>
            <Show when={serial().command}>{command=><>
              <label>{t('指令名','Command name')}<input required maxLength={64} value={command().name} disabled={!available()}
                onInput={event=>changeSerial(index,{command:{...command(),name:event.currentTarget.value}})}/></label>
              <label>{t('本机指令内容','Local command text')}<input required maxLength={256} value={command().line} disabled={!available()}
                onInput={event=>changeSerial(index,{command:{...command(),line:event.currentTarget.value}})}/></label>
              <small>{t('仅发送与计划摘要相符的本机登记指令。','Only the registered command matching the plan fingerprint can be sent.')}</small>
            </>}</Show>
            <small>{t('打开串口可能改变 DTR/RTS，请选允许打开的日志端口。','Opening a port can affect DTR/RTS. Use a log port that can be opened safely.')}</small>
          </>}</Show>
          <details class="wf-station-device-binding">
            <summary><WorkflowIcon name="chevron" size={14}/>{t('本机设备预留','Local equipment reservation')}</summary>
            <label>{t('设备标识','Equipment ID')}
              <input maxLength={64} pattern="[A-Za-z0-9_\-]+" value={row().resource??''} disabled={!available()}
                placeholder="bench-04" onInput={event=>edit(index,{resource:event.currentTarget.value})}/>
            </label>
            <small>{t('同一设备在不同联调中填写同一标识。','Use the same ID for this equipment across runs.')}</small>
          </details>
          <div class="wf-station-probe-tools">
            <Show when={picker&&!row().serial}><button type="button" disabled={!available()}
              onClick={()=>void select(index).catch(()=>setMessage(t('无法读取文件选择，请检查本机文件。','The file selection was unavailable. Check the local file.')))}>
              {t('选择文件','Choose file')}</button></Show>
            <Show when={draft().probes.length>1}><button type="button" disabled={!available()}
              onClick={()=>save({...draft(),probes:draft().probes.filter((_,i)=>i!==index)})}>
              {t('移除此探针','Remove this probe')}</button></Show>
          </div>
        </div>}</Index></Show>
        <div class="wf-station-worker-actions">
          <Show when={!draft().analysisOnly}><button type="button" disabled={!available()||draft().probes.length>=24}
            onClick={()=>save({...draft(),probes:[...draft().probes,blank()]})}><WorkflowIcon name="plus" size={14}/>{t('添加探针','Add probe')}</button></Show>
          <button type="submit" class="wf-primary" disabled={!available()}>{t('启动本机代理','Start local worker')}</button>
        </div>
      </form>
    </details>
  </section>;
}
