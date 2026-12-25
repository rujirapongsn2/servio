#!/usr/bin/env bash
# Run from repo root with frontend dependencies, uv, Docker and Playwright Chromium installed.
set -e
db=$(docker run --pull=never -d --rm --tmpfs /var/lib/postgresql/data:rw,size=1g -p 127.0.0.1::5432 -e POSTGRES_PASSWORD=fixtureonly -e POSTGRES_DB=servio_test postgres:15)
trap 'docker stop "$db" >/dev/null' EXIT
port=$(docker port "$db" 5432/tcp | cut -d: -f2)
for i in {1..30}; do if docker exec "$db" pg_isready -h 127.0.0.1 -U postgres >/dev/null; then break; fi; sleep 1; done
cd server
export DATABASE_URL="postgresql://postgres:fixtureonly@127.0.0.1:$port/servio_test" DATABASE_AUTO_INIT=false OPENAI_API_KEY=fixture-only
export CONVOHUB_TEST_DATABASE_URL="$DATABASE_URL"
export CONVOFLOW_SIMULATION_WORKSPACE=11
set -o pipefail
ui=$(mktemp -d "${TMPDIR:-/tmp}/servio26-browser.XXXXXX")
echo "$ui"
trap 'docker stop "$db" >/dev/null; python3 -c "import shutil,sys; shutil.rmtree(sys.argv[1])" "$ui"' EXIT
export UITMP="$ui"
cat >"$ui/harness.py" <<'PY'
import os, uvicorn, pytest, subprocess, threading, time
from tests.test_convoflow import client
from tests.test_convoflow_sources import shop
from app import source_selection
patch = pytest.MonkeyPatch()
gen = client.__wrapped__(patch)
api, actor, factory = shop.__wrapped__(next(gen),patch)
patch.setattr(source_selection, "get_db", factory)
import sys
from tests.test_convoflow import CLOCK
from app import convosight
for key, module in list(sys.modules.items()):
    if key.startswith('app.') and hasattr(module,'get_db'):
        patch.setattr(module,'get_db',factory)
patch.setattr(convosight,'utc_now',lambda:CLOCK)
import json, hmac
from datetime import timezone
from app import convohub_whatsapp as wa
patch.setenv("JWT_SECRET_KEY", "test-only-browser-secret-" * 3)
with factory() as db:
    db.get(wa.WhatsAppAccount, 1).credentials = wa.seal({"app_secrets":["fixture"], "access_token":"test", "verify_token":"test"})
    from sqlalchemy import text
    db.execute(text("SELECT setval(pg_get_serial_sequence(:table,'id'), 50)"), {"table":wa.WhatsAppMessage.__tablename__})
value = {"metadata":{"phone_number_id":"PHONE_5"}, "messages":[{
    "id":"wamid.smoke", "timestamp":str(int(CLOCK.replace(tzinfo=timezone.utc).timestamp())-60),
    "type":"text", "from":"15550001", "text":{"body":"confirm smoke-order REF42 A 8 x 1000 THB"}}]}
raw = json.dumps({"object":"whatsapp_business_account","entry":[{"id":"WABA_A","changes":[
    {"field":"messages","value":value}]}]}).encode()
signature = "sha256=" + hmac.digest(b"fixture", raw, "sha256").hex()
for key in ("messages","duplicate_messages"):
    assert wa.persist_webhook(1,raw,signature)[0][key] == 1
from tests.test_convoflow_sources import flow, DATASET, WORKFLOWS
from app import convoflow_business as business
async def fake_extract(task, instruction, texts, model):
    assert task == "order" and len(texts) == 1
    if instruction == "unclear":
        return json.dumps({"status":"uncertain","evidence":[1]})
    return json.dumps({"status":"valid","evidence":[1],"data":{"reference":"REF42","intent":"confirm",
                       "currency":"THB","items":[{"sku":"A","quantity":8,"unit_price":"1000"}]}})
patch.setattr(business, "propose", fake_extract)
proposal=flow({"kind":"accounts","channel_ids":[5]},channel=5,words=["smoke-order"],
              extra=[{"id":"ex","kind":"extract"}],edges=[{"source":"keyword","target":"ex"}])
proposal["name"]="Order review"
for i,n in enumerate(proposal["definition"]["nodes"]):
    n["x"]=210*i
created = api.post(WORKFLOWS,json=proposal)
assert created.status_code == 201
unclear=json.loads(json.dumps(proposal))
unclear["name"]="Order entry"
next(n for n in unclear["definition"]["nodes"] if n["id"]=="ex")["instruction"]="unclear"
manual=api.post(WORKFLOWS,json=unclear)
assert manual.status_code==201
for _ in range(2):
    assert api.post(f"{WORKFLOWS}/{manual.json()['id']}/runs",json={"revision":1}).status_code==201
from app import convoflow
with patch.context() as budget:
    budget.setattr(convoflow, "DECISION_CALL_LIMIT", 0)
    for _ in range(2):
        deferred = api.post(f"{WORKFLOWS}/{created.json()['id']}/runs",json={"revision":1})
        assert deferred.status_code == 201 and deferred.json()["logic"][0]["proposals"][0]["deferred"]
sales=flow({"kind":"accounts","channel_ids":[5]},channel=5,words=[],
           extra=[{"id":"sales","kind":"table","group_by":"sku","metric":"sum","field":"order_amount"}],
           edges=[{"source":"keyword","target":"sales"}])
sales["name"]="Net sales"
sales["definition"]["nodes"][2].update(period="custom",start="2026-11-26T00:00:00Z",end="2026-11-27T00:00:00Z")
for i,n in enumerate(sales["definition"]["nodes"]):
    n["x"]=210*i
assert api.post(WORKFLOWS,json=sales).status_code==201
catalog=api.get("/api/admin/convoflow/simulation-destinations?workspace_id=11&channel_id=1").json()
targets=[{"id":d["id"], "version":d["version"]} for d in catalog if d["id"] in ("line_text","wa_text","webhook")]
assert len(targets)==3
for width in (390,1366):
    body=flow({"kind":"accounts","channel_ids":[1,5]},extra=[{**DATASET,"scope":"conversation"}],edges=[{"source":"keyword","target":"both"}])
    for i,n in enumerate(body["definition"]["nodes"]):
        n["x"]=230*i
    body["name"]="Report "+str(width)
    saved=api.post(WORKFLOWS,json=body)
    assert saved.status_code==201,saved.text
    report = flow({"kind":"workspace","membership":"include_new"}, words=[],
                  extra=[{"kind":"split","id":"split"}, {"kind":"table","id":"table"}],
                  edges=[{"source":"keyword","target":"split"},{"source":"split","target":"table","branch":"customer"}])
    report["definition"]["nodes"].append({"id":"out","kind":"action","simulation":targets,"y":0})
    report["definition"]["edges"].append({"source":"table","target":"out","branch":"success"})
    report["definition"]["nodes"].append({"id":"files","kind":"artifacts","formats":["pdf","xlsx","md","html","docx"],"y":160})
    report["definition"]["edges"].append({"source":"table","target":"files","branch":"artifacts"})
    report["name"]="Counts "+str(width)
    report["definition"]["nodes"][2]["period"]="yesterday"
    for i,node in enumerate(report["definition"]["nodes"]):
        node["x"]=210*i
    response = api.post(WORKFLOWS,json=report)
    assert response.status_code==201,response.text
from app.convoflow_action import WorkspaceDestination, version
from app.orm_models import Tool
from tests.test_convoflow_action import integration
with factory() as db:
    for key, name in ((31, "Sales desk"), (32, "Support desk"), (33, "Back office")):
        db.add(Tool(id=key, name=name, type="custom_api", visibility="global", created_by_admin_id=1,
                    config={**integration(), "endpoint": f"https://integration.invalid/{key}"}))
    db.flush()
    desks = {key: version(db.get(Tool, key)) for key in (31, 32)}
    db.add_all([WorkspaceDestination(workspace_id=11, channel_id=1, tool_id=key, tool_version=v, recipient="ทีมขาย") for key, v in desks.items()])
sent = {}
async def fake_send(config, arguments, key):
    sent[key] = sent.get(key, 0) + 1
    return "unconfirmed" if config["endpoint"].endswith("/31") and sent[key] == 1 else "accepted"
patch.setattr(convoflow, "send_report", fake_send)
for width in (390,1366):
    alert = flow({"kind":"accounts","channel_ids":[1]}, extra=[DATASET, *(
        {"id":f"desk{key}","kind":"action","integration_id":key,"integration_version":v,"message":"แจ้งทีม"} for key, v in desks.items())],
        edges=[{"source":"keyword","target":"both"}, *({"source":"both","target":f"desk{key}","branch":"true"} for key in desks)])
    alert["definition"]["nodes"][4]["conditions"] = {"operator":"all","rules":[{"kind":"count","minimum":1}]}
    for i,node in enumerate(alert["definition"]["nodes"]):
        node.update(x=210*min(i,5), y=160*(i==6))
    alert["name"]="Alerts "+str(width)
    response = api.post(WORKFLOWS,json=alert)
    assert response.status_code==201,response.text
from app import convoflow_incidents
incident_path = "/api/admin/convoflow/workspaces/11/incidents/1"
assert api.put(incident_path+"/rule",json={"enabled":True}).status_code == 200
for room, source in [(11, 5), (12, 9)]:
    assert api.post(incident_path+"/signals",json={"room":room,"message":source,"kind":"complaint"}).status_code == 200
convoflow_incidents.dispatch(factory, CLOCK)
app = uvicorn.Server(uvicorn.Config(api.app,host="127.0.0.1", port=38126, log_level="warning"))
thread=threading.Thread(target=app.run,daemon=True)
thread.start()
try:
    for _ in range(80):
        if app.started:break
        time.sleep(.1)
    assert app.started
    subprocess.run(["node","ui.cjs"],cwd=os.environ["UITMP"],check=True,timeout=210)
finally:
    app.should_exit=True
    thread.join(5)
    gen.close()
    patch.undo()
PY
(cd ../frontend && cp -R src public *.json *.mjs next.config.ts next-env.d.ts "$ui/" && ln -s "$PWD/node_modules" "$ui/node_modules")
mkdir "$ui/src/app/sight" "$ui/src/app/flow"
echo 'export {default} from "../admin/convoflow/page";' >"$ui/src/app/flow/page.tsx"
python3 - "$ui/src/app/admin/convoflow/page.tsx" <<'PY'
from pathlib import Path
import sys
page = Path(sys.argv[1])
page.write_text(page.read_text().replace('import { useAdminLocale } from "@/lib/admin-locale";',
                                         'const useAdminLocale = () => ({locale:"th"});'))
PY
echo 'export {default} from "../admin/analytics/page";' >"$ui/src/app/sight/page.tsx"
echo '"use client"; import {UnifiedInbox} from "./admin/convohub/UnifiedInbox"; export default function Inbox(){return <UnifiedInbox thai locale="th" openAttachments={()=>{}} renderChat={room=><span>{room.key}</span>}/>;}' >"$ui/src/app/page.tsx"
echo 'import {AdminLocaleProvider} from "@/lib/admin-locale"; export default function Layout({children}:{children:React.ReactNode}){return <AdminLocaleProvider>{children}</AdminLocaleProvider>}' >"$ui/src/app/sight/layout.tsx"
cat >"$ui/ui.cjs" <<'JS'
const { chromium }=require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const assert=require('node:assert/strict');
const server=require('child_process').spawn('./node_modules/.bin/next',['dev','-H','127.0.0.1','-p','3117'],{stdio:'inherit',env:{...process.env,NEXT_TELEMETRY_DISABLED:'1'}});
const url='http://127.0.0.1:3117';
(async()=>{
let browser;
try {
 for(let i=0;i<60;i++){try{if((await fetch(url)).ok)break}catch{}await new Promise(r=>setTimeout(r,500))}
 browser=await chromium.launch({headless:true,executablePath:process.env.CHROMIUM_PATH});
 for(const width of [390,1366]){
 const page=await browser.newPage({viewport:{width,height:844}});
 page.setDefaultTimeout(15000);
 page.on('pageerror',err=>console.error(err.message));
 await page.route('**/*',route=>new URL(route.request().url()).origin===url ? route.continue() : route.abort());
 await page.route('**/api/admin/**',async route=>{
  const dest=new URL(route.request().url());
  const res=await route.fetch({url:"http://127.0.0.1:38126"+dest.pathname+dest.search});
  if(res.status()>=400)console.log(dest.pathname,res.status());
  await route.fulfill({response:res});
 });
 try{
 await page.route('**/avatar',r=>r.fulfill({status:204}));
 await page.addInitScript(()=>localStorage.setItem("isWorkspaceOnly","1"));
 await page.goto(url+'/');
 await page.getByText(/Wan/).first().waitFor();
 await page.getByText(/smoke-order/).first().waitFor();
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth-innerWidth),0);
 console.log('UI PASS',width,'Inbox');
 const report=page.waitForResponse(r=>r.url().includes('/11/convosight?'));
 await page.goto(url+'/sight?workspace=11');
 const data=await (await report).json();
 assert.deepEqual(data.breakdown.map(r=>[r.id,r.incoming,r.ai]).sort(),[[1,4,0],[5,3,1],[6,1,0]]);
 console.log('UI PASS',width,JSON.stringify(data.breakdown.map(r=>[r.id,r.incoming,r.ai])));
 await page.getByText(/WA Sales/).last().waitFor();
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth-innerWidth),0);
 console.log('UI PASS',width,'Analytics');
 await page.goto(url+'/flow?workspace=11');
 await page.getByText('Report '+width,{exact:false}).first().click();
 await page.locator('.react-flow__node[data-id="window"]').click();
 const preview=page.waitForResponse(r=>r.url().includes('/windows/preview')&&r.request().postData().includes("yesterday"));
 await page.getByLabel('ช่วงข้อมูล').selectOption('yesterday');
 const bounds=await (await preview).json();assert.ok(bounds.end.startsWith('2026-11-25T17:00'));
 await page.getByText(/ไม่รวมเวลาสิ้นสุด/).first().waitFor();
 await page.locator('.react-flow__node[data-id="both"]').click();
 const scope=page.getByLabel('ประเมินแยกตาม');
 assert.equal(await scope.inputValue(),'conversation');
 await scope.selectOption('dataset');
 const result=page.waitForResponse(r=>r.url().includes('/workflows/')&&r.request().method()==='PUT');
 await page.getByRole('button',{name:'บันทึกฉบับร่าง'}).click();
 const saved=await (await result).json();
 assert.equal(saved.definition.nodes.find(n=>n.kind==="condition").scope,"dataset");
 assert.equal(saved.definition.nodes.find(n=>n.kind==="window").period,"yesterday");
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth-innerWidth),0);
 console.log('UI PASS',width,'scope, calendar, save');
 await page.goto(url+'/flow?workspace=11');
 await page.getByText('Counts '+width,{exact:false}).first().click();
 await page.locator('.react-flow__node[data-id="files"]').click();
 await page.getByRole('checkbox',{name:'CSV',exact:true}).check();
 await page.getByLabel('แม่แบบรายงาน').selectOption('executive');
 await page.getByRole('checkbox',{name:'โลโก้ Servio'}).check();
 await page.getByText('หัวและท้ายรายงาน',{exact:true}).click();
 await page.getByLabel('หัวรายงาน',{exact:true}).fill('ทีมขาย · {workflow}');
 await page.getByLabel('ท้ายรายงาน',{exact:true}).fill('v{revision}');
 await page.locator('summary').filter({hasText:'แม่แบบของ Workspace'}).click();
 await page.getByLabel('ชื่อแม่แบบ').fill('ผู้บริหาร '+width);
 await page.getByRole('button',{name:'บันทึกเป็นแม่แบบ'}).click();
 await page.getByText('บันทึกแม่แบบแล้ว').waitFor();
 await page.getByLabel('หัวรายงาน',{exact:true}).fill('ลบทิ้ง');
 await page.getByRole('button',{name:'ใช้แม่แบบ ผู้บริหาร '+width}).click();
 assert.equal(await page.getByLabel('หัวรายงาน',{exact:true}).inputValue(),'ทีมขาย · {workflow}');
 console.log('UI PASS',width,'Workspace template');
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth-innerWidth),0);
 await page.locator('.react-flow__node[data-id="out"]').click();
 const email=page.getByRole('checkbox',{name:/Email · HTML/});
 await email.check();
 assert.equal(await page.getByRole('checkbox',{name:/LINE · Text/}).isChecked(),true);
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth-innerWidth),0);
 const saveTargets=page.waitForResponse(r=>r.url().includes('/workflows/')&&r.request().method()==='PUT');
 await page.getByRole('button',{name:'บันทึกฉบับร่าง'}).click();
 const targetFlow=await (await saveTargets).json();
 assert.equal(targetFlow.definition.nodes.find(n=>n.id==="out").simulation.length,4);
 const exported=targetFlow.definition.nodes.find(n=>n.id==="files");
 assert.equal(exported.template.layout,"executive");
 assert.equal(exported.template.header,"ทีมขาย · {workflow}");
 assert.equal(exported.formats.length,6);
 await page.locator('.react-flow__node[data-id="table"]').click();
 assert.equal(await page.getByLabel('จัดกลุ่มตาม').inputValue(),'channel');
 await page.getByRole('button',{name:'รันตอนนี้',exact:true}).click();
 await page.locator('.react-flow__node[data-id="table"] [data-run-status="succeeded"]').waitFor();
 await page.getByRole('button',{name:'ผลรัน',exact:true}).click();
 const counts=page.locator('table').filter({hasText:'distinct (conversation)'});
 await counts.waitFor();
 assert.deepEqual(await counts.locator('tbody tr td:first-child').allTextContents(),['line:1','whatsapp:5']);
 assert.deepEqual(await counts.locator('tbody tr td:nth-child(2)').allTextContents(),['1','1']);
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth-innerWidth),0);
 console.log('UI PASS',width,'yesterday table');
 assert.equal(await page.getByRole('button',{name:/ดาวน์โหลด (CSV|XLSX|DOCX|MD|HTML|PDF)$/}).count(),6);
 const downloaded=page.waitForEvent('download');
 await page.getByRole('button',{name:'ดาวน์โหลด CSV'}).click();
 const csvFile=await downloaded;
 const text=require('node:fs').readFileSync(await csvFile.path(),'utf8');
 assert.ok(text.includes('"line:1","1"') && text.includes('"whatsapp:5","1"'));
 console.log('UI PASS',width,'executive template and CSV download');
 const simulate=page.getByRole('button',{name:'จำลองการส่ง',exact:true});
 await simulate.click();
 const results=page.locator('fieldset').filter({has:page.locator('legend').filter({hasText:'ไม่มีการส่งจริง'})}).last();
 await results.getByText('ติดข้อจำกัด · ส่ง 0',{exact:true}).waitFor();
 await results.getByRole('button',{name:'ลองใหม่เฉพาะที่ส่งได้'}).click();
 await results.getByText('รับคำขอแล้ว · ส่ง 2',{exact:true}).waitFor();
 await results.getByRole('button',{name:'ตรวจผลเดิม'}).click();
 await results.getByRole('button',{name:'ตรวจผลเดิม'}).waitFor({state:'hidden'});
 assert.equal(await results.getByText('รับคำขอแล้ว · ส่ง 1',{exact:true}).count(),2);
 assert.equal(await results.evaluate(el=>el.scrollWidth<=el.clientWidth),true);
 assert.equal(await page.getByRole('button',{name:'ยืนยันส่ง'}).count(),0);
 console.log('UI PASS',width,'simulation, retry and reconcile');
 await page.goto(url+'/flow?workspace=11&history='+targetFlow.id);
 await page.getByRole('button',{name:'ดาวน์โหลด CSV'}).waitFor();
 assert.equal(await page.getByRole('button',{name:'ผลรัน',exact:true}).getAttribute('aria-pressed'),'true');
 await results.getByText('รับคำขอแล้ว · ส่ง 2',{exact:true}).waitFor();
 assert.equal(await simulate.count(),0);
 assert.equal(await results.getByRole('button').count(),0);
 console.log('UI PASS',width,'simulation history after reload');
 await page.goto(url+'/flow?workspace=11');
 await page.getByText('Alerts '+width,{exact:false}).first().click();
 await page.locator('.react-flow__node[data-id="both"]').click();
 const branch=page.locator('details').filter({has:page.locator('button[aria-label^="เลิกส่งไปยัง"]')}).last();
 await branch.locator('summary').first().click();
 await branch.getByRole('button',{name:/^เลิกส่งไปยัง/}).last().click();
 await branch.getByLabel(/^เพิ่มปลายทางของ/).selectOption({index:1});
 assert.equal(await branch.getByRole('button',{name:/^เลิกส่งไปยัง/}).count(),2);
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth-innerWidth),0);
 if(process.env.SMOKE_SHOTS)await page.screenshot({path:`${process.env.SMOKE_SHOTS}/routes-${width}.png`});
 await page.locator('.react-flow__node[data-id="desk31"]').click();
 await page.getByLabel(/^ข้อความแจ้งเตือน/).fill('ลูกค้ารอคำตอบ');
 await page.getByRole('button',{name:'บันทึกฉบับร่าง'}).click();
 await page.getByText('บันทึกฉบับร่างแล้ว').waitFor();
 await page.getByRole('button',{name:'รันตอนนี้',exact:true}).click();
 await page.locator('.react-flow__node[data-id="desk31"] [data-run-status]').or(page.locator('.react-flow__node[data-id="desk31"]').getByText('ตัวอย่าง')).first().waitFor();
 await page.getByRole('button',{name:'ผลรัน',exact:true}).click();
 for(let i=0;i<2;i++){
  await page.getByRole('button',{name:'ส่งรายงาน…'}).first().click();
  await page.getByRole('button',{name:'ยืนยันส่ง'}).waitFor();
  await page.getByText('ทีมขาย',{exact:true}).waitFor();
  await page.getByText(/POST https:\/\/integration\.invalid\/3[12]/).waitFor();
  await page.locator('summary').filter({hasText:'คำขอที่ปกปิดข้อมูล'}).click();
  await page.locator('pre').filter({hasText:/"report": "(ลูกค้ารอคำตอบ|แจ้งทีม)/}).waitFor();
  assert.equal(await page.getByText('fixture-only').count(),0);
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth-innerWidth),0);
  if(process.env.SMOKE_SHOTS&&!i)await page.screenshot({path:`${process.env.SMOKE_SHOTS}/review-${width}.png`});
  await page.getByRole('button',{name:'ยืนยันส่ง'}).click();
  await page.getByRole('button',{name:'ยืนยันส่ง'}).waitFor({state:'hidden'});
 }
 await page.getByText(/^Support desk · ปลายทางรับคำขอแล้ว/).waitFor();
 if(process.env.SMOKE_SHOTS)await page.screenshot({path:`${process.env.SMOKE_SHOTS}/delivery-${width}.png`,fullPage:true});
 await page.getByRole('button',{name:'ไม่ได้รับ',exact:true}).click();
 await page.getByRole('button',{name:'ลองส่งปลายทางนี้อีกครั้ง'}).click();
 await page.getByRole('button',{name:'ยืนยันส่ง'}).click();
 await page.getByText(/^Sales desk · ปลายทางรับคำขอแล้ว/).waitFor();
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth-innerWidth),0);
 console.log('UI PASS',width,'alert to two destinations, check and retry one');
 await page.locator('summary').filter({has:page.locator('svg.lucide-calendar-clock')}).click();
 await page.getByRole('checkbox',{name:'เปิดตารางเวลา'}).check();
 await page.getByRole('checkbox',{name:/^ส่งรายงาน/}).check();
 await page.getByRole('button',{name:'ตรวจผู้รับและบันทึก…'}).click();
 const review=page.getByRole('region',{name:'ตรวจก่อนส่งจริง'});
 await review.waitFor();
 assert.equal(await review.getByText('ทีมขาย',{exact:true}).count(),2);
 assert.equal(await review.evaluate(el=>el.scrollWidth<=el.clientWidth),true);
 if(process.env.SMOKE_SHOTS)await page.screenshot({path:`${process.env.SMOKE_SHOTS}/schedule-${width}.png`});
 const scheduled=page.waitForResponse(r=>r.url().endsWith('/schedule')&&r.request().method()==='PUT');
 await review.getByRole('button',{name:'ยืนยันและบันทึกตาราง'}).click();
 assert.equal((await scheduled).status(),200);
 await review.waitFor({state:'hidden'});
 console.log('UI PASS',width,'schedule review');
 await page.goto(url+'/flow?workspace=11');
 await page.locator('summary').filter({hasText:'ปลายทางรายงาน'}).click();
 const office=page.getByRole('listitem').filter({hasText:'Back office'});
 await office.getByRole('button',{name:'ตรวจและอนุมัติ'}).click();
 const approve=office.getByRole('button',{name:'อนุมัติปลายทาง'});
 assert.equal(await approve.isDisabled(),true);
 await office.getByLabel('ใครได้รับรายงานที่ปลายทางนี้').fill('บัญชี');
 assert.equal(await approve.isDisabled(),true);
 await office.getByRole('checkbox').check();
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth-innerWidth),0);
 if(process.env.SMOKE_SHOTS)await page.screenshot({path:`${process.env.SMOKE_SHOTS}/approve-${width}.png`,fullPage:true});
 await approve.click();
 await office.getByText(/ผู้รับ บัญชี/).waitFor();
 await office.getByRole('button').first().click();
 await office.getByRole('button',{name:'ตรวจและอนุมัติ'}).waitFor();
 console.log('UI PASS',width,'approve and revoke a named recipient');
 await page.goto(url+'/flow?workspace=11');
 await page.getByRole('button',{name:/คิวเหตุและ SLA/}).click();
 const queue = page.getByRole('dialog',{name:'คิวเหตุและ SLA'});
 await queue.getByText('กฎเหตุการณ์และ SLA').click();
 await queue.getByText('ปฏิทินทำการ',{exact:true}).click();
 await queue.getByText(/คำตรวจจับ/).click();
 assert.equal(await queue.evaluate(el=>el.scrollWidth<=el.clientWidth),true);
 await queue.getByRole('button',{name:'บันทึกกฎ',exact:true}).click();
 await queue.getByText('บันทึกแล้ว',{exact:true}).waitFor();
 await queue.locator('summary').filter({hasText:'ร้องเรียน'}).first().click();
 await queue.getByRole('button',{name:'รับงาน',exact:true}).click();
 await queue.locator('summary').filter({hasText:'รับแล้ว'}).first().waitFor();
 const reason = queue.locator('details[open] > div > label').filter({hasText:'เหตุผล'}).locator('input');
 const closeTask = queue.getByRole('button',{name:'ปิดงาน',exact:true});
 await reason.fill('Fixture hold');
 await page.route(/\/incidents\/1\/\d+$/,route=>route.fulfill({
   status:409,json:{detail:'Fixture conflict'}
 }),{times:1});
 await queue.getByRole('button',{name:'พักเวลา',exact:true}).click();
 await queue.getByRole('alert').first().waitFor();
 assert.equal(await reason.inputValue(),'Fixture hold');
 await queue.getByRole('button',{name:'พักเวลา',exact:true}).click();
 await queue.getByRole('button',{name:'นับเวลาต่อ',exact:true}).waitFor();
 assert.equal(await reason.inputValue(),'');
 assert.equal(await closeTask.isDisabled(),true);
 await reason.fill('Fixture done');
 const confirmAI = page.waitForEvent('dialog').then(async d=>{
   const message = d.message();
   await d.dismiss();
   assert.match(message,/ปิดงาน.*หยุด/);
 });
 await queue.getByRole('button',{name:'คืนให้ AI',exact:true}).click();
 await confirmAI;
 assert.equal(await reason.inputValue(),'Fixture done');
 assert.equal(await queue.evaluate(el=>el.scrollWidth<=el.clientWidth),true);
 await queue.getByRole('button',{name:'ปิดงาน',exact:true}).click();
 await queue.locator('summary').filter({hasText:'รับแล้ว'}).first().waitFor({state:'hidden'});
 await queue.getByRole('status').filter({hasText:'ปิดงานแล้ว'}).waitFor();
 await page.waitForFunction(()=>document.activeElement.matches('[data-incident] > summary,button[data-refresh]'));
 await page.keyboard.press('Escape');
 console.log('UI PASS',width,'incident rule, claim, pause, cancel AI, close and focus');
 await page.getByText('Order review',{exact:false}).first().click();
 await page.locator('.react-flow__node[data-id="ex"]').click();
 assert.equal(await page.getByLabel('ประเภทข้อมูล').inputValue(),'order');
 await page.getByRole('button',{name:'รันตอนนี้',exact:true}).click();
 await page.locator('.react-flow__node[data-id="ex"] [data-run-status="succeeded"]').waitFor();
 await page.getByRole('button',{name:'ผลรัน',exact:true}).click();
 await page.goto(url+'/flow?workspace=11');
 await page.getByText('คิวตรวจข้อมูลธุรกิจ',{exact:true}).click();
 await page.locator('summary').filter({hasText:'Order review · #'}).first().click();
 await page.getByRole('button',{name:'ตรวจหลักฐานและประวัติ'}).click();
 const pending=page.locator('details[data-review] > summary');
 const count=await pending.count();
 await page.getByLabel('เหตุผลการตรวจ').fill('Fixture follow up');
 await page.getByRole('button',{name:'ขอข้อมูลเพิ่ม (ภายใน)',exact:true}).click();
 await pending.filter({hasText:'รอข้อมูลเพิ่ม'}).first().waitFor();
 await page.getByLabel('เหตุผลการตรวจ').fill('Fixture decision');
 await page.getByRole('button',{name:width===390?'ยืนยันข้อมูล':'ปฏิเสธ',exact:true}).click();
 await page.waitForFunction(n=>document.querySelectorAll('details[data-review] > summary').length===n-1,count);
 await page.waitForFunction(()=>document.activeElement.matches('details[data-review] > summary') || document.activeElement.innerText==='โหลดล่าสุด');
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth-innerWidth),0);
 await pending.filter({hasText:'รอวิเคราะห์'}).first().click();
 await page.getByRole('button',{name:'ตรวจหลักฐานและประวัติ'}).click();
 await page.getByRole('button',{name:'ให้ AI วิเคราะห์กลุ่มนี้'}).click();
 await page.getByRole('button',{name:'ยืนยันข้อมูล',exact:true}).waitFor();
 assert.equal(await pending.filter({hasText:'รอวิเคราะห์'}).count(),width===390?1:0);
 await page.getByLabel('เหตุผลการตรวจ').fill('Duplicate fixture');
 await page.getByRole('button',{name:'ปฏิเสธ',exact:true}).click();
 await page.waitForFunction(n=>document.querySelectorAll('details[data-review] > summary').length===n-2,count);
 await page.waitForFunction(()=>document.activeElement.matches('details[data-review] > summary') || document.activeElement.innerText==='โหลดล่าสุด');
 console.log('UI PASS',width,'order review and retry');
 const unclear=page.locator('details[data-review]').filter({hasText:'Order entry · #'});
 const left=await unclear.count();
 const typed=unclear.first();
 await typed.locator('> summary').click();
 await typed.getByRole('button',{name:'ตรวจหลักฐานและประวัติ'}).click();
 await typed.getByRole('button',{name:'กรอก Order เองจากหลักฐาน'}).click();
 const approveTyped=typed.getByRole('button',{name:'ยืนยันข้อมูล',exact:true});
 await typed.getByLabel('เลข Order').fill('REF42');
 await typed.getByLabel('SKU').fill('A');
 await typed.getByLabel('จำนวน').fill('8');
 await typed.getByLabel('ราคาต่อหน่วย').fill('1000');
 await typed.getByLabel('เหตุผลการตรวจ').fill('Fixture entry');
 assert.equal(await approveTyped.isDisabled(),true);
 await typed.getByRole('checkbox').first().check();
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth-innerWidth),0);
 if(process.env.SMOKE_SHOTS)await typed.screenshot({path:`${process.env.SMOKE_SHOTS}/order-entry-${width}.png`});
 await approveTyped.click();
 await typed.getByText('Order นี้มีประวัติแล้ว',{exact:false}).waitFor();
 await approveTyped.click();
 await page.waitForFunction(n=>[...document.querySelectorAll('details[data-review] > summary')].filter(x=>x.innerText.includes('Order entry')).length===n-1,left);
 await page.getByText('เคยบันทึกแล้ว · confirmed').waitFor();
 console.log('UI PASS',width,'order entered by a person');
 await page.goto(url+'/flow?workspace=11');
 await page.getByText('Net sales',{exact:false}).first().click();
 await page.locator('.react-flow__node[data-id="sales"]').click();
 await page.getByRole('button',{name:'รันตอนนี้',exact:true}).click();
 await page.locator('.react-flow__node[data-id="sales"] [data-run-status="succeeded"]').waitFor();
 await page.getByRole('button',{name:'ผลรัน',exact:true}).click();
 await page.getByText('whatsapp:5 · A · THB',{exact:true}).waitFor();
 await page.getByText('8000.00',{exact:true}).waitFor();
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth-innerWidth),0);
 console.log('UI PASS',width,'net sales');
 await page.goto(url+'/flow?workspace=11');
 await page.getByRole('button',{name:'เริ่มจาก Template'}).click();
 const gallery=page.getByRole('dialog',{name:'เริ่มจาก Template'});
 await gallery.locator('[data-template]').first().waitFor();
 assert.equal(await gallery.locator('[data-template]').count(),8);
 await gallery.locator('[data-template="TPL01"] summary').click();
 assert.equal(await gallery.evaluate(el=>el.scrollWidth<=el.clientWidth),true);
 if(process.env.SMOKE_SHOTS)await page.screenshot({path:`${process.env.SMOKE_SHOTS}/templates-${width}.png`});
 await gallery.getByRole('button',{name:'ใช้ ยอด Order รายวัน'}).click();
 assert.equal(await page.getByLabel('ชื่อ Workflow').inputValue(),'ยอด Order รายวัน');
 assert.equal(await page.locator('.react-flow__node').count(),7);
 if(process.env.SMOKE_SHOTS)await page.screenshot({path:`${process.env.SMOKE_SHOTS}/template-draft-${width}.png`});
 const timed=page.waitForResponse(r=>r.url().endsWith('/schedule')&&r.request().method()==='PUT');
 await page.getByRole('button',{name:'บันทึกฉบับร่าง'}).click();
 const plan=(await (await timed).json()).config;
 assert.deepEqual([plan.enabled,plan.deliver,plan.local_time,plan.timezone],[false,false,'08:00','Asia/Bangkok']);
 await page.getByText('บันทึกฉบับร่างแล้ว ตั้งเวลาไว้ให้แต่ยังไม่เปิด').waitFor();
 await page.getByRole('button',{name:'รันตอนนี้',exact:true}).click();
 await page.locator('.react-flow__node[data-id="sales"] [data-run-status]').waitFor();
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth-innerWidth),0);
 console.log('UI PASS',width,'template to workflow draft with its time off');
 await page.goto(url+'/flow?workspace=11');
 await page.getByRole('button',{name:'เริ่มจาก Template'}).click();
 await gallery.getByRole('button',{name:'ใช้ ยอด Order รายวัน'}).click();
 await page.route(/\/schedule$/,route=>route.request().method()==='PUT'?route.fulfill({status:503,json:{detail:'Fixture outage'}}):route.fallback());
 await page.getByRole('button',{name:'บันทึกและรัน',exact:true}).click();
 await page.getByText(/เติมเวลาไม่สำเร็จ โปรดตั้งเวลาเอง: ทุกวัน 08:00/).waitFor();
 await page.unroute(/\/schedule$/);
 console.log('UI PASS',width,'unsaved template time is reported after a run');
 await page.goto(url+'/flow?workspace=11');
 await page.getByRole('button',{name:'เริ่มจาก Template'}).click();
 await gallery.getByRole('button',{name:'ใช้ ข้อร้องเรียนรุนแรง'}).click();
 const filled=page.locator('[data-rule-template="TPL05"]');
 const pick=queue.locator('select').first();
 await pick.waitFor();
 assert.equal(await pick.inputValue(),'');
 assert.equal(await filled.count(),0);
 await pick.selectOption('1');
 await filled.waitFor();
 await filled.getByText(width===390?/^แจ้งครั้งแรก → หัวหน้า/:/^คำร้องเรียน → ร้องเรียน, ของเสียหาย, /).waitFor();
 await filled.getByText('ผู้รับแจ้งของช่องทาง · หัวหน้า → เจ้าของ').waitFor();
 await queue.locator('input[name="complaints"]').fill('ร้องเรียน, ของเสียหาย');
 assert.equal(await queue.locator('select[name="first"]').inputValue(),'manager');
 assert.equal(await queue.evaluate(el=>el.scrollWidth<=el.clientWidth),true);
 if(process.env.SMOKE_SHOTS)await page.screenshot({path:`${process.env.SMOKE_SHOTS}/template-rule-${width}.png`});
 const ruled=page.waitForResponse(r=>r.url().endsWith('/rule')&&r.request().method()==='PUT');
 await queue.getByRole('button',{name:'บันทึกกฎ',exact:true}).click();
 const stored=await (await ruled).json();
 assert.equal(stored.enabled,true);
 assert.ok(stored.complaints.includes('ร้องเรียน')&&stored.complaints.includes('ของเสียหาย'));
 await filled.waitFor({state:'detached'});
 await queue.getByText('บันทึกแล้ว',{exact:true}).waitFor();
 assert.equal(await queue.locator('input[name="complaints"]').inputValue(),'ร้องเรียน, ของเสียหาย');
 await pick.selectOption('5');
 await filled.waitFor();
 await page.keyboard.press('Escape');
 await filled.waitFor({state:'detached'});
 await page.getByLabel('สิทธิ์จัดการ Workflow ใหม่').selectOption('5');
 await page.getByRole('button',{name:'เริ่มจาก Template'}).click();
 await gallery.getByRole('button',{name:'ใช้ ลูกค้ารอเกิน SLA'}).click();
 await page.locator('[data-rule-template="TPL06"]').waitFor();
 assert.equal(await pick.inputValue(),'5');
 await page.keyboard.press('Escape');
 await page.getByRole('button',{name:/คิวเหตุและ SLA/}).click();
 await queue.getByText('กฎเหตุการณ์และ SLA').waitFor();
 assert.equal(await filled.count(),0);
 console.log('UI PASS',width,'template to channel rule');
 }catch(e){console.log(e.stack,(await page.locator('body').innerText()).slice(0,640));await page.unrouteAll({behavior:'ignoreErrors'});throw e}
 await page.waitForLoadState('networkidle'); await page.unrouteAll({behavior:'wait'});await page.close()
 }
}finally{if(browser)await browser.close();server.kill('SIGTERM')}
})().catch(e=>{console.error(e);process.exitCode=1})
JS
PYTHONPATH="$PWD" uv run --offline --frozen --with pytest python "$ui/harness.py" >"$ui/log" 2>&1 || { tail -94 "$ui/log"|cut -c1-155; exit 1; }
grep "UI PASS" "$ui/log"
