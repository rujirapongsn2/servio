"use client";

import { useEffect, useState, type FormEvent } from "react";
import { FileText } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { getApiBaseUrl } from "@/lib/api";
import { parseWhatsAppSend, parseWhatsAppTemplates, type WhatsAppSendOutcome, type WhatsAppTemplate } from "@/lib/convohub-inbox";
import { workflowRequest } from "@/lib/team-workflow";

export type TemplateUse = { name: string; language: string; variables: string[] };
export type WhatsAppDraft =
  | { requestId: string; text: string }
  | { requestId: string; template: TemplateUse }
  | { requestId: string; file: File; caption: string };

type Unsent<T> = T extends unknown ? Omit<T, "requestId"> : never;
export type WhatsAppMessageDraft = Unsent<WhatsAppDraft>;

/** Identifies a message, so a retry of the same message reuses its request id and the server replays it instead of
 * sending it twice. A different message gets a new id. */
export function draftKey(draft: WhatsAppMessageDraft): string {
  if ("text" in draft) return `text:${draft.text}`;
  if ("template" in draft) return `template:${JSON.stringify(draft.template)}`;
  return `file:${draft.file.name}:${draft.file.size}:${draft.file.lastModified}:${draft.caption}`;
}

/** Whether the server recorded a final answer, so the request id can be forgotten. While a send is in progress, or
 * after a conflict, a server error or a lost connection, the message may already have reached the customer, so a retry
 * keeps the id and the server replays it. A recorded "unconfirmed" send is shown in the chat; staff check it and a
 * deliberate resend is a new message. */
export function settled(outcome: WhatsAppSendOutcome): boolean {
  if (outcome.kind === "sent") return outcome.status !== "sending";
  if (outcome.kind === "refused") return true;
  return outcome.httpStatus < 500 && outcome.httpStatus !== 409;
}

export function mediaKind(file: File): "image" | "audio" | "video" | "document" {
  const type = file.type.split("/")[0];
  return type === "image" || type === "audio" || type === "video" ? type : "document";
}

/** Sends through /messages or /media and reads every answer, including policy refusals, without throwing on them. */
export async function sendWhatsApp(threadPath: string, draft: WhatsAppDraft): Promise<WhatsAppSendOutcome> {
  const headers: Record<string, string> = { Authorization: `Bearer ${localStorage.getItem("adminToken") ?? ""}` };
  let body: BodyInit;
  if ("file" in draft) {
    const form = new FormData();
    const kind = mediaKind(draft.file);
    form.set("request_id", draft.requestId);
    form.set("kind", kind);
    form.set("file", draft.file);
    if (draft.caption.trim() && kind !== "audio") form.set("caption", draft.caption.trim());
    body = form;
  } else {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify("text" in draft ? { request_id: draft.requestId, text: draft.text }
      : { request_id: draft.requestId, template: draft.template });
  }
  const response = await fetch(`${getApiBaseUrl()}/api/admin${threadPath}/${"file" in draft ? "media" : "messages"}`, {
    method: "POST", headers, body, cache: "no-store",
  });
  return parseWhatsAppSend(response.status, await response.json().catch(() => null));
}

const reasonWords: Record<string, [string, string]> = {
  window_closed: ["เกิน 24 ชั่วโมงนับจากข้อความล่าสุดของลูกค้า ส่งได้เฉพาะ template ที่อนุมัติแล้ว",
    "More than 24 hours have passed since the customer last wrote. Only an approved template can be sent."],
  session_closed: ["ห้องนี้ปิดไปแล้ว", "This conversation is closed."],
  opted_out: ["ลูกค้าขอไม่รับข้อความแล้ว", "The customer opted out of messages."],
  opt_in_required: ["ต้องมีความยินยอมจากลูกค้าก่อนส่ง template นี้", "This template needs the customer's opt-in first."],
  template_unknown: ["ไม่พบ template นี้ในบัญชี", "This template is not set up for the account."],
  template_not_approved: ["template นี้ยังไม่ได้รับอนุมัติ", "This template is not approved yet."],
  template_variables: ["จำนวนค่าที่กรอกไม่ตรงกับ template", "The template needs a different number of values."],
  no_permission: ["คุณไม่มีสิทธิ์ส่งข้อความในหมายเลขนี้", "You cannot send on this number."],
  media_too_large: ["ไฟล์ใหญ่เกินที่ WhatsApp รับ", "The file is larger than WhatsApp accepts."],
  unsupported_content: ["WhatsApp ไม่รองรับข้อความแบบนี้", "WhatsApp does not support this kind of message."],
};

const detailWords: Record<string, [string, string]> = {
  "Take over this conversation before replying": ["รับช่วงห้องนี้ก่อนตอบ", "Take over this conversation before replying."],
  "Another message to this customer is still being sent": ["ข้อความก่อนหน้ายังส่งไม่เสร็จ รอสักครู่แล้วลองใหม่",
    "Another message to this customer is still being sent. Try again in a moment."],
  "This WhatsApp number is disconnected": ["หมายเลข WhatsApp นี้ถูกตัดการเชื่อมต่อ", "This WhatsApp number is disconnected."],
  "Servio sends files up to 25 MB": ["ส่งไฟล์ได้ไม่เกิน 25 MB", "Files can be up to 25 MB."],
  "The file is empty": ["ไฟล์ว่างเปล่า", "The file is empty."],
};

/** Plain words for an outcome that needs the operator's attention, or null when the send went out. */
export function sendProblem(outcome: WhatsAppSendOutcome, th: boolean): string | null {
  const t = (words: [string, string]) => th ? words[0] : words[1];
  if (outcome.kind === "refused") {
    const reasons = outcome.reasons.map(reason => reasonWords[reason] ? t(reasonWords[reason]) : reason);
    return `${th ? "ส่งไม่ได้" : "Not sent"}: ${reasons.join(" ")}`;
  }
  if (outcome.kind === "rejected" && outcome.httpStatus >= 500) {
    return t(["ยังยืนยันการส่งไม่ได้ โปรดตรวจสถานะในแชตก่อนส่งอีกครั้ง", "Delivery is unconfirmed. Check the chat before sending again."]);
  }
  if (outcome.kind === "rejected") {
    const known = outcome.detail ? detailWords[outcome.detail] : undefined;
    return known ? t(known) : outcome.detail ?? t(["ส่งไม่สำเร็จ ลองอีกครั้ง", "Could not send. Try again."]);
  }
  if (outcome.status === "failed") return t(["WhatsApp ปฏิเสธข้อความ ตรวจสอบก่อนส่งใหม่", "WhatsApp rejected this message."]);
  if (outcome.status === "unconfirmed" || outcome.status === "sending") {
    return t(["ยังยืนยันการส่งไม่ได้ โปรดตรวจสถานะในแชตก่อนส่งอีกครั้ง", "Delivery is unconfirmed. Check the chat before sending again."]);
  }
  return null;
}

export function windowOpen(closesAt: string | null, now = Date.now()) {
  return closesAt !== null && Date.parse(closesAt) > now;
}

export function WhatsAppWindow({ closesAt, th, locale }: { closesAt: string | null; th: boolean; locale: string }) {
  const open = windowOpen(closesAt);
  const time = closesAt ? new Date(closesAt).toLocaleString(locale, { dateStyle: "short", timeStyle: "short" }) : "";
  return <p className={`text-xs ${open ? "text-fg-2" : "text-amber-800 dark:text-amber-300"}`} role="status">
    {open ? (th ? `ตอบเป็นข้อความได้ถึง ${time}` : `Text replies allowed until ${time}`)
      : (th ? "เกิน 24 ชั่วโมงนับจากข้อความล่าสุดของลูกค้า ส่งได้เฉพาะ template ที่อนุมัติแล้ว"
        : "More than 24 hours since the customer last wrote. Send an approved template.")}
  </p>;
}

export function WhatsAppTemplateForm({ path, th, busy, onSend }: {
  path: string; th: boolean; busy: boolean; onSend: (template: TemplateUse) => void;
}) {
  const [templates, setTemplates] = useState<WhatsAppTemplate[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [choice, setChoice] = useState("");
  const [values, setValues] = useState<string[]>([]);
  useEffect(() => {
    const controller = new AbortController();
    workflowRequest(path, { signal: controller.signal }).then(parseWhatsAppTemplates)
      .then(list => { setTemplates(list); setChoice(list[0] ? `${list[0].name}:${list[0].language}` : ""); })
      .catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, [path]);
  const template = templates?.find(item => `${item.name}:${item.language}` === choice);
  const filled = template && values.length === template.variables && values.every(value => value.trim());

  function submit(event: FormEvent) {
    event.preventDefault();
    if (template && filled) onSend({ name: template.name, language: template.language, variables: values.map(value => value.trim()) });
  }

  if (failed) return <p role="alert" className="text-sm text-red-700">{th ? "โหลด template ไม่ได้" : "Could not load templates."}</p>;
  if (!templates) return <p role="status" className="text-sm text-fg-2">{th ? "กำลังโหลด template…" : "Loading templates…"}</p>;
  if (!templates.length) return <p className="text-sm text-fg-2">
    {th ? "บัญชีนี้ยังไม่มี template ที่อนุมัติแล้ว" : "This account has no approved templates yet."}</p>;
  return <form className="grid gap-2" onSubmit={submit} aria-label={th ? "ส่ง template" : "Send a template"}>
    <label className="grid gap-1 text-xs text-fg-2">{th ? "Template ที่อนุมัติแล้ว" : "Approved template"}
      <select value={choice} disabled={busy} className="rounded-lg border border-border bg-white px-2 py-1.5 text-sm text-slate-900"
        onChange={event => {
          setChoice(event.target.value);
          setValues([]);
        }}>
        {templates.map(item => <option key={`${item.name}:${item.language}`} value={`${item.name}:${item.language}`}>
          {item.name} ({item.language})</option>)}
      </select>
    </label>
    {template && Array.from({ length: template.variables }, (_, index) =>
      <label key={index} className="grid gap-1 text-xs text-fg-2">{th ? `ค่าที่ ${index + 1}` : `Value ${index + 1}`}
        <input value={values[index] ?? ""} disabled={busy} maxLength={1024}
          className="rounded-lg border border-border bg-white px-2 py-1.5 text-sm text-slate-900"
          onChange={event => setValues(current => Array.from({ length: template.variables }, (_, at) =>
            at === index ? event.target.value : current[at] ?? ""))} />
      </label>)}
    <Button type="submit" size="sm" className="justify-self-end" disabled={busy || !filled}>
      <FileText aria-hidden />{th ? "ส่ง template" : "Send template"}
    </Button>
  </form>;
}
