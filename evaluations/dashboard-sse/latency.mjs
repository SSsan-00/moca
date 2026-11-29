import {instrument, observeStream} from "./latency-page.mjs";
import assert from "node:assert/strict";
import {writeFile} from "node:fs/promises";
import {beginPhase, cdp, evaluate, finishBrowser, navigate, reportBrowserFailure, socket,
  startBrowser, wait} from "../../tests/browser/chromium_browser.mjs";

const [, , binary, profile, base, run, , options, output] = process.argv;
const args = JSON.parse(options);

const chrome = await startBrowser(binary, profile);
let success = false;
try {
  beginPhase("Profile opt-in synthetic dashboard");
  await cdp("Performance.enable");
  const runtimeErrors = [];
  socket.addEventListener("message", ({data}) => {
    if (JSON.parse(data).method === "Runtime.exceptionThrown") runtimeErrors.push("exception");
  });
  await cdp("Page.addScriptToEvaluateOnNewDocument", {source: "(" + observeStream.toString() + ")()"});
  await navigate("Page.navigate", {url: new URL("?run=" + run, base).href});
  await wait("connected && snapshot.run_id === " + JSON.stringify(run));
  await evaluate("document.getElementById('tab-" + args.tab + "').click()");
  if (args.tab === "editor") await wait("window.monaco?.editor.getModels().length");
  await evaluate("(" + instrument.toString() + ")(" + Boolean(args.light) + ")");
  const clocks = () => evaluate(`(async () => {
    const pairs = [];
    for (let i = 0; i < 5; i++) {
      const send = performance.now(), serverMs = Number(await (await fetch('bench-clock')).text()) / 1e6;
      const receive = performance.now();
      pairs.push({send, serverMs, receive, offsetLow: serverMs - receive, offsetHigh: serverMs - send});
    }
    return pairs;
  })()`);
  const metrics = async () => Object.fromEntries((await cdp("Performance.getMetrics")).metrics.map(m => [m.name, m.value]));
  const clockBefore = await clocks();
  const trials = [];
  let trace, ended;
  const listener = ({data}) => {
    const message = JSON.parse(data);
    if (message.method === "Tracing.tracingComplete") ended?.();
    if (message.method !== "Tracing.dataCollected" || !trace) return;
    for (const e of message.params.value) {
      if (e.ph !== "X" || !["Paint", "Layout", "UpdateLayoutTree", "RunMicrotasks", "MinorGC", "MajorGC"].includes(e.name)) continue;
      const stat = trace[e.name] ??= {count: 0, ms: 0, maxMs: 0, withStack: 0};
      stat.count++; stat.ms += e.dur / 1000; stat.maxMs = Math.max(stat.maxMs, e.dur / 1000);
      if (e.args?.beginData?.stackTrace?.length) stat.withStack++;
    }
  };
  socket.addEventListener("message", listener);
  const warmups = args.compare_scroll ? 2 : 1;
  const scroll = args.compare_scroll ? ["tail", "history",
    ...Array.from({length: args.trials / 2}, () => ["tail", "history", "history", "tail"]).flat()]
    : Array(args.trials + 1).fill(args.scroll);
  for (const [i, mode] of scroll.entries()) {
    if (args.tab === "progress") await evaluate("activity.scrollTop = " + (mode === "history" ? "0" : "activity.scrollHeight"));
    const before = await metrics();
    if (args.trace) {
      trace = {};
      await cdp("Tracing.start", {categories: "devtools.timeline,v8,disabled-by-default-devtools.timeline.stack",
        transferMode: "ReportEvents"});
    }
    const nodeStart = performance.now();
    const start = 1 + i * args.events;
    const result = await cdp("Runtime.evaluate", {expression: "latency.burst(" + start + "," + args.events
      + "," + JSON.stringify(run) + ")", awaitPromise: true, returnByValue: true}, 30000 + args.events * args.pace_ms);
    if (result.exceptionDetails) throw new Error(result.exceptionDetails.exception?.description ?? result.exceptionDetails.text);
    const row = result.result.value;
    row.scroll = mode;
    row.cdpRoundTrip = performance.now() - nodeStart;
    if (args.trace) {
      const done = new Promise((resolve, reject) => {
        const timeout = setTimeout(() => reject(new Error("Tracing.tracingComplete timeout")), 10000);
        ended = () => { clearTimeout(timeout); resolve(); };
      });
      await cdp("Tracing.end"); await done;
      row.trace = trace; trace = ended = null;
    }
    const after = await metrics();
    for (const key of ["LayoutCount", "RecalcStyleCount", "TaskDuration", "ScriptDuration", "LayoutDuration", "RecalcStyleDuration"]) {
      if (key in before && key in after) (row.cdpDelta ??= {})[key] = after[key] - before[key];
    }
    row.heapBytesAtEnd = after.JSHeapUsedSize;
    const events = row.events;
    assert.deepEqual(row.errors, [], "page reported an exception or a rejected promise");
    assert.deepEqual(runtimeErrors, [], "Chromium reported a page exception");
    assert.ok(events.length && events.every(e => e.run === run && e.operation === "operation-1"));
    assert.equal(events.at(-1).id, row.revision);
    const received = row.messages.filter(message => message.run === run);
    assert.equal(received.at(-1)?.id, row.revision);
    assert.ok(received.every((m, j) => m.id >= row.firstRevision && (!j || m.id > received[j-1].id)),
      "browser message ids must be monotonic and belong to this burst");
    assert.deepEqual(events.map(e => e.id), received.map(m => m.id), "an observed message did not complete the dashboard handler");
    assert.ok(events.every(e => e.sequence === start + e.id - row.firstRevision), "fixture sequence and SSE id differ");
    assert.equal(row.revision - row.firstRevision + 1, args.events);
    row.missing = args.events - received.length;
    if (args.events <= 100) assert.equal(row.missing, 0);
    const at = offset => events.find(e => e.sequence === start + offset - 1);
    if (!row.missing) {
      assert.equal(at(23).usage, start + 22, "token usage must appear on the first usage event");
      assert.equal(at(17).capsule, 4);
      assert.equal(at(39).capsule, 5);
      assert.equal(at(59).stop, true);
      assert.equal(at(60).stop, false);
    }
    assert.equal(events.at(-1).usage, start + 64 * Math.floor((args.events - 1) / 64) + 22);
    assert.equal(events.at(-1).capsule, 5);
    assert.equal(events.at(-1).stop, false);
    assert.ok(row.logLength <= 100 && row.latestInLog, "rendered activity log must retain the latest event");
    if (args.tab === "progress" && mode === "tail") assert.ok(Math.abs(row.tailGap) < 32);
    if (i >= warmups && args.tab === "progress" && mode === "history") assert.ok(row.tailGap >= 32);
    if (i >= warmups) trials.push(row);
  }
  socket.removeEventListener("message", listener);
  const clockAfter = await clocks();
  assert.deepEqual(runtimeErrors, [], "Chromium reported a page exception");
  await writeFile(output.replace(/\.[^./\\]+$/, "") + ".browser.json", JSON.stringify({options: args,
    clockBefore, clockAfter, trials, userAgent: await evaluate("navigator.userAgent")}));
  console.log(JSON.stringify({trials: trials.length, eventsObserved: trials.reduce((n,t)=>n+t.events.length,0),
    missing: trials.reduce((n,t)=>n+t.missing,0)}));
  success = true;
} catch (error) {
  reportBrowserFailure(error); process.exitCode = 1;
} finally { await finishBrowser(chrome, success); }
