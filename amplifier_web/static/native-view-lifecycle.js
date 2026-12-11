// One fixed native app-restart handshake. No content, commands, storage values,
// credential or service authority crosses this boundary.
export function nativeViewIdentity(browser=globalThis.window){
 const value=browser?.amplifierView;
 if(value===undefined)return null;
 if(!value||Object.keys(value).sort().join(',')!=='id,origin,version'||value.version!==1
  ||!/^[a-f0-9]{32}$/.test(value.id)||value.origin!==browser.location?.origin
  ||browser.top&&browser.top!==browser)throw Error('Native view identity is unavailable.');
 return {version:1,id:value.id,origin:value.origin};
}
const requestPattern=/^[a-f0-9]{32}$/;
const reasons=new Set(['not-ready','unsaved-editor','local-effect','storage-unavailable','preparation-failed','cancelled']);
export function createNativeViewLifecycle({identity,blocked,prepare}){
 let active=null,disposed=false;
 const reply=(viewId,requestId,reason)=>({version:1,viewId,requestId,ready:!reason,...(reason?{reason:reasons.has(reason)?reason:'not-ready'}:{})});
 const current=job=>{try{return !disposed&&active===job&&!job.cancelled&&identity()?.id===job.viewId}catch{return false}};
 return Object.freeze({
  prepareRestart(requestId){
   let viewId;try{viewId=identity()?.id||null}catch{viewId=null}
   if(disposed||!requestPattern.test(requestId)||!viewId)return Promise.resolve(reply(viewId,requestId,'not-ready'));
   if(active)return active.requestId===requestId?active.promise:Promise.resolve(reply(viewId,requestId,'not-ready'));
   const job={viewId,requestId,cancelled:false};active=job;
   job.promise=(async()=>{
    try{
     let reason=blocked();if(reason)return reply(viewId,requestId,reason);
     await prepare();
     if(!current(job))return reply(viewId,requestId,'cancelled');
     reason=blocked();return reply(viewId,requestId,reason);
    }catch{return reply(viewId,requestId,current(job)?'preparation-failed':'cancelled')}
   })();
   return job.promise;
  },
  cancelRestart(requestId){if(active?.requestId===requestId){active.cancelled=true;active=null}},
  dispose(){disposed=true;if(active)active.cancelled=true;active=null},
 });
}

export function installNativeViewLifecycle(browser,options){
 const lifecycle=createNativeViewLifecycle(options);
 const exposed=Object.freeze({version:1,prepareRestart:lifecycle.prepareRestart,cancelRestart:lifecycle.cancelRestart});
 Object.defineProperty(browser,'amplifierViewLifecycle',{configurable:true,value:exposed});
 return()=>{lifecycle.dispose();if(browser.amplifierViewLifecycle===exposed)delete browser.amplifierViewLifecycle};
}
