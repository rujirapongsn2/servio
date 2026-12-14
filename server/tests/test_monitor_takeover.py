import time

from fastapi.testclient import TestClient
import pytest

import server
from app import convohub_registry, database
from app.auth import create_access_token
from app.session_manager import SessionInfo, session_manager


@pytest.fixture
def monitor(monkeypatch):
    monkeypatch.setenv("JWT_SECRET_KEY", "temporary-monitor-test-key")
    monkeypatch.setattr(convohub_registry, "workspace_account", lambda user: False)
    monkeypatch.setattr(database, "has_any_team_role", lambda user, role: True)
    monkeypatch.setattr(database, "has_team_access", lambda user, team, role="viewer": True)
    now = time.time()
    session_manager.sessions["monitor-test"] = SessionInfo(session_id="monitor-test", start_time=now,
                                                          last_message_time=now, team_agent_id=7)
    try:
        yield session_manager.sessions["monitor-test"]
    finally:
        session_manager.sessions.pop("monitor-test", None)
        session_manager.admin_connections.pop("monitor-test", None)


def set_mode(mode, monitor):
    token = create_access_token({"sub": "admin"})
    with TestClient(server.app).websocket_connect(f"/ws/admin/monitor?session_id=monitor-test&token={token}") as ws:
        ws.receive_json()
        ws.receive_json()
        ws.send_json({"type": "set_mode", "session_id": "monitor-test", "mode": mode})
        assert ws.receive_json() == {"type": "mode_update", "mode": mode}
        return monitor.mode, monitor.operator_username


def test_monitor_takeover_makes_the_admin_the_operator(monitor):
    assert set_mode("MANUAL", monitor) == ("MANUAL", "admin")
    assert set_mode("AI", monitor) == ("AI", None)


def test_only_the_holder_writes_and_writing_in_a_released_room_takes_it_over(monitor, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    helper = AsyncMock()
    monkeypatch.setitem(session_manager.active_helpers, "monitor-test", helper)
    monkeypatch.setattr(server, "web_send_check", lambda *_: SimpleNamespace(allowed=True))
    token = create_access_token({"sub": "admin"})
    url = f"/ws/admin/monitor?session_id=monitor-test&token={token}"
    monitor.mode, monitor.operator_username = "MANUAL", "someone else"
    with TestClient(server.app).websocket_connect(url) as ws:
        ws.receive_json()
        ws.receive_json()
        ws.send_json({"type": "admin_message", "session_id": "monitor-test", "content": "not mine"})
    helper.send_admin_message.assert_not_awaited()

    monitor.operator_username = None
    with TestClient(server.app).websocket_connect(url) as ws:
        ws.receive_json()
        ws.receive_json()
        ws.send_json({"type": "admin_message", "session_id": "monitor-test", "content": "hello"})
        first = ws.receive_json()["type"]
        assert first == "new_message" or ws.receive_json()["type"] == "new_message"
        assert (monitor.mode, monitor.operator_username) == ("MANUAL", "admin")
    helper.send_admin_message.assert_awaited_once_with("hello")


def connect(client, user="admin"):
    token = create_access_token({"sub": user})
    ws = client.websocket_connect(f"/ws/admin/monitor?session_id=monitor-test&token={token}")
    session = ws.__enter__()
    session.receive_json()
    session.receive_json()
    return ws, session


def refusal_for(ws, message):
    ws.send_json({"session_id": "monitor-test", **message})
    return ws.receive_json()


def test_monitor_says_why_an_action_was_refused_and_hides_rooms_it_cannot_reach(monitor, monkeypatch):
    client = TestClient(server.app)
    monitor.mode, monitor.operator_username = "MANUAL", "someone else"
    context, ws = connect(client)
    try:
        assert refusal_for(ws, {"type": "set_mode", "mode": "AI"}) == {
            "type": "set_mode.refused", "session_id": "monitor-test", "mode": "AI",
            "reasons": ["held_by_other"], "alternatives": ["take_over"]}
        assert refusal_for(ws, {"type": "admin_message", "content": "typed"}) == {
            "type": "admin_message.refused", "session_id": "monitor-test", "content": "typed",
            "reasons": ["held_by_other"], "alternatives": ["take_over"]}
        monitor.response_in_progress = True
        assert refusal_for(ws, {"type": "set_mode", "mode": "MANUAL", "force": True})["reasons"] == ["reply_busy"]
        assert refusal_for(ws, {"type": "admin_message", "content": "typed"})["reasons"] == ["reply_busy"]
        monitor.response_in_progress = False
        monitor.mode, monitor.operator_username = "AI", None
        assert refusal_for(ws, {"type": "admin_message", "content": "typed"})["reasons"] == ["not_manual"]
        monkeypatch.setattr(database, "has_team_access", lambda user, team, role="viewer": False)
        monitor.operator_username = "someone else"
        assert refusal_for(ws, {"type": "set_mode", "mode": "MANUAL"}) == {
            "type": "set_mode.refused", "session_id": "monitor-test", "mode": "MANUAL",
            "reasons": ["unavailable"], "alternatives": []}
    finally:
        context.__exit__(None, None, None)
    assert (monitor.mode, monitor.operator_username) == ("AI", "someone else")


def test_an_admin_can_take_over_a_room_held_by_someone_else(monitor):
    monitor.mode, monitor.operator_username = "MANUAL", "someone else"
    context, ws = connect(TestClient(server.app))
    try:
        ws.send_json({"type": "set_mode", "session_id": "monitor-test", "mode": "MANUAL", "force": True})
        assert ws.receive_json() == {"type": "mode_update", "mode": "MANUAL"}
        assert monitor.operator_username == "admin"
    finally:
        context.__exit__(None, None, None)


def test_closing_the_holders_last_monitor_releases_the_room_it_claimed(monitor):
    client = TestClient(server.app)
    first, ws = connect(client)
    ws.send_json({"type": "set_mode", "session_id": "monitor-test", "mode": "MANUAL"})
    assert ws.receive_json() == {"type": "mode_update", "mode": "MANUAL"}
    second, _ = connect(client)
    first.__exit__(None, None, None)
    assert (monitor.mode, monitor.operator_username) == ("MANUAL", "admin"), "another monitor of the holder stays open"
    second.__exit__(None, None, None)
    assert (monitor.mode, monitor.operator_username) == ("MANUAL", None)


def test_closing_a_monitor_keeps_holds_it_did_not_claim_or_that_are_mid_reply(monitor):
    client = TestClient(server.app)
    monitor.mode, monitor.operator_username = "MANUAL", "admin"  # Claimed in the ConvoHub inbox.
    context, _ = connect(client)
    context.__exit__(None, None, None)
    assert monitor.operator_username == "admin"

    context, ws = connect(client)
    ws.send_json({"type": "set_mode", "session_id": "monitor-test", "mode": "MANUAL"})
    ws.receive_json()
    monitor.background_responses = 1
    context.__exit__(None, None, None)
    assert monitor.operator_username == "admin"
    assert monitor.operator_socket is None, "a hold kept mid-reply no longer points at the closed socket"


def test_a_monitor_closed_during_its_handshake_leaves_no_registration(monitor, monkeypatch):
    connect_admin = session_manager.connect_admin

    async def closed_while_loading(websocket, *args, **kwargs):
        await connect_admin(websocket, *args, **kwargs)
        raise RuntimeError("the client closed while the page loaded")
    monkeypatch.setattr(session_manager, "connect_admin", closed_while_loading)
    token = create_access_token({"sub": "admin"})
    with pytest.raises(Exception):
        with TestClient(server.app).websocket_connect(f"/ws/admin/monitor?session_id=monitor-test&token={token}") as ws:
            ws.receive_json()
            ws.receive_json()
    assert ("admin", "monitor-test") not in session_manager.monitor_users.values(), \
        "a socket that never reached the loop cannot later take over a release"
    assert not session_manager.admin_connections.get("monitor-test")


def test_monitor_pending_request_is_cancelled_when_socket_closes(monitor):
    monitor.channel_type = "web_widget"
    monitor.response_in_progress = True
    token = create_access_token({"sub": "admin"})
    with TestClient(server.app).websocket_connect(f"/ws/admin/monitor?session_id=monitor-test&token={token}") as ws:
        ws.receive_json()
        ws.receive_json()
        ws.send_json({"type": "set_mode", "session_id": "monitor-test", "mode": "MANUAL"})
        assert ws.receive_json()["type"] == "set_mode.pending"
        assert monitor.pending_operator == "admin"
    assert monitor.pending_operator is None and monitor.mode == "AI"


def test_monitor_request_becomes_socket_owned_after_stream(monitor, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock
    from app import convohub_inbox

    ws = AsyncMock()
    monkeypatch.setitem(session_manager.active_helpers, monitor.session_id, object())
    monkeypatch.setitem(session_manager.monitor_users, id(ws), ("admin", monitor.session_id))
    monkeypatch.setitem(session_manager.admin_connections, monitor.session_id, [ws])
    monkeypatch.setattr(convohub_inbox, "has_team_access", lambda user, team, role: (user, team, role) == ("admin", 7, "admin"))
    monitor.pending_operator, monitor.pending_socket = "admin", id(ws)

    async def finish():
        convohub_inbox.finish_takeover(monitor)
        assert monitor.mode == "MANUAL" and monitor.operator_socket == id(ws)
        session_manager.disconnect_admin(ws, monitor.session_id)
        assert monitor.operator_username is None

    asyncio.run(finish())
