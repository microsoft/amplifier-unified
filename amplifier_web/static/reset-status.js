// Observe one already-authorized Reset after sign-out, without granting login,
// data access or another operation. Never put this token in a URL.
export const cleanStartKey='amplifier.clean-start.pending.v1';
const fields=['apply','commandId','operationId','token','account','host','client'];
export function cleanStartReference(storage){
 try{
  storage??=globalThis.sessionStorage;
  const text=storage.getItem(cleanStartKey);if(!text)return null;
  if(text.length>4096)throw Error('Invalid receipt');
  const value=JSON.parse(text);
  if(!value||Array.isArray(value)||Object.keys(value).length!==fields.length||fields.some(key=>!Object.hasOwn(value,key))||
   value.apply!==true||!['operationId','token'].every(key=>typeof value[key]==='string'&&/^[a-f0-9]{32}$/.test(value[key]))||
   !['commandId','account','host','client'].every(key=>typeof value[key]==='string'&&value[key].length>0&&value[key].length<=512))throw Error('Invalid receipt');
  return {...value,restored:true};
 }catch{return {unreadable:true,apply:true}}
}
export function saveCleanStartReference(value,storage){
 storage??=globalThis.sessionStorage;
 if(cleanStartReference(storage))throw Error('The earlier Start fresh result must be checked first.');
 const text=JSON.stringify(Object.fromEntries(fields.map(key=>[key,value[key]])));
 storage.setItem(cleanStartKey,text);
 if(storage.getItem(cleanStartKey)!==text||cleanStartReference(storage)?.unreadable)throw Error('Could not save the Reset receipt. Nothing was submitted.');
}
export function clearCleanStartReference(commandId,storage){
 storage??=globalThis.sessionStorage;
 const saved=cleanStartReference(storage);
 if(saved&&saved.commandId!==commandId)throw Error('The saved Reset request changed. Check its result again.');
 storage.removeItem(cleanStartKey);
 if(storage.getItem(cleanStartKey)!==null)throw Error('Could not clear the saved Reset receipt.');
}
export async function readCleanStartCompletion(reference,fetcher=globalThis.fetch){
 if(!reference||reference.unreadable||!/^[a-f0-9]{32}$/.test(reference.operationId)||!/^[a-f0-9]{32}$/.test(reference.token)||
  typeof reference.client!=='string'||!reference.client||reference.client.length>512)return null;
 const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),10000);
 try{
 const response=await fetcher('/api/maintenance/reset-result/'+reference.operationId,{
  method:'GET',credentials:'omit',mode:'same-origin',redirect:'error',cache:'no-store',
  signal:controller.signal,
  headers:{'X-Amplifier-Reset-Token':reference.token,'X-Amplifier-Client':reference.client}});
 if(response.status!==200||Number(response.headers?.get?.('content-length'))>1024){await response.body?.cancel();return null}
 const reader=response.body?.getReader();if(!reader)return null;
 const chunks=[];let size=0;
 try{for(;;){const {done,value}=await reader.read();if(done)break;size+=value.byteLength;if(size>1024){await reader.cancel();return null}chunks.push(value)}}
 finally{reader.releaseLock()}
 const bytes=new Uint8Array(size);let offset=0;for(const chunk of chunks){bytes.set(chunk,offset);offset+=chunk.byteLength}
 const text=new TextDecoder('utf-8',{fatal:true}).decode(bytes);
 let value;try{value=JSON.parse(text)}catch{return null}
 if(!value||Array.isArray(value)||Object.keys(value).length!==3||
  !['scope','phase','operationId'].every(key=>Object.hasOwn(value,key))||value.scope!=='cleanStart'||
  value.operationId!==reference.operationId||!['accepted','ready','unchanged','unknown'].includes(value.phase))return null;
 return value;
 }finally{clearTimeout(timer)}
}
export function mountResetOutcome(element,{storage,read=readCleanStartCompletion}={}){
 const saved=cleanStartReference(storage);if(!saved||!element)return;
 element.hidden=false;
 const doc=element.ownerDocument,message=doc.createElement('p'),button=doc.createElement('button');
 message.setAttribute('role','status');
 message.textContent=saved.unreadable?'The earlier Start fresh receipt could not be read. Its result is unknown; it will not be repeated.':'An earlier Start fresh request has a saved result to check.';
 element.replaceChildren(message);
 if(saved.unreadable)return;
 button.type='button';button.textContent='Check Start fresh result';element.append(button);
 let checking=false;
 button.onclick=async()=>{
  if(checking)return;
  const current=cleanStartReference(storage);
  if(!current||current.unreadable||current.commandId!==saved.commandId||current.token!==saved.token){message.textContent='The saved request changed. Reload this page to check it.';return}
  checking=true;button.disabled=true;message.textContent='Checking Start fresh…';
  try{
   const result=await read(saved);
   const latest=cleanStartReference(storage);
   if(!latest||latest.commandId!==saved.commandId||latest.token!==saved.token){message.textContent='The saved request changed. Reload this page to check it.';return}
   if(result?.operationId===saved.operationId&&result.scope==='cleanStart'&&['ready','unchanged'].includes(result.phase)){
    clearCleanStartReference(saved.commandId,storage);
    message.textContent=result.phase==='ready'?'Start fresh finished. Your chats and files were kept. Sign in to set up your connections again.':'Start fresh did not change settings or access. Sign in to review it again after current work finishes.';button.remove();
   }else message.textContent=result?.phase==='accepted'?'Start fresh is still being checked. It will not be repeated.':'The Start fresh result is still unknown. It will not be repeated.';
  }catch{message.textContent='Could not confirm the Start fresh result. It will not be repeated.'}
  finally{checking=false;button.disabled=false}
 };
}
if(typeof document!=='undefined')mountResetOutcome(document.getElementById('reset-outcome'));
