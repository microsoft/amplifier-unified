// Journey: everyday settings. A person in a chat opens Settings from the
// header, chooses a look, dark colors and a compact density, turns on two
// notification choices, makes Enter start a new line, names this Amplifier and
// saves a folder for new workspaces. They close Settings and are back in the
// chat with their unsent message. After a reload every change is still there.
// Then they start another change, leave Settings, are asked about it, look at
// it again and discard it.
// Result a person would name: "I changed my settings and they stayed changed."
import {runJourney} from './journey.mjs';

await runJourney({name:'everyday-settings',fixture:'settings_ui_server.py'},async({page,base,step,expect})=>{
 const banner=page.getByRole('banner');
 const title=name=>banner.getByRole('heading',{name,exact:true});
 const box=page.getByRole('textbox',{name:'Message Amplifier',exact:true});
 const settings=page.getByRole('dialog',{name:'Settings',exact:true});
 const sections=settings.getByRole('navigation',{name:'Settings sections',exact:true});
 const content=settings.getByRole('region',{name:'Settings content',exact:true});
 const heading=name=>content.getByRole('heading',{name,exact:true});
 // A section in the list on the left opens on its first page; the other pages are tabs above the content.
 const section=async(name,first)=>{await sections.getByRole('button',{name,exact:true}).click();await expect(heading(first)).toBeVisible()};
 const tab=async(pages,name)=>{await content.getByRole('navigation',{name:pages,exact:true}).getByRole('button',{name,exact:true}).click();await expect(heading(name)).toBeVisible()};
 const radio=name=>content.getByRole('radio',{name,exact:true});
 const checkbox=name=>content.getByRole('checkbox',{name,exact:true});
 const list=name=>content.getByRole('combobox',{name,exact:true});
 // The choice that a list shows.
 const shows=(name,choice)=>expect(list(name).getByRole('option',{name:choice,exact:true,selected:true})).toHaveCount(1);
 // An appearance choice shows "Saving…" in its row until Amplifier has it; the person goes on after that.
 const saved=()=>expect(content.getByRole('status').filter({hasText:'Saving…'})).toHaveCount(0);
 const appName=content.getByRole('textbox',{name:'App name',exact:true});
 // The label ends with the name of the computer that runs Amplifier.
 const folder=content.getByRole('textbox',{name:/^Default workspace folder on /});
 const ask=page.getByRole('alertdialog',{name:'Unsaved settings changes',exact:true});
 const openSettings=async()=>{await banner.getByRole('button',{name:'Settings',exact:true}).click();await expect(settings.getByRole('heading',{name:'Settings',exact:true})).toBeVisible()};
 const closeSettings=()=>settings.getByRole('button',{name:'Close panel',exact:true}).click();
 const backInTheChat=async()=>{await expect(settings).toBeHidden();await expect(title('Settings test')).toBeVisible();await expect(box).toHaveText('Ask Dana about the budget')};

 await step('Open Amplifier, continue a chat and leave an unsent message',async()=>{
  await page.goto(base);
  await page.locator('.a-adaptive-home').getByRole('button',{name:'Settings test',exact:true}).click();
  await expect(title('Settings test')).toBeVisible();
  await box.click();
  await page.keyboard.type('Ask Dana about the budget');
  await expect(box).toHaveText('Ask Dana about the budget');
 });
 await step('Open Settings from the header',async()=>{
  await openSettings();
 });
 await step('Choose a look, dark colors and a compact density',async()=>{
  await section('Appearance & notifications','Appearance');
  await content.getByRole('radiogroup',{name:'Available appearances',exact:true}).getByText('Aurora',{exact:true}).click();
  await saved();
  await expect(radio('Aurora')).toBeChecked();
  await radio('Dark').click();
  await saved();
  await expect(radio('Dark')).toBeChecked();
  await list('Density').selectOption('Compact');
  await saved();
  await shows('Density','Compact');
 });
 await step('Find the notification settings by search and turn two of them on',async()=>{
  await sections.getByRole('searchbox',{name:'Find a setting',exact:true}).fill('alerts');
  await expect(sections.getByRole('status')).toHaveText('1 setting found');
  await sections.getByRole('button',{name:'Notifications Appearance & notifications',exact:true}).click();
  await expect(heading('Notifications')).toBeVisible();
  await checkbox('Response badge').click();
  await expect(checkbox('Response badge')).toBeChecked();
  await expect(content.getByText('Notification preferences saved.',{exact:true})).toBeVisible();
  await checkbox('Include a response preview').click();
  await expect(checkbox('Include a response preview')).toBeChecked();
  await expect(content.getByText('Notification preferences saved.',{exact:true})).toBeVisible();
 });
 await step('Make the Enter key start a new line',async()=>{
  await section('General','Chat & input');
  await list('Enter / Return key').selectOption('Start a new line');
  await shows('Enter / Return key','Start a new line');
  await expect(content.getByText('Use Send to send your message.',{exact:true})).toBeVisible();
 });
 await step('Give this Amplifier a name: the header shows it',async()=>{
  await tab('General pages','App name & icon');
  await appName.fill('Family desk');
  await page.keyboard.press('Enter');
  await expect(content.getByText('Updated for this server.',{exact:true})).toBeVisible();
  await expect(banner.getByText('Family desk',{exact:true})).toBeVisible();
 });
 await step('Choose a folder for new workspaces and save it',async()=>{
  await tab('General pages','Workspaces');
  await folder.fill('/tmp/amplifier-workspaces');
  await content.getByRole('button',{name:'Save',exact:true}).click();
  await expect(content.getByText('Saved. Existing workspaces stay where they are.',{exact:true})).toBeVisible();
  await checkbox('Show folder paths in the sidebar').click();
  await expect(checkbox('Show folder paths in the sidebar')).toBeChecked();
 });
 await step('Close Settings: back in the chat with the unsent message',async()=>{
  await closeSettings();
  await backInTheChat();
 });
 await step('Reload the page: the chat, the message and the name are still there',async()=>{
  await page.reload();
  await expect(title('Settings test')).toBeVisible();
  await expect(box).toHaveText('Ask Dana about the budget');
  await expect(banner.getByText('Family desk',{exact:true})).toBeVisible();
 });
 await step('Open Settings again: every change is kept',async()=>{
  await openSettings();
  await section('General','Chat & input');
  await shows('Enter / Return key','Start a new line');
  await tab('General pages','Workspaces');
  await expect(folder).toHaveValue('/tmp/amplifier-workspaces');
  await expect(checkbox('Show folder paths in the sidebar')).toBeChecked();
  await tab('General pages','App name & icon');
  await expect(appName).toHaveValue('Family desk');
  await section('Appearance & notifications','Appearance');
  await expect(radio('Aurora')).toBeChecked();
  await expect(radio('Dark')).toBeChecked();
  await shows('Density','Compact');
  await tab('Appearance & notifications pages','Notifications');
  await expect(checkbox('Response badge')).toBeChecked();
  await expect(checkbox('Include a response preview')).toBeChecked();
 });
 await step('Start another change and leave Settings: Amplifier asks, then shows the change again',async()=>{
  await section('General','Chat & input');
  await tab('General pages','Workspaces');
  await folder.fill('/tmp/other-workspaces');
  await expect(content.getByText('You have unsaved settings changes. They are kept while Settings stays open.',{exact:true})).toBeVisible();
  await section('Privacy & data','Privacy & files');
  await closeSettings();
  await expect(ask).toBeVisible();
  await expect(ask.getByRole('listitem')).toHaveText('Workspace folder default');
  await ask.getByRole('button',{name:'Review and save',exact:true}).click();
  await expect(ask).toBeHidden();
  await expect(heading('Workspaces')).toBeVisible();
  await expect(folder).toHaveValue('/tmp/other-workspaces');
 });
 await step('Leave again and discard the change: the saved folder stays',async()=>{
  await closeSettings();
  await ask.getByRole('button',{name:'Discard changes',exact:true}).click();
  await backInTheChat();
  await openSettings();
  await section('General','Chat & input');
  await tab('General pages','Workspaces');
  await expect(folder).toHaveValue('/tmp/amplifier-workspaces');
  await folder.focus();
  await page.keyboard.press('Escape');
  await backInTheChat();
 });
});
