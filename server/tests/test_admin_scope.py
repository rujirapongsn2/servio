from fastapi.testclient import TestClient
import pytest

import server
from app import admin_routes, convohub_registry, database
from app.auth import create_access_token

SCHEMES = ("Bearer {}", "bearer {}", "BEARER {}", "bEaReR {}")
BLOCKED = {"detail": "This account cannot access this resource"}


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(convohub_registry, "workspace_account", lambda user: False)
    monkeypatch.setattr(database, "is_operator_only_user", lambda user: user == "operator")
    monkeypatch.setattr(admin_routes.database, "get_all_team_agents", lambda username: [{"id": 1, "for": username}])
    return TestClient(server.app)


@pytest.mark.parametrize("scheme", SCHEMES)
def test_every_bearer_form_that_authenticates_is_scoped(api, scheme):
    admin = scheme.format(create_access_token({"sub": "admin"}))
    assert api.get("/api/admin/team-agents", headers={"Authorization": admin}).json() == [{"id": 1, "for": "admin"}]

    workspace = scheme.format(create_access_token({"sub": "owner", "is_workspace_only": True}))
    blocked = api.get("/api/admin/team-agents", headers={"Authorization": workspace})
    assert (blocked.status_code, blocked.json()) == (403, BLOCKED)

    operator = scheme.format(create_access_token({"sub": "operator"}))
    assert api.get("/api/admin/team-agents", headers={"Authorization": operator}).status_code == 200
    blocked = api.get("/api/admin/users", headers={"Authorization": operator})
    assert (blocked.status_code, blocked.json()) == (403, BLOCKED)


@pytest.mark.parametrize("scheme", ("Bearer  {}", "bearer  {}"))
def test_a_bearer_form_that_does_not_authenticate_reaches_no_route(api, scheme):
    for claims in ({"sub": "admin"}, {"sub": "owner", "is_workspace_only": True}, {"sub": "operator"}):
        header = {"Authorization": scheme.format(create_access_token(claims))}
        assert api.get("/api/admin/team-agents", headers=header).status_code == 401
