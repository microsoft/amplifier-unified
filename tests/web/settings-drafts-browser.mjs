import {finishFixture} from './fixture-lifecycle.mjs';
import {showComposerOption} from './composer-options-helpers.mjs';
import {openSettingsPage} from '../../.build/web-client/tests/browser-settings.mjs';
import {startSettingsFixture} from './settings-fixture.mjs';
import {chromium,expect} from '@playwright/test';
import assert from 'node:assert/strict';
const {base,stop}=await startSettingsFixture();
let browser,page,failure;const errors=[];
const secret='fixture-unsaved-key-keep-local';
// "Provider & access" is closed while credentials are configured, and Settings
// closes it again when it is entered anew. Take its summary once, as a person
// does, and require the section to be open.
const openAccess=async()=>{const access=page.locator('details.a-provider-access');if(!await access.evaluate(node=>node.open))await access.locator(':scope > summary').click();await expect(access).toHaveJSProperty('open',true)};
const open=async()=>{await page.evaluate(()=>window.amplifier.dispatch('view.update',{patch:{panel:'settings'}}));await openSettingsPage(page,'providers');await page.locator('[data-part=provider-settings] [data-collection-id=one] button').click();await openAccess();await page.locator('#provider-key-source').selectOption('private');await page.locator('#provider-key').fill(secret)};
const agentPanel=async panel=>{const result=await page.evaluate(async panel=>{const response=await fetch('/fixture/agent-view',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({clientId:window.amplifier.shellClientId,patch:{panel}})});return {ok:response.ok,body:await response.json()}},panel);assert.equal(result.ok,true,JSON.stringify(result.body))};
try{
 browser=await chromium.launch({headless:true,args:process.env.CHROMIUM_SINGLE_PROCESS==='1'?['--single-process','--no-zygote']:[]});
 page=await browser.newPage({viewport:{width:1100,height:900},extraHTTPHeaders:{Authorization:'Bearer fixture-browser-control-token'}});
 page.on('pageerror',error=>errors.push(error.message));
 await page.goto(base+'/');await page.waitForSelector('#amp-one');
 await open();
 await page.getByRole('button',{name:'Close panel',exact:true}).click();
 await expect(page.getByRole('alertdialog')).toBeVisible();
 await page.screenshot({path:'/tmp/charlie-unsaved-settings.png',animations:'disabled'});
 await page.getByRole('button',{name:'Keep settings open',exact:true}).click();
 await expect(page.locator('#provider-key')).toHaveValue(secret);
 await agentPanel(null);await expect(page.getByRole('alertdialog')).toBeVisible();
 await page.getByRole('button',{name:'Keep settings open',exact:true}).click();
 await expect(page.locator('#provider-key')).toHaveValue(secret);
 await page.waitForFunction(()=>window.amplifier.getState().view.panel==='settings');
 const selection=await page.evaluate(async()=>{const response=await fetch('/fixture/agent-selection',{method:'POST',
  headers:{'Content-Type':'application/json'},body:JSON.stringify({clientId:window.amplifier.getState().client.id})});
  return {ok:response.ok,body:await response.json()}});
 assert.equal(selection.ok,true,JSON.stringify(selection.body));
 assert.equal(selection.body.result.rendering,'unverified');
 await page.waitForFunction(id=>window.amplifier.getState().selectedSessionId===id,selection.body.result.selectedSessionId);
 // Settings may remain mounted across chat selection instead of requesting
 // discard. In either case the only private editor must survive.
 if(await page.getByRole('alertdialog').isVisible())
  await page.getByRole('button',{name:'Keep settings open',exact:true}).click();
 await expect(page.locator('#provider-key')).toHaveValue(secret);
 assert.equal(JSON.stringify(selection).includes(secret),false);
 if(!process.argv.includes('--agent-navigation-only')){
 await openSettingsPage(page,'voice');
 await page.getByRole('button',{name:'Close panel',exact:true}).click();
 await page.getByRole('button',{name:'Review and save',exact:true}).click();
 await expect(page.locator('#provider-key')).toHaveValue(secret);
 const state=await page.evaluate(()=>window.amplifier.getState());assert.equal(JSON.stringify(state).includes(secret),false);
 await page.getByRole('button',{name:'Save provider',exact:true}).click();
 await page.getByText('Provider saved. New conversations will use these settings.',{exact:true}).waitFor();
 await expect(page.getByText('You have unsaved settings changes. They are kept while Settings stays open.',{exact:true})).toHaveCount(0);
 await page.getByRole('button',{name:'Close panel',exact:true}).click();await expect(page.locator('.a-settings-experience')).toHaveCount(0);
 await open();await page.setViewportSize({width:390,height:844});
 await expect(page.locator('.a-settings-experience')).toHaveAttribute('data-compact','true');
 await page.waitForFunction(()=>history.state?.amplifierSettings?.index>0);
 await page.evaluate(()=>history.go(-history.state.amplifierSettings.index));
 await expect(page.getByRole('alertdialog')).toBeVisible();
 await page.getByRole('button',{name:'Keep settings open',exact:true}).click();
 await expect(page.locator('#provider-key')).toHaveValue(secret);
 await page.waitForFunction(()=>history.state?.amplifierSettings?.index>0);
 await page.getByRole('button',{name:'Close settings',exact:true}).click();
 await page.getByRole('button',{name:'Discard changes',exact:true}).click();await expect(page.locator('.a-settings-experience')).toHaveCount(0);
 await page.setViewportSize({width:1100,height:900});
 await page.evaluate(()=>window.amplifier.dispatch('view.update',{patch:{workSurface:'chat'}}));
 await page.getByRole('button',{name:'Model and reasoning settings',exact:true}).click();
 await showComposerOption(page,'provider');
 // A healthy picker offers the connection choice and leaves connection
 // management to Settings: it has no Manage connections link, even under
 // Advanced. The canonical Settings entry still reaches AI connections.
 await expect(page.getByRole('combobox',{name:/^Connection/})).toBeVisible();
 await showComposerOption(page,'advanced');
 await expect(page.getByRole('button',{name:'Manage connections',exact:true})).toHaveCount(0);
 await page.getByRole('button',{name:'Close chat options',exact:true}).click();
 await openSettingsPage(page,'ai-connections');
 await expect(page.locator('[data-part=ai-connections]')).toBeVisible();
 }
 assert.deepEqual(errors,[]);console.log(process.argv.includes('--agent-navigation-only')?'PASS: dirty close and agent dismissal guards, private Settings editor retained across explicit agent chat navigation, no secret in receipt.':'PASS: dirty close, agent dismissal guard, review, save, private state, mobile Back/cancel/discard, and picker management');
}catch(error){
 failure=error;
 console.error(error);
 try{await page.screenshot({path:'/tmp/charlie-settings-drafts-failure.png'})}catch(captureError){console.error('Failure screenshot unavailable:',captureError.message)}
 throw error;
}finally{await finishFixture({label:"Settings fixture",close:[["Settings browser",()=>browser?.close()]],stop,originalError:failure})}
