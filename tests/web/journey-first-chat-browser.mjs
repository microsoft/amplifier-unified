// Journey: first chat. A person opens an empty Amplifier for the first time,
// chooses "Start a chat" on the first screen, picks one of the ideas, sends
// it, reads the answer, sends a follow-up and reloads the page. The
// conversation is still on screen, it is in the list of chats and on Home,
// and it opens again from the list.
// Result a person would name: "I asked, got an answer, and it is still there
// after a reload."
import {runJourney} from './journey.mjs';

await runJourney({name:'first-chat',fixture:'empty_host_ui_server.py',args:['--chat-controls','--first-use']},async({page,base,step,expect})=>{
 const banner=page.getByRole('banner');
 const title=name=>banner.getByRole('heading',{name,exact:true});
 const box=page.getByRole('textbox',{name:'Message Amplifier',exact:true});
 const mine=page.getByRole('article',{name:'Your message',exact:true});
 const answers=page.getByRole('article',{name:'Amplifier message',exact:true});
 const sidebar=page.getByRole('complementary',{name:'Workspaces and chats',exact:true});
 const chat=name=>sidebar.getByRole('button',{name,exact:true});
 const idea='Help me draft an email. Ask me who it is for, what I want to say, and the tone I would like.';
 const followUp='It is for Maya. Keep it short and friendly.';
 // A chat is named after the start of its first message.
 const name='Help me draft an email. Ask me who it is for, what I want to…';
 // The whole conversation: its name, both messages in order, and an answer to each.
 const conversation=async()=>{
  await expect(title(name)).toBeVisible();
  await expect(mine).toHaveCount(2);
  await expect(mine.first()).toContainText(idea);
  await expect(mine.last()).toContainText(followUp);
  await expect(answers).toHaveCount(2);
  await expect(answers.last()).toContainText('Synthetic first response');
 };

 await step('Open Amplifier for the first time and choose to start a chat',async()=>{
  await page.goto(base);
  await page.getByRole('region',{name:'Get started',exact:true}).getByRole('button',{name:'Start a chat',exact:true}).click();
  await expect(title('New chat')).toBeVisible();
  await expect(page.getByRole('heading',{name:'What shall we work on?',exact:true})).toBeVisible();
 });
 await step('Pick an idea: it is in the message box, ready to send',async()=>{
  await page.getByRole('button',{name:'Draft an email Turn your intent into a clear message.',exact:true}).click();
  await expect(box).toHaveText(idea);
  await expect(box).toBeFocused();
 });
 await step('Send it with Enter and read the answer',async()=>{
  await page.keyboard.press('Enter');
  await expect(mine).toHaveCount(1);
  await expect(mine).toContainText(idea);
  await expect(answers).toHaveCount(1);
  await expect(answers).toContainText('Synthetic first response');
  await expect(title(name)).toBeVisible();
  await expect(box).toHaveText('');
 });
 await step('Send a follow-up and read the second answer',async()=>{
  await box.click();
  await page.keyboard.type(followUp);
  await page.getByRole('button',{name:'Send message',exact:true}).click();
  await expect(mine).toHaveCount(2);
  await expect(mine.last()).toContainText(followUp);
  await expect(answers).toHaveCount(2);
  await expect(box).toHaveText('');
 });
 await step('Reload the page: the conversation is still on screen',async()=>{
  await page.reload();
  await conversation();
 });
 await step('Open the list of chats: the conversation is in it',async()=>{
  await banner.getByRole('button',{name:'Open navigation',exact:true}).click();
  await expect(chat(name)).toBeVisible();
 });
 await step('Go Home and open the conversation again from the list',async()=>{
  await banner.getByRole('button',{name:'Home',exact:true}).click();
  await expect(page.getByRole('heading',{name:'Your work, at a glance.',exact:true})).toBeVisible();
  await expect(page.getByRole('button',{name:name+' Continue chat',exact:true})).toBeVisible();
  await chat(name).click();
  await conversation();
 });
 // The last two steps come last because client 18466d34d fails them.
 // After the first message of a new chat the message box has lost the focus;
 // after the next message in the same chat it keeps it.
 await step('Start a second chat, send its first message with Enter, and type the next one at once',async()=>{
  await sidebar.getByRole('button',{name:'New chat',exact:true}).click();
  await expect(title('New chat')).toBeVisible();
  await box.click();
  await page.keyboard.type('Remind me to call Maya');
  await page.keyboard.press('Enter');
  await expect(answers).toHaveCount(1);
  await expect(title('Remind me to call Maya')).toBeVisible();
  await expect(box).toBeFocused();
  await page.keyboard.type('Tomorrow at ten');
  await expect(box).toHaveText('Tomorrow at ten');
 });
 // A chosen idea leaves the caret in front of its text, as the drafts journey finds for a chosen chat's draft.
 await step('Start a third chat from an idea and type on: the words follow the idea',async()=>{
  await sidebar.getByRole('button',{name:'New chat',exact:true}).click();
  await expect(title('New chat')).toBeVisible();
  await page.getByRole('button',{name:'Draft an email Turn your intent into a clear message.',exact:true}).click();
  await expect(box).toHaveText(idea);
  await page.keyboard.type(' It is for Maya.');
  await expect(box).toHaveText(idea+' It is for Maya.');
 });
});
