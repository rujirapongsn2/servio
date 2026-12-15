"""T09/T10 with transactional PostgreSQL sources and a frozen clock. No providers."""
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app import convoflow, convoflow_incidents as hub
from app.convohub_registry_line import HubLineThread
from app.orm_models import ConversationMessage
from scripts.convoflow_event_schema import install
from tests.test_convoflow import CLOCK, client, message  # noqa: F401
from tests.test_convoflow_sources import shop, wa_message  # noqa: F401

BASE = "/api/admin/convoflow/workspaces/11/incidents/"
MINUTE = timedelta(minutes=1)


@pytest.fixture
def board(shop, monkeypatch):
    if not os.getenv("CONVOHUB_TEST_DATABASE_URL"):
        pytest.skip("PostgreSQL triggers required")
    api, actor, factory = shop
    with factory() as db:
        install(db.connection())
    now = [CLOCK]
    monkeypatch.setattr(convoflow, "now_utc", lambda: now[0])

    def advance(minutes):
        now[0] = CLOCK + minutes*MINUTE
        hub.dispatch(factory, now[0])

    return api, actor, factory, advance


def enable(api, channel, **kwargs):
    path = BASE+str(channel)
    result = api.put(path+"/rule", json={"enabled":True, **kwargs})
    assert result.status_code == 200, result.text
    return path


def incoming(channel, key, at, body="complaint", reply=False):
    role = "assistant" if reply else "user"
    if channel == 1:
        return message(key, 11, at, body, status="accepted" if reply else "received", role=role)
    if channel == 5:
        return wa_message(key, 11, at, body, status="delivered" if reply else "received", role=role)
    return ConversationMessage(id=key, conversation_id=11, role=role, content=body,
                               timestamp=at+timedelta(hours=7))


def one(api, path):
    items = api.get(path).json()["items"]
    assert len(items) == 1, api.get(path).text
    return items[0]


def actions(item):
    return [e["action"] for e in item["history"]]


def act(api, path, item, action, **kwargs):
    return api.post(path+"/"+str(item["id"]), json={"action":action,"revision":item["revision"],**kwargs})


@pytest.mark.parametrize("channel", [1, 5, 6])
def test_t09_t10_repeat_and_reply(board, channel):
    api, actor, factory, advance = board
    path = enable(api, channel)
    with factory() as db:
        db.add_all([incoming(channel, 101, CLOCK), incoming(channel, 102, CLOCK+MINUTE)])
    assert not api.get(path).json()["items"]
    advance(4)
    row = one(api, path)
    assert "complaint" in row["kinds"] and actions(row).count("attention") == 1
    assert not any(a.startswith("sla_") for a in actions(row))
    advance(5)
    advance(5)
    history = actions(one(api, path))
    assert history.count("sla_reply_1") == history.count("sla_ack_1") == 1
    with factory() as db:
        db.add(incoming(channel, 103, CLOCK+14*MINUTE, reply=True))
    advance(15)
    row = one(api, path)
    assert row["first_reply_at"] and not row["awaiting_since"]
    assert "sla_ack_2" in actions(row) and "sla_reply_2" not in actions(row)
    advance(30)
    assert actions(one(api, path)) == actions(row)


def test_claim_race_and_return(board, monkeypatch):
    from app import convohub_registry_line as line
    api, actor, factory, advance = board
    path = enable(api, 1)
    with factory() as db:
        db.add(incoming(1, 101, CLOCK))
    advance(0)
    item = one(api, path)
    from app.convoflow_incident_routes import Action, act as change
    from fastapi import HTTPException
    import asyncio

    def claim(user):
        try:
            asyncio.run(change(11, 1, item["id"], Action(action="claim", revision=item["revision"]), user))
            return 200
        except HTTPException as exc:
            return exc.status_code

    with ThreadPoolExecutor() as pool:
        assert sorted(pool.map(claim, ["owner", "manager"])) == [200,409]
    row = one(api, path)
    with factory() as db:
        assert db.get(HubLineThread, 11).operator_id == row["owner"]
    actor[0] = "owner" if row["owner"] == 1 else "manager"
    advance(5)
    advance(15)
    row = one(api, path)
    assert "sla_reply_1" in actions(row) and "sla_reply_2" in actions(row)
    assert "sla_ack_1" not in actions(row)
    monkeypatch.setattr(line, "active_binding", lambda *args: True)
    assert act(api, path, row, "return_ai", reason="resolved").status_code == 200
    advance(30)
    assert not api.get(path).json()["items"]
    assert "return_ai" in actions(one(api, path+"?closed=true"))
    with factory() as db:
        assert db.get(HubLineThread, 11).operator_id is None


def test_calendar():
    rule = hub.Rule(start=540, end=1020, weekdays=[0,1,2,3,4], holidays=["2026-12-14"])
    friday = datetime(2026,12,11,9,58)
    assert hub.deadline(rule, friday, 5*MINUTE) == datetime(2026,12,15,2,3)
    assert hub.working_time(rule, friday, datetime(2026,12,15,2,3)) == 5*MINUTE


@pytest.mark.parametrize("channel", [1, 5, 6])
def test_answered_before_due_and_source_rollback(board, channel):
    api, _, factory, advance = board
    path = enable(api, channel)
    with pytest.raises(RuntimeError):
        with factory() as db:
            db.add(incoming(channel, 101, CLOCK))
            db.flush()
            raise RuntimeError()
    with factory() as db:
        assert db.scalar(select(hub.Signal)) is None
        db.add(incoming(channel, 102, CLOCK, "hello"))
        db.flush()
        db.add(incoming(channel, 103, CLOCK+4*MINUTE, "ok", True))
    advance(16)
    assert api.get(path).json()["items"] == []
    assert one(api, path+"?closed=true")["reason"] == "answered"


def test_paused_transfer_approval_and_close(board):
    api, actor, factory, advance = board
    path = enable(api, 5, count_ai=False)
    with factory() as db:
        db.add(incoming(5, 101, CLOCK, "human agent"))
    advance(2)
    row = one(api, path)
    assert "human_requested" in row["kinds"]
    assert act(api, path, row, "assign", target=2).status_code == 422
    assert act(api, path, row, "claim").status_code == 200
    assert act(api, path, row, "claim").status_code == 409
    assert act(api, path, one(api,path), "pause", reason="holiday").status_code == 200
    with factory() as db:
        db.add(incoming(5, 102, CLOCK+3*MINUTE, "ok", True))
    advance(20)
    assert not one(api,path)["due_at"]
    assert act(api, path, one(api,path), "resume").status_code == 200
    advance(22)
    assert "sla_reply_1" not in actions(one(api,path))
    advance(23)
    assert "sla_reply_1" in actions(one(api,path))
    assert act(api, path, one(api,path), "transfer", target=3).status_code == 200
    actor[0] = "manager"
    advance(24)
    assert one(api,path)["owner"] == 3
    assert act(api, path, one(api,path), "approval", reason="check").status_code == 200
    assert act(api, path, one(api,path), "approve").status_code == 409
    actor[0] = "owner"
    assert act(api, path, one(api,path), "approve").status_code == 200
    actor[0] = "manager"
    assert act(api, path, one(api,path), "follow_up", minutes=2).status_code == 200
    advance(26)
    assert "follow_up" in actions(one(api,path))
    assert act(api,path,one(api,path),"close").status_code == 422
    assert act(api,path,one(api,path),"close",reason="done").status_code == 200
    actor[0] = "other"
    assert api.get(path).status_code == 404


def test_fallback_and_repeat(board):
    api, _, factory, advance = board
    path = enable(api, 6, repeat=10, quiet=6, vip=["web-1"])
    with factory() as db:
        db.add(incoming(6, 101, CLOCK, "hello"))
    advance(6)
    assert "vip" in one(api,path)["kinds"]
    assert "quiet" in actions(one(api,path))
    advance(15)
    row = one(api,path)
    assert any(e["failed"] for e in row["history"])
    assert "fallback" in actions(row)
    advance(24)
    assert actions(row) == actions(one(api,path))
    advance(25)
    assert actions(one(api,path)).count("sla_ack_2") == 2


def test_agent_signal_and_recovery(board, monkeypatch):
    api, _, factory, advance = board
    path = enable(api,1)
    data = {"kind":"ai_uncertain","room":12,"message":9}
    first = api.post(path+"/signals", json=data).json()
    assert first == api.post(path+"/signals", json=data).json()
    with monkeypatch.context() as broken:
        broken.setattr(hub, "consume", lambda *args: 1/0)
        advance(0)
    assert api.get(path).json()["failed"] == [first["id"]]
    assert api.post(f"{path}/signals/{first['id']}/retry").status_code == 200
    advance(1)
    assert one(api,path)["kinds"] == ["ai_uncertain"]


def test_approved_high_order(board, monkeypatch):
    from tests.test_convoflow_sources import flow
    from tests.test_convoflow_graph import save
    from tests.test_convoflow_business import run
    from app import convoflow_business as business
    import json

    api, _, factory, advance = board
    with factory() as db:
        db.add(message(201, 12, CLOCK-MINUTE, "confirm REF42 A 8 x 1000 THB"))
    path = enable(api,1,high={"THB":"8000.00"})

    async def propose(*args):
        return json.dumps({"status":"valid","evidence":[1],"data":{"intent":"confirm","reference":"REF42",
                          "currency":"THB","items":[{"sku":"A","quantity":8,"unit_price":"1000.00"}]}})

    monkeypatch.setattr(business, "propose", propose)
    workflow = save(api,flow({"kind":"accounts","channel_ids":[1]},words=["REF42"],
                          extra=[{"kind":"extract","task":"order","id":"ex"}],
                          edges=[{"source":"keyword","target":"ex"}]))
    url, _ = run(api,workflow)
    assert not api.get(path).json()["items"]
    for _ in range(2):
        assert api.post(url+"/proposals/ex/0",json={"version":0,"reason":"confirmed"}).status_code == 200
    advance(1)
    assert set(one(api,path)["kinds"]) == {"high_order","order_confirmed"}


def test_ai_error_and_no_outbound_loop(board):
    api, _, factory, advance = board
    web = enable(api,6)
    line = enable(api,1)
    with factory() as db:
        db.add(incoming(6, 101, CLOCK, "hello"))
        error = incoming(6, 102, CLOCK+MINUTE, "error", True)
        error.agent_name = "servio:ai_failed"
        db.add(error)
        db.add(incoming(1, 101, CLOCK, "complaint", True))
    advance(2)
    assert not api.get(line).json()["items"]
    for _ in range(2):
        hub.agent_signal(factory, 1, 12, 9, "ai_failed")
    advance(5)
    assert one(api,line)["kinds"] == ["ai_failed"]
    item = one(api,web)
    assert "ai_failed" in item["kinds"] and "sla_reply_1" in actions(item)


def test_web_claim_live_only(board,monkeypatch):
    from app.session_manager import SessionInfo, session_manager
    api, _, factory, advance = board
    path = enable(api,6)
    with factory() as db:
        db.add(incoming(6,101,CLOCK))
    advance(0)
    row = one(api,path)
    assert act(api,path,row,"claim").status_code == 409
    live = SessionInfo(session_id="web-1", start_time=0, last_message_time=0, team_agent_id=7,
                       api_key_id=20,channel_type="web_widget")
    monkeypatch.setitem(session_manager.sessions,"web-1",live)
    monkeypatch.setitem(session_manager.active_helpers,"web-1",object())
    assert act(api,path,row,"claim").status_code == 200
    assert live.mode == "MANUAL" and live.operator_username == "owner"
    assert act(api,path,one(api,path),"return_ai",reason="done").status_code == 200
    assert live.mode == "AI" and live.operator_username is None


def test_withdrawn_and_disabled_gap(board):
    from app.convohub_registry_line import HubLineMessage
    api, _, factory, advance = board
    path = enable(api,1)
    with factory() as db:
        db.add(incoming(1,101,CLOCK,"hello"))
    advance(1)
    with factory() as db:
        db.get(HubLineMessage,101).status = "removed"
    advance(5)
    assert not api.get(path).json()["items"]
    with factory() as db:
        db.add(incoming(1,102,CLOCK+6*MINUTE,"hello"))
    advance(6)
    assert api.put(path+"/rule",json={"revision":1,"enabled":False}).status_code == 200
    with factory() as db:
        db.add(incoming(1,103,CLOCK+7*MINUTE,"ok",True))
    enable(api,1,revision=2)
    advance(14)
    assert not api.get(path).json()["items"]


def test_native_takeover_cancels_ack_only(board):
    from types import SimpleNamespace
    api, _, factory, advance = board
    paths = [enable(api,channel) for channel in (1,5,6)]
    with factory() as db:
        for channel in (1,5,6):
            db.add(incoming(channel,101,CLOCK))
    advance(1)
    from app.convohub_whatsapp import WhatsAppThread
    with factory() as db:
        for model in (HubLineThread,WhatsAppThread):
            db.get(model,11).operator_id = 1
    hub.web_mode(SimpleNamespace(api_key_id=20,team_agent_id=7,session_id="web-1"),"owner")
    advance(5)
    for path in paths:
        item = one(api,path)
        assert item["owner"] == 1 and "sla_reply_1" in actions(item) and "sla_ack_1" not in actions(item)


def test_pending_reply_prevents_false_escalation(board):
    api, _, factory, advance = board
    path = enable(api,1)
    with factory() as db:
        db.add(incoming(1,101,CLOCK,"hello"))
        db.flush()
        db.add(incoming(1,102,CLOCK+MINUTE,"done",True))
    with factory() as db:
        hub.process_channel(db,1,CLOCK+15*MINUTE,limit=1)
    assert not any(a.startswith("sla_") for a in actions(one(api,path)))
    advance(16)
    assert not api.get(path).json()["items"]


def test_business_hours_hold_overdue_escalations(board):
    api, _, factory, advance = board
    # CLOCK is 19:00 Bangkok. The first reminder is due during the last ten minutes of this shift.
    path = enable(api, 1, start=540, end=1150)
    with factory() as db:
        db.add(incoming(1, 101, CLOCK, "hello"))
    advance(0)
    advance(20)
    assert not any(a.startswith("sla_") for a in actions(one(api, path)))
    advance(840)  # Next opening, 09:00 Bangkok
    assert "sla_reply_1" in actions(one(api, path))
    advance(845)
    assert "sla_reply_2" in actions(one(api, path))


def test_rule_and_queue_permissions(board):
    api, actor, factory, advance = board
    path = enable(api, 1, team=[3])
    assert api.put(path+"/rule", json={"enabled":True}).status_code == 409
    assert api.put(path+"/rule", json={"timezone":"bad/zone"}).status_code == 422
    actor[0] = "manager"
    assert api.put(path+"/rule", json={"enabled":False,"revision":1}).status_code == 403
    assert api.get(path).json()["rule"] is None
    assert api.get(BASE+"6").status_code == 404
    assert {item["id"] for item in api.get("/api/admin/convoflow/incident-channels").json()} == {1,5}
    with factory() as db:
        db.add(incoming(1,101,CLOCK))
    advance(0)
    assert act(api,path,one(api,path),"claim").status_code == 200
    from app.convohub_registry import WorkspaceAccess
    with factory() as db:
        db.delete(db.get(WorkspaceAccess,(1,3)))
    assert api.get(path).status_code == 404
    actor[0] = "owner"
    advance(2)
    assert act(api,path,one(api,path),"claim").status_code == 200
    assert one(api,path)["owner"] == 1


def test_older_reply_does_not_cancel_new_wait(board):
    api, _, factory, advance = board
    path = enable(api, 5)
    with factory() as db:
        db.add(incoming(5,101,CLOCK,"hello"))
        db.flush()
        db.add(incoming(5,102,CLOCK+3*MINUTE,"more"))
    advance(3)
    with factory() as db:
        db.add(incoming(5,103,CLOCK+MINUTE,"older",True))
    advance(5)
    row = one(api,path)
    assert row["awaiting_since"] == (CLOCK+3*MINUTE).isoformat()
    assert "sla_reply_1" not in actions(row)
    advance(8)
    assert "sla_reply_1" in actions(one(api,path))


@pytest.mark.parametrize("channel", [5,6])
def test_claim_race_other_channels(board, monkeypatch, channel):
    import asyncio
    from fastapi import HTTPException
    from app.convoflow_incident_routes import Action, act as change
    from app.convohub_registry import WorkspaceAccess
    from app.convohub_whatsapp import WhatsAppThread
    from app.orm_models import TeamUserMembership
    from app.session_manager import SessionInfo, session_manager

    api, _, factory, advance = board
    path = enable(api, channel)
    with factory() as db:
        if channel == 6:
            db.add(WorkspaceAccess(channel_id=6,user_id=3,role="manager"))
            db.add(TeamUserMembership(admin_id=3,team_agent_id=7,role="operator"))
            live = SessionInfo(session_id="web-1", start_time=0, last_message_time=0, team_agent_id=7,
                               api_key_id=20, channel_type="web_widget")
            monkeypatch.setitem(session_manager.sessions,"web-1",live)
            monkeypatch.setitem(session_manager.active_helpers,"web-1",object())
        db.add(incoming(channel,101,CLOCK))
    advance(0)
    item = one(api,path)

    def claim(user):
        try:
            asyncio.run(change(11, channel, item["id"], Action(action="claim",revision=item["revision"]), user))
            return 200
        except HTTPException as exc:
            return exc.status_code

    with ThreadPoolExecutor() as pool:
        assert sorted(pool.map(claim, ["manager","owner"])) == [200,409]
    advance(5)
    current = one(api,path)
    assert actions(current).count("takeover") == 1
    assert "sla_ack_1" not in actions(current) and "sla_reply_1" in actions(current)
    if channel == 6:
        assert live.operator_username == {1:"owner",3:"manager"}[current["owner"]]
    else:
        with factory() as db:
            assert db.get(WhatsAppThread,11).operator_id == current["owner"]


def test_worker_rollback_and_competing_consumers(board):
    api, _, factory, advance = board
    path = enable(api,1)
    with factory() as db:
        db.add(incoming(1,101,CLOCK))
    with pytest.raises(RuntimeError):
        with factory() as db:
            hub.process_channel(db,1,CLOCK)
            raise RuntimeError()
    assert not api.get(path).json()["items"]
    with ThreadPoolExecutor() as pool:
        list(pool.map(lambda _:hub.dispatch(factory,CLOCK+5*MINUTE),range(2)))
    advance(5)
    item = one(api,path)
    assert actions(item).count("attention") == 1
    assert len([e for e in item["history"] if e["action"].startswith("sla_") and e["target"]]) == 1
