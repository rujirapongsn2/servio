import { useEffect, useRef, useState } from "react";
import { ArrowDownToLine, ChevronDown, Copy, PanelRightClose, PanelRightOpen, Sparkles } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { isRow, type parseConversation } from "@/lib/convohub-inbox";
import { workflowRequest } from "@/lib/team-workflow";

function isMessageId(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0;
}

function parseAssist(value: unknown) {
  if (!isRow(value) || typeof value.intent !== "string" || typeof value.draft !== "string"
    || !isMessageId(value.target_message_id)
    || !Array.isArray(value.message_ids) || !value.message_ids.every(isMessageId)
    || !value.message_ids.includes(value.target_message_id)) throw new Error("Invalid assistance");
  return { intent: value.intent, draft: value.draft, messageIds: value.message_ids, targetMessageId: value.target_message_id };
}

type Message = ReturnType<typeof parseConversation>["messages"][number];
const placeholders = ["", "[image]", "[file]", "[LINE Sticker]"];

function canAnswer(message: Message) {
  return message.role === "user" && !message.attachment && !message.hasImage && !placeholders.includes(message.text.trim());
}

export function InboxAssistant({ id, open, onToggle, path, thai, messages, canInsert, canReply, canTakeOver, onInsert, onSource }: {
  id: string; open: boolean; onToggle: () => void;
  path: string; thai: boolean; messages: Message[]; canInsert: boolean; canReply: boolean; canTakeOver: boolean;
  onInsert: (text: string) => void; onSource: (message: number) => boolean;
}) {
  const t = (th: string, en: string) => thai ? th : en;
  const [result, setResult] = useState<ReturnType<typeof parseAssist> | null>(null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [selection, setSelection] = useState<number | null>(null);
  const pending = useRef<AbortController | null>(null);
  useEffect(() => () => pending.current?.abort(), []);
  const latest = messages.findLast(message => message.role === "user");
  const options = messages.filter(canAnswer).reverse();
  const latestText = latest && canAnswer(latest) ? latest : undefined;
  const target = selection === null ? latestText : options.find(message => message.id === selection);
  const current = result?.targetMessageId === target?.id ? result : null;

  function messageLabel(message: Message) {
    const at = new Date(message.at).toLocaleTimeString(thai ? "th" : "en", { hour: "2-digit", minute: "2-digit" });
    const text = message.text.replace(/\s+/g, " ").trim();
    return `${at} · ${text.length > 54 ? text.slice(0, 54) + "…" : text}`;
  }

  async function generate() {
    if (pending.current || !target) return;
    const controller = new AbortController();
    pending.current = controller;
    setBusy(true);
    setNotice("");
    setResult(null);
    try {
      const answer = parseAssist(await workflowRequest(path + "/assist", {
        method: "POST", body: JSON.stringify({ target_message_id: selection === null ? null : target.id }), signal: controller.signal,
      }));
      if (answer.targetMessageId !== target.id) throw new Error("Conversation changed");
      if (!controller.signal.aborted) setResult(answer);
    } catch (error) {
      if (!controller.signal.aborted) setNotice(error instanceof Error && error.message === "Select a customer text message"
        ? t("เลือกข้อความลูกค้าที่ต้องการตอบ", "Select the customer message to answer.")
        : t("สร้างคำแนะนำไม่สำเร็จ ลองอีกครั้ง", "Could not generate assistance. Try again."));
    } finally {
      if (!controller.signal.aborted) {
        setBusy(false);
        pending.current = null;
      }
    }
  }

  const toggleLabel = open ? t("ย่อผู้ช่วย AI", "Collapse AI Assistant") : t("ขยายผู้ช่วย AI", "Expand AI Assistant");
  return <aside aria-labelledby={`${id}-heading`} data-state={open ? "expanded" : "collapsed"}
    className={`order-first shrink-0 border-b border-border bg-surface transition-[width] duration-200 motion-reduce:transition-none xl:order-none xl:overflow-y-auto xl:border-b-0 xl:border-s ${
      open ? "xl:w-[clamp(16rem,24vw,22rem)]" : "xl:w-12"}`}>
      <div className={`flex items-center justify-between gap-2 px-3 py-2 ${open ? "" : "xl:flex-col xl:justify-start xl:gap-3 xl:px-1.5 xl:py-3"}`}>
        <h2 id={`${id}-heading`} className="m-0 flex min-w-0 items-center gap-2 font-semibold">
          {open ? <><Sparkles size={17} className="shrink-0 text-brand" aria-hidden />{t("ผู้ช่วย AI", "AI Assistant")}</>
            // Collapsed, the sparkle opens the panel too, so the rail never shows an icon that does nothing.
            : <button type="button" onClick={onToggle} aria-expanded={false} aria-controls={id} title={t("ผู้ช่วย AI: ช่วยร่างคำตอบ", "AI Assistant: drafts replies")}
              className="flex items-center gap-2 rounded-md xl:p-1.5 xl:hover:bg-hover">
              <Sparkles size={17} className="shrink-0 text-brand" aria-hidden />
              <span className="xl:sr-only">{t("ผู้ช่วย AI", "AI Assistant")}</span>
            </button>}
        </h2>
        <Button size="iconSmall" variant="ghost" aria-expanded={open} aria-controls={id} aria-label={toggleLabel}
          title={toggleLabel} onClick={onToggle} className={open ? "" : "xl:order-first"}>
          <ChevronDown aria-hidden className={`transition-transform xl:hidden ${open ? "rotate-180" : ""}`} />
          {open ? <PanelRightClose aria-hidden className="hidden xl:block" /> : <PanelRightOpen aria-hidden className="hidden xl:block" />}
        </Button>
      </div>
      <div id={id} hidden={!open}>
      <div className="grid max-h-[38dvh] gap-3 overflow-y-auto border-t border-border p-3 xl:max-h-none">
        <label className="grid min-w-0 gap-1 text-xs font-semibold">
          {t("ข้อความลูกค้าที่จะตอบ", "Customer message to answer")}
          <select value={selection !== null && !target ? "" : selection ?? ""} disabled={busy || options.length === 0}
            className="w-full min-w-0 rounded-lg border border-border bg-surface px-2 py-2 text-sm font-normal"
            onChange={event => { setSelection(event.target.value ? Number(event.target.value) : null); setNotice(""); setResult(null); }}>
            <option value="">{latestText ? t("ข้อความล่าสุด", "Latest customer text") : t("เลือกข้อความ", "Choose a message")}</option>
            {options.map(message => <option key={message.id} value={message.id}>{messageLabel(message)}</option>)}
          </select>
        </label>
        {latest?.attachment && selection === null && <p className="text-xs text-fg-2">
          {t("ข้อความล่าสุดเป็นไฟล์แนบ เลือกข้อความที่จะใช้ร่างคำตอบ", "The latest message is an attachment. Choose a text message for the draft.")}
        </p>}
        {target && <Button size="xs" variant="ghost" className="h-auto min-h-6 w-fit max-w-full justify-start whitespace-normal text-start"
          onClick={() => onSource(target.id)}>{messageLabel(target)}</Button>}
        <Button size="sm" variant="outline" className="w-fit" disabled={busy || !target} onClick={() => void generate()}>
          {busy ? t("กำลังวิเคราะห์…", "Analyzing…") : current ? t("สร้างใหม่", "Regenerate") : t("สรุปและร่างคำตอบ", "Summarize and draft")}
        </Button>
        {current && <>
          <section className="grid gap-1 rounded-lg bg-selected p-2.5">
            <h3 className="text-xs font-semibold">{t("ความต้องการของลูกค้า", "Customer intent")}</h3>
            <p className="break-words text-sm">{current.intent}</p>
            <div className="flex flex-wrap gap-1">
              {current.messageIds.filter(messageId => messageId !== current.targetMessageId).map(messageId => {
                const source = messages.find(message => message.id === messageId);
                return <Button size="xs" variant="ghost" key={messageId} className="h-auto min-h-6 max-w-full whitespace-normal text-start"
                  onClick={() => setNotice(onSource(messageId) ? "" : t("เปิดข้อความก่อนหน้าเพื่อดูแหล่งอ้างอิง", "Load earlier messages to see this source."))}>
                  {source ? messageLabel(source) : t(`ข้อความ #${messageId}`, `Message #${messageId}`)}
                </Button>;
              })}
            </div>
          </section>
          <section className="grid gap-2 rounded-lg border border-border p-2.5">
            <h3 className="text-xs font-semibold">{t("ร่างคำตอบ", "Suggested reply")}</h3>
            <p className="whitespace-pre-wrap break-words text-sm">{current.draft}</p>
            <div className="flex flex-wrap gap-1.5">
              <Button size="sm" disabled={!canInsert} onClick={() => onInsert(current.draft)}><ArrowDownToLine aria-hidden />{t("นำไปแก้ก่อนส่ง", "Insert draft")}</Button>
              <Button size="sm" variant="outline" onClick={() => void navigator.clipboard.writeText(current.draft)
                .then(() => setNotice(t("คัดลอกแล้ว", "Copied")))
                .catch(() => setNotice(t("คัดลอกไม่ได้", "Could not copy")))}><Copy aria-hidden />{t("คัดลอก", "Copy")}</Button>
            </div>
            {!canReply && <p className="text-xs text-fg-2">{canTakeOver
              ? t("รับช่วงตอบเพื่อใช้ร่างนี้ในแชต", "Take over the conversation to use this draft.")
              : t("เจ้าหน้าที่ที่ดูแลห้องนี้สามารถใช้ร่างในแชตได้", "The assigned operator can use this draft in the chat.")}</p>}
          </section>
        </>}
        {notice && <p role="status" className="text-xs text-fg-2">{notice}</p>}
      </div>
      </div>
  </aside>;
}
