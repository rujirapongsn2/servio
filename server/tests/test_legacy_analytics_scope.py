import asyncio

import pytest
from fastapi import HTTPException

from app import admin_routes, database, db_config
from app.session_manager import session_manager


class Cursor:
    def __init__(self, calls):
        self.calls = calls

    def execute(self, query, params=None):
        self.calls.append((" ".join(query.split()), params))

    def fetchall(self):
        return []

    def fetchone(self):
        if self.calls[-1][0].startswith("SELECT * FROM conversations WHERE id"):
            return None
        return {"count": 0}


class Connection:
    def __init__(self, calls):
        self.calls = calls

    def cursor(self):
        return Cursor(self.calls)

    def close(self):
        pass


@pytest.fixture
def sql(monkeypatch):
    calls = []
    monkeypatch.setattr(db_config, "init_database", lambda: None)
    monkeypatch.setattr(database, "get_db_connection", lambda: Connection(calls))
    monkeypatch.setattr(database, "has_team_access", lambda user, team, role: (user, team) in {("member", 7), ("default_member", 1), ("default_member", 7)})
    monkeypatch.setattr(database, "get_accessible_team_ids",
                        lambda user, role: {"member": [7], "default_member": [1, 7], "outsider": [], "super": None}[user])
    monkeypatch.setattr(database, "get_default_team_id", lambda: 1)
    return calls


SCOPED = "(c.team_agent_id = ANY(%s) OR (%s AND c.team_agent_id IS NULL))"


def scope_of(params):
    """The team list and the unassigned flag, which the query passes side by side."""
    teams = next(value for value in params if isinstance(value, list))
    return teams, params[params.index(teams) + 1]


def run(coroutine):
    return asyncio.run(coroutine)


def test_conversation_list_without_a_team_stays_inside_the_users_teams(sql):
    run(admin_routes.get_conversations(team_agent_id=None, current_user="member"))
    assert sql
    for query, params in sql:
        assert SCOPED in query and scope_of(params) == ([7], False)


def test_members_of_the_default_team_also_see_conversations_without_a_team(sql):
    run(admin_routes.get_conversations(team_agent_id=None, current_user="default_member"))
    assert sql and all(SCOPED in query and scope_of(params) == ([1, 7], True) for query, params in sql)


def test_conversation_list_is_empty_for_a_user_with_no_teams(sql):
    result = run(admin_routes.get_conversations(team_agent_id=None, current_user="outsider"))
    assert result["conversations"] == [] and result["total"] == 0
    assert sql == [], "no query runs for a user without teams"


def test_super_admin_still_sees_every_team(sql):
    run(admin_routes.get_conversations(team_agent_id=None, current_user="super"))
    assert sql and all("ANY(%s)" not in query for query, _ in sql)


def test_trends_and_detail_without_a_team_are_scoped(sql):
    run(admin_routes.get_analytics_trends(period="week", team_agent_id=None, current_user="member"))
    assert sql and all(SCOPED.replace("c.", "") in query.replace("c.", "") and params == ([7], False) for query, params in sql)
    sql.clear()
    with pytest.raises(HTTPException) as error:
        run(admin_routes.get_conversation_detail(conversation_id=5, team_agent_id=None, current_user="member"))
    assert error.value.status_code == 404
    assert sql[0] == ("SELECT * FROM conversations WHERE id = %s AND (team_agent_id = ANY(%s) OR (%s AND team_agent_id IS NULL))", (5, [7], False))


def test_summary_and_live_intents_without_a_team_are_scoped(sql, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "unused")
    seen = {}
    monkeypatch.setattr(database, "get_analytics_summary", lambda period, **kwargs: seen.update(summary=kwargs) or {})
    monkeypatch.setattr(session_manager, "get_intent_statistics", lambda **kwargs: seen.update(intents=kwargs) or {"by_intent": {}})
    run(admin_routes.get_analytics_summary(period="today", team_agent_id=None, current_user="member"))
    run(admin_routes.get_intent_statistics(team_agent_id=None, current_user="member"))
    assert seen["summary"] == {"team_ids": [7], "include_unassigned": False}
    assert seen["intents"] == {"team_ids": [7], "include_unassigned": False}
    run(admin_routes.get_analytics_summary(period="today", team_agent_id=None, current_user="default_member"))
    assert seen["summary"] == {"team_ids": [1, 7], "include_unassigned": True}


@pytest.mark.parametrize("team, unassigned", [(1, True), (7, False)])
def test_choosing_a_team_covers_conversations_without_a_team_only_for_the_default_team(sql, monkeypatch, team, unassigned):
    seen = {}
    monkeypatch.setattr(database, "get_analytics_summary", lambda period, **kwargs: seen.update(kwargs) or {})
    run(admin_routes.get_analytics_summary(period="today", team_agent_id=team, current_user="default_member"))
    assert seen == {"team_ids": [team], "include_unassigned": unassigned}
    run(admin_routes.get_conversations(team_agent_id=team, current_user="default_member"))
    assert sql and all(SCOPED in query and scope_of(params) == ([team], unassigned) for query, params in sql)
    sql.clear()
    with pytest.raises(HTTPException) as error:
        run(admin_routes.get_conversation_detail(conversation_id=5, team_agent_id=team, current_user="default_member"))
    assert error.value.status_code == 404
    assert sql[0] == ("SELECT * FROM conversations WHERE id = %s AND (team_agent_id = ANY(%s) OR (%s AND team_agent_id IS NULL))",
                      (5, [team], unassigned))


@pytest.mark.parametrize("call", [
    lambda: admin_routes.get_conversations(team_agent_id=9, current_user="member"),
    lambda: admin_routes.get_analytics_summary(period="today", team_agent_id=9, current_user="member"),
    lambda: admin_routes.get_analytics_trends(period="week", team_agent_id=9, current_user="member"),
    lambda: admin_routes.get_conversation_detail(conversation_id=5, team_agent_id=9, current_user="member"),
])
def test_asking_for_another_team_is_refused_with_403(sql, call):
    with pytest.raises(HTTPException) as refused:
        run(call())
    assert refused.value.status_code == 403
    assert sql == []


def test_only_a_super_admin_can_delete_all_conversation_history(monkeypatch):
    deleted = []
    monkeypatch.setattr(database, "delete_all_conversations", lambda: deleted.append(True) or {})
    monkeypatch.setattr(database, "get_admin_by_username", lambda user: {"is_super_admin": user == "super"})
    with pytest.raises(HTTPException) as refused:
        run(admin_routes.delete_conversations(current_user="member"))
    assert refused.value.status_code == 403 and deleted == []
    run(admin_routes.delete_conversations(current_user="super"))
    assert deleted == [True]
