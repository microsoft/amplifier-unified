import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import {finishFixture} from './fixture-lifecycle.mjs';

// Run the actual finalization block, without starting the browser/host journey.
const source=readFileSync(new URL('./connectors-browser.mjs',import.meta.url),'utf8');
const marker='// Finalize once, after both browser and fixture cleanup have settled.';
assert.equal(source.split(marker).length,2);
assert.doesNotMatch(source.slice(0,source.indexOf(marker)),/passed:true/);
const AsyncFunction=Object.getPrototypeOf(async()=>{}).constructor;
const finalize=new AsyncFunction('browser','stopFixture','finishFixture','evidence','failure',
  'fixtureError','artifacts','mkdir','writeFile','console',source.split(marker)[1]+'\nreturn report;');

function fixture({close=async()=>{},stop=async()=>{},failure,write}={}) {
  const saved=[],logged=[],closed=[];
  return {saved,logged,closed,run:()=>finalize(
    {close:async()=>{closed.push('browser');await close()}},
    async()=>{closed.push('fixture');await stop()},finishFixture,
    {assertionsPassed:!failure},failure,'','/owned/evidence',async()=>{},
    async(path,data)=>{if(write)await write();saved.push(JSON.parse(data))},
    {log:value=>logged.push(JSON.parse(value)),error:()=>{}})};
}

test('connector passing evidence is emitted only after cleanup completes',async()=>{
  let finish;
  const pending=new Promise(resolve=>{finish=resolve});
  const f=fixture({stop:()=>pending});
  const running=f.run();
  await new Promise(resolve=>setImmediate(resolve));
  assert.deepEqual(f.saved,[]);assert.deepEqual(f.logged,[]);
  finish();
  const report=await running;
  assert.equal(report.assertionsPassed,true);assert.equal(report.cleanupPassed,true);
  assert.equal(report.passed,true);assert.deepEqual(f.closed,['browser','fixture']);
  assert.deepEqual(f.saved,[report]);assert.deepEqual(f.logged,[report]);
});

for(const phase of ['close','stop'])test(`connector ${phase} failure cannot leave passed=true`,async()=>{
  const error=new Error(`${phase} failed`);
  const f=fixture({[phase]:async()=>{throw error}});
  await assert.rejects(f.run(),failure=>failure instanceof AggregateError&&failure.errors[0]===error);
  assert.deepEqual(f.closed,['browser','fixture']);
  assert.equal(f.saved.length,1);assert.equal(f.logged.length,1);
  assert.equal(f.saved[0].assertionsPassed,true);
  assert.equal(f.saved[0].cleanupPassed,false);assert.equal(f.saved[0].passed,false);
  assert.deepEqual(f.logged,f.saved);
});

test('connector retains assertion and cleanup failures as separate evidence',async()=>{
  const original=new Error('original assertion'),cleanup=new Error('cleanup failure');
  const f=fixture({failure:original,stop:async()=>{throw cleanup}});
  await assert.rejects(f.run(),failure=>{
    assert.equal(failure.cause,original);assert.equal(failure.errors[0],original);
    assert.equal(failure.errors[1].errors[0],cleanup);return true;
  });
  assert.equal(f.saved[0].assertionsPassed,false);
  assert.equal(f.saved[0].cleanupPassed,false);assert.equal(f.saved[0].passed,false);
});

test('connector failed assertion stays failed after successful cleanup',async()=>{
  const original=new Error('assertion failed'),f=fixture({failure:original});
  await assert.rejects(f.run(),failure=>failure===original);
  assert.equal(f.saved[0].assertionsPassed,false);
  assert.equal(f.saved[0].cleanupPassed,true);assert.equal(f.saved[0].passed,false);
});

for(const original of [undefined,new Error('assertion failed')])test(
  `connector report-write failure preserves ${original?'original failure':'nonpassing exit'}`,async()=>{
    const writeError=new Error('evidence write failed');
    const f=fixture({failure:original,write:async()=>{throw writeError}});
    await assert.rejects(f.run(),failure=>{
      if(original){assert.equal(failure.cause,original);assert.deepEqual(failure.errors,[original,writeError])}
      else assert.equal(failure,writeError);
      return true;
    });
    assert.deepEqual(f.saved,[]);assert.deepEqual(f.logged,[]);
    assert.deepEqual(f.closed,['browser','fixture']);
  });