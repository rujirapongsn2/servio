"""P2.5.1 Source selection: one resolver turns a selection into the accounts a user may read, with exclusions."""
from contextlib import contextmanager
from datetime import datetime
import os
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import create_engine, delete, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app import source_selection as sources
from app.convohub_registry import (
    HubChannel, HubLineAccount, RegistryBase, Workspace, WorkspaceAccess, WorkspaceChannel, WorkspaceWebSource,
)
from app.convohub_registry_line import HubLineMessage, HubLineThread
from app.convohub_whatsapp import WhatsAppAccount, WhatsAppMessage, WhatsAppNumber, WhatsAppThread, release_number
from app.orm_models import Admin, ApiKey, Conversation, ConversationMessage, TeamAgent, TeamUserMembership

AT = datetime(2026, 12, 12, 1, 0)
Selection = TypeAdapter(sources.Selection)


@pytest.fixture
def hub(monkeypatch):
    monkeypatch.setenv("CONVOSIGHT_WEB_TIMEZONE", "Asia/Bangkok")
    postgres = os.getenv("CONVOHUB_TEST_DATABASE_URL")
    schema = "source_selection_test_" + uuid4().hex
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
        yield tx, seed(tx)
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
    return row


def line(db, workspace_id, name, rooms=1, messages=1):
    row = channel(db, workspace_id, "line", name)
    db.add(HubLineAccount(channel_id=row.id, bot_id=None, credentials="", enabled=True))
    db.flush()
    threads = []
    for index in range(rooms):
        thread = HubLineThread(channel_id=row.id, kind="user", recipient=f"U{row.id:016d}{index:016d}",
                               display_name=f"{name} room {index}")
        db.add(thread)
        db.flush()
        threads.append(thread.id)
        for _ in range(messages):
            db.add(HubLineMessage(thread_id=thread.id, text="hello", role="user", status="received", at=AT))
    db.flush()
    return row.id, threads


def number(db, workspace_id, account_id, name, phone):
    row = channel(db, workspace_id, "whatsapp", name)
    db.add(WhatsAppNumber(channel_id=row.id, account_id=account_id, phone_number_id=phone, display_phone_number="+1555"))
    db.flush()
    thread = WhatsAppThread(channel_id=row.id, wa_id="15550001", display_name="Wan")
    db.add(thread)
    db.flush()
    db.add(WhatsAppMessage(channel_id=row.id, thread_id=thread.id, wamid=f"wamid.{phone}", role="user",
                           message_type="text", text="hi", status="received", occurred_at=AT, received_at=AT))
    db.flush()
    return row.id, thread.id


def seed(tx):
    """Workspace A has LINE (two rooms), a WhatsApp Business account with one number and a Web Chat source.
    Workspace B, owned by someone else, has one LINE account whose room ids overlap nothing in A."""
    with tx() as db:
        db.add_all([Admin(id=1, username="owner", password_hash="unused"),
                    Admin(id=2, username="manager", password_hash="unused"),
                    Admin(id=3, username="outsider", password_hash="unused"),
                    TeamAgent(id=7, name="Team 7", slug="team-7")])
        db.flush()
        db.add_all([ApiKey(id=20, name="Shop Web", key="fixture-a", team_agent_id=7, channel_type="web_widget"),
                    TeamUserMembership(admin_id=1, team_agent_id=7, role="owner")])
        a, b = Workspace(name="Shop A", owner_id=1), Workspace(name="Shop B", owner_id=3)
        db.add_all([a, b])
        db.flush()
        line_a, line_a_rooms = line(db, a.id, "OA A", rooms=2, messages=2)
        group = WhatsAppAccount(workspace_id=a.id, name="Sales WABA", waba_id="WABA_A", credentials="")
        other_group = WhatsAppAccount(workspace_id=b.id, name="B WABA", waba_id="WABA_B", credentials="")
        db.add_all([group, other_group])
        db.flush()
        wa_1, wa_1_room = number(db, a.id, group.id, "WA 1", "PHONE_A1")
        web = channel(db, a.id, "team_agent", "Shop Web")
        db.add(WorkspaceWebSource(channel_id=web.id, api_key_id=20, team_id=7, enabled=True))
        conversation = Conversation(session_id="web-session", api_key_id=20, team_agent_id=7, channel_type="web_widget",
                                    channel_user_id="visitor-1", started_at=AT)
        db.add(conversation)
        db.flush()
        db.add_all([ConversationMessage(conversation_id=conversation.id, role="user", content="hi", timestamp=AT),
                    ConversationMessage(conversation_id=conversation.id, role="assistant", content="yo", timestamp=AT)])
        line_b, line_b_rooms = line(db, b.id, "OA B")
        db.add_all([WorkspaceAccess(channel_id=line_a, user_id=2, role="manager"),
                    WorkspaceAccess(channel_id=wa_1, user_id=2, role="manager"),
                    WorkspaceAccess(channel_id=web.id, user_id=2, role="operator")])
        return {"a": a.id, "b": b.id, "line_a": line_a, "line_a_rooms": line_a_rooms, "group": group.id,
                "other_group": other_group.id, "wa_1": wa_1, "wa_1_room": wa_1_room, "web": web.id,
                "conversation": conversation.id, "line_b": line_b, "line_b_rooms": line_b_rooms}


def resolve(tx, username, workspace_id, selection):
    with tx() as db:
        actor = db.query(Admin).filter_by(username=username).one()
        return sources.resolve(db, actor, workspace_id, Selection.validate_python(selection))


def preview(tx, username, workspace_id, selection):
    with tx() as db:
        actor = db.query(Admin).filter_by(username=username).one()
        return sources.preview(db, sources.resolve(db, actor, workspace_id, Selection.validate_python(selection)))


def read_ids(resolution):
    return [account.scope.channel_id for account in resolution.accounts]


def reasons(resolution):
    return [(item.channel_id, item.reason) for item in resolution.excluded]


def test_each_selection_kind_resolves_to_the_accounts_and_rooms_it_names(hub):
    tx, ids = hub
    every = preview(tx, "owner", ids["a"], {"kind": "workspace", "membership": "include_new"})
    assert [(item["channel_id"], item["channel_type"], item["rooms"], item["messages"]) for item in every["accounts"]] == [
        (ids["line_a"], "line", 2, 4), (ids["wa_1"], "whatsapp", 1, 1), (ids["web"], "web_chat", 1, 2)]
    assert every["complete"] is True and every["excluded"] == [] and every["pinned"] is None
    assert every["totals"] == {"accounts": 3, "rooms": 4, "messages": 7}

    types = resolve(tx, "owner", ids["a"], {"kind": "channel_types", "membership": "include_new",
                                            "channel_types": ["whatsapp", "web_chat"]})
    assert read_ids(types) == [ids["wa_1"], ids["web"]]
    group = resolve(tx, "owner", ids["a"], {"kind": "account_group", "membership": "include_new", "group_id": ids["group"]})
    assert read_ids(group) == [ids["wa_1"]] and group.complete
    accounts = resolve(tx, "owner", ids["a"], {"kind": "accounts", "channel_ids": [ids["web"], ids["line_a"], ids["web"]]})
    assert read_ids(accounts) == [ids["web"], ids["line_a"]] and accounts.membership == "static"

    rooms = preview(tx, "owner", ids["a"], {"kind": "rooms", "rooms": [
        {"channel_id": ids["line_a"], "room_id": ids["line_a_rooms"][1]},
        {"channel_id": ids["web"], "room_id": ids["conversation"]},
        {"channel_id": ids["line_a"], "room_id": ids["wa_1_room"] + 999}]})
    assert [(item["channel_id"], item["rooms"], item["messages"], item["selected_rooms"]) for item in rooms["accounts"]] == [
        (ids["line_a"], 1, 2, [{"id": ids["line_a_rooms"][1], "name": "OA A room 1"}]),
        (ids["web"], 1, 2, [{"id": ids["conversation"], "name": None}])]
    assert rooms["excluded"] == [{"channel_id": ids["line_a"], "channel_type": "line", "name": "OA A",
                                  "room_id": ids["wa_1_room"] + 999, "reason": "room_not_found"}]
    assert rooms["complete"] is False


def test_static_pins_accounts_while_include_new_reads_accounts_added_later(hub):
    tx, ids = hub
    draft = resolve(tx, "owner", ids["a"], {"kind": "workspace", "membership": "static"})
    assert draft.pinned == (ids["line_a"], ids["wa_1"], ids["web"])
    group_draft = resolve(tx, "owner", ids["a"], {"kind": "account_group", "membership": "static", "group_id": ids["group"]})
    assert group_draft.pinned == (ids["wa_1"],)
    with tx() as db:
        line_new, _ = line(db, ids["a"], "OA New")
        wa_2, _ = number(db, ids["a"], ids["group"], "WA 2", "PHONE_A2")

    static = resolve(tx, "owner", ids["a"], {"kind": "workspace", "membership": "static", "pinned": list(draft.pinned)})
    assert read_ids(static) == list(draft.pinned) and static.complete
    grown = resolve(tx, "owner", ids["a"], {"kind": "workspace", "membership": "include_new"})
    assert read_ids(grown) == [ids["line_a"], ids["wa_1"], ids["web"], line_new, wa_2]
    group_static = resolve(tx, "owner", ids["a"], {"kind": "account_group", "membership": "static",
                                                   "pinned": list(group_draft.pinned), "group_id": ids["group"]})
    assert read_ids(group_static) == [ids["wa_1"]]
    group_grown = resolve(tx, "owner", ids["a"], {"kind": "account_group", "membership": "include_new",
                                                  "group_id": ids["group"]})
    assert read_ids(group_grown) == [ids["wa_1"], wa_2]


def test_accounts_the_user_cannot_manage_are_reported_never_read(hub):
    tx, ids = hub
    managed = resolve(tx, "manager", ids["a"], {"kind": "workspace", "membership": "include_new"})
    assert read_ids(managed) == [ids["line_a"], ids["wa_1"]]
    assert managed.excluded == () and managed.complete, \
        "a rule ranges over what the user may read, so it never lists or counts accounts they have no role on"
    assert managed.pinned is None
    typed = resolve(tx, "manager", ids["a"], {"kind": "channel_types", "membership": "include_new", "channel_types": ["web_chat"]})
    assert typed.accounts == () and typed.excluded == (), "operator role is not enough to read, and is not disclosed"
    draft = resolve(tx, "manager", ids["a"], {"kind": "workspace", "membership": "static"})
    assert draft.pinned == (ids["line_a"], ids["wa_1"]), "a publisher only pins accounts they may read"

    with tx() as db:
        db.execute(delete(WorkspaceAccess).where(WorkspaceAccess.channel_id == ids["wa_1"], WorkspaceAccess.user_id == 2))
    pinned = resolve(tx, "manager", ids["a"], {"kind": "accounts", "channel_ids": [ids["line_a"], ids["wa_1"]]})
    assert read_ids(pinned) == [ids["line_a"]]
    assert reasons(pinned) == [(ids["wa_1"], "no_permission")]
    assert pinned.excluded[0].name is None and pinned.excluded[0].channel_type is None
    rooms = resolve(tx, "manager", ids["a"], {"kind": "rooms", "rooms": [{"channel_id": ids["wa_1"], "room_id": ids["wa_1_room"]}]})
    assert rooms.accounts == () and reasons(rooms) == [(ids["wa_1"], "no_permission")]

    with tx() as db:
        db.execute(delete(TeamUserMembership).where(TeamUserMembership.admin_id == 1))
    lost_key = resolve(tx, "owner", ids["a"], {"kind": "channel_types", "membership": "include_new", "channel_types": ["web_chat"]})
    assert lost_key.accounts == () and reasons(lost_key) == [(ids["web"], "no_permission")]


def test_deleted_paused_and_disconnected_accounts_are_reported_as_inactive(hub):
    tx, ids = hub
    pin = [ids["line_a"], ids["wa_1"], ids["web"]]
    with tx() as db:
        db.get(HubChannel, ids["line_a"]).deleted_at = AT
        db.get(WorkspaceWebSource, ids["web"]).enabled = False
        group = db.get(WhatsAppAccount, ids["group"])
        release_number(db, db.get(WhatsAppNumber, ids["wa_1"]))
        group.deleted_at, group.enabled = AT, False
    static = resolve(tx, "owner", ids["a"], {"kind": "workspace", "membership": "static", "pinned": pin})
    assert static.accounts == ()
    assert [(item.channel_id, item.reason, item.name) for item in static.excluded] == [
        (ids["line_a"], "inactive", "OA A"), (ids["wa_1"], "inactive", "WA 1"), (ids["web"], "inactive", "Shop Web")]
    current = resolve(tx, "owner", ids["a"], {"kind": "workspace", "membership": "include_new"})
    assert current.accounts == () and current.complete, "removed accounts are no longer part of the Workspace"
    group = resolve(tx, "owner", ids["a"], {"kind": "account_group", "membership": "include_new", "group_id": ids["group"]})
    assert group.accounts == () and reasons(group) == [(None, "inactive")]


def test_selections_never_cross_workspaces(hub):
    tx, ids = hub
    with pytest.raises(HTTPException) as denied:
        resolve(tx, "outsider", ids["a"], {"kind": "workspace", "membership": "include_new"})
    assert denied.value.status_code == 404
    with pytest.raises(HTTPException):
        resolve(tx, "owner", ids["b"], {"kind": "accounts", "channel_ids": [ids["line_b"]]})

    foreign = resolve(tx, "owner", ids["a"], {"kind": "accounts", "channel_ids": [ids["line_b"], ids["line_a"]]})
    assert read_ids(foreign) == [ids["line_a"]]
    assert foreign.excluded == (sources.Exclusion("not_found", ids["line_b"]),)
    pinned = resolve(tx, "owner", ids["a"], {"kind": "workspace", "membership": "static", "pinned": [ids["line_b"]]})
    assert pinned.accounts == () and reasons(pinned) == [(ids["line_b"], "not_found")]
    group = resolve(tx, "owner", ids["a"], {"kind": "account_group", "membership": "include_new", "group_id": ids["other_group"]})
    assert group.accounts == () and reasons(group) == [(None, "not_found")]
    rooms = resolve(tx, "owner", ids["a"], {"kind": "rooms", "rooms": [
        {"channel_id": ids["line_a"], "room_id": ids["line_b_rooms"][0]},
        {"channel_id": ids["line_b"], "room_id": ids["line_b_rooms"][0]}]})
    assert rooms.accounts == ()
    assert reasons(rooms) == [(ids["line_a"], "room_not_found"), (ids["line_b"], "not_found")]


def test_selection_contract_rejects_ambiguous_shapes():
    for invalid in ({"kind": "workspace", "membership": "include_new", "pinned": [1]},
                    {"kind": "channel_types", "membership": "static", "channel_types": []},
                    {"kind": "channel_types", "membership": "static", "channel_types": ["facebook"]},
                    {"kind": "accounts", "channel_ids": []},
                    {"kind": "accounts", "channel_ids": [1], "membership": "include_new"},
                    {"kind": "rooms", "rooms": [{"channel_id": 1}]},
                    {"kind": "workspace"}):
        with pytest.raises(ValidationError):
            Selection.validate_python(invalid)


def test_preview_endpoint_returns_what_would_be_read(hub, monkeypatch):
    tx, ids = hub
    actor = ["manager"]
    monkeypatch.setattr(sources, "get_db", tx)
    app = FastAPI()
    app.include_router(sources.router, prefix="/api/admin")
    app.dependency_overrides[sources.get_current_user] = lambda: actor[0]
    url = f"/api/admin/workspaces/{ids['a']}/sources/preview"
    with TestClient(app) as api:
        response = api.post(url, json={"selection": {"kind": "workspace", "membership": "static"}})
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "private, no-store"
        body = response.json()
        assert body["pinned"] == [ids["line_a"], ids["wa_1"]] and body["complete"] is True
        assert [item["channel_id"] for item in body["accounts"]] == [ids["line_a"], ids["wa_1"]]
        assert body["excluded"] == []
        named = api.post(url, json={"selection": {"kind": "accounts", "channel_ids": [ids["web"]]}}).json()
        assert named["excluded"] == [{"channel_id": ids["web"], "channel_type": None, "name": None, "room_id": None,
                                      "reason": "no_permission"}] and named["complete"] is False
        assert api.post(url, json={"selection": {"kind": "workspace", "membership": "include_new", "pinned": [1]}}).status_code == 422
        assert api.post(url, json={"selection": {"kind": "workspace", "membership": "static"}, "extra": 1}).status_code == 422
        actor[0] = "outsider"
        assert api.post(url, json={"selection": {"kind": "workspace", "membership": "static"}}).status_code == 404
        with tx() as db:
            db.execute(delete(WorkspaceAccess).where(WorkspaceAccess.user_id == 2, WorkspaceAccess.role == "manager"))
        actor[0] = "manager"
        assert api.post(url, json={"selection": {"kind": "workspace", "membership": "static"}}).status_code == 404, \
            "an operator-only member cannot select Workspace Sources"


def test_a_rule_never_discloses_accounts_or_groups_the_user_cannot_read(hub):
    tx, ids = hub
    with tx() as db:
        db.execute(delete(WorkspaceAccess).where(WorkspaceAccess.channel_id == ids["wa_1"], WorkspaceAccess.user_id == 2))
    typed = resolve(tx, "manager", ids["a"], {"kind": "channel_types", "membership": "include_new", "channel_types": ["whatsapp"]})
    assert typed.accounts == () and typed.excluded == (), "WhatsApp numbers the manager has no role on stay hidden"
    for group_id in (ids["group"], ids["other_group"], 999999):
        found = resolve(tx, "manager", ids["a"], {"kind": "account_group", "membership": "include_new", "group_id": group_id})
        assert found.accounts == () and reasons(found) == [(None, "not_found")], \
            "an unreadable group looks the same as a missing one"
    with tx() as db:
        db.get(WhatsAppAccount, ids["group"]).deleted_at = AT
    deleted = resolve(tx, "manager", ids["a"], {"kind": "account_group", "membership": "include_new", "group_id": ids["group"]})
    assert reasons(deleted) == [(None, "not_found")]


def test_a_pinned_list_cannot_widen_its_rule_or_count_an_account_twice(hub):
    tx, ids = hub
    line_only = resolve(tx, "owner", ids["a"], {"kind": "channel_types", "membership": "static", "channel_types": ["line"],
                                                "pinned": [ids["line_a"], ids["wa_1"], ids["line_a"]]})
    assert read_ids(line_only) == [ids["line_a"]], "a LINE-only selection never reads a WhatsApp number"
    assert reasons(line_only) == [(ids["wa_1"], "not_found")] and line_only.pinned == (ids["line_a"],)
    other_group = resolve(tx, "owner", ids["a"], {"kind": "account_group", "membership": "static", "group_id": ids["group"],
                                                  "pinned": [ids["wa_1"], ids["line_a"]]})
    assert read_ids(other_group) == [ids["wa_1"]] and reasons(other_group) == [(ids["line_a"], "not_found")]
    with tx() as db:
        second = WhatsAppAccount(workspace_id=ids["a"], name="Support WABA", waba_id="WABA_A2", credentials="")
        db.add(second)
        db.flush()
        support, _ = number(db, ids["a"], second.id, "WA Support", "PHONE_S1")
    crossed = resolve(tx, "owner", ids["a"], {"kind": "account_group", "membership": "static", "group_id": ids["group"],
                                              "pinned": [ids["wa_1"], support]})
    assert read_ids(crossed) == [ids["wa_1"]], "a group's pinned list never reads another group's number"
    with tx() as db:
        totals = sources.preview(db, sources.resolve(db, db.get(Admin, 1), ids["a"], Selection.validate_python(
            {"kind": "workspace", "membership": "static", "pinned": [ids["wa_1"], ids["wa_1"]]})))["totals"]
    assert totals["accounts"] == 1


def test_a_former_manager_loses_the_workspace(hub):
    tx, ids = hub
    with tx() as db:
        db.get(HubChannel, ids["line_a"]).deleted_at = AT
        release_number(db, db.get(WhatsAppNumber, ids["wa_1"]))
        db.execute(delete(WorkspaceAccess).where(WorkspaceAccess.channel_id == ids["web"]))
    with pytest.raises(HTTPException) as missing:
        resolve(tx, "manager", ids["a"], {"kind": "workspace", "membership": "include_new"})
    assert missing.value.status_code == 404


def test_picker_options_and_rooms_offer_only_what_the_user_reads(hub, monkeypatch):
    tx, ids = hub
    monkeypatch.setattr(sources, "get_db", tx)
    actor = ["owner"]
    app = FastAPI()
    app.include_router(sources.router, prefix="/api/admin")
    app.dependency_overrides[sources.get_current_user] = lambda: actor[0]
    root = f"/api/admin/workspaces/{ids['a']}/sources"
    with TestClient(app) as api:
        response = api.get(f"{root}/options")
        assert response.status_code == 200 and response.headers["cache-control"] == "private, no-store"
        assert response.json() == {
            "accounts": [{"channel_id": ids["line_a"], "channel_type": "line", "name": "OA A", "group_id": None},
                         {"channel_id": ids["web"], "channel_type": "web_chat", "name": "Shop Web", "group_id": None},
                         {"channel_id": ids["wa_1"], "channel_type": "whatsapp", "name": "WA 1", "group_id": ids["group"]}],
            "groups": [{"id": ids["group"], "name": "Sales WABA"}],
        }
        line_rooms = api.get(f"{root}/accounts/{ids['line_a']}/rooms").json()
        assert line_rooms == {"items": [{"id": room, "name": f"OA A room {index}", "kind": "user"}
                                        for index, room in enumerate(ids["line_a_rooms"])], "next_after": None}
        assert api.get(f"{root}/accounts/{ids['wa_1']}/rooms").json()["items"] == [
            {"id": ids["wa_1_room"], "name": "Wan", "kind": None}]
        assert api.get(f"{root}/accounts/{ids['web']}/rooms").json()["items"] == [
            {"id": ids["conversation"], "name": None, "kind": None}], "a Web Chat visitor identifier is never shown"
        assert api.get(f"{root}/accounts/{ids['line_b']}/rooms").status_code == 404, "another Workspace's account"

        actor[0] = "manager"
        assert [item["channel_id"] for item in api.get(f"{root}/options").json()["accounts"]] == [ids["line_a"], ids["wa_1"]]
        assert api.get(f"{root}/accounts/{ids['web']}/rooms").status_code == 404, "an operator cannot pick Web Chat rooms"
        with tx() as db:
            db.execute(delete(WorkspaceAccess).where(WorkspaceAccess.channel_id == ids["wa_1"], WorkspaceAccess.user_id == 2))
        assert api.get(f"{root}/options").json() == {
            "accounts": [{"channel_id": ids["line_a"], "channel_type": "line", "name": "OA A", "group_id": None}],
            "groups": [],
        }, "a group with no readable number is never offered"
        assert api.get(f"{root}/accounts/{ids['wa_1']}/rooms").status_code == 404

        actor[0] = "outsider"
        assert api.get(f"{root}/options").status_code == 404
        assert api.get(f"{root}/accounts/{ids['line_a']}/rooms").status_code == 404


def test_picker_rooms_are_paged_by_id(hub, monkeypatch):
    tx, ids = hub
    monkeypatch.setattr(sources, "get_db", tx)
    with tx() as db:
        many, rooms = line(db, ids["a"], "Busy OA", rooms=101, messages=0)
    app = FastAPI()
    app.include_router(sources.router, prefix="/api/admin")
    app.dependency_overrides[sources.get_current_user] = lambda: "owner"
    url = f"/api/admin/workspaces/{ids['a']}/sources/accounts/{many}/rooms"
    with TestClient(app) as api:
        first = api.get(url).json()
        assert [item["id"] for item in first["items"]] == rooms[:100] and first["next_after"] == rooms[99]
        second = api.get(url, params={"after": first["next_after"]}).json()
        assert [item["id"] for item in second["items"]] == rooms[100:] and second["next_after"] is None
