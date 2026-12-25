"use client";

import { useEffect, useState } from "react";
import { Button } from "@/components/ui/Button";
import { isRow } from "@/lib/convohub-inbox";
import { workflowRequest } from "@/lib/team-workflow";
import { parseSimulation, type Step } from "./model";

type Tr = (th:string, en:string)=>string;
type Action = Extract<Step, {kind:"action"}>;
type Destination = { id:string; version:string; audience:string; sender:string; recipient:string; attachment:string; cc:string; confirms:string };
const names:Record<string,string> = {
  line_text:"LINE · Text", line_flex:"LINE · Flex", wa_text:"WhatsApp · Text",
  wa_template:"WhatsApp · Template", wa_document:"WhatsApp · PDF", email:"Email · HTML",
  email_xlsx:"Email · XLSX", web_chat:"Web Chat", webhook:"HTTP · Webhook",
  task:"Task", notification:"Notification", artifact:"Artifacts · PDF",
};

export function SimulationSettings({query,step,update,tr}:{
  query:string; step:Action; update:(node:Step)=>void; tr:Tr;
}) {
  const [items,setItems] = useState<Destination[]>([]);
  const [failed,setFailed] = useState(false);
  const refs = step.simulation ?? [];
  useEffect(()=>{
    const controller = new AbortController();
    workflowRequest("/convoflow/simulation-destinations"+query,{signal:controller.signal}).then(data=>{
      if (!Array.isArray(data) || !data.every(d=>isRow(d) && ["id","version","audience","sender","recipient","attachment","cc","confirms"]
        .every(k=>typeof d[k]==="string"))) throw new Error();
      if (!controller.signal.aborted) setItems(data);
    }).catch(()=>{if (!controller.signal.aborted) setFailed(true);});
    return ()=>controller.abort();
  },[query]);
  if (!items.length && !refs.length && !failed) return null;
  const stale = refs.filter(ref=>!items.some(d=>d.id===ref.id && d.version===ref.version));
  return <details className="min-w-0 rounded-lg border border-border p-2 text-sm" open={!!refs.length}>
    <summary className="cursor-pointer">{tr("จำลองการส่ง","Simulate delivery")} · {refs.length}</summary>
    {failed && <p role="alert">{tr("โหลดปลายทางจำลองไม่ได้","Simulation destinations unavailable")}</p>}
    {stale.length>0 && <Button size="sm" variant="outline" onClick={()=>update({...step,simulation:refs.filter(r=>!stale.includes(r))})}>
      {tr("ลบปลายทางที่หมดอายุ","Remove outdated targets")} ({stale.length})</Button>}
    {step.integration_id && <p>{tr("ยกเลิกปลายทางจริงก่อนจำลอง","Clear the live destination first")}</p>}
    {items.map(d=>{
      const checked = refs.some(ref=>ref.id===d.id && ref.version===d.version);
      return <label key={d.id} className="flex items-start gap-2 border-t border-border py-2 [overflow-wrap:anywhere]">
        <input type="checkbox" className="mt-1" disabled={!!step.integration_id || stale.some(r=>r.id===d.id)} checked={checked}
          onChange={()=>update({...step,simulation:checked?refs.filter(r=>r.id!==d.id):[...refs,{id:d.id,version:d.version}]})}/>
        <span>{names[d.id] ?? d.id} · {d.audience==="customer"?tr("ลูกค้า","Customer"):tr("ภายใน","Internal")}
          <small className="block text-fg-2">{d.sender} → {d.recipient}{d.cc && " · CC "+d.cc} · {d.confirms==="read"
            ? tr("ยืนยันได้ถึงอ่านแล้ว","Confirms up to read") : tr("ยืนยันได้แค่รับคำขอ","Confirms acceptance only")}</small>
        </span>
      </label>;
    })}
  </details>;
}

export function SimulationResults({path,actionId,enabled,tr,initial}:{
  path:string;actionId:string;enabled:boolean;tr:Tr;initial:ReturnType<typeof parseSimulation>;
}) {
  const [rows,setRows] = useState(initial);
  const [busy,setBusy] = useState(false);
  const [error,setError] = useState("");
  const statuses:Record<string,string> = {
    accepted:tr("รับคำขอแล้ว","Accepted"),delivered:tr("ส่งถึงแล้ว","Delivered"),read:tr("อ่านแล้ว","Read"),restricted:tr("ติดข้อจำกัด","Restricted"),
    retryable:tr("ลองใหม่ได้","Retryable"),unconfirmed:tr("รอตรวจสอบ","Unconfirmed"),
  };
  async function execute(operation:string) {
    setBusy(true);
    setError("");
    try {
      const data = await workflowRequest(path+"/simulate",{method:"POST",body:JSON.stringify({operation,action_id:actionId})});
      if (!isRow(data) || data.simulated!==true) throw new Error(tr("ผลจำลองไม่ถูกต้อง","Invalid simulation result"));
      setRows(parseSimulation(data.results));
    } catch (e) {
      setError(String(e));
    } finally {setBusy(false);}
  }
  return <fieldset disabled={!enabled || busy} className="grid min-w-0 gap-2 text-sm">
    <legend>{tr("ข้อมูลจำลอง · ไม่มีการส่งจริง","Simulation · No live delivery")}</legend>
    <ul aria-live="polite">{rows.map(row=><li key={row.id} className="flex flex-wrap justify-between gap-1 border-b border-border py-1">
      <span>{names[row.id] ?? row.id}</span>
      <span>{statuses[row.status] ?? row.status} · {tr("ส่ง","Attempts")} {row.attempts}</span>
    </li>)}</ul>
    {error && <p role="alert">{error}</p>}
    {!rows.length && <Button onClick={()=>execute("simulate")}>{tr("จำลองการส่ง","Simulate delivery")}</Button>}
    {rows.some(r=>r.status==="retryable") && <Button onClick={()=>execute("retry")}>{tr("ลองใหม่เฉพาะที่ส่งได้","Retry eligible only")}</Button>}
    {rows.some(r=>r.status==="unconfirmed" || (r.status==="accepted" && r.id.startsWith("wa_"))) && <Button variant="outline" onClick={()=>execute("reconcile")}>{tr("ตรวจผลเดิม","Check receipt")}</Button>}
  </fieldset>;
}
