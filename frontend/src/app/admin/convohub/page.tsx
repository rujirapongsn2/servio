"use client";

import { useCallback, useEffect, useId, useRef, useState, type FormEvent } from "react";
import Image from "next/image";
import { ArrowLeft, Inbox, LockKeyhole, MessageCircle, PanelTop, Radio, RefreshCw, Send, Smile, Sparkles, Sticker, X } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { ProductCarousel } from "@/components/ProductCarousel";
import { useAdminLocale } from "@/lib/admin-locale";
import { useTeam } from "@/lib/team-context";
import { ChannelRegistry } from "./ChannelRegistry";
import { getWebsocketBaseUrl } from "@/lib/api";
import { workflowRequest } from "@/lib/team-workflow";
import { isRow, parseChannels, parseConversation, parseQueue } from "@/lib/convohub-inbox";
import { findServioSticker, SERVIO_STICKERS, ServioSticker } from "@/components/messages/ServioSticker";
import { LineAttachmentCard, LineAttachmentLibrary, type AttachmentTarget } from "./LineAttachments";
import ConversationImage from "./ConversationImage";
import { InboxAssistant } from "./InboxAssistant";
import { InboxNotes } from "./InboxNotes";
import { ResponderBadge, ResponderSummary } from "./ResponderBadge";
import { LineChatAvatar, LineMessageSender } from "./LineChatAvatar";
import { UnifiedInbox } from "./UnifiedInbox";

type Channel = ReturnType<typeof parseChannels>[number];
type Queue = ReturnType<typeof parseQueue>;
type Conversation = ReturnType<typeof parseConversation>;
type ChatTarget = { threadId: number; messageId?: number };
const assistantKey = "convohub-assistant-open";

function lineAiReply(sender: string | null, registryLine: boolean) {
  return registryLine ? sender === null || sender === "AI" : sender !== "Admin (Manual Mode)";
}
const EMOJIS = ["😊", "😁", "😂", "🥰", "🙏", "👍", "👌", "🎉", "💚", "❤️", "🤔", "😢"];

const channelLabels = { web_widget: "Web Chat · Bubble", line: "LINE", facebook: "Facebook Messenger" };

function ChannelIcons({ type }: { type: Channel["type"] }) {
  if (type === "web_widget") {
    return <span className="flex shrink-0 items-center gap-0.5" aria-hidden>
      <span className="grid size-6 place-items-center rounded-md bg-sky-100 text-sky-800" title="Web Chat"><PanelTop size={15} /></span>
      <span className="grid size-6 place-items-center rounded-md bg-violet-100 text-violet-800" title="Bubble"><MessageCircle size={15} /></span>
    </span>;
  }
  return <Image className="mx-3 shrink-0" width={26} height={26} unoptimized
    src={type === "line" ? "/icons8-line-48.png" : "/icons8-facebook-messenger-48.png"} alt="" />;
}

function ChannelIdentity({ channel }: { channel: Channel }) {
  const { locale } = useAdminLocale();
  const th = locale === "th";
  return <>
    <ChannelIcons type={channel.type} />
    <span className="min-w-0 flex-1">
      <span className="block truncate text-sm font-medium" title={channel.name}>{channel.name}</span>
      <span className="block text-xs text-fg-2">{channelLabels[channel.type]}
        {!channel.active && (th ? " · ปิดใช้งาน" : " · Inactive")}
      </span>
      {!channel.inboxAvailable && <span className="block text-xs text-fg-2">
        {th ? "ยังไม่รองรับใน Inbox" : "Inbox unavailable"}
      </span>}
    </span>
  </>;
}

function useLiveInbox(teamId: number) {
  const [online, setOnline] = useState(false);
  const [revision, setRevision] = useState(0);
  const [counts, setCounts] = useState<Map<number, number>>(() => new Map());
  useEffect(() => {
    let socket: WebSocket;
    let reconnect: ReturnType<typeof setTimeout> | undefined;
    let debounce: ReturnType<typeof setTimeout> | undefined;
    let stopped = false;
    const changed = () => {
      if (!debounce) debounce = setTimeout(() => {
        debounce = undefined;
        setRevision(value => value + 1);
      }, 250);
    };
    const connect = () => {
      const token = localStorage.getItem("adminToken");
      if (!token || stopped) return;
      const params = new URLSearchParams({ team_agent_id: String(teamId), token });
      socket = new WebSocket(`${getWebsocketBaseUrl()}/admin/monitor?${params}`);
      socket.onmessage = event => {
        try {
          const data: unknown = JSON.parse(event.data);
          if (isRow(data) && data.type === "sessions_list") {
            const active = new Map<number, number>();
            if (Array.isArray(data.sessions)) for (const session of data.sessions) {
              if (isRow(session) && session.channel_type === "web_widget" && typeof session.api_key_id === "number") {
                active.set(session.api_key_id, (active.get(session.api_key_id) ?? 0) + 1);
              }
            }
            setCounts(active);
            setOnline(true);
            changed();
          }
        } catch { /* Ignore frames outside the monitor protocol. */ }
      };
      socket.onclose = event => {
        if (stopped) return;
        setOnline(false);
        if (event.code !== 1008) reconnect = setTimeout(connect, 2500);
      };
    };
    connect();
    const reconcile = setInterval(changed, 10000);
    return () => {
      stopped = true;
      socket?.close();
      clearTimeout(reconnect);
      clearTimeout(debounce);
      clearInterval(reconcile);
    };
  }, [teamId]);
  return { online, revision, counts };
}

function useLatest<T>(path: string, parse: (value: unknown) => T, revision: number) {
  const [data, setData] = useState<T | null>(null);
  const [failed, setFailed] = useState(false);
  const pending = useRef<AbortController | null>(null);
  const refresh = useCallback(async () => {
    pending.current?.abort();
    const controller = new AbortController();
    pending.current = controller;
    try {
      const value = parse(await workflowRequest(path, { signal: controller.signal }));
      if (!controller.signal.aborted) {
        setData(value);
        setFailed(false);
      }
    } catch {
      if (!controller.signal.aborted) setFailed(true);
    }
  }, [parse, path]);
  useEffect(() => () => pending.current?.abort(), []);
  useEffect(() => { void refresh(); }, [refresh, revision]);
  return { data, failed, refresh };
}

function timestamp(value: string, locale: string) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "" : date.toLocaleString(locale, { dateStyle: "short", timeStyle: "short" });
}

function roomType(kind: "user" | "group" | null | undefined, thai: boolean) {
  if (kind === "group") return thai ? "กลุ่ม LINE" : "LINE group";
  if (kind === "user") return thai ? "แชตส่วนตัว" : "Direct chat";
  return null;
}

function Chat({ path, id, revision, line, standalone, mobileChat, onBack, onRead, anchor, onLatest, platform, assistant }: {
  path: string; id: number; revision: number; line: boolean; standalone: boolean; mobileChat: boolean;
  onBack: () => void; onRead: (id: number) => void; anchor?: number; onLatest?: () => void; platform?: string;
  assistant?: { open: boolean; setOpen: (open: boolean) => void };
}) {
  const { locale } = useAdminLocale();
  const th = locale === "th";
  const { data, failed, refresh } = useLatest(anchor ? `${path}?anchor=${anchor}` : path, parseConversation, revision);
  const [text, setText] = useState("");
  const [notes, setNotes] = useState(false);
  const assistantId = useId();
  const [picker, setPicker] = useState<"emoji" | "sticker" | null>(null);
  const [draftSticker, setDraftSticker] = useState<(typeof SERVIO_STICKERS)[number] | null>(null);
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState("");
  const [older, setOlder] = useState<Conversation["messages"]>([]);
  const [olderCursor, setOlderCursor] = useState<number | null | undefined>(undefined);
  const messagesBox = useRef<HTMLDivElement>(null);
  const timeline = useRef<HTMLDivElement>(null);
  const composer = useRef<HTMLTextAreaElement>(null);
  const focusAfterTakeover = useRef(false);
  const pendingLineReply = useRef<{ id: string; text: string } | null>(null);
  const follow = useRef(true);
  const latestId = data?.messages.at(-1)?.id;
  const markedThrough = useRef(0);
  useEffect(() => {
    if (anchor && latestId === anchor) document.getElementById(`line-message-${anchor}`)?.scrollIntoView({ block: "center" });
  }, [anchor, latestId]);
  useEffect(() => {
    if (!standalone || failed || !latestId) return;
    const mark = () => {
      const element = messagesBox.current;
      if (document.hidden || !element?.getClientRects().length || markedThrough.current >= latestId) return;
      markedThrough.current = latestId;
      void workflowRequest(path + "/read", { method: "PUT", body: JSON.stringify({ message_id: latestId }) })
        .then(() => onRead(id))
        .catch(() => { if (markedThrough.current === latestId) markedThrough.current = 0; });
    };
    mark();
    document.addEventListener("visibilitychange", mark);
    window.addEventListener("resize", mark);
    return () => {
      document.removeEventListener("visibilitychange", mark);
      window.removeEventListener("resize", mark);
    };
  }, [failed, id, latestId, mobileChat, onRead, path, revision, standalone]);
  useEffect(() => {
    if (follow.current && messagesBox.current) messagesBox.current.scrollTop = messagesBox.current.scrollHeight;
  }, [latestId]);
  useEffect(() => {
    const content = timeline.current;
    if (!content || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => {
      const box = messagesBox.current;
      if (follow.current && box) box.scrollTop = box.scrollHeight;
    });
    observer.observe(content);
    return () => observer.disconnect();
  }, []);
  const reply = data?.canReply === true;
  useEffect(() => {
    if (!reply || busy || !focusAfterTakeover.current) return;
    focusAfterTakeover.current = false;
    composer.current?.focus();
  }, [reply, busy]);
  const canEnableAi = standalone && data?.canEnableAi === true;
  const canOperate = data?.canOperate === true;
  const canTakeOver = canOperate && (data.mode === "AI" || (data.mode === "MANUAL" && !data.operator));
  const cursor = olderCursor === undefined ? data?.before : olderCursor;
  const seen = new Set(data?.messages.map(message => message.id));
  const messages = [...older.filter(message => !seen.has(message.id)), ...(data?.messages ?? [])];

  async function action(kind: "mode" | "ai" | "reply" | "release") {
    if (busy || (kind === "reply" && (!reply || (!text.trim() && !draftSticker)))) return;
    setBusy(true);
    setActionError("");
    try {
      const content = draftSticker?.text ?? text;
      if (line && kind === "reply" && pendingLineReply.current?.text !== content) {
        pendingLineReply.current = { id: crypto.randomUUID(), text: content };
      }
      const modeChange = kind === "mode" || kind === "ai";
      const result = await workflowRequest(path + (modeChange ? "/mode" : kind === "release" ? "/operator" : "/replies"), {
        method: modeChange ? "PUT" : kind === "release" ? "DELETE" : "POST",
        body: kind === "release" ? undefined : JSON.stringify(modeChange ? { mode: kind === "ai" || (!standalone && reply) ? "AI" : "MANUAL" } :
          { text: content, ...(line && { request_id: pendingLineReply.current?.id }) }),
      });
      if (kind === "reply") {
        if (line) {
          if (!isRow(result) || !["accepted", "failed", "unconfirmed", "sending"].includes(String(result.status))) {
            throw new Error("Invalid LINE delivery status");
          }
          if (result.status !== "sending") pendingLineReply.current = null;
          if (result.status === "failed") setActionError(th ? "LINE ปฏิเสธข้อความ ตรวจสอบก่อนส่งใหม่" : "LINE rejected this message.");
          if (result.status === "unconfirmed" || result.status === "sending") {
            setActionError(th ? "ยังยืนยันการส่งไม่ได้ โปรดตรวจสถานะในแชตก่อนส่งอีกครั้ง" : "Delivery is unconfirmed. Check the chat before sending again.");
          }
        }
        if (draftSticker) setDraftSticker(null);
        else setText("");
        setPicker(null);
        follow.current = true;
      }
      await refresh();
    } catch (error) {
      if (kind === "mode") focusAfterTakeover.current = false;
      const detail = error instanceof Error ? error.message : "";
      setActionError(kind === "reply"
        ? (th ? "ยืนยันการส่งไม่ได้ ตรวจประวัติก่อนส่งอีกครั้ง" : "Delivery unconfirmed. Check the chat before sending again.")
        : detail === "A reply is in progress. Try again in a moment."
          ? (th ? "กำลังตอบข้อความ กรุณาลองอีกครั้งเมื่อส่งเสร็จ" : detail)
          : (th ? "เปลี่ยนโหมดไม่ได้ สถานะหรือผู้รับผิดชอบอาจเปลี่ยนแล้ว" : "Could not change mode. The conversation may have changed."));
      await refresh();
    } finally {
      setBusy(false);
    }
  }

  function insertEmoji(emoji: string) {
    const start = composer.current?.selectionStart ?? text.length;
    const end = composer.current?.selectionEnd ?? start;
    const updated = text.slice(0, start) + emoji + text.slice(end);
    if (updated.length > 2000) return;
    setText(updated);
    setPicker(null);
    requestAnimationFrame(() => {
      composer.current?.focus();
      composer.current?.setSelectionRange(start + emoji.length, start + emoji.length);
    });
  }

  async function loadOlder() {
    if (!cursor || busy) return;
    setBusy(true);
    setActionError("");
    try {
      const history = parseConversation(await workflowRequest(`${path}?before=${cursor}${anchor ? `&anchor=${anchor}` : ""}`));
      const box = messagesBox.current;
      const previousHeight = box?.scrollHeight ?? 0;
      follow.current = false;
      setOlder(previous => [...history.messages, ...previous]);
      setOlderCursor(history.before);
      requestAnimationFrame(() => {
        if (box) box.scrollTop += box.scrollHeight - previousHeight;
      });
    } catch {
      setActionError(th ? "โหลดข้อความก่อนหน้าไม่ได้" : "Could not load earlier messages.");
    } finally {
      setBusy(false);
    }
  }

  return <div className="flex min-h-0 min-w-0 flex-1 flex-col xl:flex-row">
    <section className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden" aria-label={th ? "บทสนทนา" : "Conversation"}>
    <header className="flex flex-wrap items-center justify-between gap-2 border-b border-border p-3">
      <div className="flex min-w-0 items-center gap-2">
        <button type="button" onClick={onBack} className="rounded-lg p-2 hover:bg-hover lg:hidden" aria-label={th ? "กลับไปคิวสนทนา" : "Back to inbox queue"}><ArrowLeft size={18} /></button>
        {standalone && data && <LineChatAvatar path={path} group={data.sourceKind === "group"} size={38} />}
        <div>
          <h2 className="max-w-full break-all font-semibold">{data?.title || `${roomType(data?.sourceKind, th) ?? (th ? "บทสนทนา" : "Conversation")} #${id}`}</h2>
          {data && <div className="flex flex-wrap items-center gap-2">{platform && <span className="text-xs font-medium text-brand">{platform}</span>}{data.title && data.sourceKind && <span className="text-xs text-fg-2">{roomType(data.sourceKind, th)}</span>}<ResponderBadge mode={data.mode} operator={data.operator} thai={th} long /></div>}
        </div>
      </div>
      {!failed && (reply || (!assistant && canTakeOver) || canEnableAi) && <div className="flex flex-wrap items-center gap-2">
      {reply && <button type="button" disabled={busy} onClick={() => void action("release")}
        className="rounded-lg border border-border px-3 py-2 text-sm font-medium hover:bg-hover disabled:opacity-50">
        {th ? "คืนคิวเจ้าหน้าที่" : "Release to queue"}
      </button>}
      {canEnableAi && <button type="button" disabled={busy} onClick={() => void action("ai")}
        className="rounded-lg border border-border px-3 py-2 text-sm font-medium hover:bg-hover disabled:opacity-50">
        {th ? "ให้ AI ตอบ" : "Switch to AI"}
      </button>}
      {canOperate && (!standalone || (!assistant && canTakeOver)) && <button type="button" disabled={busy} onClick={() => void action("mode")}
        className="rounded-lg border border-border px-3 py-2 text-sm font-medium hover:bg-hover disabled:opacity-50">
        {reply ? (th ? "คืนให้ AI" : "Return to AI") : (th ? "รับช่วงตอบ" : "Take over")}
      </button>}</div>}
    </header>
    {anchor && <div className="flex items-center justify-between gap-2 px-3 py-1 text-xs text-fg-2">
      <span>{th ? "ข้อความต้นทาง" : "Source message"}</span>
      <Button variant="ghost" size="sm" onClick={onLatest}>{th ? "ไปข้อความล่าสุด" : "Go to latest"}</Button>
    </div>}
    {failed && <p role="alert" className="p-3 text-sm text-red-700">{th ? "อัปเดตบทสนทนาไม่ได้" : "Could not update conversation."}</p>}
    <div ref={messagesBox} onScroll={event => {
      const box = event.currentTarget;
      follow.current = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
    }} className={`min-h-0 flex-1 overflow-y-auto ${line ? "bg-[#8fa9cc] dark:bg-[#34445c]" : "bg-app"}`}>
      <div ref={timeline} className={line ? "px-2.5 pb-4 pt-1 sm:px-4" : "space-y-2 p-3 sm:p-4"}>
      {!data && !failed && <p role="status" className="text-sm text-fg-2">{th ? "กำลังโหลด…" : "Loading…"}</p>}
      {cursor && <button type="button" onClick={() => void loadOlder()} disabled={busy} className="mx-auto block rounded-lg border border-border bg-white px-3 py-2 text-sm">
        {th ? "ข้อความก่อนหน้า" : "Earlier messages"}
      </button>}
      {messages.map((message, index) => {
        const fromCustomer = message.role === "user";
        const previous = messages[index - 1];
        const day = message.at.slice(0, 10);
        const newDay = previous?.at.slice(0, 10) !== day;
        const groupSender = standalone && fromCustomer && data?.sourceKind === "group";
        const sameSender = previous?.role === message.role && !newDay && (groupSender
          ? message.senderKey !== null && previous.senderKey === message.senderKey
          : previous.sender === message.sender);
        const sender = fromCustomer ? (th ? "ลูกค้า" : "Customer")
          : message.sender === "Admin (Manual Mode)" ? (th ? "เจ้าหน้าที่" : "Operator") : message.sender || "AI";
        const sticker = findServioSticker(message.text);
        const photoStatus = message.status === "photo_pending" ? (th ? "กำลังจัดเก็บภาพ" : "Saving photo")
          : message.status === "photo_failed" ? (th ? "จัดเก็บภาพไม่สำเร็จ" : "Could not save photo") : null;
        const caption = photoStatus ?? (message.hasImage ? message.text.replace(/(?:^|\n)\[image\](?=\n|$)/g, "").trim()
          : message.text.replace(/^\[image\]$/gm, th ? "รูปเดิมไม่มีภาพตัวอย่าง" : "Image preview unavailable"));
        const delivery = message.status === "accepted" ? (th ? "LINE รับข้อความแล้ว" : "Accepted by LINE")
          : message.status === "failed" ? (th ? "ส่งไม่สำเร็จ" : "Send failed")
          : message.status === "unconfirmed" ? (th ? "ยังยืนยันการส่งไม่ได้" : "Delivery unconfirmed")
          : message.status === "sending" ? (th ? "กำลังส่ง" : "Sending") : null;
        const sentAt = new Date(message.at);
        const clock = Number.isNaN(sentAt.getTime()) ? "" : sentAt.toLocaleTimeString(locale, { hour: "2-digit", minute: "2-digit" });
        const lineBubble = fromCustomer ? "bg-white text-slate-900 dark:bg-[#2a3442] dark:text-slate-100"
          : lineAiReply(message.sender, standalone) ? "bg-[#c8efb8] text-[#10200d] dark:bg-[#36603a] dark:text-[#eef5ee]"
            : "bg-[#86d76a] text-[#0c1a08] dark:bg-[#4e9b3d] dark:text-white";
        const tail = sameSender ? "" : `before:absolute before:top-2 before:size-2.5 before:bg-inherit ${fromCustomer
          ? "before:-left-1 before:[clip-path:polygon(100%_0,0_0,100%_100%)]" : "before:-right-1 before:[clip-path:polygon(0_0,100%_0,0_100%)]"}`;
        const body = <>
          {message.hasImage && <ConversationImage path={`${path}/messages/${message.id}/image`} thai={th} />}
          {message.attachment && <LineAttachmentCard file={message.attachment} path={`${path}/messages/${message.id}/attachment`} />}
          {message.carousel ? <ProductCarousel presentation={message.carousel} />
            : !message.attachment && (sticker ? <ServioSticker sticker={sticker} thai={th} /> : caption && (line
              ? <p className={`relative whitespace-pre-wrap break-words rounded-[18px] px-3 py-1.5 text-sm leading-relaxed ${lineBubble} ${tail}`}>{caption}</p>
              : <p className={`whitespace-pre-wrap break-words rounded-2xl px-3 py-2 text-sm leading-relaxed ${fromCustomer ? "rounded-tl-md bg-white text-slate-900" : "rounded-tr-md bg-teal-100 text-teal-950"}`}>{caption}</p>))}
        </>;
        const newDayLabel = newDay && <div className={`flex justify-center ${line ? "my-3" : "my-2"}`}><time dateTime={day}
          className={`rounded-full px-3 py-1 text-xs ${line ? "bg-slate-900/30 py-0.5 text-white dark:bg-black/40" : "bg-slate-900/5 text-slate-700"}`}>
          {Number.isNaN(sentAt.getTime()) ? day : sentAt.toLocaleDateString(locale, { dateStyle: "medium" })}
        </time></div>;
        const focusable = { id: standalone ? `line-message-${message.id}` : undefined, tabIndex: standalone ? -1 : undefined };
        if (line) {
          const failedSend = message.status === "failed";
          const lineDelivery = message.status === "accepted" ? (th ? "ส่งแล้ว" : "Sent") : delivery;
          const meta = <time dateTime={message.at} title={[timestamp(message.at, locale), delivery].filter(Boolean).join(" · ")}
            className={`flex shrink-0 flex-col pb-0.5 text-[10.5px] leading-tight tabular-nums ${fromCustomer ? "items-start" : "items-end"} ${failedSend
              ? "rounded-full bg-red-600 px-1.5 py-0.5 text-white" : "text-white [text-shadow:0_1px_1px_rgb(0_0_0/0.35)]"}`}>
            {lineDelivery && <span>{lineDelivery}</span>}<span>{clock}</span>
          </time>;
          const row = <div className={`flex min-w-0 items-end gap-1.5 ${fromCustomer ? "" : "flex-row-reverse"} ${message.carousel ? "w-full flex-col !items-stretch" : ""}`}>
            <div className={`flex min-w-0 flex-col gap-1 ${fromCustomer ? "items-start" : "items-end"} ${message.carousel ? "w-full" : ""}`}>{body}</div>{meta}
          </div>;
          const label = !sameSender && <span className="inline-flex items-center gap-1 px-1 text-xs text-white [text-shadow:0_1px_1px_rgb(0_0_0/0.3)]">
            {!fromCustomer && lineAiReply(message.sender, standalone) && <Sparkles size={11} aria-hidden />}{sender}</span>;
          return <div key={message.id} {...focusable} className={`focus-visible:rounded-lg focus-visible:outline-2 focus-visible:outline-white ${sameSender ? "mt-0.5" : "mt-3"} ${anchor === message.id ? "rounded-lg bg-white/30 p-1" : ""}`}>
            {newDayLabel}
            <div className={`flex items-start gap-1.5 ${fromCustomer ? "" : "flex-row-reverse"}`}>
              {standalone && fromCustomer ? <LineMessageSender continuation={sameSender}
                endpoint={groupSender ? message.senderKey ? `${path}/messages/${message.id}/sender-profile` : undefined : path + "/avatar"}
                fallbackName={groupSender ? (th ? "สมาชิกกลุ่ม LINE" : "LINE group member") : data?.title || sender}>
                {row}
              </LineMessageSender> : <>
              {fromCustomer && <span aria-hidden className={`grid size-7 shrink-0 place-items-center rounded-full bg-white text-xs font-semibold text-slate-600 ${sameSender ? "invisible" : ""}`}>{th ? "ล" : "C"}</span>}
              <div className={`flex min-w-0 max-w-[90%] flex-col gap-1 ${message.carousel ? "w-full" : ""} ${fromCustomer ? "items-start" : "items-end"}`}>
                {label}{row}
              </div>
              </>}
            </div>
          </div>;
        }
        const content = <>
          {body}
          <time dateTime={message.at} title={timestamp(message.at, locale)} className="text-[11px] text-slate-600">
            {clock}{delivery && ` · ${delivery}`}
          </time>
        </>;
        return <div key={message.id} {...focusable} className={`focus-visible:rounded-lg focus-visible:outline-2 focus-visible:outline-brand ${anchor === message.id ? "rounded-lg bg-sky-200/50 p-1" : ""}`}>
          {newDayLabel}
          <div className={`flex items-start gap-2 ${fromCustomer ? "" : "flex-row-reverse"}`}>
            {fromCustomer && <span aria-hidden className={`grid size-7 shrink-0 place-items-center rounded-full bg-white text-xs font-semibold text-slate-600 ${sameSender ? "invisible" : ""}`}>{th ? "ล" : "C"}</span>}
            <div className={`flex min-w-0 max-w-[90%] flex-col gap-1 ${message.carousel ? "w-full" : ""} ${fromCustomer ? "items-start" : "items-end"}`}>
              {!sameSender && <span className="text-xs text-slate-600">{sender}</span>}
              {content}
            </div>
          </div>
        </div>;
      })}
      </div>
    </div>
    {actionError && <p role="alert" className="border-t border-border p-3 text-sm text-red-700">{actionError}</p>}
    {platform && standalone && canOperate && !failed && <div className="flex shrink-0 gap-1 border-t border-border px-3 pt-1">
      <Button size="sm" variant={notes ? "ghost" : "primary"} aria-pressed={!notes} onClick={() => setNotes(false)}>
        {th ? "ตอบกลับ" : "Reply"}</Button>
      <Button size="sm" variant={notes ? "primary" : "ghost"} aria-pressed={notes} aria-expanded={notes} onClick={() => setNotes(open => !open)}>
        <LockKeyhole aria-hidden />{th ? "บันทึกภายใน" : "Internal note"}
        {!!data?.noteCount && <span data-note-count className="min-w-5 rounded-full bg-current/15 px-1.5 text-center text-xs font-semibold tabular-nums">
          {data.noteCount}<span className="sr-only">{th ? " รายการ" : data.noteCount === 1 ? " note" : " notes"}</span>
        </span>}</Button>
    </div>}
    {notes && canOperate && !failed && <InboxNotes path={path + "/notes"} thai={th} locale={locale} onSaved={() => void refresh()} />}
    {standalone && data && !canOperate && <p className="border-t border-border p-3 text-sm text-fg-2">
      {th ? "สิทธิ์ดูอย่างเดียว" : "Read-only access"}
    </p>}
    {assistant && !notes && !reply && data && canOperate && !failed && <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-t border-border bg-surface p-3">
      <p className="text-sm text-fg-2" role="status">{data.mode === "AI"
        ? (th ? "AI กำลังดูแลบทสนทนา" : "AI is handling this conversation")
        : data.operator ? (th ? `${data.operator} กำลังดูแลบทสนทนา` : `${data.operator} is handling this conversation`)
          : (th ? "ยังไม่มีเจ้าหน้าที่รับช่วง" : "Waiting for an operator")}</p>
      {canTakeOver && <Button disabled={busy} onClick={() => {
        focusAfterTakeover.current = true;
        void action("mode");
      }}>{busy ? (th ? "กำลังรับช่วง…" : "Taking over…") : (th ? "รับช่วงตอบ" : "Take over")}</Button>}
    </div>}
    {!notes && reply && !failed && <form className="space-y-2 border-t border-border p-3" onSubmit={(event: FormEvent) => {
      event.preventDefault();
      void action("reply");
    }}>
      {picker && <div id="convohub-reply-picker" className="flex flex-wrap gap-1 rounded-xl bg-app p-2" onKeyDown={event => {
        if (event.key === "Escape") { setPicker(null); composer.current?.focus(); }
      }}>
        {picker === "emoji" ? EMOJIS.map(emoji => <button key={emoji} type="button" onClick={() => insertEmoji(emoji)}
          className="grid size-10 place-items-center rounded-lg text-xl hover:bg-hover" aria-label={`${th ? "เพิ่ม" : "Insert"} ${emoji}`}>{emoji}</button>)
          : SERVIO_STICKERS.map(sticker => <button key={sticker.text} type="button" onClick={() => { setDraftSticker(sticker); setPicker(null); }}
            className="rounded-2xl outline-offset-2 hover:opacity-80" aria-label={`${th ? "เลือกสติกเกอร์" : "Select sticker"} ${th ? sticker.th : sticker.en}`}><ServioSticker sticker={sticker} thai={th} compact /></button>)}
      </div>}
      {draftSticker && <div className="flex items-start gap-2">
        <ServioSticker sticker={draftSticker} thai={th} compact />
        <button type="button" disabled={busy} className="rounded-lg p-1 hover:bg-hover" onClick={() => setDraftSticker(null)}
          aria-label={th ? "นำสติกเกอร์ออก" : "Remove sticker"}><X size={17} /></button>
      </div>}
      <div className="flex items-end gap-1.5 sm:gap-2">
      <button type="button" disabled={busy} onClick={() => setPicker(value => value === "emoji" ? null : "emoji")}
        className="grid size-9 shrink-0 place-items-center rounded-lg hover:bg-hover" aria-expanded={picker === "emoji"}
        aria-label={th ? "อีโมจิ" : "Emoji"} title={th ? "อีโมจิ" : "Emoji"}><Smile size={19} aria-hidden /></button>
      {!standalone && <button type="button" disabled={busy} onClick={() => setPicker(value => value === "sticker" ? null : "sticker")}
        className="grid size-9 shrink-0 place-items-center rounded-lg hover:bg-hover" aria-expanded={picker === "sticker"}
        aria-label={th ? "สติกเกอร์" : "Stickers"} title={th ? "สติกเกอร์" : "Stickers"}><Sticker size={19} aria-hidden /></button>}
      <textarea ref={composer} aria-label={th ? "ข้อความตอบกลับ" : "Reply message"} rows={line ? 1 : 2} maxLength={2000} value={text}
        onChange={event => setText(event.target.value)}
        onKeyDown={event => {
          // Phone keyboards keep Enter as a new line, like the LINE app; Shift+Enter and IME confirmation never send.
          if (event.key !== "Enter" || event.shiftKey || event.nativeEvent.isComposing || event.keyCode === 229
            || window.matchMedia("(pointer: coarse)").matches) return;
          event.preventDefault();
          event.currentTarget.form?.requestSubmit();
        }}
        title={th ? "Enter เพื่อส่ง · Shift+Enter ขึ้นบรรทัดใหม่" : "Enter to send · Shift+Enter for a new line"}
        disabled={busy} placeholder={line ? (th ? "พิมพ์ข้อความ" : "Type a message") : undefined}
        className={line ? "max-h-36 min-h-9 min-w-0 flex-1 resize-none rounded-[20px] border border-border bg-white px-4 py-1.5 text-sm leading-relaxed text-slate-900 [field-sizing:content]"
          : "min-w-0 flex-1 resize-y rounded-lg border border-border bg-white px-3 py-2 text-sm text-slate-900"} />
      <button type="submit" disabled={busy || (!draftSticker && !text.trim())} aria-label={line ? (th ? "ส่ง" : "Send") : undefined}
        className={line ? "grid size-9 shrink-0 place-items-center rounded-full bg-[#06a548] text-white disabled:bg-transparent disabled:text-slate-400"
          : "inline-flex items-center gap-2 rounded-lg bg-sky-700 px-3 py-2 text-sm font-medium text-white disabled:opacity-50"}>
        <Send size={line ? 18 : 16} aria-hidden />{!line && (th ? "ส่ง" : "Send")}
      </button></div>
    </form>}
    </section>
    {assistant && canOperate && !failed && <InboxAssistant id={assistantId} open={assistant.open}
      onToggle={() => assistant.setOpen(!assistant.open)}
      path={path} thai={th} messages={messages} canReply={reply} canTakeOver={canTakeOver}
      canInsert={reply && !busy && !text.trim() && !draftSticker}
      onInsert={draft => { setNotes(false); setText(draft); requestAnimationFrame(() => composer.current?.focus()); }}
      onSource={id => {
        const source = document.getElementById(`line-message-${id}`);
        if (!source) return false;
        source.scrollIntoView({ block: "center" });
        source.focus({ preventScroll: true });
        return true;
      }} />}
  </div>;
}

function ChannelInbox({ channel, path, revision, standalone = false, onBack, target }: {
  channel: Channel; path: string; revision: number; standalone?: boolean; onBack?: () => void; target?: ChatTarget;
}) {
  const { locale } = useAdminLocale();
  const th = locale === "th";
  const line = channel.type === "line";
  const { data, failed, refresh } = useLatest(path, parseQueue, revision);
  const [selected, setSelected] = useState<number | null>(target?.threadId ?? null);
  const [mobileChat, setMobileChat] = useState(Boolean(target));
  const [anchor, setAnchor] = useState(target?.messageId);
  const [activeOnly, setActiveOnly] = useState(false);
  const [search, setSearch] = useState("");
  const [olderQueue, setOlderQueue] = useState<Queue | null>(null);
  const [loadingMore, setLoadingMore] = useState(false);
  const [loadError, setLoadError] = useState(false);
  const onRead = useCallback((threadId: number) => {
    setOlderQueue(page => page && { ...page, items: page.items.map(item => item.id === threadId ? { ...item, unreadCount: 0 } : item) });
    void refresh();
  }, [refresh]);
  const queueIds = new Set(data?.items.map(item => item.id));
  const items = [...(data?.items ?? []), ...(olderQueue?.items ?? []).filter(item => !queueIds.has(item.id))];
  const normalized = search.trim().toLocaleLowerCase();
  const visible = items.filter(item => (!activeOnly || item.mode !== "OFFLINE") &&
    (!normalized || `#${item.id} ${item.title ?? ""} ${roomType(item.sourceKind, th) ?? ""} ${item.preview}`.toLocaleLowerCase().includes(normalized)));
  const before = olderQueue ? olderQueue.before : data?.before;

  async function loadMore() {
    if (!before || loadingMore) return;
    setLoadingMore(true);
    setLoadError(false);
    try {
      const page = parseQueue(await workflowRequest(`${path}?before=${before}`));
      setOlderQueue(current => {
        const known = new Set(current?.items.map(item => item.id));
        return { before: page.before, items: [...(current?.items ?? []), ...page.items.filter(item => !known.has(item.id))] };
      });
    } catch {
      setLoadError(true);
    } finally {
      setLoadingMore(false);
    }
  }

  return <div className="flex min-h-0 min-w-0 flex-1">
    <section className={`${mobileChat ? "hidden lg:flex" : "flex"} w-full min-w-0 flex-col lg:w-72 lg:shrink-0 lg:border-r lg:border-border`}
      aria-label={th ? "คิวสนทนา" : "Conversation queue"}>
      <header className="space-y-2 border-b border-border p-3">
        <div className="flex items-center gap-2">
          {onBack && <button type="button" onClick={onBack} className="rounded-lg p-2 hover:bg-hover lg:hidden" aria-label={th ? "กลับไปช่องทาง" : "Back to channels"}><ArrowLeft size={18} /></button>}
          <h2 className="min-w-0 flex-1 truncate font-semibold" title={channel.name}>{channel.name}</h2>
          <button type="button" onClick={() => void refresh()} className="rounded-lg p-2 hover:bg-hover" aria-label={th ? "อัปเดตคิว" : "Refresh queue"}><RefreshCw size={16} /></button>
        </div>
        <ResponderSummary items={items.filter(item => item.mode !== "OFFLINE")} thai={th} />
        <label className="block text-xs text-fg-2">
          {th ? "ค้นหาในคิวที่โหลดแล้ว" : "Search loaded conversations"}
          <input type="search" className="mt-1 block w-full rounded-lg border border-border bg-white px-3 py-2 text-sm text-slate-900"
            value={search} onChange={event => setSearch(event.target.value)} />
        </label>
        {!standalone && <div className="flex gap-2">
          {[false, true].map(active => <button type="button" key={String(active)} aria-pressed={active === activeOnly}
            onClick={() => setActiveOnly(active)} className={`rounded-lg px-3 py-1.5 text-sm ${active === activeOnly ? "bg-sky-100 text-sky-900" : "hover:bg-hover"}`}>
            {active ? (th ? "กำลังสนทนา" : "Live") : (th ? "ทั้งหมด" : "All")}
          </button>)}
        </div>}
      </header>
      <div className="flex-1 overflow-y-auto p-2">
        {failed && <p role="alert" className="p-2 text-sm text-red-700">{th ? "อัปเดตคิวไม่ได้" : "Could not update the queue."}</p>}
        {!data && !failed && <p role="status" className="p-2 text-sm text-fg-2">{th ? "กำลังโหลด…" : "Loading…"}</p>}
        {data && visible.length === 0 && <p className="p-2 text-sm text-fg-2">{th ? "ไม่มีบทสนทนาในรายการนี้" : "No conversations in this view."}</p>}
        {visible.map(item => <button type="button" key={item.id} aria-current={item.id === selected ? "true" : undefined}
          onClick={() => { setSelected(item.id); setMobileChat(true); setAnchor(undefined); }}
          className={`block w-full rounded-lg px-3 py-2 text-left hover:bg-hover ${item.id === selected ? "bg-sky-50 text-sky-950" : ""}`}>
          <span className="flex items-center justify-between gap-2">
            {line && standalone && <LineChatAvatar path={`${path}/${item.id}`} group={item.sourceKind === "group"} />}
            <span className={`min-w-0 flex-1 truncate text-sm ${item.unreadCount > 0 ? "font-semibold" : "font-medium"}`}>
              {item.title || `${roomType(item.sourceKind, th) ?? ""} #${item.id}`.trim()}
            </span>
            {item.unreadCount > 0 && <span className="min-w-5 shrink-0 rounded-full bg-sky-100 px-1.5 py-0.5 text-center text-xs font-semibold tabular-nums text-sky-950">
              <span className="sr-only">{th ? "ยังไม่ได้อ่าน " : "Unread "}</span>{item.unreadCount}
            </span>}
          </span>
          {!line && <span className="block truncate text-sm">{item.preview || "…"}</span>}
          <span className="mt-1 flex min-w-0 items-center gap-1.5 text-xs text-fg-2">
            <ResponderBadge mode={item.mode} operator={item.operator} thai={th} />
            <span className="min-w-0 truncate">{item.title && item.sourceKind ? `${roomType(item.sourceKind, th)} · ` : ""}{timestamp(item.at, locale)}</span>
          </span>
        </button>)}
        {before && <button type="button" onClick={() => void loadMore()} disabled={loadingMore} className="mt-2 w-full rounded-lg border border-border px-3 py-2 text-sm">
          {loadingMore ? (th ? "กำลังโหลด…" : "Loading…") : (th ? "โหลดบทสนทนาก่อนหน้า" : "Load earlier conversations")}
        </button>}
        {loadError && <p role="alert" className="p-2 text-sm text-red-700">{th ? "โหลดรายการก่อนหน้าไม่ได้" : "Could not load earlier conversations."}</p>}
      </div>
    </section>
    {selected === null ? <div className="hidden flex-1 place-items-center text-sm text-fg-2 lg:grid">{th ? "เลือกบทสนทนาจากคิว" : "Select a conversation from the queue"}</div>
      : <div className={`${mobileChat ? "flex" : "hidden lg:flex"} min-h-0 min-w-0 flex-1`}>
        <Chat key={`${selected}:${anchor ?? "latest"}`} anchor={anchor} onLatest={() => setAnchor(undefined)} path={`${path}/${selected}`} id={selected} revision={revision} line={line} standalone={standalone} mobileChat={mobileChat} onRead={onRead} onBack={() => setMobileChat(false)} />
      </div>}
  </div>;
}

function InboxWorkspace({ teamId, sourceId, target }: { teamId: number; sourceId?: number; target?: ChatTarget }) {
  const { locale } = useAdminLocale();
  const th = locale === "th";
  const [channelKey, setChannelKey] = useState<string | null>(sourceId ? `web_widget:${sourceId}` : null);
  const [mobileChannel, setMobileChannel] = useState(Boolean(sourceId));
  const { online, revision, counts } = useLiveInbox(teamId);
  const teamPath = `/team-agents/${teamId}/convohub`;
  const { data, failed, refresh } = useLatest(`${teamPath}/channels`, parseChannels, 0);
  const visible = sourceId ? data?.filter(channel => channel.type === "web_widget" && channel.id === sourceId) : data;
  const selected = visible?.find(channel => channel.inboxAvailable && `${channel.type}:${channel.id}` === channelKey);
  const listVisible = !mobileChannel || !selected;
  return <>
    <div role="status" className="inline-flex items-center gap-2 self-start text-xs text-fg-2">
      <Radio size={15} className={online ? "text-emerald-600" : "text-amber-600"} aria-hidden />
      {online ? (th ? "อัปเดตสด" : "Live updates") : (th ? "รอการเชื่อมต่อสด" : "Waiting for live connection")}
    </div>
    <div className="flex h-[calc(100dvh-11rem)] min-h-72 flex-col overflow-hidden rounded-xl border border-border bg-surface lg:flex-row">
      <nav aria-label={th ? "ช่องทาง" : "Channels"} className={`${listVisible ? "flex" : "hidden lg:flex"} w-full flex-col lg:w-56 lg:shrink-0 lg:border-r lg:border-border`}>
        <div className="flex items-center justify-between border-b border-border px-4 py-3">
          <h2 className="font-semibold">{th ? "ช่องทาง" : "Channels"}</h2>
          <button type="button" onClick={() => void refresh()} className="rounded-lg p-1.5 hover:bg-hover" aria-label={th ? "อัปเดตช่องทาง" : "Refresh channels"}><RefreshCw size={16} /></button>
        </div>
        <div className="flex-1 overflow-y-auto p-2">
          {failed && <p role="alert" className="p-2 text-sm text-red-700">{th ? "โหลดช่องทางไม่ได้" : "Could not load channels."}</p>}
          {!data && !failed && <p role="status" className="p-2 text-sm text-fg-2">{th ? "กำลังโหลด…" : "Loading…"}</p>}
          {visible?.length === 0 && <p className="p-2 text-sm text-fg-2">{th ? "ไม่พบช่องทางที่เปิดได้" : "No available channels."}</p>}
          {visible?.map(channel => !channel.inboxAvailable ? (
            <div key={`${channel.type}:${channel.id}`} className="flex w-full items-center gap-2 rounded-lg p-3">
              <ChannelIdentity channel={channel} />
            </div>
          ) : <button type="button" key={`${channel.type}:${channel.id}`} aria-current={channel === selected ? "true" : undefined}
            onClick={() => { setChannelKey(`${channel.type}:${channel.id}`); setMobileChannel(true); }}
            className={`flex w-full items-center gap-2 rounded-lg p-3 text-left hover:bg-hover ${channel === selected ? "bg-sky-50 text-sky-950" : ""}`}>
            <ChannelIdentity channel={channel} />
            {channel.type === "web_widget" && online && (counts.get(channel.id) ?? 0) > 0 && <span className="rounded-full bg-sky-100 px-2 py-0.5 text-xs text-sky-900"
              aria-label={th ? `กำลังสนทนา ${counts.get(channel.id)} รายการ` : `${counts.get(channel.id)} live conversations`}>
              {counts.get(channel.id)}
            </span>}
          </button>)}
        </div>
      </nav>
      {selected ? <div className={`${listVisible ? "hidden lg:flex" : "flex"} min-h-0 min-w-0 flex-1`}>
        <ChannelInbox key={channelKey} channel={selected} path={`${teamPath}/${selected.type === "line" ? "line-channels" : "channels"}/${selected.id}/conversations`} revision={revision} target={target} onBack={() => setMobileChannel(false)} />
      </div> : <div className="hidden flex-1 place-items-center text-sm text-fg-2 lg:grid">
        <div className="flex items-center gap-2"><Inbox size={18} aria-hidden />{th ? "เลือกช่องทางเพื่อเปิดคิวสนทนา" : "Select a channel to open its inbox"}</div>
      </div>}
    </div>
  </>;
}

function StandaloneLineInbox({ channel, initialTarget, startWithAttachments }: {
  channel: Pick<Channel, "id" | "name">; initialTarget?: AttachmentTarget; startWithAttachments: boolean;
}) {
  const { locale } = useAdminLocale();
  const th = locale === "th";
  const [library, setLibrary] = useState(startWithAttachments);
  const [target, setTarget] = useState(initialTarget);
  const path = `/convohub/registry/${channel.id}/line`;
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    const handle = setInterval(() => {
      if (!document.hidden) setRevision(value => value + 1);
    }, 3000);
    return () => clearInterval(handle);
  }, []);
  return <>
    <div className="flex flex-wrap gap-2">
      <Button size="sm" variant={library ? "outline" : "primary"} aria-pressed={!library}
        onClick={() => { setLibrary(false); setTarget(undefined); }}>{th ? "บทสนทนา" : "Conversations"}</Button>
      <Button size="sm" variant={library ? "primary" : "outline"} aria-pressed={library}
        onClick={() => setLibrary(true)}>{th ? "ไฟล์แนบ" : "Attachments"}</Button>
    </div>
    {library ? <LineAttachmentLibrary path={path} onSource={item => { setTarget(item); setLibrary(false); }} />
      : <div className="flex h-[calc(100dvh-14rem)] min-h-72 overflow-hidden rounded-xl border border-border bg-surface">
        <ChannelInbox key={target?.messageId ?? "inbox"} channel={{ ...channel, type: "line", active: true, inboxAvailable: true }}
          path={path + "/conversations"} revision={revision} target={target} standalone />
      </div>}
  </>;
}

export default function ConvoHubPage() {
  const { locale } = useAdminLocale();
  const { teams, loading, selectedTeamId, setSelectedTeamId } = useTeam();
  const linkHandled = useRef(false);
  const [view, setView] = useState<"inbox" | "registry" | "legacy">("inbox");
  const [assistantOpen, setAssistantOpen] = useState(false);
  useEffect(() => {
    let saved: string | null = null;
    try { saved = localStorage.getItem(assistantKey); } catch {}
    setAssistantOpen(saved === null ? window.matchMedia("(min-width: 80rem)").matches : saved === "1");
  }, []);
  const toggleAssistant = useCallback((open: boolean) => {
    setAssistantOpen(open);
    try { localStorage.setItem(assistantKey, open ? "1" : "0"); } catch {}
  }, []);
  const [linkedLine, setLinkedLine] = useState<Pick<Channel, "id" | "name"> | null>(null);
  const [openLineLibrary, setOpenLineLibrary] = useState(false);
  const [lineTarget, setLineTarget] = useState<AttachmentTarget>();
  const [lineLinkFailed, setLineLinkFailed] = useState(false);
  const [linked, setLinked] = useState<{ id: number; teamId: number; name: string; target?: ChatTarget } | null>(null);
  const [roomLinkFailed, setRoomLinkFailed] = useState(false);
  useEffect(() => {
    if (loading || linkHandled.current) return;
    linkHandled.current = true;
    const params = new URLSearchParams(window.location.search);
    if (params.get("channels") === "1") setView("registry");
    const channelId = Number(params.get("line_channel_id"));
    const threadId = Number(params.get("thread_id"));
    const messageId = Number(params.get("message_id"));
    if ([channelId, threadId, messageId].every(value => Number.isSafeInteger(value) && value > 0)) {
      void workflowRequest("/convohub/registry").then(value => {
        const channel: unknown = Array.isArray(value) ? value.find((row: unknown) =>
          isRow(row) && row.id === channelId && row.type === "line" && row.status === "linked") : null;
        if (!isRow(channel) || typeof channel.name !== "string") throw new Error("Channel unavailable");
        setLineTarget({ threadId, messageId });
        setLinkedLine({ id: channelId, name: channel.name });
      }).catch(() => setLineLinkFailed(true));
      return;
    }
    const team = Number(params.get("team_agent_id"));
    const sourceId = Number(params.get("web_source_id"));
    const conversationId = Number(params.get("conversation_id"));
    if ([team, sourceId, conversationId].every(value => Number.isSafeInteger(value) && value > 0)) {
      const teamPath = `/team-agents/${team}/convohub`;
      void Promise.all([
        workflowRequest(`${teamPath}/channels`).then(parseChannels),
        workflowRequest(`${teamPath}/channels/${sourceId}/conversations/${conversationId}`).then(parseConversation),
      ]).then(([channels]) => {
        const channel = channels.find(row => row.type === "web_widget" && row.id === sourceId && row.inboxAvailable);
        if (!channel) throw new Error("Source unavailable");
        setLinked({ id: sourceId, teamId: team, name: channel.name, target: { threadId: conversationId } });
      }).catch(() => setRoomLinkFailed(true));
      return;
    }
    if (teams.some(item => item.id === team)) {
      setSelectedTeamId(team);
      setView("legacy");
    }
  }, [loading, teams, setSelectedTeamId]);
  const th = locale === "th";
  return <main className="flex min-w-0 flex-col gap-3">
    <div className="flex flex-wrap items-end justify-between gap-3">
      <h1 className="text-2xl font-semibold">ConvoHub</h1>
      <div className="flex flex-wrap items-center gap-2">
        {(view !== "inbox" || linked || linkedLine) && <Button size="sm" variant="outline" onClick={() => { setLinked(null); setLinkedLine(null); setLineTarget(undefined); setView("inbox"); }}>
          {th ? "กล่องข้อความรวม" : "Unified inbox"}</Button>}
        {(view !== "registry" || linked || linkedLine) && <Button size="sm" variant="outline" onClick={() => { setLinked(null); setLinkedLine(null); setLineTarget(undefined); setView("registry"); }}>
          {th ? "จัดการช่องทาง" : "Manage channels"}</Button>}
        {view !== "legacy" && !linked && !linkedLine && teams.length > 0 && <button type="button" onClick={() => setView("legacy")}
          className="rounded-lg border border-border px-3 py-2 text-sm">{th ? "กล่องข้อความทีมเดิม" : "Existing team inbox"}</button>}
      {view === "legacy" && teams.length > 0 && <label className="flex items-center gap-2 text-sm">
        {th ? "ทีม" : "Team"}
        <select value={selectedTeamId ?? ""} onChange={event => setSelectedTeamId(Number(event.target.value))}
          className="max-w-56 rounded-lg border border-border bg-surface px-3 py-2">
          {teams.map(team => <option key={team.id} value={team.id}>{team.name}</option>)}
        </select>
      </label>}
      </div>
    </div>
    {lineLinkFailed && <p role="alert">{th ? "เปิดช่องทางของข้อความต้นทางไม่ได้" : "The source message channel is unavailable."}</p>}
    {roomLinkFailed && <p role="alert" className="rounded-xl border border-hairline bg-surface p-4 text-sm text-danger">
      {th ? "เปิดห้องสนทนานี้ด้วยสิทธิ์ปัจจุบันไม่ได้ ห้องอาจถูกย้าย ลบ หรือคุณไม่มีสิทธิ์ดูแลช่องทางนี้"
        : "This conversation cannot be opened with your current access. It may have moved or been removed, or you may not operate this channel."}
    </p>}
    {linked ? <InboxWorkspace key={`linked:${linked.teamId}:${linked.id}`} teamId={linked.teamId} sourceId={linked.id} target={linked.target} />
      : linkedLine ? <StandaloneLineInbox key={linkedLine.id} channel={linkedLine} initialTarget={lineTarget} startWithAttachments={openLineLibrary} />
      : view === "registry" ? <ChannelRegistry onOpen={setLinked} onOpenLine={channel => { setOpenLineLibrary(false); setLinkedLine(channel); }} />
      : view === "inbox" ? <UnifiedInbox thai={th} locale={locale} openAttachments={channel => { setOpenLineLibrary(true); setLinkedLine(channel); }}
        renderChat={(row, revision, onBack, onRead) => <Chat key={row.key} path={row.path} id={row.id}
          revision={revision} line={row.line} standalone={row.line} mobileChat onBack={onBack}
          onRead={onRead} platform={row.line ? "LINE" : "Web Chat / Bubble"}
          assistant={row.line ? { open: assistantOpen, setOpen: toggleAssistant } : undefined} />} />
      : selectedTeamId ? <InboxWorkspace key={selectedTeamId} teamId={selectedTeamId} />
      : <p role="status" className="text-sm text-fg-2">{loading ? (th ? "กำลังโหลดทีม…" : "Loading teams…")
        : (th ? "ยังไม่มีทีมที่เปิดกล่องข้อความได้" : "No team is available for the inbox.")}</p>}
  </main>;
}
