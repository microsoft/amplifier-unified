import {fixturePython} from './fixture-python.mjs';
import {spawn} from 'node:child_process';
import {fileURLToPath} from 'node:url';
import {resolve} from 'node:path';
import {writeFile} from 'node:fs/promises';
import {chromium,expect} from '@playwright/test';
import assert from 'node:assert/strict';
import {openSettingsPage} from './browser-settings.mjs';
import {createShellHttpFixture,installFixtureEvents} from '../../.build/web-client/tests/shell-http-fixture.mjs';
const python=fixturePython(process.env.UNIFIED_TEST_PYTHON||fileURLToPath(new URL('../../.venv/bin/python',import.meta.url)));
const output=process.env.UNIFIED_BROWSER_EVIDENCE||(process.env.AMPLIFIER_TEST_ARTIFACTS+'/update-progress');if(!process.env.UNIFIED_BROWSER_EVIDENCE&&!process.env.AMPLIFIER_TEST_ARTIFACTS)throw Error('Owned artifact directory required');
const fixture=spawn(python,['-u',fileURLToPath(new URL('../../tests/fixtures/update_progress_server.py',import.meta.url))]);
let browser,page,log='';const result={status:'pending',syntheticTransitions:true,realHTTPAndSSE:true,paidCalls:0};
fixture.stderr.on('data',data=>log+=data);
try{
 const headers={Authorization:'Bearer fixture-browser-control-token'};
 const boot=await new Promise((resolve,reject)=>{let output='';const timer=setTimeout(()=>reject(Error(log||'Fixture timeout')),60000);fixture.once('exit',code=>{clearTimeout(timer);reject(Error('Fixture exited '+code+log))});fixture.stdout.on('data',chunk=>{output+=chunk;for(const line of output.split('\n'))try{const value=JSON.parse(line);if(value.url){clearTimeout(timer);resolve(value)}}catch{}})});
 assert.equal(boot.package,process.env.AMPLIFIER_TEST_PACKAGE_ROOT?resolve(process.env.AMPLIFIER_TEST_PACKAGE_ROOT,'__init__.py'):fileURLToPath(new URL('../../amplifier_web/__init__.py',import.meta.url)));
 const base=boot.url;
 browser=await chromium.launch({channel:'chromium',headless:true,args:process.env.UNIFIED_BROWSER_SINGLE_PROCESS?['--no-zygote','--single-process','--disable-gpu']:[]});
 page=await browser.newPage({viewport:{width:1280,height:950},extraHTTPHeaders:headers});
 const errors=[];page.on('pageerror',error=>errors.push(error.message));
 await page.goto(base);await page.waitForSelector('#amp-one');await openSettingsPage(page,'updates');
 const overview=page.locator('[data-part="application-update"]').first(),updates=page.locator('[data-part="updates"]'),advanced=page.locator('[data-part="ecosystem-update-details"]');
 if(process.env.UNIFIED_UPDATE_HISTORY_ONLY==='1'){
  const observations=async()=>{const response=await page.request.get(base+'/fixture/update-observations');assert.ok(response.ok());return response.json()};
  const before=await observations();
  const cases=[];
  for(const scenario of ['historical-component','activation-history-only']){
   const response=await page.request.post(base+'/fixture/update-progress',{data:{stage:scenario}});
   assert.ok(response.ok(),await response.text());
   const historical=scenario==='historical-component';
   await expect(overview.getByRole('heading',{level:4})).toHaveText(historical?
    'You’re up to date':'Application is up to date');
   await expect(advanced.locator('[data-part="confirmed-application-result"]')).toHaveCount(0);
   await expect(overview.locator('[data-part="current-update-failure-context"]')).toHaveCount(0);
   await expect(overview).not.toContainText('7'.repeat(32));
   await expect(updates.getByRole('button',{name:'Mark as reviewed',exact:true})).toHaveCount(0);
   const health=await page.evaluate(()=>window.amplifier.getState().updates.currentStatus);
   const appResult=await page.evaluate(()=>window.amplifier.getState().updates.applicationResult);
   assert.equal(appResult?.phase,'restart-ack');
   assert.equal(health.actionRequired,false);
   if(historical)await expect(overview.locator('#update-action-status')).toContainText('installed as recorded');
   else{
    await expect(overview.locator('#update-action-status')).toContainText('No reinstall is requested');
    assert.equal(health.proofLimitation.activationUnknown,true);
   }
   // The same original failure remains available only through the explicit log.
   await expect(advanced).not.toHaveAttribute('open','');
   if(!await advanced.evaluate(element=>element.open))await advanced.locator('summary').first().click();
   const logPanel=updates.locator('[data-part="update-diagnostics"]');
   const viewLog=logPanel.getByRole('button',{name:'View update log',exact:true});
   if(await viewLog.isVisible())await viewLog.click();
   await expect(updates.locator('#update-diagnostic-receipt')).toHaveCount(0);
   await expect(logPanel).toContainText('7'.repeat(32));
   const lastFailure=await page.evaluate(()=>window.amplifier.getState().updates.diagnostics.lastFailure);
   assert.equal(lastFailure.attemptId,'7'.repeat(32));
   assert.equal(lastFailure.status,'failed');
   await logPanel.getByRole('button',{name:'Hide update log',exact:true}).click();
   await advanced.locator('summary').first().click();
   for(const width of [1280,320]){
    await page.setViewportSize({width,height:950});
    await expect.poll(()=>page.locator('.a-dialog').evaluate(el=>el.scrollWidth-el.clientWidth)).toBeLessThanOrEqual(1);
    await overview.scrollIntoViewIfNeeded();
    await page.screenshot({path:output+`-${scenario}-${width}.png`});
   }
   cases.push({scenario,health});
  }
  assert.deepEqual(await observations(),before);
  assert.deepEqual(before.calls,{check:0,install:0,rollback:0});
  assert.deepEqual(errors,[]);
  result.status='passed';result.historyClarity={cases,noUpdateEffects:true,originalPreferencesPreserved:true};
  result.browserVersion=browser.version();
 }else{
 await expect(overview.getByRole('heading',{level:4})).toHaveText('Updating Amplifier');
 await expect(overview.locator('.a-update-steps li')).toHaveCount(4);
 await expect(overview.locator('.a-update-steps li[data-step="active"]')).toContainText('Verify');
 await expect(updates.locator('[data-part="update-batch"],[data-part="update-completed-batches"]')).toHaveCount(0);
 await expect(updates.locator('[data-part="update-support"]')).not.toBeVisible();
 await expect(advanced).not.toHaveAttribute('open','');
 await advanced.locator('summary').first().click();
 await expect(updates.locator('[data-part="update-support"]')).toBeVisible();
 assert.deepEqual(await page.evaluate(()=>{const u=window.amplifier.getState().updates;return {completed:u.probeProgress?.completed,total:u.probeProgress?.total,batch:u.diagnostics?.batch?.components}}),{completed:24,total:37,batch:['amplifier-module-hooks-approval']});
 await page.screenshot({path:output+'-desktop.png'});
 await page.setViewportSize({width:320,height:844});
 for(const button of await updates.locator('[data-part="update-support"] button').all()){
  // Resize and font loading can reflow between separate boundingBox calls.
  // Read both rectangles in one layout frame and allow that reflow to settle.
  await expect.poll(()=>button.evaluate(el=>{
   const svg=el.querySelector('svg').getBoundingClientRect(),label=el.querySelector('span').getBoundingClientRect();
   return Math.abs(svg.y+svg.height/2-label.y-label.height/2);
  }),{message:'diagnostic icon and label must stay inline'}).toBeLessThan(2);
 }

 await expect.poll(()=>page.locator('.a-dialog').evaluate(el=>el.scrollWidth-el.clientWidth),
  {message:'mobile dialog must fit after responsive reflow'}).toBeLessThanOrEqual(1);
 await page.screenshot({path:output+'-mobile.png'});
 const stage=async value=>{const response=await page.request.post(base+'/fixture/update-progress',{data:{stage:value}});assert.ok(response.ok(),await response.text())};
 // Terminal presentation comes from canonical currentStatus, not the client's
 // sequence fallback or the old per-attempt attention cards. Assert its exact
 // classification first, then require the visible heading and detail to agree.
 const currentHealth=()=>page.evaluate(()=>window.amplifier.getState().updates.currentStatus);
 const assertCurrentHealth=async(status,title,action)=>{
  await expect.poll(async()=>{const value=await currentHealth();return {status:value?.status,title:value?.title,action:value?.action};})
   .toEqual({status,title,action});
  const value=await currentHealth();
  await expect(overview.getByRole('heading',{level:4})).toHaveText(title);
  await expect(overview.locator('#update-action-status')).toHaveText(value.detail);
  assert.equal(value.actionRequired,['action-required','protected','unverified'].includes(status));
  return value;
 };
 // A failed chat control belongs to that command, not the host updater. Keep
 // genuine update failures, blockers and saved preferences independently visible.
 const readObservations=async()=>{const response=await page.request.get(base+'/fixture/update-observations');assert.ok(response.ok());return response.json()};
 const beforeControlError=await readObservations();
 await stage('unrelated-control');
 await expect(overview).toContainText('Update ready; waiting for work');
 await expect(page.locator('[data-part="settings-experience"]')).not.toContainText('Unsupported runtime control');
 await expect.poll(()=>page.evaluate(()=>window.amplifier.getState().management?.error)).toBe('ValueError: Unsupported runtime control: goal.get');
 await updates.locator('[data-part="update-blockers"]>summary').click();
 await expect(updates.locator('[data-part="update-blockers"] li')).toHaveCount(3);
 for(let index=1;index<=3;index++)await expect(updates.locator('[data-part="update-blockers"]')).toContainText(`Running fixture chat ${index}`);
 assert.deepEqual(await readObservations(),beforeControlError);
 await stage('unrelated-control-update-failed');
 await assertCurrentHealth('action-required','Update needs attention','diagnostics');
 await expect(overview.locator('#update-action-status')).toHaveText('Synthetic restart failed; the update remains fenced.');
 await expect(overview.locator('#update-action-status')).toBeVisible();
 await expect(page.locator('[data-part="settings-experience"]')).not.toContainText('Unsupported runtime control');
 assert.deepEqual(await readObservations(),beforeControlError);
 await stage('unrelated-control-reset');
 result.errorOwnership={unrelatedControlRetained:true,unrelatedAlertExcluded:true,threeChatBlockers:true,updateFailureVisible:true,preferencesUnchanged:true,noUpdateEffects:true};
 // Initial preparation uses the same current owner outcome; the browser does
 // not invent a competing headline from that presentation flag.
 await stage('initial');await assertCurrentHealth('working','Updating Amplifier',null);
 assert.equal(await page.evaluate(()=>window.amplifier.getState().updates.initialPreparation),true);
 await stage('regular');await assertCurrentHealth('working','Updating Amplifier',null);
 assert.equal(await page.evaluate(()=>window.amplifier.getState().updates.initialPreparation),false);
 await stage('compatibility');
 await expect.poll(()=>page.evaluate(()=>{const p=window.amplifier.getState().updates.probeProgress;return p?{completed:p.completed,total:p.total}:null})).toEqual({completed:12,total:37});
 await expect(overview.locator('.a-update-steps li[data-step="active"]')).toContainText('Verify');
 await stage('waiting');await expect(overview).toContainText('Update ready; waiting for work');
 await expect(overview.locator('.a-progress-spinner')).toHaveCount(0);
 await updates.locator('[data-part="update-blockers"]>summary').click();
 await expect(updates.locator('[data-part="update-blockers"]')).toContainText('A voice call is active');
 await stage('activating');
 const check=overview.locator('[data-action="updates.check"]'),install=page.locator('[data-action="updates.install"]');
 await expect(install).toHaveCount(0);
 await expect(check).toBeDisabled();await expect(check).toContainText('Finishing update');
 await expect(overview).toContainText('Finishing your update');
 await expect(overview).toContainText('You can keep working while Amplifier finishes the update.');
 const spinner=overview.locator('.a-update-overall .a-progress-spinner');await expect(spinner).toBeVisible();
 await expect.poll(()=>spinner.evaluate(el=>getComputedStyle(el).animationName)).toBe('ampSpin');
 await page.emulateMedia({reducedMotion:'reduce'});
 await expect.poll(()=>spinner.evaluate(el=>getComputedStyle(el).animationName)).toBe('none');
 await expect(overview).toContainText('Finishing your update');
 await page.emulateMedia({reducedMotion:'no-preference'});
 await page.screenshot({path:output+'-activation-mobile.png'});
 await page.setViewportSize({width:1280,height:950});
 await page.screenshot({path:output+'-activation-desktop.png'});
 await page.reload();await page.waitForSelector('#amp-one');
 if(!await overview.isVisible())await openSettingsPage(page,'updates');
 await expect(install).toHaveCount(0);await expect(overview).toContainText('Finishing your update');
 await stage('failed');await assertCurrentHealth('action-required','Update needs attention','diagnostics');
 await expect(updates).not.toContainText('Other components installed at');
 await expect(install).toBeEnabled();
 await expect(overview.locator('.a-progress-spinner')).toHaveCount(0);
 await stage('source-mismatch');
 await assertCurrentHealth('action-required','Update needs attention','diagnostics');
 await expect(updates).toContainText('A component changed to a different source during update preparation.');
 await expect(updates).toContainText('Amplifier kept the current components active.');
 if(!await advanced.evaluate(element=>element.open))await advanced.locator('summary').first().click();
 const sourceLog=updates.locator('[data-part="update-diagnostics"]');
 if(await sourceLog.getByRole('button',{name:'View update log',exact:true}).isVisible())
  await sourceLog.getByRole('button',{name:'View update log',exact:true}).click();
 await expect(sourceLog).toContainText('amplifier-foundation');
 await page.screenshot({path:output+'-source-mismatch.png'});
 // A later component failure cannot erase a verified app result. Reload keeps
 // both outcomes; a stale install identity or unconfirmed restart cannot claim it.
 await stage('application-confirmed');
 await expect.poll(()=>page.evaluate(()=>window.amplifier.getState().updates.applicationResult?.phase)).toBe('restart-ack');
 const confirmedAppResult=await page.evaluate(()=>window.amplifier.getState().updates.applicationResult);
 assert.equal(confirmedAppResult.phase,'restart-ack');
 await stage('component-source-changed');
 // Current health owns the heading; the exact failed batch and verified app
 // result remain separate evidence instead of becoming another health ledger.
 await assertCurrentHealth('action-required','Update could not finish','diagnostics');
 await expect(overview.locator('#update-action-status')).toHaveText('Worker sources changed while checking. Check for updates again.');
 await expect(advanced.locator('[data-part="confirmed-application-result"]')).toHaveCount(0);
 const changedFailure=await page.evaluate(()=>{
  const {updates,attention}=window.amplifier.getState();
  return {lastFailure:updates.diagnostics.lastFailure,batch:updates.diagnostics.batch,
   applicationResult:updates.applicationResult,actionRequired:attention.items.some(item=>item.id==='updates:current'&&
    item.actionRequired&&item.detail===updates.currentStatus.detail)};
 });
 assert.equal(changedFailure.lastFailure.reason,'runtime-source-changed');
 assert.equal(changedFailure.lastFailure.status,'failed');
 assert.equal(changedFailure.lastFailure.phase,'ecosystem-validation');
 assert.equal(changedFailure.lastFailure.attemptId,changedFailure.batch.attemptId);
 assert.deepEqual(changedFailure.batch.components,['amplifier-foundation']);
 assert.equal(changedFailure.actionRequired,true);
 assert.deepEqual(changedFailure.applicationResult,confirmedAppResult);
 await expect(updates.locator('.a-update-failure')).toHaveCount(0);
 await expect(overview.locator('[data-part="current-update-failure-context"]')).toHaveCount(0);
 await expect(check).toBeEnabled();
 await page.reload();await page.waitForSelector('#amp-one');
 if(!await overview.isVisible())await openSettingsPage(page,'updates');
 await expect(advanced.locator('[data-part="confirmed-application-result"]')).toHaveCount(0);
 await assertCurrentHealth('action-required','Update could not finish','diagnostics');
 await expect(overview.locator('#update-action-status')).toHaveText('Worker sources changed while checking. Check for updates again.');
 assert.deepEqual(await page.evaluate(()=>window.amplifier.getState().updates.diagnostics.batch.components),['amplifier-foundation']);
 assert.deepEqual(await page.evaluate(()=>window.amplifier.getState().updates.applicationResult),confirmedAppResult);
 assert.deepEqual(await page.evaluate(()=>window.amplifier.getState().updates.diagnostics.lastFailure),changedFailure.lastFailure);
 await page.setViewportSize({width:320,height:844});
 await expect.poll(()=>page.locator('.a-dialog').evaluate(el=>el.scrollWidth-el.clientWidth)).toBeLessThanOrEqual(1);
 await page.screenshot({path:output+'-partial-success-mobile.png'});
 // A declaration constraint is not evidence of local edits or an override.
 // Publish it over the same HTTP/SSE path; retain the exact confirmed app receipt.
 const beforeConstraint=await readObservations();
 const constraintGuidance='A protected package source declaration conflicts with the checked update. Current components remain active. This does not establish local edits. Unchanged automatic attempts are paused. A compatible update to the declaring component or a deliberate source-configuration change is needed; do not remove pins or caches to bypass this check.';
 const terminalDetail='Component update preparation failed. Current components remain active.';
 const appOnlyDetail='The latest published application release is installed.';
 const constraintState=()=>page.evaluate(()=>{
  const updates=window.amplifier.getState().updates;
  return {phase:updates.phase,detail:updates.detail,error:updates.error,
   applicationDetail:updates.application.detail,applicationResult:updates.applicationResult,
   attemptId:updates.diagnostics.attemptId,lastFailure:updates.diagnostics.lastFailure};
 });
 const assertConstraint=async()=>{
  await expect.poll(async()=>(await constraintState()).lastFailure?.reason).toBe('runtime-source-constraint');
  await assertCurrentHealth('protected','Component source needs review','sources');
  await expect(advanced.locator('[data-part="confirmed-application-result"]')).toHaveCount(0);
  await expect(overview.locator('#update-action-status')).toHaveText(constraintGuidance);
  await expect(overview).not.toContainText('You’re up to date');
  await expect(check).toBeEnabled();
  await expect(overview.locator('.a-progress-spinner')).toHaveCount(0);
  await expect(updates.locator('.a-update-failure')).toHaveCount(0);
  await expect(overview.locator('[data-part="current-update-failure-context"]')).toHaveCount(0);
  await expect(overview.locator('#update-action-status')).toBeVisible();
  await expect(overview.locator('button[data-recovery-action="sources"]')).toHaveText('View details');
  await expect(updates).not.toContainText('Local source changes or an explicit dependency override were preserved.');
  await expect(updates).not.toContainText('The latest published application release and checked components are installed.');
  await expect(updates).not.toContainText('Preparing dependencies in a separate runtime');
  const state=await constraintState();
  assert.equal(state.phase,'error');
  assert.equal(state.detail,terminalDetail);
  assert.equal(state.error,constraintGuidance);
  assert.equal(state.applicationDetail,appOnlyDetail);
  assert.deepEqual(state.applicationResult,confirmedAppResult);
  assert.equal(state.lastFailure.attemptId,state.attemptId);
  assert.equal(state.lastFailure.phase,'ecosystem-validation');
  assert.equal(state.lastFailure.status,'failed');
  assert.equal(state.lastFailure.errorType,'ProtectedRuntimeSource');
  assert.equal(state.lastFailure.package,'amplifier-foundation');
  return state;
 };
 await stage('component-source-constraint');
 const constraintBeforeReload=await assertConstraint();
 await page.setViewportSize({width:1280,height:950});
 await overview.scrollIntoViewIfNeeded();
 await page.screenshot({path:output+'-source-constraint-desktop.png'});
 if(!await advanced.evaluate(element=>element.open))await advanced.locator('summary').first().click();
 const diagnosticPanel=updates.locator('[data-part="update-diagnostics"]');
 if(await diagnosticPanel.getByRole('button',{name:'View update log',exact:true}).isVisible())
  await diagnosticPanel.getByRole('button',{name:'View update log',exact:true}).click();
 await expect(updates.locator('#update-diagnostic-receipt')).toHaveCount(0);
 await expect(diagnosticPanel).toContainText(constraintBeforeReload.attemptId);
 await expect(diagnosticPanel).toContainText('amplifier-foundation');
 const diagnostics=await page.evaluate(()=>window.amplifier.getState().updates.diagnostics);
 assert.equal(diagnostics.attemptId,constraintBeforeReload.attemptId);
 assert.deepEqual(diagnostics.lastFailure,constraintBeforeReload.lastFailure);
 assert.ok(diagnostics.events.length<=50);
 const constraintEvents=diagnostics.events.filter(event=>event.attemptId===diagnostics.attemptId);
 assert.deepEqual(constraintEvents.map(event=>[event.phase,event.status]),
  [['ecosystem-validation','failed'],['ecosystem-stage','failed']]);
 assert.deepEqual(constraintEvents[0],diagnostics.lastFailure);
 // Keep only this attempt, not unrelated historical diagnostics, in the evidence.
 result.constraintFailure={beforeReload:constraintBeforeReload,
  diagnosticReceipt:{attemptId:diagnostics.attemptId,lastFailure:diagnostics.lastFailure,events:constraintEvents}};
 await page.reload();await page.waitForSelector('#amp-one');
 if(!await overview.isVisible())await openSettingsPage(page,'updates');
 // Reload restores Settings, not the local Advanced details disclosure.
 if(!await advanced.evaluate(element=>element.open))await advanced.locator('summary').first().click();
 const constraintAfterReload=await assertConstraint();
 assert.deepEqual(constraintAfterReload,constraintBeforeReload);
 await page.setViewportSize({width:320,height:844});
 await expect.poll(()=>page.locator('.a-dialog').evaluate(el=>el.scrollWidth-el.clientWidth),
  {message:'constraint guidance must fit the narrow dialog'}).toBeLessThanOrEqual(1);
 await overview.scrollIntoViewIfNeeded();
 await page.screenshot({path:output+'-source-constraint-mobile.png'});
 assert.deepEqual(await readObservations(),beforeConstraint);
 result.constraintFailure.afterReload=constraintAfterReload;
 result.constraintFailure.noUpdateEffects=true;
 await stage('app-result-stale');
 await expect(updates.locator('[data-part="update-release-summary"][data-stage="after"]')).toHaveCount(0);
 await expect(overview).not.toContainText('Application updated successfully');
 await assertCurrentHealth('protected','Component source needs review','sources');
 await stage('application-confirmed');await stage('unconfirmed-restart');
 await expect(overview).toContainText('Waiting for restart confirmation');
 await expect(updates.locator('[data-part="update-release-summary"][data-stage="after"]')).toHaveCount(0);
 await expect(overview).not.toContainText('Application updated successfully');
 await stage('clear-app-result');await page.setViewportSize({width:1280,height:950});
 // These synthetic completions end the current failure but do not establish
 // an installed graph. Report missing verification, not a historical error.
 await stage('adopting');await assertCurrentHealth('unverified','Component verification is incomplete','check');await expect(check).toBeEnabled();
 const adoption=await page.evaluate(()=>{const u=window.amplifier.getState().updates;return {workers:u.adoption,phase:u.phase,stage:u.sequence.stage,restarting:!!u.pendingRestart}});
 assert.deepEqual(adoption,{workers:{pendingWorkers:2,activeWorkers:2},phase:'installed',stage:'complete',restarting:false});
 await stage('installed');
 await expect.poll(()=>page.evaluate(()=>window.amplifier.getState().updates.adoption?.pendingWorkers)).toBe(0);
 await assertCurrentHealth('unverified','Component verification is incomplete','check');
 await expect(overview.locator('#update-action-status')).not.toHaveText(constraintGuidance);
 assert.equal(await page.evaluate(()=>window.amplifier.getState().updates.diagnostics.lastFailure.reason),'runtime-source-constraint');
 await expect(overview).not.toContainText('You’re up to date');
 await expect(check).toBeEnabled();await expect(install).toHaveCount(0);
 await expect(overview.locator('.a-progress-spinner')).toHaveCount(0);
 await page.reload();await page.waitForSelector('#amp-one');
 // Settings is a persisted client view. Do not click the covered navigation
 // toggle when reload has already restored the open Updates dialog.
 if(!await overview.isVisible())await openSettingsPage(page,'updates');
 await expect.poll(()=>page.evaluate(()=>window.amplifier.getState().updates.adoption?.pendingWorkers)).toBe(0);
 await assertCurrentHealth('unverified','Component verification is incomplete','check');
 await page.setViewportSize({width:1280,height:950});
 await openSettingsPage(page,'appearance');
 const dark=page.getByRole('radiogroup',{name:'Color mode',exact:true}).getByRole('radio',{name:'Dark',exact:true});
 await dark.check();await expect(dark).toBeChecked();
 await openSettingsPage(page,'updates');
 await stage('waiting');
 await expect(overview).toContainText('Update ready; waiting for work');
 // Earlier failures opened details deliberately. A working transition does not
 // discard that disclosure state; close it explicitly to test progressive access.
 if(await advanced.evaluate(element=>element.open))await advanced.locator('summary').first().click();
 await expect(updates.locator('[data-part="update-support"]')).not.toBeVisible();
 await page.screenshot({path:output+'-waiting-dark.png'});
 await updates.locator('[data-part="update-blockers"]>summary').click();
 await expect(updates.locator('[data-part="update-blockers"]')).toContainText('A voice call is active');
 await advanced.locator('summary').first().click();
 await updates.locator('[data-part="update-support"]').scrollIntoViewIfNeeded();
 await page.screenshot({path:output+'-advanced-dark.png'});
 await stage('activating');
 await updates.getByRole('button',{name:'Return to chat',exact:true}).click();
 await expect(page.locator('.a-settings-experience')).not.toBeVisible();
 await openSettingsPage(page,'updates');await expect(overview).toContainText('Finishing your update');
 // The release card follows the target through discovery, restart and component
 // completion; reading its ordinary changes does not acknowledge guidance.
 await stage('summary-before');
 const summary=updates.locator('[data-part="update-release-summary"]');
 await expect(summary).toBeVisible();await expect(summary).toContainText('What’s new in 0.20.206');
 await expect(summary).toContainText('See what an update includes before installing.');
 assert.equal(await summary.evaluate(el=>!!el.closest('details')),false);
 assert.equal(await summary.evaluate(el=>!!(el.compareDocumentPosition(document.querySelector('[data-part="update-controls"]'))&Node.DOCUMENT_POSITION_FOLLOWING)),true);
 const noticeRead=()=>page.evaluate(()=>window.amplifier.getState().attention?.items?.find(item=>item.id==='release-notice:0.20.206:summary-guidance')?.read);
 await expect.poll(noticeRead).toBe(false);
 await page.screenshot({path:output+'-release-before.png'});
 await stage('summary-queued');await expect(summary).toContainText('Included in this update · 0.20.206');
 await expect(summary).not.toContainText('Later release');await expect(overview).toContainText('Ready v0.20.206 · Newer v0.20.207 available');
 await page.reload();await openSettingsPage(page,'updates');await expect(summary).toContainText('Included in this update · 0.20.206');
 await stage('summary-restarting');await expect(summary).toContainText('Included in this update · 0.20.206');
 await expect(summary).not.toContainText('Now installed');
 await page.screenshot({path:output+'-release-during.png'});
 await stage('summary-after');await expect(summary).toContainText('Now installed · 0.20.206');
 // The app receipt is current; the prior component failure remains history.
 await expect.poll(async()=>(await currentHealth()).actionRequired).toBe(false);
 await expect(overview).not.toContainText('Component source needs review');
 assert.equal(await page.evaluate(()=>window.amplifier.getState().updates.applicationResult?.phase),'restart-ack');
 assert.deepEqual(await page.evaluate(()=>window.amplifier.getState().updates.pendingSmartTools),[{id:'runner',runnerSource:true}]);
 await page.reload();await openSettingsPage(page,'updates');await expect(summary).toContainText('Now installed · 0.20.206');
 await expect.poll(noticeRead).toBe(false);
 await page.screenshot({path:output+'-release-after.png'});
 await page.setViewportSize({width:320,height:844});
 await expect.poll(()=>page.locator('.a-dialog').evaluate(el=>el.scrollWidth-el.clientWidth)).toBeLessThanOrEqual(1);
 await summary.scrollIntoViewIfNeeded();await page.screenshot({path:output+'-release-phone.png'});
 // High-impact acknowledgment still requires viewing that separate content.
 await updates.locator('[data-part="important-release-changes"]>summary').click();
 await updates.getByText('Example important guidance',{exact:true}).first().scrollIntoViewIfNeeded();
 await expect.poll(noticeRead).toBe(true);
 await stage('summary-missing');await expect(summary).toContainText('Included in this update · 0.20.204');
 await expect(summary).toContainText('Release notes for this version are unavailable');
 await expect(summary.getByRole('link')).toHaveAttribute('href','https://github.com/microsoft/amplifier-unified/releases/tag/v0.20.204');
 await expect(summary).not.toContainText('Clearer update summaries');
 await stage('summary-reset');await page.setViewportSize({width:1280,height:950});
 result.releaseSummary={before:true,exactQueuedTarget:true,newerDiscovery:true,uncertainRestart:true,confirmedWithRunnerPending:true,historicalFailureNotPromoted:true,reload:true,missingNotes:true,phone:true,noticeReadSeparate:true};
 // Ordinary preferences retain an unfamiliar saved interval until explicitly changed.
 await stage('installed');
 const observations=async()=>{const response=await page.request.get(base+'/fixture/update-observations');assert.ok(response.ok());return response.json()};
 assert.deepEqual((await observations()).calls,{check:0,install:0,rollback:0});
 // Check frequency preserves a saved custom interval (7 hours) as a disabled saved option
 // without submitting a replacement, while Keep Amplifier up to date toggles independently.
 await assertCurrentHealth('unverified','Component verification is incomplete','check');
 const frequency=updates.locator('#update-frequency');
 await expect(frequency).toHaveCount(1);
 await expect(frequency).toHaveValue('7');
 assert.deepEqual(await frequency.locator('option').evaluateAll(ns=>ns.map(n=>({value:n.value,disabled:n.disabled}))),[
  {value:'7',disabled:true},{value:'1',disabled:false},{value:'4',disabled:false},{value:'8',disabled:false},{value:'24',disabled:false},
 ]);
 const keepUpToDate=updates.getByRole('checkbox',{name:'Keep Amplifier up to date',exact:true});
 await expect(keepUpToDate).not.toBeChecked();
 assert.equal((await observations()).preferences.intervalHours,7);
 await keepUpToDate.click();
 await expect.poll(async()=>(await observations()).preferences).toMatchObject({autoCheck:true,autoInstall:true,intervalHours:7});
 await expect(keepUpToDate).toBeChecked();
 await expect(frequency).toBeEnabled();
 await page.reload();await openSettingsPage(page,'updates');await assertCurrentHealth('unverified','Component verification is incomplete','check');
 await expect(keepUpToDate).toBeChecked();await expect(frequency).toHaveValue('7');assert.equal((await observations()).preferences.intervalHours,7);
 await keepUpToDate.click();
 await expect.poll(async()=>(await observations()).preferences).toMatchObject({autoInstall:false,intervalHours:7});
 await expect(keepUpToDate).not.toBeChecked();
 await expect(frequency).toBeEnabled();
 assert.deepEqual((await observations()).calls,{check:0,install:0,rollback:0});
 await page.reload();await openSettingsPage(page,'updates');await assertCurrentHealth('unverified','Component verification is incomplete','check');
 await expect(keepUpToDate).not.toBeChecked();await expect(frequency).toHaveValue('7');assert.equal((await observations()).preferences.intervalHours,7);
 // Selecting a standard interval updates preferences without starting an update check.
 await frequency.selectOption('1');
 await expect.poll(async()=>(await observations()).preferences).toMatchObject({autoCheck:true,autoInstall:false,intervalHours:1});
 await expect(frequency).toHaveValue('1');
 await expect(frequency.locator('option')).toHaveCount(4);
 assert.deepEqual((await observations()).calls,{check:0,install:0,rollback:0});
 // Explicit checks carry their own outcome, not a prior attempt's cause.
 await check.click();
 await expect.poll(()=>page.evaluate(()=>{const {phase,error}=window.amplifier.getState().updates;return {phase,error}}))
  .toEqual({phase:'error',error:'Synthetic update lookup failed. Check again.'});
 await assertCurrentHealth('action-required','Update could not finish','diagnostics');
 await expect(overview.locator('#update-action-status')).toHaveText('Synthetic update lookup failed. Check again.');
 assert.equal((await observations()).calls.check,1);
 await check.click();
 await expect.poll(()=>page.evaluate(()=>{const {phase,error}=window.amplifier.getState().updates;return {phase,error}}))
  .toEqual({phase:'installed',error:null});
 await assertCurrentHealth('unverified','Component verification is incomplete','check');
 await expect(overview.locator('#update-action-status')).not.toHaveText(constraintGuidance);
 await expect(overview).not.toContainText('You’re up to date');
 await expect(updates.getByText('Synthetic update lookup failed. Check again.',{exact:true})).toHaveCount(0);
 assert.deepEqual((await observations()).calls,{check:2,install:0,rollback:0});
 // Current proof, rather than a warning ledger, governs the status after a
 // synthetic completion. No installed graph is invented by this fixture.
 const priorIssues=await page.evaluate(()=>window.amplifier.getState().attention.items.filter(item=>item.page==='updates'&&item.actionRequired).map(item=>item.id));
 assert.deepEqual(priorIssues,['updates:current']);
 const failedHistory=()=>page.evaluate(()=>window.amplifier.getState().updates.diagnostics.events.filter(event=>event.status==='failed'));
 const priorFailureHistory=await failedHistory();
 assert.ok(priorFailureHistory.length);
 await stage('batch-retry');
 await assertCurrentHealth('working','Updating Amplifier',null);
 await expect(check).toBeDisabled();
 await expect.poll(()=>page.evaluate(()=>window.amplifier.getState().updates.currentStatus.status)).toBe('working');
 assert.deepEqual(await page.evaluate(()=>window.amplifier.getState().attention.items.filter(item=>item.page==='updates'&&item.actionRequired).map(item=>item.id)),[]);
 assert.deepEqual(await failedHistory(),priorFailureHistory);
 await page.reload();await openSettingsPage(page,'updates');
 await assertCurrentHealth('working','Updating Amplifier',null);
 await expect(check).toBeDisabled();
 await expect(updates.locator('[data-part="update-batch"]')).toHaveCount(0);
 assert.equal(await page.evaluate(()=>window.amplifier.getState().updates.diagnostics.batch.components.length),8);
 await stage('batch-completed');
 await assertCurrentHealth('unverified','Component verification is incomplete','check');
 await expect(overview).not.toContainText('You’re up to date');
 await expect(check).toBeEnabled();
 await expect.poll(()=>page.evaluate(()=>window.amplifier.getState().attention.items.filter(item=>item.page==='updates'&&item.actionRequired).map(item=>item.id))).toEqual(priorIssues);
 assert.deepEqual(await failedHistory(),priorFailureHistory);
 assert.equal(await page.evaluate(()=>window.amplifier.getState().updates.diagnostics.completedBatches.at(-1).phase),'ecosystem-activation');
 await page.reload();await openSettingsPage(page,'updates');
 await assertCurrentHealth('unverified','Component verification is incomplete','check');
 await expect(overview).not.toContainText('You’re up to date');
 await expect(advanced.locator('summary').first()).toHaveText('Advanced details · update issue');
 assert.deepEqual(await failedHistory(),priorFailureHistory);
 assert.deepEqual((await observations()).calls,{check:2,install:0,rollback:0});
 result.statusProjection={currentOperationOwnsHeading:true,fullScopeRetained:true,syntheticActivationDoesNotProveInstallation:true,missingGraphRemainsUnverified:true,reloadConsistent:true,failedHistoryPreserved:true};
 // Consumer-only availability cases use the same served client in an isolated
 // browser context. The maintained HTTP adapter supplies synthetic owner state;
 // event delivery is synthetic too. This does not qualify scheduler, installation,
 // source selection, persistence or real SSE transitions for these added cases.
 const beforeAvailability=await readObservations();
 const availabilityState=await page.evaluate(()=>{
  const s=window.amplifier.getState();
  return {revision:1,settings:s.settings,runtime:s.runtime,view:{},sessions:s.sessions,
   workspaces:s.workspaces,selectedSessionId:s.selectedSessionId,selectedWorkspaceId:s.selectedWorkspaceId,
   setup:s.setup,canvas:{open:false},attention:{items:[]}};
 });
 const failedAppCheck={id:'application',kind:'app',label:'Amplifier Unified',current:confirmedAppResult.version,
  runningRevision:confirmedAppResult.revision,status:'check_failed',channel:'github-releases',
  checkStage:'release_metadata',checkReason:'unavailable',
  detail:'Could not read published-release metadata. No update was installed by this check.'};
 const componentAttempt='9'.repeat(32),availabilityCases=[],availabilityNavigationCases=[],availabilityActions=[];
 function availabilityUpdates(phase,application=failedAppCheck){
  const complete=phase==='installed',pending=phase==='staged';
  return {application,applicationResult:confirmedAppResult,phase,error:null,initialPreparation:false,
   appAvailable:false,available:complete?0:1,includedCanProceed:true,
   items:[application,{id:'independent-fixture',kind:'bundle / module',label:'Independent fixture component',
    updateTier:'included',status:complete?'current':'update',eligible:true,current:(complete?'b':'a').repeat(40),latest:'b'.repeat(40)}],
   sequence:{stage:complete?'complete':'included',install:!complete,
    included:{status:complete?'current':'available',available:complete?0:1,issues:0},
    other:{status:complete?'current':'waiting',available:0,issues:0}},
   pendingRelease:pending?componentAttempt:null,plan:pending?{activation:'per-worker'}:{},
   componentResults:pending||complete?[{id:'independent-fixture',status:complete?'updated':'awaiting-adoption',revision:'b'.repeat(40)}]:[],
   diagnostics:{attemptId:componentAttempt,batch:{attemptId:componentAttempt,kind:'ecosystem',tier:'included',
    components:['independent-fixture'],componentCount:1,startedAt:confirmedAppResult.verifiedAt+1},events:[]},
   probeProgress:phase==='validating'?{attemptId:componentAttempt,phase:'prepare',completed:2,total:3}:null,
   detail:phase==='checking'?'Checking included components…':'Preparing independent components.',
   currentStatus:complete?{status:'action-required',title:'Application check needs attention',detail:failedAppCheck.detail,
    actionRequired:true,action:'check',component:failedAppCheck.label}:
    {status:'working',title:phase==='checking'?'Checking for updates':pending?'Finishing your update':'Updating Amplifier',
     detail:phase==='checking'?'Checking included components…':pending?
      'You can keep working while Amplifier finishes the update.':
      'Preparing independent components.',actionRequired:false}};
 }
 // Enter Settings before the failed check arrives. Section navigation deliberately
 // collapses disclosures through settingsRootVisit; navigating after seeding an
 // existing failure tests that reset, not automatic visibility on failure arrival.
 // This new client also starts with its own view, not the old client's draft.
 availabilityState.updates=availabilityUpdates('checking',{
  id:failedAppCheck.id,kind:failedAppCheck.kind,label:failedAppCheck.label,current:failedAppCheck.current,
  runningRevision:failedAppCheck.runningRevision,channel:failedAppCheck.channel,status:'not_checked',
  detail:'Checking for a published application release.'});
 const availabilityShell=createShellHttpFixture(()=>availabilityState);
 const availabilityPage=await browser.newPage({viewport:{width:1280,height:950},extraHTTPHeaders:headers});
 availabilityPage.on('pageerror',error=>errors.push(error.message));
 result.availabilityIndependence={syntheticHTTPState:true,syntheticEventDelivery:true,backendTransitionsQualified:false,
  scenario:'application-check failure arrives after Settings navigation',existingFailureNavigationQualified:false,
  cases:availabilityCases,navigationCases:availabilityNavigationCases};
 try{
  await availabilityPage.addInitScript(installFixtureEvents);
  await availabilityPage.route('**/api/**',async route=>{
   const request=route.request(),path=new URL(request.url()).pathname,response=availabilityShell.response(request);
   if(response!==undefined)return route.fulfill({json:response});
   if(path==='/api/state')return route.fulfill({json:availabilityShell.state()});
   if(path==='/api/actions'&&request.method()==='GET')return route.fulfill({json:[]});
   if(path!=='/api/actions')return route.fulfill({json:{ok:true}});
   const envelope=request.postDataJSON(),command=envelope.action==='shell.command'?(envelope.args?.command||envelope.args):envelope;
   if(command.action?.startsWith('updates.')){
    availabilityActions.push(command.action);
    return route.fulfill({status:403,json:{accepted:false,error:'Availability UI fixture forbids update effects'}});
   }
   if(command.action==='view.update')availabilityState.view={...availabilityState.view,...command.args.patch};
   availabilityState.revision++;
   return route.fulfill({json:{accepted:true,state:availabilityShell.state()}});
  });
  await availabilityPage.goto(base);await availabilityPage.waitForSelector('#amp-one');await openSettingsPage(availabilityPage,'updates');
  const panel=availabilityPage.locator('[data-part="updates"]'),heading=panel.locator('[data-part="application-update"]').first();
  const summaryWarning=heading.locator('[data-part="application-check-attention"]');
  const summaryWarningText='Application check needs attention. '+failedAppCheck.detail+' Component results are separate.';
  await expect(panel.locator('[data-part="ecosystem-update-details"]')).not.toHaveAttribute('open','');
  assert.equal(await availabilityPage.evaluate(()=>window.amplifier.getState().updates.application.status),'not_checked');
  result.availabilityIndependence.uncheckedNavigationBaseline=true;
  for(const [phase,label,title] of [['checking','checking','Checking for updates'],['validating','validating','Updating Amplifier'],
   ['staged','pending','Finishing your update'],['installed','complete','Application check needs attention']]){
   availabilityState.updates=availabilityUpdates(phase);availabilityState.revision++;
   await availabilityPage.evaluate(value=>window.emitState(value),availabilityShell.state());
   for(const [size,width,height] of [['desktop',1280,950],['mobile',320,844]]){
    await availabilityPage.setViewportSize({width,height});
    await expect.poll(()=>availabilityPage.evaluate(()=>window.amplifier.getState().updates.application.status)).toBe('check_failed');
    await expect(heading.getByRole('heading',{level:4})).toHaveText(title);
    // Advanced details stays collapsed on arrival; failure visibility belongs to
    // the hero status and summary warning rather than auto-opening details.
    await expect(panel.locator('[data-part="ecosystem-update-details"]')).not.toHaveAttribute('open','');
    await expect(heading).not.toContainText('You’re up to date');
    await expect(panel.locator('[data-action="updates.install"]')).toHaveCount(0);
    if(phase==='installed'){
     await expect(summaryWarning).toHaveCount(0);
     await expect(heading.locator('#update-action-status')).toHaveText(failedAppCheck.detail);
     await expect(panel).not.toHaveAttribute('aria-busy','true');
     await expect(heading.locator('.a-progress-spinner')).toHaveCount(0);
     for(const button of await panel.locator('[data-action="updates.check"]').all())await expect(button).toBeEnabled();
     await expect(heading.locator('[data-action="updates.check"]')).toHaveText('Check for updates');
     await expect(panel.locator('[data-part="component-update-results"]')).toContainText('Independent fixture component · Updated');
    }else{
     await expect(summaryWarning).toHaveText(summaryWarningText);await expect(summaryWarning).toBeVisible();
     await expect(panel).toHaveAttribute('aria-busy','true');
     await expect(heading.locator('.a-update-overall .a-progress-spinner')).toBeVisible();
     await expect(panel.locator('[data-action="updates.check"]')).toBeDisabled();
     if(phase==='checking')await expect(heading).toContainText('Checking included components');
     if(phase==='validating'){
      await expect(heading.locator('.a-update-steps li[data-step="active"]')).toContainText('Verify');
      await expect(panel.locator('[data-part="update-batch"]')).toHaveCount(0);
     }
     if(phase==='staged')await expect(panel.locator('[data-part="component-update-results"]')).toContainText('Awaiting adoption');
    }
    const saved=await availabilityPage.evaluate(()=>{const u=window.amplifier.getState().updates;
     return {phase:u.phase,application:u.application,applicationResult:u.applicationResult,componentResults:u.componentResults};});
    assert.deepEqual(saved.application,failedAppCheck);assert.deepEqual(saved.applicationResult,confirmedAppResult);
    assert.equal(saved.phase,phase);assert.deepEqual(availabilityActions,[]);
    await expect.poll(()=>availabilityPage.locator('.a-dialog').evaluate(el=>el.scrollWidth-el.clientWidth),
     {message:'independent component progress and app guidance must fit the dialog'}).toBeLessThanOrEqual(1);
    await heading.scrollIntoViewIfNeeded();
    const screenshot=output+`-app-check-${label}-${size}.png`;
    await availabilityPage.screenshot({path:screenshot});
    let appFailureScreenshot;
    if(phase==='installed'){
     await heading.scrollIntoViewIfNeeded();
     appFailureScreenshot=output+`-app-check-attention-${size}.png`;
     await availabilityPage.screenshot({path:appFailureScreenshot});
    }
    availabilityCases.push({phase,size,width,screenshot,appFailureScreenshot,title:await heading.getByRole('heading',{level:4}).innerText(),
     busy:await panel.getAttribute('aria-busy')==='true',appFailureVisible:true,duplicateInstallAbsent:true,
     originalApplicationResultPreserved:true,applicationCheck:saved.application,componentResults:saved.componentResults});
   }
  }
  // A known failure followed by explicit Settings-section navigation keeps
  // Advanced details collapsed while keeping the summary warning visible.
  for(const phase of ['validating','staged']){
   await availabilityPage.setViewportSize({width:1280,height:950});
   availabilityState.updates=availabilityUpdates(phase);availabilityState.revision++;
   await availabilityPage.evaluate(value=>window.emitState(value),availabilityShell.state());
   await expect(heading.getByRole('heading',{level:4})).toHaveText(availabilityState.updates.currentStatus.title);
   const beforeNavigation=await availabilityPage.evaluate(()=>window.amplifier.getState().updates);
   const priorVisit=await availabilityPage.evaluate(()=>window.amplifier.getState().view.settingsRootVisit);
   const navDetails=panel.locator('[data-part="ecosystem-update-details"]');
   if(!await navDetails.evaluate(el=>el.open))await navDetails.locator('summary').first().click();
   await expect(navDetails).toHaveAttribute('open','');
   await openSettingsPage(availabilityPage,'updates');
   await expect.poll(()=>availabilityPage.evaluate(()=>window.amplifier.getState().view.settingsRootVisit)).not.toBe(priorVisit);
   for(const [size,width,height] of [['desktop',1280,950],['mobile',320,844]]){
    await availabilityPage.setViewportSize({width,height});
    await expect(panel.locator('[data-part="ecosystem-update-details"]')).not.toHaveAttribute('open','');
    await expect(summaryWarning).toHaveCount(1);await expect(summaryWarning).toHaveText(summaryWarningText);
    await expect(summaryWarning).toBeVisible();
    assert.equal(await summaryWarning.evaluate(element=>!!element.closest('details')),false);
    await expect(heading.getByRole('heading',{level:4})).toHaveText(availabilityState.updates.currentStatus.title);
    await expect(panel).toHaveAttribute('aria-busy','true');await expect(heading.locator('.a-update-overall .a-progress-spinner')).toBeVisible();
    await expect(panel.locator('[data-action="updates.check"]')).toBeDisabled();
    await expect(panel.locator('[data-action="updates.install"]')).toHaveCount(0);
    await expect(heading).not.toContainText('You’re up to date');
    if(phase==='staged')await expect(panel.locator('[data-part="component-update-results"]')).toContainText('Awaiting adoption');
    const afterNavigation=await availabilityPage.evaluate(()=>window.amplifier.getState().updates);
    assert.deepEqual(afterNavigation,beforeNavigation);assert.deepEqual(afterNavigation.application,failedAppCheck);
    assert.deepEqual(afterNavigation.applicationResult,confirmedAppResult);assert.deepEqual(availabilityActions,[]);
    await expect.poll(()=>availabilityPage.locator('.a-dialog').evaluate(el=>el.scrollWidth-el.clientWidth)).toBeLessThanOrEqual(1);
    await heading.scrollIntoViewIfNeeded();
    const screenshot=output+`-app-check-navigation-${phase}-${size}.png`;
    await availabilityPage.screenshot({path:screenshot});
    availabilityNavigationCases.push({phase,size,width,screenshot,detailsCollapsed:true,summaryWarningVisible:true,
     componentProgressBusy:true,duplicateInstallAbsent:true,originalApplicationResultPreserved:true,noUpdateEffects:true});
   }
  }
  assert.equal(availabilityNavigationCases.length,4);
  result.availabilityIndependence.existingFailureNavigationQualified=true;
 }catch(error){
  result.availabilityIndependence.failureObservation=await availabilityPage.evaluate(()=>{
   const state=window.amplifier?.getState(),details=document.querySelector('[data-part="ecosystem-update-details"]');
   return {phase:state?.updates?.phase,application:state?.updates?.application,currentStatus:state?.updates?.currentStatus,
    settingsRootVisit:state?.view?.settingsRootVisit,detailsOpen:details?.open};
  });
  await availabilityPage.screenshot({path:output+'-app-check-failed.png'});throw error;
 }
 finally{await availabilityPage.close()}
 assert.equal(availabilityCases.length,8);
 assert.deepEqual(await readObservations(),beforeAvailability);
 result.availabilityIndependence.originalApplicationResult=confirmedAppResult;
 result.availabilityIndependence.noUpdateEffects=true;
 assert.deepEqual(errors,[]);result.status='passed';result.checks={progress:true,partialSuccess:true,partialSuccessReload:true,staleAppResultExcluded:true,unconfirmedRestartExcluded:true,savedPreferences:true,unknownIntervalPreserved:true,explicitCheckFailureRetry:true,noInstallEffects:true,noPrematureActivation:true,waitingDistinct:true,activationBusy:true,duplicateInstallDisabled:true,reducedMotion:true,retryAfterFailure:true,completionRestoresControls:true,failureDistinct:true,reload:true,mobileOverflow:false};result.browserErrors=errors;result.browserVersion=browser.version();
 }
 }catch(error){result.status='failed';result.error=String(error);if(page)await page.screenshot({path:output+'-failed.png'});throw error}
finally{try{await browser?.close()}finally{fixture.kill('SIGTERM');await new Promise(resolve=>{if(fixture.exitCode!==null)return resolve();const timer=setTimeout(()=>{fixture.kill('SIGKILL');resolve()},10000);fixture.once('exit',()=>{clearTimeout(timer);resolve()})});result.fixtureLog=log;await writeFile(output+'.json',JSON.stringify(result,null,2));console.log(JSON.stringify(result));}}
