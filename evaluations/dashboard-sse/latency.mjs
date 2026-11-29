import {instrument} from "./latency-page.mjs";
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
  for (let i = 0; i <= args.trials; i++) {
    if (args.tab === "progress") await evaluate("activity.scrollTop = " + (args.scroll === "history" ? "0" : "activity.scrollHeight"));
    const before = await metrics();
    if (args.trace) {
      trace = {};
      await cdp("Tracing.start", {categories: "devtools.timeline,v8,disabled-by-default-devtools.timeline.stack",
        transferMode: "ReportEvents"});
    }
    const nodeStart = performance.now();
    const result = await cdp("Runtime.evaluate", {expression: "latency.burst(" + (1 + i * args.events) + "," + args.events
      + "," + JSON.stringify(run) + ")", awaitPromise: true, returnByValue: true}, 30000 + args.events * args.pace_ms);
    if (result.exceptionDetails) throw new Error(result.exceptionDetails.exception?.description ?? result.exceptionDetails.text);
    const row = result.result.value;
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
    assert.ok(events.length && events.every(e => e.run === run && e.operation === "operation-1"));
    assert.equal(events.at(-1).id, row.revision);
    assert.ok(events.every((e, j) => !j || (e.id > events[j-1].id && e.sequence > events[j-1].sequence)));
    row.missing = args.events - events.length;
    if (args.events <= 100) assert.equal(row.missing, 0);
    assert.ok(row.logLength <= 100 && row.latestInLog, "rendered activity log must retain the latest event");
    if (args.tab === "progress" && args.scroll === "tail") assert.ok(Math.abs(row.tailGap) < 32);
    if (i > 0 && args.tab === "progress" && args.scroll === "history") assert.ok(row.tailGap >= 32);
    if (i > 0) trials.push(row);
  }
  socket.removeEventListener("message", listener);
  const clockAfter = await clocks();
  await writeFile(output.replace(/\.[^./\\]+$/, "") + ".browser.json", JSON.stringify({options: args,
    clockBefore, clockAfter, trials, userAgent: await evaluate("navigator.userAgent")}));
  console.log(JSON.stringify({trials: trials.length, eventsObserved: trials.reduce((n,t)=>n+t.events.length,0),
    missing: trials.reduce((n,t)=>n+t.missing,0)}));
  success = true;
} catch (error) {
  reportBrowserFailure(error); process.exitCode = 1;
} finally { await finishBrowser(chrome, success); }
