import assert from 'node:assert/strict';
import test from 'node:test';
import {openSettingsPage,visibleSettingsSections} from './browser-settings.mjs';

test('visibleSettingsSections filters native-only and password-sign-in-only pages accurately',()=>{
 const web=visibleSettingsSections({client:{passwordSignIn:false}});
 const webIds=web.flatMap(section=>section.pages.map(([id])=>id));
 assert.equal(webIds.includes('companion'),false);
 assert.equal(webIds.includes('remote-sign-in'),false);
 assert.equal(webIds.includes('install-app'),true);
 assert.equal(webIds.includes('automation'),true);

 const passwordWeb=visibleSettingsSections({client:{passwordSignIn:true}});
 const passwordIds=passwordWeb.flatMap(section=>section.pages.map(([id])=>id));
 assert.equal(passwordIds.includes('remote-sign-in'),true);
 assert.equal(passwordIds.includes('companion'),false);

 const native=visibleSettingsSections({client:{passwordSignIn:false}},{nativeAvailable:true,nativeWindow:true});
 const nativeIds=native.flatMap(section=>section.pages.map(([id])=>id));
 assert.equal(nativeIds.includes('companion'),true);
 assert.equal(nativeIds.includes('install-app'),false);

 const nativeNoCompanion=visibleSettingsSections({client:{passwordSignIn:false}},{nativeAvailable:true,nativeWindow:true,showCompanionTab:false});
 const nativeNoCompanionIds=nativeNoCompanion.flatMap(section=>section.pages.map(([id])=>id));
 assert.equal(nativeNoCompanionIds.includes('companion'),false);
 assert.equal(nativeNoCompanionIds.includes('install-app'),false);
});

test('openSettingsPage navigates through cross-section parent Advanced for automation',async()=>{
 const actions=[];
 let currentSection='ai',currentPage='ai-connections',detailsOpen=false;
 const control=(name,{visible=()=>true}={})=>({
  isVisible:async()=>visible(),
  count:async()=>1,
  first(){return this},
  locator:sub=>sub==='xpath=ancestor::details'?{
   count:async()=>1,
   locator:inner=>{
    assert.equal(inner,'summary');
    return {click:async()=>{detailsOpen=true;actions.push('expand-details')}};
   },
  }:control(sub),
  click:async()=>{
   actions.push(name);
   if(name==='section:connected-apps'){currentSection='connected-apps';currentPage='smart-tools'}
   else if(name==='subnav:advanced'){currentPage='advanced'}
   else if(name==='link:automation'){currentPage='automation'}
  },
  waitFor:async()=>{actions.push('wait:'+name)},
  getAttribute:async attr=>attr==='data-compact'?'false':attr==='data-settings-section'?currentSection:attr==='data-settings-page'?currentPage:null,
 });
 const page={
  waitForFunction:async()=>{},
  evaluate:async()=>false,
  locator:selector=>{
   if(selector==='.a-settings-experience')return {
    isVisible:async()=>true,
    getAttribute:async attr=>attr==='data-compact'?'false':attr==='data-settings-section'?currentSection:attr==='data-settings-page'?currentPage:null,
    locator:sub=>{
     const match=/data-settings-section="([^"]+)"/.exec(sub);
     if(match)return control('section:'+match[1]);
     return control(sub);
    },
   };
   const subnav=/\.a-settings-subnav \[data-settings-destination="([^"]+)"\]/.exec(selector);
   if(subnav)return control('subnav:'+subnav[1],{visible:()=>subnav[1]==='advanced'});
   const link=/\.a-settings-page-content:not\(\[hidden\]\) \[data-settings-destination="([^"]+)"\]/.exec(selector);
   if(link)return control('link:'+link[1],{visible:()=>detailsOpen});
   const pageMatch=/data-settings-page="([^"]+)"/.exec(selector);
   if(pageMatch)return {waitFor:async()=>{assert.equal(currentPage,pageMatch[1]);actions.push('page:'+pageMatch[1])}};
   return control(selector);
  },
  getByRole:()=>({first:()=>control('role',{visible:()=>false}),isVisible:async()=>false}),
 };
 await openSettingsPage(page,'automation');
 assert.deepEqual(actions,[
  'section:connected-apps',
  'wait:.a-settings-page-content:not([hidden])',
  'subnav:advanced',
  'page:advanced',
  'expand-details',
  'link:automation',
  'page:automation',
 ]);
});
