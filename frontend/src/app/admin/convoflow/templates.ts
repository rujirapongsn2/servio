import { isRow } from "@/lib/convohub-inbox";
import { parseDefinition, type Definition } from "./model";

type Copy = { th: string; en: string };
export type Rule = {
  enabled:boolean; timezone:string; weekdays:number[]; holidays:string[]; start:number; end:number;
  ack:number; reply:number; escalate:number; repeat:number|null; quiet:number|null; count_ai:boolean;
  first:string; backup:string; team:number[]; human:string[]; complaints:string[]; vip:string[];
  high:Record<string,string>; revision:number;
};
export type RulePatch = Partial<Pick<Rule, "ack" | "reply" | "escalate" | "first" | "backup" | "human" | "complaints" | "high">>;
type Card = Record<"name" | "trigger" | "result" | "setup" | "failure" | "expected", Copy> & { id: string; sample: { minute: number; sender: string; text: string }[] };
export type WorkflowTemplate = Card & { kind: "workflow"; definition: Definition; schedule: Record<string, unknown> };
export type RuleTemplate = Card & { kind: "rule"; rule: RulePatch };
export type Template = WorkflowTemplate | RuleTemplate;

function copy(value: unknown): Copy {
  if (!isRow(value) || typeof value.th !== "string" || typeof value.en !== "string") throw new Error("Invalid template");
  return { th: value.th, en: value.en };
}

const words = (value: unknown): value is string[] => Array.isArray(value) && value.every(item => typeof item === "string");

function parsePatch(value: unknown): RulePatch {
  if (!isRow(value)) throw new Error("Invalid template rule");
  const patch: RulePatch = {};
  for (const [key, item] of Object.entries(value)) {
    if ((key === "ack" || key === "reply" || key === "escalate") && typeof item === "number") patch[key] = item;
    else if ((key === "first" || key === "backup") && typeof item === "string") patch[key] = item;
    else if ((key === "human" || key === "complaints") && words(item)) patch[key] = item;
    else if (key === "high" && isRow(item) && words(Object.values(item))) patch.high = item as Record<string, string>;
    else throw new Error("Invalid template rule");
  }
  return patch;
}

export function parseTemplates(value: unknown): Template[] {
  if (!Array.isArray(value)) throw new Error("Invalid templates");
  return value.map((row: unknown) => {
    if (!isRow(row) || typeof row.id !== "string" || !Array.isArray(row.sample)) throw new Error("Invalid template");
    const card: Card = {
      id: row.id, name: copy(row.name), trigger: copy(row.trigger), result: copy(row.result),
      setup: copy(row.setup), failure: copy(row.failure), expected: copy(row.expected),
      sample: row.sample.map((line: unknown) => {
        if (!isRow(line) || typeof line.minute !== "number" || typeof line.sender !== "string" || typeof line.text !== "string") throw new Error("Invalid template sample");
        return { minute: line.minute, sender: line.sender, text: line.text };
      }),
    };
    if (row.kind === "rule") return { ...card, kind: "rule", rule: parsePatch(row.rule) };
    // A template only ever suggests a time. It can never arrive switched on.
    if (row.kind !== "workflow" || !isRow(row.schedule) || row.schedule.enabled !== false || row.schedule.deliver !== false) throw new Error("Invalid template");
    return { ...card, kind: "workflow", definition: parseDefinition(row.definition), schedule: row.schedule };
  });
}

/** Fills a channel rule from a template. Words are added, limits already set stay, and tracking is never switched on. */
export function applyRule(rule: Rule, patch: RulePatch): { rule: Rule; changed: (keyof RulePatch)[] } {
  const union = (current: string[], added: string[] = []) => {
    const known = new Set(current.map(word => word.toLowerCase()));
    return [...current, ...added.filter(word => !known.has(word.toLowerCase()))];
  };
  const next: Rule = { ...rule, ...patch, human: union(rule.human, patch.human), complaints: union(rule.complaints, patch.complaints),
    high: { ...patch.high, ...rule.high } };
  const keys = Object.keys(patch) as (keyof RulePatch)[];
  return { rule: next, changed: keys.filter(key => {
    const [before, after] = [rule[key], next[key]];
    return typeof after === "object" ? Object.keys(after).length !== Object.keys(before).length : after !== before;
  }) };
}
