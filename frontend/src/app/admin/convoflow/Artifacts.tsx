"use client";

import { useEffect, useState } from "react";
import { Download } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { getApiBaseUrl } from "@/lib/api";
import { workflowRequest } from "@/lib/team-workflow";
import { parseArtifactHistory } from "./model";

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
