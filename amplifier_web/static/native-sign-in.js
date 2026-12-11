import {nativeViewIdentity,installNativeViewLifecycle} from './native-view-lifecycle.js';

// Authored sign-in pages contain no private workspace readers. They can close
// without a connection; only current input/submission belongs to this document.
export function mountNativeSignIn(browser,doc){
 let identity;try{identity=nativeViewIdentity(browser)}catch{return ()=>{}}
 if(!identity)return ()=>{};
 const form=doc.querySelector('form');
 let submitting=false;
 const submitted=()=>{submitting=true};
 form?.addEventListener('submit',submitted);
 const remove=installNativeViewLifecycle(browser,{identity:()=>nativeViewIdentity(browser),prepare:()=>{},blocked:()=>{
  if(submitting)return 'local-effect';
  if(form?.id==='browser-entry'){
   const ticket=/^[A-Za-z0-9_-]{43}$/,fragment=new URLSearchParams((browser.location.hash||'').slice(1));
   if(ticket.test(form.elements.ticket.value)||fragment.size===1&&ticket.test(fragment.get('ticket')||''))return 'local-effect';
  }
  if(form&&[...form.elements].some(input=>input.type==='password'&&input.value))return 'unsaved-editor';
  return null;
 }});
 return()=>{remove();form?.removeEventListener('submit',submitted)};
}
if(typeof window!=='undefined'&&typeof document!=='undefined')mountNativeSignIn(window,document);
