// Feature fixtures exercise their preselected chat/panel. Fresh web clients now
// arrive at Home, so establish that surface explicitly without selecting a chat,
// clearing a draft, or dismissing the fixture's panel. Home arrival has its own
// acceptance coverage; these scenarios retain their original feature assertions.
// Their normal desktop fixture includes pinned navigation, as before Home arrival.
// A scenario can opt out explicitly when testing a different navigation state.
export async function showFixtureConversation(page,{navPinned=true}={}){
 await page.waitForFunction(()=>window.amplifier?.getState()?.client?.id);
 await page.evaluate(async navPinned=>{
  const selected=window.amplifier.getState().selectedSessionId;
  const result=await window.amplifier.dispatch('view.update',{patch:{workSurface:'chat',...(navPinned===undefined?{}:{navPinned})}});
  if(!result.accepted)throw Error('Could not open the fixture conversation surface');
  if(window.amplifier.getState().selectedSessionId!==selected)throw Error('Fixture selection changed');
 },navPinned);
}

// Open the Chat actions popover in Canvas -> Chat overview.
export async function openChatActionsMenu(page){
 const canvas=page.locator('#workspace-canvas');
 const wasOpen=await canvas.isVisible();
 if(!wasOpen){
  await page.getByRole('button',{name:'Open canvas',exact:true}).click();
  await page.waitForFunction(()=>!window.amplifier.getState().canvas?.visibilityPending&&!!window.amplifier.getState().canvas?.open);
 }
 await canvas.waitFor({state:'visible'});
 if(await canvas.getAttribute('data-mode')!=='overview'){
  await canvas.getByRole('button',{name:'Chat overview',exact:true}).or(canvas.getByRole('tab',{name:'Chat overview',exact:true})).click();
 }
 const trigger=canvas.getByRole('button',{name:'Chat actions',exact:true});
 await trigger.waitFor({state:'visible'});
 await trigger.click();
 const menu=page.getByRole('menu',{name:'Chat actions',exact:true});
 await menu.waitFor({state:'visible'});
 menu._openedCanvas=!wasOpen;
 return menu;
}

// Enter the selected chat's current public controls, not a removed Settings page.
export async function openChatAdvancedPage(page,title){
 await page.waitForFunction(()=>window.amplifier?.getState()?.client?.id);
 // The fixture's persisted panel can arrive after the document and toolbar.
 // Wait for that accepted state to mount before inspecting or dismissing it.
 if(await page.evaluate(()=>!!window.amplifier.getState().view?.panel))await page.locator('[data-part="dialog"]:visible').waitFor();
 const current=page.getByRole('dialog',{name:title,exact:true});
 if(await current.isVisible())return;
 // Sidebar hover cards and composer popovers are also dialogs, but do not own
 // the main panel's Close button. Only dismiss the actual mounted panel.
 const dialog=page.locator('[data-part="dialog"]:visible');
 if(await dialog.count())await dialog.getByRole('button',{name:/^Close (panel|settings)$/i}).click();
 // Settings can be opened from Home. Advanced controls belong to the selected
 // conversation; enter it without changing selection or sidebar preference.
 await showFixtureConversation(page,{navPinned:await page.evaluate(()=>window.amplifier.getState().view.navPinned)});
 const menu=await openChatActionsMenu(page);
 await menu.getByRole('menuitem',{name:'Advanced',exact:true}).click();
 await page.getByRole('navigation',{name:'Advanced chat options'}).getByRole('button',{name:new RegExp('^'+title.replace(/[.*+?^${}()|[\]\\]/g,'\\$&'))}).click();
 await current.waitFor({state:'visible'});
 if(menu._openedCanvas){
  await page.evaluate(()=>{const s=window.amplifier.getState();return window.amplifier.dispatch('canvas.visibility',{open:false,sessionId:s.selectedSessionId??null,canvasId:s.canvas?.id??null})});
 }
}

// Older messages use the conversation's ordinary scroll surface. One upward
// gesture at its boundary requests one bounded page, including a short page.
export async function scrollEarlierConversation(page){
 const pane=page.locator('.a-messages');
 await pane.evaluate(node=>{node.scrollTop=0;node.dispatchEvent(new Event('scroll'))});
 await pane.hover();await page.mouse.wheel(0,-180);
}
