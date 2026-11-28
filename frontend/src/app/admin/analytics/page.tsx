"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { Bot, Clock3, Download, Inbox, MessageSquare, Users } from "lucide-react";
import { CartesianGrid, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { Button } from "@/components/ui/Button";
import { useAdminLocale } from "@/lib/admin-locale";
import { isRow } from "@/lib/convohub-inbox";
import { workflowFetch, workflowRequest } from "@/lib/team-workflow";

import { WebReportSources } from "./components/WebReportSources";

const scopesPath = "/workspaces/convosight";
const input = "mt-1 block w-full rounded-lg border border-control bg-surface px-3 py-2 text-sm text-fg";
const card = "rounded-xl border border-hairline bg-surface";
const periods = ["7d", "30d", "90d"] as const;
type Period = (typeof periods)[number];

function parseChannel(value: unknown) {
  if (!isRow(value) || typeof value.id !== "number" || typeof value.name !== "string") throw new Error("Invalid channel");
  return { id: value.id, name: value.name, kind: value.kind === "web_chat" ? "web_chat" : "line",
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
    || typeof value.reply_samples !== "number" || !(value.first_reply_seconds === null || typeof value.first_reply_seconds === "number")) {
    throw new Error("Invalid report metrics");
  }
  return { ...parseVolume(value), conversations: value.conversations, awaiting: value.awaiting,
    firstReply: value.first_reply_seconds, samples: value.reply_samples };
}

function parseReport(value: unknown) {
  if (!isRow(value) || !Array.isArray(value.channels) || !Array.isArray(value.daily) || !Array.isArray(value.breakdown)
    || typeof value.first_day !== "string" || typeof value.last_day !== "string"
    || typeof value.as_of !== "string" || typeof value.timezone !== "string") throw new Error("Invalid report");
  return {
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

export default function ConvoSightPage() {
  const { locale } = useAdminLocale();
  const thai = locale === "th";
  const tr = (th: string, en: string) => thai ? th : en;
  const [workspaces, setWorkspaces] = useState<ReturnType<typeof parseChannel>[]>();
  const [workspace, setWorkspace] = useState("");
  const [channel, setChannel] = useState("");
  const [period, setPeriod] = useState<Period>("7d");
  const [report, setReport] = useState<{ path: string; data: ReturnType<typeof parseReport> }>();
  const [loadError, setLoadError] = useState<string>();
  const [exportError, setExportError] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const number = new Intl.NumberFormat(thai ? "th-TH" : "en");
  const calendarDate = new Intl.DateTimeFormat(thai ? "th-TH" : "en", {
    day: "numeric", month: "short", timeZone: "UTC",
  });
  const query = new URLSearchParams({ period, ...(channel ? { channel_id: channel } : {}) });
  const path = `/workspaces/${workspace}/convosight?${query}`;
  const data = report?.path === path ? report.data : undefined;
  const channels = String(report?.data.workspace.id) === workspace ? report?.data.channels : undefined;
  const canManageSources = workspaces?.some(row => String(row.id) === workspace && row.canManageSources);
  const sourceName = (kind: string) => kind === "web_chat" ? "Web Chat" : "LINE";
  const duration = (seconds: number | null) => {
    if (seconds === null) return "—";
    if (seconds < 60) return `${number.format(seconds)} ${tr("วิ", "sec")}`;
    if (seconds < 3600) return `${number.format(Math.round(seconds / 60))} ${tr("นาที", "min")}`;
    return `${number.format(Math.round(seconds / 360) / 10)} ${tr("ชม.", "hr")}`;
  };

  useEffect(() => {
    const controller = new AbortController();
    workflowRequest(scopesPath, { signal: controller.signal }).then(value => {
      if (!Array.isArray(value)) throw new Error("Invalid workspace list");
      if (controller.signal.aborted) return;
      const rows = value.map(parseChannel);
      setWorkspaces(rows);
      setWorkspace(current => rows.some(row => String(row.id) === current) ? current : String(rows[0]?.id ?? ""));
    }).catch(() => { if (!controller.signal.aborted) setLoadError("workspaces"); });
    return () => controller.abort();
  }, [refresh]);

  useEffect(() => {
    if (!workspace) return;
    const controller = new AbortController();
    workflowRequest(path, { signal: controller.signal }).then(parseReport).then(data => {
      if (!controller.signal.aborted) setReport({ path, data });
    }).catch(() => { if (!controller.signal.aborted) setLoadError(path); });
    return () => controller.abort();
  }, [path, workspace, refresh]);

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
  const cards = data ? [
    { label: tr("บทสนทนาที่มีข้อความเข้า", "Conversations with incoming messages"), value: number.format(data.totals.conversations), icon: Inbox },
    { label: tr("ข้อความเข้า", "Incoming messages"), value: number.format(data.totals.incoming), icon: MessageSquare },
    { label: tr("คำตอบจากเจ้าหน้าที่", "Human replies"), value: number.format(data.totals.human), icon: Users },
    { label: tr("คำตอบจาก AI", "AI replies"), value: number.format(data.totals.ai), icon: Bot, detail: aiShare ? tr(`${aiShare} ของคำตอบ`, `${aiShare} of replies`) : undefined },
    { label: tr("รอตอบตอนนี้", "Awaiting reply now"), value: number.format(data.totals.awaiting), icon: Clock3 },
  ] : [];
  const names = { incoming: tr("ข้อความเข้า", "Incoming"), human: tr("เจ้าหน้าที่", "Human replies"), ai: tr("AI", "AI replies") };
  const colors = { incoming: "var(--brand)", human: "#078567", ai: "#8b5bd1" };
  const series = [
    { key: "incoming", color: colors.incoming, label: names.incoming },
    { key: "human", color: colors.human, label: names.human },
    { key: "ai", color: colors.ai, label: names.ai },
  ];
  const peak = data?.daily.length ? data.daily.reduce((maximum, day) => day.incoming > maximum.incoming ? day : maximum) : undefined;

  return <section className="min-w-0 space-y-4">
    <header className="flex flex-wrap items-end justify-between gap-3">
      <div>
        <h1 className="text-2xl font-semibold">ConvoSight</h1>
        <p className="m-0 text-sm text-fg-2">{tr("ภาพรวมการสื่อสารของ Workspace แยกตามช่องทางและทีม AI", "Workspace communication by channel and AI team")}</p>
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

    {Boolean(workspaces?.length) && <div className={`${card} grid gap-3 p-4 sm:grid-cols-3`}>
      <label className="min-w-0 text-sm">Workspace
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
    </div>}

    {canManageSources && <WebReportSources key={workspace} workspaceId={Number(workspace)} onChange={() => {
      setChannel(""); setReport(undefined); setRefresh(count => count + 1);
    }} />}
    {exportError && <p role="alert" className="text-sm text-danger">{tr("ส่งออก CSV ไม่สำเร็จ", "Could not export CSV.")}</p>}
    {error && <div role="alert" className={`${card} flex flex-wrap items-center gap-2 p-4 text-sm text-danger`}>
      {tr("โหลดรายงานไม่สำเร็จ โปรดตรวจสิทธิ์หรือเลือกช่องทางใหม่", "Could not load the report. Check access or select another channel.")}
      <Button variant="outline" size="sm" onClick={() => {
        setLoadError(undefined); setReport(undefined); setChannel(""); setRefresh(count => count + 1);
      }}>{tr("ลองอีกครั้ง", "Retry")}</Button>
    </div>}
    {(!workspaces || (workspace && !data)) && !error &&
      <p role="status" className="text-sm text-fg-2">{tr("กำลังโหลดรายงาน…", "Loading report…")}</p>}
    {workspaces?.length === 0 && !error && <p className={`${card} p-4 text-sm text-fg-2`}>
      {tr("ยังไม่มี Workspace ที่คุณมีสิทธิ์ดูรายงาน", "You have no workspaces with reporting access.")}
    </p>}

    {data && !error && <>
      <p className="m-0 text-xs text-fg-2">{calendarDate.format(new Date(data.firstDay))} – {calendarDate.format(new Date(data.lastDay))}
        {" · "}{data.timezone}{" · "}{tr("ข้อมูลถึง", "As of")}{" "}
        {new Intl.DateTimeFormat(thai ? "th-TH" : "en", { timeStyle: "short", timeZone: data.timezone }).format(new Date(data.asOf))}</p>
      {data.breakdown.length === 0 ? <p className={`${card} p-4 text-sm text-fg-2`}>
        {tr("ยังไม่มีช่องทางในรายงาน Workspace นี้", "No reporting channels in this workspace yet.")}
      </p> : <>
        <div className="grid grid-cols-2 gap-3 lg:grid-cols-3 2xl:grid-cols-6">
          {cards.map(({ label, value, icon: Icon, detail }) => <div className={`${card} min-w-0 p-3 sm:p-4`} key={label}>
            <p className="m-0 flex items-start gap-2 text-sm text-fg-2"><Icon size={16} className="mt-0.5 shrink-0 text-brand" aria-hidden />{label}</p>
            <p className="m-0 mt-2 text-2xl font-semibold tabular-nums">{value}</p>
            {detail && <p className="m-0 text-xs text-fg-2">{detail}</p>}
          </div>)}
          <div className={`${card} min-w-0 p-3 sm:p-4`}>
            <p className="m-0 text-sm text-fg-2">{tr("เวลาตอบครั้งแรกเฉลี่ย", "Average first reply")}</p>
            <p className="m-0 mt-2 text-2xl font-semibold tabular-nums">{duration(data.totals.firstReply)}</p>
            <p className="m-0 text-xs text-fg-2">{tr("ห้องใหม่ที่ตอบแล้ว", "New conversations answered")} {number.format(data.totals.samples)}</p>
          </div>
        </div>

        <section className={`${card} min-w-0 p-4`} aria-labelledby="sight-trend">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 id="sight-trend" className="font-semibold">{tr("แนวโน้มการสื่อสาร", "Communication trend")}</h2>
            {peak && peak.incoming > 0 && <p className="m-0 text-xs text-fg-2">
              {tr("ข้อความเข้าสูงสุด", "Peak incoming")} {calendarDate.format(new Date(peak.day))} · {number.format(peak.incoming)}
            </p>}
          </div>
          {data.totals.incoming + data.totals.human + data.totals.ai > 0 ? <>
            <div className="my-3 flex flex-wrap gap-x-4 gap-y-1 text-xs text-fg-2">
              {series.map(item => <span className="inline-flex items-center gap-1.5" key={item.key}>
                <span className="size-2 rounded-full" aria-hidden style={{ background: item.color }} />{item.label}</span>)}
            </div>
            <div className="h-60 min-w-0">
              <ResponsiveContainer width="100%" height="100%">
                <LineChart data={data.daily} margin={{ top: 8, right: 12, bottom: 4, left: 0 }}>
                  <CartesianGrid vertical={false} stroke="var(--hairline)" />
                  <XAxis dataKey="day" tickFormatter={value => calendarDate.format(new Date(value))} minTickGap={26} tick={{ fontSize: 11 }} />
                  <YAxis allowDecimals={false} width={34} tick={{ fontSize: 11 }} />
                  <Tooltip labelFormatter={value => calendarDate.format(new Date(String(value)))} />
                  {series.map(item => <Line key={item.key} type="monotone" dataKey={item.key} name={item.label}
                    stroke={item.color} strokeWidth={2} dot={false} isAnimationActive={false} />)}
                </LineChart>
              </ResponsiveContainer>
            </div>
          </> : <p className="m-0 py-8 text-sm text-fg-2">{tr("ไม่มีข้อความในช่วงที่เลือก", "No messages in this period.")}</p>}
        </section>

        <section className={`${card} min-w-0 overflow-hidden`} aria-labelledby="sight-channels">
          <h2 id="sight-channels" className="px-4 py-3 font-semibold">{tr("แยกตามช่องทาง", "Channel breakdown")}</h2>
          <div className="overflow-x-auto">
            <table className="w-full whitespace-nowrap text-left text-sm tabular-nums">
              <thead className="bg-app text-xs text-fg-2">
                <tr>{[tr("ช่องทาง", "Channel"), tr("บทสนทนา", "Conversations"), names.incoming, names.human, names.ai,
                  tr("รอตอบตอนนี้", "Awaiting now"), tr("ตอบครั้งแรกเฉลี่ย", "Avg. first reply")].map(label =>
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
                  <td className="px-4 py-3">{duration(row.firstReply)}</td>
                </tr>)}</tbody>
            </table>
          </div>
        </section>
        {data.teams.length > 0 && <section className={`${card} min-w-0 overflow-hidden`} aria-labelledby="sight-teams">
          <h2 id="sight-teams" className="px-4 py-3 font-semibold">{tr("คำตอบแยกตาม Team Agent", "Replies by Team Agent")}</h2>
          <div className="overflow-x-auto">
            <table className="w-full text-left text-sm tabular-nums">
              <thead className="bg-app text-xs text-fg-2"><tr>
                <th scope="col" className="px-4 py-2 font-medium">Team Agent</th>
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
      </>}
    </>}
  </section>;
}
