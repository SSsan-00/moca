const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

let tick;
const baseURI = "https://demo.invalid/progress-demo.html";
const context = vm.createContext({
  window: {}, location: {href: baseURI}, document: {baseURI}, URL, Headers, Response,
  structuredClone, setInterval: callback => { tick = callback; },
});
function load(name) {
  vm.runInContext(fs.readFileSync(path.join(process.argv[2], name), "utf8"), context);
}
load("dashboard_runs_demo.js");
const units = ["注文履歴", "顧客詳細", "売上集計", "在庫照会", "請求一覧", "入金照合", "商品検索", "取引先一覧"];
let junie = {model: "sonnet", effort: "high"};
const demo = context.createDemoRuns("orders", () => units, () => {}, () => junie);
const active = data => data.runs.filter(run => !run.ready && !run.queued);
const queued = data => data.runs.filter(run => run.queued).sort((a, b) => a.queue_position - b.queue_position);

(async () => {
  let data = await demo.read();
  assert.equal(data.parallel_limit, 5);
  assert.equal(active(data).length, 5);
  assert.deepEqual(queued(data).map(run => run.run_id), ["demo-payments"]);
  await assert.rejects(demo.execute("hide-run", {run_id: "orders"}));
  await assert.rejects(demo.execute("hide-run", {run_id: "demo-payments"}));
  await demo.execute("run", {unit_ids: ["商品検索", "取引先一覧"]});
  const waiting = queued(await demo.read()).map(run => run.run_id);
  assert.equal(waiting.length, 3);
  await demo.execute("cancel-queued", {run_id: "demo-payments"});
  await demo.execute("hide-run", {run_id: "demo-payments"});
  assert(!(await demo.read()).runs.some(run => run.run_id === "demo-payments"));
  await demo.execute("stop", {run_id: "orders"});
  data = await demo.read();
  assert.equal(active(data).length, 5);
  assert(active(data).some(run => run.run_id === waiting[1]));
  await demo.execute("resume-run", {run_id: "orders"});
  junie = {model: "opus", effort: "low"};
  const resumed = (await demo.read()).runs.find(run => run.run_id === "orders");
  assert.equal(resumed.junie_model, "sonnet");
  assert.equal(resumed.junie_effort, "high");
  assert.deepEqual(queued(await demo.read()).map(run => run.run_id), [waiting[2], "orders"]);
  await assert.rejects(demo.execute("resume-run", {run_id: "orders"}));
  await demo.execute("stop", {run_id: "demo-customer"});
  assert(active(await demo.read()).some(run => run.run_id === waiting[2]));
  for (let i = 0; i < 70; i++) {
    tick();
    assert(active(await demo.read()).length <= 5);
  }
  assert.equal((await demo.read()).busy, false);
  await demo.execute("run", {unit_id: "商品検索"});
  const created = (await demo.read()).runs.at(-1);
  assert.equal(created.junie_model, "opus");
  assert.equal(created.junie_effort, "low");
  for (let i = 0; i < 29; i++) tick();
  assert.equal((await demo.read()).runs.find(run => run.run_id === created.run_id).status, "checker_succeeded");
  await demo.execute("resume-run", {run_id: "demo-partners", start_stage: "build-through"});
  const states = [];
  for (let index = 0; index < 10; index++) {
    states.push((await demo.read()).runs.find(run => run.run_id === "demo-partners").status);
    tick();
  }
  assert.deepEqual([...new Set(states)], ["building", "checking", "checker_succeeded"]);
  await demo.execute("resume-run", {run_id: "demo-search", start_stage: "checker"});
  states.length = 0;
  for (let index = 0; index < 5; index++) {
    states.push((await demo.read()).runs.find(run => run.run_id === "demo-search").status);
    tick();
  }
  assert.deepEqual([...new Set(states)], ["checking", "checker_succeeded"]);
  const script = (await demo.read()).runs.find(run => run.run_id === "demo-script-recovery");
  await demo.execute("recover-script", {run_id: script.run_id});
  assert.equal((await demo.read()).runs.find(run => run.run_id === script.run_id).status, "script_running");
  tick();
  const retried = (await demo.read()).runs.find(run => run.run_id === script.run_id);
  assert.deepEqual([retried.status, retried.ready, retried.completed_capsules], ["interrupted", true, script.completed_capsules]);
  context.createDemoSettings = () => ({units: () => units, read: () => ({form: {junie}})});
  load("dashboard_demo.js");
  const transport = context.window.harnessDemoTransport;
  const id = script.run_id;
  const recovery = () => transport.fetch("recovery?run_id=" + id).then(response => response.json());
  const before = await recovery();
  assert.equal(before.status, "script_failed");
  assert.equal(before.unknown_script.phase, "before_migration");
  for (const [route, options] of [
    ["resume-plan?run_id=" + id + "&start_stage=migration", {}],
    ["control", {method: "POST", body: JSON.stringify({action: "resume-run", run_id: id})}],
  ]) {
    const response = await transport.fetch(route, options);
    assert.equal(response.status, 400, route);
    assert.match(await response.text(), /実行結果が不明なスクリプト/, route);
    assert.deepEqual(await recovery(), before);
  }
  console.log("Demo: five workers, FIFO resume, cancellation, and completion passed.");
})().catch(error => { console.error(error); process.exitCode = 1; });
