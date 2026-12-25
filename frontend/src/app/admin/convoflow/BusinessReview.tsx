import { useRef, useState } from "react";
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
const intents = {proposal:"เสนอสั่งซื้อ",confirm:"ยืนยัน",amend:"แก้ไข",cancel:"ยกเลิก",complete:"เสร็จสิ้น"};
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

type Review = {record_id:string;proposal:Proposal;version:number;reviews:{revision:number;action:string;actor_id:number;at:string;reason:string}[]; messages:{id:string|number;text:string;cited:boolean}[];
  history:{version:number;status:string;reason:string;data:Record<string,unknown>}[]};
type Decision = "approve"|"request_info"|"reject";
export function RunProposals({items,path,tr}:{items:Proposal[];path:string|null;tr:Tr}) {
  const [start,setStart] = useState(0);
  const size = 20;
  return <>
    {items.length>size && <div className="flex flex-wrap items-center gap-2">
      <Button variant="outline" size="sm" disabled={!start} onClick={()=>setStart(start-size)}>
        {tr("ก่อนหน้า","Previous")}
      </Button>
      <span role="status">{start+1}–{Math.min(items.length,start+size)} / {items.length}</span>
      <Button variant="outline" size="sm" disabled={start+size>=items.length} onClick={()=>setStart(start+size)}>
        {tr("ถัดไป","Next")}
      </Button>
    </div>}
    {items.slice(start,start+size).map((proposal,i)=><ProposalReview key={start+i}
      proposal={proposal} tr={tr} path={path ? path+"/"+(start+i) : null}/>)}
  </>;
}

function ProposalReview({proposal:initial,path,tr,onDecision,onProposal}:{
  proposal:Proposal;path:string|null;tr:Tr;onDecision?:(action:Decision,message:string)=>void;
  onProposal?:(proposal:Proposal)=>void;
}) {
  const [review,setReview] = useState<Review>();
  const [reason,setReason] = useState("");
  const [busy,setBusy] = useState(false);
  const [error,setError] = useState("");
  const [result,setResult] = useState("");
  const proposal = review?.proposal ?? initial;
  const data = proposal.data;
  const task = extractionTasks.find(t=>t===proposal.task);
  const [edit,setEdit] = useState<Record<string,unknown>>();
  const [picked,setPicked] = useState<(string|number)[]>();
  const closed = ["approve","reject"].includes(review?.reviews[0]?.action ?? "");
  async function request(action?:Decision|"retry") {
    if (!path || busy) return;
    setBusy(true);
    setError("");
    try {
      setResult("");
      if (action==="retry") {
        await workflowRequest(path+"/retry",{method:"POST"});
        setReason("");
      } else if (action && review) {
        if (action==="approve" && picked) {
          const known = await workflowRequest(path+"?reference="+encodeURIComponent(String(edit?.reference))) as Review;
          if (known.history.length && (known.record_id!==review.record_id || known.version!==review.version)) {
            // The person sees this order's history before changing it.
            setReview(known);
            setResult(tr("Order นี้มีประวัติแล้ว ตรวจด้านบนแล้วกดยืนยันอีกครั้ง","This order has history. Check it above, then approve again."));
            return;
          }
        }
        const response = await workflowRequest(path,{method:"POST",body:JSON.stringify({version:review.version,reason,
          review_revision:review.reviews.length,action,...(action==="approve"?{correction:edit,evidence:picked}:{})})}) as {duplicate:boolean;status:string};
        setReason("");
        setEdit(undefined);
        setPicked(undefined);
        const message = (response.duplicate ? tr("เคยบันทึกแล้ว","Already recorded") : tr("บันทึกแล้ว","Recorded"))+" · "+response.status;
        onDecision?.(action,message);
        if (onDecision && action!=="request_info") return;
        setResult(message);
      }
      const updated = await workflowRequest(path) as Review;
      setReview(updated);
      setEdit(undefined);
      setPicked(undefined);
      onProposal?.(updated.proposal);
    } catch (e) {
      setError(e instanceof Error ? e.message : tr("บันทึกไม่ได้","Request failed"));
    } finally {
      setBusy(false);
    }
  }
  if (!task) return <span>{tr("เข้าถึงต้นทางไม่ได้","Source unavailable")}</span>;
  const inquiry = task==="order" && ["inquiry","interest"].includes(String(data?.intent));
  return <section className="grid min-w-0 gap-2 rounded-md bg-muted p-2 text-sm [overflow-wrap:anywhere]">
    <strong>{tr(labels[task],task)} · {proposal.deferred ? tr("รอวิเคราะห์","Pending analysis") : branchName(proposal.status,tr)} {String(data?.reference ?? "")}</strong>
    {data && <dl>{Object.entries(data).map(([k,v])=>v!=null && <div key={k} className="flex flex-wrap gap-2">
      <dt className="text-fg-2">{k}</dt><dd>{Array.isArray(v) ? v.map(i=><div key={i.sku}>{i.sku} · {i.quantity} × {i.unit_price}</div>) : String(v)}</dd>
    </div>)}</dl>}
    {path && <Button size="sm" variant="outline" disabled={busy} onClick={()=>request()}>
      {tr("ตรวจหลักฐานและประวัติ","Review evidence and history")}
    </Button>}
    {review && <>
      <div className="grid max-h-60 gap-2 overflow-auto">{review.messages.map(m=>
        picked ? <label className="whitespace-pre-wrap" key={m.id}><input type="checkbox" checked={picked.includes(m.id)}
          onChange={e=>setPicked(e.target.checked ? [...picked,m.id] : picked.filter(id=>id!==m.id))}/> #{m.id} · {m.text}</label>
        : <p className="whitespace-pre-wrap" key={m.id}>{m.cited ? "✓ " : ""}#{m.id} · {m.text}</p>)}</div>
      {review.history.map(v=><details key={v.version}><summary>v{v.version} · {v.status} {String(v.data.confirmed_total ?? "")} {String(v.data.currency ?? "")}</summary>{v.reason}</details>)}
      {review.reviews.map(r=><details key={r.revision}><summary>{r.action} · #{r.actor_id} · {new Date(r.at).toLocaleString()}</summary>{r.reason}</details>)}
      {!closed && !busy && <>
        {proposal.deferred && <Button size="sm" onClick={()=>request("retry")}>
          {tr("ให้ AI วิเคราะห์กลุ่มนี้","Analyze this group with AI")}
        </Button>}
        {proposal.retrying && <span role="status">{tr("เริ่มวิเคราะห์แล้ว · โหลดหลักฐานอีกครั้ง","Analysis started · Reload evidence")}</span>}
        {data && !inquiry && !["complete","cancel"].includes(String(data.intent)) && <Button size="sm" variant="outline" onClick={()=>setEdit(edit?undefined:data)}>
          {edit ? tr("ยกเลิกการแก้ไข","Discard changes") : tr("แก้ไขก่อนยืนยัน","Edit before approval")}
        </Button>}
        {task==="order" && !data && !proposal.retrying && <Button size="sm" variant="outline" onClick={()=>{
          setPicked(picked ? undefined : []);
          setEdit(picked ? undefined : {reference:"",intent:"confirm",currency:"THB",items:[{sku:"",quantity:1,unit_price:""}]});
        }}>{picked ? tr("ยกเลิกการกรอก","Discard entry") : tr("กรอก Order เองจากหลักฐาน","Enter the order from evidence")}</Button>}
        {picked && <p>{tr("เลือกข้อความที่เป็นหลักฐานด้านบน แล้วกรอกให้ตรงกับข้อความ","Tick the evidence messages above, then enter what they say.")}</p>}
        {edit && Object.entries(edit).map(([key,value])=>{
          if (picked && key==="intent") return <label key={key}>{tr("ลูกค้าต้องการ","Customer intent")}<select className={control} value={String(value)}
            onChange={e=>setEdit({...edit,intent:e.target.value})}>{Object.entries(intents).map(([k,th])=><option key={k} value={k}>{tr(th,k)}</option>)}</select></label>;
          if (picked && key==="currency") return <label key={key}>{tr("สกุลเงิน","Currency")}<select className={control} value={String(value)}
            onChange={e=>setEdit({...edit,currency:e.target.value})}>{["THB","USD","EUR"].map(k=><option key={k}>{k}</option>)}</select></label>;
          if (picked && key==="reference") return <label key={key}>{tr("เลข Order","Order reference")}<input className={control} value={String(value)}
            onChange={e=>setEdit({...edit,reference:e.target.value.trim()})}/></label>;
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
        {picked && edit && Array.isArray(edit.items) && <div className="flex flex-wrap gap-2">
          <Button size="sm" variant="outline" onClick={()=>setEdit({...edit,items:[...edit.items as unknown[],{sku:"",quantity:1,unit_price:""}]})}>
            {tr("เพิ่มสินค้า","Add item")}</Button>
          {edit.items.length>0 && <Button size="sm" variant="outline" onClick={()=>setEdit({...edit,items:(edit.items as unknown[]).slice(0,-1)})}>
            {tr("ลบสินค้าล่างสุด","Remove last item")}</Button>}
        </div>}
        <label>{tr("เหตุผลการตรวจ","Review reason")}<input className={control} value={reason} maxLength={500} onChange={e=>setReason(e.target.value)} /></label>
        <div className="flex flex-wrap gap-2">
        {(data ? !inquiry : picked && edit) && <Button size="sm" disabled={!reason.trim() || (!!picked && (!picked.length || !edit?.reference))} onClick={()=>request("approve")}>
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
  const queue = useRef<HTMLDivElement>(null);
  const [page,setPage] = useState<Page>();
  const [policy,setPolicy] = useState<Rules>();
  const [busy,setBusy] = useState(false);
  const [status,setStatus] = useState("");
  const [close,setClose] = useState("");
  const [skus,setSkus] = useState("");
  function decide(row:Page["items"][number],action:Decision,message:string) {
    const waiting = action==="request_info";
    const matches = (item:typeof row)=>item.run_id===row.run_id && item.node_id===row.node_id && item.position===row.position;
    const index = page?.items.findIndex(matches) ?? -1;
    const moveFocus = queue.current?.querySelectorAll("details[data-review]")[index]?.contains(document.activeElement)
      || document.activeElement===document.body;
    setPage(current=>current && {...current,items:waiting
      ? current.items.map(item=>matches(item)?{...item,waiting:true}:item)
      : current.items.filter(item=>!matches(item))});
    if (waiting) return;
    setStatus(message);
    if (!moveFocus) return;
    requestAnimationFrame(()=>{
      const list = queue.current?.querySelectorAll<HTMLElement>("details[data-review] > summary");
      (list?.[index] ?? list?.[index-1] ?? queue.current?.querySelector<HTMLButtonElement>("[data-navigation] button"))?.focus();
    });
  }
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
    <div ref={queue} className="mt-3 grid min-w-0 gap-3">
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
      <div data-navigation className="flex flex-wrap items-center gap-2">
        <Button size="sm" variant="outline" disabled={busy} onClick={()=>load()}>{tr("โหลดล่าสุด","Refresh")}</Button>
        {page?.before && <Button size="sm" variant="outline" disabled={busy} onClick={()=>load(page.before!)}>{tr("หน้าถัดไป","Next page")}</Button>}
        {!busy && page && !page.items.length && <span>{tr("ไม่มีรายการค้างในหน้านี้","No open items on this page")}</span>}
      </div>
      {page?.items.map(row=>{
        const path = "/convoflow/workflows/"+row.workflow_id+"/runs/"+row.run_id+"/proposals/"+row.node_id+"/"+row.position;
        return <details data-review key={path}><summary className="cursor-pointer break-words">{row.name} · #{row.run_id} · {row.proposal.task} · {row.node_id}/{row.position+1}
          {row.proposal.deferred && tr(" · รอวิเคราะห์"," · Pending analysis")}
          {row.proposal.retrying && tr(" · เริ่มวิเคราะห์แล้ว"," · Analysis started")}
          {row.waiting && tr(" · รอข้อมูลเพิ่ม"," · Waiting for info")}</summary>
          <ProposalReview path={path} proposal={row.proposal} tr={tr}
            onDecision={(action,message)=>decide(row,action,message)}
            onProposal={proposal=>setPage(current=>current && {...current,items:current.items.map(item=>
              item.run_id===row.run_id && item.node_id===row.node_id && item.position===row.position
                ? {...item,proposal} : item)})}/>
        </details>;
      })}
    </div>
  </details>;
}
