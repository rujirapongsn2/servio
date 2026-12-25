import { isRow } from "@/lib/convohub-inbox";

export const periods = ["rolling", "today", "yesterday", "this_week", "last_week", "this_month", "last_month", "since_success", "custom"] as const;
export type StepKind = "manual" | "source" | "window" | "keyword" | "semantic" | "choice" | "condition" | "extract" | "split" | "merge" | "loop" | "wait" | "stop" | "table" | "summary" | "action" | "artifacts";
type StepBase = { id: string; x: number; y: number };
export type ChoiceOption = { key: string; label: string; criterion: string };
export type ChoiceDecision = {
  options: ChoiceOption[];
  instructions: string;
  min_confidence: number | null;
  min_probability: number | null;
  min_margin: number | null;
};
export const maxMessageThreshold = 2_147_483_647;
export const conditionScopes = ["conversation", "message", "customer", "channel", "dataset", "order"] as const;
export type ConditionScope = typeof conditionScopes[number];
export const compareFields = ["sender", "message_type", "status", "count", "date", "order_amount", "order_quantity", "order_status", "currency"] as const;
export const comparators = ["eq", "lt", "le", "gt", "ge"] as const;
export type ConditionRule = { negate?: boolean } & (
  | { kind: "compare"; field: typeof compareFields[number]; op: typeof comparators[number]; value: string }
  | { kind: "count"; minimum: number }
  | { kind: "keyword"; term: string; match: "contains" | "not_contains" }
  | { kind: "branch"; node_id: string | null; branch: string | null });
export type ConditionGroup = { operator: "all" | "any" | "switch"; rules: ConditionRule[] };
export type Membership = "static" | "include_new";
type Pinned = { membership: Membership; pinned: number[] | null };
export type SourceChannelType = "line" | "whatsapp" | "web_chat";
// A Workspace Source selection, kept exactly as the server stores it (server/app/source_selection.py).
export type SourceSelection =
  | ({ kind: "workspace" } & Pinned)
  | ({ kind: "channel_types"; channel_types: SourceChannelType[] } & Pinned)
  | ({ kind: "account_group"; group_id: number } & Pinned)
  | { kind: "accounts"; channel_ids: number[] }
  | { kind: "rooms"; rooms: { channel_id: number; room_id: number }[] };
// A LINE message is keyed by its id; other channels by the ledger event key, e.g. "whatsapp:12" or "web:3".
export type MessageKey = number | string;
export const dimensions = ["channel", "sku", "sender", "status", "message_type", "date"] as const;
export const salesFields = ["order_amount","order_quantity","order_count"] as const;
export const fields = [...dimensions.filter(d=>d!=="sku"), "customer", "conversation", "characters", ...salesFields] as const;
export const metrics = ["count", "distinct", "sum", "average", "min", "max"] as const;
export const extractionTasks = ["order","customer","product","lead","complaint","intent","sentiment","feedback","service_request","follow_up","entity","summary","quality","custom"] as const;
export type Proposal = {status:string; deferred?:boolean; retrying?:boolean; task?:string; model?:string; data?:Record<string,unknown> | null; evidence?:MessageKey[]};
export type Step = StepBase & (
  | { kind: "manual" }
  | { kind: "source"; channel_id: number | null; thread_id: number | null; selection: SourceSelection | null }
  | { kind: "window"; days: 1 | 7; period: typeof periods[number]; timezone: string; start?: string; end?: string }
  | { kind: "keyword"; words: string[]; match: "any" | "all" }
  | { kind: "semantic"; rule: string }
  | { kind: "choice"; decision: ChoiceDecision | null }
  | { kind: "condition"; scope: ConditionScope; minimum: number; conditions: ConditionGroup | null }
  | { kind: "extract"; task:typeof extractionTasks[number]; instruction:string }
  | { kind: "split"; mode: "sender" | "copy" }
  | { kind: "merge"; empty: "continue" | "stop" | "fail" }
  | { kind: "loop"; batch_size: number; max_iterations: number; until: string }
  | { kind: "wait"; seconds: number }
  | { kind: "stop" }
  | { kind: "table"; group_by: typeof dimensions[number]; field: typeof fields[number]; metric: typeof metrics[number];
      sort: "group" | "asc" | "desc"; deduplicate: "none" | "customer" | "conversation"; transform: "none" | "upper" | "lower";
      required: (typeof fields[number])[]; labels: Record<string,string>; timezone: string; retries: number; language: "th" | "en" }
  | { kind: "summary"; language: "th" | "en"; focus: string }
  | { kind: "action"; integration_id: number | null; integration_version: string; simulation?: {id:string;version:string}[]; message?: string; attachment?: ArtifactFormat | null }
  | { kind: "artifacts"; formats: ArtifactFormat[]; template?: ReportTemplate }
);
export type Definition = { version: 1; nodes: Step[]; edges: { source: string; target: string; branch: string | null }[] };
export type WorkflowScope = { workspaceId: number; channelId: number | null };
export type WorkflowActivity = {
  reviewCount: number;
  schedule: { enabled: boolean; pausedByEdit: boolean; nextAt: string | null } | null;
  lastRunAt: string | null;
  lastJob: { status: string; at: string } | null;
};
export type Workflow = { id: number; name: string; revision: number; definition: Definition; scope?: WorkflowScope; activity?: WorkflowActivity };

export const missedPolicies = ["backfill", "run_once", "coalesce", "skip"] as const;
export type MissedPolicy = typeof missedPolicies[number];

export function missedPolicy(value: unknown): MissedPolicy {
  return missedPolicies.find(policy => policy === value) ?? "skip";
}

export function scheduleRows(value: unknown) {
  return Array.isArray(value) ? value.flatMap(item =>
    isRow(item) && id(item.id) && typeof item.status === "string" && typeof item.at === "string"
      ? [{ id: item.id, status: jobStatus(item.status, item.lease_expired, item.stalled), at: item.at,
        runId: id(item.run_id) ? item.run_id : null,
        mergedInto: typeof item.merged_into_at === "string" ? item.merged_into_at : null,
        failures: typeof item.failures === "number" ? item.failures : 0,
        reason: typeof item.reason === "string" ? item.reason : null }] : []) : [];
}

export function jobStatus(status: string, expired: unknown, stalled?: unknown) {
  if (status === "running" && expired !== true && stalled === true) return "stalled";
  return status === "running" && expired === true ? "lease_expired" : status;
}

function parseActivity(value: unknown): WorkflowActivity | undefined {
  if (!isRow(value)) return undefined;
  const schedule = isRow(value.schedule) && typeof value.schedule.enabled === "boolean" ? {
    enabled: value.schedule.enabled, pausedByEdit: value.schedule.paused_by_edit === true,
    nextAt: typeof value.schedule.next_at === "string" ? value.schedule.next_at : null,
  } : null;
  const lastJob = isRow(value.last_job) && typeof value.last_job.status === "string" && typeof value.last_job.at === "string"
    ? { status: jobStatus(value.last_job.status, value.last_job.lease_expired, value.last_job.stalled), at: value.last_job.at } : null;
  return { schedule, lastJob, reviewCount: id(value.review_count) ? value.review_count : 0, lastRunAt: typeof value.last_run_at === "string" ? value.last_run_at : null };
}
export type RunNodeStatus = "running" | "succeeded" | "skipped" | "failed" | "partial" | "preview";
export type RunNodeProgress = { id: string; status: RunNodeStatus; branches: string[] };

export function parseNodeProgress(value: unknown): RunNodeProgress {
  if (!isRow(value) || typeof value.node_id !== "string" || !Array.isArray(value.branches)
    || !value.branches.every((branch: unknown): branch is string => typeof branch === "string")) {
    throw new Error("Invalid execution status");
  }
  const status = value.status;
  if (status !== "running" && status !== "succeeded" && status !== "skipped"
    && status !== "failed" && status !== "partial" && status !== "preview") throw new Error("Invalid execution status");
  return { id: value.node_id, status, branches: value.branches };
}

export type ReportTemplate = {layout:"standard"|"executive"; header:string; footer:string; logo:boolean; chart:boolean};
export const defaultReportTemplate:ReportTemplate = {layout:"standard",header:"",footer:"",logo:false,chart:true};
export const artifactFormats = ["md", "docx", "pdf", "html", "xlsx", "csv"] as const;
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
  const oversized = value.oversized ?? [];
  if (!Array.isArray(oversized) || !oversized.every(isArtifactFormat)) throw new Error("Invalid size limits");
  const limits = isRow(value.limits) ? value.limits : {};
  const issues = oversized.map(format => ({ format, reason: limits[format] }));
  return { status: value.status, files: parseArtifactFiles(value.files), failed: value.failed, oversized, issues };
}

export function id(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0;
}

export function messageKey(value: unknown): value is MessageKey {
  return id(value) || (typeof value === "string" && /^(whatsapp|web):[1-9]\d{0,15}$/.test(value));
}

const channelTypes = new Set(["line", "whatsapp", "web_chat"]);

function parsePinned(value: Record<string, unknown>): Pinned {
  if ((value.membership !== "static" && value.membership !== "include_new")
    || !(value.pinned == null || (Array.isArray(value.pinned) && value.pinned.every(id)))) throw new Error("Invalid Source selection");
  return { membership: value.membership, pinned: value.pinned ?? null };
}

export function parseSelection(value: unknown): SourceSelection {
  if (isRow(value)) {
    switch (value.kind) {
      case "workspace": return { kind: value.kind, ...parsePinned(value) };
      case "channel_types":
        if (Array.isArray(value.channel_types) && value.channel_types.length
          && value.channel_types.every((type: unknown) => typeof type === "string" && channelTypes.has(type))) {
          return { kind: value.kind, channel_types: value.channel_types, ...parsePinned(value) };
        }
        break;
      case "account_group": if (id(value.group_id)) return { kind: value.kind, group_id: value.group_id, ...parsePinned(value) }; break;
      case "accounts":
        if (Array.isArray(value.channel_ids) && value.channel_ids.length && value.channel_ids.every(id)) {
          return { kind: value.kind, channel_ids: value.channel_ids };
        }
        break;
      case "rooms":
        if (Array.isArray(value.rooms) && value.rooms.length
          && value.rooms.every((room: unknown) => isRow(room) && id(room.channel_id) && id(room.room_id))) {
          return { kind: value.kind, rooms: value.rooms.map((room: { channel_id: number; room_id: number }) => ({ channel_id: room.channel_id, room_id: room.room_id })) };
        }
    }
  }
  throw new Error("Invalid Source selection");
}

// Owner-only drafts start with a preview of current accounts and pin them on save.
export function channelSelection(channelId: number | null, roomId: number | null): SourceSelection {
  if (channelId === null) return { kind: "workspace", membership: "static", pinned: null };
  return roomId === null ? { kind: "accounts", channel_ids: [channelId] } : { kind: "rooms", rooms: [{ channel_id: channelId, room_id: roomId }] };
}

export type SelectionKind = SourceSelection["kind"];
export const selectionKinds: SelectionKind[] = ["workspace", "channel_types", "account_group", "accounts", "rooms"];
export const sourceChannelTypes: SourceChannelType[] = ["line", "whatsapp", "web_chat"];
export type SourceAccount = { id: number; type: SourceChannelType; name: string; groupId: number | null };
export type SourceOptions = { accounts: SourceAccount[]; groups: { id: number; name: string }[] };
export type ExclusionReason = "no_permission" | "inactive" | "not_found" | "room_not_found";
export type SourcePreview = {
  membership: Membership;
  pinned: number[] | null;
  complete: boolean;
  accounts: { id: number; type: SourceChannelType; name: string; rooms: number; messages: number; selectedRooms: { id: number; name: string | null }[] | null }[];
  // Type and name are null when the user may not read the account.
  excluded: { channelId: number | null; type: SourceChannelType | null; name: string | null; roomId: number | null; reason: ExclusionReason }[];
  totals: { accounts: number; rooms: number; messages: number };
};

function channelType(value: unknown): value is SourceChannelType {
  return typeof value === "string" && channelTypes.has(value);
}

function count(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0;
}

export function parseSourceOptions(value: unknown): SourceOptions {
  if (!isRow(value) || !Array.isArray(value.accounts) || !Array.isArray(value.groups)) throw new Error("Invalid Source options");
  const groups = value.groups.map((row: unknown) => {
    if (!isRow(row) || !id(row.id) || typeof row.name !== "string") throw new Error("Invalid account group");
    return { id: row.id, name: row.name };
  });
  const accounts = value.accounts.map((row: unknown) => {
    if (!isRow(row) || !id(row.channel_id) || !channelType(row.channel_type) || typeof row.name !== "string"
      || !(row.group_id === null || id(row.group_id))) throw new Error("Invalid Source account");
    return { id: row.channel_id, type: row.channel_type, name: row.name, groupId: row.group_id };
  });
  return { accounts, groups };
}

export function parseSourceRooms(value: unknown) {
  if (!isRow(value) || !Array.isArray(value.items) || !(value.next_after === null || id(value.next_after))) {
    throw new Error("Invalid rooms");
  }
  const items = value.items.map((row: unknown) => {
    if (!isRow(row) || !id(row.id) || !(row.name === null || typeof row.name === "string")
      || !(row.kind === null || row.kind === "group" || row.kind === "user")) throw new Error("Invalid room");
    return { id: row.id, name: row.name, kind: row.kind };
  });
  return { items, next: value.next_after };
}

const reasons = new Set(["no_permission", "inactive", "not_found", "room_not_found"]);

export function parseSourcePreview(value: unknown): SourcePreview {
  if (!isRow(value) || (value.membership !== "static" && value.membership !== "include_new") || typeof value.complete !== "boolean"
    || !(value.pinned === null || (Array.isArray(value.pinned) && value.pinned.every(id)))
    || !Array.isArray(value.accounts) || !Array.isArray(value.excluded) || !isRow(value.totals)
    || !count(value.totals.accounts) || !count(value.totals.rooms) || !count(value.totals.messages)) throw new Error("Invalid Source preview");
  const accounts = value.accounts.map((row: unknown) => {
    if (!isRow(row) || !id(row.channel_id) || !channelType(row.channel_type) || typeof row.name !== "string"
      || !count(row.rooms) || !count(row.messages) || !(row.selected_rooms === null || (Array.isArray(row.selected_rooms)
        && row.selected_rooms.every((room: unknown) => isRow(room) && id(room.id) && (room.name === null || typeof room.name === "string")))))
      throw new Error("Invalid Source preview account");
    return { id: row.channel_id, type: row.channel_type, name: row.name, rooms: row.rooms, messages: row.messages,
      selectedRooms: row.selected_rooms === null ? null : row.selected_rooms.map((room: { id: number; name: string | null }) => ({ id: room.id, name: room.name })) };
  });
  const excluded = value.excluded.map((row: unknown) => {
    if (!isRow(row) || typeof row.reason !== "string" || !reasons.has(row.reason) || !(row.channel_id === null || id(row.channel_id))
      || !(row.channel_type === null || channelType(row.channel_type)) || !(row.name === null || typeof row.name === "string")
      || !(row.room_id === null || id(row.room_id))) throw new Error("Invalid Source exclusion");
    return { channelId: row.channel_id, type: row.channel_type, name: row.name, roomId: row.room_id, reason: row.reason as ExclusionReason };
  });
  return { membership: value.membership, pinned: value.pinned, complete: value.complete, accounts, excluded,
    totals: { accounts: value.totals.accounts, rooms: value.totals.rooms, messages: value.totals.messages } };
}

function membershipOf(selection: SourceSelection | null): Membership {
  return selection && "membership" in selection ? selection.membership : "static";
}

/** The selection after choosing another kind, keeping what still applies. Any change drops a published pin, so the
 * next publish pins what the preview shows then. */
export function selectionOfKind(kind: SelectionKind, current: SourceSelection | null, options: SourceOptions): SourceSelection {
  const rule = { membership: membershipOf(current), pinned: null };
  switch (kind) {
    case "workspace": return { kind, ...rule };
    case "channel_types": return { kind, channel_types: current?.kind === "channel_types" ? current.channel_types : [], ...rule };
    case "account_group": return { kind, group_id: current?.kind === "account_group" ? current.group_id : options.groups[0]?.id ?? 0, ...rule };
    case "accounts": return { kind, channel_ids: current?.kind === "accounts" ? current.channel_ids
      : current?.kind === "rooms" ? [...new Set(current.rooms.map(room => room.channel_id))] : [] };
    case "rooms": return { kind, rooms: current?.kind === "rooms" ? current.rooms : [] };
  }
}

/** A rule selection with another membership. static reads only the accounts pinned at publish; include_new reads
 * accounts that match later too. */
export function withMembership(selection: SourceSelection, membership: Membership): SourceSelection {
  return "membership" in selection ? { ...selection, membership, pinned: null } : selection;
}

export function toggleChannelType(selection: Extract<SourceSelection, { kind: "channel_types" }>, type: SourceChannelType): SourceSelection {
  const chosen = new Set(selection.channel_types);
  if (chosen.has(type)) chosen.delete(type);
  else chosen.add(type);
  return { ...selection, channel_types: sourceChannelTypes.filter(item => chosen.has(item)), pinned: null };
}

export function toggleAccount(selection: Extract<SourceSelection, { kind: "accounts" }>, channelId: number): SourceSelection {
  return { ...selection, channel_ids: selection.channel_ids.includes(channelId)
    ? selection.channel_ids.filter(item => item !== channelId) : [...selection.channel_ids, channelId] };
}

export function toggleRoom(selection: Extract<SourceSelection, { kind: "rooms" }>, channelId: number, roomId: number): SourceSelection {
  const same = (room: { channel_id: number; room_id: number }) => room.channel_id === channelId && room.room_id === roomId;
  return { ...selection, rooms: selection.rooms.some(same)
    ? selection.rooms.filter(room => !same(room)) : [...selection.rooms, { channel_id: channelId, room_id: roomId }] };
}

/** Whether the server accepts the selection: the picker may hold an unfinished one while the user chooses. */
export function selectionReady(selection: SourceSelection): boolean {
  switch (selection.kind) {
    case "workspace": return true;
    case "channel_types": return selection.channel_types.length > 0;
    case "account_group": return id(selection.group_id);
    case "accounts": return selection.channel_ids.length > 0;
    case "rooms": return selection.rooms.length > 0;
  }
}

export type PublishBlocker = "incomplete" | "empty" | "partial";

export function previewBlocker(preview: SourcePreview): PublishBlocker | null {
  if (!preview.complete) return "partial";
  return preview.accounts.length ? null : "empty";
}

/** What publishing saves: the previewed selection, with a static rule pinned to exactly the accounts the preview
 * listed, so an account linked after the preview is not read without being shown first. */
export function publishedSelection(selection: SourceSelection, preview: SourcePreview): SourceSelection {
  return "membership" in selection && selection.membership === "static" && selection.pinned === null && preview.pinned
    ? { ...selection, pinned: preview.pinned } : selection;
}

/** The selection without what the preview could not read, or null when nothing can be dropped. A pinned rule is
 * pinned again at the next publish to the accounts readable then. */
export function dropExcluded(selection: SourceSelection, preview: SourcePreview): SourceSelection | null {
  if (!preview.excluded.length) return null;
  const lost = new Set(preview.excluded.filter(item => item.roomId === null).map(item => item.channelId));
  if ("membership" in selection) return selection.pinned === null ? null : { ...selection, pinned: null };
  if (selection.kind === "accounts") {
    const channel_ids = selection.channel_ids.filter(channelId => !lost.has(channelId));
    return channel_ids.length ? { ...selection, channel_ids } : null;
  }
  const missing = new Set(preview.excluded.map(item => `${item.channelId}:${item.roomId}`));
  const rooms = selection.rooms.filter(room => !lost.has(room.channel_id) && !missing.has(`${room.channel_id}:${room.room_id}`));
  return rooms.length ? { ...selection, rooms } : null;
}

export function selectedChannel(step: Extract<Step, { kind: "source" }>): { channelId: number; roomId: number | null } | null {
  const selection = step.selection;
  if (selection === null) return step.channel_id === null ? null : { channelId: step.channel_id, roomId: step.thread_id };
  if (selection.kind === "accounts" && selection.channel_ids.length === 1) return { channelId: selection.channel_ids[0], roomId: null };
  if (selection.kind === "rooms" && selection.rooms.length === 1) return { channelId: selection.rooms[0].channel_id, roomId: selection.rooms[0].room_id };
  return null;
}

function parseThreshold(value: unknown) {
  if (value == null) return null;
  if (typeof value !== "number" || !Number.isFinite(value) || value < 0 || value > 1) throw new Error("Invalid Choice threshold");
  return value;
}

function parseChoiceDecision(value: unknown): ChoiceDecision | null {
  if (value == null) return null;
  if (!isRow(value) || !Array.isArray(value.options) || typeof value.instructions !== "string") {
    throw new Error("Invalid Choice settings");
  }
  const options = value.options.map((option: unknown) => {
    if (!isRow(option) || typeof option.key !== "string" || typeof option.label !== "string" || typeof option.criterion !== "string") {
      throw new Error("Invalid Choice option");
    }
    return { key: option.key, label: option.label, criterion: option.criterion };
  });
  return {
    options, instructions: value.instructions,
    min_confidence: parseThreshold(value.min_confidence),
    min_probability: parseThreshold(value.min_probability), min_margin: parseThreshold(value.min_margin),
  };
}

function parseConditionRule(value: unknown): ConditionRule {
  const rule = parsePredicate(value);
  return isRow(value) && value.negate === true ? { ...rule, negate: true } : rule;
}

function parsePredicate(value: unknown): ConditionRule {
  if (isRow(value) && value.kind === "compare" && typeof value.value === "string") {
    const field = compareFields.find(f => f === value.field);
    const op = comparators.find(o => o === value.op);
    if (field && op) return { kind: "compare", field, op, value: value.value };
  }
  if (isRow(value)) {
    if (value.kind === "count" && id(value.minimum) && value.minimum <= maxMessageThreshold) return { kind: "count", minimum: value.minimum };
    if (value.kind === "keyword" && typeof value.term === "string" && (value.match === "contains" || value.match === "not_contains")) {
      return { kind: "keyword", term: value.term, match: value.match };
    }
    if (value.kind === "branch" && (value.node_id === null || typeof value.node_id === "string") &&
        (value.branch === null || typeof value.branch === "string")) {
      return { kind: "branch", node_id: value.node_id, branch: value.branch };
    }
  }
  throw new Error("Invalid If/Else condition");
}

function parseConditionGroup(value: unknown): ConditionGroup | null {
  if (value == null) return null;
  if (!isRow(value) || (value.operator !== "all" && value.operator !== "any" && value.operator !== "switch") ||
      !Array.isArray(value.rules) || value.rules.length < 1 || value.rules.length > 8) {
    throw new Error("Invalid If/Else conditions");
  }
  return { operator: value.operator, rules: value.rules.map(parseConditionRule) };
}
export function parseChoiceDefaults(value: unknown) {
  if (!Array.isArray(value)) throw new Error("Invalid Choice defaults");
  return value.map((option: unknown) => {
    if (!isRow(option) || typeof option.key !== "string" || typeof option.criterion !== "string") throw new Error("Invalid Choice default");
    return { key: option.key, criterion: option.criterion };
  });
}

function parseStep(value: unknown): Step {
  if (!isRow(value) || typeof value.id !== "string" || typeof value.x !== "number" || typeof value.y !== "number") {
    throw new Error("Invalid workflow node");
  }
  const { id: key, x, y, kind } = value;
  const base = { id: key, x, y };
  switch (kind) {
    case "manual": return { ...base, kind };
    case "choice": return { ...base, kind, decision: parseChoiceDecision(value.decision) };
    case "semantic":
      if (typeof value.rule === "string") return { ...base, kind, rule: value.rule };
      break;
    case "artifacts":
      if (Array.isArray(value.formats) && value.formats.every(isArtifactFormat)) {
        const t = value.template;
        if (t === undefined) return { ...base, kind, formats:value.formats };
        if (isRow(t) && (t.layout==="standard" || t.layout==="executive") &&
            typeof t.header==="string" && typeof t.footer==="string" && typeof t.logo==="boolean" && typeof t.chart==="boolean")
          return { ...base, kind, formats:value.formats, template:{layout:t.layout,header:t.header,footer:t.footer,logo:t.logo,chart:t.chart} };
      }
      break;
    case "action":
      if ((value.integration_id === null || id(value.integration_id)) && typeof value.integration_version === "string") {
        const refs = value.simulation === undefined ? [] : value.simulation;
        if (!Array.isArray(refs) || !refs.every(r=>isRow(r) && typeof r.id==="string" && typeof r.version==="string")
          || (refs.length && (value.integration_id || value.integration_version))
          || !(value.message === undefined || typeof value.message === "string")
          || !(value.attachment == null || isArtifactFormat(value.attachment))) break;
        return { ...base, kind, integration_id: value.integration_id, integration_version: value.integration_version,
          ...(refs.length ? {simulation:refs.map(({id,version})=>({id,version}))} : {}),
          ...(value.message ? {message:value.message} : {}), ...(value.attachment ? {attachment:value.attachment} : {}) };
      }
      break;
    case "extract": {
      const task = extractionTasks.find(t => t === value.task);
      if (task && typeof value.instruction === "string") return {...base,kind,task,instruction:value.instruction};
      break;
    }
    case "split":
      if (value.mode === "copy" || value.mode === "sender") return {...base, kind, mode:value.mode};
      break;
    case "merge":
      if (value.empty === "continue" || value.empty === "stop" || value.empty === "fail") return {...base,kind,empty:value.empty};
      break;
    case "loop":
      if (id(value.batch_size) && id(value.max_iterations) && typeof value.until === "string")
        return {...base,kind,batch_size:value.batch_size,max_iterations:value.max_iterations,until:value.until};
      break;
    case "wait":
      if (id(value.seconds)) return {...base,kind,seconds:value.seconds};
      break;
    case "stop": return {...base,kind};
    case "table": {
      const group_by = dimensions.find(field => field === value.group_by);
      const field = fields.find(f => f === value.field);
      const metric = metrics.find(m => m === value.metric);
      if (!group_by || !field || !metric || !isRow(value.labels) || !Array.isArray(value.required)
        || typeof value.timezone !== "string" || typeof value.retries !== "number"
        || !Object.values(value.labels).every(v => typeof v === "string") || !value.required.every(v => fields.includes(v))
        || !["none","customer","conversation"].includes(String(value.deduplicate))
        || !["none","upper","lower"].includes(String(value.transform)) || !["group","asc","desc"].includes(String(value.sort))
        || !["th","en"].includes(String(value.language))) throw new Error("Invalid report");
      return {...base,kind,group_by,field,metric,timezone:value.timezone,required:value.required,
        labels:value.labels,retries:value.retries,language:value.language,sort:value.sort,
        deduplicate:value.deduplicate,transform:value.transform} as Extract<Step,{kind:"table"}>;
    }
    case "summary":
      if ((value.language === "th" || value.language === "en") && typeof value.focus === "string") {
        return { ...base, kind, language: value.language, focus: value.focus };
      }
      break;
    case "condition":
      if (id(value.minimum)) {
        const scope = conditionScopes.find(s => s === (value.scope ?? "dataset"));
        if (!scope) throw new Error("Invalid condition scope");
        return { ...base, kind, scope, minimum: value.minimum, conditions: parseConditionGroup(value.conditions) };
      }
      break;
    case "source":
      if (value.selection != null) return { ...base, kind, channel_id: null, thread_id: null, selection: parseSelection(value.selection) };
      if ((value.channel_id === null || id(value.channel_id)) && (value.thread_id === null || id(value.thread_id))) {
        return { ...base, kind, channel_id: value.channel_id, thread_id: value.thread_id, selection: null };
      }
      break;
    case "window":
      if (value.days === 1 || value.days === 7) {
        const period = periods.find(p => p === (value.period ?? "rolling"));
        if (!period) throw new Error("Invalid window");
        return { ...base, kind, days: value.days, period,
          timezone: typeof value.timezone === "string" ? value.timezone : "Asia/Bangkok",
          start: typeof value.start === "string" ? value.start : undefined,
          end: typeof value.end === "string" ? value.end : undefined };
      }
      break;
    case "keyword":
      if (Array.isArray(value.words) && value.words.every((word: unknown): word is string => typeof word === "string")
        && (value.match === "any" || value.match === "all")) return { ...base, kind, words: value.words, match: value.match };
  }
  throw new Error("Invalid node settings");
}

export function parseDefinition(value: unknown): Definition {
  if (!isRow(value) || value.version !== 1 || !Array.isArray(value.nodes) || !Array.isArray(value.edges)) throw new Error("Invalid workflow");
  const edges = value.edges.map((edge: unknown) => {
    if (!isRow(edge) || typeof edge.source !== "string" || typeof edge.target !== "string") throw new Error("Invalid connection");
    return { source: edge.source, target: edge.target, branch: typeof edge.branch === "string" ? edge.branch : null };
  });
  return { version: 1, nodes: value.nodes.map(parseStep), edges };
}

export function parseWorkflow(value: unknown): Workflow {
  if (!isRow(value) || !id(value.id) || !id(value.revision) || typeof value.name !== "string") throw new Error("Invalid workflow");
  const definition = parseDefinition(value.definition);
  const scoped = value.workspace_id !== undefined || value.channel_id !== undefined;
  if (scoped && (!id(value.workspace_id) || (value.channel_id !== null && !id(value.channel_id)))) throw new Error("Invalid workflow scope");
  const scope = id(value.workspace_id) && (value.channel_id === null || id(value.channel_id))
    ? { workspaceId: value.workspace_id, channelId: value.channel_id } : undefined;
  return { id: value.id, name: value.name, revision: value.revision,
    definition, ...(scope && { scope }),
    ...(value.activity !== undefined && { activity: parseActivity(value.activity) }) };
}

export function parseChannels(value: unknown) {
  if (!Array.isArray(value)) throw new Error("Invalid sources");
  return value.map((row: unknown) => {
    if (!isRow(row) || !id(row.id) || typeof row.name !== "string") throw new Error("Invalid source");
    return { id: row.id, name: row.name };
  });
}

export function parseScopes(value: unknown) {
  if (!isRow(value) || typeof value.personal !== "boolean" || !Array.isArray(value.workspaces)) {
    throw new Error("Invalid workflow scopes");
  }
  const workspaces = value.workspaces.map((row: unknown) => {
    if (!isRow(row) || !id(row.id) || typeof row.name !== "string") throw new Error("Invalid workspace");
    return { id: row.id, name: row.name, canManageDestinations: row.can_manage_destinations === true };
  });
  return { personal: value.personal, workspaces };
}

export function parseRecentRuns(value: unknown) {
  if (!Array.isArray(value)) throw new Error("Invalid run list");
  return value.map((row: unknown) => {
    if (!isRow(row) || !id(row.id) || !id(row.revision) || typeof row.at !== "string") throw new Error("Invalid run");
    return { id: row.id, revision: row.revision, at: row.at };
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

const messageLinks = [
  /^\/admin\/convohub\?line_channel_id=\d+&thread_id=\d+&message_id=\d+$/,
  /^\/admin\/convohub\?whatsapp_channel_id=\d+&thread_id=\d+&message_id=\d+$/,
  /^\/admin\/convohub\?team_agent_id=\d+&web_source_id=\d+&conversation_id=\d+&message_id=\d+$/,
];

function parseMessages(rows: unknown[]) {
  return rows.map((row: unknown) => {
    if (!isRow(row) || !messageKey(row.id) || typeof row.text !== "string" || typeof row.at !== "string"
      || !(row.room === null || typeof row.room === "string") || !(row.kind === "group" || row.kind === "user")
      || typeof row.href !== "string" || !messageLinks.some(pattern => pattern.test(row.href as string))) {
      throw new Error("Invalid message reference");
    }
    return { id: row.id, text: row.text, at: row.at, room: row.room, kind: row.kind, href: row.href };
  });
}

export function runLabel(status: string, tr: (th: string, en: string) => string) {
  switch (status) {
    case "stalled": return tr("งานค้าง", "Stalled");
    case "enabled": return tr("เปิด", "Enabled");
    case "disabled": return tr("ปิด", "Disabled");
    case "acknowledged": return tr("ตรวจแล้ว", "Reviewed");
    case "lease_expired": return tr("Worker ขาดการติดต่อ", "Worker heartbeat lost");
    case "retrying": return tr("รอลองใหม่", "Retry scheduled");
    case "dead_letter": return tr("รอตรวจสอบ", "Needs review");
    case "started": return tr("เริ่มแล้ว", "Started");
    case "preview": return tr("ตัวอย่าง", "Preview");
    case "sending": return tr("กำลังส่ง", "Sending");
    // History recorded before receipts named a level.
    case "sent": return tr("ส่งแล้ว", "Sent");
    case "accepted": return tr("ปลายทางรับคำขอแล้ว", "Accepted by the destination");
    case "delivered": return tr("ส่งถึงผู้รับแล้ว", "Delivered");
    case "read": return tr("ผู้รับอ่านแล้ว", "Read");
    case "retryable": return tr("ยังไม่ถูกส่ง ลองใหม่ได้", "Not sent. Safe to retry");
    case "rejected": return tr("ปลายทางปฏิเสธ", "Rejected");
    case "queued": return tr("รอรัน", "Queued");
    case "running": return tr("กำลังรัน", "Running");
    case "succeeded": return tr("สำเร็จ", "Completed");
    case "failed": return tr("ล้มเหลว", "Failed");
    case "blocked": return tr("ถูกระงับ", "Blocked");
    case "skipped": return tr("ข้าม", "Skipped");
    case "merged": return tr("รวมรอบ", "Merged");
    case "interrupted": return tr("หยุดระหว่างรัน", "Interrupted");
    case "delivery_issue": return tr("ตรวจสอบการส่ง", "Check delivery");
    case "delivery_failed": return tr("ส่งไม่สำเร็จ", "Delivery failed");
    case "unconfirmed": return tr("ยังยืนยันการส่งไม่ได้", "Delivery unconfirmed");
    case "partial": return tr("ผลไม่ครบ", "Partial");
    case "no_data": return tr("ไม่พบข้อความ", "No data");
    case "no_match": return tr("ไม่ตรงเงื่อนไข", "No match");
    default: return tr("ไม่ทราบสถานะ", "Unknown status");
  }
}

export function runTone(status: string) {
  switch (status) {
    case "stalled": case "lease_expired": case "dead_letter":
    case "rejected": case "failed": case "blocked": case "interrupted": case "delivery_failed":
      return "text-danger";
    case "retrying": case "retryable": case "partial": case "unconfirmed": case "delivery_issue": case "skipped":
      return "text-amber-800 dark:text-amber-300";
    case "sent": case "accepted": case "delivered": case "read": case "succeeded": return "text-success";
    default: return "text-fg-2";
  }
}

export function parseRun(value: unknown) {
  if (!isRow(value) || !id(value.id) || !id(value.revision) || typeof value.matched_count !== "number"
    || typeof value.at !== "string" || typeof value.start_at !== "string" || typeof value.channel !== "string"
    || !Array.isArray(value.messages)) throw new Error("Invalid run");
  const messages = parseMessages(value.messages);
  const logic = Array.isArray(value.logic) ? value.logic.map(parseLogic) : [];
  const progress = Array.isArray(value.node_progress) ? value.node_progress.map(parseNodeProgress) : [];
  return { logic, progress, orders:value.unit === "order", status: typeof value.status === "string" ? value.status : "unknown", id: value.id, revision: value.revision, count: value.matched_count,
    at: value.at, startAt: value.start_at, endAt: typeof value.end_at === "string" ? value.end_at : value.at,
    timezone: typeof value.timezone === "string" ? value.timezone : "Asia/Bangkok", channel: value.channel, messages };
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
      || !Array.isArray(point.message_ids) || !point.message_ids.every(messageKey)) throw new Error("Invalid summary point");
    const ids: MessageKey[] = point.message_ids;
    return { text: point.text, ids };
  });
  const verifiedStatus: SummaryStatus = status;
  const rows = Array.isArray(value.rows) ? value.rows.map((row:unknown) => {
    if (!isRow(row) || typeof row.group !== "string" || (typeof row.value !== "number" &&
        !(value.field === "order_amount" && typeof row.value === "string" && /^-?\d+\.\d{2}$/.test(row.value)))) throw new Error("Invalid table row");
    return { group:row.group, value:row.value };
  }) : undefined;
  return { status: verifiedStatus, points, limited: value.limited,
    ...(rows && { rows, metric:String(value.metric), field:String(value.field) }) };
}

export function parseIntegrations(value: unknown) {
  if (!Array.isArray(value)) throw new Error("Invalid integrations");
  return value.map((row: unknown) => {
    if (!isRow(row) || !id(row.id) || typeof row.name !== "string" || typeof row.version !== "string") {
      throw new Error("Invalid integration");
    }
    return { id: row.id, name: row.name, version: row.version, attachment: row.attachment === true };
  });
}

export function parseDelivery(value: unknown): string {
  if (!isRow(value) || typeof value.status !== "string") throw new Error("Invalid delivery");
  return value.status;
}

export type DeliveryCard = {
  destination: string; sender: string | null; credential: "token" | "header" | "none"; recipient: string;
  approvedBy: string | null; method: string; address: string; payload: unknown;
};

export function parseDeliveryCard(value: unknown): DeliveryCard {
  if (!isRow(value) || typeof value.destination !== "string" || typeof value.recipient !== "string"
    || typeof value.method !== "string" || typeof value.address !== "string" || !("payload" in value)
    || (value.credential !== "token" && value.credential !== "header" && value.credential !== "none")) throw new Error("Invalid delivery review");
  const name = (item: unknown) => typeof item === "string" ? item : null;
  return { destination: value.destination, sender: name(value.sender), credential: value.credential, recipient: value.recipient,
    approvedBy: name(value.approved_by), method: value.method, address: value.address, payload: value.payload };
}

function reviewCode(value: unknown): string {
  if (!isRow(value) || typeof value.review !== "string" || !value.review) throw new Error("Invalid delivery review");
  return value.review;
}

/** The code proves which recipient and content were on screen. The server refuses a send without it. */
export function parseDeliveryReview(value: unknown) {
  return { card: parseDeliveryCard(value), review: reviewCode(value) };
}

export function parseScheduleReview(value: unknown) {
  if (!isRow(value) || !Array.isArray(value.actions)) throw new Error("Invalid delivery review");
  return { cards: value.actions.map(parseDeliveryCard), review: reviewCode(value) };
}

export function parseWorkspaceTemplates(value: unknown) {
  if (!Array.isArray(value)) throw new Error("Invalid report templates");
  return value.map((row: unknown) => {
    if (!isRow(row) || !id(row.id) || typeof row.name !== "string" || !isRow(row.template)) throw new Error("Invalid report template");
    const { layout, header, footer, logo, chart } = row.template;
    if ((layout !== "standard" && layout !== "executive") || typeof header !== "string" || typeof footer !== "string"
      || typeof logo !== "boolean" || typeof chart !== "boolean") throw new Error("Invalid report template");
    const template: ReportTemplate = { layout, header, footer, logo, chart };
    return { id: row.id, name: row.name, template };
  });
}

export function parseSimulation(value: unknown) {
  if (!Array.isArray(value)) throw new Error("Invalid simulation results");
  return value.map(item => {
    if (!isRow(item) || typeof item.id !== "string" || typeof item.status !== "string" ||
        !["accepted", "delivered", "read", "retryable", "restricted", "unconfirmed"].includes(item.status) ||
        typeof item.attempts !== "number" || !Number.isSafeInteger(item.attempts) || item.attempts < 0)
      throw new Error("Invalid simulation receipt");
    return { id: item.id, status: item.status, attempts: item.attempts };
  });
}

function parseAction(value: unknown) {
  const status = parseDelivery(value);
  const simulation = isRow(value) && value.simulation != null ? parseSimulation(value.simulation) : null;
  const attempts = isRow(value) && id(value.attempts) ? value.attempts : 0;
  if (!isRow(value) || !isRow(value.arguments)) return { status, attempts, simulation, fields: null };
  const fields = value.arguments;
  if (typeof fields.report !== "string" || typeof fields.workflow_name !== "string"
    || !id(fields.message_count)) throw new Error("Invalid report preview");
  return { status, attempts, simulation, fields: { report: fields.report, name: fields.workflow_name, count: fields.message_count } };
}

function parseCoverage(value: unknown) {
  if (value == null) return null;
  if (!isRow(value) || !id(value.total) || !id(value.incomplete) || value.incomplete > value.total
    || !isRow(value.reasons)) throw new Error("Invalid message coverage");
  const reasons = Object.entries(value.reasons).map(([reason, count]) => {
    if (!id(count)) throw new Error("Invalid coverage count");
    return { reason, count };
  });
  if (reasons.reduce((sum, item) => sum + item.count, 0) !== value.incomplete) throw new Error("Incomplete breakdown");
  // A Source counts selected accounts it could not read; every other node counts messages.
  const unit: "accounts" | "messages" = value.unit === "accounts" ? "accounts" : "messages";
  return { total: value.total, incomplete: value.incomplete, reasons, unit };
}

function parseLogic(value: unknown) {
  if (!isRow(value) || typeof value.node_id !== "string" || typeof value.skipped !== "boolean"
    || (value.kind !== "source" && value.kind !== "semantic" && value.kind !== "choice" && value.kind !== "condition" && !["extract","split","merge","wait","stop","loop","table"].includes(String(value.kind)) && value.kind !== "summary" && value.kind !== "action" && value.kind !== "artifacts")
    || !Array.isArray(value.branches)) throw new Error("Invalid logic result");
  const branches = value.branches.map((branch: unknown) => {
    if (!isRow(branch) || typeof branch.key !== "string" || typeof branch.selected !== "boolean"
      || typeof branch.room_count !== "number" || !Array.isArray(branch.message_ids)
      || !branch.message_ids.every(messageKey)) throw new Error("Invalid branch result");
    const ids: MessageKey[] = branch.message_ids;
    return { key: branch.key, label: typeof branch.label === "string" ? branch.label : null,
      count: typeof branch.message_count === "number" ? branch.message_count : branch.message_ids.length,
      selected: branch.selected, rooms: branch.room_count, ids };
  });
  const kind = value.kind as Exclude<StepKind, "manual" | "window" | "keyword">;
  return { id: value.node_id, kind, skipped: value.skipped, branches, scope: kind === "condition" ? conditionScopes.find(s => s === value.scope) ?? "dataset" : null, conditionGroup: value.condition_group === true || value.branches.some(b => isRow(b) && b.key === "default"),
    proposals: Array.isArray(value.proposals) ? value.proposals.map((item):Proposal => {
      if (!isRow(item) || typeof item.status !== "string" || (item.data != null && !isRow(item.data))
        || (item.task != null && typeof item.task !== "string") || (item.model != null && typeof item.model !== "string")
        || (item.evidence != null && (!Array.isArray(item.evidence) || !item.evidence.every(messageKey)))) throw new Error("Invalid proposal");
      return item as Proposal;
    }) : [],
    coverage: parseCoverage(value.coverage),
    inputCount: typeof value.input_count === "number" ? value.input_count : null,
    summary: value.summary == null ? null : parseSummary(value.summary),
    action: value.action == null ? null : parseAction(value.action),
    artifacts: value.artifacts == null ? null : parseArtifacts(value.artifacts) };
}

export type StepResult = {
  progress: RunNodeProgress;
  skippedBy: string | null;
  messages: ReturnType<typeof parseMessages>;
  output: { kind: "chain"; matched: number; rooms: number } | { kind: "logic"; logic: ReturnType<typeof parseLogic> };
};

export function parseStepRun(value: unknown): StepResult {
  if (!isRow(value) || !isRow(value.entry)) throw new Error("Invalid step result");
  const { entry } = value;
  const progress = parseNodeProgress(value.progress);
  const skippedBy = typeof value.skipped_by === "string" ? value.skipped_by : null;
  const messages = Array.isArray(value.messages) ? parseMessages(value.messages) : [];
  if (entry.kind === "manual" || entry.kind === "source" || entry.kind === "window" || entry.kind === "keyword") {
    if (typeof entry.input_count !== "number" || typeof entry.room_count !== "number") throw new Error("Invalid step result");
    return { progress, skippedBy, messages, output: { kind: "chain", matched: entry.input_count, rooms: entry.room_count } };
  }
  return { progress, skippedBy, messages, output: { kind: "logic", logic: parseLogic(entry) } };
}

export const order: StepKind[] = ["manual", "source", "window", "keyword", "semantic", "choice", "condition", "extract", "split", "merge", "loop", "wait", "stop", "table", "summary", "action", "artifacts"];
export const maxWorkflowNodes = 30;
const repeatableKinds = new Set<StepKind>(["semantic", "choice", "condition", "extract", "split", "merge", "loop", "wait", "stop", "table", "summary", "action"]);

export function canAddStep(nodes: Step[], kind: StepKind) {
  return nodes.length < maxWorkflowNodes && (repeatableKinds.has(kind) || !nodes.some(node => node.kind === kind));
}

export function stepNumber({ id, kind }: Pick<Step, "id" | "kind">) {
  const prefix = `${kind}-`;
  if (!id.startsWith(prefix)) return 1;
  const suffix = id.slice(prefix.length);
  const number = Number(suffix);
  return /^\d{1,9}$/.test(suffix) && number >= 2 ? number : 1;
}

const outputs: Partial<Record<StepKind, string[]>> = {
  semantic: ["match", "no_match", "uncertain", "error"],
  choice: ["complaint", "product_info", "product_usage", "other", "uncertain", "error"],
  condition: ["true", "false"],
  extract: ["valid","uncertain","invalid","unavailable"],
  split: ["customer","reply"], merge: ["done","error"], loop: ["done","error"], wait: ["done"], stop: [],
  table: ["success","artifacts"], summary: ["success", "artifacts"],
  artifacts: [],
  action: [],
};

type Translate = (thai: string, english: string) => string;

export function nodeOutputs(step: Step) {
  if (step.kind === "split" && step.mode === "copy") return ["left","right"];
  if (step.kind === "condition" && step.conditions?.operator === "switch") {
    return [...step.conditions.rules.map((_, index) => `case_${index + 1}`), "default"];
  }
  if (step.kind === "choice" && step.decision) {
    return [...step.decision.options.map(option => option.key), "uncertain", "error"];
  }
  return outputs[step.kind];
}

const decisionKinds: StepKind[] = ["semantic", "choice", "condition", "extract", "split", "merge", "loop", "wait", "stop", "table", "summary"];

export function isReport(step: Step | undefined) {
  return step?.kind === "summary" || step?.kind === "table";
}

/** Outputs that can feed an Action: a finished report, or any logic branch as an alert that needs no report. */
export function actionOutputs(step: Step): string[] {
  return isReport(step) ? ["success"] : nodeOutputs(step) ?? [];
}

/** Whether the Action sends its own message because no report comes before it. */
export function isAlert(definition: Definition, actionId: string) {
  const edge = definition.edges.find(item => item.target === actionId);
  return !!edge && !isReport(definition.nodes.find(node => node.id === edge.source));
}

/** File formats built from the same report the Action sends. */
export function reportFormats(definition: Definition, actionId: string): ArtifactFormat[] {
  const parent = definition.edges.find(edge => edge.target === actionId)?.source;
  const files = definition.edges.filter(edge => edge.source === parent && edge.branch === "artifacts").map(edge => edge.target);
  return definition.nodes.flatMap(node => node.kind === "artifacts" && files.includes(node.id) ? node.formats : []);
}

export type ConnectionBlocker =
  | { code: "self" | "manual_input" | "target_has_input" | "branch_used" | "action_input" | "artifacts_input"
      | "summary_output" | "terminal" | "cycle" | "keyword_first" }
  | { code: "order"; expected: StepKind[] };

export function connectionBlocker(graph: Definition, sourceId: string, targetId: string, branch: string | null): ConnectionBlocker | null {
  const source = graph.nodes.find(item => item.id === sourceId);
  const target = graph.nodes.find(item => item.id === targetId);
  if (!source || !target || source.id === target.id) return { code: "self" };
  if (target.kind === "manual") return { code: "manual_input" };
  if (source.kind === "action" || source.kind === "artifacts") return { code: "terminal" };
  if (target.kind !== "merge" && graph.edges.some(edge => edge.target === target.id)) return { code: "target_has_input" };
  if (target.kind === "action") return actionOutputs(source).includes(branch ?? "") ? null : { code: "action_input" };
  // An output continues to one node; Actions beside it do not take that place.
  if (graph.edges.some(edge => edge.source === source.id && edge.branch === branch
    && graph.nodes.find(node => node.id === edge.target)?.kind !== "action")) return { code: "branch_used" };
  if (target.kind === "artifacts") return (source.kind === "summary" || source.kind === "table") && branch === "artifacts" ? null : { code: "artifacts_input" };
  if (source.kind === "summary" || source.kind === "table") return { code: "summary_output" };
  const branches = nodeOutputs(source);
  if (branches) {
    if (!nodeOutputs(target) || !branch || !branches.includes(branch)) return { code: "order", expected: decisionKinds };
    const reachable = new Set([target.id]);
    for (let i = 0; i < graph.nodes.length; i++) {
      for (const edge of graph.edges) if (reachable.has(edge.source)) reachable.add(edge.target);
    }
    return reachable.has(source.id) ? { code: "cycle" } : null;
  }
  switch (source.kind) {
    case "manual": return target.kind === "source" ? null : { code: "order", expected: ["source"] };
    case "source": return target.kind === "window" ? null : { code: "order", expected: ["window"] };
    case "window":
      if (target.kind === "keyword") return null;
      if (graph.nodes.some(node => node.kind === "keyword")) return { code: "keyword_first" };
      return nodeOutputs(target) ? null : { code: "order", expected: ["keyword", ...decisionKinds] };
    case "keyword": return nodeOutputs(target) ? null : { code: "order", expected: decisionKinds };
  }
  return { code: "order", expected: [] };
}

const streamInputs: StepKind[] = ["window", "keyword", "semantic", "choice", "condition", "extract", "merge", "split", "loop", "wait"];
export const acceptedInputs: Record<StepKind, StepKind[]> = {
  manual: [], source: ["manual"], window: ["source"], keyword: ["window"],
  semantic: streamInputs,
  choice: streamInputs,
  condition: streamInputs,
  summary: streamInputs,
  extract: streamInputs, table: streamInputs, merge: streamInputs, split: streamInputs, wait: streamInputs, stop: streamInputs, loop: streamInputs,
  action: ["summary", "table", "semantic", "choice", "condition", "extract", "split", "merge", "loop", "wait"], artifacts: ["summary","table"],
};

export function nodeBranchName(step: Step, key: string, tr: Translate) {
  if (key === "error" && (step.kind === "loop" || step.kind === "merge")) return tr("ข้อผิดพลาด","Error");
  if (step.kind === "condition" && conditionMinimum(step) === null) return conditionOutcomeName(key, tr);
  return (step.kind === "choice" && step.decision?.options.find(option => option.key === key)?.label) || branchName(key, tr);
}

export function conditionMinimum(step: Extract<Step, { kind: "condition" }>) {
  if (!step.conditions) return step.minimum;
  if (step.conditions.operator === "switch" || step.conditions.rules.some(rule => rule.negate)) return null;
  const { rules } = step.conditions;
  return rules.length === 1 && rules[0].kind === "count" ? rules[0].minimum : null;
}

export function conditionOutcomeName(key: string, tr: Translate) {
  if (key === "default") return tr("อื่น ๆ", "Default");
  if (key.startsWith("case_")) return tr("กรณี ", "Case ") + key.slice(5);
  return key === "true" ? tr("ผ่านเงื่อนไข", "Conditions met") : tr("ไม่ผ่านเงื่อนไข", "Conditions not met");
}

export function upstreamBranchNodes(definition: Definition, nodeId: string) {
  const byId = new Map(definition.nodes.map(node => [node.id, node]));
  const incoming = new Map(definition.edges.map(edge => [edge.target, edge.source]));
  const seen = new Set([nodeId]);
  const sources: Step[] = [];
  let id = incoming.get(nodeId);
  while (id && !seen.has(id)) {
    seen.add(id);
    const node = byId.get(id);
    if (node?.kind === "merge") break;
    if (node?.kind === "choice" || node?.kind === "semantic" || node?.kind === "condition") sources.push(node);
    id = incoming.get(id);
  }
  return sources;
}

export function branchName(key: string, tr: Translate) {
  switch (key) {
    case "valid": return tr("ข้อมูลครบ","Valid");
    case "invalid": return tr("ผลผิดรูปแบบ","Invalid");
    case "unavailable": return tr("AI ไม่พร้อม","Unavailable");
    case "left": return tr("สำเนา 1","Copy 1");
    case "right": return tr("สำเนา 2","Copy 2");
    case "done": return tr("เสร็จแล้ว","Done");
    case "customer": return tr("ลูกค้า","Customer");
    case "reply": return tr("ผู้ตอบ","Replies");
    case "artifacts": return tr("เก็บไฟล์", "Save files");
    case "success": return tr("ส่งรายงาน", "Send report");
    case "match": return tr("ตรงเงื่อนไข", "Match");
    case "no_match": return tr("ไม่ตรงเงื่อนไข", "No match");
    case "uncertain": return tr("ยังตัดสินไม่ได้", "Uncertain");
    case "error": return tr("AI ตอบไม่ได้ (ระบบขัดข้อง)", "Decision error");
    case "complaint": return tr("ร้องเรียน", "Complaint");
    case "product_info": return tr("ขอข้อมูลสินค้า", "Product information");
    case "product_usage": return tr("ถามวิธีใช้สินค้า", "Product usage");
    case "other": return tr("เรื่องอื่น", "Other");
    case "true": return tr("ถึงจำนวนขั้นต่ำ", "Meets minimum");
    case "false": return tr("ต่ำกว่าจำนวนขั้นต่ำ", "Below minimum");
    default: return key;
  }
}

export function newStep(kind: StepKind, nodes: Step[] = [], heights: Partial<Record<string, number>> = {}): Step {
  const peers = nodes.filter(node => node.kind === kind);
  const number = peers.length ? Math.max(...peers.map(stepNumber)) + 1 : 1;
  const ids = new Set(nodes.map(node => node.id));
  let next = number;
  while (ids.has(next === 1 ? kind : `${kind}-${next}`)) next++;
  // One column after the furthest earlier stage, so missing stages leave no empty columns.
  const earlier = nodes.filter(node => order.indexOf(node.kind) < order.indexOf(kind));
  const x = earlier.length ? Math.max(...earlier.map(node => node.x)) + 205 : 0;
  // Below anything in this column, using measured heights so tall branch cards are cleared too.
  const gap = 40, newHeight = 120;
  let y = 50;
  for (let hit = nodes.find(overlaps); hit; hit = nodes.find(overlaps)) y = hit.y + (heights[hit.id] ?? newHeight) + gap;
  function overlaps(node: Step) {
    return Math.abs(node.x - x) < 190 && y < node.y + (heights[node.id] ?? newHeight) + gap && node.y < y + newHeight + gap;
  }
  const base = { id: next === 1 ? kind : `${kind}-${next}`, x, y };
  switch (kind) {
    case "manual": return { ...base, kind };
    case "source": return { ...base, kind, channel_id: null, thread_id: null, selection: null };
    case "window": return { ...base, kind, days: 1, period: "rolling", timezone: "Asia/Bangkok" };
    case "keyword": return { ...base, kind, words: [], match: "any" };
    case "semantic": return { ...base, kind, rule: "" };
    case "choice": return { ...base, kind, decision: null };
    case "condition": return { ...base, kind, scope: "conversation", minimum: 1, conditions: null };
    case "extract": return {...base,kind,task:"order",instruction:""};
    case "split": return {...base,kind,mode:"sender"};
    case "merge": return {...base,kind,empty:"continue"};
    case "loop": return {...base,kind,batch_size:100,max_iterations:100,until:""};
    case "wait": return {...base,kind,seconds:1};
    case "stop": return {...base,kind};
    case "table": return {...base,kind,group_by:"channel",field:"conversation",metric:"distinct",sort:"group",
      deduplicate:"none",transform:"none",required:[],labels:{},timezone:"Asia/Bangkok",retries:0,language:"th"};
    case "summary": return { ...base, kind, language: "th", focus: "" };
    case "action": return { ...base, kind, integration_id: null, integration_version: "" };
    case "artifacts": return { ...base, kind, formats: ["md"] };
  }
}

export function initialDefinition(): Definition {
  return {
    version: 1,
    nodes: order.slice(0, 3).reduce<Step[]>((nodes, kind) => [...nodes, newStep(kind, nodes)], []),
    edges: [{ source: "manual", target: "source", branch: null }, { source: "source", target: "window", branch: null }],
  };
}

const COLUMN = 205;
const ROW_GAP = 48;
const LANE = 200;

/**
 * Lays each input tree out by depth; a node shares its first child's lane so the main path stays straight.
 * "right" grows left to right (desktop); "down" grows top to bottom for narrow screens.
 */
export function arrangeSteps(graph: Definition, heights: Partial<Record<string, number>> = {}, direction: "right" | "down" = "right"): Definition {
  const children = new Map<string, string[]>();
  const branchOrder = (source: Step | undefined, branch: string | null) => {
    const outputs = source ? nodeOutputs(source) : undefined;
    return branch && outputs ? outputs.indexOf(branch) : 0;
  };
  const byId = new Map(graph.nodes.map(node => [node.id, node]));
  for (const edge of [...graph.edges].sort((a, b) => branchOrder(byId.get(a.source), a.branch) - branchOrder(byId.get(b.source), b.branch))) {
    children.set(edge.source, [...children.get(edge.source) ?? [], edge.target]);
  }
  const targets = new Set(graph.edges.map(edge => edge.target));
  const roots = graph.nodes.filter(node => !targets.has(node.id))
    .sort((a, b) => order.indexOf(a.kind) - order.indexOf(b.kind) || a.y - b.y);
  const height = (id: string) => heights[id] ?? 96;
  const laneSize = (id: string) => direction === "right" ? height(id) + ROW_GAP : LANE;
  const placed = new Map<string, { depth: number; lane: number }>();
  let cursor = direction === "right" ? 50 : 0;
  function place(id: string, depth: number): number {
    const kids = (children.get(id) ?? []).filter(kid => !placed.has(kid));
    placed.set(id, { depth, lane: cursor });
    const lanes = kids.map(kid => place(kid, depth + 1));
    const lane = lanes.length ? lanes[0] : cursor;
    placed.set(id, { depth, lane });
    cursor = Math.max(cursor, lane + laneSize(id));
    return lane;
  }
  for (const root of roots) place(root.id, 0);
  for (const node of graph.nodes) if (!placed.has(node.id)) place(node.id, 0);
  // Top-to-bottom rows are as tall as their tallest card.
  const rowTop: number[] = [];
  if (direction === "down") {
    const tallest: number[] = [];
    placed.forEach(({ depth }, id) => { tallest[depth] = Math.max(tallest[depth] ?? 0, height(id)); });
    tallest.forEach((size, depth) => { rowTop[depth + 1] = (rowTop[depth] ?? 0) + (size ?? 0) + ROW_GAP; });
    rowTop[0] = 0;
  }
  return { ...graph, nodes: graph.nodes.map(node => {
    const { depth, lane } = placed.get(node.id)!;
    return direction === "right" ? { ...node, x: depth * COLUMN, y: lane } : { ...node, x: lane, y: rowTop[depth] ?? 0 };
  }) };
}

export function parseHealth(value: unknown) {
  if (!isRow(value) || typeof value.required !== "boolean" || typeof value.status !== "string"
    || !["missing", "stale", "healthy", "expired", "stalled", "overdue"].includes(value.status)) throw new Error("Invalid health");
  const timestamp = (raw: unknown) => {
    if (raw === null) return null;
    if (typeof raw !== "string" || !Number.isFinite(Date.parse(raw))) throw new Error("Invalid time");
    return raw;
  };
  const seen = timestamp(value.last_seen_at);
  if (!seen && value.status === "healthy") throw new Error("Missing heartbeat");
  return { status: value.status, required: value.required, seen, oldest: timestamp(value.oldest_at) };
}

export function parseAudit(value: unknown) {
  if (!isRow(value) || !Array.isArray(value.events) || typeof value.more !== "boolean") throw new Error("Invalid history");
  return { more: value.more, events: value.events.map(row => {
    if (!isRow(row) || !id(row.id) || !id(row.revision) || typeof row.stage !== "string"
      || typeof row.status !== "string" || typeof row.at !== "string") throw new Error("Invalid event");
    return { id: row.id, revision: row.revision, stage: row.stage, status: row.status, at: row.at,
      node: typeof row.node_id === "string" ? row.node_id : null,
      due: typeof row.due_at === "string" ? row.due_at : null, reason: typeof row.reason === "string" ? row.reason : null,
      actor: id(row.actor_id) ? row.actor_id : null, job: id(row.job_id) ? row.job_id : null,
      run: id(row.run_id) ? row.run_id : null };
  }) };
}
