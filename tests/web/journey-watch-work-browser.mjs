// Journey: watch work. A person asks Amplifier for something, sees it start
// working, opens the work and watches more steps arrive, reads the result of
// a step that passed and of one that failed, looks at what a delegated worker
// was asked, what it answered and what it did, cancels the response, and
// sends the next message.
// Result a person would name: "I could see what Amplifier did, look into it,
// stop it, and carry on."
// This fixture's runtime answers every message at once and cannot be told by
// a message to use tools. Its scripted work (tool calls, a delegated worker,
// a model call that keeps running) comes through the fixture's control
// address, and it puts the chat's messages in place again with the same
// question that the person typed.
import {runJourney} from './journey.mjs';
import {fileURLToPath} from 'node:url';

await runJourney({name:'watch-work',fixture:'browser_detail_server.py',args:[fileURLToPath(new URL('../../',import.meta.url))],access:'fixture-detail-token'},async({page,base,step,expect,world})=>{
 const box=page.getByRole('textbox',{name:'Message Amplifier',exact:true});
 const title=name=>page.getByRole('banner').getByRole('heading',{name,exact:true});
 const mine=page.getByRole('article',{name:'Your message',exact:true});
 const answers=page.getByRole('article',{name:'Amplifier message',exact:true});
 const cancel=page.getByRole('button',{name:'Cancel response',exact:true});
 // The work of a turn: one line that opens it, then one line for each step.
 const work=page.getByRole('region',{name:'Execution details',exact:true});
 const line=name=>work.getByRole('button',{name});
 const details=page.getByRole('region',{name:'Step details',exact:true});
 const worker=work.getByRole('complementary',{name:'code-reviewer status',exact:true});
 const amplifierDoes=op=>world('POST','/api/fixture/control',{op});

 await step('Open Amplifier and continue a chat',async()=>{
  await page.goto(base);
  await page.locator('.a-adaptive-home').getByRole('button',{name:'Alpha conversation',exact:true}).click();
  await expect(title('Alpha conversation')).toBeVisible();
  await expect(answers).toHaveCount(1);
 });
 await step('Ask Amplifier to inspect the work',async()=>{
  await box.click();
  await page.keyboard.type('Inspect this work');
  await page.keyboard.press('Enter');
  await expect(mine).toContainText('Inspect this work');
  await expect(answers).toHaveCount(2);
  await expect(box).toHaveText('');
 });
 await step('Amplifier starts working on it with tools and a delegated worker: the work line counts the steps',async()=>{
  await amplifierDoes('inspection');
  await expect(mine).toContainText('Inspect this work');
  await expect(line(/^Working\b.*\b1 tool call · 0 model calls/)).toBeVisible();
  await expect(cancel).toBeEnabled();
  await amplifierDoes('inspection-actions');
  await expect(line(/^Working\b.*\b12 tool calls/)).toBeVisible();
 });
 await step('Open the work: its steps are there',async()=>{
  await line(/^Working\b.*\b12 tool calls/).click();
  await expect(line(/^Read · fixture\.read/)).toBeVisible();
  await expect(line(/^Ran · bash python -m pytest/)).toBeVisible();
  await expect(line(/^Edited · apply_patch/)).toBeVisible();
  await expect(line(/^Run · bash python failing_test\.py/)).toBeVisible();
 });
 await step('Amplifier goes on: more steps arrive in the open work',async()=>{
  await amplifierDoes('inspection-previews');
  await expect(line(/^Working\b.*\b26 tool calls/)).toBeVisible();
  await expect(line(/^load_skill search="coordinate-work"/)).toBeVisible();
  await expect(line(/^custom_lookup query="Find the project schedule/)).toBeVisible();
 });
 await step('Open a step that passed: its command and its output are there',async()=>{
  await line(/^Ran · bash python -m pytest/).click();
  await expect(details).toContainText('python -m pytest retirement/test_retire.py -q');
  await expect(details).toContainText('12 passed in 0.21s');
  await details.getByRole('button',{name:'Close step details',exact:true}).click();
  await expect(details).toBeHidden();
 });
 await step('Open the step that failed, with the keyboard: the reason is there',async()=>{
  await line(/^Run · bash python failing_test\.py/).focus();
  await page.keyboard.press('Enter');
  await expect(details).toContainText('AssertionError: expected committed');
  await expect(details).toContainText('Exit 1');
 });
 await step('Look at the delegated worker: what it was asked, what it answered, and its own step',async()=>{
  await expect(work.getByRole('region',{name:'Request',exact:true})).toContainText('Review the retry test');
  await expect(work.getByRole('region',{name:'Reply',exact:true})).toContainText('No findings.');
  await line(/Delegate · code-reviewer/).click();
  await expect(details).toContainText('Delegate · code-reviewer');
  await expect(details).toContainText('git diff --check');
  await expect(details).toContainText('No output');
  await details.getByRole('button',{name:'Close step details',exact:true}).click();
  await expect(details).toBeHidden();
 });
 await step('Cancel the response: the work stops',async()=>{
  await cancel.click();
  await expect(line(/^Stopped\b.*\b26 tool calls/)).toBeVisible();
  await expect(cancel).toBeHidden();
 });
 await step('Send the next message: it is answered',async()=>{
  await box.click();
  await page.keyboard.type('Now tell me what you found');
  await page.getByRole('button',{name:'Send message',exact:true}).click();
  await expect(mine.last()).toContainText('Now tell me what you found');
  await expect(answers.last()).toContainText('Synthetic reply.');
  await expect(box).toHaveText('');
 });
 // A short input and result: the shape that answered with a server error before #2860.
 await step('Open the worker\'s delegation details: its recorded input and result are there',async()=>{
  await worker.getByRole('button',{name:'code-reviewer delegation details',exact:true}).click();
  await expect(worker.getByText('Call: delegate',{exact:true})).toBeVisible();
  await expect(worker).toContainText('"agent": "code-reviewer"');
  await expect(worker).toContainText('"output": "No findings."');
  await expect(worker.getByRole('alert')).toHaveCount(0);
 });
});
