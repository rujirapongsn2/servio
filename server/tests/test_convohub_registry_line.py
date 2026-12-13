import asyncio
import base64
import csv
from datetime import datetime, timedelta
from io import StringIO
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hmac
import json
import os
import time
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app import admin_routes, agent_execution, convoflow, convosight, convosight_sources, workspace_access, workspace_teams
from app.auth import create_access_token, decode_access_token
from app.convoflow_artifacts import ArtifactFile
from app.convoflow_schedule_types import Delivery, Job, Schedule
from server import enforce_admin_scope
from app import convohub_registry as registry, convohub_registry_line as line
from app.convohub_line_products import LineAgentReply
from app.convohub_line_transport import deliver
from app.orm_models import Admin, ApiKey, Conversation, ConversationMessage, TeamAgent, TeamUserMembership

REGISTRY = "/api/admin/convohub/registry"
BOT = "U" + "a" * 32
CUSTOMER = "U" + "b" * 32
GROUP = "C" + "c" * 32
SECRET = "testing-secret"
TOKEN = "testing-token"


@pytest.fixture
def fixture(monkeypatch):
    postgres = os.getenv("CONVOHUB_TEST_DATABASE_URL")
    base = create_engine(postgres) if postgres else None
    schema = "registry_test_" + uuid4().hex
    if base:
        with base.begin() as connection:
            connection.execute(text(f"CREATE SCHEMA {schema}"))
        engine = create_engine(postgres, connect_args={"options": f"-csearch_path={schema}"})
    else:
        engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    for model in (Admin, TeamAgent, ApiKey, TeamUserMembership, Conversation, ConversationMessage):
        model.__table__.create(engine)
    registry.RegistryBase.metadata.create_all(engine)
    for model in (convoflow.Workflow, convoflow.WorkspaceWorkflow, convoflow.Run, Schedule, Job, Delivery, ArtifactFile):
        model.__table__.create(engine)
    with Session(engine) as db, db.begin():
        db.add_all(Admin(username=user, password_hash="unused") for user in ("owner", "operator", "other"))
        db.add_all(TeamAgent(id=team, name=f"Team {team}", slug=f"team-{team}") for team in (7, 8))

    @contextmanager
    def get_db():
        with Session(engine) as db, db.begin():
            yield db

    actor = ["owner"]
    sent = []

    async def provider(request):
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        assert request.url.path in ("/v2/bot/message/push", "/v2/bot/message/reply")
        sent.append((json.loads(request.content), request.headers.get("x-line-retry-key")))
        return httpx.Response(200)

    async def fake_delivery(*args, **kwargs):
        return await deliver(*args, **kwargs, transport=httpx.MockTransport(provider))

    monkeypatch.setenv("JWT_SECRET_KEY", "temporary-registry-test-key")
    monkeypatch.setattr(registry, "get_db", get_db)
    monkeypatch.setattr(workspace_access, "get_db", get_db)
    monkeypatch.setattr(workspace_teams, "get_db", get_db)
    monkeypatch.setattr(convoflow, "get_db", get_db)
    monkeypatch.setattr(convosight, "get_db", get_db)
    monkeypatch.setattr(convosight_sources, "get_db", get_db)
    monkeypatch.setattr(registry, "is_viewer_only_user", lambda user: False)
    monkeypatch.setattr(line, "get_db", get_db)
    monkeypatch.setattr(line, "has_team_access", lambda user, team, role: (user, team, role) == ("owner", 7, "admin"))
    monkeypatch.setattr(line, "get_accessible_team_ids", lambda user, role: [7] if user == "owner" else [])
    monkeypatch.setattr(line, "agent_reply", AsyncMock(side_effect=AssertionError("Unexpected Agent execution")))
    monkeypatch.setattr(line, "lookup_bot_id", AsyncMock(return_value=("ok", BOT)))
    monkeypatch.setattr(line, "lookup_chat_name", AsyncMock(side_effect=lambda token, kind, recipient: {
        "group": "Tile project group", "user": "Customer A",
    }[kind]))
    monkeypatch.setattr(line, "deliver", fake_delivery)
    app = FastAPI()
    app.middleware("http")(enforce_admin_scope)
    app.include_router(admin_routes.router)
    app.include_router(admin_routes.public_router)
    app.dependency_overrides[registry.get_current_user] = lambda: actor[0]
    try:
        with TestClient(app) as client:
            yield client, actor, sent, get_db
    finally:
        engine.dispose()
        if base:
            with base.begin() as connection:
                connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
            base.dispose()


def create(api, name="OA Test"):
    response = api.post(REGISTRY, json={"type": "line", "name": name})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def event(number, content, *, source=None):
    return {"type": "message", "mode": "active", "webhookEventId": f"event{number}",
            "source": source or {"type": "user", "userId": CUSTOMER},
            "message": {"type": "text", "id": str(number), "text": content}}


def webhook(api, endpoint, *events, bot=BOT, secret=SECRET):
    raw = json.dumps({"destination": bot, "events": events}).encode()
    signature = base64.b64encode(hmac.digest(secret.encode(), raw, "sha256")).decode()
    return api.post(endpoint, content=raw, headers={"X-Line-Signature": signature})


def linked_webhook(api, get_db):
    """A linked channel, its signed body and signature, and a session holding its row lock."""
    channel_id = create(api)
    assert api.put(f"{REGISTRY}/{channel_id}/line/settings",
                   json={"secret": SECRET, "token": TOKEN, "enabled": True}).status_code == 200
    raw = json.dumps({"destination": BOT, "events": [event(1, "Hello")]}).encode()
    signature = base64.b64encode(hmac.digest(SECRET.encode(), raw, "sha256")).decode()

    @contextmanager
    def locked():
        with get_db() as db:
            db.get(registry.HubChannel, channel_id, with_for_update=True)
            yield db
    return channel_id, raw, signature, locked


def wait_until_blocked(get_db, call):
    while True:
        with get_db() as probe:
            if probe.scalar(text("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                                 "AND wait_event_type = 'Lock'")):
                return
        assert not call.done(), call.result()


@pytest.mark.skipif(not os.getenv("CONVOHUB_TEST_DATABASE_URL"), reason="row locks need PostgreSQL")
def test_unsigned_webhook_is_refused_without_waiting_for_the_channel_lock(fixture):
    api, _, _, get_db = fixture
    channel_id, raw, _, locked = linked_webhook(api, get_db)
    with ThreadPoolExecutor(1) as pool, locked():
        call = pool.submit(line.persist_webhook, channel_id, raw, "invalid")
        with pytest.raises(HTTPException) as refused:
            call.result(timeout=10)
    assert refused.value.status_code == 401


@pytest.mark.skipif(not os.getenv("CONVOHUB_TEST_DATABASE_URL"), reason="row locks need PostgreSQL")
def test_webhook_signed_with_a_secret_rotated_while_it_waited_is_refused(fixture):
    api, _, _, get_db = fixture
    channel_id, raw, signature, locked = linked_webhook(api, get_db)
    with ThreadPoolExecutor(1) as pool:
        with locked() as db:
            call = pool.submit(line.persist_webhook, channel_id, raw, signature)
            wait_until_blocked(get_db, call)
            account = db.get(registry.HubLineAccount, channel_id)
            account.credentials = line.cipher().encrypt(json.dumps(["rotated-secret", TOKEN]).encode()).decode()
        with pytest.raises(HTTPException) as refused:
            call.result(timeout=10)
    assert refused.value.status_code == 401
    assert api.get(f"{REGISTRY}/{channel_id}/line/conversations").json()["items"] == []


def test_registry_line_webhook_and_operator_push_destinations(fixture):
    api, actor, sent, get_db = fixture
    channel_id = create(api)
    channel = f"{REGISTRY}/{channel_id}"
    settings = f"{channel}/line/settings"
    queue = f"{channel}/line/conversations"
    enabled = api.put(settings, json={"secret": SECRET, "token": TOKEN, "enabled": True})
    assert enabled.status_code == 200, enabled.text
    assert SECRET not in enabled.text and TOKEN not in enabled.text
    path = enabled.json()["webhook_path"]
    assert enabled.json()["last_webhook_at"] is None
    listed, = api.get(REGISTRY).json()
    assert (listed["status"], listed["last_webhook_at"]) == ("linked", None)
    with get_db() as db:
        account = db.get(registry.HubLineAccount, channel_id)
        assert SECRET not in account.credentials and TOKEN not in account.credentials
    assert webhook(api, path, secret="wrong").status_code == 401
    assert webhook(api, path, bot=CUSTOMER).status_code == 403
    assert webhook(api, path).status_code == 200
    assert api.get(settings).json()["last_webhook_at"] is not None
    assert api.get(REGISTRY).json()[0]["last_webhook_at"] == api.get(settings).json()["last_webhook_at"]
    direct = event(1, "Direct message")
    group = event(2, "Open project chat", source={"type": "group", "groupId": GROUP, "userId": CUSTOMER})
    group_second_person = event(3, "Another group member", source={"type": "group", "groupId": GROUP})
    assert webhook(api, path, direct, group, group_second_person, group).status_code == 200
    assert sent == []
    rows = {row["source_kind"]: row for row in api.get(queue).json()["items"]}
    assert rows["user"]["title"] == "Customer A"
    assert rows["group"]["title"] == "Tile project group"
    assert rows["user"]["id"] != rows["group"]["id"]
    direct_url = f"{queue}/{rows['user']['id']}"
    group_url = f"{queue}/{rows['group']['id']}"
    assert [row["text"] for row in api.get(direct_url).json()["messages"]] == ["Direct message"]
    assert [row["text"] for row in api.get(group_url).json()["messages"]] == ["Open project chat", "Another group member"]
    assert api.put(channel + "/members", json={"username": "operator"}).status_code == 200
    actor[0] = "other"
    assert api.get(queue).status_code == 404
    actor[0] = "operator"
    assert api.get(settings).status_code == 404
    for url, recipient in ((direct_url, CUSTOMER), (group_url, GROUP)):
        args = {"text": "Reply to this room", "request_id": str(uuid4())}
        assert api.post(url + "/replies", json=args).status_code == 409
        assert api.put(url + "/mode", json={"mode": "MANUAL"}).status_code == 200
        for _ in range(2):
            assert api.post(url + "/replies", json=args).json() == {"status": "accepted"}
        assert sent[-1] == ({"to": recipient, "messages": [{"type": "text", "text": args["text"]}]}, args["request_id"])
    assert len(sent) == 2
    actor[0] = "owner"
    assert api.put(group_url + "/mode", json={"mode": "MANUAL"}).status_code == 409
    assert api.delete(channel + "/members", params={"member": "operator"}).status_code == 200
    assert api.put(group_url + "/mode", json={"mode": "MANUAL"}).status_code == 200
    another = create(api, "Other account")
    assert api.put(f"{REGISTRY}/{another}/line/settings", json={"secret": SECRET, "token": TOKEN, "enabled": True}).status_code == 409
    assert api.put(settings, json={"enabled": False}).status_code == 200
    assert webhook(api, path).status_code == 404


def test_delete_line_channel_retains_private_history_and_releases_bot(fixture):
    api, actor, sent, get_db = fixture
    key = create(api)
    path = f"{REGISTRY}/{key}"
    settings = {"secret": SECRET, "token": TOKEN, "enabled": True}
    hook = api.put(path + "/line/settings", json=settings).json()["webhook_path"]
    assert webhook(api, hook, event(1, "Retain this message")).status_code == 200
    thread = api.get(path + "/line/conversations").json()["items"][0]["id"]
    item = api.get(f"{path}/line/conversations/{thread}").json()["messages"][0]["id"]
    with get_db() as db:
        db.add(line.LineAttachment(message_id=item, kind="file", name="fixture.pdf", size=20,
                                   status="ready", updated_at=line.now()))
    assert api.put(path + "/members", json={"username": "operator"}).status_code == 200
    actor[0] = "operator"
    assert api.delete(path).status_code == 404
    actor[0] = "owner"
    assert api.delete(path).status_code == 204
    assert api.get(REGISTRY).json() == []
    for endpoint in ("/line/settings", "/line/conversations", "/members"):
        assert api.get(path + endpoint).status_code == 404
    assert webhook(api, hook, event(2, "Reject new messages")).status_code == 404
    with get_db() as db:
        assert db.get(line.HubLineMessage, item).text == "Retain this message"
        assert db.get(line.LineAttachment, item).name == "fixture.pdf"
        account = db.get(registry.HubLineAccount, key)
        assert not account.enabled and not account.credentials and account.bot_id is None
    replacement = create(api)
    assert api.put(f"{REGISTRY}/{replacement}/line/settings", json=settings).status_code == 200
    assert sent == []


def test_ai_only_replies_with_binding_and_respects_human_takeover(fixture, monkeypatch):
    api, actor, sent, _ = fixture
    channel_id = create(api)
    root = f"{REGISTRY}/{channel_id}/line"
    binding = root + "/agent"
    queue = root + "/conversations"
    settings = api.put(root + "/settings", json={"secret": SECRET, "token": TOKEN, "enabled": True})
    path = settings.json()["webhook_path"]
    model = AsyncMock(return_value=LineAgentReply("Agent answer"))
    monkeypatch.setattr(line, "agent_reply", model)
    assert api.get(binding).json()["teams"] == [{"id": 7, "name": "Team 7"}]
    assert api.put(binding, json={"team_id": 8}).status_code == 404
    assert webhook(api, path, {**event(1, "Wait for an operator"), "replyToken": "r1"}).status_code == 200
    existing, = api.get(queue).json()["items"]
    existing_url = f"{queue}/{existing['id']}"
    assert api.put(existing_url + "/mode", json={"mode": "AI"}).status_code == 409
    model.assert_not_called()
    assert api.put(binding, json={"team_id": 7}).json()["team_id"] == 7
    assert api.get(existing_url).json()["mode"] == "MANUAL"
    assert api.get(existing_url).json()["can_enable_ai"] is True

    group = {"type": "group", "groupId": GROUP, "userId": CUSTOMER}
    message = {**event(2, "Group question", source=group), "replyToken": "r2"}
    assert webhook(api, path, message, message).status_code == 200
    model.assert_awaited_once_with(7, [{"role": "user", "content": "Group question"}])
    assert sent == [({"replyToken": "r2", "messages": [{"type": "text", "text": "Agent answer"}]}, None)]
    row = next(item for item in api.get(queue).json()["items"] if item["source_kind"] == "group")
    thread = f"{queue}/{row['id']}"
    assert api.get(thread).json()["messages"][-1]["delivery_status"] == "accepted"
    assert api.put(thread + "/mode", json={"mode": "MANUAL"}).status_code == 200
    assert webhook(api, path, {**event(3, "Human question", source=group), "replyToken": "r3"}).status_code == 200
    assert model.await_count == 1
    assert api.delete(thread + "/operator").status_code == 200
    assert api.get(thread).json()["mode"] == "MANUAL"
    assert api.put(thread + "/mode", json={"mode": "AI"}).status_code == 200

    async def take_over_during_generation(*_):
        line.set_operator(channel_id, row["id"], actor[0], mode="MANUAL", claim=True)
        return LineAgentReply("Do not send this answer")

    model.side_effect = take_over_during_generation
    assert webhook(api, path, {**event(4, "Question during handoff", source=group), "replyToken": "r4"}).status_code == 200
    assert model.await_count == 2
    assert len(sent) == 1
    assert api.get(thread).json()["mode"] == "MANUAL"
    assert api.put(thread + "/mode", json={"mode": "AI"}).status_code == 200
    monkeypatch.setattr(line, "has_team_access", lambda *args: False)
    assert webhook(api, path, {**event(5, "Team access revoked", source=group), "replyToken": "r5"}).status_code == 200
    assert model.await_count == 2
    assert api.get(thread).json()["mode"] == "MANUAL"


def ai_room(api, monkeypatch, answer="Agent answer"):
    """A LINE room answered by Team 7, with the customer's first question already answered."""
    channel_id = create(api)
    root = f"{REGISTRY}/{channel_id}/line"
    path = api.put(root + "/settings", json={"secret": SECRET, "token": TOKEN, "enabled": True}).json()["webhook_path"]
    model = AsyncMock(return_value=LineAgentReply(answer))
    monkeypatch.setattr(line, "agent_reply", model)
    assert api.put(root + "/agent", json={"team_id": 7}).status_code == 200
    assert webhook(api, path, {**event(1, "Hello"), "replyToken": "r1"}).status_code == 200
    room, = api.get(root + "/conversations").json()["items"]
    url = f"{root}/conversations/{room['id']}"
    assert api.put(url + "/mode", json={"mode": "AI"}).status_code == 200
    return channel_id, path, url, room["id"], model


async def held_until(started, release):
    started.set()
    while not release.is_set():
        await asyncio.sleep(0.01)


def test_t05_line_takeover_during_generation_discards_the_answer_and_the_holder_replies(fixture, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    api, _, sent, _ = fixture
    _, path, url, _, model = ai_room(api, monkeypatch)
    sent.clear()
    started, release = threading.Event(), threading.Event()

    async def thinking(*_):
        await held_until(started, release)
        return LineAgentReply("Do not send this answer")

    model.side_effect = thinking
    with ThreadPoolExecutor(1) as pool:
        incoming = pool.submit(webhook, api, path, {**event(2, "Question"), "replyToken": "r2"})
        try:
            assert started.wait(5)
            assert api.put(url + "/mode", json={"mode": "MANUAL"}).json() == {"mode": "MANUAL"}, \
                "staff take over while the AI is still generating"
        finally:
            release.set()
        assert incoming.result(10).status_code == 200
    assert sent == [], "the answer started before the takeover never reaches LINE"
    reply = {"text": "Staff here", "request_id": str(uuid4())}
    assert api.post(url + "/replies", json=reply).json() == {"status": "accepted"}
    assert [body["messages"][0]["text"] for body, _ in sent] == ["Staff here"]
    assert [m["text"] for m in api.get(url).json()["messages"]][-2:] == ["Question", "Staff here"]


def test_t05_line_answer_started_before_a_takeover_is_discarded_even_if_the_room_is_back_on_ai(fixture, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    api, _, sent, _ = fixture
    _, path, url, _, model = ai_room(api, monkeypatch)
    sent.clear()
    started, release = threading.Event(), threading.Event()

    async def thinking(*_):
        await held_until(started, release)
        return LineAgentReply("Do not send this answer")

    model.side_effect = thinking
    with ThreadPoolExecutor(1) as pool:
        incoming = pool.submit(webhook, api, path, {**event(2, "Question"), "replyToken": "r2"})
        try:
            assert started.wait(5)
            assert api.put(url + "/mode", json={"mode": "MANUAL"}).status_code == 200
            assert api.put(url + "/mode", json={"mode": "AI"}).status_code == 200
        finally:
            release.set()
        assert incoming.result(10).status_code == 200
    assert sent == [], "the room changed hands while the answer was generated"


def test_t05_line_takeover_waits_while_an_ai_answer_is_being_delivered(fixture, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    api, _, sent, _ = fixture
    _, path, url, _, _ = ai_room(api, monkeypatch)
    started, release = threading.Event(), threading.Event()
    delivery = line.deliver

    async def slow_delivery(*args, **kwargs):
        await held_until(started, release)
        return await delivery(*args, **kwargs)

    monkeypatch.setattr(line, "deliver", slow_delivery)
    with ThreadPoolExecutor(1) as pool:
        incoming = pool.submit(webhook, api, path, {**event(2, "Question"), "replyToken": "r2"})
        try:
            assert started.wait(5)
            assert api.put(url + "/mode", json={"mode": "MANUAL"}).status_code == 409, \
                "the room cannot change hands while the AI answer may still go out"
        finally:
            release.set()
        assert incoming.result(10).status_code == 200
    monkeypatch.setattr(line, "deliver", delivery)
    assert api.put(url + "/mode", json={"mode": "MANUAL"}).status_code == 200
    assert api.post(url + "/replies", json={"text": "Staff here", "request_id": str(uuid4())}).json() == {"status": "accepted"}
    assert [body["messages"][0]["text"] for body, _ in sent][-2:] == ["Agent answer", "Staff here"]


def wait_for_lock_waiter(db):
    """Returns once another session waits on a row lock this session holds, so the race is set up, not timed."""
    from sqlalchemy import text
    for _ in range(200):
        if db.scalar(text("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND datname = current_database()")):
            return
        time.sleep(0.05)
    raise AssertionError("the AI reply never waited for the row lock")


@pytest.mark.skipif(not os.getenv("CONVOHUB_TEST_DATABASE_URL"), reason="row locking needs PostgreSQL")
def test_t05_line_ai_waiting_for_the_channel_lock_sees_the_takeover(fixture, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    from sqlalchemy import select
    api, _, sent, get_db = fixture
    channel_id, path, url, thread_id, _ = ai_room(api, monkeypatch)
    jobs = []
    monkeypatch.setattr(line, "process_webhook", AsyncMock(side_effect=lambda _, __, found, ___: jobs.extend(found)))
    assert webhook(api, path, {**event(2, "Question"), "replyToken": "r2"}).status_code == 200
    sent.clear()
    thinking, model = threading.Event(), line.agent_reply

    async def answer(*args):
        thinking.set()
        return await model(*args)
    monkeypatch.setattr(line, "agent_reply", answer)
    with ThreadPoolExecutor(1) as pool:
        with get_db() as db:
            db.scalar(select(line.HubChannel.id).where(line.HubChannel.id == channel_id).with_for_update())
            answering = pool.submit(asyncio.run, line.reply_with_agent(channel_id, *jobs[0]))
            assert thinking.wait(10), "the AI read the room as AI before the takeover"
            wait_for_lock_waiter(db)
            db.get(line.HubLineThread, thread_id).operator_id = db.scalar(select(Admin.id).where(Admin.username == "owner"))
            mode = db.get(line.HubLineMode, thread_id)
            mode.mode, mode.generation = "MANUAL", str(uuid4())
        answering.result(10)
    assert sent == [], "an answer reserved after the takeover committed must not go out"
    assert api.post(url + "/replies", json={"text": "Staff here", "request_id": str(uuid4())}).json() == {"status": "accepted"}
    assert [body["messages"][0]["text"] for body, _ in sent] == ["Staff here"]


def test_queue_separates_pending_replies_from_personal_unread(fixture, monkeypatch):
    api, actor, _, _ = fixture
    channel_id = create(api)
    channel = f"{REGISTRY}/{channel_id}"
    root = channel + "/line"
    queue = root + "/conversations"
    path = api.put(root + "/settings", json={"secret": SECRET, "token": TOKEN, "enabled": True}).json()["webhook_path"]
    assert api.put(channel + "/members", json={"username": "operator"}).status_code == 200

    def counts(kind="user"):
        row = next(item for item in api.get(queue).json()["items"] if item["source_kind"] == kind)
        return row["waiting_count"], row["unread_count"]

    group = {"type": "group", "groupId": GROUP}
    assert webhook(api, path, event(1, "First"), event(2, "Second"), event(3, "Group", source=group)).status_code == 200
    rooms = {row["source_kind"]: row["id"] for row in api.get(queue).json()["items"]}
    direct = f"{queue}/{rooms['user']}"
    group_url = f"{queue}/{rooms['group']}"
    first, second = [row["id"] for row in api.get(direct).json()["messages"]]
    other, = [row["id"] for row in api.get(group_url).json()["messages"]]
    assert counts() == (2, 2)
    assert api.put(direct + "/read", json={"message_id": other}).status_code == 404
    assert api.put(direct + "/read", json={"message_id": second}).status_code == 200
    assert api.put(direct + "/read", json={"message_id": first}).status_code == 200
    assert counts() == (2, 0)
    assert counts("group") == (1, 1)
    actor[0] = "other"
    assert api.put(direct + "/read", json={"message_id": second}).status_code == 404
    actor[0] = "operator"
    assert counts() == (2, 2)
    assert api.put(direct + "/mode", json={"mode": "MANUAL"}).status_code == 200
    sender = AsyncMock(return_value="failed")
    monkeypatch.setattr(line, "deliver", sender)
    assert api.post(direct + "/replies", json={"text": "Reply", "request_id": str(uuid4())}).json()["status"] == "failed"
    assert counts() == (2, 2)
    sender.return_value = "accepted"
    assert api.post(direct + "/replies", json={"text": "Reply", "request_id": str(uuid4())}).json()["status"] == "accepted"
    assert counts() == (0, 2)
    assert webhook(api, path, event(4, "New question"), event(4, "Duplicate")).status_code == 200
    assert counts() == (1, 3)
    assert webhook(api, path, {"type": "unsend", "mode": "active", "webhookEventId": "unsend-4",
                               "source": {"type": "user", "userId": CUSTOMER}, "unsend": {"messageId": "4"}}).status_code == 200
    assert counts() == (0, 2)
    actor[0] = "owner"
    assert counts() == (0, 0)
    assert counts("group") == (1, 1)


def test_attachments_are_private_searchable_and_follow_unsend(fixture, monkeypatch):
    from io import BytesIO

    from PIL import Image
    from app import convohub_line_attachments as assets

    api, actor, _, get_db = fixture
    monkeypatch.setattr(assets, "get_db", get_db)
    root_id = create(api)
    channel = f"{REGISTRY}/{root_id}"
    root = channel + "/line"
    webhook_path = api.put(root + "/settings", json={"secret": SECRET, "token": TOKEN, "enabled": True}).json()["webhook_path"]
    buffer = BytesIO()
    Image.new("RGB", (40, 30), (23, 40, 200)).save(buffer, "PNG")
    image = buffer.getvalue()
    pdf = b"%PDF-1.5\nfixture"
    objects = {}
    fetched = AsyncMock(side_effect=lambda token, message, limit: image if message == "11" else pdf)
    monkeypatch.setattr(assets, "download_attachment", fetched)
    monkeypatch.setattr(assets.storage, "store_attachment", lambda key, data, mime, **_: objects.update({key: data}))
    monkeypatch.setattr(line, "read_attachment", lambda key, **_: objects[key])
    monkeypatch.setattr(assets.storage, "delete_photo", lambda key: objects.pop(key, None))

    group = {"type": "group", "groupId": GROUP}
    direct_image = {**event(11, ""), "message": {"type": "image", "id": "11", "contentProvider": {"type": "line"}}}
    group_file = {**event(12, "", source=group), "message": {"type": "file", "id": "12",
                                                          "fileName": "unsafe/ใบเสนอราคา.pdf", "fileSize": len(pdf)}}
    external_image = {**event(13, "", source=group), "message": {"type": "image", "id": "13",
                          "contentProvider": {"type": "external", "originalContentUrl": "https://fixture.invalid/x"}}}
    assert webhook(api, webhook_path, direct_image, group_file, group_file, external_image).status_code == 200
    assert fetched.await_count == 2
    assert len(objects) == 3
    assert webhook(api, webhook_path, group_file).status_code == 200
    assert fetched.await_count == 2
    library = root + "/attachments"
    rows = api.get(library).json()["items"]
    assert len(rows) == 3
    assert {row["room"] for row in rows} == {"group", "user"}
    pending, = [row for row in rows if row["status"] == "unsupported"]
    assert pending["kind"] == "image"
    file, = api.get(library, params={"q": "ราคา", "room": "group", "kind": "file"}).json()["items"]
    assert file["name"] == "ใบเสนอราคา.pdf"
    assert file["size"] == len(pdf)
    photo, = api.get(library, params={"room": "user"}).json()["items"]
    assert photo["name"].endswith(".png")
    assert api.get(library, params={"after": "2099-01-01T00:00:00+07:00"}).json()["items"] == []
    group_room = f"{root}/conversations/{file['thread_id']}"
    file_url = f"{group_room}/messages/{file['message_id']}/attachment"
    photo_url = f"{root}/conversations/{photo['thread_id']}/messages/{photo['message_id']}/attachment"
    fetched_file = api.get(file_url)
    assert fetched_file.content == pdf
    assert fetched_file.headers["content-type"] == "application/octet-stream"
    assert fetched_file.headers["content-disposition"].startswith("attachment; filename*=UTF-8''")
    assert fetched_file.headers["cache-control"] == "private, no-store"
    assert api.get(file_url, params={"preview": "true"}).status_code == 404
    assert api.get(photo_url).content == image
    preview = api.get(photo_url, params={"preview": "true"})
    assert preview.headers["content-type"] == "image/jpeg"
    assert preview.content.startswith(b"\xff\xd8\xff")
    anchor = api.get(group_room, params={"anchor": file["message_id"]}).json()
    assert anchor["messages"][-1]["attachment"]["name"] == file["name"]
    assert api.get(group_room, params={"anchor": photo["message_id"]}).status_code == 404
    assert api.get(f"{group_room}/messages/{photo['message_id']}/attachment").status_code == 404
    actor[0] = "other"
    for url in (library, file_url, photo_url + "?preview=true"):
        assert api.get(url).status_code == 404
    actor[0] = "owner"
    assert api.put(channel + "/members", json={"username": "operator"}).status_code == 200
    actor[0] = "operator"
    assert api.get(file_url).content == pdf
    actor[0] = "owner"
    assert api.delete(channel + "/members", params={"member": "operator"}).status_code == 200
    actor[0] = "operator"
    assert api.get(file_url).status_code == 404
    actor[0] = "owner"
    assert webhook(api, webhook_path, {"type": "unsend", "mode": "active", "webhookEventId": "remove-12",
                                       "source": group, "unsend": {"messageId": "12"}}).status_code == 200
    assert api.get(file_url).status_code == 404
    assert api.get(group_room, params={"anchor": file["message_id"]}).status_code == 404
    assert api.get(library, params={"q": "ราคา"}).json()["items"] == []
    assert len(objects) == 2


def test_inbox_assist_uses_only_selected_thread_and_never_sends(fixture, monkeypatch):
    api, actor, sent, _ = fixture
    channel = f"{REGISTRY}/{create(api)}"
    connection = api.put(f"{channel}/line/settings", json={"secret": SECRET, "token": TOKEN, "enabled": True})
    direct = event(1, "ของจะมาถึงเมื่อไรครับ")
    group = event(2, "Private group content", source={"type": "group", "groupId": GROUP})
    assert webhook(api, connection.json()["webhook_path"], direct, group).status_code == 200
    queue = f"{channel}/line/conversations"
    rows = {row["source_kind"]: row for row in api.get(queue).json()["items"]}
    path = f"{queue}/{rows['user']['id']}"
    message_id = api.get(path).json()["messages"][0]["id"]
    draft = {"intent": "ถามวันจัดส่ง", "draft": "ขอเลขคำสั่งซื้อเพื่อเช็กวันจัดส่งนะคะ", "message_ids": [message_id]}
    assistant = AsyncMock(return_value=draft)
    monkeypatch.setattr(line, "assist_inbox", assistant)
    actor[0] = "other"
    assert api.post(path + "/assist", json={}).status_code == 404
    assistant.assert_not_called()
    actor[0] = "owner"
    result = api.post(path + "/assist", json={})
    assert result.status_code == 200
    assert result.json() == {**draft, "target_message_id": message_id}
    assistant.assert_awaited_once_with(
        [{"id": message_id, "role": "user", "text": "ของจะมาถึงเมื่อไรครับ"}], target_message_id=message_id,
    )
    assert sent == []
    assert len(api.get(path).json()["messages"]) == 1
    assistant.return_value = None
    assert api.post(path + "/assist", json={}).status_code == 503
    assistant.reset_mock(return_value=True)
    assistant.return_value = draft
    external_image = {**event(3, ""), "message": {"type": "image", "id": "3",
                      "contentProvider": {"type": "external", "originalContentUrl": "https://fixture.invalid/x"}}}
    assert webhook(api, connection.json()["webhook_path"], event(4, "ข้อความใหม่กว่า"), external_image).status_code == 200
    image_id = api.get(path).json()["messages"][-1]["id"]
    group_message_id = api.get(f"{queue}/{rows['group']['id']}").json()["messages"][0]["id"]
    assert api.post(path + "/assist", json={}).status_code == 422
    assert api.post(path + "/assist", json={"target_message_id": image_id}).status_code == 422
    assert api.post(path + "/assist", json={"target_message_id": group_message_id}).status_code == 422
    assistant.assert_not_called()
    assert api.post(path + "/assist", json={"target_message_id": message_id}).json() == {**draft, "target_message_id": message_id}
    assistant.assert_awaited_once_with(
        [{"id": message_id, "role": "user", "text": "ของจะมาถึงเมื่อไรครับ"}], target_message_id=message_id,
    )
    assert sent == []


def test_internal_note_is_private_to_convohub_and_scoped_to_thread(fixture):
    api, actor, sent, _ = fixture
    channel = f"{REGISTRY}/{create(api)}"
    connection = api.put(f"{channel}/line/settings", json={"secret": SECRET, "token": TOKEN, "enabled": True})
    group = event(2, "Group message", source={"type": "group", "groupId": GROUP})
    assert webhook(api, connection.json()["webhook_path"], event(1, "Direct"), group).status_code == 200
    queue = f"{channel}/line/conversations"
    rows = {row["source_kind"]: row for row in api.get(queue).json()["items"]}
    direct_path = f"{queue}/{rows['user']['id']}"
    group_path = f"{queue}/{rows['group']['id']}"
    request = {"text": "  Discuss delivery policy internally  "}
    assert api.get(direct_path).json()["note_count"] == 0
    assert api.post(direct_path + "/notes", json=request).status_code == 201
    notes = api.get(direct_path + "/notes").json()
    assert [(note["author"], note["text"]) for note in notes["items"]] == [("owner", request["text"].strip())]
    assert api.get(group_path + "/notes").json()["items"] == []
    assert (api.get(direct_path).json()["note_count"], api.get(group_path).json()["note_count"]) == (1, 0)
    assert "internally" not in api.get(direct_path).text
    assert api.get(queue).json()["items"] == list(rows.values())
    actor[0] = "other"
    assert api.get(direct_path + "/notes").status_code == 404
    assert api.post(direct_path + "/notes", json=request).status_code == 404
    assert not sent


def test_profile_avatar_checks_channel_access_before_using_cache(fixture, monkeypatch):
    from app.convohub_line_transport import ChatProfile

    api, actor, _, _ = fixture
    channel = f"{REGISTRY}/{create(api)}"
    settings = api.put(f"{channel}/line/settings", json={"secret": SECRET, "token": TOKEN, "enabled": True}).json()
    group = event(2, "Group", source={"type": "group", "groupId": GROUP})
    assert webhook(api, settings["webhook_path"], event(1, "Direct"), group).status_code == 200
    queue = f"{channel}/line/conversations"
    rows = {row["source_kind"]: row for row in api.get(queue).json()["items"]}
    direct_path = f"{queue}/{rows['user']['id']}/avatar"
    group_path = f"{queue}/{rows['group']['id']}/avatar"
    monkeypatch.setattr(line, "avatar_cache", line.OrderedDict())
    lookup = AsyncMock(side_effect=[ChatProfile("Direct", "https://profile.line-scdn.net/test"), ChatProfile("Group", None)])
    monkeypatch.setattr(line, "lookup_chat_profile", lookup)
    assert api.get(direct_path).json() == {"display_name": "Direct", "picture_url": "https://profile.line-scdn.net/test"}
    assert api.get(direct_path).headers["cache-control"] == "private, no-store"
    assert api.get(group_path).json() == {"display_name": "Group", "picture_url": None}
    assert [call.args for call in lookup.await_args_list] == [(TOKEN, "user", CUSTOMER), (TOKEN, "group", GROUP)]
    actor[0] = "other"
    assert api.get(direct_path).status_code == 404
    assert lookup.await_count == 2


def test_group_message_identity_and_member_profile_are_thread_scoped(fixture, monkeypatch):
    from app.convohub_line_transport import ChatProfile

    api, actor, _, _ = fixture
    channel = f"{REGISTRY}/{create(api)}"
    settings = api.put(f"{channel}/line/settings", json={"secret": SECRET, "token": TOKEN, "enabled": True}).json()
    group = {"type": "group", "groupId": GROUP}
    member_b = "U" + "d" * 32
    events = [
        event(1, "First member", source={**group, "userId": CUSTOMER}),
        event(2, "Second member", source={**group, "userId": member_b}),
        event(3, "No member ID", source={**group, "userId": "invalid"}),
        event(4, "First member again", source={**group, "userId": CUSTOMER}),
        event(5, "Direct message"),
    ]
    assert webhook(api, settings["webhook_path"], *events).status_code == 200
    queue = f"{channel}/line/conversations"
    rows = {row["source_kind"]: row for row in api.get(queue).json()["items"]}
    group_path = f"{queue}/{rows['group']['id']}"
    history = api.get(group_path)
    assert CUSTOMER not in history.text and member_b not in history.text
    first, second, unknown, repeat = history.json()["messages"]
    assert first["sender_key"] and first["sender_key"] == repeat["sender_key"]
    assert second["sender_key"] and second["sender_key"] != first["sender_key"]
    assert unknown["sender_key"] is None
    direct_path = f"{queue}/{rows['user']['id']}"
    other_message = api.get(direct_path).json()["messages"][0]["id"]
    monkeypatch.setattr(line, "avatar_cache", line.OrderedDict())
    lookup = AsyncMock(side_effect=[ChatProfile("Member A", None), ChatProfile("Member B", "https://profile.line-scdn.net/test")])
    monkeypatch.setattr(line, "lookup_chat_profile", lookup)

    def url(message_id):
        return f"{group_path}/messages/{message_id}/sender-profile"

    assert api.get(url(other_message)).status_code == 404
    assert api.get(url(unknown["id"])).json() == {"display_name": None, "picture_url": None}
    assert api.get(url(first["id"])).json() == {"display_name": "Member A", "picture_url": None}
    assert api.get(url(second["id"])).json() == {"display_name": "Member B", "picture_url": "https://profile.line-scdn.net/test"}
    assert api.get(url(repeat["id"])).json()["display_name"] == "Member A"
    assert [call.kwargs["member_id"] for call in lookup.await_args_list] == [CUSTOMER, member_b]
    actor[0] = "other"
    assert api.get(url(first["id"])).status_code == 404
    assert lookup.await_count == 2


def test_member_profile_uses_line_group_member_endpoint():
    import asyncio
    from app.convohub_line_transport import ChatProfile, lookup_chat_profile

    def provider(request):
        assert request.url.host == "api.line.me"
        assert request.url.path == f"/v2/bot/group/{GROUP}/member/{CUSTOMER}"
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        return httpx.Response(200, json={"displayName": "Member", "pictureUrl": "https://profile.line-scdn.net/test"})

    result = asyncio.run(lookup_chat_profile(TOKEN, "group", GROUP, member_id=CUSTOMER, transport=httpx.MockTransport(provider)))
    assert result == ChatProfile("Member", "https://profile.line-scdn.net/test")


def test_workspace_roles_isolate_line_channels_and_conversations(fixture):
    api, actor, sent, get_db = fixture
    workspaces = "/api/admin/workspaces"
    assert api.post(workspaces, json={"name": "Shop A", "owner": "owner"}).status_code == 403
    with get_db() as db:
        db.get(Admin, 1).is_super_admin = True
    a = api.post(workspaces, json={"name": "Shop A", "owner": "owner"})
    b = api.post(workspaces, json={"name": "Shop B", "owner": "other"})
    assert a.status_code == b.status_code == 201, (a.text, b.text)
    shop_a, shop_b = (f"{workspaces}/{result.json()['id']}" for result in (a, b))
    assert api.get(shop_b + "/access").status_code == 404
    assert api.post(shop_b + "/channels", json={"name": "Unauthorized"}).status_code == 404

    actor[0] = "other"
    other_channel = api.post(shop_b + "/channels", json={"name": "Shop B LINE"})
    assert other_channel.status_code == 201, other_channel.text
    actor[0] = "owner"
    created = api.post(shop_a + "/channels", json={"name": "Shop A LINE"})
    assert created.status_code == 201, created.text
    channel_id = created.json()["id"]
    assignments = f"{shop_a}/channels/{channel_id}/access"
    channel = f"{REGISTRY}/{channel_id}"
    assert api.put(f"{shop_a}/channels/{other_channel.json()['id']}/access",
                   json={"username": "operator", "role": "viewer"}).status_code == 404
    assert api.get(channel + "/members").status_code == 409
    assert api.get(channel + "/line/agent").json() == {"team_id": None, "restricted": False, "ready": False, "teams": []}
    assert api.put(assignments, json={"username": "operator", "role": "manager"}).status_code == 200
    enabled = api.put(channel + "/line/settings", json={"secret": SECRET, "token": TOKEN, "enabled": True})
    assert enabled.status_code == 200, enabled.text
    assert webhook(api, enabled.json()["webhook_path"], event(913, "Workspace message")).status_code == 200
    assert api.get("/api/admin/convoflow/sources").json() == []
    assert api.get(f"/api/admin/convoflow/sources/{channel_id}/rooms").status_code == 404

    actor[0] = "operator"
    assert api.get(shop_a + "/access").json()["channels"] == [
        {"id": channel_id, "name": "Shop A LINE", "role": "manager"},
    ]
    assert api.put(assignments, json={"username": "other", "role": "manager"}).status_code == 403
    assert api.put(assignments, json={"username": "other", "role": "viewer"}).status_code == 200
    assert api.put(assignments, json={"username": "operator", "role": "viewer"}).status_code == 403
    assert api.delete(channel).status_code == 404
    queue = channel + "/line/conversations"
    thread = api.get(queue).json()["items"][0]["id"]
    conversation = f"{queue}/{thread}"
    assert api.put(conversation + "/mode", json={"mode": "MANUAL"}).status_code == 200
    assert api.get(conversation).json()["can_reply"] is True
    assert api.delete(conversation + "/operator").status_code == 200

    actor[0] = "other"
    overview = api.get(shop_a + "/access").json()
    assert overview["people"] == [{"username": "other", "role": "viewer", "channel_id": channel_id}]
    assert api.get(channel + "/line/settings").status_code == 404
    assert api.get(conversation).json()["can_operate"] is False
    assert api.put(conversation + "/mode", json={"mode": "MANUAL"}).status_code == 403
    assert api.post(conversation + "/notes", json={"text": "Forbidden"}).status_code == 403
    assert api.post(conversation + "/assist", json={}).status_code == 403
    assert api.post(conversation + "/replies", json={"text": "Forbidden", "request_id": str(uuid4())}).status_code == 403
    assert sent == []

    actor[0] = "operator"
    assert api.delete(assignments, params={"username": "other"}).status_code == 204
    actor[0] = "other"
    assert api.get(conversation).status_code == 404
    assert api.get(shop_a + "/access").status_code == 404


def test_invite_creates_scoped_account_and_is_single_use(fixture, monkeypatch):
    api, actor, _, get_db = fixture
    workspaces = "/api/admin/workspaces"
    accept = "/api/public/workspace-invites/accept"
    monkeypatch.setattr(admin_routes.database, "get_db", get_db)
    # Team membership belongs to the main platform schema, outside this fixture.
    for flag in ("is_operator_only_user", "is_viewer_only_user", "can_manage_users"):
        monkeypatch.setattr(admin_routes.database, flag, lambda user: False)
    with get_db() as db:
        db.get(Admin, 1).is_super_admin = True
    legacy_id = create(api)
    workspace_id = api.post(workspaces, json={"name": "Invite shop", "owner": "owner"}).json()["id"]
    scope = f"{workspaces}/{workspace_id}"
    channel_id = api.post(scope + "/channels", json={"name": "Invite LINE"}).json()["id"]
    second_id = api.post(scope + "/channels", json={"name": "Second LINE"}).json()["id"]
    invitations = f"{scope}/invitations"
    invite = {"username": "new-viewer", "grants": [{"channel_id": channel_id, "role": "viewer"}]}
    assert api.post(invitations, json={"username": "operator", "grants": [{"channel_id": channel_id, "role": "operator"}]}).status_code == 409
    assert api.post(invitations, json={"username": "new-viewer", "grants": [
        {"channel_id": channel_id, "role": "viewer"}, {"channel_id": channel_id, "role": "operator"}]}).status_code == 422
    actor[0] = "operator"
    assert api.post(invitations, json=invite).status_code == 404
    actor[0] = "owner"
    cancelled = api.post(invitations, json=invite)
    assert cancelled.status_code == 201, cancelled.text
    assert cancelled.headers["Cache-Control"] == "no-store"
    pending, = api.get(scope + "/access").json()["invitations"]
    assert "token" not in pending and pending["expires_at"].endswith("+00:00")
    assert api.delete(f"{scope}/channels/{channel_id}/invitations/{pending['id']}").status_code == 204
    password = "test password uses words"
    assert api.post(accept, json={"token": cancelled.json()["token"], "password": password}).status_code == 404
    expired = api.post(invitations, json=invite).json()["token"]
    with get_db() as db:
        row = db.query(registry.WorkspaceInvite).filter_by(closed_at=None).one()
        row.expires_at = workspace_access.utc_now()
    assert api.post(accept, json={"token": expired, "password": password}).status_code == 404
    both = {**invite, "grants": [*invite["grants"], {"channel_id": second_id, "role": "operator"}]}
    split = {"username": "split-viewer", "grants": both["grants"]}
    split_token = api.post(invitations, json=split).json()["token"]
    first = min(api.get(scope + "/access").json()["invitations"], key=lambda row: row["id"])
    assert first["channel_id"] == channel_id
    assert api.delete(f"{scope}/channels/{channel_id}/invitations/{first['id']}").status_code == 204
    assert api.post(accept, json={"token": split_token, "password": password}).status_code == 201
    assert {(row["channel_id"], row["role"]) for row in api.get(scope + "/access").json()["people"]
            if row["username"] == "split-viewer"} == {(second_id, "operator")}
    token = api.post(invitations, json=both).json()["token"]
    assert len(api.get(scope + "/access").json()["invitations"]) == 2
    assert api.post(accept, json={"token": token, "password": password}).status_code == 201
    assert api.post(accept, json={"token": token, "password": password}).status_code == 404
    overview = api.get(scope + "/access").json()
    assert overview["invitations"] == []
    candidates = {row["username"]: row["workspaces"] for row in api.get(workspaces + "/owner-candidates").json()["items"]}
    assert candidates["owner"] == 1 and candidates["operator"] == 0
    assert [row["username"] for row in api.get(workspaces + "/owner-candidates", params={"q": "OPER"}).json()["items"]] == ["operator"]
    assert api.get(workspaces + "/owner-candidates", params={"q": "%"}).json()["items"] == []
    assert "new-viewer" not in candidates and "split-viewer" not in candidates
    actor[0] = "operator"
    assert api.get(workspaces + "/owner-candidates").status_code == 403
    actor[0] = "owner"
    assert {(row["channel_id"], row["role"]) for row in overview["people"] if row["username"] == "new-viewer"} == {
        (channel_id, "viewer"), (second_id, "operator")}
    assert api.delete(f"{scope}/channels/{second_id}/access", params={"username": "new-viewer"}).status_code == 204

    actor[0] = invite["username"]
    login = api.post("/api/admin/auth/login", json={"username": actor[0], "password": password})
    assert login.status_code == 200, login.text
    assert login.json()["is_workspace_only"]
    assert decode_access_token(login.json()["access_token"])["is_workspace_only"]
    for signed in (login.json()["access_token"], create_access_token({"sub": actor[0]})):
        headers = {"Authorization": f"Bearer {signed}"}
        assert api.get("/api/admin/team-agents", headers=headers).status_code == 403
        assert api.get("/api/admin/convoflow/sources", headers=headers).json() == []
        assert api.get(f"{REGISTRY}/{legacy_id}/line/settings", headers=headers).status_code == 404
        assert [row["id"] for row in api.get(REGISTRY, headers=headers).json()] == [channel_id]
    actor[0] = "owner"
    assert api.delete(f"{scope}/channels/{channel_id}/access", params={"username": invite["username"]}).status_code == 204
    actor[0] = invite["username"]
    assert api.get(REGISTRY, headers=headers).json() == []
    assert api.get("/api/admin/team-agents", headers=headers).status_code == 403


def test_lookup_tells_owner_whether_to_grant_or_invite(fixture, monkeypatch):
    api, actor, _, get_db = fixture
    workspaces = "/api/admin/workspaces"
    with get_db() as db:
        db.get(Admin, 1).is_super_admin = True
    workspace_id = api.post(workspaces, json={"name": "Lookup shop", "owner": "owner"}).json()["id"]
    other_id = api.post(workspaces, json={"name": "Elsewhere", "owner": "other"}).json()["id"]
    scope = f"{workspaces}/{workspace_id}"
    channel_id = api.post(scope + "/channels", json={"name": "Lookup LINE"}).json()["id"]
    lookup = scope + "/people/lookup"
    status = lambda name: api.get(lookup, params={"username": name}).json()["status"]
    assert status("operator") == "existing"
    assert status("owner") == "owner"
    assert status("brand-new.person") == "new"
    assert status("no spaces allowed") == "invalid"
    with get_db() as db:
        target = db.query(Admin).filter_by(username="other").one()
        db.add(registry.WorkspaceAccount(user_id=target.id, workspace_id=other_id))
    assert status("other") == "unavailable"
    actor[0] = "operator"
    assert api.get(lookup, params={"username": "other"}).status_code == 404
    actor[0] = "owner"
    assert api.put(scope + f"/channels/{channel_id}/access", json={"username": "operator", "role": "manager"}).status_code == 200
    actor[0] = "operator"
    assert status("brand-new.person") == "new"


def test_migrate_legacy_line_preserves_team_workflows_history_and_grants(fixture, monkeypatch):
    api, actor, sent, get_db = fixture
    workspaces = "/api/admin/workspaces"
    channel_id = create(api, "Existing support")
    channel = f"{REGISTRY}/{channel_id}"
    assert api.put(channel + "/members", json={"username": "operator"}).status_code == 200
    enabled = api.put(channel + "/line/settings", json={"secret": SECRET, "token": TOKEN, "enabled": True})
    assert enabled.status_code == 200
    assert webhook(api, enabled.json()["webhook_path"], event(990, "Prior message")).status_code == 200
    queue_url = channel + "/line/conversations"
    thread_id = api.get(queue_url).json()["items"][0]["id"]
    conversation = f"{queue_url}/{thread_id}"
    definition = {"version": 1, "nodes": [
        {"kind": "manual", "id": "manual", "x": 0, "y": 0},
        {"kind": "source", "id": "source", "x": 200, "y": 0, "channel_id": channel_id, "thread_id": thread_id},
        {"kind": "window", "id": "window", "x": 400, "y": 0, "days": 1},
    ], "edges": [{"source": "manual", "target": "source"}, {"source": "source", "target": "window"}]}
    workflow_ids = []
    run_paths = []
    with get_db() as db:
        db.get(Admin, 1).is_super_admin = True
        db.add(TeamUserMembership(admin_id=1, team_agent_id=7, role="owner"))
        db.add(line.HubLineAgent(channel_id=channel_id, team_id=7, configured_by=1, generation="test"))
        message = db.query(line.HubLineMessage).filter_by(thread_id=thread_id).one()
        for index in range(4):
            flow = convoflow.Workflow(owner_id=1, name=f"Workflow {index}", revision=1, definition=definition)
            db.add(flow)
            db.flush()
            workflow_ids.append(flow.id)
            for _ in range(4):
                row = convoflow.Run(workflow_id=flow.id, revision=1, definition=definition, at=message.at,
                                    start_at=message.at - timedelta(days=1), channel_id=channel_id,
                                    thread_id=thread_id, matched_count=1, message_ids=[message.id], logic=[])
                db.add(row)
                db.flush()
                run_paths.append(f"/api/admin/convoflow/workflows/{flow.id}/runs/{row.id}")
        db.add(Schedule(workflow_id=workflow_ids[0], revision=1, enabled=True, generation="original", frequency="daily",
                        local_time="09:00", timezone="Asia/Bangkok", weekday=0, deliver=False))

    own_workspace = api.post(workspaces, json={"name": "Support", "owner": "owner"}).json()["id"]
    other_workspace = api.post(workspaces, json={"name": "Other", "owner": "other"}).json()["id"]
    scope = f"{workspaces}/{own_workspace}/legacy-line-channels"
    preview_url = f"{scope}/{channel_id}/preview"
    assert api.get(scope).json() == [{"id": channel_id, "name": "Existing support"}]
    assert api.post(f"{workspaces}/{other_workspace}/legacy-line-channels", json={"channel_id": channel_id}).status_code == 404
    assert api.post(scope, json={"channel_id": channel_id}).status_code == 409
    plan = api.get(preview_url).json()
    assert plan["blockers"] == [] and plan["messages"] == 1 and plan["runs"] == 16
    assert plan["team"] == {"id": 7, "name": "Team 7"}
    assert plan["members"] == [{"role": "operator", "username": "operator"}]
    assert [row["id"] for row in plan["workflows"]] == workflow_ids
    assert plan["workflows"][0]["pause_schedule"]
    with get_db() as db:
        assert db.get(registry.WorkspaceChannel, channel_id) is None
        assert db.get(line.RetainedLineTeam, channel_id) is None
        db.get(convoflow.Workflow, workflow_ids[0]).revision += 1
    stale = {"channel_id": channel_id, "preview_revision": plan["preview_revision"]}
    assert api.post(scope, json=stale).status_code == 409
    with get_db() as db:
        db.get(TeamUserMembership, (1, 7)).role = "admin"
    assert api.get(preview_url).json()["blockers"] == ["team_ownership"]
    assert api.post(scope, json=stale).status_code == 409
    with get_db() as db:
        db.get(TeamUserMembership, (1, 7)).role = "owner"
    fresh = api.get(preview_url).json()
    assert api.post(scope, json={**stale, "preview_revision": fresh["preview_revision"]}).status_code == 201
    assert api.post(scope, json=stale).status_code == 201
    assert api.get(scope).json() == []
    assert api.get(channel + "/members").status_code == 409
    assert api.get(channel + "/line/agent").json()["retained_team_name"] == "Team 7"
    assert api.get(channel + "/line/settings").json()["webhook_path"] == enabled.json()["webhook_path"]
    flows = api.get("/api/admin/convoflow/workflows", params={"workspace_id": own_workspace}).json()
    assert {row["id"] for row in flows} == set(workflow_ids)
    for path in run_paths:
        before = api.get(path)
        assert before.status_code == 200
        assert before.json()["messages"][0]["text"] == "Prior message"
    with get_db() as db:
        assert not db.get(Schedule, workflow_ids[0]).enabled
        assert db.get(Schedule, workflow_ids[0]).paused_by_edit
        # A moved workflow is stored with the selection that reads exactly what its channel Source read.
        for key in workflow_ids:
            assert db.get(convoflow.Workflow, key).definition["nodes"][1] == {
                "kind": "source", "id": "source", "x": 200, "y": 0,
                "selection": {"kind": "rooms", "rooms": [{"channel_id": channel_id, "room_id": thread_id}]}}

    responder = AsyncMock(return_value=LineAgentReply("Same team reply"))
    monkeypatch.setattr(line, "agent_reply", responder)
    incoming = event(991, "Following message", source={"type": "user", "userId": "U" + "d" * 32})
    incoming["replyToken"] = "test-reply"
    assert webhook(api, enabled.json()["webhook_path"], incoming).status_code == 200
    assert responder.await_args.args[0] == 7 and sent
    actor[0] = "operator"
    assert api.get(conversation).json()["messages"][0]["text"] == "Prior message"
    assert api.get(run_paths[0]).status_code == 404
    actor[0] = "other"
    assert api.get(conversation).status_code == 404
    assert api.get(run_paths[0]).status_code == 404


def test_workspace_teams_isolate_management_and_incoming_line_runs(fixture, monkeypatch):
    api, actor, sent, get_db = fixture
    workspaces = "/api/admin/workspaces"
    with get_db() as db:
        db.get(Admin, 1).is_super_admin = True
    shop_a = api.post(workspaces, json={"name": "Shop A", "owner": "owner"}).json()["id"]
    shop_b = api.post(workspaces, json={"name": "Shop B", "owner": "other"}).json()["id"]
    a, b = f"{workspaces}/{shop_a}", f"{workspaces}/{shop_b}"
    a_id = api.post(a + "/channels", json={"name": "LINE A"}).json()["id"]
    a2_id = api.post(a + "/channels", json={"name": "LINE A2"}).json()["id"]
    actor[0] = "other"
    b_id = api.post(b + "/channels", json={"name": "LINE B"}).json()["id"]
    members = [
        {"name": "Support", "instructions": "Answer service questions."},
        {"name": "Returns", "instructions": "Help with the return policy."},
    ]
    draft = {"name": "Support team", "members": members}
    other_team = api.post(b + "/teams", json=draft)
    assert other_team.status_code == 201, other_team.text
    other_team = other_team.json()
    actor[0] = "owner"
    shared = api.post(a + "/teams", json=draft)
    assert shared.status_code == 201, shared.text
    shared = shared.json()
    assert api.post(a + "/teams", json={**draft, "channel_id": b_id}).status_code == 404
    auth = f"{a}/channels/{a_id}/access"
    assert api.put(auth, json={"username": "operator", "role": "manager"}).status_code == 200
    root = f"{REGISTRY}/{a_id}/line"
    enabled = api.put(root + "/settings", json={"secret": SECRET, "token": TOKEN, "enabled": True})
    assert enabled.status_code == 200, enabled.text
    root_a2 = f"{REGISTRY}/{a2_id}/line"
    with get_db() as db:
        db.add(registry.HubLineAccount(channel_id=a2_id, credentials="fixture-only", enabled=False))

    actor[0] = "operator"
    view = api.get(a + "/teams").json()
    assert view == {"can_create_shared": False, "channels": [{"id": a_id, "name": "LINE A"}], "items": []}
    assert api.get(b + "/teams").status_code == 404
    assert api.put(a + f"/teams/{shared['id']}", json={**draft, "revision": 1}).status_code == 404
    assert api.post(a + "/teams", json=draft).status_code == 404
    assert api.post(a + "/teams", json={**draft, "channel_id": a2_id}).status_code == 404
    dedicated = api.post(a + "/teams", json={**draft, "name": "Dedicated team", "channel_id": a_id})
    assert dedicated.status_code == 201, dedicated.text
    team_id = dedicated.json()["id"]
    team_path = f"{a}/teams/{team_id}"
    assert api.get(root + "/agent").json()["teams"] == [
        {"id": team_id, "name": "Dedicated team"}, {"id": shared["id"], "name": "Support team"},
    ]
    assert api.put(root + "/agent", json={"team_id": other_team["id"]}).status_code == 404
    assert api.put(root_a2 + "/agent", json={"team_id": team_id}).status_code == 404
    assert api.put(root + "/agent", json={"team_id": shared["id"]}).status_code == 200
    assert api.put(root + "/agent", json={"team_id": team_id}).json()["team_id"] == team_id

    actor[0] = "other"
    assert api.get(a + "/teams").status_code == 404
    assert api.put(team_path, json={**draft, "revision": 1}).status_code == 404
    assert api.get(root + "/agent").status_code == 404

    actor[0] = "operator"
    changed = api.put(team_path, json={**draft, "name": "Scoped team", "revision": 1})
    assert changed.status_code == 200, changed.text
    assert changed.json()["revision"] == 2
    assert api.put(team_path, json={**draft, "revision": 1}).status_code == 409
    assert api.delete(team_path, params={"revision": 1}).status_code == 409
    actor[0] = "owner"
    assert api.put(root_a2 + "/agent", json={"team_id": team_id}).status_code == 404
    assert api.delete(auth, params={"username": "operator"}).status_code == 204
    actor[0] = "operator"
    assert api.put(team_path, json={**draft, "revision": 2}).status_code == 404
    assert api.put(root + "/agent", json={"team_id": shared["id"]}).status_code == 404

    async def run(entry, context):
        assert entry.name == "Workspace team coordinator"
        assert [route.agent_name for route in entry.handoffs] == ["Support", "Returns"]
        assert entry.tools == []
        assert context == [{"role": "user", "content": "Hello Support"}]
        return type("Result", (), {"final_output": "Workspace response"})()

    model = AsyncMock(side_effect=run)
    monkeypatch.setattr(agent_execution, "run_agent", model)
    hook = enabled.json()["webhook_path"]
    assert webhook(api, hook, {**event(1, "Hello Support"), "replyToken": "r1"}).status_code == 200
    model.assert_awaited_once()
    assert sent == [({"replyToken": "r1", "messages": [{"type": "text", "text": "Workspace response"}]}, None)]

    actor[0] = "owner"
    async def change_team_while_generating(*_):
        with get_db() as db:
            team = db.get(workspace_teams.WorkspaceTeam, team_id)
            team.revision += 1
        return LineAgentReply("Stale output")

    displaced = AsyncMock(side_effect=change_team_while_generating)
    monkeypatch.setattr(line, "reply_workspace_team", displaced)
    assert webhook(api, hook, {**event(2, "Do not send after edit"), "replyToken": "r2"}).status_code == 200
    displaced.assert_awaited_once()
    assert len(sent) == 1
    assert api.delete(team_path, params={"revision": 3}).status_code == 204
    assert api.get(root + "/agent").json()["team_id"] is None
    thread, = api.get(root + "/conversations").json()["items"]
    assert thread["mode"] == "MANUAL"
    assert webhook(api, hook, {**event(3, "Human follow-up"), "replyToken": "r3"}).status_code == 200
    assert displaced.await_count == 1 and len(sent) == 1
    assert api.put(root + "/agent", json={"team_id": team_id}).status_code == 404


def test_convosight_counts_and_exports_only_managed_workspace_channels(fixture, monkeypatch):
    api, actor, _, get_db = fixture
    monkeypatch.setattr(convosight, "utc_now", lambda: datetime(2026, 1, 8, 12))
    monkeypatch.setattr(admin_routes.database, "is_operator_only_user", lambda user: False)
    with get_db() as db:
        db.get(Admin, 1).is_super_admin = True
    workspace = "/api/admin/workspaces"
    a = api.post(workspace, json={"name": "Shop A", "owner": "owner"}).json()["id"]
    b = api.post(workspace, json={"name": "Shop B", "owner": "other"}).json()["id"]
    path = f"{workspace}/{a}/convosight"
    channel_a = api.post(f"{workspace}/{a}/channels", json={"name": "=LINE A"}).json()["id"]
    channel_a2 = api.post(f"{workspace}/{a}/channels", json={"name": "LINE A2"}).json()["id"]
    actor[0] = "other"
    channel_b = api.post(f"{workspace}/{b}/channels", json={"name": "Hidden channel B"}).json()["id"]
    actor[0] = "owner"
    access = f"{workspace}/{a}/channels/{channel_a}/access"
    assert api.put(access, json={"username": "operator", "role": "manager"}).status_code == 200
    hidden_access = f"{workspace}/{a}/channels/{channel_a2}/access"
    assert api.put(hidden_access, json={"username": "operator", "role": "viewer"}).status_code == 200
    legacy = create(api, "Legacy outside report")

    with get_db() as db:
        for channel in (channel_a, channel_a2, channel_b, legacy):
            db.add(registry.HubLineAccount(channel_id=channel, credentials="", enabled=False))
        db.flush()
        def seed_thread(channel, recipient, records):
            thread = line.HubLineThread(channel_id=channel, kind="user", recipient=recipient)
            db.add(thread)
            db.flush()
            for at, role, status, request in records:
                db.add(line.HubLineMessage(thread_id=thread.id, at=datetime.fromisoformat(at), text="private content",
                                          role=role, status=status, request_id=request))
        seed_thread(channel_a, "group-1", [
            ("2026-01-01T17:01:00", "user", "received", None),
            ("2026-01-01T17:02:00", "assistant", "failed", "failed"),
            ("2026-01-01T17:03:00", "assistant", "accepted", "operator"),
            ("2026-01-02T08:00:00", "user", "received", None),
            ("2026-01-02T08:03:00", "assistant", "accepted", None),
            ("2026-01-02T08:05:00", "user", "removed", None),
        ])
        seed_thread(channel_a, "old-backlog", [("2026-01-01T16:59:00", "user", "received", None)])
        seed_thread(channel_a, "unanswered", [
            ("2026-01-08T02:00:00", "user", "received", None),
            ("2026-01-08T02:01:00", "assistant", "sending", "pending"),
        ])
        for channel in (channel_a2, channel_b, legacy):
            seed_thread(channel, f"exclusive-{channel}", [("2026-01-08T03:00:00", "user", "received", None)])
    report = api.get(path)
    assert report.status_code == 200, report.text
    body = report.json()
    assert report.headers["Cache-Control"] == "private, no-store"
    assert body["timezone"] == "Asia/Bangkok"
    assert body["first_day"] == "2026-01-02"
    assert body["daily"][0] == {"day": "2026-01-02", "incoming": 2, "human": 1, "ai": 1}
    assert body["totals"] == {"incoming": 4, "human": 1, "ai": 1, "conversations": 3,
                              "awaiting": 3, "overdue": None, "reply_samples": 1, "first_reply_seconds": 120,
                              "first_reply_p50_seconds": 120, "first_reply_p90_seconds": 120}
    assert {row["id"] for row in body["channels"]} == {channel_a, channel_a2}
    assert api.get(path, params={"channel_id": channel_b}).status_code == 404
    assert api.get(path, params={"channel_id": legacy}).status_code == 404
    assert api.get(f"{workspace}/{b}/convosight").status_code == 404  # Platform admin is not the Workspace owner.
    assert api.get(path, params={"period": "all"}).status_code == 422

    actor[0] = "operator"
    header = {"Authorization": f"Bearer {create_access_token({'sub': actor[0], 'is_workspace_only': True})}"}
    assert api.get(workspace + "/convosight", headers=header).json() == [{"id": a, "name": "Shop A"}]
    manager_report = api.get(path, headers=header, params={"period": "30d"}).json()
    assert [row["id"] for row in manager_report["breakdown"]] == [channel_a]
    assert len(manager_report["daily"]) == 30
    assert manager_report["totals"]["incoming"] == 4
    assert api.get(path, headers=header, params={"channel_id": channel_a2}).status_code == 404
    assert api.get(path + "/export", headers=header, params={"channel_id": channel_a2}).status_code == 404
    exported = api.get(path + "/export", headers=header, params={"channel_id": channel_a})
    assert exported.status_code == 200
    assert exported.headers["Content-Disposition"] == 'attachment; filename="convosight.csv"'
    row, = csv.DictReader(StringIO(exported.content.decode("utf-8-sig")))
    assert row["channel"] == "'=LINE A"
    assert row["incoming"] == "3"
    assert "private content" not in exported.text
    assert api.get("/api/admin/analytics/summary", headers=header).status_code == 403

    actor[0] = "owner"
    assert api.delete(access, params={"username": "operator"}).status_code == 204
    actor[0] = "operator"
    assert api.get(path, headers=header).status_code == 404
    assert api.get(workspace + "/convosight", headers=header).json() == []


def test_convosight_merges_only_pinned_web_chat_and_attributes_team_replies(fixture, monkeypatch):
    api, actor, _, get_db = fixture
    monkeypatch.setattr(convosight, "utc_now", lambda: datetime(2026, 1, 8, 12))
    monkeypatch.setenv("CONVOSIGHT_WEB_TIMEZONE", "Asia/Bangkok")
    with get_db() as db:
        db.get(Admin, 1).is_super_admin = True
        db.add_all([
            ApiKey(id=20, name="Shop A Web", key="fixture-a", team_agent_id=7, channel_type="web_widget"),
            ApiKey(id=21, name="Shop B Web", key="fixture-b", team_agent_id=8, channel_type="web_widget"),
            ApiKey(id=22, name="Other key on Team 7", key="fixture-a2", team_agent_id=7, channel_type="web_widget"),
            TeamUserMembership(admin_id=1, team_agent_id=7, role="owner"),
            TeamUserMembership(admin_id=3, team_agent_id=8, role="owner"),
        ])
    base = "/api/admin/workspaces"
    a = api.post(base, json={"name": "Shop A", "owner": "owner"}).json()["id"]
    b = api.post(base, json={"name": "Shop B", "owner": "other"}).json()["id"]
    path_a, path_b = (f"{base}/{key}/convosight" for key in (a, b))
    attach_a, attach_b = (path + "/web-sources" for path in (path_a, path_b))
    candidate = api.get(attach_a)
    assert candidate.status_code == 200, candidate.text
    assert {row["id"] for row in candidate.json()} == {20, 22}
    assert "fixture-a" not in candidate.text
    assert api.post(attach_a, json={"api_key_id": 21}).status_code == 404
    response = api.post(attach_a, json={"api_key_id": 20})
    assert response.status_code == 201, response.text
    web_a = response.json()["id"]
    assert api.post(attach_a, json={"api_key_id": 20}).json()["id"] == web_a
    assert web_a not in {row["id"] for row in api.get(REGISTRY).json()}
    assert api.delete(f"{REGISTRY}/{web_a}").status_code == 404

    line_a = api.post(f"{base}/{a}/channels", json={"name": "Shop A LINE"}).json()["id"]
    team = api.post(f"{base}/{a}/teams", json={"name": "Store support",
                   "members": [{"name": "Support", "instructions": "Answer service questions."}]}).json()["id"]
    actor[0] = "other"
    assert api.post(attach_b, json={"api_key_id": 20}).status_code == 404
    web_b = api.post(attach_b, json={"api_key_id": 21}).json()["id"]

    with get_db() as db:
        def seed_web(session, key_id, team_id, channel_type, rows):
            conversation = Conversation(session_id=session, api_key_id=key_id, team_agent_id=team_id,
                                        channel_type=channel_type, started_at=datetime(2026, 1, 3, 0, 1))
            db.add(conversation)
            db.flush()
            for minute, role, label in rows:
                db.add(ConversationMessage(conversation_id=conversation.id, timestamp=datetime(2026, 1, 3, 0, minute),
                                           role=role, agent_name=label, content="private customer text"))
        seed_web("web-a", 20, 7, "web_widget", [(1, "user", None), (3, "assistant", "Admin (Manual Mode)"),
                                                (4, "assistant", "Support"), (5, "tool", None)])
        seed_web("web-b", 21, 8, "web_widget", [(5, "user", None)])
        seed_web("wrong-team", 20, 8, "web_widget", [(5, "user", None)])
        seed_web("wrong-key", 22, 7, "web_widget", [(5, "user", None)])
        seed_web("wrong-origin", 20, 7, "line", [(5, "user", None)])
        db.add(registry.HubLineAccount(channel_id=line_a, credentials="", enabled=False))
        db.flush()
        thread = line.HubLineThread(channel_id=line_a, kind="user", recipient="fixture")
        db.add(thread)
        db.flush()
        for minute, role, status in [(1, "user", "received"), (2, "assistant", "accepted"), (3, "assistant", "accepted")]:
            message = line.HubLineMessage(thread_id=thread.id, role=role, status=status, text="fixture",
                                          at=datetime(2026, 1, 2, 17, minute))
            db.add(message)
            db.flush()
            if minute == 2:
                db.add(line.WorkspaceLineReplyTeam(message_id=message.id, team_id=team))

    assert api.get(path_a).status_code == 404
    assert api.get(path_b, params={"channel_id": web_a}).status_code == 404
    assert api.get(path_b).json()["totals"]["incoming"] == 1
    actor[0] = "owner"
    report = api.get(path_a)
    assert report.status_code == 200, report.text
    data = report.json()
    assert data["totals"] == {"incoming": 2, "human": 1, "ai": 3, "conversations": 2, "awaiting": 0,
                              "overdue": None, "reply_samples": 2, "first_reply_seconds": 90,
                              "first_reply_p50_seconds": 60, "first_reply_p90_seconds": 120}
    assert {row["kind"] for row in data["breakdown"]} == {"line", "web_chat"}
    assert [row for row in data["daily"] if row["incoming"]] == [{"day": "2026-01-03", "incoming": 2, "human": 1, "ai": 3}]
    assert data["teams"] == [
        {"id": 7, "name": "Team 7", "kind": "web_chat", "ai": 1},
        {"id": team, "name": "Store support", "kind": "line", "ai": 1},
    ]
    assert api.get(path_a, params={"channel_id": web_a}).json()["teams"] == data["teams"][:1]
    assert api.get(path_a, params={"channel_id": web_b}).status_code == 404
    assert api.put(f"{base}/{a}/channels/{web_a}/access", json={"username": "operator", "role": "manager"}).status_code == 200
    actor[0] = "operator"
    assert api.get(attach_a).status_code == 404
    manager = api.get(path_a).json()
    assert [row["id"] for row in manager["breakdown"]] == [web_a]
    assert manager["totals"]["incoming"] == 1
    assert api.get(path_a + "/export", params={"channel_id": line_a}).status_code == 404
    export = api.get(path_a + "/export", params={"channel_id": web_a})
    row, = csv.DictReader(StringIO(export.content.decode("utf-8-sig")))
    assert row["source_type"] == "web_chat" and row["incoming"] == "1"
    assert "private customer text" not in export.text

    actor[0] = "owner"
    assert api.delete(attach_a + f"/{web_a}").status_code == 204
    assert api.get(path_a, params={"channel_id": web_a}).status_code == 404
    assert api.post(attach_a, json={"api_key_id": 20}).json()["id"] == web_a
    with get_db() as db:
        db.get(ApiKey, 20).team_agent_id = 8
    assert api.get(path_a, params={"channel_id": web_a}).status_code == 404


def test_convosight_queue_targets_percentiles_and_hours_follow_channel_scope(fixture, monkeypatch):
    api, actor, _, get_db = fixture
    monkeypatch.setattr(convosight, "utc_now", lambda: datetime(2026, 1, 8, 12))
    monkeypatch.setenv("CONVOSIGHT_WEB_TIMEZONE", "Asia/Bangkok")
    with get_db() as db:
        db.get(Admin, 1).is_super_admin = True
        db.add_all([ApiKey(id=20, name="Shop A Web", key="fixture-a", team_agent_id=7, channel_type="web_widget"),
                    TeamUserMembership(admin_id=1, team_agent_id=7, role="owner")])
    base = "/api/admin/workspaces"
    a = api.post(base, json={"name": "Shop A", "owner": "owner"}).json()["id"]
    b = api.post(base, json={"name": "Shop B", "owner": "other"}).json()["id"]
    path, path_b = f"{base}/{a}/convosight", f"{base}/{b}/convosight"
    web = api.post(path + "/web-sources", json={"api_key_id": 20}).json()["id"]
    line_a = api.post(f"{base}/{a}/channels", json={"name": "Shop LINE"}).json()["id"]
    access = f"{base}/{a}/channels/{line_a}/access"
    assert api.put(access, json={"username": "operator", "role": "manager"}).status_code == 200
    actor[0] = "other"
    line_b = api.post(f"{base}/{b}/channels", json={"name": "Shop B LINE"}).json()["id"]
    actor[0] = "owner"

    with get_db() as db:
        db.add_all(registry.HubLineAccount(channel_id=channel, credentials="", enabled=False) for channel in (line_a, line_b))
        db.flush()

        def seed_line(channel, recipient, records, **thread_fields):
            thread = line.HubLineThread(channel_id=channel, kind="user", recipient=recipient, **thread_fields)
            db.add(thread)
            db.flush()
            ids = []
            for at, role, status in records:
                message = line.HubLineMessage(thread_id=thread.id, at=datetime.fromisoformat(at), text="private content",
                                              role=role, status=status)
                db.add(message)
                db.flush()
                ids.append(message.id)
            return thread.id, ids

        def seed_web(session, records):
            conversation = Conversation(session_id=session, api_key_id=20, team_agent_id=7, channel_type="web_widget",
                                        started_at=datetime.fromisoformat(records[0][0]))
            db.add(conversation)
            db.flush()
            ids = []
            for local, role in records:
                message = ConversationMessage(conversation_id=conversation.id, timestamp=datetime.fromisoformat(local),
                                              role=role, content="private customer text")
                db.add(message)
                db.flush()
                ids.append(message.id)
            return conversation.id, ids

        repeat, repeat_ids = seed_line(line_a, "repeat", [("2026-01-08T02:00:00", "user", "received"),
                                                         ("2026-01-08T02:30:00", "user", "received")],
                                       display_name="Customer A", operator_id=2)
        seed_line(line_a, "cleared", [("2026-01-08T03:00:00", "user", "received"),
                                      ("2026-01-08T03:05:00", "assistant", "accepted")])
        _, returned_ids = seed_line(line_a, "returned", [
            ("2026-01-07T01:00:00", "user", "received"), ("2026-01-07T01:10:00", "assistant", "accepted"),
            ("2026-01-08T10:00:00", "user", "received"), ("2026-01-08T10:30:00", "user", "received"),
        ])
        seed_line(line_a, "failed-reply", [("2026-01-08T11:50:00", "user", "received"),
                                           ("2026-01-08T11:51:00", "assistant", "failed")])
        seed_line(line_b, "elsewhere", [("2026-01-08T11:00:00", "user", "received")])
        waiting_web, waiting_web_ids = seed_web("waiting", [("2026-01-08T08:00:00", "user")])
        seed_web("quick", [("2026-01-08T14:00:00", "user"), ("2026-01-08T14:01:00", "assistant")])
        seed_web("slow", [("2026-01-08T15:00:00", "user"), ("2026-01-08T15:20:00", "assistant")])

    report = api.get(path, params={"target_minutes": 60})
    assert report.status_code == 200, report.text
    data = report.json()
    assert data["target_seconds"] == 3600
    assert data["totals"] == {"incoming": 10, "human": 0, "ai": 4, "conversations": 7, "awaiting": 4, "overdue": 3,
                              "reply_samples": 4, "first_reply_seconds": 540,
                              "first_reply_p50_seconds": 300, "first_reply_p90_seconds": 1200}
    queue = data["queue"]
    assert (queue["total"], queue["limit"]) == (4, 100)
    assert [(item["kind"], item["waiting_seconds"], item["pending"], item["overdue"]) for item in queue["items"]] == [
        ("web_chat", 39600, 1, True), ("line", 36000, 2, True), ("line", 7200, 2, True), ("line", 600, 1, False),
    ]
    assert queue["items"][0] == {
        "channel_id": web, "channel_name": "Shop A Web", "kind": "web_chat", "thread_id": waiting_web, "title": None,
        "waiting_since": "2026-01-08T01:00:00+00:00", "waiting_seconds": 39600, "pending": 1, "assignee": None,
        "overdue": True, "open": {"kind": "web_chat", "team_agent_id": 7, "web_source_id": 20,
                                  "conversation_id": waiting_web, "message_id": waiting_web_ids[0]},
    }
    assert queue["items"][1] == {
        "channel_id": line_a, "channel_name": "Shop LINE", "kind": "line", "thread_id": repeat, "title": "Customer A",
        "waiting_since": "2026-01-08T02:00:00+00:00", "waiting_seconds": 36000, "pending": 2, "assignee": "operator",
        "overdue": True, "open": {"kind": "line", "line_channel_id": line_a, "thread_id": repeat,
                                  "message_id": repeat_ids[0]},
    }
    assert queue["items"][2]["waiting_since"] == "2026-01-08T10:00:00+00:00"
    assert queue["items"][2]["open"]["message_id"] == returned_ids[2]
    assert {row["kind"]: (row["awaiting"], row["overdue"], row["reply_samples"], row["first_reply_p50_seconds"],
                          row["first_reply_p90_seconds"]) for row in data["breakdown"]} == {
        "line": (3, 2, 2, 300, 600), "web_chat": (1, 1, 2, 60, 1200)}
    assert [row["hour"] for row in data["hourly"]] == list(range(24))
    assert {row["hour"]: row["incoming"] for row in data["hourly"] if row["incoming"]} == {
        8: 2, 9: 2, 10: 1, 14: 1, 15: 1, 17: 2, 18: 1}

    untargeted = api.get(path).json()
    assert untargeted["target_seconds"] is None and untargeted["totals"]["overdue"] is None
    assert {row["overdue"] for row in untargeted["breakdown"]} == {None}
    assert {item["overdue"] for item in untargeted["queue"]["items"]} == {None}
    for endpoint in (path, path + "/export"):
        for minutes in (0, 10081):
            assert api.get(endpoint, params={"target_minutes": minutes}).status_code == 422
    blank = {row["source_type"]: row for row in csv.DictReader(StringIO(
        api.get(path + "/export").content.decode("utf-8-sig")))}
    assert (blank["line"]["overdue_now"], blank["line"]["target_seconds"]) == ("", "")
    exported = api.get(path + "/export", params={"target_minutes": 60})
    rows = {row["source_type"]: row for row in csv.DictReader(StringIO(exported.content.decode("utf-8-sig")))}
    added = ["overdue_now", "target_seconds", "p50_first_reply_seconds", "p90_first_reply_seconds"]
    assert list(rows["line"])[-6:] == [*added, "report_complete", "excluded_reason"]
    assert (rows["line"]["report_complete"], rows["line"]["excluded_reason"]) == ("true", "")
    assert [rows["line"][key] for key in added] == ["2", "3600", "300", "600"]
    assert [rows["web_chat"][key] for key in added] == ["1", "3600", "60", "1200"]
    assert "private" not in exported.text

    actor[0] = "other"
    other = api.get(path_b).json()
    assert other["totals"]["awaiting"] == 1
    assert [other["totals"][key] for key in ("reply_samples", "first_reply_seconds", "first_reply_p50_seconds",
                                             "first_reply_p90_seconds")] == [0, None, None, None]
    assert api.get(path, params={"target_minutes": 60}).status_code == 404
    assert api.get(path + "/export").status_code == 404

    actor[0] = "operator"
    manager = api.get(path, params={"target_minutes": 60}).json()
    assert [row["id"] for row in manager["breakdown"]] == [line_a]
    assert {item["channel_id"] for item in manager["queue"]["items"]} == {line_a}
    assert (manager["queue"]["total"], manager["totals"]["awaiting"], manager["totals"]["overdue"]) == (3, 3, 2)
    assert sum(row["incoming"] for row in manager["hourly"]) == manager["totals"]["incoming"] == 7
    assert api.get(path, params={"channel_id": web}).status_code == 404
    assert api.get(path + "/export", params={"channel_id": web}).status_code == 404
    manager_csv = list(csv.DictReader(StringIO(api.get(path + "/export").content.decode("utf-8-sig"))))
    assert [row["source_type"] for row in manager_csv] == ["line"]

    actor[0] = "owner"
    assert api.delete(access, params={"username": "operator"}).status_code == 204
    actor[0] = "operator"
    assert api.get(path).status_code == 404
    assert api.get(path + "/export").status_code == 404
