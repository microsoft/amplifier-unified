// Journey: across workspaces. A person keeps work in more than one workspace.
// They see their workspaces in the sidebar, start a chat in one, find only the
// other workspace's chats in the other, pick up a chat there, accept
// Amplifier's suggestion to carry that work over to the first workspace, go on
// with it there, and add a new workspace for what comes next.
// Result a person would name: "My work is in the right workspace and I could
// carry it over to another one."
import {runJourney} from './journey.mjs';

await runJourney({name:'across-workspaces',fixture:'chat_library_server.py'},async({page,base,step,expect,world})=>{
 const box=page.getByRole('textbox',{name:'Message Amplifier',exact:true});
 const banner=page.getByRole('banner');
 const title=name=>banner.getByRole('heading',{name,exact:true});
 const yours=page.getByRole('article',{name:'Your message',exact:true});
 const answers=page.getByRole('article',{name:'Amplifier message',exact:true});
 const sidebar=page.getByRole('complementary',{name:'Workspaces and chats',exact:true});
 // The sidebar names a workspace by its folder. The fixture's folders are
 // temporary, so only the end of each name is fixed. Two workspaces are both
 // called "playground": one in "research", one in "development".
 const named=folder=>new RegExp(`^Open chats in .*/${folder}$`);
 const workspace=folder=>sidebar.getByRole('button',{name:named(folder)});
 const open=folder=>sidebar.getByRole('button',{name:named(folder),pressed:true});
 const main=page.getByRole('region',{name:'Shared conversation',exact:true});
 // A workspace's page lists the chats to pick up again in that workspace.
 const chats=main.getByRole('region',{name:'Workspace chats',exact:true});
 const listed=chats.locator('article.a-work-card button[data-action="session.select"]');
 const chat=name=>listed.filter({has:page.getByRole('heading',{name,exact:true,level:3})});
 const send=async text=>{await box.click();await page.keyboard.type(text);await page.keyboard.press('Enter')};
 const request=main.getByRole('region',{name:'New chat requests',exact:true});
 const brief='Carry on here with the venue question: which hall fits forty people?';

 // The list has settled when the recent chats are there and the empty
 // "Pinned" section, shown while the sidebar loads, has gone.
 await step('Open Amplifier: the sidebar lists my workspaces and recent chats',async()=>{
  await page.goto(base);
  await banner.getByRole('button',{name:'Open navigation',exact:true}).click();
  await expect(workspace('research/playground')).toBeVisible();
  await expect(workspace('development/playground')).toBeVisible();
  await expect(sidebar.getByRole('button',{name:'Beta 002',exact:true})).toBeVisible();
  await expect(sidebar.getByRole('region',{name:'Pinned items',exact:true})).toBeHidden();
 });
 await step('Open the research workspace: only its three chats are there',async()=>{
  await workspace('research/playground').click();
  await expect(open('research/playground')).toBeVisible();
  await expect(main.getByRole('heading',{name:'playground',exact:true,level:1})).toBeVisible();
  await expect(chat('Beta 002')).toBeVisible();
  await expect(listed).toHaveCount(3);
 });
 await step('Start a chat in that workspace, send a message and read the answer',async()=>{
  await chats.getByRole('button',{name:'New chat',exact:true}).click();
  await expect(title('New chat')).toBeVisible();
  await send('Find venues near the lake');
  await expect(title('Find venues near the lake')).toBeVisible();
  await expect(answers).toHaveCount(1);
  await expect(answers).toContainText('Fixture reply to a real submitted turn.');
 });
 await step('Open the development workspace: it has its own chats, not the new one',async()=>{
  await workspace('development/playground').click();
  await expect(open('development/playground')).toBeVisible();
  await expect(chat('Alpha 201')).toBeVisible();
  await expect(listed.filter({hasNotText:'Alpha'})).toHaveCount(0);
  await expect(chat('Find venues near the lake')).toHaveCount(0);
 });
 await step('Pick up a chat there, send a message and read the answer',async()=>{
  await chat('Alpha 201').click();
  await expect(title('Alpha 201')).toBeVisible();
  await expect(answers).toHaveCount(1);
  await send('Which hall fits forty people?');
  await expect(yours.last()).toContainText('Which hall fits forty people?');
  await expect(answers).toHaveCount(2);
 });
 // The assistant, not the person, proposes the new chat. The fixture's agent
 // address speaks for the chat that the fixture selected at its start, and the
 // proposal names the research workspace's folder, which only the fixture knows.
 await step('Amplifier suggests carrying this work over to the research workspace',async()=>{
  const {paths,initialSession}=await (await world('GET','/api/fixture/info')).json();
  await world('POST','/api/fixture/agent',{args:{action:'session.handoff.propose',args:{requestId:'venues-to-research',
   sessionId:initialSession,workspace:paths.two,title:'Venue shortlist',text:brief}}});
  await expect(request.getByRole('heading',{name:'Create a new chat',exact:true})).toBeVisible();
 });
 await step('Read the suggestion and accept it: the request leaves the chat, which stays as it was',async()=>{
  await expect(request.getByText('Venue shortlist',{exact:true})).toBeVisible();
  await expect(request.getByText(/\/research\/playground$/)).toBeVisible();
  await expect(request.getByText(brief,{exact:true})).toBeVisible();
  await request.getByRole('button',{name:'Create and start',exact:true}).click();
  await expect(request).toBeHidden();
  await expect(title('Alpha 201')).toBeVisible();
  await expect(answers).toHaveCount(2);
 });
 await step('Open the research workspace: the handed-over chat is there, next to the chat started there',async()=>{
  await workspace('research/playground').click();
  await expect(open('research/playground')).toBeVisible();
  await expect(chat('Venue shortlist')).toBeVisible();
  await expect(chat('Find venues near the lake')).toBeVisible();
 });
 await step('Open the handed-over chat: the work is there and has been answered',async()=>{
  await chat('Venue shortlist').click();
  await expect(title('Venue shortlist')).toBeVisible();
  await expect(yours).toHaveCount(1);
  await expect(yours).toContainText(brief);
  await expect(answers).toHaveCount(1);
 });
 await step('Go on in the handed-over chat: the next message is answered',async()=>{
  await send('Start with the lakeside hall');
  await expect(yours).toHaveCount(2);
  await expect(yours.last()).toContainText('Start with the lakeside hall');
  await expect(answers).toHaveCount(2);
 });
 await step('Add a new workspace from the sidebar: it opens empty and is listed',async()=>{
  await sidebar.getByRole('button',{name:'New workspace',exact:true}).click();
  const form=page.getByRole('form',{name:'Create workspace',exact:true});
  await form.getByRole('textbox',{name:'Workspace name',exact:true}).click();
  await page.keyboard.type('Team offsite');
  await form.getByRole('combobox',{name:'Start from…',exact:true}).selectOption({label:'Blank'});
  await form.getByRole('button',{name:'Create workspace',exact:true}).click();
  await expect(main.getByRole('heading',{name:'Team offsite',exact:true,level:1})).toBeVisible();
  await expect(open('team-offsite')).toBeVisible();
  await expect(chats.getByRole('heading',{name:'A fresh place to begin.',exact:true})).toBeVisible();
 });
 // The sidebar shows a workspace's own "New chat" button while the pointer is on its row.
 await step('Start a chat in the new workspace from the sidebar: it is kept there',async()=>{
  await workspace('team-offsite').hover();
  await sidebar.getByRole('button',{name:/^New chat in .*\/team-offsite$/}).click();
  await expect(title('New chat')).toBeVisible();
  await expect(page.getByRole('button',{name:'Choose workspace',exact:true})).toContainText('Team offsite');
  await send('List what to pack');
  await expect(answers).toHaveCount(1);
  await workspace('team-offsite').click();
  await expect(chat('List what to pack')).toBeVisible();
  await expect(listed).toHaveCount(1);
 });
});
