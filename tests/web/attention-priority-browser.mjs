// Real shared attention actions, synthetic update lifecycle, no providers or user data.
import {spawn} from 'node:child_process';
import {createServer} from 'vite';
import {chromium,expect} from '@playwright/test';
import {fileURLToPath} from 'node:url';
import {mkdir,writeFile} from 'node:fs/promises';
import assert from 'node:assert/strict';
const root=fileURLToPath(new URL('../../',import.meta.url));
const artifacts=process.env.AMPLIFIER_TEST_ARTIFACTS||'/tmp';
const installed=process.env.ATTENTION_INSTALLED==='1';
const fixture=spawn(process.env.AMPLIFIER_TEST_PYTHON||root+'.venv/bin/python',['-u',root+'tests/fixtures/browser_detail_server.py',process.env.ATTENTION_PACKAGE_PARENT||root],{stdio:['ignore','pipe','inherit']});
let browser,vite,currentPage;const errors=[],failedRequests=[];
try{
 await mkdir(artifacts,{recursive:true});
 const ready=await new Promise((resolve,reject)=>{let output='';const timer=setTimeout(()=>reject(Error('Fixture timeout')),30000);fixture.once('exit',code=>{clearTimeout(timer);reject(Error('Fixture exit '+code))});fixture.stdout.on('data',chunk=>{output+=chunk;for(const line of output.split('\n'))try{const value=JSON.parse(line);if(value.port){clearTimeout(timer);resolve(value)}}catch{}})});
 const target=`http://127.0.0.1:${ready.port}`,headers={Authorization:'Bearer fixture-detail-token','content-type':'application/json'};
 const control=async step=>{const response=await fetch(target+'/api/fixture/control',{method:'POST',headers,body:JSON.stringify({op:'attention-priority',step})});assert.equal(response.status,200);return response.json()};
 let url=target;
 if(!installed){vite=await createServer({configFile:false,root:root+'.build/web-client',server:{host:'127.0.0.1',port:0,hmr:false,proxy:{'/api':{target,changeOrigin:true,ws:true,configure(proxy){for(const event of ['proxyReq','proxyReqWs'])proxy.on(event,request=>request.setHeader('Origin',target))}},'/branding':target}}});await vite.listen();url=vite.resolvedUrls.local[0];}
 browser=await chromium.launch({headless:true});
 for(const narrow of [false,true]){
  const context=await browser.newContext({viewport:narrow?{width:390,height:844}:{width:1280,height:920},hasTouch:narrow,extraHTTPHeaders:headers});
  const page=await context.newPage();currentPage=page;page.on('pageerror',e=>errors.push(e.message));
  page.on('requestfailed',request=>failedRequests.push({url:request.url(),error:request.failure()?.errorText}));
  page.on('response',response=>{if(response.status()>=400)failedRequests.push({url:response.url(),status:response.status()})});
  await control('recover');const before=await control('seed');
  await page.goto(url);await page.locator('#amp-one').waitFor();
  const activity=page.getByRole('button',{name:/^Activity(?: \d+ (?:unread items|items needing attention))?$/});
  const options=page.getByRole('button',{name:'App options',exact:true});
  if(!await options.isVisible())await page.getByRole('button',{name:'Open navigation',exact:true}).click();
  await options.click();
  await activity.click();const inbox=page.getByRole('region',{name:'Activity to review',exact:true});
  await expect(inbox.getByText('All caught up.',{exact:true})).toBeVisible();
  await expect.poll(()=>page.evaluate(()=>window.amplifier.getState().attention.badgeUnread)).toBe(0);
  await expect(inbox.getByRole('button',{name:'Mark all reviewed',exact:true})).toBeDisabled();
  const news=inbox.locator('summary').filter({hasText:'News and receipts'});await news.click();await expect(inbox.getByText('Optional news 0',{exact:true})).toBeVisible();await news.click();
  await control('fail');const needs=inbox.getByRole('region',{name:'Needs action',exact:true});
  await expect(needs.locator('.a-attention-item')).toHaveCount(1);
  await expect(needs).toContainText('Current components remain active');
  await expect.poll(()=>page.evaluate(()=>window.amplifier.getState().attention.badgeUnread)).toBe(1);
  // Generic attention reading remains available. It never resolves a current
  // operation, and no separate historical-failure acknowledgment is offered.
  const review=needs.getByRole('button',{name:'Mark reviewed: Update could not finish',exact:true});
  await review.focus();await page.keyboard.press('Enter');
  await expect(needs).toContainText('Reviewed · still unresolved');
  await expect.poll(()=>page.evaluate(()=>window.amplifier.getState().attention.badgeUnread)).toBe(1);
  await expect(inbox.getByRole('button',{name:'Close unresolved notice',exact:true})).toHaveCount(0);
  await expect(inbox.getByRole('button',{name:'Mark as reviewed',exact:true})).toHaveCount(0);
  await control('distinct');
  await expect(needs.locator('.a-attention-item')).toHaveCount(1);
  const open=needs.getByRole('button',{name:/^Update could not finish/});
  if(narrow)await open.tap();else{await open.focus();await page.keyboard.press('Enter')}
  const updates=page.locator('[data-part="updates"]');
  await expect(updates).toBeVisible();
  await expect(page.getByRole('status',{name:'Overall update status'})).toContainText('Update could not finish');
  await expect(updates.locator('[data-part="current-update-failure-context"]')).toHaveCount(0);
  await expect(updates.locator('[data-part="update-diagnostics"] .a-update-diagnostic-details')).toHaveCount(0);
  await page.screenshot({path:`${artifacts}/attention-${installed?'installed':'source'}-${narrow?'narrow':'desktop'}-updates.png`,fullPage:true});
  // A completed check removes the current error. The earlier events remain
  // failed and inspectable; no review click is needed to get a quiet status.
  const checked=await control('check');
  assert.ok(checked.state.updates.diagnostics.events.some(event=>event.status==='failed'));
  await expect.poll(()=>page.evaluate(()=>window.amplifier.getState().updates.currentStatus.actionRequired)).toBe(false);
  await expect(updates).not.toContainText('Update could not finish');
  await page.reload();await page.locator('#amp-one').waitFor();
  await page.evaluate(()=>window.amplifier.dispatch('view.update',{patch:{panel:'activity'}}));
  await expect(needs).toHaveCount(0);
  await expect(inbox.getByText('All caught up.',{exact:true})).toBeVisible();
  await expect.poll(()=>page.evaluate(()=>window.amplifier.getState().attention.badgeUnread)).toBe(0);
  const preference=inbox.getByRole('checkbox',{name:'Count finished responses in the app badge',exact:true});
  await preference.check();await expect(preference).toBeEnabled();await preference.uncheck();await expect(preference).toBeEnabled();
  assert.ok(await inbox.evaluate(el=>el.scrollWidth<=el.clientWidth+1));
  // A real pending replacement is still actionable and cannot be dismissed by
  // reading notices. History removal must not hide uncertain current effects.
  await control('uncertainty');
  await expect(needs.locator('.a-attention-item')).toHaveCount(1);
  await expect(needs).toContainText('Installation needs verification');
  await inbox.getByRole('button',{name:'Mark all reviewed',exact:true}).click();
  await expect(needs).toContainText('Reviewed · still unresolved');
  await expect.poll(()=>page.evaluate(()=>window.amplifier.getState().attention.badgeUnread)).toBe(1);
  await expect(needs.getByRole('button',{name:'Close unresolved notice',exact:true})).toHaveCount(0);
  await page.screenshot({path:`${artifacts}/attention-${installed?'installed':'source'}-${narrow?'narrow':'desktop'}-uncertain.png`,fullPage:true});
  const after=await control('recover');
  await expect(needs).toHaveCount(0);
  await expect(inbox.getByText('All caught up.',{exact:true})).toBeVisible();
  assert.ok(after.state.updates.diagnostics.events.some(event=>event.status==='failed'));
  assert.equal(after.runtimeStarts,before.runtimeStarts);assert.equal(after.runtimeSends,before.runtimeSends);
  await context.close();
 }
 assert.deepEqual(errors,[]);
 console.log('PASS attention priority: quiet 53 notices + 3 receipts; one current failure; generic read without resolution; completed check quiet with failed history preserved; pending replacement remains actionable; no failure-review controls; keyboard + touch; desktop + narrow; '+(installed?'installed':'source')+' boundary.');
}catch(error){
 console.error('Browser diagnostics:',JSON.stringify({errors,failedRequests}));
 if(currentPage&&!currentPage.isClosed()){
  await currentPage.screenshot({path:`${artifacts}/attention-failed-${installed?'installed':'source'}.png`,fullPage:true});
  await writeFile(`${artifacts}/attention-failed-${installed?'installed':'source'}.html`,await currentPage.content());
 }
 throw error;
}finally{await browser?.close();await vite?.close();fixture.kill('SIGTERM');await new Promise(resolve=>fixture.exitCode!==null?resolve():fixture.once('exit',resolve));}
