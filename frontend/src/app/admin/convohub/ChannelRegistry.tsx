"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { Plus, Settings2, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { useAdminLocale } from "@/lib/admin-locale";
import { workflowRequest } from "@/lib/team-workflow";
import { isRow } from "@/lib/convohub-inbox";
import { RegistryLineSettings } from "./RegistryLineSettings";
import { SettingsSection } from "./SettingsSection";

const path = "/convohub/registry";
const input = "mt-1 block w-full rounded-lg border border-control bg-surface px-3 py-2 text-sm text-fg";
const kinds = { team_agent: "Team Agent", line: "LINE", facebook: "Facebook Messenger" };
type Kind = keyof typeof kinds;

function parseSource(value: unknown) {
  if (!isRow(value) || typeof value.id !== "number" || typeof value.team_id !== "number"
      || typeof value.name !== "string" || typeof value.team_name !== "string") throw new Error("Invalid linked source");
  return { id: value.id, name: value.name, teamId: value.team_id, teamName: value.team_name };
}

export function parseRegistryChannels(value: unknown) {
  if (!Array.isArray(value)) throw new Error("Invalid channel list");
  return value.map((row: unknown) => {
    if (!isRow(row) || typeof row.id !== "number" || typeof row.name !== "string" || typeof row.can_manage !== "boolean"
      || (row.type !== "team_agent" && row.type !== "line" && row.type !== "facebook")
      || (row.status !== "draft" && row.status !== "linked" && row.status !== "unavailable")
      || !(row.external_id === null || typeof row.external_id === "string")) throw new Error("Invalid channel");
    const type: Kind = row.type;
    return { id: row.id, name: row.name, type, status: row.status, manage: row.can_manage, externalId: row.external_id,
      workspaceId: typeof row.workspace_id === "number" ? row.workspace_id : null,
      canDelete: typeof row.can_delete === "boolean" ? row.can_delete : row.can_manage,
      source: row.source === null ? null : parseSource(row.source) };
  });
}

type Source = ReturnType<typeof parseSource>;
type Channel = ReturnType<typeof parseRegistryChannels>[number];
type Editor = { kind: "create" } | { kind: "edit"; channel: Channel };

export function ChannelRegistry({ onOpen, onOpenLine }: {
  onOpen: (source: Source) => void; onOpenLine: (channel: Pick<Channel, "id" | "name">) => void;
}) {
  const { locale } = useAdminLocale();
  const th = locale === "th";
  const tr = (thai: string, english: string) => th ? thai : english;
  const [rows, setRows] = useState<Channel[] | null>(null);
  const [failure, setFailure] = useState(false);
  const [editor, setEditor] = useState<Editor | null>(null);
  const load = useCallback(async (signal?: AbortSignal) => {
    try {
      const data = parseRegistryChannels(await workflowRequest(path, { signal }));
      if (!signal?.aborted) {
        setRows(data);
        setFailure(false);
      }
    } catch {
      if (!signal?.aborted) setFailure(true);
    }
  }, []);
  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);
  return <section className="space-y-4" aria-labelledby="hub-registry-heading">
    <div className="flex flex-wrap items-center justify-between gap-3">
      <h2 id="hub-registry-heading" className="font-semibold">{tr("ช่องทาง ConvoHub", "ConvoHub channels")}</h2>
      <Button className="[[data-workspace-only=1]_&]:hidden" disabled={editor !== null || rows === null} onClick={() => setEditor({ kind: "create" })}><Plus />{tr("สร้างช่องทาง", "Create channel")}</Button>
    </div>
    {editor && <ChannelEditor key={editor.kind === "create" ? "new" : editor.channel.id} editor={editor}
      onClose={() => setEditor(null)} onSaved={() => { setEditor(null); void load(); }} onSettingsSaved={() => void load()}
      onDeleted={id => { setRows(current => current?.filter(channel => channel.id !== id) ?? null); setEditor(null); }} />}
    {failure ? <div role="alert" className="space-y-2 text-sm text-danger"><p>{tr("โหลดช่องทางไม่สำเร็จ", "Could not load channels.")}</p>
      <Button variant="outline" onClick={() => void load()}>{tr("ลองอีกครั้ง", "Retry")}</Button></div>
      : rows === null ? <p role="status" className="text-sm text-fg-2">{tr("กำลังโหลด…", "Loading…")}</p>
      : rows.length === 0 ? <p className="rounded-xl border border-hairline bg-surface p-5 text-sm text-fg-2">{tr("ยังไม่มีช่องทางใน ConvoHub", "No ConvoHub channels yet.")}</p>
      : <ul className="divide-y divide-hairline rounded-xl border border-hairline bg-surface">{rows.map(channel => <li key={channel.id} className="flex flex-wrap items-center gap-2 p-4">
        <div className="min-w-36 flex-1">
          <p className="break-words text-sm font-semibold">{channel.name}</p>
          <p className="text-xs text-fg-2">{kinds[channel.type]}{channel.source ? ` · ${channel.source.teamName} · Web Chat / Bubble` : channel.externalId ? ` · ${channel.externalId}` : ""}</p>
        </div>
        <span className="rounded-full bg-app px-2 py-1 text-xs text-fg-2">{channel.status === "linked" ? tr("เชื่อมแล้ว", "Linked")
          : channel.status === "draft" ? tr("ฉบับร่าง", "Draft") : tr("ต้นทางไม่พร้อม", "Source unavailable")}</span>
        {channel.status === "linked" && channel.source && <Button variant="outline" size="sm" onClick={() => { if (channel.source) onOpen(channel.source); }}>{tr("เปิดบทสนทนา", "Open inbox")}</Button>}
        {channel.status === "linked" && channel.type === "line" && <Button variant="outline" size="sm" onClick={() => onOpenLine(channel)}>{tr("เปิดบทสนทนา", "Open inbox")}</Button>}
        {channel.manage && <Button disabled={editor !== null} variant="ghost" size="icon" onClick={() => setEditor({ kind: "edit", channel })}
          aria-label={`${tr("จัดการ", "Manage")} ${channel.name}`}><Settings2 /></Button>}
      </li>)}</ul>}
  </section>;
}

function ChannelEditor({ editor, onClose, onSaved, onSettingsSaved, onDeleted }: {
  editor: Editor; onClose: () => void; onSaved: () => void; onSettingsSaved: () => void; onDeleted: (id: number) => void;
}) {
  const { locale } = useAdminLocale();
  const th = locale === "th";
  const tr = (thai: string, english: string) => th ? thai : english;
  const channel = editor.kind === "edit" ? editor.channel : null;
  const [type, setType] = useState<Kind>(channel?.type ?? "team_agent");
  const [name, setName] = useState(channel?.name ?? "");
  const [externalId, setExternalId] = useState("");
  const [sourceId, setSourceId] = useState("");
  const [sources, setSources] = useState<Source[] | null>(null);
  const [members, setMembers] = useState<string[]>([]);
  const [member, setMember] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const memberPath = channel && channel.workspaceId === null ? `${path}/${channel.id}/members` : null;
  const loadMembers = useCallback(async (signal?: AbortSignal) => {
    if (!memberPath) return;
    const value = await workflowRequest(memberPath, { signal });
    if (!Array.isArray(value) || !value.every((name: unknown): name is string => typeof name === "string")) throw new Error("Invalid member list");
    if (!signal?.aborted) setMembers(value);
  }, [memberPath]);
  useEffect(() => {
    const controller = new AbortController();
    if (editor.kind === "create") {
      workflowRequest(path + "/team-sources", { signal: controller.signal }).then(value => {
        if (!Array.isArray(value)) throw new Error("Invalid source list");
        if (!controller.signal.aborted) setSources(value.map(parseSource));
      }).catch(() => { if (!controller.signal.aborted) setSources([]); });
    } else void loadMembers(controller.signal).catch(() => {
      if (!controller.signal.aborted) setError(th ? "โหลดรายชื่อผู้เข้าถึงไม่ได้" : "Could not load channel members.");
    });
    return () => controller.abort();
  }, [editor.kind, loadMembers, th]);
  const save = async () => {
    setBusy(true);
    setError("");
    try {
      const data = channel ? { name } : type === "team_agent" ? { type, name, source_id: Number(sourceId) }
        : { type, name, ...(externalId.trim() && { external_id: externalId.trim() }) };
      await workflowRequest(channel ? `${path}/${channel.id}` : path, { method: channel ? "PATCH" : "POST", body: JSON.stringify(data) });
      onSaved();
    } catch (error: unknown) {
      setError(error instanceof Error && error.message === "Channel already exists"
        ? tr("ช่องทางนี้มีอยู่แล้ว", "This channel already exists.")
        : tr("บันทึกไม่สำเร็จ กรุณาตรวจค่าและสิทธิ์", "Could not save. Check the details and access."));
    } finally { setBusy(false); }
  };
  async function changeMember(adding: boolean, target: string) {
    if (!memberPath || !target.trim()) return;
    setBusy(true);
    setError("");
    try {
      await workflowRequest(adding ? memberPath : `${memberPath}?member=${encodeURIComponent(target)}`, {
        method: adding ? "PUT" : "DELETE", body: adding ? JSON.stringify({ username: target }) : undefined,
      });
      await loadMembers();
      if (adding) setMember("");
    } catch { setError(tr("เปลี่ยนสิทธิ์ไม่ได้ โปรดตรวจชื่อผู้ใช้และสิทธิ์ที่ช่องทางต้นทาง", "Could not change access. Check the username and source permissions.")); }
    finally { setBusy(false); }
  }
  async function removeChannel() {
    if (!channel || busy) return;
    const impact = channel.type === "line"
      ? tr("ConvoHub จะหยุดรับและตอบข้อความในช่องทางนี้ ประวัติและไฟล์แนบจะยังถูกเก็บไว้", "ConvoHub will stop receiving and replying on this channel. History and attachments will be retained.")
      : tr("ระบบจะนำช่องทางนี้ออกจาก ConvoHub เท่านั้น", "This removes the channel link from ConvoHub.");
    if (!window.confirm(tr(`ลบช่องทาง “${channel.name}” หรือไม่?\n\n${impact}`, `Delete “${channel.name}”?\n\n${impact}`))) return;
    setBusy(true);
    setError("");
    try {
      await workflowRequest(`${path}/${channel.id}`, { method: "DELETE" });
      onDeleted(channel.id);
    } catch {
      setError(tr("ลบช่องทางไม่สำเร็จ โปรดตรวจสิทธิ์แล้วลองอีกครั้ง", "Could not delete the channel. Check your access and try again."));
    } finally { setBusy(false); }
  }
  const channelForm = (
    <form className="space-y-3" onSubmit={event => { event.preventDefault(); if (!busy) void save(); }}>
      <fieldset disabled={busy} className="grid gap-3 sm:grid-cols-2">
        {!channel && <label className="text-sm">{tr("ประเภทช่องทาง", "Channel type")}<select className={input} value={type} onChange={event => {
          switch (event.target.value) { case "line": setType("line"); break; case "facebook": setType("facebook"); break; default: setType("team_agent"); }
        }}>{Object.entries(kinds).map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></label>}
        <label className="text-sm">{tr("ชื่อช่องทาง", "Channel name")}<input className={input} required value={name} maxLength={255} onChange={e => setName(e.target.value)} /></label>
        {!channel && type === "team_agent" && <label className="text-sm sm:col-span-2">{tr("Web Chat หรือ Bubble ที่จะเชื่อม", "Web Chat or Bubble to link")}
          <select className={input} required value={sourceId} onChange={event => setSourceId(event.target.value)}>
            <option value="">{sources === null ? tr("กำลังโหลด…", "Loading…") : sources.length ? tr("เลือกช่องทาง", "Select source") : tr("ไม่มีช่องทางที่มีสิทธิ์", "No accessible sources")}</option>
            {sources?.map(source => <option key={source.id} value={source.id}>{source.teamName} · {source.name}</option>)}
          </select>
        </label>}
        {!channel && type === "facebook" && <label className="text-sm">Page ID
          <input className={input} required pattern={"[A-Za-z0-9_\\-]{1,128}"} value={externalId} onChange={event => setExternalId(event.target.value)} />
        </label>}
      </fieldset>
      {!channel && type !== "team_agent" && <p className="text-xs text-fg-2">{tr("บันทึกบัญชีเป็นฉบับร่าง การรับข้อความจะเปิดได้เมื่อเชื่อมบัญชี", "Save an account draft. Incoming messages require a connected account.")}</p>}
      <div className="flex gap-2"><Button type="submit" data-viewer-action-bypass={channel?.workspaceId != null} disabled={busy || !name.trim()}>{!channel && type !== "team_agent" ? tr("บันทึกฉบับร่าง", "Save draft") : tr("บันทึก", "Save")}</Button>
        {!channel && <Button type="button" variant="outline" disabled={busy} onClick={onClose}>{tr("ปิด", "Close")}</Button>}</div>
    </form>
  );
  return <div className="space-y-4 rounded-xl border border-hairline bg-surface p-4">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h3 className="min-w-0 break-words font-semibold">{channel ? channel.name : tr("สร้างช่องทาง", "Create channel")}</h3>
      {channel && <Button type="button" variant="outline" size="sm" disabled={busy} onClick={onClose}>{tr("ปิด", "Close")}</Button>}
    </div>
    {channel?.type === "line" && <RegistryLineSettings channelId={channel.id} workspaceId={channel.workspaceId} onSaved={onSettingsSaved} />}
    {channel ? <SettingsSection title={tr("ข้อมูลช่องทาง", "Channel details")}>{channelForm}</SettingsSection> : channelForm}
    {error && <p role="alert" className="text-sm text-danger">{error}</p>}
    {channel?.workspaceId != null && <Link className="text-sm text-brand underline" href={`/admin/people-access?workspace=${channel.workspaceId}`}>
      {tr("จัดการสิทธิ์ในผู้ใช้และสิทธิ์", "Manage in People & Access")}
    </Link>}
    {channel?.workspaceId === null && <SettingsSection title={tr("ผู้เข้าถึงช่องทาง", "Channel access")}>
      <form className="flex flex-wrap items-end gap-2" onSubmit={event => { event.preventDefault(); void changeMember(true, member); }}>
        <label className="text-sm">{tr("ชื่อผู้ใช้ Servio", "Servio username")}<input className={input} value={member} maxLength={255} onChange={event => setMember(event.target.value)} required /></label>
        <Button type="submit" variant="outline" disabled={busy || !member.trim()}>{tr("เพิ่มสิทธิ์", "Grant access")}</Button>
      </form>
      <ul className="divide-y divide-hairline text-sm">{members.map(username => <li key={username} className="flex items-center justify-between py-1">
        <span>{username}</span><Button variant="ghost" size="sm" disabled={busy} onClick={() => void changeMember(false, username)}>{tr("ถอนสิทธิ์", "Revoke")}</Button>
      </li>)}</ul>
    </SettingsSection>}
    {channel?.canDelete && <div className="border-t border-hairline pt-3">
      <Button variant="outline" size="sm" className="text-danger" data-admin-write="true" data-viewer-action-bypass={channel.workspaceId !== null} disabled={busy} onClick={() => void removeChannel()}>
        <Trash2 aria-hidden />{tr("ลบช่องทาง", "Delete channel")}
      </Button>
    </div>}
  </div>;
}
