"use client";

import { useEffect, useState } from "react";
import { Button } from "@/components/ui/Button";
import { isRow } from "@/lib/convohub-inbox";
import { workflowRequest } from "@/lib/team-workflow";
import { DeliveryReview } from "./DeliveryReview";
import { id, parseDeliveryCard } from "./model";

type Translate = (thai: string, english: string) => string;

function parseDestinations(value: unknown) {
  if (!Array.isArray(value)) throw new Error("Invalid destinations");
  return value.map((row: unknown) => {
    if (!isRow(row) || !id(row.id) || typeof row.name !== "string" || typeof row.granted !== "boolean"
      || typeof row.current !== "boolean" || typeof row.can_grant !== "boolean"
      || typeof row.review !== "string") throw new Error("Invalid destination");
    return { id: row.id, name: row.name, granted: row.granted, current: row.current, canGrant: row.can_grant,
      review: row.review, card: row.card == null ? null : parseDeliveryCard(row.card) };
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
  const [approving, setApproving] = useState<{ id: number; recipient: string; internal: boolean }>();

  useEffect(() => {
    if (!open) return;
    const abort = new AbortController();
    workflowRequest(path, { signal: abort.signal }).then(parseDestinations).then(result => {
      if (!abort.signal.aborted) { setItems(result); setFailed(false); }
    }).catch(() => { if (!abort.signal.aborted) setFailed(true); });
    return () => abort.abort();
  }, [open, path]);

  async function change(toolId: number, method: "PUT" | "DELETE", approval?: { recipient: string; audience: "internal"; review: string }) {
    setPending(toolId);
    setFailed(false);
    try {
      await workflowRequest(`${path}/${toolId}`, { method, ...(approval ? { body: JSON.stringify(approval) } : {}) });
      setApproving(undefined);
      setItems(parseDestinations(await workflowRequest(path)));
      onChange?.();
    } catch {
      setFailed(true);
      // The settings may have changed since they were shown. Show the current ones before another try.
      setApproving(undefined);
      await workflowRequest(path).then(parseDestinations).then(setItems).catch(() => undefined);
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
            {item.card && !item.card.recipient ? tr("ยังไม่ระบุผู้รับ ต้องอนุมัติอีกครั้ง", "No recipient named. Approval required.")
              : tr("การตั้งค่าเปลี่ยน ต้องอนุมัติอีกครั้ง", "Configuration changed. Approval required.")}
          </span>}
          {item.current && item.card && <span className="block text-xs text-fg-2">
            {tr("ผู้รับ", "Recipient")} {item.card.recipient}{item.card.approvedBy && ` · ${tr("อนุมัติโดย", "approved by")} ${item.card.approvedBy}`}
          </span>}
        </span>
        <div className="flex flex-wrap gap-1">
          {!item.current && item.canGrant && item.card && approving?.id !== item.id && <Button data-viewer-action-bypass size="sm" variant="outline" disabled={pending !== undefined}
            onClick={() => setApproving({ id: item.id, recipient: item.card?.recipient ?? "", internal: false })}>{tr("ตรวจและอนุมัติ", "Review and approve")}</Button>}
          {item.granted && <Button data-viewer-action-bypass size="sm" variant="outline" disabled={pending !== undefined}
            onClick={() => void change(item.id, "DELETE")}>{tr("ถอนสิทธิ์ปลายทาง", "Revoke destination")}</Button>}
        </div>
        {approving?.id === item.id && item.card && <form className="grid basis-full gap-3" onSubmit={event => {
          event.preventDefault();
          void change(item.id, "PUT", { recipient: approving.recipient.trim(), audience: "internal", review: item.review });
        }}>
          <DeliveryReview card={item.card} tr={tr} />
          <label className="grid gap-1 text-sm">{tr("ใครได้รับรายงานที่ปลายทางนี้", "Who receives reports at this destination")}
            <input className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm" required maxLength={80} value={approving.recipient}
              placeholder={tr("เช่น หัวหน้าฝ่ายขาย", "For example, sales managers")}
              onChange={event => setApproving({ ...approving, recipient: event.target.value })} />
          </label>
          <label className="flex items-start gap-2 text-sm">
            <input className="mt-1" type="checkbox" required checked={approving.internal}
              onChange={event => setApproving({ ...approving, internal: event.target.checked })} />
            {tr("ผู้รับเป็นคนหรือระบบภายในองค์กร ไม่ใช่ลูกค้า การตอบลูกค้าให้ทำใน Inbox", "The recipient is a person or system inside the organization, not a customer. Reply to customers in Inbox.")}
          </label>
          <div className="flex flex-wrap gap-2">
            <Button data-viewer-action-bypass type="submit" size="sm" disabled={pending !== undefined || !approving.internal || !approving.recipient.trim()}>{tr("อนุมัติปลายทาง", "Approve destination")}</Button>
            <Button type="button" size="sm" variant="outline" onClick={() => setApproving(undefined)}>{tr("ยกเลิก", "Cancel")}</Button>
          </div>
        </form>}
      </li>)}
    </ul>}
  </details>;
}
