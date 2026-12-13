"""P2.5.2 ConvoSight reads through the Source resolver: WhatsApp counts like LINE and partial reports say so."""
from contextlib import contextmanager
import csv
from datetime import datetime
from io import StringIO
from itertools import count
import os
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, delete, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app import convosight, omnichannel_ledger as ledger
from app.convohub_registry import (
    HubChannel, HubLineAccount, RegistryBase, Workspace, WorkspaceAccess, WorkspaceChannel, WorkspaceWebSource,
)
from app.convohub_registry_line import HubLineMessage, HubLineThread
from app.convohub_whatsapp import WhatsAppAccount, WhatsAppMessage, WhatsAppNumber, WhatsAppThread, release_number
from app.orm_models import Admin, ApiKey, Conversation, ConversationMessage, TeamAgent, TeamUserMembership
from app.workspace_teams import WorkspaceTeam

NOW = datetime(2026, 1, 8, 12)
CUSTOMERS = count(15550001)


def at(value):
    return datetime.fromisoformat(value)


@pytest.fixture
def hub(monkeypatch):
    monkeypatch.setenv("CONVOSIGHT_WEB_TIMEZONE", "Asia/Bangkok")
    monkeypatch.setattr(convosight, "utc_now", lambda: NOW)
    postgres = os.getenv("CONVOHUB_TEST_DATABASE_URL")
    schema = "convosight_test_" + uuid4().hex
    base = create_engine(postgres) if postgres else None
    if base:
        with base.begin() as connection:
            connection.execute(text(f"CREATE SCHEMA {schema}"))
        engine = create_engine(postgres, connect_args={"options": f"-csearch_path={schema}"})
    else:
        engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    for model in (Admin, TeamAgent, ApiKey, TeamUserMembership, Conversation, ConversationMessage):
        model.__table__.create(engine)
    RegistryBase.metadata.create_all(engine)

    @contextmanager
    def tx():
        with Session(engine, expire_on_commit=False) as db, db.begin():
            yield db

    actor = ["owner"]
    monkeypatch.setattr(convosight, "get_db", tx)
    app = FastAPI()
    app.include_router(convosight.router, prefix="/api/admin")
    app.dependency_overrides[convosight.get_current_user] = lambda: actor[0]
    try:
        with TestClient(app) as api:
            yield api, actor, tx, seed(tx)
    finally:
        engine.dispose()
        if base:
            with base.begin() as connection:
                connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
            base.dispose()


def channel(db, workspace_id, kind, name):
    row = HubChannel(kind=kind, name=name)
    db.add(row)
    db.flush()
    db.add(WorkspaceChannel(channel_id=row.id, workspace_id=workspace_id))
    db.flush()
    return row.id


def wa_thread(db, channel_id, records, **fields):
    thread = WhatsAppThread(channel_id=channel_id, wa_id=str(next(CUSTOMERS)), **fields)
    db.add(thread)
    db.flush()
    ids = []
    for when, role, status, extra in records:
        message = WhatsAppMessage(channel_id=channel_id, thread_id=thread.id, wamid=None, role=role, message_type="text",
                                  text="private text", status=status, occurred_at=at(when), received_at=at(when), **extra)
        db.add(message)
        db.flush()
        ids.append(message.id)
    return thread.id, ids


def number(db, workspace_id, account_id, name, phone):
    channel_id = channel(db, workspace_id, "whatsapp", name)
    db.add(WhatsAppNumber(channel_id=channel_id, account_id=account_id, phone_number_id=phone, display_phone_number="+1555"))
    db.flush()
    return channel_id


def seed(tx):
    """Workspace A has the same conversation on LINE and on WhatsApp number WA 1, a second number WA 2 and a Web Chat
    source. Workspace B, owned by the outsider, has its own WhatsApp number."""
    with tx() as db:
        db.add_all([Admin(id=1, username="owner", password_hash="unused"),
                    Admin(id=2, username="manager", password_hash="unused"),
                    Admin(id=3, username="outsider", password_hash="unused"),
                    TeamAgent(id=7, name="Team 7", slug="team-7"), TeamAgent(id=8, name="Team 8", slug="team-8")])
        db.flush()
        db.add_all([ApiKey(id=20, name="Shop Web", key="fixture-a", team_agent_id=7, channel_type="web_widget"),
                    TeamUserMembership(admin_id=1, team_agent_id=7, role="owner")])
        a, b = Workspace(name="Shop A", owner_id=1), Workspace(name="Shop B", owner_id=3)
        db.add_all([a, b])
        db.flush()
        team = WorkspaceTeam(workspace_id=a.id, name="Store support", members=[])
        group = WhatsAppAccount(workspace_id=a.id, name="Sales WABA", waba_id="WABA_A", credentials="")
        group_b = WhatsAppAccount(workspace_id=b.id, name="B WABA", waba_id="WABA_B", credentials="")
        db.add_all([team, group, group_b])
        db.flush()

        line_a = channel(db, a.id, "line", "OA A")
        db.add(HubLineAccount(channel_id=line_a, bot_id=None, credentials="", enabled=True))
        db.flush()
        line_thread = HubLineThread(channel_id=line_a, kind="user", recipient="U" + "0" * 32)
        db.add(line_thread)
        db.flush()
        for when, role, status, request in [
            ("2026-01-08T03:00:00", "user", "received", None), ("2026-01-08T03:01:00", "assistant", "accepted", None),
            ("2026-01-08T03:05:00", "assistant", "accepted", "operator"),
            ("2026-01-08T03:06:00", "assistant", "failed", "failed"),
        ]:
            db.add(HubLineMessage(thread_id=line_thread.id, at=at(when), text="private text", role=role, status=status,
                                  request_id=request))

        wa_1 = number(db, a.id, group.id, "WA 1", "PHONE_A1")
        wa_2 = number(db, a.id, group.id, "WA 2", "PHONE_A2")
        # The LINE conversation again: the delivered AI reply and the read operator reply both count, failed does not.
        wa_thread(db, wa_1, [
            ("2026-01-08T03:00:00", "user", "received", {}),
            ("2026-01-08T03:01:00", "assistant", "delivered", {"details": {"agent_team": team.id}}),
            ("2026-01-08T03:05:00", "assistant", "read", {"sender_id": 1}),
            ("2026-01-08T03:06:00", "assistant", "failed", {"sender_id": 1}),
            ("2026-01-08T03:07:00", "assistant", "sending", {}),
        ])
        # Bangkok midnight is 17:00 UTC: the 16:59 message falls before a 7-day report, the 17:10 reply inside it.
        wa_thread(db, wa_1, [("2026-01-01T16:59:00", "user", "received", {}),
                             ("2026-01-01T17:10:00", "assistant", "accepted", {})])
        waiting, waiting_ids = wa_thread(db, wa_1, [("2026-01-08T04:00:00", "user", "received", {}),
                                                    ("2026-01-08T04:30:00", "user", "received", {})],
                                         display_name="Wan", operator_id=2)
        wa_thread(db, wa_2, [("2026-01-08T05:00:00", "user", "received", {}),
                             ("2026-01-08T05:02:00", "assistant", "accepted", {})])

        web = channel(db, a.id, "team_agent", "Shop Web")
        db.add(WorkspaceWebSource(channel_id=web, api_key_id=20, team_id=7, enabled=True))
        conversation = Conversation(session_id="web-session", api_key_id=20, team_agent_id=7, channel_type="web_widget",
                                    started_at=at("2026-01-08T10:00:00"))
        db.add(conversation)
        db.flush()
        db.add_all([ConversationMessage(conversation_id=conversation.id, role="user", content="private text",
                                        timestamp=at("2026-01-08T10:00:00")),
                    ConversationMessage(conversation_id=conversation.id, role="assistant", content="private text",
                                        timestamp=at("2026-01-08T10:02:00"))])

        group_b_id = group_b.id
        wa_b = number(db, b.id, group_b_id, "Hidden B number", "PHONE_B1")
        wa_thread(db, wa_b, [("2026-01-08T06:00:00", "user", "received", {})])
        # A reply naming another Workspace's team is never credited to that team.
        wa_thread(db, wa_b, [("2026-01-08T07:00:00", "user", "received", {}),
                             ("2026-01-08T07:01:00", "assistant", "accepted", {"details": {"agent_team": team.id}})])
        db.add_all([WorkspaceAccess(channel_id=line_a, user_id=2, role="manager"),
                    WorkspaceAccess(channel_id=wa_1, user_id=2, role="manager"),
                    WorkspaceAccess(channel_id=wa_2, user_id=2, role="manager"),
                    WorkspaceAccess(channel_id=web, user_id=2, role="operator")])
        return {"a": a.id, "b": b.id, "team": team.id, "line_a": line_a, "wa_1": wa_1, "wa_2": wa_2, "web": web,
                "wa_b": wa_b, "waiting": waiting, "waiting_ids": waiting_ids}


def report(api, workspace_id, **params):
    response = api.get(f"/api/admin/workspaces/{workspace_id}/convosight", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def export(api, workspace_id, **params):
    response = api.get(f"/api/admin/workspaces/{workspace_id}/convosight/export", params=params)
    assert response.status_code == 200, response.text
    return list(csv.DictReader(StringIO(response.content.decode("utf-8-sig"))))


def test_whatsapp_counts_with_the_same_speaker_and_timing_rules_as_line(hub):
    api, _, _, ids = hub
    body = report(api, ids["a"], target_minutes=60)
    rows = {row["id"]: row for row in body["breakdown"]}
    assert {row["id"]: row["kind"] for row in body["channels"]} == {
        ids["line_a"]: "line", ids["wa_1"]: "whatsapp", ids["wa_2"]: "whatsapp", ids["web"]: "web_chat"}
    same = ("incoming", "human", "ai", "reply_samples", "first_reply_seconds")
    assert [rows[ids["line_a"]][key] for key in same] == [1, 1, 1, 1, 60]
    assert [rows[ids["wa_1"]][key] for key in same] == [3, 1, 2, 1, 60]
    assert (rows[ids["wa_1"]]["conversations"], rows[ids["wa_1"]]["awaiting"], rows[ids["wa_1"]]["overdue"]) == (2, 1, 1)
    assert body["daily"][0] == {"day": "2026-01-02", "incoming": 0, "human": 0, "ai": 1}
    assert {row["hour"]: row["incoming"] for row in body["hourly"] if row["incoming"]} == {10: 3, 11: 2, 12: 1}
    item, = [item for item in body["queue"]["items"] if item["kind"] == "whatsapp"]
    assert item == {
        "channel_id": ids["wa_1"], "channel_name": "WA 1", "kind": "whatsapp", "thread_id": ids["waiting"],
        "title": "Wan", "waiting_since": "2026-01-08T04:00:00+00:00", "waiting_seconds": 28800, "pending": 2,
        "assignee": "manager", "overdue": True,
        "open": {"kind": "whatsapp", "whatsapp_channel_id": ids["wa_1"], "thread_id": ids["waiting"],
                 "message_id": ids["waiting_ids"][0]},
    }
    assert {"id": ids["team"], "name": "Store support", "kind": "whatsapp", "ai": 1} in body["teams"]
    assert (body["complete"], body["excluded"]) == (True, [])


def test_reconcile_matches_every_channel_and_report_totals_equal_the_ledger(hub):
    api, _, tx, ids = hub
    with tx() as db:
        ledger.sync(db)
        result = ledger.reconcile(db, ids["a"], end=NOW)
    assert result["match"] is True, result
    assert {channel["channel_type"] for channel in result["channels"]} == {"line", "web_chat", "whatsapp"}
    assert all(channel["convosight"] == channel["ledger"] for channel in result["channels"])
    body = report(api, ids["a"], period="90d")
    ledger_totals = {key: sum(channel["ledger"][key] for channel in result["channels"]) for key in ("incoming", "human", "ai")}
    assert {key: body["totals"][key] for key in ledger_totals} == ledger_totals == {"incoming": 7, "human": 2, "ai": 5}


def test_excluded_accounts_make_the_report_and_csv_partial(hub):
    api, actor, tx, ids = hub
    with tx() as db:
        release_number(db, db.get(WhatsAppNumber, ids["wa_2"]))
    named = {"channel_id": [ids["wa_1"], ids["wa_2"]]}
    body = report(api, ids["a"], **named)
    assert body["complete"] is False
    assert body["excluded"] == [{"channel_id": ids["wa_2"], "channel_type": "whatsapp", "name": "WA 2", "reason": "inactive"}]
    assert [row["id"] for row in body["breakdown"]] == [ids["wa_1"]]
    rows = export(api, ids["a"], **named)
    assert [(row["channel"], row["source_type"], row["report_complete"], row["excluded_reason"]) for row in rows] == [
        ("WA 1", "whatsapp", "false", ""), ("WA 2", "whatsapp", "false", "inactive")]
    assert rows[1]["incoming"] == ""
    # A disconnected number has left the Workspace rule, so the whole-Workspace report stays complete without it.
    whole = report(api, ids["a"])
    assert whole["complete"] is True and ids["wa_2"] not in {row["id"] for row in whole["channels"]}

    actor[0] = "manager"
    with tx() as db:
        db.execute(delete(WorkspaceAccess).where(WorkspaceAccess.channel_id == ids["wa_1"], WorkspaceAccess.user_id == 2))
    lost = report(api, ids["a"], channel_id=[ids["line_a"], ids["wa_1"]])
    assert lost["excluded"] == [{"channel_id": ids["wa_1"], "channel_type": None, "name": None, "reason": "no_permission"}]
    rows = export(api, ids["a"], channel_id=[ids["line_a"], ids["wa_1"]])
    assert [(row["channel"], row["source_type"], row["excluded_reason"]) for row in rows] == [
        ("OA A", "line", ""), (f"#{ids['wa_1']}", "", "no_permission")]
    assert api.get(f"/api/admin/workspaces/{ids['a']}/convosight", params={"channel_id": ids["wa_1"]}).status_code == 404

    actor[0] = "owner"
    with tx() as db:
        db.get(ApiKey, 20).team_agent_id = 8
    keyless = report(api, ids["a"])
    assert keyless["complete"] is False
    assert keyless["excluded"] == [{"channel_id": ids["web"], "channel_type": "web_chat", "name": "Shop Web",
                                    "reason": "no_permission"}]
    assert ids["web"] not in {row["id"] for row in keyless["breakdown"]}
    assert export(api, ids["a"])[-1]["excluded_reason"] == "no_permission"


def test_reports_never_disclose_accounts_the_user_cannot_read(hub):
    api, actor, _, ids = hub
    actor[0] = "manager"
    body = report(api, ids["a"])
    assert {row["id"] for row in body["channels"]} == {ids["line_a"], ids["wa_1"], ids["wa_2"]}
    assert (body["complete"], body["excluded"]) == (True, [])
    response = api.get(f"/api/admin/workspaces/{ids['a']}/convosight")
    assert "Shop Web" not in response.text and "Hidden B number" not in response.text
    for hidden in (ids["web"], ids["wa_b"]):
        assert api.get(f"/api/admin/workspaces/{ids['a']}/convosight", params={"channel_id": hidden}).status_code == 404
        mixed = report(api, ids["a"], channel_id=[ids["line_a"], hidden])
        assert mixed["excluded"][0]["channel_type"] is None and mixed["excluded"][0]["name"] is None
    assert api.get("/api/admin/workspaces/convosight").json() == [{"id": ids["a"], "name": "Shop A"}]
    too_many = {"channel_id": list(range(1, convosight.MAX_ITEMS + 2))}
    assert api.get(f"/api/admin/workspaces/{ids['a']}/convosight", params=too_many).status_code == 422


def test_workspaces_stay_isolated(hub):
    api, actor, _, ids = hub
    actor[0] = "outsider"
    assert api.get(f"/api/admin/workspaces/{ids['a']}/convosight").status_code == 404
    assert api.get(f"/api/admin/workspaces/{ids['a']}/convosight/export").status_code == 404
    body = report(api, ids["b"])
    assert [row["id"] for row in body["breakdown"]] == [ids["wa_b"]]
    assert (body["totals"]["incoming"], body["totals"]["ai"], body["totals"]["awaiting"]) == (2, 1, 1)
    assert body["teams"] == []
    assert api.get("/api/admin/workspaces/convosight").json() == [{"id": ids["b"], "name": "Shop B", "can_manage_sources": True}]
    actor[0] = "owner"
    assert ids["wa_b"] not in {row["id"] for row in report(api, ids["a"])["channels"]}
    assert report(api, ids["a"], period="90d")["totals"]["incoming"] == 7
