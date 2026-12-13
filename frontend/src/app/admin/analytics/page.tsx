"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { AlarmClock, Bot, Clock3, Download, Inbox, MessageSquare, RefreshCw, Timer, Users } from "lucide-react";
import { Bar, BarChart, CartesianGrid, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { Button } from "@/components/ui/Button";
import { useAdminLocale } from "@/lib/admin-locale";
import { isRow, whatsappRoomHref } from "@/lib/convohub-inbox";
import { workflowFetch, workflowRequest } from "@/lib/team-workflow";

import { WebReportSources } from "./components/WebReportSources";

const scopesPath = "/workspaces/convosight";
const input = "mt-1 block w-full rounded-lg border border-control bg-surface px-3 py-2 text-sm text-fg";
const card = "rounded-xl border border-hairline bg-surface";
const periods = ["7d", "30d", "90d"] as const;
type Period = (typeof periods)[number];
const targetMinutes = [5, 15, 30, 60, 240, 1440] as const;
type TargetMinutes = (typeof targetMinutes)[number] | null;
const targetKey = (workspace: string) => `convosight-target:${workspace}`;

function storedTarget(workspace: string): TargetMinutes {
  if (!workspace) return null;
  try {
    const value = Number(localStorage.getItem(targetKey(workspace)));
    return targetMinutes.find(minutes => minutes === value) ?? null;
  } catch {
    return null;
  }
}

type SourceKind = "line" | "web_chat" | "whatsapp";
const sourceKinds: readonly SourceKind[] = ["line", "web_chat", "whatsapp"];
const parseKind = (value: unknown) => sourceKinds.find(kind => kind === value);

type QueueOpen =
  | { kind: "line"; lineChannelId: number; threadId: number; messageId: number }
  | { kind: "web_chat"; teamAgentId: number; webSourceId: number; conversationId: number; messageId: number }
  | { kind: "whatsapp"; channelId: number; threadId: number; messageId: number };

function convohubHref(open: QueueOpen) {
  if (open.kind === "whatsapp") return whatsappRoomHref(open);
  const params = open.kind === "line"
    ? { line_channel_id: open.lineChannelId, thread_id: open.threadId, message_id: open.messageId }
    : { team_agent_id: open.teamAgentId, web_source_id: open.webSourceId, conversation_id: open.conversationId, message_id: open.messageId };
  return `/admin/convohub?${new URLSearchParams(Object.entries(params).map(([key, value]) => [key, String(value)]))}`;
}

const isNullableNumber = (value: unknown): value is number | null => value === null || typeof value === "number";

function parseChannel(value: unknown) {
  if (!isRow(value) || typeof value.id !== "number" || typeof value.name !== "string") throw new Error("Invalid channel");
  return { id: value.id, name: value.name, kind: parseKind(value.kind) ?? "line",
    canManageSources: value.can_manage_sources === true };
}

function parseVolume(value: unknown) {
  if (!isRow(value) || typeof value.incoming !== "number" || typeof value.human !== "number" || typeof value.ai !== "number") {
    throw new Error("Invalid volume");
  }
  return { incoming: value.incoming, human: value.human, ai: value.ai };
}

function parseMetrics(value: unknown) {
  if (!isRow(value) || typeof value.conversations !== "number" || typeof value.awaiting !== "number"
    || typeof value.reply_samples !== "number" || !isNullableNumber(value.first_reply_seconds) || !isNullableNumber(value.overdue)
    || !isNullableNumber(value.first_reply_p50_seconds) || !isNullableNumber(value.first_reply_p90_seconds)) {
    throw new Error("Invalid report metrics");
  }
  return { ...parseVolume(value), conversations: value.conversations, awaiting: value.awaiting,
    firstReply: value.first_reply_seconds, samples: value.reply_samples, overdue: value.overdue,
    p50: value.first_reply_p50_seconds, p90: value.first_reply_p90_seconds };
}

function parseOpen(value: unknown): QueueOpen {
  if (isRow(value) && value.kind === "line" && typeof value.line_channel_id === "number"
    && typeof value.thread_id === "number" && typeof value.message_id === "number") {
    return { kind: "line", lineChannelId: value.line_channel_id, threadId: value.thread_id, messageId: value.message_id };
  }
  if (isRow(value) && value.kind === "web_chat" && typeof value.team_agent_id === "number" && typeof value.web_source_id === "number"
    && typeof value.conversation_id === "number" && typeof value.message_id === "number") {
    return { kind: "web_chat", teamAgentId: value.team_agent_id, webSourceId: value.web_source_id,
      conversationId: value.conversation_id, messageId: value.message_id };
  }
  if (isRow(value) && value.kind === "whatsapp" && typeof value.whatsapp_channel_id === "number"
    && typeof value.thread_id === "number" && typeof value.message_id === "number") {
    return { kind: "whatsapp", channelId: value.whatsapp_channel_id, threadId: value.thread_id, messageId: value.message_id };
  }
  throw new Error("Invalid queue link");
}

function parseQueueItem(value: unknown) {
  const kind = isRow(value) ? parseKind(value.kind) : undefined;
  if (!isRow(value) || typeof value.channel_id !== "number" || typeof value.channel_name !== "string"
    || !kind || typeof value.thread_id !== "number"
    || !(value.title === null || typeof value.title === "string") || typeof value.waiting_since !== "string"
    || typeof value.waiting_seconds !== "number" || typeof value.pending !== "number"
    || !(value.assignee === null || typeof value.assignee === "string")
    || !(value.overdue === null || typeof value.overdue === "boolean")) throw new Error("Invalid queue item");
  return { channelId: value.channel_id, channelName: value.channel_name, kind, threadId: value.thread_id,
    title: value.title, waitingSeconds: value.waiting_seconds, pending: value.pending, assignee: value.assignee,
    overdue: value.overdue, open: parseOpen(value.open) };
}

function parseQueue(value: unknown) {
  if (!isRow(value) || typeof value.total !== "number" || !Array.isArray(value.items)) throw new Error("Invalid queue");
  return { total: value.total, items: value.items.map(parseQueueItem) };
}

function parseHourly(value: unknown) {
  if (!Array.isArray(value) || value.length !== 24) throw new Error("Invalid hourly volume");
  return value.map((row: unknown, index) => {
    if (!isRow(row) || row.hour !== index || typeof row.incoming !== "number") throw new Error("Invalid hourly volume");
    return { hour: index, incoming: row.incoming };
  });
}

/** An account the report could not read. Type and name are null when the viewer may not read the account. */
function parseExclusion(value: unknown) {
  if (!isRow(value) || !isNullableNumber(value.channel_id) || typeof value.reason !== "string"
    || !(value.name === null || typeof value.name === "string")) throw new Error("Invalid exclusion");
  return { channelId: value.channel_id, name: value.name, kind: parseKind(value.channel_type), reason: value.reason };
}

function parseReport(value: unknown) {
  if (!isRow(value) || !Array.isArray(value.channels) || !Array.isArray(value.daily) || !Array.isArray(value.breakdown)
    || typeof value.complete !== "boolean" || !Array.isArray(value.excluded)
    || typeof value.first_day !== "string" || typeof value.last_day !== "string"
    || typeof value.as_of !== "string" || typeof value.timezone !== "string" || !isNullableNumber(value.target_seconds)) {
    throw new Error("Invalid report");
  }
  return {
    complete: value.complete, excluded: value.excluded.map(parseExclusion),
    targetSeconds: value.target_seconds, hourly: parseHourly(value.hourly), queue: parseQueue(value.queue),
    workspace: parseChannel(value.workspace), channels: value.channels.map(parseChannel), totals: parseMetrics(value.totals),
    firstDay: value.first_day, lastDay: value.last_day, timezone: value.timezone, asOf: value.as_of,
    daily: value.daily.map((row: unknown) => {
      if (!isRow(row) || typeof row.day !== "string") throw new Error("Invalid report day");
      return { ...parseVolume(row), day: row.day };
    }),
    breakdown: value.breakdown.map((row: unknown) => ({ ...parseChannel(row), ...parseMetrics(row) })),
    teams: Array.isArray(value.teams) ? value.teams.map((row: unknown) => {
      if (!isRow(row) || typeof row.ai !== "number") throw new Error("Invalid team metrics");
      return { ...parseChannel(row), ai: row.ai };
    }) : [],
  };
}

function OverdueBadge({ label }: { label: string }) {
  return <span className="inline-flex shrink-0 items-center gap-1 rounded-md bg-danger/10 px-1.5 py-0.5 text-xs font-medium text-danger">
    <span className="size-1.5 rounded-full bg-current" aria-hidden />{label}
  </span>;
}

export default function ConvoSightPage() {
  const { locale } = useAdminLocale();
  const thai = locale === "th";
  const tr = (th: string, en: string) => thai ? th : en;
  const [workspaces, setWorkspaces] = useState<ReturnType<typeof parseChannel>[]>();
  const [workspace, setWorkspace] = useState("");
  const [channel, setChannel] = useState("");
  const [period, setPeriod] = useState<Period>("7d");
  const [targets, setTargets] = useState<Record<string, TargetMinutes>>({});
  const [report, setReport] = useState<{ path: string; revision: number; data: ReturnType<typeof parseReport> }>();
  const [loadError, setLoadError] = useState<string>();
  const [exportError, setExportError] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const fromUrl = useRef(true);
  const linkedChannel = useRef("");
  const number = new Intl.NumberFormat(thai ? "th-TH" : "en");
  const calendarDate = new Intl.DateTimeFormat(thai ? "th-TH" : "en", {
    day: "numeric", month: "short", timeZone: "UTC",
  });
  const target = workspace in targets ? targets[workspace] : storedTarget(workspace);
  const query = new URLSearchParams({ period, ...(channel ? { channel_id: channel } : {}),
    ...(target ? { target_minutes: String(target) } : {}) });
  const path = `/workspaces/${workspace}/convosight?${query}`;
  const data = report?.path === path ? report.data : undefined;
  const refreshing = Boolean(data) && report?.revision !== refresh;
  const channels = String(report?.data.workspace.id) === workspace ? report?.data.channels : undefined;
  const canManageSources = workspaces?.some(row => String(row.id) === workspace && row.canManageSources);
  const sourceName = (kind: string) => kind === "web_chat" ? "Web Chat" : kind === "whatsapp" ? "WhatsApp" : "LINE";
  const exclusionReason = (reason: string) => ({
    no_permission: tr("ไม่มีสิทธิ์อ่านแล้ว", "no longer readable by you"),
    inactive: tr("ถูกหยุดหรือยกเลิกการเชื่อมต่อ", "paused or disconnected"),
  })[reason] ?? tr("ไม่พบ", "not found");
  const exclusionName = (item: ReturnType<typeof parseExclusion>) => item.name
    ? `${item.name}${item.kind ? ` · ${sourceName(item.kind)}` : ""}`
    : item.channelId === null ? tr("กลุ่มบัญชีที่เลือก", "The selected account group") : `#${item.channelId}`;
  const duration = (seconds: number | null) => {
    if (seconds === null) return "—";
    if (seconds < 60) return `${number.format(seconds)} ${tr("วิ", "sec")}`;
    if (seconds < 3600) return `${number.format(Math.round(seconds / 60))} ${tr("นาที", "min")}`;
    if (seconds < 86400) return `${number.format(Math.round(seconds / 360) / 10)} ${tr("ชม.", "hr")}`;
    return `${number.format(Math.round(seconds / 8640) / 10)} ${tr("วัน", "days")}`;
  };
  const targetLabel = (minutes: number) => minutes < 60
    ? `${number.format(minutes)} ${tr("นาที", "min")}` : `${number.format(minutes / 60)} ${tr("ชั่วโมง", minutes === 60 ? "hour" : "hours")}`;
  const hourRange = (hour: number) => `${String(hour).padStart(2, "0")}:00–${String(hour + 1).padStart(2, "0")}:00`;

  useEffect(() => {
    const controller = new AbortController();
    workflowRequest(scopesPath, { signal: controller.signal }).then(value => {
      if (!Array.isArray(value)) throw new Error("Invalid workspace list");
      if (controller.signal.aborted) return;
      const rows = value.map(parseChannel);
      setWorkspaces(rows);
      // A shared link opens the same workspace, channel and period; later reloads keep what the user picked.
      const params = new URLSearchParams(window.location.search);
      const linked = fromUrl.current ? params.get("workspace") : null;
      setWorkspace(current => rows.some(row => String(row.id) === current) ? current
        : rows.some(row => String(row.id) === linked) ? String(linked) : String(rows[0]?.id ?? ""));
      if (fromUrl.current && linked && rows.some(row => String(row.id) === linked)) {
        const linkedPeriod = periods.find(value => value === params.get("period"));
        if (linkedPeriod) setPeriod(linkedPeriod);
        linkedChannel.current = params.get("channel") ?? "";
        setChannel(linkedChannel.current);
      }
      fromUrl.current = false;
    }).catch(() => { if (!controller.signal.aborted) setLoadError("workspaces"); });
    return () => controller.abort();
  }, [refresh]);

  useEffect(() => {
    if (!workspace) return;
    const controller = new AbortController();
    workflowRequest(path, { signal: controller.signal }).then(parseReport).then(data => {
      if (!controller.signal.aborted) setReport({ path, revision: refresh, data });
    }).catch(() => {
      if (controller.signal.aborted) return;
      // A shared link may name a channel this viewer cannot open; show every channel they can instead of an error.
      if (channel && channel === linkedChannel.current) {
        linkedChannel.current = "";
        setChannel("");
        return;
      }
      setLoadError(path);
    });
    return () => controller.abort();
  }, [path, workspace, refresh, channel]);

  useEffect(() => {
    if (!workspace) return;
    const url = new URL(window.location.href);
    url.searchParams.set("workspace", workspace);
    url.searchParams.set("period", period);
    if (channel) url.searchParams.set("channel", channel);
    else url.searchParams.delete("channel");
    window.history.replaceState(window.history.state, "", url);
  }, [workspace, channel, period]);

  const error = loadError === "workspaces" || loadError === path;

  async function download() {
    if (!data || exporting) return;
    setExporting(true);
    setExportError(false);
    try {
      const response = await workflowFetch(`/workspaces/${workspace}/convosight/export?${query}`);
      if (!response.ok) throw new Error("Export failed");
      const url = URL.createObjectURL(await response.blob());
      const link = document.createElement("a");
      link.href = url;
      link.download = `convosight-${data.firstDay}-${data.lastDay}.csv`;
      document.body.append(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch {
      setExportError(true);
    } finally {
      setExporting(false);
    }
  }

  const outbound = data ? data.totals.human + data.totals.ai : 0;
  const aiShare = data && outbound > 0 ? new Intl.NumberFormat(thai ? "th-TH" : "en", { style: "percent" }).format(data.totals.ai / outbound) : null;
  const firstReplyDetail = data && data.totals.samples > 0 ? [
    tr(`9 ใน 10 ห้องภายใน ${duration(data.totals.p90)} · เฉลี่ย ${duration(data.totals.firstReply)}`,
      `9 in 10 within ${duration(data.totals.p90)} · avg. ${duration(data.totals.firstReply)}`),
    tr(`คำนวณจาก ${number.format(data.totals.samples)} ห้อง`, `From ${number.format(data.totals.samples)} conversations`),
  ] : [tr(`ห้องที่ใช้คำนวณ ${number.format(data?.totals.samples ?? 0)} ห้อง`, `${number.format(data?.totals.samples ?? 0)} conversations sampled`)];
  const periodCards = data ? [
    { label: tr("บทสนทนาที่มีข้อความเข้า", "Conversations with incoming messages"), value: number.format(data.totals.conversations), icon: Inbox, detail: [] },
    data.totals.samples > 0
      ? { label: tr("ครึ่งหนึ่งได้คำตอบแรกภายใน", "Half got a first reply within"), value: duration(data.totals.p50), icon: Timer, detail: firstReplyDetail }
      : { label: tr("เวลาตอบครั้งแรก", "First reply time"), value: tr("ข้อมูลไม่พอคำนวณ", "Not enough data"), icon: Timer, muted: true, detail: firstReplyDetail },
    { label: tr("ข้อความเข้า", "Incoming messages"), value: number.format(data.totals.incoming), icon: MessageSquare, detail: [] },
    { label: tr("คำตอบจากเจ้าหน้าที่", "Human replies"), value: number.format(data.totals.human), icon: Users, detail: [] },
    { label: tr("คำตอบจาก AI", "AI replies"), value: number.format(data.totals.ai), icon: Bot,
      detail: aiShare ? [tr(`${aiShare} ของคำตอบทั้งหมด`, `${aiShare} of replies`)] : [] },
  ] : [];
  const longestWait = data?.queue.items.reduce((longest, item) => Math.max(longest, item.waitingSeconds), 0) ?? 0;
  const names = { incoming: tr("ข้อความเข้า", "Incoming"), human: tr("เจ้าหน้าที่", "Human replies"), ai: tr("AI", "AI replies") };
  const colors = { incoming: "var(--brand)", human: "#078567", ai: "#8b5bd1" };
  const series = [
    { key: "incoming", color: colors.incoming, label: names.incoming },
    { key: "human", color: colors.human, label: names.human },
    { key: "ai", color: colors.ai, label: names.ai },
  ];
  // Ninety daily points read as noise; weeks keep the shape visible.
  // Weeks are counted back from the newest day, so the current week is whole and any short week is the oldest one.
  const trend = data && period === "90d" ? data.daily.reduceRight<typeof data.daily>((weeks, day, index) => {
    if ((data.daily.length - 1 - index) % 7 === 0) return [{ ...day }, ...weeks];
    const [week, ...rest] = weeks;
    return [{ ...week, day: day.day, incoming: week.incoming + day.incoming, human: week.human + day.human, ai: week.ai + day.ai }, ...rest];
  }, []) : data?.daily ?? [];
  const peak = trend.length ? trend.reduce((maximum, day) => day.incoming > maximum.incoming ? day : maximum) : undefined;
  const busiest = data?.hourly.reduce((maximum, row) => row.incoming > maximum.incoming ? row : maximum);
  const timestampFormat = data && new Intl.DateTimeFormat(thai ? "th-TH" : "en", { dateStyle: "medium", timeStyle: "short", timeZone: data.timezone });
  const roomTitle = (item: ReturnType<typeof parseQueueItem>) => item.title || `${sourceName(item.kind)} #${item.threadId}`;

  return <section className="min-w-0 space-y-4">
    <header className="flex flex-wrap items-end justify-between gap-3">
      <div>
        <h1 className="text-2xl font-semibold">ConvoSight</h1>
        <p className="m-0 text-sm text-fg-2">{tr("ห้องที่รอเราตอนนี้ และการตอบลูกค้าในช่วงที่เลือก แยกตามช่องทางและทีม AI", "Rooms waiting now and how customers were answered, by channel and AI team")}</p>
      </div>
      <div className="flex flex-wrap gap-2">
        <Button asChild variant="ghost" className="[[data-workspace-only='1']_&]:hidden [[data-operator-only='1']_&]:hidden">
          <Link href="/admin/analytics/legacy">{tr("รายงานทีมเดิม", "Legacy team reports")}</Link>
        </Button>
        {workspaces && workspaces.length > 0 && <Button type="button" variant="outline" disabled={!data?.breakdown.length || exporting} onClick={() => void download()}>
          <Download aria-hidden />{tr("ส่งออก CSV", "Export CSV")}
        </Button>}
      </div>
    </header>

    {Boolean(workspaces?.length) && <div className={`${card} grid grid-cols-2 gap-3 p-3 sm:p-4 xl:grid-cols-4`}>
      <label className="min-w-0 text-sm">{tr("พื้นที่ทำงาน", "Workspace")}
        <select className={input} value={workspace} onChange={event => {
          setWorkspace(event.target.value); setChannel(""); setLoadError(undefined); setExportError(false);
        }}>{workspaces?.map(row => <option value={row.id} key={row.id}>{row.name}</option>)}</select>
      </label>
      <label className="min-w-0 text-sm">{tr("ช่องทาง", "Channel")}
        <select className={input} disabled={!channels} value={channel} onChange={event => {
          setChannel(event.target.value); setLoadError(undefined); setExportError(false);
        }}>
          <option value="">{tr("ทุกช่องทางที่มีสิทธิ์", "All accessible channels")}</option>
          {channels?.map(row => <option value={row.id} key={row.id}>{row.name} · {sourceName(row.kind)}</option>)}
        </select>
      </label>
      <label className="min-w-0 text-sm">{tr("ช่วงเวลา", "Period")}
        <select className={input} value={period} onChange={event => {
          const next = periods.find(value => value === event.target.value);
          if (next) setPeriod(next);
          setLoadError(undefined); setExportError(false);
        }}>{periods.map(value => <option key={value} value={value}>{tr(`${value.slice(0, -1)} วันล่าสุด`, `Last ${value.slice(0, -1)} days`)}</option>)}</select>
      </label>
      <label className="min-w-0 text-sm">{tr("เป้าหมายเวลาตอบ", "Reply target")}
        <select className={input} value={target ?? ""} onChange={event => {
          const next = targetMinutes.find(minutes => String(minutes) === event.target.value) ?? null;
          setTargets(current => ({ ...current, [workspace]: next }));
          try {
            if (next) localStorage.setItem(targetKey(workspace), String(next));
            else localStorage.removeItem(targetKey(workspace));
          } catch {}
          setLoadError(undefined); setExportError(false);
        }}>
          <option value="">{tr("ไม่ตั้งเป้าหมาย", "No target")}</option>
          {targetMinutes.map(minutes => <option key={minutes} value={minutes}>{targetLabel(minutes)}</option>)}
        </select>
      </label>
    </div>}

    {canManageSources && <WebReportSources key={workspace} workspaceId={Number(workspace)} onChange={() => {
      setChannel(""); setReport(undefined); setRefresh(count => count + 1);
    }} />}
    {exportError && <p role="alert" className="text-sm text-danger">{tr("ส่งออก CSV ไม่สำเร็จ", "Could not export CSV.")}</p>}
    {error && <div role="alert" className={`${card} flex flex-wrap items-center gap-2 p-4 text-sm text-danger`}>
      {tr("โหลดรายงานไม่สำเร็จ โปรดตรวจสิทธิ์หรือเลือกช่องทางใหม่", "Could not load the report. Check access or select another channel.")}
      <Button variant="outline" size="sm" onClick={() => {
        setLoadError(undefined); setReport(undefined); setRefresh(count => count + 1);
      }}>{tr("ลองอีกครั้ง", "Retry")}</Button>
      {channel && <Button variant="ghost" size="sm" onClick={() => { setLoadError(undefined); setChannel(""); }}>
        {tr("ดูทุกช่องทาง", "Show all channels")}</Button>}
    </div>}
    {(!workspaces || (workspace && !data)) && !error &&
      <p role="status" className="text-sm text-fg-2">{tr("กำลังโหลดรายงาน…", "Loading report…")}</p>}
    {workspaces?.length === 0 && !error && <p className={`${card} p-4 text-sm text-fg-2`}>
      {tr("ยังไม่มี Workspace ที่คุณมีสิทธิ์ดูรายงาน", "You have no workspaces with reporting access.")}
    </p>}

    {data && !error && <>
      {!data.complete && <div role="status" className="rounded-xl border border-amber-500/40 bg-surface p-4 text-sm">
        <p className="m-0 font-medium">{tr("รายงานนี้ไม่ครบ ตัวเลขไม่รวมบัญชีต่อไปนี้", "This report is partial. Its numbers leave out these accounts:")}</p>
        <ul className="m-0 mt-1 list-disc pl-5 text-fg-2">{data.excluded.map((item, index) =>
          <li key={`${item.channelId}:${index}`}>{exclusionName(item)} ({exclusionReason(item.reason)})</li>)}</ul>
      </div>}
      {data.breakdown.length === 0 ? <p className={`${card} p-4 text-sm text-fg-2`}>
        {tr("ยังไม่มีช่องทางในรายงาน Workspace นี้", "No reporting channels in this workspace yet.")}
      </p> : <>
        <section className="space-y-3" aria-labelledby="sight-now">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h2 id="sight-now" className="m-0 text-lg font-semibold">{tr("ตอนนี้", "Right now")}</h2>
              <p className="m-0 text-xs text-fg-2">{tr("อัปเดตเมื่อ", "Updated")} {timestampFormat?.format(new Date(data.asOf))} ({data.timezone})</p>
            </div>
            <Button type="button" variant="outline" size="sm" disabled={refreshing} onClick={() => setRefresh(count => count + 1)}>
              <RefreshCw aria-hidden className={refreshing ? "animate-spin" : undefined} />{refreshing ? tr("กำลังอัปเดต…", "Refreshing…") : tr("อัปเดตข้อมูล", "Refresh")}
            </Button>
          </div>
          <div className={`${card} flex flex-wrap items-center gap-x-8 gap-y-3 px-4 py-3`}>
            <p className="m-0 flex items-center gap-2"><Clock3 size={18} aria-hidden className={data.totals.awaiting ? "text-amber-700 dark:text-amber-300" : "text-fg-2"} />
              <span className="text-2xl font-semibold tabular-nums">{number.format(data.totals.awaiting)}</span>
              <span className="text-sm text-fg-2">{tr("ห้องรอตอบ", "rooms awaiting reply")}</span></p>
            {data.totals.overdue === null || data.targetSeconds === null
              ? <p className="m-0 flex items-center gap-2 text-sm text-fg-2"><AlarmClock size={18} aria-hidden />
                {tr("ยังไม่ตั้งเป้าหมายเวลาตอบ เลือกได้ในตัวกรองด้านบน", "No reply target yet. Pick one in the filters above.")}</p>
              : <p className="m-0 flex items-center gap-2"><AlarmClock size={18} aria-hidden className={data.totals.overdue ? "text-danger" : "text-fg-2"} />
                <span className={`text-2xl font-semibold tabular-nums ${data.totals.overdue ? "text-danger" : ""}`}>{number.format(data.totals.overdue)}</span>
                <span className="text-sm text-fg-2">{tr(`ห้องเกินเป้า ${duration(data.targetSeconds)}`, `over the ${duration(data.targetSeconds)} target`)}</span></p>}
            {longestWait > 0 && <p className="m-0 flex items-center gap-2"><Timer size={18} aria-hidden className="text-fg-2" />
              <span className="text-sm text-fg-2">{tr("รอนานสุด", "Longest wait")}</span>
              <span className="text-lg font-semibold tabular-nums">{duration(longestWait)}</span></p>}
          </div>
        <section className={`${card} min-w-0 overflow-hidden`} aria-labelledby="sight-queue">
          <div className="flex flex-wrap items-baseline justify-between gap-2 px-4 py-3">
            <h2 id="sight-queue" className="font-semibold">{tr("คิวที่ต้องตอบ", "Reply queue")}</h2>
            {data.queue.total > data.queue.items.length && <p className="m-0 text-xs text-fg-2">
              {tr(`แสดง ${number.format(data.queue.items.length)} จาก ${number.format(data.queue.total)} ห้อง`,
                `Showing ${number.format(data.queue.items.length)} of ${number.format(data.queue.total)} rooms`)}
            </p>}
          </div>
          {data.queue.items.length === 0 ? <p className="m-0 px-4 pb-4 text-sm text-fg-2">
            {tr("ไม่มีห้องที่รอตอบตอนนี้", "No rooms are waiting for a reply.")}
          </p> : <>
            <div className="divide-y divide-hairline border-t border-hairline md:hidden">
              {data.queue.items.map(item => <div key={`${item.kind}:${item.threadId}`} className="space-y-1 px-4 py-3 text-sm">
                <div className="flex items-start justify-between gap-2">
                  <p className="m-0 min-w-0 break-words font-medium">{roomTitle(item)}</p>
                  {item.overdue && <OverdueBadge label={tr("เกินเป้าหมาย", "Overdue")} />}
                </div>
                <p className="m-0 text-xs text-fg-2">{item.channelName} · {sourceName(item.kind)}</p>
                <p className="m-0 tabular-nums">{tr("รอมาแล้ว", "Waiting")} {duration(item.waitingSeconds)}
                  {" · "}{tr(`ค้าง ${number.format(item.pending)} ข้อความ`, `${number.format(item.pending)} pending`)}
                  {" · "}{item.assignee ?? "—"}</p>
                <Link href={convohubHref(item.open)} className="inline-block pt-1 text-sm font-medium text-brand underline-offset-2 hover:underline">
                  {tr("เปิดใน ConvoHub", "Open in ConvoHub")}</Link>
              </div>)}
            </div>
            <div className="hidden overflow-x-auto md:block">
              <table className="w-full text-left text-sm tabular-nums">
                <thead className="bg-app text-xs text-fg-2">
                  <tr>{[tr("ห้อง", "Room"), tr("ช่องทาง", "Channel"), tr("รอมาแล้ว", "Waiting"), tr("ข้อความค้าง", "Pending"),
                    tr("ผู้รับผิดชอบ", "Assignee")].map(label => <th key={label} scope="col" className="px-4 py-2 font-medium">{label}</th>)}
                    <th scope="col" className="px-4 py-2"><span className="sr-only">{tr("เปิดห้อง", "Open room")}</span></th></tr>
                </thead>
                <tbody className="divide-y divide-hairline">{data.queue.items.map(item => <tr key={`${item.kind}:${item.threadId}`}>
                  <th scope="row" className="max-w-56 break-words px-4 py-3 font-medium">{roomTitle(item)}</th>
                  <td className="max-w-48 break-words px-4 py-3">{item.channelName}<span className="block text-xs text-fg-2">{sourceName(item.kind)}</span></td>
                  <td className="whitespace-nowrap px-4 py-3">{duration(item.waitingSeconds)}
                    {item.overdue && <span className="ml-2"><OverdueBadge label={tr("เกินเป้าหมาย", "Overdue")} /></span>}</td>
                  <td className="px-4 py-3">{number.format(item.pending)}</td>
                  <td className="max-w-40 break-words px-4 py-3">{item.assignee ?? "—"}</td>
                  <td className="whitespace-nowrap px-4 py-3 text-right">
                    <Link href={convohubHref(item.open)} className="font-medium text-brand underline-offset-2 hover:underline">{tr("เปิดใน ConvoHub", "Open in ConvoHub")}</Link>
                  </td>
                </tr>)}</tbody>
              </table>
            </div>
          </>}
        </section>
        </section>

        <section className="space-y-3" aria-labelledby="sight-period">
          <div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
            <h2 id="sight-period" className="m-0 text-lg font-semibold">
              {tr("ช่วง", "Period")} {calendarDate.format(new Date(data.firstDay))} – {calendarDate.format(new Date(data.lastDay))}</h2>
            <p className="m-0 text-xs text-fg-2">{data.breakdown.map(row => `${row.name} (${sourceName(row.kind)})`).join(" · ")}</p>
          </div>
          <div className="grid grid-cols-2 gap-3 lg:grid-cols-5">
            {periodCards.map(({ label, value, icon: Icon, detail, muted }) => <div className={`${card} min-w-0 p-3`} key={label}>
              <p className="m-0 flex items-start gap-2 text-sm text-fg-2"><Icon size={16} className="mt-0.5 shrink-0" aria-hidden />{label}</p>
              <p className={`m-0 mt-1.5 font-semibold tabular-nums ${muted ? "text-base text-fg-2" : "text-xl"}`}>{value}</p>
              {detail.map(line => <p className="m-0 text-xs text-fg-2" key={line}>{line}</p>)}
            </div>)}
          </div>
          <details className="text-sm text-fg-2">
            <summary className="w-fit cursor-pointer font-medium text-brand">{tr("ตัวเลขเหล่านี้นับอย่างไร", "How these numbers are counted")}</summary>
            <dl className="mt-2 grid max-w-3xl gap-2">
              <div><dt className="font-medium text-fg">{tr("ห้องรอตอบ", "Rooms awaiting reply")}</dt>
                <dd className="m-0">{tr("ห้องที่ลูกค้าส่งข้อความมาแล้วยังไม่มีคำตอบ นับ ณ ตอนนี้ ไม่ขึ้นกับช่วงเวลาที่เลือก",
                  "Rooms where the customer's latest message has no reply yet, counted now regardless of the period.")}</dd></div>
              <div><dt className="font-medium text-fg">{tr("เวลาตอบครั้งแรก", "First reply time")}</dt>
                <dd className="m-0">{tr("นับจากข้อความแรกของลูกค้าในรอบนั้นจนถึงคำตอบแรกจากเจ้าหน้าที่หรือ AI ข้อความที่ส่งซ้ำระหว่างรอไม่เริ่มนับใหม่ ห้องที่ยังไม่ได้คำตอบไม่นำมาคำนวณ",
                  "From the customer's first message in a round to the first reply by staff or AI. Repeats while waiting do not restart the clock; unanswered rooms are left out.")}</dd></div>
              <div><dt className="font-medium text-fg">{tr("ครึ่งหนึ่ง / 9 ใน 10", "Half / 9 in 10")}</dt>
                <dd className="m-0">{tr("เรียงเวลาตอบของทุกห้องจากเร็วไปช้า ครึ่งหนึ่งคือเวลาที่ห้องครึ่งแรกได้คำตอบ 9 ใน 10 คือเวลาที่ 90% ของห้องได้คำตอบ (P50 และ P90)",
                  "Sort every room's reply time; half is the time by which the faster half was answered, 9 in 10 the time by which 90% were (P50 and P90).")}</dd></div>
            </dl>
          </details>

        <section className={`${card} min-w-0 p-4`} aria-labelledby="sight-trend">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 id="sight-trend" className="font-semibold">{period === "90d" ? tr("แนวโน้มรายสัปดาห์", "Weekly trend") : tr("แนวโน้มรายวัน", "Daily trend")}</h2>
            {peak && peak.incoming > 0 && <p className="m-0 text-xs text-fg-2">
              {period === "90d" ? tr("สัปดาห์ที่ข้อความเข้าสูงสุด เริ่ม", "Busiest week from") : tr("ข้อความเข้าสูงสุด", "Peak incoming")} {calendarDate.format(new Date(peak.day))} · {number.format(peak.incoming)}
            </p>}
          </div>
          {data.totals.incoming + data.totals.human + data.totals.ai > 0 ? <>
            <div className="my-3 flex flex-wrap gap-x-4 gap-y-1 text-xs text-fg-2">
              {series.map(item => <span className="inline-flex items-center gap-1.5" key={item.key}>
                <span className="size-2 rounded-full" aria-hidden style={{ background: item.color }} />{item.label}</span>)}
            </div>
            <div className="h-60 min-w-0">
              <ResponsiveContainer width="100%" height="100%">
                <LineChart data={trend} margin={{ top: 8, right: 12, bottom: 4, left: 0 }}>
                  <CartesianGrid vertical={false} stroke="var(--hairline)" />
                  <XAxis dataKey="day" tickFormatter={value => calendarDate.format(new Date(value))} minTickGap={26} tick={{ fontSize: 11 }} />
                  <YAxis allowDecimals={false} width={34} tick={{ fontSize: 11 }} />
                  <Tooltip labelFormatter={value => period === "90d"
                    ? tr(`สัปดาห์ที่เริ่ม ${calendarDate.format(new Date(String(value)))}`, `Week of ${calendarDate.format(new Date(String(value)))}`)
                    : calendarDate.format(new Date(String(value)))} />
                  {series.map(item => <Line key={item.key} type="linear" dataKey={item.key} name={item.label}
                    stroke={item.color} strokeWidth={2} dot={false} isAnimationActive={false} />)}
                </LineChart>
              </ResponsiveContainer>
            </div>
          </> : <p className="m-0 py-8 text-sm text-fg-2">{tr("ไม่มีข้อความในช่วงที่เลือก", "No messages in this period.")}</p>}
        </section>

        <section className={`${card} min-w-0 p-4`} aria-labelledby="sight-hours">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 id="sight-hours" className="font-semibold">{tr("ข้อความเข้าตามชั่วโมง (รวมทั้งช่วง)", "Incoming by hour (whole period)")}</h2>
            {busiest && busiest.incoming > 0 && <p className="m-0 text-xs text-fg-2">
              {tr("หนาแน่นที่สุด", "Busiest")} {hourRange(busiest.hour)} · {number.format(busiest.incoming)} {tr("ข้อความ", "messages")}
            </p>}
          </div>
          {busiest && busiest.incoming > 0 ? <div className="mt-3 h-32 min-w-0">
            <ResponsiveContainer width="100%" height="100%">
              <BarChart data={data.hourly} margin={{ top: 4, right: 4, bottom: 0, left: 0 }}>
                <XAxis dataKey="hour" ticks={[0, 6, 12, 18, 23]} tickFormatter={hour => `${String(hour).padStart(2, "0")}:00`} tick={{ fontSize: 11 }} />
                <YAxis allowDecimals={false} width={30} tick={{ fontSize: 11 }} />
                <Tooltip labelFormatter={hour => hourRange(Number(hour))} formatter={value => [value, names.incoming]} />
                <Bar dataKey="incoming" fill={colors.incoming} radius={[2, 2, 0, 0]} isAnimationActive={false} />
              </BarChart>
            </ResponsiveContainer>
          </div> : <p className="m-0 py-4 text-sm text-fg-2">{tr("ไม่มีข้อความเข้าในช่วงที่เลือก", "No incoming messages in this period.")}</p>}
        </section>

        <section className={`${card} min-w-0 overflow-hidden`} aria-labelledby="sight-channels">
          <h2 id="sight-channels" className="px-4 py-3 font-semibold">{tr("แยกตามช่องทาง", "Channel breakdown")}</h2>
          <div className="overflow-x-auto">
            <table className="w-full whitespace-nowrap text-left text-sm tabular-nums">
              <thead className="bg-app text-xs text-fg-2">
                <tr>{[tr("ช่องทาง", "Channel"), tr("บทสนทนา", "Conversations"), names.incoming, names.human, names.ai,
                  tr("รอตอบตอนนี้", "Awaiting now"), tr("เกินเป้าหมาย", "Overdue"),
                  tr("ครึ่งหนึ่งได้คำตอบแรกภายใน", "Half replied within")].map(label =>
                  <th key={label} scope="col" className="px-4 py-2 font-medium">{label}</th>)}</tr>
              </thead>
              <tbody className="divide-y divide-hairline">{data.breakdown.map(row =>
                <tr key={row.id}>
                  <th scope="row" className="max-w-52 whitespace-normal break-words px-4 py-3 font-medium">{row.name}<span className="block text-xs font-normal text-fg-2">{sourceName(row.kind)}</span></th>
                  <td className="px-4 py-3">{number.format(row.conversations)}</td>
                  <td className="px-4 py-3">{number.format(row.incoming)}</td>
                  <td className="px-4 py-3">{number.format(row.human)}</td>
                  <td className="px-4 py-3">{number.format(row.ai)}</td>
                  <td className="px-4 py-3">{number.format(row.awaiting)}</td>
                  <td className="px-4 py-3">{row.overdue === null ? "—" : number.format(row.overdue)}</td>
                  <td className="px-4 py-3" title={row.p50 === null ? undefined
                    : tr(`9 ใน 10 ภายใน ${duration(row.p90)} · เฉลี่ย ${duration(row.firstReply)}`, `9 in 10 within ${duration(row.p90)} · avg. ${duration(row.firstReply)}`)}>
                    {duration(row.p50)}</td>
                </tr>)}</tbody>
            </table>
          </div>
        </section>
        {data.teams.length > 0 && <section className={`${card} min-w-0 overflow-hidden`} aria-labelledby="sight-teams">
          <h2 id="sight-teams" className="px-4 py-3 font-semibold">{tr("คำตอบแยกตามทีม AI", "Replies by Team Agent")}</h2>
          <div className="overflow-x-auto">
            <table className="w-full text-left text-sm tabular-nums">
              <thead className="bg-app text-xs text-fg-2"><tr>
                <th scope="col" className="px-4 py-2 font-medium">{tr("ทีม AI", "Team Agent")}</th>
                <th scope="col" className="px-4 py-2 font-medium">{tr("ประเภทช่องทาง", "Channel type")}</th>
                <th scope="col" className="px-4 py-2 font-medium">{names.ai}</th>
              </tr></thead>
              <tbody className="divide-y divide-hairline">{data.teams.map(team => <tr key={`${team.kind}:${team.id}`}>
                <th scope="row" className="break-words px-4 py-3 font-medium">{team.name}</th>
                <td className="px-4 py-3">{sourceName(team.kind)}</td><td className="px-4 py-3">{number.format(team.ai)}</td>
              </tr>)}</tbody>
            </table>
          </div>
          {data.totals.ai > data.teams.reduce((sum, team) => sum + team.ai, 0) &&
            <p className="px-4 text-xs text-fg-2">{tr("ยอดรวม AI รวมคำตอบเดิมที่ไม่มีข้อมูลระบุทีม", "AI totals include historical replies without a recorded team.")}</p>}
        </section>}
        </section>
      </>}
    </>}
  </section>;
}
