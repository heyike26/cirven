import {createEffect,createMemo,createSignal,For,onCleanup,Show} from 'solid-js';
import {deliveryTestGapKey,type DeliveryTestGap,type DeliveryTestGapRecord,type DeliveryTestSource} from './stage-workflows';
import {WorkflowIcon} from './WorkflowIcon';

export default function WorkflowDeliveryTestGaps(p:{
 gaps:DeliveryTestGap[];
 t:(zh:string,en:string)=>string;
 sourceName:(id:string)=>string;
 openable:boolean;
 opening:boolean;
 failed:boolean;
 onOpen:(gap:DeliveryTestGapRecord,source:DeliveryTestSource)=>void;
 onReset:()=>void;
 onReviewAttachment?:()=>void;
}){
 const [selection,setSelection]=createSignal<{key:string;top:number}>();
 let root:HTMLDivElement|undefined,listHeading:HTMLHeadingElement|undefined,detailHead:HTMLDivElement|undefined;
 let disposed=false;
 onCleanup(()=>{disposed=true;});
 const scrollBody=()=>root?.closest<HTMLElement>('.wf-dialog-body');
 const records=createMemo(()=>p.gaps.filter((gap):gap is DeliveryTestGapRecord=>gap.kind!=='missing_tests'));
 const chosen=()=>{
  if(p.gaps.length===1)return p.gaps[0];
  const entry=selection();
  return entry?records().find(gap=>deliveryTestGapKey(gap)===entry.key):undefined;
 };
 const chosenRecord=()=>{
  const gap=chosen();
  return gap?.kind==='untested_case'||gap?.kind==='uncovered_criterion'?gap:undefined;
 };
 function open(gap:DeliveryTestGapRecord){
  const body=scrollBody();
  p.onReset();
  setSelection({key:deliveryTestGapKey(gap),top:body?.scrollTop??0});
  if(body)body.scrollTop=0;
  queueMicrotask(()=>{if(!disposed&&chosenRecord())detailHead?.focus({preventScroll:true});});
 }
 function returnToList(){
  const previous=selection();
  p.onReset();
  setSelection(undefined);
  if(!previous)return;
  queueMicrotask(()=>{
   if(disposed||chosen())return;
   const body=scrollBody();
   if(body)body.scrollTop=previous.top;
   const row=Array.from(root?.querySelectorAll<HTMLButtonElement>('[data-delivery-gap-row]')??[])
    .find(button=>button.dataset.deliveryGapRow===previous.key);
   (row??listHeading)?.focus({preventScroll:true});
  });
 }
 createEffect(()=>{if(selection()&&!chosen())returnToList();});
 const criterionLabel=(index:number)=>p.t(`第 ${index} 条通过标准`,`Criterion ${index}`);
 const sections=[
  {kind:'untested_case',label:['用例未纳入测试','Cases without a test run']},
  {kind:'uncovered_criterion',label:['标准缺少通过结果','Criteria without a passing result']},
 ] as const;
 return <div ref={root} class="wf-input-conflict wf-delivery-test-gap">
  <Show when={p.onReviewAttachment}><div><button type="button" class="wf-primary" data-review-test-attachment
   onClick={()=>p.onReviewAttachment?.()}>{p.t('核对并接入已通过测试','Review passing tests to attach')}</button></div></Show>
  <Show when={chosen()} fallback={<div class="wf-delivery-gap-list">
   <For each={sections}>{(section,index)=>{
    const group=createMemo(()=>records().filter(gap=>gap.kind===section.kind));
    return <Show when={group().length}>
    <section data-delivery-gap-group={section.kind}>
     <h3 ref={el=>{if(index()===0||!listHeading?.isConnected)listHeading=el;}} tabindex="-1">{p.t(section.label[0],section.label[1])}</h3>
     <ul class="wf-input-conflict-sources">
      <For each={group()}>{gap=><li>
       <button type="button" data-delivery-gap-row={deliveryTestGapKey(gap)} onClick={()=>open(gap)}>
        <span><strong>{p.sourceName(gap.source.node_id)}</strong>
         <small><code>{gap.source.number}</code>{gap.kind==='uncovered_criterion'?' · '+criterionLabel(gap.criterion):''}</small>
        </span>
        <WorkflowIcon name="arrow" size={16}/>
       </button>
      </li>}</For>
     </ul>
    </section>
   </Show>;}}</For>
  </div>}>
   <Show when={p.gaps.length>1}><div><button type="button" class="wf-delivery-gap-back" onClick={returnToList}>{p.t('返回缺项列表','Back to gaps')}</button></div></Show>
   <Show when={chosenRecord()}
    fallback={<p>{p.t('交付尚无可核对的测试结果。更新流程配置，让交付依赖已审核且全部通过的测试节点。','Delivery has no verified test results. Update the workflow so delivery depends on a reviewed test stage with all tests passed.')}</p>}>{record=>{
    const source=()=>record().source;
    const criterion=()=>{
     const gap=record();
     return gap.kind==='uncovered_criterion'?gap:undefined;
    };
    return <>
     <div ref={detailHead} class="wf-delivery-gap-basis" tabindex="-1">
      <p><strong>{p.sourceName(source().node_id)}</strong> <code>{source().number}</code>
       <Show when={criterion()}>{item=><> · {criterionLabel(item().criterion)}</>}</Show>
      </p>
      <Show when={criterion()}>{item=><p>{item().expected}</p>}</Show>
     </div>
     <p>{record().related_test
      ?p.t('对应测试已通过。更新流程配置，把它加入交付依赖。','The matching test passed. Update the workflow to include it in the delivery dependencies.')
      :record().kind==='untested_case'
       ?p.t('让测试节点执行此用例，审批通过后把该测试加入交付依赖。','Run this case in a test stage, approve the passing result, and include that stage in the delivery dependencies.')
       :p.t('补齐对应此标准的用例和通过回执，再让交付采用该测试。','Add a case and passing evidence for this criterion, then include that test stage in the delivery dependencies.')}</p>
     <ul class="wf-input-conflict-sources" aria-busy={p.opening||undefined}>
      <Show when={record().related_test}>{test=><li><button type="button" data-input-source={test().node_id} disabled={!p.openable}
       aria-disabled={p.opening||undefined} onClick={()=>p.onOpen(record(),test())}>
       <span><strong>{p.t('查看通过的测试','View passing test')}</strong><small>{p.sourceName(test().node_id)}</small></span>
       <WorkflowIcon name="arrow" size={16}/></button></li>}</Show>
      <li><button type="button" data-input-source={source().node_id} disabled={!p.openable}
       aria-disabled={p.opening||undefined} onClick={()=>p.onOpen(record(),source())}>
       <span><strong>{record().kind==='untested_case'?p.t('查看原用例','View original case'):p.t('查看原需求','View original requirement')}</strong></span>
       <WorkflowIcon name="arrow" size={16}/></button></li>
     </ul>
     <p class="wf-input-scope-result" role="status">{p.opening
      ?p.t('正在核对原审批…','Checking the original approval…')
      :p.failed?p.t('原审批已变化或暂不可读。可以再试一次。','The original approval changed or is unavailable. Try again.') :''}</p>
    </>;
   }}</Show>
  </Show>
 </div>;
}
