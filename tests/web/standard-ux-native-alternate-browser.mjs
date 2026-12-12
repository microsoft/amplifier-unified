import {showFixtureConversation,scrollEarlierConversation} from './browser-chat-pages.mjs';
// Ordinary conversation never switches its saved web rows into raw runtime history.
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import {fileURLToPath} from 'node:url';
import {mkdir,writeFile} from 'node:fs/promises';
import assert from 'node:assert/strict';
import {chromium,expect} from '@playwright/test';
const root=fileURLToPath(new URL('../../',import.meta.url)),out=process.env.AMPLIFIER_TEST_ARTIFACTS;
if(!out)throw Error('Owned artifact directory is required');
await mkdir(out,{recursive:true});
const fixture=spawn(process.env.AMPLIFIER_TEST_PYTHON||root+'.venv/bin/python',['-u',root+'tests/fixtures/conversation_export_ui_server.py'],{stdio:['ignore','pipe','pipe']});
let browser,page,logs='',failure;const errors=[],pages=[],checks=[],requests=[];
fixture.stderr.on('data',chunk=>logs+=chunk);
try{
 const ready=await new Promise((resolve,reject)=>{let text='';const timer=setTimeout(()=>reject(Error('Native history fixture timed out')),15000);fixture.once('error',reject);fixture.once('exit',code=>{clearTimeout(timer);reject(Error('Native history fixture exited '+code))});fixture.stdout.on('data',chunk=>{text+=chunk;for(const line of text.split('\n'))try{const value=JSON.parse(line);if(value.url){clearTimeout(timer);resolve(value)}}catch{}})});
 browser=await chromium.launch({headless:true,args:process.env.DTU_CHROMIUM_SINGLE_PROCESS?['--no-zygote','--single-process','--disable-gpu']:[]});page=await browser.newPage({viewport:{width:1280,height:950},permissions:['clipboard-read','clipboard-write'],extraHTTPHeaders:{Authorization:'Bearer fixture-browser-control-token'}});
 page.on('pageerror',error=>errors.push(error.message));page.on('request',request=>requests.push(new URL(request.url())));
 const inspect=async()=>{const response=await page.request.get(ready.url+'/api/fixture/nativeWindow');assert.equal(response.status(),200);return response.json()};
 await page.goto(ready.url);await showFixtureConversation(page,{navPinned:true});await expect(page.getByRole('button',{name:'Close panel',exact:true})).toBeVisible();await page.getByRole('button',{name:'Close panel',exact:true}).click();
 const composer=page.getByRole('textbox',{name:'Message Amplifier',exact:true});await expect(composer).toBeEditable();await composer.fill('Keep private alternate-history draft');
 const original=await inspect(),messages=page.locator('article[data-message-id]');
 await scrollEarlierConversation(page);
 await expect.poll(()=>messages.evaluateAll(rows=>rows.map(row=>row.dataset.messageId))).toEqual(original.messageIds);
 assert.equal(original.messageIds.length,21);assert.ok(original.messageIds.includes('voice'));assert.deepEqual(original.runtimeCalls,[]);
 await expect(page.getByRole('button',{name:'View saved runtime history',exact:true})).toHaveCount(0);
 await expect(page.getByRole('button',{name:'Return to latest',exact:true})).toHaveCount(0);
 const native=page.locator('article[data-message-id^="native-window:"]');await expect(native).toHaveCount(0);
 // The human-message index is a read-only descriptor list of this exact saved
 // source. It never swaps the displayed web/voice messages for runtime rows.
 await expect.poll(()=>requests.some(url=>url.pathname==='/api/conversation/navigation')).toBe(true);
 assert.equal(requests.some(url=>url.pathname==='/api/conversation/detail'&&url.searchParams.get('native')==='true'),false);
 await expect.poll(()=>messages.evaluateAll(rows=>rows.map(row=>row.dataset.messageId))).toEqual(original.messageIds);
 assert.equal(await page.evaluate(()=>window.amplifier.getState().view.draft),'Keep private alternate-history draft');
 assert.deepEqual(await inspect(),original);assert.deepEqual(errors,[]);
 checks.push('One saved conversation preserves exact web/voice message IDs and the private draft; no runtime-history mode, raw-native read, runtime effect or source-file change.');
 await page.screenshot({path:out+'/native-alternate.png'});await writeFile(out+'/observations.json',JSON.stringify({passed:true,checks,pages:pages.map(row=>({items:row.items.length,total:row.total,offset:row.offset,hasEarlier:row.hasEarlier,coverage:row.coverage})),limits:['Synthetic140-row saved native transcript and21 canonical web messages; no real user data or provider.','Desktop pointer ordinary path only; no native OS interactions or full four-mode repetition.','No canonical global uniqueness or complete Work reconstruction claim.']},null,2)+'\n');console.log('Single saved conversation preserved: exact web/voice IDs and draft, unchanged native sources, no alternate runtime view or effects.');
}catch(error){failure=error;if(page)await page.screenshot({path:out+'/failure.png'}).catch(()=>{});throw error}
finally{const cleanup=[];try{await browser?.close()}catch(error){cleanup.push(error)}finally{if(fixture.exitCode===null){const done=once(fixture,'exit');fixture.kill('SIGTERM');const timer=setTimeout(()=>fixture.kill('SIGKILL'),5000);try{await done}catch(error){cleanup.push(error)}finally{clearTimeout(timer)}}await writeFile(out+'/fixture.log',logs)}if(cleanup.length)throw new AggregateError([...(failure?[failure]:[]),...cleanup],'Native alternate cleanup failed')}
