import { isRow, type WhatsAppNumber } from "./convohub-inbox";

const isId = (value: unknown): value is number => typeof value === "number" && Number.isSafeInteger(value) && value > 0;
const isText = (value: unknown): value is string => typeof value === "string";
const isOptionalText = (value: unknown): value is string | null => value === null || typeof value === "string";

export type WhatsAppAccountNumber = { channelId: number; name: string; phoneNumberId: string | null; displayPhoneNumber: string };
export type WhatsAppAccount = {
  id: number; name: string; wabaId: string | null; enabled: boolean; credentialVersion: number;
  /** False when the stored secrets no longer decrypt: the owner can only disconnect the account. */
  credentialsAvailable: boolean; hasPreviousSecret: boolean; lastWebhookAt: string | null; webhookPath: string;
  numbers: WhatsAppAccountNumber[];
};

function parseAccountNumber(value: unknown): WhatsAppAccountNumber {
  if (!isRow(value) || !isId(value.channel_id) || !isText(value.name) || !isOptionalText(value.phone_number_id)
    || !isText(value.display_phone_number)) throw new Error("Invalid WhatsApp number");
  return { channelId: value.channel_id, name: value.name, phoneNumberId: value.phone_number_id, displayPhoneNumber: value.display_phone_number };
}

/** One account as the API describes it. Secrets are never part of the reply, only whether they exist. */
export function parseWhatsAppAccount(value: unknown): WhatsAppAccount {
  if (!isRow(value) || !isId(value.id) || !isText(value.name) || !isOptionalText(value.waba_id) || typeof value.enabled !== "boolean"
    || !isId(value.credential_version) || typeof value.credentials_available !== "boolean"
    || typeof value.has_previous_secret !== "boolean" || !isOptionalText(value.last_webhook_at)
    || !isText(value.webhook_path) || value.webhook_path !== `/api/public/convohub/whatsapp/${value.id}/webhook`
    || !Array.isArray(value.numbers)) throw new Error("Invalid WhatsApp account");
  return { id: value.id, name: value.name, wabaId: value.waba_id, enabled: value.enabled, credentialVersion: value.credential_version,
    credentialsAvailable: value.credentials_available, hasPreviousSecret: value.has_previous_secret,
    lastWebhookAt: value.last_webhook_at, webhookPath: value.webhook_path, numbers: value.numbers.map(parseAccountNumber) };
}

export function parseWhatsAppAccounts(value: unknown): WhatsAppAccount[] {
  if (!Array.isArray(value)) throw new Error("Invalid WhatsApp accounts");
  return value.map(parseWhatsAppAccount);
}

export const templateCategories = ["utility", "marketing", "authentication"] as const;
export type TemplateCategory = typeof templateCategories[number];
export type WhatsAppTemplateRecord = { id: number; name: string; language: string; category: TemplateCategory; variables: number; approved: boolean };

export function parseWhatsAppTemplateRecord(value: unknown): WhatsAppTemplateRecord {
  const category = isRow(value) ? templateCategories.find(name => name === value.category) : undefined;
  if (!isRow(value) || !isId(value.id) || !isText(value.name) || !isText(value.language) || !category
    || typeof value.variables !== "number" || typeof value.approved !== "boolean") throw new Error("Invalid template");
  return { id: value.id, name: value.name, language: value.language, category, variables: value.variables, approved: value.approved };
}

/** Every recorded template, approved or not; the reply picker shows only the approved ones. */
export function parseWhatsAppTemplateRecords(value: unknown): WhatsAppTemplateRecord[] {
  if (!Array.isArray(value)) throw new Error("Invalid templates");
  return value.map(parseWhatsAppTemplateRecord);
}

export type WhatsAppAgentBinding = { teamId: number | null; teams: { id: number; name: string }[] };

export function parseWhatsAppAgent(value: unknown): WhatsAppAgentBinding {
  if (!isRow(value) || !(value.team_id === null || isId(value.team_id)) || !Array.isArray(value.teams)) throw new Error("Invalid Team Agent binding");
  const teams = value.teams.map((team: unknown) => {
    if (!isRow(team) || !isId(team.id) || !isText(team.name)) throw new Error("Invalid team");
    return { id: team.id, name: team.name };
  });
  return { teamId: value.team_id, teams };
}

export type CredentialDraft = { appSecret: string; accessToken: string; verifyToken: string };

/** The rotation body: only the fields the owner filled in change. Null when nothing was entered. */
export function credentialUpdate(credentialVersion: number, draft: CredentialDraft) {
  const changes = Object.fromEntries(([["app_secret", draft.appSecret], ["access_token", draft.accessToken], ["verify_token", draft.verifyToken]] as const)
    .filter(([, value]) => value.trim()).map(([key, value]) => [key, value.trim()]));
  return Object.keys(changes).length ? { credential_version: credentialVersion, ...changes } : null;
}

export function whatsappPaths(workspaceId: number) {
  const root = `/workspaces/${workspaceId}/whatsapp`;
  const account = (id: number) => `${root}/accounts/${id}`;
  return {
    accounts: `${root}/accounts`,
    account,
    credentials: (id: number) => `${account(id)}/credentials`,
    previousSecret: (id: number, credentialVersion: number) => `${account(id)}/previous-secret?credential_version=${credentialVersion}`,
    numbers: (id: number) => `${account(id)}/numbers`,
    number: (id: number, channelId: number) => `${account(id)}/numbers/${channelId}`,
    templates: (id: number) => `${account(id)}/templates`,
    template: (id: number, templateId: number) => `${account(id)}/templates/${templateId}`,
    agent: (channelId: number) => `${root}/channels/${channelId}/agent`,
  };
}

/** Numbers this person may bind a Team Agent on in Workspaces they do not own; owned ones appear under their account. */
export function managedElsewhere(numbers: WhatsAppNumber[], ownedWorkspaceIds: number[]) {
  return numbers.filter(number => (number.role === "owner" || number.role === "manager") && !ownedWorkspaceIds.includes(number.workspaceId));
}

/** A random verify token for Meta's webhook form; the owner copies it into Meta before Servio stores it. */
export function newVerifyToken() {
  const bytes = crypto.getRandomValues(new Uint8Array(24));
  return Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
}

/** Server refusals worth explaining; anything else falls back to the caller's generic message. */
export function whatsappSettingsProblem(detail: string, thai: boolean): string | null {
  const tr = (th: string, en: string) => thai ? th : en;
  switch (detail) {
    case "This WhatsApp Business Account is already connected":
      return tr("บัญชี WhatsApp Business นี้เชื่อมกับ Servio แล้ว", "This WhatsApp Business Account is already connected to Servio.");
    case "This WhatsApp phone number is already connected":
      return tr("เบอร์นี้เชื่อมกับ Servio แล้ว", "This phone number is already connected to Servio.");
    case "WhatsApp credentials changed. Reload before saving.":
      return tr("มีคนเปลี่ยนค่าการเชื่อมต่อไปก่อนแล้ว โหลดข้อมูลล่าสุดแล้วลองอีกครั้ง", "Someone changed these credentials first. The latest details are loaded; try again.");
    case "WhatsApp credentials are unavailable":
    case "WhatsApp credential storage is unavailable":
      return tr("อ่านค่าการเชื่อมต่อที่เก็บไว้ไม่ได้ ตัดการเชื่อมต่อแล้วเชื่อมบัญชีใหม่", "Servio cannot read the stored credentials. Disconnect and connect the account again.");
    case "Team Agent is unavailable":
      return tr("ทีมนี้เลือกไม่ได้แล้ว โหลดรายการทีมใหม่", "This team can no longer be selected. Reload the team list.");
    default:
      return null;
  }
}
