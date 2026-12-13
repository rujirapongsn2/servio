"use client";

import { useEffect, useState } from "react";
import { Button } from "@/components/ui/Button";
import { workflowRequest } from "@/lib/team-workflow";
import {
  dropExcluded, parseSourceOptions, parseSourcePreview, parseSourceRooms, selectionKinds, selectionOfKind, selectionReady,
  sourceChannelTypes, toggleAccount, toggleChannelType, toggleRoom, withMembership,
  type ExclusionReason, type Membership, type PublishBlocker, type SelectionKind, type SourceChannelType, type SourceOptions,
  type SourcePreview, type SourceSelection,
} from "./model";

type Translate = (th: string, en: string) => string;
export type PreviewState =
  | { key: string; status: "loading" }
  | { key: string; status: "ready"; preview: SourcePreview }
  | { key: string; status: "failed"; message: string; retry: () => void };

const control = "min-w-0 rounded-lg border border-border bg-surface px-3 py-2 text-sm";
const badge = "shrink-0 rounded bg-muted px-1.5 py-0.5 text-[11px] font-medium text-fg-2";
// globals.css styles every ul outside the utility layer, so list resets must be inline.
const plain = { listStyle: "none", paddingLeft: 0 } as const;

function counted(value: number, one: string, many: string) {
  return `${value.toLocaleString()} ${value === 1 ? one : many}`;
}

function totalsCopy(totals: { accounts?: number; rooms: number; messages: number }, tr: Translate) {
  const th = [totals.accounts !== undefined ? `${totals.accounts.toLocaleString()} บัญชี` : null,
    `${totals.rooms.toLocaleString()} ห้อง`, `${totals.messages.toLocaleString()} ข้อความ`];
  const en = [totals.accounts !== undefined ? counted(totals.accounts, "account", "accounts") : null,
    counted(totals.rooms, "conversation", "conversations"), counted(totals.messages, "message", "messages")];
  return tr(th.filter(Boolean).join(" · "), en.filter(Boolean).join(" · "));
}

/** The preview of exactly this selection, fetched again whenever it changes. Null while the selection is unfinished. */
export function useSourcePreview(workspaceId: number | undefined, selection: SourceSelection | null): PreviewState | null {
  const key = workspaceId && selection && selectionReady(selection) ? JSON.stringify(selection) : null;
  const [state, setState] = useState<PreviewState | null>(null);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (key === null) return;
    const abort = new AbortController();
    const timer = window.setTimeout(() => {
      workflowRequest(`/workspaces/${workspaceId}/sources/preview`, {
        method: "POST", body: JSON.stringify({ selection: JSON.parse(key) }), signal: abort.signal,
      }).then(parseSourcePreview).then(preview => setState({ key, status: "ready", preview }))
        .catch((error: unknown) => {
          if (!abort.signal.aborted) setState({ key, status: "failed", message: error instanceof Error ? error.message : "",
            retry: () => { setState(null); setAttempt(value => value + 1); } });
        });
    }, 250);
    return () => { window.clearTimeout(timer); abort.abort(); };
  }, [key, workspaceId, attempt]);
  if (key === null) return null;
  return state?.key === key ? state : { key, status: "loading" };
}

export function channelTypeName(type: SourceChannelType, tr: Translate) {
  switch (type) {
    case "line": return "LINE";
    case "whatsapp": return "WhatsApp";
    case "web_chat": return tr("แชทบนเว็บ", "Web Chat");
  }
}

function kindCopy(kind: SelectionKind, tr: Translate): [string, string] {
  switch (kind) {
    case "workspace": return [tr("ทั้ง Workspace", "Whole Workspace"), tr("ทุกบัญชีที่คุณดูแลใน Workspace นี้", "Every account you manage in this Workspace")];
    case "channel_types": return [tr("ตามชนิดช่องทาง", "By channel type"), tr("เช่น ทุกบัญชี LINE หรือทุกหมายเลข WhatsApp", "For example every LINE account or every WhatsApp number")];
    case "account_group": return [tr("บัญชี WhatsApp Business", "WhatsApp Business account"), tr("ทุกหมายเลขในบัญชีเดียวกัน", "Every number in one business account")];
    case "accounts": return [tr("เลือกบัญชี", "Specific accounts"), tr("บัญชีที่คุณติ๊กเลือกเท่านั้น", "Only the accounts you tick")];
    case "rooms": return [tr("เลือกห้องสนทนา", "Specific conversations"), tr("เฉพาะห้องที่คุณเลือก", "Only the conversations you pick")];
  }
}

function membershipCopy(membership: Membership, tr: Translate): [string, string] {
  return membership === "static"
    ? [tr("รายชื่อคงที่", "Fixed list"), tr(
      "อ่านเฉพาะบัญชีที่แสดงในตัวอย่างตอนบันทึก บัญชีที่เพิ่มทีหลังจะไม่ถูกอ่านจนกว่าคุณจะบันทึกใหม่",
      "Reads only the accounts shown in the preview when you save. Accounts added later are not read until you save again.")]
    : [tr("รวมบัญชีที่เพิ่มทีหลัง", "Include accounts added later"), tr(
      "ตรวจเงื่อนไขใหม่ทุกครั้งที่รัน บัญชีใหม่ที่ตรงเงื่อนไขจะถูกอ่านด้วยโดยไม่ต้องแก้ workflow",
      "Checks the rule again at every run, so new matching accounts are read without editing the workflow.")];
}

function reasonCopy(reason: ExclusionReason, tr: Translate) {
  switch (reason) {
    case "no_permission": return tr("คุณไม่มีสิทธิ์ดูแลบัญชีนี้แล้ว", "You no longer manage this account.");
    case "inactive": return tr("บัญชีนี้ถูกปิด หยุดใช้ หรือถอดออกแล้ว", "This account is paused, disconnected or removed.");
    case "not_found": return tr("ไม่พบใน Workspace นี้แล้ว", "It is no longer in this Workspace.");
    case "room_not_found": return tr("ไม่พบห้องนี้ในบัญชีแล้ว", "This conversation no longer exists in the account.");
  }
}

export function publishBlockerCopy(blocker: PublishBlocker | "loading" | "failed", tr: Translate) {
  switch (blocker) {
    case "incomplete": return tr("เลือกสิ่งที่ Source จะอ่านให้ครบก่อนบันทึก", "Finish choosing what the Source reads before saving.");
    case "loading": return tr("รอตัวอย่าง Source โหลดเสร็จก่อนบันทึก", "Wait for the Source preview before saving.");
    case "failed": return tr("โหลดตัวอย่าง Source ไม่สำเร็จ จึงยังบันทึกไม่ได้", "The Source preview could not load, so the workflow cannot be saved yet.");
    case "empty": return tr("Source นี้ยังไม่มีบัญชีที่คุณอ่านได้", "This Source matches no account you can read.");
    case "partial": return tr("Source อ่านได้ไม่ครบ แก้รายการที่ถูกตัดออกก่อนบันทึก", "Some selected items cannot be read. Fix the excluded items before saving.");
  }
}

function roomLabel(room: { id: number; name: string | null }, type: SourceChannelType | undefined, tr: Translate) {
  return room.name || (type === "web_chat" ? tr(`แชท #${room.id}`, `Chat #${room.id}`) : `#${room.id}`);
}

function RoomPicker({ selection, onChange, options, preview, workspaceId, tr }: {
  selection: Extract<SourceSelection, { kind: "rooms" }>; onChange: (selection: SourceSelection) => void;
  options: SourceOptions; preview: SourcePreview | null; workspaceId: number; tr: Translate;
}) {
  // Start on a saved room's account the user can still read, so the select and the loaded rooms agree.
  const [accountId, setAccountId] = useState<number | null>(
    selection.rooms.find(room => options.accounts.some(item => item.id === room.channel_id))?.channel_id
      ?? options.accounts[0]?.id ?? null);
  const [page, setPage] = useState<{ accountId: number; items: ReturnType<typeof parseSourceRooms>["items"]; next: number | null } | null>(null);
  const [failed, setFailed] = useState(false);
  const [loading, setLoading] = useState(false);
  const account = options.accounts.find(item => item.id === accountId);
  const rooms = page?.accountId === accountId ? page.items : [];
  const path = `/workspaces/${workspaceId}/sources/accounts/${accountId}/rooms`;

  useEffect(() => {
    if (accountId === null) return;
    const abort = new AbortController();
    workflowRequest(`${path}?after=0`, { signal: abort.signal }).then(parseSourceRooms)
      .then(result => { setPage({ accountId, ...result }); setFailed(false); })
      .catch(() => { if (!abort.signal.aborted) setFailed(true); });
    return () => abort.abort();
  }, [accountId, path]);

  async function more() {
    if (accountId === null || !page?.next) return;
    setLoading(true);
    try {
      const result = parseSourceRooms(await workflowRequest(`${path}?after=${page.next}`));
      // A page that arrives after the user switched account belongs to the old account and is dropped.
      setPage(current => current?.accountId === accountId
        ? { accountId, items: [...current.items, ...result.items], next: result.next } : current);
    } catch {
      setFailed(true);
    } finally {
      setLoading(false);
    }
  }

  const known = new Map(preview?.accounts.flatMap(item => (item.selectedRooms ?? []).map(room => [`${item.id}:${room.id}`, room.name] as const)));
  const accountName = (channelId: number) => options.accounts.find(item => item.id === channelId);
  const chosen = (roomId: number) => accountId !== null && selection.rooms.some(room => room.channel_id === accountId && room.room_id === roomId);
  return <div className="grid gap-2">
    <label className="grid gap-1">{tr("บัญชี", "Account")}
      <select className={control} value={accountId ?? ""} onChange={event => setAccountId(Number(event.target.value) || null)}>
        {options.accounts.map(item => <option key={item.id} value={item.id}>{channelTypeName(item.type, tr)} · {item.name}</option>)}
      </select>
    </label>
    {failed && <p role="alert" className="text-danger">{tr("โหลดห้องสนทนาไม่สำเร็จ", "Could not load conversations.")}</p>}
    {accountId !== null && page?.accountId !== accountId && !failed && <p role="status" className="text-fg-2">{tr("กำลังโหลด", "Loading…")}</p>}
    {page?.accountId === accountId && !rooms.length && <p className="text-fg-2">{tr("บัญชีนี้ยังไม่มีห้องสนทนา", "This account has no conversations yet.")}</p>}
    {!!rooms.length && <ul aria-label={tr("ห้องสนทนาในบัญชี", "Conversations in the account")} style={{ ...plain, paddingLeft: "0.5rem" }} className="grid max-h-48 gap-1 overflow-y-auto rounded-lg border border-border p-2">
      {rooms.map(room => <li key={room.id}><label className="flex items-center gap-2">
        <input type="checkbox" checked={chosen(room.id)} onChange={() => accountId !== null && onChange(toggleRoom(selection, accountId, room.id))} />
        <span className="min-w-0 break-words">{roomLabel(room, account?.type, tr)}</span>
        {room.kind && <span className={badge}>{room.kind === "group" ? tr("กลุ่ม", "Group") : tr("ส่วนตัว", "Direct")}</span>}
      </label></li>)}
    </ul>}
    {page?.accountId === accountId && page.next && <Button variant="outline" size="sm" disabled={loading} onClick={() => void more()}>{tr("โหลดห้องเพิ่ม", "Load more conversations")}</Button>}
    <p className="font-medium">{tr(`ห้องที่เลือก (${selection.rooms.length})`, `Selected conversations (${selection.rooms.length})`)}</p>
    {!selection.rooms.length && <p className="text-fg-2">{tr("ยังไม่ได้เลือกห้อง", "No conversation selected yet.")}</p>}
    {!!selection.rooms.length && <ul style={plain} className="flex flex-wrap gap-1">
      {selection.rooms.map(room => {
        const owner = accountName(room.channel_id);
        const name = known.get(`${room.channel_id}:${room.room_id}`) ?? rooms.find(item => accountId === room.channel_id && item.id === room.room_id)?.name ?? null;
        return <li key={`${room.channel_id}:${room.room_id}`} className="flex items-center gap-1 rounded-full border border-border py-0.5 pl-2 pr-1 text-xs">
          <span>{owner ? `${owner.name} · ` : ""}{roomLabel({ id: room.room_id, name }, owner?.type, tr)}</span>
          <button type="button" className="rounded-full px-1 text-fg-2 hover:bg-hover" aria-label={tr("เอาห้องนี้ออก", "Remove conversation")}
            onClick={() => onChange(toggleRoom(selection, room.channel_id, room.room_id))}>×</button>
        </li>;
      })}
    </ul>}
  </div>;
}

export function SourcePreviewView({ state, selection, onChange, tr }: {
  state: PreviewState | null; selection: SourceSelection; onChange: (selection: SourceSelection) => void; tr: Translate;
}) {
  if (state === null) return <p className="text-fg-2">{tr("เลือกให้ครบเพื่อดูตัวอย่างสิ่งที่จะอ่าน", "Finish the selection to preview what will be read.")}</p>;
  if (state.status === "loading") return <p role="status" className="text-fg-2">{tr("กำลังโหลดตัวอย่าง", "Loading preview…")}</p>;
  if (state.status === "failed") return <div role="alert" className="grid gap-2 text-danger">
    <p>{publishBlockerCopy("failed", tr)} {state.message}</p>
    <Button type="button" size="sm" variant="outline" className="justify-self-start" onClick={state.retry}>{tr("ลองอีกครั้ง", "Try again")}</Button>
  </div>;
  const { preview } = state;
  const fix = dropExcluded(selection, preview);
  const fixed = "membership" in selection && selection.membership === "static";
  return <section aria-label={tr("ตัวอย่างสิ่งที่จะอ่าน", "Preview of what will be read")} className="grid gap-2 rounded-lg border border-border p-3">
    <div className="flex flex-wrap items-baseline justify-between gap-1">
      <p className="font-medium">{tr("ตัวอย่างก่อนบันทึก", "Preview before saving")}</p>
      <p data-testid="source-preview-totals" className="text-xs text-fg-2">
        {totalsCopy(preview.totals, tr)}
      </p>
    </div>
    {!preview.complete && <div role="alert" className="rounded-md bg-amber-50 px-2.5 py-2 text-xs text-amber-900 dark:bg-amber-950/40 dark:text-amber-200">
      <p className="font-medium">{tr("อ่านได้ไม่ครบ", "Partial")}</p>
      <p>{tr(`อ่านได้ ${preview.accounts.length} บัญชี แต่มี ${preview.excluded.length} รายการที่อ่านไม่ได้ จึงยังบันทึกไม่ได้`,
        `${counted(preview.accounts.length, "account", "accounts")} can be read, but ${counted(preview.excluded.length, "selected item", "selected items")} cannot, so the workflow cannot be saved yet.`)}</p>
      {fix && <Button className="mt-2" size="xs" variant="outline" onClick={() => onChange(fix)}>
        {"membership" in selection ? tr("ใช้บัญชีที่อ่านได้ตอนนี้แทน", "Use the accounts readable now") : tr("เอารายการที่อ่านไม่ได้ออก", "Remove the unreadable items")}
      </Button>}
    </div>}
    {preview.complete && !preview.accounts.length && <p role="alert" className="text-xs text-amber-800 dark:text-amber-300">{publishBlockerCopy("empty", tr)}</p>}
    {!!preview.accounts.length && <ul style={plain} className="grid gap-1.5">
      {preview.accounts.map(account => <li key={account.id} className="grid gap-0.5">
        <span className="flex min-w-0 items-center gap-1.5"><span className={badge}>{channelTypeName(account.type, tr)}</span>
          <span className="min-w-0 break-words">{account.name}</span></span>
        <span className="text-xs text-fg-2">{totalsCopy(account, tr)}</span>
        {account.selectedRooms && <span className="text-xs text-fg-2">{tr("ห้องที่เลือก: ", "Selected: ")}
          {account.selectedRooms.map(room => roomLabel(room, account.type, tr)).join(", ")}</span>}
      </li>)}
    </ul>}
    {!!preview.excluded.length && <div className="grid gap-1 border-t border-border pt-2">
      <p className="font-medium">{tr("ถูกตัดออก", "Excluded")}</p>
      <ul style={plain} className="grid gap-1">
        {preview.excluded.map((item, index) => <li key={index} className="text-xs">
          <span className="font-medium">{item.name ?? (item.channelId === null
            ? tr("บัญชี WhatsApp Business ที่เลือก", "The selected WhatsApp Business account")
            : tr(`บัญชี #${item.channelId}`, `Account #${item.channelId}`))}{item.roomId !== null ? ` · ${roomLabel({ id: item.roomId, name: null }, item.type ?? undefined, tr)}` : ""}</span>
          {" "}<span className="text-fg-2">{reasonCopy(item.reason, tr)}</span>
        </li>)}
      </ul>
    </div>}
    <p className="text-xs text-fg-2">
      {fixed ? (preview.pinned && "membership" in selection && selection.pinned
        ? tr("รายชื่อคงที่ที่บันทึกไว้", "The saved fixed list.")
        : tr("บันทึกแล้วจะตรึงรายชื่อนี้ไว้", "Saving fixes this list."))
        : "membership" in selection ? tr("บัญชีใหม่ที่ตรงเงื่อนไขจะถูกอ่านด้วย", "New matching accounts will be read too.") : null}
      {" "}{tr("จำนวนข้อความนับทุกข้อความที่เก็บไว้ ช่วงเวลาจะกรองในขั้นย้อนหลัง", "Counts every stored message; the Lookback step filters by time.")}
    </p>
  </section>;
}

export function WorkspaceSourcePicker({ selection, onChange, workspaceId, preview, tr }: {
  selection: SourceSelection; onChange: (selection: SourceSelection) => void; workspaceId: number; preview: PreviewState | null; tr: Translate;
}) {
  const [options, setOptions] = useState<SourceOptions | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const abort = new AbortController();
    workflowRequest(`/workspaces/${workspaceId}/sources/options`, { signal: abort.signal }).then(parseSourceOptions)
      .then(setOptions).catch(() => { if (!abort.signal.aborted) setFailed(true); });
    return () => abort.abort();
  }, [workspaceId]);

  if (failed) return <p role="alert" className="text-danger">{tr("โหลดรายการบัญชีไม่สำเร็จ", "Could not load the accounts you can read.")}</p>;
  if (!options) return <p role="status" className="text-fg-2">{tr("กำลังโหลด", "Loading…")}</p>;
  const ready = preview?.status === "ready" ? preview.preview : null;
  return <>
    <fieldset className="grid gap-1.5">
      <legend className="mb-1 font-medium">{tr("อ่านจาก", "Read from")}</legend>
      {selectionKinds.map(kind => {
        const [label, hint] = kindCopy(kind, tr);
        const unavailable = kind === "account_group" ? !options.groups.length : kind !== "workspace" && !options.accounts.length;
        return <label key={kind} className="flex items-start gap-2">
          <input className="mt-1" type="radio" name="source-kind" value={kind} checked={selection.kind === kind} disabled={unavailable}
            onChange={() => onChange(selectionOfKind(kind, selection, options))} />
          <span className={unavailable ? "opacity-50" : undefined}>{label}<span className="block text-xs text-fg-2">
            {unavailable && kind === "account_group" ? tr("ยังไม่มีบัญชี WhatsApp Business ที่คุณดูแล", "No WhatsApp Business account you manage yet") : hint}
          </span></span>
        </label>;
      })}
    </fieldset>

    {selection.kind === "channel_types" && <fieldset className="grid gap-1.5">
      <legend className="mb-1 font-medium">{tr("ชนิดช่องทาง", "Channel types")}</legend>
      {sourceChannelTypes.map(type => <label key={type} className="flex items-center gap-2">
        <input type="checkbox" checked={selection.channel_types.includes(type)} onChange={() => onChange(toggleChannelType(selection, type))} />
        {channelTypeName(type, tr)}
        <span className="text-xs text-fg-2">{tr(`${options.accounts.filter(item => item.type === type).length} บัญชีตอนนี้`,
          `${options.accounts.filter(item => item.type === type).length} now`)}</span>
      </label>)}
    </fieldset>}

    {selection.kind === "account_group" && <label className="grid gap-1">{tr("บัญชี WhatsApp Business", "WhatsApp Business account")}
      <select className={control} value={selection.group_id || ""} onChange={event => onChange({ ...selection, group_id: Number(event.target.value), pinned: null })}>
        {!options.groups.some(group => group.id === selection.group_id) && <option value={selection.group_id || ""}>{tr("บัญชีที่บันทึกไว้", "Saved account")}</option>}
        {options.groups.map(group => <option key={group.id} value={group.id}>
          {group.name} ({tr(`${options.accounts.filter(item => item.groupId === group.id).length} หมายเลข`, counted(options.accounts.filter(item => item.groupId === group.id).length, "number", "numbers"))})
        </option>)}
      </select>
    </label>}

    {selection.kind === "accounts" && <fieldset className="grid gap-1.5">
      <legend className="mb-1 font-medium">{tr("บัญชีที่จะอ่าน", "Accounts to read")}</legend>
      {options.accounts.map(account => <label key={account.id} className="flex items-center gap-2">
        <input type="checkbox" checked={selection.channel_ids.includes(account.id)} onChange={() => onChange(toggleAccount(selection, account.id))} />
        <span className={badge}>{channelTypeName(account.type, tr)}</span><span className="min-w-0 break-words">{account.name}</span>
      </label>)}
      {selection.channel_ids.filter(channelId => !options.accounts.some(item => item.id === channelId)).map(channelId => <label key={channelId} className="flex items-center gap-2">
        <input type="checkbox" checked onChange={() => onChange(toggleAccount(selection, channelId))} />
        <span className="text-fg-2">{tr(`บัญชีที่บันทึกไว้ #${channelId}`, `Saved account #${channelId}`)}</span>
      </label>)}
    </fieldset>}

    {selection.kind === "rooms" && <RoomPicker selection={selection} onChange={onChange} options={options} preview={ready} workspaceId={workspaceId} tr={tr} />}

    {"membership" in selection && <fieldset className="grid gap-1.5">
      <legend className="mb-1 font-medium">{tr("เมื่อมีบัญชีเพิ่มทีหลัง", "When accounts are added later")}</legend>
      {(["static", "include_new"] as const).map(membership => {
        const [label, hint] = membershipCopy(membership, tr);
        return <label key={membership} className="flex items-start gap-2">
          <input className="mt-1" type="radio" name="source-membership" value={membership} checked={selection.membership === membership}
            onChange={() => onChange(withMembership(selection, membership))} />
          <span>{label}<span className="block text-xs text-fg-2">{hint}</span></span>
        </label>;
      })}
    </fieldset>}

    <SourcePreviewView state={preview} selection={selection} onChange={onChange} tr={tr} />
  </>;
}
