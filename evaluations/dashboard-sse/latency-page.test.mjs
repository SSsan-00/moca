import assert from "node:assert/strict";
import test from "node:test";
import vm from "node:vm";
import {instrument} from "./latency-page.mjs";

test("DOM completion, HTTP response and frame opportunities use independent page timestamps", async () => {
  const callbacks = [];
  const context = vm.createContext({setImmediate, callbacks, window: {}, performance: {now: () => time}});
  let time = 0;
  context.advance = n => { time += n; };
  vm.runInContext(`
    const originalParse = JSON.parse, originalStringify = JSON.stringify;
    JSON.parse = (...a) => { advance(2); return originalParse(...a); };
    JSON.stringify = (...a) => { advance(3); return originalStringify(...a); };
    let snapshot = {operation_id:"op"}, dashboardRevision = 41;
    function render(){ advance(4); } function syncActions(){} function renderElapsed(){}
    function renderTokens(){} function addEvent(){} function addActivity(){ appendEvent(); }
    function appendEvent(){ advance(5); }
    function receiveProgress(m) {
      snapshot = JSON.parse(m.data); dashboardRevision = Number(m.lastEventId); JSON.stringify({}); JSON.stringify({});
      render(); addActivity();
    }
    function requestAnimationFrame(f){ callbacks.push(f); }
    const document = {querySelectorAll:()=>[{textContent:"unit-1 001"}],
      querySelector:()=>({childElementCount:1,scrollHeight:110,clientHeight:100,scrollTop:10})};
    async function fetch() {
      receiveProgress({lastEventId:"42",data:'{"run_id":"run","operation_id":"op","activity":{"sequence":1,"message":"PRIVATE"}}'});
      advance(7);
      return {ok:true,json:async()=>({run:42})};
    }
    (${instrument.toString()})(false);
  `, context);
  const burst = vm.runInContext("window.latency.burst(1,1,'run')", context);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(callbacks.length, 1);
  time += 12; callbacks.shift()();
  time += 16; callbacks.shift()();
  const result = await burst;
  const e = result.events[0];
  assert.deepEqual([e.received,e.parse,e.compare,e.render,e.append,e.activity,e.domEnd], [0,2,6,4,5,5,17]);
  assert.deepEqual([e.id,e.operation,result.httpEnd,result.frame,result.latestInLog], [42,"op",24,52,true]);
  assert.equal(JSON.stringify(result).includes("PRIVATE"),false);
});
