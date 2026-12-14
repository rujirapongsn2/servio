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
      status: typeof message.delivery_status === "string" ? message.delivery_status : null,
      messageType: typeof message.message_type === "string" ? message.message_type : null };
  });
  return { mode: value.mode, operator: value.operator, canReply: value.can_reply, pendingOperator: typeof value.pending_operator === "string" ? value.pending_operator : null, canOperate: value.can_operate !== false, canEnableAi: value.can_enable_ai === true, messages, before: value.next_before,
    title: typeof value.title === "string" ? value.title : null, sourceKind: sourceKind(value.source_kind),
    noteCount: typeof value.note_count === "number" ? value.note_count : 0,
    windowClosesAt: typeof value.window_closes_at === "string" ? value.window_closes_at : null };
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

export type WhatsAppNumber = {
  key: string; workspaceId: number; workspaceName: string; channelId: number; accountId: number; name: string; label: string;
  enabled: boolean; role: string; queuePath: string; threadsPath: string; templatesPath: string;
};

/** Numbers from GET /whatsapp/channels. The queue lives under the number, but a room is addressed by thread alone. */
export function parseWhatsAppNumbers(value: unknown): WhatsAppNumber[] {
  if (!Array.isArray(value)) throw new Error("Invalid WhatsApp numbers");
  return value.map((item: unknown) => {
    if (!isRow(item) || !isId(item.workspace_id) || !isId(item.channel_id) || !isId(item.account_id)
      || typeof item.name !== "string" || typeof item.account_name !== "string" || typeof item.enabled !== "boolean"
      || typeof item.workspace_name !== "string" || typeof item.role !== "string"
      || !(item.display_phone_number === null || typeof item.display_phone_number === "string")) {
      throw new Error("Invalid WhatsApp number");
    }
    const root = `/workspaces/${item.workspace_id}/whatsapp`;
    const parts = [item.name, item.display_phone_number, item.account_name];
    const label = parts.filter((part, index) => part && parts.indexOf(part) === index).join(" · ");
    return { key: `whatsapp:${item.channel_id}`, workspaceId: item.workspace_id, workspaceName: item.workspace_name,
      channelId: item.channel_id, accountId: item.account_id, name: item.name, label, enabled: item.enabled, role: item.role,
      queuePath: `${root}/channels/${item.channel_id}/conversations`, threadsPath: `${root}/threads`,
      templatesPath: `${root}/accounts/${item.account_id}/templates` };
  });
}

export type WhatsAppLink = { channelId: number; threadId: number; messageId?: number };

export function whatsappRoomHref({ channelId, threadId, messageId }: WhatsAppLink) {
  return `/admin/convohub?whatsapp_channel_id=${channelId}&thread_id=${threadId}${messageId ? `&message_id=${messageId}` : ""}`;
}

export function parseWhatsAppLink(search: string): WhatsAppLink | null {
  const params = new URLSearchParams(search);
  if (!params.has("whatsapp_channel_id")) return null;
  const [channelId, threadId] = [Number(params.get("whatsapp_channel_id")), Number(params.get("thread_id"))];
  const messageId = params.has("message_id") ? Number(params.get("message_id")) : undefined;
  if (!isId(channelId) || !isId(threadId) || (messageId !== undefined && !isId(messageId))) return null;
  return { channelId, threadId, ...(messageId && { messageId }) };
}

export type WhatsAppTemplate = { name: string; language: string; category: string; variables: number };

/** Only approved templates can be sent, so the rest are left out of the picker. */
export function parseWhatsAppTemplates(value: unknown): WhatsAppTemplate[] {
  if (!Array.isArray(value)) throw new Error("Invalid templates");
  return value.flatMap((item: unknown) => {
    if (!isRow(item) || typeof item.name !== "string" || typeof item.language !== "string"
      || typeof item.category !== "string" || typeof item.variables !== "number" || typeof item.approved !== "boolean") {
      throw new Error("Invalid template");
    }
    return item.approved ? [{ name: item.name, language: item.language, category: item.category, variables: item.variables }] : [];
  });
}

const sendStatuses = ["sending", "accepted", "delivered", "read", "failed", "unconfirmed"] as const;
export type WhatsAppSendOutcome =
  | { kind: "sent"; status: (typeof sendStatuses)[number] }
  | { kind: "refused"; reasons: string[]; alternatives: string[] }
  | { kind: "rejected"; httpStatus: number; detail: string | null };

/** Reads a send response: a stored message, a policy refusal (422 with reasons), or any other refusal. */
export function parseWhatsAppSend(httpStatus: number, value: unknown): WhatsAppSendOutcome {
  const strings = (list: unknown) => Array.isArray(list) ? list.filter((item): item is string => typeof item === "string") : [];
  if (httpStatus >= 200 && httpStatus < 300) {
    const status = sendStatuses.find(name => isRow(value) && value.status === name);
    if (status) return { kind: "sent", status };
    throw new Error("Invalid WhatsApp send result");
  }
  const detail = isRow(value) ? value.detail : null;
  if (httpStatus === 422 && isRow(detail) && Array.isArray(detail.reasons)) {
    return { kind: "refused", reasons: strings(detail.reasons), alternatives: strings(detail.alternatives) };
  }
  return { kind: "rejected", httpStatus, detail: typeof detail === "string" ? detail : null };
}

/** WhatsApp keeps no copy of a file staff sent, so its message reads "[image]" and similar. */
export function whatsappMediaKind(text: string, messageType: string | null) {
  const kind = /^\[(image|document|audio|video)\]$/.exec(text)?.[1];
  return kind && messageType && messageType !== "text" ? kind : null;
}
