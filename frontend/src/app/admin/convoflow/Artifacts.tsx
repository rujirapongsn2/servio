"use client";

import { useEffect, useState } from "react";
import { Download } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { getApiBaseUrl } from "@/lib/api";
import { workflowRequest } from "@/lib/team-workflow";
import { artifactFormats, defaultReportTemplate, parseArtifactHistory, parseWorkspaceTemplates, type ReportTemplate, type Step } from "./model";

type Translate = (thai: string, english: string) => string;
type Files = ReturnType<typeof parseArtifactHistory>["items"][number]["files"];

export function ArtifactDownloads({ workflowId, runId, files, tr }: {
  workflowId: number; runId: number; files: Files; tr: Translate;
}) {
  const [busy, setBusy] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);

  async function download(format: Files[number]["format"]) {
    setBusy(format);
    setFailed(false);
    try {
      const url = `${getApiBaseUrl()}/api/admin/convoflow/workflows/${workflowId}/runs/${runId}/artifacts/${format}`;
      const response = await fetch(url, {
        headers: { Authorization: `Bearer ${localStorage.getItem("adminToken") ?? ""}` },
        credentials: "include", cache: "no-store",
      });
      if (!response.ok) throw new Error("Download unavailable");
      const objectUrl = URL.createObjectURL(await response.blob());
      const link = document.createElement("a");
      link.href = objectUrl;
      link.download = `convoflow-report-${runId}.${format}`;
      document.body.append(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
    } catch {
      setFailed(true);
    } finally {
      setBusy(null);
    }
  }

  return <>
    <div className="flex flex-wrap gap-2">
      {files.map(file => <Button key={file.format} variant="outline" size="sm" disabled={busy !== null}
        aria-label={tr(`ดาวน์โหลด ${file.format.toUpperCase()}`, `Download ${file.format.toUpperCase()}`)}
        onClick={() => void download(file.format)}>
        <Download aria-hidden />{file.format.toUpperCase()} · {Math.max(1, Math.round(file.size / 1024))} KB
      </Button>)}
    </div>
    {failed && <p role="alert" className="text-sm text-red-600">{tr("ดาวน์โหลดไฟล์ไม่ได้", "The file could not be downloaded.")}</p>}
  </>;
}

export function ArtifactHistory({ workflowId, latestRunId, date, tr }: {
  workflowId: number; latestRunId?: number; date: (value: string) => string; tr: Translate;
}) {
  const [page, setPage] = useState<ReturnType<typeof parseArtifactHistory> | null>(null);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const path = `/convoflow/workflows/${workflowId}/artifacts`;

  useEffect(() => {
    const abort = new AbortController();
    setBusy(true);
    setFailed(false);
    workflowRequest(path, { signal: abort.signal }).then(parseArtifactHistory).then(data => {
      if (!abort.signal.aborted) setPage(data);
    }).catch(() => { if (!abort.signal.aborted) setFailed(true); })
      .finally(() => { if (!abort.signal.aborted) setBusy(false); });
    return () => abort.abort();
  }, [path, latestRunId]);

  async function more() {
    if (!page?.next) return;
    setBusy(true);
    setFailed(false);
    try {
      const data = parseArtifactHistory(await workflowRequest(`${path}?before=${page.next}`));
      setPage(previous => ({ ...data, items: [...(previous?.items ?? []), ...data.items] }));
    } catch {
      setFailed(true);
    } finally {
      setBusy(false);
    }
  }

  return <section className="rounded-xl border border-border bg-surface p-4">
    <h2 className="font-semibold">{tr("ไฟล์ที่บันทึก", "Saved files")}</h2>
    <div className="mt-3 grid gap-3 text-sm">
      {failed && <p role="alert">{tr("โหลดรายการไฟล์ไม่สำเร็จ", "Saved files could not be loaded.")}</p>}
      {!failed && busy && !page && <p role="status">{tr("กำลังโหลด", "Loading…")}</p>}
      {!failed && !busy && page?.items.length === 0 && <p>{tr("ยังไม่มีไฟล์ที่เปิดดูได้", "No available files yet.")}</p>}
      {page?.items.map(item => <div key={item.runId} className="grid gap-1">
        <span className="text-fg-2">{date(item.at)} · #{item.runId}</span>
        <ArtifactDownloads workflowId={workflowId} runId={item.runId} files={item.files} tr={tr} />
      </div>)}
      {page?.next && <Button className="w-fit" size="sm" variant="outline" disabled={busy}
        onClick={() => void more()}>{tr("โหลดไฟล์เก่า", "Load older files")}</Button>}
    </div>
  </section>;
}

type TemplateScope = { workspaceId: number; channelId: number | null };

/** Templates shared in one Workspace. Choosing one copies it, so a saved workflow never changes behind its owner. */
function WorkspaceTemplates({ scope, canManage, template, onChoose, tr }: {
  scope: TemplateScope; canManage: boolean; template: ReportTemplate; onChoose: (template: ReportTemplate) => void; tr: Translate;
}) {
  const path = `/convoflow/workspaces/${scope.workspaceId}/report-templates`;
  const listing = path + (scope.channelId === null ? "" : `?channel_id=${scope.channelId}`);
  const [items, setItems] = useState<ReturnType<typeof parseWorkspaceTemplates>>([]);
  const [name, setName] = useState("");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const chosen = items.find(item => item.name === name.trim());

  useEffect(() => {
    const abort = new AbortController();
    workflowRequest(listing, { signal: abort.signal }).then(parseWorkspaceTemplates)
      .then(data => { if (!abort.signal.aborted) setItems(data); })
      .catch(() => { if (!abort.signal.aborted) setMessage(tr("โหลดแม่แบบของ Workspace ไม่สำเร็จ", "Workspace templates could not be loaded.")); });
    return () => abort.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [listing]);

  async function change(target: string, options: RequestInit, done: string) {
    setBusy(true);
    setMessage("");
    try {
      await workflowRequest(target, options);
      setItems(parseWorkspaceTemplates(await workflowRequest(listing)));
      setMessage(done);
    } catch {
      setMessage(tr("แก้แม่แบบไม่สำเร็จ เฉพาะเจ้าของ Workspace แก้ได้", "Could not change the template. Only the Workspace owner can."));
    } finally {
      setBusy(false);
    }
  }

  return <details className="min-w-0">
    <summary className="cursor-pointer">{tr("แม่แบบของ Workspace", "Workspace templates")} ({items.length})</summary>
    <div className="mt-2 grid gap-2">
      {items.map(item => <div key={item.id} className="flex items-center justify-between gap-2 rounded-lg bg-muted px-2.5 py-1.5 text-sm">
        <span className="min-w-0 wrap-anywhere">{item.name}</span>
        <span className="flex shrink-0 gap-1">
          <Button size="sm" variant="outline" aria-label={tr(`ใช้แม่แบบ ${item.name}`, `Use template ${item.name}`)}
            onClick={() => { onChoose(item.template); setName(item.name); }}>{tr("ใช้", "Use")}</Button>
          {canManage && <Button size="sm" variant="ghost" disabled={busy} aria-label={tr(`ลบแม่แบบ ${item.name}`, `Delete template ${item.name}`)}
            onClick={() => void change(`${path}/${item.id}`, { method: "DELETE" }, tr("ลบแม่แบบแล้ว", "Template deleted"))}>{tr("ลบ", "Delete")}</Button>}
        </span>
      </div>)}
      {canManage && <div className="grid gap-2">
        <label className="grid gap-1 text-sm">{tr("ชื่อแม่แบบ", "Template name")}
          <input className="w-full min-w-0 rounded-md border border-border bg-surface p-2 text-sm" maxLength={60} value={name} onChange={event => setName(event.target.value)} />
        </label>
        <Button size="sm" variant="outline" className="w-fit" disabled={busy || !name.trim()}
          onClick={() => void change(path, { method: "POST", body: JSON.stringify({ name: name.trim(), template }) }, tr("บันทึกแม่แบบแล้ว", "Template saved"))}>
          {chosen ? tr("บันทึกทับแม่แบบ", "Replace template") : tr("บันทึกเป็นแม่แบบ", "Save as template")}</Button>
      </div>}
      {message && <p role="status" className="text-xs text-fg-2">{message}</p>}
    </div>
  </details>;
}

export function ReportSettings({step,update,tr,hasTable,scope,canManage}:{
  step:Extract<Step,{kind:"artifacts"}>; update:(node:Step)=>void; tr:Translate; hasTable:boolean; scope:TemplateScope|null; canManage:boolean;
}) {
  const template = step.template ?? defaultReportTemplate;
  const change = (patch:Partial<ReportTemplate>)=>update({...step,template:{...template,...patch}});
  const control = "w-full min-w-0 rounded-md border border-border bg-surface p-2 text-sm";
  const dataOnly = step.formats.length===1 && step.formats[0]==="csv";
  return <div className="grid min-w-0 gap-3">
    <fieldset className="grid grid-cols-2 gap-2">
      <legend className="mb-2 font-medium">{tr("รูปแบบไฟล์","File formats")}</legend>
      {artifactFormats.map(format=><label key={format} className="flex items-center gap-2">
        <input type="checkbox" checked={step.formats.includes(format)} onChange={event=>update({
          ...step,formats:event.target.checked?[...step.formats,format]:step.formats.filter(f=>f!==format),
        })}/>{format.toUpperCase()}
      </label>)}
    </fieldset>
    {dataOnly ? <span className="text-sm text-fg-2">{tr("CSV มีเฉพาะข้อมูลและรหัสหลักฐาน","CSV includes data and evidence IDs only")}</span> : <>
      <label className="grid gap-1">{tr("แม่แบบรายงาน","Report template")}
        <select className={control} value={template.layout} onChange={e=>change({layout:e.target.value==="executive"?"executive":"standard"})}>
          <option value="standard">{tr("มาตรฐาน","Standard")}</option>
          <option value="executive">{tr("สรุปผู้บริหาร","Executive summary")}</option>
        </select>
      </label>
      {hasTable && <label className="flex items-center gap-2"><input type="checkbox" checked={template.chart}
        onChange={e=>change({chart:e.target.checked})}/>{tr("กราฟแท่ง 5 อันดับ","Top 5 bar chart")}</label>}
      {step.formats.some(f=>f!=="csv" && f!=="md") && <label className="flex items-center gap-2">
        <input type="checkbox" checked={template.logo} onChange={e=>change({logo:e.target.checked})}/>{tr("โลโก้ Servio","Servio logo")}
      </label>}
      <details className="min-w-0">
        <summary className="cursor-pointer">{tr("หัวและท้ายรายงาน","Header and footer")}</summary>
        {(["header","footer"] as const).map(key=><label key={key} className="mt-2 grid gap-1">
          {key==="header"?tr("หัวรายงาน","Header"):tr("ท้ายรายงาน","Footer")}
          <input className={control} maxLength={160} value={template[key]} onChange={e=>change({[key]:e.target.value})}/>
        </label>)}
        <code className="mt-2 block text-xs text-fg-2 [overflow-wrap:anywhere]">{"{workflow} {period} {revision} {generated} {inputs}"}</code>
      </details>
      {scope && <WorkspaceTemplates scope={scope} canManage={canManage} template={template} onChoose={value=>update({...step,template:value})} tr={tr}/>}
    </>}
  </div>;
}
