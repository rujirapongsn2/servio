import { isRow } from "@/lib/convohub-inbox";

export type StepKind = "manual" | "source" | "window" | "keyword" | "semantic" | "choice" | "condition" | "summary" | "action" | "artifacts";
type StepBase = { id: string; x: number; y: number };
export type Step = StepBase & (
  | { kind: "manual" }
  | { kind: "source"; channel_id: number | null; thread_id: number | null }
  | { kind: "window"; days: 1 | 7 }
  | { kind: "keyword"; words: string[]; match: "any" | "all" }
  | { kind: "semantic"; rule: string }
  | { kind: "choice" }
  | { kind: "condition"; minimum: number }
  | { kind: "summary"; language: "th" | "en"; focus: string }
  | { kind: "action"; integration_id: number | null; integration_version: string }
  | { kind: "artifacts"; formats: ArtifactFormat[] }
);
export type Definition = { version: 1; nodes: Step[]; edges: { source: string; target: string; branch: string | null }[] };
export type Workflow = { id: number; name: string; revision: number; definition: Definition };

export const artifactFormats = ["md", "docx", "pdf", "html", "xlsx"] as const;
export type ArtifactFormat = typeof artifactFormats[number];

function isArtifactFormat(value: unknown): value is ArtifactFormat {
  return artifactFormats.some(format => format === value);
}

function parseArtifactFiles(value: unknown) {
  if (!Array.isArray(value)) throw new Error("Invalid artifact files");
  return value.map((file: unknown) => {
    if (!isRow(file) || !isArtifactFormat(file.format) || !id(file.size)) throw new Error("Invalid artifact file");
    return { format: file.format, size: file.size };
  });
}

export function parseArtifactHistory(value: unknown) {
  if (!isRow(value) || !Array.isArray(value.items) || !(value.next_before === null || id(value.next_before))) {
    throw new Error("Invalid artifact history");
  }
  const items = value.items.map((item: unknown) => {
    if (!isRow(item) || !id(item.run_id) || typeof item.at !== "string") throw new Error("Invalid artifact run");
    return { runId: item.run_id, at: item.at, files: parseArtifactFiles(item.files) };
  });
  return { items, next: value.next_before };
}

function parseArtifacts(value: unknown) {
  if (!isRow(value) || typeof value.status !== "string" || !Array.isArray(value.failed)
    || !value.failed.every(isArtifactFormat)) throw new Error("Invalid artifacts");
  return { status: value.status, files: parseArtifactFiles(value.files), failed: value.failed };
}

export function id(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0;
}

function parseStep(value: unknown): Step {
  if (!isRow(value) || typeof value.id !== "string" || typeof value.x !== "number" || typeof value.y !== "number") {
    throw new Error("Invalid workflow node");
  }
  const { id: key, x, y, kind } = value;
  const base = { id: key, x, y };
  switch (kind) {
    case "manual":
    case "choice": return { ...base, kind };
    case "semantic":
      if (typeof value.rule === "string") return { ...base, kind, rule: value.rule };
      break;
    case "artifacts":
      if (Array.isArray(value.formats) && value.formats.every(isArtifactFormat)) return { ...base, kind, formats: value.formats };
      break;
    case "action":
      if ((value.integration_id === null || id(value.integration_id)) && typeof value.integration_version === "string") {
        return { ...base, kind, integration_id: value.integration_id, integration_version: value.integration_version };
      }
      break;
    case "summary":
      if ((value.language === "th" || value.language === "en") && typeof value.focus === "string") {
        return { ...base, kind, language: value.language, focus: value.focus };
      }
      break;
    case "condition":
      if (id(value.minimum)) return { ...base, kind, minimum: value.minimum };
      break;
    case "source":
      if ((value.channel_id === null || id(value.channel_id)) && (value.thread_id === null || id(value.thread_id))) {
        return { ...base, kind, channel_id: value.channel_id, thread_id: value.thread_id };
      }
      break;
    case "window":
      if (value.days === 1 || value.days === 7) return { ...base, kind, days: value.days };
      break;
    case "keyword":
      if (Array.isArray(value.words) && value.words.every((word: unknown): word is string => typeof word === "string")
        && (value.match === "any" || value.match === "all")) return { ...base, kind, words: value.words, match: value.match };
  }
  throw new Error("Invalid node settings");
}

export function parseWorkflow(value: unknown): Workflow {
  if (!isRow(value) || !id(value.id) || !id(value.revision) || typeof value.name !== "string"
    || !isRow(value.definition) || value.definition.version !== 1 || !Array.isArray(value.definition.nodes)
    || !Array.isArray(value.definition.edges)) throw new Error("Invalid workflow");
  const edges = value.definition.edges.map((edge: unknown) => {
    if (!isRow(edge) || typeof edge.source !== "string" || typeof edge.target !== "string") throw new Error("Invalid connection");
    return { source: edge.source, target: edge.target, branch: typeof edge.branch === "string" ? edge.branch : null };
  });
  return { id: value.id, name: value.name, revision: value.revision, definition: { version: 1, nodes: value.definition.nodes.map(parseStep), edges } };
}

export function parseChannels(value: unknown) {
  if (!Array.isArray(value)) throw new Error("Invalid sources");
  return value.map((row: unknown) => {
    if (!isRow(row) || !id(row.id) || typeof row.name !== "string") throw new Error("Invalid source");
    return { id: row.id, name: row.name };
  });
}

export function parseRooms(value: unknown) {
  if (!isRow(value) || !Array.isArray(value.items) || !(value.next_after === null || id(value.next_after))) {
    throw new Error("Invalid rooms");
  }
  const items = value.items.map((row: unknown) => {
    if (!isRow(row) || !id(row.id) || !(row.name === null || typeof row.name === "string")
      || !(row.kind === "group" || row.kind === "user")) throw new Error("Invalid room");
    return { id: row.id, name: row.name, kind: row.kind };
  });
  return { items, next: value.next_after };
}

export function parseRun(value: unknown) {
  if (!isRow(value) || !id(value.id) || !id(value.revision) || typeof value.matched_count !== "number"
    || typeof value.at !== "string" || typeof value.start_at !== "string" || typeof value.channel !== "string"
    || !Array.isArray(value.messages)) throw new Error("Invalid run");
  const messages = value.messages.map((row: unknown) => {
    if (!isRow(row) || !id(row.id) || typeof row.text !== "string" || typeof row.at !== "string"
      || !(row.room === null || typeof row.room === "string") || !(row.kind === "group" || row.kind === "user")
      || typeof row.href !== "string" || !/^\/admin\/convohub\?line_channel_id=\d+&thread_id=\d+&message_id=\d+$/.test(row.href)) {
      throw new Error("Invalid message reference");
    }
    return { id: row.id, text: row.text, at: row.at, room: row.room, kind: row.kind, href: row.href };
  });
  const logic = Array.isArray(value.logic) ? value.logic.map(parseLogic) : [];
  return { logic, id: value.id, revision: value.revision, count: value.matched_count, at: value.at, startAt: value.start_at, channel: value.channel, messages };
}

type SummaryStatus = "ready" | "no_evidence" | "unavailable" | "invalid_response" | "source_unavailable";

function parseSummary(value: unknown) {
  if (!isRow(value) || typeof value.limited !== "boolean" || !Array.isArray(value.points)) {
    throw new Error("Invalid summary");
  }
  const status = value.status;
  if (status !== "ready" && status !== "no_evidence" && status !== "unavailable"
    && status !== "invalid_response" && status !== "source_unavailable") {
    throw new Error("Invalid summary status");
  }
  const points = value.points.map((point: unknown) => {
    if (!isRow(point) || typeof point.text !== "string"
      || !Array.isArray(point.message_ids) || !point.message_ids.every(id)) throw new Error("Invalid summary point");
    return { text: point.text, ids: point.message_ids };
  });
  const verifiedStatus: SummaryStatus = status;
  return { status: verifiedStatus, points, limited: value.limited };
}

export function parseIntegrations(value: unknown) {
  if (!Array.isArray(value)) throw new Error("Invalid integrations");
  return value.map((row: unknown) => {
    if (!isRow(row) || !id(row.id) || typeof row.name !== "string" || typeof row.version !== "string") {
      throw new Error("Invalid integration");
    }
    return { id: row.id, name: row.name, version: row.version };
  });
}

export function parseDelivery(value: unknown): string {
  if (!isRow(value) || typeof value.status !== "string") throw new Error("Invalid delivery");
  return value.status;
}

function parseAction(value: unknown) {
  const status = parseDelivery(value);
  if (!isRow(value) || !isRow(value.arguments)) return { status, fields: null };
  const fields = value.arguments;
  if (typeof fields.report !== "string" || typeof fields.workflow_name !== "string"
    || !id(fields.message_count)) throw new Error("Invalid report preview");
  return { status, fields: { report: fields.report, name: fields.workflow_name, count: fields.message_count } };
}

function parseLogic(value: unknown) {
  if (!isRow(value) || typeof value.node_id !== "string" || typeof value.skipped !== "boolean"
    || (value.kind !== "semantic" && value.kind !== "choice" && value.kind !== "condition" && value.kind !== "summary" && value.kind !== "action" && value.kind !== "artifacts")
    || !Array.isArray(value.branches)) throw new Error("Invalid logic result");
  const branches = value.branches.map((branch: unknown) => {
    if (!isRow(branch) || typeof branch.key !== "string" || typeof branch.selected !== "boolean"
      || typeof branch.room_count !== "number" || !Array.isArray(branch.message_ids)
      || !branch.message_ids.every(id)) throw new Error("Invalid branch result");
    return { key: branch.key, selected: branch.selected, rooms: branch.room_count, ids: branch.message_ids };
  });
  const kind: Extract<StepKind, "semantic" | "choice" | "condition" | "summary" | "action" | "artifacts"> = value.kind;
  return { id: value.node_id, kind, skipped: value.skipped, branches, summary: value.summary == null ? null : parseSummary(value.summary),
    action: value.action == null ? null : parseAction(value.action),
    artifacts: value.artifacts == null ? null : parseArtifacts(value.artifacts) };
}

export const order: StepKind[] = ["manual", "source", "window", "keyword", "semantic", "choice", "condition", "summary", "action", "artifacts"];

export const outputs: Partial<Record<StepKind, string[]>> = {
  semantic: ["match", "no_match", "uncertain", "error"],
  choice: ["complaint", "product_info", "product_usage", "other", "uncertain", "error"],
  condition: ["true", "false"],
  summary: ["success", "artifacts"],
  artifacts: [],
  action: [],
};

type Translate = (thai: string, english: string) => string;

export function branchName(key: string, tr: Translate) {
  switch (key) {
    case "artifacts": return tr("เก็บไฟล์", "Save files");
    case "success": return tr("สรุปสำเร็จ", "Summary ready");
    case "match": return tr("ตรงเงื่อนไข", "Match");
    case "no_match": return tr("ไม่ตรงเงื่อนไข", "No match");
    case "uncertain": return tr("ยังตัดสินไม่ได้", "Uncertain");
    case "error": return tr("รัน Decision ไม่สำเร็จ", "Decision error");
    case "complaint": return tr("ร้องเรียน", "Complaint");
    case "product_info": return tr("ขอข้อมูลสินค้า", "Product information");
    case "product_usage": return tr("ถามวิธีใช้สินค้า", "Product usage");
    case "other": return tr("เรื่องอื่น", "Other");
    case "true": return tr("จริง", "True");
    case "false": return tr("เท็จ", "False");
    default: return key;
  }
}

export function newStep(kind: StepKind): Step {
  const base = { id: kind, x: order.indexOf(kind) * 205, y: 50 };
  switch (kind) {
    case "manual": return { ...base, kind };
    case "source": return { ...base, kind, channel_id: null, thread_id: null };
    case "window": return { ...base, kind, days: 1 };
    case "keyword": return { ...base, kind, words: [], match: "any" };
    case "semantic": return { ...base, kind, rule: "" };
    case "choice": return { ...base, kind };
    case "condition": return { ...base, kind, minimum: 1 };
    case "summary": return { ...base, kind, language: "th", focus: "" };
    case "action": return { ...base, kind, integration_id: null, integration_version: "" };
    case "artifacts": return { ...base, kind, formats: ["md"] };
  }
}

export function initialDefinition(): Definition {
  return {
    version: 1,
    nodes: order.slice(0, 3).map(newStep),
    edges: [{ source: "manual", target: "source", branch: null }, { source: "source", target: "window", branch: null }],
  };
}
