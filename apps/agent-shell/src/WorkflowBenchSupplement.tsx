import {createEffect,createSignal,onCleanup,Show} from 'solid-js';
import {ApiError,operationId} from './api';
import type {benchClient,BenchRole,BenchSupplement,LateReplyReview,LateReplyReviewReceipt,SupplementReview,SupplementReviewReceipt} from './workflow-bench';

type Translate=(zh:string,en:string)=>string;
type Review = SupplementReview|LateReplyReview;
type Receipt = SupplementReviewReceipt|LateReplyReviewReceipt;
type ReviewSource = Pick<SupplementReview,'question_id'|'supplement_operation'>|Pick<LateReplyReview,'step'|'dispatch'|'frame_sha256'>;
type Draft={disposition:Review['disposition']|'';note:string;pending?:Review};
type ReviewContext={run:string;canReview:boolean;host:ReturnType<typeof benchClient>;t:Translate;revision:number;
  retests?:Record<string,string>;onVisit:(run:string)=>void;onRefresh:()=>void};
const decision=(value:unknown):value is SupplementReview['disposition']=>value==='retain'||value==='retest';
const fresh=():Draft=>({disposition:'',note:''});

function restore(key:string,source:ReviewSource):Draft{
  try{
    const saved=JSON.parse(localStorage.getItem(key)??'null') as Draft|null;
    if(!saved||!(saved.disposition===''||decision(saved.disposition))||
      typeof saved.note!=='string'||saved.note.length>512)return fresh();
    const request=saved.pending;
    if(request&&(!/^[a-zA-Z0-9_-]{1,100}$/.test(request.operation_id)||!matches(request,source)||
      !decision(request.disposition)||
      typeof request.note!=='string'||!request.note.trim()||request.note.length>512))return fresh();
    return saved;
  }catch{return fresh();}
}

function matches(actual:object,expected:object){
  return Object.entries(expected).every(([key,value])=>(actual as Record<string,unknown>)[key]===value);
}

export function WorkflowBenchReview(p:ReviewContext&{source:ReviewSource;review?:Receipt;draftKey:string}){
  const t=p.t;
  const key=p.draftKey;
  const late=()=>('frame_sha256' in p.source);
  const [draft,setDraft]=createSignal(restore(key,p.source));
  const [receipt,setReceipt]=createSignal<Receipt>();
  const [busy,setBusy]=createSignal(false);
  const [feedback,setFeedback]=createSignal('');
  const [created,setCreated]=createSignal('');
  const [creating,setCreating]=createSignal(false);
  const reviewed=()=>p.review??receipt();
  const pending=()=>draft().pending;
  const child=()=>p.retests?.[reviewed()?.operation_id??'']??created();
  const formatTime=(time:number)=>new Date(time*1000).toLocaleString();
  const outcome=(value:SupplementReview['disposition'])=>value==='retest'
    ?t('需要复测','Retest required'):late()?t('留存供排查','Kept for investigation'):t('已复核，保留原结果','Reviewed, original result retained');
  const retestDescription=(record:Receipt)=>{
    const count='retest_steps' in record?record.retest_steps?.length:undefined;
    return count?t('复测 '+count+' 个关联步骤，工位单独接入。','Retest '+count+' related steps. Connect the stations separately.')
      :t('沿用原步骤，工位单独接入。','Uses the original steps. Connect stations for this retest.');
  };
  let request:AbortController|undefined;
  let reviewStatus!:HTMLDivElement;

  function update(next:Draft, editing=false){
    if(editing)setDraft(next);
    try{localStorage.setItem(key,JSON.stringify(next));setDraft(next);return true;}
    catch{setFeedback(t('本机未能保存复核草稿。','The review draft could not be saved locally.'));return false;}
  }

  createEffect(()=>{
    if(reviewed()?.operation_id!==pending()?.operation_id||!pending())return;
    try{localStorage.removeItem(key);setDraft(fresh());setFeedback('');}
    catch{setFeedback(t('已记录复核。本机暂未清除原提交。','Review recorded. The local submission is still saved.'));}
  });
  let creation:AbortController|undefined;
  onCleanup(()=>{request?.abort();creation?.abort();});

  async function createRetest(){
    const review=reviewed();
    if(!p.canReview||review?.disposition!=='retest'||child()||creating())return;
    const controller=creation=new AbortController();
    setCreating(true);setFeedback('');
    try{
      const result=await p.host.startRetest(p.run,review.operation_id,p.revision,controller.signal);
      if(controller.signal.aborted)return;
      if(!/^[0-9a-f]{32}$/.test(result.id))throw new Error('Invalid retest identity');
      setCreated(result.id);
      p.onRefresh();
    }catch(cause){
      if(controller.signal.aborted)return;
      setFeedback(cause instanceof ApiError&&cause.status===409
        ?t('审核或联调依据已变化，请刷新核对。','The review or test basis changed. Refresh the report.')
        :t('未收到创建确认。请刷新报告，或重试同一复测。','The creation was unconfirmed. Refresh the report or retry the same retest.'));
      p.onRefresh();
    }finally{if(!controller.signal.aborted)setCreating(false);}
  }

  async function submit(){
    if(busy()||!p.canReview||reviewed())return;
    let body=pending();
    if(!body){
      const current=draft(), note=current.note.trim();
      if(!current.disposition||!note)return;
      body={...p.source,operation_id:operationId(),disposition:current.disposition,note};
      if(!update({...current,pending:body}))return;
    }else if(!update(draft()))return;
    const controller=request=new AbortController();
    setBusy(true);setFeedback('');
    try{
      const result='frame_sha256' in body
        ?await p.host.reviewLateReply(p.run,body,controller.signal)
        :await p.host.reviewSupplement(p.run,body,controller.signal);
      if(controller.signal.aborted)return;
      if(!matches(result,body))throw new Error('Review receipt does not match the submitted record');
      if(late())reviewStatus.focus({preventScroll:true});
      setReceipt(result);
      p.onRefresh();
    }catch(cause){
      if(controller.signal.aborted)return;
      if(cause instanceof ApiError&&cause.status===409){
        p.onRefresh();
        setFeedback(t('原报告或复核状态已变化，请刷新核对。','The report or review changed. Refresh to check it.'));
      }else setFeedback(t('未收到确认。请刷新报告，或重试原提交。','Confirmation was unavailable. Refresh the report or retry the original submission.'));
    }finally{if(!controller.signal.aborted)setBusy(false);}
  }

  return <div class="wf-bench-review" ref={reviewStatus} tabindex={late()?-1:undefined}>
      <Show when={reviewed()} fallback={
        <Show when={p.canReview}><form onSubmit={event=>{event.preventDefault();void submit();}}>
          <label>{t('复核结论','Review outcome')}
            <select value={draft().disposition} disabled={busy()||!!pending()}
              onChange={event=>update({...draft(),disposition:event.currentTarget.value as Draft['disposition']},true)}>
              <option value="">{t('请选择结论','Choose an outcome')}</option>
              <option value="retain">{late()?t('留存供排查','Keep for investigation'):t('保留原结果','Retain original result')}</option>
              <option value="retest">{t('需要复测','Retest required')}</option>
            </select>
          </label>
          <label>{t('复核理由','Review reason')}
            <textarea maxlength={512} rows={2} value={draft().note} disabled={busy()||!!pending()}
              onInput={event=>update({...draft(),note:event.currentTarget.value},true)}/>
          </label>
          <button type="submit" class="wf-primary" disabled={busy()||!draft().disposition||!draft().note.trim()}>
            {pending()?t('重试原复核','Retry original review'):t('记录复核','Record review')}
          </button>
        </form></Show>
      }>{review=><>
        <p class="wf-bench-supplement-receipt">
          <strong>{outcome(review().disposition)}</strong> · {formatTime(review().at)}<br/>{review().note}
        </p>
        <Show when={review().disposition==='retest'}>
          <div class="wf-bench-retest-actions">
            <Show when={child()} fallback={
              <Show when={p.canReview}>
                <small>{retestDescription(review())}</small>
                <button type="button" disabled={creating()} onClick={()=>void createRetest()}>
                  {creating()?t('正在创建…','Creating…'):t('创建复测','Create retest')}
                </button>
              </Show>
            }>{id=><button type="button" onClick={()=>p.onVisit(id())}>{t('查看复测','View retest')}</button>}</Show>
          </div>
        </Show>
      </>}</Show>
      <Show when={feedback()}><p class="wf-bench-message" role="alert">{feedback()}</p></Show>
  </div>;
}

export default function WorkflowBenchSupplement(p:ReviewContext&{answer:BenchSupplement;scope:string;
  operator:(role:BenchRole)=>string;label:(step:string)=>string}){
  const t=p.t;
  const identity=()=>({question_id:p.answer.question_id,supplement_operation:p.answer.operation_id});
  const key=()=>JSON.stringify(['cirven-bench-supplement-review-v1',p.scope,p.run,p.answer.question_id]);
  const disposition=()=>p.answer.review?.disposition==='retest'?t('需要复测','Retest required'):
    p.answer.review?t('已复核，保留原结果','Reviewed, original result retained'):t('待复核','Awaiting review');
  return <details class="wf-bench-question-settings wf-bench-supplement">
    <summary><span>{p.label(p.answer.step)}</span><small>{disposition()}</small></summary>
    <div class="wf-bench-question-controls">
      <p><strong>{p.operator(p.answer.operator)}</strong> · {new Date(p.answer.at*1000).toLocaleString()}</p>
      <dl>
        <dt>{t('原问题','Original question')}</dt><dd>{p.answer.prompt}</dd>
        <dt>{t('派发采用的假设','Assumption at dispatch')}</dt><dd>{p.answer.assumption}</dd>
        <dt>{t('工位补充','Station supplement')}</dt><dd>{p.answer.text}</dd>
      </dl>
      <WorkflowBenchReview {...p} source={identity()} review={p.answer.review} draftKey={key()}/>
    </div>
  </details>;
}
