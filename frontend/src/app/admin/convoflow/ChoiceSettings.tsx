"use client";

import { useEffect, useState } from "react";
import { Plus, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { workflowRequest } from "@/lib/team-workflow";
import { branchName, parseChoiceDefaults, type ChoiceDecision, type ChoiceOption } from "./model";
import { RouteCard, type NodeRouting } from "./NodeRoutes";

type Translate = (th: string, en: string) => string;
const control = "min-w-0 w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm";
export function ChoiceSettings({ decision, routing, onChange, tr }: {
  decision: ChoiceDecision | null;
  routing: NodeRouting;
  onChange: (config: ChoiceDecision, removed?: string) => void;
  tr: Translate;
}) {
  const [defaults, setDefaults] = useState<ReturnType<typeof parseChoiceDefaults>>([]);
  const [loadError, setLoadError] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const needsDefaults = decision === null && defaults.length === 0;
  useEffect(() => {
    if (!needsDefaults) return;
    const abort = new AbortController();
    workflowRequest("/convoflow/choice-defaults", { signal: abort.signal })
      .then(parseChoiceDefaults)
      .then(options => { if (!abort.signal.aborted) setDefaults(options); })
      .catch(() => { if (!abort.signal.aborted) setLoadError(true); });
    return () => abort.abort();
  }, [attempt, needsDefaults]);

  if (needsDefaults) return loadError
    ? <div className="grid gap-2"><p role="alert">{tr("โหลดตัวเลือกเริ่มต้นไม่สำเร็จ", "Could not load the default options.")}</p>
      <Button variant="outline" size="sm" onClick={() => { setLoadError(false); setAttempt(value => value + 1); }}>{tr("ลองอีกครั้ง", "Retry")}</Button></div>
    : <p role="status" className="text-fg-2">{tr("กำลังโหลดตัวเลือก…", "Loading options…")}</p>;

  const config = decision ?? {
    options: defaults.map(option => ({ ...option, label: branchName(option.key, tr) })),
    instructions: "", min_confidence: null, min_probability: null, min_margin: null,
  };
  function updateOption(key: string, fields: Partial<Pick<ChoiceOption, "label" | "criterion">>) {
    onChange({ ...config, options: config.options.map(option => option.key === key ? { ...option, ...fields } : option) });
  }
  function addOption() {
    const labels = new Set(config.options.map(option => option.label.trim().toLowerCase()));
    let index = config.options.length + 1;
    const labelFor = (number: number) => tr(`ตัวเลือก ${number}`, `Option ${number}`);
    while (labels.has(labelFor(index).toLowerCase())) index++;
    onChange({ ...config, options: [...config.options, {
      key: `option_${crypto.randomUUID().replaceAll("-", "").slice(0, 20)}`, label: labelFor(index), criterion: "",
    }] });
  }
  function removeOption(option: ChoiceOption) {
    const route = routing.routeFor(option.key);
    if ((route.destination || route.actions.length > 0) && !window.confirm(tr(
      `ลบตัวเลือก “${option.label}” และเส้นเชื่อมของกิ่งนี้หรือไม่?`,
      `Remove “${option.label}” and its connection?`,
    ))) return;
    onChange({ ...config, options: config.options.filter(item => item.key !== option.key) }, option.key);
  }
  const thresholds = [
    ["min_confidence", tr("ความมั่นใจขั้นต่ำ", "Minimum confidence")],
    ["min_probability", tr("ความน่าจะเป็นของตัวเลือกอันดับหนึ่ง", "Minimum top-option probability")],
    ["min_margin", tr("ผลต่างขั้นต่ำจากอันดับสอง", "Minimum margin over second option")],
  ] as const;
  return <div className="grid min-w-0 gap-3">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h3 className="font-medium">{tr("ตัวเลือก", "Options")}</h3>
      <Button variant="outline" size="sm" disabled={config.options.length >= 8} onClick={addOption}>
        <Plus aria-hidden />{tr("เพิ่มตัวเลือก", "Add option")}
      </Button>
    </div>
    {config.options.map((option, index) => {
      const label = option.label.trim() || tr(`ตัวเลือก ${index + 1}`, `Option ${index + 1}`);
      return <RouteCard key={option.key} label={label} route={routing.routeFor(option.key)} tr={tr}
        onChange={target => routing.onChange(option.key, target)}
        onAction={(target, connected) => routing.onAction(option.key, target, connected)}>
          <label className="grid gap-1">{tr("ชื่อกิ่ง", "Branch name")}
            <input className={control} maxLength={60} value={option.label} onChange={event => updateOption(option.key, { label: event.target.value })} />
          </label>
          <label className="grid gap-1">{tr("เกณฑ์การเลือก (ไม่บังคับ)", "Selection criterion (optional)")}
            <textarea className={control} rows={2} maxLength={160} value={option.criterion}
              onChange={event => updateOption(option.key, { criterion: event.target.value })} />
          </label>
          <Button variant="ghost" size="sm" className="w-fit text-danger" disabled={config.options.length <= 2}
            onClick={() => removeOption(option)}><Trash2 aria-hidden />{tr("ลบตัวเลือก", "Remove option")}</Button>
      </RouteCard>;
    })}
    <section aria-label={tr("กิ่งสำรอง", "Fallback branches")} className="grid gap-2">
      <h3 className="font-medium">{tr("กิ่งสำรอง", "Fallback branches")}</h3>
      {["uncertain", "error"].map(key => {
        const label = branchName(key, tr);
        return <RouteCard key={key} label={label} route={routing.routeFor(key)} tr={tr}
          onChange={target => routing.onChange(key, target)}
          onAction={(target, connected) => routing.onAction(key, target, connected)}
          description={key === "uncertain"
              ? tr("เมื่อไม่มีตัวเลือกที่เหมาะสม หรือคะแนนต่ำกว่าเกณฑ์", "When no option fits or the scores are below threshold.")
              : tr("เมื่อ AI ตอบไม่ได้เพราะระบบขัดข้อง", "When the Decision Model cannot complete the decision.")} />;
      })}
    </section>
    <details className="rounded-lg border border-border px-2.5 py-2">
      <summary className="cursor-pointer font-medium">{tr("ตั้งค่าการตัดสินของ AI", "Decision Model settings")}</summary>
      <div className="mt-2 grid gap-2">
        <label className="grid gap-1">{tr("คำสั่งจำแนก (ไม่บังคับ)", "Classification instructions (optional)")}
          <textarea className={control} rows={3} maxLength={240} value={config.instructions}
            onChange={event => onChange({ ...config, instructions: event.target.value })} />
        </label>
        <p className="text-xs text-fg-2">{tr("ค่า 0–1 เว้นว่างเพื่อใช้ค่าของระบบ", "Use 0–1. Leave blank for server defaults.")}</p>
        {thresholds.map(([key, label]) => <label key={key} className="grid gap-1">{label}
          <input className={control} type="number" min={0} max={1} step="any" value={config[key] ?? ""}
            onChange={event => onChange({ ...config, [key]: event.target.value === "" ? null : event.target.valueAsNumber })} />
        </label>)}
      </div>
    </details>
  </div>;
}
