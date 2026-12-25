"""Replays each template's own sample through the real engine, so the gallery cannot promise other results."""
import json
from datetime import timedelta
from io import BytesIO

import pytest
from openpyxl import load_workbook
from sqlalchemy import func, select

from app import convoflow, convoflow_business as business, convoflow_incidents as hub, convoflow_simulation as sim
from app.convoflow_schedule_types import Delivery, Schedule
from app.convoflow_templates import TEMPLATES
from app.convohub_registry_line import HubLineThread
from tests.test_convoflow import CLOCK, URL, WORKFLOWS, client, message  # noqa: F401
from tests.test_convoflow_incidents import MINUTE, act, actions, board, enable, incoming, one  # noqa: F401
from tests.test_convoflow_sources import shop  # noqa: F401

PATH = URL + "/workspaces/11/workflow-templates"
BY_ID = {item.id: item for item in TEMPLATES}
MEMBER = "U" + "7" * 32
RULES = [item for item in TEMPLATES if item.kind == "rule"]


def gallery(api, **params):
    result = api.get(PATH, params=params)
    assert result.status_code == 200, result.text
    return {item["id"]: item for item in result.json()}


def play(factory, channel, template, start=CLOCK, until=None):
    with factory() as db:
        for i, line in enumerate(template.sample):
            if until is not None and line.minute > until:
                continue
            row = incoming(channel, 300 + i, start + line.minute * MINUTE, line.text or "error", line.sender != "customer")
            if line.sender == "ai":
                if channel == 6:
                    row.agent_name = "servio:ai_failed"
                else:
                    row.status = "failed"
            elif channel == 1 and line.sender == "customer":
                # Room 11 is a LINE group, where only the sender identifies the customer.
                row.sender_provider_id = MEMBER
            db.add(row)
            db.flush()


def test_opening_templates_writes_nothing_and_follows_access(shop, monkeypatch):
    api, actor, factory = shop
    first = gallery(api)
    assert list(first) == ["PREP01", "TPL01", "TPL04", "TPL05", "TPL06", "TPL07", "TPL08", "TPL14"]
    assert all(item["sample"] and item["expected"]["th"] and item["failure"]["en"] for item in first.values())
    assert all(node["simulation"] == [] for node in first["TPL01"]["definition"]["nodes"] if node["kind"] == "action")
    monkeypatch.setenv("CONVOFLOW_SIMULATION_WORKSPACE", "11")
    sends = [node for node in gallery(api)["TPL01"]["definition"]["nodes"] if node["kind"] == "action"]
    assert [ref["id"] for node in sends for ref in node["simulation"]] == ["line_flex", "email_xlsx"]
    assert all(node["integration_id"] is None for node in sends)
    with factory() as db:
        for table in (convoflow.Workflow, Schedule, hub.Policy):
            assert db.scalar(select(func.count()).select_from(table)) == 0
    actor[0] = "manager"
    assert api.get(PATH).status_code == 404
    assert list(gallery(api, channel_id=1)) == ["PREP01", "TPL01"]
    actor[0] = "other"
    assert api.get(PATH, params={"channel_id": 1}).status_code in (401, 403, 404)


@pytest.mark.parametrize("template", RULES, ids=lambda item: item.id)
def test_rule_templates_change_only_their_own_settings(template):
    assert set(template.rule) <= set(hub.Rule.model_fields) - {"enabled", "revision", "team", "vip"}
    # All three SLA times travel together, so a template cannot break the order of an existing rule.
    assert len({"ack", "reply", "escalate"} & set(template.rule)) in (0, 3)
    hub.Rule.model_validate({**hub.Rule().model_dump(), **template.rule})


@pytest.mark.parametrize("channel", [1, 5, 6])
@pytest.mark.parametrize("key", ["TPL05", "TPL06", "TPL07", "TPL08", "TPL14"])
def test_rule_template_sample_gives_the_expected_result(board, key, channel):
    api, _, factory, advance = board
    template = BY_ID[key]
    customer = {1: MEMBER, 5: "15550001", 6: "web-1"}[channel]
    vip = {"vip": [customer]} if key == "TPL14" else {}
    path = enable(api, channel, **template.rule, **vip)
    play(factory, channel, template, until=9)
    advance(2)
    row = one(api, path)
    assert set(template.tags) <= set(row["kinds"])
    urgent = set(template.tags) & hub.URGENT
    assert row["priority"] == ("high" if urgent else "normal")
    assert actions(row).count("attention") == (1 if urgent else 0)
    assert row["href"]
    if urgent:
        target = next(e["target"] for e in row["history"] if e["action"] == "attention")
        # Must match who the gallery text says is alerted.
        assert target == {"TPL05": "manager", "TPL14": "owner"}.get(key, "team")
    if key == "TPL05":
        for minute in (5, 15):
            advance(minute)
        history = actions(one(api, path))
        assert history.count("sla_ack_1") == history.count("sla_ack_2") == 1
        assert history.count("attention") == 1
    if key == "TPL06":
        advance(4)
        assert "sla_reply_1" not in actions(one(api, path))
        advance(5)
        assert actions(one(api, path)).count("sla_reply_1") == 1
        play_reply = BY_ID[key].sample[-1]
        with factory() as db:
            db.add(incoming(channel, 390, CLOCK + play_reply.minute * MINUTE, play_reply.text, True))
        advance(15)
        page = api.get(path).json()["items"] + api.get(path + "?closed=true").json()["items"]
        assert len(page) == 1 and "sla_reply_2" not in actions(page[0])
    if key == "TPL07" and channel == 1:
        assert act(api, path, row, "claim").status_code == 200
        with factory() as db:
            assert db.get(HubLineThread, 11).operator_id == one(api, path)["owner"] == 1
    if key == "TPL08":
        assert "ai_uncertain" not in row["kinds"]


def test_vip_matches_the_listed_customer_only(board):
    api, _, factory, advance = board
    path = enable(api, 5, **BY_ID["TPL14"].rule, vip=["someone-else"])
    play(factory, 5, BY_ID["TPL14"])
    advance(1)
    assert "vip" not in one(api, path)["kinds"]


def order(monkeypatch, quantity):
    data = {"status": "valid", "evidence": [1], "data": {"intent": "confirm", "reference": "REF42", "currency": "THB",
            "items": [{"sku": "A", "quantity": quantity, "unit_price": "1000.00"}]}}

    async def propose(task, instruction, texts, model):
        # Rooms without this order hold nothing to extract.
        return json.dumps(data if any("REF42" in text for text in texts) else {"status": "uncertain", "evidence": [1], "data": None})

    monkeypatch.setattr(business, "propose", propose)
    return data["data"]


def open_draft(api, card):
    """What the editor does: choose the accounts, save, then store the suggested time switched off."""
    draft = card["definition"]
    source = next(node for node in draft["nodes"] if node["kind"] == "source")
    source.update(channel_id=None, thread_id=None, selection={"kind": "accounts", "channel_ids": [1]})
    saved = api.post(WORKFLOWS, json={"name": card["name"]["th"], "workspace_id": 11, "channel_id": None, "definition": draft})
    assert saved.status_code == 201, saved.text
    path = f"{WORKFLOWS}/{saved.json()['id']}"
    config = api.put(path + "/schedule", json={**card["schedule"], "revision": 1})
    assert config.status_code == 200, config.text
    assert config.json()["config"]["enabled"] is config.json()["config"]["deliver"] is False
    assert config.json()["config"]["next_at"] is None
    return path


def execute(api, path):
    result = api.post(path + "/runs", json={"revision": 1})
    assert result.status_code == 201, result.text
    return result.json()


def approve(api, path, run, version=0):
    proposals = run["logic"][0]["proposals"]
    ready = [i for i, item in enumerate(proposals) if item["status"] == "valid"]
    assert len(ready) == 1
    url = f"{path}/runs/{run['id']}/proposals/orders/{ready[0]}"
    result = api.post(url, json={"version": version, "reason": "ตรวจหลักฐานแล้ว"})
    assert result.status_code == 200, result.text
    return url


def test_high_order_template_alerts_once(board, monkeypatch):
    api, _, factory, advance = board
    path = enable(api, 1, **BY_ID["TPL04"].rule)
    order(monkeypatch, 12)
    play(factory, 1, BY_ID["TPL04"], CLOCK - 30 * MINUTE)
    prepare = open_draft(api, gallery(api)["PREP01"])
    url = approve(api, prepare, execute(api, prepare))
    assert api.post(url, json={"version": 0, "reason": "ซ้ำ"}).status_code == 200
    advance(1)
    row = one(api, path)
    assert set(BY_ID["TPL04"].tags) <= set(row["kinds"])
    assert row["priority"] == "high" and actions(row).count("attention") == 1


@pytest.mark.parametrize("cancelled, total", [(False, 8000), (True, 0)])
def test_daily_orders_template_from_chat_to_simulated_delivery(shop, monkeypatch, cancelled, total):
    api, _, factory = shop
    monkeypatch.setenv("CONVOFLOW_SIMULATION_WORKSPACE", "11")
    monkeypatch.setattr(convoflow, "send_report", lambda *_: pytest.fail("real send"))
    data = order(monkeypatch, 8)
    cards = gallery(api)
    now = [CLOCK]
    monkeypatch.setattr(convoflow, "now_utc", lambda: now[0])
    prepare = open_draft(api, cards["PREP01"])
    confirm, cancel = BY_ID["TPL01"].sample
    with factory() as db:
        for i, line in enumerate(BY_ID["PREP01"].sample[:2]):
            asked = line.sender == "customer"
            db.add(message(280 + i, 12, CLOCK - (40 - i) * MINUTE, line.text, status="received" if asked else "accepted",
                           role="user" if asked else "assistant"))
        db.add(message(301, 12, CLOCK - 30 * MINUTE, confirm.text))
    approve(api, prepare, execute(api, prepare))
    if cancelled:
        with factory() as db:
            db.add(message(302, 12, CLOCK + 30 * MINUTE, cancel.text))
        data.update(intent="cancel", items=[])
        now[0] = CLOCK + 60 * MINUTE
        approve(api, prepare, execute(api, prepare), version=1)

    report = open_draft(api, cards["TPL01"])
    assert execute(api, report)["status"] == "no_data"
    # 08:00 in Bangkok on the next day.
    now[0] = (CLOCK + timedelta(days=1)).replace(hour=1, minute=0)
    result = execute(api, report)
    assert result["status"] == "succeeded", result
    rows = result["logic"][0]["summary"]["rows"]
    assert rows == [{"group": "line:1 · A · THB", "value": f"{total}.00"}]
    run = f"{report}/runs/{result['id']}"
    assert load_workbook(BytesIO(api.get(run + "/artifacts/xlsx").content)).active["B3"].value == total
    assert api.get(run + "/artifacts/pdf").content.startswith(b"%PDF")
    for action, target in (("line", "line_flex"), ("email", "email_xlsx")):
        sent = api.post(run + "/simulate", json={"operation": "simulate", "action_id": action})
        assert sent.status_code == 200, sent.text
        assert [(item["id"], item["status"]) for item in sent.json()["results"]] == [(target, "accepted")]
    assert api.post(run + "/deliver", json={"action_id": "line"}).status_code in (409, 422)
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(sim.Receipt)) == 2
        assert db.scalar(select(Delivery)) is None


DETAILS = "REF42 A 8 ชิ้น ราคา 1,000 THB"
CONFIRM = "ยืนยัน REF42"


def confirmed(reference="REF42", quantity=8, price="1000.00"):
    return {"intent": "confirm", "reference": reference, "currency": "THB",
            "items": [{"sku": "A", "quantity": quantity, "unit_price": price}]}


@pytest.fixture
def prep(shop, monkeypatch):
    """PREP01 run by hand each hour, with a model that reads REF42 and refuses input holding several orders."""
    import re
    from types import SimpleNamespace
    api, _, factory = shop
    p = SimpleNamespace(api=api, factory=factory, now=CLOCK, seen=[], down=False, wall=None)
    monkeypatch.setattr(convoflow, "now_utc", lambda: p.now)

    async def propose(task, instruction, texts, model):
        p.seen.append(texts)
        if p.down:
            raise TimeoutError
        refs = {ref for text in texts for ref in re.findall(r"REF[0-9]+", text)}
        cited = [i for i, text in enumerate(texts, 1) if "REF" in text]
        whole = re.search(r"A ([0-9]+) ชิ้น ราคา ([0-9,]+)", " ".join(texts))
        if len(refs) != 1 or not whole:
            return json.dumps({"status": "uncertain", "evidence": [1], "data": None})
        data = confirmed(refs.pop(), int(whole[1]), whole[2].replace(",", "") + ".00")
        if not any("ยืนยัน" in text for text in texts):
            data["intent"] = "proposal"
        return json.dumps({"status": "valid", "evidence": cited, "data": data})

    monkeypatch.setattr(business, "propose", propose)
    p.path = open_draft(api, gallery(api)["PREP01"])

    def say(key, minute, text, room=12, sender=None):
        with factory() as db:
            row = message(key, room, CLOCK + minute * MINUTE, text)
            if sender:
                row.sender_provider_id = sender
            db.add(row)

    def hour(count):
        p.now = CLOCK + timedelta(hours=count)
        p.seen.clear()
        return execute(api, p.path)

    p.say, p.hour = say, hour
    # The fixture's own messages are read first, so every later run holds only what the test says.
    p.now = CLOCK + MINUTE
    base = execute(api, p.path)["id"]
    p.queue = lambda: [item for item in api.get(QUEUE).json()["items"] if item["run_id"] > base]
    p.item = lambda run, position=0: f"{p.path}/runs/{run['id']}/proposals/orders/{position}"
    return p


QUEUE = "/api/admin/convoflow/workspaces/11/business-reviews"


def proposals(run):
    return run["logic"][0]["proposals"]


def test_order_and_confirmation_in_different_runs(prep):
    prep.say(401, 50, DETAILS)
    prep.say(402, 51, "REF42 A 99 ชิ้น ราคา 1 THB", room=11, sender=MEMBER)
    prep.hour(1)
    prep.say(403, 65, CONFIRM)
    prep.say(407, 66, "ไม่ทราบผู้ส่ง", room=11)
    # The step on its own sees the same earlier details as the whole workflow.
    prep.now = CLOCK + timedelta(hours=2)
    step = prep.api.post(prep.path + "/steps/orders/runs", json={"revision": 1})
    assert step.status_code == 201, step.text
    assert sorted(item["status"] for item in step.json()["entry"]["proposals"]) == ["uncertain", "valid"]
    second = prep.hour(2)
    assert [CONFIRM] in prep.seen and any(texts[:2] == [CONFIRM, DETAILS] for texts in prep.seen)
    assert not any("99" in text for texts in prep.seen for text in texts)
    position = [item["status"] for item in proposals(second)].index("valid")
    assert prep.api.post(prep.item(second, position), json={"version": 0, "reason": "reviewed"}).status_code == 200
    with prep.factory() as db:
        assert db.scalar(select(business.BusinessVersion)).data["confirmed_total"] == "8000.00"
    prep.say(404, 125, "ขอบคุณ")
    # Old context alone never becomes an order again, and ordinary chat never holds the window open.
    assert [item["status"] for item in proposals(prep.hour(3))] == ["uncertain"]
    assert prep.hour(4)["matched_count"] == 0 and not prep.seen


def test_scheduled_run_completes_an_order_from_the_previous_run(prep):
    from app import convoflow_worker as worker
    from app.convoflow_schedule_types import Job
    config = prep.api.get(prep.path + "/schedule").json()["config"]
    keep = {k: config[k] for k in ("frequency", "interval_minutes", "timezone", "generation")}
    prep.now = CLOCK
    assert prep.api.put(prep.path + "/schedule", json={**keep, "enabled": True, "revision": 1}).status_code == 200
    for hour, key, minute, text in ((1, 401, 50, DETAILS), (2, 403, 65, CONFIRM)):
        prep.say(key, minute, text)
        prep.now = CLOCK + timedelta(hours=hour)
        worker.enqueue_due(prep.now)
        worker.process(worker.claim(prep.now))
    with prep.factory() as db:
        run_id = db.scalar(select(Job.run_id).order_by(Job.id.desc()))
    item = proposals(prep.api.get(f"{prep.path}/runs/{run_id}").json())
    assert [(i["status"], i["data"]["intent"]) for i in item] == [("valid", "confirm")]


def test_new_order_is_read_without_the_old_one(prep):
    from app.convohub_registry_line import HubLineMessage
    prep.say(401, 50, "ยืนยัน REF41 A 1 ชิ้น ราคา 100 THB")
    prep.hour(1)
    prep.say(402, 65, "สวัสดี 5 โมง")
    prep.say(403, 125, "ยืนยัน REF42 A 8 ชิ้น ราคา 1,000 THB")
    prep.hour(2)
    run = prep.hour(3)
    assert prep.seen == [["ยืนยัน REF42 A 8 ชิ้น ราคา 1,000 THB"]]
    # Unsending an unrelated older message leaves the order's evidence intact.
    with prep.factory() as db:
        db.get(HubLineMessage, 402).status = "removed"
    approve(prep.api, prep.path, run)


def test_context_that_was_not_cited_can_be_unsent(prep):
    from app.convohub_registry_line import HubLineMessage
    prep.say(400, 40, "ราคาเท่าไร 5")
    prep.say(401, 50, DETAILS)
    prep.hour(1)
    prep.say(403, 65, CONFIRM)
    run = prep.hour(2)
    assert prep.seen[-1] == [CONFIRM, DETAILS, "ราคาเท่าไร 5", "ร้องเรียน CASE 50%", "สั่งซื้อ 2 ชิ้น"][:len(prep.seen[-1])]
    with prep.factory() as db:
        db.get(HubLineMessage, 400).status = "removed"
    assert prep.api.post(prep.item(run), json={"version": 0, "reason": "reviewed"}).status_code == 200


def test_unanswered_groups_are_read_next_time_without_repeats(prep, monkeypatch):
    monkeypatch.setattr(convoflow, "DECISION_CALL_LIMIT", 2)
    for i in range(5):
        prep.say(410 + i, 10 + i, f"ยืนยัน REF{60 + i} A 1 ชิ้น ราคา 100 THB", room=11, sender="U" + str(i).zfill(32))
    first = prep.hour(1)
    assert [item["status"] for item in proposals(first)].count("valid") == 2
    # The longest waiting customers go first.
    assert [texts[0][7:12] for texts in prep.seen] == ["REF60", "REF61"]
    assert len(prep.queue()) == 5
    prep.say(420, 65, "ยืนยัน REF70 A 1 ชิ้น ราคา 100 THB")
    second = prep.hour(2)
    assert [texts[0][7:12] for texts in prep.seen] == ["REF62", "REF63"]
    # The unanswered copies from the first run leave the queue and can no longer be retried.
    assert len(prep.queue()) == 6
    assert prep.api.post(prep.item(first, 2) + "/retry").status_code == 409
    prep.down = True
    prep.hour(3)
    prep.down = False
    prep.hour(4)
    assert [texts[0][7:12] for texts in prep.seen] == ["REF64", "REF70"]
    assert sorted(i["proposal"]["status"] for i in prep.queue()) == ["valid"] * 6
    assert prep.hour(5)["matched_count"] == 0 and second["matched_count"] == 6


def test_retry_uses_context_but_never_revives_an_old_order(prep, monkeypatch):
    prep.say(401, 50, DETAILS)
    prep.hour(1)
    monkeypatch.setattr(convoflow, "DECISION_CALL_LIMIT", 0)
    prep.say(403, 65, CONFIRM)
    run = prep.hour(2)
    assert proposals(run)[0]["status"] == "unavailable" and "context_ids" not in proposals(run)[0]
    result = prep.api.post(prep.item(run) + "/retry").json()
    assert result["status"] == "valid" and result["data"]["intent"] == "confirm"
    assert prep.hour(3)["logic"][0]["proposals"] == []
    prep.say(404, 185, "ขอบคุณ")
    run = prep.hour(4)
    assert prep.api.post(prep.item(run) + "/retry").json()["status"] == "uncertain"


def test_person_enters_an_order_the_ai_could_not_settle(prep):
    prep.say(401, 50, "ยืนยัน REF42 A 8 ชิ้น ราคา 1,000 THB")
    prep.say(402, 51, "ขอบคุณ")
    run = prep.hour(1)
    assert proposals(run)[0]["status"] == "uncertain"
    url, body = prep.item(run), {"version": 0, "reason": "read by hand", "correction": confirmed(), "evidence": [401]}
    refused = [{**body, "evidence": [402]}, {**body, "evidence": [401, 999]}, {**body, "correction": None},
               {**body, "correction": confirmed(quantity=9)}, {**body, "correction": {"reference": "REF42"}}]
    assert [prep.api.post(url, json=bad).status_code for bad in refused] == [422] * 5
    assert prep.api.post(url, json=body).json()["status"] == "confirmed"
    assert prep.api.post(url, json=body).json()["duplicate"]
    assert prep.api.get(url + "?reference=REF42").json()["version"] == 1
    assert prep.queue() == []
    with prep.factory() as db:
        row = db.scalar(select(business.BusinessVersion))
        assert row.data["confirmed_total"] == "8000.00" and row.evidence["evidence"] == [401]


def test_entered_order_must_cite_newer_messages_about_it(prep):
    prep.say(401, 50, "ยืนยัน REF42 A 8 ชิ้น ราคา 1,000 THB")
    prep.say(402, 51, "REF42 ไม่เอาแล้ว")
    url = prep.item(prep.hour(1))
    body = {"version": 0, "reason": "read by hand", "correction": confirmed()}
    for evidence in ([401], [402, 401]):
        assert prep.api.post(url, json={**body, "evidence": evidence}).status_code == 422


def test_earlier_context_never_pushes_out_new_messages():
    from types import SimpleNamespace
    rows = {key: SimpleNamespace(text="x" * size) for key, size in ((1, 5000), (2, 5000), (3, 1000), (4, 5000), (5, 1))}
    assert business.with_context([1, 2], [3, 4, 5], rows) == [1, 2, 3]
    rows = {key: SimpleNamespace(text="x") for key in range(50)}
    assert len(business.with_context([0], list(range(1, 50)), rows)) == 30
    assert len(business.with_context(list(range(35)), [40], rows)) == 35


def test_entered_order_cannot_skip_an_amendment(prep):
    prep.say(401, 50, DETAILS)
    prep.say(402, 51, "REF42 A 5 ชิ้น ราคา 1,000 THB")
    prep.say(403, 52, CONFIRM)
    prep.say(404, 53, "ขอบคุณ")
    url = prep.item(prep.hour(1))
    body = {"version": 0, "reason": "read by hand", "correction": confirmed()}
    assert prep.api.post(url, json={**body, "evidence": [403, 401]}).status_code == 422
    assert prep.api.post(url, json={**body, "correction": confirmed(quantity=5), "evidence": [403, 402]}).status_code == 200


def test_person_enters_an_order_from_two_runs(prep):
    prep.say(401, 50, DETAILS)
    prep.hour(1)
    prep.say(403, 65, CONFIRM)
    prep.say(404, 66, "ขอบคุณ")
    url = prep.item(prep.hour(2))
    shown = [m["id"] for m in prep.api.get(url).json()["messages"]]
    assert shown[:3] == [404, 403, 401]
    body = {"version": 0, "reason": "read by hand", "correction": confirmed(), "evidence": [403, 401]}
    assert prep.api.post(url, json=body).json()["status"] == "confirmed"
    # Chat the person did not choose is not part of the record.
    with prep.factory() as db:
        assert db.scalar(select(business.BusinessVersion)).evidence["input_ids"] == [403, 401]


@pytest.mark.parametrize("other", [False, True])
@pytest.mark.parametrize("action", ["approve", "reject"])
def test_a_closed_group_is_not_read_again(prep, monkeypatch, action, other):
    monkeypatch.setattr(convoflow, "DECISION_CALL_LIMIT", 0)
    prep.say(401, 50, "ยืนยัน REF42 A 8 ชิ้น ราคา 1,000 THB")
    if other:
        # Another customer still waits, so the next run covers the same period.
        prep.say(402, 51, "ยืนยัน REF43 A 1 ชิ้น ราคา 100 THB", room=11, sender=MEMBER)
    url = prep.item(prep.hour(1))
    body = {"version": 0, "reason": "by hand", "action": action}
    if action == "approve":
        body.update(correction=confirmed(), evidence=[401])
    assert prep.api.post(url, json=body).status_code == 200
    monkeypatch.setattr(convoflow, "DECISION_CALL_LIMIT", 12)
    assert prep.hour(2)["matched_count"] == (2 if other else 0)
    assert prep.seen == ([["ยืนยัน REF43 A 1 ชิ้น ราคา 100 THB"]] if other else [])
    assert len(prep.queue()) == other


def test_unusable_replies_are_tried_three_times(prep, monkeypatch):
    calls = []

    async def garbage(*args):
        calls.append(args)
        return ""

    monkeypatch.setattr(business, "propose", garbage)
    prep.say(401, 50, "ยืนยัน ก")
    for hour in range(1, 6):
        prep.hour(hour)
        assert len(prep.queue()) == 1
    # The fixture's older messages hold digits, so each attempt also tries them as context.
    assert len(calls) == 6


def test_busy_room_does_not_starve_a_waiting_customer(prep, monkeypatch):
    monkeypatch.setattr(convoflow, "DECISION_CALL_LIMIT", 1)
    prep.say(401, 10, "ยืนยัน REF42 A 8 ชิ้น ราคา 1,000 THB", room=11, sender="U" + "1" * 32)
    prep.say(402, 20, "ยืนยัน REF43 A 8 ชิ้น ราคา 1,000 THB")
    prep.say(403, 30, "สวัสดี", room=11, sender="U" + "2" * 32)
    prep.hour(1)
    assert prep.seen == [["ยืนยัน REF42 A 8 ชิ้น ราคา 1,000 THB"]]


def test_earlier_image_does_not_block_a_confirmation(prep, monkeypatch):
    from app.convohub_line_attachments import LineAttachment
    monkeypatch.setattr(convoflow, "DECISION_CALL_LIMIT", 1)
    prep.say(401, 10, DETAILS)
    prep.hour(1)
    prep.say(402, 65, "ยืนยัน REF50 A 1 ชิ้น ราคา 100 THB", room=11, sender="U" + "1" * 32)
    prep.say(403, 66, "")
    with prep.factory() as db:
        db.add(LineAttachment(message_id=403, kind="image", name="a.png", size=1, status="ready", updated_at=CLOCK))
    prep.say(404, 67, "ยืนยัน REF51 A 1 ชิ้น ราคา 100 THB", room=11, sender="U" + "2" * 32)
    prep.hour(2)
    monkeypatch.setattr(convoflow, "DECISION_CALL_LIMIT", 12)
    prep.say(405, 125, CONFIRM)
    items = proposals(prep.hour(3))
    assert {i["data"]["reference"] for i in items if i["status"] == "valid"} == {"REF42", "REF51"}


def test_unsent_message_returns_the_rest_of_its_group(prep):
    from app.convohub_registry_line import HubLineMessage
    prep.say(401, 50, "ยืนยัน REF42 A 8 ชิ้น ราคา 1,000 THB")
    prep.say(402, 51, "ขอบคุณ")
    assert proposals(prep.hour(1))[0]["status"] == "uncertain"
    prep.hour(2)
    with prep.factory() as db:
        db.get(HubLineMessage, 402).status = "removed"
    assert [item["status"] for item in proposals(prep.hour(3))] == ["valid"]
    assert len(prep.queue()) == 1
    assert prep.hour(4)["matched_count"] == 0


def test_other_extractions_still_reread_an_unclear_period(prep):
    template = gallery(prep.api)["PREP01"]
    next(n for n in template["definition"]["nodes"] if n["kind"] == "extract")["task"] = "service_request"
    prep.path = open_draft(prep.api, template)

    prep.say(401, 50, "แอร์เสีย")
    prep.hour(1)
    prep.say(402, 65, "ชั้น 3")
    prep.hour(2)
    assert any(texts[:2] == ["ชั้น 3", "แอร์เสีย"] for texts in prep.seen)
