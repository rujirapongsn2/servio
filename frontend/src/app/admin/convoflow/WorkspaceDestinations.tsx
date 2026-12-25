"use client";

import { useEffect, useState } from "react";
import { Button } from "@/components/ui/Button";
import { isRow } from "@/lib/convohub-inbox";
import { workflowRequest } from "@/lib/team-workflow";
import { id } from "./model";

type Translate = (thai: string, english: string) => string;

function parseDestinations(value: unknown) {
  if (!Array.isArray(value)) throw new Error("Invalid destinations");
  return value.map((row: unknown) => {
    if (!isRow(row) || !id(row.id) || typeof row.name !== "string" || typeof row.granted !== "boolean"
      || typeof row.current !== "boolean" || typeof row.can_grant !== "boolean") throw new Error("Invalid destination");
    return { id: row.id, name: row.name, granted: row.granted, current: row.current, canGrant: row.can_grant };
  });
}

export function WorkspaceDestinations({ workspaceId, channelId, tr, defaultOpen = false, onChange }: {
  workspaceId: number; channelId: number | null; tr: Translate; defaultOpen?: boolean; onChange?: () => void;
}) {
  const channelPath = channelId === null ? "" : `/channels/${channelId}`;
  const path = `/convoflow/workspaces/${workspaceId}${channelPath}/destinations`;
  const [open, setOpen] = useState(defaultOpen);
  const [items, setItems] = useState<ReturnType<typeof parseDestinations>>();
  const [pending, setPending] = useState<number>();
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    if (!open) return;
    const abort = new AbortController();
    workflowRequest(path, { signal: abort.signal }).then(parseDestinations).then(result => {
      if (!abort.signal.aborted) { setItems(result); setFailed(false); }
    }).catch(() => { if (!abort.signal.aborted) setFailed(true); });
    return () => abort.abort();
  }, [open, path]);

  async function change(toolId: number, method: "PUT" | "DELETE") {
    setPending(toolId);
    setFailed(false);
    try {
      await workflowRequest(`${path}/${toolId}`, { method });
      setItems(parseDestinations(await workflowRequest(path)));
      onChange?.();
    } catch {
      setFailed(true);
    } finally {
      setPending(undefined);
    }
  }

  return <details className="basis-full" open={open} onToggle={event => setOpen(event.currentTarget.open)}>
    <summary className="w-fit cursor-pointer text-sm font-medium text-brand">{tr("ปลายทางรายงาน", "Report destinations")}</summary>
    {failed && <p className="mt-2 text-sm text-danger" role="alert">{tr("จัดการปลายทางไม่สำเร็จ", "Could not manage report destinations.")}</p>}
    {!failed && !items && <p className="mt-2 text-sm text-fg-2" role="status">{tr("กำลังโหลด", "Loading…")}</p>}
    {items?.length === 0 && <p className="mt-2 text-sm text-fg-2">
      {tr("ยังไม่มีระบบปลายทางที่รับรายงานได้ ผู้ดูแลระบบต้องเพิ่มไว้ในหน้า Custom API ก่อน", "No report-compatible Custom APIs are available. An administrator must add one on the Custom API page first.")}
    </p>}
    {!!items?.length && <ul className="mt-2 max-w-xl divide-y divide-border">
      {items.map(item => <li key={item.id} className="flex flex-wrap items-center justify-between gap-2 py-2">
        <span className="min-w-0 break-words text-sm">{item.name}
          {item.granted && !item.current && <span className="block text-xs text-fg-2">
            {tr("การตั้งค่าเปลี่ยน ต้องอนุมัติอีกครั้ง", "Configuration changed. Approval required.")}
          </span>}
        </span>
        <div className="flex flex-wrap gap-1">
          {!item.current && item.canGrant && <Button data-viewer-action-bypass size="sm" variant="outline" disabled={pending !== undefined}
            onClick={() => void change(item.id, "PUT")}>{tr("อนุมัติ", "Approve")}</Button>}
          {item.granted && <Button data-viewer-action-bypass size="sm" variant="outline" disabled={pending !== undefined}
            onClick={() => void change(item.id, "DELETE")}>{tr("ถอนสิทธิ์ปลายทาง", "Revoke destination")}</Button>}
        </div>
      </li>)}
    </ul>}
  </details>;
}
