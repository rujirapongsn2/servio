"use client";

import Link from "next/link";
import { FormEvent, useEffect, useState } from "react";
import { Plus, Shield, X } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { useAdminLocale } from "@/lib/admin-locale";
import { isRow } from "@/lib/convohub-inbox";
import { workflowRequest } from "@/lib/team-workflow";

import { WorkspaceTeams } from "./WorkspaceTeams";

const endpoint = "/workspaces";
const field = "mt-1 block w-full rounded-lg border border-control bg-surface px-3 py-2 text-sm text-fg";
const roles = ["manager", "operator", "viewer"] as const;
type Role = (typeof roles)[number];
type WorkspaceRole = Role | "owner";
type Person = { username: string; role: WorkspaceRole; channelId: number | null };
type Editor = "workspace" | "channel" | "grant" | "invite" | "migrate";
const isRole = (value: unknown): value is Role => roles.some(role => role === value);
const isWorkspaceRole = (value: unknown): value is WorkspaceRole => value === "owner" || isRole(value);
const canManage = (role: WorkspaceRole) => role === "owner" || role === "manager";

function parseWorkspaces(value: unknown) {
  if (!isRow(value) || !Array.isArray(value.items) || typeof value.can_provision !== "boolean") throw new Error();
  const items = value.items.map((row: unknown) => {
    if (!isRow(row) || typeof row.id !== "number" || typeof row.name !== "string" || typeof row.can_create_channel !== "boolean") throw new Error();
    return { id: row.id, name: row.name, canCreateChannel: row.can_create_channel };
  });
  return { items, canProvision: value.can_provision };
}

function parseAccess(value: unknown) {
  if (!isRow(value) || !Array.isArray(value.channels) || !Array.isArray(value.people)) throw new Error();
  const channels = value.channels.map((row: unknown) => {
    if (!isRow(row) || typeof row.id !== "number" || typeof row.name !== "string" || !isWorkspaceRole(row.role)) throw new Error();
    return { id: row.id, name: row.name, role: row.role, kind: row.kind === "web_chat" ? "web_chat" : "line" };
  });
  const people = value.people.map((row: unknown): Person => {
    if (!isRow(row) || typeof row.username !== "string" || !isWorkspaceRole(row.role) || !(row.channel_id === null || typeof row.channel_id === "number")) throw new Error();
    return { username: row.username, role: row.role, channelId: row.channel_id };
  });
  const rawInvitations = value.invitations ?? [];
  if (!Array.isArray(rawInvitations)) throw new Error();
  const invitations = rawInvitations.map((row: unknown) => {
    if (!isRow(row) || typeof row.id !== "number" || typeof row.channel_id !== "number"
      || typeof row.username !== "string" || !isRole(row.role)) throw new Error();
    return { id: row.id, channelId: row.channel_id, username: row.username, role: row.role };
  });
  return { channels, people, invitations };
}

function parseMigration(value: unknown) {
  if (!isRow(value) || typeof value.preview_revision !== "string" || typeof value.messages !== "number"
    || typeof value.runs !== "number" || !Array.isArray(value.blockers) || !Array.isArray(value.workflows)
    || !Array.isArray(value.members)) throw new Error("Invalid migration preview");
  const team = isRow(value.team) && typeof value.team.name === "string" ? value.team.name : null;
  if (value.team !== null && team === null) throw new Error("Invalid migration team");
  const workflowRows = value.workflows.map((row: unknown) => {
    if (!isRow(row) || typeof row.id !== "number" || typeof row.name !== "string" || typeof row.runs !== "number"
      || typeof row.pause_schedule !== "boolean") throw new Error("Invalid migration workflow");
    return { id: row.id, name: row.name, runs: row.runs, pauseSchedule: row.pause_schedule };
  });
  const members = value.members.map((row: unknown) => {
    if (!isRow(row) || typeof row.username !== "string" || row.role !== "operator") throw new Error("Invalid migration member");
    return row.username;
  });
  const blockers = value.blockers.map((item: unknown) => {
    if (typeof item !== "string") throw new Error("Invalid migration blocker");
    return item;
  });
  return { revision: value.preview_revision, messages: value.messages, runs: value.runs,
    team, workflows: workflowRows, members, blockers };
}

export default function PeopleAccessPage() {
  const { locale } = useAdminLocale();
  const th = locale === "th";
  const tr = (thai: string, english: string) => th ? thai : english;
  const [workspaces, setWorkspaces] = useState<ReturnType<typeof parseWorkspaces>>();
  const [workspaceId, setWorkspaceId] = useState<number>();
  const [overview, setOverview] = useState<ReturnType<typeof parseAccess>>();
  const [tab, setTab] = useState<"people" | "channels" | "teams">("people");
  const [channelFilter, setChannelFilter] = useState("");
  const [editor, setEditor] = useState<Editor>();
  const [username, setUsername] = useState("");
  const [name, setName] = useState("");
  const [role, setRole] = useState<Role>("operator");
  const [channelId, setChannelId] = useState<number>();
  const [editing, setEditing] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState("");
  const [error, setError] = useState("");
  const [inviteLink, setInviteLink] = useState("");
  const [legacyChannels, setLegacyChannels] = useState<{ id: number; name: string }[]>();
  const [legacyChannelId, setLegacyChannelId] = useState("");
  const [migration, setMigration] = useState<ReturnType<typeof parseMigration>>();
  const [previewError, setPreviewError] = useState(false);
  const workspace = workspaces?.items.find(item => item.id === workspaceId);
  const channels = overview?.channels ?? [];
  const managedChannels = channels.filter(channel => canManage(channel.role));
  const selectedChannel = managedChannels.find(channel => channel.id === channelId);
  const labels = {
    owner: tr("เจ้าของ Workspace", "Workspace owner"),
    manager: tr("ผู้ดูแลช่องทาง", "Channel manager"),
    operator: tr("เจ้าหน้าที่ตอบแชต", "Operator"),
    viewer: tr("ดูอย่างเดียว", "Viewer"),
  };
  const explanation = {
    manager: tr("ตั้งค่าช่องทาง ตอบแชต และจัดการสิทธิ์เจ้าหน้าที่และผู้ดู", "Configure the channel, reply, and manage operators and viewers."),
    operator: tr("รับช่วงและตอบแชตในช่องทางนี้", "Take over and reply in this channel."),
    viewer: tr("อ่านบทสนทนาในช่องทางนี้", "Read conversations in this channel."),
  };

  useEffect(() => {
    if (new URLSearchParams(window.location.search).get("tab") === "teams") setTab("teams");
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    workflowRequest(endpoint, { signal: controller.signal }).then(parseWorkspaces).then(data => {
      if (controller.signal.aborted) return;
      setWorkspaces(data);
      const linked = Number(new URLSearchParams(window.location.search).get("workspace"));
      setWorkspaceId(current => data.items.find(item => item.id === (current ?? linked))?.id ?? data.items[0]?.id);
    }).catch(() => { if (!controller.signal.aborted) setError(th ? "โหลด Workspace ไม่สำเร็จ" : "Could not load workspaces."); });
    return () => controller.abort();
  }, [refresh, th]);

  useEffect(() => {
    if (workspaceId === undefined) return;
    const controller = new AbortController();
    workflowRequest(`${endpoint}/${workspaceId}/access`, { signal: controller.signal }).then(parseAccess).then(data => {
      if (!controller.signal.aborted) setOverview(data);
    }).catch(() => {
      if (controller.signal.aborted) return;
      setOverview(undefined);
      setError(th ? "โหลดสิทธิ์ไม่สำเร็จ" : "Could not load access.");
    });
    return () => controller.abort();
  }, [workspaceId, refresh, th]);

  useEffect(() => {
    if (editor !== "migrate" || workspaceId === undefined) return;
    const controller = new AbortController();
    workflowRequest(`${endpoint}/${workspaceId}/legacy-line-channels`, { signal: controller.signal }).then(value => {
      if (!Array.isArray(value)) throw new Error();
      const rows = value.map((row: unknown) => {
        if (!isRow(row) || typeof row.id !== "number" || typeof row.name !== "string") throw new Error();
        return { id: row.id, name: row.name };
      });
      if (!controller.signal.aborted) setLegacyChannels(rows);
    }).catch(() => {
      if (!controller.signal.aborted) setError(th ? "โหลดช่องทางเดิมไม่สำเร็จ" : "Could not load existing channels.");
    });
    return () => controller.abort();
  }, [editor, workspaceId, th]);

  useEffect(() => {
    if (editor !== "migrate" || !legacyChannelId || workspaceId === undefined) return;
    const controller = new AbortController();
    workflowRequest(`${endpoint}/${workspaceId}/legacy-line-channels/${legacyChannelId}/preview`, { signal: controller.signal })
      .then(parseMigration).then(plan => { if (!controller.signal.aborted) setMigration(plan); })
      .catch(() => { if (!controller.signal.aborted) setPreviewError(true); });
    return () => controller.abort();
  }, [editor, workspaceId, legacyChannelId, refresh]);

  function openEditor(kind: Editor, person?: Person) {
    setEditing(Boolean(person));
    setEditor(kind);
    setName("");
    setInviteLink("");
    setLegacyChannels(undefined);
    setLegacyChannelId("");
    setMigration(undefined);
    setPreviewError(false);
    setUsername(person?.username ?? "");
    setRole(person && person.role !== "owner" ? person.role : "operator");
    setChannelId(person?.channelId ?? managedChannels.find(channel => String(channel.id) === channelFilter)?.id ?? managedChannels[0]?.id);
    setError("");
    setStatus("");
  }

  async function mutate(path: string, init: RequestInit) {
    setBusy(true);
    setError("");
    setStatus("");
    try {
      const value = await workflowRequest(path, init);
      if (path === endpoint && isRow(value) && typeof value.id === "number" && value.visible === true) {
        setOverview(undefined);
        setWorkspaceId(value.id);
      }
      if (init.method === "POST" && path.endsWith("/invitations")) {
        if (!isRow(value) || typeof value.token !== "string") throw new Error();
        setInviteLink(`${window.location.origin}/admin/accept-invite#${value.token}`);
      }
      setEditor(undefined);
      setStatus(path === endpoint ? tr("สร้าง Workspace แล้ว", "Workspace created.") : tr("บันทึกการเปลี่ยนแปลงแล้ว", "Changes saved."));
      setRefresh(count => count + 1);
    } catch (failure) {
      const message = failure instanceof Error ? failure.message : "";
      const errors: Record<string, string> = {
        "Servio account required": tr("ไม่พบบัญชี Servio ชื่อนี้", "That Servio account could not be found."),
        "Servio account already exists": tr("มีบัญชีนี้แล้ว ให้ใช้ปุ่มเพิ่มสิทธิ์", "This account already exists. Use Grant access."),
        "Migration preview changed. Review it again.": tr("รายการเปลี่ยนแล้ว ตรวจผลกระทบอีกครั้ง", "The migration plan changed. Review it again."),
        "Resolve migration blockers before moving this channel.": tr("พบเงื่อนไขที่ต้องแก้ก่อนย้าย", "Resolve the blockers before moving this channel."),
      };
      if (editor === "migrate") { setMigration(undefined); setPreviewError(false); setRefresh(count => count + 1); }
      setError(errors[message] ?? tr("บันทึกไม่สำเร็จ โปรดตรวจสอบสิทธิ์และลองอีกครั้ง", "Could not save. Check your access and try again."));
    } finally {
      setBusy(false);
    }
  }

  function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    if (editor === "workspace") void mutate(endpoint, { method: "POST", body: JSON.stringify({ name, owner: username }) });
    if (editor === "channel") void mutate(`${endpoint}/${workspaceId}/channels`, { method: "POST", body: JSON.stringify({ name }) });
    if (editor === "migrate" && legacyChannelId && migration && !migration.blockers.length
      && window.confirm(tr("ย้ายช่องทางนี้เข้า Workspace ที่เลือกหรือไม่?", "Move this channel into the selected workspace?"))) {
      void mutate(`${endpoint}/${workspaceId}/legacy-line-channels`, { method: "POST",
        body: JSON.stringify({ channel_id: Number(legacyChannelId), preview_revision: migration.revision }) });
    }
    if (editor === "invite" && selectedChannel) void mutate(`${endpoint}/${workspaceId}/channels/${selectedChannel.id}/invitations`,
      { method: "POST", body: JSON.stringify({ username, role }) });
    if (editor === "grant" && selectedChannel) void mutate(`${endpoint}/${workspaceId}/channels/${selectedChannel.id}/access`,
      { method: "PUT", body: JSON.stringify({ username, role }) });
  }

  function revoke(person: Person) {
    if (busy || !window.confirm(tr(`ถอนสิทธิ์ของ ${person.username} ในช่องทางนี้?`, `Revoke ${person.username}'s access to this channel?`))) return;
    void mutate(`${endpoint}/${workspaceId}/channels/${person.channelId}/access?username=${encodeURIComponent(person.username)}`, { method: "DELETE" });
  }

  const visiblePeople = overview?.people.filter(person => !channelFilter || person.channelId === null || String(person.channelId) === channelFilter) ?? [];
  const editorTitle = editor === "invite" ? tr("เชิญสมาชิกใหม่", "Invite new member")
    : editor === "migrate" ? tr("ย้ายช่องทาง LINE เดิม", "Move existing LINE channel") : editor === "workspace" ? tr("สร้าง Workspace", "Create workspace") : editor === "channel"
    ? tr("สร้างช่องทาง LINE", "Create LINE channel") : editing ? tr("แก้ไขสิทธิ์", "Edit access") : tr("เพิ่มสิทธิ์", "Grant access");

  return <div className="space-y-5">
    <header className="flex flex-wrap items-center justify-between gap-3">
      <h1 className="flex items-center gap-2 text-2xl font-semibold"><Shield size={23} aria-hidden />{tr("ผู้ใช้และสิทธิ์", "People & Access")}</h1>
      {workspaces?.canProvision && <Button variant="outline" data-viewer-action-bypass="true" disabled={busy} onClick={() => openEditor("workspace")}>
        <Plus aria-hidden />{tr("สร้าง Workspace", "Create workspace")}
      </Button>}
    </header>
    {workspaces && workspaces.items.length > 0 && <div className="flex flex-wrap items-end justify-between gap-3">
      <div className="w-full text-sm font-medium sm:w-64">
        <label htmlFor="workspace-picker">Workspace</label>
        <select id="workspace-picker" className={field} disabled={busy} value={workspaceId ?? ""} onChange={event => {
          setOverview(undefined);
          setEditor(undefined);
          setInviteLink("");
          setChannelFilter("");
          setError("");
          setStatus("");
          setWorkspaceId(Number(event.target.value));
        }}>
          {workspaces.items.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
        </select>
      </div>
      {workspace?.canCreateChannel && <Button data-viewer-action-bypass="true" disabled={busy} onClick={() => openEditor("channel")}>
        <Plus aria-hidden />{tr("สร้างช่องทาง LINE", "Create LINE channel")}
      </Button>}
    </div>}
    {error && <p role="alert" className="text-sm text-danger">{error}</p>}
    {status && <p role="status" className="text-sm text-fg-2">{status}</p>}
    {inviteLink && <div className="rounded-xl border border-hairline bg-surface p-4">
      <label className="block text-sm">{tr("ลิงก์เชิญใช้ได้ครั้งเดียวภายใน 24 ชั่วโมง", "One-time invitation link · expires in 24 hours")}
        <input className={field} value={inviteLink} readOnly onFocus={event => event.target.select()} />
      </label>
      <div className="mt-2 flex gap-2">
        <Button variant="outline" onClick={async () => {
          try {
            await navigator.clipboard.writeText(inviteLink);
            setStatus(tr("คัดลอกลิงก์แล้ว", "Link copied."));
          } catch {
            setError(tr("เลือกและคัดลอกลิงก์จากช่องด้านบน", "Select and copy the link above."));
          }
        }}>{tr("คัดลอกลิงก์", "Copy link")}</Button>
        <Button variant="ghost" onClick={() => setInviteLink("")}>{tr("ปิด", "Close")}</Button>
      </div>
    </div>}
    {!workspaces && !error && <p role="status" className="text-sm text-fg-2">{tr("กำลังโหลด…", "Loading…")}</p>}
    {workspaces?.items.length === 0 && <p className="rounded-xl border border-hairline bg-surface p-5 text-sm text-fg-2">
      {tr("ยังไม่มี Workspace ที่คุณเข้าถึงได้", "You have no accessible workspaces.")}
    </p>}
    {workspace && <div className={`grid grid-cols-[minmax(0,1fr)] items-start gap-4 ${editor ? "xl:grid-cols-[minmax(0,1fr)_22rem]" : ""}`}>
      <section className="min-w-0 rounded-xl border border-hairline bg-surface">
        <div className="flex flex-wrap items-center gap-2 border-b border-hairline px-4 py-3">
          <Button variant={tab === "people" ? "primary" : "ghost"} size="sm" aria-pressed={tab === "people"} onClick={() => setTab("people")}>{tr("ผู้ใช้", "People")}</Button>
          <Button variant={tab === "channels" ? "primary" : "ghost"} size="sm" aria-pressed={tab === "channels"} onClick={() => setTab("channels")}>{tr("ช่องทาง", "Channels")}</Button>
          {(workspace.canCreateChannel || managedChannels.length > 0) && <Button variant={tab === "teams" ? "primary" : "ghost"} size="sm"
            aria-pressed={tab === "teams"} onClick={() => { setTab("teams"); setEditor(undefined); }}>
            {tr("ทีมผู้ช่วย AI", "Team Agents")}
          </Button>}
          {workspace.canCreateChannel && tab === "channels" && <Button className="ml-auto" variant="outline" size="sm" disabled={busy} onClick={() => openEditor("migrate")}>
            {tr("ย้ายช่องทาง LINE เดิม", "Move existing LINE channel")}
          </Button>}
          {tab === "people" && managedChannels.length > 0 && <Button className="ml-auto" variant="outline" size="sm" disabled={busy} onClick={() => openEditor("grant")}>
            <Plus aria-hidden />{tr("เพิ่มสิทธิ์", "Grant access")}
          </Button>}
          {tab === "people" && workspace.canCreateChannel && managedChannels.length > 0 && <Button variant="outline" size="sm" disabled={busy} onClick={() => openEditor("invite")}>
            {tr("เชิญสมาชิกใหม่", "Invite new member")}
          </Button>}
        </div>
        {!overview && !error && <p role="status" className="p-4 text-sm text-fg-2">{tr("กำลังโหลดสิทธิ์…", "Loading access…")}</p>}
        {overview && tab === "people" && <>
          {channels.length > 0 && <div className="px-4 py-3"><label className="block max-w-64 text-sm">{tr("กรองตามช่องทาง", "Filter by channel")}
            <select className={field} value={channelFilter} onChange={event => setChannelFilter(event.target.value)}>
              <option value="">{tr("ทุกช่องทาง", "All channels")}</option>
              {channels.map(channel => <option key={channel.id} value={channel.id}>{channel.name}</option>)}
            </select>
          </label></div>}
          {visiblePeople.length > 0 ? <div className="overflow-x-auto"><table className="w-full text-left text-sm">
            <thead className="border-b border-hairline text-fg-2"><tr>
              <th className="px-4 py-2" scope="col">{tr("ผู้ใช้", "User")}</th>
              <th className="px-4 py-2" scope="col">{tr("บทบาท", "Role")}</th>
              <th className="px-4 py-2" scope="col">{tr("ขอบเขต", "Scope")}</th>
              <th className="px-4 py-2" scope="col">{tr("การจัดการ", "Actions")}</th>
            </tr></thead>
            <tbody className="divide-y divide-hairline">{visiblePeople.map(person => {
              const channel = channels.find(item => item.id === person.channelId);
              const editable = channel && (channel.role === "owner" || (channel.role === "manager" && person.role !== "manager"));
              return <tr key={`${person.channelId}/${person.username}`}>
                <td className="px-4 py-2 font-medium">{person.username}</td>
                <td className="px-4 py-2">{labels[person.role]}</td>
                <td className="px-4 py-2">{channel?.name ?? workspace.name}</td>
                <td className="px-4 py-2">{editable && <div className="flex flex-wrap gap-1">
                  <Button size="sm" variant="ghost" disabled={busy} onClick={() => openEditor("grant", person)}>{tr("แก้ไข", "Edit")}</Button>
                  <Button size="sm" variant="ghost" className="text-danger" disabled={busy} onClick={() => revoke(person)}>{tr("ถอนสิทธิ์", "Revoke")}</Button>
                </div>}</td>
              </tr>;
            })}</tbody>
          </table></div> : <p className="p-4 text-sm text-fg-2">{tr("ไม่มีรายชื่อผู้ใช้ให้จัดการ", "No users to manage.")}</p>}
        </>}
        {tab === "people" && Boolean(overview?.invitations.length) && <section className="border-t border-hairline px-4 py-3">
          <h2 className="text-sm font-semibold">{tr("คำเชิญที่รอตอบรับ", "Pending invitations")}</h2>
          <div className="divide-y divide-hairline">{overview?.invitations.map(invitation => <div key={invitation.id} className="flex flex-wrap items-center justify-between gap-2 py-2 text-sm">
            <span>{invitation.username} · {channels.find(channel => channel.id === invitation.channelId)?.name} · {labels[invitation.role]}</span>
            <Button variant="ghost" size="sm" disabled={busy} onClick={() => {
              if (window.confirm(tr("ยกเลิกคำเชิญนี้?", "Cancel this invitation?"))) {
                setInviteLink("");
                void mutate(`${endpoint}/${workspaceId}/channels/${invitation.channelId}/invitations/${invitation.id}`, { method: "DELETE" });
              }
            }}>{tr("ยกเลิกคำเชิญ", "Cancel invitation")}</Button>
          </div>)}</div>
        </section>}
        {tab === "teams" && (workspace.canCreateChannel || managedChannels.length > 0) &&
          <WorkspaceTeams key={workspace.id} workspaceId={workspace.id} />}
        {tab === "teams" && overview && !workspace.canCreateChannel && managedChannels.length === 0 &&
          <p className="p-4 text-sm text-fg-2">{tr("บัญชีนี้ไม่มีสิทธิ์จัดการทีมผู้ช่วย AI", "This account cannot manage Team Agents.")}</p>}
        {overview && tab === "channels" && (channels.length ? <ul className="divide-y divide-hairline">
          {channels.map(channel => <li key={channel.id} className="flex flex-wrap items-center justify-between gap-2 px-4 py-3 text-sm">
            <div><p className="font-medium">{channel.name}</p><p className="text-fg-2">{channel.kind === "web_chat" ? "Web Chat · ConvoSight" : "LINE"} · {labels[channel.role]}</p></div>
            {channel.kind === "web_chat" ? <Link className="text-brand underline" href="/admin/analytics">ConvoSight</Link>
              : <Link className="text-brand underline" href={canManage(channel.role) ? "/admin/convohub?channels=1" : "/admin/convohub"}>ConvoHub</Link>}
          </li>)}
        </ul> : <p className="p-4 text-sm text-fg-2">{tr("ยังไม่มีช่องทาง LINE ใน Workspace นี้", "No LINE channels in this workspace.")}</p>)}
      </section>
      {editor && <form aria-label={editorTitle} className="space-y-4 rounded-xl border border-hairline bg-surface p-4" onSubmit={save}>
        <div className="flex items-center justify-between gap-2"><h2 className="font-semibold">{editorTitle}</h2>
          <Button type="button" size="icon" variant="ghost" aria-label={tr("ปิด", "Close")} disabled={busy} onClick={() => setEditor(undefined)}><X aria-hidden /></Button>
        </div>
        <fieldset disabled={busy} className="space-y-3">
          {(editor === "workspace" || editor === "channel") && <label className="block text-sm">{editor === "workspace" ? tr("ชื่อ Workspace", "Workspace name") : tr("ชื่อช่องทาง", "Channel name")}
            <input className={field} value={name} onChange={event => setName(event.target.value)} maxLength={120} required />
          </label>}
          {(editor === "workspace" || editor === "grant" || editor === "invite") && <label className="block text-sm">{editor === "workspace" ? tr("ชื่อบัญชีเจ้าของ Workspace", "Workspace owner username") : tr("ชื่อผู้ใช้ Servio", "Servio username")}
            <input className={field} value={username} readOnly={editing} onChange={event => setUsername(event.target.value)} maxLength={editor === "invite" ? 120 : 255} pattern={editor === "invite" ? "[A-Za-z0-9_.@\\-]{3,120}" : undefined} required />
          </label>}
          {editor === "migrate" && <>
            <label className="block text-sm">{tr("ช่องทาง LINE เดิม", "Existing LINE channel")}
              <select className={field} required value={legacyChannelId} onChange={event => {
                setMigration(undefined); setPreviewError(false); setLegacyChannelId(event.target.value);
              }}>
                <option value="">{!legacyChannels ? tr("กำลังโหลด…", "Loading…") : legacyChannels.length ? tr("เลือกช่องทาง", "Select a channel") : tr("ไม่มีช่องทางเดิม", "No existing channels")}</option>
                {legacyChannels?.map(channel => <option key={channel.id} value={channel.id}>{channel.name}</option>)}
              </select>
            </label>
            {legacyChannelId && <MigrationPreview plan={migration} failed={previewError} tr={tr} />}
          </>}
          {(editor === "grant" || editor === "invite") && <>
            <label className="block text-sm">{tr("ช่องทาง", "Channel")}
              <select className={field} required disabled={editing} value={channelId ?? ""} onChange={event => {
                setChannelId(Number(event.target.value));
                setRole("operator");
              }}>
                {managedChannels.map(channel => <option key={channel.id} value={channel.id}>{channel.name}</option>)}
              </select>
            </label>
            <div className="text-sm">
              <label htmlFor="access-role">{tr("บทบาท", "Role")}</label>
              <select id="access-role" className={field} value={role} onChange={event => { if (isRole(event.target.value)) setRole(event.target.value); }}>
                {roles.filter(value => value !== "manager" || selectedChannel?.role === "owner").map(value => <option key={value} value={value}>{labels[value]}</option>)}
              </select>
            </div>
            <p className="text-sm text-fg-2">{explanation[role]}</p>
          </>}
        </fieldset>
        <Button type="submit" data-viewer-action-bypass="true" disabled={busy || ((editor === "grant" || editor === "invite") && !selectedChannel)
          || (editor === "migrate" && (!migration || migration.blockers.length > 0))}>
          {busy ? tr("กำลังบันทึก…", "Saving…") : editor === "invite" ? tr("สร้างลิงก์เชิญ", "Create invitation link") : editor === "migrate" ? tr("ย้ายช่องทาง", "Move channel") : tr("บันทึก", "Save")}
        </Button>
      </form>}
    </div>}
    {!workspace && editor === "workspace" && <form aria-label={editorTitle} className="max-w-md space-y-4 rounded-xl border border-hairline bg-surface p-4" onSubmit={save}>
      <h2 className="font-semibold">{editorTitle}</h2>
      <label className="block text-sm">{tr("ชื่อ Workspace", "Workspace name")}<input className={field} value={name} onChange={event => setName(event.target.value)} maxLength={120} required /></label>
      <label className="block text-sm">{tr("ชื่อบัญชีเจ้าของ Workspace", "Workspace owner username")}<input className={field} value={username} onChange={event => setUsername(event.target.value)} maxLength={255} required /></label>
      <div className="flex gap-2">
        <Button type="submit" data-viewer-action-bypass="true" disabled={busy}>{tr("บันทึก", "Save")}</Button>
        <Button type="button" variant="outline" disabled={busy} onClick={() => setEditor(undefined)}>{tr("ยกเลิก", "Cancel")}</Button>
      </div>
    </form>}
  </div>;
}

function MigrationPreview({ plan, failed, tr }: {
  plan: ReturnType<typeof parseMigration> | undefined;
  failed: boolean;
  tr: (thai: string, english: string) => string;
}) {
  if (failed) return <p role="alert" className="text-sm text-danger">{tr("ตรวจผลกระทบไม่สำเร็จ", "Could not preview the move.")}</p>;
  if (!plan) return <p role="status" className="text-sm text-fg-2">{tr("กำลังตรวจผลกระทบ…", "Checking the move…")}</p>;
  const reasons: Record<string, string> = {
    team_ownership: tr("ตรวจว่าเจ้าของ Workspace เป็นเจ้าของทีมที่เชื่อมและเป็นผู้ตั้งค่าทีมใน LINE", "Verify that the Workspace owner owns the linked team and configured the LINE binding."),
    unassigned_access: tr("ให้สิทธิ์แก่เจ้าหน้าที่ที่รับช่วงบทสนทนาอยู่ก่อนย้าย", "Grant channel access to assigned operators before moving."),
    workflow_ownership: tr("มี Workflow ที่มีเจ้าของหรือ Workspace อื่น", "A workflow belongs to another owner or Workspace."),
    workflow_source: tr("มี Workflow หรือผลรันที่อ้างถึงแหล่งข้อมูลอื่น", "A workflow or historical run uses another source."),
    workflow_destination: tr("มี Action ที่ตั้งค่าปลายทางไว้ ให้ตรวจและถอดปลายทางก่อนย้าย", "A report destination is configured. Review and remove it before moving."),
    workflow_running: tr("มีรอบรันหรือการส่งรายงานค้างอยู่", "A workflow run or report delivery is still pending."),
  };
  return <section aria-label={tr("ผลกระทบก่อนย้าย", "Migration preview")} className="space-y-2 rounded-lg border border-hairline p-3 text-sm">
    <p>{tr(`${plan.messages} ข้อความ · ${plan.runs} ผลรันเดิม`, `${plan.messages} messages · ${plan.runs} historical runs`)}</p>
    {plan.team && <p className="break-words">Team Agent · {plan.team}</p>}
    {plan.workflows.length > 0 && <details>
      <summary className="cursor-pointer">{plan.workflows.length} Workflow</summary>
      <ul className="mt-1 list-disc space-y-1 ps-5">
        {plan.workflows.map(flow => <li key={flow.id} className="break-words">{flow.name} · {tr(`${flow.runs} รอบ`, `${flow.runs} runs`)}
          {flow.pauseSchedule && <span> · {tr("พักตารางเวลา", "Schedule will pause")}</span>}</li>)}
      </ul>
    </details>}
    <p className="break-words">{tr("สมาชิกที่จะได้รับสิทธิ์เจ้าหน้าที่", "Members retaining operator access")} · {plan.members.join(", ") || tr("ไม่มี", "None")}</p>
    {plan.blockers.length > 0 && <ul role="alert" className="list-disc ps-5 text-danger">
      {plan.blockers.map(reason => <li key={reason}>{reasons[reason] ?? tr("ตรวจการตั้งค่าช่องทางก่อนย้าย", "Review the channel configuration before moving.")}</li>)}
    </ul>}
  </section>;
}
