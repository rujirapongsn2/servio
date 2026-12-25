"use client";

import { useRef, useState } from "react";
import { LayoutTemplate, X } from "lucide-react";

import { Button } from "@/components/ui/Button";
import { workflowRequest } from "@/lib/team-workflow";
import { parseTemplates, type Template } from "./templates";

type Translate = (th: string, en: string) => string;

export function TemplateGallery({ workspaceId, channelId, disabled, onChoose, tr }: {
  workspaceId: number; channelId: number | null; disabled: boolean; onChoose: (template: Template) => void; tr: Translate;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [items, setItems] = useState<Template[]>();
  const [failed, setFailed] = useState(false);
  const title = tr("เริ่มจาก Template", "Start from a template");

  async function load() {
    setFailed(false);
    try {
      setItems(parseTemplates(await workflowRequest(
        `/convoflow/workspaces/${workspaceId}/workflow-templates${channelId === null ? "" : `?channel_id=${channelId}`}`)));
    } catch { setFailed(true); }
  }

  const senders: Record<string, string> = { customer: tr("ลูกค้า", "Customer"), ai: "AI", person: tr("พนักงาน", "Staff") };
  return <>
    <Button variant="outline" disabled={disabled} onClick={() => { dialog.current?.showModal(); void load(); }}>
      <LayoutTemplate aria-hidden />{title}
    </Button>
    <dialog ref={dialog} aria-label={title}
      className="m-auto max-h-[90dvh] w-[min(44rem,94vw)] overflow-y-auto rounded-xl bg-surface p-4 text-sm text-fg backdrop:bg-black/40">
      <div className="flex items-center justify-between gap-2">
        <h2 className="text-base font-semibold">{title}</h2>
        <Button size="iconSmall" variant="ghost" aria-label={tr("ปิด", "Close")} title={tr("ปิด", "Close")} onClick={() => dialog.current?.close()}><X /></Button>
      </div>
      <p className="mb-3 text-fg-2">{tr("เปิดเป็นฉบับร่างให้ตรวจก่อนบันทึก ยังไม่เปิดเวลาและไม่ส่งจริง", "Opens a draft to check before saving. Nothing is scheduled or sent.")}</p>
      {failed && <div role="alert" className="flex flex-wrap items-center gap-2">{tr("โหลด Template ไม่สำเร็จ", "Templates could not be loaded.")}
        <Button size="sm" variant="outline" onClick={() => void load()}>{tr("ลองใหม่", "Retry")}</Button></div>}
      {!items && !failed && <p role="status">{tr("กำลังโหลด", "Loading…")}</p>}
      <ul className="divide-y divide-border">
        {items?.map(item => <li key={item.id} data-template={item.id} className="grid min-w-0 gap-2 py-3 [overflow-wrap:anywhere]">
          <div className="flex flex-wrap items-start justify-between gap-2">
            <div className="min-w-0 flex-1 basis-56">
              <h3 className="font-medium">{tr(item.name.th, item.name.en)}</h3>
              <p className="text-fg-2">{item.kind === "rule" ? tr("กฎแจ้งเหตุ", "Alert rule") : tr("รายงาน", "Workflow")} · {tr(item.trigger.th, item.trigger.en)}</p>
            </div>
            <Button size="sm" aria-label={tr(`ใช้ ${item.name.th}`, `Use ${item.name.en}`)}
              onClick={() => { dialog.current?.close(); onChoose(item); }}>{tr("ใช้", "Use")}</Button>
          </div>
          <p>{tr(item.result.th, item.result.en)}</p>
          <details>
            <summary className="cursor-pointer text-fg-2">{tr("ตัวอย่าง ผลที่ควรได้ และสิ่งที่ต้องตั้ง", "Sample, expected result and setup")}</summary>
            <ol className="my-2 grid gap-1 rounded-lg bg-muted p-2">
              {item.sample.map((line, i) => <li key={i}>
                <span className="text-fg-2">{tr(`นาทีที่ ${line.minute}`, `Min ${line.minute}`)} · {senders[line.sender] ?? line.sender}: </span>
                {line.text || <em>{tr("สร้างคำตอบไม่สำเร็จ", "Answer failed")}</em>}
              </li>)}
            </ol>
            <dl className="grid gap-2">
              {([[tr("ผลที่ควรได้", "Expected result"), item.expected], [tr("ต้องตั้งก่อนใช้", "Set up first"), item.setup],
                [tr("เมื่อมีปัญหา", "If something is missing"), item.failure]] as const).map(([label, text]) =>
                <div key={label}><dt className="font-medium">{label}</dt><dd>{tr(text.th, text.en)}</dd></div>)}
            </dl>
          </details>
        </li>)}
      </ul>
    </dialog>
  </>;
}
