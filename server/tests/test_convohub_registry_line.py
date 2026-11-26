import base64
from contextlib import contextmanager
import hmac
import json
import os
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app import admin_routes
from app import convohub_registry as registry, convohub_registry_line as line
from app.convohub_line_products import LineAgentReply
from app.convohub_line_transport import deliver
from app.orm_models import Admin, ApiKey, TeamAgent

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
    for model in (Admin, TeamAgent, ApiKey):
        model.__table__.create(engine)
    registry.RegistryBase.metadata.create_all(engine)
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
    assert api.get(REGISTRY).json()[0]["status"] == "linked"
    with get_db() as db:
        account = db.get(registry.HubLineAccount, channel_id)
        assert SECRET not in account.credentials and TOKEN not in account.credentials
    assert webhook(api, path, secret="wrong").status_code == 401
    assert webhook(api, path, bot=CUSTOMER).status_code == 403
    assert webhook(api, path).status_code == 200
    assert api.get(settings).json()["last_webhook_at"] is not None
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
