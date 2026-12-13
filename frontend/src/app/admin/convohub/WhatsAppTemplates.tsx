"use client";

import { useCallback, useEffect, useState } from "react";
import { Pencil, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { useAdminLocale } from "@/lib/admin-locale";
import { parseWhatsAppTemplateRecord, parseWhatsAppTemplateRecords, templateCategories, type TemplateCategory, type WhatsAppTemplateRecord } from "@/lib/convohub-whatsapp";
import { workflowRequest } from "@/lib/team-workflow";

const input = "mt-1 block w-full rounded-lg border border-control bg-surface px-3 py-2 text-sm text-fg";
const blank = { name: "", language: "th", category: "utility" as TemplateCategory, variables: 0, approved: false };

/** The account's template register. Servio sends only templates the owner marked approved; it does not ask Meta. */
export function WhatsAppTemplates({ path }: { path: string }) {
  const { locale } = useAdminLocale();
  const thai = locale === "th";
  const tr = (th: string, en: string) => thai ? th : en;
  const [rows, setRows] = useState<WhatsAppTemplateRecord[] | null>(null);
  const [draft, setDraft] = useState(blank);
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState<{ text: string; error: boolean } | null>(null);
  const categoryName: Record<TemplateCategory, string> = {
    utility: tr("แจ้งข้อมูล (Utility)", "Utility"), marketing: tr("การตลาด (Marketing)", "Marketing"),
    authentication: tr("ยืนยันตัวตน (Authentication)", "Authentication"),
  };

  const load = useCallback(async (signal?: AbortSignal) => {
    try {
      const next = parseWhatsAppTemplateRecords(await workflowRequest(path, { signal }));
      if (!signal?.aborted) setRows(next);
    } catch {
      if (!signal?.aborted) setStatus({ text: thai ? "โหลดเทมเพลตไม่ได้" : "Could not load templates.", error: true });
    }
  }, [path, thai]);
  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);

  async function save() {
    if (busy) return;
    setBusy(true);
    setStatus(null);
    try {
      const saved = parseWhatsAppTemplateRecord(await workflowRequest(path, {
        method: "PUT", body: JSON.stringify({ ...draft, name: draft.name.trim(), language: draft.language.trim() }),
      }));
      setRows(current => [...(current ?? []).filter(row => row.id !== saved.id), saved]
        .sort((a, b) => a.name.localeCompare(b.name) || a.language.localeCompare(b.language)));
      setDraft(blank);
      setStatus({ text: tr(`บันทึกเทมเพลต ${saved.name} แล้ว`, `Template ${saved.name} saved.`), error: false });
    } catch {
      setStatus({ text: tr("บันทึกเทมเพลตไม่ได้ ตรวจชื่อและรหัสภาษา", "Could not save the template. Check the name and language code."), error: true });
    } finally { setBusy(false); }
  }

  async function remove(row: WhatsAppTemplateRecord) {
    if (busy || !window.confirm(tr(`ลบเทมเพลต “${row.name}” (${row.language}) หรือไม่?\n\nเจ้าหน้าที่จะเลือกเทมเพลตนี้ไม่ได้อีก เทมเพลตใน Meta ไม่ถูกลบ`,
      `Delete the template “${row.name}” (${row.language})?\n\nStaff can no longer pick it. The template in Meta is not deleted.`))) return;
    setBusy(true);
    setStatus(null);
    try {
      await workflowRequest(`${path}/${row.id}`, { method: "DELETE" });
      setRows(current => current?.filter(item => item.id !== row.id) ?? null);
    } catch {
      setStatus({ text: tr("ลบเทมเพลตไม่ได้", "Could not delete the template."), error: true });
      void load();
    } finally { setBusy(false); }
  }

  return <div className="space-y-3">
    <p className="text-sm text-fg-2">{tr(
      "สร้างและส่งเทมเพลตให้ Meta อนุมัติใน WhatsApp Manager ก่อน แล้วบันทึกชื่อและภาษาให้ตรงกันที่นี่ Servio ไม่ได้ตรวจสถานะอนุมัติกับ Meta ให้ทำเครื่องหมาย “อนุมัติแล้ว” เองเมื่อ Meta อนุมัติ เจ้าหน้าที่จะเลือกได้เฉพาะเทมเพลตที่อนุมัติแล้ว เมื่อลูกค้าไม่ได้ทักมาเกิน 24 ชั่วโมง",
      "Create the template in WhatsApp Manager and get it approved by Meta first, then record the same name and language here. Servio does not check approval with Meta, so mark it approved yourself once Meta approves it. Staff can only pick approved templates when the customer has not written for more than 24 hours.")}</p>
    {rows === null ? !status?.error && <p role="status" className="text-sm text-fg-2">{tr("กำลังโหลด…", "Loading…")}</p>
      : rows.length === 0 ? <p className="text-sm text-fg-2">{tr("ยังไม่มีเทมเพลต", "No templates yet.")}</p>
      : <ul className="m-0 list-none! divide-y divide-hairline rounded-lg border border-hairline p-0!">{rows.map(row =>
        <li key={row.id} className="flex flex-wrap items-center gap-x-3 gap-y-1 px-3 py-2">
          <div className="min-w-36 flex-1">
            <p className="break-words text-sm font-medium">{row.name} <span className="font-normal text-fg-2">· {row.language}</span></p>
            <p className="text-xs text-fg-2">{categoryName[row.category]} · {tr(`ตัวแปร ${row.variables} ช่อง`, `${row.variables} variable${row.variables === 1 ? "" : "s"}`)}</p>
          </div>
          <span className={`rounded-full px-2.5 py-1 text-xs font-medium ${row.approved ? "bg-success/10 text-success" : "bg-muted text-fg-2"}`}>
            {row.approved ? tr("อนุมัติแล้ว", "Approved") : tr("ยังไม่อนุมัติ", "Not approved")}</span>
          <Button type="button" variant="ghost" size="icon" disabled={busy} data-viewer-action-bypass
            aria-label={`${tr("แก้ไข", "Edit")} ${row.name} ${row.language}`}
            onClick={() => setDraft({ name: row.name, language: row.language, category: row.category, variables: row.variables, approved: row.approved })}><Pencil /></Button>
          <Button type="button" variant="ghost" size="icon" className="text-danger" disabled={busy} data-viewer-action-bypass
            aria-label={`${tr("ลบ", "Delete")} ${row.name} ${row.language}`} onClick={() => void remove(row)}><Trash2 /></Button>
        </li>)}</ul>}
    <form className="space-y-3 rounded-lg border border-hairline p-3" onSubmit={event => { event.preventDefault(); void save(); }}>
      <p className="text-sm font-medium">{tr("เพิ่มหรือแก้ไขเทมเพลต", "Add or update a template")}</p>
      <fieldset disabled={busy} className="grid gap-3 sm:grid-cols-2">
        <label className="text-sm">{tr("ชื่อเทมเพลตใน Meta", "Template name in Meta")}<input className={input} required maxLength={128}
          pattern="[A-Za-z0-9_]+" placeholder="order_update" value={draft.name} onChange={event => setDraft({ ...draft, name: event.target.value })} /></label>
        <label className="text-sm">{tr("รหัสภาษา", "Language code")}<input className={input} required maxLength={8}
          pattern="[A-Za-z]{2,3}(_[A-Za-z]{2,4})?" placeholder="th, en_US" value={draft.language} onChange={event => setDraft({ ...draft, language: event.target.value })} /></label>
        <label className="text-sm">{tr("หมวดหมู่", "Category")}<select className={input} value={draft.category}
          onChange={event => setDraft({ ...draft, category: templateCategories.find(name => name === event.target.value) ?? "utility" })}>
          {templateCategories.map(name => <option key={name} value={name}>{categoryName[name]}</option>)}
        </select></label>
        <label className="text-sm">{tr("จำนวนตัวแปรในเนื้อความ ({{1}}, {{2}} …)", "Body variables ({{1}}, {{2}} …)")}<input className={input} type="number"
          min={0} max={20} required value={draft.variables} onChange={event => setDraft({ ...draft, variables: Math.max(0, Math.min(20, Math.trunc(Number(event.target.value) || 0))) })} /></label>
        <label className="flex items-center gap-2 text-sm sm:col-span-2"><input type="checkbox" checked={draft.approved}
          onChange={event => setDraft({ ...draft, approved: event.target.checked })} />{tr("Meta อนุมัติเทมเพลตนี้แล้ว", "Meta has approved this template")}</label>
      </fieldset>
      <p className="text-xs text-fg-2">{tr("ชื่อและภาษาเดิมจะบันทึกทับเทมเพลตที่มีอยู่", "Saving an existing name and language updates that template.")}</p>
      <div className="flex gap-2">
        <Button type="submit" variant="outline" data-viewer-action-bypass disabled={busy || !draft.name.trim() || !draft.language.trim()}>{tr("บันทึกเทมเพลต", "Save template")}</Button>
        {(draft.name || draft.approved) && <Button type="button" variant="ghost" disabled={busy} onClick={() => setDraft(blank)}>{tr("ล้าง", "Clear")}</Button>}
      </div>
    </form>
    {status && <p role={status.error ? "alert" : "status"} className={status.error ? "text-sm text-danger" : "text-sm text-fg-2"}>{status.text}</p>}
  </div>;
}
