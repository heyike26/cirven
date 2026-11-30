import {createEffect,createMemo,createSignal,createUniqueId,For,on,Show} from 'solid-js';
import WorkflowDialog from './WorkflowDialog';
import {WorkflowIcon} from './WorkflowIcon';
import type {FollowUpReview,Row,RunStage,SourceReview} from './stage-workflows';

type Tr=(zh:string,en:string)=>string;
type Allocation={source_id:string;criteria:number[];clause?:number};

function criterionLinks(row:Row,sourceId:string){
 const acceptance=Array.isArray(row.acceptance)?row.acceptance:[];
 const ownership=Array.isArray(row.source_acceptance)
  ?(row.source_acceptance as Allocation[]).find(ref=>ref.source_id===sourceId)?.criteria:undefined;
 const indexes=ownership??(Array.isArray(row.source_ur)&&row.source_ur.length===1?acceptance.map((_,index)=>index+1):[]);
 const parts=Array.isArray(row.source_clause_acceptance)?row.source_clause_acceptance as Allocation[]:[];
 return indexes.flatMap(index=>{
  const text=acceptance[index-1];
  return typeof text==='string'?[{index,text,clause:parts.find(ref=>ref.source_id===sourceId&&ref.criteria.includes(index))?.clause}]:[];
 });
}

export default function WorkflowRequirementReview(p:{
 open:boolean;basis?:SourceReview;followUpBasis?:FollowUpReview;stage:RunStage;draft?:SourceReview;
 followUpDraft?:FollowUpReview;disabled:boolean;error?:string;
 final:boolean;t:Tr;onChange:(confirmation:SourceReview)=>void;onFollowUpChange:(confirmation:FollowUpReview)=>void;
 onApprove:(source?:SourceReview,followUp?:FollowUpReview)=>void;onClose:()=>void;onReadResult:()=>void;
}){
 const [selected,setSelected]=createSignal<string>();
 const progressId=createUniqueId();
 const sourceIds=()=>p.basis?.source_ids??[];
 const clauseIds=()=>p.basis?.clause_ids??[];
 const followUpIds=()=>p.followUpBasis?.follow_up_ids??[];
 const followKey=(id:string)=>'follow-up:'+id;
 const keys=createMemo(()=>{
  const clauses=new Map<string,string[]>();
  for(const id of clauseIds()){
   const source=id.split('#')[0];
   const group=clauses.get(source)??[];
   group.push(id);
   clauses.set(source,group);
  }
  return [...sourceIds().flatMap(id=>[id,...(clauses.get(id)??[])]),...followUpIds().map(followKey)];
 });
 const checked=createMemo(()=>{
  const supplement=p.followUpDraft;
  const original=p.draft?.basis_sha256===p.basis?.basis_sha256?p.draft:undefined;
  return new Set([
   ...(original?.source_ids??[]),...(original?.clause_ids??[]),
   ...(supplement&&supplement.basis_sha256===p.followUpBasis?.basis_sha256?supplement.follow_up_ids.map(followKey):[])
  ]);
 });
 const confirmed=()=>keys().filter(id=>checked().has(id));
 const firstPending=()=>keys().find(id=>!checked().has(id));
 const current=()=>selected()??keys()[0]??'';
 const followUp=()=>p.stage.follow_ups?.find(item=>followKey(item.id)===current());
 const sourceId=()=>current().split('#')[0];
 const clause=()=>Number(current().split('#')[1])||undefined;
 const sourceParts=()=>p.stage.source_clauses?.[sourceId()]??[];
 const isOverview=()=>p.basis?.clause_ids!==undefined&&!clause()&&sourceParts().length>0;
 const quote=()=>clause()?sourceParts()[clause()!-1]:followUp()?.text??p.stage.source_urs?.[sourceId()];
 const label=(id:string)=>{
  const index=followUpIds().findIndex(key=>followKey(key)===id);
  if(index>=0)return p.t(`补充要求 ${index+1}`,`Follow-up ${index+1}`);
  const [source,part]=id.split('#');
  return part?p.t(`${source} · 分项 ${part}`,`${source} · Part ${part}`):id;
 };
 const links=createMemo(()=>(p.stage.artifact?.items??[])
  .filter(row=>Array.isArray(row.source_ur)&&row.source_ur.includes(sourceId()))
  .map(row=>({row,criteria:criterionLinks(row,sourceId()).filter(entry=>!clause()||entry.clause===clause())}))
  .filter(link=>!clause()||link.criteria.length>0));
 const canCheck=()=>!!quote()&&(!clause()||links().length>0);
 function sourceConfirmation(confirmed:Set<string>):SourceReview|undefined{
  const basis=p.basis;
  if(!basis)return;
  return {basis_sha256:basis.basis_sha256,source_ids:sourceIds().filter(id=>confirmed.has(id)),
   ...(basis.clause_ids===undefined?{}:{clause_ids:clauseIds().filter(id=>confirmed.has(id))})};
 }
 const complete=()=>confirmed().length===keys().length;
 let reader:HTMLDivElement|undefined,heading:HTMLHeadingElement|undefined;
 createEffect(on(()=>p.open,open=>{if(open)setSelected(firstPending()??keys()[0]);}));

 function select(id:string,focus=false){
  setSelected(id);
  if(reader)reader.scrollTop=0;
  if(focus)heading?.focus({preventScroll:true});
 }
 function toggleCheck(){
  const id=current();
  const already=checked().has(id);
  const previous=confirmed();
  const updated=new Set(already?previous.filter(key=>key!==id):[...previous,id]);
  if(followUp()&&p.followUpBasis)p.onFollowUpChange({basis_sha256:p.followUpBasis.basis_sha256,follow_up_ids:followUpIds().filter(key=>updated.has(followKey(key)))});
  else {
   const confirmation=sourceConfirmation(updated);
   if(confirmation)p.onChange(confirmation);
  }
  if(!already&&firstPending())select(firstPending()!,true);
 }

 return <WorkflowDialog open={p.open} size="regular" childScroll title={p.followUpBasis
  ?p.basis?p.t('核对原文与补充要求','Review sources and follow-ups'):p.t('核对补充要求','Review follow-ups')
  :p.t('核对需求原文','Review original requirements')}
  locale={p.t('zh-CN','en')} onClose={p.onClose}>
  <Show when={p.open}>
   <div class="wf-source-review">
    <header class="wf-source-review-toolbar">
     <label><span>{p.followUpBasis?p.t('要求','Request'):p.t('原文','Source')}</span><select value={current()} onChange={event=>select(event.currentTarget.value)}>
      <For each={keys()}>{id=><option value={id}>{label(id)}{checked().has(id)?' ✓':''}</option>}</For>
     </select></label>
     <span id={progressId} role="status">{p.t('已核对','Reviewed')} {confirmed().length} / {keys().length}</span>
    </header>
    <div class="wf-source-review-reader" ref={reader}>
     <section>
      <h3 ref={heading} tabindex="-1" class="wf-index-id">{label(current())}</h3>
      <p class="wf-source-review-quote">{quote()}</p>
      <Show when={p.basis?.clause_ids!==undefined&&!followUp()}>
       <p class="wf-source-review-hint">{clause()
        ?p.t('核对下方标准是否能验证本分项。有遗漏时返回修改。','Verify that the criteria below test this part. Return to revise any gaps.')
        :isOverview()
        ?p.t('先核对下面的拆分有没有漏掉原文中的动作或约束。','Check that the parts below cover every action and constraint in the original.')
        :p.t('逐一核对原文里的动作和约束。有遗漏时返回修改。','Check every action and constraint in the original. Return to revise any gaps.')}</p>
      </Show>
      <Show when={isOverview()}>
       <ol class="wf-source-review-parts"><For each={sourceParts()}>{(part,index)=><li>
        <button type="button" class="wf-link" onClick={()=>select(`${sourceId()}#${index()+1}`,true)}>
         {p.t(`分项 ${index()+1}`,`Part ${index()+1}`)}
        </button><span>{part}</span>
       </li>}</For></ol>
      </Show>
     </section>
     <Show when={followUp()}><section class="wf-source-review-link">
      <h4>{p.t('当前成果摘要','Current result summary')}</h4>
      <p>{p.stage.artifact?.summary}</p>
      <button type="button" class="wf-link" onClick={p.onReadResult}>{p.t('查看当前完整成果','View the full current result')} →</button>
     </section></Show>
     <Show when={!isOverview()}>
      <For each={links()}>{link=><section class="wf-source-review-link">
       <span class="wf-index-id">{link.row.id}</span>
       <h4>{link.row.title}</h4>
       <Show when={!clause()&&typeof link.row.description==='string'&&link.row.description.trim()}><p>{String(link.row.description)}</p></Show>
       <Show when={typeof link.row.constraints==='string'&&link.row.constraints.trim()}><p><small>{p.t('约束','Constraints')}</small> {String(link.row.constraints)}</p></Show>
       <h5>{p.t('对应的通过标准','Linked acceptance criteria')}</h5>
       <ol><For each={link.criteria}>{entry=><li value={entry.index}>
        <Show when={!clause()&&entry.clause}><small>{p.t(`分项 ${entry.clause}`,`Part ${entry.clause}`)} · </small></Show>{entry.text}
       </li>}</For></ol>
      </section>}</For>
     </Show>
    </div>
    <footer class="wf-source-review-actions">
     <Show when={p.error}><p role="alert" class="wf-source-review-error">{p.error}</p></Show>
     <button type="button" onClick={p.onClose}>{p.t('返回修改','Return to revise')}</button>
     <button type="button" disabled={p.disabled||!canCheck()} aria-pressed={checked().has(current())} onClick={toggleCheck}>
      <WorkflowIcon name="check" size={15}/>{checked().has(current())?p.t('取消此条确认','Undo confirmation'):followUp()
       ?p.t('确认成果已满足此条','Confirm result meets this request'):clause()
       ?p.t('确认标准覆盖此分项','Confirm criteria cover this part'):isOverview()
       ?p.t('确认拆分覆盖原文','Confirm parts cover the original'):p.t('确认此条覆盖完整','Confirm coverage for this item')}
     </button>
     <button class="wf-primary" type="button" disabled={p.disabled||!complete()} aria-describedby={progressId}
      onClick={()=>p.onApprove(sourceConfirmation(checked()),
       p.followUpBasis?{basis_sha256:p.followUpBasis.basis_sha256,follow_up_ids:followUpIds().filter(id=>checked().has(followKey(id)))}:undefined)}>
      {p.final?p.t('提交审批并完成','Approve and finish'):p.t('提交审批','Submit approval')}
     </button>
    </footer>
   </div>
  </Show>
 </WorkflowDialog>;
}
