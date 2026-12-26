// Journey: connect tools. A person wants Amplifier to work with a tool that
// is installed on their computer and with one more AI service. From a chat
// with an unsent message they open Settings, look at the tools, follow the
// installed tool's setup instructions, save a connection to its program,
// connect it and run its tool. They reload the page, find the tool still
// ready, disconnect and reconnect it. Then they connect the AI service with
// its key, let Amplifier check it and choose its model, return to the chat and
// choose that model for the chat. After another reload the unsent message,
// the chosen model and the new service are still there.
// Result a person would name: "I connected a tool and an AI service, could see
// that they were connected and use them, and they were still connected when I
// came back."
import {runJourney} from './journey.mjs';
import {fixturePython} from './fixture-python.mjs';
import {fileURLToPath} from 'node:url';

// The fixture's tool is a Python script without a starter of its own. Its
// program is therefore the Python that runs the fixture, by the helper's rule.
const python=fixturePython(fileURLToPath(new URL('../../.venv/bin/python',import.meta.url)));

// Amplifier offers a key from the environment of its computer before it asks
// for one. The fixture's host gets none, so that the person types the key.
await runJourney({name:'connect-tools',fixture:'standard_tool_lifecycle_ui_server.py',env:{ANTHROPIC_API_KEY:''}},async({page,base,step,expect})=>{
 const banner=page.getByRole('banner');
 const title=name=>banner.getByRole('heading',{name,exact:true});
 const box=page.getByRole('textbox',{name:'Message Amplifier',exact:true});
 const modelControl=page.getByRole('button',{name:'Model and reasoning settings',exact:true});
 const chatModel=page.getByRole('dialog',{name:'Model for this chat',exact:true});
 const chatModels=chatModel.getByRole('combobox',{name:'Choose conversation model from catalog',exact:true});
 const settings=page.getByRole('dialog',{name:'Settings',exact:true});
 const content=settings.getByRole('region',{name:'Settings content',exact:true});
 const heading=name=>content.getByRole('heading',{name,exact:true});
 const button=name=>content.getByRole('button',{name,exact:true});
 const list=name=>content.getByRole('combobox',{name,exact:true});
 const field=name=>content.getByRole('textbox',{name,exact:true});
 // What a page says about the last thing the person did.
 const says=text=>content.getByRole('status').filter({hasText:text});
 // Settings opens on "AI connections"; Smart Tools lives under "Connected apps".
 const openSettings=async()=>{
  await banner.getByRole('button',{name:'Settings',exact:true}).click();
  await settings.getByRole('navigation',{name:'Settings sections',exact:true}).getByRole('button',{name:'AI connections',exact:true}).click();
  await expect(heading('AI connections')).toBeVisible();
 };
 const section=async(name,pageHeading=name)=>{await settings.getByRole('navigation',{name:'Settings sections',exact:true}).getByRole('button',{name,exact:true}).click();await expect(heading(pageHeading)).toBeVisible()};
 const backInTheChat=async()=>{await expect(settings).toBeHidden();await expect(title('Settings test')).toBeVisible();await expect(box).toHaveText('Find the notes from Monday')};
 // The tool in the list of installed tools, before it has a connection.
 const installed=content.getByRole('region',{name:'Installed tools',exact:true});
 const notSetUp=installed.getByRole('button',{name:'Owned local proof Installed · finish setup',exact:true});
 const setup=content.getByRole('region',{name:'Setup instructions',exact:true});
 // The line under the connection's name: its state and the number of its tools.
 const state=text=>content.getByRole('paragraph').filter({hasText:text});
 const tool=button('Local read Read a fixed local fixture value.');
 // The AI service in the list of connections, with the model chosen for it.
 const service=content.getByRole('button',{name:/^Anthropic API fixture-alternative · Credentials available/});

 await step('Open Amplifier, continue a chat and leave an unsent message',async()=>{
  await page.goto(base);
  await page.locator('.a-adaptive-home').getByRole('button',{name:'Settings test',exact:true}).click();
  await expect(title('Settings test')).toBeVisible();
  await box.click();
  await page.keyboard.type('Find the notes from Monday');
  await expect(box).toHaveText('Find the notes from Monday');
 });
 await step('Open Settings and go to the tools: one is installed and not set up, and the catalog offers one more',async()=>{
  await openSettings();
  await section('Connected apps','Smart Tools');
  await expect(notSetUp).toBeVisible();
  await button('Tool catalog').click();
  await expect(content.getByRole('checkbox',{name:'Select Fixture catalog tool',exact:true})).toBeVisible();
  await button('Installed').click();
  await expect(notSetUp).toBeVisible();
 });
 await step('Read the installed tool\'s setup instructions and save a connection to its program',async()=>{
  await notSetUp.click();
  await expect(heading('Owned local proof')).toBeVisible();
  await button('Open setup instructions').click();
  await expect(setup.getByText('Use the locally supplied fixture executable; no account is required.',{exact:true})).toBeVisible();
  // The person copies the folder that the instructions show; the tool's script is in it.
  const folder=await setup.getByRole('code').innerText();
  await setup.getByRole('button',{name:'Configure MCP connection',exact:true}).click();
  await expect(heading('Add MCP connection')).toBeVisible();
  await field('Display name').fill('Team notes');
  await field('Executable').fill(python);
  await field('Arguments — one per line').fill(`${folder}/local_server.py`);
  await button('Save connection').click();
  await expect(says('Connection saved')).toBeVisible();
 });
 await step('The connection is in the list, not connected yet; connect it: it is ready and offers its tool',async()=>{
  await button('View connections').click();
  await installed.getByRole('button',{name:'Owned local proof Not connected',exact:true}).click();
  await expect(heading('Team notes')).toBeVisible();
  await expect(state('disconnected · 0 tools')).toBeVisible();
  await button('Connect').click();
  await expect(state('ready · 1 tools')).toBeVisible();
  await expect(tool).toBeVisible();
 });
 await step('Run the tool and read its result',async()=>{
  await tool.click();
  await expect(heading('Local read')).toBeVisible();
  await button('Run tool').click();
  await expect(content.getByText('"result": "local fixture value"')).toBeVisible();
  await expect(says('Tool finished')).toBeVisible();
  await button('Back to Team notes').click();
  await expect(state('ready · 1 tools')).toBeVisible();
 });
 await step('Reload the page: Settings is still on the tool\'s connection, and it is ready',async()=>{
  await page.reload();
  await expect(heading('Team notes')).toBeVisible();
  await expect(state('ready · 1 tools')).toBeVisible();
  await expect(tool).toBeVisible();
 });
 await step('Disconnect the tool and reconnect it: the page shows each state',async()=>{
  await button('Disconnect').click();
  await expect(state('disconnected · 1 tools')).toBeVisible();
  await expect(says('Disconnected')).toBeVisible();
  await button('Reconnect').click();
  await expect(state('ready · 1 tools')).toBeVisible();
  await expect(says('Reconnected')).toBeVisible();
 });
 await step('Look at all tool connections: there is one, and it is ready',async()=>{
  await button('Advanced tool connections').click();
  await expect(heading('Tool connections')).toBeVisible();
  await expect(content.getByText('1 ready · 1 configured',{exact:true})).toBeVisible();
  await expect(button('Team notes ready · 1 tools')).toBeVisible();
 });
 await step('Go to the AI connections and connect one more service with its key: it is checked, gets a model and joins the list',async()=>{
  await section('AI connections');
  await expect(content.getByRole('button',{name:/^OpenAI API \(one\) fixture-model · Credentials available/})).toBeVisible();
  await expect(content.getByRole('button',{name:/^Anthropic API/})).toHaveCount(0);
  await button('Connect another service').click();
  await expect(heading('Which service would you like to use?')).toBeVisible();
  await button('Anthropic API Connect with your Anthropic API key.').click();
  await expect(heading('Anthropic API')).toBeVisible();
  await field('API key').fill('made-up-key-for-this-test');
  await button('Save and check connection').click();
  await expect(says('Model list checked. No chat request was sent.')).toBeVisible();
  await list('Choose model from catalog').selectOption('fixture-alternative');
  await button('Finish setup').click();
  await expect(service).toBeVisible();
  await expect(heading('Your connection is saved')).toBeVisible();
 });
 await step('Return to the chat: the unsent message is still there',async()=>{
  await button('Return to chat').click();
  await backInTheChat();
 });
 // This step comes late on purpose. Before #2873 the host could publish an
 // older "loading" copy over the new service's finished list of models. The
 // control then kept saying "Loading model settings…", also after a reload,
 // and this step failed there, about one run in ten.
 await step('Choose the new service\'s model for this chat',async()=>{
  await modelControl.click();
  await chatModel.getByRole('combobox',{name:'Connection',exact:true}).selectOption('Anthropic API');
  await expect(chatModels).toBeVisible();
  await chatModels.selectOption('fixture-alternative');
  await expect(chatModel.getByRole('status').filter({hasText:'Saved for your next message.'})).toBeVisible();
  await chatModel.getByRole('button',{name:'Close chat options',exact:true}).click();
  await expect(chatModel).toBeHidden();
  await expect(modelControl).toContainText('fixture-alternative');
 });
 await step('Reload the page: the chat keeps the unsent message and the chosen model, and Settings still lists the new service',async()=>{
  await page.reload();
  await backInTheChat();
  await expect(modelControl).toContainText('fixture-alternative');
  await openSettings();
  await expect(service).toBeVisible();
  await settings.getByRole('button',{name:'Close panel',exact:true}).click();
  await backInTheChat();
 });
});
