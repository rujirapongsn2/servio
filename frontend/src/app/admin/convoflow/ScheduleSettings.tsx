"use client";

import { useEffect, useState } from "react";

import { CalendarClock, ChevronDown } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { DeliveryReview } from "./DeliveryReview";
import { id, jobStatus, missedPolicy, type MissedPolicy, parseScheduleReview, runLabel, runTone, scheduleRows } from "./model";
import { isRow } from "@/lib/convohub-inbox";
import { WindowPreview, type WindowStep } from "./WindowSettings";
import { workflowRequest } from "@/lib/team-workflow";

const commonZones: [string, string, string][] = [
  ["Asia/Bangkok", "เวลาประเทศไทย (Asia/Bangkok)", "Thailand (Asia/Bangkok)"],
  ["Asia/Singapore", "สิงคโปร์ (Asia/Singapore)", "Singapore (Asia/Singapore)"],
  ["Asia/Ho_Chi_Minh", "เวียดนาม (Asia/Ho_Chi_Minh)", "Vietnam (Asia/Ho_Chi_Minh)"],
  ["Asia/Jakarta", "อินโดนีเซียตะวันตก (Asia/Jakarta)", "Western Indonesia (Asia/Jakarta)"],
  ["Asia/Tokyo", "ญี่ปุ่น (Asia/Tokyo)", "Japan (Asia/Tokyo)"],
  ["UTC", "UTC", "UTC"],
];
// Browsers list some zones under legacy aliases (Asia/Saigon for Asia/Ho_Chi_Minh), so options are deduplicated by the zone they resolve to.
function canonical(zone: string) {
  try {
    return new Intl.DateTimeFormat("en-US", { timeZone: zone }).resolvedOptions().timeZone;
  } catch {
    return zone;
  }
}
const seenZones = new Set(commonZones.map(([zone]) => canonical(zone)));
const otherZones = (typeof Intl.supportedValuesOf === "function" ? Intl.supportedValuesOf("timeZone") : []).filter(zone => {
  const key = canonical(zone);
  if (seenZones.has(key)) return false;
  seenZones.add(key);
  return true;
});
const timeZones = [...commonZones.map(([zone]) => zone), ...otherZones];
const zoneOption = (zone: string) => timeZones.find(option => option === zone) ?? timeZones.find(option => canonical(option) === canonical(zone));

type Translate = (thai: string, english: string) => string;
export type ScheduleStatus = "loading" | "unavailable" | "off" | "active" | "paused" | "blocked";

type Schedule = {
  generation: string | null;
  enabled: boolean; frequency: "daily" | "weekly" | "interval" | "cron"; cron: string; interval_minutes: number; local_time: string;
  timezone: string; weekday: number; deliver: boolean; missed_policy: MissedPolicy;
};
const initial: Schedule = {
  generation: null,
  enabled: false, cron: "0 9 * * *", interval_minutes: 60, frequency: "daily", local_time: "09:00", timezone: "Asia/Bangkok", weekday: 0, deliver: false, missed_policy: "backfill",
};
const control = "min-w-0 rounded-lg border border-border bg-surface px-3 py-2 text-sm";

export function reasonLabel(reason: string | null, tr: Translate): string | null {
  const settings = reason?.match(/^(preview|deliver)_(backfill|skip|run_once|coalesce)$/);
  if (settings) {
    const mode = settings[1] === "deliver" ? tr("ส่งรายงาน", "Deliver") : tr("ตัวอย่าง", "Preview");
    const policy = settings[2] === "skip" ? tr("ข้ามรอบที่พลาด", "Skip missed slots") : reasonLabel(settings[2], tr);
    return `${mode} · ${policy}`;
  }
  switch (reason) {
    case "stalled": return tr("งานค้างหรือเกินเวลา", "Stalled or timed out");
    case "source_changed": return tr("ข้อความต้นทางเปลี่ยน ข้ามเฉพาะรอบนี้", "Source changed for this slot");
    case "source_incomplete": return tr("อ่านบัญชีต้นทางไม่ครบ ไม่ส่งรายงานรอบนี้", "Some Source accounts unreadable. Report not sent");
    case "revision_changed": return tr("รุ่นตารางหรือ Workflow เปลี่ยน", "Schedule or workflow version changed");
    case "access_changed": return tr("ตรวจสิทธิ์และปลายทาง", "Check access and destination");
    case "input_limit": return tr("เกินจำนวนข้อความที่กราฟรองรับ ลดช่วงเวลาหรือเพิ่มตัวกรอง", "Workflow input limit exceeded. Narrow the window or filter.");
    case "backfill": return tr("ย้อนหลังตามเวลาเดิม", "Backfilled");
    case "run_once": return tr("เฉพาะรอบล่าสุด", "Latest slot only");
    case "coalesce": return tr("รวมช่วงที่พลาด", "Combined windows");
    case "newer_slot": return tr("มีรอบใหม่กว่า", "Superseded by newer slot");
    case "late_skip": return tr("ล่าช้าตั้งแต่ 5 นาที", "At least 5 min late");
    case "schedule_changed": return tr("เปลี่ยนตารางหรือ Workflow", "Schedule or workflow changed");
    case "wait_previous": return tr("ต่อคิวจากรอบก่อน", "Queued behind earlier run");
    case "connection_error": return tr("เชื่อมต่อไม่ได้", "Connection failed");
    case "service_error": return tr("บริการไม่พร้อม", "Service unavailable");
    case "lease_expired": return tr("Worker ขาดการติดต่อ", "Worker heartbeat lost");
    case "access_or_revision": return tr("ตรวจสิทธิ์และรุ่น Workflow", "Check permissions and revision");
    case "invalid_request": return tr("คำขอไม่ถูกต้อง", "Invalid request");
    case "worker_error": return tr("Worker ทำงานผิดพลาด", "Worker error");
    case "legacy_claim": return tr("งานค้างจากรุ่นก่อน", "Interrupted before upgrade");
    case "model_interrupted": return tr("ยังยืนยันผล AI ไม่ได้", "AI result uncertain");
    case "delivery_retry": return tr("บางปลายทางยังไม่รับคำขอ จะลองเฉพาะปลายทางนั้น", "Some destinations did not take the request. Only those are retried");
    case "checked_by_person": return tr("มีผู้ตรวจที่ปลายทางแล้ว", "Checked at the destination by a person");
    case "check_destination": return tr("ตรวจที่ปลายทางก่อนส่งซ้ำ", "Check destination before resending");
    case "model_budget": return tr("ถึงขีดจำกัดเวลา หรือจำนวนครั้งที่เรียก AI", "AI time or call limit reached");
    case "summary_unavailable": return tr("บริการสรุปไม่พร้อม", "Summary service unavailable");
    case "summary_invalid_response": return tr("ตรวจสอบผลสรุปไม่ได้", "Invalid summary response");
    case "summary_limited": return tr("ข้อมูลเกินขนาดที่สรุปได้", "Summary input truncated");
    case "decision_error": return tr("จำแนกข้อความไม่ได้", "Classification failed");
    case "artifact_error": return tr("สร้างไฟล์ไม่ครบ", "File generation incomplete");
    default: return null;
  }
}

function parseSchedule(value: unknown) {
  if (!isRow(value)) throw new Error("Invalid schedule");
  const config = value.config;
  const checkedAt = typeof value.checked_at === "string" ? value.checked_at : null;
  const batches = isRow(value.last) && isRow(value.last.batches) ? value.last.batches : null;
  const progress = batches && id(batches.total) && typeof batches.done === "number"
    ? { done: batches.done, total: batches.total } : null;
  const history = {
    review: scheduleRows(value.review), reviewMore: value.review_more === true,
    slots: scheduleRows(value.slots), slotsMore: value.slots_more === true,
  };
  const last = isRow(value.last) && typeof value.last.status === "string" && typeof value.last.at === "string"
    ? { status: jobStatus(value.last.status, value.last.lease_expired, value.last.stalled), at: value.last.at, progress,
      node: typeof value.last.current_node === "string" ? value.last.current_node : null,
      updated: typeof value.last.last_progress_at === "string" ? value.last.last_progress_at : null,
      processed: typeof value.last.processed_count === "number" ? value.last.processed_count : 0,
      count: typeof value.last.input_count === "number" ? value.last.input_count : null,
      heartbeat: typeof value.last.heartbeat_at === "string" ? value.last.heartbeat_at : null,
      retry: typeof value.last.retry_at === "string" ? value.last.retry_at : null,
      failures: typeof value.last.failures === "number" ? value.last.failures : 0,
      reason: typeof value.last.reason === "string" ? value.last.reason : null, runId: id(value.last.run_id) ? value.last.run_id : null } : null;
  if (config === null) return { schedule: initial, paused: false, next: null, last, checkedAt, ...history };
  if (!isRow(config) || typeof config.generation !== "string" || !config.generation || typeof config.enabled !== "boolean" || typeof config.deliver !== "boolean"
    || (config.frequency !== "daily" && config.frequency !== "weekly" && config.frequency !== "interval" && config.frequency !== "cron") || typeof config.local_time !== "string"
    || typeof config.timezone !== "string" || typeof config.weekday !== "number") throw new Error("Invalid schedule settings");
  const schedule: Schedule = {
    generation: config.generation, missed_policy: missedPolicy(config.missed_policy), enabled: config.enabled, deliver: config.deliver, frequency: config.frequency,
    interval_minutes: Number(config.interval_minutes ?? 60), cron: String(config.cron ?? "0 9 * * *"),
    local_time: config.local_time, timezone: config.timezone, weekday: config.weekday,
  };
  return { schedule, paused: config.paused_by_edit === true, next: typeof config.next_at === "string" ? config.next_at : null, last, checkedAt, ...history };
}

export function ScheduleSettings({ windowStep, initialReviews, workflowId, revision, scoped, disabled, hasAction, destination, date, locale, tr, onRun, onStatus }: {
  windowStep?: WindowStep; initialReviews: boolean; workflowId: number; revision: number; scoped: boolean; disabled: boolean; hasAction: boolean; destination?: string;
  date: (value: string) => string; locale: string; tr: Translate; onRun: (id: number) => void; onStatus: (status: ScheduleStatus) => void;
}) {
  const path = `/convoflow/workflows/${workflowId}/schedule`;
  const [schedule, setSchedule] = useState<Schedule>(initial);
  const [result, setResult] = useState<ReturnType<typeof parseSchedule> | null>(null);
  const [review, setReview] = useState<ReturnType<typeof parseScheduleReview> | null>(null);
  const [pages, setPages] = useState<number[]>([]);
  const [slotPages, setSlotPages] = useState<number[]>([]);
  const params = new URLSearchParams();
  if (pages.length) params.set("review_before", String(pages.at(-1)));
  if (slotPages.length) params.set("slots_before", String(slotPages.at(-1)));
  const refreshPath = params.size ? `${path}?${params}` : path;
  const [stale, setStale] = useState(false);
  const [expanded, setExpanded] = useState(initialReviews);
  const [conflict, setConflict] = useState(false);
  const changed = conflict || (!!result && schedule.generation !== result.schedule.generation);
  const [busy, setBusy] = useState(true);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  useEffect(() => {
    const abort = new AbortController();
    workflowRequest(path, { signal: abort.signal }).then(parseSchedule).then(data => {
      setSchedule(data.schedule);
      setResult(data);
    }).catch(() => {
      if (!abort.signal.aborted) setError(tr("โหลดตารางเวลาไม่สำเร็จ", "Schedule could not be loaded."));
    }).finally(() => { if (!abort.signal.aborted) setBusy(false); });
    return () => abort.abort();
    // A fresh component is mounted for each saved revision.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [path]);
  useEffect(() => {
    if (!expanded || busy) return;
    const abort = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const refresh = () => {
      workflowRequest(refreshPath, { signal: abort.signal }).then(parseSchedule).then(data => {
        if (!abort.signal.aborted) {
          setResult(data);
          setStale(false);
        }
      }).catch(() => { if (!abort.signal.aborted) setStale(true); })
        .finally(() => { if (!abort.signal.aborted) timer = setTimeout(refresh, 5000); });
    };
    refresh();
    return () => { abort.abort(); clearTimeout(timer); };
  }, [expanded, refreshPath, busy]);
  const status: ScheduleStatus = stale ? "unavailable" : result
    ? result.schedule.enabled ? "active" : result.paused ? "paused" : scoped && result.last?.status === "blocked" ? "blocked" : "off"
    : error ? "unavailable" : "loading";
  useEffect(() => { onStatus(status); }, [onStatus, status]);

  async function reload(reviewId?: number) {
    setBusy(true);
    setMessage("");
    setError("");
    try {
      if (reviewId) {
        await workflowRequest(`/convoflow/workflows/${workflowId}/jobs/${reviewId}/acknowledge`, { method: "POST" });
        setMessage(tr(`ตรวจงาน #${reviewId} แล้ว`, `Reviewed job #${reviewId}`));
      }
      const data = parseSchedule(await workflowRequest(path));
      if (!reviewId) {
        setSchedule(data.schedule);
        setConflict(false);
      }
      setResult(data);
      setPages([]);
      setSlotPages([]);
      setStale(false);
    } catch {
      setStale(true);
      setError(tr("ตรวจสอบสถานะล่าสุดไม่ได้ กรุณาโหลดใหม่", "Could not verify status. Reload to check."));
    } finally {
      setBusy(false);
    }
  }

  const sends = hasAction && schedule.enabled && schedule.deliver;

  async function openReview() {
    setBusy(true);
    setMessage("");
    setError("");
    try {
      setReview(parseScheduleReview(await workflowRequest(`/convoflow/workflows/${workflowId}/delivery-review`)));
    } catch (error) {
      setError(error instanceof Error ? error.message : tr("เปิดข้อมูลผู้รับไม่ได้", "The recipients could not be loaded."));
    } finally {
      setBusy(false);
    }
  }

  async function save() {
    setBusy(true);
    setMessage("");
    setError("");
    try {
      const data = parseSchedule(await workflowRequest(path, {
        method: "PUT", body: JSON.stringify({ ...schedule, revision, deliver: hasAction && schedule.deliver, ...(sends ? { review: review?.review } : {}) }),
      }));
      setResult(data);
      setSchedule(data.schedule);
      setPages([]);
      setSlotPages([]);
      setMessage(tr("บันทึกตารางเวลาแล้ว", "Schedule saved"));
    } catch (error) {
      if (error instanceof Error && error.message === "Schedule changed. Reload before saving.") {
        setConflict(true);
        return;
      }
      setError(error instanceof Error && error.message === "Workspace report destination is unavailable or changed."
        ? tr("ตรวจสิทธิ์ปลายทาง แล้วเลือกปลายทางในขั้นตอนส่งรายงานอีกครั้ง", "Check destination access and select it again in Action.")
        : error instanceof Error ? error.message : tr("บันทึกไม่สำเร็จ", "Save failed."));
    } finally {
      setReview(null);
      setBusy(false);
    }
  }
  const reason = reasonLabel(result?.last?.reason ?? null, tr);
  const scheduleDate = (value: string, seconds = false) => {
    if (!result) return date(value);
    try {
      return new Intl.DateTimeFormat(locale, { timeZone: result.schedule.timezone, dateStyle: "medium", timeStyle: seconds ? "medium" : "short" }).format(new Date(value));
    } catch {
      return date(value);
    }
  };
  function historyList(title: string, rows: ReturnType<typeof scheduleRows>, more: boolean,
    cursors: number[], changePage: (next: number[]) => void, review = false) {
    if (!rows.length && !cursors.length) return null;
    return <details open={review && initialReviews} className="mt-3 text-sm">
      <summary className="cursor-pointer font-medium">{title}</summary>
      <ul className="divide-y divide-border">
        {rows.map(item => <li key={item.id} className="flex flex-wrap items-center gap-2 py-2">
          <span>Job #{item.id} · {scheduleDate(item.at)}</span>
          <span className={runTone(item.status)}>{runLabel(item.status, tr)}</span>
          {item.mergedInto ? <span>→ {scheduleDate(item.mergedInto)}</span> : <span>{reasonLabel(item.reason, tr)}</span>}
          {item.failures > 0 && <span>{tr(`ล้มเหลว ${item.failures} ครั้ง`, `${item.failures} failures`)}</span>}
          {item.runId && <Button variant="outline" size="sm" onClick={() => onRun(item.runId!)}>
            {tr("เปิดผล", "Open run")} #{item.runId}
          </Button>}
          {review && <Button size="sm" variant="outline" data-viewer-action-bypass={scoped}
            disabled={busy} onClick={() => void reload(item.id)}
            aria-label={tr(`ตรวจงาน #${item.id} แล้ว`, `Mark job #${item.id} reviewed`)}>
            {tr("ตรวจแล้ว", "Mark reviewed")}
          </Button>}
        </li>)}
      </ul>
      {cursors.length > 0 && <Button variant="outline" size="sm" onClick={() => changePage(cursors.slice(0, -1))}>{tr("ใหม่กว่า", "Newer")}</Button>}
      {more && rows.length > 0 && <Button variant="outline" size="sm"
        onClick={() => changePage([...cursors, rows[rows.length - 1].id])}>{tr("เก่ากว่า", "Older")}</Button>}
    </details>;
  }

  const statusLabel = {
    active: tr("เปิด", "On"), paused: tr("พักอยู่", "Paused"), off: tr("ปิด", "Off"),
    blocked: tr("ถูกระงับ", "Blocked"),
    loading: tr("กำลังโหลด", "Loading"), unavailable: tr("ตรวจสอบไม่ได้", "Unavailable"),
  }[status];
  return <details open={initialReviews} onToggle={event => setExpanded(event.currentTarget.open)} onKeyDown={event => {
    if (event.key !== "Escape" || !event.currentTarget.open) return;
    event.currentTarget.open = false;
    event.currentTarget.querySelector("summary")?.focus();
  }}>
    <summary className="flex min-h-9 w-fit cursor-pointer list-none items-center gap-1.5 rounded-lg border border-border bg-surface px-2 text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand sm:px-3 [&::-webkit-details-marker]:hidden">
      <CalendarClock size={16} className="hidden sm:block" aria-hidden />
      <span>{tr("รันตามเวลา", "Schedule")}</span>
      <span className={status === "active" ? "font-medium text-brand" : "text-fg-2"}>{statusLabel}</span>
      <ChevronDown size={14} aria-hidden />
    </summary>
    <div className="absolute end-3 top-full mt-2 max-h-[65svh] w-[min(38rem,calc(100vw-2rem))] overflow-auto rounded-xl border border-border bg-surface p-4 shadow-lg lg:w-[min(38rem,calc(100vw-18rem))]">
    {result?.next && <p className="text-sm text-fg-2">{tr("รอบถัดไป", "Next run")} {scheduleDate(result.next)} · {result.schedule.timezone}</p>}
    {status === "paused" && <p className="text-sm text-fg-2">
      {tr("ตารางพักหลังแก้ Workflow เปิดตารางแล้วบันทึกเพื่อรันต่อ", "Paused after a workflow edit. Enable and save the schedule to resume.")}
    </p>}
    {result && historyList(tr("คิวตรวจสอบ", "Review queue"), result.review, result.reviewMore, pages, setPages, true)}
    {changed && <p role="alert" className="mt-2 text-sm text-danger">{tr("ตารางถูกแก้ไขแล้ว โหลดใหม่เพื่อแทนที่ฉบับร่าง", "Schedule changed. Reload to replace your draft.")}</p>}
    {(changed || !result || stale) && !busy && <Button size="sm" variant="outline" onClick={() => void reload()}>{tr("โหลดตารางใหม่", "Reload schedule")}</Button>}
    <fieldset disabled={busy || disabled || !result || changed} className="mt-3 grid gap-3 text-sm">
      <label className="flex w-fit items-center gap-2">
        <input type="checkbox" checked={schedule.enabled} onChange={event => setSchedule({ ...schedule, enabled: event.target.checked })} />
        {tr("เปิดตารางเวลา", "Enable schedule")}
      </label>
      {scoped && <p className="text-xs text-fg-2">{tr("รันด้วยสิทธิ์ของผู้ที่เปิดและบันทึกตาราง", "Runs with the access of the person who enables and saves the schedule.")}</p>}
      <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
        <label className="grid gap-1">{tr("ความถี่", "Frequency")}
          <select className={control} value={schedule.frequency}
            onChange={event => setSchedule({ ...schedule, frequency: event.target.value as Schedule["frequency"] })}>
            <option value="interval">{tr("ทุกช่วงเวลา", "Interval")}</option><option value="cron">Cron</option>
            <option value="daily">{tr("ทุกวัน", "Daily")}</option><option value="weekly">{tr("ทุกสัปดาห์", "Weekly")}</option>
          </select>
        </label>
        {schedule.frequency === "weekly" && <label className="grid gap-1">{tr("วัน", "Day")}
          <select className={control} value={schedule.weekday} onChange={event => setSchedule({ ...schedule, weekday: Number(event.target.value) })}>
            {[tr("จันทร์", "Monday"), tr("อังคาร", "Tuesday"), tr("พุธ", "Wednesday"), tr("พฤหัสบดี", "Thursday"),
              tr("ศุกร์", "Friday"), tr("เสาร์", "Saturday"), tr("อาทิตย์", "Sunday")].map((day, index) => <option value={index} key={day}>{day}</option>)}
          </select>
        </label>}
        {schedule.frequency === "interval" ? <label className="grid gap-1">{tr("ทุกกี่นาที", "Every (minutes)")}
          <input className={control} type="number" min={1} max={10080} value={schedule.interval_minutes}
            onChange={e => setSchedule({...schedule, interval_minutes:Number(e.target.value)})} />
        </label> : schedule.frequency === "cron" ? <label className="grid gap-1">{tr("Cron · นาที ชั่วโมง วัน เดือน วันในสัปดาห์", "Cron · min hour day month weekday")}
          <input className={control} maxLength={100} value={schedule.cron} onChange={e => setSchedule({...schedule, cron:e.target.value})} />
        </label> : <label className="grid gap-1">{tr("เวลารัน", "Run time")}
          <input className={control} type="time" value={schedule.local_time}
            onChange={event => setSchedule({ ...schedule, local_time: event.target.value })} />
        </label>}
        <label className="grid gap-1">{tr("เขตเวลา", "Time zone")}
          <select className={control} value={zoneOption(schedule.timezone) ?? schedule.timezone} onChange={event => setSchedule({ ...schedule, timezone: event.target.value })}>
            {!zoneOption(schedule.timezone) && <option value={schedule.timezone}>{schedule.timezone}</option>}
            {commonZones.map(([zone, th, en]) => <option key={zone} value={zone}>{tr(th, en)}</option>)}
            <optgroup label={tr("เขตเวลาอื่น", "Other time zones")}>
              {otherZones.map(zone => <option key={zone} value={zone}>{zone}</option>)}
            </optgroup>
          </select>
        </label>
      </div>
      <label className="grid gap-1">{tr("เมื่อพลาดรอบ", "Missed runs")}
        <select className={control} value={schedule.missed_policy}
          onChange={event => setSchedule({ ...schedule, missed_policy: missedPolicy(event.target.value) })}>
          <option value="backfill">{tr("ย้อนรันแยกทุกรอบ", "Backfill each slot")}</option>
          <option value="run_once">{tr("รันทันทีเฉพาะรอบล่าสุด", "Run only the latest slot on recovery")}</option>
          <option value="coalesce">{tr("รวมช่วงที่พลาดเป็นรายงานเดียว", "Combine missed windows into one run")}</option>
          <option value="skip">{tr("ข้ามรอบที่ช้าตั้งแต่ 5 นาที", "Skip slots at least 5 min late")}</option>
        </select>
      </label>
      {hasAction && schedule.deliver && schedule.missed_policy === "backfill" &&
        <p className="text-xs text-fg-2">{tr("อาจส่งหลายรายงานเมื่อระบบกลับมา", "Recovery may send multiple reports.")}</p>}
      {hasAction && <label className="flex w-fit items-start gap-2">
        <input className="mt-1" type="checkbox" checked={schedule.deliver} onChange={event => setSchedule({ ...schedule, deliver: event.target.checked })} />
        {destination ? tr(`ส่งรายงานไปที่ ${destination} ในแต่ละรอบ`, `Send the report to ${destination} on each run`)
          : tr("ส่งรายงานในแต่ละรอบ", "Send the report on each run")}
      </label>}
      {windowStep && schedule.enabled && <WindowPreview step={windowStep} workflowId={workflowId}
        schedule={{ ...schedule, revision }} locale={locale} tr={tr} />}
      {sends && review ? <section aria-label={tr("ตรวจก่อนส่งจริง", "Review before real sends")} className="grid gap-2">
        <p className="font-medium">{tr("ตารางนี้จะส่งจริงทุกครั้งโดยไม่ถามซ้ำ ตรวจผู้รับก่อนเปิด", "This schedule sends for real every time without asking again. Check the recipients first.")}</p>
        {review.cards.map((card, index) => <DeliveryReview key={index} card={card} tr={tr} />)}
        <div className="flex flex-wrap gap-2">
          <Button data-viewer-action-bypass={scoped} onClick={() => void save()}>{tr("ยืนยันและบันทึกตาราง", "Confirm and save schedule")}</Button>
          <Button variant="outline" onClick={() => setReview(null)}>{tr("ยกเลิก", "Cancel")}</Button>
        </div>
      </section> : <Button data-viewer-action-bypass={scoped} className="w-fit" disabled={!schedule.local_time || !schedule.timezone.trim()}
        onClick={() => void (sends ? openReview() : save())}>{sends ? tr("ตรวจผู้รับและบันทึก…", "Review recipients and save…") : tr("บันทึกตารางเวลา", "Save schedule")}</Button>}
    </fieldset>
    {disabled && <p className="mt-2 text-xs text-fg-2">{tr("บันทึกฉบับร่างก่อนแก้ตารางเวลา การแก้ Workflow จะพักตารางเดิม", "Save the draft first. Editing the workflow pauses its schedule.")}</p>}
    {result?.last && <p className="mt-2 text-sm text-fg-2">
      {["queued", "running", "stalled", "lease_expired", "retrying"].includes(result.last.status)
        ? tr("รอบในคิว", "Current slot") : tr("รอบล่าสุด", "Last run")} {scheduleDate(result.last.at)} ·{" "}
      <span className={runTone(result.last.status)}>{runLabel(result.last.status, tr)}{reason && ` · ${reason}`}</span>
    </p>}
    {result?.last?.retry && <p role="status" className="text-xs text-fg-2">
      {tr("ลองใหม่ครั้งที่", "Retry")} {result.last.failures} · {scheduleDate(result.last.retry, true)}
    </p>}
    {result?.last?.heartbeat && ["running", "stalled", "lease_expired"].includes(result.last.status) &&
      <p className="text-xs text-fg-2">{tr("Worker ติดต่อล่าสุด", "Last heartbeat")} {scheduleDate(result.last.heartbeat, true)}</p>}
    {result?.last?.updated && ["running", "stalled", "lease_expired", "queued"].includes(result.last.status) &&
      <p role="status" className="break-words text-xs text-fg-2">
        {tr("คืบหน้าล่าสุด", "Last progress")} {scheduleDate(result.last.updated, true)} · {result.last.node}
        {result.last.count !== null && ` · ${result.last.processed}/${result.last.count}`}
      </p>}
    {result?.last?.progress && <p role="status" className="text-xs text-fg-2">
      {tr("เตรียมข้อมูลแล้ว", "Input batches saved")} {result.last.progress.done}/{result.last.progress.total}
    </p>}
    {stale && <p role="alert" className="text-sm text-danger">{tr("อัปเดตสถานะไม่ได้", "Status refresh failed")}</p>}
    {result?.checkedAt && <p className="text-xs text-fg-2">{tr("ตรวจล่าสุด", "Last checked")} {scheduleDate(result.checkedAt)}</p>}
    {result?.last?.runId && <Button className="mt-2" variant="outline" size="sm"
      onClick={() => { if (result.last?.runId) onRun(result.last.runId); }}>{tr("เปิดผลรอบตามเวลา", "Open scheduled run")}</Button>}
    {result && historyList(tr("ประวัติรอบตามเวลา", "Slot history"), result.slots, result.slotsMore, slotPages, setSlotPages)}
    {message && <p role="status" className="mt-2 text-sm">{message}</p>}
    {error && <p role="alert" className="mt-2 text-sm text-red-600">{error}</p>}
    </div>
  </details>;
}
