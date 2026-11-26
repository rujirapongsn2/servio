import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import ts from "typescript";

const source = readFileSync(new URL("../src/app/admin/convoflow/readiness.ts", import.meta.url), "utf8");
const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2017 } });
const exported = {};
new Function("exports", outputText)(exported);
const { workflowIssues } = exported;

const step = (kind, settings = {}) => ({ id: kind, kind, x: 0, y: 0, ...settings });
const edge = (source, target, branch = null) => ({ source, target, branch });
const valid = () => ({
  version: 1,
  nodes: [step("manual"), step("source", { channel_id: 2, thread_id: null }), step("window", { days: 1 })],
  edges: [edge("manual", "source"), edge("source", "window")],
});

test("empty keyword filtering permits a connected workflow", () => {
  const flow = valid();
  flow.nodes.push(step("keyword", { words: [] }));
  flow.edges.push(edge("window", "keyword"));
  assert.deepEqual(workflowIssues(flow), []);
});

test("reports where to connect a disconnected filter and select a source", () => {
  const flow = valid();
  flow.nodes[1].channel_id = null;
  flow.nodes.push(step("keyword", { words: ["test"] }));
  assert.deepEqual(workflowIssues(flow), [
    { code: "connect", kind: "keyword", nodeId: "keyword", from: "window" },
    { code: "channel", kind: "source", nodeId: "source" },
  ]);
});

test("a connected export still needs at least one file format", () => {
  const flow = valid();
  flow.nodes.push(step("summary"), step("artifacts", { formats: [] }));
  flow.edges.push(edge("window", "summary"), edge("summary", "artifacts", "artifacts"));
  assert.deepEqual(workflowIssues(flow), [{ code: "formats", kind: "artifacts", nodeId: "artifacts" }]);
});
