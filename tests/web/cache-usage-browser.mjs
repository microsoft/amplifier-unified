import {openSettingsPage} from './browser-settings.mjs';
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import {fileURLToPath} from 'node:url';
import assert from 'node:assert/strict';
import {chromium,expect} from '@playwright/test';

const fixture=spawn(process.env.AMPLIFIER_TEST_PYTHON||fileURLToPath(new URL('../../.venv/bin/python',import.meta.url)),[fileURLToPath(new URL('../../tests/fixtures/cache_usage_ui_server.py',import.meta.url))],{stdio:['ignore','pipe','inherit']});
let browser, failure;
try{
 const url=await new Promise((resolve,reject)=>{
  const timer=setTimeout(()=>reject(Error('Cache usage fixture timed out')),15000);let output='';
  fixture.once('exit',code=>{clearTimeout(timer);reject(Error('Cache usage fixture exited '+code))});
  fixture.stdout.on('data',chunk=>{output+=chunk;for(const line of output.split('\n')){try{const value=JSON.parse(line);if(value.url){clearTimeout(timer);resolve(value.url)}}catch{}}});
 });
 browser=await chromium.launch({headless:true});
 const page=await browser.newPage({viewport:{width:1100,height:900},extraHTTPHeaders:{Authorization:'Bearer fixture-browser-control-token'}});
 const errors=[];page.on('pageerror',error=>errors.push(error.message));
 await page.goto(url);
 await page.locator('#amp-one').waitFor();
 // The empty fixture opens connection setup once discovery finishes. Wait for
 // that real transition so it cannot redirect Settings after Updates opens.
 await page.waitForFunction(()=>window.amplifier.getState().view?.setupJourney==='connect');
 await openSettingsPage(page,'updates');
 const details=page.locator('[data-part=ecosystem-update-details]');
 // Raw cached source inventory is intentionally omitted from the simplified
 // Updates UI while preserving the underlying source items in host state.
 await expect(details).toBeVisible();
 await expect(details).not.toHaveAttribute('open','');
 await expect(page.locator('#update-issues-list,#unknown-source-issues-list,#available-updates-list,#update-sources-list')).toHaveCount(0);
 await expect.poll(()=>page.evaluate(()=>(window.amplifier.getState().updates?.items||[]).length)).toBe(5);
 const initialItems=await page.evaluate(()=>window.amplifier.getState().updates?.items||[]);
 assert.equal(initialItems.length,5,'All five cached source items remain preserved in host state');
 assert.ok(initialItems.some(item=>item.label==='Configured bundle'&&item.status==='check_failed'));
 assert.ok(initialItems.some(item=>item.label==='Historical branch'&&item.usage==='unknown'));
 assert.ok(initialItems.some(item=>item.label==='Edited dependency'&&item.usage==='unknown'));
 assert.ok(initialItems.some(item=>item.label==='Indirect dependency'&&item.status==='update'));
 assert.ok(initialItems.some(item=>item.label==='Pinned dependency'&&item.status==='pinned'));
 await expect(page.getByRole('button',{name:'Update Amplifier',exact:true})).toBeEnabled();
 await details.locator(':scope > summary').click();
 await expect(details).toHaveAttribute('open','');
 await expect(details.getByRole('button',{name:'Copy diagnostics',exact:true})).toBeVisible();
 await expect(page.locator('#update-issues-list,#unknown-source-issues-list,#available-updates-list,#update-sources-list')).toHaveCount(0);
 await details.scrollIntoViewIfNeeded();
 await page.screenshot({animations:'disabled',path:'/tmp/amplifier-cache-usage-desktop.png'});
 const check=page.locator('button[data-action="updates.check"]');
 await expect(check).toBeEnabled();
 await check.click();
 await expect.poll(async()=>await (await page.request.get(url+'/fixture')).json()).toEqual(['check']);
 // The check publishes authoritative health for the deliberately failed source
 // rows. The same install action is then labeled "Try update again"; wait for
 // that terminal publication, not just the fixture's earlier call recording.
 await page.waitForFunction(()=>window.amplifier.getState().updates?.phase==='checked');
 const install=page.locator('button[data-action="updates.install"]');
 await expect(install).toHaveAccessibleName('Try update again');
 await expect(install).toBeEnabled();
 await install.click();
 await expect.poll(async()=>await (await page.request.get(url+'/fixture')).json()).toEqual(['check','install']);
 await page.setViewportSize({width:390,height:844});
 await details.scrollIntoViewIfNeeded();
 assert.ok(await page.locator('.a-dialog').evaluate(el=>el.scrollWidth<=el.clientWidth));
 await page.screenshot({animations:'disabled',path:'/tmp/amplifier-cache-usage-mobile.png'});
 const finalItems=await page.evaluate(()=>window.amplifier.getState().updates?.items||[]);
 assert.equal(finalItems.length,5,'Pinned and unknown source rows remain intact after check/install');
 assert.ok(finalItems.some(item=>item.label==='Pinned dependency'&&item.status==='pinned'));
 assert.deepEqual(errors,[]);
 console.log('Cache usage UI passed: raw source inventory omitted while preserving host items, indirect updates installable, synthetic check/install controls, preserved pins, desktop and mobile layout.');
}catch(error){failure=error;throw error}
finally{
 const cleanupErrors=[];
 try{await browser?.close()}catch(error){cleanupErrors.push(error)}
 try{
  if(fixture.exitCode===null&&fixture.signalCode===null){
   const exited=once(fixture,'exit');
   let timer;
   fixture.kill('SIGTERM');
   try{
    await Promise.race([exited,new Promise((_,reject)=>{
     timer=setTimeout(()=>{
      fixture.kill('SIGKILL');
      reject(Error('Cache usage fixture did not finish graceful shutdown within 5 seconds'));
     },5000);
    })]);
   }finally{clearTimeout(timer)}
  }
  assert.equal(fixture.exitCode,0,'Cache usage fixture must finish its cleanup');
  assert.equal(fixture.signalCode,null,'Cache usage fixture must exit normally');
 }catch(error){cleanupErrors.push(error)}
 if(cleanupErrors.length)throw new AggregateError([...(failure?[failure]:[]),...cleanupErrors],'Cache usage cleanup failed');
}
