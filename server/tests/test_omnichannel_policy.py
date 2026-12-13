"""P2.3.1: the pre-send policy and per-channel contact consent."""
from contextlib import contextmanager
from datetime import datetime, timedelta
import os
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app import omnichannel_consent as consent
from app.convohub_registry import HubChannel, RegistryBase, Workspace, WorkspaceAccess, WorkspaceChannel
from app.omnichannel_policy import Decision, Outbound, SendFacts, TemplateSpec, check
from app.orm_models import Admin, ApiKey, TeamAgent

NOW = datetime(2026, 12, 13, 8, 0)
ORDER = TemplateSpec("order_update", "th", 2, True)
DRAFT = TemplateSpec("promo", "th", 0, False)
TEXT = Outbound("text")


def facts(**changes):
    base = dict(sender="operator", consent="unknown", now=NOW, last_inbound_at=NOW - timedelta(hours=1),
                session_open=True, templates=(ORDER, DRAFT))
    return SendFacts(**(base | changes))


def template(name="order_update", language="th", variables=("A-1001", "2")):
    return Outbound("template", template=name, language=language, variables=variables)


@pytest.mark.parametrize(("channel", "message", "given", "expected"), [
    ("whatsapp", TEXT, facts(), Decision()),
    ("whatsapp", TEXT, facts(last_inbound_at=NOW - timedelta(hours=24)),
     Decision(("window_closed",), ("send_template", "wait_for_customer"))),
    ("whatsapp", TEXT, facts(last_inbound_at=None), Decision(("window_closed",), ("send_template", "wait_for_customer"))),
    ("whatsapp", template(), facts(consent="opted_in", last_inbound_at=None), Decision()),
    ("whatsapp", template(), facts(last_inbound_at=None), Decision(("opt_in_required",), ("record_opt_in",))),
    ("whatsapp", template(language="en"), facts(consent="opted_in"), Decision(("template_unknown",))),
    ("whatsapp", template("promo", variables=()), facts(consent="opted_in"), Decision(("template_not_approved",))),
    ("whatsapp", template(variables=("A-1001",)), facts(consent="opted_in"), Decision(("template_variables",))),
    ("whatsapp", template(variables=("A-1001", " ")), facts(consent="opted_in"), Decision(("template_variables",))),
    ("whatsapp", Outbound("sticker"), facts(), Decision(("unsupported_content",), ("send_text",))),
    ("whatsapp", Outbound("image", size=5 * 1024 * 1024), facts(), Decision()),
    ("whatsapp", Outbound("image", size=5 * 1024 * 1024 + 1), facts(), Decision(("media_too_large",))),
    ("whatsapp", Outbound("file", size=6 * 1024 * 1024), facts(last_inbound_at=None),
     Decision(("window_closed",), ("send_template", "wait_for_customer"))),
    ("line", Outbound("image", size=10), facts(), Decision(("unsupported_content",), ("send_text",))),
    ("whatsapp", TEXT, facts(consent="opted_out"), Decision(("opted_out",))),
    ("whatsapp", template(), facts(consent="opted_out", last_inbound_at=None), Decision(("opted_out",))),
    ("whatsapp", TEXT, facts(consent="opted_out", last_inbound_at=None), Decision(("opted_out", "window_closed"))),
    ("line", TEXT, facts(last_inbound_at=None, session_open=False), Decision()),
    ("line", TEXT, facts(sender="viewer"), Decision(("no_permission",), ("ask_manager",))),
    ("line", TEXT, facts(sender=None, consent="opted_out"), Decision(("no_permission", "opted_out"), ("ask_manager",))),
    ("web_chat", TEXT, facts(session_open=False), Decision(("session_closed",), ("wait_for_customer",))),
    ("web_chat", TEXT, facts(sender="ai"), Decision()),
    ("web_chat", template(), facts(), Decision(("unsupported_content",), ("send_text",))),
])
def test_policy_lists_every_reason_and_only_same_channel_alternatives(channel, message, given, expected):
    decision = check(channel, message, given)
    assert decision == expected
    assert decision.allowed is (expected.reasons == ())


@pytest.fixture
def api(monkeypatch):
    postgres = os.getenv("CONVOHUB_TEST_DATABASE_URL")
    schema = "consent_test_" + uuid4().hex
    base = create_engine(postgres) if postgres else None
    if base:
        with base.begin() as connection:
            connection.execute(text(f"CREATE SCHEMA {schema}"))
        engine = create_engine(postgres, connect_args={"options": f"-csearch_path={schema}"})
    else:
        engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    for model in (Admin, TeamAgent, ApiKey):
        model.__table__.create(engine)
    RegistryBase.metadata.create_all(engine)
    with Session(engine) as db, db.begin():
        db.add_all([Admin(id=index, username=name, password_hash="unused")
                    for index, name in enumerate(("owner", "manager", "operator", "viewer", "outsider"), start=1)])
        db.flush()
        db.add_all([Workspace(id=1, name="Shop A", owner_id=1), Workspace(id=2, name="Shop B", owner_id=5)])
        db.add_all([HubChannel(id=10, owner_id=1, kind="whatsapp", name="Sales"),
                    HubChannel(id=11, owner_id=1, kind="whatsapp", name="Sales reconnected"),
                    HubChannel(id=12, owner_id=1, kind="line", name="LINE OA"),
                    HubChannel(id=20, owner_id=5, kind="whatsapp", name="Other")])
        db.flush()
        db.add_all([WorkspaceChannel(channel_id=channel, workspace_id=1) for channel in (10, 11, 12)]
                   + [WorkspaceChannel(channel_id=20, workspace_id=2)])
        db.flush()
        db.add_all([WorkspaceAccess(channel_id=10, user_id=2, role="manager"),
                    WorkspaceAccess(channel_id=10, user_id=3, role="operator"),
                    WorkspaceAccess(channel_id=10, user_id=4, role="viewer")])

    @contextmanager
    def get_db():
        with Session(engine, expire_on_commit=False) as db, db.begin():
            yield db

    actor = ["owner"]
    monkeypatch.setattr(consent, "get_db", get_db)
    app = FastAPI()
    app.include_router(consent.router, prefix="/api/admin")
    app.dependency_overrides[consent.get_current_user] = lambda: actor[0]
    try:
        with TestClient(app) as client:
            yield client, actor, get_db
    finally:
        engine.dispose()
        if base:
            with base.begin() as connection:
                connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
            base.dispose()


PATH = "/api/admin/workspaces/1/channels/10/contacts/15551110000/consent"


def test_consent_roles_and_history(api):
    client, actor, get_db = api
    assert client.get(PATH).json() == {"customer_ref": "15551110000", "state": "unknown", "history": []}

    actor[0] = "operator"
    assert client.put(PATH, json={"state": "opted_in", "note": "asked in chat"}).status_code == 403
    assert client.put(PATH, json={"state": "opted_out"}).json()["state"] == "opted_out"

    actor[0] = "viewer"
    assert client.get(PATH).json()["state"] == "opted_out"
    assert client.put(PATH, json={"state": "opted_out"}).status_code == 403

    actor[0] = "manager"
    assert client.put(PATH, json={"state": "opted_in"}).status_code == 422, "an opt-in needs its evidence"
    changed = client.put(PATH, json={"state": "opted_in", "note": "signed form 2026-12-12"}).json()
    assert changed["state"] == "opted_in"
    assert [(row["state"], row["actor_id"]) for row in changed["history"]] == [("opted_in", 2), ("opted_out", 3)]
    with get_db() as db:
        assert consent.consent_state(db, 1, "whatsapp", "15551110000") == "opted_in"
        assert consent.consent_state(db, 1, "whatsapp", "15559990000") == "unknown"
        assert consent.consent_state(db, 2, "whatsapp", "15551110000") == "unknown", "consent never crosses Workspaces"

    actor[0] = "outsider"
    assert client.get(PATH).status_code == 404
    assert client.get("/api/admin/workspaces/1/channels/20/contacts/15551110000/consent").status_code == 404, \
        "a channel of another Workspace is not reachable through this one"
    actor[0] = "owner"
    assert client.put(PATH.replace("15551110000", "bad ref"), json={"state": "opted_out"}).status_code == 422


def test_consent_follows_the_contact_not_the_channel_row(api):
    client, actor, get_db = api
    actor[0] = "operator"
    formatted = "/api/admin/workspaces/1/channels/10/contacts/+1 555-111-0000/consent"
    assert client.put(formatted, json={"state": "opted_out"}).json()["customer_ref"] == "15551110000", \
        "staff input is stored as the wa_id the webhook sends"

    actor[0] = "owner"
    reconnected = client.get("/api/admin/workspaces/1/channels/11/contacts/15551110000/consent").json()
    assert reconnected["state"] == "opted_out", "a removed and re-added number must not forget an opt-out"
    assert client.get("/api/admin/workspaces/1/channels/12/contacts/15551110000/consent").status_code == 422, \
        "a phone number is not a LINE user id"

    with get_db() as db:
        db.execute(text("DELETE FROM servio_workspace_channels WHERE channel_id = 10"))
        db.execute(text("DELETE FROM convohub_channels WHERE id = 10"))
    with get_db() as db:
        rows = db.scalars(select(consent.ContactConsent)).all()
        assert [(row.state, row.customer_ref) for row in rows] == [("opted_out", "15551110000")], \
            "deleting a channel keeps the consent record"
        if os.getenv("CONVOHUB_TEST_DATABASE_URL"):
            assert rows[0].channel_id is None
        assert consent.consent_state(db, 1, "whatsapp", "+15551110000") == "opted_out"
