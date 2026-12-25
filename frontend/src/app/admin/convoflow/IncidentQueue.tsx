"use client";

import { useEffect, useRef, useState, type FormEvent } from "react";
import { Bell, RefreshCw, X } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { workflowRequest } from "@/lib/team-workflow";
import { applyRule, type Rule, type RulePatch, type RuleTemplate } from "./templates";

type Tr = (th:string,en:string)=>string;
type Channel = {workspace:number; workspace_name:string; id:number; kind:string; name:string; count:number; role:string};
type Incident = {
  id:number; room:number; timezone:string; priority:string; status:string; owner:number|null; assigned:number|null;
  revision:number; kinds:string[]; level:number; href:string; paused_at:string|null; due_at:string|null;
  timers:Record<string,[string,number]>;
  first_reply_at:string|null; acknowledged_at:string|null; awaiting_since:string|null;
  history:{action:string; at:string; actor:number|null; detail:string|null; target:string|null; failed:boolean; mine:boolean}[];
};
type Page = {items:Incident[]; before:number|null; failed:number[]; me:number; enabled:boolean;
  staff:{id:number;name:string;assignable:boolean}[]; rule:Rule|null};
type Submit = (path:string,body:unknown,method?:string)=>Promise<boolean>;
const control = "block w-full min-w-0 rounded-md border border-border bg-surface p-1.5 text-sm";
const labels:Record<string,string> = {
  source_removed:"ถอนหลักฐาน",revoked:"สิทธิ์ผู้รับถูกถอน",incoming:"ข้อความเข้า",conversation_started:"เริ่มสนทนา",complaint:"ร้องเรียน",ai_failed:"AI ขัดข้อง",
  ai_uncertain:"AI ไม่มั่นใจ",vip:"VIP",human_requested:"ขอคุยกับคน",negative:"ความรู้สึกลบ",
  order_confirmed:"ยืนยันคำสั่งซื้อ",high_order:"ยอดสูง",unassigned:"รอคนรับ",assigned:"มอบหมายแล้ว",
  claimed:"รับแล้ว",approval:"รออนุมัติ",approved:"อนุมัติแล้ว",closed:"ปิดแล้ว",team:"ทีม",manager:"หัวหน้า",
  owner:"เจ้าของ",attention:"แจ้งเหตุ",fallback:"แจ้งผู้รับสำรอง",follow_up:"ติดตาม",quiet:"สนทนาเงียบ",
  reply:"ตอบแล้ว",takeover:"รับช่วง",opened:"เปิดเหตุ",transfer:"ส่งต่อ",close:"ปิดงาน",return_ai:"คืนให้ AI",
  pause:"พักเวลา",resume:"นับเวลาต่อ",approval_requested:"ขออนุมัติ",approve:"อนุมัติ",released:"คืนงาน",
  sla_reply_1:"เกินเวลาตอบ",sla_reply_2:"ยกระดับเวลาตอบ",sla_ack_1:"เกินเวลารับงาน",sla_ack_2:"ยกระดับการรับงาน",
};
function label(key:string,tr:Tr) { return tr(labels[key] ?? key,key.replaceAll("_"," ")); }

function settingCopy(key:keyof RulePatch,rule:Rule,tr:Tr) {
  switch (key) {
    case "first": return tr("แจ้งครั้งแรก","Notify")+" → "+label(rule.first,tr);
    case "backup": return tr("ยกระดับถึง","Escalate to")+" → "+label(rule.backup,tr);
    case "ack": return tr("รับงาน","Claim")+" → "+rule.ack+tr(" นาที"," min");
    case "reply": return tr("ตอบ","Reply")+" → "+rule.reply+tr(" นาที"," min");
    case "escalate": return tr("ยกระดับ","Escalate")+" → "+rule.escalate+tr(" นาที"," min");
    case "human": return tr("คำขอคุยกับคน","Human request words")+" → "+rule.human.join(", ");
    case "complaints": return tr("คำร้องเรียน","Complaint words")+" → "+rule.complaints.join(", ");
    case "high": return tr("เกณฑ์ยอดสูง","High order limits")+" → "+Object.entries(rule.high).map(([unit,limit])=>limit+" "+unit).join(", ");
  }
}


function RuleForm({rule:saved,template,staff,submit,tr}:{rule:Rule;template?:RuleTemplate;staff:Page["staff"];submit:Submit;tr:Tr}) {
  const {rule,changed} = applyRule(saved,template?.rule ?? {});
  const [warning,setWarning] = useState("");
  function save(e:FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const form = new FormData(e.currentTarget);
    const str = (key:string)=>String(form.get(key) ?? "").trim();
    const num = (key:string)=>Number(str(key));
    const list = (key:string)=>str(key).split(/[,\n]/).map(t=>t.trim()).filter(Boolean);
    const clock = (key:string)=>{const [h,m] = str(key).split(":").map(Number); return h*60+m;};
    const start = clock("start"), end = clock("end") || 1440;
    const weekdays = form.getAll("day").map(Number);
    if (!weekdays.length || start>=end || Math.max(num("ack"),num("reply"))>=num("escalate")) {
      setWarning(tr("ตรวจวันทำการ ช่วงเวลา และเวลายกระดับที่ต้องช้ากว่าทั้งสองกำหนด","Check days, hours and escalation after both deadlines."));
      return;
    }
    setWarning("");
    const high = Object.fromEntries(["THB","USD","EUR"].filter(k=>str(k)).map(k=>[k,str(k)]));
    void submit("/rule",{...rule,enabled:form.has("enabled"),count_ai:form.has("count_ai"),
      start,end,weekdays,timezone:str("timezone"),holidays:list("holidays"),ack:num("ack"),reply:num("reply"),
      escalate:num("escalate"),repeat:num("repeat")||null,quiet:num("quiet")||null,first:str("first"),
      backup:str("backup"),team:form.getAll("team").map(Number),human:list("human"),complaints:list("complaints"),
      vip:list("vip"),high},"PUT");
  }
  const hhmm = (minutes:number)=>new Date((minutes%1440)*60000).toISOString().slice(11,16);
  return <details open={template?true:undefined} className="rounded-lg border border-border p-3">
    <summary className="cursor-pointer font-medium">{tr("กฎเหตุการณ์และ SLA","Events and SLA")}</summary>
    {template && <div data-rule-template={template.id} className="mt-3 grid gap-1 rounded-lg bg-muted p-3 [overflow-wrap:anywhere]">
      <strong>{tr(template.name.th,template.name.en)}</strong>
      {changed.length ? <>
        <span>{tr("เติมให้แล้วแต่ยังไม่บันทึก มีผลกับทุกเหตุในช่องทางนี้","Filled in, not saved. Applies to every event in this channel.")}</span>
        <ul className="list-disc pl-5">{changed.map(key=><li key={key}>{settingCopy(key,rule,tr)}</li>)}</ul>
      </> : <span>{tr("กฎเดิมมีค่าที่ต้องใช้แล้ว","The current rule already has these settings.")}</span>}
      <span>{tr("ผู้รับแจ้งของช่องทาง","Channel recipients")} · {label(rule.first,tr)} → {label(rule.backup,tr)}</span>
      <span>{tr(template.setup.th,template.setup.en)}</span>
      {!rule.enabled && <span>{tr("ช่องทางนี้ยังปิดติดตามอยู่","Tracking is off for this channel.")}</span>}
    </div>}
    <form onSubmit={save} className="mt-3 grid min-w-0 gap-3">
      <label><input name="enabled" type="checkbox" defaultChecked={rule.enabled}/> {tr("เปิดติดตามช่องทางนี้","Enable tracking for this channel")}</label>
      <label><input name="count_ai" type="checkbox" defaultChecked={rule.count_ai}/> {tr("นับคำตอบ AI","Count AI replies")}</label>
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
        {(["ack","reply","escalate","repeat","quiet"] as const).map((field,i)=>
          <label key={field}>{tr(["รับงาน","ตอบ","ยกระดับ","เตือนซ้ำ","เงียบ"][i],["Claim","Reply","Escalate","Repeat","Quiet"][i])} ({tr("นาที","min")})
            <input className={control} type="number" name={field} defaultValue={rule[field]??""} min={1} max={43200} required={i<3}/>
          </label>)}
      </div>
      <div className="grid grid-cols-2 gap-2">
        {(["first","backup"] as const).map(key=><label key={key}>{key==="first"?tr("แจ้งครั้งแรก","Notify"):tr("ยกระดับถึง","Escalate to")}
          <select name={key} className={control} defaultValue={rule[key]}>
            {["team","manager","owner"].map(k=><option key={k} value={k}>{label(k,tr)}</option>)}
          </select>
        </label>)}
      </div>
      <details><summary>{tr("สมาชิกทีม · ว่าง = ทุกคนที่ตอบได้","Team · empty includes all responders")}</summary>
        <div className="flex flex-wrap gap-3">{staff.map(s=><label key={s.id}>
          <input type="checkbox" name="team" value={s.id} defaultChecked={rule.team.includes(s.id)}/> {s.name}</label>)}</div>
      </details>
      <details><summary>{tr("ปฏิทินทำการ","Business calendar")}</summary>
        <div className="grid gap-2 sm:grid-cols-2">
          <label>{tr("เขตเวลา","Time zone")}<input name="timezone" className={control} defaultValue={rule.timezone} required/></label>
          <label>{tr("วันหยุด (YYYY-MM-DD, …)","Holidays (YYYY-MM-DD, …)")}<input name="holidays" className={control} defaultValue={rule.holidays.join(", ")}/></label>
          <label>{tr("เริ่ม","Start")}<input name="start" className={control} type="time" defaultValue={hhmm(rule.start)} required/></label>
          <label>{tr("สิ้นสุด","End")}<input name="end" className={control} type="time" defaultValue={hhmm(rule.end)} required/></label>
        </div>
        <div className="mt-2 flex flex-wrap gap-3">{["Mon","Tue","Wed","Thu","Fri","Sat","Sun"].map((day,i)=>
          <label key={day}><input name="day" type="checkbox" defaultChecked={rule.weekdays.includes(i)} value={i}/> {tr(["จ","อ","พ","พฤ","ศ","ส","อา"][i],day)}</label>)}</div>
      </details>
      <details open={template?true:undefined}><summary>{tr("คำตรวจจับ · VIP · เกณฑ์ยอดสูง","Keywords · VIP · high orders")}</summary>
        {(["human","complaints","vip"] as const).map((key,i)=><label key={key}>
          {tr(["ขอคุยกับคน","ร้องเรียน","รหัสลูกค้า VIP"][i],["Human request","Complaint","VIP customer IDs"][i])} ({tr("คั่นด้วยจุลภาค","comma separated")})
          <input name={key} className={control} defaultValue={rule[key].join(", ")}/>
        </label>)}
        <div className="grid grid-cols-3 gap-2">{["THB","USD","EUR"].map(k=><label key={k}>{k}
          <input className={control} name={k} type="number" min="0.01" step="0.01" defaultValue={rule.high[k]}/></label>)}</div>
      </details>
      {warning && <p role="alert">{warning}</p>}
      <Button type="submit">{tr("บันทึกกฎ","Save rule")}</Button>
    </form>
  </details>;
}


function Task({row,page,tr,submit,manager}:{row:Incident;page:Page;tr:Tr;submit:Submit;manager:boolean}) {
  const [reason,setReason] = useState("");
  const [target,setTarget] = useState("");
  const [minutes,setMinutes] = useState("30");
  const name = (id:number|null)=>page.staff.find(s=>s.id===id)?.name ?? (id ? "#"+id : "");
  const time = (value:string)=>new Date(value+"Z").toLocaleString(undefined,{timeZone:row.timezone,timeZoneName:"short"});
  const mine = row.owner===page.me;
  const open = row.status!=="closed";
  const manage = open && (mine || (!row.owner && manager));
  const timers = Object.entries(row.timers).sort((a,b)=>a[1][0].localeCompare(b[1][0]));
  const dueLabel = timers.filter(([,value])=>value[0]===timers[0][1][0]).map(([key])=>
    key==="ack"?tr("รับงาน","Claim"):key==="reply"?tr("ตอบ","Reply"):label(key,tr)).join(" / ");
  async function act(action:string) {
    if (action==="return_ai" && !window.confirm(tr("คืนให้ AI จะปิดงานและหยุดตัวจับเวลาทั้งหมด ยืนยันไหม",
        "Return to AI, close this task and stop all timers?"))) return;
    const saved = await submit("/"+row.id,{revision:row.revision,action,reason,
      target:["assign","transfer"].includes(action) && target ? Number(target):null,minutes:action==="follow_up"?Number(minutes):30});
    if (saved) {
      setReason("");
      setTarget("");
      setMinutes("30");
    }
  }
  return <details data-incident={row.id} className="rounded-lg border border-border p-3 [overflow-wrap:anywhere]">
    <summary className="cursor-pointer">
      <strong className={row.priority==="high"?"text-danger":""}>#{row.id} · {row.kinds.filter(k=>k!=="conversation_started").map(k=>label(k,tr)).join(" · ")}</strong>
      <span className="block text-fg-2">{label(row.status,tr)} {name(row.owner??row.assigned)}
        {row.level>0 && " · L"+row.level}
        {row.paused_at ? " · "+label("pause",tr) : row.due_at && " · "+dueLabel+" · "+time(row.due_at)}
        {row.history.some(e=>e.failed) && <b className="text-danger"> · {tr("แจ้งไม่สำเร็จ","Alert failed")}</b>}
      </span>
    </summary>
    <div className="mt-2 grid min-w-0 gap-2">
      <div className="flex flex-wrap items-center gap-2">
        <a className="text-brand underline" href={row.href}>{tr("เปิดห้อง","Open room")} #{row.room}</a>
        {open && !row.owner && (!row.assigned || row.assigned===page.me) &&
          <Button onClick={()=>act("claim")}>{tr("รับงาน","Claim")}</Button>}
        {open && manager && row.status==="approval" && <Button onClick={()=>act("approve")}>{tr("อนุมัติงาน","Approve task")}</Button>}
      </div>
      <span>{tr("รับงาน","Claim")} · {row.acknowledged_at?time(row.acknowledged_at):"—"}<br/>
        {tr("ตอบครั้งแรก","First reply")} · {row.first_reply_at?time(row.first_reply_at):"—"}
        {open && row.awaiting_since && <strong> · {tr("รอตอบ","Awaiting reply")}</strong>}
      </span>
      {manage && <>
        <label>{tr("เหตุผล","Reason")}<input className={control} value={reason} maxLength={500} onChange={e=>setReason(e.target.value)}/></label>
        <div className="flex flex-wrap gap-2">
          {(["approval",row.paused_at?"resume":"pause","return_ai","close"]).map(action=>
            <Button key={action} size="sm" variant="outline" disabled={action!=="resume" && !reason.trim()}
              onClick={()=>act(action)}>{action==="approval"?tr("ขออนุมัติ","Request approval"):label(action,tr)}</Button>)}
        </div>
        <div className="flex flex-wrap items-end gap-2">
          <label className="min-w-0 flex-1">{tr("ผู้รับผิดชอบ","Assignee")}
            <select className={control} value={target} onChange={e=>setTarget(e.target.value)}>
              <option value="">{label("team",tr)}</option>
              {page.staff.filter(s=>s.assignable && s.id!==row.owner).map(s=><option key={s.id} value={s.id}>{s.name}</option>)}
            </select>
          </label>
          <Button variant="outline" disabled={mine && !target} onClick={()=>act(mine?"transfer":"assign")}>
            {mine?label("transfer",tr):tr("มอบหมาย","Assign")}</Button>
        </div>
        <div className="flex flex-wrap items-end gap-2">
          <label>{tr("อีกกี่นาที","Minutes")}<input className={control} type="number" min={1} max={43200}
            value={minutes} onChange={e=>setMinutes(e.target.value)}/></label>
          <Button variant="outline" onClick={()=>act("follow_up")}>{label("follow_up",tr)}</Button>
        </div>
      </>}
      <details><summary>{tr("ประวัติล่าสุด","Recent history")}</summary>
        <ol className="max-h-64 overflow-y-auto">{row.history.map((entry,i)=><li key={i} className="border-t border-border py-1">
          {time(entry.at)} · {label(entry.action,tr)} {name(entry.actor)} {entry.detail}
          {entry.target && " → "+label(entry.target,tr)} {entry.failed && tr("ไม่มีผู้รับ","No recipient")}
          {entry.mine && tr(" · ถึงคุณ"," · For you")}
        </li>)}</ol>
      </details>
    </div>
  </details>;
}

function Board({channel,template,onRuleSaved,tr,refresh}:{channel:Channel;template?:RuleTemplate;onRuleSaved:()=>void;tr:Tr;refresh:()=>void}) {
  const path = "/convoflow/workspaces/"+channel.workspace+"/incidents/"+channel.id;
  const [page,setPage] = useState<Page>();
  const [closed,setClosed] = useState(false);
  const [before,setBefore] = useState<number>();
  const [error,setError] = useState("");
  const [busy,setBusy] = useState(false);
  const [version,setVersion] = useState(0);
  const board = useRef<HTMLFieldSetElement>(null);
  const pendingFocus = useRef<{id:number;index:number}|null>(null);
  useEffect(()=>{
    const pending = pendingFocus.current;
    if (!page || !pending || page.items.some(row=>row.id===pending.id)) return;
    const next = page.items[Math.min(pending.index,page.items.length-1)];
    board.current?.querySelector<HTMLElement>(next?'[data-incident="'+next.id+'"] > summary':"button[data-refresh]")?.focus();
    pendingFocus.current = null;
  },[page]);
  const [notice,setNotice] = useState("");
  useEffect(()=>{
    let active = true;
    let timer:ReturnType<typeof setTimeout>;
    async function load() {
      try {
        const data = await workflowRequest(path+"?closed="+closed+(before?"&before="+before:"")) as Page;
        if (active) setPage(data);
      } catch(e) {
        if (active) { setPage(undefined); setError(String(e)); }
      } finally {
        if (active) timer = setTimeout(load,15000);
      }
    }
    void load();
    return ()=>{active=false; clearTimeout(timer);};
  },[path,closed,before,version]);
  async function submit(suffix:string,body:unknown,method="POST") {
    const action = (body as {action?:string}).action;
    setBusy(true); setError(""); setNotice("");
    try {
      const result = await workflowRequest(path+suffix,{method,body:JSON.stringify(body)});
      if (suffix==="/rule") {
        // The form remounts without the template, so it needs the saved rule now, not after the reload.
        setPage(current=>current && {...current,rule:result as Rule});
        onRuleSaved();
      }
      const index = page?.items.findIndex(item=>suffix==="/"+item.id) ?? -1;
      const closing = action==="close" || action==="return_ai";
      if (closing && page && index>=0) pendingFocus.current = {id:page.items[index].id,index};
      setNotice(closing?tr("ปิดงานแล้ว","Task closed"):tr("บันทึกแล้ว","Saved"));
      setVersion(v=>v+1);
      refresh();
      return true;
    } catch(e) {setError(e instanceof Error?e.message:String(e)); return false;}
    finally {setBusy(false);}
  }
  return <fieldset ref={board} disabled={busy} className="grid min-w-0 gap-3">
    {error && <div role="alert" className="text-danger">{error}</div>}
    {notice && <div role="status">{notice}</div>}
    {page?.rule && <RuleForm key={page.rule.revision+(template?.id??"")} rule={page.rule} template={template} staff={page.staff} submit={submit} tr={tr}/>}
    {page && !page.enabled && <p>{tr("ปิดการรับเหตุและเตือน SLA","Event intake and SLA alerts disabled")}</p>}
    {page?.failed.map(id=><div key={id} role="alert">{tr("ประมวลผลไม่สำเร็จ","Processing failed")} #{id}{" "}
      {page.rule && <Button onClick={()=>submit("/signals/"+id+"/retry",{})}>{tr("ลองใหม่","Retry")}</Button>}</div>)}
    <div className="flex flex-wrap items-center gap-2">
      <label><input type="checkbox" checked={closed} onChange={e=>{setClosed(e.target.checked);setBefore(undefined);setPage(undefined);}}/> {tr("ดูงานที่ปิดแล้ว","Closed tasks")}</label>
      <Button data-refresh="true" variant="outline" size="sm" onClick={()=>{setBefore(undefined);setVersion(v=>v+1);setError("");refresh();}}>
        <RefreshCw/>{tr("โหลดล่าสุด","Refresh")}</Button>
    </div>
    {page && !page.items.length && <p>{tr("ไม่มีงานในหน้านี้","No tasks on this page")}</p>}
    {page?.items.map(row=><Task key={row.id} row={row} page={page} submit={submit} manager={channel.role!=="operator"} tr={tr}/>)}
    {page?.before && <Button onClick={()=>{setBefore(page.before!);setPage(undefined);}}>{tr("หน้าถัดไป","Next page")}</Button>}
  </fieldset>;
}

export function IncidentQueue({workspace,template,channelId,onClosed,tr}:{
  workspace?:number;template?:RuleTemplate;channelId?:number|null;onClosed?:()=>void;tr:Tr;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [channels,setChannels] = useState<Channel[]>([]);
  const [id,setId] = useState(0);
  const [open,setOpen] = useState(false);
  // A saved rule is the owner's own. The template fills each channel once.
  const [filled,setFilled] = useState<number[]>([]);
  const [version,setVersion] = useState(0);
  const [error,setError] = useState("");
  useEffect(()=>{
    let active = true;
    let timer:ReturnType<typeof setTimeout>;
    async function load() {
      try {
        const data = await workflowRequest("/convoflow/incident-channels"+(workspace?"?workspace_id="+workspace:"")) as Channel[];
        if (active) {setChannels(data);setError("");}
      } catch(e) {
        if (active) {setError(String(e));setChannels([]);}
      } finally { if (active) timer=setTimeout(load,30000); }
    }
    void load();
    return ()=>{active=false;clearTimeout(timer);};
  },[workspace,version]);
  useEffect(()=>{
    if (!template || dialog.current?.open) return;
    setId(channelId ?? 0);
    setFilled([]);
    setOpen(true);
    dialog.current?.showModal();
  },[template,channelId]);
  // A template never picks the channel it would change when there is more than one.
  const channel = channels.find(c=>c.id===id) ?? (template && channels.length>1 ? undefined : channels[0]);
  const title = tr("คิวเหตุและ SLA","Incidents and SLA");
  return <>
    <Button variant="outline" onClick={()=>{setOpen(true);dialog.current?.showModal();}}>
      <Bell/>{title} · {error?"—":channels.reduce((sum,c)=>sum+c.count,0)}
    </Button>
    <dialog ref={dialog} aria-label={title} onClose={()=>{setOpen(false);onClosed?.();}}
      className="m-auto max-h-[90dvh] w-[min(38rem,94vw)] overflow-y-auto rounded-xl bg-surface p-4 text-sm text-fg backdrop:bg-black/40">
      <div className="mb-3 flex items-center justify-between">
        <h2 className="font-semibold">{title}</h2>
        <Button size="iconSmall" variant="ghost" aria-label={tr("ปิด","Close")} title={tr("ปิด","Close")} onClick={()=>dialog.current?.close()}><X/></Button>
      </div>
      {error && <div role="alert">{error}</div>}
      {open && (channels.length ? <>
        <label>{tr("ช่องทาง","Channel")}
          <select className={control+" mb-3"} value={channel?.id ?? ""} onChange={e=>setId(Number(e.target.value))}>
            {!channel && <option value="" disabled>{tr("เลือกช่องทางที่จะใช้ Template","Choose a channel for this template")}</option>}
            {channels.map(c=><option key={c.id} value={c.id}>{c.workspace_name} · {c.kind} · {c.name} ({c.count})</option>)}
          </select>
        </label>
        {channel && <Board key={channel.id} channel={channel} template={filled.includes(channel.id)?undefined:template}
          onRuleSaved={()=>setFilled(ids=>[...ids,channel.id])} tr={tr} refresh={()=>setVersion(v=>v+1)}/>}
      </> : <p>{tr("ไม่มีช่องทางที่เข้าถึงได้","No accessible channels")}</p>)}
    </dialog>
  </>;
}
