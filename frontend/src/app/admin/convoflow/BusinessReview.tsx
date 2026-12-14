import { useState } from "react";
import { Button } from "@/components/ui/Button";
import { workflowRequest } from "@/lib/team-workflow";
import { branchName, extractionTasks, type Proposal, type Step } from "./model";

type Tr = (th:string, en:string) => string;
type Extraction = Extract<Step,{kind:"extract"}>;
const labels: Record<Extraction["task"],string> = {
  order:"คำสั่งซื้อ", customer:"ลูกค้า", product:"สินค้าที่สนใจ", lead:"คัดกรองลูกค้า", complaint:"ข้อร้องเรียน",
  intent:"เจตนา", sentiment:"ความรู้สึก", feedback:"คะแนน CSAT", service_request:"คำขอบริการ",
  follow_up:"งานติดตาม", entity:"สกัดข้อมูล", summary:"สรุป", quality:"ตรวจคุณภาพ", custom:"งานกำหนดเอง",
};
const control = "min-w-0 w-full rounded-md border border-border bg-surface px-2 py-1.5";
export function ExtractionSettings({step,update,tr}:{step:Extraction;update:(s:Step)=>void;tr:Tr}) {
  return <>
    <label>{tr("ประเภทข้อมูล","Data type")}
      <select className={control} value={step.task} onChange={e=>{
        const task = extractionTasks.find(t=>t===e.target.value);
        if (task) update({...step,task});
      }}>{extractionTasks.map(t=><option key={t} value={t}>{tr(labels[t],t.replaceAll("_"," "))}</option>)}</select>
    </label>
    <label>{tr("คำสั่งเพิ่มเติม","Additional instructions")}
      <textarea className={control} rows={2} maxLength={240} value={step.instruction}
        onChange={e=>update({...step,instruction:e.target.value})} />
    </label>
    <p className="text-xs text-fg-2">{tr("ส่งข้อความลูกค้าให้ AI เมื่อรัน ยอดขายต้องมีคนยืนยัน","Running sends customer messages to AI. Sales require approval.")}</p>
  </>;
}

type Review = {version:number; messages:{id:string|number;text:string;cited:boolean}[];
  history:{version:number;status:string;reason:string;data:Record<string,unknown>}[]};
export function ProposalReview({proposal,path,tr}:{proposal:Proposal;path:string|null;tr:Tr}) {
  const [review,setReview] = useState<Review>();
  const [reason,setReason] = useState("");
  const [busy,setBusy] = useState(false);
  const [error,setError] = useState("");
  const [result,setResult] = useState("");
  const data = proposal.data;
  const task = extractionTasks.find(t=>t===proposal.task);
  async function request(approve=false) {
    if (!path || busy) return;
    setBusy(true);
    setError("");
    try {
      if (approve && review) {
        const response = await workflowRequest(path,{method:"POST",body:JSON.stringify({version:review.version,reason})}) as {duplicate:boolean;status:string};
        setResult((response.duplicate ? tr("เคยบันทึกแล้ว","Already recorded") : tr("บันทึกแล้ว","Recorded"))+" · "+response.status);
      }
      setReview(await workflowRequest(path) as Review);
    } catch (e) {
      setError(e instanceof Error ? e.message : tr("บันทึกไม่ได้","Request failed"));
    } finally {
      setBusy(false);
    }
  }
  if (!task) return <span>{tr("เข้าถึงต้นทางไม่ได้","Source unavailable")}</span>;
  const inquiry = task==="order" && ["inquiry","interest"].includes(String(data?.intent));
  return <section className="grid min-w-0 gap-2 rounded-md bg-muted p-2 text-sm [overflow-wrap:anywhere]">
    <strong>{tr(labels[task],task)} · {branchName(proposal.status,tr)} {String(data?.reference ?? "")}</strong>
    {data && <dl>{Object.entries(data).map(([k,v])=>v!=null && <div key={k} className="flex flex-wrap gap-2">
      <dt className="text-fg-2">{k}</dt><dd>{Array.isArray(v) ? v.map(i=><div key={i.sku}>{i.sku} · {i.quantity} × {i.unit_price}</div>) : String(v)}</dd>
    </div>)}</dl>}
    {path && data && <Button size="sm" variant="outline" disabled={busy} onClick={()=>request()}>
      {tr("ตรวจหลักฐานและประวัติ","Review evidence and history")}
    </Button>}
    {review && <>
      <div className="grid max-h-60 gap-2 overflow-auto">{review.messages.map(m=>
        <p className="whitespace-pre-wrap" key={m.id}>{m.cited ? "✓ " : ""}#{m.id} · {m.text}</p>)}</div>
      {review.history.map(v=><details key={v.version}><summary>v{v.version} · {v.status} {String(v.data.confirmed_total ?? "")} {String(v.data.currency ?? "")}</summary>{v.reason}</details>)}
      {!result && !inquiry && <>
        <label>{tr("เหตุผลที่ยืนยัน","Approval reason")}<input className={control} value={reason} maxLength={500} onChange={e=>setReason(e.target.value)} /></label>
        <Button size="sm" disabled={busy || !reason.trim()} onClick={()=>request(true)}>
          {data?.intent==="cancel" ? tr("ยืนยันการยกเลิก","Confirm cancellation") : tr("ยืนยันข้อมูล","Approve record")}
        </Button>
      </>}
    </>}
    {result && <p role="status">{result}</p>}
    {error && <p role="alert">{error}</p>}
  </section>;
}
