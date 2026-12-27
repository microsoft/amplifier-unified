// Host-side wrapper around the pinned web client's Settings navigation helpers.
// Use this wrapper when a test needs cross-section parent navigation (e.g. automation
// or install-app under connected-apps/advanced) or filtered visible Settings sections.
import {settingsParent,settingsSections} from '../../.build/web-client/src/settings-navigation.js';
import {
 openPhoneNotificationSettings,
 openSettingsDialog,
 openSettingsPage as clientOpenSettingsPage,
 openSettingsSection,
 settingsButton,
} from '../../.build/web-client/tests/browser-settings.mjs';

export {openPhoneNotificationSettings,openSettingsDialog,openSettingsSection,settingsButton};

const defaultActivate=async(_label,control)=>{await control.click()};

export function visibleSettingsSections(state={},{nativeAvailable=false,nativeWindow=false,showCompanionTab}={}){
 const showRemoteSignIn=state?.client?.passwordSignIn===true;
 const companionOffered=typeof showCompanionTab==='boolean'?showCompanionTab:nativeAvailable;
 return settingsSections.map(section=>({
  ...section,
  pages:section.pages.filter(([id])=>(!nativeWindow||id!=='install-app')&&(id!=='companion'||companionOffered)&&(id!=='remote-sign-in'||showRemoteSignIn)),
 }));
}

export async function openSettingsPage(page,target,options={}){
 const destination=target==='overview'?'ai-connections':target;
 const section=settingsSections.find(item=>item.pages.some(([id])=>id===destination));
 const parent=settingsParent(destination);
 const parentSection=parent?settingsSections.find(item=>item.pages.some(([id])=>id===parent)):null;
 if(!parent||!parentSection||!section||parentSection.id===section.id){
  return clientOpenSettingsPage(page,destination,options);
 }
 // Pages like automation and install-app live in general's catalog entry but
 // open from Advanced under connected-apps. Enter their parent page first.
 const activate=options.activate||defaultActivate;
 await clientOpenSettingsPage(page,parent,options);
 if(await page.locator('.a-settings-experience').getAttribute('data-settings-page')!==destination){
  const link=page.locator(`.a-settings-page-content:not([hidden]) [data-settings-destination="${destination}"]`);
  const group=link.locator('xpath=ancestor::details');
  if(await group.count()&&!await link.isVisible())await activate('Expand '+destination+' Settings group',group.locator('summary'));
  if(await link.isVisible())await activate('Open '+destination+' Settings page',link);
  else throw new Error('Settings destination has no visible control: '+destination);
 }
 await page.locator(`.a-settings-experience[data-settings-page="${destination}"]`).waitFor();
}
