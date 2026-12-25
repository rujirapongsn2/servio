import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import ts from "typescript";

const isRow = value => typeof value === "object" && value !== null;
function load(name, modules) {
  const source = readFileSync(new URL(`../src/app/admin/convoflow/${name}.ts`, import.meta.url), "utf8");
  const exports = {};
  new Function("exports", "require", ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS } }).outputText)(
    exports, path => modules[path] ?? { isRow });
  return exports;
}
const { applyRule, parseTemplates } = load("templates", { "./model": load("model", {}) });

const rule = { enabled: true, timezone: "Asia/Bangkok", weekdays: [0], holidays: [], start: 0, end: 1440, ack: 7, reply: 8, escalate: 60,
  repeat: null, quiet: null, count_ai: true, first: "team", backup: "manager", team: [3], human: ["Human Agent"], complaints: ["ร้องเรียน"],
  vip: ["U1"], high: { THB: "500.00" }, revision: 4 };

test("a rule template adds words and limits without replacing what the owner set", () => {
  const { rule: next, changed } = applyRule(rule, { first: "manager", human: ["human agent", "ขอคุยกับคน"], high: { THB: "10000.00", USD: "300.00" } });
  assert.deepEqual(next.human, ["Human Agent", "ขอคุยกับคน"]);
  assert.deepEqual(next.high, { THB: "500.00", USD: "300.00" });
  assert.deepEqual(changed, ["first", "human", "high"]);
  for (const key of ["enabled", "team", "vip", "ack", "escalate", "complaints", "revision"]) assert.deepEqual(next[key], rule[key]);
  assert.equal(applyRule({ ...rule, enabled: false }, { first: "manager" }).rule.enabled, false);
  assert.deepEqual(applyRule(next, { first: "manager", human: ["ขอคุยกับคน"], high: { USD: "1.00" } }).changed, []);
  assert.deepEqual(applyRule(rule, {}), { rule, changed: [] });
});

const text = { th: "ก", en: "a" };
const card = { id: "T", name: text, trigger: text, result: text, setup: text, failure: text, expected: text,
  sample: [{ minute: 0, sender: "customer", text: "hi" }] };

test("a template that switches anything on is refused", () => {
  const definition = { version: 1, nodes: [{ id: "manual", kind: "manual", x: 0, y: 0 }], edges: [] };
  const workflow = { ...card, kind: "workflow", definition, schedule: { enabled: false, deliver: false, local_time: "08:00" } };
  assert.equal(parseTemplates([workflow])[0].definition.nodes.length, 1);
  for (const broken of [{ schedule: { ...workflow.schedule, enabled: true } }, { schedule: { ...workflow.schedule, deliver: true } }, { definition: {} }]) {
    assert.throws(() => parseTemplates([{ ...workflow, ...broken }]));
  }
  assert.throws(() => parseTemplates([{ ...card, kind: "rule", rule: { enabled: true } }]));
  assert.throws(() => parseTemplates([{ ...card, kind: "rule", rule: { vip: ["someone"] } }]));
});
