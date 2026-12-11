// Journey: connection lost. A person is in a chat when the network drops. They
// send a message anyway; the page keeps it in the chat, marked as not
// confirmed, and they write the next message while they wait. The network
// comes back, the page checks the waiting message and offers to send it again,
// and they do. They reload the page and send what they wrote in the meantime.
// Result a person would name: "I lost the connection, came back, and my
// message arrived once."
import {runJourney} from './journey.mjs';

await runJourney({name:'connection-lost',fixture:'empty_host_ui_server.py'},async({page,context,base,step,expect})=>{
 const box=page.getByRole('textbox',{name:'Message Amplifier',exact:true});
 const title=name=>page.getByRole('banner').getByRole('heading',{name,exact:true});
 const mine=page.getByRole('article',{name:'Your message',exact:true});
 const answers=page.getByRole('article',{name:'Amplifier message',exact:true});
 // The message sent while the network was down, as often as the conversation shows it.
 const waiting=mine.filter({hasText:'Ask Maria about the menu'});
 const notice=page.getByRole('status').filter({hasText:'An action could not be confirmed'});

 await step('Open Amplifier and start a chat',async()=>{
  await page.goto(base);
  await page.getByRole('region',{name:'Shared conversation'}).getByRole('button',{name:'New chat',exact:true}).click();
  await expect(title('New chat')).toBeVisible();
 });
 await step('Send a first message and read the answer',async()=>{
  await box.click();
  await page.keyboard.type('Plan the team lunch');
  await page.keyboard.press('Enter');
  await expect(answers).toHaveCount(1);
  await expect(title('Plan the team lunch')).toBeVisible();
  await expect(box).toHaveText('');
 });
 await step('The network drops',async()=>{
  await context.setOffline(true);
 });
 await step('Send a message anyway: it stays in the chat, marked as not confirmed, and the page says the connection was interrupted',async()=>{
  await box.click();
  await page.keyboard.type('Ask Maria about the menu');
  await page.keyboard.press('Enter');
  await expect(waiting).toHaveCount(1);
  await expect(waiting.getByText('Delivery not confirmed')).toBeVisible();
  await expect(waiting.getByText('The connection to Amplifier was interrupted.')).toBeVisible();
  await expect(notice).toBeVisible();
  await expect(answers).toHaveCount(1);
  await expect(box).toHaveText('');
 });
 await step('Write the next message while waiting',async()=>{
  await box.click();
  await page.keyboard.type('Also ask about dessert');
  await expect(box).toHaveText('Also ask about dessert');
 });
 await step('The network comes back',async()=>{
  await context.setOffline(false);
 });
 await step('The page has checked the waiting message by itself and offers to send it again',async()=>{
  await expect(waiting.getByText('Delivery could not be confirmed from saved evidence')).toBeVisible();
  await expect(waiting.getByRole('button',{name:'Retry original submission',exact:true})).toBeVisible();
  await expect(answers).toHaveCount(1);
 });
 await step('Send the waiting message again: it arrives once and is answered',async()=>{
  await waiting.getByRole('button',{name:'Retry original submission',exact:true}).click();
  await expect(waiting.getByText('Sending again could repeat that work')).toBeVisible();
  await waiting.getByRole('button',{name:'Send this message again',exact:true}).click();
  await expect(answers).toHaveCount(2);
  await expect(waiting).toHaveCount(1);
  await expect(mine).toHaveCount(2);
  await expect(waiting.getByText('Delivery not confirmed')).toBeHidden();
  await expect(box).toHaveText('Also ask about dessert');
 });
 await step('Dismiss the notice about the interrupted connection',async()=>{
  await notice.getByRole('button',{name:'Dismiss connection notice',exact:true}).click();
  await expect(notice).toBeHidden();
 });
 await step('Reload the page: the message is there once with its answer, and the next message is still in the box',async()=>{
  await page.reload();
  await expect(title('Plan the team lunch')).toBeVisible();
  await expect(answers).toHaveCount(2);
  await expect(waiting).toHaveCount(1);
  await expect(mine).toHaveCount(2);
  await expect(waiting.getByText('Delivery not confirmed')).toBeHidden();
  await expect(box).toHaveText('Also ask about dessert');
 });
 await step('Send what was written during the outage: it is answered too',async()=>{
  await page.getByRole('button',{name:'Send message',exact:true}).click();
  await expect(answers).toHaveCount(3);
  await expect(mine).toHaveCount(3);
  await expect(mine.last()).toContainText('Also ask about dessert');
  await expect(waiting).toHaveCount(1);
  await expect(box).toHaveText('');
 });
});
