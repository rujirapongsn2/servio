"""Only synthetic customer messages and injected model outputs."""
import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from app import convoflow_business as biz
from tests.test_convoflow import CLOCK, client, message  # noqa: F401
from tests.test_convoflow_sources import shop, flow  # noqa: F401
from tests.test_convoflow_graph import save


@pytest.fixture
def orders(shop, monkeypatch):
    api, actor, factory = shop
    with factory() as db:
        db.add(message(50, 12, CLOCK-timedelta(minutes=2), "ยืนยัน REF42 A 8 ชิ้น ราคา 1,000 THB"))
    data = {"status":"valid","evidence":[1],"data":{"intent":"confirm","reference":"REF42",
            "currency":"THB","items":[{"sku":"A","quantity":8,"unit_price":"1000.00"}]}}
    async def fake(task, instruction, texts, model):
        assert task == "order" and all("REF42" in t for t in texts)
        return json.dumps(data)
    monkeypatch.setattr(biz, "propose", fake)
    body = flow({"kind":"accounts","channel_ids":[1]}, words=["REF42"],
                extra=[{"kind":"extract","id":"ex","task":"order"}],
                edges=[{"source":"keyword","target":"ex"}])
    path = save(api, body)
    return api, actor, factory, data, path


def run(api, path):
    result = api.post(path+"/runs", json={"revision":1})
    assert result.status_code == 201, result.text
    payload = result.json()
    return path+"/runs/"+str(payload["id"]), payload["logic"][0]["proposals"][0]


def test_confirm_duplicate_and_cancel(orders):
    api, actor, factory, data, path = orders
    url, item = run(api, path)
    assert item["status"] == "valid" and item["evidence"] == [50]
    assert item["model"] and item["schema_version"] == 1 and "subject" not in item
    with factory() as db:
        assert not db.scalar(select(biz.BusinessVersion))
    endpoint = url+"/proposals/ex/0"
    body = {"version":0,"reason":"ตรวจข้อความยืนยัน"}
    actor[0] = "manager"
    assert api.post(endpoint, json=body).status_code == 403
    actor[0] = "owner"
    assert api.get(endpoint).json()["version"] == 0
    first = api.post(endpoint,json=body).json()
    assert first["status"] == "confirmed"
    replay, _ = run(api, path)
    assert api.post(replay+"/proposals/ex/0", json=body).json()["duplicate"]
    assert api.get(endpoint).json()["history"][0]["data"]["confirmed_total"] == "8000.00"
    with factory() as db:
        db.add(message(51, 12, CLOCK-timedelta(minutes=1), "ยกเลิก REF42"))
    data["data"].update(intent="cancel",items=[])
    cancel, item = run(api,path)
    assert item["evidence"] == [51]
    assert api.post(cancel+"/proposals/ex/0",json=body).status_code == 409
    assert api.post(cancel+"/proposals/ex/0",json={**body,"version":1}).json()["status"] == "cancelled"
    history = api.get(endpoint).json()["history"]
    assert [v["data"]["confirmed_total"] for v in history] == ["0.00","8000.00"]


@pytest.mark.parametrize("problem,expected", [("citation","invalid"),("quantity","uncertain"),
                                            ("schema","invalid"),("outage","unavailable")])
def test_untrusted_output(orders, monkeypatch, problem, expected):
    api, _, _, data, path = orders
    if problem == "citation":
        data["evidence"] = [99]
    elif problem == "quantity":
        data["data"]["items"][0]["quantity"] = 99
    elif problem == "schema":
        data["data"]["items"][0]["quantity"] = True
    else:
        async def unavailable(*args):
            raise TimeoutError
        monkeypatch.setattr(biz, "propose", unavailable)
    url, item = run(api,path)
    assert item["status"] == expected and item["data"] is None
    assert api.post(url+"/proposals/ex/0",json={"reason":"test","version":0}).status_code == 409


def test_proposal_amendment_and_confirmation(orders):
    from app.convohub_registry_line import HubLineMessage
    api, _, factory, data, path = orders
    with factory() as db:
        db.get(HubLineMessage, 50).text = "สั่ง REF42 A 10 ชิ้น 1000 บาท"
    data["data"].update(intent="proposal")
    data["data"]["items"][0]["quantity"] = 10

    def approve(version):
        url, item = run(api, path)
        assert item["status"] == "valid"
        endpoint = url+"/proposals/ex/0"
        result = api.post(endpoint, json={"version":version,"reason":"ตรวจต้นทาง"})
        assert result.status_code == 200, result.text
        return api.get(endpoint).json()["history"][0]["data"]

    initial = approve(0)
    assert initial["confirmed_total"] == "0.00"
    with factory() as db:
        db.add(message(51, 12, CLOCK-timedelta(minutes=1), "แก้ REF42 A เป็น 8 ชิ้น 1000 บาท"))
    data["data"].update(intent="amend")
    data["data"]["items"][0]["quantity"] = 8
    updated = approve(1)
    assert updated["confirmed_total"] == "0.00"
    with factory() as db:
        db.add(message(52, 12, CLOCK-timedelta(seconds=5), "ยืนยัน REF42"))
    data.update(evidence=[1,2])
    data["data"].update(intent="confirm")
    confirmed = approve(2)
    assert confirmed["confirmed_total"] == "8000.00"
    assert initial["items"][0]["id"] == confirmed["items"][0]["id"]


def test_changed_source_negation_and_inquiry(orders):
    from app.convohub_registry_line import HubLineMessage
    api, _, factory, data, path = orders
    url, _ = run(api, path)
    with factory() as db:
        db.get(HubLineMessage, 50).text = "ไม่ยืนยัน REF42 A 8 ชิ้น 1000 บาท"
    assert api.get(url+"/proposals/ex/0").status_code == 409
    assert run(api,path)[1]["status"] == "uncertain"
    data["data"]["intent"] = "inquiry"
    url, _ = run(api,path)
    assert api.post(url+"/proposals/ex/0",json={"version":0,"reason":"test"}).status_code == 422


def test_customer_partition_and_replay(shop, monkeypatch):
    api, _, factory = shop
    calls = []
    with factory() as db:
        for key in (71,72):
            m = message(key, 11, CLOCK-timedelta(minutes=key), f"feedback {key}")
            m.sender_provider_id = "U"+str(key)*16
            db.add(m)

    async def fake(task, instruction, texts, model):
        calls.append(texts)
        return json.dumps({"status":"valid","evidence":[1],"data":{"sentiment":"positive"}})
    monkeypatch.setattr(biz,"propose",fake)
    body = flow({"kind":"accounts","channel_ids":[1]}, words=["feedback"],
                extra=[{"kind":"extract","id":"ex","task":"sentiment"}],
                edges=[{"source":"keyword","target":"ex"}])
    path = save(api,body)
    url, item = run(api,path)
    assert item["data"] == {"sentiment":"positive"}
    assert len(api.get(url).json()["logic"][0]["proposals"]) == 2
    assert calls == [["feedback 71"],["feedback 72"]]


@pytest.mark.parametrize("text,expected", [("CSAT 2/5 แต่ชอบพนักงาน", "valid"),
                                            ("CSAT ชอบพนักงาน", "uncertain")])
def test_explicit_rating_is_separate_from_sentiment(shop, monkeypatch, text, expected):
    api, _, factory = shop
    with factory() as db:
        db.add(message(70,12,CLOCK-timedelta(minutes=4),text))

    async def fake(*args):
        return json.dumps({"status":"valid","evidence":[1],"data":{"csat":2}})
    monkeypatch.setattr(biz, "propose", fake)
    body = flow({"kind":"accounts","channel_ids":[1]}, words=["CSAT"],
                extra=[{"kind":"extract","id":"ex","task":"feedback"}],
                edges=[{"source":"keyword","target":"ex"}])
    url, item = run(api, save(api, body))
    assert item["status"] == expected
    if expected == "valid":
        assert item["data"] == {"csat":2}
    else:
        assert item["data"] is None
        assert api.get(url).json()["status"] == "partial"


def test_scheduled_extraction_never_approves(orders):
    from app import convoflow as cf, convoflow_worker as worker
    from app.convoflow_schedule_types import Job
    api, _, factory, _, path = orders
    assert api.put(path+"/schedule",json={"enabled":True,"revision":1,"local_time":"19:01"}).status_code == 200
    due = CLOCK + timedelta(minutes=1)
    worker.enqueue_due(due)
    worker.process(worker.claim(due))
    with factory() as db:
        job = db.scalar(select(Job))
        assert job.status == "succeeded"
        saved = db.get(cf.Run, job.run_id)
        assert saved.logic[0]["proposals"][0]["status"] == "valid"
        assert db.scalar(select(biz.BusinessVersion)) is None


QUEUE = "/api/admin/convoflow/workspaces/11/business-reviews"
POLICY = "/api/admin/convoflow/workspaces/11/order-policy"


def sales_flow(api, start, end, field="order_amount", group_by="sku", condition=None):
    nodes = [{"kind":"table", "id":"sales", "field":field, "metric":"sum", "group_by":group_by},
             {"kind":"artifacts","id":"file","formats":["xlsx"]}]
    edges = [{"source":"keyword","target":"sales"}, {"source":"sales","target":"file","branch":"artifacts"}]
    if condition:
        nodes.insert(0, {"kind":"condition","scope":"order","id":"check",
                         "conditions":{"operator":"all","rules":[condition]}})
        edges[0]["target"] = "check"
        edges.append({"source":"check","branch":"true","target":"sales"})
    payload = flow({"kind":"accounts","channel_ids":[1]}, words=[], extra=nodes, edges=edges)
    payload["definition"]["nodes"][2].update(period="custom",start=start.isoformat()+"Z",end=end.isoformat()+"Z")
    path = save(api, payload)
    result = api.post(path+"/runs",json={"revision":1})
    assert result.status_code == 201, result.text
    return path, result.json()


def test_approved_sales_and_closed_period_reversal(orders, monkeypatch):
    from app import convoflow as cf
    from io import BytesIO
    from openpyxl import load_workbook
    api, _, factory, data, path = orders
    url, _ = run(api,path)
    start = CLOCK-timedelta(hours=1)
    end = CLOCK+timedelta(hours=1)
    assert sales_flow(api,start,end)[1]["status"] == "no_data"
    assert api.post(url+"/proposals/ex/0", json={"version":0,"reason":"confirmed"}).status_code == 200
    check = {"kind":"compare","field":"order_amount","op":"ge","value":"8000.00"}
    report, result = sales_flow(api,start,end,condition=check)
    assert result["logic"][0]["branches"][0]["selected"]
    assert result["logic"][1]["summary"]["rows"] == [{"group":"line:1 · A · THB","value":"8000.00"}]
    xlsx = api.get(report+"/runs/"+str(result["id"])+"/artifacts/xlsx")
    assert load_workbook(BytesIO(xlsx.content)).active["B3"].value == 8000
    assert sales_flow(api,start,end,field="order_quantity")[1]["logic"][0]["summary"]["rows"][0]["value"] == 8
    monkeypatch.setattr(cf,"now_utc",lambda:end)
    rules = api.get(POLICY).json()
    rules["closed_until"] = end.isoformat()+"Z"
    assert api.put(POLICY,json=rules).status_code == 200
    with factory() as db:
        db.add(message(52,12,end-timedelta(minutes=1),"ยกเลิก REF42"))
    data["data"].update(intent="cancel",items=[])
    url, _ = run(api,path)
    assert api.post(url+"/proposals/ex/0",json={"version":1,"reason":"cancelled"}).status_code == 200
    assert sales_flow(api,start,end)[1]["logic"][0]["summary"]["rows"][0]["value"] == "8000.00"
    correction = sales_flow(api,end,end+timedelta(hours=1))[1]["logic"][0]["summary"]
    assert correction["rows"][0]["value"] == "-8000.00"
    assert sales_flow(api,start,end+timedelta(hours=1))[1]["logic"][0]["summary"]["rows"][0]["value"] == "0.00"
    with factory() as db:
        assert db.scalar(select(biz.BusinessVersion).where(biz.BusinessVersion.version == 2)).data["adjustment"]["previous_version"] == 1


def test_review_queue_policy_and_reject(orders):
    api, actor, _, _, path = orders
    url, _ = run(api,path)
    endpoint = url+"/proposals/ex/0"
    actor[0] = "manager"
    assert api.get(QUEUE).status_code == 403
    assert api.get(POLICY).status_code == 403
    actor[0] = "owner"
    assert len(api.get(QUEUE).json()["items"]) == 1
    assert api.put(POLICY,json={"skus":["B"]}).status_code == 200
    assert api.put(POLICY,json={"skus":["A"]}).status_code == 409
    body = {"version":0,"reason":"needs verification"}
    assert api.post(endpoint,json=body).status_code == 422
    assert api.post(endpoint,json={**body,"action":"request_info"}).status_code == 200
    assert api.get(QUEUE).json()["items"][0]["waiting"]
    assert api.post(endpoint,json=body).status_code == 409
    assert api.post(endpoint,json={**body,"action":"reject","review_revision":1}).status_code == 200
    assert api.get(QUEUE).json()["items"] == []
    assert api.post(endpoint,json={**body,"review_revision":2}).status_code == 409
    assert [d["action"] for d in api.get(endpoint).json()["reviews"]] == ["reject","request_info"]


def test_correction_must_match_evidence_and_keeps_original(orders):
    from copy import deepcopy
    from app.convohub_registry_line import HubLineMessage
    api, _, factory, data, path = orders
    with factory() as db:
        db.get(HubLineMessage,50).text = "ยืนยัน REF42 A แก้ 8 เป็น 9 ราคา 1000 THB"
    url, _ = run(api,path)
    endpoint = url+"/proposals/ex/0"
    correction = deepcopy(data["data"])
    body = {"version":0, "reason":"customer corrected quantity", "correction":correction}
    correction["items"][0]["quantity"] = 99
    assert api.post(endpoint,json=body).status_code == 422
    correction["items"][0]["quantity"] = 9
    assert api.post(endpoint,json=body).json()["status"] == "confirmed"
    history = api.get(endpoint).json()
    assert history["history"][0]["data"]["confirmed_total"] == "9000.00"
    assert history["reviews"][0]["correction"]["items"][0]["quantity"] == 9
    assert api.get(url).json()["logic"][0]["proposals"][0]["data"]["items"][0]["quantity"] == 8
    assert api.post(endpoint,json=body).json()["duplicate"]


def test_order_schedule_and_currency_isolation(orders, monkeypatch):
    from app import convoflow as cf, convoflow_worker as worker
    from app.convoflow_schedule_types import Job
    api, _, factory, data, path = orders
    url, _ = run(api,path)
    assert api.post(url+"/proposals/ex/0",json={"version":0,"reason":"THB"}).status_code == 200
    with factory() as db:
        db.add(message(51,12,CLOCK-timedelta(minutes=1),"confirm REF42USD A 3 x 0.10 USD"))
    data["data"].update(reference="REF42USD", currency="USD", items=[{"sku":"A","quantity":3,"unit_price":"0.10"}])
    url, _ = run(api,path)
    assert api.post(url+"/proposals/ex/0",json={"version":0,"reason":"USD"}).status_code == 200
    body = flow({"kind":"accounts","channel_ids":[1]},words=[],
                extra=[{"kind":"table","id":"sales","metric":"sum","field":"order_amount"}],
                edges=[{"source":"keyword","target":"sales"}])
    path = save(api,body)
    assert api.put(path+"/schedule",json={"enabled":True,"revision":1,"local_time":"19:01"}).status_code == 200
    due = CLOCK+timedelta(minutes=1)
    worker.enqueue_due(due)
    worker.process(worker.claim(due))
    with factory() as db:
        job = db.scalar(select(Job))
        assert job.status == "succeeded", job.failure_reason
        saved = db.get(cf.Run,job.run_id)
        assert saved.logic[0]["summary"]["rows"] == [{"group":"line:1 · THB","value":"8000.00"},
                                                     {"group":"line:1 · USD","value":"0.30"}]


def test_amendment_posts_only_net_difference_and_preserves_audit(orders,monkeypatch):
    from app import convoflow as cf
    api, _, factory, data, path = orders
    url, _ = run(api,path)
    assert api.post(url+"/proposals/ex/0",json={"version":0,"reason":"confirm"}).status_code == 200
    cutoff = CLOCK+timedelta(hours=1)
    monkeypatch.setattr(cf,"now_utc",lambda:cutoff)
    policy = api.put(POLICY,json={"closed_until":cutoff.isoformat()+"Z"})
    assert policy.status_code == 200
    assert api.put(POLICY,json={**policy.json(),"closed_until":None}).status_code == 409
    with factory() as db:
        db.add(message(51,12,cutoff-timedelta(minutes=2),"แก้ REF42 A 6 ราคา 1000 THB"))
    data["data"]["intent"] = "amend"
    data["data"]["items"][0]["quantity"] = 6
    url, _ = run(api,path)
    assert api.post(url+"/proposals/ex/0",json={"version":1,"reason":"amend"}).status_code == 200
    with factory() as db:
        db.add(message(52,12,cutoff-timedelta(minutes=1),"ยืนยัน REF42"))
    data["data"]["intent"] = "confirm"
    data["evidence"] = [1,2]
    url, _ = run(api,path)
    assert api.post(url+"/proposals/ex/0",json={"version":2,"reason":"reconfirm"}).status_code == 200
    end = cutoff+timedelta(hours=1)
    report = sales_flow(api,cutoff,end)[1]
    assert report["unit"] == "order" and report["matched_count"] == 1
    assert report["logic"][0]["summary"]["rows"][0]["value"] == "-2000.00"
    assert sales_flow(api,cutoff,end,field="order_count",group_by="channel")[1]["logic"][0]["summary"]["rows"][0]["value"] == 0
    assert sales_flow(api,CLOCK,end)[1]["logic"][0]["summary"]["rows"][0]["value"] == "6000.00"


def test_uncertain_review_cannot_create_sales(orders):
    api, _, _, data, path = orders
    data["status"] = "uncertain"
    url, item = run(api,path)
    assert item["status"] == "uncertain"
    assert api.get(QUEUE).json()["items"][0]["proposal"]["status"] == "uncertain"
    body = {"version":0,"reason":"await confirmation","action":"request_info"}
    assert api.post(url+"/proposals/ex/0",json=body).status_code == 200
    assert api.post(url+"/proposals/ex/0",json={**body,"action":"approve","review_revision":1}).status_code == 409


def test_t08_image_without_caption_is_queued_without_model_call(shop, monkeypatch):
    from app.convohub_line_attachments import LineAttachment
    api, _, factory = shop
    with factory() as db:
        db.add(message(80, 12, CLOCK-timedelta(minutes=5), ""))
        db.flush()
        db.add(LineAttachment(message_id=80, kind="image", name="sample.png", size=10,
                              status="ready", updated_at=CLOCK))
    async def forbidden(*args):
        pytest.fail("Uncaptioned images must not be sent to the model")
    monkeypatch.setattr(biz, "propose", forbidden)
    body = flow({"kind":"accounts","channel_ids":[1]}, words=[],
                extra=[{"kind":"extract","id":"ex","task":"order"}],
                edges=[{"source":"keyword","target":"ex"}])
    path = save(api,body)
    url, proposal = run(api,path)
    assert proposal["status"] == "uncertain" and proposal["data"] is None
    assert api.post(url+"/proposals/ex/0",json={"reason":"insufficient","version":0}).status_code == 409
    assert any(row["run_id"] == int(url.split("/")[-1]) for row in api.get(QUEUE).json()["items"])
    with factory() as db:
        assert db.scalar(select(biz.BusinessVersion)) is None


def test_t08_contrasting_csat_and_sentiment(shop, monkeypatch):
    api, _, factory = shop
    with factory() as db:
        db.add(message(81,12,CLOCK-timedelta(minutes=1),"CSAT 4/5 แต่ไม่พอใจ delivery"))
    calls = []
    async def fake(task, instruction, texts, model):
        calls.append(task)
        data = {"csat":4} if task == "feedback" else {"sentiment":"negative"}
        return json.dumps({"status":"valid","evidence":[1],"data":data})
    monkeypatch.setattr(biz, "propose", fake)
    body = flow({"kind":"accounts","channel_ids":[1]},words=["CSAT"],
                extra=[{"kind":"split","id":"split","mode":"copy"},
                       {"kind":"extract","task":"feedback","id":"score"},
                       {"kind":"extract","task":"sentiment","id":"mood"}],
                edges=[{"source":"keyword","target":"split"},
                       {"source":"split","target":"score","branch":"left"},
                       {"source":"split","target":"mood","branch":"right"}])
    path = save(api,body)
    result = api.post(path+"/runs",json={"revision":1}).json()
    assert [node["proposals"][0]["data"] for node in result["logic"][1:]] == [
        {"csat":4}, {"sentiment":"negative"}]
    assert api.get(path+"/runs/"+str(result["id"])).json()["logic"] == result["logic"]
    assert calls == ["feedback","sentiment"]


def test_stored_unsafe_order_cannot_be_approved(orders, monkeypatch):
    from app.convohub_registry_line import HubLineMessage
    api, _, factory, _, path = orders
    with factory() as db:
        db.get(HubLineMessage,50).text = 'They said "confirm REF42 A 8 x 1000 THB"'
    with monkeypatch.context() as legacy:
        legacy.setattr(biz, "supported", lambda *args: True)
        url, proposal = run(api,path)
        assert proposal["status"] == "valid"
    assert api.post(url+"/proposals/ex/0",json={"version":0,"reason":"old model"}).status_code == 422
    with factory() as db:
        assert db.scalar(select(biz.BusinessVersion)) is None
