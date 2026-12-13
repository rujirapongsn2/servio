"""P2.1 omnichannel event contract: legacy LINE and Web Chat mapping, rerunnable sync and reconciliation."""
from contextlib import contextmanager
from datetime import datetime
import json
import os
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, delete, select, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app import omnichannel_ledger as ledger
from app.convohub_line_attachments import LineAttachment
from app.convohub_registry import HubChannel, HubLineAccount, RegistryBase, Workspace, WorkspaceChannel, WorkspaceWebSource
from app.convohub_registry_line import HubLineMessage, HubLineThread, WorkspaceLineReplyTeam
from app.omnichannel import CAPABILITIES, CHANNEL_TYPES, merge_status
from app.orm_models import Admin, ApiKey, Conversation, ConversationMessage, TeamAgent, TeamUserMembership
from app.workspace_teams import WorkspaceTeam

CUSTOMER = "U" + "b" * 32
MEMBER = "U" + "d" * 32
GROUP = "C" + "c" * 32
FIXTURES = Path(__file__).parent / "fixtures"
Event = ledger.ConversationEventRecord


@pytest.fixture
def session(monkeypatch):
    monkeypatch.setenv("CONVOSIGHT_WEB_TIMEZONE", "Asia/Bangkok")
    postgres = os.getenv("CONVOHUB_TEST_DATABASE_URL")
    schema = "omnichannel_test_" + uuid4().hex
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

    try:
        yield tx
    finally:
        engine.dispose()
        if base:
            with base.begin() as connection:
                connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
            base.dispose()


def line_channel(db, workspace_id, name):
    channel = HubChannel(kind="line", name=name)
    db.add(channel)
    db.flush()
    db.add_all([WorkspaceChannel(channel_id=channel.id, workspace_id=workspace_id),
                HubLineAccount(channel_id=channel.id, bot_id=None, credentials="", enabled=True)])
    db.flush()
    return channel.id


def message(db, thread_id, **fields):
    row = HubLineMessage(thread_id=thread_id, text=fields.pop("text", "hello"), **fields)
    db.add(row)
    db.flush()
    return row.id


def seed(tx):
    """Two Workspaces whose LINE accounts reuse the same provider IDs, plus one Web Chat source and one stray key."""
    with tx() as db:
        db.add_all([Admin(id=1, username="owner", password_hash="unused"),
                    Admin(id=2, username="operator", password_hash="unused"),
                    TeamAgent(id=7, name="Team 7", slug="team-7")])
        db.flush()
        db.add_all([ApiKey(id=20, name="Shop Web", key="fixture-a", team_agent_id=7, channel_type="web_widget"),
                    ApiKey(id=21, name="Stray Web", key="fixture-b", team_agent_id=7, channel_type="web_widget")])
        db.flush()
        a, b = Workspace(name="Shop A", owner_id=1), Workspace(name="Shop B", owner_id=1)
        db.add_all([a, b])
        db.flush()
        line_a, line_b = line_channel(db, a.id, "OA A"), line_channel(db, b.id, "OA B")
        team = WorkspaceTeam(workspace_id=a.id, channel_id=line_a, name="Sales", members=[])
        db.add(team)
        user_thread = HubLineThread(channel_id=line_a, kind="user", recipient=CUSTOMER)
        group_thread = HubLineThread(channel_id=line_a, kind="group", recipient=GROUP)
        other_thread = HubLineThread(channel_id=line_b, kind="user", recipient=CUSTOMER)
        db.add_all([user_thread, group_thread, other_thread])
        db.flush()
        at = datetime(2026, 12, 12, 1, 0)
        ids = {
            "inbound": message(db, user_thread.id, provider_id="1", event_id="ev1", role="user", status="received", at=at),
            "image": message(db, user_thread.id, provider_id="2", event_id="ev2", role="user", status="received",
                             text="[image]", at=at),
            "unsent": message(db, user_thread.id, provider_id="3", event_id="ev3", role="user", status="removed",
                              text="", at=at),
            "ai": message(db, user_thread.id, role="assistant", sender="AI", status="accepted", at=at),
            "operator": message(db, user_thread.id, request_id=str(uuid4()), role="assistant", sender="operator",
                                status="accepted", at=at),
            "failed": message(db, user_thread.id, request_id=str(uuid4()), role="assistant", sender="operator",
                              status="failed", at=at),
            "group": message(db, group_thread.id, provider_id="4", event_id="ev4", role="user", status="received",
                             sender_provider_id=MEMBER, at=at),
            "twin": message(db, other_thread.id, provider_id="1", event_id="ev1", role="user", status="received", at=at),
        }
        db.add(LineAttachment(message_id=ids["image"], kind="image", name="photo.jpg", status="ready", size=10,
                              updated_at=at))
        db.add(WorkspaceLineReplyTeam(message_id=ids["ai"], team_id=team.id))

        web = HubChannel(kind="team_agent", name="Shop Web")
        db.add(web)
        db.flush()
        db.add(WorkspaceChannel(channel_id=web.id, workspace_id=a.id))
        db.flush()
        db.add(WorkspaceWebSource(channel_id=web.id, api_key_id=20, team_id=7, enabled=True))
        for key, session_id in ((20, "web-session"), (21, "stray-session")):
            conversation = Conversation(session_id=session_id, api_key_id=key, team_agent_id=7, channel_type="web_widget",
                                        started_at=datetime(2026, 12, 12, 8, 0))
            db.add(conversation)
            db.flush()
            for minute, role, agent in ((0, "user", None), (1, "assistant", "Coordinator"),
                                        (2, "assistant", ledger.WEB_OPERATOR), (3, "tool", None)):
                db.add(ConversationMessage(conversation_id=conversation.id, role=role, agent_name=agent,
                                           content="hi", timestamp=datetime(2026, 12, 12, 8, minute)))
        return {"a": a.id, "b": b.id, "line_a": line_a, "line_b": line_b, "web": web.id,
                "user_thread": user_thread.id, **ids}


def events(tx):
    with tx() as db:
        return {row.event_key: row for row in db.scalars(select(Event))}


def test_legacy_line_and_web_rows_map_to_one_contract(session):
    ids = seed(session)
    with session() as db:
        result = ledger.sync(db)
    assert sum(channel["written"] for channel in result["channels"]) == 11
    rows = events(session)
    assert len(rows) == 11

    inbound = rows[f"line:{ids['inbound']}"]
    twin = rows[f"line:{ids['twin']}"]
    assert (inbound.workspace_id, inbound.channel_id, twin.workspace_id, twin.channel_id) == (
        ids["a"], ids["line_a"], ids["b"], ids["line_b"])
    assert (inbound.provider_event_id, inbound.message_id) == (twin.provider_event_id, twin.message_id) == ("ev1", "1")
    assert (inbound.sender_type, inbound.customer_ref, inbound.delivery_status, inbound.conversation_id) == (
        "customer", CUSTOMER, "received", str(ids["user_thread"]))

    image = rows[f"line:{ids['image']}"]
    assert (image.message_type, image.event_metadata["attachment"]) == (
        "image", {"kind": "image", "status": "ready", "size": 10})
    assert (rows[f"line:{ids['unsent']}"].withdrawn, rows[f"line:{ids['unsent']}"].sender_type) == ("unsent", "customer")
    group = rows[f"line:{ids['group']}"]
    assert (group.customer_ref, group.event_metadata) == (MEMBER, {"thread_kind": "group"})

    ai, operator, failed = (rows[f"line:{ids[key]}"] for key in ("ai", "operator", "failed"))
    assert (ai.sender_type, ai.operator_id, ai.agent_ref.startswith("workspace_team:")) == ("ai", None, True)
    assert (operator.sender_type, operator.operator_id, operator.delivery_status) == ("operator", 2, "accepted")
    assert operator.provider_event_id is not None and operator.received_at is None
    assert failed.delivery_status == "failed"

    web = sorted((row for row in rows.values() if row.channel_type == "web_chat"), key=lambda row: row.source_id)
    assert [(row.sender_type, row.delivery_status, row.agent_ref) for row in web] == [
        ("customer", "received", None), ("ai", "accepted", "Coordinator"), ("operator", "accepted", None)]
    assert web[0].occurred_at == datetime(2026, 12, 12, 1, 0), "Bangkok host time is stored as UTC"
    assert {row.customer_ref for row in web} == {"web-session"}, "the unowned Web Chat key is never projected"
    assert all(not hasattr(row, "text") for row in web)


def test_sync_reruns_converge_on_source_changes(session):
    ids = seed(session)
    with session() as db:
        ledger.sync(db)
    first = {key: row.id for key, row in events(session).items()}
    with session() as db:
        again = ledger.sync(db)
    assert {key: row.id for key, row in events(session).items()} == first
    assert sum(channel["pruned"] for channel in again["channels"]) == 0

    with session() as db:
        unsend = db.get(HubLineMessage, ids["inbound"])
        unsend.status, unsend.text = "removed", ""
        db.get(HubLineMessage, ids["failed"]).status = "unconfirmed"
        db.execute(delete(HubLineMessage).where(HubLineMessage.id == ids["group"]))
        db.add(HubLineMessage(thread_id=ids["user_thread"], provider_id="9", event_id="ev9", role="user",
                              status="received", text="late", at=datetime(2026, 12, 12, 2, 0)))
    with session() as db:
        ledger.sync(db, ids["a"])
    rows = events(session)
    assert rows[f"line:{ids['inbound']}"].withdrawn == "unsent"
    assert rows[f"line:{ids['failed']}"].delivery_status == "unconfirmed"
    assert f"line:{ids['group']}" not in rows
    assert len(rows) == 11
    assert rows[f"line:{ids['twin']}"].workspace_id == ids["b"], "a Workspace-scoped run leaves other Workspaces alone"

    with session() as db:
        db.execute(delete(WorkspaceChannel).where(WorkspaceChannel.channel_id == ids["line_b"]))
    with session() as db:
        assert ledger.sync(db)["pruned_unscoped"] == 1
    assert all(row.channel_id != ids["line_b"] for row in events(session).values())


def test_small_batches_give_the_same_ledger(session):
    seed(session)
    with session() as db:
        for scope in ledger.scoped_channels(db):
            ledger.sync_channel(db, scope, batch=1)
    small = {key: (row.sender_type, row.delivery_status, row.occurred_at) for key, row in events(session).items()}
    with session() as db:
        db.execute(delete(Event))
        ledger.sync(db)
    assert {key: (row.sender_type, row.delivery_status, row.occurred_at) for key, row in events(session).items()} == small


def test_reconcile_matches_convosight_and_reports_drift(session):
    ids = seed(session)
    end = datetime(2026, 12, 13)
    with session() as db:
        before = ledger.reconcile(db, end=end)
    assert before["match"] is False
    assert {channel["channel_id"]: channel["missing"] for channel in before["channels"]} == {
        ids["line_a"]: 7, ids["line_b"]: 1, ids["web"]: 3}
    assert before["unscoped"] == {"registry_line_messages": 0, "web_chat_messages": 3, "whatsapp_messages": 0}

    with session() as db:
        ledger.sync(db)
        after = ledger.reconcile(db, end=end)
    assert after["match"] is True, after
    by_channel = {channel["channel_id"]: channel for channel in after["channels"]}
    assert by_channel[ids["line_a"]]["ledger"] == {"incoming": 3, "human": 1, "ai": 1}
    assert by_channel[ids["web"]]["convosight"] == {"incoming": 1, "human": 1, "ai": 1}

    with session() as db:
        db.execute(delete(Event).where(Event.event_key == f"line:{ids['ai']}"))
        db.get(HubLineMessage, ids["operator"]).status = "failed"
        drift = ledger.reconcile(db, end=end)
    line_a = next(channel for channel in drift["channels"] if channel["channel_id"] == ids["line_a"])
    assert (drift["match"], line_a["missing"], line_a["ledger"], line_a["convosight"]) == (
        False, 1, {"incoming": 3, "human": 1, "ai": 0}, {"incoming": 3, "human": 0, "ai": 1})


def test_capabilities_cover_every_channel_without_unverified_policy():
    assert set(CAPABILITIES) == set(CHANNEL_TYPES)
    whatsapp = CAPABILITIES["whatsapp"]
    assert whatsapp.verified is False, "documented values stay unverified until a live test account confirms them"
    assert not whatsapp.idempotent_send, "Meta documents no idempotency key, so a resend may duplicate"
    assert CAPABILITIES["line"].idempotent_send and not CAPABILITIES["web_chat"].idempotent_send


def test_out_of_order_provider_statuses_never_regress():
    payload = json.loads((FIXTURES / "whatsapp_cloud_two_numbers.json").read_text())
    provider = {"sent": "accepted", "delivered": "delivered", "read": "read", "failed": "failed"}
    final = {}
    for change in payload["entry"][0]["changes"]:
        for status in change["value"]["statuses"]:
            final[status["id"]] = merge_status(final.get(status["id"], "sending"), provider[status["status"]])
    assert final == {"wamid.OUT1": "read", "wamid.OUT2": "failed"}
    numbers = {change["value"]["metadata"]["phone_number_id"] for change in payload["entry"][0]["changes"]}
    assert len(numbers) == 2

    assert merge_status("delivered", "failed") == "delivered"
    assert merge_status("unconfirmed", "accepted") == "accepted"
    assert merge_status("accepted", "unconfirmed") == "accepted"
    assert merge_status("failed", "read") == "read"
    assert merge_status("received", "read") == "received"
    assert merge_status("failed", "unconfirmed") == "failed"
    assert merge_status("sending", "unconfirmed") == "unconfirmed"


def test_reconcile_flags_rows_left_by_a_channel_that_left_scope(session):
    ids = seed(session)
    end = datetime(2026, 12, 13)
    with session() as db:
        ledger.sync(db)
        db.get(HubChannel, ids["line_b"]).deleted_at = datetime(2026, 12, 12)
        db.get(WorkspaceWebSource, ids["web"]).enabled = False
    with session() as db:
        stale = ledger.reconcile(db, end=end)
    assert (stale["match"], stale["orphaned_ledger_rows"]) == (False, 4)
    assert {channel["channel_id"] for channel in stale["channels"]} == {ids["line_a"]}, "paused Web Chat leaves scope"
    with session() as db:
        assert ledger.sync(db)["pruned_unscoped"] == 4
        assert ledger.reconcile(db, end=end)["match"] is True


def test_unscoped_web_chat_counts_conversations_without_a_team(session):
    seed(session)
    with session() as db:
        conversation = Conversation(session_id="no-team", api_key_id=None, team_agent_id=None, channel_type="web_widget",
                                    started_at=datetime(2026, 12, 12, 8, 0))
        db.add(conversation)
        db.flush()
        db.add(ConversationMessage(conversation_id=conversation.id, role="user", content="hi",
                                   timestamp=datetime(2026, 12, 12, 8, 0)))
    with session() as db:
        assert ledger.reconcile(db)["unscoped"]["web_chat_messages"] == 4
