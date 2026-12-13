"""P2.4.2 WhatsApp AI replies: binding a Workspace Team Agent, answering in AI mode, discarding stale answers."""
import asyncio
import json
import threading
import time
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select

from app import convohub_whatsapp as wa, convohub_whatsapp_agent as agent, omnichannel_ledger as ledger
from app.convohub_line_products import LineAgentReply
from app.convohub_registry import WorkspaceAccess
from app.omnichannel_consent import record_consent
from app.orm_models import Admin
from app.workspace_teams import WorkspaceTeam
from test_convohub_whatsapp_send import (  # noqa: F401  hub and sender are fixtures
    CUSTOMER, hub, inbound, outbound, post, postgres_only, sender, take_over, thread_id,
)

ROOT = "/api/admin/workspaces/1/whatsapp"


@pytest.fixture
def bot(sender, monkeypatch):
    api, actor, get_db, account, meta = sender
    monkeypatch.setattr(agent, "get_db", get_db)
    api.app.include_router(agent.router, prefix="/api/admin")
    model = AsyncMock(return_value=LineAgentReply("Agent answer"))
    monkeypatch.setattr(agent, "reply_workspace_team", model)
    with get_db() as db:
        db.add(WorkspaceTeam(id=1, workspace_id=1, name="Support", members=[{"name": "Help", "instructions": "Help."}]))
        db.add(WorkspaceTeam(id=2, workspace_id=2, name="Other shop", members=[{"name": "X", "instructions": "X."}]))
    channel = account["numbers"][0]["channel_id"]
    bound = api.put(f"{ROOT}/channels/{channel}/agent", json={"team_id": 1})
    assert bound.status_code == 200, bound.text
    return api, actor, get_db, account, meta, model


def sent_bodies(meta):
    return [json.loads(request.content)["text"]["body"] for request in meta.requests]


def test_a_bound_team_answers_the_newest_text_once(bot):
    api, _, get_db, account, meta, model = bot
    payload = {"object": "whatsapp_business_account", "entry": [{"id": "WABA_TEST_1", "changes": [{
        "field": "messages", "value": {"metadata": {"phone_number_id": "PHONE_TEST_A"}, "messages": [
            {"from": CUSTOMER, "id": f"wamid.IN{n}", "timestamp": str(int(time.time())), "type": "text",
             "text": {"body": f"question {n}"}} for n in (1, 2)]}}]}]}
    assert post(api, account, payload).json()["messages"] == 2
    model.assert_awaited_once()
    team, context = model.await_args.args
    assert team.name == "Support"
    assert context == [{"role": "user", "content": "question 1"}, {"role": "user", "content": "question 2"}]
    assert sent_bodies(meta) == ["Agent answer"]
    assert json.loads(meta.requests[0].content)["to"] == CUSTOMER
    reply, = outbound(get_db)
    assert (reply.sender_id, reply.status, reply.wamid, reply.details) == (None, "accepted", "wamid.OUT1", {"agent_team": 1})

    thread = thread_id(get_db)
    chat = api.get(f"{ROOT}/threads/{thread}").json()
    assert (chat["mode"], chat["can_enable_ai"]) == ("AI", False)
    assert chat["messages"][-1]["sender"] is None
    with get_db() as db:
        ledger.sync(db)
        event = db.scalar(select(ledger.ConversationEventRecord).where(
            ledger.ConversationEventRecord.provider_event_id == "wamid.OUT1"))
    assert event.sender_type == "ai"


def test_manual_rooms_media_and_opted_out_customers_get_no_ai_answer(bot):
    api, _, get_db, account, meta, model = bot
    inbound(api, account, "wamid.IN1")
    thread = thread_id(get_db)
    assert take_over(api, thread).json() == {"mode": "MANUAL"}
    inbound(api, account, "wamid.IN2")
    assert model.await_count == 1, "a room an operator took over is answered by people"
    assert api.delete(f"{ROOT}/threads/{thread}/operator").status_code == 200
    inbound(api, account, "wamid.IN3")
    assert model.await_count == 1, "a released room stays manual"
    chat = api.get(f"{ROOT}/threads/{thread}").json()
    assert (chat["mode"], chat["can_enable_ai"]) == ("MANUAL", True)

    assert api.put(f"{ROOT}/threads/{thread}/mode", json={"mode": "AI"}).json() == {"mode": "AI"}
    image = {"object": "whatsapp_business_account", "entry": [{"id": "WABA_TEST_1", "changes": [{
        "field": "messages", "value": {"metadata": {"phone_number_id": "PHONE_TEST_A"}, "messages": [
            {"from": CUSTOMER, "id": "wamid.IMG", "timestamp": str(int(time.time())), "type": "sticker",
             "sticker": {"id": "MEDIA_X"}}]}}]}]}
    assert post(api, account, image).json()["messages"] == 1
    assert model.await_count == 1, "only customer text is answered by AI"
    inbound(api, account, "wamid.IN4")
    assert model.await_count == 2, "a room returned to AI is answered again"

    with get_db() as db:
        record_consent(db, db.get(wa.HubChannel, account["numbers"][0]["channel_id"]), 1, CUSTOMER, "opted_out", "staff")
    inbound(api, account, "wamid.IN5")
    assert model.await_count == 2, "an opted-out customer is not answered, and the model is not paid for"
    assert len(meta.requests) == 2


def change_room(get_db, thread):
    with get_db() as db:
        row = db.get(wa.WhatsAppThread, thread)
        row.operator_id, row.mode, row.generation = 1, "MANUAL", str(uuid4())


def bump_team(get_db, _):
    with get_db() as db:
        db.get(WorkspaceTeam, 1).revision += 1


def newer_message(get_db, thread):
    with get_db() as db:
        row = db.get(wa.WhatsAppThread, thread)
        db.add(wa.WhatsAppMessage(channel_id=row.channel_id, thread_id=thread, role="user", wamid="wamid.LATE",
                                  message_type="text", text="one more thing", status="received",
                                  occurred_at=wa.now(), received_at=wa.now()))


def opt_out(get_db, thread):
    with get_db() as db:
        row = db.get(wa.WhatsAppThread, thread)
        record_consent(db, db.get(wa.HubChannel, row.channel_id), 1, CUSTOMER, "opted_out", "staff")


@pytest.mark.parametrize("change", [change_room, bump_team, newer_message, opt_out],
                         ids=["takeover", "team edited", "newer message", "opt-out"])
def test_an_answer_is_discarded_when_the_room_changes_during_generation(bot, change):
    api, _, get_db, account, meta, model = bot
    inbound(api, account, "wamid.IN0")
    assert len(meta.requests) == 1
    thread = thread_id(get_db)

    async def changed_while_thinking(*_):
        change(get_db, thread)
        return LineAgentReply("Stale answer")

    model.side_effect = changed_while_thinking
    inbound(api, account, "wamid.IN1")
    assert model.await_count == 2
    assert sent_bodies(meta) == ["Agent answer"], "a stale answer is never sent"
    assert len(outbound(get_db)) == 1, "a stale answer is not stored"


def test_a_failing_model_sends_nothing_and_keeps_the_message(bot):
    api, _, get_db, account, meta, model = bot
    model.side_effect = RuntimeError("model down")
    inbound(api, account, "wamid.IN1")
    assert meta.requests == [] and outbound(get_db) == []
    assert [m["text"] for m in api.get(f"{ROOT}/threads/{thread_id(get_db)}").json()["messages"]] == ["hello"]


def test_only_managers_bind_teams_of_their_own_workspace(bot):
    api, actor, get_db, account, _, model = bot
    channel = account["numbers"][0]["channel_id"]
    path = f"{ROOT}/channels/{channel}/agent"
    assert api.get(path).json() == {"team_id": 1, "teams": [{"id": 1, "name": "Support"}]}
    assert api.put(path, json={"team_id": 2}).status_code == 404, "a team of another Workspace cannot be bound"
    with get_db() as db:
        db.add(Admin(id=3, username="user3", password_hash="unused"))
        db.flush()
        db.add(WorkspaceAccess(channel_id=channel, user_id=3, role="operator"))
    actor[0] = "user3"
    assert api.get(path).status_code == 404 and api.put(path, json={"team_id": None}).status_code == 404
    actor[0] = "owner"
    assert api.put(path, json={"team_id": None}).json()["team_id"] is None
    inbound(api, account, "wamid.IN1")
    model.assert_not_called()
    assert api.get(f"{ROOT}/threads/{thread_id(get_db)}").json()["mode"] == "MANUAL"
    assert api.put(f"{ROOT}/threads/{thread_id(get_db)}/mode", json={"mode": "AI"}).status_code == 409


@pytest.mark.parametrize("handover", [
    lambda api, thread, channel: (take_over(api, thread), api.put(f"{ROOT}/threads/{thread}/mode", json={"mode": "AI"})),
    lambda api, thread, channel: (api.delete(f"{ROOT}/threads/{thread}/operator"),
                                  api.put(f"{ROOT}/threads/{thread}/mode", json={"mode": "AI"})),
    lambda api, thread, channel: api.put(f"{ROOT}/channels/{channel}/agent", json={"team_id": 1}),
], ids=["taken over and handed back", "released and handed back", "team bound again"])
def test_a_job_started_before_a_handover_is_discarded_even_if_the_room_is_back_on_ai(bot, monkeypatch, handover):
    import asyncio
    api, _, get_db, account, meta, model = bot
    jobs = []
    monkeypatch.setattr(agent, "reply_all", AsyncMock(side_effect=jobs.extend))
    inbound(api, account, "wamid.IN1")
    thread, channel = thread_id(get_db), account["numbers"][0]["channel_id"]
    handover(api, thread, channel)
    assert api.get(f"{ROOT}/threads/{thread}").json()["mode"] == "AI"
    asyncio.run(agent.reply_with_agent(jobs[0]))
    model.assert_not_called()
    assert meta.requests == [] and outbound(get_db) == []


def texts(*messages):
    return {"object": "whatsapp_business_account", "entry": [{"id": "WABA_TEST_1", "changes": [{
        "field": "messages", "value": {"metadata": {"phone_number_id": "PHONE_TEST_A"}, "messages": [
            {"from": CUSTOMER, "id": wamid, "timestamp": str(int(time.time()) - ago), "type": "text",
             "text": {"body": body}} for wamid, body, ago in messages]}}]}]}


def test_the_newest_message_is_the_one_the_customer_sent_last(bot):
    api, _, get_db, account, meta, model = bot
    assert post(api, account, texts(("wamid.B", "second", 10), ("wamid.A", "first", 20))).json()["messages"] == 2
    _, context = model.await_args.args
    assert [m["content"] for m in context] == ["first", "second"], "the context follows the customer's order"
    assert post(api, account, texts(("wamid.OLD", "late delivery", 60))).json()["messages"] == 1
    assert model.await_count == 1, "a message delivered after a newer one is not answered on its own"
    assert len(meta.requests) == 1


async def held_until(started, release):
    started.set()
    while not release.is_set():
        await asyncio.sleep(0.01)


def staff_reply(api, thread, text="Staff here"):
    return api.post(f"{ROOT}/threads/{thread}/messages", json={"request_id": str(uuid4()), "text": text})


def test_t05_whatsapp_takeover_during_generation_discards_the_answer_and_the_holder_replies(bot):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    api, _, get_db, account, meta, model = bot
    inbound(api, account, "wamid.IN0")
    thread = thread_id(get_db)
    started, release = threading.Event(), threading.Event()

    async def thinking(*_):
        await held_until(started, release)
        return LineAgentReply("Do not send this answer")

    model.side_effect = thinking
    with ThreadPoolExecutor(1) as pool:
        incoming = pool.submit(inbound, api, account, "wamid.IN1")
        try:
            assert started.wait(5)
            assert take_over(api, thread).json() == {"mode": "MANUAL"}, "staff take over while the AI is still generating"
        finally:
            release.set()
        incoming.result(10)
    assert sent_bodies(meta) == ["Agent answer"], "the answer started before the takeover never reaches Meta"
    assert staff_reply(api, thread).json()["status"] == "accepted"
    assert sent_bodies(meta) == ["Agent answer", "Staff here"]
    assert [row.text for row in outbound(get_db)] == ["Agent answer", "Staff here"]


def test_t05_whatsapp_takeover_waits_while_an_ai_answer_is_being_sent(bot, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    api, _, get_db, account, meta, _ = bot
    inbound(api, account, "wamid.IN0")
    thread = thread_id(get_db)
    started, release = threading.Event(), threading.Event()
    post_message = agent.send.post_message

    async def slow_post(*args, **kwargs):
        await held_until(started, release)
        return await post_message(*args, **kwargs)

    monkeypatch.setattr(agent.send, "post_message", slow_post)
    with ThreadPoolExecutor(1) as pool:
        incoming = pool.submit(inbound, api, account, "wamid.IN1")
        try:
            assert started.wait(5)
            assert take_over(api, thread).status_code == 409, "the room cannot change hands while the AI answer may still go out"
        finally:
            release.set()
        incoming.result(10)
    monkeypatch.setattr(agent.send, "post_message", post_message)
    assert take_over(api, thread).status_code == 200
    assert staff_reply(api, thread).json()["status"] == "accepted"
    assert sent_bodies(meta) == ["Agent answer", "Agent answer", "Staff here"]


def wait_for_lock_waiter(db):
    """Returns once another session waits on a row lock this session holds, so the race is set up, not timed."""
    from sqlalchemy import text
    for _ in range(200):
        if db.scalar(text("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND datname = current_database()")):
            return
        time.sleep(0.05)
    raise AssertionError("the AI reply never waited for the row lock")


@postgres_only
def test_t05_whatsapp_ai_waiting_for_the_number_lock_sees_the_takeover(bot, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    api, _, get_db, account, meta, _ = bot
    jobs = []
    monkeypatch.setattr(agent, "reply_all", AsyncMock(side_effect=jobs.extend))
    inbound(api, account, "wamid.IN1")
    thread, channel = thread_id(get_db), account["numbers"][0]["channel_id"]
    thinking, model = threading.Event(), agent.reply_workspace_team

    async def answer(*args):
        thinking.set()
        return await model(*args)
    monkeypatch.setattr(agent, "reply_workspace_team", answer)
    with ThreadPoolExecutor(1) as pool:
        with get_db() as db:
            db.get(wa.WhatsAppNumber, channel, with_for_update=True)
            answering = pool.submit(asyncio.run, agent.reply_with_agent(jobs[0]))
            assert thinking.wait(10), "the AI read the room as AI before the takeover"
            wait_for_lock_waiter(db)
            room = db.get(wa.WhatsAppThread, thread)
            room.operator_id, room.mode, room.generation = 1, "MANUAL", str(uuid4())
        answering.result(10)
    assert meta.requests == [], "an answer reserved after the takeover committed must not go out"
    assert staff_reply(api, thread).json()["status"] == "accepted"
    assert sent_bodies(meta) == ["Staff here"]
