"use client";

import Link from "next/link";
import { FormEvent, useEffect, useRef, useState } from "react";
import { Plus, Shield, X } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { useAdminLocale } from "@/lib/admin-locale";
import { isRow } from "@/lib/convohub-inbox";
import { workflowRequest } from "@/lib/team-workflow";

import { groupPeople, isRole, isWorkspaceRole, planAccessChanges, roles, type Access, type WorkspaceRole } from "./people";

const endpoint = "/workspaces";
const field = "mt-1 block w-full rounded-lg border border-control bg-surface px-3 py-2 text-sm text-fg";
const canManage = (role: WorkspaceRole) => role === "owner" || role === "manager";
type Lookup = "checking" | "existing" | "new" | "owner" | "unavailable" | "invalid" | "failed";
type Sheet = { kind: "add" } | { kind: "edit"; username: string } | { kind: "workspace" };

function parseWorkspaces(value: unknown) {
  if (!isRow(value) || !Array.isArray(value.items) || typeof value.can_provision !== "boolean") throw new Error();
  const items = value.items.map((row: unknown) => {
    if (!isRow(row) || typeof row.id !== "number" || typeof row.name !== "string" || typeof row.can_create_channel !== "boolean") throw new Error();
    return { id: row.id, name: row.name, owned: row.can_create_channel };
  });
  return { items, canProvision: value.can_provision };
}

function parseAccess(value: unknown) {
  if (!isRow(value) || !Array.isArray(value.channels) || !Array.isArray(value.people)) throw new Error();
  const channels = value.channels.map((row: unknown) => {
    if (!isRow(row) || typeof row.id !== "number" || typeof row.name !== "string" || !isWorkspaceRole(row.role)) throw new Error();
    return { id: row.id, name: row.name, role: row.role, webChat: row.kind === "web_chat" };
  });
  const rows = value.people.map((row: unknown) => {
    if (!isRow(row) || typeof row.username !== "string" || !isWorkspaceRole(row.role) || !(row.channel_id === null || typeof row.channel_id === "number")) throw new Error();
    return { username: row.username, role: row.role, channelId: row.channel_id };
  });
  const rawInvitations = value.invitations ?? [];
  if (!Array.isArray(rawInvitations)) throw new Error();
  const invitations = rawInvitations.map((row: unknown) => {
    if (!isRow(row) || typeof row.id !== "number" || typeof row.channel_id !== "number" || typeof row.username !== "string"
      || !isRole(row.role) || typeof row.expires_at !== "string") throw new Error();
    return { id: row.id, channelId: row.channel_id, username: row.username, role: row.role, expiresAt: row.expires_at };
  });
  return { channels, people: groupPeople(rows, invitations) };
}

export default function PeopleAccessPage() {
  const { locale } = useAdminLocale();
  const th = locale === "th";
  const tr = (thai: string, english: string) => th ? thai : english;
  const [workspaces, setWorkspaces] = useState<ReturnType<typeof parseWorkspaces>>();
  const [workspaceId, setWorkspaceId] = useState<number>();
  const [overview, setOverview] = useState<ReturnType<typeof parseAccess>>();
  const [channelFilter, setChannelFilter] = useState("");
  const [sheet, setSheet] = useState<Sheet>();
  const [username, setUsername] = useState("");
  const [ownerName, setOwnerName] = useState("");
  const [workspaceName, setWorkspaceName] = useState("");
  const [candidates, setCandidates] = useState<{ query: string; rows: { username: string; workspaces: number }[] } | "failed" | null>(null);
  const [lookup, setLookup] = useState<Lookup>();
  const [lookupRun, setLookupRun] = useState(0);
  const [selection, setSelection] = useState<Access>({});
  const [refresh, setRefresh] = useState(0);
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState("");
  const [error, setError] = useState("");
  const [sheetError, setSheetError] = useState("");
  const [inviteLink, setInviteLink] = useState("");
  const [copied, setCopied] = useState(false);
  const heading = useRef<HTMLHeadingElement>(null);
  const workspace = workspaces?.items.find(item => item.id === workspaceId);
  const channels = overview?.channels ?? [];
  const managed = channels.filter(channel => canManage(channel.role));
  const owner = Boolean(workspace?.owned);
  const labels: Record<WorkspaceRole, string> = {
    owner: tr("เจ้าของ Workspace", "Workspace owner"),
    manager: tr("ผู้ดูแลช่องทาง", "Channel manager"),
    operator: tr("เจ้าหน้าที่ตอบแชต", "Operator"),
    viewer: tr("ดูอย่างเดียว", "Viewer"),
  };
  const explanation: Record<WorkspaceRole, string> = {
    owner: tr("ทำได้ทุกอย่างในทุกช่องทาง และเป็นคนเดียวที่เพิ่มผู้ดูแลหรือเชิญบัญชีใหม่ได้", "Can do everything in every channel, and is the only one who can add managers or invite new accounts."),
    manager: tr("ตั้งค่าช่องทาง ตอบแชต และเพิ่มหรือนำเจ้าหน้าที่และผู้ดูออกได้", "Configures the channel, replies, and adds or removes operators and viewers."),
    operator: tr("รับช่วงบทสนทนาและตอบลูกค้าในช่องทางนี้", "Takes over conversations and replies to customers in this channel."),
    viewer: tr("อ่านบทสนทนาได้ แต่ตอบไม่ได้", "Reads conversations but cannot reply."),
  };
  const lookupText: Record<Lookup, string> = {
    checking: tr("กำลังตรวจชื่อนี้…", "Checking this username…"),
    existing: tr("พบบัญชีนี้แล้ว เขาจะเข้าช่องทางที่เลือกได้ทันทีที่บันทึก", "Account found. They get access to the selected channels as soon as you save."),
    new: owner
      ? tr("ยังไม่มีบัญชีนี้ ระบบจะสร้างลิงก์เชิญให้คุณส่งต่อ ลิงก์ใช้ได้ครั้งเดียวภายใน 24 ชั่วโมง เขาจะตั้งรหัสผ่านเอง และบัญชีนี้จะใช้ได้เฉพาะ Workspace นี้",
        "No account yet. You'll get an invitation link to send. It works once within 24 hours, they set their own password, and the account only works in this workspace.")
      : tr("ยังไม่มีบัญชีนี้ เฉพาะเจ้าของ Workspace เท่านั้นที่เชิญบัญชีใหม่ได้", "No account yet. Only the workspace owner can invite new accounts."),
    owner: tr("บัญชีนี้เป็นเจ้าของ Workspace และเข้าได้ทุกช่องทางอยู่แล้ว", "This is the workspace owner, who already has every channel."),
    unavailable: tr("บัญชีนี้ผูกกับ Workspace อื่น จึงเพิ่มที่นี่ไม่ได้", "This account belongs to another workspace and can't be added here."),
    invalid: tr("ชื่อผู้ใช้ต้องยาว 3–120 ตัว ใช้ได้เฉพาะ a–z, 0–9 และ _ . @ -", "Use 3–120 characters: letters, numbers, and _ . @ -"),
    failed: tr("ตรวจชื่อนี้ไม่สำเร็จ ลองอีกครั้ง", "Could not check this username. Try again."),
  };
  const people = overview?.people ?? [];
  // An invitee who hasn't accepted has no account yet, so adding them again issues a fresh link instead.
  const typed = sheet?.kind === "add" ? people.find(person => !person.owner && person.username === username.trim()) : undefined;
  const existingPerson = typed?.pending ? undefined : typed;
  const reinvite = typed?.pending && lookup === "new" && owner;
  const editingPerson = sheet?.kind === "edit" ? people.find(person => person.username === sheet.username) : undefined;
  const chosen = Object.keys(selection).length;
  const invite = sheet?.kind === "add" && lookup === "new" && owner;
  const ready = sheet?.kind === "edit" || (sheet?.kind === "add" && !existingPerson && (lookup === "existing" || invite) && chosen > 0);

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
      setError(th ? "โหลดรายชื่อทีมงานไม่สำเร็จ" : "Could not load your team.");
    });
    return () => controller.abort();
  }, [workspaceId, refresh, th]);

  const lookupName = sheet?.kind === "add" ? username.trim() : "";
  useEffect(() => {
    if (!lookupName || workspaceId === undefined) return;
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      workflowRequest(`${endpoint}/${workspaceId}/people/lookup?username=${encodeURIComponent(lookupName)}`, { signal: controller.signal }).then(value => {
        if (controller.signal.aborted) return;
        const found = isRow(value) ? value.status : null;
        setLookup(found === "existing" || found === "new" || found === "owner" || found === "unavailable" || found === "invalid" ? found : "failed");
      }).catch(() => { if (!controller.signal.aborted) setLookup("failed"); });
    }, 400);
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [lookupName, workspaceId, lookupRun]);

  const ownerQuery = sheet?.kind === "workspace" ? ownerName.trim() : null;
  useEffect(() => {
    if (ownerQuery === null) { setCandidates(null); return; }
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      workflowRequest(`${endpoint}/owner-candidates?q=${encodeURIComponent(ownerQuery)}`, { signal: controller.signal }).then(value => {
        if (!isRow(value) || !Array.isArray(value.items)) throw new Error();
        const rows = value.items.map((row: unknown) => {
          if (!isRow(row) || typeof row.username !== "string" || typeof row.workspaces !== "number") throw new Error();
          return { username: row.username, workspaces: row.workspaces };
        });
        if (!controller.signal.aborted) setCandidates({ query: ownerQuery, rows });
      }).catch(() => { if (!controller.signal.aborted) setCandidates("failed"); });
    }, 250);
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [ownerQuery]);
  const ownerRows = candidates && candidates !== "failed" ? candidates.rows : [];
  const ownerSearching = candidates === null || (candidates !== "failed" && candidates.query !== ownerQuery);
  const ownerMatch = ownerSearching ? undefined : ownerRows.find(row => row.username === ownerQuery);
  // The server searches every eligible account, so a typed name either matches here or can't own; if search fails, the server still checks the name on save.
  const ownerReady = candidates === "failed" ? Boolean(ownerQuery) : ownerMatch !== undefined;

  useEffect(() => { if (sheet) heading.current?.focus(); }, [sheet]);

  function open(next: Sheet) {
    setSheet(next);
    setSheetError("");
    setStatus("");
    setInviteLink("");
    setCopied(false);
    setLookup(undefined);
    if (next.kind === "workspace") { setWorkspaceName(""); setOwnerName(""); return; }
    if (next.kind === "add") {
      setUsername("");
      const filtered = managed.find(channel => String(channel.id) === channelFilter) ?? (managed.length === 1 ? managed[0] : undefined);
      setSelection(filtered ? { [filtered.id]: "operator" } : {});
      return;
    }
    setSelection({ ...people.find(person => person.username === next.username)?.access });
  }

  function toggle(channelId: number, checked: boolean) {
    setSelection(current => {
      const next = { ...current };
      if (checked) next[channelId] = editingPerson?.access[channelId] ?? "operator";
      else delete next[channelId];
      return next;
    });
  }

  function failure(message: string) {
    const errors: Record<string, string> = {
      "Servio account required": tr("ไม่พบบัญชีชื่อนี้ ตรวจชื่อผู้ใช้อีกครั้ง", "No account has this username. Check it and try again."),
      "Servio account already exists": tr("มีคนสร้างบัญชีชื่อนี้ไปแล้ว ลองบันทึกอีกครั้งเพื่อให้สิทธิ์แทน", "Someone just created this account. Save again to grant access instead."),
      "Account is unavailable in this workspace": lookupText.unavailable,
      "Only the workspace owner can assign channel managers": tr("เฉพาะเจ้าของ Workspace ที่ตั้งหรือเปลี่ยนผู้ดูแลช่องทางได้", "Only the workspace owner can set or change channel managers."),
      "Workspace account cannot own a different workspace": tr("บัญชีนี้ผูกกับ Workspace อื่น จึงเป็นเจ้าของไม่ได้", "This account belongs to another workspace and can't be an owner."),
    };
    return errors[message] ?? tr("บันทึกไม่สำเร็จ โปรดลองอีกครั้ง", "Could not save. Try again.");
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || !sheet || (sheet.kind !== "workspace" && workspaceId === undefined)) return;
    setBusy(true);
    setSheetError("");
    try {
      if (sheet.kind === "workspace") {
        const created = await workflowRequest(endpoint, { method: "POST", body: JSON.stringify({ name: workspaceName.trim(), owner: ownerName.trim() }) });
        const visible = isRow(created) && created.visible === true && typeof created.id === "number";
        if (visible) { setOverview(undefined); setWorkspaceId(created.id as number); }
        setSheet(undefined);
        setStatus(visible ? tr("สร้าง Workspace แล้ว", "Workspace created.")
          : tr(`สร้าง Workspace แล้ว ${ownerName.trim()} จะเห็นในบัญชีของตัวเอง`, `Workspace created. ${ownerName.trim()} will see it in their account.`));
        setRefresh(count => count + 1);
        return;
      }
      const name = sheet.kind === "add" ? username.trim() : sheet.username;
      if (invite) {
        const grants = Object.entries(selection).map(([channelId, role]) => ({ channel_id: Number(channelId), role }));
        const created = await workflowRequest(`${endpoint}/${workspaceId}/invitations`, { method: "POST", body: JSON.stringify({ username: name, grants }) });
        if (!isRow(created) || typeof created.token !== "string") throw new Error();
        setInviteLink(`${window.location.origin}/admin/accept-invite#${created.token}`);
        setRefresh(count => count + 1);
        return;
      }
      const before = editingPerson?.access ?? {};
      const changes = planAccessChanges(before, selection, managed.map(channel => channel.id));
      const removed = changes.filter(change => change.role === null);
      if (removed.length && !window.confirm(tr(
        `นำ ${name} ออกจาก ${removed.map(change => channels.find(channel => channel.id === change.channelId)?.name).join(", ")}?`,
        `Remove ${name} from ${removed.map(change => channels.find(channel => channel.id === change.channelId)?.name).join(", ")}?`))) return;
      for (const change of changes) {
        const path = `${endpoint}/${workspaceId}/channels/${change.channelId}/access`;
        await workflowRequest(change.role === null ? `${path}?username=${encodeURIComponent(name)}` : path, change.role === null
          ? { method: "DELETE" } : { method: "PUT", body: JSON.stringify({ username: name, role: change.role }) });
      }
      setSheet(undefined);
      setStatus(changes.length === 0 ? tr("ไม่มีการเปลี่ยนแปลง", "Nothing changed.")
        : Object.keys(selection).length === 0 ? tr(`นำ ${name} ออกจากทีมแล้ว`, `${name} removed from the team.`)
        : tr(`บันทึกสิทธิ์ของ ${name} แล้ว`, `Saved access for ${name}.`));
      setRefresh(count => count + 1);
    } catch (problem) {
      setSheetError(failure(problem instanceof Error ? problem.message : ""));
      setRefresh(count => count + 1);
      if (sheet.kind === "add") { setLookup("checking"); setLookupRun(count => count + 1); }
    } finally {
      setBusy(false);
    }
  }

  async function cancelInvitation(person: (typeof people)[number]) {
    if (busy || !person.pending || !window.confirm(tr(`ยกเลิกคำเชิญของ ${person.username}?`, `Cancel ${person.username}'s invitation?`))) return;
    setBusy(true);
    setStatus("");
    setError("");
    try {
      for (const row of person.pending.invitations) {
        await workflowRequest(`${endpoint}/${workspaceId}/channels/${row.channelId}/invitations/${row.id}`, { method: "DELETE" });
      }
      setStatus(tr(`ยกเลิกคำเชิญของ ${person.username} แล้ว`, `Cancelled ${person.username}'s invitation.`));
    } catch {
      setError(tr("ยกเลิกคำเชิญไม่สำเร็จ โปรดลองอีกครั้ง", "Could not cancel the invitation. Try again."));
    } finally {
      setBusy(false);
      setRefresh(count => count + 1);
    }
  }

  const visible = people.filter(person => !channelFilter || person.owner || channelFilter in person.access
    || person.pending?.invitations.some(row => String(row.channelId) === channelFilter));
  const channelName = (id: number) => channels.find(channel => channel.id === id)?.name ?? tr("ช่องทางที่ถูกลบ", "Deleted channel");
  const editable = (person: (typeof people)[number]) => !person.owner && !person.pending
    && Object.entries(person.access).some(([id, role]) => {
      const mine = channels.find(channel => channel.id === Number(id))?.role;
      return mine === "owner" || (mine === "manager" && role !== "manager");
    });
  const sheetTitle = sheet?.kind === "workspace" ? tr("สร้าง Workspace", "Create workspace")
    : sheet?.kind === "edit" ? tr(`สิทธิ์ของ ${sheet.username}`, `Access for ${sheet.username}`) : tr("เพิ่มคนเข้าทีม", "Add a person");
  const submitLabel = busy ? tr("กำลังบันทึก…", "Saving…") : sheet?.kind === "workspace" ? tr("สร้าง Workspace", "Create workspace")
    : sheet?.kind === "edit" ? tr("บันทึกสิทธิ์", "Save access") : invite ? tr("สร้างลิงก์เชิญ", "Create invitation link") : tr("ให้สิทธิ์", "Grant access");

  return <div className="space-y-5">
    <header className="flex flex-wrap items-start justify-between gap-3">
      <div className="min-w-0 space-y-1">
        <h1 className="flex items-center gap-2 text-2xl font-semibold"><Shield size={23} aria-hidden />{tr("ทีมงานและสิทธิ์", "Team & Access")}</h1>
        <p className="m-0 max-w-[65ch] text-sm text-fg-2">{tr("กำหนดว่าใครทำอะไรได้ในแต่ละช่องทางของคุณ แต่ละคนได้บทบาทแยกตามช่องทาง ส่วนเจ้าของ Workspace ทำได้ทุกอย่างในทุกช่องทาง",
          "Decide who can do what in each of your channels. Each person gets a role per channel; the workspace owner can do everything everywhere.")}</p>
      </div>
      <div className="flex flex-wrap gap-2">
        {workspaces?.canProvision && <Button variant="outline" className="h-10 sm:h-[30px]" data-viewer-action-bypass="true" disabled={busy} onClick={() => open({ kind: "workspace" })}>
          {tr("สร้าง Workspace", "Create workspace")}
        </Button>}
        {managed.length > 0 && <Button className="h-10 sm:h-[30px]" data-viewer-action-bypass="true" disabled={busy} onClick={() => open({ kind: "add" })}>
          <Plus aria-hidden />{tr("เพิ่มคนเข้าทีม", "Add a person")}
        </Button>}
      </div>
    </header>
    {workspaces && workspaces.items.length > 1 && <div className="w-full text-sm font-medium sm:w-72">
      <label htmlFor="workspace-picker">Workspace</label>
      <select id="workspace-picker" className={field} disabled={busy} value={workspaceId ?? ""} onChange={event => {
        setOverview(undefined);
        setSheet(undefined);
        setChannelFilter("");
        setError("");
        setStatus("");
        setWorkspaceId(Number(event.target.value));
      }}>
        {workspaces.items.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
      </select>
    </div>}
    {error && <p role="alert" className="m-0 text-sm text-danger">{error}</p>}
    {!workspaces && !error && <p role="status" className="text-sm text-fg-2">{tr("กำลังโหลด…", "Loading…")}</p>}
    {workspaces?.items.length === 0 && sheet?.kind !== "workspace" && <p className="rounded-xl border border-hairline bg-surface p-5 text-sm text-fg-2">
      {workspaces.canProvision ? tr("ยังไม่มี Workspace เริ่มจากสร้าง Workspace ให้เจ้าของร้าน", "No workspaces yet. Start by creating one for a shop owner.")
        : tr("คุณยังไม่ได้อยู่ในทีมของ Workspace ใด ติดต่อเจ้าของร้านเพื่อขอสิทธิ์", "You're not on any workspace team yet. Ask the shop owner for access.")}
    </p>}
    {(workspace || sheet?.kind === "workspace") && <div className={`grid grid-cols-[minmax(0,1fr)] items-start gap-4 ${sheet ? "xl:grid-cols-[minmax(0,1fr)_24rem]" : ""}`}>
      {workspace && <section aria-labelledby="team-heading" className="min-w-0 rounded-xl border border-hairline bg-surface">
        <div className="flex flex-wrap items-end justify-between gap-3 border-b border-hairline px-4 py-3">
          <div>
            <h2 id="team-heading" className="m-0 text-base font-semibold">{tr(`ทีมงานของ ${workspace.name}`, `${workspace.name} team`)}</h2>
            <details className="mt-1 text-sm">
              <summary className="cursor-pointer text-brand">{tr("ความหมายของแต่ละบทบาท", "What each role can do")}</summary>
              <dl className="mt-2 grid gap-x-4 gap-y-1 sm:grid-cols-[max-content_minmax(0,1fr)]">
                {(["owner", ...roles] as WorkspaceRole[]).map(role => <div key={role} className="contents">
                  <dt className="font-medium">{labels[role]}</dt><dd className="m-0 text-fg-2">{explanation[role]}</dd>
                </div>)}
              </dl>
            </details>
          </div>
          {channels.length > 1 && <label className="block w-full text-sm sm:w-64">{tr("แสดงเฉพาะคนในช่องทาง", "Show people in")}
            <select className={field} value={channelFilter} onChange={event => setChannelFilter(event.target.value)}>
              <option value="">{tr("ทุกช่องทาง", "All channels")}</option>
              {channels.map(channel => <option key={channel.id} value={channel.id}>{channel.name}</option>)}
            </select>
          </label>}
        </div>
        {status && <p role="status" className="m-0 border-b border-hairline bg-success/10 px-4 py-2 text-sm">{status}</p>}
        {!overview && !error && <p role="status" className="p-4 text-sm text-fg-2">{tr("กำลังโหลดทีมงาน…", "Loading your team…")}</p>}
        {overview && channels.length === 0 && <div className="space-y-2 p-4 text-sm">
          <p className="m-0 font-medium">{tr("ยังไม่มีช่องทางใน Workspace นี้", "This workspace has no channels yet.")}</p>
          <p className="m-0 text-fg-2">{owner ? tr("คนในทีมได้สิทธิ์เป็นรายช่องทาง จึงต้องสร้างช่องทางก่อน", "People get access per channel, so create a channel first.")
            : tr("รอให้เจ้าของ Workspace สร้างช่องทางก่อน", "Wait for the workspace owner to create a channel.")}</p>
          {owner && <Link className="inline-block font-medium text-brand underline underline-offset-2" href="/admin/convohub?view=channels">{tr("สร้างช่องทาง LINE ใน ConvoHub", "Create a LINE channel in ConvoHub")}</Link>}
        </div>}
        {overview && channels.length > 0 && <ul className="m-0 list-none! divide-y divide-hairline p-0!">{visible.map(person => {
          const pending = person.pending;
          const access = person.owner ? [] : Object.entries(person.access);
          return <li key={person.username} className="flex flex-wrap items-start justify-between gap-x-4 gap-y-2 px-4 py-3 text-sm">
            <div className="min-w-0 flex-1 space-y-1.5">
              <p className="m-0 break-words font-medium">{person.username}
                {pending && <span className="ms-2 rounded-full bg-warning/15 px-2 py-0.5 text-xs font-normal">
                  {tr("รอตอบรับคำเชิญ", "Invitation pending")} · {tr("หมดอายุ", "expires")} {new Date(pending.expiresAt).toLocaleString(locale, { dateStyle: "medium", timeStyle: "short" })}
                </span>}
              </p>
              {person.owner ? <p className="m-0 text-fg-2"><span className="me-2 inline-block rounded-md bg-brand/10 px-2 py-0.5 font-medium text-brand">{tr("ทุกช่องทาง · เจ้าของ Workspace", "Every channel · Workspace owner")}</span>
                {tr("เจ้าของมีสิทธิ์ทั้งหมดเสมอ", "The owner always has full access.")}</p>
                : <ul aria-label={tr(`ช่องทางที่ ${person.username} เข้าได้`, `Channels ${person.username} can access`)} className="m-0 flex list-none! flex-wrap gap-1.5 p-0!">
                  {(pending ? pending.invitations.map(row => [String(row.channelId), row.role] as const) : access).map(([id, role]) =>
                    <li key={id} className="rounded-md border border-hairline px-2 py-0.5">{channelName(Number(id))} · <span className="text-fg-2">{labels[role]}</span></li>)}
                </ul>}
            </div>
            {editable(person) && <Button variant="outline" size="sm" className="h-9 sm:h-7" disabled={busy} onClick={() => open({ kind: "edit", username: person.username })}>
              {tr("แก้ไขสิทธิ์", "Edit access")}
            </Button>}
            {pending && owner && <Button variant="ghost" size="sm" className="h-9 text-danger sm:h-7" disabled={busy} onClick={() => void cancelInvitation(person)}>
              {tr("ยกเลิกคำเชิญ", "Cancel invitation")}
            </Button>}
          </li>;
        })}</ul>}
        {overview && channels.length > 0 && managed.length > 0 && people.filter(person => !person.owner).length === 0 && <p className="m-0 border-t border-hairline px-4 py-3 text-sm text-fg-2">
          {tr("ยังไม่มีใครในทีม กด \"เพิ่มคนเข้าทีม\" เพื่อให้คนอื่นช่วยตอบแชต", "No one else is on the team yet. Use \"Add a person\" to bring in help.")}
        </p>}
      </section>}
      {sheet && <form aria-labelledby="sheet-heading" className="space-y-4 rounded-xl border border-hairline bg-surface p-4" onSubmit={save}>
        <div className="flex items-start justify-between gap-2">
          <h2 id="sheet-heading" ref={heading} tabIndex={-1} className="m-0 break-words text-base font-semibold outline-none">{sheetTitle}</h2>
          <Button type="button" size="icon" variant="ghost" aria-label={tr("ปิด", "Close")} disabled={busy} onClick={() => setSheet(undefined)}><X aria-hidden /></Button>
        </div>
        {inviteLink ? <div className="space-y-3 text-sm">
          <p role="status" className="m-0">{tr(`สร้างลิงก์เชิญ ${username.trim()} แล้ว ส่งลิงก์นี้ให้เขาเอง เขาจะตั้งรหัสผ่านและเข้าช่องทางที่เลือกได้ทันที`,
            `Invitation link for ${username.trim()} is ready. Send it to them; they set a password and get the selected channels right away.`)}</p>
          <label className="block">{tr("ลิงก์เชิญ · ใช้ได้ครั้งเดียวภายใน 24 ชั่วโมง", "Invitation link · works once within 24 hours")}
            <input className={field} value={inviteLink} readOnly onFocus={event => event.target.select()} />
          </label>
          <div className="flex flex-wrap gap-2">
            <Button type="button" onClick={async () => {
              try { await navigator.clipboard.writeText(inviteLink); setCopied(true); } catch { setSheetError(tr("เลือกและคัดลอกลิงก์จากช่องด้านบน", "Select and copy the link above.")); }
            }}>{copied ? tr("คัดลอกแล้ว", "Copied") : tr("คัดลอกลิงก์", "Copy link")}</Button>
            <Button type="button" variant="outline" onClick={() => setSheet(undefined)}>{tr("เสร็จแล้ว", "Done")}</Button>
          </div>
          {sheetError && <p role="alert" className="m-0 text-danger">{sheetError}</p>}
        </div> : <>
          <fieldset disabled={busy} className="mx-0 min-w-0 space-y-4 border-0 p-0">
            {sheet.kind === "workspace" && <>
              <label className="block text-sm">{tr("ชื่อ Workspace", "Workspace name")}
                <input className={field} value={workspaceName} onChange={event => setWorkspaceName(event.target.value)} maxLength={120} required />
              </label>
              <label className="block text-sm">{tr("ชื่อผู้ใช้ของเจ้าของ", "Owner's username")}
                <input className={field} value={ownerName} onChange={event => setOwnerName(event.target.value)} maxLength={255} required
                  list="owner-candidates" autoComplete="off" spellCheck={false} aria-describedby="owner-result" />
                <datalist id="owner-candidates">
                  {ownerRows.map(row => <option key={row.username} value={row.username} />)}
                </datalist>
                <span id="owner-result" role="status" className={`mt-1 block ${ownerQuery && !ownerSearching && candidates !== "failed" && !ownerMatch ? "text-danger" : ownerMatch ? "text-fg" : "text-fg-2"}`}>
                  {candidates === "failed" ? tr("โหลดรายชื่อบัญชีไม่สำเร็จ พิมพ์ชื่อผู้ใช้ให้ตรงทุกตัวอักษร", "Could not load accounts. Type the exact username.")
                    : ownerMatch ? (ownerMatch.workspaces
                      ? tr(`${ownerMatch.username} จะเป็นเจ้าของ Workspace นี้ (เป็นเจ้าของอยู่แล้ว ${ownerMatch.workspaces} แห่ง)`, `${ownerMatch.username} will own this workspace (already owns ${ownerMatch.workspaces}).`)
                      : tr(`${ownerMatch.username} จะเป็นเจ้าของ Workspace นี้`, `${ownerMatch.username} will own this workspace.`))
                    : ownerQuery && ownerSearching ? tr("กำลังค้นหาบัญชี…", "Searching accounts…")
                    : ownerQuery ? tr("ไม่พบบัญชีชื่อนี้ เลือกจากรายการที่ขึ้นมา", "No account has this username. Pick one from the list.")
                    : tr("พิมพ์เพื่อค้นหา แล้วเลือกบัญชีจากรายการ เจ้าของคือคนที่ login ด้วยชื่อนี้และจัดการ Workspace ได้ทั้งหมด",
                      "Type to search, then pick an account. The owner logs in with this username and manages the whole workspace.")}
                </span>
              </label>
            </>}
            {sheet.kind === "add" && <label className="block text-sm">{tr("ชื่อผู้ใช้ Servio ของเขา", "Their Servio username")}
              <input className={field} value={username} autoComplete="off" spellCheck={false} maxLength={255} required
                aria-describedby="lookup-result" onChange={event => {
                  const next = event.target.value.trim();
                  if (next !== username.trim()) setLookup(next ? "checking" : undefined);
                  setUsername(event.target.value);
                  // A new link replaces every open invitation for this name, so start from what they were already offered.
                  const invited = people.find(person => person.pending && person.username === next)?.pending;
                  if (invited && next !== username.trim()) setSelection(Object.fromEntries(invited.invitations.map(row => [row.channelId, row.role])));
                }} />
              <span id="lookup-result" role="status" className={`mt-1 block ${lookup === "existing" || invite ? "text-fg" : lookup === "checking" ? "text-fg-2" : "text-danger"}`}>
                {existingPerson ? <>{tr(`${existingPerson.username} อยู่ในทีมแล้ว`, `${existingPerson.username} is already on the team.`)}{" "}
                  {editable(existingPerson) && <button type="button" className="font-medium text-brand underline underline-offset-2" onClick={() => open({ kind: "edit", username: existingPerson.username })}>
                    {tr("แก้ไขสิทธิ์แทน", "Edit their access instead")}</button>}</>
                  : reinvite ? tr(`${username.trim()} ยังไม่ได้ตอบรับคำเชิญเดิม เลือกช่องทางเดิมไว้ให้แล้ว ลิงก์ใหม่จะใช้แทนลิงก์เดิม ช่องทางที่ไม่ได้เลือกจะไม่ได้สิทธิ์`,
                    `${username.trim()} hasn't accepted yet. Their channels are selected. The new link replaces the old one, and unselected channels are dropped.`)
                  : lookup ? lookupText[lookup] : <span className="text-fg-2">{tr("ถ้ายังไม่มีบัญชี ระบบจะสร้างลิงก์เชิญให้", "If they don't have an account yet, you'll get an invitation link.")}</span>}
              </span>
            </label>}
            {sheet.kind !== "workspace" && <fieldset className="mx-0 min-w-0 border-0 p-0">
              <legend className="mb-2 text-sm font-medium">{tr("ให้เข้าช่องทางไหนบ้าง", "Which channels can they use?")}</legend>
              <ul className="m-0 list-none! space-y-2 p-0!">{managed.map(channel => {
                const role = selection[channel.id];
                const locked = channel.role === "manager" && editingPerson?.access[channel.id] === "manager";
                return <li key={channel.id} className="rounded-lg border border-hairline p-3 text-sm">
                  <label className="flex min-h-6 items-center gap-2 font-medium">
                    <input type="checkbox" className="size-4 accent-[var(--color-brand)]" checked={role !== undefined} disabled={locked}
                      onChange={event => toggle(channel.id, event.target.checked)} />
                    <span className="min-w-0 break-words">{channel.name}{channel.webChat && <span className="font-normal text-fg-2"> · Web Chat</span>}</span>
                  </label>
                  {locked && <p className="m-0 mt-1 text-fg-2">{tr("เป็นผู้ดูแลช่องทางนี้ เฉพาะเจ้าของ Workspace ที่แก้ได้", "Manages this channel. Only the workspace owner can change that.")}</p>}
                  {role !== undefined && !locked && <div className="mt-2 ps-6">
                    <label className="block text-fg-2">{tr("บทบาท", "Role")}
                      <select className={field} value={role} onChange={event => {
                        const value = event.target.value;
                        if (isRole(value)) setSelection(current => ({ ...current, [channel.id]: value }));
                      }}>
                        {roles.filter(value => value !== "manager" || channel.role === "owner").map(value => <option key={value} value={value}>{labels[value]}</option>)}
                      </select>
                    </label>
                    <p className="m-0 mt-1 text-fg-2">{explanation[role]}</p>
                  </div>}
                </li>;
              })}</ul>
              {sheet.kind === "edit" && chosen === 0 && <p className="m-0 mt-2 text-sm text-danger">{tr("ไม่ได้เลือกช่องทางใดเลย บันทึกแล้วคนนี้จะออกจากทีม", "No channels selected. Saving removes this person from the team.")}</p>}
            </fieldset>}
          </fieldset>
          {sheetError && <p role="alert" className="m-0 text-sm text-danger">{sheetError}</p>}
          <div className="flex flex-wrap gap-2">
            <Button type="submit" data-viewer-action-bypass="true" disabled={busy || (sheet.kind === "workspace" ? !ownerReady : !ready)}>{submitLabel}</Button>
            <Button type="button" variant="outline" disabled={busy} onClick={() => setSheet(undefined)}>{tr("ยกเลิก", "Cancel")}</Button>
          </div>
        </>}
      </form>}
    </div>}
  </div>;
}
