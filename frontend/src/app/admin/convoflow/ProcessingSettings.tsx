import { useState } from "react";
import { dimensions, fields, metrics, salesFields, type Step } from "./model";

const input = "min-w-0 w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm";
const names: Record<string,string> = {
  sku:"บัญชีและ SKU", order_amount:"ยอดขายสุทธิ", order_quantity:"จำนวนสินค้าสุทธิ", order_count:"จำนวนคำสั่งซื้อสุทธิ",
  channel:"บัญชีช่องทาง", sender:"ผู้ส่ง", status:"สถานะ", message_type:"ชนิดข้อความ", date:"วันที่",
  conversation:"ห้องสนทนา", customer:"ลูกค้า", characters:"จำนวนตัวอักษร",
  count:"นับ", distinct:"นับไม่ซ้ำ", sum:"ผลรวม", average:"เฉลี่ย", min:"ต่ำสุด", max:"สูงสุด",
  group:"ชื่อกลุ่ม", asc:"น้อยไปมาก", desc:"มากไปน้อย", none:"ไม่ใช้", upper:"ตัวพิมพ์ใหญ่", lower:"ตัวพิมพ์เล็ก",
  continue:"รวมกิ่งที่มีข้อมูล", stop:"หยุดกิ่งนี้", fail:"ไปกิ่งข้อผิดพลาด", copy:"ทำสำเนาสองชุด",
};
type Table = Extract<Step,{kind:"table"}>;

function Labels({step, update, tr}: {step:Table; update:(s:Step)=>void; tr:(a:string,b:string)=>string}) {
  const [source,setSource] = useState("");
  const [target,setTarget] = useState("");
  return <div className="grid gap-2">
    {Object.entries(step.labels).map(([key,value]) => <button key={key} className="break-all text-start"
      aria-label={tr("ลบชื่อกลุ่ม ","Remove mapping ") + key}
      onClick={() => update({...step,labels:Object.fromEntries(Object.entries(step.labels).filter(([k]) => k !== key))})}>
      {key} → {value} ×</button>)}
    <label>{tr("ค่าเดิม","Original value")}<input className={input} value={source} maxLength={100} onChange={e=>setSource(e.target.value)} /></label>
    <label>{tr("ชื่อกลุ่มใหม่","Map to")}<input className={input} value={target} maxLength={100} onChange={e=>setTarget(e.target.value)} /></label>
    <button className="rounded border border-border p-2 disabled:opacity-50" disabled={!source.trim() || !target.trim() || Object.keys(step.labels).length >= 50}
      onClick={() => {update({...step,labels:{...step.labels,[source.trim()]:target.trim()}}); setSource(""); setTarget("");}}>
      {tr("เพิ่มการจับคู่","Add mapping")}</button>
  </div>;
}

export function ProcessingSettings({step, update, tr, linked}: {
  step:Step; update:(s:Step)=>void; tr:(a:string,b:string)=>string; linked:boolean;
}) {
  function choose<T extends string>(label:string, options:readonly T[], value:T, change:(v:T)=>void, disabled=false) {
    return <label className="grid gap-1">{label}<select className={input} disabled={disabled} value={value}
      onChange={e=>change(e.target.value as T)}>{options.map(o=><option key={o} value={o}>{tr(names[o] ?? o,o)}</option>)}</select></label>;
  }
  function number(label:string, value:number, change:(n:number)=>void, max:number, min=1) {
    return <label className="grid gap-1">{label}<input className={input} type="number" min={min} max={max} value={value}
      onChange={e=>change(Math.max(min,Math.min(max,Math.trunc(Number(e.target.value)))))} /></label>;
  }
  switch(step.kind) {
    case "split": return choose(tr("วิธีแยก","Split by"),["sender","copy"] as const,step.mode,mode=>update({...step,mode}),linked);
    case "merge": return choose(tr("เมื่อกิ่งว่าง","Empty branch"),["continue","stop","fail"] as const,step.empty,empty=>update({...step,empty}));
    case "wait": return number(tr("วินาที","Seconds"),step.seconds,seconds=>update({...step,seconds}),10);
    case "loop": return <>
      {number(tr("ข้อความต่อชุด","Messages per batch"),step.batch_size,batch_size=>update({...step,batch_size}),10000)}
      {number(tr("ไม่เกินกี่รอบ","Max iterations"),step.max_iterations,max_iterations=>update({...step,max_iterations}),10000)}
      <label>{tr("หยุดเมื่อพบคำ (ถ้ามี)","Stop after keyword (optional)")}<input className={input} maxLength={100} value={step.until}
        onChange={e=>update({...step,until:e.target.value})}/></label>
    </>;
    case "table": {
      const sales = salesFields.find(f=>f===step.field);
      const regular = fields.filter(f=>!f.startsWith("order_"));
      return <>
      <label>{tr("แหล่งข้อมูล","Data source")}
        <select className={input} value={sales ? "orders":"messages"} onChange={e=>update({...step,
          field:e.target.value==="orders"?"order_amount":"conversation", metric:e.target.value==="orders"?"sum":"distinct",
          group_by:"channel",deduplicate:"none",transform:"none",labels:{},required:[]})}>
          <option value="messages">{tr("ข้อความ","Messages")}</option>
          <option value="orders">{tr("ยอดจากคำสั่งซื้อที่อนุมัติ","Approved order postings")}</option>
        </select>
      </label>
      {sales ? <>
        {choose(tr("ยอดสุทธิ","Net measure"),salesFields,sales,field=>update({...step,field,group_by:field==="order_count"?"channel":step.group_by}))}
        {choose(tr("จัดกลุ่มตาม","Group by"),sales==="order_count"?["channel"]:["channel","sku"],step.group_by,group_by=>update({...step,group_by}))}
        <p className="text-xs text-fg-2">{tr("ใช้เวลาที่อนุมัติ แยกสกุลเงิน รวมรายการปรับยอด","By approval time and currency, including adjustments.")}</p>
      </> : <>
      {choose(tr("จัดกลุ่มตาม","Group by"),dimensions.filter(d=>d!=="sku"),step.group_by,group_by=>update({...step,group_by,labels:{}}))}
      {step.group_by === "date" && <label>{tr("เขตเวลา","Time zone")}<input className={input} value={step.timezone}
        onChange={e=>update({...step,timezone:e.target.value})}/></label>}
      {choose(tr("คำนวณ","Aggregate"),metrics,step.metric,metric=>update({...step,metric,field:["count","distinct"].includes(metric)?step.field:"characters"}))}
      {choose(tr("ฟิลด์","Field"),regular,step.field,field=>update({...step,field}),!["count","distinct"].includes(step.metric))}
      </>}
      {choose(tr("เรียงตาม","Sort"),["group","asc","desc"] as const,step.sort,sort=>update({...step,sort}))}
      {!sales && <details><summary>{tr("แปลงและตรวจข้อมูล","Transform and validate")}</summary>
        <div className="mt-2 grid gap-3">
          {choose(tr("ตัดรายการซ้ำในกลุ่ม","Deduplicate within group"),["none","conversation","customer"] as const,step.deduplicate,deduplicate=>update({...step,deduplicate}))}
          {choose(tr("แปลงชื่อกลุ่ม","Transform group"),["none","upper","lower"] as const,step.transform,transform=>update({...step,transform}))}
          <Labels key={step.id} step={step} tr={tr} update={update} />
          <fieldset><legend>{tr("ข้อมูลที่ต้องมี","Required fields")}</legend>
            {regular.map(f=><label key={f} className="flex gap-2"><input type="checkbox" checked={step.required.includes(f)}
              onChange={e=>update({...step,required:e.target.checked?[...step.required,f]:step.required.filter(k=>k!==f)})}/>{tr(names[f],f)}</label>)}
          </fieldset>
          {number(tr("ลองคำนวณซ้ำเมื่อขัดข้อง","Retries on transient error"),step.retries,retries=>update({...step,retries}),3,0)}
        </div>
      </details>}
    </>;
    }
    default: return null;
  }
}
