import {fixturePython} from './fixture-python.mjs';
import {spawn} from 'node:child_process';
import {fileURLToPath} from 'node:url';
import {chromium,expect} from '@playwright/test';
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {writeFile} from 'node:fs/promises';
import {openSettingsPage} from '../../.build/web-client/tests/browser-settings.mjs';
const out=process.env.AMPLIFIER_TEST_ARTIFACTS;if(!out)throw Error('Owned artifact directory required');
const root=fileURLToPath(new URL('../../',import.meta.url));
const fixture=spawn(fixturePython(root+'.venv/bin/python'),['-u',root+'tests/fixtures/image_setup_ui_server.py'],{stdio:['ignore','pipe','inherit']});
let browser,page;
try{
 const url=await new Promise((resolve,reject)=>{let output='';const timer=setTimeout(()=>reject(Error('Fixture startup timed out')),20000);fixture.once('exit',code=>{clearTimeout(timer);reject(Error('Fixture exit '+code))});fixture.stdout.on('data',chunk=>{output+=chunk;const match=output.match(/http:\/\/127\.0\.0\.1:\d+/);if(match){clearTimeout(timer);resolve(match[0])}})});
 browser=await chromium.launch({headless:true,args:process.env.DTU_CHROMIUM_SINGLE_PROCESS?['--no-zygote','--single-process','--disable-gpu']:[]});
 page=await browser.newPage({viewport:{width:1280,height:900},extraHTTPHeaders:{Authorization:'Bearer fixture-browser-control-token'}});
 const errors=[];page.on('pageerror',error=>errors.push(error.message));
 const commands=[],modelSaves=[];page.on('request',request=>{if(request.url().endsWith('/api/actions')&&request.method()==='POST'){let body=request.postDataJSON();if(body?.action==='shell.command')body=body.args.command||body.args;commands.push(body?.action);if(body?.action==='providers.finishSetup')modelSaves.push(body.args)}});
 const effects=()=>page.request.get(url+'/fixture/image-effects').then(response=>response.json());
 const state=()=>page.evaluate(()=>window.amplifier.getState());
 const configs=state=>state.setup.providers.map(({id,config})=>({id,config}));
 const noImageSettings=async()=>{
  for(const label of ['Use for images','Image provider','Image model'])await expect(page.getByLabel(label,{exact:true})).toHaveCount(0);
  for(const name of ['Manage image generation','Image preferences','Retry image settings','Refresh image connections'])await expect(page.getByRole('button',{name,exact:true,includeHidden:true})).toHaveCount(0);
  await expect(page.locator('[data-settings-destination="image-generation"], [aria-label="Image generation settings"], .a-settings-experience[data-settings-page="image-generation"]')).toHaveCount(0);
 };
 await page.goto(url);await openSettingsPage(page,'ai-connections');
 assert.equal((await state()).view.workSurface,'home');
 await expect(page.getByRole('button',{name:'Connect another service',exact:true})).toBeVisible();
 const before=configs(await state());
 await noImageSettings();
 await openSettingsPage(page,'advanced');
 const aiConfigGroup=page.locator('.a-advanced-group').filter({hasText:'AI configuration'});
 if(await page.locator('[data-settings-destination="routing"]').isHidden()){
  await aiConfigGroup.locator(':scope > summary').click();
 }
 await expect(page.locator('[data-settings-destination="routing"]')).toBeVisible();
 await expect(page.locator('[data-settings-destination="providers"]')).toBeVisible();
 await noImageSettings();
 // Restore an old saved destination rather than using a menu that no longer exists.
 await page.evaluate(()=>window.amplifier.dispatch('view.update',{patch:{panel:'settings',settingsSection:'setup',settingsExpanded:['image-generation'],aiConnectionEditor:{step:'images',imageEdited:true,imageModel:'legacy-unsaved-image'}}}));
 await expect(page.locator('.a-settings-experience[data-settings-page="ai-connections"]')).toBeVisible();
 await expect(page.getByRole('button',{name:'Connect another service',exact:true})).toBeVisible();
 await expect(page.getByText('You have unsaved settings changes.',{exact:false})).toHaveCount(0);
 await noImageSettings();
 assert.deepEqual(configs(await state()),before,'Retired navigation must not change connection configuration');
 await page.reload();
 await expect(page.locator('.a-settings-experience[data-settings-page="ai-connections"]')).toBeVisible();
 await expect(page.getByRole('button',{name:'Connect another service',exact:true})).toBeVisible();
 await noImageSettings();
 assert.deepEqual(configs(await state()),before);
 const inspection=await effects();assert.deepEqual(inspection.sends,[]);assert.ok(inspection.probes.every(action=>action==='providers.models'));assert.ok(inspection.controls.every(operation=>operation==='configuration.inspect'));
 // Existing connection controls still work; only image-specific selection is gone.
 await page.locator('.a-settings-page-content:not([hidden]) [data-part="ai-connections"] .a-everyday-list button').first().click();
 await expect(page.getByRole('button',{name:'Choose model',exact:true})).toBeVisible();
 await page.getByText('Account and connection checks',{exact:true}).click();
 for(const name of ['Change credentials','Check connection','Refresh credentials','Send test message','Remove connection','Full connection settings'])await expect(page.getByRole('button',{name,exact:true})).toBeVisible();
 await noImageSettings();
 await page.getByRole('button',{name:'Check connection',exact:true}).click();
 await expect(page.getByText('Model catalog check passed.',{exact:true})).toBeVisible();
 assert.deepEqual(configs(await state()),before,'A catalog check must not change model choices');
 const routing=(await state()).setup.active;
 await page.getByRole('button',{name:'Choose model',exact:true}).click();
 // This synthetic fixture has model rows but declares no verified discovery.
 // Model is its manual text input; the separate catalog selector owns options.
 const manual=page.getByRole('textbox',{name:'Model',exact:true});
 await expect(manual).toBeEditable();await expect(manual).toHaveValue('fixture-model');
 await expect(page.getByText('Manual ID — not verified by discovery. The connection checks it when you send.',{exact:true})).toBeVisible();
 const models=page.getByRole('combobox',{name:'Choose model from catalog',exact:true});
 await expect(models).toBeEnabled();
 assert.deepEqual(await models.locator('option').evaluateAll(rows=>rows.map(row=>row.value)),['','fixture-model','fixture-alternative']);
 await models.selectOption('fixture-alternative');
 await expect(page.getByText('Model saved. Existing model rules are unchanged.',{exact:true})).toBeVisible();
 const after=await state();
 assert.equal(after.setup.providers.find(row=>row.id==='one').config.default_model,'fixture-alternative');
 assert.deepEqual(after.setup.active,routing);
 assert.deepEqual(configs(after).filter(row=>row.id!=='one'),before.filter(row=>row.id!=='one'));
 await expect(page.getByRole('button',{name:'Return to chat',exact:true})).toBeVisible();
 await noImageSettings();
 await page.screenshot({path:out+'/central.png'});
 await page.setViewportSize({width:390,height:844});
 await openSettingsPage(page,'advanced');await noImageSettings();
 await page.evaluate(()=>window.amplifier.dispatch('view.update',{patch:{panel:'settings',settingsSection:'setup',settingsExpanded:['image-generation'],aiConnectionEditor:{step:'list'}}}));
 await expect(page.locator('.a-settings-experience[data-settings-page="ai-connections"]')).toBeVisible();
 await expect(page.getByRole('button',{name:'Connect another service',exact:true})).toBeVisible();
 await noImageSettings();
 assert.ok(await page.locator('.a-settings-content').evaluate(el=>el.scrollWidth<=el.clientWidth+1));
 await page.screenshot({path:out+'/settings.png'});
 const imageRequests=commands.filter(action=>['providers.configureImages','providers.imageModels'].includes(action));
 assert.deepEqual(imageRequests,[]);
 assert.ok(commands.includes('providers.models'));
 assert.ok(commands.includes('providers.test'));
 assert.equal(modelSaves.length,1,'The exact catalog choice saves once');
 assert.equal(modelSaves[0].id,'one');assert.equal(modelSaves[0].model,'fixture-alternative');
 assert.equal(modelSaves[0].initializeRouting,false);
 assert.deepEqual(errors,[]);
 // providers.test is the ordinary catalog check above, not providers.testMessage.
 const finalEffects=await effects();assert.deepEqual(finalEffects.sends,[]);assert.ok(finalEffects.probes.every(action=>['providers.models','providers.test'].includes(action)));assert.ok(finalEffects.probes.includes('providers.models'));assert.ok(finalEffects.probes.includes('providers.test'));assert.ok(finalEffects.controls.every(operation=>['configuration.inspect','configuration.apply'].includes(operation)));assert.ok(!commands.some(action=>/send|generate|testMessage/i.test(action)));
 const result={imageSettingsAbsent:true,legacyNavigationFallback:true,connectionControls:true,ordinaryModelSaved:true,modelSaves,routingPreserved:true,narrow:true,imageRequests:imageRequests.length,errors,inspection,finalEffects,commands,noModelOrImageSubmission:true,limits:['Synthetic model rows without verified-discovery metadata; current catalog selector and manual-ID warning are exercised. Real settings persistence and browser commands, not external provider or image generation acceptance.']};
 await writeFile(out+'/observations.json',JSON.stringify(result,null,2)+'\n');console.log(JSON.stringify(result));
}catch(error){if(page)await page.screenshot({path:out+'/failure.png'});throw error}
finally{try{await browser?.close()}finally{if(fixture.exitCode===null){const exited=once(fixture,'exit');fixture.kill('SIGTERM');const timer=setTimeout(()=>fixture.kill('SIGKILL'),5000);try{const [code,signal]=await exited;assert.equal(code,0);assert.equal(signal,null)}finally{clearTimeout(timer)}}}}
