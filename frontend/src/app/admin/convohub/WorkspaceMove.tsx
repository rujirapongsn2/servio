"use client";

import { useEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/Button";
import { useAdminLocale } from "@/lib/admin-locale";
import { isRow } from "@/lib/convohub-inbox";
import { workflowRequest } from "@/lib/team-workflow";
import { SettingsSection } from "./SettingsSection";

const input = "mt-1 block w-full rounded-lg border border-control bg-surface px-3 py-2 text-sm text-fg";
export type OwnedWorkspace = { id: number; name: string };

export function parseOwnedWorkspaces(value: unknown): OwnedWorkspace[] {
  if (!isRow(value) || !Array.isArray(value.items)) throw new Error("Invalid workspaces");
  return value.items.flatMap((row: unknown) => {
    if (!isRow(row) || typeof row.id !== "number" || typeof row.name !== "string" || typeof row.can_create_channel !== "boolean") throw new Error("Invalid workspace");
    return row.can_create_channel ? [{ id: row.id, name: row.name }] : [];
  });
}

// Only a workspace owner can add channels to it, so "owned" is the list that matters for creating and moving channels.
// null while loading; "failed" keeps a load error apart from owning no workspace.
export function useOwnedWorkspaces(enabled = true) {
  const [owned, setOwned] = useState<OwnedWorkspace[] | "failed" | null>(null);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (!enabled) return;
    setOwned(null);
    const controller = new AbortController();
    workflowRequest("/workspaces", { signal: controller.signal }).then(parseOwnedWorkspaces)
      .then(rows => { if (!controller.signal.aborted) setOwned(rows); })
      .catch(() => { if (!controller.signal.aborted) setOwned("failed"); });
    return () => controller.abort();
  }, [enabled, attempt]);
  return [owned, () => setAttempt(count => count + 1)] as const;
}

export function parseMigration(value: unknown) {
  if (!isRow(value) || typeof value.preview_revision !== "string" || typeof value.messages !== "number"
    || typeof value.runs !== "number" || !Array.isArray(value.blockers) || !Array.isArray(value.workflows)
    || !Array.isArray(value.members)) throw new Error("Invalid migration preview");
  const team = isRow(value.team) && typeof value.team.name === "string" ? value.team.name : null;
  if (value.team !== null && team === null) throw new Error("Invalid migration team");
  const workflows = value.workflows.map((row: unknown) => {
    if (!isRow(row) || typeof row.id !== "number" || typeof row.name !== "string" || typeof row.runs !== "number"
      || typeof row.pause_schedule !== "boolean") throw new Error("Invalid migration workflow");
    return { id: row.id, name: row.name, runs: row.runs, pauseSchedule: row.pause_schedule };
  });
  const members = value.members.map((row: unknown) => {
    if (!isRow(row) || typeof row.username !== "string" || row.role !== "operator") throw new Error("Invalid migration member");
    return row.username;
  });
  const blockers = value.blockers.map((item: unknown) => {
    if (typeof item !== "string") throw new Error("Invalid migration blocker");
    return item;
  });
  return { revision: value.preview_revision, messages: value.messages, runs: value.runs, team, workflows, members, blockers };
}

export function WorkspaceMove({ channelId, onMoved }: { channelId: number; onMoved: () => void }) {
  const { locale } = useAdminLocale();
  const th = locale === "th";
  const tr = (thai: string, english: string) => th ? thai : english;
  const [loaded] = useOwnedWorkspaces();
  const owned = Array.isArray(loaded) ? loaded : null;
  const [workspaceId, setWorkspaceId] = useState<number>();
  const [plan, setPlan] = useState<ReturnType<typeof parseMigration> | "unavailable" | "failed">();
  const [refresh, setRefresh] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const target = workspaceId ?? owned?.[0]?.id;
  const moved = useRef(onMoved);
  useEffect(() => { moved.current = onMoved; });

  useEffect(() => {
    if (target === undefined) return;
    const controller = new AbortController();
    workflowRequest(`/workspaces/${target}/legacy-line-channels/${channelId}/preview`, { signal: controller.signal }).then(parseMigration)
      .then(next => { if (!controller.signal.aborted) setPlan(next); })
      .catch(problem => {
        if (controller.signal.aborted) return;
        const message = problem instanceof Error ? problem.message : "";
        // The channel moved already (for example the move reply was lost), so the parent's legacy view is stale.
        if (message === "Channel is already in a Workspace") { setError(""); moved.current(); }
        setPlan(["Channel not found", "Workspace not found", "Channel is already in a Workspace"].includes(message) ? "unavailable" : "failed");
      });
    return () => controller.abort();
  }, [channelId, target, refresh]);

  if (!owned?.length || (plan === "unavailable" && !error)) return null;
  const reasons: Record<string, string> = {
    team_ownership: tr("ตรวจว่าเจ้าของ Workspace เป็นเจ้าของทีมที่เชื่อมและเป็นผู้ตั้งค่าทีมใน LINE", "Verify that the Workspace owner owns the linked team and configured the LINE binding."),
    unassigned_access: tr("ให้สิทธิ์แก่เจ้าหน้าที่ที่รับช่วงบทสนทนาอยู่ก่อนย้าย", "Grant channel access to assigned operators before moving."),
    workflow_ownership: tr("มี Workflow ที่มีเจ้าของหรือ Workspace อื่น", "A workflow belongs to another owner or Workspace."),
    workflow_source: tr("มี Workflow หรือผลรันที่อ้างถึงแหล่งข้อมูลอื่น", "A workflow or historical run uses another source."),
    workflow_destination: tr("มี Action ที่ตั้งค่าปลายทางไว้ ให้ตรวจและถอดปลายทางก่อนย้าย", "A report destination is configured. Review and remove it before moving."),
    workflow_running: tr("มีรอบรันหรือการส่งรายงานค้างอยู่", "A workflow run or report delivery is still pending."),
  };
  const name = owned.find(item => item.id === target)?.name ?? "";

  async function move() {
    if (busy || typeof plan !== "object" || plan.blockers.length || target === undefined) return;
    if (!window.confirm(tr(`ย้ายช่องทางนี้เข้า ${name}? สิทธิ์เดิมของสมาชิกจะกลายเป็นเจ้าหน้าที่ตอบแชต`,
      `Move this channel into ${name}? Existing members become operators.`))) return;
    setBusy(true);
    setError("");
    try {
      await workflowRequest(`/workspaces/${target}/legacy-line-channels`, { method: "POST",
        body: JSON.stringify({ channel_id: channelId, preview_revision: plan.revision }) });
      onMoved();
    } catch (problem) {
      const message = problem instanceof Error ? problem.message : "";
      setError(message === "Migration preview changed. Review it again." ? tr("รายการเปลี่ยนแล้ว ตรวจผลกระทบอีกครั้ง", "The plan changed. Review it again.")
        : message === "Resolve migration blockers before moving this channel." ? tr("พบเงื่อนไขที่ต้องแก้ก่อนย้าย", "Resolve the blockers before moving this channel.")
        : tr("ย้ายช่องทางไม่สำเร็จ โปรดลองอีกครั้ง", "Could not move the channel. Try again."));
      setPlan(undefined);
      setRefresh(count => count + 1);
    } finally {
      setBusy(false);
    }
  }

  return <SettingsSection title={tr("ย้ายเข้า Workspace", "Move into a workspace")}>
    <p className="m-0 text-sm text-fg-2">{tr("ช่องทางนี้สร้างแบบเดิม ย้ายเข้า Workspace เพื่อจัดการคนในทีมได้ที่หน้าทีมงานและสิทธิ์ ประวัติข้อความและ Workflow ยังอยู่ครบ",
      "This channel predates workspaces. Move it into one to manage its team under Team & Access. Message history and workflows stay intact.")}</p>
    {owned.length > 1 && <label className="block max-w-72 text-sm">Workspace
      <select className={input} value={target} disabled={busy} onChange={event => { setPlan(undefined); setWorkspaceId(Number(event.target.value)); }}>
        {owned.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
      </select>
    </label>}
    {plan === undefined ? <p role="status" className="m-0 text-sm text-fg-2">{tr("กำลังตรวจผลกระทบ…", "Checking the impact…")}</p>
      : plan === "unavailable" ? null
      : plan === "failed" ? <p role="alert" className="m-0 text-sm text-danger">{tr("ตรวจผลกระทบไม่สำเร็จ", "Could not preview the move.")}</p>
      : <section aria-label={tr("ผลกระทบก่อนย้าย", "Migration preview")} className="space-y-2 rounded-lg border border-hairline p-3 text-sm">
        <p className="m-0">{tr(`${plan.messages} ข้อความ · ${plan.runs} ผลรันเดิม`, `${plan.messages} messages · ${plan.runs} historical runs`)}</p>
        {plan.team && <p className="m-0 break-words">Team Agent · {plan.team}</p>}
        {plan.workflows.length > 0 && <details>
          <summary className="cursor-pointer">{plan.workflows.length} Workflow</summary>
          <ul className="mt-1 list-disc space-y-1 ps-5">
            {plan.workflows.map(flow => <li key={flow.id} className="break-words">{flow.name} · {tr(`${flow.runs} รอบ`, `${flow.runs} runs`)}
              {flow.pauseSchedule && <span> · {tr("พักตารางเวลา", "Schedule will pause")}</span>}</li>)}
          </ul>
        </details>}
        <p className="m-0 break-words">{tr("สมาชิกที่จะได้เป็นเจ้าหน้าที่ตอบแชต", "Members who become operators")} · {plan.members.join(", ") || tr("ไม่มี", "None")}</p>
        {plan.blockers.length > 0 && <ul role="alert" className="m-0 list-disc ps-5 text-danger">
          {plan.blockers.map(reason => <li key={reason}>{reasons[reason] ?? tr("ตรวจการตั้งค่าช่องทางก่อนย้าย", "Review the channel configuration before moving.")}</li>)}
        </ul>}
      </section>}
    {error && <p role="alert" className="m-0 text-sm text-danger">{error}</p>}
    <Button type="button" variant="outline" data-viewer-action-bypass="true" disabled={busy || typeof plan !== "object" || plan.blockers.length > 0} onClick={() => void move()}>
      {busy ? tr("กำลังย้าย…", "Moving…") : tr(`ย้ายเข้า ${name}`, `Move into ${name}`)}
    </Button>
  </SettingsSection>;
}
