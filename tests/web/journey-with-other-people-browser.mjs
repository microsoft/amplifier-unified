// Journey: with other people. A person does not work alone: they start a chat
// in their workspace and bring two agents into it, so that everyone can reply.
// They ask a question and see who wrote each answer, look up who takes part,
// watch one agent put a question to the other and get its answer, give one
// agent another model while their own next message waits unsent, ask a single
// agent in another group chat, come back and send their message, answer the
// agents when each asks for a permission, and reload.
// Result a person would name: "I brought others into my chat, could see who
// said what, and added my part without losing my place."
// The others in this fixture are agents, each a separate program; it has no
// other person and no other device. Its two shared agents follow the exact
// text of a message: "busy exchange" makes Alpha put a question to Beta while
// Beta's own work is held until the fixture lets it finish, "permission" makes
// each of them ask for one, and any other text gets a public answer from each.
import {runJourney} from './journey.mjs';

await runJourney({name:'with-other-people',fixture:'external_multiparty_ui_server.py'},async({page,base,step,expect,world})=>{
 const box=page.getByRole('textbox',{name:'Message Amplifier',exact:true});
 const banner=page.getByRole('banner');
 const title=name=>banner.getByRole('heading',{name,exact:true});
 const sidebar=page.getByRole('complementary',{name:'Workspaces and chats',exact:true});
 const chat=name=>sidebar.getByRole('button',{name,exact:true});
 const log=page.getByRole('log',{name:'Conversation messages',exact:true});
 const mine=log.getByRole('article',{name:'Your message',exact:true});
 const from=who=>log.getByRole('article',{name:`${who} message`,exact:true});
 const working=who=>log.getByRole('article',{name:`${who} activity`,exact:true});
 // One message with this text, under the name of the one who wrote it.
 const says=async(who,text)=>{
  const message=from(who).filter({hasText:text});
  await expect(message).toHaveCount(1);
  await expect(message.getByText(who,{exact:true})).toBeVisible();
 };
 const cancel=page.getByRole('button',{name:'Cancel response',exact:true});
 const send=async text=>{await box.click();await page.keyboard.type(text);await page.keyboard.press('Enter')};
 const agentSettings=page.getByRole('button',{name:'Agent settings',exact:true});
 const settings=page.getByRole('dialog',{name:'Agent settings',exact:true});
 const setting=name=>settings.getByRole('combobox',{name,exact:true});
 const requests=log.getByRole('heading',{name:'Needs your attention',exact:true});

 await step('Open Amplifier and start a new chat in my workspace',async()=>{
  await page.goto(base);
  await page.getByRole('region',{name:'Shared conversation',exact:true}).getByRole('button',{name:'New chat',exact:true}).click();
  await expect(title('New chat')).toBeVisible();
  const place=page.getByRole('button',{name:'Choose workspace',exact:true});
  await place.click();
  // The fixture's workspace is a temporary folder; only its name is fixed.
  await page.getByRole('dialog',{name:'Choose a workspace',exact:true}).getByRole('button',{name:/^workspace · /}).click();
  await expect(place).toHaveText('workspace');
 });
 await step('Bring two agents into the chat: Alpha, and Beta with "Add agent"',async()=>{
  await page.getByRole('combobox',{name:'Agent for new chat',exact:true}).selectOption({label:'Alpha'});
  await page.getByRole('button',{name:'Add agent',exact:true}).click();
  await page.getByRole('combobox',{name:'Additional agent 1',exact:true}).selectOption({label:'Beta'});
  await expect(page.getByText('Start a shared chat. Everyone can reply; address an agent by name when useful.',{exact:true})).toBeVisible();
 });
 await step('Ask the first question: it is mine, and Alpha and Beta each answer under their own name',async()=>{
  await send('Which hall fits forty people?');
  await expect(title('Which hall fits forty people?')).toBeVisible();
  await expect(mine).toHaveCount(1);
  await expect(mine).toContainText('Which hall fits forty people?');
  await says('Alpha','alpha public answer: Which hall fits forty people?');
  await says('Beta','beta public answer: Which hall fits forty people?');
  await expect(cancel).toBeHidden();
  await expect(box).toHaveText('');
 });
 await step('Look up who takes part: the chat\'s info lists Alpha and Beta',async()=>{
  await banner.getByRole('button',{name:'Open canvas',exact:true}).click();
  await page.locator('#workspace-canvas').getByRole('button',{name:'Chat actions',exact:true}).click();
  await page.getByRole('menu',{name:'Chat actions',exact:true}).getByRole('menuitem',{name:'Chat info',exact:true}).click();
  const info=page.getByRole('dialog',{name:'Chat info',exact:true});
  await expect(info.getByText('Alpha, Beta',{exact:true})).toBeVisible();
  await info.getByRole('button',{name:'Close panel',exact:true}).click();
  await expect(info).toBeHidden();
  await banner.getByRole('button',{name:'Hide canvas',exact:true}).click();
 });
 await step('Send the next message: Alpha puts a question to Beta, and Beta is shown still working',async()=>{
  await send('busy exchange');
  await expect(mine).toHaveCount(2);
  await says('Alpha','Question for Beta: check 42');
  await expect(working('Beta')).toContainText('Beta working');
  await expect(cancel).toBeEnabled();
 });
 await step('Beta finishes its work and answers Alpha\'s question',async()=>{
  await world('POST','/fixture/release-beta');
  await says('Beta','Beta finished first work');
  await says('Beta','Beta answer: 42');
  await expect(working('Beta')).toHaveCount(0);
  await expect(cancel).toBeHidden();
 });
 await step('Begin the next message, then give Beta another model in the agent settings: the unsent message stays',async()=>{
  await box.click();
  await page.keyboard.type('Then book the lakeside hall');
  await agentSettings.click();
  await setting('Agent').selectOption({label:'Beta'});
  await expect(setting('Model')).toHaveValue('draft');
  await setting('Model').selectOption({label:'review'});
  await expect(setting('Model')).toHaveValue('review');
  await expect(setting('Model')).toBeEnabled();
  await setting('Model').focus();
  await page.keyboard.press('Escape');
  await expect(settings).toBeHidden();
  await expect(box).toHaveText('Then book the lakeside hall');
 });
 await step('Go to the saved group chat and ask one of its agents: only that agent answers',async()=>{
  await banner.getByRole('button',{name:'Open navigation',exact:true}).click();
  await chat('Saved directed group').click();
  await expect(title('Saved directed group')).toBeVisible();
  await expect(log.getByText('Send a message to Legacy-Alpha, Legacy-Beta.',{exact:true})).toBeVisible();
  await expect(box).toHaveText('');
  await page.getByRole('combobox',{name:'Message recipient',exact:true}).selectOption({label:'Legacy-Beta'});
  await send('Is the lakeside hall free in June?');
  await expect(mine).toHaveCount(1);
  await expect(mine).toContainText('To Legacy-Beta');
  await says('Legacy-Beta','Reply: Is the lakeside hall free in June?');
  await expect(from('Legacy-Alpha')).toHaveCount(0);
 });
 await step('Go back to the shared chat: it is as I left it, with my unsent message',async()=>{
  await chat('Which hall fits forty people?').click();
  await expect(title('Which hall fits forty people?')).toBeVisible();
  await expect(box).toHaveText('Then book the lakeside hall');
  await expect(mine).toHaveCount(2);
  await expect(from('Alpha')).toHaveCount(2);
  await expect(from('Beta')).toHaveCount(3);
 });
 await step('Finish the message and send it: it is mine, and both agents answer it',async()=>{
  await box.click();
  await page.keyboard.press('End');
  await page.keyboard.type(' for Friday');
  await expect(box).toHaveText('Then book the lakeside hall for Friday');
  await page.getByRole('button',{name:'Send message',exact:true}).click();
  await expect(mine).toHaveCount(3);
  await expect(mine.last()).toContainText('Then book the lakeside hall for Friday');
  await says('Alpha','alpha public answer: Then book the lakeside hall for Friday');
  await says('Beta','beta public answer: Then book the lakeside hall for Friday');
  await expect(cancel).toBeHidden();
  await expect(box).toHaveText('');
 });
 await step('Each agent asks me for a permission under its own name: allow one, deny the other, and both go on',async()=>{
  await send('permission');
  await expect(requests).toHaveCount(2);
  await expect(log.getByText('Requested by Alpha',{exact:true})).toBeVisible();
  await expect(log.getByText('Requested by Beta',{exact:true})).toBeVisible();
  await expect(log.getByText('Waiting for your approval',{exact:true})).toBeVisible();
  await log.getByRole('button',{name:'Allow once',exact:true}).first().click();
  await expect(requests).toHaveCount(1);
  await log.getByRole('button',{name:'Deny',exact:true}).click();
  await expect(requests).toHaveCount(0);
  await says('Alpha','alpha public answer: permission');
  await says('Beta','beta public answer: permission');
  await expect(cancel).toBeHidden();
 });
 await step('Reload the page: the chat still says who said what, nothing is asked again, and Beta kept its model',async()=>{
  await page.reload();
  await expect(title('Which hall fits forty people?')).toBeVisible();
  await expect(mine).toHaveCount(4);
  await expect(from('Alpha')).toHaveCount(4);
  await expect(from('Beta')).toHaveCount(5);
  await says('Alpha','Question for Beta: check 42');
  await says('Beta','Beta answer: 42');
  await expect(requests).toHaveCount(0);
  await expect(log.getByRole('alert')).toHaveCount(0);
  await agentSettings.click();
  await setting('Agent').selectOption({label:'Beta'});
  await expect(setting('Model')).toHaveValue('review');
  await setting('Agent').selectOption({label:'Alpha'});
  await expect(setting('Model')).toHaveValue('draft');
 });
});
