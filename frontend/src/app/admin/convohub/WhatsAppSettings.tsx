"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { Plus } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { useAdminLocale } from "@/lib/admin-locale";
import { parseWhatsAppNumbers, type WhatsAppNumber } from "@/lib/convohub-inbox";
import { managedElsewhere, newVerifyToken, parseWhatsAppAccount, parseWhatsAppAccounts, whatsappPaths, whatsappSettingsProblem, type WhatsAppAccount } from "@/lib/convohub-whatsapp";
import { workflowRequest } from "@/lib/team-workflow";
import { WhatsAppAccountCard } from "./WhatsAppAccountCard";
import { WhatsAppAgent } from "./WhatsAppAgent";
import { WorkspaceTeams } from "./WorkspaceTeams";
import { useOwnedWorkspaces } from "./WorkspaceMove";

const input = "mt-1 block w-full rounded-lg border border-control bg-surface px-3 py-2 text-sm text-fg";
const instruction = "list-decimal space-y-1.5 pl-5 text-sm text-fg-2";
const guideLink = "font-medium text-sky-700 underline-offset-2 hover:underline dark:text-sky-300";

/**
 * WhatsApp Business accounts live per Workspace and only the Workspace owner manages them.
 * Managers of a number in someone else's Workspace can still choose its Team Agent here.
 */
export function WhatsAppSettings() {
  const { locale } = useAdminLocale();
  const thai = locale === "th";
  const tr = (th: string, en: string) => thai ? th : en;
  const [owned, retryOwned] = useOwnedWorkspaces();
  const [chosen, setChosen] = useState<number>();
  const [numbers, setNumbers] = useState<WhatsAppNumber[]>([]);
  const workspaces = Array.isArray(owned) ? owned : [];
  const workspace = workspaces.find(item => item.id === chosen) ?? workspaces[0];
  const managed = managedElsewhere(numbers, workspaces.map(item => item.id));

  useEffect(() => {
    const controller = new AbortController();
    workflowRequest("/whatsapp/channels", { signal: controller.signal }).then(parseWhatsAppNumbers)
      .then(rows => { if (!controller.signal.aborted) setNumbers(rows); })
      .catch(() => undefined);
    return () => controller.abort();
  }, []);

  if (owned !== null && owned !== "failed" && owned.length === 0 && managed.length === 0) return null;
  return <section className="space-y-4" aria-labelledby="hub-whatsapp-heading">
    <div className="min-w-0">
      <h2 id="hub-whatsapp-heading" className="font-semibold">WhatsApp Business</h2>
      <p className="mt-0.5 text-sm text-fg-2">{tr(
        "เชื่อมบัญชี WhatsApp Business ของแต่ละ Workspace เจ้าของ Workspace จัดการบัญชีและเบอร์ เจ้าของและผู้จัดการเลือกทีม AI ที่ตอบแต่ละเบอร์ได้",
        "Connect WhatsApp Business accounts to a Workspace. The Workspace owner manages accounts and numbers; owners and managers choose the AI team that answers each number.")}</p>
    </div>
    {owned === "failed" && <div role="alert" className="flex flex-wrap items-center gap-2 text-sm text-danger">
      <span>{tr("โหลดรายการ Workspace ไม่สำเร็จ", "Could not load your workspaces.")}</span>
      <Button type="button" variant="outline" size="sm" onClick={retryOwned}>{tr("ลองอีกครั้ง", "Try again")}</Button>
    </div>}
    {owned === null && <p role="status" className="text-sm text-fg-2">{tr("กำลังโหลด…", "Loading…")}</p>}
    {workspaces.length > 1 && <label className="block max-w-sm text-sm">Workspace
      <select className={input} value={workspace?.id} onChange={event => setChosen(Number(event.target.value))}>
        {workspaces.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
      </select>
    </label>}
    {workspace && <WorkspaceAccounts key={workspace.id} workspaceId={workspace.id} workspaceName={workspace.name} />}
    {managed.length > 0 && <div className="space-y-2">
      <h3 className="text-sm font-semibold">{tr("เบอร์ที่คุณดูแลใน Workspace อื่น", "Numbers you manage in other workspaces")}</h3>
      <ul className="m-0 list-none! space-y-2 p-0!">{managed.map(number =>
        <li key={number.channelId} className="space-y-2 rounded-xl border border-hairline bg-surface p-4">
          <div>
            <p className="break-words text-sm font-medium">{number.label}</p>
            <p className="text-xs text-fg-2">{number.workspaceName}</p>
          </div>
          <WhatsAppAgent workspaceId={number.workspaceId} channelId={number.channelId} label={number.label} />
        </li>)}</ul>
    </div>}
  </section>;
}

function WorkspaceAccounts({ workspaceId, workspaceName }: { workspaceId: number; workspaceName: string }) {
  const { locale } = useAdminLocale();
  const thai = locale === "th";
  const tr = (th: string, en: string) => thai ? th : en;
  const path = whatsappPaths(workspaceId).accounts;
  const [accounts, setAccounts] = useState<WhatsAppAccount[] | null>(null);
  const [failure, setFailure] = useState(false);
  const [connecting, setConnecting] = useState(false);
  const [teamsVersion, setTeamsVersion] = useState(0);
  const load = useCallback(async (signal?: AbortSignal) => {
    const next = parseWhatsAppAccounts(await workflowRequest(path, { signal }));
    if (!signal?.aborted) { setAccounts(next); setFailure(false); }
  }, [path]);
  const reload = useCallback(() => load().catch(error => { setFailure(true); throw error; }), [load]);
  useEffect(() => {
    const controller = new AbortController();
    load(controller.signal).catch(() => { if (!controller.signal.aborted) setFailure(true); });
    return () => controller.abort();
  }, [load]);

  if (failure && accounts === null) return <div role="alert" className="space-y-2 text-sm text-danger">
    <p>{tr("โหลดบัญชี WhatsApp ไม่สำเร็จ", "Could not load WhatsApp accounts.")}</p>
    <Button variant="outline" onClick={() => void reload().catch(() => undefined)}>{tr("ลองอีกครั้ง", "Retry")}</Button>
  </div>;
  if (accounts === null) return <p role="status" className="text-sm text-fg-2">{tr("กำลังโหลดบัญชี WhatsApp…", "Loading WhatsApp accounts…")}</p>;
  return <div className="space-y-3">
    {accounts.length === 0 && !connecting && <p className="rounded-xl border border-hairline bg-surface p-5 text-sm text-fg-2">
      {tr(`ยังไม่มีบัญชี WhatsApp ใน Workspace ${workspaceName}`, `No WhatsApp account in the ${workspaceName} workspace yet.`)}</p>}
    {accounts.map(account => <WhatsAppAccountCard key={`${account.id}/${teamsVersion}`} workspaceId={workspaceId} account={account} onReload={reload}
      onChange={next => setAccounts(current => current?.map(item => item.id === next.id ? next : item) ?? null)}
      onRemoved={id => setAccounts(current => current?.filter(item => item.id !== id) ?? null)} />)}
    {connecting ? <ConnectAccount path={path} onClose={() => setConnecting(false)} onConnected={account => {
      setAccounts(current => [...(current ?? []), account]);
      setConnecting(false);
    }} /> : <Button data-viewer-action-bypass onClick={() => setConnecting(true)}><Plus />{tr("เชื่อมบัญชี WhatsApp", "Connect WhatsApp account")}</Button>}
    <details className="rounded-lg border border-hairline bg-surface px-3 py-2">
      <summary className="cursor-pointer text-sm font-medium text-brand">{tr("สร้างหรือแก้ไขทีม AI", "Create or edit AI teams")}</summary>
      <div className="pt-3"><WorkspaceTeams workspaceId={workspaceId} onChange={() => setTeamsVersion(count => count + 1)} /></div>
    </details>
  </div>;
}

const emptyDraft = { name: "", waba_id: "", app_secret: "", access_token: "", verify_token: "" };

function ConnectAccount({ path, onClose, onConnected }: { path: string; onClose: () => void; onConnected: (account: WhatsAppAccount) => void }) {
  const { locale } = useAdminLocale();
  const thai = locale === "th";
  const tr = (th: string, en: string) => thai ? th : en;
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => { heading.current?.focus(); }, []);
  const [draft, setDraft] = useState(emptyDraft);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const field = (key: keyof typeof emptyDraft) => ({ value: draft[key], onChange: (event: { target: { value: string } }) => setDraft({ ...draft, [key]: event.target.value }) });

  async function save() {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      const body = Object.fromEntries(Object.entries(draft).map(([key, value]) => [key, value.trim()]));
      onConnected(parseWhatsAppAccount(await workflowRequest(path, { method: "POST", body: JSON.stringify(body) })));
    } catch (failure) {
      setError(whatsappSettingsProblem(failure instanceof Error ? failure.message : "", thai)
        ?? tr("เชื่อมบัญชีไม่ได้ ตรวจค่าที่กรอก (Secret และ Token ต้องยาวอย่างน้อย 16 ตัวอักษร)", "Could not connect. Check the values; secrets and tokens need at least 16 characters."));
    } finally { setBusy(false); }
  }

  return <form className="space-y-3 rounded-xl border border-hairline bg-surface p-4" onSubmit={event => { event.preventDefault(); void save(); }}>
    <h3 ref={heading} tabIndex={-1} className="font-semibold outline-none">{tr("เชื่อมบัญชี WhatsApp Business", "Connect a WhatsApp Business account")}</h3>
    <ol className={instruction}>
      <li>{tr("ใน", "In")}{" "}<a href="https://business.facebook.com/settings/whatsapp-business-accounts" target="_blank" rel="noreferrer" className={guideLink}>Meta Business Settings</a>{" "}
        {tr("→ WhatsApp accounts คัดลอก WhatsApp Business Account ID", "→ WhatsApp accounts, copy the WhatsApp Business Account ID.")}</li>
      <li>{tr("ใน", "In")}{" "}<a href="https://developers.facebook.com/apps/" target="_blank" rel="noreferrer" className={guideLink}>Meta App Dashboard</a>{" "}
        {tr("→ App settings → Basic คัดลอก App Secret", "→ App settings → Basic, copy the App Secret.")}</li>
      <li>{tr("ออก Access Token ถาวรของ System user ที่มีสิทธิ์ whatsapp_business_messaging และ whatsapp_business_management",
        "Issue a permanent System user access token with the whatsapp_business_messaging and whatsapp_business_management permissions.")}</li>
      <li>{tr("ตั้ง Verify Token เอง หรือกดสร้าง แล้วเก็บไว้ใช้ตอนตั้งค่า Webhook ใน Meta Servio จะไม่แสดงค่านี้อีกหลังบันทึก",
        "Choose a Verify Token or generate one, and keep it for the webhook setup in Meta. Servio will not show it again after saving.")}</li>
    </ol>
    <fieldset disabled={busy} className="grid gap-3 sm:grid-cols-2">
      <label className="text-sm">{tr("ชื่อบัญชีใน Servio", "Account name in Servio")}<input className={input} required maxLength={120} {...field("name")} /></label>
      <label className="text-sm">WhatsApp Business Account ID<input className={input} required maxLength={32} pattern="[A-Za-z0-9_]+" inputMode="numeric" {...field("waba_id")} /></label>
      <label className="text-sm">App Secret<input type="password" autoComplete="new-password" className={input} required minLength={16} maxLength={256} {...field("app_secret")} /></label>
      <label className="text-sm">Access Token<input type="password" autoComplete="new-password" className={input} required minLength={16} maxLength={4096} {...field("access_token")} /></label>
      <div className="flex items-end gap-2 sm:col-span-2">
        <label className="min-w-0 flex-1 text-sm">Verify Token<input className={input} required minLength={16} maxLength={256} autoComplete="off" spellCheck={false} {...field("verify_token")} /></label>
        <Button type="button" variant="outline" onClick={() => setDraft({ ...draft, verify_token: newVerifyToken() })}>{tr("สร้าง", "Generate")}</Button>
      </div>
    </fieldset>
    <div className="flex gap-2">
      <Button type="submit" data-viewer-action-bypass disabled={busy || Object.values(draft).some(value => !value.trim())}>
        {busy ? tr("กำลังบันทึก…", "Saving…") : tr("เชื่อมบัญชี", "Connect account")}</Button>
      <Button type="button" variant="outline" disabled={busy} onClick={onClose}>{tr("ยกเลิก", "Cancel")}</Button>
    </div>
    {error && <p role="alert" className="text-sm text-danger">{error}</p>}
  </form>;
}
