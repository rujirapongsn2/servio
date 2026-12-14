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

type Review = {version:number;reviews:{revision:number;action:string;actor_id:number;at:string;reason:string}[]; messages:{id:string|number;text:string;cited:boolean}[];
  history:{version:number;status:string;reason:string;data:Record<string,unknown>}[]};
export function ProposalReview({proposal,path,tr}:{proposal:Proposal;path:string|null;tr:Tr}) {
  const [review,setReview] = useState<Review>();
  const [reason,setReason] = useState("");
  const [busy,setBusy] = useState(false);
  const [error,setError] = useState("");
  const [result,setResult] = useState("");
  const data = proposal.data;
  const task = extractionTasks.find(t=>t===proposal.task);
  const [edit,setEdit] = useState<Record<string,unknown>>();
  const closed = ["approve","reject"].includes(review?.reviews[0]?.action ?? "");
  async function request(action?:"approve"|"request_info"|"reject") {
    if (!path || busy) return;
    setBusy(true);
    setError("");
    try {
      if (action && review) {
        const response = await workflowRequest(path,{method:"POST",body:JSON.stringify({version:review.version,reason,
          review_revision:review.reviews.length,action,correction:action==="approve"?edit:undefined})}) as {duplicate:boolean;status:string};
        setReason("");
        setEdit(undefined);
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
    {path && <Button size="sm" variant="outline" disabled={busy} onClick={()=>request()}>
      {tr("ตรวจหลักฐานและประวัติ","Review evidence and history")}
    </Button>}
    {review && <>
      <div className="grid max-h-60 gap-2 overflow-auto">{review.messages.map(m=>
        <p className="whitespace-pre-wrap" key={m.id}>{m.cited ? "✓ " : ""}#{m.id} · {m.text}</p>)}</div>
      {review.history.map(v=><details key={v.version}><summary>v{v.version} · {v.status} {String(v.data.confirmed_total ?? "")} {String(v.data.currency ?? "")}</summary>{v.reason}</details>)}
      {review.reviews.map(r=><details key={r.revision}><summary>{r.action} · #{r.actor_id} · {new Date(r.at).toLocaleString()}</summary>{r.reason}</details>)}
      {!closed && !busy && <>
        {data && !inquiry && !["complete","cancel"].includes(String(data.intent)) && <Button size="sm" variant="outline" onClick={()=>setEdit(edit?undefined:data)}>
          {edit ? tr("ยกเลิกการแก้ไข","Discard changes") : tr("แก้ไขก่อนยืนยัน","Edit before approval")}
        </Button>}
        {edit && Object.entries(edit).map(([key,value])=>{
          if (["reference","currency","intent"].includes(key)) return null;
          if (key==="items" && Array.isArray(value)) return value.map((item,index)=>
            <fieldset className="grid gap-2 sm:grid-cols-3" key={index}><legend>{tr("สินค้า","Item")} {index+1}</legend>
              {(["sku","quantity","unit_price"] as const).map(field=><label key={field}>{tr({sku:"SKU",quantity:"จำนวน",unit_price:"ราคาต่อหน่วย"}[field],field)}
                <input className={control} value={item[field]} type={field==="quantity"?"number":"text"} onChange={e=>setEdit({...edit,
                  items:value.map((line,i)=>i===index?{...line,[field]:field==="quantity"?Number(e.target.value):e.target.value}:line)})} />
              </label>)}
            </fieldset>);
          if (typeof value==="boolean") return <label key={key}><input type="checkbox" checked={value}
            onChange={e=>setEdit({...edit,[key]:e.target.checked})}/> {key}</label>;
          return <label key={key}>{key}<input className={control} value={String(value??"")} onChange={e=>setEdit({...edit,[key]:
            typeof value==="number"?Number(e.target.value):e.target.value})}/></label>;
        })}
        <label>{tr("เหตุผลการตรวจ","Review reason")}<input className={control} value={reason} maxLength={500} onChange={e=>setReason(e.target.value)} /></label>
        <div className="flex flex-wrap gap-2">
        {data && !inquiry && <Button size="sm" disabled={!reason.trim()} onClick={()=>request("approve")}>
          {data?.intent==="cancel" ? tr("ยืนยันการยกเลิก","Confirm cancellation") : tr("ยืนยันข้อมูล","Approve record")}
        </Button>}
        <Button size="sm" variant="outline" disabled={!reason.trim()} onClick={()=>request("request_info")}>{tr("ขอข้อมูลเพิ่ม (ภายใน)","Request info (internal)")}</Button>
        <Button size="sm" variant="outline" disabled={!reason.trim()} onClick={()=>request("reject")}>{tr("ปฏิเสธ","Reject")}</Button>
        </div>
      </>}
    </>}
    {result && <p role="status">{result}</p>}
    {error && <p role="alert">{error}</p>}
  </section>;
}

type Page = {before:number|null;items:{workflow_id:number;name:string;run_id:number;node_id:string;position:number;
  waiting:boolean;proposal:Proposal}[]};
type Rules = {skus:string[];max_quantity:number;currencies:string[];closed_until:string|null;revision:number};

export function BusinessQueue({workspace,tr}:{workspace:number;tr:Tr}) {
  const base = "/convoflow/workspaces/"+workspace;
  const [page,setPage] = useState<Page>();
  const [policy,setPolicy] = useState<Rules>();
  const [busy,setBusy] = useState(false);
  const [status,setStatus] = useState("");
  const [close,setClose] = useState("");
  const [skus,setSkus] = useState("");
  async function load(before?:number) {
    setBusy(true);
    setStatus("");
    try {
      const data = await workflowRequest(base+"/business-reviews"+(before?"?before="+before:"")) as Page;
      setPage(data);
      if (!policy) {
        const config = await workflowRequest(base+"/order-policy") as Rules;
        setPolicy(config);
        setSkus(config.skus.join(", "));
      }
    } catch(e) { setStatus(e instanceof Error?e.message:tr("โหลดไม่สำเร็จ","Load failed")); }
    finally { setBusy(false); }
  }
  async function save() {
    if (!policy || busy) return;
    setStatus("");
    setBusy(true);
    try {
      const body = {...policy,skus:skus.split(",").map(s=>s.trim()).filter(Boolean),
        closed_until:close?new Date(close).toISOString():policy.closed_until};
      setPolicy(await workflowRequest(base+"/order-policy",{method:"PUT",body:JSON.stringify(body)}) as Rules);
      setClose("");
      setStatus(tr("บันทึกกฎแล้ว","Policy saved"));
    } catch(e) { setStatus(e instanceof Error?e.message:tr("บันทึกไม่ได้","Save failed")); }
    finally { setBusy(false); }
  }
  return <details className="rounded-xl border border-border bg-surface p-3 text-sm"
    onToggle={e=>{if(e.currentTarget.open && !page && !busy) void load();}}>
    <summary className="cursor-pointer font-semibold">{tr("คิวตรวจข้อมูลธุรกิจ","Business review queue")}</summary>
    <div className="mt-3 grid min-w-0 gap-3">
      {policy && <details><summary className="cursor-pointer">{tr("กฎคำสั่งซื้อและปิดรอบ","Order policy and period close")}</summary>
        <fieldset disabled={busy} className="mt-2 grid gap-2 sm:grid-cols-2">
          <label>{tr("SKU ที่อนุญาต (คั่นด้วยจุลภาค ว่าง = ทุก SKU)","Allowed SKUs (comma-separated, blank for all)")}
            <input className={control} value={skus} onChange={e=>setSkus(e.target.value)}/></label>
          <label>{tr("จำนวนสูงสุดต่อ SKU","Max quantity per SKU")}
            <input className={control} type="number" min={1} max={1000000} value={policy.max_quantity}
              onChange={e=>setPolicy({...policy,max_quantity:Number(e.target.value)})}/></label>
          <fieldset className="flex flex-wrap gap-3"><legend>{tr("สกุลเงิน","Currencies")}</legend>
            {["THB","USD","EUR"].map(c=><label key={c}><input type="checkbox" checked={policy.currencies.includes(c)}
              onChange={e=>setPolicy({...policy,currencies:e.target.checked?[...policy.currencies,c]:policy.currencies.filter(t=>t!==c)})}/> {c}</label>)}
          </fieldset>
          <label>{tr("ปิดรอบก่อนเวลานี้ (ย้อนกลับไม่ได้)","Close before this time (irreversible)")} · {Intl.DateTimeFormat().resolvedOptions().timeZone}
            <input type="datetime-local" className={control} value={close} onChange={e=>setClose(e.target.value)}/>
            {policy.closed_until && <small>{tr("ปิดถึง","Closed until")} {new Date(policy.closed_until).toLocaleString()}</small>}
          </label>
          <Button disabled={!policy.currencies.length} onClick={save}>{close?tr("บันทึกและปิดรอบ","Save and close period"):tr("บันทึกกฎ","Save policy")}</Button>
        </fieldset>
      </details>}
      {status && <p role="status">{status}</p>}
      <div className="flex flex-wrap items-center gap-2">
        <Button size="sm" variant="outline" disabled={busy} onClick={()=>load()}>{tr("โหลดล่าสุด","Refresh")}</Button>
        {page?.before && <Button size="sm" variant="outline" disabled={busy} onClick={()=>load(page.before!)}>{tr("รอบก่อนหน้า","Older runs")}</Button>}
        {!busy && page && !page.items.length && <span>{tr("ไม่มีรายการค้างในหน้านี้","No open items on this page")}</span>}
      </div>
      {page?.items.map(row=>{
        const path = "/convoflow/workflows/"+row.workflow_id+"/runs/"+row.run_id+"/proposals/"+row.node_id+"/"+row.position;
        return <details key={path}><summary className="cursor-pointer break-all">{row.name} · #{row.run_id} · {row.proposal.task}
          {row.waiting && tr(" · รอข้อมูลเพิ่ม"," · Waiting for info")}</summary>
          <ProposalReview path={path} proposal={row.proposal} tr={tr}/>
        </details>;
      })}
    </div>
  </details>;
}
