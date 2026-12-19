import {showFixtureConversation} from './browser-chat-pages.mjs';
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import {fileURLToPath} from 'node:url';
import {chromium,expect} from '@playwright/test';
import assert from 'node:assert/strict';

// Real paired production host and built client assets; verifies Wave 2's
// bounded LRU keep-alive pool across tab switches, chat switches, tab close
// eviction, and primary+inline different-version coexistence in Chromium.
const root=fileURLToPath(new URL('../../',import.meta.url));
const fixture=spawn(process.env.AMPLIFIER_TEST_PYTHON||root+'.venv/bin/python',[root+'tests/fixtures/empty_host_ui_server.py'],{stdio:['ignore','pipe','pipe']});
let browser,page,stdout='',stderr='';
fixture.stderr.on('data',chunk=>stderr+=chunk);
try{
 const url=await new Promise((resolve,reject)=>{
  const timer=setTimeout(()=>reject(Error('Fixture startup timed out: '+stderr)),20000);
  fixture.once('error',error=>{clearTimeout(timer);reject(error)});
  fixture.once('exit',code=>{clearTimeout(timer);reject(Error('Fixture exited '+code+': '+stderr))});
  fixture.stdout.on('data',chunk=>{stdout+=chunk;for(const line of stdout.split('\n')){try{const row=JSON.parse(line);if(row.url){clearTimeout(timer);resolve(row.url)}}catch{}}});
 });
 browser=await chromium.launch({headless:true});
 const context=await browser.newContext({viewport:{width:1440,height:900},extraHTTPHeaders:{Authorization:'Bearer fixture-browser-control-token'}});
 page=await context.newPage();page.setDefaultTimeout(15000);
 const pageErrors=[];
 page.on('pageerror',error=>pageErrors.push(error.message));
 const action=async(name,args={})=>{
  const result=await page.evaluate(([name,args])=>window.amplifier.dispatch(name,args),[name,args]);
  assert.equal(result?.accepted,true,JSON.stringify({name,args,result}));
  return result.result;
 };
 const state=()=>page.evaluate(()=>window.amplifier.getState());
 const primaryView=async()=>{
  const s=await state();
  return (s.canvasWorkspace?.views||[]).find(v=>v.viewId==='primary')||null;
 };

 await page.goto(url);await showFixtureConversation(page,{navPinned:false});
 await action('session.create',{title:'Chat 1'});
 const chat1=(await state()).selectedSessionId;
 await page.getByRole('textbox',{name:'Message Amplifier'}).fill('Create interactive canvases');
 await page.getByRole('button',{name:'Send message',exact:true}).click();
 await expect.poll(async()=>{const s=await state();return (s.sessions.find(x=>x.id===chat1)?.messages||[]).length}).toBeGreaterThan(0);

 // 1. Open HTML Tab A with an interactive button and unsaved input.
 const tabA=await action('canvas.show',{
  kind:'html',title:'Tab A',
  content:'<!doctype html><html><body><h1>Tab A</h1><label>Draft A <input id="draft-a" aria-label="Draft A" /></label><button id="bump-a" type="button" onclick="this.textContent=\'Clicked \'+(+(this.dataset.n||0)+1);this.dataset.n=+(this.dataset.n||0)+1">Bump A</button></body></html>',
 });
 const frameA=page.frameLocator('[data-canvas-view="primary"] iframe.a-canvas-html');
 await frameA.getByLabel('Draft A').waitFor();
 await expect.poll(async()=>(await primaryView())?.quality?.status).toBe('rendered');
 await frameA.getByLabel('Draft A').fill('unsaved-tab-A-input');
 const genA1=(await primaryView()).generation;
 const ridA1=(await primaryView()).renderIdentity;
 await page.evaluate(()=>{window.__frameA=document.querySelector('[data-canvas-view="primary"] iframe.a-canvas-html')});

 // 2. Open HTML Tab B and type unsaved local input inside its iframe.
 const tabB=await action('canvas.show',{
  kind:'html',title:'Tab B',
  content:'<!doctype html><html><body><h1>Tab B</h1><label>Draft B <input id="draft-b" aria-label="Draft B" /></label></body></html>',
 });
 const frameB=page.frameLocator('[data-canvas-view="primary"] iframe.a-canvas-html');
 await frameB.getByLabel('Draft B').waitFor();
 await expect.poll(async()=>(await primaryView())?.quality?.status).toBe('rendered');
 await frameB.getByLabel('Draft B').fill('unsaved-tab-B-input');
 await page.evaluate(()=>{window.__frameB=document.querySelector('[data-canvas-view="primary"] iframe.a-canvas-html')});
 assert.equal(await page.locator('[data-canvas-view="primary"]').count(),1,'Only the active slot exposes data-canvas-view="primary"');
 assert.equal(await page.evaluate(()=>window.__frameA.isConnected&&window.__frameA.closest('.a-canvas-workspace-slot').hidden&&window.__frameA.closest('.a-canvas-workspace-slot').inert),true,'Tab A stays mounted in a hidden/inert pool slot');

 // 3. Switch back to Tab A: exact same DOM iframe, unsaved input intact, client re-confirms rendered quality (no stuck pending!), and canvas.interact works!
 await action('canvas.select',{id:tabA.id});
 await expect(page.frameLocator('[data-canvas-view="primary"] iframe.a-canvas-html').getByLabel('Draft A')).toHaveValue('unsaved-tab-A-input');
 assert.equal(await page.evaluate(()=>window.__frameA===document.querySelector('[data-canvas-view="primary"] iframe.a-canvas-html')),true,'Tab A->B->A reuses exact same DOM iframe');
 await expect.poll(async()=>(await primaryView())?.quality?.status).toBe('rendered');
 await expect.poll(async()=>((await primaryView())?.document?.controls||[]).find(c=>c.label==='Bump A')?.id).toBeTruthy();
 const viewA2=await primaryView();
 assert.ok(viewA2.generation>genA1,'Host command generation advances on rebind');
 assert.equal(viewA2.renderIdentity,ridA1,'renderIdentity stays stable across tab switch');
 await expect(page.locator('#workspace-canvas')).not.toContainText('rendering is pending');
 const bumpControl=(viewA2.document?.controls||[]).find(c=>c.label==='Bump A');
 assert.ok(bumpControl,'Document controls snapshot re-confirmed on tab round-trip');
 await action('canvas.interact',{id:tabA.id,controlId:bumpControl.id,event:'click'});
 await expect(page.frameLocator('[data-canvas-view="primary"] iframe.a-canvas-html').locator('#bump-a')).toHaveText('Clicked 1');

 // 4. Switch to Tab B: exact same DOM iframe and unsaved input intact.
 await action('canvas.select',{id:tabB.id});
 await expect(page.frameLocator('[data-canvas-view="primary"] iframe.a-canvas-html').getByLabel('Draft B')).toHaveValue('unsaved-tab-B-input');
 assert.equal(await page.evaluate(()=>window.__frameB===document.querySelector('[data-canvas-view="primary"] iframe.a-canvas-html')),true,'Tab B reuses exact same DOM iframe');

 // 5. Create Chat 2, open HTML Tab C in Chat 2, then switch back to Chat 1!
 await action('session.create',{title:'Chat 2'});
 const chat2=(await state()).selectedSessionId;
 assert.notEqual(chat2,chat1);
 const tabC=await action('canvas.show',{
  kind:'html',title:'Tab C',
  content:'<!doctype html><html><body><h1>Tab C</h1><label>Draft C <input id="draft-c" aria-label="Draft C" /></label></body></html>',
 });
 await page.frameLocator('[data-canvas-view="primary"] iframe.a-canvas-html').getByLabel('Draft C').fill('unsaved-chat2-input');
 await page.evaluate(()=>{window.__frameC=document.querySelector('[data-canvas-view="primary"] iframe.a-canvas-html')});

 // Return to Chat 1 -> Tab B (and Tab A!) still have exact same DOM iframes & unsaved inputs!
 await action('session.select',{id:chat1});
 await expect(page.frameLocator('[data-canvas-view="primary"] iframe.a-canvas-html').getByLabel('Draft B')).toHaveValue('unsaved-tab-B-input');
 assert.equal(await page.evaluate(()=>window.__frameB===document.querySelector('[data-canvas-view="primary"] iframe.a-canvas-html')),true,'Chat 1->2->1 keeps exact Tab B DOM iframe');
 await action('canvas.select',{id:tabA.id});
 await expect(page.frameLocator('[data-canvas-view="primary"] iframe.a-canvas-html').getByLabel('Draft A')).toHaveValue('unsaved-tab-A-input');
 assert.equal(await page.evaluate(()=>window.__frameA===document.querySelector('[data-canvas-view="primary"] iframe.a-canvas-html')),true,'Chat 1->2->1 keeps exact Tab A DOM iframe');

 // Return to Chat 2 -> Tab C still has exact same DOM iframe & unsaved input!
 await action('session.select',{id:chat2});
 await expect(page.frameLocator('[data-canvas-view="primary"] iframe.a-canvas-html').getByLabel('Draft C')).toHaveValue('unsaved-chat2-input');
 assert.equal(await page.evaluate(()=>window.__frameC===document.querySelector('[data-canvas-view="primary"] iframe.a-canvas-html')),true,'Chat 2->1->2 keeps exact Tab C DOM iframe');

 // 6. Explicit tab close evicts Tab A from the pool; reopening mounts a fresh iframe!
 await action('session.select',{id:chat1});
 await action('canvas.tabClose',{id:tabA.id});
 await expect.poll(()=>page.evaluate(()=>window.__frameA.isConnected)).toBe(false);
 await action('canvas.select',{id:tabA.id});
 await expect(page.frameLocator('[data-canvas-view="primary"] iframe.a-canvas-html').getByLabel('Draft A')).toHaveValue('');
 assert.equal(await page.evaluate(()=>window.__frameA!==document.querySelector('[data-canvas-view="primary"] iframe.a-canvas-html')),true,'Reopening a closed tab mounts a fresh iframe');

 // 7. Primary v2 + Inline v1 coexistence on the same artifact: zero infinite loop, zero page errors!
 await action('canvas.select',{id:tabB.id});
 const tabBMessageId=(await state()).canvasArtifacts.find(r=>r.id===tabB.id)?.messageId;
 assert.ok(tabBMessageId,'Tab B has a published messageId');
 await action('canvas.versions.revise',{id:tabB.id,expectedRevision:1,content:'<!doctype html><html><body><h1>Tab B v2</h1><label>Draft B2 <input aria-label="Draft B2" /></label></body></html>'});
 const viewB1=await primaryView();
 await action('canvas.views.loadVersion',{viewId:'primary',resourceId:tabB.id,resourceRevision:viewB1.resourceRevision,generation:viewB1.generation,version:2,followLatest:true});
 await expect(page.frameLocator('[data-canvas-view="primary"] iframe.a-canvas-html').getByLabel('Draft B2')).toBeVisible();
 await action('canvas.views.inline',{resourceId:tabB.id,version:1,messageId:tabBMessageId,previewId:'inline-b-v1'});
 await page.waitForTimeout(300);
 await expect(page.frameLocator('[data-canvas-view="primary"] iframe.a-canvas-html').getByLabel('Draft B2')).toBeVisible();

 // 8. Five-artifact LRU eviction regression: opening 5 distinct HTML tabs evicts
 // the oldest tab (E1) from the 4-slot pool; returning to E1 with its document
 // route briefly held proves it does NOT inherit old controls or false rendered
 // status before the fresh iframe actually renders!
 const e1=await action('canvas.show',{
  kind:'html',title:'Evict 1',
  content:'<!doctype html><html><body><h1>Evict 1</h1><label>E1 <input aria-label="E1" /></label><button id="ev-btn" type="button">Evict Button</button></body></html>',
 });
 await expect.poll(async()=>(await primaryView())?.quality?.status).toBe('rendered');
 await page.frameLocator('[data-canvas-view="primary"] iframe.a-canvas-html').getByLabel('E1').fill('do-not-inherit');
 const e1Control=(await primaryView()).document?.controls?.find(c=>c.label==='Evict Button');
 assert.ok(e1Control,'E1 published its interactive button');
 await page.evaluate(()=>{window.__frameE1=document.querySelector('[data-canvas-view="primary"] iframe.a-canvas-html')});
 for(const n of [2,3,4,5]){
  await action('canvas.show',{kind:'html',title:`Evict ${n}`,content:`<!doctype html><html><body><h1>Evict ${n}</h1></body></html>`});
  await expect.poll(async()=>(await primaryView())?.quality?.status).toBe('rendered');
 }
 assert.equal(await page.evaluate(()=>window.__frameE1.isConnected),false,'5th interactive HTML view evicts oldest LRU entry E1 from the 4-slot pool');
 // Hold E1's document fetch so we can inspect state BEFORE the fresh iframe loads.
 let releaseDoc;
 const docHeld=new Promise(resolve=>{releaseDoc=resolve});
 let intercepted=false;
 const routeHandler=async route=>{
  if(route.request().url().includes(`/api/canvas/${e1.id}/document`)&&!intercepted){
   intercepted=true;
   await docHeld;
  }
  await route.continue();
 };
 await page.route('**/api/canvas/*/document*',routeHandler);
 await action('canvas.select',{id:e1.id});
 await expect.poll(()=>intercepted).toBe(true);
 const preLoadView=await primaryView();
 assert.notEqual(preLoadView?.quality?.status,'rendered','Evicted artifact must not report rendered before its fresh iframe loads');
 assert.equal(preLoadView?.document,undefined,'Evicted artifact must not expose stale document controls from its destroyed iframe');
 const staleInteract=await page.evaluate(([id,cid])=>window.amplifier.dispatch('canvas.interact',{id,controlId:cid,event:'click'}).catch(e=>({rejected:true,message:e.message})),[e1.id,e1Control.id]);
 assert.ok(staleInteract?.rejected||staleInteract?.accepted===false,'canvas.interact with old control is refused while fresh iframe is loading');
 releaseDoc();
 await expect.poll(async()=>(await primaryView())?.quality?.status).toBe('rendered');
 await page.unroute('**/api/canvas/*/document*',routeHandler);
 await expect(page.frameLocator('[data-canvas-view="primary"] iframe.a-canvas-html').getByLabel('E1')).toHaveValue('');
 assert.equal(await page.evaluate(()=>window.__frameE1!==document.querySelector('[data-canvas-view="primary"] iframe.a-canvas-html')),true,'Evicted artifact mounts a fresh iframe on return');

 // 9. Fable B5: Two back-to-back HTML canvas.show calls without waiting for the
 // first to render (simulating two tool calls in one agent turn), then selecting
 // the first -> must self-heal and render cleanly (never stuck blank!).
 for(let round=0;round<3;round++){
  const [b1,b2]=await page.evaluate(async r=>{
   const first=await window.amplifier.dispatch('canvas.show',{kind:'html',title:`Rapid A ${r}`,content:`<!doctype html><html><body><h1>Rapid A ${r}</h1><button id="ra-${r}" type="button">Rapid Action ${r}</button></body></html>`});
   const second=await window.amplifier.dispatch('canvas.show',{kind:'html',title:`Rapid B ${r}`,content:`<!doctype html><html><body><h1>Rapid B ${r}</h1></body></html>`});
   return [first.result,second.result];
  },round);
  await expect(page.frameLocator('[data-canvas-view="primary"] iframe.a-canvas-html').getByRole('heading',{name:`Rapid B ${round}`})).toBeVisible();
  await action('canvas.select',{id:b1.id});
  await expect(page.frameLocator('[data-canvas-view="primary"] iframe.a-canvas-html').getByRole('heading',{name:`Rapid A ${round}`})).toBeVisible();
  await expect.poll(async()=>(await primaryView())?.quality?.status).toBe('rendered');
  await expect.poll(async()=>((await primaryView())?.document?.controls||[]).find(c=>c.label===`Rapid Action ${round}`)?.id).toBeTruthy();
 }

 // 10. Astra P1: Fetch P1's initial /document HTTP 200 BEFORE switching to P2,
 // hold fulfillment until AFTER P2 opens so P1 genuinely finishes loading while
 // parked (display:none, zero visible rects -> skipped initial snapshot), then
 // return to P1 -> controls MUST become available with zero user interaction!
 let releaseP1,p1Fetched=false;
 const p1Held=new Promise(resolve=>{releaseP1=resolve});
 const p1Route=async route=>{
  if(!p1Fetched){
   p1Fetched=true;
   const response=await route.fetch();
   assert.equal(response.status(),200,'P1 initial /document fetched 200 before switch');
   await p1Held;
   await route.fulfill({response});
   return;
  }
  await route.continue();
 };
 await page.route('**/api/canvas/*/document*',p1Route);
 const p1=await action('canvas.show',{
  kind:'html',title:'Parked Finish 1',
  content:'<!doctype html><html><body><h1>Parked Finish 1</h1><button id="pf-btn" type="button" onclick="this.textContent=\'Parked Clicked\'">Parked Action</button></body></html>',
 });
 await expect.poll(()=>p1Fetched).toBe(true);
 const p2=await action('canvas.show',{
  kind:'html',title:'Parked Finish 2',
  content:'<!doctype html><html><body><h1>Parked Finish 2</h1></body></html>',
 });
 await expect(page.frameLocator('[data-canvas-view="primary"] iframe.a-canvas-html').getByRole('heading',{name:'Parked Finish 2'})).toBeVisible();
 // Release P1's 200 HTML response while P1 is parked (display:none), let it load and report ready in the hidden slot.
 releaseP1();
 await page.waitForTimeout(300);
 await page.unroute('**/api/canvas/*/document*',p1Route);
 // Now return to P1 with zero user interaction inside P1 -> controls must appear and canvas.interact must click it!
 await action('canvas.select',{id:p1.id});
 await expect(page.frameLocator('[data-canvas-view="primary"] iframe.a-canvas-html').getByRole('heading',{name:'Parked Finish 1'})).toBeVisible();
 await expect.poll(async()=>(await primaryView())?.quality?.status).toBe('rendered');
 await expect.poll(async()=>((await primaryView())?.document?.controls||[]).find(c=>c.label==='Parked Action')?.id).toBeTruthy();
 const pfControl=((await primaryView())?.document?.controls||[]).find(c=>c.label==='Parked Action');
 await action('canvas.interact',{id:p1.id,controlId:pfControl.id,event:'click'});
 await expect(page.frameLocator('[data-canvas-view="primary"] iframe.a-canvas-html').locator('#pf-btn')).toHaveText('Parked Clicked');

 assert.deepEqual(pageErrors,[],'Zero uncaught page errors throughout keep-alive, inline coexistence, LRU eviction, rapid back-to-back show, and parked-load resume');
 console.log(JSON.stringify({test:'canvas-keepalive',status:'passed',checks:['tab-switch-keepalive','chat-switch-keepalive','tab-close-eviction','primary-v2-inline-v1-coexistence','five-artifact-lru-eviction-clean-remount','back-to-back-show-self-heal','parked-load-snapshot-refresh']}));
}finally{
 await browser?.close();
 fixture.kill('SIGTERM');
 await Promise.race([once(fixture,'exit').catch(()=>{}),new Promise(resolve=>setTimeout(resolve,3000))]);
}
