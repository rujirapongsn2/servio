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


def set_mode(mode):
    token = create_access_token({"sub": "admin"})
    with TestClient(server.app).websocket_connect(f"/ws/admin/monitor?session_id=monitor-test&token={token}") as ws:
        ws.receive_json()
        ws.receive_json()
        ws.send_json({"type": "set_mode", "session_id": "monitor-test", "mode": mode})
        assert ws.receive_json() == {"type": "mode_update", "mode": mode}


def test_monitor_takeover_makes_the_admin_the_operator(monitor):
    set_mode("MANUAL")
    assert (monitor.mode, monitor.operator_username) == ("MANUAL", "admin")
    set_mode("AI")
    assert (monitor.mode, monitor.operator_username) == ("AI", None)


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
    helper.send_admin_message.assert_awaited_once_with("hello")
    assert (monitor.mode, monitor.operator_username) == ("MANUAL", "admin")
