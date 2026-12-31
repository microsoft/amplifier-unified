// Journey: answer a question. Amplifier is waiting for a person in one chat:
// two requests to approve, a request to change its configuration, and three
// questions. The person finds the chat under "Needs you", allows one request,
// denies another, allows the change with a note, answers one question by a
// choice and one in their own words, skips the optional one, and reloads.
// Result a person would name: "Amplifier asked me, I answered, and it did not
// ask again."
// The fixture asks before the page opens, and its assistant writes nothing
// after an answer. It also keeps one older answer whose delivery is
// unconfirmed, so the chat stays under "Needs you" for that reason only.
import {runJourney} from './journey.mjs';

await runJourney({name:'answer-a-question',fixture:'standard_decisions_ui_server.py'},async({page,base,step,expect})=>{
 const banner=page.getByRole('banner');
 const title=name=>banner.getByRole('heading',{name,exact:true});
 const needs=page.getByRole('region',{name:'Shared conversation',exact:true}).getByRole('region',{name:'Needs you',exact:true});
 const sidebar=page.getByRole('complementary',{name:'Workspaces and chats',exact:true});
 const log=page.getByRole('log',{name:'Conversation messages',exact:true});
 // Each waiting request has this heading, then its name, a note box, Allow and Deny.
 const requests=log.getByRole('heading',{name:'Needs your attention',exact:true});
 const question=name=>log.getByRole('region',{name:`Question: ${name}`,exact:true});
 const mine=text=>log.getByRole('article',{name:'Your message',exact:true}).filter({hasText:text});
 const history=log.getByRole('button',{name:'Permissions history (1)',exact:true});

 await step('Open Amplifier: Home says one chat needs you',async()=>{
  await page.goto(base);
  await expect(needs.getByRole('button',{name:'Decision audit Review approval',exact:true})).toBeVisible();
  await expect(needs.getByText('Approval requested',{exact:true})).toBeVisible();
 });
 await step('The sidebar lists the chat under "Needs you" too',async()=>{
  await banner.getByRole('button',{name:'Open navigation',exact:true}).click();
  await sidebar.getByRole('button',{name:'Activity view',exact:true}).click();
  await expect(sidebar.getByRole('region',{name:'Needs you',exact:true}).getByRole('button',{name:'Decision audit',exact:true})).toBeVisible();
 });
 await step('Open the chat: three requests and three questions are waiting',async()=>{
  await sidebar.getByRole('region',{name:'Needs you',exact:true}).getByRole('button',{name:'Decision audit',exact:true}).click();
  await expect(title('Decision audit')).toBeVisible();
  await expect(requests).toHaveCount(3);
  await expect(question('Choose report detail').getByText('Your answer is needed',{exact:true})).toBeVisible();
  await expect(question('Choose report title')).toBeVisible();
  await expect(question('Choose optional subtitle')).toBeVisible();
 });
 await step('Allow the first request: it leaves the chat',async()=>{
  await expect(log.getByText('native-allow',{exact:true})).toBeVisible();
  await log.getByRole('button',{name:'Allow',exact:true}).first().click();
  await expect(log.getByText('native-allow',{exact:true})).toBeHidden();
  await expect(requests).toHaveCount(2);
 });
 await step('Deny the second request: it leaves the chat',async()=>{
  await expect(log.getByText('native-deny',{exact:true})).toBeVisible();
  await log.getByRole('button',{name:'Deny',exact:true}).first().click();
  await expect(log.getByText('native-deny',{exact:true})).toBeHidden();
  await expect(requests).toHaveCount(1);
 });
 await step('Read what the configuration change covers, then allow it with a note',async()=>{
  await expect(log.getByText('Allow configuration changes?',{exact:true})).toBeVisible();
  await log.getByRole('button',{name:'Review current scope',exact:true}).click();
  const scope=log.getByRole('region',{name:'Current configuration scope',exact:true});
  await expect(scope).toBeVisible();
  await scope.getByRole('button',{name:'Close scope review',exact:true}).click();
  await expect(scope).toBeHidden();
  await log.getByRole('textbox',{name:'Note to Amplifier (optional)',exact:true}).click();
  await page.keyboard.type('Only for this report');
  await log.getByRole('button',{name:'Allow',exact:true}).click();
  await expect(requests).toHaveCount(0);
  await expect(mine('Only for this report')).toHaveCount(1);
  await expect(history).toBeVisible();
 });
 await step('Answer the question that has a choice: the answer is in the chat',async()=>{
  await question('Choose report detail').getByRole('button',{name:'Full report',exact:true}).click();
  await expect(question('Choose report detail')).toHaveCount(0);
  await expect(mine('Answer to “Choose report detail”: Full report')).toHaveCount(1);
 });
 await step('Answer the next question in your own words and send it with Enter',async()=>{
  const own=question('Choose report title');
  await own.getByRole('textbox',{name:/^Your answer: Choose report title/}).click();
  await page.keyboard.type('Quarterly findings');
  await expect(own.getByRole('button',{name:'Submit answer',exact:true})).toBeEnabled();
  await page.keyboard.press('Enter');
  await expect(own).toHaveCount(0);
  await expect(mine('Answer to “Choose report title”: Quarterly findings')).toHaveCount(1);
 });
 await step('Skip the optional question: it leaves the chat',async()=>{
  await question('Choose optional subtitle').getByRole('button',{name:'Skip question',exact:true}).click();
  await expect(question('Choose optional subtitle')).toHaveCount(0);
 });
 await step('Look up the permissions history: the allowed change is kept with the note',async()=>{
  await history.click();
  const canvas=page.getByRole('complementary',{name:'Canvas',exact:true});
  // The history opens as a disclosure in Chat overview, expanded and focused.
  const section=canvas.locator('details[data-overview-section="permissions"]');
  await expect(section).toHaveAttribute('open','');
  await expect(section.locator(':scope > summary')).toContainText('Permissions history');
  await expect(section.locator(':scope > summary')).toContainText('1 recorded decision');
  await expect(section.locator(':scope > summary')).toBeFocused();
  await expect(canvas.getByText('Permission allowed',{exact:true})).toBeVisible();
  await expect(canvas.getByText('Note: Only for this report',{exact:true})).toBeVisible();
  await banner.getByRole('button',{name:'Hide canvas',exact:true}).click();
  await expect(canvas).toBeHidden();
 });
 // The card names the first thing that waits in the chat. Only the older answer is left.
 await step('Go Home: no approval or answer is requested any more',async()=>{
  await banner.getByRole('button',{name:'Home',exact:true}).click();
  await expect(needs.getByRole('button',{name:'Decision audit See what needs you',exact:true})).toBeVisible();
  await expect(needs.getByText('Check answer delivery',{exact:true})).toBeVisible();
 });
 await step('Return to the chat and reload: nothing is asked again, the answers are kept, no error is shown',async()=>{
  await needs.getByRole('button',{name:'Decision audit See what needs you',exact:true}).click();
  await expect(title('Decision audit')).toBeVisible();
  await page.reload();
  await expect(title('Decision audit')).toBeVisible();
  // The history link and the older answer show that requests and questions are on screen again.
  await expect(history).toBeVisible();
  await expect(question('Previously saved answer')).toBeVisible();
  await expect(requests).toHaveCount(0);
  await expect(question('Choose report detail')).toHaveCount(0);
  await expect(question('Choose report title')).toHaveCount(0);
  await expect(question('Choose optional subtitle')).toHaveCount(0);
  await expect(mine('Only for this report')).toHaveCount(1);
  await expect(mine('Answer to “Choose report detail”: Full report')).toHaveCount(1);
  await expect(mine('Answer to “Choose report title”: Quarterly findings')).toHaveCount(1);
  await expect(log.getByRole('alert')).toHaveCount(0);
 });
});
