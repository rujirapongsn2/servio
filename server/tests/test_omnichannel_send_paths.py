from datetime import datetime
import time
from unittest.mock import AsyncMock
from uuid import uuid4

from sqlalchemy import select

from app import convohub_inbox as inbox, convohub_registry as registry, convohub_registry_line as line
from app.convohub_line_products import LineAgentReply
from app import omnichannel_consent
from app.omnichannel_consent import ContactConsent, record_consent
from app.orm_models import Admin
from test_convohub_inbox import CHAT, workspace  # noqa: F401
from test_convohub_registry_line import CUSTOMER, GROUP, REGISTRY, SECRET, TOKEN, create, event, fixture, webhook  # noqa: F401


START = int(time.time() * 1000) - 3_600_000


def follow(number, kind, *, at=None):
    return {"type": kind, "mode": "active", "webhookEventId": f"follow{number}",
            "source": {"type": "user", "userId": CUSTOMER}, "timestamp": START + 1000 * (number if at is None else at)}


def line_channel(api, get_db):
    channel_id = create(api)
    with get_db() as db:
        shop = registry.Workspace(name="Shop", owner_id=db.scalar(select(Admin.id).where(Admin.username == "owner")))
        db.add(shop)
        db.flush()
        db.add(registry.WorkspaceChannel(workspace_id=shop.id, channel_id=channel_id))
    root = f"{REGISTRY}/{channel_id}/line"
    path = api.put(root + "/settings", json={"secret": SECRET, "token": TOKEN, "enabled": True}).json()["webhook_path"]
    return channel_id, root, path


def history(get_db):
    with get_db() as db:
        return [(row.state, row.source) for row in db.scalars(select(ContactConsent).order_by(ContactConsent.id))]


def test_line_replies_stop_after_unfollow_and_resume_after_follow(fixture):
    api, _, sent, get_db = fixture
    channel_id, root, path = line_channel(api, get_db)
    group = {"type": "group", "groupId": GROUP, "userId": CUSTOMER}
    assert webhook(api, path, event(1, "Hello"), event(2, "Group hello", source=group)).status_code == 200
    rooms = {row["source_kind"]: f"{root}/conversations/{row['id']}" for row in api.get(root + "/conversations").json()["items"]}
    for room in rooms.values():
        assert api.put(room + "/mode", json={"mode": "MANUAL"}).status_code == 200

    assert webhook(api, path, follow(1, "unfollow"), follow(2, "unfollow")).status_code == 200
    assert history(get_db) == [("opted_out", "line_unfollow")], "a repeated unfollow is recorded once"
    refused = api.post(rooms["user"] + "/replies", json={"text": "Still there?", "request_id": str(uuid4())})
    assert refused.status_code == 422
    assert refused.json()["detail"] == {"reasons": ["opted_out"], "alternatives": []}
    assert sent == [] and [m["text"] for m in api.get(rooms["user"]).json()["messages"]] == ["Hello"], \
        "a refused reply is neither sent nor stored"
    group_reply = {"text": "Group answer", "request_id": str(uuid4())}
    assert api.post(rooms["group"] + "/replies", json=group_reply).json() == {"status": "accepted"}, \
        "one member's opt-out does not silence the group"

    assert webhook(api, path, follow(3, "follow")).status_code == 200
    assert history(get_db)[-1] == ("unknown", "line_follow")
    assert webhook(api, path, follow(9, "unfollow", at=2)).status_code == 200
    assert history(get_db)[-1] == ("unknown", "line_follow"), "a late or redelivered unfollow does not undo a newer follow"
    assert api.post(rooms["user"] + "/replies", json={"text": "Welcome back", "request_id": str(uuid4())}).json() == {
        "status": "accepted"}

    with get_db() as db:
        record_consent(db, db.get(registry.HubChannel, channel_id), db.get(registry.WorkspaceChannel, channel_id).workspace_id,
                       CUSTOMER, "opted_out", "staff")
    assert webhook(api, path, follow(4, "follow", at=7200)).status_code == 200
    assert history(get_db)[-1] == ("opted_out", "staff"), "a follow does not undo a staff opt-out"


def test_line_agent_does_not_answer_an_opted_out_customer(fixture, monkeypatch):
    api, _, sent, get_db = fixture
    channel_id, root, path = line_channel(api, get_db)
    model = AsyncMock(return_value=LineAgentReply("Agent answer"))
    monkeypatch.setattr(line, "agent_reply", model)
    monkeypatch.setattr(line, "active_binding", lambda *_, **__: line.ActiveLineAgent(7, "fixed"))
    assert webhook(api, path, follow(1, "unfollow")).status_code == 200
    assert webhook(api, path, {**event(1, "Question"), "replyToken": "r1"}).status_code == 200
    model.assert_not_called()

    async def unfollow_during_generation(*_):
        with get_db() as db:
            record_consent(db, db.get(registry.HubChannel, channel_id),
                           db.get(registry.WorkspaceChannel, channel_id).workspace_id, CUSTOMER, "opted_out", "staff")
        return LineAgentReply("Late answer")

    assert webhook(api, path, follow(3, "follow")).status_code == 200
    model.side_effect = unfollow_during_generation
    assert webhook(api, path, {**event(2, "Another question"), "replyToken": "r2"}).status_code == 200
    assert model.await_count == 1
    assert sent == [], "consent is checked again after the answer is generated"


def web_contact(state):
    with inbox.get_db() as db:
        bind = db.get_bind()
        Admin.__table__.create(bind, checkfirst=True)
        registry.RegistryBase.metadata.create_all(bind)
        db.add(Admin(id=1, username="owner", password_hash="unused", is_super_admin=False, created_at=datetime(2026, 1, 1)))
        db.add(registry.Workspace(id=1, name="Shop", owner_id=1))
        db.add(registry.HubChannel(id=5, name="Widget", kind="team_agent"))
        db.add(registry.WorkspaceChannel(workspace_id=1, channel_id=5))
        db.add(registry.WorkspaceWebSource(channel_id=5, api_key_id=10, team_id=1))
        db.flush()
        record_consent(db, db.get(registry.HubChannel, 5), 1, "visitor-1", state, "staff")
        db.commit()


def test_web_chat_reply_respects_a_workspace_opt_out(workspace):
    client, _, manager, helper = workspace
    manager.sessions["live-10"].channel_user_id = "visitor-1"
    web_contact("opted_out")
    assert client.put(CHAT + "/mode", json={"mode": "MANUAL"}).status_code == 200
    refused = client.post(CHAT + "/replies", json={"text": "Hello"})
    assert refused.status_code == 422
    assert refused.json()["detail"] == {"reasons": ["opted_out"], "alternatives": []}
    helper.send_admin_message.assert_not_awaited()
    assert not manager.sessions["live-10"].operator_reply_in_progress
    manager.sessions["live-10"].channel_user_id = "visitor-2"
    assert client.post(CHAT + "/replies", json={"text": "Hello"}).json() == {"status": "sent"}, \
        "another visitor of the same widget is unaffected"


def test_line_keeps_working_before_the_consent_table_is_installed(fixture, monkeypatch):
    api, _, sent, get_db = fixture
    _, root, path = line_channel(api, get_db)
    with get_db() as db:
        ContactConsent.__table__.drop(db.connection())
    monkeypatch.setattr(omnichannel_consent, "installed", False)
    assert webhook(api, path, follow(1, "unfollow"), event(1, "Hello")).status_code == 200
    room, = api.get(root + "/conversations").json()["items"]
    url = f"{root}/conversations/{room['id']}"
    assert [m["text"] for m in api.get(url).json()["messages"]] == ["Hello"], "messages in the same batch are kept"
    assert api.put(url + "/mode", json={"mode": "MANUAL"}).status_code == 200
    assert api.post(url + "/replies", json={"text": "Hi", "request_id": str(uuid4())}).json() == {"status": "accepted"}
    assert len(sent) == 1
