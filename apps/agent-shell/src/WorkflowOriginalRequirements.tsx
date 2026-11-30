import {createSignal,For,Show} from 'solid-js';

export type OriginalRequirementDraft={id:string;before:string;text:string;reason:string;remove:boolean};

export default function WorkflowOriginalRequirements(p:{
 originals:Record<string,string>;draft?:OriginalRequirementDraft;editable:boolean;error?:string;preferred?:string;
 t:(zh:string,en:string)=>string;
 onDraft:(value:OriginalRequirementDraft|undefined)=>void;
 onApply:(value:OriginalRequirementDraft)=>Promise<boolean>;
}){
 const [selected,setSelected]=createSignal('');
 const [saved,setSaved]=createSignal('');
 let focusAfterSave!:HTMLParagraphElement;
 const ids=()=>Object.keys(p.originals).sort((a,b)=>a.localeCompare(b,'en',{numeric:true}));
 const choice=()=>p.draft?.id||(selected() in p.originals?selected():
  p.preferred&&p.preferred in p.originals?p.preferred:ids()[0]);
 const form=()=>{
  if(p.draft)return p.draft;
  const id=choice();
  if(id)return {id,before:p.originals[id],text:p.originals[id],reason:'',remove:false};
 };
 const stale=()=>!!p.draft&&p.originals[p.draft.id]!==p.draft.before;
 const status=()=>stale()?p.t('原文已更新。复制需要的内容后，可放弃旧草稿并重新核对。',
  'The original changed. Copy any needed text, then discard the draft to review again.'):p.error||saved();
 function edit(patch:Partial<OriginalRequirementDraft>){
  const value=form();
  if(value&&p.editable&&!stale()){
   setSaved('');
   p.onDraft({...value,...patch});
  }
 }
 return <section class="wf-original-requests" aria-label={p.t('原始需求','Original requirements')}>
  <label>{p.t('原始需求','Original requirements')}
   <select value={choice()??''} disabled={!ids().length||!!p.draft||!p.editable&&ids().length===1}
    onChange={event=>{setSelected(event.currentTarget.value);setSaved('');}}>
    <Show when={stale()&&p.draft&&!(p.draft.id in p.originals)}><option value={p.draft!.id}>{p.draft!.id}</option></Show>
    <For each={ids()}>{id=><option value={id}>{id}</option>}</For>
   </select>
  </label>
  <Show when={form()} fallback={<p>{p.t('本版没有初始录入的原始需求。','This revision has no initial requirements.')}</p>}>{value=>
   <>
    <div class="wf-original-before"><small>{p.t('变更前原文','Original text before change')}</small><p>{value().before}</p></div>
    <Show when={p.editable||p.draft}>
     <form onSubmit={async event=>{
      event.preventDefault();
      const draft=form();
      if(!draft||!p.editable||stale()||!draft.reason.trim()||
         (!draft.remove&&(!draft.text.trim()||draft.text.trim()===draft.before)))return;
      if(await p.onApply(draft)){
       setSaved(p.t('已记录变更。请重新执行并审核本步。','Change recorded. Run and review this stage again.'));
       focusAfterSave?.focus({preventScroll:true});
      }
     }}>
      <label>{p.t('变更方式','Change type')}
       <select value={value().remove?'remove':'edit'} disabled={!p.editable||stale()} onChange={event=>edit({remove:event.currentTarget.value==='remove'})}>
        <option value="edit">{p.t('修改原文','Edit text')}</option>
        <option value="remove">{p.t('移出本版','Remove from this revision')}</option>
       </select>
      </label>
      <label>{p.t('变更后的原文','Updated text')}
       <textarea rows="2" maxLength={value().id.startsWith('UR-A')?4000:32768} readOnly={value().remove||!p.editable||stale()}
        value={value().remove?'':value().text}
        placeholder={value().remove?p.t('确认后，此条移出本版。','Confirm to remove this item from the revision.'):undefined}
        onInput={event=>edit({text:event.currentTarget.value})}/>
      </label>
      <label>{p.t('变更理由','Reason for change')}
       <input type="text" maxLength={4000} readOnly={!p.editable||stale()} value={value().reason}
        onInput={event=>edit({reason:event.currentTarget.value})}/>
      </label>
      <div class="wf-actions">
       <button type="button" disabled={!p.draft||!p.editable} onClick={()=>{p.onDraft(undefined);setSaved('');}}>{p.t('放弃草稿','Discard draft')}</button>
       <button type="submit" class="wf-primary" disabled={!p.editable||stale()||!value().reason.trim()||
        (!value().remove&&(!value().text.trim()||value().text.trim()===value().before))}>
        {value().remove?p.t('确认移出本版','Confirm removal'):p.t('确认修改原文','Confirm change')}
       </button>
      </div>
     </form>
    </Show>
   </>
  }</Show>
  <p ref={focusAfterSave} class="wf-original-status" role="status" tabIndex={-1}>{status()}</p>
 </section>;
}
