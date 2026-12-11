// Journey: drafts. A person has two chats, leaves an unsent message in each,
// goes back and forth, reloads the page, finds each draft in its own chat,
// types on and sends it.
// Result a person would name: "my drafts are still there, each where I left
// it, and I can go on writing."
import {runJourney} from './journey.mjs';

await runJourney({name:'drafts',fixture:'empty_host_ui_server.py'},async({page,base,step,expect})=>{
 const box=page.getByRole('textbox',{name:'Message Amplifier',exact:true});
 const title=name=>page.getByRole('banner').getByRole('heading',{name,exact:true});
 const answers=page.getByRole('article',{name:'Amplifier message',exact:true});
 const sidebar=page.getByRole('complementary',{name:'Workspaces and chats',exact:true});
 const chat=name=>sidebar.getByRole('button',{name,exact:true});

 await step('Open Amplifier and start a chat',async()=>{
  await page.goto(base);
  await page.getByRole('region',{name:'Shared conversation'}).getByRole('button',{name:'New chat',exact:true}).click();
  await expect(title('New chat')).toBeVisible();
 });
 await step('Send a first message and read the answer',async()=>{
  await box.click();
  await page.keyboard.type('Plan the offsite');
  await page.keyboard.press('Enter');
  await expect(answers).toHaveCount(1);
  await expect(title('Plan the offsite')).toBeVisible();
  await expect(box).toHaveText('');
 });
 await step('Leave an unsent message in the first chat',async()=>{
  await box.click();
  await page.keyboard.type('Ask Dana about the budget');
  await expect(box).toHaveText('Ask Dana about the budget');
 });
 await step('Start a second chat from the sidebar',async()=>{
  await page.getByRole('button',{name:'Open navigation',exact:true}).click();
  await sidebar.getByRole('button',{name:'New chat',exact:true}).click();
  await expect(title('New chat')).toBeVisible();
  await expect(box).toHaveText('');
 });
 await step('Send a message there and leave another unsent one',async()=>{
  await box.click();
  await page.keyboard.type('Book the venue');
  await page.getByRole('button',{name:'Send message',exact:true}).click();
  await expect(answers).toHaveCount(1);
  await expect(title('Book the venue')).toBeVisible();
  await box.click();
  await page.keyboard.type('Check the room size');
  await expect(box).toHaveText('Check the room size');
 });
 await step('Go back to the first chat: its draft is there',async()=>{
  await chat('Plan the offsite').click();
  await expect(title('Plan the offsite')).toBeVisible();
  await expect(box).toHaveText('Ask Dana about the budget');
 });
 await step('Go to the second chat: its draft is there',async()=>{
  await chat('Book the venue').click();
  await expect(title('Book the venue')).toBeVisible();
  await expect(box).toHaveText('Check the room size');
 });
 await step('Reload the page: the open chat still has its draft',async()=>{
  await page.reload();
  await expect(title('Book the venue')).toBeVisible();
  await expect(box).toHaveText('Check the room size');
 });
 await step('After the reload the other chat still has its draft too',async()=>{
  await chat('Plan the offsite').click();
  await expect(title('Plan the offsite')).toBeVisible();
  await expect(box).toHaveText('Ask Dana about the budget');
 });
 // Choosing a chat puts the caret in its message box, so a person types on.
 // A client without amplifier-client-web#205 puts the caret in front of the
 // draft, so this step fails there.
 await step('Keep typing: the text continues where the draft ended',async()=>{
  await expect(box).toBeFocused();
  await page.keyboard.type(' for catering');
  await expect(box).toHaveText('Ask Dana about the budget for catering');
 });
 await step('Send the draft: it leaves the box and is answered',async()=>{
  await page.getByRole('button',{name:'Send message',exact:true}).click();
  await expect(page.getByRole('article',{name:'Your message',exact:true}).last()).toContainText('Ask Dana about the budget for catering');
  await expect(answers).toHaveCount(2);
  await expect(box).toHaveText('');
 });
});
