import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import ts from "typescript";

const modelSource = readFileSync(new URL("../src/app/admin/convoflow/model.ts", import.meta.url), "utf8");
const model = {};
new Function("exports", "require", ts.transpileModule(modelSource, { compilerOptions: { module: ts.ModuleKind.CommonJS } }).outputText)(
  model, () => ({ isRow: value => typeof value === "object" && value !== null }),
);
const source = readFileSync(new URL("../src/app/admin/convoflow/readiness.ts", import.meta.url), "utf8");
const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2017 } });
const exported = {};
new Function("exports", "require", outputText)(exported, () => model);
const { workflowIssues } = exported;

const step = (kind, settings = {}) => ({ id: kind, kind, x: 0, y: 0, ...settings });
const edge = (source, target, branch = null) => ({ source, target, branch });
const valid = () => ({
  version: 1,
  nodes: [step("manual"), step("source", { channel_id: 2, thread_id: null }), step("window", { days: 1 })],
  edges: [edge("manual", "source"), edge("source", "window")],
});

test("repeatable nodes get distinct IDs, positions and settings", () => {
  const flow = valid();
  const first = model.newStep("condition", flow.nodes);
  first.minimum = 8;
  flow.nodes.push(first);
  assert.equal(model.canAddStep(flow.nodes, "condition"), true);
  assert.equal(model.canAddStep(flow.nodes, "window"), false);
  const second = model.newStep("condition", flow.nodes);
  assert.equal(second.id, "condition-2");
  assert.equal(second.minimum, 1);
  assert.notEqual(second.y, first.y);
  flow.nodes.push(second);
  flow.edges.push(edge("window", first.id), edge(first.id, second.id, "true"));
  assert.deepEqual(workflowIssues(flow), []);
});

test("a new node sits one column after the furthest earlier stage", () => {
  const flow = { nodes: model.initialDefinition().nodes };
  assert.deepEqual(flow.nodes.map(node => node.x), [0, 205, 410]);
  const condition = model.newStep("condition", flow.nodes);
  assert.equal(condition.x, 615);
  flow.nodes.push(condition);
  assert.equal(model.newStep("summary", flow.nodes).x, 820);
  assert.equal(model.newStep("keyword", flow.nodes).x, 615);
});

test("arranging lays the input tree out by depth and keeps the main path on one row", () => {
  const flow = valid();
  flow.nodes.push(step("condition", { x: 1230, y: 50, minimum: 1, conditions: null }),
    step("summary", { id: "summary", x: 9, y: 9, language: "th", focus: "" }), step("keyword", { x: 3000, y: 900, words: [], match: "any" }));
  flow.edges.push(edge("window", "condition"), edge("condition", "summary", "false"));
  const arranged = model.arrangeSteps(flow, { condition: 110 });
  const at = id => arranged.nodes.find(node => node.id === id);
  assert.deepEqual(["manual", "source", "window", "condition", "summary"].map(id => at(id).x), [0, 205, 410, 615, 820]);
  assert.deepEqual(new Set(["manual", "source", "window", "condition", "summary"].map(id => at(id).y)).size, 1);
  assert.equal(at("keyword").x, 0, "an unconnected node starts its own tree");
  assert.ok(at("keyword").y >= at("condition").y + 110, "it sits below the tallest node of the earlier tree");
});

test("arranging top to bottom stacks depths as rows and keeps the main path in one column", () => {
  const flow = valid();
  flow.nodes.push(step("condition", { minimum: 1, conditions: null }), step("summary", { language: "th", focus: "" }));
  flow.edges.push(edge("window", "condition"), edge("condition", "summary", "false"));
  const arranged = model.arrangeSteps(flow, { condition: 160 }, "down");
  const at = id => arranged.nodes.find(node => node.id === id);
  const path = ["manual", "source", "window", "condition", "summary"];
  assert.equal(new Set(path.map(id => at(id).x)).size, 1);
  const ys = path.map(id => at(id).y);
  assert.deepEqual([...ys].sort((a, b) => a - b), ys);
  assert.ok(at("summary").y - at("condition").y >= 160, "a row clears the tallest card above it");
});

test("a new step clears the measured height of a tall card in its column", () => {
  const flow = { nodes: model.initialDefinition().nodes };
  const choice = model.newStep("choice", flow.nodes);
  flow.nodes.push(choice);
  const next = model.newStep("choice", flow.nodes, { [choice.id]: 300 });
  assert.equal(next.x, choice.x);
  assert.ok(next.y >= choice.y + 300, `${next.y} should start below ${choice.y + 300}`);
});

test("If/Else validates keywords and branch references against its upstream path", () => {
  const flow = valid();
  const before = model.newStep("condition", flow.nodes);
  flow.nodes.push(before);
  const after = model.newStep("condition", flow.nodes);
  after.conditions = { operator: "any", rules: [
    { kind: "keyword", term: "  ", match: "contains" },
    { kind: "branch", node_id: before.id, branch: "missing" },
  ] };
  flow.nodes.push(after);
  flow.edges.push(edge("window", before.id), edge(before.id, after.id, "true"));
  assert.deepEqual(workflowIssues(flow).map(issue => issue.code), ["condition_keyword", "condition_branch"]);
  after.conditions.rules[0].term = "delivery";
  after.conditions.rules[1].branch = "true";
  assert.deepEqual(workflowIssues(flow), []);
  flow.edges.pop();
  assert.deepEqual(workflowIssues(flow).map(issue => issue.code), ["connect", "condition_branch"]);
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

test("Choice validates editable branch names and threshold ranges", () => {
  const flow = valid();
  flow.nodes.push(step("choice", { decision: {
    options: [{ key: "shipping", label: "Shipping" }, { key: "returns", label: " shipping " }],
    min_confidence: 1.2, min_probability: null, min_margin: 0,
  } }));
  flow.edges.push(edge("window", "choice"));
  assert.deepEqual(workflowIssues(flow), [
    { code: "choice_names", kind: "choice", nodeId: "choice" },
    { code: "choice_thresholds", kind: "choice", nodeId: "choice" },
  ]);
  flow.nodes.at(-1).decision.options[1].label = "Returns";
  flow.nodes.at(-1).decision.min_confidence = .8;
  assert.deepEqual(workflowIssues(flow), []);
});

test("step results keep chain counts and logic branch counts apart", () => {
  const progress = { node_id: "n", status: "succeeded", branches: [] };
  const chain = model.parseStepRun({ at: "t", progress, entry: {
    node_id: "window", kind: "window", input_count: 3, room_count: 2, skipped: false, branches: [] } });
  assert.deepEqual(chain.output, { kind: "chain", matched: 3, rooms: 2 });
  const logic = model.parseStepRun({ at: "t", progress, entry: {
    node_id: "condition", kind: "condition", input_count: 2, skipped: false,
    branches: [{ key: "true", selected: true, room_count: 2, message_ids: [3, 1] }] } });
  assert.equal(logic.output.kind, "logic");
  assert.equal(logic.output.logic.inputCount, 2);
  assert.deepEqual(logic.output.logic.branches[0].ids, [3, 1]);
  assert.throws(() => model.parseStepRun({ at: "t", progress, entry: { kind: "window", input_count: 3 } }));
});

test("a Workspace Source round-trips its selection and a selection counts as chosen", () => {
  const base = { id: "source", kind: "source", x: 0, y: 0 };
  const parseSource = node => model.parseWorkflow({ id: 1, name: "n", revision: 1, workspace_id: 11, channel_id: 1,
    definition: { version: 1, nodes: [node], edges: [] } }).definition.nodes[0];
  const rule = { kind: "channel_types", channel_types: ["line", "whatsapp"], membership: "static", pinned: [1, 5] };
  assert.deepEqual(parseSource({ ...base, selection: rule }), { ...base, channel_id: null, thread_id: null, selection: rule });
  const growing = { kind: "workspace", membership: "include_new", pinned: null };
  assert.deepEqual(parseSource({ ...base, selection: growing }).selection, growing);
  const room = parseSource({ ...base, selection: { kind: "rooms", rooms: [{ channel_id: 1, room_id: 11 }] } });
  assert.deepEqual(model.selectedChannel(room), { channelId: 1, roomId: 11 });
  assert.equal(model.selectedChannel(parseSource({ ...base, selection: rule })), null);
  assert.deepEqual(model.channelSelection(1, null), { kind: "accounts", channel_ids: [1] });
  assert.deepEqual(parseSource({ ...base, channel_id: 2, thread_id: null }).selection, null);
  for (const invalid of [{ kind: "accounts", channel_ids: [] }, { kind: "channel_types", channel_types: ["sms"], membership: "static" },
    { kind: "workspace", membership: "sometimes" }]) {
    assert.throws(() => parseSource({ ...base, selection: invalid }), /Invalid Source selection/);
  }
  const flow = valid();
  flow.nodes[1] = { ...base, channel_id: null, thread_id: null, selection: rule };
  assert.deepEqual(workflowIssues(flow), []);
});

test("runs carry LINE, WhatsApp and Web Chat evidence and mark a partial Source by accounts", () => {
  const run = model.parseRun({
    id: 1, revision: 1, matched_count: 3, at: "t", start_at: "s", channel: "OA", status: "partial",
    messages: [
      { id: 9, text: "a", at: "t", room: "A", kind: "user", href: "/admin/convohub?line_channel_id=1&thread_id=12&message_id=9" },
      { id: "whatsapp:1", text: "b", at: "t", room: "Wan", kind: "user", href: "/admin/convohub?whatsapp_channel_id=5&thread_id=11&message_id=1" },
      { id: "web:1", text: "c", at: "t", room: null, kind: "user", href: "/admin/convohub?team_agent_id=7&web_source_id=20&conversation_id=11&message_id=1" },
    ],
    logic: [{ node_id: "source", kind: "source", skipped: false, branches: [], input_count: 1,
      excluded: [{ channel_id: 6, reason: "no_permission" }],
      coverage: { total: 2, incomplete: 1, reasons: { no_permission: 1 }, unit: "accounts" } },
    { node_id: "c", kind: "condition", skipped: false, branches: [{ key: "true", selected: true, room_count: 3, message_ids: [9, "whatsapp:1", "web:1"] }] }],
  });
  assert.deepEqual(run.messages.map(message => message.id), [9, "whatsapp:1", "web:1"]);
  assert.deepEqual(run.logic[0].coverage, { total: 2, incomplete: 1, reasons: [{ reason: "no_permission", count: 1 }], unit: "accounts" });
  assert.deepEqual(run.logic[1].branches[0].ids, [9, "whatsapp:1", "web:1"]);
  const bad = (id, href) => () => model.parseRun({ id: 1, revision: 1, matched_count: 1, at: "t", start_at: "s", channel: "OA",
    messages: [{ id, text: "a", at: "t", room: null, kind: "user", href }] });
  assert.throws(bad("sms:1", "/admin/convohub?line_channel_id=1&thread_id=1&message_id=1"), /Invalid message reference/);
  assert.throws(bad("whatsapp:1", "https://example.com/?whatsapp_channel_id=1"), /Invalid message reference/);
});

test("simulation preserves scoped references without a live integration", () => {
  const flow = valid();
  const refs = [{ id: "email", version: "a".repeat(32) }, { id: "webhook", version: "b".repeat(32) }];
  const action = step("action", { integration_id: null, integration_version: "", simulation: refs });
  flow.nodes.push(step("summary", { language: "th", focus: "" }), action);
  flow.edges.push(edge("window", "summary"), edge("summary", "action", "success"));
  const saved = { id: 1, revision: 1, name: "Fixture", definition: flow };
  const parsed = model.parseWorkflow(saved).definition;
  assert.deepEqual(parsed.nodes.at(-1).simulation, refs);
  assert.deepEqual(workflowIssues(parsed), []);
  action.integration_id = 9;
  assert.throws(() => model.parseWorkflow(saved));
  action.integration_id = null;
  action.simulation = [];
  assert.ok(workflowIssues(flow).some(issue => issue.code === "integration"));
});

test("report settings preserve CSV and executive options across save and reopen", () => {
  const template = {layout:"executive",header:"{workflow}",footer:"v{revision}",logo:true,chart:false};
  const files = step("artifacts",{formats:["csv","pdf","xlsx","md","docx","html"],template});
  const saved = {id:3,revision:1,name:"Fixture",definition:{version:1,nodes:[files],edges:[]}};
  assert.deepEqual(model.parseWorkflow(saved).definition.nodes[0],files);
  files.template = {...template,layout:"unknown"};
  assert.throws(()=>model.parseWorkflow(saved));
  delete files.template;
  assert.deepEqual(model.parseWorkflow(saved).definition.nodes[0],files);
});

test("run history distinguishes live, pending and completed simulations and preserves export limits", () => {
  const entry = { node_id: "out", kind: "action", skipped: false, branches: [] };
  const receipt = { id: "email", status: "accepted", attempts: 2 };
  const run = action => model.parseRun({
    id: 1, revision: 1, matched_count: 1, at: "", start_at: "", channel: "", messages: [],
    logic: [{ ...entry, action: { status: "preview", ...action } },
      { ...entry, kind: "artifacts", node_id: "files", artifacts: {
        status: "partial", files: [], failed: ["pdf"], oversized: ["pdf"], limits: { pdf: "footer" },
      } }],
  }).logic;
  assert.equal(run({})[0].action.simulation, null);
  assert.deepEqual(run({ simulation: [] })[0].action.simulation, []);
  assert.deepEqual(run({ simulation: [receipt] })[0].action.simulation, [receipt]);
  assert.throws(() => run({ simulation: [{ ...receipt, attempts: -1 }] }));
  assert.deepEqual(run({})[1].artifacts.issues, [{ format: "pdf", reason: "footer" }]);
});

test("alerts need a message and attachments need a file from the same report", () => {
  const flow = valid();
  const live = { integration_id: 9, integration_version: "v1" };
  const alert = step("action", live);
  flow.nodes.push(step("condition", { scope: "dataset", minimum: 1, conditions: null }), alert);
  flow.edges.push(edge("window", "condition"), edge("condition", "action", "true"));
  const codes = () => workflowIssues(model.parseWorkflow({ id: 1, revision: 1, name: "Alert", definition: flow }).definition).map(issue => issue.code);
  assert.deepEqual(codes(), ["message"]);
  alert.message = "New complaint";
  assert.deepEqual(codes(), []);
  alert.attachment = "pdf";
  assert.deepEqual(codes(), ["attachment"]);
  flow.nodes.push(step("summary", { language: "th", focus: "" }), step("artifacts", { formats: ["pdf"] }));
  flow.edges = [edge("window", "summary"), edge("summary", "action", "success"), edge("summary", "artifacts", "artifacts")];
  flow.nodes = flow.nodes.filter(node => node.kind !== "condition");
  assert.ok(!codes().includes("attachment"));
  alert.attachment = "exe";
  assert.throws(codes);
});
