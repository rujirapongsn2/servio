"use client";

import { useEffect, useState } from "react";
import { Button } from "@/components/ui/Button";
import { useAdminLocale } from "@/lib/admin-locale";
import { isRow } from "@/lib/convohub-inbox";
import { workflowRequest } from "@/lib/team-workflow";

function parseSources(value: unknown) {
  if (!Array.isArray(value)) throw new Error("Invalid sources");
  return value.map((row: unknown) => {
    if (!isRow(row) || typeof row.id !== "number" || typeof row.name !== "string"
      || typeof row.team_name !== "string" || typeof row.enabled !== "boolean"
      || !(row.channel_id === null || typeof row.channel_id === "number")) throw new Error("Invalid source");
    return { id: row.id, name: row.name, team: row.team_name, channelId: row.channel_id, enabled: row.enabled };
  });
}

export function WebReportSources({ workspaceId, onChange }: { workspaceId: number; onChange: () => void }) {
  const { locale } = useAdminLocale();
  const thai = locale === "th";
  const tr = (th: string, en: string) => thai ? th : en;
  const path = `/workspaces/${workspaceId}/convosight/web-sources`;
  const [sources, setSources] = useState<ReturnType<typeof parseSources>>();
  const [busy, setBusy] = useState<number>();
  const [refresh, setRefresh] = useState(0);
  const [error, setError] = useState(false);
  const [message, setMessage] = useState<"enabled" | "paused">();
  // Pausing or adding changes what every viewer of this workspace report counts, so it is confirmed in place first.
  const [confirming, setConfirming] = useState<number>();

  useEffect(() => {
    const controller = new AbortController();
    workflowRequest(path, { signal: controller.signal }).then(parseSources).then(rows => {
      if (!controller.signal.aborted) setSources(rows);
    }).catch(() => { if (!controller.signal.aborted) setError(true); });
    return () => controller.abort();
  }, [path, refresh]);

  async function change(source: NonNullable<typeof sources>[number]) {
    if (busy !== undefined) return;
    setBusy(source.id);
    setConfirming(undefined);
    setError(false);
    setMessage(undefined);
    try {
      await workflowRequest(source.enabled ? `${path}/${source.channelId}` : path,
        source.enabled ? { method: "DELETE" } : { method: "POST", body: JSON.stringify({ api_key_id: source.id }) });
      setRefresh(count => count + 1);
      setMessage(source.enabled ? "paused" : "enabled");
      onChange();
    } catch {
      setError(true);
    } finally {
      setBusy(undefined);
    }
  }

  return <details className="rounded-xl border border-hairline bg-surface">
    <summary className="cursor-pointer p-3 text-sm font-medium">{tr("จัดการแหล่งข้อมูล Web Chat", "Manage Web Chat sources")}</summary>
    <div className="space-y-2 border-t border-hairline px-4 py-3">
      {error && <p role="alert" className="m-0 text-sm text-danger">{tr("จัดการแหล่งข้อมูลไม่สำเร็จ โปรดตรวจสอบสิทธิ์และลองใหม่", "Could not manage sources. Check permissions and try again.")}</p>}
      {message && <p role="status" className="m-0 text-sm text-fg-2">{message === "enabled" ? tr("เพิ่ม Web Chat ในรายงานแล้ว", "Web Chat added to reports.") : tr("พักแหล่งข้อมูลแล้ว", "Reporting source paused.")}</p>}
      {!sources && !error && <p role="status" className="text-sm text-fg-2">{tr("กำลังโหลดช่องทาง…", "Loading channels…")}</p>}
      {sources?.length === 0 && <p className="text-sm text-fg-2">{tr("ยังไม่มี Web Chat ที่คุณเป็นเจ้าของ Team Agent และเพิ่มในรายงานนี้ได้", "No eligible Web Chat sources owned by your Team Agents.")}</p>}
      {sources && <div className="divide-y divide-hairline">{sources.map(source =>
        <div key={source.id} className="flex flex-wrap items-center justify-between gap-2 py-2 text-sm">
          <div className="min-w-0 break-words">
            <p className="m-0 font-medium">{source.name}</p>
            <p className="m-0 text-xs text-fg-2">{source.team}</p>
          </div>
          {confirming === source.id ? <div role="group" aria-label={source.name} className="flex basis-full flex-wrap items-center gap-2 rounded-lg bg-muted px-3 py-2">
            <p className="m-0 min-w-0 flex-1 text-sm">{source.enabled
              ? tr(`หยุดนับ ${source.name} ในรายงานนี้? ทุกคนที่ดูรายงานของพื้นที่ทำงานนี้จะไม่เห็นตัวเลขของช่องทางนี้อีก`,
                `Stop counting ${source.name} in this report? Everyone viewing this workspace report will stop seeing its numbers.`)
              : tr(`เริ่มนับ ${source.name} ในรายงานนี้? ทุกคนที่ดูรายงานของพื้นที่ทำงานนี้จะเห็นตัวเลขของช่องทางนี้`,
                `Start counting ${source.name} in this report? Everyone viewing this workspace report will see its numbers.`)}</p>
            <Button size="sm" variant="outline" type="button" onClick={() => setConfirming(undefined)}>{tr("ยกเลิก", "Cancel")}</Button>
            <Button size="sm" variant={source.enabled ? "stop" : "primary"} type="button" data-viewer-action-bypass="true" disabled={busy !== undefined}
              onClick={() => void change(source)}>{source.enabled ? tr("ยืนยันพักการรายงาน", "Pause reporting") : tr("ยืนยันเพิ่มในรายงาน", "Add to report")}</Button>
          </div> : <Button variant="outline" size="sm" type="button" data-viewer-action-bypass="true" disabled={busy !== undefined}
            onClick={() => setConfirming(source.id)} aria-label={source.enabled ? tr(`พักรายงาน ${source.name}`, `Pause reporting for ${source.name}`)
              : tr(`เพิ่ม ${source.name} ในรายงาน`, `Add ${source.name} to reports`)}>
            {source.enabled ? tr("พักการรายงาน", "Pause reporting") : tr("เพิ่มในรายงาน", "Add to reports")}
          </Button>}
        </div>)}</div>}
    </div>
  </details>;
}
