"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { ArrowLeft, ChevronDown, Maximize, Play, Plus, Workflow as WorkflowIcon, Trash2 } from "lucide-react";
import ReactFlow, { Background, Controls, Handle, MarkerType, MiniMap, Position, useNodesInitialized, useReactFlow, type Connection, type NodeDimensionChange, type NodeProps } from "reactflow";
import "reactflow/dist/style.css";

import { useAdminLocale } from "@/lib/admin-locale";
import { workflowRequest } from "@/lib/team-workflow";
import { Button } from "@/components/ui/Button";
import { artifactFormats, branchName, initialDefinition, newStep, outputs, parseDelivery, parseIntegrations, parseChannels, parseRooms, parseRun, parseWorkflow, type Step, type StepKind, type Workflow } from "./model";

import { ArtifactDownloads, ArtifactHistory } from "./Artifacts";
import { ScheduleSettings, type ScheduleStatus } from "./ScheduleSettings";
import { workflowIssues } from "./readiness";

const base = "/convoflow";
const control = "min-w-0 rounded-lg border border-border bg-surface px-3 py-2 text-sm";
const nodeTypes = { step: FlowStep };

function FlowStep({ data, selected }: NodeProps<{ label: string; detail: string; issue?: string; kind: StepKind; tr: Translate }>) {
  const branches = outputs[data.kind];
  return <div className={`w-44 rounded-xl border bg-surface px-3 py-2 shadow-sm ${selected ? "border-brand" : "border-border"}`}>
    {data.kind !== "manual" && <Handle type="target" position={Position.Left} />}
    <div className="font-medium">{data.label}</div>
    {data.detail && <div className="truncate text-xs text-fg-2" title={data.detail}>{data.detail}</div>}
    {data.issue && <p className="mt-1 text-xs text-amber-800 dark:text-amber-300">{data.issue}</p>}
    {branches?.length ? <ul className="mt-2 grid gap-1 border-t border-border pt-2 text-end text-xs text-fg-2">
      {branches.map(branch => <li key={branch} className="relative">
        {branchName(branch, data.tr)}
        <Handle type="source" id={branch} position={Position.Right} style={{ right: -15 }} />
      </li>)}
    </ul> : data.kind !== "action" && data.kind !== "artifacts" && <Handle type="source" position={Position.Right} />}
  </div>;
}

type Translate = (th: string, en: string) => string;

function stepName(kind: StepKind, tr: Translate) {
  switch (kind) {
    case "manual": return tr("รันด้วยตนเอง", "Manual trigger");
    case "source": return tr("แหล่งบทสนทนา", "Channel source");
    case "window": return tr("ช่วงเวลา", "Time range");
    case "keyword": return tr("คำค้น", "Keyword");
    case "semantic": return "Semantic Rule";
    case "choice": return "Choice";
    case "condition": return "If/Else";
    case "summary": return "LLM Summary";
    case "action": return "Action";
    case "artifacts": return "Artifacts";
  }
}

type FocusRequest = { nodeId?: string };

function CanvasControls({ request, tr }: { request: FocusRequest | null; tr: Translate }) {
  const initialized = useNodesInitialized();
  const { fitView } = useReactFlow();
  const appliedRequest = useRef<FocusRequest | null>(null);
  useEffect(() => {
    if (!initialized || !request || request === appliedRequest.current) return;
    const frame = requestAnimationFrame(() => {
      if (fitView({
        padding: 0.23, duration: 180, maxZoom: request.nodeId ? 1 : undefined,
        nodes: request.nodeId ? [{ id: request.nodeId }] : undefined,
      })) appliedRequest.current = request;
    });
    return () => cancelAnimationFrame(frame);
  }, [fitView, initialized, request]);
  return <Button size="sm" variant="outline" className="absolute right-3 top-3 z-10"
    onClick={() => fitView({ padding: 0.2, duration: 180 })}>
    <Maximize aria-hidden />{tr("จัดกราฟให้พอดี", "Fit to view")}
  </Button>;
}

function issueCopy(issue: ReturnType<typeof workflowIssues>[number], tr: Translate) {
  switch (issue.code) {
    case "missing": return tr(`เพิ่ม ${stepName(issue.kind, tr)}`, `Add ${stepName(issue.kind, tr)}`);
    case "connect": return issue.from
      ? tr(`เชื่อมจาก ${stepName(issue.from, tr)}`, `Connect from ${stepName(issue.from, tr)}`)
      : tr("เชื่อม node เข้ากับกราฟ", "Connect to the workflow");
    case "channel": return tr("เลือกช่องทาง LINE", "Select a LINE channel");
    case "rule": return tr("ระบุเกณฑ์ความหมาย", "Enter a semantic criterion");
    case "integration": return tr("เลือกปลายทาง Custom API", "Select a Custom API destination");
    case "formats": return tr("เลือกอย่างน้อยหนึ่งรูปแบบไฟล์", "Select at least one file format");
    case "keywords": return tr("ใช้ไม่เกิน 10 คำค้น คำละ 100 ตัวอักษร", "Use up to 10 keywords, 100 characters each");
  }
}

const nodeGroups: StepKind[][] = [
  ["manual", "source"], ["window", "keyword", "semantic", "choice", "condition"], ["summary", "action", "artifacts"],
];

type RunOutput = ReturnType<typeof parseRun>;

function SummaryOutput({ result, messages, tr }: {
  result: NonNullable<RunOutput["logic"][number]["summary"]>;
  messages: RunOutput["messages"];
  tr: Translate;
}) {
  if (result.status !== "ready") {
    const copy = {
      no_evidence: tr("ไม่มีข้อความที่รองรับผลสรุป", "No evidence to summarize."),
      unavailable: tr("ผู้ให้บริการ LLM ไม่พร้อมใช้งาน", "The LLM provider is unavailable."),
      invalid_response: tr("ผลสรุปมีรูปแบบหรืออ้างอิงที่ตรวจสอบไม่ได้", "The summary format or references could not be verified."),
      source_unavailable: tr("ข้อความที่ใช้สรุปบางส่วนเปิดดูไม่ได้แล้ว", "Some source messages are no longer available."),
    };
    return <p role="status" className="text-sm text-fg-2">{copy[result.status]}</p>;
  }
  return <>
    <ul className="grid gap-3">
      {result.points.map((point, index) => <li className="grid gap-1 text-sm" key={index}>
        <p className="break-words whitespace-pre-wrap">{point.text}</p>
        <div className="flex flex-wrap gap-2">
          {point.ids.map((messageId, citation) => {
            const message = messages.find(item => item.id === messageId);
            return message && <Link key={message.id} href={message.href} className="text-brand underline"
              title={message.room ?? undefined}>
              {tr(`ข้อความต้นทาง ${citation + 1}`, `Source ${citation + 1}`)}
            </Link>;
          })}
        </div>
      </li>)}
    </ul>
    {result.limited && <p className="text-xs text-fg-2">
      {tr("สรุปจากข้อความบางส่วนตามขนาดที่โมเดลรองรับ", "The summary uses a limited excerpt of the input.")}
    </p>}
  </>;
}

function ActionOutput({ result, destination, allowed, tr, send }: {
  result: NonNullable<RunOutput["logic"][number]["action"]>;
  destination: string; allowed: boolean; tr: Translate; send: () => Promise<string>;
}) {
  const [confirmation, setConfirmation] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState(result.status);
  const shown = status === "preview" ? result.status : status;
  const labels: Record<string, string> = {
    preview: tr("ตัวอย่างพร้อมส่ง", "Preview ready"),
    sending: tr("กำลังส่ง", "Sending"),
    sent: tr("ส่งสำเร็จ", "Sent"),
    rejected: tr("ปลายทางปฏิเสธรายงาน", "The destination rejected the report."),
    unconfirmed: tr("ยังยืนยันผลการส่งไม่ได้ ตรวจที่ปลายทางก่อนส่งใหม่", "Delivery is unconfirmed. Check the destination before sending again."),
    source_unavailable: tr("ข้อความต้นทางเปิดไม่ได้แล้ว", "Source messages are no longer available."),
  };
  async function deliver() {
    setBusy(true);
    setError("");
    try {
      setStatus(await send());
      setConfirmation(false);
    } catch (error) {
      setError(error instanceof Error ? error.message : tr("ตรวจผลการส่งไม่ได้", "Unable to verify delivery."));
    } finally {
      setBusy(false);
    }
  }
  return <div className="grid gap-2">
    <p role="status" className="text-sm">{labels[shown] ?? shown}</p>
    {result.fields && <details>
      <summary className="cursor-pointer text-sm text-brand">{tr("ข้อมูลที่จะส่ง", "Report payload")}</summary>
      <p className="mt-2 text-xs text-fg-2">{result.fields.name} · {tr(`${result.fields.count} ข้อความ`, `${result.fields.count} messages`)}</p>
      <pre className="mt-1 whitespace-pre-wrap break-words text-sm">{result.fields.report}</pre>
    </details>}
    {shown === "preview" && allowed && !confirmation && <Button size="sm" className="w-fit" variant="outline"
      onClick={() => setConfirmation(true)}>{tr("ส่งรายงาน…", "Send report…")}</Button>}
    {shown === "preview" && allowed && confirmation && <div className="grid gap-2">
      <p className="text-sm">{tr(`ส่งรายงานไปยัง ${destination}?`, `Send this report to ${destination}?`)}</p>
      <div className="flex flex-wrap gap-2">
        <Button size="sm" disabled={busy} onClick={() => void deliver()}>{tr("ยืนยันส่ง", "Confirm send")}</Button>
        <Button size="sm" disabled={busy} variant="outline" onClick={() => setConfirmation(false)}>{tr("ยกเลิก", "Cancel")}</Button>
      </div>
    </div>}
    {error && <p role="alert" className="text-sm text-red-600">{error}</p>}
  </div>;
}

function SourceSettings({ step, update, channels, tr }: {
  step: Extract<Step, { kind: "source" }>;
  update: (step: Step) => void;
  channels: ReturnType<typeof parseChannels>;
  tr: Translate;
}) {
  const [rooms, setRooms] = useState<ReturnType<typeof parseRooms>["items"]>([]);
  const [next, setNext] = useState<number | null>(null);
  const [loading, setLoading] = useState(Boolean(step.channel_id));
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    if (!step.channel_id) return;
    const abort = new AbortController();
    workflowRequest(`${base}/sources/${step.channel_id}/rooms`, { signal: abort.signal }).then(parseRooms).then(page => {
      setRooms(page.items);
      setNext(page.next);
    }).catch(() => { if (!abort.signal.aborted) setFailed(true); })
      .finally(() => { if (!abort.signal.aborted) setLoading(false); });
    return () => abort.abort();
  }, [step.channel_id]);

  async function more() {
    setLoading(true);
    setFailed(false);
    try {
      const page = parseRooms(await workflowRequest(`${base}/sources/${step.channel_id}/rooms?after=${next}`));
      setRooms(previous => [...previous, ...page.items]);
      setNext(page.next);
    } catch {
      setFailed(true);
    } finally {
      setLoading(false);
    }
  }

  const currentRoomMissing = step.thread_id !== null && !rooms.some(room => room.id === step.thread_id);
  const currentChannelMissing = step.channel_id !== null && !channels.some(channel => channel.id === step.channel_id);
  return <>
    <label className="grid gap-1">{tr("ช่องทาง LINE", "LINE channel")}
      <select className={control} value={step.channel_id ?? ""} onChange={event => update({
        ...step, channel_id: Number(event.target.value) || null, thread_id: null,
      })}>
        <option value="">{tr("เลือกช่องทาง", "Select a channel")}</option>
        {currentChannelMissing && <option value={step.channel_id ?? ""}>{tr("ช่องทางที่บันทึกไว้", "Saved channel")}</option>}
        {channels.map(channel => <option key={channel.id} value={channel.id}>{channel.name}</option>)}
      </select>
    </label>
    <label className="grid gap-1">{tr("ห้องสนทนา", "Conversation")}
      <select className={control} disabled={!step.channel_id || (loading && !rooms.length)} value={step.thread_id ?? ""} onChange={event => update({
        ...step, thread_id: Number(event.target.value) || null,
      })}>
        <option value="">{tr("ทุกห้องในช่องทาง", "All conversations")}</option>
        {currentRoomMissing && <option value={step.thread_id ?? ""}>{tr("ห้องที่บันทึกไว้", "Saved conversation")}</option>}
        {rooms.map(room => <option key={room.id} value={room.id}>
          {room.name || `#${room.id}`} · {room.kind === "group" ? tr("กลุ่ม", "Group") : tr("ส่วนตัว", "Direct")}
        </option>)}
      </select>
    </label>
    {next && <Button variant="outline" size="sm" disabled={loading} onClick={() => void more()}>{tr("โหลดห้องเพิ่ม", "Load more conversations")}</Button>}
    {failed && <p role="alert" className="text-red-600">{tr("โหลดห้องสนทนาไม่สำเร็จ", "Could not load conversations.")}</p>}
  </>;
}

function KeywordSettings({ step, update, tr }: { step: Extract<Step, { kind: "keyword" }>; update: (step: Step) => void; tr: Translate }) {
  const [words, setWords] = useState(step.words.join(", "));
  return <>
    <label className="grid gap-1">{tr("คำค้น (คั่นด้วยจุลภาค)", "Keywords (comma-separated)")}
      <input className={control} maxLength={1000} value={words} onChange={event => {
        setWords(event.target.value);
        update({ ...step, words: event.target.value.split(",").map(word => word.trim()).filter(Boolean) });
      }} />
    </label>
    <label className="grid gap-1">{tr("รูปแบบการค้น", "Match")}
      <select className={control} value={step.match}
        onChange={event => update({ ...step, match: event.target.value === "all" ? "all" : "any" })}>
        <option value="any">{tr("อย่างน้อยหนึ่งคำ", "Any keyword")}</option>
        <option value="all">{tr("ทุกคำ", "All keywords")}</option>
      </select>
    </label>
  </>;
}

function Editor({ initial, channels, onBack, onSaved, tr, locale }: {
  initial: Workflow | null; channels: ReturnType<typeof parseChannels>;
  onBack: () => void; onSaved: (workflow: Workflow) => void; tr: Translate; locale: string;
}) {
  const [saved, setSaved] = useState(initial);
  const [name, setName] = useState(initial?.name ?? "");
  const [definition, setDefinition] = useState(initial?.definition ?? initialDefinition);
  const [nodeDimensions, setNodeDimensions] = useState<Partial<Record<string, NonNullable<NodeDimensionChange["dimensions"]>>>>({});
  const [selected, setSelected] = useState<string | null>(null);
  const [panel, setPanel] = useState<"editor" | "runs" | "files">("editor");
  const [focusRequest, setFocusRequest] = useState<FocusRequest | null>(null);
  const [leaving, setLeaving] = useState(false);
  const [scheduleStatus, setScheduleStatus] = useState<ScheduleStatus>("loading");
  const addMenu = useRef<HTMLDetailsElement>(null);
  const [branchFilter, setBranchFilter] = useState<{ node: string; branch: string; ids: number[] } | null>(null);
  const [integrations, setIntegrations] = useState<ReturnType<typeof parseIntegrations>>([]);
  const [integrationError, setIntegrationError] = useState(false);
  const [connector, setConnector] = useState<{ branch: string; target: string }>({ branch: "", target: "" });
  const [lastRun, setLastRun] = useState<ReturnType<typeof parseRun> | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const step = definition.nodes.find(node => node.id === selected);
  const dirty = !saved || name !== saved.name || JSON.stringify(definition) !== JSON.stringify(saved.definition);
  const issues = useMemo(() => workflowIssues(definition), [definition]);
  const canRun = name.trim().length > 0 && issues.length === 0;
  const draftChanged = saved ? dirty : !!name.trim() || JSON.stringify(definition) !== JSON.stringify(initialDefinition());
  useEffect(() => {
    if (!draftChanged) return;
    function guard(event: BeforeUnloadEvent) {
      event.preventDefault();
      event.returnValue = "";
    }
    window.addEventListener("beforeunload", guard);
    return () => window.removeEventListener("beforeunload", guard);
  }, [draftChanged]);

  const date = (value: string) => new Date(value).toLocaleString(locale);

  useEffect(() => {
    if (!initial) return;
    const abort = new AbortController();
    workflowRequest(`${base}/workflows/${initial.id}/runs/latest`, { signal: abort.signal })
      .then(value => { if (value !== null && !abort.signal.aborted) setLastRun(current => current ?? parseRun(value)); })
      .catch((error: unknown) => { if (!abort.signal.aborted) setError(error instanceof Error ? error.message : "Run unavailable"); });
    return () => abort.abort();
  }, [initial]);

  const needsIntegrationList = definition.nodes.some(item => item.kind === "action");
  useEffect(() => {
    if (!needsIntegrationList) return;
    const abort = new AbortController();
    workflowRequest(base + "/integrations", { signal: abort.signal }).then(parseIntegrations).then(setIntegrations)
      .catch(() => { if (!abort.signal.aborted) setIntegrationError(true); });
    return () => abort.abort();
  }, [needsIntegrationList]);

  function selectNode(nodeId: string | null, reveal = false) {
    setSelected(nodeId);
    setConnector({ branch: "", target: "" });
    if (nodeId && reveal) setFocusRequest({ nodeId });
  }

  function addNode(kind: StepKind) {
    const node = newStep(kind);
    setDefinition(previous => {
      if (previous.nodes.some(item => item.kind === kind)) return previous;
      let edges = previous.edges;
      const windowNode = previous.nodes.find(item => item.kind === "window");
      const summary = previous.nodes.find(item => item.kind === "summary");
      if (kind === "keyword" && windowNode) {
        const downstream = edges.find(edge => edge.source === windowNode.id && edge.branch === null);
        edges = [...edges.filter(edge => edge !== downstream),
          { source: windowNode.id, target: node.id, branch: null },
          ...(downstream ? [{ ...downstream, source: node.id }] : [])];
      }
      if (summary && (kind === "action" || kind === "artifacts")) {
        edges = [...edges, { source: summary.id, target: node.id, branch: kind === "action" ? "success" : "artifacts" }];
      }
      return { ...previous, nodes: [...previous.nodes, node], edges };
    });
    if (addMenu.current) addMenu.current.open = false;
    setPanel("editor");
    selectNode(node.id);
    setFocusRequest({});
  }

  function update(node: Step) {
    setDefinition(previous => ({ ...previous, nodes: previous.nodes.map(item => item.id === node.id ? node : item) }));
  }

  function canConnect(connection: Pick<Connection, "source" | "target" | "sourceHandle">) {
    const source = definition.nodes.find(item => item.id === connection.source);
    const target = definition.nodes.find(item => item.id === connection.target);
    if (!source || !target || source.id === target.id) return false;
    if (definition.edges.some(edge => edge.target === target.id || (edge.source === source.id && edge.branch === connection.sourceHandle))) return false;
    if (target.kind === "action") return source.kind === "summary" && connection.sourceHandle === "success";
    if (target.kind === "artifacts") return source.kind === "summary" && connection.sourceHandle === "artifacts";
    if (source.kind === "summary" || source.kind === "action" || source.kind === "artifacts") return false;
    const branches = outputs[source.kind];
    if (branches) {
      if (!outputs[target.kind] || !connection.sourceHandle || !branches.includes(connection.sourceHandle)) return false;
      const reachable = new Set([target.id]);
      for (let i = 0; i < definition.nodes.length; i++) {
        for (const edge of definition.edges) if (reachable.has(edge.source)) reachable.add(edge.target);
      }
      return !reachable.has(source.id);
    }
    switch (source.kind) {
      case "manual": return target.kind === "source";
      case "source": return target.kind === "window";
      case "window": return target.kind === "keyword" || (!definition.nodes.some(node => node.kind === "keyword") && Boolean(outputs[target.kind]));
      case "keyword": return Boolean(outputs[target.kind]);
    }
    return false;
  }

  function connect({ source, target, sourceHandle }: Pick<Connection, "source" | "target" | "sourceHandle">) {
    if (!source || !target || !canConnect({ source, target, sourceHandle })) return;
    setDefinition(previous => ({
      ...previous, edges: [...previous.edges, { source, target, branch: sourceHandle }],
    }));
  }

  function removeSelected() {
    if (!selected) return;
    setDefinition(previous => ({
      ...previous,
      nodes: previous.nodes.filter(item => item.id !== selected),
      edges: previous.edges.filter(edge => edge.source !== selected && edge.target !== selected),
    }));
    setNodeDimensions(previous => {
      const next = { ...previous };
      delete next[selected];
      return next;
    });
    selectNode(null);
  }

  async function submit(run: boolean, leaveAfterSave = false) {
    if (run && !canRun) return;
    setBusy(true);
    setError("");
    setMessage("");
    try {
      let workflow = saved;
      if (dirty || !workflow) {
        workflow = parseWorkflow(await workflowRequest(workflow ? `${base}/workflows/${workflow.id}` : `${base}/workflows`, {
          method: workflow ? "PUT" : "POST",
          body: JSON.stringify({ name, definition, ...(workflow && { revision: workflow.revision }) }),
        }));
        setScheduleStatus("loading");
        setSaved(workflow);
        setName(workflow.name);
        setDefinition(workflow.definition);
        onSaved(workflow);
      }
      if (run) {
        setBranchFilter(null);
        setLastRun(parseRun(await workflowRequest(`${base}/workflows/${workflow.id}/runs`, {
          method: "POST", body: JSON.stringify({ revision: workflow.revision }),
        })));
        setPanel("runs");
      }
      if (leaveAfterSave) { onBack(); return; }
      setMessage(run ? tr("รันเสร็จแล้ว", "Run completed") : tr("บันทึกฉบับร่างแล้ว", "Draft saved"));
    } catch (error) {
      setError(error instanceof Error ? error.message : tr("ทำรายการไม่สำเร็จ", "Request failed."));
    } finally {
      setBusy(false);
    }
  }

  const nodes = definition.nodes.map(item => {
    const issue = issues.find(candidate => candidate.nodeId === item.id);
    return {
      id: item.id, type: "step", position: { x: item.x, y: item.y }, selected: selected === item.id,
      ...nodeDimensions[item.id],
      data: {
        kind: item.kind, tr, label: stepName(item.kind, tr), issue: issue && issueCopy(issue, tr),
        detail: item.kind === "window" ? tr(`ย้อนหลัง ${item.days} วัน`, `Last ${item.days} days`)
          : item.kind === "source" ? channels.find(channel => channel.id === item.channel_id)?.name ?? ""
          : item.kind === "keyword" ? item.words.join(", ")
          : item.kind === "semantic" ? item.rule
          : item.kind === "condition" ? tr(`อย่างน้อย ${item.minimum} ข้อความ`, `At least ${item.minimum} messages`) : "",
      },
    };
  });
  const actionStep = definition.nodes.find(node => node.kind === "action");
  const destination = integrations.find(item => item.id === actionStep?.integration_id);
  const selectedOutputs = step ? outputs[step.kind] : undefined;
  const branch = selectedOutputs?.includes(connector.branch) ? connector.branch : selectedOutputs?.[0] ?? null;
  const connected = step && definition.edges.find(edge => edge.source === step.id && edge.branch === branch);
  const possible = step ? definition.nodes.filter(node => canConnect({ source: step.id, target: node.id, sourceHandle: branch })) : [];
  const target = possible.find(node => node.id === connector.target) ?? possible[0];
  const incoming = step && definition.edges.find(edge => edge.target === step.id);
  const previous = incoming && definition.nodes.find(node => node.id === incoming.source);
  const suggestedFrom = step && !incoming ? definition.nodes.flatMap(node => {
    const branches = outputs[node.kind];
    return (branches?.length ? branches : [null]).flatMap(handle =>
      canConnect({ source: node.id, target: step.id, sourceHandle: handle }) ? [{ node, handle }] : [],
    );
  }) : [];
  const selectedIssue = issues.find(issue => issue.nodeId === selected);
  const oldRun = lastRun && (dirty || lastRun.revision !== saved?.revision);
  const shownMessages = lastRun?.messages.filter(message => !branchFilter || branchFilter.ids.includes(message.id));

  return <>
    <div className="flex flex-wrap items-end justify-between gap-3">
      <div className="flex min-w-0 flex-wrap items-end gap-2">
        <Button variant="outline" disabled={busy} onClick={() => draftChanged ? setLeaving(true) : onBack()}
          aria-label={tr("กลับไปยังรายการ", "Back to workflows")} title={tr("กลับไปยังรายการ", "Back to workflows")}><ArrowLeft size={16} /></Button>
        <label className="grid min-w-0 gap-1 text-sm">{tr("ชื่อ Workflow", "Workflow name")}
          <input className={control} maxLength={120} value={name} disabled={busy} onChange={event => setName(event.target.value)} />
        </label>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <span role="status" className="text-xs font-medium text-fg-2">
          {dirty ? tr("ยังไม่บันทึก", "Unsaved changes") : tr(`ฉบับ ${saved?.revision}`, `Revision ${saved?.revision}`)}
          {" · "}{busy ? tr("กำลังดำเนินการ", "Working…") : canRun ? tr("พร้อมรัน", "Ready to run") : tr("ต้องตั้งค่าเพิ่ม", "Setup needed")}
        </span>
        <Button variant="outline" disabled={busy || !dirty || !name.trim()} onClick={() => void submit(false)}>{tr("บันทึกฉบับร่าง", "Save draft")}</Button>
        <Button disabled={busy || !canRun} onClick={() => void submit(true)}><Play size={15} />
          {dirty ? tr("บันทึกและรัน", "Save & run") : tr("รันตอนนี้", "Run now")}
        </Button>
      </div>
    </div>
    {leaving && <div role="alert" className="flex flex-wrap items-center gap-2 rounded-lg border border-border bg-surface p-3">
      <p className="me-auto text-sm">{tr("ต้องการเก็บการแก้ไขก่อนกลับหรือไม่?", "Save your changes before leaving?")}</p>
      <Button size="sm" variant="outline" onClick={() => setLeaving(false)}>{tr("แก้ต่อ", "Keep editing")}</Button>
      <Button size="sm" variant="outline" disabled={busy} onClick={onBack}>{tr("ทิ้งการแก้ไข", "Discard changes")}</Button>
      <Button size="sm" disabled={busy || !name.trim()} onClick={() => void submit(false, true)}>
        {tr("บันทึกแล้วกลับ", "Save and leave")}
      </Button>
    </div>}
    <div className="flex flex-wrap items-center gap-2 border-b border-border pb-2">
      <nav aria-label={tr("มุมมอง Workflow", "Workflow views")} className="flex gap-1">
        {(["editor", "runs", "files"] as const).map(view => <Button key={view} size="sm"
          variant={panel === view ? "primary" : "ghost"} aria-pressed={panel === view} disabled={view !== "editor" && !saved}
          onClick={() => { if (view === "editor") setFocusRequest(null); setPanel(view); }}>
          {{ editor: tr("ออกแบบ", "Editor"), runs: tr("ผลรัน", "Runs"), files: tr("ไฟล์", "Files") }[view]}
        </Button>)}
      </nav>
    {saved && <ScheduleSettings key={`${saved.id}:${saved.revision}`} workflowId={saved.id} revision={saved.revision}
      disabled={busy || dirty} hasAction={!!actionStep} date={date} locale={locale} tr={tr} onStatus={setScheduleStatus}
      onRun={id => {
        setError("");
        workflowRequest(`${base}/workflows/${saved.id}/runs/${id}`).then(parseRun).then(result => {
          setBranchFilter(null);
          setLastRun(result);
          setPanel("runs");
        }).catch(() => setError(tr("เปิดผลรอบตามเวลาไม่สำเร็จ", "Could not open the scheduled run.")));
      }} />}
    </div>
    {message && <p role="status" className="text-sm text-fg-2">{message}</p>}
    {error && <p role="alert" className="rounded-lg bg-red-50 px-3 py-2 text-sm text-red-800">{error}</p>}
    {panel === "editor" && <>
    {issues.length > 0 && <div className="flex flex-wrap items-center gap-2 rounded-lg border border-border bg-surface px-3 py-2">
      <span className="text-sm font-medium">{tr(`ตั้งค่าอีก ${issues.length} จุด`, `${issues.length} setup items`)}</span>
      {issues.map(issue => <Button key={`${issue.kind}:${issue.code}`} size="sm" variant="ghost" disabled={busy} onClick={() =>
        issue.nodeId ? selectNode(issue.nodeId, true) : addNode(issue.kind)
      }>{stepName(issue.kind, tr)} · {issueCopy(issue, tr)}</Button>)}
    </div>}
    <div className="grid min-w-0 gap-3 lg:grid-cols-[minmax(0,1fr)_17rem]">
      <div className="min-w-0 overflow-hidden rounded-xl border border-border bg-surface">
        <div className="flex items-center justify-between gap-2 border-b border-border px-3 py-2">
          <details ref={addMenu} className="relative z-20">
            <summary className="flex min-h-9 w-fit cursor-pointer list-none items-center gap-2 rounded-lg border border-border px-3 text-sm font-medium focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand [&::-webkit-details-marker]:hidden">
              <Plus size={15} aria-hidden />{tr("เพิ่ม node", "Add node")}<ChevronDown size={14} aria-hidden />
            </summary>
            <div className="absolute left-0 top-full mt-1 max-h-[48svh] w-56 overflow-auto rounded-xl border border-border bg-surface p-2 shadow-lg">
              {nodeGroups.map((group, index) => {
                const available = group.filter(kind => !definition.nodes.some(node => node.kind === kind));
                if (!available.length) return null;
                return <div key={group[0]} className="grid gap-1 p-1">
                  <span className="px-2 text-xs font-medium text-fg-2">
                    {[tr("เริ่มต้น", "Start"), tr("กรองและตัดสินใจ", "Filter and decide"), tr("ผลลัพธ์", "Output")][index]}
                  </span>
                  {available.map(kind => <Button key={kind} size="sm" variant="ghost" disabled={busy} className="justify-start"
                    onClick={() => addNode(kind)}>{stepName(kind, tr)}</Button>)}
                </div>;
              })}
              {definition.nodes.length >= nodeGroups.flat().length && <p className="p-2 text-sm text-fg-2">
                {tr("เพิ่ม node ครบทุกชนิดแล้ว", "All node types have been added.")}
              </p>}
            </div>
          </details>
          <span className="text-xs text-fg-2">{tr(`${nodes.length} โหนด`, `${nodes.length} ${nodes.length === 1 ? "node" : "nodes"}`)}</span>
        </div>
        <div className="relative h-[45svh] min-h-[300px] bg-muted lg:h-[56svh] lg:min-h-[390px]">
          <ReactFlow nodes={nodes}
            edges={definition.edges.map(edge => ({
              source: edge.source, target: edge.target, sourceHandle: edge.branch,
              id: `${edge.source}:${edge.target}`,
              markerEnd: { type: MarkerType.ArrowClosed, color: "var(--text-secondary)" },
              style: { stroke: "var(--text-secondary)" },
            }))}
            nodeTypes={nodeTypes} fitView minZoom={0.25} fitViewOptions={{ padding: 0.2 }}
            autoPanOnNodeDrag={false}
            nodesDraggable={!busy} nodesConnectable={!busy} isValidConnection={canConnect}
            onNodeClick={(_, node) => selectNode(node.id)}
            onPaneClick={() => selectNode(null)}
            onNodesChange={changes => {
              const measured = changes.flatMap(change =>
                change.type === "dimensions" && change.dimensions ? [[change.id, change.dimensions] as const] : [],
              );
              // React Flow 11 uses the supplied dimensions to keep controlled nodes visible.
              if (measured.length) setNodeDimensions(previous => ({
                ...previous, ...Object.fromEntries(measured),
              }));
              for (const change of changes) {
                if (change.type === "select" && change.selected) selectNode(change.id);
                if (change.type !== "position" || !change.position || busy) continue;
                const { x, y } = change.position;
                setDefinition(previous => ({ ...previous, nodes: previous.nodes.map(item => item.id === change.id ? { ...item, x, y } : item) }));
              }
            }}
            onEdgesChange={changes => {
              const removed = new Set(changes.filter(change => change.type === "remove").map(change => change.id));
              if (removed.size && !busy) setDefinition(previous => ({
                ...previous, edges: previous.edges.filter(edge => !removed.has(`${edge.source}:${edge.target}`)),
              }));
            }}
            onConnect={connect}>
            <Background />
            <Controls showInteractive={false} showFitView={false}
              className="[&_.react-flow__controls-button]:border-border! [&_.react-flow__controls-button]:bg-surface! [&_.react-flow__controls-button]:text-fg!" />
            <CanvasControls request={focusRequest} tr={tr} />
            {nodes.length > 3 && <MiniMap className="hidden rounded-lg border border-border sm:block" pannable zoomable
              style={{ width: 148, height: 94, backgroundColor: "var(--bg-surface)" }}
              nodeColor="var(--text-secondary)" maskColor="color-mix(in srgb, var(--bg-app) 72%, transparent)"
              ariaLabel={tr("แผนที่กราฟ", "Workflow minimap")} />}

          </ReactFlow>
        </div>
      </div>
      <fieldset disabled={busy} aria-labelledby="convoflow-node-settings" className="flex min-w-0 flex-col gap-3 rounded-xl border border-border bg-surface p-4 text-sm">
        <div className="flex items-center justify-between gap-2">
          <h2 id="convoflow-node-settings" className="font-semibold">{step ? stepName(step.kind, tr) : tr("ตั้งค่าโหนด", "Node settings")}</h2>
          {step && <Button variant="outline" size="sm" onClick={removeSelected} aria-label={tr("ลบ node", "Remove node")} title={tr("ลบ node", "Remove node")}><Trash2 size={14} /></Button>}
        </div>
        {!step && <p className="text-fg-2">{tr("เลือกโหนดบน Canvas", "Select a node on the canvas.")}</p>}
        {selectedIssue && <p className="text-xs text-amber-800 dark:text-amber-300">{issueCopy(selectedIssue, tr)}</p>}
        {previous && <span className="text-xs text-fg-2">
          {tr("รับจาก", "Input from")} {stepName(previous.kind, tr)}{incoming?.branch ? ` · ${branchName(incoming.branch, tr)}` : ""}
        </span>}
        {step && suggestedFrom.length === 1 && <Button variant="outline" size="sm" onClick={() => connect({
          source: suggestedFrom[0].node.id, target: step.id, sourceHandle: suggestedFrom[0].handle,
        })}>{tr(`เชื่อมจาก ${stepName(suggestedFrom[0].node.kind, tr)}`, `Connect from ${stepName(suggestedFrom[0].node.kind, tr)}`)}</Button>}
        {step?.kind === "source" && <SourceSettings key={step.channel_id ?? "none"} step={step} update={update} channels={channels} tr={tr} />}
        {step?.kind === "window" && <label className="grid gap-1">{tr("ย้อนหลัง", "Lookback")}
          <select className={control} value={step.days} onChange={event => update({ ...step, days: event.target.value === "7" ? 7 : 1 })}>
            <option value={1}>{tr("1 วัน", "1 day")}</option><option value={7}>{tr("7 วัน", "7 days")}</option>
          </select>
        </label>}
        {step?.kind === "keyword" && <>
          <KeywordSettings key={step.id} step={step} update={update} tr={tr} />
          {!step.words.length && <p className="text-xs text-fg-2">{tr("ถ้าเว้นว่าง ข้อความทั้งหมดจะผ่านตัวกรองนี้", "With no keywords, all messages pass this filter.")}</p>}
        </>}
        {step?.kind === "semantic" && <label className="grid gap-1">{tr("เกณฑ์ความหมาย", "Semantic criterion")}
          <textarea className={control} rows={3} maxLength={240} value={step.rule} onChange={event => update({ ...step, rule: event.target.value })} />
        </label>}
        {step?.kind === "choice" && <p className="text-fg-2">{tr("จำแนกตามประเภทคำขอของลูกค้า", "Classifies each conversation by the customer’s request.")}</p>}
        {step?.kind === "condition" && <label className="grid gap-1">{tr("จำนวนข้อความขั้นต่ำ", "Minimum messages")}
          <input type="number" className={control} min={1} max={50} value={step.minimum} onChange={event =>
            update({ ...step, minimum: Math.min(50, Math.max(1, Math.trunc(Number(event.target.value)) || 1)) })} />
        </label>}
        {step?.kind === "summary" && <>
          <label className="grid gap-1">{tr("ภาษาของรายงาน", "Report language")}
            <select className={control} value={step.language} onChange={event => update({ ...step, language: event.target.value === "en" ? "en" : "th" })}>
              <option value="th">ไทย</option><option value="en">English</option>
            </select>
          </label>
          <label className="grid gap-1">{tr("หัวข้อที่ต้องการเน้น (ไม่บังคับ)", "Focus topic (optional)")}
            <textarea className={control} rows={3} maxLength={240} value={step.focus} onChange={event => update({ ...step, focus: event.target.value })} />
          </label>
          <p className="text-xs text-fg-2">{tr("ตอนรัน ระบบส่งข้อความในกิ่งนี้ให้ LLM ที่ตั้งค่าไว้", "Runs send this branch’s text to the configured LLM.")}</p>
        </>}
        {step?.kind === "artifacts" && <fieldset className="grid gap-2">
          <legend className="font-medium">{tr("รูปแบบไฟล์", "File formats")}</legend>
          {artifactFormats.map(format => <label key={format} className="flex w-fit items-center gap-2">
            <input type="checkbox" checked={step.formats.includes(format)} onChange={event => update({
              ...step, formats: event.target.checked ? [...step.formats, format] : step.formats.filter(item => item !== format),
            })} />
            {format.toUpperCase()}
          </label>)}
        </fieldset>}
        {step?.kind === "action" && <>
          <label className="grid gap-1">{tr("ปลายทาง Custom API", "Custom API destination")}
            <select className={control} value={integrations.find(item => item.id === step.integration_id && item.version === step.integration_version)?.id ?? ""}
              onChange={event => {
                const integration = integrations.find(item => item.id === Number(event.target.value));
                update({ ...step, integration_id: integration?.id ?? null, integration_version: integration?.version ?? "" });
              }}>
              <option value="">{tr("เลือก integration", "Select an integration")}</option>
              {integrations.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
            </select>
          </label>
          {!integrations.length && <p className="text-xs text-fg-2">{integrationError
            ? tr("โหลด integration ไม่สำเร็จ", "Integrations could not be loaded.")
            : tr("เลือกได้เฉพาะ Custom API ที่รองรับการส่งรายงาน", "Only report-compatible Custom APIs are available.")}</p>}
        </>}
        {step && !!selectedOutputs?.length && <label className="grid gap-1">{tr("กิ่งผลลัพธ์", "Output branch")}
          <select className={control} value={branch ?? ""} onChange={event => setConnector({ branch: event.target.value, target: "" })}>
            {selectedOutputs.map(key => <option key={key} value={key}>{branchName(key, tr)}</option>)}
          </select>
        </label>}
        {step && !connected && possible.length > 1 && <label className="grid gap-1">{tr("เชื่อมไปยัง", "Connect to")}
          <select className={control} value={target?.id ?? ""} onChange={event => setConnector(previous => ({ ...previous, target: event.target.value }))}>
            {possible.map(node => <option key={node.id} value={node.id}>{stepName(node.kind, tr)}</option>)}
          </select>
        </label>}
        {step && (connected || target) && <Button variant="outline" size="sm" onClick={() => {
          if (connected) {
            setDefinition(previous => ({ ...previous, edges: previous.edges.filter(edge => edge !== connected) }));
          } else if (target) {
            connect({ source: step.id, target: target.id, sourceHandle: branch });
          }
        }}>{connected ? tr("ยกเลิกเส้นเชื่อม", "Disconnect")
          : tr(`เชื่อมไปยัง ${stepName(target.kind, tr)}`, `Connect to ${stepName(target.kind, tr)}`)}</Button>}

      </fieldset>
    </div>
    </>}
    {panel === "files" && saved && <ArtifactHistory key={saved.id} workflowId={saved.id} latestRunId={lastRun?.id} date={date} tr={tr} />}
    {panel === "runs" && !lastRun && <section className="rounded-xl border border-border bg-surface p-4 text-sm text-fg-2">
      {tr("ยังไม่มีผลรัน", "No runs yet.")}
    </section>}
    {panel === "runs" && lastRun && <section className="grid min-w-0 gap-2 rounded-xl border border-border bg-surface p-4">
      <h2 className="font-semibold">{oldRun ? tr("ผลรอบก่อนหน้า", "Earlier run") : tr("ผลรัน", "Run result")}</h2>
      {oldRun && <p className="text-sm text-fg-2">{tr("ผลนี้มาจาก Workflow ฉบับที่ระบุด้านล่าง", "This result belongs to the revision shown below.")}</p>}
      <p className="text-sm text-fg-2">{lastRun.channel} · {tr(`พบ ${lastRun.count} ข้อความ`, `${lastRun.count} matching messages`)} · {date(lastRun.at)}</p>
      <p className="text-xs text-fg-2">{date(lastRun.startAt)} – {date(lastRun.at)} · {tr("ฉบับ", "Revision")} {lastRun.revision}</p>
      {lastRun.messages.length < lastRun.count && <p className="text-xs text-fg-2">{tr(`แสดง ${lastRun.messages.length} ข้อความที่ยังเปิดดูได้`, `Showing ${lastRun.messages.length} available messages`)}</p>}
      {lastRun.logic.length > 0 && <div className="grid gap-2">
        {lastRun.logic.map(node => <div key={node.id} className="grid gap-1 rounded-lg border border-border p-2">
          <h3 className="text-sm font-semibold">{stepName(node.kind, tr)} {node.skipped && <span className="text-fg-2">{tr("· ข้าม", "· Skipped")}</span>}</h3>
          {node.action && saved && <ActionOutput key={lastRun.id} result={node.action} tr={tr} destination={destination?.name ?? ""}
            allowed={!dirty && !!destination && saved.revision === lastRun.revision}
            send={async () => parseDelivery(await workflowRequest(`${base}/workflows/${saved.id}/runs/${lastRun.id}/deliver`, { method: "POST" }))} />}
          {node.artifacts?.status === "source_unavailable" && <p role="status" className="text-sm text-fg-2">
            {tr("ข้อความต้นทางเปิดไม่ได้แล้ว", "Source messages are no longer available.")}
          </p>}
          {node.artifacts?.files.length && saved ? <ArtifactDownloads
            workflowId={saved.id} runId={lastRun.id} files={node.artifacts.files} tr={tr} /> : null}
          {!!node.artifacts?.failed.length && <p role="status" className="text-sm text-red-600">
            {tr("สร้างไฟล์ไม่สำเร็จ", "Could not create")} {node.artifacts.failed.map(format => format.toUpperCase()).join(", ")}
          </p>}
          {node.summary && <SummaryOutput result={node.summary} messages={lastRun.messages} tr={tr} />}
          {!node.skipped && node.branches.length > 0 && <div className="flex flex-wrap gap-2">
            {node.branches.map(outcome => <Button key={outcome.key} size="sm" disabled={!outcome.selected}
              variant={branchFilter?.node === node.id && branchFilter.branch === outcome.key ? "primary" : "outline"}
              onClick={() => setBranchFilter({ node: node.id, branch: outcome.key, ids: outcome.ids })}>
              {branchName(outcome.key, tr)} · {tr(`${outcome.rooms} ห้อง`, `${outcome.rooms} ${outcome.rooms === 1 ? "conversation" : "conversations"}`)}
            </Button>)}
          </div>}
        </div>)}
        {branchFilter && <Button variant="outline" size="sm" className="w-fit" onClick={() => setBranchFilter(null)}>{tr("แสดงทุกข้อความ", "Show all messages")}</Button>}
        {branchFilter && shownMessages?.length === 0 && <p role="status" className="text-sm text-fg-2">{tr("กิ่งนี้ไม่มีข้อความที่เปิดดูได้", "No available messages in this branch.")}</p>}
      </div>}
      <ul className="divide-y divide-border">
        {shownMessages?.map(item => <li key={item.id} className="grid gap-1 py-2 text-sm">
          <span className="text-xs text-fg-2">{item.room || (item.kind === "group" ? tr("กลุ่ม LINE", "LINE group") : tr("แชตส่วนตัว", "Direct chat"))} · {date(item.at)}</span>
          <p className="break-words whitespace-pre-wrap">{item.text}</p>
          <Link className="w-fit underline text-brand" href={item.href}>{tr("เปิดข้อความต้นทาง", "Open source message")}</Link>
        </li>)}
      </ul>
    </section>}
    {dirty && saved && (scheduleStatus === "active" || scheduleStatus === "unavailable" || scheduleStatus === "loading") &&
      <p role="status" className="text-sm text-amber-800 dark:text-amber-300">
        {scheduleStatus === "active"
          ? tr("การบันทึกหรือบันทึกและรันจะพักตารางเวลาที่เปิดอยู่", "Saving or saving and running will pause the active schedule.")
          : tr("หากตารางเวลาเปิดอยู่ การบันทึกจะพักตารางนั้น", "Saving pauses the schedule if it is active.")}
      </p>}
  </>;
}

export default function ConvoFlowPage() {
  const { locale } = useAdminLocale();
  const tr: Translate = (th, en) => locale === "th" ? th : en;
  const [workflows, setWorkflows] = useState<Workflow[]>([]);
  const [channels, setChannels] = useState<ReturnType<typeof parseChannels>>([]);
  const [active, setActive] = useState<Workflow | "new" | null>(null);
  const [failed, setFailed] = useState(false);
  const [loading, setLoading] = useState(true);
  const [deleting, setDeleting] = useState<number | null>(null);
  const [deleteError, setDeleteError] = useState("");

  useEffect(() => {
    const abort = new AbortController();
    Promise.all([
      workflowRequest(base + "/workflows", { signal: abort.signal }),
      workflowRequest(base + "/sources", { signal: abort.signal }),
    ]).then(([list, sources]) => {
      if (!Array.isArray(list)) throw new Error("Invalid workflow list");
      setWorkflows(list.map(parseWorkflow));
      setChannels(parseChannels(sources));
    }).catch(() => { if (!abort.signal.aborted) setFailed(true); })
      .finally(() => { if (!abort.signal.aborted) setLoading(false); });
    return () => abort.abort();
  }, []);

  async function removeWorkflow(workflow: Workflow) {
    if (deleting !== null || !window.confirm(tr(
      `ลบ Workflow “${workflow.name}” หรือไม่?\n\nตารางเวลา ผลรัน และไฟล์ที่สร้างจะถูกลบถาวร`,
      `Delete workflow “${workflow.name}”?\n\nIts schedule, run history, and generated files will be permanently deleted.`,
    ))) return;
    setDeleting(workflow.id);
    setDeleteError("");
    try {
      await workflowRequest(`${base}/workflows/${workflow.id}?revision=${workflow.revision}`, { method: "DELETE" });
      setWorkflows(previous => previous.filter(item => item.id !== workflow.id));
    } catch (error) {
      const reason = error instanceof Error ? error.message : "";
      setDeleteError(reason === "Workflow changed. Reload before deleting."
        ? tr("Workflow ถูกแก้ไข กรุณารีเฟรชแล้วลองใหม่", reason)
        : reason === "The workflow is running or sending a report. Try again after it finishes."
          ? tr("Workflow กำลังรันหรือส่งรายงาน ลองอีกครั้งเมื่อเสร็จ", reason)
          : tr("ลบ Workflow ไม่สำเร็จ โปรดตรวจสิทธิ์แล้วลองอีกครั้ง", "Could not delete the workflow. Check your access and try again."));
    } finally { setDeleting(null); }
  }

  return <main className="grid min-w-0 gap-4">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h1 className="flex items-center gap-2 text-2xl font-semibold"><WorkflowIcon aria-hidden />ConvoFlow</h1>
      {!active && <Button disabled={loading || failed || deleting !== null} onClick={() => setActive("new")}><Plus size={16} />{tr("สร้าง Workflow", "Create workflow")}</Button>}
    </div>
    {deleteError && !active && <p role="alert" className="text-sm text-danger">{deleteError}</p>}
    {active ? <Editor initial={active === "new" ? null : active} channels={channels} tr={tr} locale={locale} onBack={() => setActive(null)}
      onSaved={workflow => setWorkflows(previous => [workflow, ...previous.filter(item => item.id !== workflow.id)])} />
      : failed ? <p role="alert">{tr("เปิด ConvoFlow ไม่สำเร็จ", "Could not open ConvoFlow.")}</p>
      : loading ? <p role="status">{tr("กำลังโหลด", "Loading…")}</p>
      : <ul className="divide-y divide-border rounded-xl border border-border bg-surface">
        {workflows.length === 0 && <li className="p-4 text-sm text-fg-2">{tr("ยังไม่มี Workflow", "No workflows yet")}</li>}
        {workflows.map(workflow => <li key={workflow.id} className="flex items-center gap-2 pr-2">
          <button disabled={deleting !== null} className="flex min-w-0 flex-1 items-center justify-between gap-3 px-4 py-3 text-start hover:bg-hover" onClick={() => setActive(workflow)}>
            <span className="min-w-0 break-words font-medium">{workflow.name}</span>
            <span className="shrink-0 text-xs text-fg-2">{tr("ฉบับ", "Revision")} {workflow.revision}</span>
          </button>
          <Button variant="ghost" size="icon" className="shrink-0 text-danger" data-admin-write="true" disabled={deleting !== null}
            aria-label={tr(`ลบ Workflow ${workflow.name}`, `Delete workflow ${workflow.name}`)}
            title={tr("ลบ Workflow", "Delete workflow")} onClick={() => void removeWorkflow(workflow)}>
            <Trash2 aria-hidden />
          </Button>
        </li>)}
      </ul>}
  </main>;
}
