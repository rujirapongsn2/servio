import asyncio
import base64
from contextlib import contextmanager, nullcontext
from datetime import datetime
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app import convohub_inbox as inbox
from app import database
from app.analytics_service import AnalyticsService
from app.auth import get_current_user
from app.convohub_media import image_preview
from app.convohub_products import snapshot_carousel
from app.knowledge_image_search import KnowledgeCardRef
from app.orm_models import ApiKey, ChannelConfig, Conversation, ConversationMessage, TeamAgent
from app.session_manager import SessionInfo, SessionManager


@pytest.fixture
def workspace(monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    for model in (TeamAgent, ApiKey, ChannelConfig, Conversation, ConversationMessage):
        model.__table__.create(engine)
    now = datetime(2026, 11, 25, 12)
    with Session(engine) as db:
        for channel, team in ((10, 1), (11, 1), (20, 2)):
            db.add(ApiKey(id=channel, name=f"Channel {channel}", key=f"secret-{channel}", team_agent_id=team,
                          channel_type="web_widget", is_active=True))
            db.add(Conversation(id=channel, session_id=f"live-{channel}", team_agent_id=team,
                                channel_type="web_widget", api_key_id=channel, started_at=now))
            db.add(ConversationMessage(conversation_id=channel, role="user", content=f"Hello {channel}", timestamp=now))
            db.add(ConversationMessage(conversation_id=channel, role="tool", content="private tool output", timestamp=now))
        db.add_all([
            ChannelConfig(id=10, team_agent_id=1, name="Tak LINE", type="line", is_active=True,
                          config={"channel_id": "account", "channel_secret": "secret-line",
                                  "channel_access_token": "secret-token"}),
            ChannelConfig(id=12, team_agent_id=1, name="Tak Messenger", type="facebook", is_active=True,
                          config={"page_id": "account", "app_id": "app", "app_secret": "secret-app",
                                  "page_access_token": "secret-page", "verify_token": "secret-verify"}),
            ChannelConfig(id=21, team_agent_id=2, name="Other LINE", type="line", is_active=True,
                          config={"channel_id": "other-account"}),
        ])
        db.commit()

    @contextmanager
    def get_db():
        with Session(engine) as db:
            yield db

    manager = SessionManager()
    manager.sessions["live-10"] = SessionInfo(
        session_id="live-10", start_time=0, last_message_time=0,
        team_agent_id=1, api_key_id=10, channel_type="web_widget",
    )
    helper = AsyncMock()
    manager.active_helpers["live-10"] = helper
    monkeypatch.setattr(inbox, "get_db", get_db)
    monkeypatch.setattr(database, "get_db", get_db)
    monkeypatch.setattr(inbox, "session_manager", manager)
    monkeypatch.setattr(inbox, "has_team_access",
                        lambda user, team, role: user in ("alice", "bob") and team == 1 and role == "operator")
    app = FastAPI()
    app.include_router(inbox.router)
    app.dependency_overrides[get_current_user] = lambda: "alice"
    with TestClient(app) as client:
        yield client, app, manager, helper
    engine.dispose()


@pytest.fixture
def image_message(workspace):
    original = BytesIO()
    Image.new("RGB", (1200, 720), "#a58563").save(original, format="PNG")
    data_url = "data:image/png;base64," + base64.b64encode(original.getvalue()).decode("ascii")
    preview = image_preview(data_url)
    assert preview
    with inbox.get_db() as db:
        row = ConversationMessage(conversation_id=10, role="user", content="[image]",
                                  timestamp=datetime(2026, 11, 25, 13), tool_calls=preview)
        db.add(row)
        db.flush()
        message_id = row.id
        db.commit()
    return message_id


CHANNELS = "/team-agents/1/convohub/channels"
QUEUE = CHANNELS + "/10/conversations"
CHAT = QUEUE + "/10"


def test_photo_thumbnail_is_private_and_kept_with_history(workspace, image_message):
    client, app, manager, _ = workspace
    del manager.sessions["live-10"]
    history = client.get(CHAT)
    assert history.json()["messages"][-1]["has_image"] is True
    assert "base64" not in history.text and "convohub_image" not in history.text
    analytics_rows = database.get_conversation_messages(10)
    assert next(row for row in analytics_rows if row["id"] == image_message)["tool_calls"] is None
    path = f"{CHAT}/messages/{image_message}/image"
    response = client.get(path)
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert response.headers["cache-control"] == "private, no-store"
    with Image.open(BytesIO(response.content)) as thumbnail:
        assert thumbnail.size == (960, 576)
    assert client.get(f"{CHANNELS}/11/conversations/11/messages/{image_message}/image").status_code == 404
    app.dependency_overrides[get_current_user] = lambda: "outsider"
    assert client.get(path).status_code == 403


def test_preview_rejects_non_image_data():
    assert image_preview("data:image/svg+xml;base64,PHN2Zz4=") is None
    assert image_preview("data:image/png;base64,PHN2Zz4=") is None


def test_offline_history_restores_the_cards_sent_to_web_chat(workspace, monkeypatch):
    client, app, manager, _ = workspace
    del manager.sessions["live-10"]
    cards = [
        {"id": digit * 32, "asset_id": digit * 64, "title": title,
         "description": "", "source_label": f"{title}.png", "image_url": "expired"}
        for digit, title in (("a", "KLIPPAN"), ("b", "HYLTARP"))
    ]
    shown = {"type": "knowledge_product_carousel", "version": 1, "summary": "Two sofas", "products": cards}
    refs = {card["id"]: KnowledgeCardRef(1, card["title"], "c" * 64, card["asset_id"]) for card in cards}
    snapshot = snapshot_carousel(shown, refs)
    assert snapshot is not None and "image_url" not in snapshot["products"][0]["product"]
    with inbox.get_db() as db:
        db.add(ConversationMessage(conversation_id=10, role="assistant", content="Old reply [[carousel]]",
                                   timestamp=datetime(2026, 11, 25, 13)))
        db.commit()

    @contextmanager
    def write_db():
        with inbox.get_db() as db:
            yield db
            db.commit()

    monkeypatch.setattr(database, "get_db", write_db)
    analytics = AnalyticsService()
    analytics.conversation_id = 10
    analytics.track_message(role="assistant", content="Two sofas", agent_name="Sale", product_carousel=snapshot)

    response = client.get(CHAT)
    old, new = response.json()["messages"][-2:]
    assert old["text"] == "Old reply" and old["carousel"] is None
    assert new["text"] == "Two sofas"
    restored = new["carousel"]["products"]
    assert [item["id"] for item in restored] == [card["id"] for card in cards]
    assert all(item["image_url"].startswith(f'/api/knowledge-images/{item["asset_id"]}?token=') for item in restored)
    assert "convohub_carousel" not in response.text
    assert database.get_conversation_messages(10)[-1]["tool_calls"] is None
    assert "[[carousel]]" not in client.get(QUEUE).json()["items"][0]["last_message"]
    app.dependency_overrides[get_current_user] = lambda: "outsider"
    assert client.get(CHAT).status_code == 403


def test_channels_and_history_are_scoped_and_do_not_expose_keys_or_tool_outputs(workspace):
    client, _, manager, _ = workspace
    response = client.get(CHANNELS)
    assert response.json() == [
        {"id": 10, "name": "Channel 10", "channel_type": "web_widget", "active": True},
        {"id": 11, "name": "Channel 11", "channel_type": "web_widget", "active": True},
        {"id": 10, "name": "Tak LINE", "channel_type": "line", "active": True},
        {"id": 12, "name": "Tak Messenger", "channel_type": "facebook", "active": True},
    ]
    assert "secret" not in response.text
    queue = client.get(QUEUE).json()["items"]
    assert [(item["id"], item["last_message"]) for item in queue] == [(10, "Hello 10")]
    assert client.get(QUEUE + "/11").status_code == 404
    assert client.get(CHANNELS + "/20/conversations").status_code == 404
    assert client.get(CHANNELS + "/12/conversations").status_code == 404
    assert client.get("/team-agents/2/convohub/channels").status_code == 403
    del manager.sessions["live-10"]
    chat = client.get(CHAT).json()
    assert chat["mode"] == "OFFLINE"
    assert not chat["can_reply"]
    assert [message["text"] for message in chat["messages"]] == ["Hello 10"]


def test_web_rooms_are_named_by_the_customer_opening_message(workspace):
    client, _, _, _ = workspace
    with inbox.get_db() as db:
        db.add(ConversationMessage(conversation_id=10, role="assistant", content="How can I help?", timestamp=datetime(2026, 11, 26)))
        db.add(ConversationMessage(conversation_id=10, role="user", content="Second\n question", timestamp=datetime(2026, 11, 26, 1)))
        db.commit()
    item = client.get(QUEUE).json()["items"][0]
    assert (item["title"], item["last_message"]) == ("Hello 10", "Second\n question")


def test_first_page_keeps_connected_rooms_older_than_the_page(workspace, monkeypatch):
    client, _, _, _ = workspace
    monkeypatch.setattr(inbox, "PAGE_SIZE", 1)
    with inbox.get_db() as db:
        db.add(Conversation(id=13, session_id="ended-13", team_agent_id=1, channel_type="web_widget", api_key_id=10,
                            started_at=datetime(2026, 11, 26)))
        db.add(ConversationMessage(conversation_id=13, role="user", content="Newer but ended", timestamp=datetime(2026, 11, 26)))
        db.commit()
    first = client.get(QUEUE).json()
    assert [(row["id"], row["mode"]) for row in first["items"]] == [(13, "OFFLINE"), (10, "AI")]
    older = client.get(QUEUE, params={"before": first["next_before"]}).json()["items"]
    assert [row["id"] for row in older] == [10]


def test_connected_web_queue_uses_live_session_identity_and_leaves_history_intact(workspace):
    client, _, manager, helper = workspace
    manager.sessions["live-11"] = SessionInfo(
        session_id="live-11", start_time=0, last_message_time=0,
        team_agent_id=1, api_key_id=11, channel_type="web_widget",
    )
    assert [row["id"] for row in client.get(QUEUE, params={"active_only": True}).json()["items"]] == [10]
    other_queue = CHANNELS + "/11/conversations"
    assert client.get(other_queue, params={"active_only": True}).json() == {"items": [], "next_before": None}
    manager.active_helpers["live-11"] = helper
    assert [row["id"] for row in client.get(other_queue, params={"active_only": True}).json()["items"]] == [11]
    del manager.active_helpers["live-10"]
    assert client.get(QUEUE, params={"active_only": True}).json() == {"items": [], "next_before": None}
    assert client.get(QUEUE).json()["items"][0]["mode"] == "OFFLINE"
    assert client.get("/team-agents/2/convohub/channels/20/conversations",
                      params={"active_only": True}).status_code == 403


def test_takeover_and_reply_use_the_live_session_with_single_operator(workspace):
    client, app, manager, helper = workspace
    assert client.post(CHAT + "/replies", json={"text": "First"}).status_code == 409
    live = manager.sessions["live-10"]
    live.response_in_progress = True
    assert client.put(CHAT + "/mode", json={"mode": "MANUAL"}).json()["pending"]
    app.dependency_overrides[get_current_user] = lambda: "bob"
    assert client.put(CHAT + "/mode", json={"mode": "MANUAL"}).status_code == 409
    app.dependency_overrides[get_current_user] = lambda: "alice"
    live.response_in_progress = False
    assert client.put(CHAT + "/mode", json={"mode": "MANUAL"}).json() == {"mode": "MANUAL"}
    assert client.get(CHAT).json()["can_reply"]
    app.dependency_overrides[get_current_user] = lambda: "bob"
    assert not client.get(CHAT).json()["can_reply"]
    assert client.post(CHAT + "/replies", json={"text": "Other operator"}).status_code == 409
    assert client.put(CHAT + "/mode", json={"mode": "AI"}).status_code == 409
    assert client.delete(CHAT + "/operator").status_code == 409
    helper.send_admin_message.assert_not_awaited()
    app.dependency_overrides[get_current_user] = lambda: "alice"
    assert client.post(CHAT + "/replies", json={"text": "  Hello customer  "}).json() == {"status": "sent"}
    helper.send_admin_message.assert_awaited_once_with("Hello customer")
    assert client.put(CHAT + "/mode", json={"mode": "AI"}).json() == {"mode": "AI"}
    assert not client.get(CHAT).json()["can_reply"]


def test_release_keeps_manual_mode_and_allows_another_operator_to_take_over(workspace):
    client, app, _, _ = workspace
    assert client.put(CHAT + "/mode", json={"mode": "MANUAL"}).status_code == 200
    assert client.delete(CHAT + "/operator").json() == {"mode": "MANUAL"}
    assert client.get(CHAT).json()["operator"] is None
    app.dependency_overrides[get_current_user] = lambda: "bob"
    assert client.put(CHAT + "/mode", json={"mode": "MANUAL"}).status_code == 200
    assert client.get(CHAT).json()["operator"] == "bob"


def test_a_team_admin_releases_a_room_held_by_someone_else_but_not_mid_reply(workspace, monkeypatch):
    client, app, manager, _ = workspace
    assert client.put(CHAT + "/mode", json={"mode": "MANUAL"}).status_code == 200
    monkeypatch.setattr(inbox, "has_team_access", lambda user, team, role: team == 1 and (
        role == "operator" and user in ("alice", "bob", "carol") or role == "admin" and user == "carol"))
    app.dependency_overrides[get_current_user] = lambda: "bob"
    assert client.delete(CHAT + "/operator").status_code == 409
    app.dependency_overrides[get_current_user] = lambda: "carol"
    manager.sessions["live-10"].operator_reply_in_progress = True
    assert client.delete(CHAT + "/operator").status_code == 409
    assert client.get(CHAT).json()["operator"] == "alice"
    manager.sessions["live-10"].operator_reply_in_progress = False
    assert client.delete(CHAT + "/operator").json() == {"mode": "MANUAL"}
    assert client.get(CHAT).json()["operator"] is None
    assert client.put(CHAT + "/mode", json={"mode": "MANUAL"}).json() == {"mode": "MANUAL"}
    assert client.get(CHAT).json()["can_reply"]


def test_failure_clears_send_lock_without_reporting_success_or_leaking_errors(workspace):
    client, _, manager, helper = workspace
    assert client.put(CHAT + "/mode", json={"mode": "MANUAL"}).status_code == 200
    helper.send_admin_message.side_effect = RuntimeError("internal secret")
    response = client.post(CHAT + "/replies", json={"text": "Hello"})
    assert response.status_code == 502
    assert "internal secret" not in response.text
    assert not manager.sessions["live-10"].operator_reply_in_progress


def test_operator_mode_is_sent_to_dashboard_over_existing_live_protocol(workspace):
    client, _, manager, _ = workspace
    dashboard = AsyncMock()
    manager.dashboard_admins = [dashboard]
    manager.admin_team_context[id(dashboard)] = {1}
    assert client.put(CHAT + "/mode", json={"mode": "MANUAL"}).status_code == 200
    async def broadcast():
        await manager.broadcast_sessions_list()
    asyncio.run(broadcast())
    event = dashboard.send_json.await_args.args[0]
    assert event["type"] == "sessions_list"
    assert [(item["api_key_id"], item["mode"]) for item in event["sessions"]] == [(10, "MANUAL")]


class Customer:
    """The live Web Chat connection: everything sent here reaches the customer."""

    def __init__(self):
        self.history = []
        self.received = []

    async def show_user_input(self, text):
        self.history.append({"role": "user", "content": text})
        return list(self.history), "agent"

    async def handle_new_item(self, _):
        pass

    async def stream_response(self, tokens, is_text=False):
        self.received.append(("ai", tokens))

    async def text_output_complete(self, output, **_):
        self.history.append({"role": "assistant", "content": output.text})

    async def send_audio_chunk(self, _):
        self.received.append(("ai audio", None))

    async def send_admin_message(self, text):
        self.received.append(("staff", text))


@pytest.fixture
def web_ai(workspace, monkeypatch):
    import httpx
    import server

    client, app, manager, _ = workspace
    customer = Customer()
    manager.active_helpers["live-10"] = customer
    generating, answer = asyncio.Event(), asyncio.Event()
    runs = []

    class Stream:
        text = "AI answer"

        async def stream_events(self):
            generating.set()
            await answer.wait()
            yield SimpleNamespace(data=SimpleNamespace(delta=self.text))

    def stream_agent(*_):
        runs.append(1)
        return Stream()

    monkeypatch.setattr(server, "session_manager", manager)
    monkeypatch.setattr(server, "stream_agent", stream_agent)
    monkeypatch.setattr(server, "execution_scope", lambda *_: nullcontext())
    monkeypatch.setattr(server, "is_text_output", lambda event: True)
    monkeypatch.setattr(server.intent_service, "analyze_and_update", AsyncMock())
    workflow = server.Workflow(customer, "live-10")

    async def staff(method, path, **kwargs):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            return await http.request(method, path, **kwargs)

    return server, workflow, customer, staff, generating, answer, runs


def test_t05_web_takeover_waits_for_the_streaming_answer_and_then_only_staff_reply(web_ai):
    server, workflow, customer, staff, generating, answer, runs = web_ai

    async def scenario():
        ai = asyncio.create_task(server.respond(workflow, customer, "live-10", "question"))
        await asyncio.wait_for(generating.wait(), 5)
        assert (await staff("PUT", CHAT + "/mode", json={"mode": "MANUAL"})).json()["pending"]
        assert (await staff("POST", CHAT + "/replies", json={"text": "too early"})).status_code == 409
        answer.set()
        await asyncio.wait_for(ai, 5)
        assert customer.received == [("ai", "AI answer")]
        assert (await staff("GET", CHAT)).json()["can_reply"]
        assert (await staff("POST", CHAT + "/replies", json={"text": "Staff here"})).json() == {"status": "sent"}
        await server.respond(workflow, customer, "live-10", "after takeover")

    asyncio.run(scenario())
    assert customer.received == [("ai", "AI answer"), ("staff", "Staff here")]
    assert len(runs) == 1, "a room an operator holds is not answered by AI"


def test_t05_web_takeover_waits_for_the_spoken_answer(web_ai, monkeypatch):
    from app import chat_media
    import wave

    server, workflow, customer, staff, _, answer, _ = web_ai
    speaking, spoken = asyncio.Event(), asyncio.Event()
    audio = BytesIO()
    with wave.open(audio, "wb") as wav:
        wav.setnchannels(1), wav.setsampwidth(2), wav.setframerate(24000), wav.writeframes(b"\0\0" * 4)

    async def speech(_):
        speaking.set()
        await spoken.wait()
        return audio.getvalue()

    monkeypatch.setattr(chat_media, "speech", speech)
    answer.set()

    async def scenario():
        ai = asyncio.create_task(server.respond(workflow, customer, "live-10", "question", speak=True))
        await asyncio.wait_for(speaking.wait(), 5)
        assert (await staff("PUT", CHAT + "/mode", json={"mode": "MANUAL"})).json()["pending"]
        spoken.set()
        await asyncio.wait_for(ai, 5)
        assert (await staff("GET", CHAT)).json()["can_reply"]
        assert (await staff("POST", CHAT + "/replies", json={"text": "Staff here"})).status_code == 200

    asyncio.run(scenario())
    assert customer.received == [("ai", "AI answer"), ("ai audio", None), ("staff", "Staff here")]


def test_pending_takeover_rechecks_authority_after_last_stream(workspace, monkeypatch):
    client, _, manager, _ = workspace
    live = manager.sessions["live-10"]
    live.background_responses = 2
    for _ in range(2):
        assert client.put(CHAT + "/mode", json={"mode": "MANUAL"}).json()["pending"]
    assert client.get(CHAT).json()["pending_operator"] == "alice"
    live.background_responses -= 1
    inbox.finish_takeover(live)
    assert live.pending_operator == "alice"
    monkeypatch.setattr(inbox, "has_team_access", lambda *_: False)
    live.background_responses -= 1
    inbox.finish_takeover(live)
    assert live.mode == "AI" and not live.pending_operator and not live.operator_username
