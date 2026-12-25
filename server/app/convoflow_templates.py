"""Workflow templates. Reading or opening one never saves, schedules or sends anything.

The sample conversation is shown in the gallery and replayed through the real engine by the tests.
"""
from dataclasses import dataclass, field
from typing import Literal

from fastapi import APIRouter, Depends

from app import convoflow as flow, convoflow_simulation as simulator
from app.auth import get_current_user
from app.convohub_registry import Workspace, principal

router = APIRouter(prefix="/convoflow", dependencies=[Depends(flow.private_response)])


@dataclass(frozen=True)
class Copy:
    th: str
    en: str


@dataclass(frozen=True)
class Line:
    minute: int
    sender: Literal["customer", "ai", "person"]
    text: str


@dataclass(frozen=True)
class Template:
    id: str
    name: Copy
    trigger: Copy
    result: Copy
    # What the user must set or connect before it works.
    setup: Copy
    # What happens when data is missing, late or unreadable.
    failure: Copy
    sample: tuple[Line, ...]
    expected: Copy
    kind: Literal["workflow", "rule"] = "rule"
    # Only the settings this template needs. Everything else in the channel rule stays as it is.
    rule: dict = field(default_factory=dict)
    # Incident tags the sample must raise.
    tags: tuple[str, ...] = ()
    steps: tuple[dict, ...] = ()
    edges: tuple[tuple[str, str, str | None], ...] = ()
    schedule: dict | None = None


START = ({"kind": "manual", "id": "manual"}, {"kind": "source", "id": "source"})
SLA = {"ack": 5, "reply": 5, "escalate": 15}
RULE_SETUP = Copy("เลือกบัญชี ตรวจกฎ เปิดติดตาม แล้วบันทึก", "Choose an account, check the rule, enable tracking, then save.")
RULE_FAILURE = Copy("ถ้าไม่มีผู้รับตามที่ตั้ง ระบบบันทึกว่าแจ้งไม่สำเร็จและแจ้งเจ้าของแทน",
                    "Without a matching recipient, the alert is marked failed and goes to the owner.")

TEMPLATES = (
    Template(
        id="PREP01", kind="workflow",
        name=Copy("เตรียมยอด: อ่านคำสั่งซื้อให้คนตรวจ", "Prepare sales: read orders for approval"),
        trigger=Copy("ทุก 60 นาที", "Every 60 minutes"),
        result=Copy("AI อ่านคำสั่งซื้อจากแชตแล้วส่งเข้าคิวตรวจข้อมูลธุรกิจ ยังไม่นับเป็นยอดจนกว่าคนจะยืนยัน",
                    "AI reads orders from chats into the business review queue. Nothing counts as a sale until a person approves it."),
        setup=Copy("เลือกบัญชีต้นทาง เจ้าของ Workspace ต้องอนุมัติรายการในคิวตรวจข้อมูลธุรกิจ ผู้จัดการช่องทางอนุมัติแทนไม่ได้",
                   "Choose the source accounts. The Workspace owner must approve orders in the business review queue; channel managers cannot."),
        failure=Copy("รายการที่ AI ไม่แน่ใจหรืออ่านไม่ได้จะรอคนตรวจ ไม่เดายอด", "Uncertain or unreadable orders wait for a person. Totals are never guessed."),
        sample=(Line(0, "customer", "A ราคาเท่าไร"), Line(1, "person", "ชิ้นละ 1,000 บาท"),
                Line(2, "customer", "ยืนยัน REF42 A 8 ชิ้น ราคา 1,000 THB")),
        expected=Copy("ได้ 1 รายการรอตรวจ: A 8 ชิ้น 8,000 บาท คำถามราคาไม่สร้างยอด",
                      "One order to review: 8 of A for THB 8,000. The price question creates no sale."),
        steps=(*START, {"kind": "window", "id": "window", "period": "since_success"},
               {"kind": "extract", "id": "orders", "task": "order"}),
        edges=(("window", "orders", None),),
        schedule={"frequency": "interval", "interval_minutes": 60},
    ),
    Template(
        id="TPL01", kind="workflow",
        name=Copy("ยอด Order รายวัน", "Daily order totals"),
        trigger=Copy("ทุกวัน 08:00 เวลาไทย", "Daily at 08:00 Bangkok time"),
        result=Copy("ยอดเงินที่ยืนยันเมื่อวาน หักรายการยกเลิก แยกตามบัญชี สินค้า และสกุลเงิน แจ้งทาง LINE และ Email พร้อม XLSX และเก็บ PDF",
                    "Yesterday's approved sales less cancellations, by account, product and currency. Sent by LINE and email with XLSX, and kept as PDF."),
        setup=Copy("ใช้คู่กับ “เตรียมยอด” และต้องให้เจ้าของ Workspace อนุมัติ Order ก่อน เลือกบัญชีฝ่ายขายและปลายทาง LINE กับ Email ยังเป็นการจำลอง การส่งจริงให้เลือก Custom API ที่อนุมัติแล้ว",
                   "Use it with “Prepare sales”; the Workspace owner must approve the orders first. Choose the sales accounts and destinations. LINE and email are simulated; for real sends choose an approved Custom API."),
        failure=Copy("ไม่มียอดที่อนุมัติจะขึ้นว่าไม่มีข้อมูลและไม่ส่ง ถ้าอ่านบัญชีไม่ครบจะไม่ส่งรายงานรอบนั้น",
                     "With no approved sales it reports no data and sends nothing. If an account cannot be read, that report is not sent."),
        sample=(Line(0, "customer", "ยืนยัน REF42 A 8 ชิ้น ราคา 1,000 THB"), Line(60, "customer", "ยกเลิก REF42")),
        expected=Copy("หลังอนุมัติคำยืนยัน ยอด 8,000.00 บาท หลังอนุมัติการยกเลิกในวันเดียวกัน ยอด 0.00 บาท นับตามวันที่อนุมัติ",
                      "After the confirmation is approved, THB 8,000.00. After the same-day cancellation is approved, THB 0.00. Sales count on the approval date."),
        steps=(*START, {"kind": "window", "id": "window", "period": "yesterday"},
               {"kind": "table", "id": "sales", "group_by": "sku", "field": "order_amount", "metric": "sum"},
               {"kind": "action", "id": "line", "simulation": ("line_flex",)},
               {"kind": "action", "id": "email", "simulation": ("email_xlsx",)},
               {"kind": "artifacts", "id": "files", "formats": ["xlsx", "pdf"]}),
        edges=(("window", "sales", None), ("sales", "line", "success"), ("sales", "email", "success"),
               ("sales", "files", "artifacts")),
        schedule={"frequency": "daily", "local_time": "08:00"},
    ),
    Template(
        id="TPL04",
        name=Copy("Order มูลค่าสูง", "High-value order"),
        trigger=Copy("เมื่อคนอนุมัติคำสั่งซื้อที่ถึงเกณฑ์", "When a person approves an order at or above the limit"),
        result=Copy("เปิดงานเร่งด่วนและแจ้งครั้งเดียวต่อคำสั่งซื้อ เทียบเกณฑ์แยกสกุลเงิน ไม่แปลงค่าเงิน",
                    "Opens an urgent task and alerts once per order. Each currency has its own limit; nothing is converted."),
        setup=Copy("ใช้คู่กับ “เตรียมยอด” แก้เกณฑ์ตัวอย่างให้ตรงกับธุรกิจ แล้วเปิดติดตามและบันทึก",
                   "Use it with “Prepare sales”. Change the example limits, then enable tracking and save."),
        failure=RULE_FAILURE,
        sample=(Line(0, "customer", "ยืนยัน REF42 A 12 ชิ้น ราคา 1,000 THB"),),
        expected=Copy("หลังอนุมัติยอด 12,000 บาท เปิดงาน “ยอดสูง” หนึ่งงานและแจ้งหนึ่งครั้ง อนุมัติซ้ำไม่แจ้งเพิ่ม",
                      "After THB 12,000 is approved, one high-value task opens with one alert. Approving again adds none."),
        rule={"high": {"THB": "10000.00", "USD": "300.00", "EUR": "300.00"}}, tags=("high_order", "order_confirmed"),
    ),
    Template(
        id="TPL05",
        name=Copy("ข้อร้องเรียนรุนแรง", "Serious complaint"),
        trigger=Copy("ทันทีที่พบคำร้องเรียน", "As soon as a complaint word appears"),
        result=Copy("เปิดงานเร่งด่วน แจ้งหัวหน้า รอรับงาน 5 นาที และแจ้งเจ้าของเมื่อครบ 15 นาที",
                    "Opens an urgent task, alerts the manager, waits 5 minutes for a claim and alerts the owner at 15."),
        setup=RULE_SETUP, failure=RULE_FAILURE,
        sample=(Line(0, "customer", "ของเสียหาย ขอเงินคืน"), Line(1, "customer", "จะร้องเรียนถ้ายังไม่ตอบ")),
        expected=Copy("หนึ่งงานและแจ้งหัวหน้าหนึ่งครั้ง แม้มีสองข้อความ เตือนรับงานที่นาที 5 และยกระดับที่นาที 15",
                      "One task and one manager alert for both messages. A claim reminder at minute 5 and escalation at minute 15."),
        rule={**SLA, "first": "manager", "backup": "owner",
              "complaints": ["ร้องเรียน", "ของเสียหาย", "ขอเงินคืน", "complaint", "refund"]}, tags=("complaint",),
    ),
    Template(
        id="TPL06",
        name=Copy("ลูกค้ารอเกิน SLA", "Waiting past the SLA"),
        trigger=Copy("5 นาทีหลังข้อความแรกที่ยังไม่มีคำตอบ", "5 minutes after the first unanswered message"),
        result=Copy("เตือนผู้รับแจ้งของช่องทางที่นาที 5 และผู้รับสำรองที่นาที 15 ตรวจห้องอีกครั้งก่อนเตือน และหยุดเมื่อตอบแล้ว",
                    "Reminds the channel's first recipient at minute 5 and the backup at minute 15. The room is checked again first, and a reply stops it."),
        setup=RULE_SETUP, failure=RULE_FAILURE,
        sample=(Line(0, "customer", "มีของพร้อมส่งไหม"), Line(2, "customer", "ยังรออยู่นะ"), Line(10, "person", "พร้อมส่งครับ")),
        expected=Copy("เตือนหนึ่งครั้งที่นาที 5 นับจากข้อความแรก ไม่ยกระดับที่นาที 15 เพราะตอบแล้วที่นาที 10",
                      "One reminder at minute 5, counted from the first message. No escalation at minute 15 because of the reply at minute 10."),
        rule=SLA, tags=("incoming",),
    ),
    Template(
        id="TPL07",
        name=Copy("ลูกค้าขอคุยกับคน", "Customer asks for a person"),
        trigger=Copy("ทันทีที่ลูกค้าขอเจ้าหน้าที่", "As soon as the customer asks for staff"),
        result=Copy("เปิดงานเร่งด่วนและแจ้งผู้รับของช่องทาง AI หยุดตอบเมื่อมีคนกดรับงาน และแสดงชื่อผู้รับผิดชอบ",
                    "Opens an urgent task and alerts the channel's first recipient. AI stops when someone claims it, and the owner of the task is shown."),
        setup=RULE_SETUP, failure=RULE_FAILURE,
        sample=(Line(0, "customer", "ขอคุยกับเจ้าหน้าที่หน่อย"),),
        expected=Copy("หนึ่งงานเร่งด่วน หลังกดรับงาน ห้องเป็นโหมดคนและมีเจ้าของคนเดียว",
                      "One urgent task. After a claim, the room is in staff mode with one owner."),
        rule={"human": ["ขอคุยกับคน", "ขอคุยกับเจ้าหน้าที่", "ขอสายเจ้าหน้าที่", "human agent"]}, tags=("human_requested",),
    ),
    Template(
        id="TPL08",
        name=Copy("AI ตอบไม่ได้", "AI could not answer"),
        trigger=Copy("เมื่อ AI ขัดข้องหรือไม่มีคำตอบ", "When AI fails or has no answer"),
        result=Copy("เปิดงานเร่งด่วนพร้อมลิงก์ห้อง แยกป้าย “AI ขัดข้อง” กับ “AI ไม่มั่นใจ”",
                    "Opens an urgent task with a link to the room, tagged as AI failed or AI uncertain."),
        setup=RULE_SETUP, failure=RULE_FAILURE,
        sample=(Line(0, "customer", "สินค้านี้ใช้กับไฟ 110V ได้ไหม"), Line(1, "ai", "")),
        expected=Copy("หนึ่งงานเร่งด่วนติดป้าย “AI ขัดข้อง” และแจ้งหนึ่งครั้ง", "One urgent task tagged AI failed, with one alert."),
        tags=("ai_failed",),
    ),
    Template(
        id="TPL14",
        name=Copy("ลูกค้า VIP ติดต่อ", "VIP customer contact"),
        trigger=Copy("ทันทีที่ลูกค้าในรายการ VIP ส่งข้อความ", "As soon as a listed VIP customer writes"),
        result=Copy("เปิดงานเร่งด่วนและแจ้งเจ้าของพร้อมลิงก์ห้อง ตรวจจากรหัสลูกค้า ไม่ใช้ชื่อ",
                    "Opens an urgent task and alerts the owner with a link to the room. Matches customer IDs, never names."),
        setup=Copy("ใส่รหัสลูกค้า VIP ของบัญชีนั้นก่อนเปิดติดตามและบันทึก", "Enter that account's VIP customer IDs, then enable tracking and save."),
        failure=RULE_FAILURE,
        sample=(Line(0, "customer", "สวัสดีครับ"),),
        expected=Copy("ถ้ารหัสอยู่ในรายการ เปิดงาน VIP และแจ้งเจ้าของหนึ่งครั้ง รหัสอื่นไม่ติดป้าย VIP",
                      "A listed ID opens a VIP task with one owner alert. Other IDs are not tagged VIP."),
        rule={"first": "owner"}, tags=("vip",),
    ),
)


def definition(template: Template, scope) -> dict:
    """An unsaved draft. Its Source is empty, and it names only simulated destinations this scope may use."""
    allowed = simulator.catalog(scope)
    nodes, outputs = [], 0
    for step in template.steps:
        node = {**step, "x": 205 * (len(nodes) - outputs), "y": 50}
        if node["kind"] in ("action", "artifacts"):
            node["y"] += 160 * outputs
            outputs += 1
        if node["kind"] == "action":
            node["simulation"] = [{"id": key, "version": allowed[key]["version"]} for key in node["simulation"] if key in allowed]
        nodes.append(node)
    chain = [(a, b, None) for a, b in (("manual", "source"), ("source", "window"))]
    edges = [{"source": a, "target": b, "branch": branch} for a, b, branch in (*chain, *template.edges)]
    return flow.stored(flow.Definition.model_validate({"nodes": nodes, "edges": edges}))


def card(template: Template, scope) -> dict:
    info = {key: vars(getattr(template, key)) for key in ("name", "trigger", "result", "setup", "failure", "expected")}
    info.update(id=template.id, kind=template.kind, sample=[vars(line) for line in template.sample])
    if template.kind == "rule":
        return {**info, "rule": template.rule}
    plan = flow.ScheduleInput(revision=1, **template.schedule)
    return {**info, "definition": definition(template, scope),
            "schedule": plan.model_dump(exclude={"revision", "generation"})}


@router.get("/workspaces/{workspace_id}/workflow-templates")
def workflow_templates(workspace_id: int, channel_id: int | None = None, user: str = Depends(get_current_user)):
    """Channel managers build workflows. Only the Workspace owner sets channel rules."""
    with flow.get_db() as db:
        scope = flow.WorkspaceWorkflow(workspace_id=workspace_id, channel_id=channel_id)
        flow.workflow_authority(db, user, scope)
        owner = db.get(Workspace, workspace_id).owner_id == principal(db, user).id
        return [card(item, scope) for item in TEMPLATES if owner or item.kind == "workflow"]
