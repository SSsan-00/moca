import assert from "node:assert/strict";
import test from "node:test";
import {runInNewContext} from "node:vm";
import {switchEditor} from "./editor_probe.mjs";

test("stale content and model readiness do not count as visible; reports omit paths and body", async () => {
  let now = 100;
  const read = (correct, stale) => now >= correct ? "class Bench2 {" : stale;
  const model = {getLineCount: () => 1000, getLineContent: () => read(120, "class Bench1 {")};
  const host = {contains: () => true, querySelector: () => ({textContent: read(140, "class Bench1 {")})};
  const performance = {
    now: () => now, setResourceTimingBufferSize() {},
    getEntriesByType: () => ["editor?run_id=unused", "monaco/editor.js", "private"].map(name => ({
      name: "http://localhost/private-prefix/" + name, startTime: 101, responseStart: 103,
      responseEnd: 107, transferSize: 18,
    })),
  };
  const window = {editorProbe: {streams: [{run: "B", t: 108, id: "42"}], loads: [109], models: [{which: 2, t: 119}]},
    monaco: {editor: {getEditors: () => [{getModel: () => model, getDomNode: () => host}]}}};
  const document = {querySelector: s => s === "#editor-code" ? host : {click() {}}};
  const values = await runInNewContext(`(${switchEditor.toString()})("B", 2, 1000)`, {
    performance, window, document, URL, requestAnimationFrame: fn => { now += 10; fn(); },
  });
  assert.equal(values.firstSseMs, 8);
  assert.equal(values.modelCreatedMs, 19);
  assert.equal(values.activeModelObservedMs, 20);
  assert.equal(values.visibleLineObservedMs, 40);
  assert.equal(values.nextFrameOpportunityMs, 50);
  assert.equal(values.resources.length, 2);
  assert.equal(values.resources[0].kind, "editor-api");
  assert.equal(values.resources[0].endMs, 7);
  assert.doesNotMatch(JSON.stringify(values), /unused|private-prefix|class Bench/);
});
