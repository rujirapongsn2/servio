"use client";

import { useEffect, useState } from "react";
import { Download, File, ImageIcon } from "lucide-react";
import { getApiBaseUrl } from "@/lib/api";
import { useAdminLocale } from "@/lib/admin-locale";
import { parseAttachment, parseAttachmentList } from "@/lib/convohub-inbox";
import { workflowRequest } from "@/lib/team-workflow";
import { Button } from "@/components/ui/Button";
import ConversationImage from "./ConversationImage";

type Attachment = ReturnType<typeof parseAttachment>;
type AttachmentPage = ReturnType<typeof parseAttachmentList>;
export type AttachmentTarget = { threadId: number; messageId: number };

export function LineAttachmentCard({ file, path, compact = false, onRetry }: {
  file: Attachment; path: string; compact?: boolean; onRetry?: () => Promise<unknown>;
}) {
  const { locale } = useAdminLocale();
  const thai = locale === "th";
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const [retryFailed, setRetryFailed] = useState(false);
  const { kind, status, name, size } = file;

  async function download() {
    setBusy(true);
    setFailed(false);
    try {
      const response = await fetch(`${getApiBaseUrl()}/api/admin${path}`, {
        headers: { Authorization: `Bearer ${localStorage.getItem("adminToken") ?? ""}` }, cache: "no-store",
      });
      if (!response.ok) throw new Error("Attachment unavailable");
      const url = URL.createObjectURL(await response.blob());
      const link = document.createElement("a");
      link.download = name;
      link.href = url;
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 10_000);
    } catch {
      setFailed(true);
    } finally {
      setBusy(false);
    }
  }

  return <div className="max-w-full min-w-0 space-y-2 rounded-xl border border-slate-200 bg-white p-3 text-slate-900">
    {kind === "image" && status === "ready" && !compact && <ConversationImage path={path + "?preview=true"} thai={thai} />}
    <div className="flex flex-wrap items-center gap-2">
      {kind === "image" ? <ImageIcon size={16} aria-hidden /> : <File size={16} aria-hidden />}
      <span className="min-w-0 flex-1 break-all text-sm font-medium">{name}</span>
      {size !== null && <span className="text-xs text-slate-600">{Math.max(1, Math.ceil(size / 1024)).toLocaleString(locale)} KB</span>}
      {status === "ready" && <button type="button" disabled={busy} onClick={() => void download()}
        className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-slate-300 px-2 py-1.5 text-xs hover:bg-slate-100 disabled:opacity-60">
        <Download size={14} aria-hidden />{thai ? "ดาวน์โหลด" : "Download"}
      </button>}
    </div>
    {status !== "ready" && <p className="text-xs text-slate-600">{status === "pending"
      ? (thai ? "กำลังจัดเก็บไฟล์" : "Saving attachment")
      : status === "unsupported" ? (thai ? "ไฟล์ภายนอกหรือเกินขนาดที่รองรับ" : "External or oversized attachment")
        : (thai ? "จัดเก็บไฟล์ไม่สำเร็จ" : "Could not save attachment")}
      {status === "failed" && onRetry && <button type="button" disabled={busy} className="ms-2 underline disabled:opacity-60" onClick={() => {
        setBusy(true);
        setRetryFailed(false);
        void onRetry().catch(() => setRetryFailed(true)).finally(() => setBusy(false));
      }}>{thai ? "ลองจัดเก็บอีกครั้ง" : "Try again"}</button>}</p>}
    {failed && <p role="alert" className="text-xs text-red-700">{thai ? "ดาวน์โหลดไฟล์ไม่ได้" : "Could not download the attachment."}</p>}
    {retryFailed && <p role="alert" className="text-xs text-red-700">{thai ? "เริ่มจัดเก็บใหม่ไม่ได้" : "Could not retry saving the file."}</p>}
  </div>;
}

export function LineAttachmentLibrary({ path, onSource }: {
  path: string; onSource: (target: AttachmentTarget) => void;
}) {
  const { locale } = useAdminLocale();
  const thai = locale === "th";
  const tr = (th: string, en: string) => thai ? th : en;
  const [q, setQuery] = useState("");
  const [kind, setKind] = useState("");
  const [room, setRoom] = useState("");
  const [date, setDate] = useState("");
  const [filter, setFilter] = useState("");
  const [refresh, setRefresh] = useState(0);
  const [page, setPage] = useState<AttachmentPage | null>(null);
  const [failed, setFailed] = useState(false);
  const [more, setMore] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    workflowRequest(path + "/attachments?" + filter, { signal: controller.signal }).then(value => {
      if (!controller.signal.aborted) setPage(parseAttachmentList(value));
    }).catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, [path, filter, refresh]);

  useEffect(() => {
    if (failed || more || !page || page.items.length > 50 || !page.items.some(item => item.status === "pending")) return;
    const timer = setTimeout(() => setRefresh(value => value + 1), 2500);
    return () => clearTimeout(timer);
  }, [failed, more, page]);

  async function loadMore() {
    if (!page?.before || more) return;
    setMore(true);
    try {
      const params = new URLSearchParams(filter);
      params.set("before", String(page.before));
      const next = parseAttachmentList(await workflowRequest(path + "/attachments?" + params));
      setPage({ before: next.before, items: [...page.items, ...next.items] });
    } catch { setFailed(true); }
    finally { setMore(false); }
  }

  const control = "mt-1 block w-full rounded-lg border border-control bg-surface px-2 py-2 text-sm";
  return <section className="space-y-3" aria-label={tr("ไฟล์แนบ LINE", "LINE attachments")}>
    <form className="grid items-end gap-2 rounded-xl border border-hairline bg-surface p-3 sm:grid-cols-2 lg:grid-cols-[2fr_1fr_1fr_1fr_auto]"
      onSubmit={event => {
        event.preventDefault();
        const params = new URLSearchParams();
        for (const [key, value] of [["q", q.trim()], ["kind", kind], ["room", room]]) if (value) params.set(key, value);
        if (date) {
          const start = new Date(date + "T00:00:00");
          const end = new Date(start);
          end.setDate(end.getDate() + 1);
          params.set("after", start.toISOString());
          params.set("until", end.toISOString());
        }
        const next = params.toString();
        setPage(null);
        setFailed(false);
        setFilter(next);
        setRefresh(value => value + 1);
      }}>
      <label className="text-xs">{tr("ชื่อไฟล์หรือห้อง", "Filename or room")}<input type="search" className={control}
        maxLength={160} value={q} onChange={event => setQuery(event.target.value)} /></label>
      <label className="text-xs">{tr("ประเภทไฟล์", "File type")}<select className={control} value={kind} onChange={event => setKind(event.target.value)}>
        <option value="">{tr("ทุกประเภท", "All types")}</option><option value="image">{tr("รูปภาพ", "Images")}</option>
        <option value="file">{tr("ไฟล์", "Files")}</option></select></label>
      <label className="text-xs">{tr("ประเภทห้อง", "Chat type")}<select className={control} value={room} onChange={event => setRoom(event.target.value)}>
        <option value="">{tr("ทุกห้อง", "All chats")}</option><option value="user">{tr("แชตส่วนตัว", "Direct chat")}</option>
        <option value="group">{tr("กลุ่ม LINE", "LINE group")}</option></select></label>
      <label className="text-xs">{tr("วันที่", "Date")}<input type="date" className={control} value={date} onChange={event => setDate(event.target.value)} /></label>
      <Button type="submit" disabled={more}>{tr("ค้นหา", "Search")}</Button>
    </form>
    {failed ? <p role="alert" className="text-sm text-danger">{tr("โหลดไฟล์แนบไม่ได้", "Could not load attachments.")}</p>
      : !page ? <p role="status" className="text-sm text-fg-2">{tr("กำลังโหลด…", "Loading…")}</p>
      : !page.items.length && <p className="text-sm text-fg-2">{tr("ไม่พบไฟล์แนบ", "No attachments found.")}</p>}
    <ul className="space-y-2">
      {page?.items.map(item => <li key={item.messageId} className="space-y-2 rounded-xl border border-hairline bg-surface p-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="break-all text-sm text-fg-2">{item.title ?? `#${item.threadId}`} · {item.room === "group" ? tr("กลุ่ม LINE", "LINE group") : tr("แชตส่วนตัว", "Direct chat")}
            {" · "}{new Date(item.at).toLocaleString(locale, { dateStyle: "short", timeStyle: "short" })}</span>
          <Button type="button" size="sm" variant="outline" onClick={() => onSource(item)}>{tr("ไปยังข้อความ", "Go to message")}</Button>
        </div>
        <LineAttachmentCard file={item} path={`${path}/conversations/${item.threadId}/messages/${item.messageId}/attachment`} compact />
      </li>)}
    </ul>
    {page?.before && <Button type="button" variant="outline" disabled={more} onClick={() => void loadMore()}>{tr("โหลดเพิ่ม", "Load more")}</Button>}
  </section>;
}
