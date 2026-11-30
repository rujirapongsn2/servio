"use client";

import { useEffect, useState } from "react";
import { Button } from "@/components/ui/Button";
import { getApiBaseUrl } from "@/lib/api";
import { useAdminLocale } from "@/lib/admin-locale";
import { isRow } from "@/lib/convohub-inbox";
import { LineAgentSettings } from "./LineAgentSettings";
import { SettingsSection } from "./SettingsSection";
import { WorkspaceTeams } from "./WorkspaceTeams";
import { workflowRequest } from "@/lib/team-workflow";

function parseSettings(value: unknown) {
  if (!isRow(value) || typeof value.enabled !== "boolean" || typeof value.webhook_path !== "string"
    || !/^\/api\/public\/convohub\/line\/\d+\/webhook$/.test(value.webhook_path)
    || !(value.bot_id === null || typeof value.bot_id === "string")
    || !(value.last_webhook_at === null || typeof value.last_webhook_at === "string")) {
    throw new Error("Invalid LINE settings");
  }
  return { enabled: value.enabled, botId: value.bot_id, path: value.webhook_path, verifiedAt: value.last_webhook_at };
}

const input = "mt-1 block w-full rounded-lg border border-control bg-surface px-3 py-2 text-sm text-fg";

export function RegistryLineSettings({ channelId, onSaved, workspaceId }: { channelId: number; onSaved: () => void; workspaceId: number | null }) {
  const workspaceManaged = workspaceId !== null;
  const { locale } = useAdminLocale();
  const tr = (th: string, en: string) => locale === "th" ? th : en;
  const path = `/convohub/registry/${channelId}/line/settings`;
  const [settings, setSettings] = useState<ReturnType<typeof parseSettings> | null>(null);
  const [enabled, setEnabled] = useState(false);
  const [secret, setSecret] = useState("");
  const [token, setToken] = useState("");
  const [busy, setBusy] = useState(false);
  const [teamsVersion, setTeamsVersion] = useState(0);
  const [message, setMessage] = useState<{ text: string; error: boolean; area: "load" | "connection" | "webhook" } | null>(null);
  const feedback = (area: NonNullable<typeof message>["area"]) => message?.area === area
    ? <p role={message.error ? "alert" : "status"} className={message.error ? "text-sm text-danger" : "text-sm text-fg-2"}>{message.text}</p>
    : null;

  useEffect(() => {
    const controller = new AbortController();
    workflowRequest(path, { signal: controller.signal }).then(result => {
      const next = parseSettings(result);
      if (!controller.signal.aborted) { setSettings(next); setEnabled(next.enabled); }
    }).catch(() => {
      if (!controller.signal.aborted) setMessage({ text: locale === "th" ? "โหลดการตั้งค่า LINE ไม่ได้" : "Could not load LINE settings.", error: true, area: "load" });
    });
    return () => controller.abort();
  }, [path, locale]);

  async function save() {
    if (!settings || busy) return;
    setBusy(true);
    setMessage(null);
    try {
      const next = parseSettings(await workflowRequest(path, {
        method: "PUT", body: JSON.stringify({ enabled, secret, token }),
      }));
      setSettings(next);
      setSecret("");
      setToken("");
      onSaved();
      setMessage({ text: tr("บันทึกการตั้งค่า LINE แล้ว", "LINE settings saved."), error: false, area: "connection" });
    } catch (error) {
      const reason = error instanceof Error ? error.message : "";
      const text = reason === "Could not verify LINE Access Token"
        ? tr("ตรวจสอบ Access Token ไม่สำเร็จ", "Could not verify the Access Token.")
        : reason === "This LINE account is already connected to ConvoHub"
          ? tr("บัญชี LINE นี้เชื่อมกับช่องทางอื่นใน ConvoHub แล้ว", "This LINE account is connected to another ConvoHub channel.")
          : tr("บันทึกไม่ได้ โปรดตรวจค่าและลองอีกครั้ง", "Could not save. Check the credentials and try again.");
      setMessage({ text, error: true, area: "connection" });
    } finally { setBusy(false); }
  }

  async function refresh() {
    try {
      const next = parseSettings(await workflowRequest(path));
      if (!settings) setEnabled(next.enabled);
      setSettings(next);
      setMessage(null);
    } catch { setMessage({ text: tr("ตรวจสถานะไม่ได้", "Could not refresh status."), error: true, area: settings ? "webhook" : "load" }); }
  }

  const url = settings ? `${getApiBaseUrl()}${settings.path}` : "";
  const replacing = Boolean(secret || token);
  const webhookReady = Boolean(settings?.enabled && settings.verifiedAt);
  const guideLink = "font-medium text-sky-700 underline-offset-2 hover:underline dark:text-sky-300";
  const instruction = "list-decimal space-y-1.5 pl-5 text-sm text-fg-2";

  return <section className="space-y-2" aria-label={tr("ตั้งค่า LINE", "LINE settings")}>
    <h4 className="px-1 text-sm font-semibold">{tr("ตั้งค่า LINE OA", "Set up LINE OA")}</h4>
    {!settings && <>
      {feedback("load")}
      {message?.error ? <Button type="button" variant="outline" size="sm" onClick={() => void refresh()}>
        {tr("โหลดอีกครั้ง", "Retry")}
      </Button> : <p role="status" className="text-sm text-fg-2">{tr("กำลังโหลด…", "Loading…")}</p>}
    </>}
    {settings && <>
      <SettingsSection step={1} title={tr("เชื่อมบัญชี LINE OA", "Connect a LINE OA")}
        open={!settings.enabled} status={settings.enabled ? tr("เชื่อมแล้ว", "Connected") : settings.botId ? tr("ปิดการรับข้อความ", "Receiving off") : undefined}>
        <ol className={instruction}>
          <li>{tr("เปิด Messaging API ของบัญชีใน", "Enable Messaging API for the account in")}{" "}
            <a href="https://manager.line.biz/" target="_blank" rel="noreferrer" className={guideLink}>LINE Official Account Manager</a></li>
          <li>{tr("เปิดช่องทางเดียวกันใน", "Open the same channel in")}{" "}
            <a href="https://developers.line.biz/console/" target="_blank" rel="noreferrer" className={guideLink}>LINE Developers Console</a>{" "}
            {tr("ดู Channel Secret ใน Basic settings และออก Access Token ในแท็บ Messaging API", "Find the Channel Secret in Basic settings and issue an Access Token in the Messaging API tab.")}</li>
          <li>{tr("กรอกค่าด้านล่าง เปิดรับและตอบข้อความ แล้วบันทึกการเชื่อมต่อ", "Enter both values below, enable receiving and replying, and save the connection.")}</li>
        </ol>
        <form className="space-y-3" onSubmit={event => { event.preventDefault(); void save(); }}>
          <div className="grid gap-3 sm:grid-cols-2">
            <label className="text-sm">Channel Secret<input type="password" autoComplete="new-password" className={input}
              maxLength={1024} value={secret} onChange={event => setSecret(event.target.value)} /></label>
            <label className="text-sm">Channel Access Token<input type="password" autoComplete="new-password" className={input}
              maxLength={4096} value={token} onChange={event => setToken(event.target.value)} /></label>
          </div>
          {settings.botId && <p className="text-xs text-fg-2">{tr("บันทึกค่าการเชื่อมต่อแล้ว กรอกทั้งสองช่องเมื่อต้องการเปลี่ยน", "Credentials saved. Enter both fields to replace them.")}</p>}
          <div className="flex flex-wrap items-center gap-3">
            <label className="flex items-center gap-2 text-sm"><input type="checkbox" checked={enabled}
              onChange={event => setEnabled(event.target.checked)} />{tr("เปิดรับและตอบข้อความ", "Enable receiving and replying")}</label>
            <Button type="submit" data-viewer-action-bypass={workspaceManaged} disabled={busy || ((!settings.botId || replacing) && !(secret.trim() && token.trim()))}>
              {busy ? tr("กำลังตรวจสอบ…", "Checking…") : tr("บันทึกการเชื่อมต่อ", "Save connection")}
            </Button>
          </div>
          {(message?.error || !settings.enabled) && feedback("connection")}
        </form>
      </SettingsSection>
      <SettingsSection step={2} title={tr("ตั้งค่า Webhook ใน LINE", "Set up the LINE webhook")}
        open={settings.enabled && !webhookReady} status={webhookReady ? tr("ได้รับ Webhook แล้ว", "Webhook received")
          : settings.enabled ? tr("รอตรวจสอบ", "Awaiting verification") : undefined}>
        <ol className={instruction}>
          <li>{tr("คัดลอก URL ด้านล่างไปวางที่ LINE Developers Console → Messaging API → Webhook URL แล้วกด Update",
            "Copy the URL below to LINE Developers Console → Messaging API → Webhook URL and click Update.")}</li>
          <li>{tr("หลังบันทึกการเชื่อมต่อใน ConvoHub ให้กด Verify เมื่อขึ้น Success ให้เปิด Use webhook แล้วอัปเดตสถานะด้านล่าง",
            "After saving the connection in ConvoHub, click Verify. When LINE shows Success, turn on Use webhook and refresh the status below.")}</li>
        </ol>
        <div className="flex flex-wrap items-end gap-2">
          <label className="min-w-0 flex-1 text-sm">Webhook URL
            <input readOnly className={input} value={url} onFocus={event => event.target.select()} />
          </label>
          <Button type="button" variant="outline" onClick={async () => {
            try {
              await navigator.clipboard.writeText(url);
              setMessage({ text: tr("คัดลอกแล้ว", "Copied."), error: false, area: "webhook" });
            } catch {
              setMessage({ text: tr("เลือกและคัดลอก URL จากช่องด้านซ้าย", "Select and copy the webhook URL."), error: true, area: "webhook" });
            }
          }}>{tr("คัดลอก", "Copy")}</Button>
        </div>
        <div className="flex flex-wrap items-center gap-2 text-xs text-fg-2">
          <span role="status">{settings.verifiedAt ? `${tr("ได้รับ Webhook ล่าสุด", "Last webhook")} ${new Date(settings.verifiedAt).toLocaleString(locale)}`
            : tr("รอ Webhook จาก LINE", "Waiting for a LINE webhook")}</span>
          <Button type="button" variant="ghost" size="sm" onClick={() => void refresh()}>{tr("อัปเดตสถานะ", "Refresh status")}</Button>
        </div>
        {feedback("webhook")}
      </SettingsSection>
      <SettingsSection step={3} title={tr("ทดสอบรับและตอบข้อความ", "Test receiving and replying")}>
        <ol className={instruction}>
          <li>{tr("เพิ่ม LINE OA เป็นเพื่อน แล้วส่งข้อความจากแอป LINE", "Add the LINE OA as a friend and send a message from the LINE app.")}</li>
          <li>{tr("กลับไปที่รายการช่องทาง เลือกเปิดบทสนทนา แล้วกดรับช่วงตอบในห้องทดสอบ ตรวจว่าคำตอบถึงแอป LINE",
            "Return to the channel list, open the inbox, and take over the test conversation. Verify that your reply arrives in LINE.")}</li>
          <li>{tr("ถ้าต้องใช้กลุ่ม ให้เปิด Allow account to join groups ใน LINE Official Account Manager → Account settings แล้วเชิญ OA เข้ากลุ่มทดสอบ",
            "For group chats, allow the account to join groups under LINE Official Account Manager → Account settings, then invite it to a test group.")}</li>
        </ol>
        <p className="text-sm text-fg-2">{tr("หาก LINE ส่งข้อความสำเร็จรูปซ้ำ ให้ปิด Auto-response messages ใน Response settings ของ LINE Official Account Manager",
          "If LINE sends a duplicate canned reply, turn off Auto-response messages under Response settings in LINE Official Account Manager.")}</p>
      </SettingsSection>
      <SettingsSection step={4} title={tr("การตอบด้วย AI", "AI replies")} status={tr("ไม่บังคับ", "Optional")}>
        <LineAgentSettings key={`${settings.botId ?? "draft"}/${teamsVersion}`} channelId={channelId} workspaceManaged={workspaceManaged} />
        {workspaceId !== null && <details className="rounded-lg border border-hairline px-3 py-2">
          <summary className="cursor-pointer text-sm font-medium text-brand">{tr("สร้างหรือแก้ไขทีม AI", "Create or edit AI teams")}</summary>
          <div className="pt-3"><WorkspaceTeams workspaceId={workspaceId} onChange={() => setTeamsVersion(count => count + 1)} /></div>
        </details>}
      </SettingsSection>
    </>}
    {settings?.enabled && message?.area === "connection" && !message.error && <p role="status" className="sr-only">{message.text}</p>}
  </section>;
}
