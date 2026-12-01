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
const {chromium,expect}=requireClient('@playwright/test');
const {runQuestionHostJourney}=await import(pathToFileURL(join(source,'tests/question-compose-host-journey.mjs')));
const external=process.argv.includes('--external-text');

async function runExternalJourney(page,descriptor,readProof,traffic){
 const [textId,optionId,skipId]=descriptor.questionIds;
 assert.equal(descriptor.externalText,true);
 assert.equal(descriptor.questionIds.length,3);
 const card=id=>page.locator(`[data-question-id="${id}"]`);
 const editor=card(textId).getByRole('textbox');
 await expect(editor).toBeVisible();
 assert.equal(await page.evaluate(()=>window.amplifier.getState().sessions.find(
  row=>row.id===window.amplifier.getState().selectedSessionId)?.externalAgent?.id),'synthetic-text');
 for(const id of descriptor.questionIds){
  await expect(card(id).getByRole('button',{name:'Attach files',exact:true})).toHaveCount(0);
  await expect(card(id).locator('input[type=file]')).toHaveCount(0);
 }
 await editor.evaluate(node=>{
  const data=new DataTransfer();data.setData('text/plain','Synthetic **external bold** answer');
  node.dispatchEvent(new ClipboardEvent('paste',{bubbles:true,cancelable:true,clipboardData:data}));
 });
 await expect(editor.locator('strong')).toHaveText('external bold');
 await editor.evaluate(node=>{
  const data=new DataTransfer();data.items.add(new File(['synthetic'],'Not attached.txt',{type:'text/plain'}));
  node.dispatchEvent(new ClipboardEvent('paste',{bubbles:true,cancelable:true,clipboardData:data}));
  node.dispatchEvent(new DragEvent('drop',{bubbles:true,cancelable:true,dataTransfer:data}));
 });
 await expect(card(textId).getByText('This agent accepts text-only answers. Files were not attached.',{exact:true})).toBeVisible();
 assert.equal((await readProof()).questionFiles,0);
 assert.deepEqual(traffic.filter(row=>row.action?.startsWith('question.attachment.')),[]);
 await expect(card(textId).getByRole('button',{name:'Submit answer',exact:true})).toBeEnabled();
 await card(textId).getByRole('button',{name:'Submit answer',exact:true}).click();
 await expect.poll(async()=>[...(await readProof()).sent].length).toBe(1);
 await expect.poll(async()=>(await readProof()).activeTurns).toBe(0);
 await card(optionId).getByRole('button',{name:'Use this synthetic choice',exact:true}).click();
 await expect.poll(async()=>(await readProof()).sent.length).toBe(2);
 await expect.poll(async()=>(await readProof()).activeTurns).toBe(0);
 await card(skipId).getByRole('button',{name:'Skip question',exact:true}).click();
 await expect.poll(async()=>(await readProof()).answers[2].status).toBe('cancelled');
 await page.reload();
 await expect.poll(async()=>page.evaluate(()=>!!window.amplifier?.getState().client?.id)).toBe(true);
 assert.deepEqual(traffic.filter(row=>row.action?.startsWith('question.attachment.')),[],
  'Explicit external UI must never probe, upload or reconcile native question files');
 const proof=await readProof();
 assert.deepEqual(proof.answers.map(row=>row.status),['answered','answered','cancelled']);
 assert.equal(proof.answers[0].answer.text,'Synthetic **external bold** answer');
 assert.equal(proof.answers[1].answer.optionId,'plain');
 assert.equal(proof.answers[2].answer,null);
 assert.equal(proof.sent.length,2);
 assert.deepEqual(proof.sent.map(row=>row.inputId),[textId,optionId].map(id=>`question:${id}:answer`));
 assert.ok(proof.sent[0].text.includes('Synthetic **external bold** answer'));
 assert.ok(proof.sent[1].text.includes('Use this synthetic choice'));
 assert.equal(proof.messages.length,2);
 assert.ok(proof.messages.every(row=>!row.attachments?.length&&row.delivery?.status==='accepted'));
 assert.equal(proof.nativeSends,0);assert.equal(proof.nativeStarts,0);
 assert.equal(proof.ordinarySendCount,0);assert.equal(proof.questionFiles,0);
 assert.equal(proof.draftUnchanged,true);
 return {tier:'Real App/HTTP host questions in an external chat; inert wire collector only',
  checks:['text paste and Markdown','file paste/drop refused without media API','text and option delivered once',
   'optional skip saved without delivery','reload does not replay','private ordinary draft preserved'],
  traffic:traffic.filter(row=>row.action?.startsWith('question.')),proof,
  limits:['No external-origin protocol question or ACP connection','No provider/model call','No physical clipboard/AT']};
}

await mkdir(output,{recursive:true});
const fixture=await startFixture({command:python,args:[join(root,'tests/fixtures/question_answer_ui_server.py'),...(external?['--external-text']:[])],
 env:process.env,tag:'empty-host-ui',name:'Question answers'});
let browser,failure,report;
const served=[];
try{
 browser=await chromium.launch({headless:true});
 const context=await browser.newContext({viewport:{width:1000,height:1000},
  extraHTTPHeaders:{Authorization:'Bearer fixture-browser-control-token'}});
 const page=await context.newPage(),errors=[],traffic=[];
 page.on('pageerror',error=>errors.push(error.message));
 page.on('request',request=>{
  if(request.url().endsWith('/api/actions')&&request.method()==='POST')traffic.push(request.postDataJSON());
 });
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
 const readProof=async()=>await (await read('/fixture/question-answer-proof')).json();
 const result=external?await runExternalJourney(page,descriptor,readProof,traffic):
  await runQuestionHostJourney({page,descriptor,readProof});
 assert.deepEqual(errors,[]);
 report={passed:true,source:record,build:built,served,result,errors};
 await page.screenshot({path:join(output,'question-answer-host.png'),fullPage:true});
 console.log(external?'PASS actual external-chat questions: text, option, skip, reload, no media API or native runtime.':
  'PASS actual host question journey: chooser, multiple paste, reload, Markdown, attachment-only, exact originals and no ordinary sends.');
}catch(error){failure=error;report={passed:false,source:record,build:identity,served,error:error.message};throw error;}
finally{
 await finishFixture({label:'Question answers',originalError:failure,
  close:[['browser',()=>browser?.close()]],stop:async()=>{
   const exit=await fixture.stop();
   await writeFile(join(output,'question-answer-host.json'),JSON.stringify({...report,fixtureExit:exit},null,2)+'\n');
  }});
}
