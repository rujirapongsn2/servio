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
    # Live validation can already close an answered room before the receipt is dequeued.
    assert not api.get(path).json()["items"]
    assert not any(a.startswith("sla_") for a in actions(one(api,path+"?closed=true")))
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


def episode(board, channel=1, **options):
    api, actor, factory, advance = board
    path = enable(api, channel, **options)
    with factory() as db:
        db.add(incoming(channel, 101, CLOCK))
    advance(0)
    return api, actor, factory, advance, path


def test_poison_signal_does_not_block_or_reopen(board, monkeypatch):
    api, _, factory, advance = board
    path = enable(api, 1)
    with factory() as db:
        db.add(incoming(1, 101, CLOCK))
    with monkeypatch.context() as broken:
        broken.setattr(hub, "consume", lambda *args, **kwargs: 1/0)
        advance(0)
    sid = api.get(path).json()["failed"][0]
    with factory() as db:
        db.add(incoming(1, 102, CLOCK+MINUTE))
    advance(16)
    row = one(api, path)
    assert {"sla_reply_2", "sla_ack_2"} <= set(actions(row))
    assert act(api, path, row, "close", reason="done").status_code == 200
    assert api.post(f"{path}/signals/{sid}/retry").status_code == 409
    advance(17)
    assert not api.get(path).json()["items"]


def test_close_rechecks_unconsumed_input(board):
    api, _, factory, advance, path = episode(board)
    row = one(api, path)
    with factory() as db:
        db.add(incoming(1, 102, CLOCK+MINUTE))
    assert act(api, path, row, "close", reason="done").status_code == 409
    advance(2)
    assert one(api, path)["id"] == row["id"]


def test_batch_queries_and_sla_under_continuous_input(board):
    from sqlalchemy import event
    api, _, factory, advance = board
    path = enable(api, 1)
    with factory() as db:
        engine = db.get_bind()
        db.add_all(incoming(1, 101+i, CLOCK, "hello") for i in range(200))
    queries = []
    def count(*args):
        queries.append(args[2])
    event.listen(engine, "before_cursor_execute", count)
    try:
        advance(10)
        first = len(queries)
        queries.clear()
        advance(11)
        print("Incident SQL", first, len(queries))
        assert max(first, len(queries)) < 80
    finally:
        event.remove(engine, "before_cursor_execute", count)
    row = one(api, path)
    assert actions(row).count("sla_ack_1") == 1
    assert next(e["at"] for e in row["history"] if e["action"] == "sla_reply_1") == (CLOCK+10*MINUTE).isoformat()


@pytest.mark.parametrize("channel", [1,5])
def test_transfer_before_worker_preserves_approval(board, channel):
    api, actor, _, advance, path = episode(board, channel)
    assert act(api, path, one(api,path), "claim").status_code == 200
    assert act(api, path, one(api,path), "transfer", target=3).status_code == 200
    actor[0] = "manager"
    assert act(api, path, one(api,path), "approval", reason="check").status_code == 200
    advance(1)
    row = one(api,path)
    assert row["status"] == "approval" and row["owner"] == 3 and actions(row).count("takeover") == 1
    actor[0] = "owner"
    assert act(api,path,row,"approve").status_code == 200
    assert act(api,path,row,"approve").status_code == 409


def test_web_claim_before_first_message_and_release(board):
    from types import SimpleNamespace
    api, _, factory, advance = board
    path = enable(api, 6)
    session = SimpleNamespace(api_key_id=20, team_agent_id=7, session_id="web-1")
    hub.web_mode(session, "owner")
    advance(0)
    with factory() as db:
        db.add(incoming(6,101,CLOCK))
    advance(5)
    row = one(api,path)
    assert row["owner"] == 1 and "sla_ack_1" not in actions(row)
    hub.web_mode(session, None)
    advance(6)
    assert not one(api,path)["owner"]
    advance(10)
    assert "sla_ack_1" in actions(one(api,path))


def test_revoked_owner_restarts_ack(board):
    from app.convohub_registry import WorkspaceAccess
    api, actor, factory, advance, path = episode(board)
    actor[0] = "manager"
    assert act(api,path,one(api,path),"claim").status_code == 200
    advance(1)
    with factory() as db:
        db.delete(db.get(WorkspaceAccess,(1,3)))
    actor[0] = "owner"
    advance(2)
    row = one(api,path)
    assert not row["owner"] and not row["acknowledged_at"] and "revoked" in actions(row)
    advance(7)
    assert "sla_ack_1" in actions(one(api,path))


def test_two_high_orders_one_room_and_replay(board):
    from app.convoflow_business import BusinessVersion
    api, _, factory, advance = board
    path = enable(api,1,high={"THB":"100"})
    with factory() as db:
        for i, src in [(1,9),(2,3)]:
            db.add(BusinessVersion(record_id=str(i),version=1,workspace_id=11,workflow_id=1,run_id=1,
                actor_id=1,at=CLOCK,task="order",status="confirmed",source_at=CLOCK,event_key=str(i),
                evidence={"account":["line",1],"room":12,"evidence":[src]},
                data={"currency":"THB","confirmed_total":"500"},reason="fixture"))
    advance(0)
    with factory() as db:
        for receipt in db.scalars(select(hub.Signal).where(hub.Signal.kind == "high_order")):
            receipt.state = "pending"
    advance(1)
    row = one(api,path)
    assert actions(row).count("attention") == actions(row).count("high_order") == 2
    assert len({e["detail"] for e in row["history"] if e["action"]=="attention"}) == 2


def test_withdraw_oldest_recomputes_urgency_and_both_clocks(board):
    from app.convohub_registry_line import HubLineMessage
    api, _, factory, advance, path = episode(board)
    with factory() as db:
        db.add(incoming(1,102,CLOCK+MINUTE,"hello"))
    advance(1)
    with factory() as db:
        db.get(HubLineMessage,101).status = "removed"
    advance(5)
    row = one(api,path)
    assert "complaint" not in row["kinds"] and row["priority"] == "normal"
    assert not any(k.startswith("sla_") for k in actions(row))
    advance(6)
    assert {"sla_ack_1","sla_reply_1"} <= set(actions(one(api,path)))


def test_followup_created_during_pause(board):
    api, _, _, advance, path = episode(board)
    advance(1)
    assert act(api,path,one(api,path),"pause",reason="hold").status_code == 200
    advance(31)
    assert act(api,path,one(api,path),"follow_up",minutes=5).status_code == 200
    advance(41)
    assert act(api,path,one(api,path),"resume").status_code == 200
    assert one(api,path)["timers"]["follow_up"][0] == (CLOCK+46*MINUTE).isoformat()
    advance(46)
    assert any(e["action"]=="follow_up" and e["target"] for e in one(api,path)["history"])


def test_new_input_while_paused(board):
    api, _, factory, advance, path = episode(board)
    assert act(api,path,one(api,path),"claim").status_code == 200
    with factory() as db:
        db.add(incoming(1,102,CLOCK+MINUTE,"ok",True))
    advance(1)
    assert act(api,path,one(api,path),"pause",reason="hold").status_code == 200
    with factory() as db:
        db.add(incoming(1,103,CLOCK+31*MINUTE))
    advance(41)
    assert act(api,path,one(api,path),"resume").status_code == 200
    assert one(api,path)["timers"]["reply"][0] == (CLOCK+46*MINUTE).isoformat()


def test_disconnect_releases_web_claim(board, monkeypatch):
    import asyncio
    from app.session_manager import SessionInfo, session_manager
    api, _, _, advance, path = episode(board, 6)
    live = SessionInfo(session_id="web-1", start_time=0, last_message_time=0, team_agent_id=7,
                       api_key_id=20,channel_type="web_widget")
    monkeypatch.setitem(session_manager.sessions,"web-1",live)
    monkeypatch.setitem(session_manager.active_helpers,"web-1",object())
    assert act(api,path,one(api,path),"claim").status_code == 200

    async def disconnect():
        session_manager.disconnect("web-1")

    asyncio.run(disconnect())
    advance(1)
    row = one(api,path)
    assert row["owner"] is None and "ack" in row["timers"] and "released" in actions(row)


def test_incident_watchdog_independent_of_scheduler(board):
    from app import convoflow_monitor as monitor
    api, _, factory, advance = board
    enable(api, 1)
    with factory() as db:
        monitor.pulse(db, CLOCK)
        assert monitor.check(db, CLOCK, None) == "incident_missing"
    advance(0)
    later = CLOCK + timedelta(seconds=91)
    with factory() as db:
        monitor.pulse(db, later)
        assert monitor.check(db, later, "healthy") == "incident_stale"
        assert "incidents" not in monitor.health(db, later, workflows=[])
    advance(2)
    with factory() as db:
        assert monitor.check(db, CLOCK+2*MINUTE, "incident_stale") == "healthy"
        db.add(incoming(1,101,CLOCK))
        db.flush()
        receipt = db.scalar(select(hub.Signal))
        receipt.at = CLOCK
        db.flush()
        info = monitor.health(db, CLOCK+2*MINUTE)
        assert info["status"] == "incident_overdue" and info["incidents"][0]["pending_age"] == 120
        receipt.state = "failed"
        db.flush()
        assert monitor.check(db, CLOCK+2*MINUTE, None) == "incident_failed"
        receipt.state = "pending"
    advance(3)
    with factory() as db:
        now = CLOCK + 7*MINUTE
        monitor.pulse(db, now)
        db.get(hub.IncidentPulse,1).seen_at = now
        db.flush()
        info = monitor.health(db, now)
        assert info["status"] == "incident_overdue" and info["incidents"][0]["timer_age"] == 120
    advance(7)
    with factory() as db:
        assert monitor.check(db, now, "incident_overdue") == "healthy"


def test_batch_fallback_isolates_one_failure_across_accounts(board, monkeypatch):
    from time import monotonic
    api, _, factory, advance = board
    paths = [enable(api, channel) for channel in (1,5,6)]
    with factory() as db:
        for channel in (1,5,6):
            db.add_all(incoming(channel,101+i,CLOCK,"hello") for i in range(200))
    original = hub.consume

    def fail_one(db, scope, signal, *args):
        if scope.channel_id == 1 and signal.source_id == 103:
            raise ValueError("fixture")
        original(db, scope, signal, *args)

    monkeypatch.setattr(hub, "consume", fail_one)
    start = monotonic()
    advance(10)
    print("Three accounts first dispatch ms", round(1000*(monotonic()-start)))
    for path in paths:
        row = one(api,path)
        assert actions(row).count("sla_ack_1") == actions(row).count("sla_reply_1") == 1
    assert len(api.get(paths[0]).json()["failed"]) == 1
    advance(11)
    for path in paths:
        assert actions(one(api,path)).count("sla_ack_1") == 1


def test_withdrawal_behind_batch_cutoff(board):
    from app.convohub_registry_line import HubLineMessage
    api, _, factory, advance, path = episode(board)
    with factory() as db:
        db.add(incoming(1,102,CLOCK+MINUTE,"hello"))
        db.flush()
        db.get(HubLineMessage,101).status = "removed"
    with factory() as db:
        hub.process_channel(db,1,CLOCK+5*MINUTE,limit=1)
    row = one(api,path)
    assert row["priority"] == "normal" and "sla_ack_1" not in actions(row)
    advance(6)
    assert actions(one(api,path)).count("source_removed") == 1


def test_unreadable_timer_retries_without_rolling_back_other_rooms(board, monkeypatch):
    from app import convoflow_monitor as monitor
    api, _, factory, advance = board
    path = enable(api,1)
    with factory() as db:
        db.add_all(message(100+room,room,CLOCK,"complaint") for room in (11,12))
    original = hub.reconcile_inputs

    def unreadable(db, scope, case, now):
        if case.room == 11:
            raise ValueError("fixture")
        original(db, scope, case, now)

    with monkeypatch.context() as broken:
        broken.setattr(hub, "reconcile_inputs", unreadable)
        advance(7)
    rooms = {row["room"]:row for row in api.get(path).json()["items"]}
    assert "sla_ack_1" not in actions(rooms[11]) and "sla_ack_1" in actions(rooms[12])
    with factory() as db:
        assert monitor.incident_health(db,CLOCK+7*MINUTE)[0]["timer_age"] == 120
    advance(8)
    for row in api.get(path).json()["items"]:
        assert actions(row).count("sla_ack_1") == 1


def test_web_chat_assignment_requires_team_operator(board):
    from app.convohub_registry import WorkspaceAccess
    from app.orm_models import TeamUserMembership
    api, _, factory, advance = board
    path = enable(api, 6)
    with factory() as db:
        db.add(WorkspaceAccess(channel_id=6, user_id=3, role="operator"))
        db.add(incoming(6, 101, CLOCK))
    advance(0)

    def assignable():
        return {s["id"]: s["assignable"] for s in api.get(path).json()["staff"]}

    assert assignable() == {1:True, 3:False}
    assert act(api, path, one(api, path), "assign", target=3).status_code == 422
    with factory() as db:
        db.add(TeamUserMembership(admin_id=3, team_agent_id=7, role="operator"))
    assert assignable() == {1:True, 3:True}
    assert act(api, path, one(api, path), "assign", target=3).status_code == 200
    advance(1)
    row = one(api, path)
    assert row["assigned"] == 3 and "revoked" not in actions(row)


def test_deleted_channel_does_not_hold_the_watchdog_alert(board):
    from app import convoflow_monitor as monitor
    from app.convohub_registry import HubChannel
    api, _, factory, advance = board
    enable(api, 1)
    enable(api, 5)
    advance(0)
    with factory() as db:
        db.get(HubChannel, 1).deleted_at = CLOCK
    advance(2)
    now = CLOCK+2*MINUTE
    with factory() as db:
        monitor.pulse(db, now)
        info = monitor.health(db, now)
        assert info["status"] == "healthy" and [r["channel"] for r in info["incidents"]] == [5]
        assert monitor.health(db, now+2*MINUTE)["incidents"][0]["status"] == "stale"
