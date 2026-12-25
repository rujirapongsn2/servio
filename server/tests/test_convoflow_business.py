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


def grouped_run(shop, monkeypatch, count):
    api, _, factory = shop
    calls = []

    async def fake(task, instruction, texts, model):
        calls.append(texts)
        return json.dumps({"status":"uncertain","evidence":[1]})

    monkeypatch.setattr(biz, "propose", fake)
    with factory() as db:
        for i in range(count):
            row = message(100+i, 11, CLOCK-timedelta(seconds=1+i), f"confirm REF42 A 8 x 1000 THB user{i}")
            row.sender_provider_id = "U"+str(i).zfill(32)
            db.add(row)
    path = save(api, flow({"kind":"accounts","channel_ids":[1]}, words=["REF42"],
                          extra=[{"kind":"extract","task":"order","id":"ex"}],
                          edges=[{"source":"keyword","target":"ex"}]))
    result = api.post(path+"/runs", json={"revision":1}).json()
    assert result["status"] == "partial" and len(calls) == 12
    assert result["logic"][0]["coverage"]["reasons"] == {"context":12,"budget":count-12}
    return path+"/runs/"+str(result["id"]), calls


def test_overflow_concurrent_retry_and_approval(shop, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    api, actor, factory = shop
    url, calls = grouped_run(shop, monkeypatch, 13)
    items = api.get(QUEUE).json()["items"]
    assert len(items) == 13 and [i["position"] for i in items if i["proposal"].get("deferred")] == [12]
    assert api.post(url+"/proposals/ex/0/retry").status_code == 409
    endpoint = url+"/proposals/ex/12"
    actor[0] = "manager"
    assert api.post(endpoint+"/retry").status_code in (403,404)
    actor[0] = "owner"
    started, release = Event(), Event()

    async def fake(task, instruction, texts, model):
        assert len(texts) == 1 and texts not in calls
        calls.append(texts)
        started.set()
        assert release.wait(8)
        return json.dumps({"status":"valid","evidence":[1],"data":{"intent":"confirm","reference":"REF42",
                           "currency":"THB","items":[{"sku":"A","quantity":8,"unit_price":"1000.00"}]}})

    monkeypatch.setattr(biz, "propose", fake)
    with ThreadPoolExecutor() as pool:
        future = pool.submit(api.post, endpoint+"/retry")
        try:
            assert started.wait(5)
            assert api.post(endpoint+"/retry").status_code == 409
            assert api.post(endpoint, json={"action":"reject","version":0,"reason":"busy"}).status_code == 409
        finally:
            release.set()
        result = future.result().json()
    assert result["status"] == "valid"
    assert api.post(endpoint+"/retry").json() == result and len(calls) == 13
    assert api.get(endpoint).json()["proposal"] == result
    assert api.get(url).json()["logic"][0]["proposals"][12]["deferred"]
    with factory() as db:
        assert db.scalar(select(biz.BusinessVersion)) is None
    body = {"reason":"reviewed", "version":0}
    assert api.post(endpoint, json=body).json()["status"] == "confirmed"
    assert api.post(endpoint, json=body).json()["duplicate"]
    assert len(api.get(QUEUE).json()["items"]) == 12


def test_item_pages_source_change_and_provider_failure(shop, monkeypatch):
    from app.convohub_registry_line import HubLineMessage
    from sqlalchemy import event

    api, _, factory = shop
    url, calls = grouped_run(shop, monkeypatch, 24)
    statements = []
    with factory() as db:
        engine = db.get_bind()

    def count(*args):
        statements.append(args[2])

    event.listen(engine, "before_cursor_execute", count)
    try:
        first = api.get(QUEUE).json()
        queries = len(statements)
        statements.clear()
        last = api.get(QUEUE, params={"before":first["before"]}).json()
        assert queries == len(statements) < 30
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert len(first["items"]) == 20 and last["before"] is None
    assert {i["position"] for i in first["items"]+last["items"]} == set(range(24))
    endpoint = url+"/proposals/ex/"
    key = api.get(endpoint+"23").json()["messages"][0]["id"]
    with factory() as db:
        db.get(HubLineMessage,key).text = "changed"
    assert api.post(endpoint+"23/retry").status_code == 409
    assert len(api.get(QUEUE).json()["items"]) == 19
    assert api.post(endpoint+"22",json={"action":"reject","reason":"closed","version":0}).status_code == 200
    assert api.post(endpoint+"22/retry").status_code == 409

    async def unavailable(*args):
        calls.append(args)
        raise TimeoutError

    monkeypatch.setattr(biz, "propose", unavailable)
    for _ in range(2):
        result = api.post(endpoint+"21/retry").json()
        assert result["status"] == "unavailable" and not result.get("deferred")
    assert len(calls) == 13


def test_attach_scoped_numeric_and_prefixed_keys(orders):
    from app.convoflow_orders import attach
    api, _, factory, _, path = orders
    url, _ = run(api, path)
    assert api.post(url+"/proposals/ex/0",json={"reason":"reviewed","version":0}).status_code == 200
    with factory() as db:
        version = db.scalar(select(biz.BusinessVersion))
        version.evidence = {**version.evidence, "evidence":[50,"web:50"]}
        facts = {50:{}, "web:50":{}, "whatsapp:50":{}}
        attach(db, 12, facts, CLOCK+timedelta(hours=1))
        assert not any(facts.values())
        attach(db, 11, facts, CLOCK+timedelta(hours=1))
        assert facts[50]["order_quantity"] == 8 and facts["web:50"] == facts[50]
        assert not facts["whatsapp:50"]
        numeric = {50:{}}
        attach(db, 11, numeric, CLOCK+timedelta(hours=1))
        assert numeric[50] == facts[50]


def test_review_projection_upgrade_is_repeatable(shop, monkeypatch):
    from sqlalchemy import delete, text
    from app.convoflow_orders import ReviewItem
    from scripts.install_convoflow_schema import QUEUE_UPGRADES
    api, _, factory = shop
    with factory() as db:
        if db.get_bind().dialect.name != "postgresql":
            pytest.skip("PostgreSQL upgrade")
    url, calls = grouped_run(shop, monkeypatch, 13)
    with factory() as db:
        db.execute(delete(ReviewItem))
        upgrade = next(stmt for stmt in QUEUE_UPGRADES if "INSERT INTO convoflow_review_items" in stmt)
        db.execute(text(upgrade))
    assert len(api.get(QUEUE).json()["items"]) == 13
    assert api.post(url+"/proposals/ex/12/retry").json()["status"] == "uncertain"
    with factory() as db:
        db.execute(text(upgrade))
    assert api.post(url+"/proposals/ex/12/retry").json()["status"] == "uncertain"
    assert len(calls) == 13


def test_business_history_load(shop, monkeypatch):
    import os
    import tracemalloc
    from time import perf_counter
    from sqlalchemy import event, text
    from app.convoflow_orders import ledger, attach
    from app.convoflow_sources import Part
    from scripts.install_convoflow_schema import QUEUE_UPGRADES

    if not os.getenv("CONVOFLOW_LOAD_TEST"):
        pytest.skip("opt-in business history load")
    api, _, factory = shop
    with factory() as db:
        engine = db.get_bind()
        if engine.dialect.name != "postgresql":
            pytest.skip("PostgreSQL load")
        db.execute(text(next(q for q in QUEUE_UPGRADES if "ix_business_evidence" in q)))
        db.execute(text("""
            INSERT INTO convoflow_business_versions
            (record_id,version,workspace_id,workflow_id,run_id,actor_id,at,task,status,source_at,event_key,
             evidence,data,reason)
            SELECT 'order-' || i,1,11+i%4,1,1,1,:at,'order','confirmed',:at,'old',
                json_build_object('account',json_build_array('line',1),'evidence',json_build_array(i)),
                json_build_object('currency','THB','intent','confirm','confirmed_total','10.00',
                    'items',json_build_array(json_build_object('sku','A','quantity',1,'unit_price','10'))),'fixture'
            FROM generate_series(1,100000) i
        """), {"at":CLOCK-timedelta(days=30)})
        db.execute(text("UPDATE convoflow_business_versions SET at=:at WHERE record_id IN ('order-4','order-5')"),
                   {"at":CLOCK})
        db.execute(text("ANALYZE convoflow_business_versions"))
    grouped_run(shop, monkeypatch, 500)
    end = CLOCK+timedelta(hours=1)

    def report():
        with factory() as db:
            entries = ledger(db, 11, [Part("line",1,None)], [(CLOCK,end)])
            assert set(entries) == {"order-4"} and entries["order-4"]["order_amount"] == 10
            facts = {4:{}, 5:{}, 8:{}}
            attach(db, 11, facts, end)
            assert facts[4]["order"] == "order-4" and facts[8]["order"] == "order-8" and not facts[5]

    def queue():
        response = api.get(QUEUE).json()
        assert len(response["items"]) == 20 and response["before"]

    for operation in (report, queue):
        statements = []

        def count(*args):
            statements.append(args[2])

        operation()
        event.listen(engine, "before_cursor_execute", count)
        try:
            times = []
            for _ in range(20):
                statements.clear()
                start = perf_counter()
                operation()
                times.append((perf_counter()-start)*1000)
            statements.clear()
            tracemalloc.start()
            operation()
            peak = tracemalloc.get_traced_memory()[1]
            print(f"{operation.__name__} queries={len(statements)} p95_ms={sorted(times)[18]:.1f} peak_bytes={peak}")
            assert len(statements) <= (3 if operation == report else 30)
        finally:
            tracemalloc.stop()
            event.remove(engine, "before_cursor_execute", count)


def test_retry_rechecks_revision_after_model(shop, monkeypatch):
    from app.convoflow import Workflow
    from app.convoflow_orders import ReviewItem

    api, _, factory = shop
    url, calls = grouped_run(shop, monkeypatch, 13)

    async def change_workflow(*args):
        calls.append(args)
        with factory() as db:
            db.scalar(select(Workflow)).revision += 1
        return json.dumps({"status":"uncertain","evidence":[1]})

    monkeypatch.setattr(biz, "propose", change_workflow)
    for _ in range(2):
        assert api.post(url+"/proposals/ex/12/retry").status_code == 409
    assert len(calls) == 13 and api.get(QUEUE).json()["items"] == []
    with factory() as db:
        claimed = db.scalar(select(ReviewItem).where(ReviewItem.position == 12))
        assert claimed.started_at and not claimed.finished_at and claimed.proposal["deferred"]
        assert db.scalar(select(biz.BusinessVersion)) is None


def test_legacy_ledger_uses_original_account(orders):
    api, _, factory, _, path = orders
    url, _ = run(api, path)
    assert api.post(url+"/proposals/ex/0", json={"version":0,"reason":"reviewed"}).status_code == 200
    with factory() as db:
        row = db.scalar(select(biz.BusinessVersion))
        row.evidence = {k:v for k,v in row.evidence.items() if k != "account"}
        row.data = {k:v for k,v in row.data.items() if k != "adjustment"}
    _, report = sales_flow(api, CLOCK-timedelta(hours=1), CLOCK+timedelta(hours=1))
    assert report["logic"][0]["summary"]["rows"] == [{"group":"line:1 · A · THB","value":"8000.00"}]


def approved_pair(orders):
    """REF42 for 8000 THB from message 50 and REF42USD for 0.30 USD from message 51."""
    api, _, factory, data, path = orders
    for key, body, change in ((None, None, {}), (51, "confirm REF42USD A 3 x 0.10 USD", dict(
            reference="REF42USD", currency="USD", items=[{"sku":"A","quantity":3,"unit_price":"0.10"}]))):
        if key:
            with factory() as db:
                db.add(message(key, 12, CLOCK-timedelta(minutes=1), body))
        data["data"].update(change)
        url, _ = run(api, path)
        assert api.post(url+"/proposals/ex/0", json={"version":0,"reason":"reviewed"}).status_code == 200


def share_evidence(factory):
    with factory() as db:
        for version in db.scalars(select(biz.BusinessVersion)):
            rest = [key for key in version.evidence["evidence"] if key != 50]
            version.evidence = {**version.evidence, "evidence":[50, *rest]}


def test_orders_sharing_a_message_keep_separate_totals_and_routes(orders):
    api, _, factory, _, _ = orders
    approved_pair(orders)
    share_evidence(factory)
    start, end = CLOCK-timedelta(hours=1), CLOCK+timedelta(hours=1)
    both = [{"group":"line:1 · A · THB","value":"8000.00"}, {"group":"line:1 · A · USD","value":"0.30"}]
    _, report = sales_flow(api, start, end)
    assert report["matched_count"] == 2 and report["logic"][0]["summary"]["rows"] == both
    assert all(p["message_ids"] == [50] for p in report["logic"][0]["summary"]["points"])
    _, report = sales_flow(api, start, end, condition={"kind":"compare","field":"order_amount","op":"ge","value":"500"})
    yes, no = report["logic"][0]["branches"]
    assert (yes["message_count"], yes["message_ids"]) == (no["message_count"], no["message_ids"]) == (1, [50])
    assert report["logic"][1]["summary"]["rows"] == both[:1]


def test_order_condition_ignores_unlinked_messages_but_reports_ambiguous_ones(orders, monkeypatch):
    from app import convoflow as cf
    api, _, factory, _, _ = orders
    approved_pair(orders)
    monkeypatch.setattr(cf, "now_utc", lambda: CLOCK+timedelta(minutes=1))
    check = {"kind":"condition","scope":"order","id":"check","conditions":{"operator":"all","rules":[
        {"kind":"compare","field":"order_amount","op":"ge","value":"500"}]}}
    body = flow({"kind":"accounts","channel_ids":[1]}, words=[], extra=[check],
                edges=[{"source":"keyword","target":"check"}])
    path = save(api, body)
    result = api.post(path+"/runs", json={"revision":1}).json()
    assert result["matched_count"] > 2 and result["status"] == "succeeded"
    assert [b["message_ids"] for b in result["logic"][0]["branches"]] == [[50], [51]]
    share_evidence(factory)
    result = api.post(path+"/runs", json={"revision":1}).json()
    assert result["status"] == "partial" and result["logic"][0]["coverage"]["incomplete"] == 1


@pytest.mark.parametrize("text,ok", [
    ("S1 2 pcs 100 THB. Please confirm order A-1.", True),
    ("ยืนยัน A-1 S1 2 ชิ้น ราคา 100.- THB", True),
    ("Confirm A-1. S1. 2 pcs, 100. THB", True),
    ("S1 3 pcs 100 THB. Please confirm order A-1.", False),
    ("S1 2 pcs 100.5. THB. Please confirm order A-1.", False),
    ("S1 2 pcs 100 THB. Please confirm order A-10.", False),
])
def test_sentence_punctuation_does_not_hide_order_evidence(text, ok):
    from types import SimpleNamespace
    data = biz.Order(reference="A-1", intent="confirm", currency="THB",
                     items=[biz.Item(sku="S1", quantity=2, unit_price="100")])
    assert biz.supported(data, [1], {1:SimpleNamespace(text=text)}, [1]) is ok


def test_confirmation_ignores_item_order_and_price_spelling():
    from types import SimpleNamespace
    one, two = {"sku":"S1","quantity":2,"unit_price":"100"}, {"sku":"S2","quantity":1,"unit_price":"5"}
    order = {"reference":"A-1","currency":"THB","intent":"proposal","items":[one, two]}
    status, saved = biz.transition("order", order, None, "r")
    previous = SimpleNamespace(status=status, data=saved)

    def confirm(*items):
        return biz.transition("order", {**order,"intent":"confirm","items":list(items)}, previous, "r")

    status, data = confirm(two, {**one,"unit_price":"100.00"})
    assert status == "confirmed" and data["confirmed_total"] == "205.00"
    for changed in ([one], [one, {**two,"unit_price":"5.01"}], [{**one,"quantity":3}, two]):
        with pytest.raises(ValueError, match="changed order"):
            confirm(*changed)


def test_replayed_approval_accepts_equivalent_price(orders):
    api, _, _, data, path = orders
    body = {"version":0,"reason":"reviewed"}
    url, _ = run(api, path)
    assert api.post(url+"/proposals/ex/0", json=body).status_code == 200
    data["data"]["items"][0]["unit_price"] = "1000"
    url, _ = run(api, path)
    replay = api.post(url+"/proposals/ex/0", json=body)
    assert replay.status_code == 200 and replay.json()["duplicate"]
