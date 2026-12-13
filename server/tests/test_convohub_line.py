import asyncio
import base64
from contextlib import contextmanager
import hashlib
import hmac
from io import BytesIO
import json
import os
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import httpx
from PIL import Image
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app import admin_routes, convohub_inbox, convohub_line as line
from app import convohub_line_setup as setup
from app.auth import get_current_user
from app.convohub_line_models import LineBase, LineEntry
from app.convohub_line_transport import deliver
from app.orm_models import ChannelConfig, TeamAgent

BOT = "U" + "a" * 32
CUSTOMER = "U" + "b" * 32
SECRET = "fixture-secret"
WEBHOOK = "/api/public/teams/tak/channels/line/webhook"
PREFIX = "/api/admin/team-agents/7/convohub"
CHANNEL = PREFIX + "/line-channels/2"


@pytest.fixture
def fixture(monkeypatch):
    postgres = os.getenv("CONVOHUB_TEST_DATABASE_URL")
    base = create_engine(postgres) if postgres else None
    schema = "line_test_" + uuid4().hex
    if base:
        with base.begin() as connection:
            connection.execute(text(f"CREATE SCHEMA {schema}"))
        engine = create_engine(postgres, connect_args={"options": f"-csearch_path={schema}"})
    else:
        engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    for model in (TeamAgent, ChannelConfig):
        model.__table__.create(engine)
    LineBase.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([TeamAgent(id=team, name=f"Team {team}", slug=f"team-{team}") for team in (7, 8)])
        db.flush()
        for team, channel in ((7, 2), (8, 3), (None, 4)):
            db.add(ChannelConfig(id=channel, team_agent_id=team, type="line", name="Fixture LINE", is_active=True,
                                 config={"channel_id": f"{channel}000", "channel_secret": SECRET,
                                         "channel_access_token": "fixture-token"}))
        db.commit()

    @contextmanager
    def get_db():
        with Session(engine) as db:
            yield db
            db.commit()

    monkeypatch.setenv("CONVOHUB_LINE_TEAM_ID", "7")
    monkeypatch.setenv("CONVOHUB_LINE_BOT_USER_ID", BOT)
    monkeypatch.setattr(line, "get_db", get_db)
    monkeypatch.setattr(setup, "get_db", get_db)
    monkeypatch.setattr(setup, "has_team_access", lambda user, team, role: user == "alice" and team == 7 and role == "admin")
    monkeypatch.setattr(convohub_inbox, "has_team_access", lambda user, team, role: team == 7 and role == "operator" and user in ("alice", "bob"))
    monkeypatch.setattr(admin_routes.database, "get_team_agent_by_slug", lambda slug: {"id": 7, "status": "active"} if slug == "tak" else None)
    send = AsyncMock(return_value="accepted")
    agent = AsyncMock(return_value="Agent answer")
    notify = AsyncMock()
    monkeypatch.setattr(line, "deliver", send)
    monkeypatch.setattr(line, "agent_reply", agent)
    monkeypatch.setattr(line.session_manager, "broadcast_sessions_list", notify)
    app = FastAPI()
    app.include_router(admin_routes.router)
    app.include_router(admin_routes.public_router)
    app.dependency_overrides[get_current_user] = lambda: "alice"
    with TestClient(app) as client:
        yield client, app, send, agent, notify
    engine.dispose()
    if base:
        with base.begin() as connection:
            connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        base.dispose()


def body_event(event_id="receipt1", message_id="101", message_type="text", **changes):
    return {
        "type": "message", "mode": "active", "timestamp": 1770000000000,
        "webhookEventId": event_id, "source": {"type": "user", "userId": CUSTOMER},
        "replyToken": "reply-token", "message": {"type": message_type, "id": message_id, "text": "สวัสดีครับ"},
        **changes,
    }


def webhook(client, *events, destination=BOT, signature=True):
    body = json.dumps({"destination": destination, "events": events}, ensure_ascii=False).encode()
    signed = base64.b64encode(hmac.digest(SECRET.encode(), body, hashlib.sha256)).decode()
    return client.post(WEBHOOK, content=body, headers={"X-Line-Signature": signed if signature else "invalid"})


def thread(client):
    response = client.get(CHANNEL + "/conversations")
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert len(items) == 1
    return CHANNEL + f"/conversations/{items[0]['id']}"


def test_signed_webhook_ignores_duplicates_and_keeps_history(fixture):
    client, _, send, agent, notify = fixture
    assert webhook(client, body_event(), signature=False).status_code == 401
    assert webhook(client, body_event(), destination="wrong").status_code == 403
    assert client.get(CHANNEL + "/conversations").json()["items"] == []
    assert webhook(client).json()["events_processed"] == 0
    event = body_event()
    assert webhook(client, event).json()["events_processed"] == 1
    assert webhook(client, event, body_event(event_id="other-event")).json()["events_processed"] == 0
    assert webhook(client, body_event(source={"type": "group", "userId": CUSTOMER})).json()["events_processed"] == 0
    agent.assert_awaited_once_with(7, [{"role": "user", "content": "สวัสดีครับ"}])
    send.assert_awaited_once_with("fixture-token", "Agent answer", reply_token="reply-token")
    assert notify.await_count >= 1
    history = client.get(thread(client))
    assert [(item["text"], item["delivery_status"]) for item in history.json()["messages"]] == [
        ("สวัสดีครับ", "received"), ("Agent answer", "accepted"),
    ]
    for private in (CUSTOMER, SECRET, "fixture-token", "reply-token"):
        assert private not in history.text


def test_takeover_during_model_generation_suppresses_the_ai_reply(fixture):
    client, _, send, agent, _ = fixture

    async def takeover(*_):
        with line.get_db() as db:
            account = line.get_account(db, 7, 2)
            chat = db.scalar(line.thread_query(account))
            thread_id = chat.id
        await line.line_mode(7, 2, thread_id, line.ModeAction(mode="MANUAL"), "alice")
        return "Suppressed AI response"

    agent.side_effect = takeover
    assert webhook(client, body_event()).status_code == 200
    send.assert_not_awaited()
    agent.reset_mock()
    assert webhook(client, body_event("receipt2", "102")).status_code == 200
    agent.assert_not_awaited()
    path = thread(client)
    assert client.get(path).json()["can_reply"]
    assert client.put(path + "/mode", json={"mode": "AI"}).status_code == 200


@pytest.mark.skipif(not os.getenv("CONVOHUB_TEST_DATABASE_URL"), reason="Requires disposable PostgreSQL")
def test_concurrent_redelivery_only_creates_one_message_and_one_reply(fixture):
    client, _, send, _, _ = fixture
    with ThreadPoolExecutor(max_workers=4) as pool:
        counts = list(pool.map(lambda _: webhook(client, body_event()).json()["events_processed"], range(4)))
    assert sorted(counts) == [0, 0, 0, 1]
    send.assert_awaited_once()
    assert len(client.get(thread(client)).json()["messages"]) == 2


def test_operator_reply_records_uncertainty_and_never_replays_the_push(fixture):
    client, app, send, agent, _ = fixture
    agent.return_value = ""
    assert webhook(client, body_event()).status_code == 200
    path = thread(client)
    assert client.put(path + "/mode", json={"mode": "MANUAL"}).status_code == 200
    payload = {"text": "คำตอบจากเจ้าหน้าที่", "request_id": str(uuid4())}

    app.dependency_overrides[get_current_user] = lambda: "bob"
    assert client.post(path + "/replies", json=payload).status_code == 409
    app.dependency_overrides[get_current_user] = lambda: "alice"
    send.return_value = "unconfirmed"
    assert client.post(path + "/replies", json=payload).json() == {"status": "unconfirmed"}
    assert client.post(path + "/replies", json=payload).json() == {"status": "unconfirmed"}
    assert client.post(path + "/replies", json={**payload, "text": "อื่น ๆ"}).status_code == 409
    send.assert_awaited_once_with("fixture-token", payload["text"], recipient=CUSTOMER,
                                  request_id=payload["request_id"])
    assert client.get(path).json()["messages"][-1]["delivery_status"] == "unconfirmed"
    assert client.get(path.replace("/7/", "/8/")).status_code == 403


def test_photo_is_saved_privately_and_unsend_removes_it(fixture, monkeypatch):
    client, _, send, agent, _ = fixture
    photo = BytesIO()
    Image.new("RGB", (32, 24), "#bbaa77").save(photo, "PNG")
    data = photo.getvalue()
    download = AsyncMock(return_value=data)
    put = Mock()
    get = Mock(return_value=data)
    remove = Mock()
    monkeypatch.setattr(line, "download_photo", download)
    monkeypatch.setattr(line.convohub_s3, "store_photo", put)
    monkeypatch.setattr(line.convohub_s3, "read_photo", get)
    monkeypatch.setattr(line.convohub_s3, "delete_photo", remove)
    assert webhook(client, body_event(message_type="image")).status_code == 200
    download.assert_awaited_once_with("fixture-token", "101")
    key, archived, mime = put.call_args.args
    assert key.startswith("convohub/line/7/2/") and CUSTOMER not in key
    assert archived == data and mime == "image/png"
    path = thread(client)
    history = client.get(path)
    item = history.json()["messages"][0]
    assert item["has_image"] and item["delivery_status"] == "photo_ready"
    assert key not in history.text
    image = path + f"/messages/{item['id']}/image"
    assert client.get(image).headers["content-type"] == "image/jpeg"
    assert client.get(image.replace("/7/", "/8/")).status_code == 403
    assert webhook(client, body_event("receipt2", type="unsend", unsend={"messageId": "101"})).status_code == 200
    assert client.get(image).status_code == 404
    assert client.get(path).json()["messages"] == []
    remove.assert_called_once_with(key)
    send.assert_not_awaited()
    agent.assert_not_awaited()


def test_unsend_before_redelivery_does_not_resurrect_photo_and_failure_is_shown(fixture, monkeypatch):
    client, _, _, _, _ = fixture
    bad_photo = AsyncMock(side_effect=ValueError("unavailable"))
    monkeypatch.setattr(line, "download_photo", bad_photo)
    assert webhook(client, body_event(type="unsend", unsend={"messageId": "101"})).status_code == 200
    assert webhook(client, body_event("receipt2", message_type="image")).json()["events_processed"] == 0
    bad_photo.assert_not_awaited()
    assert webhook(client, body_event("receipt3", "102", "image")).status_code == 200
    assert client.get(thread(client)).json()["messages"][-1]["delivery_status"] == "photo_failed"


def test_account_replacement_hides_old_history_and_blocks_reply(fixture):
    client, _, send, agent, _ = fixture
    agent.return_value = ""
    webhook(client, body_event())
    path = thread(client)
    with line.get_db() as db:
        account = db.get(ChannelConfig, 2)
        account.config = {**account.config, "channel_id": "replacement"}
    assert client.get(CHANNEL + "/conversations").json()["items"] == []
    assert client.get(path).status_code == 404
    assert client.get(path.replace("/2/", "/4/")).status_code == 404
    send.assert_not_awaited()


def test_line_transport_uses_retry_key_and_does_not_retry_uncertain_delivery():
    calls = []
    request_id = str(uuid4())

    def provider(request):
        calls.append(request)
        return httpx.Response(503)

    status = asyncio.run(deliver("fixture-token", "ข้อความ", recipient=CUSTOMER,
                                 request_id=request_id, transport=httpx.MockTransport(provider)))
    assert status == "unconfirmed"
    request, = calls
    assert str(request.url) == "https://api.line.me/v2/bot/message/push"
    assert request.headers["X-Line-Retry-Key"] == request_id
    assert json.loads(request.content) == {"to": CUSTOMER, "messages": [{"type": "text", "text": "ข้อความ"}]}


def test_setup_reports_saved_config_and_real_webhook_observations_without_credentials(fixture, monkeypatch):
    client, app, _, agent, _ = fixture
    path = PREFIX + "/line-setup"
    credentials = {"channel_secret": "new-fixture-secret", "channel_access_token": "new-fixture-token"}
    request = {"name": "Tak LINE", "channel_id": "2000", "bot_user_id": BOT, "active": True}
    response = client.put(path, json={**request, **credentials})
    assert response.status_code == 200
    assert response.json()["schema_ready"]
    assert response.json()["secret_saved"] and response.json()["token_saved"]
    assert response.headers["cache-control"] == "no-store"
    assert all(secret not in response.text for secret in credentials.values())
    assert client.get(path).json()["webhook_path"].endswith("/team-7/channels/line/webhook")
    assert client.get(path).json()["last_webhook_at"] is None
    assert client.get(path).json()["last_message_at"] is None

    async def bot(token):
        assert token == credentials["channel_access_token"]
        return "ok", BOT
    monkeypatch.setattr(setup, "lookup_bot_id", bot)
    assert client.post(path + "/check").json() == {"status": "ok"}
    malformed = client.put(path, json={**request, "channel_secret": "long-secret" * 100})
    assert malformed.status_code == 422 and "long-secret" not in malformed.text

    # Restore the fixture's signing secret while verifying write-only updates.
    assert client.put(path, json={**request, "channel_secret": SECRET}).status_code == 200
    assert client.put(path, json=request).status_code == 200
    agent.return_value = ""
    assert webhook(client).status_code == 200
    assert client.get(path).json()["last_webhook_at"] is not None
    assert client.get(path).json()["last_message_at"] is None
    assert webhook(client, body_event()).status_code == 200
    assert client.get(path).json()["last_message_at"] is not None
    assert client.put(path, json={**request, "channel_id": "999"}).status_code == 422
    app.dependency_overrides[get_current_user] = lambda: "bob"
    assert client.get(path).status_code == 403
    assert client.post(path + "/check").status_code == 403


def signed_body():
    raw = json.dumps({"destination": BOT, "events": [body_event()]}).encode()
    return raw, base64.b64encode(hmac.digest(SECRET.encode(), raw, hashlib.sha256)).decode()


def wait_until_blocked(call):
    with line.get_db() as probe:
        while not probe.scalar(text("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                                    "AND wait_event_type = 'Lock'")):
            assert not call.done(), call.result()
            probe.rollback()


@pytest.mark.skipif(not os.getenv("CONVOHUB_TEST_DATABASE_URL"), reason="row locks need PostgreSQL")
def test_unsigned_webhook_is_refused_without_waiting_for_the_channel_lock(fixture):
    raw, _ = signed_body()
    with ThreadPoolExecutor(1) as pool, line.get_db() as db:
        db.get(ChannelConfig, 2, with_for_update=True)
        call = pool.submit(line.persist_webhook, 7, raw, "invalid")
        with pytest.raises(HTTPException) as refused:
            call.result(timeout=10)
    assert refused.value.status_code == 401


@pytest.mark.skipif(not os.getenv("CONVOHUB_TEST_DATABASE_URL"), reason="row locks need PostgreSQL")
def test_webhook_signed_with_a_secret_rotated_while_it_waited_is_refused(fixture):
    client, *_ = fixture
    raw, signature = signed_body()
    with ThreadPoolExecutor(1) as pool:
        with line.get_db() as db:
            row = db.get(ChannelConfig, 2, with_for_update=True)
            call = pool.submit(line.persist_webhook, 7, raw, signature)
            wait_until_blocked(call)
            row.config = {**row.config, "channel_secret": "rotated-secret"}
        with pytest.raises(HTTPException) as refused:
            call.result(timeout=10)
    assert refused.value.status_code == 401
    assert client.get(CHANNEL + "/conversations").json()["items"] == []


def save_settings(client, config):
    response = client.put("/api/admin/channel-configs/line?team_agent_id=7",
                          json={"name": "Edited LINE", "is_active": True, "config": config})
    assert response.status_code == 200, response.text


def stored_config():
    with line.get_db() as db:
        return db.get(ChannelConfig, 2).config


def test_saving_channel_settings_keeps_webhook_observations_and_ignores_client_values(fixture, monkeypatch):
    client, _, _, agent, _ = fixture
    monkeypatch.setattr(admin_routes.database, "get_db", line.get_db)
    monkeypatch.setattr(admin_routes.database, "has_team_access", lambda user, team, role: team == 7)
    settings = {"channel_id": "2000", "channel_secret": SECRET, "channel_access_token": "fixture-token", "note": "edited"}
    faked = dict.fromkeys(setup.OBSERVATIONS, "2099-01-01T00:00:00+00:00")
    save_settings(client, {**settings, **faked})
    assert stored_config() == settings
    agent.return_value = ""
    assert webhook(client, body_event()).status_code == 200
    observed = {key: stored_config()[key] for key in setup.OBSERVATIONS}
    assert all(observed.values())
    save_settings(client, {**settings, **faked})
    assert stored_config() == {**settings, **observed}


@pytest.mark.skipif(not os.getenv("CONVOHUB_TEST_DATABASE_URL"), reason="row locks need PostgreSQL")
def test_saving_channel_settings_waits_for_a_webhook_writing_observations(fixture, monkeypatch):
    client, *_ = fixture
    monkeypatch.setattr(admin_routes.database, "get_db", line.get_db)
    monkeypatch.setattr(admin_routes.database, "has_team_access", lambda user, team, role: team == 7)
    settings = {"channel_id": "2000", "channel_secret": SECRET, "channel_access_token": "fixture-token", "note": "edited"}
    with ThreadPoolExecutor(1) as pool:
        with line.get_db() as webhook_db:
            row = webhook_db.get(ChannelConfig, 2, with_for_update=True)
            row.config = {**row.config, "convohub_last_webhook_at": "2026-01-01T00:00:00+00:00"}
            webhook_db.flush()
            saving = pool.submit(save_settings, client, settings)
            wait_until_blocked(saving)
        saving.result(timeout=10)
    assert stored_config() == {**settings, "convohub_last_webhook_at": "2026-01-01T00:00:00+00:00"}


def test_setup_discovers_bot_id_for_a_saved_draft_and_rejects_account_mismatch(fixture, monkeypatch):
    client, _, _, _, _ = fixture
    monkeypatch.delenv("CONVOHUB_LINE_BOT_USER_ID")
    path = PREFIX + "/line-setup"
    request = {"name": "Tak LINE", "channel_id": "2000", "bot_user_id": "", "active": False}
    assert client.put(path, json=request).status_code == 200
    monkeypatch.setattr(setup, "lookup_bot_id", AsyncMock(return_value=("ok", BOT)))
    assert client.post(path + "/check").json() == {"status": "identified", "bot_user_id": BOT}
    assert client.put(path, json={**request, "bot_user_id": CUSTOMER}).status_code == 200
    assert client.post(path + "/check").json() == {"status": "account_mismatch"}
