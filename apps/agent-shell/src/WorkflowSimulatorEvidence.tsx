import {createMemo,For,Show} from 'solid-js';
import type {SimulatorEvidence} from './stage-workflows';

const phases=[
 {key:'before_sha256',zh:'动作前',en:'Before action'},
 {key:'after_sha256',zh:'动作后',en:'After action'},
] as const;
const digest=(value:unknown)=>typeof value==='string'&&/^[a-f0-9]{64}$/.test(value)?value:undefined;
const validViewport=(value:unknown):value is [number,number]=>Array.isArray(value)&&value.length===2&&
 value.every(n=>Number.isInteger(n)&&n>0&&n<=1024);

function frameLocation(evidence:SimulatorEvidence,key:keyof NonNullable<SimulatorEvidence['simulator_frame_differences']>){
 const diff=evidence.simulator_frame_differences?.[key];
 const viewport=evidence.simulator_observation?.observation?.viewport;
 if(!diff||!validViewport(viewport)||!Array.isArray(diff.bounds)||diff.bounds.length!==4||
    !diff.bounds.every(Number.isInteger))return;
 const [width,height]=viewport;
 const [x,y,w,h]=diff.bounds;
 if(x<0||y<0||w<1||h<1||x+w>width||y+h>height||!Number.isInteger(diff.changed_pixels)||
    diff.changed_pixels<1||diff.changed_pixels>w*h)return;
 const columns=Math.min(16,width),rows=Math.min(16,height);
 if(!Array.isArray(diff.tiles)||diff.tiles.length!==rows||!diff.tiles.some(mask=>mask>0)||
    !diff.tiles.every(mask=>Number.isInteger(mask)&&mask>=0&&mask<2**columns))return;
 return {...diff,columns,rows,viewport};
}

export default function WorkflowSimulatorEvidence(p:{evidence:SimulatorEvidence&{status?:string};t:(zh:string,en:string)=>string}){
 const t=p.t;
 const frames=createMemo(()=>phases.flatMap(phase=>{
  const expected=digest(p.evidence.simulator_reference_frames?.[phase.key]);
  const actual=digest(p.evidence.simulator_observation?.frames?.[phase.key]);
  if(!expected&&!actual)return [];
  const state:keyof typeof labels=!actual?(p.evidence.status==='unconfirmed'?'pending':'missing'):
   !expected?'observed':actual===expected?'matched':'different';
  return [{...phase,expected,actual,state,location:state==='different'?frameLocation(p.evidence,phase.key):undefined}];
 }));
 const capture=()=>p.evidence.simulator_observation?.observation;
 const scope=()=>{
  const value=capture();
  if(!value)return '';
  const framework=value.framework==='qt'?'Qt':value.framework==='lvgl'?'LVGL':'';
  const viewport=value.viewport;
  if(!framework||!validViewport(viewport))return '';
  return `${framework} · ${viewport.join(' × ')}`;
 };
 const labels={pending:()=>t('等待实测画面','Awaiting observed frame'),
  missing:()=>t('缺少实测画面','Observed frame missing'),
  observed:()=>t('已采集 · 未设参考','Captured · no reference'),
  matched:()=>t('符合参考','Matches reference'),
  different:()=>t('与参考不同','Differs from reference')};
 return <Show when={frames().length}>
  <section class="wf-simulator-evidence" aria-label={t('模拟器画面','Simulator frames')}>
   <header><strong>{t('模拟器画面','Simulator frames')}</strong><Show when={scope()}>{value=><small>{value()}</small>}</Show></header>
   <ul><For each={frames()}>{row=><li class="wf-simulator-frame">
    <span>{t(row.zh,row.en)}</span>
    <span class="wf-simulator-verdict" data-state={row.state}>{labels[row.state]()}</span>
    <Show when={row.location}>{location=>{
     const {bounds:[x,y,w,h],viewport:[width,height],columns,rows,tiles}=location();
     return <details class="wf-simulator-location">
      <summary>{t('定位画面差异','Locate frame differences')}</summary>
      <figure>
       <div class="wf-simulator-map" aria-hidden="true" style={{'aspect-ratio':`${width} / ${height}`,
        'max-inline-size':`${Math.min(240,180*width/height)}px`}}>
        <div class="wf-simulator-tiles" style={{'grid-template-columns':`repeat(${columns}, 1fr)`,
         'grid-template-rows':`repeat(${rows}, 1fr)`}}>
         <For each={tiles.flatMap(mask=>Array.from({length:columns},(_,column)=>!!(mask&(1<<column))))}>
          {changed=><span data-changed={changed||undefined}/>}
         </For>
        </div>
        <span class="wf-simulator-bounds" style={{left:`${x*100/width}%`,top:`${y*100/height}%`,
         width:`${w*100/width}%`,height:`${h*100/height}%`}}/>
       </div>
       <figcaption>
        <strong>{t(`${location().changed_pixels} 个像素变化`,`${location().changed_pixels} pixels changed`)}</strong>
        <small>{t('外接范围','Bounding box')} <bdi>({x}, {y}) · {w} × {h} px</bdi></small>
       </figcaption>
      </figure>
     </details>;
    }}</Show>
   </li>}</For></ul>
   <details><summary>{t('查看画面摘要','View frame digests')}</summary>
    <For each={frames()}>{row=><div class="wf-simulator-digests">
     <strong>{t(row.zh,row.en)}</strong>
     <Show when={row.expected}>{expected=><p><span>{t('已审 SHA-256','Approved SHA-256')}</span><code>{expected()}</code></p>}</Show>
     <Show when={row.actual}>{actual=><p><span>{t('实测 SHA-256','Observed SHA-256')}</span><code>{actual()}</code></p>}</Show>
    </div>}</For>
   </details>
  </section>
 </Show>;
}
