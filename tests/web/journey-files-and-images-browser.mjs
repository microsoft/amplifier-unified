// Journey: files and images. A person starts a chat in a folder of their own,
// adds a sketch and a text file to the message, takes off a file they picked
// by mistake, looks at the sketch, sends, opens the picture that the answer
// names and their own notes in the canvas, goes from one to the other, hides
// the canvas, shows the picture in the conversation and reloads the page.
// Result a person would name: "I gave Amplifier a sketch and my notes, opened
// the picture from the answer, and it is all still there."
import {runJourney} from './journey.mjs';
import {mkdtempSync,rmSync,writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {basename,join} from 'node:path';

// The person's folder: a picture, and the sketch and the notes that they pick
// in the file chooser.
const folder=mkdtempSync(join(tmpdir(),'journey-files-'));
const harbor=join(folder,'harbor.png'),sketch=join(folder,'sketch.png'),notes=join(folder,'notes.txt');
writeFileSync(harbor,Buffer.from('iVBORw0KGgoAAAANSUhEUgAAADAAAAAgCAIAAADbtmxLAAAAMUlEQVR42u3OQQ0AAAgEoItjOjMZ1RbOBxsBSPW8EiEhISEhISEhISEhISEhISGhSwtd10Rqa845fQAAAABJRU5ErkJggg==','base64'));
writeFileSync(sketch,Buffer.from('iVBORw0KGgoAAAANSUhEUgAAACgAAAAoCAIAAAADnC86AAAAMElEQVR42u3NQQkAAAgEsAtmRIMZyxKCn8H+y3S9iFgsFovFYrFYLBaLxWKxWHxnAbcfxIhI0PyFAAAAAElFTkSuQmCC','base64'));
writeFileSync(notes,'Harbor notes\n\nThe ferry leaves at nine.\n');

// With --canvas-versions the fixture's synthetic runtime answers with the text
// it was sent. So the answer names the file that the person's message names.
// The fixture cannot make a picture: the one in the answer is in the folder.
try{await runJourney({name:'files-and-images',fixture:'empty_host_ui_server.py',args:['--canvas-versions']},async({page,base,step,expect})=>{
 const box=page.getByRole('textbox',{name:'Message Amplifier',exact:true});
 const banner=page.getByRole('banner');
 const title=name=>banner.getByRole('heading',{name,exact:true});
 const composer=page.getByRole('form',{name:'Message composer',exact:true});
 const workspace=composer.getByRole('button',{name:'Choose workspace',exact:true});
 const log=page.getByRole('log',{name:'Conversation messages',exact:true});
 const mine=log.getByRole('article',{name:'Your message',exact:true});
 const answers=log.getByRole('article',{name:'Amplifier message',exact:true});
 const canvas=page.getByRole('complementary',{name:'Canvas',exact:true});
 const sketchOnMessage=mine.getByRole('button',{name:'Preview sketch.png',exact:true});
 const notesOnMessage=mine.getByRole('button',{name:'notes.txt 1 KB',exact:true});
 const pictureInAnswer=answers.getByRole('button',{name:'./harbor.png',exact:true});
 // A file that was opened in the canvas stays in the conversation as a card.
 const card=name=>log.getByRole('region',{name,exact:true});
 const pictureInChat=card('harbor.png').getByRole('img',{name:'harbor.png',exact:true});
 const pictureInCanvas=canvas.getByRole('img',{name:'harbor.png',exact:true});
 // The person picks a file through the "Add attachments" menu.
 const adds=async(choice,file)=>{
  await composer.getByRole('button',{name:'Add attachments',exact:true}).click();
  const chooser=page.waitForEvent('filechooser');
  await page.getByRole('dialog',{name:'Add to your message',exact:true}).getByRole('button',{name:choice,exact:true}).click();
  await (await chooser).setFiles(file);
 };
 // The sketch opens large in its own dialog and is closed again.
 const looksAtSketch=async opener=>{
  const preview=page.getByRole('dialog',{name:'Image preview',exact:true});
  await opener.click();
  await expect(preview.getByRole('img',{name:'sketch.png',exact:true})).toBeVisible();
  await preview.getByRole('button',{name:'Close image preview',exact:true}).click();
  await expect(preview).toBeHidden();
 };
 // The canvas names the document it shows and how many are open.
 const canvasShows=async(name,count)=>{
  if(await canvas.getAttribute('data-navigation')==='compact'){
   await expect(canvas.getByRole('button',{name:`Open documents, ${count} open, ${name}`,exact:true})).toBeVisible();
  }else{
   await expect(canvas.getByRole('button',{name:`Open documents, ${count} open`,exact:true})).toBeVisible();
   await expect(canvas.getByRole('tab',{name,exact:true})).toHaveAttribute('aria-selected','true');
  }
 };

 await step('Open Amplifier and start a chat in my folder',async()=>{
  await page.goto(base);
  await page.getByRole('region',{name:'Shared conversation'}).getByRole('button',{name:'New chat',exact:true}).click();
  await expect(title('New chat')).toBeVisible();
  await workspace.click();
  const picker=page.getByRole('dialog',{name:'Choose a workspace',exact:true});
  await picker.getByRole('button',{name:'Use existing folder',exact:true}).click();
  await picker.getByRole('textbox',{name:/^Folder on /}).click();
  await page.keyboard.type(folder);
  await picker.getByRole('button',{name:'Use folder',exact:true}).click();
  await expect(workspace).toHaveText(basename(folder));
 });
 await step('Add a sketch to the message and look at it',async()=>{
  await adds('Add an image',sketch);
  await expect(composer.getByRole('button',{name:'Preview sketch.png',exact:true})).toBeVisible();
  await looksAtSketch(composer.getByRole('button',{name:'Preview sketch.png',exact:true}).first());
 });
 await step('Attach two more files and take one off again',async()=>{
  await adds('Attach files',[notes,harbor]);
  await expect(composer.getByRole('link',{name:'notes.txt 1 KB',exact:true})).toBeVisible();
  await expect(composer.getByRole('button',{name:'Preview harbor.png',exact:true})).toBeVisible();
  await composer.getByRole('button',{name:'Remove harbor.png',exact:true}).click();
  await expect(composer.getByRole('button',{name:'Preview harbor.png',exact:true})).toBeHidden();
  await expect(composer.getByRole('link',{name:'notes.txt 1 KB',exact:true})).toBeVisible();
  await expect(composer.getByRole('button',{name:'Preview sketch.png',exact:true})).toBeVisible();
 });
 await step('Send the message: the two files are on it and the answer names a picture',async()=>{
  await box.click();
  await page.keyboard.type('Which of my notes belong to ./harbor.png?');
  await page.keyboard.press('Enter');
  await expect(title('Which of my notes belong to ./harbor.png?')).toBeVisible();
  await expect(sketchOnMessage).toBeVisible();
  await expect(notesOnMessage).toBeVisible();
  await expect(mine.getByRole('button',{name:'Preview harbor.png',exact:true})).toBeHidden();
  await expect(composer.getByRole('button',{name:'Preview sketch.png',exact:true})).toBeHidden();
  await expect(answers).toHaveCount(1);
  await expect(pictureInAnswer).toBeVisible();
 });
 await step('Open the picture from the answer: it shows in the canvas',async()=>{
  await pictureInAnswer.click();
  await canvasShows('harbor.png',1);
  await expect(pictureInCanvas).toBeVisible();
  await expect(card('harbor.png')).toBeVisible();
 });
 await step('Open my own notes from the message in the canvas too',async()=>{
  await notesOnMessage.click();
  await canvasShows('notes.txt',2);
  await expect(canvas.getByText('The ferry leaves at nine.')).toBeVisible();
  await expect(card('notes.txt')).toBeVisible();
 });
 await step('Go back to the picture in the list of open documents',async()=>{
  await canvas.getByRole('button',{name:/^Open documents, 2 open/}).click();
  await page.getByRole('dialog',{name:'Documents in this chat',exact:true}).getByRole('button',{name:'harbor.png harbor.png image',exact:true}).click();
  await canvasShows('harbor.png',2);
  await expect(pictureInCanvas).toBeVisible();
 });
 await step('Hide the canvas: back in the chat',async()=>{
  await banner.getByRole('button',{name:'Hide canvas',exact:true}).click();
  await expect(canvas).toBeHidden();
  await expect(banner.getByRole('button',{name:'Open canvas',exact:true})).toBeVisible();
  await expect(pictureInAnswer).toBeVisible();
 });
 await step('Show the picture in the conversation',async()=>{
  await card('harbor.png').getByRole('button',{name:'Preview in chat',exact:true}).click();
  await expect(pictureInChat).toBeVisible();
 });
 await step('Reload the page: the files and the picture are still in the conversation',async()=>{
  await page.reload();
  await expect(title('Which of my notes belong to ./harbor.png?')).toBeVisible();
  await expect(sketchOnMessage).toBeVisible();
  await expect(notesOnMessage).toBeVisible();
  await expect(pictureInAnswer).toBeVisible();
  await expect(pictureInChat).toBeVisible();
  await expect(card('notes.txt')).toBeVisible();
  await expect(canvas).toBeHidden();
 });
 await step('Look at the sketch and at the picture in the canvas again',async()=>{
  await looksAtSketch(sketchOnMessage);
  await pictureInChat.click();
  await canvasShows('harbor.png',2);
  await expect(pictureInCanvas).toBeVisible();
 });
})}finally{rmSync(folder,{recursive:true,force:true})}
