import {showFixtureConversation} from './browser-chat-pages.mjs';
// Details inspect a row independently, then dismiss when navigation moves elsewhere.
import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import {fileURLToPath} from 'node:url';
import {mkdir,writeFile} from 'node:fs/promises';
import {createServer} from 'vite';
import {chromium,expect} from '@playwright/test';
const source=fileURLToPath(new URL('../../.build/web-client/',import.meta.url));
const fixture=spawn(process.env.AMPLIFIER_TEST_PYTHON||fileURLToPath(new URL('../../.venv/bin/python',import.meta.url)),['-u',fileURLToPath(new URL('../../tests/fixtures/chat_library_server.py',import.meta.url))],{env:{...process.env,AMPLIFIER_NAVIGATION_PROOF:'1'},stdio:['ignore','pipe','pipe']});
let logs='',vite,browser,page,primary,releaseHeld=()=>{};
fixture.stderr.on('data',value=>logs+=value);
const out=process.env.AMPLIFIER_TEST_ARTIFACTS||'/tmp/navigation-details-context162';
const ready=new Promise((resolve,reject)=>{let output='';fixture.stdout.on('data',value=>{output+=value;const line=output.split('\n').find(row=>row.startsWith('{"port":'));if(line)resolve(JSON.parse(line).port)});fixture.once('error',reject);fixture.once('exit',code=>reject(Error(`Fixture exited ${code}: ${logs}`)))});
try{
 await mkdir(out,{recursive:true});
 const port=await ready,target=`http://127.0.0.1:${port}`;
 if(process.env.AMPLIFIER_TEST_DEV){vite=await createServer({configFile:false,root:source,cacheDir:out+'/vite-cache',server:{host:'127.0.0.1',port:0,hmr:false,proxy:{'/api':{target,changeOrigin:true,ws:true,configure(proxy){for(const event of ['proxyReq','proxyReqWs'])proxy.on(event,req=>req.setHeader('Origin',target))}},'/branding':target}},optimizeDeps:{include:['react','react-dom/client','react/jsx-dev-runtime']}});await vite.listen()}
 browser=await chromium.launch({headless:true,args:process.env.CHROMIUM_SINGLE_PROCESS==='1'?['--no-zygote','--single-process','--disable-gpu']:[]});
 page=await browser.newPage({viewport:{width:1280,height:900},extraHTTPHeaders:{Authorization:'Bearer fixture-browser-control-token'}});
 // The page's events socket passes through the scenario, so a step can hold the
 // frames that bring a chosen chat while the request that chose it is answered.
 // After 1.5 s without the frame it waits for, the page reads `/api/state`
 // instead. While a selection is held that read waits at the same gate. Both
 // the frames and the read are the host's own; outside a hold nothing waits.
 let frames=Promise.resolve(),held=false;
 await page.routeWebSocket(/\/api\/events\/ws/,socket=>{const host=socket.connectToServer();let order=Promise.resolve();host.onMessage(message=>{order=order.then(()=>frames).then(()=>socket.send(message))});socket.onMessage(message=>host.send(message))});
 await page.route(url=>url.pathname==='/api/state',async route=>{if(held)await frames;await route.continue().catch(()=>{})});
 const holdFrames=()=>{let release;held=true;frames=new Promise(resolve=>{release=()=>{held=false;resolve()}});releaseHeld=release;return release};
 const errors=[],requests=[];page.on('pageerror',error=>errors.push(error.message));page.on('request',req=>{if(new URL(req.url()).pathname==='/api/shell/resources')requests.push(req.postDataJSON())});
 const shell=()=>page.evaluate(()=>window.amplifier.getShellState().snapshots.chats);
 const act=(action,args)=>page.evaluate(([action,args])=>window.amplifier.dispatch(action,args),[action,args]);
 const recent=page.locator('[data-shell-instance="chats"] [data-sidebar-section="recent"]');
 const rows=recent.locator('.a-nav-chat[data-session-id]'),details=page.locator('.a-navigation-flyout');
 await page.goto(vite?.resolvedUrls.local[0]||target);await showFixtureConversation(page,{navPinned:true});await expect(rows).toHaveCount(20);
 const selected=(await shell()).selectedSessionId;
 const inspected=await rows.evaluateAll((rows,id)=>rows.find(row=>row.dataset.sessionId!==id)?.dataset.sessionId,selected);
 assert.ok(inspected);
 const row=recent.locator(`[data-session-id="${inspected}"]`),more=row.getByRole('button',{name:/Details and actions/});
 // Peeking at another chat is intentional and must not change selection.
 await row.hover();await expect(details).toBeVisible();
 assert.equal((await shell()).selectedSessionId,selected);
 const title=await details.locator('h3').textContent();
 // Pin/unpin are completed actions, not an implicit request to keep a hover
 // flyout locked. Restore the fixture's original pin state after both actions.
 const pin=()=>details.getByRole('button',{name:/^(Unpin|Pin) /});
 const wasPinned=(await pin().getAttribute('aria-label')).startsWith('Unpin ');
 await pin().click();
 await expect(details).toHaveCount(0);
 await page.mouse.move(1200,20);await expect(more).toBeFocused();
 await more.press('Enter');await expect(details).toBeVisible();
 assert.equal((await pin().getAttribute('aria-label')).startsWith('Unpin '),!wasPinned);
 await pin().click();await expect(details).toHaveCount(0);
 await page.mouse.move(1200,20);await more.press('Enter');await expect(details).toBeVisible();
 assert.equal((await pin().getAttribute('aria-label')).startsWith('Unpin '),wasPinned);
 assert.equal((await shell()).selectedSessionId,selected);
 await page.keyboard.press('Escape');await expect(details).toHaveCount(0);
 await more.focus();await page.keyboard.press('Enter');await expect(details).toBeVisible();
 await page.mouse.move(1200,20);
 await act('session.markUnread',{id:inspected});
 await expect(details.locator('h3')).toHaveText(title);
 // Keyboard selection has no outside pointerdown to dismiss the old panel.
 // Select a distinct visible row, keeping the inspected row mounted.
 const composer=page.getByRole('textbox',{name:'Message Amplifier',exact:true});
 const shown=()=>page.evaluate(()=>window.amplifier.getState().selectedSessionId);
 // Choose a chat with Enter while the frames that bring it are held. The
 // request is answered first, so the page knows the choice but does not have
 // the chat: the old panel is still open and the history is not there. That
 // order once spent the single focus claim before the chat had arrived.
 const choose=async id=>{
  const before=await shown(),release=holdFrames();
  // Only a step that waits for the page's recovery read sees this fail.
  const recovered=page.waitForRequest(request=>new URL(request.url()).pathname==='/api/state');recovered.catch(()=>{});
  const answered=page.waitForResponse(response=>new URL(response.url()).pathname==='/api/actions'&&response.request().postDataJSON()?.args?.action==='session.select');
  const button=recent.locator(`[data-session-id="${id}"] .a-nav-chat-select`);
  await button.focus();await page.keyboard.press('Enter');await answered;
  assert.equal(await shown(),before,'The chosen chat has not arrived while its frames are held');
  await expect(composer).not.toBeFocused();
  return {button,release,recovered,before};
 };
 const arrived=async id=>{
  await expect.poll(async()=>(await shell()).selectedSessionId).toBe(id);
  await expect.poll(shown).toBe(id);
  await expect(row).toBeVisible();
  await expect(details,'old chat actions close when the selected chat changes').toHaveCount(0);
  await expect(composer).toBeEditable();
 };
 // A person who moves on while the chat loads keeps the focus they took.
 const other=await rows.evaluateAll((rows,ids)=>rows.find(row=>!ids.includes(row.dataset.sessionId))?.dataset.sessionId,[selected,inspected]);
 const waiting=await choose(other);
 await expect(waiting.button).toBeFocused();await page.keyboard.press('Tab');
 const taken=recent.locator(`[data-session-id="${other}"]`).getByRole('button',{name:/Details and actions/});
 await expect(taken).toBeFocused();
 // The page's recovery read has reached the gate, so nothing else can bring
 // the chat: it has still not arrived, and the focus is where the person put it.
 await waiting.recovered;
 assert.equal(await shown(),waiting.before);await expect(taken).toBeFocused();
 waiting.release();await arrived(other);
 await expect(taken).toBeFocused();await expect(composer).not.toBeFocused();
 // Open the peek again for the selection that keeps the keyboard's focus.
 await more.focus();await page.keyboard.press('Enter');await expect(details).toBeVisible();
 await page.mouse.move(1200,20);
 const next=await rows.evaluateAll((rows,ids)=>rows.find(row=>!ids.includes(row.dataset.sessionId))?.dataset.sessionId,[selected,inspected,other]);
 const pending=await choose(next);
 await expect(pending.button).toBeFocused();
 pending.release();await arrived(next);
 await expect(composer).toBeFocused();
 // A fresh explicit peek is still allowed without selecting its target.
 await more.focus();await page.keyboard.press('Enter');await expect(details).toBeVisible();
 await expect(details.locator('h3')).toHaveText(title);assert.equal((await shell()).selectedSessionId,next);
 await page.keyboard.press('Escape');await expect(more).toBeFocused();
 // Workspace browsing changes context even when selectedSessionId stays fixed.
 await more.focus();await page.keyboard.press('Enter');await expect(details).toBeVisible();
 await expect.poll(()=>page.evaluate(()=>{const state=window.amplifier.getShellState().snapshots.workspaces;return state.navigationResources?.includes('workspaceShortcuts')&&state.workspaceShortcuts?.some(item=>item.available!==false)})).toBe(true);
 const workspaces=await page.evaluate(()=>window.amplifier.getShellState().snapshots.workspaces.workspaceShortcuts);
 const workspace=workspaces.find(item=>item.available!==false)?.workspaceId;assert.ok(workspace);
 await act('view.update',{patch:{workSurface:'workspace',workWorkspaceId:workspace,workWorkspaceTab:'chats'}});
 await expect.poll(()=>page.evaluate(()=>window.amplifier.getState().view.workSurface)).toBe('workspace');
 await expect(details,'old chat actions close when workspace browsing starts').toHaveCount(0);
 assert.equal((await shell()).selectedSessionId,next);
 const info=await page.evaluate(async()=>{const response=await fetch('/api/fixture/info');return response.json()});
 assert.deepEqual(info.runtimeStarts,[]);assert.deepEqual(info.runtimeSends,[]);assert.deepEqual(errors,[]);
 await page.screenshot({path:out+'/details-context.png'});
 await writeFile(out+'/result.json',JSON.stringify({passed:true,selected,inspected,next,workspace,pinActionsDismissed:true,requests:requests.length},null,2)+'\n');
 console.log('Navigation details close after confirmed pin actions, preserve passive peeking and current labels, close on keyboard chat/workspace navigation without stealing focus, and never start runtime work.');
}catch(error){primary=error;if(page)await page.screenshot({path:out+'/failure.png'}).catch(()=>{});throw error}
finally{
 releaseHeld();
 let failure;
 for(const cleanup of [()=>browser?.close(),()=>vite?.close(),async()=>{if(fixture.exitCode!==null)return;const done=once(fixture,'exit');fixture.kill('SIGTERM');const timer=setTimeout(()=>fixture.kill('SIGKILL'),5000);try{const [code,signal]=await done;if(code!==0)throw Error(`Fixture cleanup ${code}/${signal}`)}finally{clearTimeout(timer)}}])try{await cleanup()}catch(error){failure??=error}
 if(logs)await writeFile(out+'/fixture.log',logs).catch(()=>{});
 if(!primary&&failure)throw failure;
}
