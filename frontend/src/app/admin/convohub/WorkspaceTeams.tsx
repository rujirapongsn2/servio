"use client";

import { useEffect, useState, type FormEvent } from "react";
import { Bot, Plus, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { useAdminLocale } from "@/lib/admin-locale";
import { isRow } from "@/lib/convohub-inbox";
import { workflowRequest } from "@/lib/team-workflow";

const field = "mt-1 block w-full rounded-lg border border-control bg-surface px-3 py-2 text-sm";
type Member = { name: string; instructions: string };
type Team = { id: number; revision: number; name: string; channelId: number | null; members: Member[] };
type Draft = { kind: "new" } | { kind: "edit"; team: Team };

function parseTeamList(value: unknown) {
  if (!isRow(value) || typeof value.can_create_shared !== "boolean"
    || !Array.isArray(value.items) || !Array.isArray(value.channels)) throw new Error("Invalid team list");
  const items = value.items.map((row: unknown): Team => {
    if (!isRow(row) || typeof row.name !== "string" || typeof row.id !== "number" || typeof row.revision !== "number"
      || !(row.channel_id === null || typeof row.channel_id === "number") || !Array.isArray(row.members)) throw new Error("Invalid team");
    const members = row.members.map((member: unknown): Member => {
      if (!isRow(member) || typeof member.name !== "string" || typeof member.instructions !== "string") throw new Error("Invalid agent");
      return { name: member.name, instructions: member.instructions };
    });
    return { id: row.id, revision: row.revision, name: row.name, channelId: row.channel_id, members };
  });
  const channels = value.channels.map((row: unknown) => {
    if (!isRow(row) || typeof row.name !== "string" || typeof row.id !== "number") throw new Error("Invalid channel");
    return { id: row.id, name: row.name };
  });
  return { items, channels, canCreateShared: value.can_create_shared };
}

export function WorkspaceTeams({ workspaceId, onChange }: { workspaceId: number; onChange?: () => void }) {
  const { locale } = useAdminLocale();
  const thai = locale === "th";
  const tr = (th: string, en: string) => thai ? th : en;
  const path = `/workspaces/${workspaceId}/teams`;
  const [list, setList] = useState<ReturnType<typeof parseTeamList>>();
  const [refresh, setRefresh] = useState(0);
  const [draft, setDraft] = useState<Draft>();
  const [name, setName] = useState("");
  const [channelId, setChannelId] = useState("");
  const [members, setMembers] = useState<Member[]>([]);
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState("");
  const [error, setError] = useState("");
  const channelLabel = (id: number | null) => id === null ? tr("ใช้ได้ทุกช่องทางใน Workspace", "Any channel in the workspace")
    : list?.channels.find(channel => channel.id === id)?.name ?? tr("ช่องทางเดิม", "Unavailable channel");

  useEffect(() => {
    const controller = new AbortController();
    workflowRequest(path, { signal: controller.signal }).then(parseTeamList).then(result => {
      if (!controller.signal.aborted) setList(result);
    }).catch(() => {
      if (!controller.signal.aborted) setError(thai ? "โหลดทีม AI ไม่สำเร็จ" : "Could not load AI teams.");
    });
    return () => controller.abort();
  }, [path, refresh, thai]);

  function open(team?: Team) {
    setDraft(team ? { kind: "edit", team } : { kind: "new" });
    setName(team?.name ?? "");
    setChannelId(team ? String(team.channelId ?? "") : list?.canCreateShared ? "" : String(list?.channels[0]?.id ?? ""));
    setMembers(team?.members ?? [{ name: "", instructions: "" }]);
    setError("");
    setStatus("");
  }

  async function mutate(url: string, init: RequestInit) {
    if (busy) return;
    setBusy(true);
    setError("");
    setStatus("");
    try {
      await workflowRequest(url, init);
      setDraft(undefined);
      setRefresh(count => count + 1);
      setStatus(init.method === "DELETE" ? tr("เก็บทีมแล้ว", "Team archived.") : tr("บันทึกทีมแล้ว", "Team saved."));
      onChange?.();
    } catch (failure) {
      const conflict = failure instanceof Error && failure.message === "Team changed. Reload and try again.";
      setError(conflict ? tr("ทีมถูกแก้ไขแล้ว โปรดโหลดรายการใหม่", "The team changed. Reload the list.")
        : tr("เปลี่ยนแปลงทีมไม่สำเร็จ โปรดตรวจสิทธิ์และข้อมูลที่กรอก", "Could not update the team. Check access and the entered values."));
    } finally {
      setBusy(false);
    }
  }

  function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!draft) return;
    const names = members.map(member => member.name.trim().toLowerCase());
    if (!name.trim() || members.some(member => !member.name.trim() || !member.instructions.trim()) || new Set(names).size !== names.length) {
      setError(tr("กรอกชื่อและคำสั่งให้ครบ โดยใช้ชื่อผู้ช่วยไม่ซ้ำกัน", "Enter a team name and instructions, with distinct agent names."));
      return;
    }
    if (draft.kind === "edit") {
      void mutate(`${path}/${draft.team.id}`, { method: "PUT", body: JSON.stringify({ name, members, revision: draft.team.revision }) });
    } else {
      void mutate(path, { method: "POST", body: JSON.stringify({ name, members, channel_id: channelId ? Number(channelId) : null }) });
    }
  }

  return <section className="min-w-0 space-y-3">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h4 className="m-0 flex items-center gap-2 text-sm font-semibold"><Bot size={16} aria-hidden />{tr("ทีม AI ของ Workspace", "Workspace AI teams")}</h4>
      {list && <Button type="button" size="sm" data-viewer-action-bypass="true" disabled={busy} onClick={() => open()}>
        <Plus aria-hidden />{tr("สร้างทีม", "Create team")}
      </Button>}
    </div>
    {status && <p role="status" className="text-sm text-fg-2">{status}</p>}
    {error && <div role="alert" className="space-y-2 text-sm text-danger">
      <p>{error}</p><Button variant="ghost" size="sm" type="button" onClick={() => {
        setError(""); setDraft(undefined); setRefresh(count => count + 1);
      }}>{tr("โหลดรายการใหม่", "Reload list")}</Button>
    </div>}
    {!list && !error && <p role="status" className="text-sm text-fg-2">{tr("กำลังโหลดทีม…", "Loading teams…")}</p>}
    {list?.items.length === 0 && <p className="text-sm text-fg-2">{tr("ยังไม่มีทีม AI สร้างทีมแล้วเลือกใช้ในช่องด้านบน", "No AI teams yet. Create one, then pick it above.")}</p>}
    {list && <div className="divide-y divide-hairline">
      {list.items.map(team => <div key={team.id} className="flex flex-wrap items-center justify-between gap-2 py-2">
        <div className="min-w-0 break-words"><p className="m-0 text-sm font-medium">{team.name}</p>
          <p className="m-0 text-xs text-fg-2">{channelLabel(team.channelId)} · {team.members.length} {tr("ผู้ช่วย", "agents")}</p></div>
        <div className="flex gap-1">
          <Button type="button" variant="ghost" size="sm" disabled={busy} onClick={() => open(team)}>{tr("แก้ไข", "Edit")}</Button>
          <Button type="button" variant="ghost" size="sm" disabled={busy} onClick={() => {
            if (window.confirm(tr("เก็บทีมนี้และหยุดการตอบอัตโนมัติของทีมใน LINE หรือไม่?", "Archive this team and stop its automatic LINE replies?"))) {
              void mutate(`${path}/${team.id}?revision=${team.revision}`, { method: "DELETE" });
            }
          }}>{tr("เก็บทีม", "Archive")}</Button>
        </div>
      </div>)}
    </div>}
    {list && draft && <form className="space-y-3 border-t border-hairline pt-4" onSubmit={save}>
      <h5 className="m-0 text-sm font-semibold">{draft.kind === "new" ? tr("สร้างทีม", "Create team") : tr("แก้ไขทีม", "Edit team")}</h5>
      <fieldset className="space-y-3" disabled={busy}>
        <label className="block text-sm">{tr("ชื่อทีม", "Team name")}
          <input className={field} required maxLength={100} value={name} onChange={event => setName(event.target.value)} />
        </label>
        {draft.kind === "new" && <label className="block text-sm">{tr("ช่องทางที่เลือกใช้ทีมนี้ได้", "Channels that can use this team")}
          <select className={field} required={!list.canCreateShared} value={channelId} onChange={event => setChannelId(event.target.value)}>
            {list.canCreateShared && <option value="">{tr("ทุกช่องทางใน Workspace", "Every channel in the workspace")}</option>}
            {list.channels.map(channel => <option value={channel.id} key={channel.id}>{channel.name}</option>)}
          </select>
        </label>}
        {members.map((member, index) => <fieldset key={index} className="min-w-0 space-y-2 rounded-lg border border-hairline p-3">
          <legend className="px-1 text-sm font-medium">{index === 0 ? tr("ผู้ช่วยหลัก", "Default agent") : tr(`ผู้ช่วย ${index + 1}`, `Agent ${index + 1}`)}</legend>
          <label className="block text-sm">{tr("ชื่อผู้ช่วย", "Agent name")}
            <input className={field} required maxLength={100} value={member.name} onChange={event => {
              const value = event.target.value;
              setMembers(current => current.map((item, position) => position === index ? { ...item, name: value } : item));
            }} />
          </label>
          <label className="block text-sm">{tr("หน้าที่และคำสั่ง", "Role and instructions")}
            <textarea className={field} required rows={3} maxLength={4000} value={member.instructions} onChange={event => {
              const value = event.target.value;
              setMembers(current => current.map((item, position) => position === index ? { ...item, instructions: value } : item));
            }} />
          </label>
          {members.length > 1 && <Button type="button" variant="ghost" size="sm" onClick={() => setMembers(current => current.filter((_, position) => position !== index))}>
            <Trash2 aria-hidden />{tr("นำผู้ช่วยออก", "Remove agent")}
          </Button>}
        </fieldset>)}
      </fieldset>
      <div className="flex flex-wrap gap-2">
        {members.length < 8 && <Button type="button" variant="outline" data-viewer-action-bypass="true" disabled={busy}
          onClick={() => setMembers(current => [...current, { name: "", instructions: "" }])}>
          {tr("เพิ่มผู้ช่วย", "Add agent")}
        </Button>}
        <Button type="submit" data-viewer-action-bypass="true" disabled={busy}>{tr("บันทึกทีม", "Save team")}</Button>
        <Button type="button" variant="ghost" disabled={busy} onClick={() => setDraft(undefined)}>{tr("ยกเลิก", "Cancel")}</Button>
      </div>
    </form>}
  </section>;
}
