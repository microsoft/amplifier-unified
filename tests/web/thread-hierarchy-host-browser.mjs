// Real host HTTP/SSE and bundled production client; synthetic data, no model calls.
import './composer-test-helpers.mjs';
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {createHash} from 'node:crypto';
import {mkdir,mkdtemp,readFile,writeFile} from 'node:fs/promises';
import {join,resolve} from 'node:path';
import {fileURLToPath} from 'node:url';
import {chromium,expect as baseExpect} from '@playwright/test';
import {fixturePython} from './fixture-python.mjs';
import {finishFixture} from './fixture-lifecycle.mjs';
import {startFixture} from './fixture-readiness.mjs';
import {showFixtureConversation} from './browser-chat-pages.mjs';
import {openSettingsPage} from '../../.build/web-client/tests/browser-settings.mjs';

const root=fileURLToPath(new URL('../../',import.meta.url));
const host=resolve(process.env.AMPLIFIER_TEST_HOST_ROOT||root);
const base=resolve(process.env.AMPLIFIER_TEST_ARTIFACTS||process.env.AMPLIFIER_TEST_OUTPUT_DIR||join(root,'working-files'));
await mkdir(base,{recursive:true});
const output=await mkdtemp(join(base,'thread-pairing-'));
const expect=baseExpect.configure({timeout:10000});
const report={scope:'Real host HTTP/SSE + production built browser; synthetic saved conversations; no provider calls, live user data, publication or deployment.',output,host,startedAt:new Date().toISOString(),checks:[],reads:[],actions:[],errors:[],offOrigin:[],cleanup:{}};
const sourcePaths=['tests/fixtures/thread_hierarchy_ui_server.py','tests/web/thread-hierarchy-host-browser.mjs'];
const hashes=async()=>Object.fromEntries(await Promise.all(sourcePaths.map(async name=>[name,createHash('sha256').update(await readFile(join(root,name))).digest('hex')])));
const fixtureEnv=Object.fromEntries(['PATH','LANG','LC_ALL','SYSTEMROOT','WINDIR'].filter(key=>process.env[key]).map(key=>[key,process.env[key]]));
const digest=bytes=>createHash('sha256').update(bytes).digest('hex');
async function verifyInputs(identity,component){
 for(const [name,expected] of Object.entries(identity.inputs))assert.equal(digest(await readFile(join(host,name))),expected,name);
 for(const [name,expected] of Object.entries(component.assets))assert.equal(digest(await readFile(join(host,'amplifier_web/static',name))),expected.sha256,name);
}
report.sourceBefore=await hashes();
report.hostCommit=execFileSync('git',['-C',host,'rev-parse','HEAD'],{encoding:'utf8'}).trim();
report.hostChanges=execFileSync('git',['-C',host,'status','--porcelain'],{encoding:'utf8'});
let logs='',browser,page,ready,failure,owned;
const pendingResponses=[];
const panel=()=>page.locator('[data-part="thread-hierarchy"]');
const transcript=()=>panel().locator('.a-thread-transcript');
const row=title=>panel().getByRole('button',{name:new RegExp('^'+title+' ')});
const composer=()=>page.getByRole('textbox',{name:'Message Amplifier',exact:true});
const frames=()=>page.evaluate(()=>new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(done))));
const check=name=>{report.checks.push(name);console.log('PASS '+name)};
const screenshot=async name=>{await page.screenshot({path:join(output,name+'.png'),animations:'disabled'})};
async function retained(){return page.evaluate(()=>{const state=window.amplifier.getState(),chat=state.sessions.find(row=>row.id===state.selectedSessionId);return {selectedSessionId:state.selectedSessionId,draft:state.view.draft,attachments:chat?.draftAttachments,canvas:state.canvas,canvasWorkspace:state.canvasWorkspace,scrollTop:document.querySelector('.a-messages')?.scrollTop}})}
async function openThreads(){const trigger=page.locator('[data-part="header"]').getByRole('button',{name:/^Sub-threads of Parent/});await trigger.focus();await page.keyboard.press('Enter');await expect(panel()).toBeVisible();await expect(panel().getByRole('button',{name:'Close sub-threads',exact:true})).toBeFocused()}
async function findThread(title){await panel().getByRole('searchbox',{name:'Find sub-threads'}).fill(title);await expect(row(title)).toBeVisible();await row(title).click();await expect(transcript()).toBeVisible();await expect(transcript().locator('[data-preview-message-id]').first()).toBeVisible()}
async function closeThreads(){await panel().getByRole('button',{name:'Close sub-threads',exact:true}).click();await expect(panel()).toHaveCount(0)}
async function toggleFocus(enabled){await openSettingsPage(page,'chat-input');const control=page.getByRole('checkbox',{name:'Focus on my chats',exact:true});if(await control.isChecked()!==enabled)await control.click();await expect.poll(()=>page.evaluate(()=>window.amplifier.getState().settings.focusOnMyChats)).toBe(enabled);await expect(control).toBeChecked({checked:enabled});await page.getByRole('button',{name:/^Close (settings|panel)$/}).click()}
async function readableWorker(variant){
 const button=row('Worker child'),title=button.locator('strong'),details=transcript().locator('.a-thread-snapshot-details');
 await expect(title).toHaveText('Worker child');await expect(title).toBeVisible();await frames();
 const geometry=await button.evaluate(node=>{
  const title=node.querySelector('strong'),metadata=node.querySelector('small'),box=node.getBoundingClientRect(),style=getComputedStyle(node);
  const titleBox=title.getBoundingClientRect(),metaBox=metadata.getBoundingClientRect(),range=document.createRange();range.selectNodeContents(title);
  return {viewport:innerWidth,buttonWidth:box.width,contentWidth:box.width-parseFloat(style.paddingLeft)-parseFloat(style.paddingRight)-parseFloat(style.borderLeftWidth)-parseFloat(style.borderRightWidth),titleWidth:titleBox.width,titleHeight:titleBox.height,titleBottom:titleBox.bottom,titleLineCount:range.getClientRects().length,titleScrollWidth:title.scrollWidth,titleClientWidth:title.clientWidth,metadataTop:metaBox.top,metadataWidth:metaBox.width,metadataScrollWidth:metadata.scrollWidth,metadataClientWidth:metadata.clientWidth,metadataLength:metadata.textContent.length};
 });
 (report.geometry??=[]).push({variant,...geometry});
 assert.ok(geometry.titleWidth>=200,`${variant}: Worker title must not collapse beside the long path`);
 assert.ok(geometry.titleWidth>=geometry.contentWidth*.9,`${variant}: title has its own full-width line`);
 assert.equal(geometry.titleLineCount,1,`${variant}: short title stays on one line`);
 assert.ok(geometry.titleScrollWidth<=geometry.titleClientWidth+1,`${variant}: title is not clipped`);
 assert.ok(geometry.metadataTop>=geometry.titleBottom-1,`${variant}: workspace metadata is below title`);
 assert.ok(geometry.metadataLength>100,`${variant}: exercise the real long workspace path`);
 assert.ok(geometry.metadataScrollWidth<=geometry.metadataClientWidth+1,`${variant}: long path wraps inside its row`);
 await expect(details).toBeVisible();assert.equal(await details.evaluate(node=>node.open),false);
 await expect(details.locator('code')).not.toBeVisible();
 // Details stay available by keyboard without making a long revision the default.
 await details.locator('summary').focus();await page.keyboard.press('Enter');
 await expect(details.locator('code')).toBeVisible();await expect(details.locator('code')).not.toBeEmpty();
 await page.keyboard.press('Enter');await expect(details.locator('code')).not.toBeVisible();
 assert.equal(await panel().evaluate(node=>node.scrollWidth<=node.clientWidth),true);
 check(`${variant} title stays readable above long metadata with compact snapshot details`);
}
try{
 owned=await startFixture({command:fixturePython(join(root,'.venv/bin/python')),args:['-B','-u',join(root,'tests/fixtures/thread_hierarchy_ui_server.py')],env:{...fixtureEnv,AMPLIFIER_TEST_HOST_ROOT:host,AMPLIFIER_TEST_OUTPUT_DIR:output},tag:'thread-hierarchy',name:'Thread hierarchy'});
 ready={url:owned.base};owned.fixture.stderr.on('data',chunk=>{logs+=chunk});
 browser=await chromium.launch({headless:true,...(process.env.UNIFIED_BROWSER_SINGLE_PROCESS?{args:['--no-zygote','--single-process','--disable-gpu']}:{})});
 const context=await browser.newContext({viewport:{width:1440,height:1000},extraHTTPHeaders:{Authorization:'Bearer fixture-browser-control-token'},reducedMotion:'reduce',serviceWorkers:'block'});
 context.setDefaultTimeout(12000);context.setDefaultNavigationTimeout(20000);
 context.on('page',opened=>opened.on('pageerror',error=>report.errors.push(error.stack||String(error))));
 await context.route('**/*',async route=>{const request=route.request(),url=new URL(request.url());if(url.origin!==ready.url){report.offOrigin.push(url.href);return route.abort('blockedbyclient')}if(request.method()==='POST'&&url.pathname==='/api/actions'){const value=request.postDataJSON();report.actions.push(value.action==='shell.command'?value.args:value)}if(['/api/threads','/api/thread-preview'].includes(url.pathname))report.reads.push({path:url.pathname,query:Object.fromEntries(url.searchParams)});await route.continue()});
 page=await context.newPage();
 report.resourceResponses=[];
 context.on('response',response=>{if(response.url().includes('/api/shell'))pendingResponses.push(response.json().then(value=>{report.resourceResponses.push({url:response.url(),value})}).catch(()=>{}))});
 const inspect=()=>page.request.get(ready.url+'/fixture').then(response=>response.json());
 report.fixture=await page.request.get(ready.url+'/fixture/provenance').then(response=>response.json());
 assert.equal(report.fixture.serverFile,join(host,'amplifier_web/server.py'));
 report.clientComponent=JSON.parse(await readFile(join(host,'amplifier_web/static/client-component.json'),'utf8'));
 await verifyInputs(report.fixture,report.clientComponent);
 const build=await page.request.get(ready.url+'/build.json');assert.equal(build.ok(),true);
 assert.equal(createHash('sha256').update(await build.body()).digest('hex'),report.fixture.inputs['amplifier_web/static/build.json']);
 const index=await page.request.get(ready.url+'/');assert.equal(index.ok(),true);
 const entries=[...new Set([...((await index.text()).matchAll(/(?:src|href)="([^"]+\.(?:js|css))"/g))].map(match=>match[1]))];
 assert.ok(entries.length>0);report.servedAssets={};
 for(const path of entries){const name=path.replace(/^\//,'');assert.ok(report.clientComponent.assets[name],name);const response=await page.request.get(ready.url+'/'+name);assert.equal(response.ok(),true);report.servedAssets[name]=digest(await response.body());assert.equal(report.servedAssets[name],report.clientComponent.assets[name].sha256)}
 await page.goto(ready.url);await showFixtureConversation(page);
 await expect(page.locator('[data-part="session-heading"]')).toHaveText('Parent');
 assert.equal(await page.evaluate(()=>window.amplifier.getState().settings.focusOnMyChats),false);
 await expect(page.locator('[data-part="header"]').getByRole('button',{name:/^Sub-threads of Parent/})).toHaveCount(0);
 check('fresh installation defaults off without hierarchy');
 await toggleFocus(true);
 const peer=await context.newPage();await peer.goto(ready.url);await peer.waitForFunction(()=>window.amplifier?.getState()?.settings?.focusOnMyChats===true);await peer.close();
 check('visible settings control persists installation-owner focus for another client');
 const ids=(await inspect()).ids;
 report.phaseFailures=[];
 try{
 const sidebar=page.locator('#workspace-navigation');
 await expect(sidebar.locator(`[data-sidebar-section="pinned"] [data-session-id="${ids.Parent}"]`)).toBeVisible();
 await expect(sidebar.locator(`[data-sidebar-section="recent"] [data-session-id="${ids.Parent}"]`)).toBeVisible();
 await expect(sidebar.locator(`[data-session-id="${ids['Commissioned child']}"]`)).toHaveCount(0);
 await expect(sidebar.locator(`[data-session-id="${ids['Worker child']}"]`)).toHaveCount(0);
 await sidebar.getByRole('button',{name:'Search chats',exact:true}).click();
 await page.getByRole('searchbox',{name:'Search chats',exact:true}).fill('Worker child');
 const searchResult=page.locator(`.a-chat-search-page [data-session-id="${ids['Worker child']}"]`).filter({visible:true});
 await expect(searchResult).toHaveCount(1);
 await expect(searchResult).toContainText('Worker child');
 await expect(searchResult).toContainText('Under Parent');
 assert.equal((await retained()).selectedSessionId,ids.Parent);
 check('focused sidebar excludes pinned child while explicit Search finds worker with lineage');
 }catch(error){report.phaseFailures.push({phase:'sidebar-search',error:error.stack,dom:await page.locator('body').innerText(),rows:await page.locator('.a-chat-search-page [data-session-id]').evaluateAll(nodes=>nodes.map(node=>({text:node.textContent,html:node.outerHTML,ancestors:[...function*(n){while(n){yield n;n=n.parentElement}}(node)].map(n=>({tag:n.tagName,classes:n.className,hidden:n.hidden,display:getComputedStyle(n).display,visibility:getComputedStyle(n).visibility}))})))});await screenshot('sidebar-search-failure');console.error('FAIL sidebar-search '+error.message)}
 try{
 await page.evaluate(async()=>{const state=window.amplifier.getState();if(!state.selectedWorkspaceId)throw Error('Fixture has no registered workspace');const result=await window.amplifier.dispatch('view.update',{patch:{workSurface:'workspace',workWorkspaceId:state.selectedWorkspaceId,workWorkspaceTab:'chats'}});if(!result.accepted)throw Error(JSON.stringify(result))});
 const workspace=page.getByRole('region',{name:'Workspace chats',exact:true});
 await expect(workspace.getByRole('group',{name:'Workspace chats to show'})).toBeVisible();
 await workspace.getByRole('searchbox',{name:'Search your work',exact:true}).fill('Worker child');
 await workspace.getByRole('searchbox',{name:'Search your work',exact:true}).press('Tab');
 await expect(workspace.locator(`[data-session-id="${ids['Worker child']}"]`)).toHaveCount(0);
 await workspace.getByRole('group',{name:'Workspace chats to show'}).getByRole('button',{name:'All',exact:true}).click();
 await expect(workspace.locator(`[data-session-id="${ids['Worker child']}"]`)).toBeVisible();
 await expect(workspace.locator(`[data-session-id="${ids['Worker child']}"]`)).toContainText('Under Parent');
 await workspace.getByRole('group',{name:'Workspace chats to show'}).getByRole('button',{name:'My chats',exact:true}).click();
 await expect(workspace.locator(`[data-session-id="${ids['Worker child']}"]`)).toHaveCount(0);
 check('workspace My chats and explicit All preserve worker discovery and lineage');
 }catch(error){report.phaseFailures.push({phase:'workspace-all',error:error.stack});await screenshot('workspace-all-failure');console.error('FAIL workspace-all '+error.message)}
 await showFixtureConversation(page);
 await composer().fill('Keep this unfinished parent draft.');
 // Upload through the ordinary browser UI; attachment state is not fabricated.
 await page.locator('input[type="file"]').first().setInputFiles({name:'thread-parent.txt',mimeType:'text/plain',buffer:Buffer.from('Parent draft attachment canary')});
 await expect(page.getByText('thread-parent.txt',{exact:true})).toBeVisible();
 await page.evaluate(async()=>{const result=await window.amplifier.dispatch('canvas.show',{kind:'markdown',title:'Parent Canvas',content:'# Parent Canvas canary'});if(!result.accepted)throw Error(JSON.stringify(result))});
 await expect(page.getByText('Parent Canvas canary',{exact:true})).toBeVisible();
 await page.waitForFunction(()=>window.amplifier.getState().canvas?.renderReports?.preview?.status==='ready');
 await page.locator('.a-messages').evaluate(node=>{if(node.scrollHeight-node.clientHeight<500)throw Error('Parent must overflow for scroll preservation');node.scrollTop=250;node.dispatchEvent(new Event('scroll'))});
 await frames();const before=await retained(),fixtureBefore=await inspect(),canonicalBefore=fixtureBefore.canonical,actionStart=report.actions.length;
 assert.ok(before.scrollTop>0);
 await openThreads();await expect(panel().locator('.a-thread-select')).toHaveCount(50);
 await panel().getByRole('button',{name:'More threads',exact:true}).click();await expect(panel().locator('.a-thread-select')).toHaveCount(3);
 assert.ok(report.reads.at(-1).query.directoryRevision);
 check('real hierarchy list pages with a directory revision');
 await panel().getByRole('button',{name:'Previous threads',exact:true}).click();await expect(panel().locator('.a-thread-select')).toHaveCount(50);
 await page.request.post(ready.url+'/fixture/change-directory');
 await panel().getByRole('button',{name:'More threads',exact:true}).click();await expect(panel().getByRole('alert')).toContainText('changed');
 await panel().getByRole('button',{name:'Retry list',exact:true}).click();await expect(panel().locator('.a-thread-select')).toHaveCount(50);await expect(panel().getByRole('alert')).toHaveCount(0);
 check('stale directory refuses continuation and explicit retry recovers');
 await panel().getByRole('searchbox',{name:'Find sub-threads'}).fill('Needle');await expect(row('Commissioned child')).toBeVisible();
 await panel().getByRole('button',{name:'Expand Commissioned child',exact:true}).click();await expect(row('Needle grandchild')).toBeVisible();await row('Needle grandchild').click();
 await expect(transcript().locator('[data-preview-message-id]')).toHaveCount(3);await expect(panel().getByLabel('Thread ancestry')).toContainText('Parent');
 check('nested filtered branch reads real saved grandchild without selecting');
 await findThread('Commissioned child');await expect(transcript().locator('[data-preview-message-id]')).toHaveCount(20);
 await transcript().getByRole('button',{name:'Load earlier messages',exact:true}).click();await expect(transcript().locator('[data-preview-message-id]')).toHaveCount(40);
 await transcript().getByRole('button',{name:'Load earlier messages',exact:true}).click();await expect(transcript().locator('[data-preview-message-id]')).toHaveCount(45);
 await expect(transcript()).not.toContainText('PRIVATE PREVIEW CANARY');await expect(transcript().locator('.ProseMirror')).toHaveCount(0);
 check('real preview public-only envelope and cursor paging');
 await findThread('Worker child');await expect(transcript()).toContainText('Worker history is read-only. Continue in its parent chat.');
 await readableWorker('desktop');
 await screenshot('desktop-passive-worker');await closeThreads();await frames();
 const after=await retained();assert.equal(after.selectedSessionId,before.selectedSessionId);assert.equal(after.draft,before.draft);assert.deepEqual(after.attachments,before.attachments);assert.deepEqual(after.canvas,before.canvas);assert.deepEqual(after.canvasWorkspace,before.canvasWorkspace);assert.equal(after.scrollTop,before.scrollTop);
 const passive=report.actions.slice(actionStart).filter(body=>/^(session\.|conversation\.|attention\.read|attachment\.|ownership\.)/.test(body.action));assert.deepEqual(passive,[]);
 const fixtureAfter=await inspect(),canonicalAfter=fixtureAfter.canonical;for(const title of ['Parent','Commissioned child','Worker child','Needle grandchild'])assert.deepEqual(canonicalAfter[title],canonicalBefore[title]);
 assert.deepEqual(fixtureAfter.started,fixtureBefore.started);
 assert.deepEqual(fixtureAfter.sent,fixtureBefore.sent);assert.deepEqual(fixtureAfter.stopped,fixtureBefore.stopped);
 assert.deepEqual(fixtureAfter.actions.slice(fixtureBefore.actions.length).filter(body=>/^(session\.|conversation\.|attention\.read|attachment\.|ownership\.)/.test(body.action)),[]);
 check('passive browsing preserves parent selection draft attachment Canvas scroll read-state and canonical ancestry');
 await page.locator('[data-part="header"]').getByRole('button',{name:'1 sub-threads need you in Parent',exact:true}).click();
 await expect(panel().getByRole('group',{name:'Sub-thread status'}).getByRole('button',{name:'Needs you',exact:true})).toHaveAttribute('aria-pressed','true');
 await expect(panel().locator('.a-thread-select')).toHaveCount(1);
 assert.equal(report.reads.at(-1).query.status,'attention');
 await panel().getByRole('button',{name:'Expand Commissioned child',exact:true}).click();
 await expect(row('Needle grandchild')).toBeVisible();await row('Needle grandchild').click();
 await expect(transcript().locator('[data-preview-message-id]')).toHaveCount(3);
 await screenshot('attention-deep-descendant');
 await panel().getByRole('group',{name:'Sub-thread status'}).getByRole('button',{name:'All threads',exact:true}).click();
 await expect(panel().locator('.a-thread-select')).toHaveCount(50);
 // A new explicit intent for the same parent must supersede the open panel's filter.
 await page.locator('[data-part="header"]').getByRole('button',{name:'1 sub-threads need you in Parent',exact:true}).click();
 await expect(panel().getByRole('group',{name:'Sub-thread status'}).getByRole('button',{name:'Needs you',exact:true})).toHaveAttribute('aria-pressed','true');
 await expect(panel().locator('.a-thread-select')).toHaveCount(1);
 await closeThreads();
 check('Needs you badge filters actionable descendant branches before generic pagination');
 check('same-parent attention badge re-click replaces the open All filter');
 await openThreads();await findThread('Commissioned child');await transcript().getByRole('button',{name:'Show as primary',exact:true}).click();await expect(transcript()).toHaveCount(0);
 await findThread('Commissioned child');await transcript().getByRole('button',{name:'Return to subordinate',exact:true}).click();await expect(transcript()).toHaveCount(0);
 const display=report.actions.filter(body=>body.action==='session.threadDisplay');assert.equal(display.length,2);assert.equal(display[0].args.mode,'primary');assert.equal(display[1].args.mode,'subordinate');assert.equal(display[1].args.expectedRevision,display[0].args.expectedRevision+1);
 assert.deepEqual((await inspect()).canonical['Commissioned child'],canonicalBefore['Commissioned child']);check('explicit reversible display CAS leaves canonical root ancestry intact');
 await findThread('Commissioned child');await transcript().getByRole('button',{name:'Open chat',exact:true}).click();await expect(panel()).toHaveCount(0);await expect(page.locator('[data-part="session-heading"]')).toHaveText('Commissioned child');
 check('only explicit Open chat selects the previewed root');
 await page.evaluate(async id=>{const result=await window.amplifier.dispatch('session.select',{id});if(!result.accepted)throw Error(JSON.stringify(result))},ids.Parent);
 await expect(page.locator('[data-part="session-heading"]')).toHaveText('Parent');await expect(composer()).toHaveDraft('Keep this unfinished parent draft.');
 await page.setViewportSize({width:390,height:844});await openThreads();await expect(panel()).toHaveAttribute('role','dialog');await expect(panel()).toHaveAttribute('aria-modal','true');
 await findThread('Worker child');await readableWorker('narrow');await screenshot('narrow-passive-worker');await page.keyboard.press('Escape');await expect(panel()).toHaveCount(0);
 check('narrow real-host dialog preview and Escape recovery');
 await page.setViewportSize({width:1440,height:1000});await toggleFocus(false);await expect(page.locator('[data-part="header"]').getByRole('button',{name:/^Sub-threads of Parent/})).toHaveCount(0);
 await page.reload();await showFixtureConversation(page);assert.equal(await page.evaluate(()=>window.amplifier.getState().settings.focusOnMyChats),false);check('off restores legacy navigation and survives reload');
 const final=await inspect();assert.deepEqual(final.sent,[]);assert.deepEqual(final.stopped,[]);report.runtime={started:final.started,sent:final.sent,stopped:final.stopped};
 await verifyInputs(report.fixture,report.clientComponent);report.hostAndAssetsStable=true;
 assert.deepEqual(report.errors,[]);assert.deepEqual(report.offOrigin,[]);
}catch(error){failure=error;report.failure=error.stack||String(error);console.error(report.failure);if(page){await screenshot('failure').catch(()=>{});report.failureDOM=await page.locator('body').innerText().catch(()=>null);report.failureState=await page.evaluate(()=>{const state=window.amplifier?.getState();return state?{client:state.client,settings:state.settings,selectedSessionId:state.selectedSessionId,view:state.view,shell:window.amplifier.getShellState()}:null}).catch(()=>null)}process.exitCode=1}
finally{
 try{await finishFixture({label:'Thread hierarchy host fixture',close:[['browser',()=>browser?.close()]],stop:async()=>{if(owned)report.cleanup.fixture=await owned.stop()}});report.cleanup.browserClosed=true}catch(error){report.cleanup.failure=error.stack||String(error);process.exitCode=1}
 await Promise.all(pendingResponses);
 report.sourceAfter=await hashes();report.sourcesStable=JSON.stringify(report.sourceBefore)===JSON.stringify(report.sourceAfter);report.finishedAt=new Date().toISOString();report.passed=!failure&&!report.phaseFailures?.length&&!report.cleanup.failure&&report.sourcesStable;
 if(!report.passed)process.exitCode=1;
 await writeFile(join(output,'fixture.log'),logs);await writeFile(join(output,'result.json'),JSON.stringify(report,null,2)+'\n');console.log(JSON.stringify({passed:report.passed,output,checks:report.checks,cleanup:report.cleanup}));
}
