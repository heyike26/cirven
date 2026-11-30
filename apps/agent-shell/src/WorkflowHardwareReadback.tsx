import {Show} from 'solid-js';
import {JsonRules} from './StageArtifact';
import type {DeviceTransitionEvidence,HardwareReadback,ReadbackIssue,TransitionIssue} from './stage-workflows';

const issues:Record<ReadbackIssue,[string,string]>={
 missing_readback:['缺少设备编号、采样时间或读值','Device ID, sample time, or reading is missing'],
 wrong_device:['设备与已审目标不同','The device differs from the approved target'],
 invalid_sample_time:['采样时间或时区无法核对','Sample time or time zone could not be verified'],
 invalid_numeric_reading:['读数须含精确数值与单位','An exact value and unit are required'],
 connector_error:['连接器报告测量失败','The connector reported a measurement error'],
 outside_dispatch:['采样不在本次请求与返回之间','The sample falls outside this request and response'],
};

export default function WorkflowHardwareReadback(p:{
 value:HardwareReadback;issue?:ReadbackIssue;t:(zh:string,en:string)=>string;
}){
 const unknown=()=>p.t('未取得','Unavailable');
 return <>
  <dt>{p.t('设备回读','Device readback')}</dt>
  <dd>
   <strong>{p.value.device_id??unknown()}</strong> · {p.t('连接器上报','Reported by connector')}
   <Show when={p.issue}>{issue=><p>{p.t(...issues[issue()])}</p>}</Show>
  </dd>
  <dt>{p.t('采样时间','Sample time')}</dt><dd>{p.value.sampled_at??unknown()}</dd>
  <dt>{p.t('请求与返回','Request and response')}</dt><dd>{p.value.dispatched_at}<br/>{p.value.received_at}</dd>
  <Show when={p.value.numeric_checks?.length?p.value.numeric_checks:undefined}>{rules=><>
   <dt>{p.t('数值判据','Numeric limits')}</dt>
   <dd><JsonRules title={p.t('核对数值结果','Inspect numeric results')} rules={rules()} t={p.t}/></dd>
  </>}</Show>
  <Show when={p.value.observed_preview!==undefined}><dt>{p.t('实际读值','Observed reading')}</dt>
   <dd><code>{p.value.observed_preview}</code></dd>
  </Show>
 </>;
}

const transitionIssues:Record<TransitionIssue,[string,string]>={
 ...issues,
 before_mismatch:['初始状态不符，命令未发送','Initial state differed. Command was skipped'],
 before_read_error:['初始状态读取失败','Could not read the initial state'],
 after_mismatch:['操作后状态不符','Final state differed'],
 after_read_error:['操作后读取失败','Could not read the final state'],
 wrong_applied_id:['未确认本次命令的关联号','Applied command ID did not match'],
 phase_order:['执行顺序无法核对','Execution order could not be verified'],
};

export function WorkflowDeviceTransition(p:{
 value:DeviceTransitionEvidence;issue?:TransitionIssue;status?:string;embedded?:boolean;t:(zh:string,en:string)=>string;
}){
 const details=()=><>
  <Show when={p.issue}>{issue=><p>{p.t(...transitionIssues[issue()])}</p>}</Show>
  <Show when={p.status==='unconfirmed'}><p>{p.t('命令效果待确认','Command outcome is unconfirmed')}</p></Show>
  <ol>
   <li><strong>{p.t('前读','Before read')}</strong>
    <dl class="wf-subfields"><WorkflowHardwareReadback value={p.value.before} t={p.t}/></dl>
   </li>
   <Show when={p.value.command}>{cmd=><li>
    <strong>{p.t('已发送的命令','Dispatched command')}</strong> · <code>{cmd().tool}</code>
    <p>{p.t('关联号','Correlation ID')} · <code>{cmd().request_id}</code></p>
    <p>{cmd().dispatched_at}
     <Show when={cmd().received_at}>{at=><><br/>{at()}</>}</Show>
    </p>
    <Show when={cmd().accepted===null}>
     <p>{p.status==='passed'&&p.value.after?p.t('原命令未取得应答。状态由后读确认。',
      'The command did not return an acknowledgement. The final read verified its effect.'):
      p.t('原命令未取得应答。','The command did not return an acknowledgement.')}</p>
    </Show>
   </li>}</Show>
   <Show when={p.value.after}>{after=><li><strong>{p.t('后读','After read')}</strong>
    <dl class="wf-subfields"><WorkflowHardwareReadback value={after()} t={p.t}/></dl>
   </li>}</Show>
  </ol>
 </>;
 return p.embedded?details():<details class="wf-design-files">
  <summary>{p.t('查看设备转换记录','Inspect device transition')}</summary>
  {details()}
 </details>;
}
