// Real host persistence and bundled UI; no updater, installer, model or external request.
import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {mkdir,readFile,writeFile} from 'node:fs/promises';
import {fileURLToPath} from 'node:url';
import {chromium,expect} from '@playwright/test';
import {openSettingsPage} from '../../.build/web-client/tests/browser-settings.mjs';
import {finishFixture} from './fixture-lifecycle.mjs';
import {startSettingsFixture} from './settings-fixture.mjs';

const root=fileURLToPath(new URL('../../',import.meta.url));
const out=process.env.AMPLIFIER_TEST_ARTIFACTS;
if(!out)throw Error('Owned AMPLIFIER_TEST_ARTIFACTS is required');
await mkdir(out,{recursive:true});
const {base,stop}=await startSettingsFixture({SETTINGS_UPDATE_CHANNEL_FIXTURE:'1'});
const repairURL='https://github.com/microsoft/amplifier-unified/blob/main/docs/RESET.md';
const actions=[],errors=[],external=[],servedAssets={},assetReads=[],selections=[];
let browser,page,failure,result={status:'failed'};
try{
 browser=await chromium.launch({headless:true});
 const context=await browser.newContext({viewport:{width:1180,height:900},
  extraHTTPHeaders:{Authorization:'Bearer fixture-browser-control-token'}});
 await context.route('**/*',route=>{
  const url=route.request().url();
  if(url.startsWith(base+'/'))return route.continue();
  external.push(url);
  if(url===repairURL)return route.fulfill({status:200,contentType:'text/plain',body:'Repair help intercepted locally.'});
  return route.abort();
 });
 page=await context.newPage();page.setDefaultTimeout(8000);
 page.on('pageerror',error=>errors.push(error.message));
 page.on('request',request=>{
  if(request.method()==='POST'&&new URL(request.url()).pathname==='/api/actions')actions.push(request.postDataJSON());
 });
 page.on('response',response=>{
  const url=new URL(response.url());
  if(url.origin===base&&url.pathname.startsWith('/assets/')&&response.ok())
   assetReads.push(response.body().then(body=>{servedAssets[url.pathname.slice(1)]=createHash('sha256').update(body).digest('hex')}));
 });
 const observed=async()=>{
  const response=await page.request.get(base+'/fixture/update-channel-observations');
  assert.ok(response.ok(),`Fixture observation returned HTTP ${response.status()}`);return response.json();
 };
 await page.goto(base+'/');await page.waitForSelector('#amp-one');
 await openSettingsPage(page,'updates');
 await expect.poll(async()=>(await observed()).session.status).not.toBe('stopping');
 const before=await observed(),channel=page.getByLabel('Update channel',{exact:true});
 assert.equal(before.session.interruptionRevision,1);
 assert.equal(before.session.messages[0].id,'channel-retained-message');
 await expect(channel).toHaveValue('recommended');
 await expect(page.getByLabel('Keep Amplifier up to date',{exact:true})).not.toBeChecked();
 const preferences={...before.preferences};delete preferences.channel;
 for(const name of ['preview','experimental']){
  const responsePromise=page.waitForResponse(response=>response.request().method()==='POST'
   &&response.url().endsWith('/api/actions')&&response.request().postDataJSON()?.action==='settings.update');
  await channel.selectOption(name);
  const response=await responsePromise;assert.ok(response.ok());assert.equal((await response.json()).accepted,true);
  await expect.poll(async()=>(await observed()).savedPreferences.channel).toBe(name);
  const after=await observed();
  assert.deepEqual(after.preferences,{...preferences,channel:name});
  assert.deepEqual(after.savedPreferences,after.preferences);
  assert.deepEqual(after.session,before.session);assert.equal(after.selectedSessionId,before.selectedSessionId);
  assert.deepEqual(after.calls,[]);
  await page.reload();await page.waitForSelector('#amp-one');await openSettingsPage(page,'updates');
  await expect(channel).toHaveValue(name);
  await expect(page.getByLabel('Keep Amplifier up to date',{exact:true})).not.toBeChecked();
  selections.push({channel:name,persisted:true,reloaded:true});
 }
 const repair=page.getByRole('link',{name:'Repair Amplifier',exact:true});
 await expect(repair).toHaveAttribute('href',repairURL);await expect(repair).toHaveAttribute('target','_blank');
 assert.deepEqual(new Set((await repair.getAttribute('rel')).split(/\s+/)),new Set(['noopener','noreferrer']));
 const beforeRepair=await observed();
 const popupPromise=context.waitForEvent('page');await repair.click();const popup=await popupPromise;
 await expect(popup.locator('body')).toHaveText('Repair help intercepted locally.');
 assert.equal(popup.url(),repairURL);assert.equal(await popup.evaluate(()=>window.opener),null);await popup.close();
 assert.deepEqual(await observed(),beforeRepair);
 assert.deepEqual(actions.filter(row=>row.action==='settings.update').map(row=>row.args.patch),
  [{updates:{channel:'preview'}},{updates:{channel:'experimental'}}]);
 assert.deepEqual(actions.filter(row=>row.action.startsWith('updates.')||/reset|repair/i.test(row.action)
  ||['conversation.send','conversation.stop','conversation.resume'].includes(row.action)),[]);
 assert.deepEqual(external,[repairURL]);assert.deepEqual(errors,[]);
 await Promise.all(assetReads);assert.ok(Object.keys(servedAssets).length);
 for(const [path,digest] of Object.entries(servedAssets))
  assert.equal(createHash('sha256').update(await readFile(root+'amplifier_web/static/'+path)).digest('hex'),digest);
 await page.screenshot({path:out+'/updates-experimental.png'});
 result={status:'passed',selections,manualUpdatePreferencePreserved:true,chatAndStopPreserved:true,
  repair:{externalLink:true,interceptedLocally:true,updateOrResetAction:false},servedAssets,
  client:JSON.parse(await readFile(root+'components/web-client.source.json','utf8')),
  limits:['Synthetic isolated host; no actual package installation, update, repair, provider request or external network.']};
}catch(error){failure=error;result.error=String(error);throw error}
finally{
 try{await finishFixture({label:'Update channels',close:[['browser',async()=>{await browser?.close();result.browserClosed=true}]],
  stop:async()=>{result.fixtureExit=await stop()},originalError:failure})}
 catch(error){result.status='failed';result.cleanupError=String(error);throw error}
 finally{await writeFile(out+'/result.json',JSON.stringify(result,null,2)+'\n')}
}
console.log(JSON.stringify(result));
