// Actual compiled App + AppService. Adapted from the retained durable-pair004
// journey; existing serial runner owns processes and cleanup. No real provider.
import {spawn} from 'node:child_process';
import {mkdir,readFile,rm,writeFile} from 'node:fs/promises';
import {join,resolve} from 'node:path';
import {fileURLToPath} from 'node:url';
import assert from 'node:assert/strict';
import {chromium,expect} from '@playwright/test';
import {ownFixture,finishFixture} from './fixture-lifecycle.mjs';
import {showFixtureConversation} from './browser-chat-pages.mjs';

const root=fileURLToPath(new URL('../../',import.meta.url));
const out=resolve(process.env.AMPLIFIER_TEST_ARTIFACTS||join(root,'output/suggestion-readiness/browser'));
const run=join(out,'state');
const installed=process.env.AMPLIFIER_TEST_INSTALLED_STATIC==='1';
const python=process.env.AMPLIFIER_TEST_PYTHON||join(root,'.venv/bin/python');
const expectedClient=process.env.AMPLIFIER_EXPECTED_CLIENT||JSON.parse(await readFile(join(root,'components/web-client.source.json'))).source.revision;
const report={passed:false,scope:'Compiled client and actual source/installed host with a scripted provider; no real account acceptance',installed,cases:{},phases:[],pageErrors:[],external:[],unknownAcknowledgements:[]};
await mkdir(out,{recursive:true});
let browser,context,page,active,origin,primary,dropUnknown=false,unknownId;
const save=()=>writeFile(join(out,'report.json'),JSON.stringify(report,null,2)+'\n');
const bounded=(promise,ms,label)=>new Promise((yes,no)=>{
 const timer=setTimeout(()=>no(Error(label)),ms);promise.then(value=>{clearTimeout(timer);yes(value)},error=>{clearTimeout(timer);no(error)});
});

async function start(phase){
 const child=spawn(python,['-I','-B',join(root,'tests/fixtures/suggestion_readiness_ui_server.py'),root,run,phase],
  {cwd:root,env:{...process.env,AMPLIFIER_EXPECTED_CLIENT:expectedClient},stdio:['ignore','pipe','pipe']});
 const stop=ownFixture(child,{label:'Suggestion '+phase,timeoutMs:15000});
 const entry={phase,pid:child.pid,stderr:''};report.phases.push(entry);let buffer='';
 active={child,stop,entry};
 child.stderr.on('data',data=>{entry.stderr=(entry.stderr+data).slice(-16000)});
 const ready=await bounded(new Promise((yes,no)=>{
  child.once('error',no);child.once('exit',(code,signal)=>no(Error(`Fixture exited before ready: ${code}/${signal}`)));
  child.stdout.on('data',data=>{buffer+=data;for(let end;(end=buffer.indexOf('\n'))>=0;){
   const line=buffer.slice(0,end);buffer=buffer.slice(end+1);let value;try{value=JSON.parse(line)}catch{continue}
   if(value.origin)yes(value);
  }});
 }),45000,'Suggestion fixture readiness timed out');
 assert.equal(ready.pid,child.pid);assert.equal(ready.installed,installed);
 assert.equal(ready.component.source.revision,expectedClient);
 entry.ready=ready;active={child,stop,entry,ready};origin=ready.origin;await save();return active;
}
async function stop(){
 if(!active)return;const owned=active;active=null;
 owned.entry.exit=await owned.stop();await save();
}
const facts=async()=>{
 const response=await context.request.get(origin+'/api/fixture/suggestions',{timeout:10000});
 assert.equal(response.status(),200);return response.json();
};
const control=async value=>{
 const response=await context.request.post(origin+'/api/fixture/suggestions',{
  headers:{'X-Suggestion-Fixture':'synthetic-control',Origin:origin},data:value,timeout:10000});
 assert.equal(response.status(),200);return response.json();
};
const act=(action,args)=>page.evaluate(async({action,args})=>{
 const response=await window.amplifier.dispatch(action,args);
 if(!response.accepted)throw Error(JSON.stringify(response));return response.result;
},{action,args});
const probes=(info,sid)=>info.events.filter(row=>row.event==='probe'&&(!sid||row.sessionId===sid));
const requests=(info,sid)=>info.requests.filter(row=>row.action==='session.suggestion.request'&&row.args.sessionId===sid);
async function settledReceipt(sid){
 await expect.poll(async()=>{const info=await facts();return info.records.find(row=>row.sessionId===sid&&row.status!=='pending')?.status},{timeout:15000}).not.toBeUndefined();
 return (await facts()).records.find(row=>row.sessionId===sid&&row.status!=='pending');
}
async function busyIdle(name,sid){
 await control({kind:'status',session:name,status:'working'});
 await page.waitForFunction(sid=>window.amplifier.getState().sessions.find(row=>row.id===sid)?.status==='working',sid);
 await control({kind:'status',session:name,status:'idle'});
 await page.waitForFunction(sid=>window.amplifier.getState().sessions.find(row=>row.id===sid)?.status==='idle',sid);
}

try{
 await rm(run,{recursive:true,force:true});
 const first=await start('bootstrap');unknownId=first.ready.seed.sessions.unknown;
 browser=await chromium.launch({headless:true});
 context=await browser.newContext({viewport:{width:1280,height:1000},serviceWorkers:'block'});
 await context.route('**/*',async route=>{
  const url=new URL(route.request().url());
  if(url.origin!==origin){report.external.push(url.origin);return route.abort()}
  if(dropUnknown&&url.pathname==='/api/actions'&&route.request().method()==='POST'){
   const command=route.request().postDataJSON();
   if(command.action==='session.suggestion.request'&&command.args.sessionId===unknownId){
    dropUnknown=false;
    const response=await route.fetch({maxRetries:0,maxRedirects:0});
    assert.equal(response.status(),200);
    await expect.poll(async()=>probes(await facts(),unknownId).length).toBe(1);
    report.unknownAcknowledgements.push({requestId:command.args.requestId,hostReceipt:(await response.json()).result});
    // Lose only the transport acknowledgement after actual provider admission.
    // The host owns the pending job, claim and eventual terminal disposition.
    return route.abort('connectionclosed');
   }
  }
  return route.continue();
 });
 page=await context.newPage();page.setDefaultTimeout(15000);page.on('pageerror',error=>report.pageErrors.push(error.message));
 await page.goto(origin);
 await page.getByLabel('Username',{exact:true}).fill('fixture');
 await page.getByLabel('Password',{exact:true}).fill('fixture');
 await page.getByRole('button',{name:'Sign in',exact:true}).click();
 await showFixtureConversation(page,{navPinned:false});
 await page.getByRole('button',{name:/^Close (panel|settings)$/i}).click();
 const sid=first.ready.seed.sessions.ready;
 // A snapshot may show working before the HTTP idle refusal arrives. Assistance
 // is correctly hidden then with zero helper probes.
 await expect.poll(async()=>requests(await facts(),sid)[0]?.receipt?.status,{timeout:15000}).toBe('idle');
 let info=await facts();const held=requests(info,sid)[0];
 assert.equal(held.receipt.status,'idle');assert.equal(info.saved,0);assert.equal(probes(info).length,0);
 report.readinessReceipt=held.receipt;
 const selected=info.settings,savedPreferences=info.savedPreferences,selectionBinding=info.selectionBinding;
 await busyIdle('ready',sid);
 const ghost=()=>page.getByRole('button',{name:'Use suggested message'});
 await expect(ghost()).toBeVisible();
 info=await facts();const ready=info.records.find(row=>row.sessionId===sid&&row.status==='ready');
 assert(ready);assert.equal(probes(info,sid).length,1);assert.equal(requests(info,sid).length,2);
 assert.notEqual(requests(info,sid)[1].args.requestId,held.args.requestId);
 assert.equal(info.saved,1);assert.deepEqual(info.settings,selected);assert(info.settingsUnchanged);
 report.cases.readiness={status:held.receipt.status,recovered:true,completionCount:1,selectionUnchanged:true};
 await page.screenshot({path:join(out,'ready.png')});

 const waitClientFailed=(sid,count)=>expect.poll(async()=>
  (await facts()).requests.filter(row=>
   ['session.suggestion.request','session.suggestion.status'].includes(row.action)&&
   row.args?.sessionId===sid&&row.receipt?.status==='failed'
  ).length,{timeout:15000}).toBe(count);
 const paid=first.ready.seed.sessions.paid;
 await act('session.select',{id:paid});await showFixtureConversation(page,{navPinned:false});
 const failed=await settledReceipt(paid);assert.equal(failed.status,'failed');
 await waitClientFailed(paid,1);
 assert.equal(probes(await facts(),paid).length,1);
 assert.equal(requests(await facts(),paid).length,1);
 // Persistent failures retry on re-eligibility only up to MAX_FAILURES (3), then enter cooldown.
 for(const attempt of [2,3]){
  await busyIdle('paid',paid);
  await expect.poll(async()=>probes(await facts(),paid).length,{timeout:15000}).toBe(attempt);
  await waitClientFailed(paid,attempt);
 }
 // Once cooldown is active, further status/chat transitions must not issue another request or probe.
 await busyIdle('paid',paid);
 await act('session.select',{id:sid});await act('session.select',{id:paid});
 info=await facts();assert.equal(probes(info,paid).length,3);
 assert.equal(requests(info,paid).length,3,'Cooldown must stop failure retries after the bounded attempt cap');
 report.cases.paidOutcome={status:failed.status,completionAttempts:3,cooldownBounded:true};

 dropUnknown=true;
 await act('session.select',{id:unknownId});await showFixtureConversation(page,{navPinned:false});
 await expect.poll(()=>report.unknownAcknowledgements.length).toBe(1);
 // While the admitted completion is still pending on the host, re-selecting reuses it without replay.
 await act('session.select',{id:sid});await act('session.select',{id:unknownId});
 await expect.poll(async()=>probes(await facts(),unknownId).length).toBe(1);
 await control({kind:'release-unknown'});
 await settledReceipt(unknownId);
 info=await facts();const probesBeforeRestart=probes(info).length;
 assert.equal(probes(info,unknownId).length,1);
 report.cases.unknownAcknowledgement={acknowledgementLostAfterAdmission:true,completionAttempts:1,notReplayed:true};

 // Keep cookies, replace the actual host process, then open a fresh page.
 // This proves durable restoration, not mounted-controller old-ID continuity.
 // The reopened service starts with an empty volatile receipt map.
 await act('session.select',{id:sid});
 await page.close();await stop();
 const reopened=await start('reopen');assert.notEqual(reopened.ready.pid,first.ready.pid);
 assert.equal(reopened.ready.origin,first.ready.origin);assert.deepEqual(reopened.ready.initial.records,[]);
 assert.equal(reopened.ready.initial.saved,1);assert.equal(probes(reopened.ready.initial).length,probesBeforeRestart);
 page=await context.newPage();page.on('pageerror',error=>report.pageErrors.push(error.message));
 await page.goto(origin);await showFixtureConversation(page,{navPinned:false});
 await act('session.select',{id:sid});await expect(ghost()).toBeVisible();
 info=await facts();const restored=info.records.find(row=>row.sessionId===sid&&row.status==='ready');
 assert.equal(restored.sourceKey,ready.sourceKey);assert.equal(restored.suggestion,ready.suggestion);assert.equal(restored.reused,true);
 assert.equal(probes(info).length,probesBeforeRestart,'Actual restart/cache restoration must not dispatch another completion');
 // Discovery revisions bind this process's catalog and may change on restart.
 // Compare actual saved intent and stable configured connection instead.
 const {revision:beforeRevision,...beforeSelection}=selected;
 const {revision:afterRevision,...afterSelection}=info.settings;
 assert.deepEqual(afterSelection,beforeSelection);assert.deepEqual(info.savedPreferences,savedPreferences);
 assert.deepEqual(info.selectionBinding,selectionBinding);assert.deepEqual(info.writes,[]);assert.deepEqual(info.runtimeEffects,[]);
 assert.equal(await page.evaluate(()=>window.amplifier.getState().view?.draft||''),'');
 report.cases.restartRestore={sameGeneration:true,sameSuggestion:true,savedResults:info.saved,newProcess:true,freshPage:true,noInferenceReplay:true};
 report.cases.noSetupMutation={settingsUnchanged:info.settingsUnchanged,savedPreferencesUnchanged:true,selectionBindingUnchanged:true,discoveryRevisions:{before:beforeRevision,after:afterRevision},writes:info.writes,runtimeEffects:info.runtimeEffects};
 report.final=info;assert.deepEqual(report.external,[]);assert.deepEqual(report.pageErrors,[]);
}catch(error){
 primary=error;report.error=error.stack||String(error);
 if(context&&active?.ready){try{report.failureFacts=await facts()}catch(problem){report.failureFactsError=String(problem)}}
 if(page&&!page.isClosed()){try{report.failureClient=await page.evaluate(()=>{
  const state=window.amplifier?.getState(),session=state?.sessions?.find(row=>row.id===state.selectedSessionId);
  return {selectedSessionId:state?.selectedSessionId,status:session?.status,view:state?.view,
   messages:session?.messages?.map(row=>({id:row.id,role:row.role,delivery:row.delivery,inputStatus:row.inputStatus}))};
 })}catch(problem){report.failureClientError=String(problem)}}
}
finally{
 try{await finishFixture({label:'Suggestion readiness',close:[['Chromium',()=>browser?.close()]],stop,originalError:primary})}
 catch(error){primary??=error;report.cleanupError=error.stack||String(error)}
 report.passed=!primary;await save();
}
if(primary)throw primary;
console.log('PASS: actual source/installed host suggestion readiness, non-replay and restart restoration');
