import assert from "node:assert/strict";
import test from "node:test";
import {createContext, runInContext} from "node:vm";
import {firstMergedEditorSave, observeEditorReceipts} from "./editor_adoption_browser.mjs";

const base = "class Original {}\n";
const draft = "class PrivateTestSentinel {}\n";
const run = "fixture-run";
const post = {kind: "save", run_id: run, target: "Example.cs", base, content: draft};
const success = () => new Response(JSON.stringify({edit: {status: "queued"}, content_version: "test-version"}));

async function browserProbe(fetch, disabled = false) {
  const context = createContext({fetch, performance, document: {
    getElementById: () => ({disabled, textContent: ""}),
  }});
  context.window = context;
  const evaluate = async expression => runInContext(expression, context);
  const wait = async expression => assert(await evaluate(expression), "test wait did not observe an event");
  const save = (body = post) => evaluate(`fetch("editor", {body: ${JSON.stringify(JSON.stringify(body))}})`);
  await observeEditorReceipts(evaluate);
  return {evaluate, wait, save, run};
}

test("separates a request waiting for headers from a response waiting for its JSON body", async () => {
  let headers, body;
  const response = new Promise(resolve => { headers = resolve; });
  const receipt = new Promise(resolve => { body = resolve; });
  const {evaluate, save} = await browserProbe(() => response);
  const pending = save();
  assert.equal(await evaluate("editorReceipts.attempts[0].phase"), "request");
  headers({status: 200, ok: true, clone: () => ({json: () => receipt})});
  await new Promise(setImmediate);
  assert.equal(await evaluate("editorReceipts.attempts[0].phase"), "headers");
  assert.equal(await evaluate("editorReceipts.saves.length"), 0);
  body({edit: {status: "queued"}, content_version: "v1"});
  await pending;
  assert.equal(await evaluate("editorReceipts.attempts[0].phase"), "receipt");
  assert.equal(await evaluate("editorReceipts.attempts[0].version"), "v1");
});

test("a non-200 or missing POST fails with the phase and controls, but never the draft", async () => {
  const rejected = await browserProbe(() => new Response("secret-response", {status: 409}));
  await assert.rejects(firstMergedEditorSave(rejected, () => rejected.save(), {base, draft}), error => {
    assert.match(error.message, /initial editor save HTTP status/);
    assert.match(error.message, /"status":409/);
    assert(!error.message.includes("secret-response") && !error.message.includes(draft.trim()));
    return true;
  });
  const disabled = await browserProbe(() => { throw new Error("must not fetch"); }, true);
  await assert.rejects(firstMergedEditorSave(disabled, async () => {}, {base, draft}), error => {
    assert.match(error.message, /"disabled":true/);
    assert.match(error.message, /"attempts":\[\]/);
    return true;
  });
});

test("a 200 cannot pass for a different target, wrong base, or an unqueued edit", async () => {
  const matching = await browserProbe(success);
  assert.equal((await firstMergedEditorSave(matching, () => matching.save(), {base, draft})).status, 200);
  for (const [request, fetch, reason] of [
    [{...post, target: "Other.cs"}, success, /another Run or target/],
    [{...post, base: "older source"}, success, /wrong base or draft/],
    [post, () => new Response("{}"), /did not queue/],
  ]) {
    const probe = await browserProbe(fetch);
    await assert.rejects(firstMergedEditorSave(probe, () => probe.save(request), {base, draft}), reason);
  }
});

test("intentional response loss still records a real 200 separately from delivery", async () => {
  const {evaluate, save} = await browserProbe(success);
  await evaluate("editorReceipts.dropResponse = true");
  await assert.rejects(save(), /fixture dropped successful editor response/);
  assert.equal(await evaluate("editorReceipts.saves[0].status"), 200);
  assert.equal(await evaluate("editorReceipts.attempts[0].phase"), "fixture-dropped");
});

test("a held real response is not observed or delivered until the receipt gate is released", async () => {
  const {evaluate, save} = await browserProbe(success);
  await evaluate("void (editorReceipts.receiptGate = new Promise(resolve => { editorReceipts.releaseReceipt = resolve; }))");
  const pending = save();
  await new Promise(setImmediate);
  assert.equal(await evaluate("editorReceipts.attempts[0].phase"), "headers");
  assert.equal(await evaluate("editorReceipts.saves.length"), 0);
  await evaluate("editorReceipts.releaseReceipt()");
  assert.equal((await pending).status, 200);
  assert.equal(await evaluate("editorReceipts.attempts[0].phase"), "receipt");
});

test("a receipt succeeds independently of a failed paint wait, recording both SSE states", async () => {
  const probe = await browserProbe(success);
  await probe.evaluate('snapshot = {run_id: "fixture-run", ready: true}; dashboardRevision = 4; connected = true');
  await assert.rejects(firstMergedEditorSave(probe, () => probe.save(), {
    base, draft, async waitForPaint() {
      await probe.evaluate('snapshot.ready = false; dashboardRevision = 5');
      await probe.wait("false");
    },
  }), error => {
    const detail = JSON.parse(error.message.split("Initial editor save: ")[1]);
    assert.equal(detail.phase, "wait-paint");
    assert.deepEqual(detail.before.sse, {run, ready: true, revision: 4, connected: true});
    assert.deepEqual(detail.controls.sse, {run, ready: false, revision: 5, connected: true});
    assert.equal(detail.attempts[0].phase, "receipt");
    assert.equal(detail.attempts[0].status, 200);
    assert(!error.message.includes(draft.trim()));
    return true;
  });
});
