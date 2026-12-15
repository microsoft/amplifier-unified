// Journey: return to work. A person with many saved chats opens Amplifier,
// continues a chat from Home, moves between chats with the mouse and with the
// keyboard, goes back, finds a chat by search, and writes in each without
// first clicking into the message box.
// Result a person would name: "I got to the chat I wanted and could type at once."
import {runJourney} from './journey.mjs';

await runJourney({name:'return-to-work',fixture:'chat_library_server.py'},async({page,base,step,expect})=>{
 const box=page.getByRole('textbox',{name:'Message Amplifier',exact:true});
 const banner=page.getByRole('banner');
 const title=name=>banner.getByRole('heading',{name,exact:true});
 const answers=page.getByRole('article',{name:'Amplifier message',exact:true});
 const sidebar=page.getByRole('complementary',{name:'Workspaces and chats',exact:true});
 const chat=name=>sidebar.getByRole('button',{name,exact:true});
 // The chosen chat is on screen with its saved answer.
 const shows=async name=>{await expect(title(name)).toBeVisible();await expect(answers).toHaveCount(1);await expect(answers.getByText('Saved response',{exact:true})).toBeVisible()};
 // Typing without a click first: the text lands in the chosen chat's message box.
 const typesAtOnce=async text=>{await expect(box).toBeFocused();await page.keyboard.type(text);await expect(box).toHaveText(text)};

 await step('Open Amplifier: Home offers the chats to pick up again',async()=>{
  await page.goto(base);
  await expect(page.getByRole('heading',{name:'Pick up again',exact:true})).toBeVisible();
 });
 await step('Continue a chat from Home and type at once',async()=>{
  await page.locator('.a-adaptive-home').getByRole('button',{name:'Beta 002',exact:true}).click();
  await shows('Beta 002');
  await typesAtOnce('Where did we stop?');
 });
 await step('Choose another chat in the sidebar with the mouse and type at once',async()=>{
  await banner.getByRole('button',{name:'Open navigation',exact:true}).click();
  await chat('Alpha 201').click();
  await shows('Alpha 201');
  await typesAtOnce('Is this still open?');
 });
 await step('Go back and forward: each chat is there with what was typed',async()=>{
  await banner.getByRole('button',{name:'Back in navigation history',exact:true}).click();
  await shows('Beta 002');
  await expect(box).toHaveText('Where did we stop?');
  await banner.getByRole('button',{name:'Forward in navigation history',exact:true}).click();
  await shows('Alpha 201');
  await expect(box).toHaveText('Is this still open?');
 });
 await step('Find a chat by search and open it',async()=>{
  await sidebar.getByRole('button',{name:'Search chats',exact:true}).click();
  const search=page.getByRole('region',{name:'Chat search',exact:true});
  await search.getByRole('searchbox',{name:'Search chats',exact:true}).fill('Alpha 150');
  await expect(search.getByRole('status')).toHaveText('1 chat found');
  await search.getByRole('button',{name:'Alpha 150',exact:true}).click();
  await shows('Alpha 150');
 });
 await step('Go Home',async()=>{
  await banner.getByRole('button',{name:'Home',exact:true}).click();
  await expect(page.getByRole('heading',{name:'Home',exact:true,level:1})).toBeVisible();
 });
 // The keyboard steps come last. They are where a client without
 // amplifier-client-web#204 lost the focus after a chat was chosen.
 await step('Choose a chat with the keyboard and type at once',async()=>{
  await chat('Alpha 200').focus();
  await page.keyboard.press('Enter');
  await shows('Alpha 200');
  await typesAtOnce('Pick this up tomorrow');
 });
 await step('Look at one chat\'s details, choose another with the keyboard, and type at once',async()=>{
  await chat('Alpha 199').hover();
  await sidebar.getByRole('button',{name:'Details and actions for Alpha 199',exact:true}).click();
  const details=page.getByRole('dialog',{name:'Details for Alpha 199',exact:true});
  await expect(details).toBeVisible();
  await chat('Alpha 198').focus();
  await page.keyboard.press('Enter');
  await shows('Alpha 198');
  await expect(details).toBeHidden();
  await typesAtOnce('And this one?');
 });
});
