import asyncio

import pytest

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
    monkeypatch.setattr(database, "has_team_access", lambda user, team, role: (user, team) == ("member", 7))
    monkeypatch.setattr(database, "get_accessible_team_ids",
                        lambda user, role: {"member": [7], "outsider": [], "super": None}[user])
    return calls


def run(coroutine):
    return asyncio.run(coroutine)


def test_conversation_list_without_a_team_stays_inside_the_users_teams(sql):
    run(admin_routes.get_conversations(team_agent_id=None, current_user="member"))
    for query, params in sql:
        assert "c.team_agent_id = ANY(%s)" in query and [7] in params


def test_conversation_list_is_empty_for_a_user_with_no_teams(sql):
    result = run(admin_routes.get_conversations(team_agent_id=None, current_user="outsider"))
    assert result["conversations"] == [] and result["total"] == 0
    assert sql == [], "no query runs for a user without teams"


def test_super_admin_still_sees_every_team(sql):
    run(admin_routes.get_conversations(team_agent_id=None, current_user="super"))
    assert all("ANY(%s)" not in query for query, _ in sql)


def test_trends_and_detail_without_a_team_are_scoped(sql):
    run(admin_routes.get_analytics_trends(period="week", team_agent_id=None, current_user="member"))
    assert sql and all("ANY(%s)" in query and params == ([7],) for query, params in sql)
    sql.clear()
    with pytest.raises(Exception):
        run(admin_routes.get_conversation_detail(conversation_id=5, team_agent_id=None, current_user="member"))
    assert sql[0] == ("SELECT * FROM conversations WHERE id = %s AND team_agent_id = ANY(%s)", (5, [7]))


def test_summary_and_live_intents_without_a_team_are_scoped(sql, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "unused")
    seen = {}
    monkeypatch.setattr(database, "get_analytics_summary", lambda period, **kwargs: seen.update(summary=kwargs) or {})
    monkeypatch.setattr(session_manager, "get_intent_statistics", lambda **kwargs: seen.update(intents=kwargs) or {"by_intent": {}})
    run(admin_routes.get_analytics_summary(period="today", team_agent_id=None, current_user="member"))
    run(admin_routes.get_intent_statistics(team_agent_id=None, current_user="member"))
    assert seen["summary"] == {"team_ids": [7]}
    assert seen["intents"] == {"team_ids": [7]}


def test_asking_for_another_team_is_refused(sql):
    with pytest.raises(Exception):
        run(admin_routes.get_conversations(team_agent_id=9, current_user="member"))
    assert sql == []
