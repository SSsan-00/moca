import assert from "node:assert/strict";
import {mkdir, writeFile} from "node:fs/promises";
import {join} from "node:path";
import {pathToFileURL} from "node:url";
import {cdp, evaluate, finishBrowser, navigate, socket, startBrowser, wait}
  from "../../tests/browser/chromium_browser.mjs";

const [, , binary, profile, base, runA, runB] = process.argv;
const lines = Number(process.env.MOCA_EDITOR_PROBE_LINES);
const trial = Number(process.env.MOCA_EDITOR_PROBE_TRIAL);
const traceDir = process.env.MOCA_EDITOR_TRACE_DIR;

function installProbe() {
  const points = window.editorProbe = {streams: [], loads: [], models: []};
  window.EventSource = class extends EventSource {
    constructor(url, options) {
      super(url, options);
      const run = new URL(url, location.href).searchParams.get("run_id");
      this.addEventListener("message", e => points.streams.push({run, t: performance.now(), id: e.lastEventId}), {once: true});
    }
  };
  document.addEventListener("load", e => {
    if (!e.target.src?.endsWith("/monaco/editor.js")) return;
    points.loads.push(performance.now());
    window.monaco.editor.onDidCreateModel(model => {
      const m = /^class Bench(\d+) \{$/.exec(model.getLineContent(1));
      if (m) points.models.push({which: Number(m[1]), t: performance.now()});
    });
  }, true);
}

export async function switchEditor(run, which, expectedLines) {
  performance.setResourceTimingBufferSize(2000);
  const points = window.editorProbe;
  const button = document.querySelector(`#run-rows tr[data-run-id="${run}"] [data-action=open-runeditor]`);
  if (!button) throw new Error("Run has no editor action");
  const host = document.querySelector("#editor-code");
  const start = performance.now();
  button.click();
  const marker = "class Bench" + which + " {";
  let modelSeen;
  while (true) {
    await new Promise(requestAnimationFrame);
    const model = window.monaco?.editor.getEditors().find(e => host.contains(e.getDomNode()))?.getModel();
    if (model?.getLineCount() === expectedLines && model.getLineContent(1) === marker) {
      modelSeen ??= performance.now();
      const visible = host.querySelector(".view-line")?.textContent.replace(/\s/g, "");
      if (visible === marker.replace(/\s/g, "") && !host.hidden) break;
    }
    if (performance.now() - start > 21_000) throw new Error("Selected editor content did not appear");
  }
  const visible = performance.now();
  await new Promise(requestAnimationFrame);
  const end = performance.now();
  const after = t => t >= start && t <= end;
  const offset = t => t == null ? null : t - start;
  const first = points.streams.find(e => e.run === run && after(e.t));
  const resources = performance.getEntriesByType("resource").filter(r => after(r.startTime)).flatMap(r => {
    const path = new URL(r.name).pathname;
    const asset = /\/monaco\/(editor\.js|worker\.js|editor\.css)$/.exec(path)?.[1];
    const kind = asset || (/\/editor$/.test(path) ? "editor-api" : /\/roslyn-diagnostics$/.test(path) ? "diagnostics" : null);
    if (!kind) return [];
    return [{kind, startMs: offset(r.startTime), headersMs: offset(r.responseStart),
      endMs: offset(r.responseEnd), transferBytes: r.transferSize}];
  });
  return {firstSseMs: offset(first?.t), revision: first?.id ?? null,
    assetEvaluatedLoadMs: offset(points.loads.find(after)),
    modelCreatedMs: offset(points.models.find(e => e.which === which && after(e.t))?.t),
    activeModelObservedMs: offset(modelSeen), visibleLineObservedMs: offset(visible),
    nextFrameOpportunityMs: offset(end), resources};
}

async function main() {
  const chrome = await startBrowser(binary, profile);
  let success = false;
  try {
    await cdp("Performance.enable");
    await cdp("Page.addScriptToEvaluateOnNewDocument", {source: "(" + installProbe.toString() + ")()"});
    await navigate("Page.navigate", {url: new URL("?run=" + runA, base).href});
    await wait("connected && document.querySelectorAll('#run-rows tr').length === 5");
    assert.equal(await evaluate("!!window.monaco"), false, "cold phase must start without Monaco");
    const metrics = async () => Object.fromEntries((await cdp("Performance.getMetrics")).metrics.map(m => [m.name, m.value]));
    for (const [kind, run, which] of [["cold-first-open", runB, 2], ["warm-new-model", runA, 1], ["warm-revisit", runB, 2]]) {
      await evaluate("document.querySelector('#tab-runs').click()");
      await wait(`document.querySelector('#run-rows tr[data-run-id="${run}"] [data-action=open-runeditor]')?.disabled === false`);
      const trace = [];
      const eventNames = new Set(["Paint", "Layout", "UpdateLayoutTree", "EvaluateScript", "MajorGC"]);
      // Keep only numeric timing and type. Full Chromium traces can contain URLs or source.
      let finishTrace;
      const drained = new Promise(resolve => { finishTrace = resolve; });
      const handleTrace = ({data}) => {
        const message = JSON.parse(data);
        if (message.method === "Tracing.tracingComplete") finishTrace();
        if (message.method === "Tracing.dataCollected") for (const {name, ts, dur, pid, tid} of message.params.value) {
          if (eventNames.has(name) && Number.isFinite(dur)) trace.push({name, ts, dur, pid, tid});
        }
      };
      if (traceDir) {
        socket.addEventListener("message", handleTrace);
        await cdp("Tracing.start", {categories: "devtools.timeline", transferMode: "ReportEvents"});
      }
      const before = await metrics();
      let data;
      try {
        const result = await cdp("Runtime.evaluate", {
          expression: "(" + switchEditor.toString() + ")(" + JSON.stringify(run) + "," + which + "," + lines + ")",
          returnByValue: true, awaitPromise: true,
        }, 26_000);
        if (result.exceptionDetails) throw new Error(result.exceptionDetails.exception?.description ?? "Editor probe failed");
        data = result.result.value;
      } finally {
        if (traceDir) {
          try {
            await cdp("Tracing.end");
            let timer;
            try {
              await Promise.race([drained, new Promise((_, reject) => {
                timer = setTimeout(() => reject(new Error("Trace drain timed out")), 5000);
              })]);
            } finally { clearTimeout(timer); }
            if (!data || data.visibleLineObservedMs >= 5000) {
              await mkdir(traceDir, {recursive: true});
              await writeFile(join(traceDir, `editor-${lines}-${trial}-${kind}.json`), JSON.stringify(trace));
            }
          } finally { socket.removeEventListener("message", handleTrace); }
        }
      }
      const after = await metrics();
      assert.notEqual(data.firstSseMs, null);
      if (kind === "cold-first-open") assert.notEqual(data.assetEvaluatedLoadMs, null);
      assert.ok(data.resources.some(r => r.kind === "editor-api"));
      console.log(JSON.stringify({kind, lines, trial, traceEnabled: Boolean(traceDir), ...data,
        chromiumLayoutCount: after.LayoutCount - before.LayoutCount,
        chromiumLayoutMs: (after.LayoutDuration - before.LayoutDuration) * 1000,
        chromiumScriptMs: (after.ScriptDuration - before.ScriptDuration) * 1000}));
    }
    success = true;
  } finally {
    await finishBrowser(chrome, success);
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) await main();
