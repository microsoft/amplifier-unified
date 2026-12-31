import {spawn} from 'node:child_process';
import {showFixtureConversation} from './browser-chat-pages.mjs';
import {once} from 'node:events';
import {mkdir,writeFile} from 'node:fs/promises';
import {fileURLToPath} from 'node:url';
import {join} from 'node:path';
import assert from 'node:assert/strict';
import {chromium,expect} from '@playwright/test';

// Run after building this exact source, in an owned isolated test environment.
const root=fileURLToPath(new URL('../../',import.meta.url));
const output=process.env.AMPLIFIER_TEST_ARTIFACTS;
if(!output)throw Error('AMPLIFIER_TEST_ARTIFACTS must name an owned evidence directory');
await mkdir(output,{recursive:true});
const fixture=spawn(process.env.AMPLIFIER_TEST_PYTHON||root+'.venv/bin/python',
 [root+'tests/fixtures/approval_layout_ui_server.py'],{stdio:['ignore','pipe','pipe']});
let browser,page,logs='',failure;
const results=[];
fixture.stderr.on('data',chunk=>logs+=chunk);
const unwrap=raw=>raw?.action==='shell.command'?(raw.args.command||raw.args):raw;
// Each pending request is its own row of the transcript. Every row must share
// the column of the composer's visible surface.
const columnMatches=({approvals,composer})=>approvals.length>0&&approvals.every(card=>
 Math.abs(card.x-composer.x)<=1&&Math.abs(card.width-composer.width)<=1);
const near=(a,b)=>Math.abs(a-b)<=0.5;
const sameGeometry=(a,b)=>typeof a==='number'&&typeof b==='number'?near(a,b)
 :a&&b&&typeof a==='object'&&typeof b==='object'
  ?Object.keys(a).length===Object.keys(b).length&&Object.keys(a).every(key=>sameGeometry(a[key],b[key])):a===b;
// Independent fixture expectations, not the product's fitPanels calculation.
// Equal approval/composer widths alone also accept a stale docked mobile nav.
const layoutMatches=(s,e)=>{
 const narrow=e.width<=900,navigationNarrow=e.width<=640,right=box=>box.x+box.width,gap=s.panelGap;
 if(!Number.isFinite(gap)||gap<0)return false;
 if(s.viewport.width!==e.width||s.viewport.height!==e.height||s.scheme!==e.scheme
  ||s.narrow!==narrow||s.navigationNarrow!==navigationNarrow||s.canvasOpen!==!!e.canvasOpen||s.canvasOverlay
  ||!near(s.workspace.x,0)||!near(s.workspace.width,e.width))return false;
 if(navigationNarrow){
  if(s.nav.docked||!s.nav.hidden||!s.nav.inert||s.nav.rendered||!near(s.chat.x,0)||!near(s.chat.width,e.width))return false;
 }else if(!s.nav.docked||s.nav.hidden||s.nav.inert||!s.nav.rendered
  ||!near(s.nav.bounds.x,0)||!near(s.nav.bounds.width,e.navWidth)||!near(s.chat.x,right(s.nav.bounds)+gap))return false;
 if(e.canvasOpen){
  if(!s.canvas.rendered||s.canvas.hidden||!near(s.canvas.bounds.x,right(s.chat)+gap)||!near(right(s.canvas.bounds),e.width))return false;
 }else if(s.canvas.rendered||!near(right(s.chat),e.width))return false;
 if(e.chatWidth!==undefined&&!near(s.chat.width,e.chatWidth))return false;
 // This browser's default chat width is 960px, less the edges of a narrower
 // transcript. The transcript and the composer each keep one scrollbar gutter
 // beside that column. A request is no longer a capped card above the composer,
 // so its height has no share-of-viewport limit.
 const edge=s.transcript.width<=520?14:24,column=Math.min(960,s.transcript.width-edge*2),
  width=column-s.transcript.gutter,x=s.chatContent.x+(s.chatContent.width-column)/2;
 return columnMatches(s)&&[...s.approvals,s.composer].every(box=>near(box.x,x)&&near(box.width,width))
  &&s.approvals.every(box=>box.height>0)&&s.requests.every(ids=>ids.length===1);
};
try{
 const ready=await new Promise((resolve,reject)=>{
  let text='';const timer=setTimeout(()=>reject(Error('Approval fixture startup timed out')),20000);
  fixture.once('error',error=>{clearTimeout(timer);reject(error)});
  fixture.once('exit',code=>{clearTimeout(timer);reject(Error('Approval fixture exited '+code))});
  fixture.stdout.on('data',chunk=>{text+=chunk;for(const line of text.split('\n'))try{
   const value=JSON.parse(line);if(value.url){clearTimeout(timer);resolve(value)}
  }catch{}});
 });
 browser=await chromium.launch({headless:true,args:process.env.DTU_CHROMIUM_SINGLE_PROCESS==='1'?['--no-zygote','--single-process','--disable-gpu']:[]});
 page=await browser.newPage({viewport:{width:1600,height:1000},extraHTTPHeaders:{Authorization:'Bearer fixture-browser-control-token'}});
 page.setDefaultTimeout(8000);
 const errors=[],responses=[];
 page.on('pageerror',error=>errors.push(error.message));
 page.on('request',request=>{
  if(request.method()==='POST'&&request.url().endsWith('/api/actions')){
   const body=unwrap(request.postDataJSON());if(body?.action==='approval.respond')responses.push(body);
  }
 });
 const act=(action,args)=>page.evaluate(([action,args])=>window.amplifier.dispatch(action,args),[action,args]);
 const patch=values=>act('view.update',{patch:values});
 const check=()=>page.request.get(ready.url+'/fixture/check').then(response=>{assert.equal(response.ok(),true);return response.json()});
 const cards=page.locator('[data-part=approvals]'),pane=page.locator('[data-part=messages]');
 const geometry=()=>page.evaluate(()=>{
  const rect=el=>{const r=el.getBoundingClientRect();return {x:r.x,y:r.y,width:r.width,height:r.height}};
  const workspace=document.querySelector('[data-part=workspace]'),nav=document.querySelector('#workspace-navigation'),
   canvas=document.querySelector('#workspace-canvas'),cards=[...document.querySelectorAll('[data-part=approvals]')],
   pane=document.querySelector('[data-part=messages]'),p=pane.getBoundingClientRect(),paneStyle=getComputedStyle(pane),
   chat=document.querySelector('[data-part=conversation]'),chatBox=chat.getBoundingClientRect(),chatStyle=getComputedStyle(chat),
   left=parseFloat(chatStyle.borderLeftWidth)+parseFloat(chatStyle.paddingLeft),right=parseFloat(chatStyle.borderRightWidth)+parseFloat(chatStyle.paddingRight);
  // The transcript is the scroll container of every request. Its client box,
  // without the scrollbar gutter, is what a control must stay inside.
  const clip={left:p.left+pane.clientLeft,top:p.top+pane.clientTop,right:p.left+pane.clientLeft+pane.clientWidth,bottom:p.top+pane.clientTop+pane.clientHeight};
  return {viewport:{width:innerWidth,height:innerHeight},scheme:document.querySelector('#amp-one').dataset.themeScheme,
   panelGap:parseFloat(getComputedStyle(workspace).columnGap),
   narrow:workspace.dataset.narrow==='true',navigationNarrow:workspace.dataset.navigationNarrow==='true',canvasOpen:workspace.dataset.canvasOpen==='true',canvasOverlay:workspace.dataset.canvasOverlay==='true',
   workspace:rect(workspace),nav:{docked:nav.dataset.docked==='true',hidden:nav.hidden,inert:nav.inert,rendered:!!nav.getClientRects().length,bounds:rect(nav)},
   canvas:{hidden:!canvas||canvas.hidden,rendered:!!canvas?.getClientRects().length,bounds:canvas?rect(canvas):null},
   approvals:cards.map(rect),requests:cards.map(card=>[...card.querySelectorAll('[data-approval-id]')].map(node=>node.dataset.approvalId)),
   composer:rect(document.querySelector('[data-part=composer-surface]')),chat:rect(chat),
   chatContent:{x:chatBox.x+left,width:chatBox.width-left-right},
   transcript:{x:clip.left,y:clip.top,width:pane.clientWidth,height:pane.clientHeight,scrollTop:pane.scrollTop,
    gutter:pane.offsetWidth-pane.clientWidth-Math.round(parseFloat(paneStyle.borderLeftWidth)+parseFloat(paneStyle.borderRightWidth))},
   controls:cards.flatMap(card=>[...card.querySelectorAll('button[data-action="approval.respond"]')]).map(button=>{
    const r=button.getBoundingClientRect(),hit=document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);
    return {id:button.closest('[data-approval-id]').dataset.approvalId,label:button.textContent.trim(),bounds:rect(button),focused:document.activeElement===button,
     reachable:r.width>0&&r.height>0&&r.left>=clip.left&&r.right<=clip.right+1&&r.top>=clip.top&&r.bottom<=clip.bottom+1
      &&r.left>=0&&r.right<=innerWidth&&r.top>=0&&r.bottom<=innerHeight&&button.contains(hit)};
   })};
 });
 const settledLayout=async(expected,label)=>{
  let previous,current,stable=0;
  try{
   await expect.poll(async()=>{
    current=await geometry();
    stable=layoutMatches(current,expected)?(previous&&sameGeometry(previous,current)?stable+1:1):0;
    previous=current;return stable>=3;
   },{message:label+': expected responsive state and three stable samples',timeout:5000,intervals:[16,32,50]}).toBe(true);
  }catch(error){results.push({label,status:'failed',expected,lastSample:current});throw error}
  return current;
 };
 const capture=async(record,phase)=>{
  const evidence={file:record.label+'-'+phase+'.png',status:'incomplete',before:await settledLayout(record.expected,record.label+'-'+phase)};
  record.phases[phase]=evidence;
  await page.screenshot({path:join(output,evidence.file)});
  evidence.after=await geometry();
  // Never retry a mismatching capture into a pass: preserve both samples.
  assert.ok(layoutMatches(evidence.after,record.expected),record.label+': screenshot responsive state');
  assert.ok(sameGeometry(evidence.before,evidence.after),record.label+': geometry changed during '+phase+' screenshot');
  if(phase==='actions'){
   const controls=evidence.after.controls.filter(button=>button.id===ready.grant);
   assert.deepEqual(controls.map(button=>button.label),['Allow','Deny']);
   assert.ok(controls.every(button=>button.reachable)&&controls[1].focused,record.label+': captured actions fully reachable');
  }else{
   const first=evidence.after.approvals[0],view=evidence.after.transcript;
   assert.ok(first.y>=view.y-1&&first.y<view.y+view.height,record.label+': captured top of content');
  }
  evidence.status='passed';
 };
 const visibleControl=async button=>{
  await expect(button).toBeFocused();
  await expect.poll(()=>button.evaluate(element=>{
   const r=element.getBoundingClientRect(),pane=element.closest('[data-part=messages]'),c=pane.getBoundingClientRect();
   const hit=document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);
   return r.width>0&&r.height>0&&r.left>=c.left+pane.clientLeft&&r.right<=c.left+pane.clientLeft+pane.clientWidth+1
    &&r.top>=c.top+pane.clientTop&&r.bottom<=c.top+pane.clientTop+pane.clientHeight+1
    &&r.left>=0&&r.right<=innerWidth&&r.top>=0&&r.bottom<=innerHeight&&element.contains(hit);
  })).toBe(true);
 };
 const probe=async(label,expected)=>{
  const record={label,status:'incomplete',expected,phases:{}};results.push(record);
  const bounds=await settledLayout(expected,label);
  assert.ok(bounds.approvals.every(card=>card.x>=bounds.chat.x&&card.x+card.width<=bounds.chat.x+bounds.chat.width+1),label+': within conversation');
  assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),label+': no page overflow');
  assert.ok(await cards.evaluateAll(nodes=>nodes.every(el=>el.scrollWidth<=el.clientWidth+1)),label+': no approval overflow');
  // A long request shows a capped preview. Its full text is one keyboard step
  // away, reflows in the column and ends inside the transcript's scroll area.
  for(const identity of ['layout-object','layout-string']){
   const approval=page.locator(`[data-approval-id="${identity}"]`);
   const toggle=approval.locator('[data-part=approval-toggle-full]');
   const preview=approval.locator('[data-part=approval-details-preview]');
   await expect(approval.locator('[data-part=approval-truncation-notice]')).toContainText('Show full request before deciding');
   await expect(toggle).toHaveAttribute('aria-expanded','false');
   await expect(preview).toBeVisible();await expect(preview).not.toContainText('DETAILS END');
   assert.ok(await preview.evaluate(el=>el.scrollWidth<=el.clientWidth+1),label+': long preview tokens reflow');
   await toggle.focus();await page.keyboard.press('Enter');
   await expect(toggle).toHaveAttribute('aria-expanded','true');
   const details=approval.locator('[data-part=approval-full-details]');
   await expect(details).toContainText('Review item 11:');await expect(details).toContainText('DETAILS END');
   assert.ok(await details.evaluate(el=>el.scrollWidth<=el.clientWidth+1),label+': long detail tokens reflow');
   assert.ok(await approval.evaluate(el=>el.scrollWidth<=el.clientWidth+1&&document.documentElement.scrollWidth<=innerWidth+1),label+': no expanded overflow');
   assert.ok(await details.evaluate(el=>{
    el.scrollIntoView({block:'end'});
    const text=el.firstChild,start=text.textContent.lastIndexOf('DETAILS END'),range=document.createRange();
    range.setStart(text,start);range.setEnd(text,start+'DETAILS END'.length);
    const r=range.getBoundingClientRect(),pane=el.closest('[data-part=messages]'),c=pane.getBoundingClientRect();
    return r.height>0&&r.top>=c.top+pane.clientTop-1&&r.bottom<=c.top+pane.clientTop+pane.clientHeight+1;
   }),label+': end of the full request reachable');
   await toggle.focus();await page.keyboard.press('Enter');
   await expect(toggle).toHaveAttribute('aria-expanded','false');
  }
  // Focus and Tab must reveal both actions, not just create off-screen DOM nodes.
  // Never activate a permission response, including the synthetic one.
  let firstStop;
  const identities=['layout-object','layout-string',ready.grant];
  for(const [index,identity] of identities.entries()){
   const approval=page.locator(`[data-approval-id="${identity}"]`);
   const note=approval.getByRole('textbox',{name:'Note to Amplifier (optional)',exact:true});
   const allow=approval.getByRole('button',{name:'Allow',exact:true}),deny=approval.getByRole('button',{name:'Deny',exact:true});
   if(index===0)await note.focus();
   else{
    const previous=page.locator(`[data-approval-id="${identities[index-1]}"]`);
    const previousAccess=previous.getByRole('button',{name:'Access settings',exact:true});
    await page.keyboard.press('Tab');
    if(await previousAccess.count())await visibleControl(previousAccess),await page.keyboard.press('Tab');
    // A long request puts its two reading controls before the note. Require
    // those exact stops, never skip an arbitrary focused control.
    const reading=approval.locator('[data-part=approval-request-controls] button');
    if(identity!==ready.grant){
     await expect(reading).toHaveCount(2);
     for(const control of await reading.all())await visibleControl(control),await page.keyboard.press('Tab');
    }else await expect(reading).toHaveCount(0);
   }
   // The optional note is an exact reading/editing stop before the actions.
   // Keep it empty and verify both directions without dispatching a decision.
   await expect(note).toBeFocused();await expect(note).toHaveValue('');
   if(index===0)firstStop=await pane.evaluate(el=>el.scrollTop);
   await page.keyboard.press('Tab');await visibleControl(allow);
   await page.keyboard.press('Shift+Tab');await expect(note).toBeFocused();
   await page.keyboard.press('Tab');
   await visibleControl(allow);
   await page.keyboard.press('Tab');await visibleControl(deny);
   await page.keyboard.press('Shift+Tab');await visibleControl(allow);
   await page.keyboard.press('Tab');await visibleControl(deny);
  }
  assert.ok(await pane.evaluate((el,first)=>el.scrollTop>first,firstStop),label+': lower requests reachable by keyboard');
  await capture(record,'actions');
  await cards.first().evaluate(el=>{document.activeElement?.blur();el.scrollIntoView({block:'start'})});
  await capture(record,'content');
  record.status='passed';
 };
 await page.goto(ready.url);await showFixtureConversation(page);await patch({navPinned:true});
 await expect(cards).toHaveCount(3);await expect(page.locator('[data-approval-id]')).toHaveCount(3);
 for(const index of [0,1,2])await expect(cards.nth(index)).toBeVisible();
 const before=await check();
 await probe('desktop-light',{width:1600,height:1000,scheme:'light',navWidth:240});
 // Negative control stretches the requests across the conversation, as the old
 // full-width card was. A rendered check that also accepts this state cannot
 // protect the reported regression.
 const stretched=await page.addStyleTag({content:'#amp-one .a-messages{padding-inline:18px!important}#amp-one .a-messages>.a-approvals{max-width:none!important}'});
 try{
  await expect(pane).toHaveCSS('padding-left','18px');
  for(const index of [0,1,2])await expect(cards.nth(index)).toHaveCSS('max-width','none');
  const bounds=await geometry();assert.equal(columnMatches(bounds),false,'Requests stretched across the conversation must be rejected');
  assert.ok(bounds.approvals.every(card=>card.width>bounds.composer.width+100),'Negative control must actually stretch on desktop');
  results.push({label:'stretched-requests-negative-control',status:'rejected',...bounds});
 }finally{await stretched.evaluate(el=>el.remove())}
 let navWidth=240;
 for(const scheme of ['light','dark']){
  await patch({scheme});
  for(const {width,height,suffix=''} of [{width:1600,height:1000},{width:390,height:844},{width:320,height:568},{width:900,height:480},
   // Repeat desktop -> mobile; never hide navigation manually to make it pass.
   {width:390,height:844,suffix:'-return'}]){
   await page.setViewportSize({width,height});await probe(`${scheme}-${width}x${height}${suffix}`,{width,height,scheme,navWidth});
  }
  // A narrow conversation inside a wide desktop must use container gutters.
  await page.setViewportSize({width:1600,height:1000});
  await settledLayout({width:1600,height:1000,scheme,navWidth},scheme+'-before-canvas');
  await act('canvas.show',{kind:'text',title:'Layout fixture',content:'Synthetic split-pane content'});
  await settledLayout({width:1600,height:1000,scheme,navWidth,canvasOpen:true},scheme+'-before-resize');
  const separator=page.getByRole('separator',{name:'Resize canvas'});
  await separator.focus();await page.keyboard.press('End');
  navWidth=216; // Canvas End preserves the minimum docked navigation width.
  await probe(scheme+'-split-360',{width:1600,height:1000,scheme,navWidth,canvasOpen:true,chatWidth:360});
  await act('canvas.close',{});
 }
 await page.reload();await expect(page.locator('[data-approval-id]')).toHaveCount(3);
 const after=await check();
 assert.deepEqual(after,before,'Resize, keyboard inspection and reload must preserve approvals/grants');
 assert.deepEqual(responses,[],'Layout inspection must never dispatch approval.respond');
 assert.deepEqual(errors,[],'No browser exceptions');
 console.log('PASS: approval reading column, long details, keyboard-visible actions, desktop/narrow/short/split layouts, light/dark, stretched-requests negative control, pending state retained.');
}catch(error){failure=error;console.error(error.stack);console.error(logs)}
finally{
 await browser?.close();
 if(fixture.exitCode===null&&fixture.signalCode===null&&fixture.pid){
  const exited=once(fixture,'exit');fixture.kill('SIGTERM');const timer=setTimeout(()=>fixture.kill('SIGKILL'),5000);
  try{await exited}finally{clearTimeout(timer)}
 }
 if(fixture.pid&&(fixture.exitCode!==0||fixture.signalCode))failure||=Error(`Fixture cleanup failed: ${fixture.exitCode} ${fixture.signalCode}`);
 await writeFile(join(output,'approval-layout-result.json'),JSON.stringify({status:failure?'failed':'passed',results,error:failure?.stack??null,fixtureLog:logs},null,2)+'\n');
}
if(failure)process.exitCode=1;
