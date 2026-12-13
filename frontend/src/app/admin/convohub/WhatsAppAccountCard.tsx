"use client";

import { useState } from "react";
import { Trash2 } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { getApiBaseUrl } from "@/lib/api";
import { useAdminLocale } from "@/lib/admin-locale";
import { credentialUpdate, parseWhatsAppAccount, whatsappPaths, whatsappSettingsProblem, type WhatsAppAccount } from "@/lib/convohub-whatsapp";
import { workflowRequest } from "@/lib/team-workflow";
import { SettingsSection } from "./SettingsSection";
import { WhatsAppAgent } from "./WhatsAppAgent";
import { WhatsAppTemplates } from "./WhatsAppTemplates";

const input = "mt-1 block w-full rounded-lg border border-control bg-surface px-3 py-2 text-sm text-fg";
const instruction = "list-decimal space-y-1.5 pl-5 text-sm text-fg-2";
const guideLink = "font-medium text-sky-700 underline-offset-2 hover:underline dark:text-sky-300";
const STALE = "WhatsApp credentials changed. Reload before saving.";
type Area = "credentials" | "webhook" | "numbers" | "account";

export function WhatsAppAccountCard({ workspaceId, account, onChange, onReload, onRemoved }: {
  workspaceId: number; account: WhatsAppAccount;
  onChange: (account: WhatsAppAccount) => void; onReload: () => Promise<unknown>; onRemoved: (id: number) => void;
}) {
  const { locale } = useAdminLocale();
  const thai = locale === "th";
  const tr = (th: string, en: string) => thai ? th : en;
  const paths = whatsappPaths(workspaceId);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<{ text: string; error: boolean; area: Area } | null>(null);
  const [secrets, setSecrets] = useState({ appSecret: "", accessToken: "", verifyToken: "" });
  const [number, setNumber] = useState({ name: "", phone_number_id: "", display_phone_number: "" });
  const feedback = (area: Area) => message?.area === area
    ? <p role={message.error ? "alert" : "status"} className={message.error ? "text-sm text-danger" : "text-sm text-fg-2"}>{message.text}</p>
    : null;
  const when = (iso: string) => new Date(iso).toLocaleString(thai ? "th-TH" : "en-GB", { dateStyle: "medium", timeStyle: "short" });

  async function run(area: Area, action: () => Promise<void>, fallback: string) {
    if (busy) return;
    setBusy(true);
    setMessage(null);
    try {
      await action();
    } catch (error) {
      const detail = error instanceof Error ? error.message : "";
      if (detail === STALE) await onReload().catch(() => undefined);
      setMessage({ text: whatsappSettingsProblem(detail, thai) ?? fallback, error: true, area });
    } finally { setBusy(false); }
  }

  const rotate = () => run("credentials", async () => {
    const body = credentialUpdate(account.credentialVersion, secrets);
    if (!body) return;
    onChange(parseWhatsAppAccount(await workflowRequest(paths.credentials(account.id), { method: "PUT", body: JSON.stringify(body) })));
    setSecrets({ appSecret: "", accessToken: "", verifyToken: "" });
    setMessage({ text: secrets.appSecret.trim()
      ? tr("บันทึกค่าใหม่แล้ว App Secret เดิมยังใช้ตรวจ Webhook ได้จนกว่าจะเพิกถอน", "New credentials saved. The previous App Secret still verifies webhooks until you revoke it.")
      : tr("บันทึกค่าใหม่แล้ว", "New credentials saved."), error: false, area: "credentials" });
  }, tr("บันทึกค่าใหม่ไม่ได้ ตรวจความยาวของแต่ละค่า (อย่างน้อย 16 ตัวอักษร)", "Could not save. Each value needs at least 16 characters."));

  const revokePrevious = () => {
    if (!window.confirm(tr("เพิกถอน App Secret เดิมหรือไม่?\n\nWebhook ที่ลงชื่อด้วย Secret เดิมจะถูกปฏิเสธ ทำเมื่อ Meta ใช้ Secret ใหม่แล้วเท่านั้น",
      "Revoke the previous App Secret?\n\nWebhooks signed with it will be rejected. Do this only after Meta uses the new secret."))) return;
    void run("credentials", async () => {
      onChange(parseWhatsAppAccount(await workflowRequest(paths.previousSecret(account.id, account.credentialVersion), { method: "DELETE" })));
      setMessage({ text: tr("เพิกถอน App Secret เดิมแล้ว", "Previous App Secret revoked."), error: false, area: "credentials" });
    }, tr("เพิกถอนไม่ได้", "Could not revoke the previous secret."));
  };

  const addNumber = () => run("numbers", async () => {
    onChange(parseWhatsAppAccount(await workflowRequest(paths.numbers(account.id), {
      method: "POST", body: JSON.stringify({ name: number.name.trim(), phone_number_id: number.phone_number_id.trim(), display_phone_number: number.display_phone_number.trim() }),
    })));
    setNumber({ name: "", phone_number_id: "", display_phone_number: "" });
    setMessage({ text: tr("เพิ่มเบอร์แล้ว", "Number added."), error: false, area: "numbers" });
  }, tr("เพิ่มเบอร์ไม่ได้ ตรวจ Phone number ID และเบอร์โทร", "Could not add the number. Check the Phone number ID and phone number."));

  const removeNumber = (channelId: number, label: string) => {
    if (!window.confirm(tr(`นำเบอร์ “${label}” ออกหรือไม่?\n\nServio จะหยุดรับและตอบข้อความจากเบอร์นี้ ประวัติการสนทนายังถูกเก็บไว้`,
      `Remove the number “${label}”?\n\nServio stops receiving and replying on it. Conversation history is retained.`))) return;
    void run("numbers", async () => {
      await workflowRequest(paths.number(account.id, channelId), { method: "DELETE" });
      await onReload().catch(() => undefined);
    }, tr("นำเบอร์ออกไม่ได้", "Could not remove the number."));
  };

  const disconnect = () => {
    if (!window.confirm(tr(`ตัดการเชื่อมต่อ “${account.name}” หรือไม่?\n\nค่าการเชื่อมต่อทั้งหมดจะถูกลบ ทุกเบอร์ในบัญชีจะหยุดรับและตอบข้อความ ประวัติการสนทนายังถูกเก็บไว้`,
      `Disconnect “${account.name}”?\n\nAll stored credentials are deleted and every number in the account stops receiving and replying. Conversation history is retained.`))) return;
    void run("account", async () => {
      await workflowRequest(paths.account(account.id), { method: "DELETE" });
      onRemoved(account.id);
    }, tr("ตัดการเชื่อมต่อไม่ได้", "Could not disconnect the account."));
  };

  const url = `${getApiBaseUrl()}${account.webhookPath}`;
  const live = account.numbers.filter(item => item.phoneNumberId !== null);
  const health = !account.credentialsAvailable ? "broken" : !account.lastWebhookAt ? "waiting" : live.length === 0 ? "numbers" : "ready";
  const healthText = { broken: tr("อ่านค่าการเชื่อมต่อไม่ได้", "Credentials unreadable"), waiting: tr("รอ Webhook", "Awaiting webhook"),
    numbers: tr("ยังไม่มีเบอร์", "No numbers yet"), ready: tr("พร้อมใช้งาน", "Ready") }[health];
  const healthStyle = { broken: "bg-danger/10 text-danger", waiting: "bg-warning/10 text-warning", numbers: "bg-warning/10 text-warning", ready: "bg-success/10 text-success" }[health];
  const validSecrets = account.hasPreviousSecret ? 2 : 1;

  return <article className="space-y-3 rounded-xl border border-hairline bg-surface p-4" aria-label={account.name}>
    <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
      <div className="min-w-36 flex-1">
        <h3 className="break-words font-semibold">{account.name}</h3>
        <p className="text-xs text-fg-2">WhatsApp Business Account ID {account.wabaId ?? "-"}</p>
      </div>
      <span className={`inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-xs font-medium ${healthStyle}`}>
        <span aria-hidden className="size-1.5 rounded-full bg-current" />{healthText}</span>
    </div>
    {!account.credentialsAvailable && <p role="alert" className="text-sm text-danger">{tr(
      "Servio อ่านค่าการเชื่อมต่อที่เก็บไว้ไม่ได้ จึงรับและตอบข้อความไม่ได้ ตัดการเชื่อมต่อแล้วเชื่อมบัญชีนี้ใหม่",
      "Servio cannot read the stored credentials, so it cannot receive or reply. Disconnect and connect this account again.")}</p>}

    <SettingsSection step={1} title={tr("ค่าการเชื่อมต่อ", "Credentials")}
      status={account.credentialsAvailable ? tr(`เวอร์ชัน ${account.credentialVersion} · App Secret ใช้ได้ ${validSecrets} ค่า`,
        `Version ${account.credentialVersion} · ${validSecrets} valid App Secret${validSecrets > 1 ? "s" : ""}`) : healthText}>
      <p className="text-sm text-fg-2">{tr("Servio ไม่แสดงค่าที่บันทึกไว้ กรอกเฉพาะค่าที่ต้องการเปลี่ยน ช่องที่เว้นว่างจะคงค่าเดิม",
        "Servio never shows stored values. Fill in only what you want to change; blank fields keep their current value.")}</p>
      <form className="space-y-3" onSubmit={event => { event.preventDefault(); void rotate(); }}>
        <fieldset disabled={busy || !account.credentialsAvailable} className="grid gap-3 sm:grid-cols-3">
          <label className="text-sm">{tr("App Secret ใหม่", "New App Secret")}<input type="password" autoComplete="new-password" className={input}
            minLength={16} maxLength={256} value={secrets.appSecret} onChange={event => setSecrets({ ...secrets, appSecret: event.target.value })} /></label>
          <label className="text-sm">{tr("Access Token ใหม่", "New Access Token")}<input type="password" autoComplete="new-password" className={input}
            minLength={16} maxLength={4096} value={secrets.accessToken} onChange={event => setSecrets({ ...secrets, accessToken: event.target.value })} /></label>
          <label className="text-sm">{tr("Verify Token ใหม่", "New Verify Token")}<input type="password" autoComplete="new-password" className={input}
            minLength={16} maxLength={256} value={secrets.verifyToken} onChange={event => setSecrets({ ...secrets, verifyToken: event.target.value })} /></label>
        </fieldset>
        <p className="text-xs text-fg-2">{tr("เมื่อเปลี่ยน App Secret ค่าเดิมยังใช้ตรวจ Webhook ได้จนกว่าจะเพิกถอน เพื่อไม่ให้ข้อความระหว่างเปลี่ยนตกหล่น",
          "After an App Secret change, the previous one keeps verifying webhooks until you revoke it, so no message is lost during the switch.")}</p>
        <div className="flex flex-wrap gap-2">
          <Button type="submit" variant="outline" data-viewer-action-bypass disabled={busy || !credentialUpdate(account.credentialVersion, secrets)}>
            {tr("บันทึกค่าใหม่", "Save new credentials")}</Button>
          {account.hasPreviousSecret && <Button type="button" variant="outline" className="text-danger" data-viewer-action-bypass disabled={busy} onClick={revokePrevious}>
            {tr("เพิกถอน App Secret เดิม", "Revoke previous App Secret")}</Button>}
        </div>
      </form>
      {feedback("credentials")}
    </SettingsSection>

    <SettingsSection step={2} title={tr("ตั้งค่า Webhook ใน Meta", "Set up the webhook in Meta")} open={account.credentialsAvailable && !account.lastWebhookAt}
      status={account.lastWebhookAt ? tr("ได้รับ Webhook แล้ว", "Webhook received") : tr("รอตรวจสอบ", "Awaiting verification")}>
      <ol className={instruction}>
        <li>{tr("เปิดแอปใน", "Open your app in")}{" "}<a href="https://developers.facebook.com/apps/" target="_blank" rel="noreferrer" className={guideLink}>Meta App Dashboard</a>{" "}
          {tr("ไปที่ WhatsApp → Configuration แล้วกด Edit ในส่วน Webhook", "and go to WhatsApp → Configuration, then click Edit under Webhook.")}</li>
        <li>{tr("วาง URL ด้านล่างใน Callback URL และกรอก Verify token ค่าเดียวกับที่บันทึกใน Servio แล้วกด Verify and save",
          "Paste the URL below as the Callback URL, enter the same Verify Token you saved in Servio, and click Verify and save.")}</li>
        <li>{tr("ในรายการ Webhook fields กด Subscribe ที่ messages", "Under Webhook fields, subscribe to messages.")}</li>
      </ol>
      <div className="flex flex-wrap items-end gap-2">
        <label className="min-w-0 flex-1 text-sm">Callback URL
          <input readOnly className={input} value={url} onFocus={event => event.target.select()} />
        </label>
        <Button type="button" variant="outline" onClick={async () => {
          try {
            await navigator.clipboard.writeText(url);
            setMessage({ text: tr("คัดลอกแล้ว", "Copied."), error: false, area: "webhook" });
          } catch {
            setMessage({ text: tr("เลือกและคัดลอก URL จากช่องด้านซ้าย", "Select and copy the URL from the field."), error: true, area: "webhook" });
          }
        }}>{tr("คัดลอก", "Copy")}</Button>
      </div>
      <p className="text-xs text-fg-2">{tr("Servio ไม่แสดง Verify Token ที่บันทึกไว้ ถ้าจำไม่ได้ ให้ตั้งค่าใหม่ในขั้นที่ 1 แล้วใช้ค่าใหม่ใน Meta",
        "Servio does not show the saved Verify Token. If you no longer have it, set a new one in step 1 and use that in Meta.")}</p>
      <div className="flex flex-wrap items-center gap-2 text-xs text-fg-2">
        <span role="status">{account.lastWebhookAt ? `${tr("ได้รับ Webhook ล่าสุด", "Last webhook")} ${when(account.lastWebhookAt)}`
          : tr("ยังไม่ได้รับ Webhook จาก Meta", "No webhook from Meta yet")}</span>
        <Button type="button" variant="ghost" size="sm" onClick={() => void onReload().catch(() =>
          setMessage({ text: tr("ตรวจสถานะไม่ได้", "Could not refresh status."), error: true, area: "webhook" }))}>{tr("อัปเดตสถานะ", "Refresh status")}</Button>
      </div>
      {feedback("webhook")}
    </SettingsSection>

    <SettingsSection step={3} title={tr("เบอร์ WhatsApp และการตอบด้วย AI", "WhatsApp numbers and AI replies")} open={account.credentialsAvailable && live.length === 0}
      status={live.length ? tr(`${live.length} เบอร์`, `${live.length} number${live.length > 1 ? "s" : ""}`) : tr("ยังไม่มีเบอร์", "No numbers yet")}>
      {live.length > 0 && <ul className="m-0 list-none! space-y-2 p-0!">{live.map(item => {
        const label = `${item.name} · ${item.displayPhoneNumber}`;
        return <li key={item.channelId} className="space-y-2 rounded-lg border border-hairline p-3">
          <div className="flex flex-wrap items-center gap-2">
            <div className="min-w-36 flex-1">
              <p className="break-words text-sm font-medium">{item.name}</p>
              <p className="text-xs text-fg-2">{item.displayPhoneNumber} · Phone number ID {item.phoneNumberId}</p>
            </div>
            <Button type="button" variant="ghost" size="sm" className="text-danger" data-viewer-action-bypass disabled={busy}
              aria-label={`${tr("นำเบอร์ออก", "Remove number")} ${label}`} onClick={() => removeNumber(item.channelId, label)}><Trash2 aria-hidden />{tr("นำออก", "Remove")}</Button>
          </div>
          <WhatsAppAgent workspaceId={workspaceId} channelId={item.channelId} label={label} />
        </li>;
      })}</ul>}
      <form className="space-y-3 rounded-lg border border-hairline p-3" onSubmit={event => { event.preventDefault(); void addNumber(); }}>
        <p className="text-sm font-medium">{tr("เพิ่มเบอร์", "Add a number")}</p>
        <p className="text-xs text-fg-2">{tr("ดู Phone number ID ได้ที่ Meta App Dashboard → WhatsApp → API Setup", "Find the Phone number ID in Meta App Dashboard → WhatsApp → API Setup.")}</p>
        <fieldset disabled={busy || !account.credentialsAvailable} className="grid gap-3 sm:grid-cols-3">
          <label className="text-sm">{tr("ชื่อที่เจ้าหน้าที่เห็น", "Name staff see")}<input className={input} required maxLength={120}
            placeholder={tr("ฝ่ายขาย", "Sales")} value={number.name} onChange={event => setNumber({ ...number, name: event.target.value })} /></label>
          <label className="text-sm">Phone number ID<input className={input} required maxLength={32} pattern="[A-Za-z0-9_]+" inputMode="numeric"
            value={number.phone_number_id} onChange={event => setNumber({ ...number, phone_number_id: event.target.value })} /></label>
          <label className="text-sm">{tr("เบอร์โทร", "Phone number")}<input className={input} required maxLength={24} pattern="\+?[0-9 ]{5,24}" inputMode="tel"
            placeholder="+66 81 234 5678" value={number.display_phone_number} onChange={event => setNumber({ ...number, display_phone_number: event.target.value })} /></label>
        </fieldset>
        <Button type="submit" variant="outline" data-viewer-action-bypass
          disabled={busy || !account.credentialsAvailable || !number.name.trim() || !number.phone_number_id.trim() || !number.display_phone_number.trim()}>
          {tr("เพิ่มเบอร์", "Add number")}</Button>
      </form>
      {feedback("numbers")}
    </SettingsSection>

    <SettingsSection step={4} title={tr("เทมเพลตข้อความ", "Message templates")} status={tr("ใช้เมื่อเกิน 24 ชั่วโมง", "For replies after 24 hours")}>
      <WhatsAppTemplates path={paths.templates(account.id)} />
    </SettingsSection>

    <div className="border-t border-hairline pt-3">
      <Button type="button" variant="outline" size="sm" className="text-danger" data-admin-write="true" data-viewer-action-bypass disabled={busy} onClick={disconnect}>
        <Trash2 aria-hidden />{tr("ตัดการเชื่อมต่อบัญชี", "Disconnect account")}</Button>
      {feedback("account")}
    </div>
  </article>;
}
