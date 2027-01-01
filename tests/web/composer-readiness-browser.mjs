import './composer-test-helpers.mjs';
// Packaged UI and a restarted real host; no personal data or provider requests.
import {spawn} from 'node:child_process';
import {fileURLToPath} from 'node:url';
import assert from 'node:assert/strict';
import {chromium,expect} from '@playwright/test';
const fixture=spawn(process.env.AMPLIFIER_TEST_PYTHON||fileURLToPath(new URL('../../.venv/bin/python',import.meta.url)),[fileURLToPath(new URL('../../tests/fixtures/restored_history_ui_server.py',import.meta.url))],{stdio:['ignore','pipe','inherit']});
let browser;
try{
 const url=await new Promise((resolve,reject)=>{let output='';const timer=setTimeout(()=>reject(Error('Fixture timeout')),15000);fixture.once('exit',code=>{clearTimeout(timer);reject(Error('Fixture exited '+code))});fixture.stdout.on('data',chunk=>{output+=chunk;for(const line of output.split('\n'))try{const row=JSON.parse(line);if(row.url){clearTimeout(timer);resolve(row.url)}}catch{}})});
 browser=await chromium.launch({headless:true,args:process.env.CHROMIUM_SINGLE_PROCESS==='1'?['--single-process','--no-zygote']:[]});
 const page=await browser.newPage({viewport:{width:390,height:844},extraHTTPHeaders:{Authorization:'Bearer fixture-browser-control-token'}});
 await page.addInitScript(()=>sessionStorage.setItem('amplifier.clientId','previous-browser'));
 const errors=[],actions=[];
 page.on('pageerror',error=>errors.push(error.message));
 page.on('request',request=>{if(request.method()==='POST'&&new URL(request.url()).pathname==='/api/actions')actions.push(request.postDataJSON())});
 const inspect=async()=>await(await page.request.get(url+'/fixture')).json();
 await page.goto(url);
 const composer=page.getByRole('textbox',{name:'Message Amplifier'}),send=page.getByRole('button',{name:'Send message',exact:true});
 await expect(composer).toHaveDraft('Saved unsent draft');
 await composer.fill('New draft while the restored chat loads');
 await expect(composer).toBeEditable();await expect(send).toBeDisabled();
 assert.deepEqual((await inspect()).started,[]);assert.deepEqual((await inspect()).sent,[]);
 assert.equal((await page.request.post(url+'/fixture/release')).status(),200);
 await expect(send).toBeEnabled();
 await expect(composer).toHaveDraft('New draft while the restored chat loads');
 await expect(page.getByText('Saved CLI answer',{exact:true})).toBeVisible();
 // Inspect the actual browser projection, not a fabricated row or fixture-only read.
 const projected=()=>page.evaluate(()=>{
  const state=window.amplifier.getState();
  return state.sessions.find(row=>row.id===state.selectedSessionId).messages.filter(row=>row.text==='Saved CLI question');
 });
 const saved=await projected();
 assert.equal(saved.length,1);
 assert.equal(saved[0].displayOnly,true,'Restored native history must use the display-only window');
 assert.equal(saved[0].nativeInputId,'restored-native-input');
 assert.equal(saved[0].inputId,undefined,'A saved native marker grants no command identity');
 const finished={
  version:1,inputId:'restored-native-input',generationId:'restored-native-generation',
  phase:'done',basis:'generation_finished',startedAt:1767268800,updatedAt:1767268842,endedAt:1767268842,
  receipt:'done',
 };
 assert.deepEqual(saved[0].inputStatus,finished);
 const savedRow=page.locator(`[data-message-id="${saved[0].id}"]`);
 const checkSaved=async()=>{
  // The client shows a status line in a message only for a failed turn. A
  // finished turn keeps its exact terminal evidence (fixed start and end, 42
  // seconds) in the browser projection and shows no status line and no timer.
  await expect(savedRow).toHaveCount(1);await expect(savedRow).toContainText('Saved CLI question');
  assert.deepEqual((await projected()).map(row=>row.inputStatus),[finished]);
  await expect(savedRow.locator('.a-input-status,.a-input-duration')).toHaveCount(0);
  assert.doesNotMatch(await savedRow.innerText(),/Turn finished|Working|Received|Status unknown/);
  await expect(savedRow.getByRole('button',{name:'Copy message as Markdown',exact:true})).toHaveCount(1);
  await expect(savedRow.locator('.a-message-actions button')).toHaveCount(1);
  await expect(savedRow.getByRole('button',{name:/Edit message|Fork conversation|Reply to|React to/})).toHaveCount(0);
 };
 await checkSaved();await page.waitForTimeout(1200);await checkSaved();
 const ready=await inspect();assert.equal(ready.originalsUnchanged,true);assert.deepEqual(ready.started,[]);assert.deepEqual(ready.sent,[]);
 assert.equal(actions.filter(row=>row.action==='session.select').length,0,'No navigation was needed to restore Send');
 await send.click();await expect(page.getByText('Synthetic first response',{exact:true})).toBeVisible();
 const sent=await inspect();assert.equal(sent.sent.length,1);assert.equal(sent.sent[0].text,'New draft while the restored chat loads');
 assert.equal(actions.filter(row=>row.action==='conversation.send').length,1);assert.deepEqual(errors,[]);
 console.log('Composer readiness passed: restored selection, editable draft during loading, automatic Send recovery, exact native display-only terminal status kept in the projection with no status line or timer in the finished message, copy-only controls, original files retained, zero model work before explicit submission, exactly one send.');
}finally{
 try{await browser?.close()}
 finally{
  // End cleanly also when a step failed: wait for the fixture's own exit.
  if(fixture.exitCode===null&&fixture.signalCode===null){
   const exited=new Promise(resolve=>fixture.once('exit',resolve));
   fixture.kill();
   const forced=setTimeout(()=>fixture.kill('SIGKILL'),10000);
   await exited;clearTimeout(forced);
  }
 }
}
