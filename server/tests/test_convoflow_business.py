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
        biz.BusinessVersion.__table__.create(db.connection())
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
