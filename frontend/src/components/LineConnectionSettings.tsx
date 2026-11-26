"use client";

import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { Copy, RefreshCw, X } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { useAdminLocale } from "@/lib/admin-locale";
import { getApiBaseUrl } from "@/lib/api";
import { workflowRequest } from "@/lib/team-workflow";
import { isRow } from "@/lib/convohub-inbox";

function parseSetup(value: unknown) {
  if (!isRow(value)
    || typeof value.name !== "string" || typeof value.channel_id !== "string" || typeof value.bot_user_id !== "string"
    || typeof value.secret_saved !== "boolean" || typeof value.token_saved !== "boolean"
    || typeof value.active !== "boolean" || typeof value.pilot_enabled !== "boolean"
    || typeof value.team_active !== "boolean" || typeof value.schema_ready !== "boolean"
    || typeof value.s3_configured !== "boolean" || typeof value.webhook_path !== "string"
    || !(value.last_webhook_at === null || typeof value.last_webhook_at === "string")
    || !(value.last_message_at === null || typeof value.last_message_at === "string")
  ) throw new Error("Invalid LINE setup");
  return {
    name: value.name, channelId: value.channel_id, botId: value.bot_user_id, active: value.active,
    secretSaved: value.secret_saved, tokenSaved: value.token_saved, pilot: value.pilot_enabled,
    schema: value.schema_ready, teamActive: value.team_active, storage: value.s3_configured,
    webhookPath: value.webhook_path, webhookAt: value.last_webhook_at, messageAt: value.last_message_at,
  };
}

function draftFrom(saved: ReturnType<typeof parseSetup>) {
  return { name: saved.name, channelId: saved.channelId, botId: saved.botId, active: saved.active, secret: "", token: "" };
}

type Setup = ReturnType<typeof parseSetup>;
type Draft = ReturnType<typeof draftFrom>;
type State = { kind: "loading" | "failed" } | { kind: "ready"; saved: Setup; draft: Draft };
type Team = { id: number; name: string };
const control = "mt-1.5 w-full rounded-lg border border-control bg-surface px-3 py-2 text-sm text-fg focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand";

export function LineConnectionSettings({ teams, teamId, onTeamChange, onClose, onSaved }: {
  teams: Team[]; teamId: number | null; onTeamChange: (team: number | null) => void; onClose: () => void; onSaved: () => void;
}) {
  const { locale } = useAdminLocale();
  const th = locale === "th";
  return <section className="space-y-4 rounded-xl border border-hairline bg-surface p-4 sm:p-6" aria-labelledby="line-setup-title">
    <header className="flex items-start justify-between gap-3">
      <h2 id="line-setup-title" className="font-semibold">{th ? "ตั้งค่า LINE สำหรับ ConvoHub" : "Set up LINE for ConvoHub"}</h2>
      <Button variant="ghost" size="icon" onClick={onClose} aria-label={th ? "ปิดการตั้งค่า LINE" : "Close LINE setup"}><X /></Button>
    </header>
    <label className="block max-w-sm text-sm font-medium">{th ? "ทีม" : "Team"}
      <select className={control} value={teamId ?? ""} onChange={event => onTeamChange(event.target.value ? Number(event.target.value) : null)}>
        <option value="">{th ? "เลือกทีม" : "Select a team"}</option>
        {teams.map(team => <option key={team.id} value={team.id}>{team.name}</option>)}
      </select>
    </label>
    {teamId !== null && <LineTeamSettings key={teamId} teamId={teamId} onSaved={onSaved} />}
  </section>;
}

function LineTeamSettings({ teamId, onSaved }: { teamId: number; onSaved: () => void }) {
  const { locale } = useAdminLocale();
  const th = locale === "th";
  const tr = (thai: string, english: string) => th ? thai : english;
  const [state, setState] = useState<State>({ kind: "loading" });
  const [busy, setBusy] = useState<"save" | "check" | "refresh" | null>(null);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [test, setTest] = useState<{ text: string; passed: boolean } | null>(null);
  const path = `/team-agents/${teamId}/convohub/line-setup`;
  const load = useCallback(async (signal?: AbortSignal) => {
    try {
      const saved = parseSetup(await workflowRequest(path, { signal }));
      if (!signal?.aborted) setState({ kind: "ready", saved, draft: draftFrom(saved) });
    } catch {
      if (!signal?.aborted) setState({ kind: "failed" });
    }
  }, [path]);
  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);
  if (state.kind === "loading") return <p role="status" className="text-sm text-fg-2">{tr("กำลังโหลด…", "Loading…")}</p>;
  if (state.kind === "failed") return <div className="space-y-2"><p role="alert" className="text-sm text-danger">
    {tr("เปิดการตั้งค่าไม่ได้ โปรดตรวจสิทธิ์ผู้ดูแลทีม", "Could not open settings. Check your team admin access.")}</p>
    <Button variant="outline" onClick={() => void load()}>{tr("ลองอีกครั้ง", "Retry")}</Button>
  </div>;
  if (state.kind !== "ready") return null;
  const { saved, draft } = state;
  const ready = saved.pilot && saved.schema && saved.teamActive;
  const dirty = JSON.stringify(draft) !== JSON.stringify(draftFrom(saved));
  const patch = (changes: Partial<Draft>) => {
    setState({ ...state, draft: { ...draft, ...changes } });
    setTest(null);
    setNotice("");
  };
  const webhook = new URL(saved.webhookPath, getApiBaseUrl()).href;

  async function save() {
    setBusy("save");
    setError("");
    setTest(null);
    try {
      const value = parseSetup(await workflowRequest(path, { method: "PUT", body: JSON.stringify({
        name: draft.name, channel_id: draft.channelId, bot_user_id: draft.botId, active: draft.active,
        channel_secret: draft.secret, channel_access_token: draft.token,
      }) }));
      setState({ kind: "ready", saved: value, draft: draftFrom(value) });
      setNotice(tr("บันทึกแล้ว", "Saved"));
      onSaved();
    } catch (error: unknown) {
      const detail = error instanceof Error ? error.message : "";
      setError(detail === "Enter both credentials when changing the LINE account"
        ? tr("เมื่อเปลี่ยนบัญชี LINE ให้กรอก Secret และ Access Token ใหม่ทั้งคู่", detail)
        : tr("บันทึกไม่ได้ โปรดตรวจค่าที่กรอกและสถานะเซิร์ฟเวอร์", "Could not save. Check the account fields and server status."));
    } finally { setBusy(null); }
  }

  async function check() {
    setBusy("check");
    setTest(null);
    setError("");
    try {
      const result = await workflowRequest(path + "/check", { method: "POST" });
      const status = isRow(result) ? result.status : null;
      if (status === "identified" && isRow(result) && typeof result.bot_user_id === "string" &&
        /^U[0-9a-fA-F]{32}$/.test(result.bot_user_id)) {
        setState({ kind: "ready", saved, draft: { ...draft, botId: result.bot_user_id } });
        setTest({ text: tr("พบบัญชี LINE แล้ว กดบันทึกเพื่อใช้ Bot User ID นี้", "LINE account found. Save to use this Bot User ID."), passed: true });
        return;
      }
      const text = status === "ok" ? tr("Access Token ตรงกับ Bot User ID", "Access Token matches the Bot User ID.")
        : status === "account_mismatch" ? tr("Access Token เป็นของ LINE บัญชีอื่น", "Access Token belongs to a different LINE account.")
        : status === "invalid_token" ? tr("LINE ไม่ยอมรับ Access Token", "LINE rejected the Access Token.")
        : status === "incomplete" ? tr("โปรดบันทึก Access Token และ Bot User ID ก่อน", "Save the Access Token and Bot User ID first.")
        : tr("ติดต่อ LINE ไม่สำเร็จ ลองอีกครั้ง", "LINE is unavailable. Try again.");
      setTest({ text, passed: status === "ok" });
    } catch { setError(tr("ตรวจการเชื่อมต่อไม่สำเร็จ", "Could not check the connection.")); }
    finally { setBusy(null); }
  }

  async function refresh() {
    setBusy("refresh");
    setError("");
    try {
      const latest = parseSetup(await workflowRequest(path));
      setState({ kind: "ready", saved: latest, draft: draftFrom(latest) });
    } catch { setError(tr("โหลดสถานะไม่สำเร็จ", "Could not refresh status.")); }
    finally { setBusy(null); }
  }

  const time = (value: string | null) => value ? new Date(value).toLocaleString(locale) : tr("ยังไม่พบ", "Waiting");
  return <div className="space-y-4">
    <form onSubmit={event => { event.preventDefault(); if (!busy) void save(); }} className="space-y-3">
      <fieldset disabled={busy !== null} className="grid gap-3 sm:grid-cols-2">
        <label className="text-sm font-medium">{tr("ชื่อช่องทาง", "Channel name")}
          <input className={control} required maxLength={255} value={draft.name} onChange={e => patch({ name: e.target.value })} />
        </label>
        <label className="text-sm font-medium">Channel ID
          <input className={control} required pattern="[0-9]{1,32}" inputMode="numeric" value={draft.channelId} onChange={e => patch({ channelId: e.target.value })} />
        </label>
        <label className="text-sm font-medium sm:col-span-2">Bot User ID
          <input className={control} required={draft.active} pattern="U[0-9a-fA-F]{32}" value={draft.botId} onChange={e => patch({ botId: e.target.value })} />
          <span className="mt-1 block text-xs text-fg-2">{tr("เว้นว่างได้ ระบบจะค้นจาก Access Token ที่บันทึกไว้เมื่อกดตรวจการเชื่อมต่อ", "You can leave this blank and find it by checking the saved Access Token.")}</span>
        </label>
        <label className="text-sm font-medium">Channel Secret
          <input className={control} type="password" autoComplete="new-password" maxLength={1024} value={draft.secret} onChange={e => patch({ secret: e.target.value })}
            placeholder={saved.secretSaved ? tr("เว้นว่างเพื่อใช้ค่าที่บันทึกไว้", "Leave blank to keep the saved secret") : undefined} />
        </label>
        <label className="text-sm font-medium">Channel Access Token
          <input className={control} type="password" autoComplete="new-password" maxLength={4096} value={draft.token} onChange={e => patch({ token: e.target.value })}
            placeholder={saved.tokenSaved ? tr("เว้นว่างเพื่อใช้ค่าที่บันทึกไว้", "Leave blank to keep the saved token") : undefined} />
        </label>
      </fieldset>
      <div className="flex flex-wrap items-center gap-3">
        <label className="flex items-center gap-2 text-sm">
          <input type="checkbox" className="size-4 accent-brand" checked={draft.active} disabled={busy !== null || (!ready && !draft.active)}
            onChange={e => patch({ active: e.target.checked })} />{tr("เปิดรับข้อความ", "Enable incoming messages")}
        </label>
        <Button type="submit" disabled={!dirty || busy !== null}>{busy === "save" ? tr("กำลังบันทึก…", "Saving…") : tr("บันทึก", "Save")}</Button>
        <Button type="button" variant="outline" disabled={dirty || !saved.tokenSaved || busy !== null} onClick={() => void check()}>
          {busy === "check" ? tr("กำลังตรวจ…", "Checking…") : tr("ตรวจการเชื่อมต่อ LINE", "Check LINE connection")}
        </Button>
      </div>
    </form>
    {error && <p role="alert" className="text-sm text-danger">{error}</p>}
    {notice && <p role="status" className="text-sm text-success">{notice}</p>}
    {test && <p role="status" className={`text-sm ${test.passed ? "text-success" : "text-danger"}`}>{test.text}</p>}
    {!ready && <p className="text-sm text-fg-2">{!saved.pilot
      ? tr("ทีมนี้ยังไม่ได้เปิด LINE Inbox บนเซิร์ฟเวอร์", "LINE Inbox is disabled for this team on the server.")
      : !saved.teamActive ? tr("ทีมยังไม่เปิดใช้งาน", "This team is inactive.")
      : tr("ต้องเตรียมตาราง LINE Inbox บนเซิร์ฟเวอร์ก่อนเปิดรับข้อความ", "Install the LINE Inbox tables before enabling incoming messages.")}</p>}
    <div className="space-y-3 border-t border-hairline pt-4">
      <div className="flex flex-wrap items-end gap-2"><label className="min-w-0 flex-1 text-sm font-medium">Webhook URL
        <input className={control} readOnly value={webhook} /></label>
        <Button variant="outline" onClick={async () => {
          try { await navigator.clipboard.writeText(webhook); setNotice(tr("คัดลอก Webhook URL แล้ว", "Webhook URL copied.")); }
          catch { setError(tr("คัดลอกไม่ได้ โปรดเลือกข้อความเพื่อคัดลอก", "Could not copy. Select the URL to copy it.")); }
        }}><Copy />{tr("คัดลอก", "Copy")}</Button>
      </div>
      <p className="text-xs text-fg-2">{tr("เปิดรับข้อความและบันทึกก่อนกด Verify ใน LINE Developers Console จากนั้นส่งข้อความจากบัญชีทดสอบ", "Enable incoming messages and save before selecting Verify in LINE Developers Console. Then send a message from a test account.")}</p>
      <dl className="grid gap-2 text-sm sm:grid-cols-3">
        <div><dt className="text-xs text-fg-2">{tr("Webhook ล่าสุด", "Last webhook")}</dt><dd>{time(saved.webhookAt)}</dd></div>
        <div><dt className="text-xs text-fg-2">{tr("ข้อความล่าสุดที่รับ", "Last received message")}</dt><dd>{time(saved.messageAt)}</dd></div>
        <div><dt className="text-xs text-fg-2">{tr("พื้นที่เก็บรูป", "Photo storage")}</dt><dd>{saved.storage ? tr("กำหนด S3 แล้ว", "S3 configured") : tr("ยังไม่ได้กำหนด S3", "S3 not configured")}</dd></div>
      </dl>
      <div className="flex flex-wrap gap-2">
        <Button variant="outline" onClick={() => void refresh()} disabled={busy !== null || dirty}><RefreshCw />{tr("อัปเดตสถานะ", "Refresh status")}</Button>
        {saved.messageAt && <Button asChild variant="ghost"><Link href={`/admin/convohub?team_agent_id=${teamId}`}>{tr("เปิดบทสนทนาใน ConvoHub", "Open ConvoHub")}</Link></Button>}
      </div>
    </div>
  </div>;
}
