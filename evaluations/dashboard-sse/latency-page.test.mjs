import assert from "node:assert/strict";
import test from "node:test";
import vm from "node:vm";
import {instrument, observeStream} from "./latency-page.mjs";

test("DOM completion, HTTP response and frame opportunities use independent page timestamps", async () => {
  const callbacks = [];
  const context = vm.createContext({setImmediate, callbacks, URL, location: {href: "http://localhost/"},
    window: {addEventListener() {}, EventSource: class {
      addEventListener(_name, handler) { this.message = handler; }
    }}, performance: {now: () => time}});
  let time = 0;
  context.advance = n => { time += n; };
  vm.runInContext(`
    const originalParse = JSON.parse, originalStringify = JSON.stringify;
    JSON.parse = (...a) => { advance(2); return originalParse(...a); };
    JSON.stringify = (...a) => { advance(3); return originalStringify(...a); };
    let snapshot = {operation_id:"op"}, dashboardRevision = 41;
    (${observeStream.toString()})();
    const stream = new window.EventSource("/events?run_id=run");
    function render(){ advance(4); } function syncActions(){} function renderElapsed(){}
    function renderTokens(){} function addEvent(){} function addActivity(){ appendEvent(); }
    function appendEvent(){ advance(5); }
    function receiveProgress(m) {
      snapshot = JSON.parse(m.data); dashboardRevision = Number(m.lastEventId); JSON.stringify({}); JSON.stringify({});
      if (snapshot.fail) throw new TypeError("fixture handler failure");
      render(); addActivity();
    }
    function requestAnimationFrame(f){ callbacks.push(f); }
    const document = {querySelectorAll:()=>[{textContent:"unit-1 001"}],
      querySelector:()=>({childElementCount:1,scrollHeight:110,clientHeight:100,scrollTop:10})};
    let bad = false;
    async function fetch() {
      const message = {lastEventId: bad ? "43" : "42",
        data: originalStringify({run_id:"run",operation_id:"op",activity:{sequence:bad ? 2 : 1,message:"PRIVATE"},fail:bad})};
      stream.message(message);
      try { receiveProgress(message); } catch {}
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
  assert.equal(result.messages[0].id, e.id);
  assert.equal(result.messages[0].received, e.received);
  assert.equal(JSON.stringify(result).includes("PRIVATE"),false);
  await assert.rejects(vm.runInContext("bad = true; window.latency.burst(2,1,'run')", context), /fixture handler failure/);
  assert.equal(vm.runInContext("window.latencyStream.messages.at(-1).id", context), 43);
  assert.equal(vm.runInContext("window.latency.events.length", context), 0);
  assert.equal(vm.runInContext("window.latencyStream.errors.at(-1)", context), "handler");
});
