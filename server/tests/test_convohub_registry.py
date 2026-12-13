from contextlib import contextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app import convohub_registry as registry
from app.orm_models import Admin, ApiKey, TeamAgent

PATH = "/api/admin/convohub/registry"


@pytest.fixture
def client(monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    for model in (Admin, TeamAgent, ApiKey):
        model.__table__.create(engine)
    registry.RegistryBase.metadata.create_all(engine)
    with Session(engine) as db, db.begin():
        db.add_all(Admin(username=username, password_hash="unused") for username in ("alice", "bob", "eve"))
        for team in (7, 8):
            db.add(TeamAgent(id=team, name=f"Team {team}", slug=f"team-{team}"))
            db.add(ApiKey(id=team, name=f"Store {team}", key=f"fixture-key-{team}", team_agent_id=team))
        db.add(ApiKey(id=9, name="Other chat type", key="fixture-key-9", team_agent_id=7, channel_type="line"))

    @contextmanager
    def get_db():
        with Session(engine) as db, db.begin():
            yield db

    access = {"alice": {7}, "bob": {7}, "eve": {8}}
    monkeypatch.setattr(registry, "get_db", get_db)
    monkeypatch.setattr(registry, "is_viewer_only_user", lambda user: user == "eve")
    monkeypatch.setattr(registry, "get_accessible_team_ids", lambda user, role: access[user])
    monkeypatch.setattr(registry, "has_team_access", lambda user, team, role: team in access[user])
    app = FastAPI()
    app.include_router(registry.router, prefix="/api/admin")
    actor = ["alice"]
    app.dependency_overrides[registry.get_current_user] = lambda: actor[0]
    with TestClient(app) as browser:
        yield browser, actor, access
    engine.dispose()


def test_link_and_share_require_native_channel_access(client):
    api, actor, access = client
    entries = api.get(PATH + "/team-sources").json()
    assert entries == [{"id": 7, "name": "Store 7", "team_id": 7, "team_name": "Team 7"}]
    action = {"type": "team_agent", "name": "Store inbox", "source_id": 7}
    for source in (8, 9):
        assert api.post(PATH, json={**action, "source_id": source}).status_code == 404
    created = api.post(PATH, json=action)
    assert created.status_code == 201
    assert created.json()["status"] == "linked"
    channel = f"{PATH}/{created.json()['id']}"
    assert api.post(PATH, json=action).status_code == 409
    members = channel + "/members"
    assert api.put(members, json={"username": "eve"}).status_code == 404
    assert api.put(members, json={"username": "bob"}).status_code == 200
    assert api.put(members, json={"username": "bob"}).status_code == 200
    assert api.get(members).json() == ["bob"]
    assert api.patch(channel, json={"name": "New name"}).status_code == 200
    actor[0] = "bob"
    row, = api.get(PATH).json()
    assert row["name"] == "New name"
    assert not row["can_manage"]
    assert api.patch(channel, json={"name": "Forbidden"}).status_code == 404
    access["bob"].clear()
    assert api.get(PATH).json() == []
    access["bob"].add(7)
    actor[0] = "alice"
    assert api.delete(members, params={"member": "bob"}).status_code == 200
    actor[0] = "bob"
    assert api.get(PATH).json() == []


def test_external_drafts_are_independent_and_do_not_accept_credentials(client):
    api, actor, access = client
    access["alice"].clear()
    for kind in ("line", "facebook"):
        body = {"name": f"{kind} customer service", "type": kind, "external_id": "1234"}
        assert api.post(PATH, json={**body, "access_token": "unused"}).status_code == 422
        response = api.post(PATH, json=body)
        assert response.status_code == 201
        assert response.json()["status"] == "draft"
        assert response.json()["source"] is None
    assert len(api.get(PATH).json()) == 2
    actor[0] = "bob"
    assert api.get(PATH).json() == []


def test_delete_team_link_releases_source_without_deleting_native_channel(client):
    api, actor, _ = client
    body = {"type": "team_agent", "name": "Store inbox", "source_id": 7}
    key = api.post(PATH, json=body).json()["id"]
    path = f"{PATH}/{key}"
    assert api.put(path + "/members", json={"username": "bob"}).status_code == 200
    actor[0] = "bob"
    assert api.delete(path).status_code == 404
    actor[0] = "eve"
    assert api.delete(path).status_code == 403
    actor[0] = "alice"
    assert api.delete(path).status_code == 204
    assert api.get(PATH).json() == []
    assert api.delete(path).status_code == 404
    assert api.post(PATH, json=body).status_code == 201


def test_list_explains_why_a_team_link_is_unavailable(client):
    from datetime import datetime, timedelta
    api, _, _ = client
    api.post(PATH, json={"type": "team_agent", "name": "Store inbox", "source_id": 7})
    listed = lambda: [(row["status"], row["unavailable_reason"]) for row in api.get(PATH).json()]
    assert listed() == [("linked", None)]
    changes = [
        (lambda key, team: setattr(key, "expires_at", datetime.utcnow() - timedelta(days=1)), "source_expired"),
        (lambda key, team: setattr(key, "is_active", False), "source_inactive"),
        (lambda key, team: setattr(team, "status", "inactive"), "team_inactive"),
    ]
    for change, reason in changes:
        with registry.get_db() as db:
            change(db.get(ApiKey, 7), db.get(TeamAgent, 7))
        assert listed() == [("unavailable", reason)]
