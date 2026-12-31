import {showFixtureConversation} from './browser-chat-pages.mjs';
import {settledAppearance,updateAppearance} from './settings-fixture.mjs';
import {ownFixture,finishFixture} from './fixture-lifecycle.mjs';
import {spawn} from 'node:child_process';
import {createServer} from 'vite';
import {chromium,expect} from '@playwright/test';
import {fileURLToPath} from 'node:url';
import assert from 'node:assert/strict';
import {mkdir} from 'node:fs/promises';
import {join} from 'node:path';
import {openSettingsPage} from '../../.build/web-client/tests/browser-settings.mjs';

const root=fileURLToPath(new URL('../../',import.meta.url));
const fixture=spawn(process.env.AMPLIFIER_TEST_PYTHON||root+'.venv/bin/python',['-u',root+'tests/fixtures/browser_detail_server.py',root],{stdio:['ignore','pipe','inherit']});
const stopFixture=ownFixture(fixture,{label:'Chat plan fixture'});
let browser,vite,failure;const errors=[];
try{
 const ready=await new Promise((resolve,reject)=>{let output='';const timer=setTimeout(()=>reject(Error('Fixture timeout')),20000);fixture.once('exit',code=>{clearTimeout(timer);reject(Error('Fixture exit '+code))});fixture.stdout.on('data',chunk=>{output+=chunk;for(const line of output.split('\n'))try{const value=JSON.parse(line);if(value.port){clearTimeout(timer);resolve(value)}}catch{}})});
 const target=`http://127.0.0.1:${ready.port}`,headers={Authorization:'Bearer fixture-detail-token','content-type':'application/json'};
 const control=async body=>{const response=await fetch(target+'/api/fixture/control',{method:'POST',headers,body:JSON.stringify(body)});assert.equal(response.status,200);return response.json()};
 const {alpha,beta}=await control({op:'heavy',messages:100,otherMessages:1,chars:50,nodes:0});
 await control({op:'chat-plan'});
 vite=await createServer({configFile:false,root:root+'.build/web-client',server:{host:'127.0.0.1',port:0,hmr:false,proxy:{'/api':{target,changeOrigin:true,ws:true,configure(proxy){for(const event of ['proxyReq','proxyReqWs'])proxy.on(event,request=>request.setHeader('Origin',target))}},'/branding':target}}});await vite.listen();
 browser=await chromium.launch({headless:true,args:process.env.CHROMIUM_SINGLE_PROCESS==='1'?['--single-process','--no-zygote']:[]});
 const page=await browser.newPage({viewport:{width:1280,height:900},extraHTTPHeaders:headers});page.on('pageerror',e=>errors.push(e.message));
 await page.goto(vite.resolvedUrls.local[0]);await showFixtureConversation(page);
 const placement=async value=>{
  await openSettingsPage(page,'appearance',{activate:(_label,control,options)=>control.click(options)});
  const advanced=page.locator('details.a-appearance-more');
  if(!await advanced.evaluate(el=>el.open))await advanced.locator(':scope > summary').click();
  const before=await settledAppearance(page),field=page.getByRole('combobox',{name:'Plan location',exact:true});
  await expect(field).toBeVisible();await field.selectOption(value);
  await page.waitForFunction(value=>{
   const a=window.amplifier.getState().appearance;
   return a.effective.planPlacement===value&&a.renderedPreferences.planPlacement===value;
  },value);
  const after=await settledAppearance(page);
  assert.equal(after.namespace,before.namespace);assert.equal(after.generation,before.generation);
  assert.equal(after.activeScope,before.activeScope);assert.equal(after.effective.planPlacement,value);
  await expect(field).toHaveValue(value);await expect(field).toBeEnabled();
  await page.getByRole('button',{name:'Close panel',exact:true}).click();
 };
 const plan=page.getByRole('region',{name:'Plan',exact:true});
 // The checklist shows what the agent last reported. It names the reported
 // in-progress item by its content, never by a runtime activity phrase.
 const reported='Reported in progress · Draft the team update';
 const status=async value=>{
  await control({op:'patch',sessions:{[alpha]:{status:value}}});
  await page.waitForFunction(([id,value])=>window.amplifier.getState().sessions.find(row=>row.id===id)?.status===value,[alpha,value]);
 };
 // Plans scroll inline with the conversation; none sits above the message
 // box. The host's default and the values that an earlier version saved
 // ("composer", "active") all show the plan inline. Only "overview" hides it.
 const inline=async()=>{
  await expect(plan).toHaveCount(1);await expect(plan).toHaveClass(/a-chat-plan-inline/);
  assert.equal(await plan.evaluate(el=>!!el.closest('.a-messages')),true);
  await expect(page.locator('.a-chat-plan-composer')).toHaveCount(0);
 };
 await inline();
 await expect(plan).toContainText('1 of 3 done');await expect(plan.getByRole('status')).toHaveText(reported);
 await expect(plan).not.toContainText('Drafting the team update');
 assert.equal((await settledAppearance(page)).effective.planPlacement,'composer');
 // An inline plan starts open. Each change renders optimistically. Reload only
 // after its durable save responds.
 const item=plan.getByText('Prepare a document to share',{exact:true});
 const expansionSaved=value=>page.waitForResponse(response=>{if(response.request().method()!=='POST'||!response.url().includes('/api/actions'))return false;const raw=response.request().postDataJSON(),body=raw.action==='shell.command'?raw.args:raw;return body.action==='view.update'&&body.args?.patch?.planExpanded?.[alpha]===value&&response.ok()});
 await expect(item).toBeVisible();
 const collapsedSaved=expansionSaved(false);
 await plan.locator('summary').click();await expect(item).toBeHidden();
 assert.equal((await(await collapsedSaved).json()).accepted,true);
 await page.reload();await expect(plan).toContainText('1 of 3 done');await expect(item).toBeHidden();
 await expect(plan.getByRole('status')).toHaveText(reported);
 const expandedSaved=expansionSaved(true);
 await plan.locator('summary').click();await expect(item).toBeVisible();
 assert.equal((await(await expandedSaved).json()).accepted,true);
 await page.reload();await expect(plan).toContainText('1 of 3 done');await expect(item).toBeVisible();
 await page.evaluate(id=>window.amplifier.dispatch('session.select',{id}),beta);
 await page.evaluate(id=>window.amplifier.dispatch('session.select',{id}),alpha);
 await expect(item).toBeVisible();
 // Settings offers the two remaining places and shows a saved earlier value as inline.
 await openSettingsPage(page,'appearance',{activate:(_label,control,options)=>control.click(options)});
 if(!await page.locator('details.a-appearance-more').evaluate(el=>el.open))await page.locator('details.a-appearance-more > summary').click();
 const location=page.getByRole('combobox',{name:'Plan location',exact:true});
 await expect(location).toHaveValue('inline');
 assert.deepEqual(await location.locator('option').evaluateAll(options=>options.map(option=>option.value)),['inline','overview']);
 await page.getByRole('button',{name:'Close panel',exact:true}).click();
 await placement('overview');
 await expect(plan).toHaveCount(0);
 await page.evaluate(()=>{const s=window.amplifier.getState();return window.amplifier.dispatch('canvas.visibility',{open:true,sessionId:s.selectedSessionId??null,canvasId:s.canvas?.id??null})});
 const canvas=page.locator('#workspace-canvas');
 await expect(canvas).toBeVisible();
 await expect(canvas).toHaveAttribute('data-navigation',/^(compact|tabs)$/);
 await canvas.getByRole('button',{name:'Chat overview',exact:true}).or(canvas.getByRole('tab',{name:'Chat overview',exact:true})).click();
 const overviewPlan=canvas.locator('.a-chat-plan-overview');
 await expect(overviewPlan).toBeVisible();
 await expect(overviewPlan.getByText('Prepare a document to share',{exact:true})).toBeVisible();
 assert.equal(await overviewPlan.evaluate(el=>!!el.closest('.a-messages')),false);
 await page.evaluate(()=>{const s=window.amplifier.getState();return window.amplifier.dispatch('canvas.visibility',{open:false,sessionId:s.selectedSessionId??null,canvasId:s.canvas?.id??null})});
 await placement('inline');
 await inline();
 await page.reload();await inline();await expect(plan).toContainText('1 of 3 done');
 // An interrupted or paused chat does not rewrite the reported checklist.
 await status('interrupted');
 await expect(plan.getByRole('status')).toHaveText(reported);await expect(plan).toContainText('1 of 3 done');
 await expect(plan).not.toContainText('Outcome unknown');
 await status('paused');
 await expect(plan.getByRole('status')).toHaveText(reported);await expect(plan).toContainText('1 of 3 done');
 await expect(plan).not.toContainText('Paused');
 // "active" once showed the plan only while a response ran. The host still
 // accepts that saved value; the plan now stays inline in every chat state.
 assert.equal((await updateAppearance(page,{planPlacement:'active'})).effective.planPlacement,'active');
 await inline();
 await control({op:'chat-plan',status:'working'});await inline();
 await control({op:'patch',sessions:{[alpha]:{status:'idle'}}});
 await page.waitForFunction(id=>window.amplifier.getState().sessions.find(row=>row.id===id)?.status==='idle',alpha);
 await inline();await expect(plan).toContainText('1 of 3 done');
 await page.setViewportSize({width:390,height:844});
 await expect(page.locator('.a-messages .a-chat-plan-inline')).toBeVisible();assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
 const bounds=await plan.boundingBox();assert.ok(bounds.x>=0&&bounds.x+bounds.width<=390,'The inline plan fits a narrow window');
 const output=process.env.AMPLIFIER_TEST_ARTIFACTS||'/tmp/chat-plan';await mkdir(output,{recursive:true});
 await page.screenshot({path:join(output,'chat-plan-app-mobile.png')});
 await control({op:'chat-plan',items:[],status:'idle'});await expect(plan).toHaveCount(0);
 assert.deepEqual(errors,[]);
 console.log('Plan passed: canonical todo result, paginated history, reload, persisted placement, pause, mobile, and cleared list.');
}catch(error){failure=error;throw error}
finally{await finishFixture({label:'Chat plan fixture',close:[['browser',()=>browser?.close()],['Vite',()=>vite?.close()]],stop:stopFixture,originalError:failure})}
