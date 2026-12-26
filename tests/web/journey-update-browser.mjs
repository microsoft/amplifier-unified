// Journey: update. A person is working in a chat and has typed a message
// without sending it when Amplifier installs an update. They read in Settings
// that the update is finishing, return to the chat, see the page say that
// Amplifier is restarting, get the app back and send the message.
// Result a person would name: "Amplifier updated itself and I lost nothing."
// This fixture has no update to offer and no control that installs one, so
// the update is the world's: that it is installed, the host's restart and its
// end go through the fixture's control address. The restarted host cannot
// confirm an update that the fixture only announced, so the fixture ends it
// too, as it does for update-reconnect.
import {runJourney} from './journey.mjs';

await runJourney({name:'update',fixture:'chat_library_server.py'},async({page,base,step,expect,world})=>{
 const box=page.getByRole('textbox',{name:'Message Amplifier',exact:true});
 const banner=page.getByRole('banner');
 const title=name=>banner.getByRole('heading',{name,exact:true});
 const mine=page.getByRole('article',{name:'Your message',exact:true});
 const answers=page.getByRole('article',{name:'Amplifier message',exact:true});
 const settings=page.getByRole('dialog',{name:'Settings',exact:true});
 const updates=settings.getByRole('region',{name:'Settings content',exact:true});
 const follows=updates.getByText('This page updates automatically as the restart completes.',{exact:true});
 const notice=page.getByText('Updating Amplifier—reconnecting…',{exact:true});
 const unsent='Remind me to call the caterer';
 const openUpdates=async()=>{
  await banner.getByRole('button',{name:'Settings',exact:true}).click();
  await settings.getByRole('button',{name:'Updates & repair',exact:true}).click();
 };

 await step('Open Amplifier and continue a chat',async()=>{
  await page.goto(base);
  await page.locator('.a-adaptive-home').getByRole('button',{name:'Beta 002',exact:true}).click();
  await expect(title('Beta 002')).toBeVisible();
  await expect(answers).toHaveCount(1);
 });
 await step('Ask something and read the answer',async()=>{
  await box.click();
  await page.keyboard.type('What is left on the list?');
  await page.keyboard.press('Enter');
  await expect(answers).toHaveCount(2);
  await expect(box).toHaveText('');
 });
 await step('Type the next message and leave it unsent',async()=>{
  await box.click();
  await page.keyboard.type(unsent);
  await expect(box).toHaveText(unsent);
 });
 await step('Amplifier has installed an update and will restart to finish it',()=>world('POST','/api/fixture/update-status',{restarting:true}));
 // The status line is the host's own. Once it shows, the host has what the
 // person did before, so the restart below does not overtake a click.
 await step('Look in Settings: the update is finishing and the page will follow the restart',async()=>{
  await openUpdates();
  await expect(updates.getByRole('heading',{name:'Waiting for restart confirmation',exact:true})).toBeVisible();
  await expect(updates.getByRole('heading',{name:'Included in this update · 99.0.0',exact:true})).toBeVisible();
  await expect(updates.getByRole('button',{name:'Finishing update…',exact:true})).toBeDisabled();
  await expect(follows).toBeVisible();
 });
 await step('Return to the chat: the unsent message is still in the box',async()=>{
  await updates.getByRole('button',{name:'Return to chat',exact:true}).click();
  await expect(settings).toBeHidden();
  await expect(box).toHaveText(unsent);
 });
 await step('Amplifier restarts',()=>world('POST','/api/fixture/restart'));
 await step('The page says that Amplifier is updating and will reconnect',async()=>{
  await expect(notice).toBeVisible();
  await expect(page.getByText('The app is restarting to finish the update. This tab will reconnect automatically.',{exact:true})).toBeVisible();
 });
 await step('Amplifier is back: the same chat with its messages, and the unsent message in the box',async()=>{
  await expect(notice).toBeHidden();
  await expect(title('Beta 002')).toBeVisible();
  await expect(mine.last()).toContainText('What is left on the list?');
  await expect(answers).toHaveCount(2);
  await expect(box).toHaveText(unsent);
 });
 await step('Amplifier reports that the update is finished',()=>world('POST','/api/fixture/update-status',{restarting:false}));
 await step('Look in Settings again: no update is in progress',async()=>{
  await openUpdates();
  await expect(updates.getByRole('button',{name:/^Check (?:for updates|current components)$/})).toBeEnabled();
  await expect(follows).toBeHidden();
  await settings.getByRole('button',{name:'Close panel',exact:true}).click();
  await expect(settings).toBeHidden();
 });
 await step('Send the unsent message: it is answered',async()=>{
  await page.getByRole('button',{name:'Send message',exact:true}).click();
  await expect(mine).toHaveCount(3);
  await expect(mine.last()).toContainText(unsent);
  await expect(answers).toHaveCount(3);
  await expect(box).toHaveText('');
 });
});
