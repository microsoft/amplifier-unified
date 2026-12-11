// Canonical static proxy, served ONLY by the isolated sandbox listener.
// Protocol: MCP Apps 2026-01-26. No cookies, authentication, fetch or storage.
// The listener's HTTP CSP and Permissions-Policy are the upper authority;
// document metadata cannot loosen them. All live HTML arrives from the parent.
(()=>{
 'use strict';
 const READY='ui/notifications/sandbox-proxy-ready',RESOURCE='ui/notifications/sandbox-resource-ready',NONCE='com.microsoft.amplifier/sandboxNonce';
 const params=new URLSearchParams(location.hash.slice(1)),parentOrigin=params.get('parentOrigin'),nonce=params.get('nonce');
 let parentUrl;
 try{parentUrl=new URL(parentOrigin)}catch{return;}
 if(window.parent===window||parentUrl.origin!==parentOrigin||parentOrigin===location.origin||parentUrl.hostname===location.hostname||!['https:','http:'].includes(parentUrl.protocol)||!nonce||!/^[A-Za-z0-9_-]{16,128}$/.test(nonce))return;
 let loaded=false,closed=false;
 const inner=document.createElement('iframe');
 inner.title='Interactive tool content';
 // Opaque inner origin prevents the untrusted document modifying this relay.
 // The separate-origin outer frame retains allow-same-origin as prescribed.
 inner.setAttribute('sandbox','allow-scripts');
 inner.referrerPolicy='no-referrer';
 document.body.appendChild(inner);
 const protocol=value=>value&&typeof value==='object'&&!Array.isArray(value)&&value.jsonrpc==='2.0'&&(!Object.hasOwn(value,'method')||typeof value.method==='string');
 const relay=event=>{
  if(closed||!protocol(event.data))return;
  const message=event.data;
  if(event.source===window.parent&&event.origin===parentOrigin){
   if(message.method===RESOURCE){
    if(message.id!=null||loaded||message.params?._meta?.[NONCE]!==nonce||typeof message.params?.html!=='string')return;
    // This profile grants no devices/network. Do not reinterpret untrusted
    // requested permission metadata as browser permission or sandbox tokens.
    loaded=true;inner.srcdoc=message.params.html;
   }else if(loaded&&!message.method?.startsWith('ui/notifications/sandbox-')){
    // '*' is necessary only for the exact opaque child WindowProxy, never for
    // the host. Siblings and children cannot select another target here.
    inner.contentWindow.postMessage(message,'*');
   }
  }else if(loaded&&event.source===inner.contentWindow&&event.origin==='null'&&!message.method?.startsWith('ui/notifications/sandbox-')){
   window.parent.postMessage(message,parentOrigin);
  }
 };
 window.addEventListener('message',relay);
 window.addEventListener('pagehide',()=>{closed=true;window.removeEventListener('message',relay)},{once:true});
 window.parent.postMessage({jsonrpc:'2.0',method:READY,params:{_meta:{[NONCE]:nonce}}},parentOrigin);
})();