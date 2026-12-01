// Pair the client's injectable question journey with the real owning host.
import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {readFile, mkdir, writeFile} from 'node:fs/promises';
import {resolve, join} from 'node:path';
import {fileURLToPath, pathToFileURL} from 'node:url';
import {createRequire} from 'node:module';
import {startFixture} from './fixture-readiness.mjs';
import {finishFixture} from './fixture-lifecycle.mjs';
import {showFixtureConversation} from './browser-chat-pages.mjs';

const root=fileURLToPath(new URL('../../',import.meta.url));
const source=resolve(process.env.AMPLIFIER_TEST_CLIENT_SOURCE||join(root,'.build/web-client'));
const output=process.env.AMPLIFIER_TEST_ARTIFACTS;
const python=process.env.AMPLIFIER_TEST_PYTHON;
assert.ok(output&&python,'Owned evidence directory and Python required');
const hash=bytes=>createHash('sha256').update(bytes).digest('hex');
const record=JSON.parse(await readFile(join(source,'.client-source.json'),'utf8'));
const {verifySource}=await import(pathToFileURL(join(source,'scripts/client-source.mjs')));
verifySource(source,join(source,'.client-source.json'));
const {buildIdentity}=await import(pathToFileURL(join(source,'scripts/build-identity.mjs')));
const identity=buildIdentity(source);
// The injectable journey owns its test dependency. Load the same instance,
// rather than initializing the host and client Playwright facades together.
const requireClient=createRequire(join(source,'package.json'));
const {chromium}=requireClient('@playwright/test');
const {runQuestionHostJourney}=await import(pathToFileURL(join(source,'tests/question-compose-host-journey.mjs')));
await mkdir(output,{recursive:true});
const fixture=await startFixture({command:python,args:[join(root,'tests/fixtures/question_answer_ui_server.py')],
 env:process.env,tag:'empty-host-ui',name:'Question answers'});
let browser,failure,report;
const served=[];
try{
 browser=await chromium.launch({headless:true});
 const context=await browser.newContext({viewport:{width:1000,height:1000},
  extraHTTPHeaders:{Authorization:'Bearer fixture-browser-control-token'}});
 const page=await context.newPage(),errors=[];
 page.on('pageerror',error=>errors.push(error.message));
 const read=async path=>{const response=await page.request.get(fixture.base+path);assert.equal(response.status(),200,path);return response;};
 const built=await (await read('/build.json')).json();
 assert.deepEqual(built,identity,'Served build must match the exact client inputs');
 const localIndex=await readFile(join(root,'amplifier_web/static/index.html'));
 const index=await (await read('/')).text();
 // Host branding may change title/icon, never the entry asset identities.
 const assets=text=>[...text.matchAll(/(?:src|href)="(\/assets\/[^"?#]+\.(?:js|css))"/g)].map(m=>m[1]).sort();
 assert.deepEqual(assets(index),assets(localIndex.toString()));
 assert.ok(assets(index).some(path=>path.endsWith('.js')),'A real bundled entry is required');
 for(const path of assets(index)){
  const bytes=await (await read(path)).body();
  assert.equal(hash(bytes),hash(await readFile(join(root,'amplifier_web/static',path.slice(1)))));
  served.push({path,sha256:hash(bytes),bytes:bytes.length});
 }
 const descriptor=await (await read('/fixture/question-answer-descriptor')).json();
 await page.goto(fixture.base);
 await showFixtureConversation(page,{navPinned:false});
 assert.equal(await page.evaluate(()=>window.amplifier.getState().selectedSessionId),descriptor.sessionId);
 const result=await runQuestionHostJourney({page,descriptor,
  readProof:async()=>await (await read('/fixture/question-answer-proof')).json()});
 assert.deepEqual(errors,[]);
 report={passed:true,source:record,build:built,served,result,errors};
 await page.screenshot({path:join(output,'question-answer-host.png'),fullPage:true});
 console.log('PASS actual host question journey: chooser, multiple paste, reload, Markdown, attachment-only, exact originals and no ordinary sends.');
}catch(error){failure=error;report={passed:false,source:record,build:identity,served,error:error.message};throw error;}
finally{
 await finishFixture({label:'Question answers',originalError:failure,
  close:[['browser',()=>browser?.close()]],stop:async()=>{
   const exit=await fixture.stop();
   await writeFile(join(output,'question-answer-host.json'),JSON.stringify({...report,fixtureExit:exit},null,2)+'\n');
  }});
}
