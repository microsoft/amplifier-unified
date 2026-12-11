import {fixturePython} from './fixture-python.mjs';
import {ownFixture,finishFixture} from './fixture-lifecycle.mjs';
import {openSettingsPage} from '../../.build/web-client/tests/browser-settings.mjs';
import {spawn} from 'node:child_process';
import {fileURLToPath} from 'node:url';
import {mkdir,writeFile} from 'node:fs/promises';
import {chromium,expect} from '@playwright/test';
import assert from 'node:assert/strict';

const origin='http://127.0.0.1:8989', headers={Authorization:'Bearer fixture-browser-control-token'};
const fixture=spawn(fixturePython(fileURLToPath(new URL('../../.venv/bin/python',import.meta.url))),[fileURLToPath(new URL('../../tests/fixtures/connectors_ui_server.py',import.meta.url))],{stdio:['ignore','ignore','pipe']});
const stopFixture=ownFixture(fixture,{label:'Connector fixture'});
let fixtureError='';fixture.stderr.on('data',chunk=>{fixtureError+=chunk.toString()});
let browser,failure,evidence={assertionsPassed:false};
const artifacts=process.env.CONNECTOR_ARTIFACT_DIR;
try {
  let started=false;
  for(let i=0;i<150;i++){try{if((await fetch(origin+'/api/health')).ok){started=true;break}}catch{}await new Promise(r=>setTimeout(r,100))}
  assert.ok(started,fixtureError.slice(-1500));
  browser=await chromium.launch({headless:true});
  const context=await browser.newContext({viewport:{width:1350,height:950},extraHTTPHeaders:headers});
  const page=await context.newPage(), errors=[];page.on('pageerror',error=>errors.push(error.message));
  const info=()=>fetch(origin+'/fixture/info',{headers}).then(r=>r.json());
  await page.goto(origin);await page.waitForSelector('#amp-one');
  const state=()=>page.evaluate(()=>window.amplifier.getState());
  const action=(name,args)=>page.evaluate(([name,args])=>window.amplifier.dispatch(name,args),[name,args]);
  await action('view.update',{patch:{draft:'Unsent draft stays here'}});
  const selected=(await state()).selectedSessionId;
  await openSettingsPage(page,'tool-connections');
  await page.getByRole('button',{name:'Add MCP connection',exact:true}).click();
  await page.getByLabel('Display name',{exact:true}).fill('Local authorization fixture');
  await page.getByLabel('Connection type',{exact:true}).selectOption('streamable-http');
  await page.getByLabel('MCP endpoint',{exact:true}).fill((await info()).endpoint);
  await page.getByLabel('Authorization',{exact:true}).selectOption('oauth');
  const configuredOAuth=(await info()).oauth;
  await page.getByLabel('Sign-in setup',{exact:true}).selectOption('registered');
  await page.getByLabel('Authorization server URL',{exact:true}).fill(configuredOAuth.issuer);
  await page.getByLabel('Client ID',{exact:true}).fill(configuredOAuth.clientId);
  await page.getByRole('button',{name:'Save connection',exact:true}).click();
  await page.waitForFunction(()=>window.amplifier.getState().smartTools.servers.length===1);
  assert.equal((await info()).registrations,0);
  assert.equal((await state()).smartTools.servers[0].connectionState,'disconnected');
  await page.getByRole('button',{name:'View connections',exact:true}).click();
  await page.getByRole('button',{name:/Local authorization fixture.*disconnected/}).click();
  await page.getByRole('button',{name:'Connect',exact:true}).click();
  await page.waitForFunction(()=>window.amplifier.getState().smartTools.servers[0].connectionState==='auth-required');
  assert.equal((await info()).registrations,0,'Connect must not start interactive authorization');
  await page.getByRole('button',{name:'Sign in',exact:true}).click();
  const authorize=page.getByRole('link',{name:'Review access and authorize',exact:true});
  await authorize.waitFor();
  const popupPromise=context.waitForEvent('page');await authorize.click();const consent=await popupPromise;
  await consent.getByRole('button',{name:'Approve fixture access',exact:true}).click();
  await consent.getByText('Authorization response received.',{exact:false}).waitFor();
  assert.equal(new URL(consent.url()).pathname,'/oauth/mcp/complete');assert.equal(new URL(consent.url()).search,'');
  await page.waitForFunction(()=>window.amplifier.getState().smartTools.servers[0].connectionState==='ready');
  await expect(page.getByText(/Account identity: Fixture fixture-user/)).toBeVisible();
  await expect(page.getByText(/Granted access: records:read/)).toBeVisible();
  let server=(await state()).smartTools.servers[0];
  assert.ok(server.tools.every(t=>!t.inputSchema));assert.deepEqual(server.loadedSchemas,{});
  await page.getByRole('button',{name:/Read Record.*Read one fixture record/i}).click();
  await page.getByLabel('Key',{exact:false}).fill('browser-first');
  await page.getByRole('button',{name:'Run tool',exact:true}).click();
  await page.getByText('"key": "browser-first"',{exact:false}).waitFor();
  assert.equal((await info()).calls,1);
  server=(await state()).smartTools.servers[0];
  assert.deepEqual(Object.keys(server.loadedSchemas),['read_record']);
  const agent=async(action,args)=>{const response=await fetch(origin+'/fixture/agent',{method:'POST',headers:{...headers,'Content-Type':'application/json'},body:JSON.stringify({action,args})});assert.ok(response.ok);return response.json()};
  await agent('smartTools.discover',{id:server.id,query:'record'});
  await agent('smartTools.schemas',{id:server.id,names:['read_record'],catalogRevision:server.catalogRevision});
  await agent('smartTools.call',{id:server.id,name:'read_record',arguments:{key:'agent-second'},catalogRevision:server.catalogRevision});
  assert.equal((await info()).calls,2);
  await agent('smartTools.call',{id:server.id,name:'change_tools',arguments:{},catalogRevision:server.catalogRevision});
  await page.waitForFunction(()=>window.amplifier.getState().smartTools.servers[0].catalogState==='stale');
  await expect(page.getByRole('button',{name:'Run tool',exact:true})).toHaveCount(0);
  await agent('smartTools.call',{id:server.id,name:'read_record',arguments:{key:'stale-must-not-run'},catalogRevision:server.catalogRevision});
  assert.equal((await info()).calls,2);
  await page.getByRole('button',{name:'Back to Local authorization fixture',exact:true}).click();
  await page.getByRole('button',{name:'Refresh tool definitions',exact:true}).click();
  await page.waitForFunction(()=>window.amplifier.getState().smartTools.servers[0].catalogState==='current');
  await page.getByRole('button',{name:'Disconnect',exact:true}).click();
  await page.waitForFunction(()=>window.amplifier.getState().smartTools.servers[0].connectionState==='disconnected');
  await page.getByRole('button',{name:'Reconnect',exact:true}).click();
  await page.waitForFunction(()=>window.amplifier.getState().smartTools.servers[0].connectionState==='ready');
  assert.equal((await info()).exchanges,1,'Reconnect must reuse the authorized account without new consent or replay');
  assert.equal((await info()).registrations,0,'Configured sign-in must not register a new OAuth client');
  await fetch(origin+'/fixture/principal',{method:'POST',headers:{...headers,'Content-Type':'application/json'},body:JSON.stringify({subject:'principal-two'})});
  await agent('smartTools.call',{id:server.id,name:'read_record',arguments:{key:'wrong-account'}});
  await page.getByText('Account identity: Changed — review required',{exact:true}).waitFor();
  assert.equal((await info()).calls,2,'Different account must not execute the tool');
  await page.getByRole('button',{name:'Accept this account change',exact:true}).click();
  await page.waitForFunction(()=>window.amplifier.getState().smartTools.servers[0].account.status==='accepted');
  assert.equal((await info()).calls,2);
  await agent('smartTools.reconnect',{id:server.id});
  await page.waitForFunction(()=>window.amplifier.getState().smartTools.servers[0].account.status==='verified');
  assert.equal((await state()).smartTools.servers[0].account.subject,'principal-two');
  // A second change is accepted through the same public agent action.
  await fetch(origin+'/fixture/principal',{method:'POST',headers:{...headers,'Content-Type':'application/json'},body:JSON.stringify({subject:'fixture-user'})});
  await agent('smartTools.reconnect',{id:server.id});
  await page.waitForFunction(()=>window.amplifier.getState().smartTools.servers[0].account.status==='changed');
  const review=(await state()).smartTools.servers[0].account;
  await agent('smartTools.accountAccept',{id:server.id,expectedRevision:review.revision,issuer:review.candidate.issuer,subject:review.candidate.subject});
  await agent('smartTools.reconnect',{id:server.id});
  await page.waitForFunction(()=>window.amplifier.getState().smartTools.servers[0].account.status==='verified');
  await page.reload();await page.waitForSelector('#amp-one');
  assert.equal((await state()).selectedSessionId,selected);
  assert.equal((await state()).view.draft,'Unsent draft stays here');
  assert.equal((await info()).calls,2);
  if(artifacts){await mkdir(artifacts,{recursive:true});await page.screenshot({path:artifacts+'/connector-lifecycle-desktop.png',fullPage:true});}
  await page.setViewportSize({width:390,height:844});
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>window.innerWidth),false);
  if(artifacts){await page.locator('[data-part=connector-account]').scrollIntoViewIfNeeded();await page.screenshot({path:artifacts+'/connector-lifecycle-mobile.png',fullPage:true});}
  await page.getByRole('button',{name:'Forget local sign-in',exact:true}).click();
  await page.waitForFunction(()=>window.amplifier.getState().smartTools.servers[0].authorization.consent==='unknown');
  await agent('smartTools.authStart',{id:server.id,redirectOrigin:origin});await authorize.waitFor();
  await agent('smartTools.authStatus',{id:server.id});
  await page.getByRole('button',{name:'Cancel sign-in',exact:true}).click();
  await page.waitForFunction(()=>window.amplifier.getState().smartTools.servers[0].login.phase==='cancelled');
  assert.equal((await info()).exchanges,1);
  await fetch(origin+'/fixture/package',{method:'POST',headers});
  await page.locator('.a-settings-mobile-head').getByRole('button',{name:'Back to Tool connections',exact:true}).click();
  await page.getByRole('button',{name:/Fixture package.*installed/i}).click();
  await page.getByRole('button',{name:'Source & installation options',exact:true}).click();
  await page.getByRole('button',{name:'Uninstall package',exact:true}).click();
  await page.getByText(/Remove these connection registrations before uninstalling:/,{exact:false}).first().waitFor();
  assert.equal((await info()).packageExists,true);
  await page.locator('.a-settings-mobile-head').getByRole('button',{name:'Back to Tool connections',exact:true}).click();
  await page.getByRole('button',{name:/Package dependency.*disconnected/}).click();
  await page.getByRole('button',{name:'Remove connection',exact:true}).click();
  await page.getByRole('button',{name:/Fixture package.*installed/i}).click();
  await page.getByRole('button',{name:'Source & installation options',exact:true}).click();
  await page.getByRole('button',{name:'Uninstall package',exact:true}).click();
  await page.waitForFunction(()=>window.amplifier.getState().smartTools.installations.length===0);
  assert.equal((await info()).packageExists,false);
  assert.equal((await info()).externalWorkExists,true);
  // Seed pre-migration saved client/tokens, then edit through the real form.
  // The fixture reports only preservation booleans, never token bytes.
  const legacySeed=await fetch(origin+'/fixture/legacy',{method:'POST',headers});
  assert.ok(legacySeed.ok);
  await page.setViewportSize({width:1350,height:950});
  await openSettingsPage(page,'tool-connections');
  await page.getByRole('button',{name:/Legacy saved sign-in.*disconnected/}).click();
  await page.getByRole('button',{name:'Edit Legacy saved sign-in',exact:true}).click();
  await expect(page.getByLabel('Sign-in setup',{exact:true})).toHaveValue('keep');
  await expect(page.getByText('Saving keeps the existing sign-in setup and credentials unchanged.',{exact:true})).toBeVisible();
  await page.getByLabel('Display name',{exact:true}).fill('Legacy renamed without sign-in');
  const beforeLegacy=await info();
  await page.getByRole('button',{name:'Save connection',exact:true}).click();
  await page.waitForFunction(()=>window.amplifier.getState().smartTools.servers.some(row=>row.id==='legacy'&&row.name==='Legacy renamed without sign-in'));
  const afterLegacy=await info();
  assert.deepEqual(afterLegacy.legacy,{configurationUnchanged:true,fileUnchanged:true,clientUnchanged:true,tokensUnchanged:true,noConfiguredOauth:true});
  assert.equal(afterLegacy.exchanges,beforeLegacy.exchanges);
  assert.equal(afterLegacy.registrations,0);assert.equal(afterLegacy.calls,2);
  await page.getByRole('button',{name:'View connections',exact:true}).click();
  await page.getByRole('button',{name:/Legacy renamed without sign-in.*disconnected/}).click();
  await page.getByRole('button',{name:'Connect',exact:true}).click();
  await page.waitForFunction(()=>window.amplifier.getState().smartTools.servers.find(row=>row.id==='legacy')?.connectionState==='ready');
  const reusedLegacy=await info();
  assert.equal(reusedLegacy.exchanges,beforeLegacy.exchanges);
  assert.equal(reusedLegacy.registrations,0);assert.equal(reusedLegacy.calls,2);
  assert.equal(reusedLegacy.legacy.tokensUnchanged,true);
  assert.equal(reusedLegacy.legacy.clientUnchanged,true);
  await page.getByRole('button',{name:'Disconnect',exact:true}).click();
  await page.waitForFunction(()=>window.amplifier.getState().smartTools.servers.find(row=>row.id==='legacy')?.connectionState==='disconnected');
  // Actual HTTP client/catalog requests; the finite server emits TTL=0 and an
  // opaque empty cursor, not a patched SDK method or mocked host connection.
  await agent('smartTools.configure',{id:'wire',name:'HTTP journey peer',transport:'streamable-http',url:(await info()).wire.url});
  const connectedWire=await agent('smartTools.connect',{id:'wire'});
  assert.equal(connectedWire.fixtureOperation.status,'completed');
  const wireServer=()=>page.evaluate(()=>window.amplifier.getState().smartTools.servers.find(row=>row.id==='wire'));
  const revision=connectedWire.fixtureOperation.result.catalogRevision;
  assert.match(revision,/\S/);
  const schemaNames=['read_value','recover_value','slow_value'];
  const schemas=(await agent('smartTools.schemas',{id:'wire',names:schemaNames,catalogRevision:revision})).fixtureOperation;
  assert.equal(schemas.status,'completed');
  assert.equal(schemas.result.id,'wire');
  assert.equal(schemas.result.catalogRevision,revision);
  assert.deepEqual(schemas.result.tools.map(tool=>tool.name).sort(),schemaNames);
  for(const tool of schemas.result.tools)assert.deepEqual(tool.inputSchema,{type:'object',properties:{}});
  const expectedSchemas=Object.fromEntries(schemas.result.tools.map(tool=>[tool.name,tool]));
  // A completed fixture operation does not acknowledge the browser's stream.
  // Observe the exact schema generation before taking the TTL preservation baseline.
  await expect.poll(async()=>{
    const row=await wireServer();
    return {catalogRevision:row?.catalogRevision,loadedSchemaRevision:row?.loadedSchemaRevision,loadedSchemas:row?.loadedSchemas};
  }).toEqual({catalogRevision:revision,loadedSchemaRevision:revision,loadedSchemas:expectedSchemas});
  const listCount=data=>data.wire.requests.filter(row=>row.method==='tools/list').length;
  const listedBefore=listCount(await info());
  const loadedSchemas=(await wireServer()).loadedSchemas;
  assert.deepEqual(loadedSchemas,expectedSchemas);
  for(let i=0;i<2;i++){
    const before=await info();
    const read=await agent('smartTools.call',{id:'wire',name:'read_value',arguments:{},catalogRevision:revision});
    assert.equal(read.fixtureOperation.status,'completed');
    assert.equal(read.fixtureOperation.result.structuredContent.name,'read_value');
    const after=await info();
    assert.equal(listCount(after),listCount(before)+1,'Each TTL-zero call revalidates exactly once');
    assert.equal(after.wire.calls.length,before.wire.calls.length+1,'One accepted read means one wire call');
    assert.deepEqual((await wireServer()).loadedSchemas,loadedSchemas);
  }
  assert.ok(listCount(await info())>=listedBefore+2,'TTL zero must revalidate on each call');
  assert.equal((await wireServer()).catalogRevision,revision,'Unchanged TTL-zero definitions keep reviewed schemas');
  for(const [kind,field,method] of [['list','resources','resources/list'],['templates','resourceTemplates','resources/templates/list']]){
    const first=(await agent('smartTools.resources',{id:'wire',kind})).fixtureOperation;
    assert.equal(first.status,'completed');assert.equal(first.result.nextCursor,'');
    assert.equal(first.result[field].length,1);
    const second=(await agent('smartTools.resources',{id:'wire',kind,cursor:first.result.nextCursor})).fixtureOperation;
    assert.equal(second.status,'completed');assert.equal(second.result[field].length,1);
    assert.notEqual(second.result[field][0].name,first.result[field][0].name);
    const sent=(await info()).wire.requests.filter(row=>row.method===method);
    assert.deepEqual(sent.map(row=>[row.cursorPresent,row.cursor]),[[false,null],[true,'']]);
  }
  const resource=(await agent('smartTools.readResource',{id:'wire',uri:'fixture://two'})).fixtureOperation;
  assert.equal(resource.status,'completed');assert.equal(resource.result.contents[0].text,'Installed resource read');
  await openSettingsPage(page,'tool-connections');
  await page.getByRole('button',{name:/HTTP journey peer.*ready/}).click();
  await page.getByRole('button',{name:/Recover value.*Fail once/}).click();
  await page.getByRole('button',{name:'Run tool',exact:true}).click();
  await page.getByText('Deliberate HTTP tool failure',{exact:false}).first().waitFor();
  await expect.poll(async()=>(await info()).wire.calls.filter(name=>name==='recover_value').length).toBe(1);
  await page.getByRole('button',{name:'Run tool',exact:true}).click();
  await page.getByText('Installed HTTP result',{exact:false}).first().waitFor();
  await expect(page.getByText('Deliberate HTTP tool failure',{exact:false})).toHaveCount(0);
  assert.equal((await info()).wire.calls.filter(name=>name==='recover_value').length,2);
  const timedOut=(await agent('smartTools.call',{id:'wire',name:'slow_value',arguments:{},timeoutSeconds:1})).fixtureOperation;
  assert.equal(timedOut.status,'failed');
  assert.match(timedOut.error,/unconfirmed|timed out|timeout/i);
  assert.match(timedOut.error,/not replayed/i);
  await expect.poll(async()=>(await wireServer()).connectionState).toBe('disconnected');
  assert.equal((await wireServer()).catalogState,'stale');
  await expect.poll(async()=>(await info()).wire.slowFinished).toBe(1);
  assert.equal((await info()).wire.calls.filter(name=>name==='slow_value').length,1,'Timeout must not replay accepted work');
  const afterTimeoutCalls=(await info()).wire.calls.length;
  const refused=(await agent('smartTools.call',{id:'wire',name:'read_value',arguments:{}})).fixtureOperation;
  assert.equal(refused.status,'failed');assert.equal(refused.requestState,'not_sent');
  assert.equal((await info()).wire.calls.length,afterTimeoutCalls);
  await agent('smartTools.reconnect',{id:'wire'});
  const recovered=(await agent('smartTools.call',{id:'wire',name:'read_value',arguments:{}})).fixtureOperation;
  assert.equal(recovered.status,'completed');
  assert.equal((await info()).wire.calls.filter(name=>name==='slow_value').length,1);
  await agent('smartTools.disconnect',{id:'wire'});
  // Configure CIMD through the real editor. The local AS initially declines
  // support; no DCR fallback may reach it. A new explicit sign-in can recover.
  await openSettingsPage(page,'tool-connections');
  await page.getByRole('button',{name:'Add MCP connection',exact:true}).click();
  await page.getByLabel('Display name',{exact:true}).fill('Local CIMD fixture');
  await page.getByLabel('Connection type',{exact:true}).selectOption('streamable-http');
  const cimdInfo=(await info()).cimd;
  await page.getByLabel('MCP endpoint',{exact:true}).fill(cimdInfo.endpoint);
  await page.getByLabel('Authorization',{exact:true}).selectOption('oauth');
  await page.getByLabel('Sign-in setup',{exact:true}).selectOption('url');
  await page.getByLabel('Sign-in setup URL',{exact:true}).fill(cimdInfo.clientMetadataUrl);
  await page.getByRole('button',{name:'Save connection',exact:true}).click();
  await page.waitForFunction(()=>window.amplifier.getState().smartTools.servers.some(row=>row.name==='Local CIMD fixture'));
  const cimdId=(await state()).smartTools.servers.find(row=>row.name==='Local CIMD fixture').id;
  assert.equal((await info()).cimd.documentReads,0,'Saving CIMD configuration is inert');
  await page.getByRole('button',{name:'View connections',exact:true}).click();
  await page.getByRole('button',{name:/Local CIMD fixture.*disconnected/}).click();
  await page.getByRole('button',{name:'Sign in',exact:true}).click();
  await page.waitForFunction(id=>window.amplifier.getState().smartTools.servers.find(row=>row.id===id)?.login?.phase==='error',cimdId);
  assert.equal((await info()).cimd.registrations,0);
  assert.equal((await info()).cimd.registrationRequests,0);
  assert.equal((await info()).cimd.tokenRequests,0);
  assert.equal((await info()).cimd.exchanges,0);
  assert.equal((await info()).cimd.documentReads,0);
  const unsupportedError=(await state()).smartTools.servers.find(row=>row.id===cimdId).login.error;
  // Public login errors suppress SDK response bodies, not expose their wording.
  assert.equal(unsupportedError,"Sign-in did not complete. Check the server's OAuth support or configure its documented credentials.");
  await expect(page.getByText(unsupportedError,{exact:true})).toBeVisible();
  const enable=await fetch(origin+'/fixture/cimd-support',{method:'POST',headers:{...headers,'Content-Type':'application/json'},body:JSON.stringify({supported:true})});
  assert.ok(enable.ok);
  // Denial is a separate real consent response; it must not exchange a code.
  for(const decision of ['Deny fixture access','Approve fixture access']){
    await page.getByRole('button',{name:'Sign in',exact:true}).click();
    const link=page.getByRole('link',{name:'Review access and authorize',exact:true});
    await link.waitFor();
    assert.equal(new URL(await link.getAttribute('href')).searchParams.get('client_id'),cimdInfo.clientMetadataUrl);
    const nextPopup=context.waitForEvent('page');await link.click();const consentPage=await nextPopup;
    await consentPage.getByRole('button',{name:decision,exact:true}).click();
    await consentPage.getByText('Authorization response received.',{exact:false}).waitFor();
    await consentPage.close();
    const phase=decision.startsWith('Deny')?'error':'ready';
    await page.waitForFunction(({id,phase})=>window.amplifier.getState().smartTools.servers.find(row=>row.id===id)?.login?.phase===phase,{id:cimdId,phase});
    assert.equal((await info()).cimd.registrations,0);
    assert.equal((await info()).cimd.registrationRequests,0);
    assert.equal((await info()).cimd.exchanges,phase==='ready'?1:0);
    if(phase==='error'){
      assert.equal((await info()).cimd.tokenRequests,0);
      assert.notEqual((await state()).smartTools.servers.find(row=>row.id===cimdId).connectionState,'ready');
    }
  }
  const readyCimd=(await state()).smartTools.servers.find(row=>row.id===cimdId);
  assert.equal(readyCimd.login.phase,'ready');
  assert.ok(!readyCimd.login.error);assert.ok(!readyCimd.error);
  await expect(page.getByText(unsupportedError,{exact:true})).toHaveCount(0);
  assert.ok((await info()).cimd.documentReads>0,'The AS must retrieve the real HTTPS client document');
  const cimdCall=(await agent('smartTools.call',{id:cimdId,name:'read_record',arguments:{key:'cimd-live-http'}})).fixtureOperation;
  assert.equal(cimdCall.status,'completed');assert.equal(cimdCall.result.structuredContent.key,'cimd-live-http');
  const cimdDisconnected=(await agent('smartTools.disconnect',{id:cimdId})).fixtureOperation;
  assert.equal(cimdDisconnected.status,'completed');
  assert.equal(cimdDisconnected.result.status,'disconnected');
  await page.waitForFunction(id=>window.amplifier.getState().smartTools.servers.find(row=>row.id===id)?.connectionState==='disconnected',cimdId);
  const cimdReconnected=(await agent('smartTools.reconnect',{id:cimdId})).fixtureOperation;
  assert.equal(cimdReconnected.status,'completed');
  await page.waitForFunction(id=>window.amplifier.getState().smartTools.servers.find(row=>row.id===id)?.connectionState==='ready',cimdId);
  assert.equal((await info()).cimd.exchanges,1,'Reconnect reuses CIMD authorization');
  assert.equal((await info()).cimd.registrations,0);
  assert.equal((await info()).cimd.registrationRequests,0);
  assert.equal((await info()).registrationRequests,0);
  assert.equal((await info()).cimd.calls,1);
  const cimdFinalDisconnect=(await agent('smartTools.disconnect',{id:cimdId})).fixtureOperation;
  assert.equal(cimdFinalDisconnect.status,'completed');
  assert.equal(cimdFinalDisconnect.result.status,'disconnected');
  await page.waitForFunction(id=>window.amplifier.getState().smartTools.servers.find(row=>row.id===id)?.connectionState==='disconnected',cimdId);
  assert.deepEqual(errors,[]);
  evidence={assertionsPassed:true,realMcpAndOAuth:true,realAccounts:false,accountProvenance:"server-attested authenticated MCP resource",twoPrincipals:true,identityMismatchBlocked:true,explicitUserAndAgentAccept:true,userAndAgentCalls:2,consentExchanges:1,agentSignInUserCancel:true,staleCallRejected:true,configureInert:true,reloadNoReplay:true,draftAndSelectionPreserved:true,mobileOverflow:false,uninstallDependencyGuard:true,uninstallExternalWorkPreserved:true,legacySeed:"synthetic saved client and tokens",legacyEditSavePreserved:true,legacyReconnectWithoutConsent:true,resourcesAndTemplatesEmptyCursor:true,httpTtlZero:true,httpToolErrorRecovery:true,httpTimeoutNoReplay:true,httpPeer:(await info()).wire,cimdUnsupportedNoDcr:true,cimdConsentDenialThenRecovery:true,cimdHttpsDocument:true,cimd:(await info()).cimd};
} catch(error){failure=error}
// Finalize once, after both browser and fixture cleanup have settled.
let cleanupPassed=false;
try {
  await finishFixture({label:'Connector fixture',close:[['browser',()=>browser?.close()]],stop:stopFixture});
  cleanupPassed=true;
} catch(error) {
  failure=failure?new AggregateError([failure,error],'Connector assertions and cleanup failed',{cause:failure}):error;
}
if(fixtureError)console.error(fixtureError);
const report={...evidence,cleanupPassed,passed:evidence.assertionsPassed&&cleanupPassed&&!failure};
if(failure)report.error=failure.stack||String(failure);
try {
  if(artifacts){await mkdir(artifacts,{recursive:true});await writeFile(artifacts+'/connector-lifecycle-browser.json',JSON.stringify(report,null,2)+'\n');}
} catch(error) {
  report.passed=false;
  throw failure?new AggregateError([failure,error],'Connector result write failed',{cause:failure}):error;
}
console.log(JSON.stringify(report));
if(!report.passed)throw failure||Error('Connector checks incomplete');
