"use client";

import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";
import { Plus, Settings2, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { useAdminLocale } from "@/lib/admin-locale";
import { workflowRequest } from "@/lib/team-workflow";
import { isRow } from "@/lib/convohub-inbox";
import { RegistryLineSettings } from "./RegistryLineSettings";
import { SettingsSection } from "./SettingsSection";
import { useOwnedWorkspaces, WorkspaceMove } from "./WorkspaceMove";

const path = "/convohub/registry";
const input = "mt-1 block w-full rounded-lg border border-control bg-surface px-3 py-2 text-sm text-fg";
const kinds = { team_agent: "Team Agent", line: "LINE", facebook: "Facebook Messenger" };
type Kind = keyof typeof kinds;
const reasons = ["source_missing", "source_inactive", "source_expired", "team_inactive"] as const;
type Reason = typeof reasons[number];
const isReason = (value: unknown): value is Reason => reasons.some(reason => reason === value);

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
      webhookAt: typeof row.last_webhook_at === "string" ? row.last_webhook_at : null,
      reason: isReason(row.unavailable_reason) ? row.unavailable_reason : null,
      workspaceId: typeof row.workspace_id === "number" ? row.workspace_id : null,
      canDelete: typeof row.can_delete === "boolean" ? row.can_delete : row.can_manage,
      source: row.source === null ? null : parseSource(row.source) };
  });
}

type Source = ReturnType<typeof parseSource>;
export type RegistryChannel = ReturnType<typeof parseRegistryChannels>[number];
type Channel = RegistryChannel;
type Editor = { kind: "create" } | { kind: "edit"; channel: Channel };

// The registry row only says whether a channel is linked; health also asks whether LINE has ever reached us.
type Health = "unavailable" | "waiting" | "draft" | "ready";
const healthOrder: Health[] = ["unavailable", "waiting", "draft", "ready"];
function healthOf(channel: Channel): Health {
  if (channel.status === "unavailable") return "unavailable";
  if (channel.status === "draft") return "draft";
  return channel.type === "line" && !channel.webhookAt ? "waiting" : "ready";
}
const healthStyle: Record<Health, string> = {
  ready: "bg-success/10 text-success",
  waiting: "bg-warning/10 text-warning",
  draft: "bg-muted text-fg-2",
  unavailable: "bg-danger/10 text-danger",
};

const reasonTone: Record<Health, string> = { ready: "text-fg-2", waiting: "text-warning", draft: "text-fg-2", unavailable: "text-danger" };

export function ChannelRegistry({ onOpen }: { onOpen: (channel: Channel) => void }) {
  const { locale } = useAdminLocale();
  const th = locale === "th";
  const tr = (thai: string, english: string) => th ? thai : english;
  const [rows, setRows] = useState<Channel[] | null>(null);
  const [failure, setFailure] = useState(false);
  const [editor, setEditor] = useState<Editor | null>(null);
  const label = (health: Health) => ({
    ready: tr("พร้อมใช้งาน", "Ready"), waiting: tr("รอ Webhook", "Awaiting webhook"),
    draft: tr("ฉบับร่าง", "Draft"), unavailable: tr("ต้นทางไม่พร้อม", "Source unavailable"),
  })[health];
  const when = (iso: string) => new Date(iso).toLocaleString(th ? "th-TH" : "en-GB", { dateStyle: "medium", timeStyle: "short" });
  const reasonText = (channel: Channel) => {
    const health = healthOf(channel);
    if (health === "unavailable") return channel.reason === null ? tr("ต้นทางไม่พร้อมใช้งาน", "The source is unavailable.") : {
      source_missing: tr("Web Chat ต้นทางถูกลบแล้ว", "The linked Web Chat was removed."),
      source_inactive: tr("Web Chat ต้นทางถูกปิดใช้งาน", "The linked Web Chat is turned off."),
      source_expired: tr("คีย์ของ Web Chat ต้นทางหมดอายุ", "The linked Web Chat key has expired."),
      team_inactive: tr("Team Agent ต้นทางหยุดทำงาน", "The linked Team Agent is not active."),
    }[channel.reason];
    if (health === "waiting") return tr("เปิดรับข้อความแล้ว แต่ยังไม่ได้รับ Webhook จาก LINE", "Receiving is on, but LINE has not sent a webhook yet.");
    if (health === "draft") return channel.type === "line" ? tr("ยังไม่ได้เชื่อมบัญชี LINE OA", "No LINE OA connected yet.")
      : tr("การเชื่อม Facebook Messenger ยังไม่เปิดให้ใช้", "Facebook Messenger connection is not available yet.");
    return channel.webhookAt ? tr(`ได้รับข้อมูลจาก LINE ล่าสุด ${when(channel.webhookAt)}`, `Last heard from LINE ${when(channel.webhookAt)}`) : null;
  };
  const load = useCallback(async (signal?: AbortSignal) => {
    try {
      const data = parseRegistryChannels(await workflowRequest(path, { signal }));
      if (!signal?.aborted) {
        setRows(data);
        setFailure(false);
      }
      return data;
    } catch {
      if (!signal?.aborted) setFailure(true);
      return null;
    }
  }, []);
  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);
  return <section className="space-y-4" aria-labelledby="hub-registry-heading">
    <div className="flex flex-wrap items-center justify-between gap-3">
      <div className="min-w-0">
        <h2 id="hub-registry-heading" className="font-semibold">{tr("ช่องทาง ConvoHub", "ConvoHub channels")}</h2>
        <p className="mt-0.5 text-sm text-fg-2">{tr("ช่องทางที่ ConvoHub รับและตอบข้อความ", "Channels ConvoHub receives and replies on.")}
          <span className="[[data-operator-only=1]_&]:hidden [[data-workspace-only=1]_&]:hidden"> {tr("ตั้งค่า Web Chat ของแต่ละทีมได้ที่", "Team Web Chat settings live in")}{" "}
            <Link className="text-brand underline-offset-2 hover:underline" href="/admin/tools/channels">{tr("ช่องทางสนทนา", "Conversation channels")}</Link></span></p>
      </div>
      <Button className="[[data-workspace-only=1]_&]:hidden" disabled={editor !== null || rows === null} onClick={() => setEditor({ kind: "create" })}><Plus />{tr("สร้างช่องทาง", "Create channel")}</Button>
    </div>
    {editor && <ChannelEditor key={editor.kind === "create" ? "new" : editor.channel.id} editor={editor}
      onClose={() => setEditor(null)} onSaved={created => {
        if (typeof created !== "number") { setEditor(created ? { kind: "edit", channel: created } : null); void load(); return; }
        setEditor(null);
        void load().then(data => { const found = data?.find(row => row.id === created); if (found) setEditor({ kind: "edit", channel: found }); });
      }}
      onSettingsSaved={() => void load()}
      onDeleted={id => { setRows(current => current?.filter(channel => channel.id !== id) ?? null); setEditor(null); }} />}
    {failure ? <div role="alert" className="space-y-2 text-sm text-danger"><p>{tr("โหลดช่องทางไม่สำเร็จ", "Could not load channels.")}</p>
      <Button variant="outline" onClick={() => void load()}>{tr("ลองอีกครั้ง", "Retry")}</Button></div>
      : rows === null ? <p role="status" className="text-sm text-fg-2">{tr("กำลังโหลด…", "Loading…")}</p>
      : rows.length === 0 ? <p className="rounded-xl border border-hairline bg-surface p-5 text-sm text-fg-2">{tr("ยังไม่มีช่องทางใน ConvoHub", "No ConvoHub channels yet.")}</p>
      : <ul className="m-0 list-none divide-y divide-hairline rounded-xl border border-hairline bg-surface p-0!">{sorted(rows).map(channel => {
        const health = healthOf(channel);
        const reason = reasonText(channel);
        const fix = channel.manage && channel.type === "line" && (health === "draft" || health === "waiting");
        return <li key={channel.id} className="flex flex-wrap items-center gap-x-3 gap-y-2 p-4">
          <div className="min-w-36 flex-1">
            <p className="break-words text-sm font-semibold">{channel.name}</p>
            <p className="text-xs text-fg-2">{kinds[channel.type]}{channel.source ? ` · ${channel.source.teamName} · Web Chat / Bubble` : channel.externalId ? ` · ${channel.externalId}` : ""}</p>
            {reason && <p className={`mt-1 text-xs ${reasonTone[health]}`}>{reason}</p>}
          </div>
          <span className={`inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-xs font-medium ${healthStyle[health]}`}>
            <span aria-hidden className="size-1.5 rounded-full bg-current" />{label(health)}</span>
          {channel.status === "linked" && (channel.source || channel.type === "line") && <Button variant="outline" size="sm" onClick={() => onOpen(channel)}
            aria-label={`${tr("เปิดบทสนทนา", "Open inbox")} ${channel.name}`}>{tr("เปิดบทสนทนา", "Open inbox")}</Button>}
          {fix ? <Button size="sm" disabled={editor !== null} onClick={() => setEditor({ kind: "edit", channel })}>
            {health === "draft" ? tr("ตั้งค่าต่อ", "Continue setup") : tr("ตรวจ Webhook", "Check webhook")}</Button>
            : channel.manage && <Button disabled={editor !== null} variant="ghost" size="icon" onClick={() => setEditor({ kind: "edit", channel })}
              aria-label={`${tr("จัดการ", "Manage")} ${channel.name}`}><Settings2 /></Button>}
        </li>;
      })}</ul>}
  </section>;
}

const sorted = (rows: Channel[]) => [...rows].sort((a, b) => healthOrder.indexOf(healthOf(a)) - healthOrder.indexOf(healthOf(b)));

function ChannelEditor({ editor, onClose, onSaved, onSettingsSaved, onDeleted }: {
  editor: Editor; onClose: () => void; onSaved: (created?: Channel | number) => void; onSettingsSaved: () => void; onDeleted: (id: number) => void;
}) {
  const { locale } = useAdminLocale();
  const th = locale === "th";
  const tr = (thai: string, english: string) => th ? thai : english;
  const channel = editor.kind === "edit" ? editor.channel : null;
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => { heading.current?.focus(); }, []);
  const [type, setType] = useState<Kind>(channel?.type ?? "team_agent");
  const [name, setName] = useState(channel?.name ?? "");
  const [sourceId, setSourceId] = useState("");
  const [sources, setSources] = useState<Source[] | null>(null);
  const [members, setMembers] = useState<string[]>([]);
  const [member, setMember] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [loaded, retryWorkspaces] = useOwnedWorkspaces(editor.kind === "create");
  const owned = Array.isArray(loaded) ? loaded : null;
  // Until the owned list arrives, a LINE save can't tell a Workspace channel from a legacy one.
  const workspacesPending = !channel && type === "line" && !Array.isArray(loaded);
  const [workspaceId, setWorkspaceId] = useState<number>();
  const targetWorkspace = type === "line" ? owned?.find(item => item.id === workspaceId) ?? owned?.[0] : undefined;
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
      if (workspacesPending) return;
      if (!channel && targetWorkspace) {
        const saved = await workflowRequest(`/workspaces/${targetWorkspace.id}/channels`, { method: "POST", body: JSON.stringify({ name }) });
        onSaved(isRow(saved) && typeof saved.id === "number" ? saved.id : undefined);
        return;
      }
      const data = channel ? { name } : type === "team_agent" ? { type, name, source_id: Number(sourceId) }
        : { type, name };
      const saved: unknown = await workflowRequest(channel ? `${path}/${channel.id}` : path, { method: channel ? "PATCH" : "POST", body: JSON.stringify(data) });
      // A new LINE channel is only a name until its account is connected, so setup continues in place.
      // The save already succeeded, so an unreadable reply just closes the form instead of inviting a duplicate.
      let created: Channel | undefined;
      try { if (!channel && type === "line") created = parseRegistryChannels([saved])[0]; } catch { created = undefined; }
      onSaved(created);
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
          setType(event.target.value === "line" ? "line" : "team_agent");
        }}>
          <option value="team_agent">{tr("Web Chat / Bubble ของ Team Agent", "Team Agent Web Chat / Bubble")}</option>
          <option value="line">LINE OA</option>
          <option value="facebook" disabled>{tr("Facebook Messenger (เร็วๆ นี้)", "Facebook Messenger (coming soon)")}</option>
        </select></label>}
        <label className="text-sm">{tr("ชื่อช่องทาง", "Channel name")}<input className={input} required value={name} maxLength={255} onChange={e => setName(e.target.value)} /></label>
        {!channel && type === "line" && owned && owned.length > 1 && <label className="text-sm sm:col-span-2">Workspace
          <select className={input} value={targetWorkspace?.id} onChange={event => setWorkspaceId(Number(event.target.value))}>
            {owned.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
          </select>
        </label>}
        {!channel && type === "team_agent" && <label className="text-sm sm:col-span-2">{tr("Web Chat หรือ Bubble ที่จะเชื่อม", "Web Chat or Bubble to link")}
          <select className={input} required value={sourceId} onChange={event => setSourceId(event.target.value)}>
            <option value="">{sources === null ? tr("กำลังโหลด…", "Loading…") : sources.length ? tr("เลือกช่องทาง", "Select source") : tr("ไม่มีช่องทางที่มีสิทธิ์", "No accessible sources")}</option>
            {sources?.map(source => <option key={source.id} value={source.id}>{source.teamName} · {source.name}</option>)}
          </select>
        </label>}
      </fieldset>
      {workspacesPending && loaded === "failed" && <div role="alert" className="flex flex-wrap items-center gap-2 text-sm text-danger">
        <span>{tr("โหลดรายการ Workspace ไม่สำเร็จ จึงยังบอกไม่ได้ว่าจะสร้างช่องทางนี้ใน Workspace ไหน", "Could not load your workspaces, so it's unclear which workspace this channel belongs to.")}</span>
        <Button type="button" variant="outline" size="sm" onClick={retryWorkspaces}>{tr("ลองอีกครั้ง", "Try again")}</Button>
      </div>}
      {workspacesPending && loaded === null && <p role="status" className="text-xs text-fg-2">{tr("กำลังโหลด Workspace…", "Loading workspaces…")}</p>}
      {!channel && type === "line" && <p className="text-xs text-fg-2">{targetWorkspace && owned?.length === 1 ? tr(`สร้างใน Workspace ${targetWorkspace.name} `, `Created in the ${targetWorkspace.name} workspace. `) : ""}
        {tr("ขั้นต่อไปคือเชื่อมบัญชี LINE OA ด้วย Channel Secret และ Access Token", "Next you connect the LINE OA with its Channel Secret and Access Token.")}</p>}
      <div className="flex gap-2"><Button type="submit" data-viewer-action-bypass={channel?.workspaceId != null} disabled={busy || !name.trim() || workspacesPending}>{!channel && type === "line" ? tr("บันทึกและเชื่อมบัญชี", "Save and connect") : tr("บันทึก", "Save")}</Button>
        {!channel && <Button type="button" variant="outline" disabled={busy} onClick={onClose}>{tr("ปิด", "Close")}</Button>}</div>
    </form>
  );
  return <div className="space-y-4 rounded-xl border border-hairline bg-surface p-4">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h3 ref={heading} tabIndex={-1} className="min-w-0 break-words font-semibold outline-none">{channel ? channel.name : tr("สร้างช่องทาง", "Create channel")}</h3>
      {channel && <Button type="button" variant="outline" size="sm" disabled={busy} onClick={onClose}>{tr("ปิด", "Close")}</Button>}
    </div>
    {channel?.type === "line" && <RegistryLineSettings channelId={channel.id} workspaceId={channel.workspaceId} onSaved={onSettingsSaved} />}
    {channel ? <SettingsSection title={tr("ข้อมูลช่องทาง", "Channel details")}>{channelForm}</SettingsSection> : channelForm}
    {error && <p role="alert" className="text-sm text-danger">{error}</p>}
    {channel?.workspaceId != null && <Link className="text-sm text-brand underline" href={`/admin/people-access?workspace=${channel.workspaceId}`}>
      {tr("จัดการคนที่เข้าช่องทางนี้ได้ ในหน้าทีมงานและสิทธิ์", "Manage who can use this channel in Team & Access")}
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
    {channel?.type === "line" && channel.workspaceId === null && channel.canDelete && <WorkspaceMove channelId={channel.id} onMoved={() => onSaved(channel.id)} />}
    {channel?.canDelete && <div className="border-t border-hairline pt-3">
      <Button variant="outline" size="sm" className="text-danger" data-admin-write="true" data-viewer-action-bypass={channel.workspaceId !== null} disabled={busy} onClick={() => void removeChannel()}>
        <Trash2 aria-hidden />{tr("ลบช่องทาง", "Delete channel")}
      </Button>
    </div>}
  </div>;
}
