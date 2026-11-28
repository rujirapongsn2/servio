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
