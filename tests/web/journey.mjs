// One person's task from start to finish, on the production host and assets
// with a synthetic runtime. A journey is not a detail check:
//  - every step is a click, typed text or a key on a control that a person
//    finds by its role and name;
//  - every wait is for something a person sees: a text, the focus, a control;
//  - it reads no page state, lists no requests, measures nothing, changes no
//    width and repeats nothing.
// Each step has a title in a person's words. A failure names the steps that
// were reached and the one it stopped at, and keeps the screen as it was.
// Run one from the repository root, after the client is built:
//   node tests/web/journey-drafts-browser.mjs
// With AMPLIFIER_TEST_ARTIFACTS set to a folder, a failure leaves its screen there.
// What happens around the person (an update arrives, the network drops, the
// assistant asks something) is not a step of the person. It goes through
// `world`, the fixture's own control address, and never performs or replaces
// the step that the journey is about.
import {observeFixtureShutdown} from './fixture-readiness.mjs';
import {ownFixture,finishFixture} from './fixture-lifecycle.mjs';
import {fixturePython} from './fixture-python.mjs';
import {spawn} from 'node:child_process';
import {fileURLToPath} from 'node:url';
import {mkdirSync,writeFileSync} from 'node:fs';
import {chromium,expect} from '@playwright/test';

const path=relative=>fileURLToPath(new URL(relative,import.meta.url));

// The existing fixtures announce their address in three ways: a readiness
// receipt with `base`, a line with `url`, or a line with `port`. They are
// started as they are, so all three are read here, from our own child only.
async function startHost(script,args,env,label) {
 const fixture=spawn(fixturePython(path('../../.venv/bin/python')),['-u',path(`../fixtures/${script}`),...args],
  {stdio:['ignore','pipe','pipe'],env:{...process.env,...env}});
 const {stop}=observeFixtureShutdown(fixture,ownFixture(fixture,{label:`${label} fixture`}));
 try{
  const base=await new Promise((resolve,reject)=>{
   let pending='';
   const settle=(finish,value)=>{clearTimeout(timer);fixture.off('exit',exited);fixture.off('error',failed);finish(value)};
   const failed=error=>settle(reject,error);
   const exited=(code,signal)=>failed(new Error(`${label} fixture exited before it was ready (${code??signal})`));
   const timer=setTimeout(()=>failed(new Error(`${label} fixture did not become ready`)),30000);
   fixture.once('exit',exited);fixture.once('error',failed);
   // Keep reading after readiness so that a talkative fixture never blocks on its pipe.
   fixture.stdout.on('data',chunk=>{
    pending=(pending+chunk).slice(-8000);
    for(let end;(end=pending.indexOf('\n'))>=0;){
     const line=pending.slice(0,end);pending=pending.slice(end+1);
     let row;try{row=JSON.parse(line)}catch{continue}
     const address=row?.base??row?.url??(Number.isInteger(row?.port)?`http://127.0.0.1:${row.port}`:null);
     if(typeof address==='string'&&/^http:\/\/127\.0\.0\.1:[1-9]\d{0,4}$/.test(address))settle(resolve,address);
    }
   });
  });
  return {base,stop};
 }catch(error){
  try{await stop()}catch(cleanupError){console.error(`${label} startup cleanup failed:`,cleanupError)}
  throw error;
 }
}

// The screen and its outline at the failed step, in the scenario's own evidence folder.
async function keepScreen(page,folder) {
 if(!page||!folder)return;
 mkdirSync(folder,{recursive:true});
 await page.screenshot({path:`${folder}/failure.png`,timeout:10000}).catch(()=>{});
 const outline=await page.locator('body').ariaSnapshot({timeout:10000}).catch(()=>null);
 if(outline!==null)writeFileSync(`${folder}/failure-outline.txt`,outline);
}

// fixture: a script in tests/fixtures, started as it is, with its arguments
// and environment. access: the token that stands for the person at the
// computer that runs Amplifier; without it the page asks for that computer's
// sign-in.
export async function runJourney({name,fixture,args=[],env={},access='fixture-browser-control-token'},walk) {
 const reached=[];let stoppedAt=null;
 const {base,stop}=await startHost(fixture,args,env,`Journey ${name}`);
 let browser,page,failure;
 try{
  browser=await chromium.launch({headless:true,args:process.env.CHROMIUM_SINGLE_PROCESS==='1'?['--single-process','--no-zygote']:[]});
  const context=await browser.newContext(access?{extraHTTPHeaders:{Authorization:`Bearer ${access}`}}:{});
  page=await context.newPage();
  const step=async(title,action)=>{stoppedAt=title;await action();reached.push(title);stoppedAt=null};
  const world=async(method,address,data)=>{
   const response=await context.request.fetch(base+address,{method,data,timeout:30000});
   if(!response.ok())throw new Error(`The fixture refused ${method} ${address} (${response.status()})`);
   return response;
  };
  await walk({page,context,base,step,expect,world});
  console.log(JSON.stringify({passed:true,journey:name,steps:reached}));
 }catch(error){
  failure=error;
  console.error(JSON.stringify({passed:false,journey:name,reached,stoppedAt}));
  await keepScreen(page,process.env.AMPLIFIER_TEST_ARTIFACTS);
 }finally{
  await finishFixture({label:`Journey ${name}`,close:[['Browser',()=>browser?.close()]],stop,originalError:failure});
 }
 if(failure)throw failure;
}
