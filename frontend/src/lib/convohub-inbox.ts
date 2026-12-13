import { parseKnowledgeProductCarousel } from "./product-presentations";

type Row = Record<string, unknown>;
type Mode = "AI" | "MANUAL" | "OFFLINE";
type Channel = { id: number; name: string; active: boolean; type: "web_widget" | "line" | "facebook"; inboxAvailable: boolean };

export function isRow(value: unknown): value is Row {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function isId(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0;
}

function sourceKind(value: unknown): "user" | "group" | null {
  return value === "user" || value === "group" ? value : null;
}

function isMode(value: unknown): value is Mode {
  return value === "AI" || value === "MANUAL" || value === "OFFLINE";
}

export function parseChannels(value: unknown): Channel[] {
  if (!Array.isArray(value)) throw new Error("Invalid channel list");
  return value.map<Channel>((item: unknown) => {
    if (!isRow(item) || !isId(item.id) || typeof item.name !== "string" || typeof item.active !== "boolean") {
      throw new Error("Invalid channel");
    }
    const type = item.channel_type;
    if (type !== "web_widget" && type !== "line" && type !== "facebook") throw new Error("Unknown channel type");
    return { id: item.id, name: item.name, active: item.active, type,
      inboxAvailable: type === "web_widget" || (type === "line" && item.inbox_available === true) };
  });
}

export function parseQueue(value: unknown) {
  if (!isRow(value) || !Array.isArray(value.items) || !(value.next_before === null || isId(value.next_before))) {
    throw new Error("Invalid conversation list");
  }
  return {
    before: value.next_before,
    items: value.items.map((item: unknown) => {
      if (!isRow(item) || !isId(item.id) || typeof item.last_message !== "string"
        || typeof item.last_at !== "string" || !isMode(item.mode)
        || !(item.operator === null || typeof item.operator === "string")) throw new Error("Invalid conversation");
      return { id: item.id, preview: item.last_message, at: item.last_at, mode: item.mode, operator: item.operator,
        title: typeof item.title === "string" ? item.title : null, sourceKind: sourceKind(item.source_kind),
        waitingCount: isId(item.waiting_count) ? item.waiting_count : 0, unreadCount: isId(item.unread_count) ? item.unread_count : 0 };
    }),
  };
}

export function parseConversation(value: unknown) {
  if (!isRow(value) || !isMode(value.mode) || typeof value.can_reply !== "boolean"
    || !(value.operator === null || typeof value.operator === "string")
    || !Array.isArray(value.messages) || !(value.next_before === null || isId(value.next_before))) {
    throw new Error("Invalid conversation");
  }
  const messages = value.messages.map((message: unknown) => {
    if (!isRow(message) || !isId(message.id) || typeof message.text !== "string"
      || typeof message.at !== "string" || !(message.role === "user" || message.role === "assistant")
      || !(message.sender === null || typeof message.sender === "string")) throw new Error("Invalid message");
    return { id: message.id, text: message.text, at: message.at, role: message.role, sender: message.sender,
      senderKey: typeof message.sender_key === "string" ? message.sender_key : null,
      hasImage: message.has_image === true,
      carousel: message.role === "assistant" ? parseKnowledgeProductCarousel(message.carousel) : null,
      attachment: message.attachment == null ? null : parseAttachment(message.attachment),
      status: typeof message.delivery_status === "string" ? message.delivery_status : null };
  });
  return { mode: value.mode, operator: value.operator, canReply: value.can_reply, canOperate: value.can_operate !== false, canEnableAi: value.can_enable_ai === true, messages, before: value.next_before,
    title: typeof value.title === "string" ? value.title : null, sourceKind: sourceKind(value.source_kind),
    noteCount: typeof value.note_count === "number" ? value.note_count : 0 };
}

export function parseAttachment(value: unknown) {
  if (!isRow(value) || (value.kind !== "image" && value.kind !== "file") || typeof value.name !== "string"
    || typeof value.status !== "string" || !(value.size === null || isId(value.size))) throw new Error("Invalid attachment");
  const kind: "image" | "file" = value.kind;
  return { kind, name: value.name, status: value.status, size: value.size };
}

export function parseAttachmentList(value: unknown) {
  if (!isRow(value) || !Array.isArray(value.items) || !(value.next_before === null || isId(value.next_before))) {
    throw new Error("Invalid attachments");
  }
  return { before: value.next_before, items: value.items.map((item: unknown) => {
    if (!isRow(item) || !isId(item.message_id) || !isId(item.thread_id)
      || typeof item.at !== "string" || !(item.title === null || typeof item.title === "string")) throw new Error("Invalid attachment source");
    return { ...parseAttachment(item), messageId: item.message_id, threadId: item.thread_id,
      title: item.title, room: sourceKind(item.room), at: item.at };
  }) };
}
