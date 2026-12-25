"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { Merge, Repeat, Timer, CircleStop, Table2, ArrowLeft, CalendarDays, Check, ChevronDown, Copy, FileOutput, Files, GitBranch, Inbox, ListFilter, LoaderCircle, Map as MapIcon, Maximize, Minus, Play, Plus, Send, Sparkles, Split, Trash2, Undo2, Workflow as WorkflowIcon, X, LayoutGrid, MoreHorizontal } from "lucide-react";
import ReactFlow, { Background, BaseEdge, EdgeLabelRenderer, getBezierPath, Handle, MarkerType, MiniMap, NodeToolbar, Position, ReactFlowProvider, useNodesInitialized, useReactFlow, useStore, useUpdateNodeInternals, getRectOfNodes, getViewportForBounds, type Connection, type NodeDimensionChange, type EdgeProps, type NodeProps, type OnConnectStartParams, type Viewport } from "reactflow";
import "reactflow/dist/style.css";

import { useAdminLocale } from "@/lib/admin-locale";
import { workflowRequest } from "@/lib/team-workflow";
import { Button } from "@/components/ui/Button";
import { actionOutputs, artifactFormats, isAlert, isReport, reportFormats, conditionScopes, acceptedInputs, arrangeSteps, branchName, canAddStep, channelSelection, connectionBlocker, conditionMinimum, conditionOutcomeName, initialDefinition, maxWorkflowNodes, newStep, nodeBranchName, nodeOutputs, parseDelivery, parseDeliveryReview, parseIntegrations, parseChannels, parseRooms, parseRun, runLabel, runTone, parseScopes, parseRecentRuns, parseWorkflow, previewBlocker, publishedSelection, selectedChannel, selectionReady, stepNumber, upstreamBranchNodes, type ConnectionBlocker, type Definition, type MessageKey, type SourceSelection, type WorkflowActivity, type RunNodeProgress, type Step, type StepKind, type StepResult, type Workflow, type WorkflowScope } from "./model";
import { ChoiceSettings } from "./ChoiceSettings";
import { DeliveryReview } from "./DeliveryReview";
import { ConditionSettings } from "./ConditionSettings";
import { NextNodeField, RouteCard, type NodeRouting } from "./NodeRoutes";

import { ArtifactDownloads, ArtifactHistory, ReportSettings } from "./Artifacts";
import { AuditHistory, WorkerHealth } from "./Operations";
import { WindowSettings, periodLabel, windowLabel } from "./WindowSettings";
import { IncidentQueue } from "./IncidentQueue";
import { TemplateGallery } from "./TemplateGallery";
import type { RuleTemplate, WorkflowTemplate } from "./templates";
import { SimulationSettings, SimulationResults } from "./Simulation";
import { BusinessQueue, RunProposals, ExtractionSettings } from "./BusinessReview";
import { ProcessingSettings } from "./ProcessingSettings";
import { ScheduleSettings, type ScheduleStatus } from "./ScheduleSettings";
import { WorkspaceDestinations } from "./WorkspaceDestinations";
import { channelTypeName, publishBlockerCopy, useSourcePreview, WorkspaceSourcePicker, type PreviewState } from "./SourcePicker";
import { workflowIssues } from "./readiness";
import { runWorkflowStep, streamWorkflowRun } from "./run-stream";

const base = "/convoflow";
const control = "min-w-0 rounded-lg border border-border bg-surface px-3 py-2 text-sm";
const nodeTypes = { step: FlowStep };
const edgeTypes = { removable: RemovableEdge };

type RemovableEdgeData = { onRemove: () => void; label: string; disabled: boolean };

/** A selected line shows a remove button at its middle, sized for a fingertip as well as a mouse. */
function RemovableEdge({ sourceX, sourceY, targetX, targetY, sourcePosition, targetPosition, markerEnd, style, selected, data }: EdgeProps<RemovableEdgeData>) {
  const [path, labelX, labelY] = getBezierPath({ sourceX, sourceY, targetX, targetY, sourcePosition, targetPosition });
  // The label layer zooms with the canvas; scale back so the button keeps a fingertip size at any zoom.
  const zoom = useStore(state => state.transform[2]);
  return <>
    <BaseEdge path={path} markerEnd={markerEnd} interactionWidth={24}
      style={selected ? { ...style, stroke: "var(--color-brand)", strokeWidth: 3 } : style} />
    {selected && data && !data.disabled && <EdgeLabelRenderer>
      <button type="button" aria-label={data.label} title={data.label} onClick={data.onRemove}
        style={{ transform: `translate(-50%, -50%) translate(${labelX}px, ${labelY}px) scale(${1 / zoom})` }}
        className="nodrag nopan pointer-events-auto absolute grid size-9 place-items-center rounded-full">
        <span className="grid size-6 place-items-center rounded-full border border-border bg-surface text-fg shadow-md hover:border-danger hover:text-danger">
          <X size={14} aria-hidden />
        </span>
      </button>
    </EdgeLabelRenderer>}
  </>;
}
const minimumNodeHighlightMs = 320;

type CanvasStatus = RunNodeProgress["status"] | "pending";
const statusStyle: Record<CanvasStatus, string> = {
  pending: "border-border text-fg-2",
  running: "border-brand ring-[3px] ring-brand/45 text-brand",
  succeeded: "border-success ring-2 ring-success/60 text-success",
  skipped: "border-border text-fg-2",
  failed: "border-danger ring-2 ring-danger/60 text-danger",
  partial: "border-warning ring-2 ring-warning/60 text-warning",
  preview: "border-success ring-2 ring-success/60 text-success",
};

function statusCopy(status: CanvasStatus, tr: Translate) {
  switch (status) {
    case "pending": return tr("รอทำงาน", "Pending");
    case "running": return tr("กำลังทำงาน", "Running");
    case "succeeded": return tr("สำเร็จ", "Completed");
    case "skipped": return tr("ข้าม", "Skipped");
    case "failed": return tr("ผิดพลาด", "Failed");
    case "partial": return tr("สำเร็จบางส่วน", "Partial");
    case "preview": return tr("เตรียมรายงานแล้ว", "Report prepared");
  }
}

const stepIcons = {
  manual: Play, source: Inbox, window: CalendarDays, keyword: ListFilter, semantic: Sparkles,
  extract: Sparkles, split: Split, merge: Merge, loop: Repeat, wait: Timer, stop: CircleStop, table: Table2,
  choice: Split, condition: GitBranch, summary: FileOutput, action: Send, artifacts: Files,
} satisfies Record<StepKind, typeof Play>;

type DropState = { ok: true } | { ok: false; reason: string };

function FlowStep({ id, data, selected }: NodeProps<{
  label: string; detail: string; issue?: string; step: Step; tr: Translate; status?: CanvasStatus; drop?: DropState;
  roomCounts?: Partial<Record<string, number>>;
}>) {
  const branches = nodeOutputs(data.step);
  const handleIds = branches?.join(",");
  const updateNodeInternals = useUpdateNodeInternals();
  useEffect(() => { updateNodeInternals(id); }, [id, handleIds, updateNodeInternals]);
  const Icon = stepIcons[data.step.kind];
  const drop = data.drop;
  return <div data-run-status={data.status} data-drop={drop ? (drop.ok ? "ok" : "blocked") : undefined} title={drop && !drop.ok ? drop.reason : undefined}
    className={`w-44 rounded-xl border bg-surface p-2.5 shadow-sm transition-opacity ${data.status ? statusStyle[data.status] : "border-border"} ${selected ? "border-brand ring-[3px] ring-brand/45 bg-selected" : ""} ${drop?.ok ? "border-emerald-500! ring-4! ring-emerald-500/75!" : ""} ${drop && !drop.ok ? "opacity-45" : ""}`}>
    {data.step.kind !== "manual" && <Handle type="target" position={Position.Left} />}
    <div className="flex items-center gap-2">
      <span className="grid size-7 shrink-0 place-items-center rounded-md bg-selected text-brand"><Icon size={15} aria-hidden /></span>
      <div className="min-w-0">
        <div className="text-sm font-semibold text-fg">{data.label}</div>
        {data.detail && <div className="truncate text-xs text-fg-2" title={data.detail}>{data.detail}</div>}
      </div>
    </div>
    {data.status && <span className="mt-1.5 flex items-center gap-1 text-xs font-medium">
      {data.status === "running" && <LoaderCircle size={12} className="motion-safe:animate-spin" aria-hidden />}
      {data.status === "succeeded" && <Check size={12} aria-hidden />}
      {statusCopy(data.status, data.tr)}
    </span>}
    {data.issue && <p className="mt-1 text-xs text-amber-800 dark:text-amber-300">{data.issue}</p>}
    {branches?.length ? <ul style={{ listStyle: "none" }} className="mt-2 grid gap-1 border-t border-border pt-2 text-end text-xs text-fg-2">
      {branches.map(branch => <li key={branch} className="relative">
        <span className="block truncate" title={nodeBranchName(data.step, branch, data.tr)}>
          {nodeBranchName(data.step, branch, data.tr)}{data.roomCounts?.[branch] !== undefined && ` · ${data.roomCounts[branch]}`}
        </span>
        <Handle type="source" id={branch} position={Position.Right} style={{ right: -15 }} />
      </li>)}
    </ul> : data.step.kind !== "action" && data.step.kind !== "artifacts" && <Handle type="source" position={Position.Right} />}
  </div>;
}

type Translate = (th: string, en: string) => string;

function exportLimitMessage(reason: unknown, tr: Translate) {
  switch (reason) {
    case "header": return tr("ลดหัวรายงานให้เหลือไม่เกิน 300 ตัวอักษรหลังแทนค่า", "Shorten the expanded header to 300 characters.");
    case "footer": return tr("ลดท้ายรายงานให้เหลือไม่เกิน 180 ตัวอักษรหลังแทนค่า", "Shorten the expanded footer to 180 characters.");
    case "cell": return tr("ลดข้อความในเซลล์ให้ไม่เกิน 32,767 ตัวอักษร", "Shorten cell text to 32,767 characters.");
    case "rows": return tr("เกิน 3,000 แถว ลองลดช่วงเวลา", "Over 3,000 rows. Shorten the period.");
    case "pages": return tr("เกิน 100 หน้า ลองลดช่วงเวลา", "Over 100 pages. Shorten the period.");
    case "bytes": return tr("ไฟล์เกิน 1 MiB ลองลดช่วงเวลา", "File exceeds 1 MiB. Shorten the period.");
    default: return tr("เกินขีดจำกัดการส่งออก", "Export limit exceeded.");
  }
}

function stepName(kind: StepKind, tr: Translate) {
  switch (kind) {
    case "manual": return tr("รันด้วยตนเอง", "Manual trigger");
    case "source": return tr("แหล่งบทสนทนา", "Channel source");
    case "window": return tr("ช่วงเวลา", "Time range");
    case "keyword": return tr("คำค้น", "Keyword");
    case "semantic": return tr("ถาม AI", "Ask AI");
    case "choice": return tr("ให้ AI จัดกลุ่ม", "Choice");
    case "condition": return "If/Else";
    case "table": return tr("ตารางคำนวณ","Table");
    case "extract": return tr("สกัดข้อมูลธุรกิจ","Extract business data");
    case "split": return tr("แยกข้อมูล","Split");
    case "merge": return tr("รวมกิ่ง","Merge");
    case "loop": return tr("วนทีละชุด","Batch loop");
    case "wait": return tr("หน่วงเวลา","Wait");
    case "stop": return tr("จบกิ่ง","Stop");
    case "summary": return tr("สรุปด้วย AI", "LLM Summary");
    case "action": return tr("ส่งรายงาน", "Action");
    case "artifacts": return tr("บันทึกเป็นไฟล์", "Artifacts");
  }
}

function stepPurpose(kind: StepKind, tr: Translate) {
  switch (kind) {
    case "manual": return tr("เริ่ม workflow เมื่อกดรัน", "Starts when you press Run");
    case "source": return tr("เลือกแหล่งบทสนทนา", "Select conversation sources");
    case "window": return tr("เลือกช่วงข้อมูล", "Select the data window");
    case "keyword": return tr("คัดเฉพาะข้อความที่มีคำที่กำหนด", "Keeps messages with chosen words");
    case "semantic": return tr("ให้ AI ตอบว่าบทสนทนาตรงเกณฑ์หรือไม่", "AI answers whether a conversation meets your criterion");
    case "choice": return tr("ให้ AI แยกบทสนทนาเป็นหลายกลุ่ม", "AI sorts conversations into groups");
    case "condition": return tr("แยกทางตามกฎ เช่น จำนวนข้อความหรือคำค้น", "Branches on rules like message count or keywords");
    case "table": return tr("จัดกลุ่มและคำนวณ","Group and aggregate");
    case "extract": return tr("วิเคราะห์ข้อความลูกค้าด้วย AI","Analyze customer messages with AI");
    case "split": return tr("แยกตามผู้ส่งหรือทำสำเนา","Separate senders or copy");
    case "merge": return tr("รวมข้อความไม่ซ้ำ","Union of inputs");
    case "loop": return tr("หยุดตามคำค้นหรือเมื่อข้อมูลหมด","Stop at a keyword or end of input");
    case "wait": return tr("พักก่อนทำขั้นต่อไป","Delay the next step");
    case "stop": return tr("หยุดเฉพาะกิ่งนี้","End this path");
    case "summary": return tr("ให้ AI สรุปบทสนทนาเป็นรายงาน", "AI writes a report from the conversations");
    case "action": return tr("ส่งรายงานไปยังระบบปลายทาง", "Sends the report to a Custom API");
    case "artifacts": return tr("บันทึกรายงานเป็นไฟล์", "Saves the report as files");
  }
}

function stepTitle(step: Pick<Step, "kind" | "id">, tr: Translate) {
  const name = stepName(step.kind, tr);
  const number = stepNumber(step);
  return number === 1 ? name : `${name} ${number}`;
}

function StepRoutes({ step, routing, required, tr }: {
  step: Step; routing: NodeRouting; required: boolean; tr: Translate;
}) {
  const branches = nodeOutputs(step);
  if (!branches) return <NextNodeField route={routing.routeFor(null)} onChange={target => routing.onChange(null, target)}
    required={required} tr={tr} />;
  if (!branches.length) return <p className="text-xs text-fg-2">{tr("เส้นทางจบที่ขั้นตอนนี้", "This path ends at this node.")}</p>;
  const outcomes = step.kind === "semantic" ? branches.slice(0, 2) : branches;
  const minimum = step.kind === "condition" ? conditionMinimum(step) : null;
  function card(key: string, description?: string) {
    return <RouteCard key={key} label={nodeBranchName(step, key, tr)} route={routing.routeFor(key)}
      onChange={isReport(step) && key === "success" ? undefined : target => routing.onChange(key, target)}
      onAction={(target, connected) => routing.onAction(key, target, connected)} description={description} tr={tr} />;
  }
  return <div className="grid gap-2 border-t border-border pt-3">
    <h3 className="font-medium">{step.kind === "summary" ? tr("เมื่อสรุปสำเร็จ", "When the summary is ready")
      : tr("เส้นทางตามผลลัพธ์", "Routing by outcome")}</h3>
    {isReport(step) && <p className="text-xs text-fg-2">{tr("ส่งได้หลายปลายทาง และเก็บไฟล์ได้พร้อมกัน", "Send to several destinations and save files from the same report.")}</p>}
    {outcomes.map(key => card(key, minimum === null ? undefined : key === "true"
      ? tr(`มีอย่างน้อย ${minimum} ข้อความ`, `At least ${minimum} messages.`)
      : tr(`มีน้อยกว่า ${minimum} ข้อความ`, `Fewer than ${minimum} messages.`)))}
    {step.kind === "semantic" && <>
      <h3 className="mt-1 font-medium">{tr("กิ่งสำรอง", "Fallback branches")}</h3>
      {card("uncertain", tr("เมื่อหลักฐานไม่พอหรือคะแนนต่ำกว่าเกณฑ์", "When evidence is insufficient or the scores are below threshold."))}
      {card("error", tr("เมื่อ AI ตอบไม่ได้เพราะระบบขัดข้อง", "When the Decision Model cannot complete the decision."))}
    </>}
  </div>;
}

type FocusRequest = { nodeId?: string };

/** The first view fits the whole flow down to FIT_FLOOR; a larger flow opens at READABLE_ZOOM from the trigger instead. */
const FIT_FLOOR = 0.7;
const READABLE_ZOOM = 0.85;
const VIEW_MARGIN = 24;

/** Says how much of the flow is on screen, so a view that starts zoomed in never hides steps silently. */
function VisibleSteps({ tr }: { tr: Translate }) {
  const { fitView } = useReactFlow();
  const counts = useStore(state => {
    const [x, y, zoom] = state.transform;
    const nodes = [...state.nodeInternals.values()];
    const shown = nodes.filter(node => {
      const left = node.position.x * zoom + x, top = node.position.y * zoom + y;
      return left + (node.width ?? 176) * zoom > 0 && left < state.width && top + (node.height ?? 60) * zoom > 0 && top < state.height;
    }).length;
    return `${shown}/${nodes.length}`;
  });
  const [shown, total] = counts.split("/").map(Number);
  if (!total || shown >= total) return null;
  return <div className="absolute bottom-3 right-3 z-5 flex items-center gap-2 rounded-lg border border-border bg-surface py-1 pe-1 ps-3 text-sm text-fg-2 shadow-sm">
    <span>{tr(`เห็น ${shown} จาก ${total} ขั้นตอน`, `${shown} of ${total} steps in view`)}</span>
    <Button size="sm" variant="ghost" className="h-7 px-2 text-brand" onClick={() => fitView({ padding: 0.12, maxZoom: 1 })}>
      {tr("ดูทั้งหมด", "Show all")}</Button>
  </div>;
}

function CanvasControls({ request, selectedId, sheetTall, initialView, onViewport, onArrange, arrangeDisabled, showMap, onToggleMap, tr }: {
  request: FocusRequest | null; selectedId: string | null; sheetTall: boolean; initialView: boolean; onViewport: (viewport: Viewport) => void;
  onArrange: (direction: "right" | "down") => void; arrangeDisabled: boolean; showMap: boolean; onToggleMap: () => void; tr: Translate;
}) {
  const initialized = useNodesInitialized();
  const { zoomIn, zoomOut, getNode, getNodes, getViewport, setViewport } = useReactFlow();
  const domNode = useStore(state => state.domNode);
  const width = useStore(state => state.width);
  const height = useStore(state => state.height);
  const appliedRequest = useRef<FocusRequest | null>(null);
  const placed = useRef(false);

  const showFlow = useCallback((options?: { duration: number }) => {
    if (!width || !height) return;
    const bounds = getRectOfNodes(getNodes());
    const fitted = getViewportForBounds(bounds, width, height, 0.25, 1, 0.12);
    const zoom = READABLE_ZOOM;
    const next = fitted.zoom >= FIT_FLOOR ? fitted : {
      zoom, x: VIEW_MARGIN - bounds.x * zoom,
      y: bounds.height * zoom <= height - 2 * VIEW_MARGIN
        ? height / 2 - (bounds.y + bounds.height / 2) * zoom : VIEW_MARGIN - bounds.y * zoom,
    };
    setViewport(next, options);
    onViewport(next);
  }, [getNodes, height, onViewport, setViewport, width]);

  useEffect(() => {
    if (!initialized || placed.current || !width || !height) return;
    placed.current = true;
    if (initialView) showFlow();
  }, [height, initialView, initialized, showFlow, width]);
  const motion = () => ({ duration: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? 0 : 200 });

  // Pans, at the current zoom, only when the node or its toolbar is hidden behind an edge or the settings sheet.
  useEffect(() => {
    const target = request && request !== appliedRequest.current ? request.nodeId : selectedId;
    if (!initialized || !target || !domNode) return;
    let frame = requestAnimationFrame(() => {
      frame = requestAnimationFrame(() => {
        const node = getNode(target);
        if (!node) return;
        if (request?.nodeId === target) appliedRequest.current = request;
        const box = domNode.getBoundingClientRect();
        let bottom = box.height;
        const sheet = document.getElementById("convoflow-node-panel")?.getBoundingClientRect();
        if (sheet && sheet.left < box.right && sheet.right > box.left && sheet.top < box.bottom) bottom = Math.min(bottom, sheet.top - box.top);
        const top = VIEW_MARGIN + (window.matchMedia("(min-width: 1024px)").matches ? 52 : 0);
        const { x, y, zoom } = getViewport();
        const nodeWidth = (node.width ?? 176) * zoom;
        const nodeHeight = (node.height ?? 60) * zoom;
        const left = node.position.x * zoom + x;
        const nodeTop = node.position.y * zoom + y;
        if (left >= VIEW_MARGIN && left + nodeWidth <= box.width - VIEW_MARGIN && nodeTop >= top && nodeTop + nodeHeight <= bottom - VIEW_MARGIN) return;
        const room = bottom - VIEW_MARGIN - top;
        const next = {
          zoom, x: box.width / 2 - (node.position.x * zoom + nodeWidth / 2),
          y: nodeHeight > room ? top - node.position.y * zoom : top + (room - nodeHeight) / 2 - node.position.y * zoom,
        };
        setViewport(next, { duration: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? 0 : 180 });
        onViewport(next);
      });
    });
    return () => cancelAnimationFrame(frame);
  }, [domNode, getNode, getViewport, initialized, onViewport, request, selectedId, setViewport, sheetTall, width, height]);
  return <div role="group" aria-label={tr("เครื่องมือ Canvas", "Canvas tools")} className="flex shrink-0 items-center gap-1.5">
    <div className="flex rounded-lg border border-border bg-surface">
      <Button size="iconSmall" variant="ghost" className="max-sm:size-8 rounded-s-lg rounded-e-none" disabled={!initialized}
        aria-label={tr("ซูมออก", "Zoom out")} title={tr("ซูมออก", "Zoom out")} onClick={() => zoomOut()}><Minus aria-hidden /></Button>
      <Button size="iconSmall" variant="ghost" className="max-sm:size-8 rounded-s-none rounded-e-lg border-s border-border" disabled={!initialized}
        aria-label={tr("ซูมเข้า", "Zoom in")} title={tr("ซูมเข้า", "Zoom in")} onClick={() => zoomIn()}><Plus aria-hidden /></Button>
    </div>
    <Button size="sm" variant="outline" className="px-2 max-sm:h-9" disabled={!initialized}
      aria-label={tr("ย่อให้เห็นทุกขั้นตอน", "Fit to view")} title={tr("ย่อให้เห็นทุกขั้นตอน", "Fit to view")}
      onClick={() => showFlow(motion())}>
      <Maximize aria-hidden /><span className="hidden sm:inline">{tr("พอดีจอ", "Fit to view")}</span>
    </Button>
    <Button size="sm" variant="outline" className="px-2 max-sm:h-9" disabled={!initialized || arrangeDisabled}
      aria-label={tr("จัดเรียงขั้นตอนอัตโนมัติ", "Tidy layout")} title={tr("จัดเรียงขั้นตอนอัตโนมัติ", "Tidy layout")}
      onClick={() => { onArrange(width < 640 ? "down" : "right"); requestAnimationFrame(() => requestAnimationFrame(() => showFlow(motion()))); }}>
      <LayoutGrid aria-hidden /><span className="hidden sm:inline">{tr("จัดเรียง", "Tidy")}</span>
    </Button>
    <Button size="sm" variant={showMap ? "primary" : "outline"} className="px-2 max-sm:h-9" disabled={!initialized}
      aria-pressed={showMap} aria-label={tr("แผนที่ภาพรวม", "Map")} title={tr("แผนที่ภาพรวม", "Map")} onClick={onToggleMap}>
      <MapIcon aria-hidden /><span className="hidden sm:inline">{tr("แผนที่", "Map")}</span>
    </Button>
  </div>;
}

function issueCopy(issue: ReturnType<typeof workflowIssues>[number], tr: Translate) {
  switch (issue.code) {
    case "missing": return tr(`เพิ่ม ${stepName(issue.kind, tr)}`, `Add ${stepName(issue.kind, tr)}`);
    case "connect": return issue.from
      ? tr(`เชื่อมจาก ${stepName(issue.from, tr)}`, `Connect from ${stepName(issue.from, tr)}`)
      : tr("ต่อขั้นนี้เข้ากับขั้นก่อนหน้า", "Connect to the workflow");
    case "channel": return tr("เลือกช่องทาง", "Select a channel");
    case "selection": return tr("เลือกสิ่งที่ Source จะอ่านให้ครบ", "Finish choosing what the Source reads");
    case "rule": return tr("พิมพ์คำถามที่ให้ AI ตอบ", "Enter a semantic criterion");
    case "merge_inputs": return tr("ต่ออย่างน้อยสองกิ่งเข้าจุดรวม", "Connect at least two inputs to Merge");
    case "integration": return tr("เลือกระบบปลายทาง", "Select a Custom API destination");
    case "message": return tr("พิมพ์ข้อความแจ้งเตือน", "Enter the alert message");
    case "attachment": return tr("เลือกไฟล์ที่สร้างจากรายงานเดียวกัน", "Choose a file built from the same report");
    case "formats": return tr("เลือกอย่างน้อยหนึ่งรูปแบบไฟล์", "Select at least one file format");
    case "keywords": return tr("ใช้ไม่เกิน 10 คำค้น คำละ 100 ตัวอักษร", "Use up to 10 keywords, 100 characters each");
    case "choice_names": return tr("ตั้งชื่อตัวเลือกให้ครบและไม่ซ้ำกัน", "Enter a distinct name for each option.");
    case "choice_thresholds": return tr("ค่าความมั่นใจต้องอยู่ระหว่าง 0 ถึง 1", "Decision Model thresholds must be between 0 and 1.");
    case "condition_keyword": return tr("ระบุคำค้นของเงื่อนไข", "Enter a keyword for the condition.");
    case "condition_branch": return tr("เลือกกิ่งจากขั้นตอนก่อนหน้าในเส้นทางเดียวกัน", "Select a branch from an upstream node on this path.");
  }
}

function kindList(kinds: StepKind[], tr: Translate) {
  const names = kinds.map(kind => stepName(kind, tr));
  return names.length < 2 ? names.join("") : `${names.slice(0, -1).join(", ")} ${tr("หรือ", "or")} ${names.at(-1)}`;
}

function blockerCopy(blocker: ConnectionBlocker, source: Step | undefined, target: Step | undefined, branch: string | null, tr: Translate) {
  const from = source ? stepTitle(source, tr) : "";
  const to = target ? stepTitle(target, tr) : "";
  switch (blocker.code) {
    case "self": return tr("ต่อขั้นตอนเข้ากับตัวเองไม่ได้", "A node cannot connect to itself.");
    case "manual_input": return tr("รันด้วยตนเองเป็นจุดเริ่มของ flow จึงรับเส้นเข้าไม่ได้", "Manual trigger starts the flow, so it has no input.");
    case "terminal": return tr(`${from} เป็นปลายทางของ flow จึงส่งต่อไม่ได้`, `${from} ends the flow, so it has no output.`);
    case "target_has_input": return tr(`${to} มีเส้นรับเข้าอยู่แล้ว แต่ละขั้นตอนรับเข้าได้ทางเดียว ลบเส้นเดิมก่อน`, `${to} already has an input. Each node takes one input, so remove the existing line first.`);
    case "branch_used": {
      const name = source && branch ? ` "${nodeBranchName(source, branch, tr)}"` : "";
      return tr(`ทางออก${name}ของ ${from} ต่อไปที่อื่นอยู่แล้ว ลบเส้นเดิมก่อน`, `The${name} output of ${from} is already connected. Remove that line first.`);
    }
    case "action_input": return tr(`ขั้นตอน "ส่งรายงาน" รับได้จากทางออก "${branchName("success", tr)}" ของรายงาน หรือกิ่งของขั้นตอนตัดสินใจ`, `Action accepts a report's "${branchName("success", tr)}" output or a logic branch.`);
    case "artifacts_input": return tr(`ขั้นตอน "บันทึกเป็นไฟล์" รับได้จากทางออก "${branchName("artifacts", tr)}" ของตารางหรือสรุป AI เท่านั้น`, `Artifacts only accepts the "${branchName("artifacts", tr)}" output of Table or LLM Summary.`);
    case "summary_output": return tr("ต่อรายงานเข้ากับปลายทางหรือไฟล์เท่านั้น", "Reports only connect to Action and Artifacts.");
    case "cycle": return tr("เส้นนี้จะทำให้ flow วนกลับมาที่เดิม", "This line would make the flow loop back on itself.");
    case "keyword_first": return tr("flow นี้มีคำค้นอยู่ ช่วงเวลาจึงต้องต่อกับคำค้นก่อน", "This flow has a Keyword node, so Time range must connect to it first.");
    case "order": return tr(`${from} ต่อได้เฉพาะ ${kindList(blocker.expected, tr)}`, `${from} can only connect to ${kindList(blocker.expected, tr)}.`);
  }
}

function acceptedOutputs(source: Step, branch: string | null): StepKind[] {
  if (source.kind === "summary" || source.kind === "table") return branch === "artifacts" ? ["artifacts"] : branch === "success" ? ["action"] : ["action", "artifacts"];
  return (Object.keys(acceptedInputs) as StepKind[]).filter(kind => kind !== "artifacts" && acceptedInputs[kind].includes(source.kind));
}

const nodeGroups: StepKind[][] = [
  ["manual", "source"], ["window", "keyword", "semantic", "choice", "condition", "extract", "split", "merge", "loop", "wait", "stop"], ["table", "summary", "action", "artifacts"],
];

type RunOutput = ReturnType<typeof parseRun>;

function Coverage({ coverage, tr }: { coverage: RunOutput["logic"][number]["coverage"]; tr: Translate }) {
  if (!coverage) return null;
  const reasons: Record<string, string> = {
    budget: tr("เกินเวลา/จำนวนครั้ง", "AI limit reached"),
    context: tr("ข้อความไม่ครบหรือยาวเกิน", "Missing or truncated text"),
    model_error: tr("AI ขัดข้อง", "AI error"),
    missing_identity_or_field: tr("ขาดรหัสหรือข้อมูลสำหรับประเมิน", "Missing identity or field"),
    no_permission: tr("ไม่มีสิทธิ์อ่านบัญชี", "No access to the account"),
    inactive: tr("บัญชีหยุดใช้งาน", "Account inactive"),
    not_found: tr("ไม่พบบัญชี", "Account not found"),
    room_not_found: tr("ไม่พบห้อง", "Conversation not found"),
  };
  return <p role="status" className="text-sm text-amber-800 dark:text-amber-300">
    {coverage.unit === "accounts"
      ? tr(`อ่านไม่ครบ ${coverage.incomplete}/${coverage.total} บัญชี ผลนี้ไม่ใช่ยอดรวมครบถ้วน`,
        `Could not read ${coverage.incomplete}/${coverage.total} accounts. These results are not complete totals.`)
      : tr(`วิเคราะห์ไม่ครบ ${coverage.incomplete}/${coverage.total} ข้อความ`,
        `Incomplete analysis for ${coverage.incomplete}/${coverage.total} messages`)}
    {" · "}{coverage.reasons.map(({ reason, count }) => `${reasons[reason] ?? reason} ${count}`).join(" · ")}
  </p>;
}

function SummaryOutput({ result, messages, tr, hasCoverage }: {
  hasCoverage: boolean;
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
  if (result.rows) return <div className="max-h-80 overflow-auto">
    <table className="w-full text-start text-sm">
      <thead className="sticky top-0 bg-surface"><tr>
        <th className="text-start">{tr("กลุ่ม","Group")}</th>
        <th className="text-end">{result.metric} ({result.field})</th>
        <th className="text-end">{tr("หลักฐาน","Evidence")}</th>
      </tr></thead>
      <tbody>{result.rows.map((row,index) => <tr key={row.group} className="border-t border-border">
        <td className="break-all py-2">{row.group}</td><td className="text-end tabular-nums">{row.value}</td>
        <td className="text-end">{result.points[index]?.ids.map((key,i) => {
          const message = messages.find(m => m.id === key);
          return message && <Link className="px-1 text-brand underline" key={key} href={message.href}
            aria-label={tr("เปิดข้อความ ","Open message ")+key}>{i+1}</Link>;
        })}</td>
      </tr>)}</tbody>
    </table>
  </div>;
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
    {result.limited && !hasCoverage && <p className="text-xs text-fg-2">
      {tr("สรุปจากข้อความบางส่วนตามขนาดที่โมเดลรองรับ", "The summary uses a limited excerpt of the input.")}
    </p>}
  </>;
}

function ActionOutput({ result, destination, allowed, scoped, tr, review, send }: {
  result: NonNullable<RunOutput["logic"][number]["action"]>;
  destination: string; allowed: boolean; scoped: boolean; tr: Translate;
  review: () => Promise<ReturnType<typeof parseDeliveryReview>>;
  send: (operation: "send" | "retry" | "received" | "not_received", review?: string) => Promise<string>;
}) {
  const [confirmation, setConfirmation] = useState<{ operation: "send" | "retry" } & ReturnType<typeof parseDeliveryReview> | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState(result.status);
  const shown = status === "preview" ? result.status : status;
  const labels: Record<string, string> = {
    preview: tr("ตัวอย่างพร้อมส่ง", "Preview ready"),
    sending: tr("กำลังส่ง", "Sending"),
    accepted: tr("ปลายทางรับคำขอแล้ว ยังไม่ยืนยันว่าผู้รับได้อ่าน", "Accepted by the destination. This does not confirm that anyone read it."),
    retryable: tr("ปลายทางยังไม่รับคำขอ ลองใหม่ได้โดยไม่ซ้ำ", "The destination did not take the request. Retrying cannot duplicate it."),
    rejected: tr("ปลายทางปฏิเสธรายงาน", "The destination rejected the report."),
    unconfirmed: tr("ยังยืนยันผลการส่งไม่ได้ ตรวจที่ปลายทางก่อนส่งใหม่", "Delivery is unconfirmed. Check the destination before sending again."),
    blocked: tr("ระงับการส่งเพราะสิทธิ์หรือการตั้งค่าเปลี่ยน", "Delivery was blocked after access or settings changed."),
    incomplete: tr("ผลไม่ครบ ระงับการส่ง", "Incomplete report. Delivery blocked."),
    source_unavailable: tr("ข้อความต้นทางเปิดไม่ได้แล้ว", "Source messages are no longer available."),
  };
  async function deliver(operation: Parameters<typeof send>[0]) {
    setBusy(true);
    setError("");
    try {
      setStatus(await send(operation, confirmation?.review));
      setConfirmation(null);
    } catch (error) {
      setConfirmation(null);
      setError(error instanceof Error ? error.message : tr("ตรวจผลการส่งไม่ได้", "Unable to verify delivery."));
    } finally {
      setBusy(false);
    }
  }
  async function openReview(operation: "send" | "retry") {
    setBusy(true);
    setError("");
    try {
      setConfirmation({ operation, ...await review() });
    } catch (error) {
      setError(error instanceof Error ? error.message : tr("เปิดข้อมูลผู้รับไม่ได้", "The recipient could not be loaded."));
    } finally {
      setBusy(false);
    }
  }
  return <div className="grid gap-2">
    <p role="status" className="text-sm">{destination && <strong className="font-medium">{destination} · </strong>}{labels[shown] ?? runLabel(shown, tr)}
      {result.attempts > 1 && <span className="text-fg-2"> · {tr(`ส่ง ${result.attempts} ครั้ง`, `${result.attempts} attempts`)}</span>}</p>
    {result.fields && <details>
      <summary className="cursor-pointer text-sm text-brand">{tr("ข้อมูลที่จะส่ง", "Report payload")}</summary>
      <p className="mt-2 text-xs text-fg-2">{result.fields.name} · {tr(`${result.fields.count} ข้อความ`, `${result.fields.count} messages`)}</p>
      <pre className="mt-1 whitespace-pre-wrap break-words text-sm">{result.fields.report}</pre>
    </details>}
    {shown === "preview" && allowed && !confirmation && <Button size="sm" className="w-fit" variant="outline" disabled={busy} data-viewer-action-bypass={scoped}
      onClick={() => void openReview("send")}>{tr("ส่งรายงาน…", "Send report…")}</Button>}
    {allowed && confirmation && <div className="grid gap-2">
      <p className="text-sm">{tr("ตรวจผู้รับและข้อมูลก่อนส่งจริง", "Check the recipient and content before sending.")}</p>
      <DeliveryReview card={confirmation.card} tr={tr} />
      <div className="flex flex-wrap gap-2">
        <Button size="sm" disabled={busy} data-viewer-action-bypass={scoped} onClick={() => void deliver(confirmation.operation)}>{tr("ยืนยันส่ง", "Confirm send")}</Button>
        <Button size="sm" disabled={busy} variant="outline" onClick={() => setConfirmation(null)}>{tr("ยกเลิก", "Cancel")}</Button>
      </div>
    </div>}
    {["retryable", "blocked", "rejected"].includes(shown) && allowed && !confirmation && <Button size="sm" className="w-fit" variant="outline" disabled={busy}
      data-viewer-action-bypass={scoped} onClick={() => void openReview("retry")}>{tr("ลองส่งปลายทางนี้อีกครั้ง", "Retry this destination")}</Button>}
    {shown === "unconfirmed" && <div className="flex flex-wrap items-center gap-2">
      <span className="text-sm">{tr("ตรวจที่ปลายทางแล้วพบว่า", "At the destination, the report was")}</span>
      <Button size="sm" variant="outline" disabled={busy} data-viewer-action-bypass={scoped} onClick={() => void deliver("received")}>{tr("ได้รับแล้ว", "Received")}</Button>
      <Button size="sm" variant="outline" disabled={busy} data-viewer-action-bypass={scoped} onClick={() => void deliver("not_received")}>{tr("ไม่ได้รับ", "Not received")}</Button>
    </div>}
    {error && <p role="alert" className="text-sm text-red-600">{error}</p>}
  </div>;
}

type StepBlock = { code: "unsaved" } | { code: "upstream_required"; nodeId: string } | { code: "error"; detail: string };
type StepRunState = { phase: "running" } | { phase: "done"; result: StepResult } | { phase: "blocked"; block: StepBlock };
const noStepRuns = new Map<string, StepRunState>();

function StepResultView({ step, result, skippedBy, tr }: { step: Step; result: StepResult; skippedBy?: Step; tr: Translate }) {
  const { output } = result;
  const rooms = (count: number) => tr(`${count} ห้อง`, `${count} ${count === 1 ? "conversation" : "conversations"}`);
  const messages = (count: number) => tr(`${count} ข้อความ`, `${count} ${count === 1 ? "message" : "messages"}`);
  return <section aria-labelledby="convoflow-step-result" className="grid gap-2 border-t border-border pt-3">
    <h3 id="convoflow-step-result" className="font-medium">{tr("ผลรันขั้นนี้", "Step result")}
      <span className="ms-2 text-xs font-normal text-fg-2">{statusCopy(result.progress.status, tr)}</span></h3>
    {skippedBy ? <p className="text-sm text-fg-2">{tr(`ข้าม เพราะผลล่าสุดของ ${stepTitle(skippedBy, tr)} ไม่ได้ส่งบทสนทนามากิ่งนี้`,
      `Skipped: the latest result of ${stepTitle(skippedBy, tr)} sent no conversations down this branch.`)}</p>
      : output.kind === "chain" ? <p>{tr(`พบ ${messages(output.matched)} จาก ${rooms(output.rooms)}`, `Found ${messages(output.matched)} in ${rooms(output.rooms)}`)}</p> : <>
      {output.logic.inputCount !== null && <p>{tr("รับเข้า", "Input")} {rooms(output.logic.inputCount)}</p>}
      <Coverage coverage={output.logic.coverage} tr={tr} />
      {output.logic.branches.length > 0 && <ul className="grid gap-1">
        {output.logic.branches.map(branch => <li key={branch.key} className={`flex justify-between gap-2 text-xs ${branch.selected ? "" : "text-fg-2"}`}>
          <span className="min-w-0 truncate">{branch.label ?? nodeBranchName(step, branch.key, tr)}</span>
          <span className="shrink-0">{rooms(branch.rooms)} · {messages(branch.count)}</span>
        </li>)}
      </ul>}
      {output.logic.summary && <SummaryOutput hasCoverage={!!output.logic.coverage} result={output.logic.summary} messages={result.messages} tr={tr} />}
      {output.logic.action && (output.logic.action.fields
        ? <pre className="whitespace-pre-wrap break-words rounded-md bg-muted p-2 text-sm">{output.logic.action.fields.report}</pre>
        : <p role="status" className="text-sm text-fg-2">{tr("ข้อความต้นทางเปิดไม่ได้แล้ว", "Source messages are no longer available.")}</p>)}
    </>}
  </section>;
}

function selectionSummary(selection: SourceSelection, tr: Translate) {
  const fixed = "membership" in selection && selection.membership === "static";
  const rule = fixed ? tr("รายชื่อคงที่", "fixed list") : tr("รวมบัญชีใหม่", "includes new accounts");
  switch (selection.kind) {
    case "workspace": return tr(`อ่านทุกบัญชีใน Workspace (${rule})`, `Reads every account in the Workspace (${rule})`);
    case "channel_types": {
      const types = selection.channel_types.map(type => channelTypeName(type, tr)).join(", ");
      return tr(`อ่านบัญชีชนิด ${types} (${rule})`, `Reads ${types} accounts (${rule})`);
    }
    case "account_group": return tr(`อ่านทุกหมายเลขในบัญชี WhatsApp Business (${rule})`, `Reads every number of a WhatsApp Business account (${rule})`);
    case "accounts": return tr(`อ่าน ${selection.channel_ids.length} บัญชี`, `Reads ${selection.channel_ids.length} accounts`);
    case "rooms": return tr(`อ่าน ${selection.rooms.length} ห้อง`, `Reads ${selection.rooms.length} conversations`);
  }
}

function sourceDetail(step: Extract<Step, { kind: "source" }>, channels: ReturnType<typeof parseChannels>, tr: Translate) {
  const chosen = selectedChannel(step);
  const name = chosen && channels.find(channel => channel.id === chosen.channelId)?.name;
  if (name) return name;
  return step.selection ? selectionSummary(step.selection, tr) : "";
}

function SourceSettings({ step, update, channels, tr, scope, preview }: {
  step: Extract<Step, { kind: "source" }>;
  update: (step: Step) => void;
  channels: ReturnType<typeof parseChannels>;
  tr: Translate;
  scope?: WorkflowScope;
  preview: PreviewState | null;
}) {
  if (scope) {
    return <WorkspaceSourcePicker workspaceId={scope.workspaceId} preview={preview} tr={tr}
      selection={step.selection ?? channelSelection(scope.channelId, null)}
      onChange={selection => update({ ...step, channel_id: null, thread_id: null, selection })} />;
  }
  return <PersonalSourceSettings step={step} update={update} channels={channels} tr={tr} />;
}

function PersonalSourceSettings({ step, update, channels, tr }: {
  step: Extract<Step, { kind: "source" }>;
  update: (step: Step) => void;
  channels: ReturnType<typeof parseChannels>;
  tr: Translate;
}) {
  const chosen = selectedChannel(step);
  const channelId = chosen?.channelId ?? null;
  const roomId = chosen?.roomId ?? null;
  const [rooms, setRooms] = useState<ReturnType<typeof parseRooms>["items"]>([]);
  const [next, setNext] = useState<number | null>(null);
  const [loading, setLoading] = useState(Boolean(channelId));
  const [failed, setFailed] = useState(false);
  const roomsPath = `${base}/sources/${channelId}/rooms`;
  const choose = (channel: number | null, room: number | null) =>
    update({ ...step, channel_id: channel, thread_id: channel === null ? null : room, selection: null });

  useEffect(() => {
    if (!channelId) return;
    const abort = new AbortController();
    workflowRequest(`${roomsPath}?after=0`, { signal: abort.signal }).then(parseRooms).then(page => {
      setRooms(page.items);
      setNext(page.next);
    }).catch(() => { if (!abort.signal.aborted) setFailed(true); })
      .finally(() => { if (!abort.signal.aborted) setLoading(false); });
    return () => abort.abort();
  }, [channelId, roomsPath]);

  async function more() {
    setLoading(true);
    setFailed(false);
    try {
      const page = parseRooms(await workflowRequest(`${roomsPath}?after=${next}`));
      setRooms(previous => [...previous, ...page.items]);
      setNext(page.next);
    } catch {
      setFailed(true);
    } finally {
      setLoading(false);
    }
  }

  const currentRoomMissing = roomId !== null && !rooms.some(room => room.id === roomId);
  const currentChannelMissing = channelId !== null && !channels.some(channel => channel.id === channelId);
  return <>
    <label className="grid gap-1">{tr("ช่องทาง LINE", "LINE channel")}
      <select className={control} value={channelId ?? ""} onChange={event => choose(Number(event.target.value) || null, null)}>
        <option value="">{tr("เลือกช่องทาง", "Select a channel")}</option>
        {currentChannelMissing && <option value={channelId ?? ""}>{tr("ช่องทางที่บันทึกไว้", "Saved channel")}</option>}
        {channels.map(channel => <option key={channel.id} value={channel.id}>{channel.name}</option>)}
      </select>
    </label>
    <label className="grid gap-1">{tr("ห้องสนทนา", "Conversation")}
      <select className={control} disabled={!channelId || (loading && !rooms.length)} value={roomId ?? ""} onChange={event => choose(channelId, Number(event.target.value) || null)}>
        <option value="">{tr("ทุกห้องในช่องทาง", "All conversations")}</option>
        {currentRoomMissing && <option value={roomId ?? ""}>{tr("ห้องที่บันทึกไว้", "Saved conversation")}</option>}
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
        <option value="all">{tr("ทุกคำในข้อความเดียว", "All keywords in one message")}</option>
      </select>
    </label>
  </>;
}

function relativeTime(value: string, locale: string) {
  const seconds = (new Date(value).getTime() - Date.now()) / 1000;
  const units: [Intl.RelativeTimeFormatUnit, number][] = [["day", 86400], ["hour", 3600], ["minute", 60]];
  const format = new Intl.RelativeTimeFormat(locale, { numeric: "auto" });
  for (const [unit, size] of units) if (Math.abs(seconds) >= size) return format.format(Math.round(seconds / size), unit);
  return format.format(0, "minute");
}

/** One line a list reader can trust: is it scheduled, and did the latest run work. */
function ActivitySummary({ activity, locale, tr }: { activity: WorkflowActivity; locale: string; tr: Translate }) {
  const { schedule, lastJob, lastRunAt } = activity;
  const when = (value: string) => new Intl.DateTimeFormat(locale, { dateStyle: "medium", timeStyle: "short" }).format(new Date(value));
  return <span className="grid min-w-0 gap-0.5 text-xs sm:justify-items-end sm:text-end">
    {schedule?.enabled ? <span className="text-fg">{tr("ตั้งเวลาแล้ว", "Scheduled")}{schedule.nextAt && ` · ${tr("รอบถัดไป", "next")} ${when(schedule.nextAt)}`}</span>
      : schedule?.pausedByEdit ? <span className="text-amber-800 dark:text-amber-300">{tr("ตารางเวลาพักอยู่หลังแก้ไข", "Schedule paused after an edit")}</span>
      : <span className="text-fg-2">{tr("ไม่ได้ตั้งเวลา", "Not scheduled")}</span>}
    {lastJob && <span className={runTone(lastJob.status)}>
      {tr("รอบตามเวลา", "Scheduled run")} · {runLabel(lastJob.status, tr)} · {relativeTime(lastJob.at, locale)}
    </span>}
    {lastRunAt && (!lastJob || new Date(lastRunAt) > new Date(lastJob.at)) &&
      <span className="text-fg-2">{tr("รันล่าสุด", "Last run")} · {relativeTime(lastRunAt, locale)}</span>}
    {!lastJob && !lastRunAt && <span className="text-fg-2">{tr("ยังไม่เคยรัน", "Never run")}</span>}
  </span>;
}

function Editor({ initialHistory, initialReviews, initial, template, channels, onBack, onSaved, tr, locale, scope, workspaceName, canManageDestinations }: {
  initialHistory: boolean; initialReviews: boolean; initial: Workflow | null; template?: WorkflowTemplate; channels: ReturnType<typeof parseChannels>; scope?: WorkflowScope; workspaceName?: string;
  canManageDestinations: boolean;
  onBack: () => void; onSaved: (workflow: Workflow) => void; tr: Translate; locale: string;
}) {
  const [saved, setSaved] = useState(initial);
  const emptyName = template ? tr(template.name.th, template.name.en) : "";
  const [name, setName] = useState(initial?.name ?? emptyName);
  const [emptyDefinition] = useState(() => {
    const draft = template?.definition ?? initialDefinition();
    return scope ? { ...draft, nodes: draft.nodes.map(node => node.kind === "source" ? { ...node, selection: channelSelection(scope.channelId, null) } : node) } : draft;
  });
  const [definition, setDefinition] = useState(initial?.definition ?? emptyDefinition);
  const [nodeDimensions, setNodeDimensions] = useState<Partial<Record<string, NonNullable<NodeDimensionChange["dimensions"]>>>>({});
  const [selected, setSelected] = useState<string | null>(null);
  const [panel, setPanel] = useState<"editor" | "runs" | "files">(initialHistory?"runs":"editor");
  const [showMap, setShowMap] = useState(false);
  const [focusRequest, setFocusRequest] = useState<FocusRequest | null>(null);
  const [selectedEdge, setSelectedEdge] = useState<string | null>(null);
  const measuredHeights = useMemo(() => Object.fromEntries(Object.entries(nodeDimensions).map(([id, size]) => [id, size?.height])), [nodeDimensions]);
  // Each entry holds the graph from just before a deletion; it is only valid while nothing else has changed since.
  const [undoStack, setUndoStack] = useState<{ before: Definition; after: Definition; label: string }[]>([]);
  const [undoNotice, setUndoNotice] = useState<Definition | null>(null);
  useEffect(() => {
    if (!undoNotice) return;
    const timer = setTimeout(() => setUndoNotice(null), 8000);
    return () => clearTimeout(timer);
  }, [undoNotice]);
  // Survives the canvas remounting when switching to run results and back.
  const viewport = useRef<Viewport | null>(null);
  const rememberViewport = useCallback((next: Viewport) => { viewport.current = next; }, []);
  const [leaving, setLeaving] = useState(false);
  const [scheduleStatus, setScheduleStatus] = useState<ScheduleStatus>("loading");
  const addMenu = useRef<HTMLDetailsElement>(null);
  const [branchFilter, setBranchFilter] = useState<{ node: string; branch: string; ids: MessageKey[] } | null>(null);
  const [integrations, setIntegrations] = useState<ReturnType<typeof parseIntegrations>>([]);
  const [integrationError, setIntegrationError] = useState(false);
  const [lastRun, setLastRun] = useState<ReturnType<typeof parseRun> | null>(null);
  const [recent, setRecent] = useState<ReturnType<typeof parseRecentRuns>>([]);
  const [loadingRun, setLoadingRun] = useState(false);
  const [execution, setExecution] = useState<{
    phase: "running" | "completed" | "failed"; outcome?: string; nodes: Map<string, RunNodeProgress>;
  } | null>(null);
  const [busy, setBusy] = useState(false);
  const undoable = undoStack.at(-1)?.after === definition ? undoStack.at(-1) : undefined;
  const canUndo = !!undoable && !busy;
  const undo = useCallback(() => {
    if (!undoable || busy) return;
    setDefinition(undoable.before);
    setUndoStack(stack => stack.slice(0, -1));
    setUndoNotice(null);
    setSelectedEdge(null);
  }, [busy, undoable]);
  useEffect(() => {
    if (panel !== "editor") return;
    function onKey(event: KeyboardEvent) {
      if (!(event.metaKey || event.ctrlKey) || event.shiftKey || event.altKey || event.key.toLowerCase() !== "z") return;
      // Text fields keep the browser's own undo.
      if (event.target instanceof Element && event.target.closest("input, textarea, select, [contenteditable='true']")) return;
      if (!canUndo) return;
      event.preventDefault();
      undo();
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [canUndo, panel, undo]);
  const [stepRuns, setStepRuns] = useState<{ key: string; nodes: Map<string, StepRunState> }>({ key: "", nodes: noStepRuns });
  const [message, setMessage] = useState("");
  const [drag, setDrag] = useState<OnConnectStartParams | null>(null);
  const [connectHint, setConnectHint] = useState("");
  useEffect(() => {
    if (!connectHint) return;
    const timer = setTimeout(() => setConnectHint(""), 6000);
    return () => clearTimeout(timer);
  }, [connectHint]);
  const [error, setError] = useState("");
  const step = definition.nodes.find(node => node.id === selected);
  const dirty = !saved || name !== saved.name || JSON.stringify(definition) !== JSON.stringify(saved.definition);
  const changedDataset = saved?.definition.nodes.some(old =>
    old.kind === "condition" && old.scope === "dataset" && definition.nodes.some(node =>
      node.id === old.id && node.kind === "condition" && node.scope !== "dataset"));
  const visibleExecution = dirty && execution?.phase !== "running" ? null : execution;
  // Step results belong to one saved revision; saving an edit leaves them behind.
  const revisionKey = saved ? `${saved.id}:${saved.revision}` : "";
  const stepStates = stepRuns.key === revisionKey ? stepRuns.nodes : noStepRuns;
  const issues = useMemo(() => workflowIssues(definition), [definition]);
  const sourceNode = definition.nodes.find(node => node.kind === "source");
  const workspaceSelection = scope && sourceNode?.kind === "source" ? sourceNode.selection : null;
  const sourcePreview = useSourcePreview(scope?.workspaceId, workspaceSelection);
  const checkingSources = dirty && sourcePreview?.status === "loading";
  const canRun = name.trim().length > 0 && issues.length === 0;
  const setupCount = issues.length + (name.trim() ? 0 : 1);
  const needsSummary = canAddStep(definition.nodes, "summary") && !definition.nodes.some(node => node.kind === "summary" || node.kind === "table");
  const [setupOpen, setSetupOpen] = useState(false);
  const [sheetTall, setSheetTall] = useState(false);
  const nameField = useRef<HTMLInputElement>(null);
  const choiceInvalid = issues.some(issue => issue.code === "choice_names" || issue.code === "choice_thresholds");
  const draftChanged = saved ? dirty : name.trim() !== emptyName || JSON.stringify(definition) !== JSON.stringify(emptyDefinition);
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

  const savedId = saved?.id;
  useEffect(() => {
    if (panel !== "runs" || !savedId || !scope) return;
    const abort = new AbortController();
    workflowRequest(`${base}/workflows/${savedId}/runs`, { signal: abort.signal }).then(parseRecentRuns).then(items => {
      if (!abort.signal.aborted) setRecent(items);
    }).catch((error: unknown) => {
      if (!abort.signal.aborted) setError(error instanceof Error ? error.message : "Run history unavailable");
    });
    return () => abort.abort();
  }, [panel, savedId, scope]);

  async function openHistoryRun(id: number) {
    if (!savedId || loadingRun) return;
    setLoadingRun(true);
    setError("");
    try {
      const result = parseRun(await workflowRequest(`${base}/workflows/${savedId}/runs/${id}`));
      setLastRun(result);
      setBranchFilter(null);
    } catch (failure) {
      setLastRun(null);
      setError(failure instanceof Error ? failure.message : tr("เปิดผลรันไม่สำเร็จ", "Could not open the run."));
    } finally {
      setLoadingRun(false);
    }
  }

  const needsIntegrationList = definition.nodes.some(item => item.kind === "action");
  const [integrationReload, setIntegrationReload] = useState(0);
  const integrationQuery = scope
    ? `?workspace_id=${scope.workspaceId}` + (scope.channelId === null ? "" : `&channel_id=${scope.channelId}`)
    : "";
  const integrationKey = `${integrationQuery}#${integrationReload}`;
  // The empty-list advice waits for the list that matches the current channel and reload.
  const [loadedIntegrations, setLoadedIntegrations] = useState("");
  const integrationsReady = loadedIntegrations === integrationKey;
  useEffect(() => {
    if (!needsIntegrationList) return;
    const abort = new AbortController();
    workflowRequest(base + "/integrations" + integrationQuery, { signal: abort.signal }).then(parseIntegrations)
      .then(items => { if (!abort.signal.aborted) { setIntegrations(items); setIntegrationError(false); setLoadedIntegrations(integrationKey); } })
      .catch(() => { if (!abort.signal.aborted) { setIntegrationError(true); setLoadedIntegrations(integrationKey); } });
    return () => abort.abort();
  }, [needsIntegrationList, integrationQuery, integrationKey]);

  function selectNode(nodeId: string | null, reveal = false) {
    setSelected(nodeId);
    if (nodeId && reveal) setFocusRequest({ nodeId });
  }

  function addNode(kind: StepKind) {
    if (busy || !canAddStep(definition.nodes, kind)) return;
    const draft = newStep(kind, definition.nodes, measuredHeights);
    forgetSize(draft.id);
    const node = scope && draft.kind === "source" ? { ...draft, selection: channelSelection(scope.channelId, null) } : draft;
    const graph = { ...definition, nodes: [...definition.nodes, node] };
    let edges = graph.edges;
    let from: Step | undefined;
    const windowNode = graph.nodes.find(item => item.kind === "window");
    const chosen = graph.nodes.find(item => item.id === selected);
    const selectedLogic = chosen && !isReport(chosen) && actionOutputs(chosen).length ? chosen : undefined;
    if (kind === "keyword" && windowNode) {
      const downstream = edges.find(edge => edge.source === windowNode.id && edge.branch === null);
      edges = [...edges.filter(edge => edge !== downstream),
        { source: windowNode.id, target: node.id, branch: null },
        ...(downstream ? [{ ...downstream, source: node.id }] : [])];
    } else if (kind === "action" && selectedLogic) {
      edges = [...edges, { source: selectedLogic.id, target: node.id, branch: actionOutputs(selectedLogic)[0] }];
    } else if (kind === "action" || kind === "artifacts") {
      const branch = kind === "action" ? "success" : "artifacts";
      const summaries = graph.nodes.filter(item => isReport(item)
        && (kind === "action" || !edges.some(edge => edge.source === item.id && edge.branch === branch)));
      const summary = summaries.find(item => item.id === selected) ?? (summaries.length === 1 ? summaries[0] : undefined);
      if (summary) edges = [...edges, { source: summary.id, target: node.id, branch }];
    } else {
      // Join from the selected step, or from the only open output that accepts this kind.
      const open = graph.nodes.flatMap(item => (nodeOutputs(item) ?? [null]).map(branch => ({ item, branch })))
        .filter(({ item, branch }) => item.id !== node.id && !connectionBlocker(graph, item.id, node.id, branch));
      const pick = open.find(({ item }) => item.id === selected) ?? (open.length === 1 ? open[0] : undefined);
      if (pick) {
        edges = [...edges, { source: pick.item.id, target: node.id, branch: pick.branch }];
        from = pick.item;
      }
    }
    const next = { ...graph, edges };
    if (from) changeUndoably(tr(`เพิ่ม ${stepTitle(node, tr)} ต่อจาก ${stepTitle(from, tr)} แล้ว`,
      `Added ${stepTitle(node, tr)} after ${stepTitle(from, tr)}`), () => next);
    else setDefinition(next);
    if (addMenu.current) addMenu.current.open = false;
    setPanel("editor");
    selectNode(node.id);
    setFocusRequest({ nodeId: node.id });
  }

  function update(node: Step) {
    setDefinition(previous => ({ ...previous, nodes: previous.nodes.map(item => item.id === node.id ? node : item) }));
  }

  function canConnect(connection: Pick<Connection, "source" | "target" | "sourceHandle">, graph: Definition = definition) {
    return !connection.source || !connection.target ? false
      : !connectionBlocker(graph, connection.source, connection.target, connection.sourceHandle ?? null);
  }

  function connect({ source, target, sourceHandle }: Pick<Connection, "source" | "target" | "sourceHandle">) {
    if (!source || !target) return;
    setDefinition(previous => connectionBlocker(previous, source, target, sourceHandle ?? null) ? previous
      : { ...previous, edges: [...previous.edges, { source, target, branch: sourceHandle ?? null }] });
  }

  function dropOn(drag: OnConnectStartParams, nodeId: string): { connection: Connection; blocker: ConnectionBlocker | null } {
    const fromSource = drag.handleType !== "target";
    const other = definition.nodes.find(node => node.id === nodeId);
    const handles = fromSource ? [drag.handleId] : other && nodeOutputs(other)?.length ? nodeOutputs(other)! : [null];
    const attempts = handles.map(handle => {
      const connection = fromSource
        ? { source: drag.nodeId, target: nodeId, sourceHandle: handle, targetHandle: null }
        : { source: nodeId, target: drag.nodeId, sourceHandle: handle, targetHandle: null };
      return { connection, blocker: connectionBlocker(definition, connection.source ?? "", connection.target ?? "", handle) };
    });
    const open = attempts.find(attempt => !attempt.blocker);
    return open ?? attempts[0];
  }

  function finishDrag(event: MouseEvent | TouchEvent) {
    const started = drag;
    setDrag(null);
    if (!started?.nodeId) return;
    const point = "changedTouches" in event ? event.changedTouches[0] : event;
    const nodeId = point && document.elementFromPoint(point.clientX, point.clientY)?.closest(".react-flow__node")?.getAttribute("data-id");
    if (!nodeId || nodeId === started.nodeId) return;
    const result = dropOn(started, nodeId);
    if (result.blocker) {
      const source = definition.nodes.find(node => node.id === result.connection.source);
      const target = definition.nodes.find(node => node.id === result.connection.target);
      setConnectHint(blockerCopy(result.blocker, source, target, result.connection.sourceHandle, tr));
    } else {
      connect(result.connection);
      setConnectHint("");
    }
  }

  function changeUndoably(label: string, change: (graph: Definition) => Definition) {
    const after = change(definition);
    if (after === definition) return;
    setDefinition(after);
    setUndoStack(stack => [...(stack.at(-1)?.after === definition ? stack : []), { before: definition, after, label }].slice(-20));
    setUndoNotice(after);
  }

  function removeEdges(ids: Set<string>) {
    if (busy) return;
    setSelectedEdge(null);
    changeUndoably(ids.size === 1 ? tr("ลบเส้นแล้ว", "Line removed") : tr(`ลบ ${ids.size} เส้นแล้ว`, `${ids.size} lines removed`), graph => {
      const edges = graph.edges.filter(edge => !ids.has(`${edge.source}:${edge.branch ?? ""}:${edge.target}`));
      return edges.length === graph.edges.length ? graph : { ...graph, edges };
    });
  }

  function removeEdge(id: string) {
    removeEdges(new Set([id]));
  }

  function feedsAction(graph: Definition, edge: Definition["edges"][number]) {
    return graph.nodes.find(node => node.id === edge.target)?.kind === "action";
  }

  function withoutBranch(graph: Definition, source: string, branch: string | null): Definition {
    return { ...graph, edges: graph.edges.filter(edge => edge.source !== source || edge.branch !== branch || feedsAction(graph, edge)) };
  }

  function changeRoute(source: string, branch: string | null, target: string | null) {
    setDefinition(current => {
      const next = withoutBranch(current, source, branch);
      if (!target) return next;
      if (current.edges.some(edge => edge.source === source && edge.branch === branch && edge.target === target)
        || !canConnect({ source, target, sourceHandle: branch }, next)) return current;
      return { ...next, edges: [...next.edges, { source, target, branch }] };
    });
  }

  function routingFor(source: string): NodeRouting {
    return {
      onChange: (branch, target) => changeRoute(source, branch, target),
      onAction: (branch, target, connected) => connected ? connect({ source, target, sourceHandle: branch })
        : removeEdge(`${source}:${branch}:${target}`),
      routeFor: branch => {
        const outgoing = definition.edges.filter(item => item.source === source && item.branch === branch);
        const edge = outgoing.find(item => !feedsAction(definition, item));
        const named = (node: Step) => {
          const target = node.kind === "action" && destinationOf(node.id)?.name;
          return { id: node.id, label: stepTitle(node, tr) + (target ? ` · ${target}` : "") };
        };
        const graph = withoutBranch(definition, source, branch);
        const next = graph.nodes.find(node => node.id === edge?.target);
        return {
          destination: next ? { id: next.id, label: stepTitle(next, tr) } : null,
          options: graph.nodes.filter(node => node.kind !== "action" && canConnect({ source, target: node.id, sourceHandle: branch }, graph))
            .map(named),
          actions: definition.nodes.filter(node => node.kind === "action" && outgoing.some(item => item.target === node.id)).map(named),
          actionOptions: definition.nodes.filter(node => node.kind === "action"
            && canConnect({ source, target: node.id, sourceHandle: branch })).map(named),
        };
      },
    };
  }

  function removeSelected() {
    const node = definition.nodes.find(item => item.id === selected);
    if (!node || busy) return;
    changeUndoably(tr(`ลบ ${stepTitle(node, tr)} แล้ว`, `${stepTitle(node, tr)} removed`), graph => ({
      ...graph,
      nodes: graph.nodes.filter(item => item.id !== node.id),
      edges: graph.edges.filter(edge => edge.source !== node.id && edge.target !== node.id),
    }));
    selectNode(null);
  }

  // A deleted step keeps its size so undo can restore it; a new step that reuses the id must be measured afresh.
  function forgetSize(id: string) {
    setNodeDimensions(previous => {
      if (!(id in previous)) return previous;
      const next = { ...previous };
      delete next[id];
      return next;
    });
  }

  function duplicateNode(original: Step) {
    if (busy || !canAddStep(definition.nodes, original.kind)) return;
    const copy: Step = { ...original, id: newStep(original.kind, definition.nodes).id, x: original.x + 40, y: original.y + 40 };
    forgetSize(copy.id);
    setDefinition({ ...definition, nodes: [...definition.nodes, copy] });
    selectNode(copy.id);
  }

  function stepActions(item: Step) {
    const wholeOrderRun = definition.nodes.some(n=>n.kind==="table" && n.field.startsWith("order_")) ||
      (item.kind==="condition" && item.scope==="order");
    return <>
      <Button variant="ghost" size="icon" data-viewer-action-bypass={!!scope} disabled={busy} onClick={removeSelected}
        aria-label={tr("ลบขั้นตอน", "Delete node")} title={tr("ลบขั้นตอน", "Delete node")}><Trash2 aria-hidden /></Button>
      <span title={duplicateBlocked || undefined}>
        <Button variant="ghost" size="icon" data-viewer-action-bypass={!!scope} disabled={busy || !!duplicateBlocked}
          onClick={() => duplicateNode(item)} aria-label={tr("ทำสำเนา", "Duplicate")} title={tr("ทำสำเนา", "Duplicate")}><Copy aria-hidden /></Button>
      </span>
      <span title={wholeOrderRun ? tr("รันทั้งกราฟเพื่อคำนวณยอดที่อนุมัติ","Run the whole graph for approved orders") : item.kind === "merge" ? tr("รันทั้งกราฟเพื่อรวมกิ่ง","Run the full graph to merge") : item.kind === "artifacts" ? tr("รันทั้ง workflow เพื่อสร้างไฟล์", "Run the whole workflow to build files") : undefined}>
        <Button variant="outline" className="h-9 px-3" data-viewer-action-bypass={!!scope} disabled={busy || wholeOrderRun || item.kind === "artifacts" || item.kind === "merge"}
          onClick={() => requestStep(item.id)} aria-label={tr("รันขั้นนี้", "Run step")} title={tr("รันขั้นนี้", "Run step")}>
          {selectedStep?.phase === "running" ? <LoaderCircle className="motion-safe:animate-spin" aria-hidden /> : <Play aria-hidden />}
          {tr("รันขั้นนี้", "Run step")}
        </Button>
      </span>
    </>;
  }

  function setStepState(key: string, nodeId: string, state: StepRunState) {
    setStepRuns(current => ({ key, nodes: new Map(current.key === key ? current.nodes : []).set(nodeId, state) }));
  }

  async function runStep(nodeId: string, workflow: Workflow) {
    const key = `${workflow.id}:${workflow.revision}`;
    setBusy(true);
    setStepState(key, nodeId, { phase: "running" });
    try {
      const outcome = await runWorkflowStep(workflow.id, nodeId, workflow.revision);
      setStepState(key, nodeId, outcome.kind === "done" ? { phase: "done", result: outcome.result }
        : { phase: "blocked", block: { code: "upstream_required", nodeId: outcome.nodeId } });
    } catch (failure) {
      setStepState(key, nodeId, { phase: "blocked", block: {
        code: "error", detail: failure instanceof Error ? failure.message : tr("รันขั้นนี้ไม่สำเร็จ", "Could not run this step."),
      } });
    } finally {
      setBusy(false);
    }
  }

  function requestStep(nodeId: string) {
    if (saved && !dirty) void runStep(nodeId, saved);
    else setStepState(revisionKey, nodeId, { phase: "blocked", block: { code: "unsaved" } });
  }

  async function saveAndRunStep(nodeId: string) {
    const workflow = await submit(false);
    if (workflow) await runStep(nodeId, workflow);
  }

  async function submit(run: boolean, leaveAfterSave = false): Promise<Workflow | null> {
    if (choiceInvalid || (run && !canRun)) return null;
    setBusy(true);
    setError("");
    setMessage("");
    let savedMessage = tr("บันทึกฉบับร่างแล้ว", "Draft saved");
    let timeFailed = "";
    try {
      let workflow = saved;
      if (dirty || !workflow) {
        let published = definition;
        if (workspaceSelection) {
          // Publish exactly the selection the preview showed; the server rejects a partial or empty Source anyway.
          const ready = sourcePreview?.status === "ready" ? sourcePreview.preview : null;
          const blocker = !selectionReady(workspaceSelection) ? "incomplete"
            : ready ? previewBlocker(ready) : sourcePreview?.status === "failed" ? "failed" : "loading";
          if (blocker || !ready) throw new Error(publishBlockerCopy(blocker ?? "loading", tr));
          const selection = publishedSelection(workspaceSelection, ready);
          published = { ...definition, nodes: definition.nodes.map(node => node.kind === "source" ? { ...node, selection } : node) };
        }
        workflow = parseWorkflow(await workflowRequest(workflow ? `${base}/workflows/${workflow.id}` : `${base}/workflows`, {
          method: workflow ? "PUT" : "POST",
          body: JSON.stringify({ name, definition: published, ...(workflow ? { revision: workflow.revision } : scope ? { workspace_id: scope.workspaceId, channel_id: scope.channelId } : {}) }),
        }));
        if (template && !saved) {
          // Before the schedule panel mounts, so it opens on the suggested time, switched off.
          await workflowRequest(`${base}/workflows/${workflow.id}/schedule`, { method: "PUT",
            body: JSON.stringify({ ...template.schedule, enabled: false, deliver: false, revision: workflow.revision }) })
            .then(() => { savedMessage = tr("บันทึกฉบับร่างแล้ว ตั้งเวลาไว้ให้แต่ยังไม่เปิด", "Draft saved. Its time is filled in but off."); },
              () => { timeFailed = tr(`บันทึกฉบับร่างแล้ว แต่เติมเวลาไม่สำเร็จ โปรดตั้งเวลาเอง: ${template.trigger.th}`,
                `Draft saved, but its time could not be filled in. Set it yourself: ${template.trigger.en}`); });
        }
        setScheduleStatus("loading");
        setSaved(workflow);
        setName(workflow.name);
        setDefinition(workflow.definition);
        onSaved(workflow);
      }
      if (run) {
        setBranchFilter(null);
        setStepRuns({ key: "", nodes: noStepRuns });
        setPanel("editor");
        setExecution({ phase: "running", nodes: new Map() });
        const result = await streamWorkflowRun(workflow.id, workflow.revision, async node => {
          setExecution(current => current?.phase === "running"
            ? { ...current, nodes: new Map(current.nodes).set(node.id, node) } : current);
          // Leave time to see each running node even if the stream delivers several updates together.
          if (node.status === "running") {
            await new Promise<void>(resolve => window.setTimeout(resolve, minimumNodeHighlightMs));
          }
        });
        setLastRun(result);
        setExecution({ phase: "completed", outcome: result.status, nodes: new Map(result.progress.map(node => [node.id, node])) });
      }
      if (timeFailed) { setLeaving(false); setError(timeFailed); return workflow; }
      if (leaveAfterSave) { onBack(); return null; }
      if (!run) setMessage(savedMessage);
      return workflow;
    } catch (error) {
      if (run) setExecution(current => current?.phase === "running" ? { ...current, phase: "failed" } : current);
      setError([timeFailed, error instanceof Error ? error.message : tr("ทำรายการไม่สำเร็จ", "Request failed.")].filter(Boolean).join(" · "));
      return null;
    } finally {
      setBusy(false);
    }
  }

  const nodes = definition.nodes.map(item => {
    const issue = issues.find(candidate => candidate.nodeId === item.id);
    const minimum = item.kind === "condition" ? conditionMinimum(item) : null;
    const dropResult = drag?.nodeId && drag.nodeId !== item.id ? dropOn(drag, item.id) : null;
    const drop: DropState | undefined = !dropResult ? undefined : dropResult.blocker ? {
      ok: false, reason: blockerCopy(dropResult.blocker, definition.nodes.find(node => node.id === dropResult.connection.source),
        definition.nodes.find(node => node.id === dropResult.connection.target), dropResult.connection.sourceHandle, tr),
    } : { ok: true };
    const stepState = stepStates.get(item.id);
    const stepResult = stepState?.phase === "done" && !dirty ? stepState.result : null;
    const stepLogic = stepResult?.output.kind === "logic" ? stepResult.output.logic : null;
    return {
      id: item.id, type: "step", position: { x: item.x, y: item.y }, selected: selected === item.id,
      ...nodeDimensions[item.id],
      data: {
        step: item, tr, label: stepTitle(item, tr), issue: issue && issueCopy(issue, tr), drop,
        status: stepState?.phase === "running" ? "running" : stepResult?.progress.status
          ?? visibleExecution?.nodes.get(item.id)?.status ?? (visibleExecution ? "pending" : undefined),
        roomCounts: stepLogic ? Object.fromEntries(stepLogic.branches.map(branch => [branch.key, branch.rooms])) : undefined,
        detail: item.kind === "window" ? periodLabel(item, tr)
          : item.kind === "source" ? sourceDetail(item, channels, tr)
          : item.kind === "keyword" ? item.words.join(", ")
          : item.kind === "table" ? `${item.metric}(${item.field}) · ${item.group_by}`
          : item.kind === "semantic" ? item.rule
          : item.kind === "action" ? integrations.find(target => target.id === item.integration_id)?.name ?? ""
          : minimum !== null ? tr(`อย่างน้อย ${minimum} ข้อความ`, `At least ${minimum} messages`)
          : item.kind === "condition" && item.conditions ? `${item.conditions.rules.length} ${tr("เงื่อนไข", item.conditions.rules.length === 1 ? "condition" : "conditions")}${item.conditions.rules.length > 1 ? ` · ${item.conditions.operator === "all" ? "AND" : item.conditions.operator === "switch" ? "Switch" : "OR"}` : ""}` : "",
      },
    };
  });
  const actionSteps = definition.nodes.filter(node => node.kind === "action");
  const liveActions = actionSteps.length > 0 && actionSteps.every(node => !node.simulation?.length);
  function destinationOf(nodeId: string) {
    const action = actionSteps.find(node => node.id === nodeId);
    return integrations.find(item => item.id === action?.integration_id && item.version === action.integration_version);
  }
  const destinationNames = [...new Set(actionSteps.flatMap(node => destinationOf(node.id)?.name ?? []))].join(", ");
  const incoming = step && definition.edges.find(edge => edge.target === step.id);
  const inputs = definition.edges.filter(edge => edge.target === step?.id).flatMap(edge => {
    const node = definition.nodes.find(item => item.id === edge.source);
    return node ? [{ node, branch: edge.branch }] : [];
  });
  const suggestedFrom = step && (!incoming || step.kind === "merge") ? definition.nodes.flatMap(node => {
    const branches = nodeOutputs(node);
    return (branches?.length ? branches : [null]).flatMap(handle =>
      canConnect({ source: node.id, target: step.id, sourceHandle: handle }) ? [{ node, handle }] : [],
    );
  }) : [];
  const noInputReason = step && !incoming && step.kind !== "manual" && !suggestedFrom.length ? (() => {
    const candidates = definition.nodes.filter(node => acceptedInputs[step.kind].includes(node.kind));
    if (!candidates.length) return tr(`ยังไม่มีขั้นตอนที่ต่อเข้ามาได้ เพิ่ม ${kindList(acceptedInputs[step.kind], tr)} ก่อน`,
      `Nothing can connect here yet. Add ${kindList(acceptedInputs[step.kind], tr)} first.`);
    for (const node of candidates) {
      for (const handle of nodeOutputs(node)?.length ? nodeOutputs(node)! : [null]) {
        const blocker = connectionBlocker(definition, node.id, step.id, handle);
        if (blocker) return blockerCopy(blocker, node, step, handle, tr);
      }
    }
    return "";
  })() : "";
  const connectionGuide = step && [
    incoming ? "" : step.kind === "manual" ? tr("จุดเริ่มของ flow", "Starts the flow") : tr(`รับจาก ${kindList(acceptedInputs[step.kind], tr)}`, `Input from ${kindList(acceptedInputs[step.kind], tr)}`),
    step.kind === "action" || step.kind === "artifacts" ? tr("ปลายทางของ flow", "Ends the flow") : tr(`ส่งต่อไป ${kindList(acceptedOutputs(step, null), tr)}`, `Output to ${kindList(acceptedOutputs(step, null), tr)}`),
  ].filter(Boolean).join(" · ");
  const dragSource = drag?.nodeId ? definition.nodes.find(node => node.id === drag.nodeId) : undefined;
  const dragOpen = nodes.some(node => node.data.drop?.ok);
  const canvasHint = dragSource ? (dragOpen ? tr("วางบนขั้นตอนที่มีกรอบสีเขียว", "Drop on a node with a green border.")
    : drag?.handleType === "target"
      ? tr(`ยังไม่มีขั้นตอนที่ต่อเข้า ${stepTitle(dragSource, tr)} ได้ ต้องมาจาก ${kindList(acceptedInputs[dragSource.kind], tr)}`,
        `Nothing can connect into ${stepTitle(dragSource, tr)}. It needs ${kindList(acceptedInputs[dragSource.kind], tr)}.`)
      : tr(`ยังไม่มีขั้นตอนที่ต่อจาก ${stepTitle(dragSource, tr)} ได้ ต้องเป็น ${kindList(acceptedOutputs(dragSource, drag?.handleId ?? null), tr)}`,
        `Nothing can connect from ${stepTitle(dragSource, tr)}. It needs ${kindList(acceptedOutputs(dragSource, drag?.handleId ?? null), tr)}.`))
    : connectHint;
  const selectedIssue = issues.find(issue => issue.nodeId === selected);
  const selectedStep = step ? stepStates.get(step.id) : undefined;
  const storedBlock = selectedStep?.phase === "blocked" ? selectedStep.block : null;
  // A stored block describes the state when it was raised; drop it once saving or editing changed that state.
  const stepBlock = storedBlock && (storedBlock.code === "unsaved") === dirty ? storedBlock : null;
  const blockingNode = stepBlock?.code === "upstream_required" ? definition.nodes.find(node => node.id === stepBlock.nodeId) : undefined;
  const duplicateBlocked = step && !canAddStep(definition.nodes, step.kind) ? (definition.nodes.length >= maxWorkflowNodes
    ? tr(`Workflow รองรับสูงสุด ${maxWorkflowNodes} ขั้นตอน`, `A workflow supports up to ${maxWorkflowNodes} nodes.`)
    : tr("มีได้ขั้นตอนเดียวต่อ workflow", "Only one per workflow")) : "";
  const oldRun = lastRun && (dirty || lastRun.revision !== saved?.revision);
  const shownMessages = lastRun?.messages.filter(message => !branchFilter || branchFilter.ids.includes(message.id));
  const runningNodes = visibleExecution ? definition.nodes.filter(node => visibleExecution.nodes.get(node.id)?.status === "running") : [];

  return <div className={`flex min-w-0 flex-col ${panel === "editor" ? "min-h-[calc(100dvh-2.75rem)] lg:h-dvh lg:min-h-dvh" : ""}`}>
    <header className="relative z-5 flex flex-wrap items-center justify-between gap-2 border-b border-border bg-surface px-3 py-2 sm:px-4">
      <div className="flex min-w-0 flex-1 basis-64 items-center gap-2">
        <Button className="shrink-0 px-2" variant="ghost" disabled={busy} onClick={() => draftChanged ? setLeaving(true) : onBack()}
          aria-label={tr("กลับไปยังรายการ", "Back to workflows")} title={tr("กลับไปยังรายการ", "Back to workflows")}>
          <ArrowLeft aria-hidden /><span className="hidden xl:inline">{tr("Workflow", "Workflows")}</span>
        </Button>
        <h1 className="sr-only">ConvoFlow</h1>
        {scope && <span className="hidden max-w-32 shrink-0 truncate text-xs text-fg-2 sm:block" title={workspaceName}>{workspaceName}</span>}
        <input ref={nameField} autoFocus={!initial} aria-label={tr("ชื่อ Workflow", "Workflow name")} placeholder={tr("ชื่อ Workflow", "Workflow name")}
          className="min-w-0 flex-1 rounded-md border border-transparent bg-transparent px-2 py-1 text-sm font-semibold text-fg hover:border-border focus:border-border focus-visible:outline-2 focus-visible:outline-brand sm:max-w-96 sm:flex-initial sm:field-sizing-content sm:text-base"
          maxLength={120} value={name} disabled={busy} onChange={event => setName(event.target.value)} />
        <span role="status" className={`shrink-0 rounded-md px-2 py-1 text-xs font-medium ${dirty ? "bg-amber-50 text-amber-900 dark:bg-amber-950 dark:text-amber-200" : "bg-muted text-fg-2"}`}
          title={canRun ? tr("พร้อมรัน", "Ready to run") : tr("ต้องตั้งค่าเพิ่ม", "Setup needed")}>
          {dirty ? tr("ยังไม่บันทึก", "Unsaved") : tr(`ฉบับ ${saved?.revision}`, `Rev ${saved?.revision}`)}
        </span>
      </div>
      <div className="flex min-w-0 flex-wrap items-center gap-1.5 sm:gap-2">
        {saved && <ScheduleSettings windowStep={definition.nodes.find(n => n.kind === "window")} initialReviews={initialReviews} key={`${saved.id}:${saved.revision}`} workflowId={saved.id} revision={saved.revision}
          scoped={!!scope} disabled={busy || dirty} hasAction={liveActions} destination={destinationNames}
          date={date} locale={locale} tr={tr} onStatus={setScheduleStatus}
          onRun={id => {
            setError("");
            workflowRequest(`${base}/workflows/${saved.id}/runs/${id}`).then(parseRun).then(result => {
              setBranchFilter(null);
              setLastRun(result);
              setPanel("runs");
            }).catch(() => setError(tr("เปิดผลรอบตามเวลาไม่สำเร็จ", "Could not open the scheduled run.")));
          }} />}
        <Button data-viewer-action-bypass={!!scope} className="h-9 px-2.5 sm:px-3.5" variant="outline" disabled={busy || checkingSources || !dirty || !name.trim() || choiceInvalid} onClick={() => void submit(false)}>
          {checkingSources && <LoaderCircle aria-hidden className="animate-spin" />}
          {tr("บันทึกฉบับร่าง", "Save draft")}
        </Button>
        <Button data-viewer-action-bypass={!!scope} className="h-9 px-2.5 sm:px-3.5" disabled={busy || checkingSources || !canRun} onClick={() => void submit(true)}><Play aria-hidden />
          {dirty ? tr("บันทึกและรัน", "Save & run") : tr("รันตอนนี้", "Run now")}
        </Button>
      </div>
    </header>
    {leaving && <div role="alert" className="flex flex-wrap items-center gap-2 rounded-lg border border-border bg-surface p-3">
      <p className="me-auto text-sm">{tr("ต้องการเก็บการแก้ไขก่อนกลับหรือไม่?", "Save your changes before leaving?")}</p>
      <Button size="sm" variant="outline" onClick={() => setLeaving(false)}>{tr("แก้ต่อ", "Keep editing")}</Button>
      <Button size="sm" variant="outline" disabled={busy} onClick={onBack}>{tr("ทิ้งการแก้ไข", "Discard changes")}</Button>
      <Button size="sm" data-viewer-action-bypass={!!scope} disabled={busy || checkingSources || !name.trim() || choiceInvalid} onClick={() => void submit(false, true)}>
        {tr("บันทึกแล้วกลับ", "Save and leave")}
      </Button>
    </div>}
    <div className="flex items-center justify-between gap-x-1 border-b border-border bg-surface px-2 sm:gap-x-3 sm:px-4">
      <nav aria-label={tr("มุมมอง Workflow", "Workflow views")} className="flex shrink-0 sm:gap-1">
        {(["editor", "runs", "files"] as const).map(view => <Button key={view} size="sm"
          variant="ghost" aria-pressed={panel === view}
          className={`h-10 rounded-none border-b-2 border-transparent px-2 text-sm sm:px-3 ${panel === view ? "border-brand text-brand" : ""}`}
          disabled={view !== "editor" && (!saved || execution?.phase === "running")}
          title={view !== "editor" && !saved ? tr("บันทึก workflow ก่อน จึงจะมีผลรันและผลลัพธ์", "Save the workflow to see runs and output") : undefined}
          onClick={() => { if (view === "editor") setFocusRequest(null); setPanel(view); }}>
          {{ editor: tr("ออกแบบ", "Editor"), runs: tr("ผลรัน", "Runs"), files: tr("ผลลัพธ์", "Output") }[view]}
        </Button>)}
      </nav>
      {visibleExecution && panel === "editor" && <div className="flex min-h-10 min-w-0 items-center gap-2 text-xs">
        <div role="status" className={`flex min-w-0 items-center gap-1.5 font-medium ${visibleExecution.phase === "completed" ? runTone(visibleExecution.outcome ?? "unknown") : visibleExecution.phase === "failed" ? "text-danger" : "text-brand"}`}>
          {visibleExecution.outcome === "succeeded" && <Check size={14} className="shrink-0" aria-hidden />}
          {visibleExecution.phase === "running" && <LoaderCircle size={14} className="shrink-0 motion-safe:animate-spin" aria-hidden />}
          <span className="break-words">{visibleExecution.phase === "running" ? (runningNodes.length
            ? tr(`กำลังทำงาน · ${runningNodes.map(node => stepTitle(node, tr)).join(", ")}`, `Running · ${runningNodes.map(node => stepTitle(node, tr)).join(", ")}`)
            : tr("กำลังรัน Workflow", "Running workflow"))
            : visibleExecution.phase === "completed" ? runLabel(visibleExecution.outcome ?? "unknown", tr) : tr("การรันไม่สมบูรณ์", "Run incomplete")}</span>
        </div>
        {visibleExecution.phase === "completed" && <Button size="sm" variant="outline" className="px-2 sm:px-3"
          onClick={() => setPanel("runs")}>{tr("ดูผลรัน", "View results")}</Button>}
      </div>}

    </div>
    {message && <p role="status" className="px-3 py-1.5 text-sm text-fg-2 sm:px-4">{message}</p>}
    {error && <p role="alert" className="rounded-lg bg-red-50 px-3 py-2 text-sm text-red-800">{error}</p>}
    {changedDataset && <p role="status" className="px-3 py-1.5 text-xs text-amber-800 dark:text-amber-300">
      {tr("เปลี่ยนจาก Dataset แล้ว ตรวจผลแยกกลุ่มก่อนบันทึกรุ่นใหม่", "Scope changed from Dataset. Review grouped results before saving a new revision.")}
    </p>}
    {dirty && saved && (scheduleStatus === "active" || scheduleStatus === "unavailable" || scheduleStatus === "loading") &&
      <p role="status" className="px-3 py-1.5 text-xs text-amber-800 dark:text-amber-300">
        {scheduleStatus === "active"
          ? tr("การบันทึกหรือบันทึกและรันจะพักตารางเวลาที่เปิดอยู่", "Saving or saving and running will pause the active schedule.")
          : tr("หากตารางเวลาเปิดอยู่ การบันทึกจะพักตารางนั้น", "Saving pauses the schedule if it is active.")}
      </p>}
    {panel === "editor" && <>
    {(setupCount > 0 || needsSummary) && <div className="flex flex-wrap items-center gap-2 border-b border-border bg-surface px-3 py-1.5 sm:px-4">
      {setupCount > 0 && <>
      <Button size="sm" variant="outline" className="lg:hidden" aria-expanded={setupOpen} onClick={() => setSetupOpen(open => !open)}>
        {tr(`ตั้งค่าอีก ${setupCount} จุด`, `${setupCount} setup ${setupCount === 1 ? "item" : "items"}`)}
        <ChevronDown aria-hidden className={setupOpen ? "rotate-180" : ""} /></Button>
      <span className="hidden text-sm font-medium lg:inline">{tr(`ตั้งค่าอีก ${setupCount} จุด`, `${setupCount} setup ${setupCount === 1 ? "item" : "items"}`)}</span>
      </>}
      <div className={`${setupOpen || setupCount === 0 ? "flex" : "hidden lg:flex"} w-full flex-wrap items-center gap-2 lg:w-auto`}>
      {!name.trim() && <Button size="sm" variant="ghost" disabled={busy} onClick={() => nameField.current?.focus()}>
        {tr("ตั้งชื่อ Workflow ก่อนบันทึก", "Name the workflow before saving")}</Button>}
      {issues.map(issue => <Button key={`${issue.nodeId ?? issue.kind}:${issue.code}`} size="sm" variant="ghost" disabled={busy} onClick={() =>
        issue.nodeId ? selectNode(issue.nodeId, true) : addNode(issue.kind)
      }>{issue.nodeId ? stepTitle({ id: issue.nodeId, kind: issue.kind }, tr) : stepName(issue.kind, tr)} · {issueCopy(issue, tr)}</Button>)}
      {needsSummary && <p className="flex flex-wrap items-center gap-1 text-sm text-fg-2">
        {tr("ยังไม่มีขั้นสรุป ผลรันจะเป็นรายการข้อความ", "No summary step yet, so a run returns a list of messages.")}
        <Button size="sm" variant="ghost" className="text-brand" disabled={busy} onClick={() => addNode("summary")}>
          <Plus aria-hidden />{tr("ต่อด้วย สรุปด้วย AI", "Add LLM Summary")}</Button>
      </p>}
      </div>
    </div>}
    <ReactFlowProvider>
    <div className="relative isolate flex min-h-[26rem] min-w-0 flex-1">
      <div className="flex min-w-0 flex-1 flex-col bg-surface">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border px-3 py-2 sm:px-4">
          <details ref={addMenu} className="relative z-20" onKeyDown={event => {
            if (event.key !== "Escape" || !addMenu.current?.open) return;
            addMenu.current.open = false;
            addMenu.current.querySelector("summary")?.focus();
          }}>
            <summary className="flex min-h-9 w-fit cursor-pointer list-none items-center gap-2 rounded-lg border border-border px-3 text-sm font-medium focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand [&::-webkit-details-marker]:hidden">
              <Plus size={15} aria-hidden />{tr("เพิ่มขั้นตอน", "Add node")}<ChevronDown size={14} aria-hidden />
            </summary>
            <div className="absolute left-0 top-full mt-1 max-h-[60svh] w-[min(20rem,calc(100vw-2rem))] overflow-auto rounded-xl border border-border bg-surface p-1.5 shadow-lg">
              {nodeGroups.map((group, index) => {
                const available = group.filter(kind => canAddStep(definition.nodes, kind));
                if (!available.length) return null;
                const groupName = [tr("เริ่มต้น", "Start"), tr("กรองและตัดสินใจ", "Filter and decide"), tr("สรุปและส่งออก", "Summarize and send")][index];
                return <div key={group[0]} role="group" aria-label={groupName} className="grid gap-0.5 border-t border-border pt-1.5 first:border-t-0 first:pt-0">
                  <span aria-hidden className="px-2 pb-0.5 pt-1 text-[11px] font-semibold uppercase tracking-wider text-fg-2">{groupName}</span>
                  {available.map(kind => {
                    const Icon = stepIcons[kind];
                    return <button key={kind} type="button" data-viewer-action-bypass={!!scope} disabled={busy}
                      aria-label={stepName(kind, tr)} aria-describedby={`add-node-${kind}`} onClick={() => addNode(kind)}
                      className="flex items-start gap-2.5 rounded-lg px-2 py-1.5 text-start hover:bg-hover focus-visible:outline-2 focus-visible:outline-brand disabled:opacity-50">
                      <span className="grid size-7 shrink-0 place-items-center rounded-md bg-selected text-brand"><Icon size={15} aria-hidden /></span>
                      <span className="min-w-0">
                        <span className="block text-sm font-medium text-fg">{stepName(kind, tr)}</span>
                        <span id={`add-node-${kind}`} className="block text-xs leading-snug text-fg-2">{stepPurpose(kind, tr)}</span>
                      </span>
                    </button>;
                  })}
                </div>;
              })}
              {definition.nodes.length >= maxWorkflowNodes && <p className="p-2 text-sm text-fg-2">
                {tr(`Workflow รองรับสูงสุด ${maxWorkflowNodes} ขั้นตอน`, `A workflow supports up to ${maxWorkflowNodes} nodes.`)}
              </p>}
            </div>
          </details>
          <CanvasControls request={focusRequest} selectedId={selected} sheetTall={sheetTall} initialView={!viewport.current} onViewport={rememberViewport}
            arrangeDisabled={busy || definition.nodes.length < 2}
            onArrange={direction => changeUndoably(tr("จัดเรียงขั้นตอนแล้ว", "Layout tidied"), graph => arrangeSteps(graph, measuredHeights, direction))}
            showMap={showMap} onToggleMap={() => setShowMap(value => !value)} tr={tr} />
        </div>
        <div role="region" aria-label={tr("Canvas ของ Workflow", "Workflow canvas")} className="relative min-h-0 flex-1 bg-muted motion-reduce:[&_.animated_path]:animate-none!">
          <ReactFlow nodes={nodes}
            edges={definition.edges.map(edge => {
              const source = visibleExecution?.nodes.get(edge.source);
              const target = visibleExecution?.nodes.get(edge.target);
              const traversed = source && target && target.status !== "skipped"
                && (edge.branch === null || source.branches.includes(edge.branch));
              const color = traversed ? "var(--color-brand)" : "var(--text-secondary)";
              const id = `${edge.source}:${edge.branch ?? ""}:${edge.target}`;
              return {
                source: edge.source, target: edge.target, sourceHandle: edge.branch, id, type: "removable", selected: id === selectedEdge,
                data: { label: tr("ลบเส้นนี้", "Remove this line"), disabled: busy, onRemove: () => removeEdge(id) },
                animated: !!traversed && target?.status === "running",
                markerEnd: { type: MarkerType.ArrowClosed, color: id === selectedEdge ? "var(--color-brand)" : color },
                style: { stroke: color, strokeWidth: traversed ? 2 : undefined },
              };
            })}
            nodeTypes={nodeTypes} edgeTypes={edgeTypes} defaultViewport={viewport.current ?? undefined}
            onMoveEnd={(_, next) => rememberViewport(next)} minZoom={0.25}
            autoPanOnNodeDrag={false} selectNodesOnDrag={false}
            nodesDraggable={!busy} nodesConnectable={!busy} isValidConnection={canConnect}
            onConnectStart={(_, params) => { setDrag(params); setConnectHint(""); }}
            onConnectEnd={finishDrag}
            onNodeClick={(_, node) => { setSelectedEdge(null); selectNode(node.id); }}
            onPaneClick={() => { setSelectedEdge(null); selectNode(null); }}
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
              for (const change of changes) {
                if (change.type === "select") setSelectedEdge(current => change.selected ? change.id : current === change.id ? null : current);
              }
              const removed = new Set(changes.filter(change => change.type === "remove").map(change => change.id));
              if (removed.size) removeEdges(removed);
            }}
            onConnect={connect}>
            <Background />
            <VisibleSteps tr={tr} />
            {showMap && <MiniMap position="top-right" className="rounded-lg border border-border" pannable zoomable
              style={{ width: 148, height: 94, backgroundColor: "var(--bg-surface)" }}
              nodeColor="var(--text-secondary)" maskColor="color-mix(in srgb, var(--bg-app) 72%, transparent)"
              ariaLabel={tr("แผนที่ภาพรวม", "Workflow minimap")} />}
            {step && <NodeToolbar nodeId={step.id} isVisible position={Position.Top}
              className="nodrag nopan hidden items-center gap-1 rounded-xl border border-border bg-surface p-1 shadow-md lg:flex">
              {step && stepActions(step)}
            </NodeToolbar>}

          </ReactFlow>
          <p role="status" aria-live="polite" className={canvasHint ? `pointer-events-none absolute left-1/2 top-2 z-10 w-max max-w-[calc(100%-2rem)] -translate-x-1/2 rounded-lg border px-3 py-1.5 text-sm shadow-sm ${dragSource && dragOpen ? "border-emerald-500/50 bg-surface text-fg" : "border-amber-300 bg-amber-50 text-amber-900 dark:border-amber-700 dark:bg-amber-950 dark:text-amber-200"}` : "sr-only"}>
            {canvasHint}
          </p>
          {!canvasHint && stepBlock && <div role="status" className="absolute left-1/2 top-2 z-10 flex w-max max-w-[calc(100%-2rem)] -translate-x-1/2 flex-wrap items-center gap-2 rounded-lg border border-amber-300 bg-amber-50 px-3 py-1.5 text-sm text-amber-900 shadow-sm dark:border-amber-700 dark:bg-amber-950 dark:text-amber-200">
            {stepBlock.code === "unsaved" ? <>
              <span>{tr("บันทึกก่อนรันขั้นนี้", "Save before running this step")}</span>
              <Button size="sm" data-viewer-action-bypass={!!scope} disabled={busy || !name.trim() || choiceInvalid}
                onClick={() => step && void saveAndRunStep(step.id)}>{tr("บันทึกแล้วรัน", "Save and run")}</Button>
            </> : stepBlock.code === "upstream_required" && blockingNode ? <>
              <span>{tr(`ต้องรัน ${stepTitle(blockingNode, tr)} ก่อน`, `Run ${stepTitle(blockingNode, tr)} first`)}</span>
              <Button size="sm" variant="outline" onClick={() => selectNode(blockingNode.id, true)}>
                {tr(`ไปที่ ${stepTitle(blockingNode, tr)}`, `Go to ${stepTitle(blockingNode, tr)}`)}</Button>
            </> : <span>{stepBlock.code === "error" ? stepBlock.detail : tr("รันขั้นนี้ไม่สำเร็จ", "Could not run this step.")}</span>}
          </div>}
          <div role="status" aria-live="polite" className={undoable && undoNotice === definition
            ? "absolute bottom-3 left-3 z-10 flex max-w-[calc(100%-1.5rem)] items-center gap-3 rounded-lg bg-fg py-1.5 pe-1.5 ps-3 text-sm text-surface shadow-lg" : "sr-only"}>
            {undoable && undoNotice === definition && <>
              <span className="min-w-0 truncate">{undoable.label}</span>
              <Button size="sm" variant="ghost" className="shrink-0 text-surface hover:bg-surface/15 hover:text-surface" onClick={undo}>
                <Undo2 aria-hidden />{tr("เลิกทำ", "Undo")}
              </Button>
            </>}
          </div>
        </div>
      </div>
      {step && <aside id="convoflow-node-panel" aria-labelledby="convoflow-node-settings"
        className={`absolute inset-x-0 bottom-0 z-10 flex ${sheetTall ? "max-h-[85%]" : "max-h-[42%]"} min-w-0 flex-col overflow-hidden rounded-t-xl border border-border bg-surface shadow-lg lg:static lg:z-auto lg:max-h-none lg:w-[clamp(17rem,25vw,23rem)] lg:shrink-0 lg:rounded-none lg:border-y-0 lg:border-e-0 lg:shadow-none`}>
        <button type="button" className="grid h-5 shrink-0 place-items-center lg:hidden" aria-expanded={sheetTall}
          aria-label={sheetTall ? tr("ย่อแผงตั้งค่า", "Shrink settings") : tr("ขยายแผงตั้งค่า", "Expand settings")} onClick={() => setSheetTall(tall => !tall)}>
          <span className="h-1 w-10 rounded-full bg-border" /></button>
        <div className="flex shrink-0 items-center justify-between gap-2 border-b border-border px-4 py-2">
          <h2 id="convoflow-node-settings" className="font-semibold">{stepTitle(step, tr)}</h2>
          <div className="flex items-center gap-1">
            <div className="flex items-center gap-1 lg:hidden">{stepActions(step)}</div>
            <Button variant="ghost" size="iconSmall" onClick={() => selectNode(null)} aria-label={tr("ปิดการตั้งค่าขั้นตอน", "Close node settings")} title={tr("ปิดการตั้งค่าขั้นตอน", "Close node settings")}><X aria-hidden /></Button>
          </div>
        </div>
        <fieldset disabled={busy} aria-labelledby="convoflow-node-settings" className="grid min-h-0 min-w-0 content-start gap-3 overflow-y-auto overscroll-contain p-4 text-sm">
        {selectedIssue && <p className="text-xs text-amber-800 dark:text-amber-300">{issueCopy(selectedIssue, tr)}</p>}
        {inputs.map(({ node, branch }) => <span key={`${node.id}:${branch}`} className="rounded-md bg-muted px-2.5 py-2 text-xs text-fg-2">
          {tr("รับจาก", "Input from")} <strong className="font-medium text-fg">{stepTitle(node, tr)}</strong>{branch ? ` · ${nodeBranchName(node, branch, tr)}` : ""}
        </span>)}
        {connectionGuide && <p className="text-xs text-fg-2">{connectionGuide}</p>}
        {suggestedFrom.slice(0, 4).map(({ node, handle }) => <Button key={`${node.id}:${handle}`} variant="outline" size="sm" className="h-auto min-h-7 whitespace-normal py-1" onClick={() => step && connect({
          source: node.id, target: step.id, sourceHandle: handle,
        })}>{tr(`เชื่อมจาก ${stepTitle(node, tr)}`, `Connect from ${stepTitle(node, tr)}`)}
          {handle && ` · ${nodeBranchName(node, handle, tr)}`}</Button>)}
        {noInputReason && <p className="text-xs text-amber-800 dark:text-amber-300">{noInputReason}</p>}
        {step?.kind === "source" && <SourceSettings key={scope ? step.id : selectedChannel(step)?.channelId ?? "none"} step={step} update={update} channels={channels} tr={tr} scope={scope} preview={sourcePreview} />}
        {step?.kind === "window" && <WindowSettings step={step} workflowId={dirty ? undefined : savedId} update={update} tr={tr} locale={locale} />}
        {step?.kind === "keyword" && <>
          <KeywordSettings key={step.id} step={step} update={update} tr={tr} />
          {!step.words.length && <p className="text-xs text-fg-2">{tr("ถ้าเว้นว่าง ข้อความทั้งหมดจะผ่านตัวกรองนี้", "With no keywords, all messages pass this filter.")}</p>}
        </>}
        {step?.kind === "semantic" && <label className="grid gap-1">{tr("คำถามที่ให้ AI ตอบ ใช่/ไม่ใช่", "Question for AI (yes/no)")}
          <textarea className={control} rows={3} maxLength={240} value={step.rule}
            placeholder={tr("เช่น ลูกค้าบ่นเรื่องการจัดส่งล่าช้าใช่หรือไม่", "e.g. Is the customer complaining about a late delivery?")} onChange={event => update({ ...step, rule: event.target.value })} />
        </label>}
        {step?.kind === "choice" && <ChoiceSettings key={step.id} decision={step.decision}
          routing={routingFor(step.id)}
          onChange={(decision, removed) => setDefinition(previous => ({
            ...previous,
            nodes: previous.nodes.map(item => item.kind === "choice" && item.id === step.id ? { ...item, decision } : item),
            edges: removed ? previous.edges.filter(edge => edge.source !== step.id || edge.branch !== removed) : previous.edges,
          }))} tr={tr} />}
        {step?.kind === "condition" && <>
          <label className="grid gap-1">{tr("ประเมินแยกตาม", "Evaluate per")}
            <select className={control} value={step.scope} onChange={e => update({...step, scope:e.target.value as typeof step.scope})}>
              {conditionScopes.map(scope => <option key={scope} value={scope}>
                {tr({conversation:"ห้องสนทนา",message:"ข้อความ",customer:"ลูกค้าในบัญชี",channel:"บัญชีช่องทาง",dataset:"ข้อมูลทั้งชุด",order:"คำสั่งซื้อ"}[scope], scope)}
              </option>)}
            </select>
          </label>
          {step.scope === "dataset" && <p className="text-xs text-amber-700">{tr("รวมข้ามห้องและบัญชี ตรวจผลก่อนเปลี่ยนหน่วย", "Combines rooms and accounts. Review before changing scope.")}</p>}
          <ConditionSettings linked={definition.edges.some(edge => edge.source === step.id)} key={step.id} minimum={step.minimum} conditions={step.conditions}
          upstream={upstreamBranchNodes(definition, step.id)} title={node => stepTitle(node, tr)}
          onChange={conditions => update({ ...step, conditions })} tr={tr} /></>}
        {step?.kind === "extract" && <ExtractionSettings step={step} update={update} tr={tr} />}
        {step && <ProcessingSettings step={step} update={update} tr={tr} linked={definition.edges.some(edge => edge.source === step.id)} />}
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
        {step?.kind === "artifacts" && <ReportSettings key={step.id} step={step} update={update} tr={tr} scope={scope ?? null} canManage={canManageDestinations}
          hasTable={definition.edges.some(edge=>edge.target===step.id && definition.nodes.some(n=>n.id===edge.source && n.kind==="table"))}/>}
        {step?.kind === "action" && scope && <SimulationSettings key={integrationQuery} query={integrationQuery} step={step} update={update} tr={tr}/>}
        {step?.kind === "action" && isAlert(definition, step.id) && <label className="grid gap-1">{tr("ข้อความแจ้งเตือน", "Alert message")}
          <textarea className={control} rows={3} maxLength={1000} value={step.message ?? ""}
            onChange={event => update({ ...step, message: event.target.value })} />
          <span className="text-xs text-fg-2">{tr("ส่งข้อความนี้พร้อมจำนวนข้อความที่เข้ากิ่ง โดยไม่ใช้ AI สรุป", "Sends this text and the number of messages in the branch. No AI summary is used.")}</span>
        </label>}
        {step?.kind === "action" && !step.simulation?.length && <>
          <label className="grid gap-1">{tr("ระบบปลายทาง", "Custom API destination")}
            <select className={control} value={integrations.find(item => item.id === step.integration_id && item.version === step.integration_version)?.id ?? ""}
              onChange={event => {
                const integration = integrations.find(item => item.id === Number(event.target.value));
                update({ ...step, integration_id: integration?.id ?? null, integration_version: integration?.version ?? "",
                  attachment: integration?.attachment ? step.attachment ?? reportFormats(definition, step.id)[0] ?? "pdf" : undefined });
              }}>
              <option value="">{tr("เลือกระบบปลายทาง", "Select an integration")}</option>
              {integrations.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
            </select>
          </label>
          {step.attachment && <label className="grid gap-1">{tr("ไฟล์แนบ", "Attachment")}
            <select className={control} value={step.attachment} onChange={event => {
              const attachment = artifactFormats.find(format => format === event.target.value);
              if (attachment) update({ ...step, attachment });
            }}>
              {artifactFormats.map(format => <option key={format} value={format}>{format.toUpperCase()}</option>)}
            </select>
            <span className="text-xs text-fg-2">{tr("ต้องเลือกชนิดเดียวกันในขั้นบันทึกเป็นไฟล์ของรายงานนี้", "Select the same format in this report's Artifacts node.")}</span>
          </label>}
          {integrationsReady && !integrations.length && <p className="text-xs text-fg-2">{integrationError
            ? tr("โหลดรายการระบบปลายทางไม่สำเร็จ", "Integrations could not be loaded.")
            : scope ? canManageDestinations
              ? tr("ช่องทางนี้ยังไม่มีปลายทางที่อนุมัติ อนุมัติด้านล่างแล้วเลือกได้ทันที", "This channel has no approved destination yet. Approve one below to select it.")
              : tr("ช่องทางนี้ยังไม่มีปลายทางที่อนุมัติ ให้เจ้าของหรือผู้จัดการพื้นที่ทำงานอนุมัติปลายทางรายงานให้ช่องทางนี้",
                "This channel has no approved destination. Ask the workspace owner or a manager to approve one for it.")
            : tr("เลือกได้เฉพาะระบบที่รับรายงานได้", "Only report-compatible Custom APIs are available.")}</p>}
          {scope && canManageDestinations && integrationsReady && !integrationError && !integrations.length &&
            <WorkspaceDestinations workspaceId={scope.workspaceId} channelId={scope.channelId} tr={tr} defaultOpen
              onChange={() => setIntegrationReload(count => count + 1)} />}
        </>}
        {step && selectedStep?.phase === "done" && !dirty && <StepResultView step={step} result={selectedStep.result}
          skippedBy={definition.nodes.find(node => node.id === selectedStep.result.skippedBy)} tr={tr} />}
        {step && step.kind !== "choice" && <StepRoutes step={step} routing={routingFor(step.id)} tr={tr}
          required={step.kind === "manual" || step.kind === "source"
            || (step.kind === "window" && definition.nodes.some(node => node.kind === "keyword"))} />}

        </fieldset>
      </aside>}
    </div>
    </ReactFlowProvider>
    </>}
    {panel !== "editor" && <div className="grid gap-3 p-3 sm:p-4">
    {panel === "files" && saved && <ArtifactHistory key={saved.id} workflowId={saved.id} latestRunId={lastRun?.id} date={date} tr={tr} />}
    {panel === "runs" && saved && <AuditHistory key={saved.id} workflowId={saved.id} runId={lastRun?.id} tr={tr} date={date} />}
    {panel === "runs" && recent.length > 0 && <label className="grid w-fit max-w-full gap-1 text-sm">
      {tr("รอบการทำงานล่าสุด", "Recent runs")}
      <select className={control} value={lastRun?.id ?? ""} disabled={loadingRun} onChange={event => {
        const id = Number(event.target.value);
        if (id) void openHistoryRun(id);
      }}>
        {!recent.some(run => run.id === lastRun?.id) && <option value="">{tr("เลือกรอบ", "Select a run")}</option>}
        {recent.map(run => <option key={run.id} value={run.id}>{date(run.at)} · {tr("ฉบับ", "Revision")} {run.revision}</option>)}
      </select>
    </label>}
    {panel === "runs" && !lastRun && <section className="rounded-xl border border-border bg-surface p-4 text-sm text-fg-2">
      {tr("ยังไม่มีผลรัน", "No runs yet.")}
    </section>}
    {panel === "runs" && lastRun && <section className="grid min-w-0 gap-2 rounded-xl border border-border bg-surface p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="font-semibold">{oldRun ? tr("ผลรอบก่อนหน้า", "Earlier run") : tr("ผลรัน", "Run result")} <span className={runTone(lastRun.status)}>· {tr("ประมวลผล", "Processing")} {runLabel(lastRun.status, tr)}</span></h2>
        {!oldRun && lastRun.progress.length > 0 && <Button size="sm" variant="outline" onClick={() => {
          setExecution({ phase: "completed", outcome: lastRun.status, nodes: new Map(lastRun.progress.map(node => [node.id, node])) });
          setPanel("editor");
        }}>{tr("ดูสถานะบน Canvas", "View execution on canvas")}</Button>}
      </div>
      {oldRun && <p className="text-sm text-fg-2">{tr("ผลนี้มาจาก Workflow ฉบับที่ระบุด้านล่าง", "This result belongs to the revision shown below.")}</p>}
      <p className="text-sm text-fg-2">{lastRun.channel} · {lastRun.orders ? tr(`${lastRun.count} คำสั่งซื้อ`,`${lastRun.count} orders`) : tr(`พบ ${lastRun.count} ข้อความ`, `${lastRun.count} matching messages`)} · {date(lastRun.at)}</p>
      <p className="text-xs text-fg-2">{windowLabel(lastRun.startAt, lastRun.endAt, lastRun.timezone, locale)} · {tr("ฉบับ", "Revision")} {lastRun.revision}</p>
      {!lastRun.orders && lastRun.messages.length < lastRun.count && <p className="text-xs text-fg-2">{tr(`แสดงตัวอย่าง ${lastRun.messages.length} จาก ${lastRun.count} ข้อความ`, `Previewing ${lastRun.messages.length} of ${lastRun.count} messages`)}</p>}
      {lastRun.logic.length > 0 && <div className="grid gap-2">
        {lastRun.logic.map(node => <div key={node.id} className="grid gap-1 rounded-lg border border-border p-2">
          <h3 className="text-sm font-semibold">{stepTitle(node, tr)} {node.skipped && <span className="text-fg-2">{tr("· ข้าม", "· Skipped")}</span>}</h3>
          <Coverage coverage={node.coverage} tr={tr} />
          {node.action?.simulation && saved && !node.action.fields && <p role="status">
            {tr("เปิดผลจำลองไม่ได้ เนื่องจากข้อมูลต้นทางไม่พร้อม", "Simulation results unavailable. Check source access.")}
          </p>}
          {node.action?.simulation && node.action.fields && saved &&
            <SimulationResults initial={node.action.simulation} key={lastRun.id + JSON.stringify(node.action.simulation)} path={`${base}/workflows/${saved.id}/runs/${lastRun.id}`} actionId={node.id}
              enabled={lastRun.status==="succeeded" && !dirty && saved.revision===lastRun.revision && !!node.action.fields} tr={tr}/>}
          {node.action && saved && !node.action.simulation && <ActionOutput key={lastRun.id} result={node.action} tr={tr} scoped={!!scope} destination={destinationOf(node.id)?.name ?? ""}
            allowed={lastRun.status === "succeeded" && !dirty && !!destinationOf(node.id) && saved.revision === lastRun.revision}
            review={async () => parseDeliveryReview(await workflowRequest(`${base}/workflows/${saved.id}/runs/${lastRun.id}/review?action_id=${encodeURIComponent(node.id)}`))}
            send={async (operation, review) => parseDelivery(await workflowRequest(`${base}/workflows/${saved.id}/runs/${lastRun.id}/deliver`, {
              method: "POST", body: JSON.stringify({ action_id: node.id, operation, review }) }))} />}
          {node.artifacts?.status === "incomplete" && <p role="status" className="text-sm text-fg-2">
            {tr("ผลไม่ครบ ระงับการดาวน์โหลด", "Incomplete report. Download blocked.")}
          </p>}
          {node.artifacts?.status === "source_unavailable" && <p role="status" className="text-sm text-fg-2">
            {tr("ข้อความต้นทางเปิดไม่ได้แล้ว", "Source messages are no longer available.")}
          </p>}
          {node.artifacts?.files.length && saved ? <ArtifactDownloads
            workflowId={saved.id} runId={lastRun.id} files={node.artifacts.files} tr={tr} /> : null}
          {!!node.artifacts?.failed.some(f=>!node.artifacts?.oversized.includes(f)) && <p role="status" className="text-sm text-red-600">
            {tr("สร้างไฟล์ไม่สำเร็จ", "Could not create")} {node.artifacts.failed.filter(f=>!node.artifacts?.oversized.includes(f)).map(format => format.toUpperCase()).join(", ")}
          </p>}
          {node.artifacts?.issues.map(({format, reason}) => <p key={format} role="alert" className="text-sm text-red-600">
            {format.toUpperCase()} · {exportLimitMessage(reason, tr)}
          </p>)}
          {!!node.proposals.length && <RunProposals key={`${lastRun.id}-${node.id}`} items={node.proposals} tr={tr}
            path={scope && saved && !oldRun ? `${base}/workflows/${saved.id}/runs/${lastRun.id}/proposals/${node.id}` : null} />}
          {node.summary && <SummaryOutput hasCoverage={!!node.coverage} result={node.summary} messages={lastRun.messages} tr={tr} />}
          {node.scope && <span className="text-xs text-fg-2">{tr("หน่วย", "Scope")} · {node.scope}</span>}
          {!node.skipped && node.branches.length > 0 && <div className="flex flex-wrap gap-2">
            {node.branches.map(outcome => <Button key={outcome.key} size="sm" disabled={!outcome.selected}
              variant={branchFilter?.node === node.id && branchFilter.branch === outcome.key ? "primary" : "outline"}
              onClick={() => setBranchFilter({ node: node.id, branch: outcome.key, ids: outcome.ids })}>
              {outcome.label ?? (node.conditionGroup ? conditionOutcomeName(outcome.key, tr) : branchName(outcome.key, tr))}
              {" · "}{lastRun.orders ? tr(`${outcome.count} คำสั่งซื้อ`,`${outcome.count} orders`) : node.scope === "message" ? tr(`${outcome.count} ข้อความ`, `${outcome.count} messages`) : tr(`${outcome.rooms} ห้อง`, `${outcome.rooms} ${outcome.rooms === 1 ? "conversation" : "conversations"}`)}
            </Button>)}
          </div>}
        </div>)}
        {branchFilter && <Button variant="outline" size="sm" className="w-fit" onClick={() => setBranchFilter(null)}>{tr("แสดงทุกข้อความ", "Show all messages")}</Button>}
        {branchFilter && shownMessages?.length === 0 && <p role="status" className="text-sm text-fg-2">{tr("ไม่มีข้อความจากกิ่งนี้ในตัวอย่าง", "No messages from this branch in the preview.")}</p>}
      </div>}
      <ul className="divide-y divide-border">
        {shownMessages?.map(item => <li key={item.id} className="grid gap-1 py-2 text-sm">
          <span className="text-xs text-fg-2">{item.room || (item.kind === "group" ? tr("กลุ่ม LINE", "LINE group") : tr("แชตส่วนตัว", "Direct chat"))} · {date(item.at)}</span>
          <p className="break-words whitespace-pre-wrap">{item.text}</p>
          <Link className="w-fit underline text-brand" href={item.href}>{tr("เปิดข้อความต้นทาง", "Open source message")}</Link>
        </li>)}
      </ul>
    </section>}
    </div>}
  </div>;
}

export default function ConvoFlowPage() {
  const { locale } = useAdminLocale();
  const tr: Translate = (th, en) => locale === "th" ? th : en;
  const [workflows, setWorkflows] = useState<Workflow[]>([]);
  // Bumped on return from the editor: saving pauses schedules and runs add history, so the rows are re-read.
  const [listVersion, setListVersion] = useState(0);
  const [scopes, setScopes] = useState<ReturnType<typeof parseScopes>>();
  const [selectedScope, setSelectedScope] = useState("");
  const [createChannel, setCreateChannel] = useState("");
  const workspace = scopes?.workspaces.find(item => String(item.id) === selectedScope);
  const [channels, setChannels] = useState<ReturnType<typeof parseChannels>>([]);
  const [initialReviews, setInitialReviews] = useState(false);
  const [listStale, setListStale] = useState(false);
  const [active, setActive] = useState<Workflow | "new" | null>(null);
  const [template, setTemplate] = useState<WorkflowTemplate>();
  const [ruleTemplate, setRuleTemplate] = useState<RuleTemplate>();
  const [initialHistory,setInitialHistory] = useState(false);
  const historyChecked = useRef(false);
  const [failed, setFailed] = useState(false);
  const [loading, setLoading] = useState(true);
  const [deleting, setDeleting] = useState<number | null>(null);
  const [deleteError, setDeleteError] = useState("");

  useEffect(() => {
    const abort = new AbortController();
    workflowRequest(base + "/scopes", { signal: abort.signal }).then(parseScopes).then(options => {
      if (abort.signal.aborted) return;
      setScopes(options);
      const requested = new URLSearchParams(window.location.search).get("workspace");
      const defaultWorkspace = options.workspaces.find(item => String(item.id) === requested);
      setSelectedScope(defaultWorkspace ? String(defaultWorkspace.id) : options.personal ? "personal" : String(options.workspaces[0]?.id ?? ""));
      if (!options.personal && !options.workspaces.length) setLoading(false);
    }).catch(() => {
      if (!abort.signal.aborted) { setFailed(true); setLoading(false); }
    });
    return () => abort.abort();
  }, []);

  useEffect(() => {
    if (!selectedScope) return;
    const abort = new AbortController();
    const query = selectedScope === "personal" ? "" : `?workspace_id=${selectedScope}`;
    Promise.all([
      workflowRequest(base + "/workflows" + query, { signal: abort.signal }),
      workflowRequest(base + "/sources" + query, { signal: abort.signal }),
    ]).then(([list, sources]) => {
      if (abort.signal.aborted) return;
      if (!Array.isArray(list)) throw new Error("Invalid workflow list");
      const workflows = list.map(parseWorkflow);
      setWorkflows(workflows);
      setListStale(false);
      if (!historyChecked.current) {
        historyChecked.current = true;
        const params = new URLSearchParams(window.location.search);
        const requested = workflows.find(w=>String(w.id)===params.get("history"));
        if (requested && selectedScope===(params.get("workspace")??"personal")) {
          setInitialHistory(true);
          setActive(requested);
        }
      }
      const loaded = parseChannels(sources);
      setChannels(loaded);
      if (workspace?.canManageDestinations) setCreateChannel("workspace");
      else if (workspace && loaded.length === 1) setCreateChannel(String(loaded[0].id));
    }).catch(() => { if (!abort.signal.aborted) setFailed(true); })
      .finally(() => { if (!abort.signal.aborted) setLoading(false); });
    return () => abort.abort();
  }, [selectedScope, listVersion, workspace]);

  useEffect(() => {
    if (!selectedScope || loading || failed || active || deleting !== null) return;
    const abort = new AbortController();
    const query = selectedScope === "personal" ? "" : `?workspace_id=${selectedScope}`;
    let timer = setTimeout(refresh, 30000);
    async function refresh() {
      try {
        const list = await workflowRequest(base + "/workflows" + query, { signal: abort.signal });
        if (abort.signal.aborted) return;
        if (!Array.isArray(list)) throw new Error("Invalid workflow list");
        setWorkflows(list.map(parseWorkflow));
        setListStale(false);
      } catch {
        if (!abort.signal.aborted) setListStale(true);
      } finally {
        if (!abort.signal.aborted) timer = setTimeout(refresh, 30000);
      }
    }
    return () => { abort.abort(); clearTimeout(timer); };
  }, [selectedScope, loading, failed, active, deleting]);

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

  const delegatedChannel = createChannel === "workspace" ? null : Number(createChannel);
  const needsChannel = !!workspace && (!createChannel || !channels.length) && !loading && !failed;

  if (active) return <Editor initialHistory={initialHistory} initialReviews={initialReviews} initial={active === "new" ? null : active} template={active === "new" ? template : undefined} channels={channels} tr={tr} locale={locale}
    scope={active === "new" ? (workspace && createChannel ? { workspaceId: workspace.id, channelId: delegatedChannel } : undefined) : active.scope}
    workspaceName={workspace?.name} canManageDestinations={!!workspace?.canManageDestinations}
    onBack={() => { setTemplate(undefined); setInitialHistory(false); setInitialReviews(false); setActive(null); setListVersion(version => version + 1); }}
    onSaved={workflow => setWorkflows(previous => [workflow, ...previous.filter(item => item.id !== workflow.id)])} />;

  return <section className="grid min-w-0 gap-4 p-4 sm:p-6 lg:p-8">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h1 className="flex items-center gap-2 text-2xl font-semibold"><WorkflowIcon aria-hidden />ConvoFlow</h1>
      {selectedScope && <div className="flex flex-wrap items-center justify-end gap-x-3 gap-y-1">
        {needsChannel && <p id="convoflow-create-reason" className="text-sm text-fg-2">
          {channels.length ? tr("เลือกช่องทางก่อนสร้าง", "Pick a channel first.")
            : tr("ยังไม่มีช่องทางที่พร้อมใช้งาน", "No active channels available.")}</p>}
        {workspace && <TemplateGallery key={`templates-${workspace.id}:${createChannel}`} workspaceId={workspace.id} channelId={delegatedChannel}
          disabled={loading || failed || deleting !== null || needsChannel} tr={tr}
          onChoose={item => { if (item.kind === "rule") setRuleTemplate(item); else { setTemplate(item); setActive("new"); } }} />}
        <Button data-viewer-action-bypass={!!workspace} aria-describedby={needsChannel ? "convoflow-create-reason" : undefined}
          disabled={loading || failed || deleting !== null || needsChannel}
          onClick={() => setActive("new")}><Plus size={16} />{tr("สร้าง Workflow", "Create workflow")}</Button>
      </div>}
    </div>
    {scopes && scopes.workspaces.length > 0 && <div className="flex flex-wrap items-end gap-3 rounded-xl border border-border bg-surface p-3">
      <label className="grid gap-1 text-sm">{tr("พื้นที่ทำงาน", "Workspace")}
        <select className={control} value={selectedScope} disabled={deleting !== null} onChange={event => {
          setSelectedScope(event.target.value); setCreateChannel(""); setChannels([]); setWorkflows([]);
          setFailed(false); setDeleteError(""); setLoading(true);
        }}>
          {scopes.personal && <option value="personal">{tr("Workflow ส่วนตัว", "Personal workflows")}</option>}
          {scopes.workspaces.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
        </select>
      </label>
      {workspace && <label className="grid min-w-0 gap-1 text-sm">{tr("สิทธิ์จัดการ Workflow ใหม่", "Who can manage new workflows")}
        <select className={control} value={createChannel} disabled={loading || !channels.length}
          onChange={event => setCreateChannel(event.target.value)}>
          {workspace.canManageDestinations
            ? <option value="workspace">{tr("เจ้าของพื้นที่เท่านั้น", "Workspace owner only")}</option>
            : <option value="">{tr("เลือกช่องทาง", "Select a channel")}</option>}
          {channels.map(item => <option key={item.id} value={item.id}>{tr(`เจ้าของและผู้จัดการ · ${item.name}`, `Owner and managers · ${item.name}`)}</option>)}
        </select>
      </label>}
      {workspace?.canManageDestinations && createChannel &&
        <WorkspaceDestinations key={`${workspace.id}:${createChannel}`} workspaceId={workspace.id}
          channelId={delegatedChannel} tr={tr} />}
    </div>}
    {workspace && <IncidentQueue key={"incidents-"+workspace.id} workspace={workspace.id} template={ruleTemplate} channelId={delegatedChannel} onClosed={() => setRuleTemplate(undefined)} tr={tr}/> }
    {workspace?.canManageDestinations && <BusinessQueue key={"business-"+workspace.id} workspace={workspace.id} tr={tr} />}
    {selectedScope && !failed && <WorkerHealth key={selectedScope} scope={selectedScope} locale={locale} tr={tr} />}
    {listStale && <p role="alert" className="text-sm text-danger">{tr("อัปเดตรายการไม่สำเร็จ ข้อมูลอาจล้าสมัย", "Refresh failed. Status may be outdated.")}</p>}
    {deleteError && <p role="alert" className="text-sm text-danger">{deleteError}</p>}
    {failed ? <p role="alert">{tr("เปิด ConvoFlow ไม่สำเร็จ", "Could not open ConvoFlow.")}</p>
      : loading ? <p role="status">{tr("กำลังโหลด", "Loading…")}</p>
      : <ul className="divide-y divide-border rounded-xl border border-border bg-surface">
        {workflows.length === 0 && <li className="p-4 text-sm text-fg-2">{selectedScope ? tr("ยังไม่มี Workflow", "No workflows yet")
          : tr("คุณยังไม่มีพื้นที่หรือช่องทางที่มีสิทธิ์จัดการ Workflow", "You have no workspace or channel with workflow access.")}</li>}
        {workflows.map(workflow => <li key={workflow.id} className="flex items-center gap-2 pr-2">
          <button disabled={deleting !== null} className="flex min-w-0 flex-1 flex-col items-start justify-between gap-2 px-3 py-3 text-start sm:flex-row sm:items-center hover:bg-hover" onClick={() => setActive(workflow)}>
            <span className="min-w-0 break-words font-medium">{workflow.name}
              {workflow.scope && <span className="block text-xs font-normal text-fg-2">
                {workflow.scope.channelId === null ? tr("เจ้าของพื้นที่เท่านั้น", "Workspace owner only")
                  : channels.find(channel => channel.id === workflow.scope?.channelId)?.name ?? tr("ช่องทางที่บันทึกไว้", "Saved channel")}
              </span>}
            </span>
            {workflow.activity && <ActivitySummary activity={workflow.activity} locale={locale} tr={tr} />}
          </button>
          {!!workflow.activity?.reviewCount && <button disabled={deleting !== null}
            className="rounded-lg border border-current px-2 py-1 text-xs font-medium text-amber-800 dark:text-amber-300"
            aria-label={tr(`ตรวจสอบ ${workflow.activity.reviewCount} งานของ ${workflow.name}`, `Review ${workflow.activity.reviewCount} jobs for ${workflow.name}`)}
            onClick={() => { setInitialReviews(true); setActive(workflow); }}>
            {tr("รอตรวจ", "Review")} {workflow.activity.reviewCount}
          </button>}
          <details className="relative shrink-0" onKeyDown={event => {
            if (event.key !== "Escape" || !event.currentTarget.open) return;
            event.currentTarget.open = false;
            event.currentTarget.querySelector("summary")?.focus();
          }}>
            <summary style={{ listStyle: "none" }} aria-label={tr(`ตัวเลือกของ ${workflow.name}`, `Options for ${workflow.name}`)} title={tr("ตัวเลือก", "Options")}
              className="grid size-9 cursor-pointer list-none place-items-center rounded-md text-fg-2 hover:bg-hover hover:text-fg [&::-webkit-details-marker]:hidden">
              <MoreHorizontal size={18} aria-hidden />
            </summary>
            <div className="absolute right-0 top-full z-20 mt-1 min-w-40 rounded-lg border border-border bg-surface p-1 shadow-lg">
              <Button variant="ghost" className="w-full justify-start text-danger hover:text-danger" data-admin-write="true" data-viewer-action-bypass={!!workspace}
                disabled={deleting !== null} aria-label={tr(`ลบ Workflow ${workflow.name}`, `Delete workflow ${workflow.name}`)}
                onClick={() => void removeWorkflow(workflow)}>
                <Trash2 aria-hidden />{tr("ลบ Workflow", "Delete workflow")}
              </Button>
            </div>
          </details>
        </li>)}
      </ul>}
  </section>;
}
