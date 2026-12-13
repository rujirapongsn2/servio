import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import Image from "next/image";
import { Inbox, MessageCircle, Monitor, Paperclip, Phone, Radio, RefreshCw, Search } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { isRow, parseQueue, parseWhatsAppNumbers, type WhatsAppLink, type WhatsAppNumber } from "@/lib/convohub-inbox";
import { workflowRequest } from "@/lib/team-workflow";
import { parseRegistryChannels } from "./ChannelRegistry";
import { LineChatAvatar } from "./LineChatAvatar";
import { responder, ResponderBadge, ResponderSummary, type Responder } from "./ResponderBadge";
import { useLiveInbox } from "./live-inbox";

type Kind = "line" | "web" | "whatsapp";
/** `path` lists the source's rooms; a room lives at `${rooms}/${id}`, which is the same place except for WhatsApp. */
type Source = { key: string; id: number; name: string; kind: Kind; path: string; rooms: string; apiKeyId?: number; whatsapp?: WhatsAppNumber };
type Queue = ReturnType<typeof parseQueue>;
export type Room = { key: string; id: number; kind: Kind; channel: Source; path: string };
type Row = Queue["items"][number] & Room;
type Filter = "all" | Kind;
const filters = ["all", "line", "whatsapp", "web"] satisfies Filter[];
const kindNames: Record<Kind, string> = { line: "LINE", web: "Web Chat", whatsapp: "WhatsApp" };

function room(channel: Source, id: number): Room {
  return { key: `${channel.key}:${id}`, id, kind: channel.kind, channel, path: `${channel.rooms}/${id}` };
}

function queueRows(channel: Source, items: Queue["items"]): Row[] {
  return items.map(item => ({ ...item, ...room(channel, item.id) }));
}

function whatsappSource(number: WhatsAppNumber): Source {
  return { key: number.key, id: number.channelId, name: number.name, kind: "whatsapp", path: number.queuePath,
    rooms: number.threadsPath, whatsapp: number };
}

function getSources(registry: ReturnType<typeof parseRegistryChannels>): Source[] {
  const unique = new Map<string, Source>();
  for (const channel of registry) {
    if (channel.status !== "linked") continue;
    if (channel.type === "line") {
      const key = `line:${channel.id}`;
      const path = `/convohub/registry/${channel.id}/line/conversations`;
      unique.set(key, { key, id: channel.id, name: channel.name, kind: "line", path, rooms: path });
    } else if (channel.source) {
      const { teamId, id } = channel.source;
      const key = `web:${teamId}:${id}`;
      const path = `/team-agents/${teamId}/convohub/channels/${id}/conversations`;
      unique.set(key, { key, id: channel.id, name: channel.name, kind: "web", apiKeyId: id, path, rooms: path });
    }
  }
  return [...unique.values()];
}

function parseWebSources(value: unknown): Source[] {
  if (!Array.isArray(value)) throw new Error("Invalid Web Chat sources");
  return value.map((row: unknown) => {
    if (!isRow(row) || typeof row.team_id !== "number" || typeof row.id !== "number" || typeof row.name !== "string") {
      throw new Error("Invalid Web Chat source");
    }
    const path = `/team-agents/${row.team_id}/convohub/channels/${row.id}/conversations`;
    return { key: `web:${row.team_id}:${row.id}`, id: row.id, name: row.name, kind: "web", apiKeyId: row.id, path, rooms: path };
  });
}

const pollMs = 5000;
const liveGapMs = 2000;

/** Loads every 5s, again right away on a manual refresh, and at most every 2s on live signals.
 * A signal during a load asks for one more load afterwards instead of aborting it. */
function usePoller(key: string | null, run: (signal: AbortSignal) => Promise<void>, manual: number, live: number) {
  const latest = useRef(run);
  useEffect(() => { latest.current = run; });
  const wake = useRef<(urgent: boolean) => void>(() => {});
  useEffect(() => {
    if (key === null) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    let loading = false;
    let again = false;
    let last = 0;
    const schedule = (delay: number) => { clearTimeout(timer); timer = setTimeout(() => void tick(), delay); };
    const sinceLast = () => Math.max(0, liveGapMs - (Date.now() - last));
    async function tick() {
      if (loading) { again = true; return; }
      loading = true;
      again = false;
      last = Date.now();
      try {
        if (!document.hidden) await latest.current(controller.signal);
      } catch { /* run reports its own errors */ }
      loading = false;
      if (!controller.signal.aborted) schedule(again ? sinceLast() : pollMs);
    }
    wake.current = urgent => {
      if (loading) again = true;
      else schedule(urgent ? 0 : sinceLast());
    };
    void tick();
    return () => { controller.abort(); clearTimeout(timer); wake.current = () => {}; };
  }, [key]);
  const seen = useRef({ manual, live });
  useEffect(() => {
    if (seen.current.manual !== manual) wake.current(true);
    else if (seen.current.live !== live) wake.current(false);
    seen.current = { manual, live };
  }, [manual, live]);
}

function useThrottled(value: number, gap: number) {
  const [shown, setShown] = useState(value);
  const last = useRef(0);
  useEffect(() => {
    const wait = Math.max(0, gap - (Date.now() - last.current));
    const timer = setTimeout(() => { last.current = Date.now(); setShown(value); }, wait);
    return () => clearTimeout(timer);
  }, [value, gap]);
  return shown;
}

export function UnifiedInbox({ thai, locale, openAttachments, renderChat, target }: {
  thai: boolean; locale: string; openAttachments: (channel: { id: number; name: string }) => void;
  renderChat: (room: Room, revision: number, onBack: () => void, onRead: (id: number) => void,
    focus: { anchor?: number; onLatest: () => void }) => ReactNode;
  /** A room opened from a link; it opens even when it is not in the first page of its queue. */
  target?: WhatsAppLink;
}) {
  const t = (th: string, en: string) => thai ? th : en;
  const [sources, setSources] = useState<Source[] | null>(null);
  const [registryError, setRegistryError] = useState(false);
  const [pages, setPages] = useState<Map<string, Queue>>(new Map());
  const [history, setHistory] = useState<Map<string, Queue>>(new Map());
  const [failed, setFailed] = useState<string[]>([]);
  const [loadingMore, setLoadingMore] = useState(false);
  const [moreError, setMoreError] = useState(false);
  const [revision, setRevision] = useState(0);
  // Marking a room read reloads only the room lists; the open room already has the messages it just marked.
  const [listRevision, setListRevision] = useState(0);
  const [filter, setFilter] = useState<Filter>("all");
  // Ended Web Chat rooms move to history so the default list is only rooms someone may need to answer.
  const [view, setView] = useState<"active" | "history">("active");
  const [who, setWho] = useState<Responder | null>(null);
  const [search, setSearch] = useState("");
  const [unreadOnly, setUnreadOnly] = useState(false);
  const [latestFirst, setLatestFirst] = useState(true);
  const targetKey = target && `whatsapp:${target.channelId}:${target.threadId}`;
  const [selected, setSelected] = useState<string | null>(targetKey ?? null);
  const [anchor, setAnchor] = useState(target?.messageId);
  const [mobileChat, setMobileChat] = useState(Boolean(target));
  const [chatTick, setChatTick] = useState(0);
  const [workspaceOnly] = useState(() => typeof window !== "undefined" && localStorage.getItem("isWorkspaceOnly") === "1");
  const live = useLiveInbox(undefined, !workspaceOnly);
  const liveChatTick = useThrottled(live.revision, liveGapMs);

  useEffect(() => {
    if (!selected) return;
    const tick = () => { if (!document.hidden) setChatTick(value => value + 1); };
    const timer = setInterval(tick, 3000);
    document.addEventListener("visibilitychange", tick);
    return () => {
      clearInterval(timer);
      document.removeEventListener("visibilitychange", tick);
    };
  }, [selected]);

  useEffect(() => {
    const controller = new AbortController();
    const options = { signal: controller.signal };
    // Team Web Chat sources that were never registered as channels are still operated through their team.
    const teamSources = localStorage.getItem("isWorkspaceOnly") !== "1"
      ? workflowRequest("/convohub/registry/team-sources", options).then(parseWebSources) : Promise.resolve([]);
    const whatsapp = workflowRequest("/whatsapp/channels", options).then(parseWhatsAppNumbers);
    Promise.allSettled([workflowRequest("/convohub/registry", options).then(parseRegistryChannels), teamSources, whatsapp])
      .then(([registry, web, numbers]) => {
        if (controller.signal.aborted) return;
        const sources = registry.status === "fulfilled" ? getSources(registry.value) : [];
        if (web.status === "fulfilled") {
          const keys = new Set(sources.map(source => source.key));
          sources.push(...web.value.filter(source => !keys.has(source.key)));
        }
        if (numbers.status === "fulfilled") sources.push(...numbers.value.map(whatsappSource));
        setSources(sources);
        setRegistryError([registry, web, numbers].some(result => result.status === "rejected"));
      });
    return () => controller.abort();
  }, []);

  const liveChats = live.online ? (sources ?? []).reduce((total, source) =>
    total + (source.apiKeyId === undefined ? 0 : live.counts.get(source.apiKeyId) ?? 0), 0) : 0;

  const sourceKey = sources?.length ? sources.map(source => source.key).join("|") : null;
  usePoller(sourceKey, async signal => {
    if (!sources) return;
    const results = await Promise.allSettled(sources.map(async source => ({
      key: source.key,
      page: parseQueue(await workflowRequest(source.path, { signal })),
    })));
    if (signal.aborted) return;
    const next = new Map<string, Queue>();
    const unavailable = [];
    for (const [index, result] of results.entries()) {
      if (result.status === "fulfilled") next.set(result.value.key, result.value.page);
      else unavailable.push(sources[index].key);
    }
    setPages(next);
    setFailed(unavailable);
  }, revision + listRevision, live.revision);

  const rows = useMemo(() => (sources ?? []).flatMap(channel => {
    const page = pages.get(channel.key);
    if (!page) return [];
    const ids = new Set(page.items.map(item => item.id));
    return queueRows(channel, [...page.items, ...(history.get(channel.key)?.items ?? []).filter(item => !ids.has(item.id))]);
  }), [sources, pages, history]);
  const matches = (kind: Kind, type: Filter) => type === "all" || kind === type;
  const inView = (row: Row) => (row.mode === "OFFLINE") === (view === "history");
  const viewRows = rows.filter(row => matches(row.kind, filter) && inView(row));
  const normalized = search.trim().toLocaleLowerCase();
  const visible = viewRows.filter(row => (view === "history" || !who || responder(row.mode, row.operator) === who)
    && (!unreadOnly || row.unreadCount > 0)
    && (!normalized || `${row.title ?? ""} ${row.preview} ${row.channel.whatsapp?.label ?? row.channel.name} #${row.id}`.toLocaleLowerCase().includes(normalized)))
    .sort((a, b) => (latestFirst ? 1 : -1) * (Date.parse(b.at) - Date.parse(a.at)) || a.key.localeCompare(b.key));
  const targetSource = target && sources?.find(source => source.key === `whatsapp:${target.channelId}`);
  const active: Room | undefined = rows.find(row => row.key === selected)
    ?? (targetSource && selected === targetKey ? room(targetSource, target.threadId) : undefined);
  const targetMissing = Boolean(target && sources && !targetSource && selected === targetKey);
  const activeAt = rows.find(row => row.key === selected)?.at;
  const seenActivity = useRef<{ key: string | null; at?: string }>({ key: null });
  useEffect(() => {
    const previous = seenActivity.current;
    seenActivity.current = { key: selected, at: activeAt };
    if (previous.key === selected && previous.at && activeAt && previous.at !== activeAt) setChatTick(value => value + 1);
  }, [selected, activeAt]);
  const pageable = (sources ?? []).filter(source => pages.has(source.key) && matches(source.kind, filter))
    .flatMap(source => {
      const before = (history.get(source.key) ?? pages.get(source.key))?.before;
      return before ? [{ source, before }] : [];
    });
  const channelFilter = filters.filter(type => type === "all" || sources?.some(source => matches(source.kind, type)));

  async function loadOlder() {
    if (!pageable.length || loadingMore) return;
    setLoadingMore(true);
    setMoreError(false);
    const results = await Promise.allSettled(pageable.map(async ({ source, before }) => ({
      key: source.key, page: parseQueue(await workflowRequest(`${source.path}?before=${before}`)),
    })));
    setHistory(previous => {
      const next = new Map(previous);
      for (const result of results) {
        if (result.status !== "fulfilled") continue;
        const { key, page } = result.value;
        const current = next.get(key);
        const ids = new Set(current?.items.map(item => item.id));
        next.set(key, { before: page.before, items: [...(current?.items ?? []), ...page.items.filter(item => !ids.has(item.id))] });
      }
      return next;
    });
    setMoreError(results.some(result => result.status === "rejected"));
    setLoadingMore(false);
  }

  const activeSource = active?.channel.key;
  const onRead = useCallback((id: number) => {
    const key = activeSource;
    if (!key) return;
    const clear = (current: Map<string, Queue>) => {
      const page = current.get(key);
      if (!page) return current;
      return new Map(current).set(key, {
        ...page, items: page.items.map(item => item.id === id ? { ...item, unreadCount: 0 } : item),
      });
    };
    setPages(clear);
    setHistory(clear);
    setListRevision(value => value + 1);
  }, [activeSource]);

  return <>
    <nav className="flex flex-wrap items-center gap-2" aria-label={t("กรองตามช่องทาง", "Filter by channel")}>
      {channelFilter.map(type => {
        const Icon = type === "all" ? MessageCircle : type === "whatsapp" ? Phone : Monitor;
        const label = type === "all" ? t("ทั้งหมด", "All") : type === "web" ? "Web Chat / Bubble" : kindNames[type];
        const count = rows.filter(row => matches(row.kind, type) && inView(row)).length;
        return <Button key={type} size="sm" className="h-9" variant={filter === type ? "primary" : "outline"} aria-pressed={filter === type}
          onClick={() => { setFilter(type); setMobileChat(false); }}>
          {type === "line"
            ? <Image src="/icons8-line-48.png" alt="" width={18} height={18} className="shrink-0" unoptimized />
            : <Icon aria-hidden />}
          {label}
          <span className="rounded-full bg-current/10 px-1.5 tabular-nums">{count}</span>
          {type === "web" && liveChats > 0 && <span data-live-chats title={t("ลูกค้าที่เปิดหน้าแชต Web Chat อยู่ตอนนี้", "Visitors with Web Chat open now")} className="inline-flex items-center gap-1 rounded-full bg-emerald-100 px-1.5 text-emerald-800 dark:bg-emerald-950 dark:text-emerald-200">
            <span className="size-1.5 rounded-full bg-emerald-500 motion-safe:animate-pulse" aria-hidden />
            <span className="tabular-nums">{liveChats}</span><span className="sr-only">{t(" ลูกค้าเปิดหน้าแชตอยู่", " visitors with the chat open")}</span>
          </span>}
        </Button>;
      })}
      {live.online && <span role="status" className="inline-flex items-center gap-1.5 text-xs text-fg-2"
        title={t("Web Chat อัปเดตทันทีที่มีความเคลื่อนไหว", "Web Chat updates as soon as something changes")}>
        <Radio size={14} className="text-emerald-600" aria-hidden />{t("อัปเดตสด", "Live updates")}
      </span>}
      {active?.kind === "line" && <Button size="sm" variant="ghost" className="ms-auto" onClick={() => openAttachments(active.channel)}>
        <Paperclip aria-hidden />{t("ไฟล์แนบ LINE", "LINE attachments")}
      </Button>}
    </nav>
    {registryError && <p role="alert" className="text-sm text-danger">{t("โหลดช่องทางไม่สำเร็จ", "Could not load channels.")}</p>}
    {targetMissing && <p role="alert" className="text-sm text-danger">{t("เปิดห้อง WhatsApp นี้ไม่ได้ หมายเลขอาจถูกตัดการเชื่อมต่อ หรือคุณไม่มีสิทธิ์",
      "This WhatsApp conversation cannot be opened. The number may be disconnected or outside your access.")}</p>}
    <div className="flex min-h-[24rem] min-w-0 flex-1 overflow-hidden rounded-xl border border-border bg-surface">
      <section aria-label={t("คิวสนทนา", "Conversation queue")}
        className={`${mobileChat && active ? "hidden lg:flex" : "flex"} min-h-0 w-full flex-col lg:w-72 lg:shrink-0 lg:border-e lg:border-border`}>
        <header className="grid gap-2 border-b border-border p-3">
          <div className="flex items-center justify-between gap-2">
            <div role="tablist" aria-label={t("มุมมองคิว", "Queue view")} className="flex rounded-lg bg-muted p-0.5 text-sm">
              {(["active", "history"] as const).map(name => <button key={name} type="button" role="tab" aria-selected={view === name}
                onClick={() => { setView(name); setWho(null); }}
                className={`rounded-md px-2.5 py-1 font-medium ${view === name ? "bg-surface text-fg shadow-sm" : "text-fg-2 hover:text-fg"}`}>
                {name === "active" ? t("กำลังดูแล", "Open") : t("ประวัติ", "History")}
                <span className="ms-1 text-xs tabular-nums text-fg-2">{rows.filter(row => matches(row.kind, filter) && (row.mode === "OFFLINE") === (name === "history")).length}</span>
              </button>)}
            </div>
            <Button size="iconSmall" variant="ghost" onClick={() => setRevision(value => value + 1)}
              aria-label={t("อัปเดตคิว", "Refresh queue")} title={t("อัปเดตคิว", "Refresh queue")}><RefreshCw aria-hidden /></Button>
          </div>
          {view === "active" && <ResponderSummary items={viewRows} thai={thai} selected={who} onSelect={setWho} />}
          <label className="flex items-center gap-2 rounded-lg border border-border px-2.5">
            <Search size={15} className="shrink-0 text-fg-2" aria-hidden />
            <input type="search" className="min-w-0 flex-1 bg-transparent py-1.5 text-sm"
              aria-label={t("ค้นหาห้องหรือช่องทาง", "Search rooms or channels")}
              placeholder={t("ค้นหาห้องหรือช่องทาง", "Search rooms or channels")} value={search}
              onChange={event => setSearch(event.target.value)} />
          </label>
          <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
            <select aria-label={t("เรียงบทสนทนา", "Sort conversations")} className="rounded-md border border-border bg-surface p-1"
              value={latestFirst ? "latest" : "oldest"} onChange={event => setLatestFirst(event.target.value === "latest")}>
              <option value="latest">{t("ล่าสุด", "Latest")}</option><option value="oldest">{t("เก่าสุดที่โหลดแล้ว", "Oldest loaded")}</option>
            </select>
            <label className="flex items-center gap-1"><input type="checkbox" checked={unreadOnly}
              onChange={event => setUnreadOnly(event.target.checked)} />{t("ยังไม่ได้อ่าน", "Unread only")}</label>
          </div>
        </header>
        <div className="flex-1 overflow-y-auto">
          {!!failed.length &&
            <p role="alert" className="p-2 text-xs text-danger">{t("บางช่องทางโหลดไม่สำเร็จ", "Some channels could not be loaded.")}</p>}
          {sources === null && !registryError && <p role="status" className="p-3 text-sm text-fg-2">{t("กำลังโหลด…", "Loading…")}</p>}
          {sources?.length === 0 && <p className="p-3 text-sm text-fg-2">{t("เชื่อมช่องทางเพื่อเปิดกล่องข้อความ", "Connect a channel to open the inbox.")}</p>}
          {!!sources?.length && pages.size + failed.length > 0 && visible.length === 0 &&
            <p className="p-3 text-sm text-fg-2">{view === "active" && !normalized && !unreadOnly && !who
              ? t("ไม่มีห้องที่ต้องดูแลตอนนี้ ห้องที่จบแล้วอยู่ในประวัติ", "No open rooms right now. Ended rooms are in History.")
              : t("ไม่พบบทสนทนา", "No conversations found.")}</p>}
          <div className="divide-y divide-border">
            {visible.map(row => {
              const title = row.title || row.preview || t(`บทสนทนา #${row.id}`, `Conversation #${row.id}`);
              const ended = row.mode === "OFFLINE";
              return <button key={row.key} type="button" aria-current={row.key === selected ? "true" : undefined}
                onClick={() => { setSelected(row.key); setAnchor(undefined); setMobileChat(true); }}
                className={`flex w-full items-center gap-2.5 px-3 py-2.5 text-start hover:bg-hover ${row.key === selected ? "bg-selected" : ""} ${ended && row.key !== selected ? "opacity-70" : ""}`}>
                {row.kind === "line" ? <LineChatAvatar path={row.path} group={row.sourceKind === "group"} />
                  : row.kind === "whatsapp" ? <span className="grid size-8 shrink-0 place-items-center rounded-full bg-emerald-100 text-emerald-800"><Phone size={16} aria-hidden /></span>
                  : <span className="grid size-8 shrink-0 place-items-center rounded-full bg-selected text-brand"><Monitor size={17} aria-hidden /></span>}
                <span className="min-w-0 flex-1">
                  <span className={`block truncate text-sm ${row.unreadCount ? "font-semibold" : "font-medium"}`} title={title}>{title}</span>
                  {row.preview && row.preview !== title && <span className="block truncate text-xs text-fg">{row.preview}</span>}
                  <span className="mt-0.5 flex min-w-0 items-center gap-1.5 text-xs text-fg-2">
                    {!ended && <ResponderBadge mode={row.mode} operator={row.operator} thai={thai} />}
                    <span className="min-w-0 truncate" title={row.channel.whatsapp?.label}>{row.channel.whatsapp?.label ?? row.channel.name} · {kindNames[row.kind]}</span>
                  </span>
                </span>
                <span className="grid shrink-0 justify-items-end gap-0.5 text-xs text-fg-2">
                  <time dateTime={row.at} title={new Date(row.at).toLocaleString(locale)}>
                    {new Date(row.at).toDateString() === new Date().toDateString()
                      ? new Date(row.at).toLocaleTimeString(locale, { hour: "2-digit", minute: "2-digit" })
                      : new Date(row.at).toLocaleDateString(locale, { month: "short", day: "numeric" })}
                  </time>
                  {!!row.unreadCount && <span className="min-w-5 rounded-full bg-brand px-1.5 py-0.5 text-center font-semibold text-primary-foreground">
                    <span className="sr-only">{t("ยังไม่ได้อ่าน ", "Unread ")}</span>{row.unreadCount}
                  </span>}
                </span>
              </button>;
            })}
          </div>
          {!!pageable.length && <Button variant="ghost" className="m-2" disabled={loadingMore} onClick={() => void loadOlder()}>
            {loadingMore ? t("กำลังโหลด…", "Loading…") : t("โหลดบทสนทนาก่อนหน้า", "Load earlier conversations")}
          </Button>}
          {moreError && <p role="alert" className="p-2 text-xs text-danger">{t("โหลดบทสนทนาก่อนหน้าไม่ครบ", "Some older conversations could not be loaded.")}</p>}
        </div>
      </section>
      {active ? <div className={`${mobileChat ? "flex" : "hidden lg:flex"} min-h-0 min-w-0 flex-1`}>
        {renderChat(active, revision + chatTick + (active.kind === "web" ? liveChatTick : 0), () => setMobileChat(false), onRead,
          { anchor, onLatest: () => setAnchor(undefined) })}
      </div> : <div className="hidden flex-1 place-content-center justify-items-center gap-2 text-sm text-fg-2 lg:grid">
        <Inbox size={24} aria-hidden />{t("เลือกบทสนทนา", "Select a conversation")}
      </div>}
    </div>
  </>;
}
