import { useEffect, useState } from "react";
import { workflowRequest } from "@/lib/team-workflow";
import { isRow } from "@/lib/convohub-inbox";
import { periods, type Step } from "./model";

export type WindowStep = Extract<Step, { kind: "window" }>;
type Translate = (th: string, en: string) => string;
type Props = { step: WindowStep; workflowId?: number; locale: string; tr: Translate };
const control = "min-w-0 w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm";

export function periodLabel(step: WindowStep, tr: Translate) {
  const labels = {
    rolling: step.days === 7 ? tr("ย้อนหลัง 7 วัน", "Last 7 days") : tr("ย้อนหลัง 24 ชั่วโมง", "Last 24 hours"),
    today: tr("วันนี้", "Today"), yesterday: tr("เมื่อวาน", "Yesterday"),
    this_week: tr("สัปดาห์นี้", "This week"), last_week: tr("สัปดาห์ก่อน", "Last week"),
    this_month: tr("เดือนนี้", "This month"), last_month: tr("เดือนก่อน", "Last month"),
    since_success: tr("ตั้งแต่รอบสำเร็จล่าสุด", "Since last success"), custom: tr("กำหนดเอง", "Custom"),
  };
  return labels[step.period];
}

export function windowLabel(start: string, end: string, timeZone: string, locale: string) {
  const format = new Intl.DateTimeFormat(locale, { timeZone, dateStyle: "medium", timeStyle: "medium", hourCycle: "h23" });
  return format.format(new Date(start)) + " – " + format.format(new Date(end)) + " · " + timeZone;
}

export function WindowPreview({ step, workflowId, locale, tr, schedule }: Props & { schedule?: object }) {
  const body = JSON.stringify({ window: step, schedule });
  const path = "/convoflow/windows/preview" + (workflowId ? "?workflow_id=" + workflowId : "");
  const [result, setResult] = useState<{key:string; label:string; first:boolean}>();
  const key = JSON.stringify([body, path, locale]);
  useEffect(() => {
    const abort = new AbortController();
    const timer = setTimeout(() => {
      workflowRequest(path, { method:"POST", body, signal:abort.signal }).then(value => {
        if (!isRow(value) || typeof value.start !== "string" || typeof value.end !== "string"
          || typeof value.timezone !== "string") throw new Error("Invalid preview");
        const label = windowLabel(value.start, value.end, value.timezone, locale);
        if (!abort.signal.aborted) setResult({key, label, first:value.first === true});
      }).catch(() => { if (!abort.signal.aborted) setResult({key, label:"", first:false}); });
    }, 250);
    return () => { clearTimeout(timer); abort.abort(); };
  }, [body, path, locale, key]);
  return <p role="status" className="break-words text-xs text-fg-2">
    {result?.key !== key ? "…" : !result.label ? tr("ตรวจสอบช่วงเวลาและเขตเวลา", "Check dates and time zone") :
      <>{schedule ? tr("ข้อมูลรอบถัดไป", "Next run data") : tr("ถ้ารันตอนนี้", "If run now")} · {result.label}
        {" · "}{tr("ไม่รวมเวลาสิ้นสุด", "End excluded")}
        {result.first && tr(" · รอบแรกย้อนหลัง 24 ชั่วโมง", " · First run uses 24 hours")}</>}
  </p>;
}

export function WindowSettings({ update, ...props }: Props & { update: (step: WindowStep) => void }) {
  const { step, tr } = props;
  return <div className="grid min-w-0 gap-3">
    <label className="grid gap-1">{tr("ช่วงข้อมูล", "Data window")}
      <select className={control} value={step.period === "rolling" && step.days === 7 ? "seven" : step.period}
        onChange={event => {
          const value = event.target.value;
          const period = periods.find(p => p === value) ?? "rolling";
          update({ ...step, period, days: value === "seven" ? 7 : 1, start: undefined, end: undefined });
        }}>
        {periods.map(period => <option key={period} value={period}>{periodLabel({...step, days:1, period}, tr)}</option>)}
        <option value="seven">{periodLabel({...step, period:"rolling", days:7}, tr)}</option>
      </select>
    </label>
    <label className="grid gap-1">{tr("เขตเวลาของข้อมูล", "Data time zone")}
      <input className={control} list="flow-zones" value={step.timezone} maxLength={64}
        onChange={event => update({...step, timezone:event.target.value})} />
      <datalist id="flow-zones">{["Asia/Bangkok", "UTC", "Asia/Tokyo", "America/New_York", "Europe/London"].map(zone =>
        <option key={zone} value={zone} />)}</datalist>
    </label>
    {step.period === "custom" && (["start", "end"] as const).map(field =>
      <label key={field} className="grid gap-1">{field === "start" ? tr("เริ่ม", "Start") : tr("สิ้นสุด (ไม่รวม)", "End (exclusive)")}
        <input className={control} type="datetime-local" value={step[field] ?? ""}
          onChange={event => update({...step, [field]: event.target.value})} />
      </label>)}
    <WindowPreview {...props} />
  </div>;
}
