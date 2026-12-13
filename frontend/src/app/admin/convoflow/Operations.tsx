"use client";

import { useEffect, useState } from "react";
import { Button } from "@/components/ui/Button";
import { workflowRequest } from "@/lib/team-workflow";
import { parseAudit, parseHealth, runLabel, runTone } from "./model";
import { reasonLabel } from "./ScheduleSettings";

type Translate = (th: string, en: string) => string;

export function WorkerHealth({ scope, locale, tr }: { scope: string; locale: string; tr: Translate }) {
  const [health, setHealth] = useState<ReturnType<typeof parseHealth>>();
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const abort = new AbortController();
    const path = "/convoflow/health" + (scope === "personal" ? "" : `?workspace_id=${scope}`);
    let timer: ReturnType<typeof setTimeout>;
    async function refresh() {
      try {
        const data = parseHealth(await workflowRequest(path, { signal: abort.signal }));
        if (!abort.signal.aborted) { setHealth(data); setFailed(false); }
      } catch {
        if (!abort.signal.aborted) setFailed(true);
      } finally {
        if (!abort.signal.aborted) timer = setTimeout(refresh, 30000);
      }
    }
    void refresh();
    return () => { abort.abort(); clearTimeout(timer); };
  }, [scope]);
  if (failed) return <p role="alert" className="text-sm text-danger">{tr("ตรวจสถานะ Worker ไม่ได้", "Worker check unavailable")}</p>;
  if (!health) return null;
  const warning = health.required && health.status !== "healthy";
  const labels: Record<string, string> = {
    healthy: tr("พร้อม", "Healthy"), stale: tr("ขาดการติดต่อ", "Offline"),
    missing: tr("ยังไม่พบสัญญาณ", "No heartbeat yet"), overdue: tr("มีรอบตกค้าง", "Overdue schedule"),
    stalled: tr("งานค้างแม้ Worker ยังเชื่อมต่อ", "Job stalled despite heartbeat"),
    expired: tr("มีงานหมดอายุการรับสิทธิ์", "Expired job lease"),
  };
  return <div role={warning ? "alert" : "status"} className="flex flex-wrap gap-x-4 gap-y-1 text-sm text-fg-2">
    <span className={warning ? "font-medium text-danger" : health.status === "healthy" ? "text-success" : ""}>
      Worker · {labels[health.status]}
    </span>
    {health.seen && <span>{tr("ติดต่อล่าสุด", "Last heartbeat")} {new Date(health.seen).toLocaleString(locale)}</span>}
    {health.oldest && <span>{tr("งานเก่าสุด", "Oldest pending")} {new Date(health.oldest).toLocaleString(locale)}</span>}
  </div>;
}

export function AuditHistory({ workflowId, runId, tr, date }: {
  workflowId: number; runId?: number; tr: Translate; date: (value: string) => string;
}) {
  const [open, setOpen] = useState(false);
  const [field, setField] = useState("run_id");
  const [identifier, setIdentifier] = useState("");
  const [filter, setFilter] = useState("");
  const [pages, setPages] = useState<number[]>([]);
  const [result, setResult] = useState<ReturnType<typeof parseAudit>>();
  const [error, setError] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const cursor = pages.at(-1);
  useEffect(() => {
    if (!open) return;
    const abort = new AbortController();
    const params = new URLSearchParams(filter);
    if (cursor) params.set("before", String(cursor));
    setResult(undefined);
    setError(false);
    workflowRequest(`/convoflow/workflows/${workflowId}/audit?${params}`, { signal: abort.signal })
      .then(parseAudit).then(data => { if (!abort.signal.aborted) setResult(data); })
      .catch(() => { if (!abort.signal.aborted) setError(true); });
    return () => abort.abort();
  }, [open, workflowId, filter, cursor, refresh]);

  function search(key: string, value: string) {
    setIdentifier(value);
    setField(key);
    setFilter(value ? `${key}=${value}` : "");
    setPages([]);
    setRefresh(n => n + 1);
  }
  const stages: Record<string, string> = {
    manual: tr("สั่งรัน", "Manual"), schedule: tr("ตารางเวลา", "Schedule"), claim: tr("รับงาน", "Claim"),
    job: tr("งาน", "Job"), run: tr("ประมวลผล", "Run"), step: tr("ทดสอบขั้นตอน", "Step"),
    settings: tr("แก้ตาราง", "Schedule settings"), review: tr("ตรวจงาน", "Review"),
    delivery: tr("ส่งรายงาน", "Delivery"),
  };
  return <details className="min-w-0 rounded-xl border border-border bg-surface p-3 text-sm"
    onToggle={event => setOpen(event.currentTarget.open)}>
    <summary className="cursor-pointer font-medium">{tr("ประวัติการทำงาน", "Execution audit")}</summary>
    {open && <>
      <form className="my-3 flex flex-wrap items-end gap-2" onSubmit={event => { event.preventDefault(); search(field, identifier); }}>
        <label className="grid gap-1">{tr("ค้นจาก", "Search by")}
          <select className="rounded border border-border bg-surface p-1" value={field} onChange={e => setField(e.target.value)}>
            <option value="run_id">Run ID</option><option value="job_id">Job ID</option>
          </select>
        </label>
        <label className="grid gap-1">{tr("หมายเลข", "ID")}
          <input className="w-28 rounded border border-border bg-surface p-1" value={identifier} inputMode="numeric"
            pattern="[1-9][0-9]*" onChange={e => setIdentifier(e.target.value)} />
        </label>
        <Button size="sm" type="submit">{tr("ค้นหา", "Search")}</Button>
        {runId && <Button type="button" size="sm" variant="outline" onClick={() => search("run_id", String(runId))}>Run #{runId}</Button>}
        {filter && <Button type="button" size="sm" variant="outline" onClick={() => search("run_id", "")}>{tr("ทั้งหมด", "All")}</Button>}
      </form>
      {error ? <p role="alert">{tr("โหลดประวัติไม่ได้", "History unavailable")}</p>
        : !result ? <p role="status">{tr("กำลังโหลด…", "Loading…")}</p>
        : !result.events.length ? <p>{tr("ไม่พบประวัติ", "No events")}</p> :
          <ol className="max-h-80 divide-y divide-border overflow-auto">
            {result.events.map(item => <li key={item.id} className="flex flex-wrap items-baseline gap-x-3 gap-y-1 py-2">
              <time className="text-xs text-fg-2">{date(item.at)}</time>
              <span>{stages[item.stage] ?? item.stage}</span>
              <span className={runTone(item.status)}>{runLabel(item.status, tr)}</span>
              {item.node && <span className="break-all text-xs text-fg-2">Node · {item.node}</span>}
              {item.reason && <span>{reasonLabel(item.reason, tr)}</span>}
              {item.due && ["schedule", "settings"].includes(item.stage) && <span>{tr("กำหนด", "Due")} {date(item.due)}</span>}
              {item.job && <span>Job #{item.job}</span>}{item.run && <span>Run #{item.run}</span>}
              <span className="text-xs text-fg-2">v{item.revision} · {tr("บัญชี", "Account")} {item.actor ? `#${item.actor}` : "—"}</span>
            </li>)}
          </ol>}
      {pages.length > 0 && <Button size="sm" variant="outline" onClick={() => setPages(pages.slice(0, -1))}>{tr("ใหม่กว่า", "Newer")}</Button>}
      {result?.more && result.events.length > 0 && <Button size="sm" variant="outline"
        onClick={() => setPages([...pages, result.events[result.events.length - 1].id])}>{tr("เก่ากว่า", "Older")}</Button>}
    </>}
  </details>;
}
