// Journey: first start. A person opens a freshly installed Amplifier for the
// first time. The first screen says that the first connection is ready and
// offers to finish setting up with the assistant. The person looks at the
// connection and at the other services that could be connected, takes the
// offer, finds the settings beside the setup chat, looks through them, closes
// them and goes Home. After a reload Amplifier asks for nothing more, and a
// new chat takes the first words.
// Result a person would name: "Amplifier is set up and I can start."
import {runJourney} from './journey.mjs';

await runJourney({name:'first-start',fixture:'empty_host_ui_server.py',args:['--chat-controls','--first-use']},async({page,base,step,expect})=>{
 const banner=page.getByRole('banner');
 const title=name=>banner.getByRole('heading',{name,exact:true});
 const box=page.getByRole('textbox',{name:'Message Amplifier',exact:true});
 const answers=page.getByRole('article',{name:'Amplifier message',exact:true});
 const home=page.getByRole('heading',{name:'Your work, at a glance.',exact:true});
 const setupChat=page.getByRole('button',{name:'Getting started with Amplifier Continue chat',exact:true});
 // The first screen is the Settings window with a "Get started" part on top.
 const settings=page.getByRole('dialog',{name:'Settings',exact:true});
 const getStarted=page.getByRole('region',{name:'Get started',exact:true});
 // After the assistant takes over, the same settings sit beside the chat.
 const beside=page.getByRole('complementary',{name:'Canvas',exact:true});
 const connection=area=>area.getByRole('button',{name:'Test provider first · Account sign-in',exact:true});

 await step('Open Amplifier for the first time: the first connection is ready',async()=>{
  await page.goto(base);
  await expect(getStarted.getByRole('heading',{name:'Your first connection is ready',exact:true})).toBeVisible();
  await expect(connection(settings)).toBeVisible();
 });
 await step('Look at the connection and go back',async()=>{
  await connection(settings).click();
  await expect(settings.getByText('Saved connection',{exact:true})).toBeVisible();
  await expect(settings.getByRole('heading',{name:'Test provider',exact:true})).toBeVisible();
  await settings.getByRole('button',{name:'Back',exact:true}).click();
  await expect(connection(settings)).toBeVisible();
 });
 await step('Look at the other services that could be connected and go back',async()=>{
  await settings.getByRole('button',{name:'Connect another service',exact:true}).click();
  await expect(settings.getByRole('heading',{name:'Which service would you like to use?',exact:true})).toBeVisible();
  await settings.getByRole('button',{name:'Back',exact:true}).click();
  await expect(connection(settings)).toBeVisible();
 });
 await step('Set up with the assistant: a setup chat opens and the assistant answers',async()=>{
  await getStarted.getByRole('button',{name:'Set up with the assistant',exact:true}).click();
  await expect(title('Getting started with Amplifier')).toBeVisible();
  await expect(page.getByRole('article',{name:'Your message',exact:true})).toContainText('Help me finish setting up Amplifier.');
  await expect(answers).toHaveCount(1);
 });
 await step('The settings are now beside the chat, with the connection',async()=>{
  await expect(settings).toBeHidden();
  await expect(beside.getByRole('heading',{name:'AI connections',exact:true})).toBeVisible();
  await expect(connection(beside)).toBeVisible();
 });
 await step('Look through the settings: all sections, then General',async()=>{
  await beside.getByRole('button',{name:'Back to Settings',exact:true}).click();
  await expect(beside.getByRole('heading',{name:'Settings',exact:true})).toBeVisible();
  await beside.getByRole('button',{name:'General ›',exact:true}).click();
  await expect(beside.getByRole('heading',{name:'Chat & input',exact:true})).toBeVisible();
 });
 await step('Close the settings and the side panel: the setup chat stays',async()=>{
  await beside.getByRole('button',{name:'Close settings',exact:true}).click();
  await banner.getByRole('button',{name:'Hide canvas',exact:true}).click();
  await expect(beside).toBeHidden();
  await expect(title('Getting started with Amplifier')).toBeVisible();
  await expect(answers).toHaveCount(1);
 });
 await step('Go Home: the setup chat is there to pick up again',async()=>{
  await banner.getByRole('button',{name:'Home',exact:true}).click();
  await expect(home).toBeVisible();
  await expect(setupChat).toBeVisible();
 });
 await step('Reload the page: Home again, and no setup screen',async()=>{
  await page.reload();
  await expect(home).toBeVisible();
  await expect(setupChat).toBeVisible();
  await expect(settings).toBeHidden();
 });
 await step('Open the AI connections in Settings: the connection is there and nothing is left to set up',async()=>{
  await banner.getByRole('button',{name:'Settings',exact:true}).click();
  await settings.getByRole('navigation',{name:'Settings sections',exact:true}).getByRole('button',{name:'AI & tools',exact:true}).click();
  await settings.getByRole('navigation',{name:'AI & tools pages',exact:true}).getByRole('button',{name:'AI connections',exact:true}).click();
  await expect(connection(settings)).toBeVisible();
  await expect(getStarted).toHaveCount(0);
  await settings.getByRole('button',{name:'Close panel',exact:true}).click();
  await expect(settings).toBeHidden();
 });
 await step('Start a new chat: it uses the connection\'s model, and the first words are ready to send',async()=>{
  await page.getByRole('region',{name:'Shared conversation'}).getByRole('button',{name:'New chat',exact:true}).click();
  await expect(title('New chat')).toBeVisible();
  await expect(page.getByRole('button',{name:'Model and reasoning settings',exact:true})).toHaveText('first');
  await box.click();
  await page.keyboard.type('What can we do together?');
  await expect(box).toHaveText('What can we do together?');
  await expect(page.getByRole('button',{name:'Send message',exact:true})).toBeEnabled();
 });
});
