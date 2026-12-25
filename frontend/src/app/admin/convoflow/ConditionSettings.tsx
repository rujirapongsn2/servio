import { useId, useState } from "react";
import { ChevronRight, Plus, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { compareFields, comparators, maxMessageThreshold, nodeBranchName, nodeOutputs, type ConditionGroup, type ConditionRule, type Step } from "./model";

type Translate = (th: string, en: string) => string;
const control = "min-w-0 w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm";

export function ConditionSettings({ minimum, conditions, upstream, title, onChange, tr, linked }: {
  minimum: number;
  linked: boolean;
  conditions: ConditionGroup | null;
  upstream: Step[];
  title: (step: Step) => string;
  onChange: (conditions: ConditionGroup) => void;
  tr: Translate;
}) {
  const group = conditions ?? { operator: "all", rules: [{ kind: "count", minimum }] } satisfies ConditionGroup;
  const [expanded, setExpanded] = useState<number | null>(null);
  const panelId = useId();
  function update(index: number, rule: ConditionRule) {
    onChange({ ...group, rules: group.rules.map((item, i) => i === index ? rule : item) });
  }
  return <section aria-label={tr("เงื่อนไข", "Conditions")} className="grid gap-3">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h3 className="font-medium">{tr("เงื่อนไข", "Conditions")}</h3>
      <Button variant="ghost" size="sm" className="px-1 text-brand" disabled={group.rules.length >= 8}
        onClick={() => {
          setExpanded(group.rules.length);
          onChange({ ...group, rules: [...group.rules, { kind: "count", minimum: 1 }] });
        }}>
        <Plus aria-hidden />{tr("เพิ่มเงื่อนไข", "Add condition")}
      </Button>
    </div>
    <label className="grid gap-1">
      {tr("วิธีรวมเงื่อนไข", "Combine conditions")}
      <select className={control} title={linked ? tr("ถอดสายออกก่อนเปลี่ยนชนิดกิ่ง", "Disconnect outputs to change branch type") : undefined} disabled={linked && group.operator === "switch"} value={group.operator}
        onChange={event => onChange({ ...group, operator: event.target.value as ConditionGroup["operator"] })}>
        <option value="all">{tr("ผ่านทุกเงื่อนไข (AND)", "All conditions (AND)")}</option>
        <option disabled={linked} value="switch">{tr("ทางแรกที่ตรง (Switch)", "First match (Switch)")}</option>
        <option value="any">{tr("ผ่านอย่างน้อยหนึ่งเงื่อนไข (OR)", "Any condition (OR)")}</option>
      </select>
    </label>
    {group.rules.map((rule, index) => {
      const source = rule.kind === "branch" ? upstream.find(node => node.id === rule.node_id) : undefined;
      const branches = source ? nodeOutputs(source) ?? [] : [];
      const number = index + 1;
      const branch = rule.kind === "branch" && rule.branch && branches.includes(rule.branch) ? rule.branch : null;
      const label = rule.kind === "compare" ? `${rule.field} ${rule.op} ${rule.value}` : rule.kind === "count" ? tr(`จำนวนข้อความ ≥ ${rule.minimum}`, `Message count ≥ ${rule.minimum}`)
        : rule.kind === "keyword" ? rule.term.trim()
          ? rule.match === "contains" ? tr(`มีคำว่า “${rule.term}”`, `Contains “${rule.term}”`) : tr(`ไม่มีคำว่า “${rule.term}”`, `Excludes “${rule.term}”`)
          : tr("ระบุคำค้น", "Enter a keyword")
        : source && branch ? `${title(source)} · ${nodeBranchName(source, branch, tr)}` : tr("เลือกผลจากขั้นตอนก่อนหน้า", "Select an upstream result");
      return <div key={index} className="min-w-0 rounded-lg border border-border">
        <button type="button" aria-expanded={expanded === index} aria-controls={`${panelId}-${index}`}
          className="flex min-h-9 w-full items-center justify-between gap-2 rounded-lg px-2.5 py-1.5 text-start font-medium hover:bg-hover focus-visible:outline-2 focus-visible:outline-brand"
          onClick={() => setExpanded(expanded === index ? null : index)}>
          <span className="min-w-0 wrap-anywhere">{rule.negate && "NOT "}{label}</span>
          <ChevronRight size={15} className={`shrink-0 text-fg-2 ${expanded === index ? "rotate-90" : ""}`} aria-hidden />
        </button>
        <fieldset id={`${panelId}-${index}`} hidden={expanded !== index} className="min-w-0 space-y-2 border-t border-border p-2.5">
        <legend className="sr-only">{tr(`เงื่อนไข ${number}`, `Condition ${number}`)}</legend>
        <label className="grid gap-1">{tr("ประเภทเงื่อนไข", "Condition type")}
          <select className={control} value={rule.kind} onChange={event => {
            const kind = event.target.value;
            update(index, kind === "compare" ? { kind, field: "sender", op: "eq", value: "customer" } : kind === "keyword" ? { kind, term: "", match: "contains" }
              : kind === "branch" ? { kind, node_id: null, branch: null } : { kind: "count", minimum: 1 });
          }}>
            <option value="compare">{tr("เปรียบเทียบข้อมูล", "Compare field")}</option>
            <option value="count">{tr("จำนวนข้อความ", "Message count")}</option>
            <option value="keyword">{tr("คำค้นในข้อความ", "Keyword in messages")}</option>
            <option value="branch">{tr("ผลจากขั้นตอนก่อนหน้า", "Upstream branch result")}</option>
          </select>
        </label>
        <label className="flex items-center gap-2"><input type="checkbox" checked={!!rule.negate}
          onChange={event => update(index, { ...rule, negate: event.target.checked })} />{tr("กลับผล (NOT)", "Negate (NOT)")}</label>
        {rule.kind === "compare" && <>
          <label className="grid gap-1">{tr("ข้อมูล", "Field")}
            <select className={control} value={rule.field} onChange={event => {
              const field = event.target.value as typeof rule.field;
              update(index, { ...rule, field, op: "eq", value: { order_amount:"0", order_quantity:"1", currency:"THB", order_status:"confirmed", sender: "customer", status: "received", message_type: "text", count: "1", date: new Date().toISOString() }[field] });
            }}>{compareFields.map(f => <option key={f} value={f}>{tr({ order_amount:"ยอดสุทธิ", order_quantity:"จำนวนสินค้าสุทธิ", currency:"สกุลเงิน", order_status:"สถานะคำสั่งซื้อ", sender:"ผู้ส่ง", status:"สถานะ", message_type:"ประเภทข้อความ", count:"จำนวนข้อความ", date:"เวลาเกิดเหตุการณ์" }[f], f)}</option>)}</select>
          </label>
          {["count", "date", "order_amount", "order_quantity"].includes(rule.field) && <label className="grid gap-1">{tr("เปรียบเทียบ", "Operator")}
            <select className={control} value={rule.op} onChange={event => update(index, { ...rule, op: event.target.value as typeof rule.op })}>
              {comparators.map(op => <option key={op} value={op}>{({eq:"=",lt:"<",le:"≤",gt:">",ge:"≥"})[op]}</option>)}
            </select></label>}
          <label className="grid gap-1">{rule.field === "date" ? tr("เวลา ISO 8601 พร้อมเขตเวลา", "ISO 8601 with offset") : tr("ค่า", "Value")}
            {rule.field === "sender" ? <select className={control} value={rule.value} onChange={e => update(index, {...rule, value:e.target.value})}>
              <option value="customer">{tr("ลูกค้า","Customer")}</option><option value="operator">{tr("เจ้าหน้าที่","Operator")}</option><option value="ai">AI</option>
            </select> : <input className={control} maxLength={100} type={rule.field === "count" ? "number" : "text"} min={0} value={rule.value}
              onChange={e => update(index, {...rule, value:e.target.value})} />}
          </label>
        </>}
        {rule.kind === "count" && <label className="grid gap-1">{tr("จำนวนข้อความขั้นต่ำ", "Minimum messages")}
          <input type="number" className={control} min={1} max={maxMessageThreshold} value={rule.minimum} onChange={event =>
            update(index, { ...rule, minimum: Math.min(maxMessageThreshold, Math.max(1, Math.trunc(event.target.valueAsNumber) || 1)) })} />
        </label>}
        {rule.kind === "keyword" && <>
          <label className="grid gap-1">{tr("การค้นหา", "Match")}
            <select className={control} value={rule.match}
              onChange={event => update(index, { ...rule, match: event.target.value === "not_contains" ? "not_contains" : "contains" })}>
              <option value="contains">{tr("มีข้อความที่พบคำค้น", "Any message contains keyword")}</option>
              <option value="not_contains">{tr("ไม่มีข้อความที่พบคำค้น", "No message contains keyword")}</option>
            </select>
          </label>
          <label className="grid gap-1">{tr("คำค้น", "Keyword")}
            <input className={control} maxLength={100} value={rule.term} onChange={event => update(index, { ...rule, term: event.target.value })} />
          </label>
        </>}
        {rule.kind === "branch" && <>
          <label className="grid gap-1">{tr("ขั้นตอนต้นทาง", "Upstream node")}
            <select className={control} value={source?.id ?? ""} onChange={event =>
              update(index, { ...rule, node_id: event.target.value || null, branch: null })}>
              <option value="">{tr("เลือกขั้นตอน", "Select a node")}</option>
              {upstream.map(node => <option key={node.id} value={node.id}>{title(node)}</option>)}
            </select>
          </label>
          <label className="grid gap-1">{tr("กิ่งที่ข้อมูลเดินทางผ่าน", "Branch the input came through")}
            <select className={control} disabled={!source} value={rule.branch ?? ""}
              onChange={event => update(index, { ...rule, branch: event.target.value || null })}>
              <option value="">{tr("เลือกกิ่ง", "Select a branch")}</option>
              {source && branches.map(key => <option key={key} value={key}>{nodeBranchName(source, key, tr)}</option>)}
            </select>
          </label>
          {!upstream.length && <p className="text-xs text-fg-2">{tr("ต่อกับขั้นตอนที่แยกผลเป็นกิ่งก่อน", "Connect an upstream node with branch outcomes first.")}</p>}
        </>}
        {group.rules.length > 1 && <Button variant="ghost" size="sm" className="w-fit text-danger"
          disabled={linked && group.operator === "switch"} aria-label={tr(`ลบเงื่อนไข ${number}`, `Remove condition ${number}`)}
          onClick={() => {
            setExpanded(null);
            onChange({ ...group, rules: group.rules.filter((_, i) => i !== index) });
          }}>
          <Trash2 aria-hidden />{tr("ลบเงื่อนไข", "Remove condition")}
        </Button>}
        </fieldset>
      </div>;
    })}
  </section>;
}
