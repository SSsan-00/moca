import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";

const html = readFileSync(new URL("../../progress-demo.html", import.meta.url), "utf8");
const start = html.indexOf("function summarizeTokenUsage(");
const end = html.indexOf("function renderTokenUsage(", start);
assert.ok(start >= 0 && end > start);
const nodes = new Map();
const document = {querySelector(selector) {
  if (!nodes.has(selector)) nodes.set(selector, {});
  return nodes.get(selector);
}};
const ctx = vm.createContext({document});
vm.runInContext(html.slice(start, end), ctx);
assert.throws(() => ctx.renderRunTokenSummary({input_tokens: 23, output_tokens: 1}), {name: "TypeError"});
const updates = JSON.parse(readFileSync(0, "utf8"));
assert.equal(updates.length, 2);
for (const [rows, expected] of updates.map((rows, i) => [rows, [23, 87][i]])) {
  ctx.renderRunTokenSummary(rows, true);
  assert.equal(nodes.get("#run-token-counts").hidden, false);
  assert.equal(nodes.get("#run-token-input").textContent, String(expected));
  assert.equal(nodes.get("#run-token-output").textContent, "1");
}
