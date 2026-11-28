"use client";

import { useEffect, useState } from "react";
import { Button } from "@/components/ui/Button";
import { useAdminLocale } from "@/lib/admin-locale";
import { isRow } from "@/lib/convohub-inbox";
import { workflowRequest } from "@/lib/team-workflow";

function parseBinding(value: unknown) {
  if (!isRow(value) || !Array.isArray(value.teams) || typeof value.ready !== "boolean"
      || typeof value.restricted !== "boolean" || !(value.team_id === null || typeof value.team_id === "number")) {
    throw new Error("Invalid LINE Agent settings");
  }
  const teams = value.teams.map((team: unknown) => {
    if (!isRow(team) || typeof team.id !== "number" || typeof team.name !== "string") throw new Error("Invalid team");
    return { id: team.id, name: team.name };
  });
  return { ready: value.ready, restricted: value.restricted, team: value.team_id, teams,
    retainedName: typeof value.retained_team_name === "string" ? value.retained_team_name : null };
}

function selectedTeam(binding: ReturnType<typeof parseBinding>) {
  return binding.retainedName ? "retained" : binding.restricted ? "restricted" : String(binding.team ?? "");
}

export function LineAgentSettings({ channelId, workspaceManaged }: { channelId: number; workspaceManaged: boolean }) {
  const { locale } = useAdminLocale();
  const thai = locale === "th";
  const path = `/convohub/registry/${channelId}/line/agent`;
  const [binding, setBinding] = useState<ReturnType<typeof parseBinding> | null>(null);
  const [selected, setSelected] = useState("");
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState<"saved" | "error" | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    workflowRequest(path, { signal: controller.signal }).then(value => {
      if (controller.signal.aborted) return;
      const next = parseBinding(value);
      setBinding(next);
      setSelected(selectedTeam(next));
    }).catch(() => { if (!controller.signal.aborted) setStatus("error"); });
    return () => controller.abort();
  }, [path]);

  async function save() {
    if (busy || !binding || selected === selectedTeam(binding)) return;
    setBusy(true);
    setStatus(null);
    try {
      const next = parseBinding(await workflowRequest(path, {
        method: "PUT", body: JSON.stringify({ team_id: selected ? Number(selected) : null }),
      }));
      setBinding(next);
      setSelected(selectedTeam(next));
      setStatus("saved");
    } catch {
      setStatus("error");
    } finally {
      setBusy(false);
    }
  }

  const unchanged = binding && selected === selectedTeam(binding);
  return <div className="space-y-2">
    {binding && <form className="space-y-2" onSubmit={event => { event.preventDefault(); void save(); }}>
      <div className="flex flex-wrap items-end gap-2">
        <label className="min-w-0 flex-1 text-sm">Team Agent
          <select className="mt-1 block w-full rounded-lg border border-control bg-surface px-3 py-2 text-sm text-fg"
            disabled={!binding.ready || busy} value={selected} onChange={event => setSelected(event.target.value)}>
            {binding.restricted && <option value="restricted" disabled>{workspaceManaged ? (thai ? "ทีมเดิมใช้งานไม่ได้" : "Previous team unavailable") : (thai ? "ทีมที่คุณไม่มีสิทธิ์ตั้งค่า" : "Restricted team")}</option>}
            {binding.retainedName && <option value="retained">{binding.retainedName} · {thai ? "ทีมเดิม" : "Existing team"}</option>}
            <option value="">{thai ? "เจ้าหน้าที่ตอบเท่านั้น" : "Human replies only"}</option>
            {binding.teams.map(team => <option key={team.id} value={team.id}>{team.name}</option>)}
          </select>
        </label>
        <Button type="submit" variant="outline" data-viewer-action-bypass={workspaceManaged} disabled={!binding.ready || busy || !!unchanged || selected === "restricted"}>
          {thai ? "บันทึกทีม" : "Save team"}
        </Button>
      </div>
      <p className="text-xs text-fg-2">{!binding.ready ? (thai ? "บันทึกการเชื่อมต่อ LINE ก่อนเลือกทีม" : "Connect LINE before selecting a team.")
        : (thai ? "เมื่อเชื่อมทีม ห้องใหม่จะเริ่มในโหมด AI ห้องเดิมสลับได้จากหน้าบทสนทนา" : "New conversations start in AI mode once a team is connected. Switch existing rooms from the conversation.")}</p>
    </form>}
    {status === "saved" && <p role="status" className="text-sm text-fg-2">{thai ? "บันทึกทีมแล้ว" : "Team saved."}</p>}
    {status === "error" && <p role="alert" className="text-sm text-danger">{thai ? "ตั้งค่า Team Agent ไม่สำเร็จ" : "Could not configure the Team Agent."}</p>}
  </div>;
}
