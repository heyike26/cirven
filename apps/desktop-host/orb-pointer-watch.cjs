'use strict';

const {setTimeout: delay}=require('node:timers/promises');

const SCHEMA='eeas.orb-pointer-watch.v1';
const ACTIVE_LEASE='ORB_POINTER_WATCH_ACTIVE';
const HANDOFF_MS=1000;
const BACKOFF_MS=[30,70,150,250];
const validId=value=>typeof value==='string'&&/^[a-f0-9]{32}$/.test(value);
const fault=(name,message)=>Object.assign(new Error(message),{name});
const protocol=message=>fault('PointerWatchProtocolError',message);

function createOrbPointerWatch({openStream,isClosing=()=>false,onDiagnostic=()=>{}}){
  if(typeof openStream!=='function')throw new Error('Owned pointer stream is required');
  let retiredUntil=0;
  return function watchOutside({onReady,onOutside,onError}){
    if(![onReady,onOutside,onError].every(fn=>typeof fn==='function'))throw new Error('Pointer watch callbacks are required');
    const abort=new AbortController(),handoffDeadline=retiredUntil;
    let stopped=false,requested=false,reader,ready=false,identity,lease;
    const stop=(retiring=false)=>{
      if(stopped)return;
      stopped=true;
      if(retiring&&requested)retiredUntil=performance.now()+HANDOFF_MS;
      clearTimeout(deadline);clearTimeout(lease);abort.abort();void reader?.cancel().catch(()=>{});
    };
    const fail=error=>{if(stopped)return;stop();if(isClosing())return;onDiagnostic(error);onError(error);};
    const deadline=setTimeout(()=>fail(fault('PointerWatchReadinessTimeout','Pointer watch readiness timed out')),2000);
    deadline.unref?.();

    async function open(){
      for(let attempt=0;!stopped&&!isClosing();attempt++){
        requested=true;
        const response=await openStream(abort.signal);
        if(stopped||isClosing()){void response.body?.cancel().catch(()=>{});return null;}
        if(response.status!==409)return response;
        const problem=await response.json().catch(()=>null);
        if(stopped||isClosing())return null;
        if(problem?.detail?.code!==ACTIVE_LEASE)throw fault('PointerWatchRejected','Pointer watch request rejected');
        const pause=BACKOFF_MS[attempt];
        // Only a preceding local cancellation or valid terminal event can
        // authorize waiting for the API to acknowledge its old hook cleanup.
        if(pause===undefined||performance.now()+pause>=handoffDeadline)
          throw fault('PointerWatchLeaseBusy','Pointer watch lease is still active');
        await delay(pause,undefined,{signal:abort.signal});
      }
      return null;
    }

    void (async()=>{
      const response=await open();
      if(!response||stopped||isClosing()){
        void response?.body?.cancel().catch(()=>{});
        return stop();
      }
      if(!response.ok||!response.headers.get('content-type')?.startsWith('application/x-ndjson'))
        throw fault('PointerWatchRejected','Pointer watch stream unavailable');
      reader=response.body?.getReader();if(!reader)throw protocol('Pointer watch body unavailable');
      const decoder=new TextDecoder('utf-8',{fatal:true});let buffer='';
      while(!stopped){
        const chunk=await reader.read();if(stopped)return;
        buffer+=decoder.decode(chunk.value??new Uint8Array(),{stream:!chunk.done});
        if(buffer.length>4096)throw protocol('Pointer watch message exceeded its bound');
        for(let index;(index=buffer.indexOf('\n'))>=0;){
          const line=buffer.slice(0,index);buffer=buffer.slice(index+1);if(!line.trim())continue;
          const value=JSON.parse(line);
          if(!value||value.schema!==SCHEMA||!validId(value.watch_id)||!validId(value.host_generation)||value.sequence!==(ready?1:0))
            throw protocol('Pointer watch identity changed');
          if(!ready){
            if(value.kind==='UNAVAILABLE')throw fault('PointerWatchStartupUnavailable','Pointer watch could not start');
            if(value.kind!=='READY'||value.lease_ms!==60000)throw protocol('Pointer watch did not become ready');
            identity=[value.watch_id,value.host_generation];ready=true;clearTimeout(deadline);
            lease=setTimeout(()=>{if(stopped)return;stop(true);if(!isClosing())onOutside();},65000);
            lease.unref?.();onReady();
          }else{
            if(value.watch_id!==identity[0]||value.host_generation!==identity[1])throw protocol('Pointer watch lifetime changed');
            if(value.kind==='UNAVAILABLE')throw fault('PointerWatchUnavailable','Pointer watch became unavailable');
            if(!['OUTSIDE_POINTER_DOWN','EXPIRED'].includes(value.kind))throw protocol('Unknown pointer watch event');
            stop(true);if(!isClosing())onOutside();return;
          }
        }
        if(chunk.done)throw protocol('Pointer watch ended without a terminal event');
      }
    })().catch(fail);
    return ()=>stop(true);
  };
}

module.exports={createOrbPointerWatch};
