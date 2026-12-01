import {showFixtureConversation} from './browser-chat-pages.mjs';
import {ownFixture,finishFixture} from './fixture-lifecycle.mjs';
import {chromium,expect} from '@playwright/test';
import {spawn} from 'node:child_process';
import {fileURLToPath} from 'node:url';
import assert from 'node:assert/strict';
import {mkdir,mkdtemp,readFile,writeFile} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {openSettingsPage} from '../../.build/web-client/tests/browser-settings.mjs';
const output=process.env.AMPLIFIER_TEST_OUTPUT_DIR||await mkdtemp(join(tmpdir(),'unified-observability-'));
await mkdir(output,{recursive:true});
const fixture=spawn(process.env.AMPLIFIER_TEST_PYTHON||fileURLToPath(new URL('../../.venv/bin/python',import.meta.url)),['-u',fileURLToPath(new URL('../../tests/fixtures/browser_detail_server.py',import.meta.url)),fileURLToPath(new URL('../../',import.meta.url))],{stdio:['ignore','pipe','pipe']});
const stop=ownFixture(fixture,{label:'Execution observability fixture'});
const started=Date.now();
let log='',browser,failure;fixture.stderr.on('data',chunk=>log+=chunk);
// A call that never answers must end this scenario as its own failure, with its
// fixture stopped, not at the runner's time limit.
const answered=(label,work,seconds=60)=>{let timer;return Promise.race([work,new Promise((_,reject)=>{timer=setTimeout(()=>reject(Error(`${label} did not answer within ${seconds} seconds`)),seconds*1000)})]).finally(()=>clearTimeout(timer))};
try{
 const port=await new Promise((resolve,reject)=>{let output='';const timer=setTimeout(()=>reject(Error('Fixture timeout: '+log)),30000);fixture.stdout.on('data',chunk=>{output+=chunk;const line=output.split('\n').find(line=>line.startsWith('{"port":'));if(line){clearTimeout(timer);resolve(JSON.parse(line).port)}});fixture.once('exit',code=>{clearTimeout(timer);reject(Error('Fixture exited '+code+': '+log))})});
 const base=`http://127.0.0.1:${port}`,headers={Authorization:'Bearer fixture-detail-token','content-type':'application/json'};
 const control=async body=>{const response=await fetch(base+'/api/fixture/control',{method:'POST',headers,body:JSON.stringify(body),signal:AbortSignal.timeout(30000)});assert.equal(response.status,200,await response.clone().text());return response.json()};
 await control({op:'inspection'});await control({op:'inspection-actions'});await control({op:'inspection-finish'});
 browser=await chromium.launch({headless:true});
 const context=await browser.newContext({viewport:{width:1300,height:1000},extraHTTPHeaders:headers,permissions:['clipboard-read','clipboard-write']});
 const page=await context.newPage(),errors=[],requests=[];page.on('pageerror',e=>errors.push(e.message));page.on('request',request=>{if(request.method()==='POST'){try{const body=request.postDataJSON();if((body.name||body.action)==='capacity.read'||body.args?.name==='capacity.read')requests.push(body)}catch{}}});
 await page.goto(base);await showFixtureConversation(page);await page.locator('#amp-one').waitFor();
 await openSettingsPage(page,'appearance');
 const prefs=page.locator('.a-appearance-more');await prefs.locator(':scope > summary').click();
 await prefs.getByLabel('Each step',{exact:true}).uncheck();await prefs.getByLabel('After each turn',{exact:true}).check();await prefs.getByLabel('Show conversation status',{exact:true}).check();
 // Save each selection through the real shared shell action; disabled state fences racing writes.
 await prefs.getByLabel('Cost',{exact:true}).uncheck();
 await expect(prefs.getByLabel('Cost',{exact:true})).not.toBeChecked();await expect(prefs.getByLabel('Cost',{exact:true})).toBeEnabled();
 await page.reload();await openSettingsPage(page,'appearance');await prefs.locator(':scope > summary').click();
 await expect(prefs.getByLabel('Each step',{exact:true})).not.toBeChecked();await expect(prefs.getByLabel('After each turn',{exact:true})).toBeChecked();await expect(prefs.getByLabel('Cost',{exact:true})).not.toBeChecked();
 await prefs.getByLabel('Each step',{exact:true}).check();await expect(prefs.getByLabel('Each step',{exact:true})).toBeEnabled();
 await page.locator('[data-part=dialog]:visible').getByRole('button',{name:/^Close (panel|settings)$/i}).click();
 const status=page.getByRole('region',{name:'Conversation status',exact:true});await expect(status).toBeVisible();assert.equal(requests.length,0,'status strip cannot silently load usage/history');
 const readStarted=Date.now();await status.getByRole('button',{name:'Read usage',exact:true}).click();await status.locator('summary').first().click();
 const totals=status.getByRole('region',{name:'Conversation totals',exact:true});await expect(totals).toBeVisible();assert.equal(requests.length,1,'explicit usage request is observed');const readMs=Date.now()-readStarted;await expect(totals.getByText('Session cost (USD)',{exact:true})).toHaveCount(0);
 await expect(status).toContainText('Cumulative usage is not context size');
 // The click can fail before the download wait is awaited. Without a handler the
 // wait's later timeout ends Node at once, before the fixture is stopped.
 const downloadEvent=page.waitForEvent('download');downloadEvent.catch(()=>{});await totals.getByRole('button',{name:'Download selected metrics'}).click();const download=await downloadEvent;const path=join(output,'conversation-metrics.json');await download.saveAs(path);const data=JSON.parse(await readFile(path,'utf8'));
 assert.equal(data.schema,'execution-metrics-v1');assert.equal(data.scope,'conversation');assert.ok(!('costUsd' in data.metrics));assert.ok(data.metrics.grossTotalTokens.value>0);assert.ok(!JSON.stringify(data).includes('raw_response'));
 await totals.getByRole('button',{name:'Copy selected metrics'}).click();const copied=await answered('Clipboard read',page.evaluate(()=>navigator.clipboard.readText()));assert.deepEqual(JSON.parse(copied),data);
 await status.locator('summary').first().click();
 // Optional status remains a snapshot even when another render occurs.
 const readCount=requests.length;await answered('view.update',page.evaluate(()=>window.amplifier.dispatch('view.update',{patch:{draft:'Keep this draft'}})));await expect(status.getByRole('button',{name:'Refresh usage'})).toBeVisible();assert.equal(requests.length,readCount);
 for(const id of ['inspect@question','inspect@long-answer']){const group=page.locator(`[data-group-id="${id}"] > button.a-execution-turn-line`);await group.waitFor();if(await group.getAttribute('aria-expanded')==='false')await group.click()}
 const model=page.locator('[data-kind="llm"]').first(),inspector=page.locator('#work-step-inspector');
 await expect(model).toContainText('In 100');
 await expect(model.locator('.a-model-call-metrics')).not.toContainText('$');
 await model.locator(':scope > button').click();
 await expect(inspector.getByRole('region',{name:'Model call usage'})).toBeVisible();
 await expect(inspector.getByText('Call cost (USD)',{exact:true})).toHaveCount(0);
 await inspector.scrollIntoViewIfNeeded();await page.screenshot({path:join(output,'metrics-desktop.png'),animations:'disabled'});
 await page.setViewportSize({width:390,height:844});await inspector.scrollIntoViewIfNeeded();assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));await page.screenshot({path:join(output,'metrics-mobile.png'),animations:'disabled'});
 assert.deepEqual(errors,[]);await writeFile(join(output,'result.json'),JSON.stringify({passed:true,source:'production UI + synthetic canonical events',elapsedMs:Date.now()-started,readMs,requests:requests.length,exportedMetrics:Object.keys(data.metrics),errors},null,2)+'\n');
 console.log('Observability passed: persisted independent preferences, selected-only copy/export, optional no-poll snapshot, actual model rows, narrow layout.');
}catch(error){failure=error;throw error}
// Close the browser and wait until the fixture has ended, also when the log cannot
// be written: a failed step ends Node as soon as this block is done.
finally{try{await writeFile(join(output,'fixture.log'),log)}finally{await finishFixture({label:'Execution observability fixture',close:[['Execution observability browser',()=>browser?.close()]],stop,originalError:failure})}}
