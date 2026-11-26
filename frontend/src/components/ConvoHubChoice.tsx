"use client";

import { useState, type FormEvent } from "react";
import ReactFlow, { Background, Controls, Position, type Node } from "reactflow";
import { useAdminLocale } from "@/lib/admin-locale";
import { workflowRequest } from "@/lib/team-workflow";
import "reactflow/dist/style.css";

const topics = {
  complaint: { th: "ร้องเรียน", en: "Complaint" },
  pricing: { th: "ขอข้อมูลราคา", en: "Pricing inquiry" },
  service_request: { th: "ขอรับบริการ", en: "Service request" },
  general_inquiry: { th: "สอบถามข้อมูลทั่วไป", en: "General inquiry" },
  fallback: { th: "อื่น ๆ / ให้เจ้าหน้าที่ตรวจ", en: "Other / human review" },
  error: { th: "Intent Detection ขัดข้อง", en: "Intent Detection failed" },
};
type Branch = keyof typeof topics;
const branches = Object.keys(topics).filter((key): key is Branch => Object.hasOwn(topics, key));

function isBranch(value: unknown): value is Branch {
  return typeof value === "string" && Object.hasOwn(topics, value);
}

function parseResult(value: unknown) {
  if (!value || typeof value !== "object" || !("status" in value) || !("intent" in value)
    || !("destination" in value) || !isBranch(value.destination)) return null;
  const { status, intent, destination } = value;
  if (status === "error" && intent === null) return { status, intent, destination };
  if ((status === "matched" || status === "fallback") && typeof intent === "string") {
    return { status, intent, destination };
  }
  return null;
}

export default function ConvoHubChoice({ teamId }: { teamId: number }) {
  const { locale } = useAdminLocale();
  const th = locale === "th";
  const [destinations, setDestinations] = useState(() =>
    Object.fromEntries(branches.map(key => [key, topics[key][locale]])));
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const [result, setResult] = useState<ReturnType<typeof parseResult>>(null);
  const messageTooLong = new TextEncoder().encode(message.trim()).length > 2042;

  async function testChoice(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || messageTooLong) return;
    setBusy(true);
    setFailed(false);
    setResult(null);
    try {
      const result = parseResult(await workflowRequest(`/team-agents/${teamId}/convohub/choice/preview`, {
        method: "POST",
        body: JSON.stringify({
          message,
          branches: Object.fromEntries(branches
            .filter(key => key !== "fallback" && key !== "error" && destinations[key].trim())
            .map(key => [key, key])),
          fallback: "fallback",
          on_error: "error",
        }),
      }));
      if (!result) throw new Error("Invalid preview response");
      setResult(result);
    } catch {
      setFailed(true);
    } finally {
      setBusy(false);
    }
  }

  const active = branches.filter(key => destinations[key].trim());
  const nodes: Node[] = [
    { id: "message", type: "input", position: { x: 0, y: 155 }, sourcePosition: Position.Right, data: { label: th ? "ข้อความใหม่" : "New message" } },
    { id: "choice", position: { x: 200, y: 155 }, sourcePosition: Position.Right, targetPosition: Position.Left, data: { label: "Choice · Intent Detection" } },
    ...active.map<Node>((key, index) => ({
      id: key, type: "output", position: { x: 420, y: index * 64 }, targetPosition: Position.Left,
      data: { label: <span className="block truncate" title={destinations[key]}>{destinations[key]}</span> },
      style: { width: 180, padding: 8,
        borderColor: result?.destination === key ? "#0284c7" : "#cbd5e1",
        background: result?.destination === key ? "#e0f2fe" : "#fff" },
    })),
  ];
  const edges = [
    { id: "message-choice", source: "message", target: "choice" },
    ...active.map(key => ({
      id: `choice-${key}`, source: "choice", target: key,
      animated: result?.destination === key,
      style: result?.destination === key ? { stroke: "#0284c7", strokeWidth: 2 } : undefined,
    })),
  ];
  const intentLabel = branches.find(key => key === result?.intent);
  const inputClass = "w-full rounded-lg border border-slate-300 px-3 py-2 text-sm";

  return (
    <section className="space-y-4 rounded-xl border border-slate-200 bg-white p-4">
      <div>
        <h2 className="text-lg font-semibold">ConvoHub · Choice</h2>
        <p className="text-sm text-slate-600">{th ? "ทดลองจำแนกประเภทข้อความและดูเส้นทาง" : "Test conversation topics and preview routing"}</p>
      </div>
      <div className="h-[28rem] rounded-xl border border-slate-200" aria-label={th ? "แผนผัง Choice" : "Choice diagram"}>
        <ReactFlow nodes={nodes} edges={edges} fitView nodesDraggable={false} nodesConnectable={false}>
          <Background />
          <Controls showInteractive={false} />
        </ReactFlow>
      </div>
      <form onSubmit={testChoice} className="space-y-4">
        <fieldset disabled={busy} className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
          <legend className="mb-2 text-sm font-medium">{th ? "ชื่อปลายทางในฉบับทดลอง" : "Draft destination names"}</legend>
          {branches.map(key => (
            <label key={key} className="grid gap-1 text-sm">
              {topics[key][locale]}
              <input className={inputClass} maxLength={80} required={key === "fallback" || key === "error"}
                value={destinations[key]} onChange={event => {
                  setDestinations({ ...destinations, [key]: event.target.value });
                  setResult(null);
                }} />
            </label>
          ))}
        </fieldset>
        <label className="grid gap-1 text-sm">
          {th ? "ข้อความตัวอย่าง" : "Sample message"}
          <textarea className={inputClass} rows={3} required maxLength={2042} value={message} disabled={busy}
            aria-invalid={messageTooLong} aria-describedby={messageTooLong ? "convohub-message-limit" : undefined}
            onChange={event => { setMessage(event.target.value); setResult(null); }} />
        </label>
        {messageTooLong && <p id="convohub-message-limit" role="alert" className="text-sm text-red-800">
          {th ? "ข้อความยาวเกินขนาดที่ Decision Maker รองรับ กรุณาย่อข้อความ" : "Shorten the message to fit the Decision Maker input limit."}
        </p>}
        <button type="submit" disabled={busy || messageTooLong || !message.trim() || !destinations.fallback.trim() || !destinations.error.trim()}
          className="rounded-lg bg-sky-700 px-4 py-2 text-sm font-medium text-white disabled:opacity-50">
          {busy ? (th ? "กำลังจำแนก…" : "Classifying…") : (th ? "ทดสอบเส้นทาง" : "Test route")}
        </button>
        {failed && <p role="alert" className="text-sm text-red-800">{th ? "เปิดผลทดสอบไม่ได้ กรุณาลองอีกครั้ง" : "Could not load the test result. Try again."}</p>}
        {result && <p role="status" className="break-words rounded-lg bg-sky-50 p-3 text-sm">
          {result.status === "error" ? topics.error[locale] :
            intentLabel ? topics[intentLabel][locale] : (th ? "จำแนกไม่ได้" : "Undetermined")}
          {" → "}{destinations[result.destination]}
        </p>}
      </form>
    </section>
  );
}
