import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import ts from "typescript";

const source = readFileSync(new URL("../src/app/admin/convoflow/model.ts", import.meta.url), "utf8");
const model = {};
new Function("exports", "require", ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 } }).outputText)(
  model, () => ({ isRow: value => typeof value === "object" && value !== null }),
);
const { connectionBlocker, nodeOutputs } = model;

const step = (kind, id = kind, settings = {}) => ({ id, kind, x: 0, y: 0, ...settings });
const edge = (source, target, branch = null) => ({ source, target, branch });
const graph = (nodes, edges = []) => ({ version: 1, nodes, edges });
const code = (flow, from, to, branch = null) => connectionBlocker(flow, from, to, branch)?.code ?? null;

// An independent copy of the rules. Actions may share an output with each other and with the next node.
function previousCanConnect(graph, connection) {
  const source = graph.nodes.find(item => item.id === connection.source);
  const target = graph.nodes.find(item => item.id === connection.target);
  if (!source || !target || source.id === target.id) return false;
  if (graph.edges.some(edge => edge.target === target.id)) return false;
  if (target.kind === "action") return source.kind === "summary" ? connection.sourceHandle === "success"
    : ["semantic", "choice", "condition"].includes(source.kind) && nodeOutputs(source).includes(connection.sourceHandle);
  if (graph.edges.some(edge => edge.source === source.id && edge.branch === connection.sourceHandle
    && graph.nodes.find(node => node.id === edge.target).kind !== "action")) return false;
  if (target.kind === "artifacts") return source.kind === "summary" && connection.sourceHandle === "artifacts";
  if (source.kind === "summary" || source.kind === "action" || source.kind === "artifacts") return false;
  const branches = nodeOutputs(source);
  if (branches) {
    if (!nodeOutputs(target) || !connection.sourceHandle || !branches.includes(connection.sourceHandle)) return false;
    const reachable = new Set([target.id]);
    for (let i = 0; i < graph.nodes.length; i++) {
      for (const edge of graph.edges) if (reachable.has(edge.source)) reachable.add(edge.target);
    }
    return !reachable.has(source.id);
  }
  switch (source.kind) {
    case "manual": return target.kind === "source";
    case "source": return target.kind === "window";
    case "window": return target.kind === "keyword" || (!graph.nodes.some(node => node.kind === "keyword") && Boolean(nodeOutputs(target)));
    case "keyword": return Boolean(nodeOutputs(target));
  }
  return false;
}

test("blockers accept exactly the connections the rules allow", () => {
  const kinds = ["manual", "source", "window", "keyword", "semantic", "choice", "condition", "summary", "action", "artifacts"];
  let seed = 7;
  const random = () => (seed = (seed * 1103515245 + 12345) % 2 ** 31) / 2 ** 31;
  let checked = 0;
  for (let round = 0; round < 300; round++) {
    const nodes = kinds.filter(() => random() < 0.7).map(kind => step(kind, kind, { decision: null, conditions: null }));
    nodes.push(step("condition", "condition-2", { conditions: null }));
    const edges = [];
    for (let i = 0; i < nodes.length; i++) {
      if (random() < 0.4) {
        const from = nodes[Math.floor(random() * nodes.length)];
        const to = nodes[Math.floor(random() * nodes.length)];
        const handles = nodeOutputs(from);
        edges.push(edge(from.id, to.id, handles?.length ? handles[Math.floor(random() * handles.length)] : null));
      }
    }
    const flow = graph(nodes, edges);
    for (const from of nodes) for (const to of nodes) {
      for (const branch of [null, ...(nodeOutputs(from) ?? [])]) {
        assert.equal(connectionBlocker(flow, from.id, to.id, branch) === null, previousCanConnect(flow, { source: from.id, target: to.id, sourceHandle: branch }),
          `${from.id}:${branch} -> ${to.id} in ${JSON.stringify(edges)}`);
        checked++;
      }
    }
  }
  assert.ok(checked > 10000);
});

test("each rejected connection names the rule that blocks it", () => {
  const flow = graph(
    [step("manual"), step("source"), step("window"), step("keyword"), step("semantic"), step("condition"), step("summary"), step("action"), step("artifacts")],
    [edge("manual", "source"), edge("semantic", "condition", "match")],
  );
  assert.equal(code(flow, "summary", "summary"), "self");
  assert.equal(code(flow, "source", "manual"), "manual_input");
  assert.equal(code(flow, "action", "semantic"), "terminal");
  assert.equal(code(flow, "keyword", "condition"), "target_has_input");
  assert.equal(code(flow, "semantic", "summary", "match"), "branch_used");
  assert.equal(code(flow, "summary", "action", "artifacts"), "action_input");
  assert.equal(code(flow, "keyword", "artifacts"), "artifacts_input");
  assert.equal(code(flow, "summary", "semantic", "success"), "summary_output");
  assert.equal(code(flow, "condition", "semantic", "true"), "cycle");
  assert.equal(code(flow, "window", "semantic"), "keyword_first");
  assert.deepEqual(connectionBlocker(flow, "source", "keyword", null), { code: "order", expected: ["window"] });
  assert.equal(code(flow, "summary", "action", "success"), null);
  assert.equal(code(flow, "summary", "artifacts", "artifacts"), null);
});

test("run processing status is distinct from delivery and missing status is never green", () => {
  const run = { id: 1, revision: 1, matched_count: 1, at: "", start_at: "", channel: "LINE", messages: [] };
  const en = (_, english) => english;
  const th = thai => thai;
  assert.equal(model.parseRun(run).status, "unknown");
  for (const [status, label] of Object.entries({
    failed: "Failed", no_match: "No match", no_data: "No data", partial: "Partial",
    unconfirmed: "Delivery unconfirmed", delivery_failed: "Delivery failed", unknown: "Unknown status",
  })) {
    assert.equal(model.parseRun({ ...run, status }).status, status);
    assert.equal(model.runLabel(status, en), label);
    assert.match(model.runLabel(status, th), /[ก-ฮ]/);
    assert.notEqual(model.runTone(status), model.runTone("succeeded"));
  }
});

test("AI coverage accounts for every incomplete message independently of preview size", () => {
  const coverage = { total: 10000, incomplete: 9994, reasons: { context: 994, budget: 9000 } };
  const run = { id: 1, revision: 1, matched_count: 10000, at: "", start_at: "", channel: "LINE", messages: [],
    logic: [{ node_id: "ask", kind: "semantic", skipped: false, branches: [], coverage }] };
  const result = model.parseRun(run).logic[0].coverage;
  assert.equal(result.incomplete, 9994);
  assert.equal(result.reasons[1].count, 9000);
  coverage.incomplete = 9995;
  assert.throws(() => model.parseRun(run), /breakdown/);
  delete run.logic[0].coverage;
  assert.equal(model.parseRun(run).logic[0].coverage, null);
});

test("scheduled job statuses distinguish expired leases, retries and manual review", () => {
  assert.equal(model.jobStatus("running", true), "lease_expired");
  assert.equal(model.jobStatus("running", undefined), "running");
  assert.equal(model.jobStatus("succeeded", true), "succeeded");
  assert.equal(model.runLabel("retrying", th => th), "รอลองใหม่");
  assert.equal(model.runLabel("dead_letter", (_, en) => en), "Needs review");
  assert.equal(model.runTone("lease_expired"), "text-danger");
});

test("missed slot settings preserve supported policies and keep legacy schedules on skip", () => {
  for (const value of ["backfill", "run_once", "coalesce", "skip"]) assert.equal(model.missedPolicy(value), value);
  assert.equal(model.missedPolicy(undefined), "skip");
  assert.equal(model.missedPolicy("unknown"), "skip");
  const at = "2026-11-27T01:00:00Z";
  const target = "2026-11-28T01:00:00Z";
  const rows = model.scheduleRows([{ id: 3, at, status: "merged", merged_into_at: target },
    { id: 4, at: target, status: "running", lease_expired: true }, null]);
  assert.equal(rows.length, 2);
  assert.equal(rows[0].mergedInto, target);
  assert.equal(model.runLabel(rows[0].status, th => th), "รวมรอบ");
  assert.equal(rows[1].status, "lease_expired");
});

test("worker health requires a valid heartbeat for healthy status", () => {
  const state = { status: "missing", required: true, oldest_at: "2026-12-13T01:00:00Z", last_seen_at: null };
  assert.equal(model.parseHealth(state).oldest, state.oldest_at);
  assert.throws(() => model.parseHealth({ ...state, status: "healthy" }));
  assert.equal(model.parseHealth({ ...state, status: "stale", last_seen_at: state.oldest_at }).status, "stale");
  assert.throws(() => model.parseHealth({ ...state, status: "unknown" }));
});

test("audit preserves execution references and discards extra fields", () => {
  const event = { id: 4, revision: 2, stage: "delivery", status: "sent", at: "2026-12-13T01:00:00Z",
    actor_id: 3, run_id: 7, job_id: 8, token: "private" };
  const [row] = model.parseAudit({ more: false, events: [event] }).events;
  assert.deepEqual([row.job, row.run, row.actor, row.revision], [8, 7, 3, 2]);
  assert.equal(row.token, undefined);
  assert.equal(model.runLabel(row.status, th => th), "ส่งแล้ว");
  assert.equal(model.runTone("rejected"), "text-danger");
});

test("outstanding reviews survive newer successes and stalls differ from a lost worker", () => {
  const at = "2026-12-13T01:00:00Z";
  const workflow = model.parseWorkflow({ id: 2, revision: 1, name: "test", definition: graph([]),
    activity: { last_job: { status: "succeeded", at }, review_count: 3 } });
  assert.equal(workflow.activity.lastJob.status, "succeeded");
  assert.equal(workflow.activity.reviewCount, 3);
  assert.equal(model.jobStatus("running", false, true), "stalled");
  assert.equal(model.jobStatus("running", true, true), "lease_expired");
  assert.equal(model.parseHealth({ required: true, status: "stalled", oldest_at: at, last_seen_at: at }).status, "stalled");
  assert.equal(model.runLabel("acknowledged", th => th), "ตรวจแล้ว");
});

test("large branches use exact counts independently of the evidence preview", () => {
  const run = model.parseRun({ id: 1, revision: 1, matched_count: 1000000, messages: [], channel: "LINE",
    at: "now", start_at: "then", logic: [{ node_id: "if", kind: "condition", skipped: false,
      branches: [{ key: "true", selected: true, room_count: 2, message_count: 1000000, message_ids: [1, 2] }] }] });
  assert.equal(run.logic[0].branches[0].count, 1000000);
  assert.deepEqual(run.logic[0].branches[0].ids, [1, 2]);
});

test("scope and calendar survive editing and legacy conditions remain dataset-wide", () => {
  const definition = graph([step("window", "w", {days:1}), step("condition", "c", {minimum:1})]);
  const parse = () => model.parseWorkflow({id:1, name:"Report", revision:1, definition}).definition.nodes;
  const [time, legacy] = parse();
  assert.equal(legacy.scope, "dataset");
  assert.equal(time.period, "rolling");
  Object.assign(definition.nodes[0], {period:"yesterday", timezone:"Asia/Bangkok"});
  Object.assign(definition.nodes[1], {scope:"message", conditions:{operator:"switch",rules:[
    {kind:"compare", field:"sender", op:"eq", value:"ai", negate:true}, {kind:"count",minimum:3},
  ]}});
  const [calendar, condition] = parse();
  assert.equal(calendar.period, "yesterday");
  assert.equal(condition.scope, "message");
  assert.deepEqual(nodeOutputs(condition), ["case_1","case_2","default"]);
  assert.equal(condition.conditions.rules[0].negate, true);
  definition.nodes[1].scope = "unknown";
  assert.throws(parse);
});

test("Merge accepts two paths and only reports feed destinations", () => {
  const nodes = ["split","merge","loop","table","action","artifacts","stop"].map(kind => model.newStep(kind));
  const flow = graph(nodes, [edge("split","merge","customer")]);
  assert.equal(connectionBlocker(flow,"split","merge","reply"),null);
  assert.equal(connectionBlocker(flow,"merge","table","done"),null);
  assert.equal(connectionBlocker(flow,"table","action","success"),null);
  assert.equal(connectionBlocker(flow,"table","artifacts","artifacts"),null);
  assert.ok(connectionBlocker(flow,"table","loop","success"));
  assert.ok(connectionBlocker(flow,"stop","merge",null));
  assert.ok(connectionBlocker(flow,"merge","split","done"));
  const saved = model.parseWorkflow({id:1,name:"Report",revision:1,definition:flow});
  assert.deepEqual(saved.definition, flow);
});

test("business extraction round trips typed tasks and separates model outcomes from delivery", () => {
  const extract = model.newStep("extract");
  const flow = graph([extract, model.newStep("table"), model.newStep("action")]);
  const parse = () => model.parseWorkflow({id:1,name:"Approval",revision:1,definition:flow});
  assert.equal(extract.task, "order");
  assert.deepEqual(nodeOutputs(extract), ["valid","uncertain","invalid","unavailable"]);
  for (const task of model.extractionTasks) {
    extract.task = task;
    assert.deepEqual(parse().definition,flow);
  }
  assert.equal(connectionBlocker(flow,"extract","table","valid"),null);
  assert.equal(connectionBlocker(flow,"extract","action","valid"),null);
  extract.task = "unknown";
  assert.throws(parse);
});

test("order conditions and decimal sales reports retain approval units", () => {
  const condition = {...model.newStep("condition"),scope:"order",conditions:{operator:"all",rules:[
    {kind:"compare",field:"order_amount",op:"ge",value:"0.01",negate:false},
    {kind:"compare",field:"currency",op:"eq",value:"USD",negate:false},
  ]}};
  const table = {...model.newStep("table"),metric:"sum",field:"order_amount",group_by:"sku"};
  const flow = graph([condition,table],[edge("condition","table","true")]);
  const saved = model.parseWorkflow({id:1,name:"Orders",revision:1,definition:flow});
  assert.equal(saved.definition.nodes[0].scope,"order");
  assert.deepEqual(saved.definition.nodes[1],table);
  const result = model.parseRun({id:2,revision:1,at:"2026-11-26",start_at:"2026-11-25",matched_count:1,
    channel:"Sales",unit:"order",messages:[],logic:[{node_id:"table",kind:"table",skipped:false,branches:[],
    summary:{status:"ready",limited:false,points:[],rows:[{group:"line:1 · A · USD",value:"-0.30"}],
    metric:"sum",field:"order_amount"}}]});
  assert.equal(result.orders,true);
  assert.equal(result.logic[0].summary.rows[0].value,"-0.30");
});

test("one report feeds several destinations and a branch feeds alerts beside its next node", () => {
  const nodes = ["window", "condition", "summary", "action"].map(kind => model.newStep(kind));
  nodes.push(model.newStep("action", nodes));
  assert.equal(nodes.at(-1).id, "action-2");
  const flow = graph(nodes, [edge("window", "condition"), edge("condition", "summary", "true"), edge("summary", "action", "success")]);
  assert.equal(code(flow, "summary", "action-2", "success"), null);
  assert.equal(code(flow, "condition", "action-2", "true"), null);
  assert.equal(code(flow, "window", "action-2"), "action_input");
  assert.equal(code(flow, "condition", "action", "true"), "target_has_input");
  const alert = { ...flow, edges: [...flow.edges, edge("condition", "action-2", "false")] };
  assert.equal(model.isAlert(alert, "action-2"), true);
  assert.equal(model.isAlert(alert, "action"), false);
  alert.nodes.push(model.newStep("semantic"));
  assert.equal(code(alert, "condition", "semantic", "false"), null);
});

test("delivery labels never turn an accepted request into a read one", () => {
  const label = status => model.runLabel(status, (_, en) => en);
  assert.equal(label("accepted"), "Accepted by the destination");
  assert.equal(label("delivered"), "Delivered");
  assert.equal(label("read"), "Read");
  assert.notEqual(model.runTone("retryable"), model.runTone("accepted"));
});
