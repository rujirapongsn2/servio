"use client";

import { useEffect, useState } from "react";
import { Button } from "@/components/ui/Button";
import { useAdminLocale } from "@/lib/admin-locale";
import { parseWhatsAppAgent, whatsappPaths, whatsappSettingsProblem, type WhatsAppAgentBinding } from "@/lib/convohub-whatsapp";
import { workflowRequest } from "@/lib/team-workflow";

/** The Team Agent that answers one WhatsApp number. Workspace owners and managers may change it. */
export function WhatsAppAgent({ workspaceId, channelId, label }: { workspaceId: number; channelId: number; label: string }) {
  const { locale } = useAdminLocale();
  const thai = locale === "th";
  const tr = (th: string, en: string) => thai ? th : en;
  const path = whatsappPaths(workspaceId).agent(channelId);
  const [binding, setBinding] = useState<WhatsAppAgentBinding | null>(null);
  const [selected, setSelected] = useState("");
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState<{ text: string; error: boolean } | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    workflowRequest(path, { signal: controller.signal }).then(value => {
      if (controller.signal.aborted) return;
      const next = parseWhatsAppAgent(value);
      setBinding(next);
      setSelected(String(next.teamId ?? ""));
    }).catch(() => {
      if (!controller.signal.aborted) setStatus({ text: thai ? "โหลด Team Agent ไม่ได้" : "Could not load the Team Agent.", error: true });
    });
    return () => controller.abort();
  }, [path, thai]);

  async function save() {
    if (busy || !binding || selected === String(binding.teamId ?? "")) return;
    setBusy(true);
    setStatus(null);
    try {
      const next = parseWhatsAppAgent(await workflowRequest(path, {
        method: "PUT", body: JSON.stringify({ team_id: selected ? Number(selected) : null }),
      }));
      setBinding(next);
      setSelected(String(next.teamId ?? ""));
      setStatus({ text: tr("บันทึกทีมแล้ว", "Team saved."), error: false });
    } catch (error) {
      setStatus({ text: whatsappSettingsProblem(error instanceof Error ? error.message : "", thai)
        ?? tr("ตั้งค่า Team Agent ไม่สำเร็จ", "Could not configure the Team Agent."), error: true });
    } finally { setBusy(false); }
  }

  return <div className="space-y-2">
    {binding && <form className="space-y-2" onSubmit={event => { event.preventDefault(); void save(); }}>
      <div className="flex flex-wrap items-end gap-2">
        <label className="min-w-0 flex-1 text-sm">Team Agent<span className="sr-only"> · {label}</span>
          <select className="mt-1 block w-full rounded-lg border border-control bg-surface px-3 py-2 text-sm text-fg"
            disabled={busy} value={selected} onChange={event => setSelected(event.target.value)}>
            <option value="">{tr("เจ้าหน้าที่ตอบเท่านั้น", "Human replies only")}</option>
            {binding.teams.map(team => <option key={team.id} value={team.id}>{team.name}</option>)}
          </select>
        </label>
        <Button type="submit" variant="outline" data-viewer-action-bypass disabled={busy || selected === String(binding.teamId ?? "")}>
          {tr("บันทึกทีม", "Save team")}
        </Button>
      </div>
      <p className="text-xs text-fg-2">{binding.teams.length === 0
        ? tr("Workspace นี้ยังไม่มีทีม AI ที่เลือกได้ สร้างทีมก่อนแล้วกลับมาเลือก", "This Workspace has no AI team to choose yet. Create one, then come back.")
        : tr("เมื่อเชื่อมทีม ห้องใหม่จะเริ่มในโหมด AI ห้องเดิมสลับได้จากหน้าบทสนทนา", "New conversations start in AI mode once a team is connected. Switch existing rooms from the conversation.")}</p>
    </form>}
    {status && <p role={status.error ? "alert" : "status"} className={status.error ? "text-sm text-danger" : "text-sm text-fg-2"}>{status.text}</p>}
  </div>;
}
