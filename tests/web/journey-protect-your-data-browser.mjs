// Journey: protect your data. A person looks after their data: in Settings
// they find where saved work, storage and backups are managed, make a full
// backup, look at what takes space, save a chat to a file, make a newer
// backup, review and remove the older one, and import the saved chat again.
// Result a person would name: "I have a backup, my imported conversation is
// here, and I freed space without losing a chat."
import {runJourney} from './journey.mjs';
import {readFileSync} from 'node:fs';

await runJourney({name:'protect-your-data',fixture:'portability_ui_server.py'},async({page,base,step,expect})=>{
 const banner=page.getByRole('banner');
 const title=name=>banner.getByRole('heading',{name,exact:true});
 const mine=page.getByRole('article',{name:'Your message',exact:true});
 const sidebar=page.getByRole('complementary',{name:'Workspaces and chats',exact:true});
 const chat=name=>sidebar.getByRole('button',{name,exact:true});
 const share=page.getByRole('dialog',{name:'Share or save',exact:true});
 const settings=page.getByRole('dialog',{name:'Settings',exact:true});
 const sections=settings.getByRole('navigation',{name:'Settings sections',exact:true});
 const content=settings.getByRole('region',{name:'Settings content',exact:true});
 // A card on the Privacy & files page: its name starts with its title.
 const card=name=>content.getByRole('button',{name:new RegExp('^'+name+' ')});
 const toPrivacy=async()=>{await sections.getByRole('button',{name:'Privacy & data',exact:true}).click();await expect(content.getByRole('heading',{name:'Privacy & files',exact:true})).toBeVisible()};
 const backup=content.getByRole('button',{name:'Create full backup',exact:true});
 // The page names the file of the latest backup; a newer backup shows another name.
 const saved=content.getByText(/^Saved backup: \S+$/);
 const storage=content.getByRole('region',{name:'Storage usage',exact:true});
 const unused=storage.getByRole('region',{name:'Automatic storage cleanup',exact:true});
 const backups=storage.getByRole('listitem').filter({has:page.getByRole('button',{name:/^Private backup · /})});
 const kept=storage.getByText('Newest backup · kept',{exact:true});
 const older=storage.getByRole('button',{name:/^Review cleanup for Private backup · /});
 const removal=storage.getByRole('region',{name:'Backup cleanup',exact:true});
 const toBackups=async()=>{await toPrivacy();await card('Storage').click();await storage.getByRole('button',{name:/^Backups /}).click();await expect(storage.getByRole('heading',{name:'Review older backups',exact:true})).toBeVisible()};
 let earlier,size,exported;

 // This fixture opens Amplifier with Settings already on screen.
 await step('Open Amplifier: Settings is on screen and has a place for privacy and data',async()=>{
  await page.goto(base);
  await toPrivacy();
  for(const name of ['Storage','Saved work','Backups & recovery'])await expect(card(name)).toBeVisible();
 });
 await step('Make a full backup: the page names the saved file',async()=>{
  await card('Backups & recovery').click();
  await expect(content.getByRole('heading',{name:'Private backup',exact:true})).toBeVisible();
  await backup.click();
  await expect(saved).toBeVisible();
  earlier=await saved.textContent();
 });
 await step('Look at Storage: six kinds of data, and no unused copies to clean',async()=>{
  await toPrivacy();
  await card('Storage').click();
  await expect(storage.getByRole('heading',{name:'See where your space is going',exact:true})).toBeVisible();
  await expect(storage.getByRole('listitem')).toHaveCount(6);
  await unused.getByRole('button',{name:'Review unused copies',exact:true}).click();
  await expect(unused.getByText(/^Unused files found: 0 B\./)).toBeVisible();
  await expect(unused.getByRole('button',{name:'Clean up now',exact:true})).toBeEnabled();
 });
 await step('Open Backups in Storage: one backup, it is kept, nothing to clean up yet',async()=>{
  await storage.getByRole('button',{name:/^Backups /}).click();
  await expect(backups).toHaveCount(1);
  await expect(kept).toBeVisible();
  await storage.getByRole('button',{name:'Show items I can review for cleanup',exact:true}).click();
  await expect(storage.getByText('No items available for cleanup in this category.',{exact:true})).toBeVisible();
 });
 await step('Close Settings and open the chat: its message is there',async()=>{
  await settings.getByRole('button',{name:'Close panel',exact:true}).click();
  await page.locator('.a-adaptive-home').getByRole('button',{name:'Portable browser task',exact:true}).click();
  await expect(title('Portable browser task')).toBeVisible();
  await expect(mine.getByText('Preserve this task',{exact:true})).toBeVisible();
 });
 await step('Save the chat to a file: a Markdown copy after a preview, and a JSON export',async()=>{
  await banner.getByRole('button',{name:'Open canvas',exact:true}).click();
  await page.locator('#workspace-canvas').getByRole('button',{name:'Chat actions',exact:true}).click();
  await page.getByRole('menu',{name:'Chat actions',exact:true}).getByRole('menuitem',{name:'Share or save',exact:true}).click();
  await share.getByRole('button',{name:'Preview Markdown',exact:true}).click();
  await expect(share.getByRole('textbox',{name:'Reviewed Markdown',exact:true})).toHaveValue(/Preserve this task/);
  await Promise.all([page.waitForEvent('download'),share.getByRole('button',{name:'Download Markdown',exact:true}).click()]);
  await expect(share.getByText('Markdown download started',{exact:true})).toBeVisible();
  await share.getByText('More formats',{exact:true}).click();
  const [file]=await Promise.all([page.waitForEvent('download'),share.getByRole('button',{name:'Export JSON',exact:true}).click()]);
  // The file as the browser saved it, under the name the browser offered.
  exported={name:file.suggestedFilename(),mimeType:'application/json',buffer:readFileSync(await file.path())};
  await share.getByRole('button',{name:'Close panel',exact:true}).click();
  await banner.getByRole('button',{name:'Hide canvas',exact:true}).click();
 });
 await step('Back in Settings, find the backup page by search and make a newer backup',async()=>{
  await banner.getByRole('button',{name:'Settings',exact:true}).click();
  await sections.getByRole('searchbox',{name:'Find a setting',exact:true}).fill('backup');
  await expect(sections.getByRole('status')).toHaveText('1 setting found');
  await sections.getByRole('button',{name:/^Backup & repair\b.*Updates & repair/}).click();
  await expect(saved).toHaveText(earlier);
  await backup.click();
  await expect(saved).not.toHaveText(earlier);
 });
 await step('Open Backups in Storage again: two backups, the newest is kept, the older can be reviewed',async()=>{
  await toBackups();
  await expect(backups).toHaveCount(2);
  await expect(kept).toBeVisible();
  await expect(older).toBeVisible();
 });
 await step('Review the older backup: the page says what will be removed and that chats stay',async()=>{
  await older.click();
  await removal.getByRole('button',{name:'Review backup contents',exact:true}).click();
  await expect(removal.getByText('Permanently delete this private backup and its recovery files. Current chats, workspace files and settings remain. The newest backup is kept.',{exact:true})).toBeVisible();
  await expect(removal.getByText(/^[\d.]+ (B|KB|MB|GB) in \d+ files\.$/)).toBeVisible();
  await expect(removal.getByText('This cannot be undone.',{exact:true})).toBeVisible();
  await expect(backups).toHaveCount(2);
  size=(await removal.getByText(/ in \d+ files\.$/).textContent()).split(' in ')[0];
 });
 await step('Remove it: the page says that the same amount was freed, and the newest backup is still there',async()=>{
  await removal.getByRole('button',{name:'Permanently delete backup',exact:true}).click();
  await expect(removal.getByRole('status')).toHaveText(`Backup removed (${size}).`);
  await expect(backups).toHaveCount(1);
  await expect(kept).toBeVisible();
  await expect(older).toHaveCount(0);
  await removal.getByRole('button',{name:'Close',exact:true}).click();
 });
 await step('Close Settings and go Home: the chat is still in the list of chats and readable',async()=>{
  await settings.getByRole('button',{name:'Close panel',exact:true}).click();
  await banner.getByRole('button',{name:'Home',exact:true}).click();
  await expect(page.getByRole('heading',{name:'Home',exact:true,level:1})).toBeVisible();
  await banner.getByRole('button',{name:'Open navigation',exact:true}).click();
  await expect(chat('Portable browser task')).toBeVisible();
  await chat('Portable browser task').click();
  await expect(title('Portable browser task')).toBeVisible();
  await expect(mine.getByText('Preserve this task',{exact:true})).toBeVisible();
 });
 // The import comes last. On main e43cd0b18 Amplifier loads its own JSON
 // export as a conversation with no messages, so this step fails there.
 await step('Import the saved chat from its file: it is in the list of chats and readable',async()=>{
  await banner.getByRole('button',{name:'Settings',exact:true}).click();
  await toPrivacy();
  await card('Saved work').click();
  await expect(content.getByRole('heading',{name:'Import a conversation file',exact:true})).toBeVisible();
  await content.getByRole('textbox',{name:'Conversation title (optional)',exact:true}).fill('Imported task');
  // The page gives its file field the button's name; the button is the first of the two.
  const [chooser]=await Promise.all([page.waitForEvent('filechooser'),content.getByRole('button',{name:'Choose a conversation',exact:true}).first().click()]);
  await chooser.setFiles(exported);
  await expect(content.getByText(exported.name,{exact:true})).toBeVisible();
  await settings.getByRole('button',{name:'Close panel',exact:true}).click();
  await expect(chat('Imported task')).toBeVisible();
  await chat('Imported task').click();
  await expect(title('Imported task')).toBeVisible();
  await expect(mine.getByText('Preserve this task',{exact:true})).toBeVisible();
 });
});
