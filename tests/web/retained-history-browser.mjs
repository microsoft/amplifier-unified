import {showFixtureConversation,scrollEarlierConversation} from './browser-chat-pages.mjs';
// Real file-backed native history and production UI; no model work permitted.
import {spawn} from 'node:child_process';
import {fileURLToPath} from 'node:url';
import {chromium,expect} from '@playwright/test';
import assert from 'node:assert/strict';
const root=fileURLToPath(new URL('../../',import.meta.url));
const fixture=spawn(process.env.AMPLIFIER_TEST_PYTHON||root+'.venv/bin/python',['-u',root+'tests/fixtures/history_loading_server.py','--retained-history'],{stdio:['ignore','pipe','inherit']});
let browser;
try{
 const {url}=await new Promise((resolve,reject)=>{let out='';const timer=setTimeout(()=>reject(Error('Fixture timeout')),60000);fixture.once('exit',code=>{clearTimeout(timer);reject(Error('Fixture exit '+code))});fixture.stdout.on('data',chunk=>{out+=chunk;for(const line of out.split('\n'))try{const row=JSON.parse(line);if(row.url){clearTimeout(timer);resolve(row)}}catch{}})});
 browser=await chromium.launch({headless:true,args:process.env.DTU_CHROMIUM_SINGLE_PROCESS?['--no-zygote','--single-process','--disable-gpu']:[]});
 const page=await browser.newPage({viewport:{width:1440,height:950},extraHTTPHeaders:{Authorization:'Bearer fixture-history-loading'}});
 const errors=[],navigationReads=[],navigationResults=[];page.on('pageerror',e=>errors.push(e.message));
 page.on('request',request=>{if(new URL(request.url()).pathname==='/api/conversation/navigation')navigationReads.push(new URL(request.url()))});
 page.on('response',response=>{const target=new URL(response.url());if(target.pathname==='/api/conversation/navigation'&&!target.searchParams.has('messageId'))navigationResults.push(response.json().then(value=>({sessionId:target.searchParams.get('sessionId'),value})))});
 const login=async reader=>{await reader.goto(url+'/login');await reader.getByLabel('Username').fill('history-fixture');await reader.getByLabel('Password').fill('fixture-password');await reader.getByRole('button',{name:'Sign in',exact:true}).click();await reader.waitForSelector('#amp-one');await showFixtureConversation(reader);};
 await login(page);
 const metrics=async()=>(await page.request.get(url+'/api/fixture/history-metrics')).json();
 const initial=await metrics(),id=initial.cases[0].id;
 const select=id=>page.evaluate(id=>window.amplifier.dispatch('session.select',{id}),id);
 const rows=page.locator('[data-message-id]');
 const firstNumber=async()=>Number((await rows.first().innerText()).match(/Saved message (\d+)/)?.[1]);
 const expectRange=async(elements,first,count)=>{
  await expect(elements).toHaveCount(count);
  assert.deepEqual(await elements.evaluateAll(nodes=>nodes.map(node=>Number(node.innerText.match(/Saved message (\d+)/)?.[1]))),
   Array.from({length:count},(_,i)=>first+i),'Reading window must remain contiguous and in source order');
 };
 // Native startup intentionally reads only20; explicitly requested older
 // pages retain their independent100-message size (TranscriptWindows).
 await select(id);await expect(rows).toHaveCount(20);await expect.poll(firstNumber).toBe(9980);
 await expectRange(rows,9980,20);
 // The full human-message index contains compact identities, never old bodies.
 // Only the rail's visible slice mounts, and loaded native IDs are aliases of
 // those identities through the exact source byte offset.
 await expect.poll(async()=>(await Promise.all(navigationResults)).some(row=>row.sessionId===id)).toBe(true);
 const index=(await Promise.all(navigationResults)).find(row=>row.sessionId===id).value;
 assert.equal(index.source,'native');assert.equal(index.turns.length,5000);
 assert.ok(index.turns.every(row=>!Object.hasOwn(row,'text')&&!Object.hasOwn(row,'reply')));
 const latestRows=await page.evaluate(id=>window.amplifier.getState().sessions.find(row=>row.id===id).messages,id);
 const markFor=row=>page.locator(`.a-rail-mark[data-turn-id="${index.turns.find(turn=>turn.byteOffset===row.sourceReference.byteOffset).id}"]`);
 assert.ok(await page.locator('.a-rail-mark').count()<5000,'Only visible ticks are mounted');
 await markFor(latestRows[0]).click();
 await expect.poll(()=>rows.first().evaluate(el=>Math.abs(el.getBoundingClientRect().top-el.closest('.a-messages').getBoundingClientRect().top))).toBeLessThan(100);
 await markFor(latestRows.filter(row=>row.role==='user').at(-1)).click();
 assert.equal(navigationReads.filter(url=>url.searchParams.has('messageId')).length,0,'Loaded navigator jumps need no preview or window read');
 const indexReads=navigationReads.length;
 await expectRange(rows,9980,20);
 // Read ten prior pages explicitly, preserving contiguous, unique rows.
 for(let first=9880;first>=8980;first-=100){
  await scrollEarlierConversation(page);
  await expect.poll(firstNumber).toBe(first);
  await expectRange(rows,first,10000-first);
 }
 assert.equal(await rows.count(),1020);
 assert.equal(navigationReads.length,indexReads,'Paging messages does not reread the whole-conversation navigator');
 const ids=await rows.evaluateAll(elements=>elements.map(el=>el.dataset.messageId));
 assert.equal(new Set(ids).size,ids.length);
 const reading=rows.nth(150),readingId=await reading.getAttribute('data-message-id');
 await page.locator(`[data-message-id="${readingId}"]`).evaluate(el=>el.scrollIntoView({block:'start'}));
 await page.locator('.a-messages').evaluate(el=>{el.dispatchEvent(new WheelEvent('wheel',{deltaY:-1}));el.dispatchEvent(new Event('scroll'))});
 // Let the scroll controller finish the pending paging/layout frame before
 // recording the position that the independent reader must preserve.
 await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
 const offset=()=>page.locator(`[data-message-id="${readingId}"]`).evaluate(el=>el.getBoundingClientRect().top-el.closest('.a-messages').getBoundingClientRect().top);
 const before=await offset();
 // An independent browser starts with its own latest page and can expand it
 // without moving this reader or inheriting its initial and ten older pages.
 const other=await browser.newPage({viewport:{width:1440,height:950},extraHTTPHeaders:{Authorization:'Bearer fixture-history-loading'}});
 other.on('pageerror',e=>errors.push(e.message));await login(other);
 await other.evaluate(id=>window.amplifier.dispatch('session.select',{id}),id);
 await expectRange(other.locator('[data-message-id]'),9980,20);
 await scrollEarlierConversation(other);
 await expectRange(other.locator('[data-message-id]'),9880,120);
 await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
 assert.equal(await firstNumber(),8980);await expectRange(rows,8980,1020);await expect.poll(offset).toBeCloseTo(before,0);
 // Another explicit upward gesture changes this reader's location. Preserve
 // that new top anchor through the prepend, then return to its prior message.
 const pane=page.locator('.a-messages');
 await pane.evaluate(el=>{el.scrollTop=0;el.dispatchEvent(new Event('scroll'))});
 const boundary=rows.first(),boundaryId=await boundary.getAttribute('data-message-id'),boundaryOffset=await boundary.evaluate(el=>el.getBoundingClientRect().top-el.closest('.a-messages').getBoundingClientRect().top);
 await scrollEarlierConversation(page);
 await expect.poll(firstNumber).toBe(8880);
 await expect.poll(()=>page.locator(`[data-message-id="${boundaryId}"]`).evaluate(el=>el.getBoundingClientRect().top-el.closest('.a-messages').getBoundingClientRect().top)).toBeCloseTo(boundaryOffset,0);
 await page.locator(`[data-message-id="${readingId}"]`).evaluate(el=>el.scrollIntoView({block:'start'}));
 await pane.evaluate(el=>{el.dispatchEvent(new WheelEvent('wheel',{deltaY:-1}));el.dispatchEvent(new Event('scroll'))});
 await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
 // With scroll-padding-block: 16px and fractional message heights, two independent
 // scrollIntoView({block:'start'}) calls snap to integer scrollTop within 1px.
 await expect.poll(async()=>Math.abs((await offset())-before)).toBeLessThanOrEqual(1);
 const restoredTarget=await offset();
 await expectRange(rows,8880,1120);
 await expectRange(other.locator('[data-message-id]'),9880,120);
 await other.close();
 await select(initial.home);await expect(rows).toHaveCount(0);await select(id);
 await expect(page.locator(`[data-message-id="${readingId}"]`)).toHaveCount(1);
 await expect.poll(async()=>Math.abs((await offset())-restoredTarget)).toBeLessThanOrEqual(1);
 assert.ok(await rows.count()<=100,'Return restores a bounded reading window');
 await page.reload();await expect(page.locator(`[data-message-id="${readingId}"]`)).toHaveCount(1);
 await expect.poll(async()=>Math.abs((await offset())-restoredTarget)).toBeLessThanOrEqual(1);
 assert.ok(await rows.count()<=100,'Reload restores a bounded reading window');
 assert.equal(navigationReads.filter(url=>url.searchParams.has('messageId')).length,0,'Native reading restoration uses its saved bounded cursor, not another navigation window');
 const final=await metrics();assert.equal(final.unchanged,true);assert.deepEqual(final.runtimeCalls,[]);assert.deepEqual(errors,[]);
 console.log('Retained history passed: cold bounded open, compact whole-conversation navigator, sequential paging, independent readers, unique rows, bounded reading position after switch/reload, unchanged source and no model work.');
}finally{await browser?.close();fixture.kill('SIGTERM')}
