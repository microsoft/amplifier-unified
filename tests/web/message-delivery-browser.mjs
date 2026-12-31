import {fixturePython} from './fixture-python.mjs';
import {showFixtureConversation} from './browser-chat-pages.mjs';
import './composer-test-helpers.mjs';
import {startFixture} from './fixture-readiness.mjs';
import {finishFixture} from './fixture-lifecycle.mjs';
import {existsSync,statSync} from 'node:fs';
import {mkdir,writeFile} from 'node:fs/promises';
import {fileURLToPath} from 'node:url';
import assert from 'node:assert/strict';
import {chromium,expect} from '@playwright/test';

const {base,stop}=await startFixture({
 command:fixturePython(fileURLToPath(new URL('../../.venv/bin/python',import.meta.url))),
 args:[...(process.env.AMPLIFIER_TEST_INSTALLED_PACKAGE?['-I','-B','-u']:[]),fileURLToPath(new URL('../../tests/fixtures/message_delivery_ui_server.py',import.meta.url))],
 env:process.env,tag:'message-delivery-ui',name:'Message delivery',
});
let browser,originalError;
try{
 browser=await chromium.launch({headless:true});
 const context=await browser.newContext({viewport:{width:1280,height:900},extraHTTPHeaders:{Authorization:'Bearer fixture-browser-control-token'}});
 const page=await context.newPage(),errors=[];page.on('pageerror',error=>errors.push(error.message));
 const inputActions=[];
 page.on('request',request=>{
  if(new URL(request.url()).pathname!=='/api/actions'||request.method()!=='POST')return;
  const action=request.postDataJSON()?.action;
  if(action==='conversation.send'||action==='conversation.retry')inputActions.push(action);
 });
 const artifacts=process.env.AMPLIFIER_TEST_ARTIFACTS||(existsSync('/artifacts')&&statSync('/artifacts').isDirectory()?'/artifacts':null);
 if(artifacts)await mkdir(artifacts,{recursive:true});
 const screenshot=async name=>{if(artifacts)await page.screenshot({path:`${artifacts}/${name}.png`})};
 const isActionResponse=(response,action)=>{const request=response.request();return new URL(request.url()).pathname==='/api/actions'&&request.method()==='POST'&&request.postDataJSON()?.action===action};
 // Observe the real service's automatic passive check; do not suppress it or
 // replace its response merely to preserve the former manual-check sequence.
 const automaticCheck=page.waitForResponse(response=>isActionResponse(response,'conversation.delivery'));
 await page.goto(base);await showFixtureConversation(page);
 const original=page.locator('.a-user').filter({hasText:'Recover this synthetic message with its attachment.'});
 await expect(original).toHaveCount(1);
 const composer=page.getByRole('textbox',{name:'Message Amplifier'});
 await composer.fill('Preserve my next unsent thought');
 assert.equal(await page.evaluate(()=>JSON.parse(sessionStorage.getItem('amplifier.messageOutbox.v1')||'[]').length),0,'Recovery works without a local outbox');
 const inspect=async()=>{
  const response=await page.request.get(base+'/fixture');
  assert.equal(response.ok(),true);return response.json();
 };
 const checked=await automaticCheck,checkRequest=checked.request().postDataJSON(),checkReceipt=await checked.json();
 const sessionId=await page.evaluate(()=>window.amplifier.getState().selectedSessionId);
 const savedInput=async()=>page.evaluate(sessionId=>{
  const state=window.amplifier.getState();
  if(state.selectedSessionId!==sessionId)throw Error('Original fixture selection changed');
  return state.sessions.find(s=>s.id===sessionId)?.messages.find(m=>m.role==='user'&&m.inputId==='original-fixture-input');
 },sessionId);
 const initial=await savedInput();
 assert.equal(checkRequest.args.sessionId,sessionId);assert.equal(checkRequest.args.inputId,'original-fixture-input');
 assert.equal(checkReceipt.accepted,true);assert.equal(checkReceipt.result.sessionId,sessionId);assert.equal(checkReceipt.result.inputId,'original-fixture-input');assert.equal(checkReceipt.result.delivery,'unknown');
 await expect(original.getByText(/Delivery is still uncertain/)).toBeVisible();
 const passive=await inspect();assert.ok(passive.checked.includes('original-fixture-input'));assert.deepEqual(passive.sent,[]);assert.deepEqual(passive.retried,[]);
 await original.getByRole('button',{name:'Send again',exact:true}).click();
 await expect(original.getByText(/Sending again could repeat that work/)).toBeVisible();
 await original.getByRole('button',{name:'Cancel',exact:true}).click();
 assert.deepEqual((await inspect()).sent,[]);assert.deepEqual((await inspect()).retried,[]);
 await page.setViewportSize({width:390,height:844});
 await original.getByRole('button',{name:'Send again',exact:true}).click();
 assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
 const confirmation=await original.locator('.a-delivery-confirm').boundingBox();
 const resendButton=await original.getByRole('button',{name:'Send this message again',exact:true}).boundingBox();
 assert.ok(confirmation.width>=200,'Phone confirmation remains readable');
 assert.ok(resendButton.width>=150&&resendButton.height<80,'Resend label must not collapse into a vertical column');
 await screenshot('message-delivery-confirmation-mobile');
 assert.deepEqual((await inspect()).sent,[]);assert.deepEqual((await inspect()).retried,[],'Opening confirmation alone never retries');
 const retryResponse=page.waitForResponse(response=>isActionResponse(response,'conversation.retry'));
 await original.getByRole('button',{name:'Send this message again',exact:true}).click();
 const retry=await retryResponse,retryRequest=retry.request().postDataJSON();
 assert.equal((await retry.json()).accepted,true);
 assert.equal(retryRequest.args.sessionId,sessionId);assert.equal(retryRequest.args.inputId,'original-fixture-input');assert.equal(retryRequest.args.confirmUncertain,true);
 await expect(page.getByText('Recovery succeeded: one synthetic submission received.',{exact:true})).toBeVisible();
 await expect(composer).toHaveDraft('Preserve my next unsent thought');
 await expect(original).toHaveCount(1);
 const retained=async()=>{
  await expect(original).toHaveCount(1);
  await expect(page.locator('.a-user')).toHaveCount(1);
  await expect(composer).toHaveDraft('Preserve my next unsent thought');
  const saved=await savedInput(),receipt=await inspect();
  assert.equal(saved.id,initial.id);assert.equal(saved.inputId,initial.inputId);assert.equal(saved.text,initial.text);
  assert.equal(saved.delivery.status,'accepted');assert.deepEqual(saved.attachments,initial.attachments);
  assert.equal(saved.attachments.length,1);assert.equal(saved.attachments[0].name,'reference.txt');
  assert.equal(receipt.sent.length,1);assert.deepEqual(receipt.retried,['original-fixture-input']);
  assert.equal(receipt.sent[0].inputId,'original-fixture-input');
  assert.deepEqual(receipt.accepted,{sessionId,inputId:'original-fixture-input'});
  assert.deepEqual(inputActions,['conversation.retry'],'Status events and reload must never resend');
  return saved;
 };
 // The client shows a status line in a message for a failed turn or a v1
 // receipt on the latest human message; pending delivery has its own indicator.
 // Pre-receipt `no_evidence` turns show no status line, timer or delivery notice.
 const quiet=async()=>{
  await expect(original.locator('.a-input-status,.a-input-duration,.a-message-delivery')).toHaveCount(0);
  assert.doesNotMatch(await original.innerText(),/Received|Working|Turn finished|Status unknown|Delivery is still uncertain/);
 };
 const receiptObserved=async(kind,label)=>{
  await expect(original.locator('.a-input-status,.a-input-duration,.a-message-delivery')).toHaveCount(0);
  const status=original.locator(`.a-receipt[data-receipt="${kind}"]`);
  await expect(status).toHaveCount(1);
  await expect(status).toHaveText(label);
  assert.doesNotMatch(await original.innerText(),/Received|Turn finished|Status unknown|Delivery is still uncertain/);
 };
 const noEvidence={version:1,inputId:'original-fixture-input',phase:'unknown',basis:'no_evidence'};
 const received=async()=>{
  await quiet();
  assert.deepEqual((await retained()).inputStatus,noEvidence);
 };
 await received();
 const advance=async step=>{
  const response=await page.request.post(base+'/fixture/status',{data:{step}});
  assert.equal(response.status(),200,`Fixture status step ${step}`);
  const observed=await response.json();assert.equal(observed.step,step);assert.equal(observed.payload.sessionId,sessionId);
  return observed.payload;
 };
 // A custom fixture route must authenticate independently of public app routes.
 const denied=await page.request.post(base+'/fixture/status',{headers:{Authorization:''},data:{step:'ambient'}});
 assert.equal(denied.status(),403);
 await advance('ambient');
 await expect.poll(()=>page.evaluate(()=>window.amplifier.getState().sessions.find(s=>s.id===window.amplifier.getState().selectedSessionId).status)).toBe('working');
 await received();
 const unrelated=await advance('unrelated');
 assert.notEqual(unrelated.initial_input_id,'original-fixture-input');
 await expect.poll(()=>page.evaluate(()=>window.amplifier.getState().sessions.find(s=>s.id===window.amplifier.getState().selectedSessionId).collaborationGeneration?.id)).toBe(unrelated.generation_id);
 await received();
 const started=await advance('started');
 assert.equal(started.event,'generation.started');assert.equal(started.rootSessionId,sessionId);
 assert.equal(started.initial_input_id,'original-fixture-input');
 assert.equal(started.generation_id,'accepted-fixture-generation');
 assert.ok(Number.isFinite(started.observedAt)&&started.observedAt>0);
 const working={version:1,inputId:'original-fixture-input',generationId:started.generation_id,
  phase:'working',basis:'generation_started',startedAt:started.observedAt,updatedAt:started.observedAt,receipt:'working'};
 const workingObserved=async()=>{
  await expect.poll(async()=>(await savedInput())?.inputStatus).toEqual(working);
  await receiptObserved('working','Working');
  const epoch=await page.evaluate(()=>window.amplifier.getState().sessions.find(s=>s.id===window.amplifier.getState().selectedSessionId).interruptionRevision);
  assert.equal(started.interruptionRevision,epoch);
  await retained();
 };
 await workingObserved();
 await page.reload();await showFixtureConversation(page);
 await workingObserved(); // The host's exact start survives reload; it is not reset to arrival time.
 const finished=await advance('finished');
 assert.equal(finished.event,'generation.finished');assert.equal(finished.rootSessionId,sessionId);
 assert.equal(finished.generation_id,started.generation_id);
 assert.equal(finished.interruptionRevision,started.interruptionRevision);
 assert.deepEqual(finished.input_ids,['original-fixture-input']);assert.deepEqual(finished.active_job_ids,[]);
 assert.ok(finished.observedAt>=started.observedAt);
 const done={...working,phase:'done',basis:'generation_finished',updatedAt:finished.observedAt,endedAt:finished.observedAt,receipt:'empty'};
 const finishedObserved=async()=>{
  await expect.poll(async()=>(await savedInput())?.inputStatus).toEqual(done);
  await receiptObserved('empty','Finished without a reply');
  await retained();
 };
 await finishedObserved();
 await page.reload();await showFixtureConversation(page);
 await finishedObserved(); // The terminal start and end remain the host's exact values after reload.
 assert.deepEqual((await inspect()).statusEvents.map(row=>row.step),['ambient','unrelated','started','finished']);
 await screenshot('message-delivery-input-status-finished-mobile');
 // Hold exactly the first send POST. The second rendered Send captures A and
 // waits in the ordinary send queue while real host navigation selects B.
 await page.setViewportSize({width:1280,height:900});
 const targets=await inspect();
 const bounded=async(promise,label,timeout=10000)=>{
  let timer;try{return await Promise.race([promise,new Promise((_,reject)=>{timer=setTimeout(()=>reject(Error(label)),timeout)})])}
  finally{clearTimeout(timer)}
 };
 let releaseFirst,firstHeld,barrierError;
 const causal={targetA:sessionId,targetB:targets.targetB,posted:[]};
 const checkpoint=async()=>{if(artifacts)await writeFile(`${artifacts}/captured-target-settlement.json`,JSON.stringify(causal,null,2))};
 const held=new Promise(resolve=>firstHeld=resolve);
 const release=new Promise(resolve=>releaseFirst=resolve);
 const captureRoute=async route=>{
  const body=route.request().postDataJSON();
  if(body?.action==='conversation.send'&&body.args.text==='Captured target first'){
   firstHeld(body);
   try{await bounded(release,'First POST release barrier expired',30000)}
   catch(error){barrierError=error;await route.abort();return}
  }
  if(body?.action==='conversation.send'&&body.args.text.startsWith('Captured target '))causal.posted.push(body);
  await route.continue();
 };
 await page.route('**/api/actions',captureRoute);
 try{
 const firstResponse=page.waitForResponse(response=>isActionResponse(response,'conversation.send')&&response.request().postDataJSON().args.text==='Captured target first',{timeout:30000});
 // Attach immediately so an intermediate assertion cannot leave a rejected waiter.
 firstResponse.catch(()=>{});
 await composer.fill('Captured target first');
 // The fixture's ambient status keeps this chat working, so the primary action
 // is Send now. Both sends go through that same rendered control.
 await page.getByRole('button',{name:'Send now',exact:true}).click();
 const firstSend=await bounded(held,'First POST did not reach the acquisition barrier');
 causal.firstSend=firstSend;await checkpoint();
 await composer.fill('Captured target queued');
 await page.getByRole('button',{name:'Send now',exact:true}).click();
 const queued=await page.evaluate(()=>JSON.parse(sessionStorage.getItem('amplifier.messageOutbox.v1')).find(row=>row.text==='Captured target queued'));
 assert.ok(queued);assert.equal(queued.sessionId,sessionId);
 causal.queued=queued;await checkpoint();
 const queuedResponse=page.waitForResponse(response=>isActionResponse(response,'conversation.send')&&response.request().postDataJSON().id===queued.commandId,{timeout:30000});
 queuedResponse.catch(()=>{});
 await page.evaluate(async id=>{
  const receipt=await window.amplifier.dispatch('session.select',{id});
  if(receipt.accepted!==true)throw Error('Fixture navigation refused');
 },targets.targetB);
 const selected=await page.evaluate(()=>window.amplifier.getState());
 causal.selectedSessionId=selected.selectedSessionId;causal.selectedFrameSessionIds=selected.sessions.map(row=>row.id);await checkpoint();
 assert.equal(selected.selectedSessionId,targets.targetB);
 assert.equal(selected.sessions.some(row=>row.id===sessionId),false,'Real selected-only frame omits captured A');
 releaseFirst();
 const firstReply=await firstResponse;
 causal.firstReply={status:firstReply.status(),receipt:await firstReply.json()};await checkpoint();
 assert.equal(causal.firstReply.receipt.accepted,true,'First send must be accepted before attributing queued refusal');
 // Observe either the exact queued POST or its terminal local refusal, rather
 // than timing out while waiting only for the desired successful network path.
 let settlement;
 await expect.poll(async()=>{
  const local=await page.evaluate(id=>JSON.parse(sessionStorage.getItem('amplifier.messageOutbox.v1')).find(row=>row.id===id),queued.id);
  const posted=causal.posted.some(row=>row.id===queued.commandId);
  settlement={posted,local};
  return posted?'posted':local&&['failed','unknown'].includes(local.status)&&/target changed|different source/.test(local.error||'')?'source-refused':'pending';
 },{timeout:5000,message:'Finite queued-send settlement after releasing first POST'}).not.toBe('pending');
 causal.settlement=settlement;await checkpoint();
 await screenshot('message-delivery-captured-target-settlement');
 assert.equal(settlement.posted,true,
  `CAPTURED TARGET CAUSAL REGRESSION: selected-only omission refused queued A: ${JSON.stringify(settlement)}`);
 const queuedReply=await queuedResponse;
 causal.queuedReply={status:queuedReply.status(),receipt:await queuedReply.json()};await checkpoint();
 assert.equal(causal.queuedReply.receipt.accepted,true);
 assert.deepEqual(firstSend.args.expectedSource,queued.expectedSource);
 assert.ok(queued.expectedSource?.nativeIdentity,'New native submission carries its captured witness');
 assert.equal(queued.expectedSource.workspace,JSON.parse(queued.scope)[1]);
 assert.equal(queued.expectedSource.nativeIdentity,JSON.parse(queued.scope)[2]);
 const sent=(await inspect()).capturedSends;
 assert.deepEqual(sent.map(row=>row.sessionId),[sessionId,sessionId]);
 assert.equal(firstSend.args.sessionId,sessionId);
 await screenshot('message-delivery-captured-target-after-navigation');
 }catch(error){causal.failure=String(error.stack||error);throw error}
 finally{
  releaseFirst();
  if(barrierError)causal.barrierError=String(barrierError);
  await checkpoint();
  await page.unrouteAll({behavior:'wait'});
 }
 assert.deepEqual(errors,[]);
 console.log('Delivery recovery and actual-server input status passed: exact passive receipt, cancel/confirmation negatives, one confirmed retry, no status line or timer in the message while received, working or finished, received evidence unchanged by ambient/unrelated work, exact observed working start across active reload, fixed finished start and end across reload, original input/attachment/draft, no resend and mobile bounds.');
}catch(error){originalError=error;throw error}
finally{await finishFixture({label:'Message delivery fixture',close:[['Browser',()=>browser?.close()]],stop,originalError})}
