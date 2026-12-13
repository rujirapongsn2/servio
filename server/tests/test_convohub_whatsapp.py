"""P2.2 WhatsApp Business Platform: accounts, numbers, credential rotation and webhook intake (T05 subset)."""
from contextlib import contextmanager
from datetime import datetime
import hashlib
import hmac
import json
import os
from pathlib import Path
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app import convohub_registry as registry, convohub_whatsapp as wa, omnichannel_ledger as ledger
from app.convohub_registry import RegistryBase, Workspace
from app.orm_models import Admin, ApiKey, Conversation, ConversationMessage, TeamAgent, TeamUserMembership

SECRET = "app-secret-0123456789"
NEW_SECRET = "app-secret-rotated-9876543210"
TOKEN = "access-token-0123456789"
VERIFY = "verify-token-0123456789"
FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "whatsapp_cloud_two_numbers.json").read_text())


@pytest.fixture
def hub(monkeypatch):
    monkeypatch.setenv("JWT_SECRET_KEY", "temporary-whatsapp-test-key")
    postgres = os.getenv("CONVOHUB_TEST_DATABASE_URL")
    schema = "whatsapp_test_" + uuid4().hex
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
    with Session(engine) as db, db.begin():
        db.add_all([Admin(id=1, username="owner", password_hash="unused"),
                    Admin(id=2, username="other", password_hash="unused")])
        db.flush()
        db.add_all([Workspace(id=1, name="Shop A", owner_id=1), Workspace(id=2, name="Shop B", owner_id=2)])

    @contextmanager
    def get_db():
        with Session(engine, expire_on_commit=False) as db, db.begin():
            yield db

    actor = ["owner"]
    monkeypatch.setattr(wa, "get_db", get_db)
    monkeypatch.setattr(registry, "get_db", get_db)
    app = FastAPI()
    app.include_router(wa.router, prefix="/api/admin")
    app.include_router(registry.router, prefix="/api/admin")
    app.include_router(wa.public_router, prefix="/api/public")
    app.dependency_overrides[wa.get_current_user] = lambda: actor[0]
    try:
        with TestClient(app) as client:
            yield client, actor, get_db
    finally:
        engine.dispose()
        if base:
            with base.begin() as connection:
                connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
            base.dispose()


def connect(api, workspace=1, waba="WABA_TEST_1", secret=SECRET, numbers=("PHONE_TEST_A", "PHONE_TEST_B")):
    created = api.post(f"/api/admin/workspaces/{workspace}/whatsapp/accounts", json={
        "name": "Sales WhatsApp", "waba_id": waba, "app_secret": secret, "access_token": TOKEN, "verify_token": VERIFY})
    assert created.status_code == 201, created.text
    account = created.json()
    for index, phone in enumerate(numbers):
        added = api.post(f"/api/admin/workspaces/{workspace}/whatsapp/accounts/{account['id']}/numbers",
                         json={"name": f"Line {index}", "phone_number_id": phone, "display_phone_number": f"+1 555 000 000{index}"})
        assert added.status_code == 201, added.text
        account = added.json()
    return account


def post(api, account, payload, secret=SECRET):
    raw = json.dumps(payload).encode()
    signature = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return api.post(account["webhook_path"], content=raw, headers={"X-Hub-Signature-256": signature})


def count(get_db, model, *where):
    with get_db() as db:
        return db.scalar(select(func.count()).select_from(model).where(*where))


def test_accounts_keep_secrets_private_and_owned_by_one_workspace(hub):
    api, actor, get_db = hub
    account = connect(api)
    body = json.dumps(account)
    assert SECRET not in body and TOKEN not in body and VERIFY not in body
    assert account["webhook_path"] == f"/api/public/convohub/whatsapp/{account['id']}/webhook"
    assert [number["phone_number_id"] for number in account["numbers"]] == ["PHONE_TEST_A", "PHONE_TEST_B"]
    with get_db() as db:
        stored = db.get(wa.WhatsAppAccount, account["id"]).credentials
    assert SECRET not in stored and TOKEN not in stored

    actor[0] = "other"
    assert api.get("/api/admin/workspaces/1/whatsapp/accounts").status_code == 404
    duplicate = api.post("/api/admin/workspaces/2/whatsapp/accounts", json={
        "name": "Copy", "waba_id": "WABA_TEST_1", "app_secret": SECRET, "access_token": TOKEN, "verify_token": VERIFY})
    assert duplicate.status_code == 409
    other = connect(api, workspace=2, waba="WABA_TEST_2", numbers=())
    taken = api.post(f"/api/admin/workspaces/2/whatsapp/accounts/{other['id']}/numbers",
                     json={"name": "Stolen", "phone_number_id": "PHONE_TEST_A", "display_phone_number": "+15550000009"})
    assert taken.status_code == 409

    actor[0] = "owner"
    assert api.get("/api/admin/convohub/registry").json() == [], "legacy registry UI cannot render WhatsApp yet"
    first_number = account["numbers"][0]["channel_id"]
    assert api.delete(f"/api/admin/convohub/registry/{first_number}").status_code == 404, \
        "the registry delete path must not hard-delete a WhatsApp number"


def test_verify_handshake_checks_token_and_account(hub):
    api, _, _ = hub
    account = connect(api)
    params = {"hub.mode": "subscribe", "hub.verify_token": VERIFY, "hub.challenge": "1158201444"}
    ok = api.get(account["webhook_path"], params=params)
    assert (ok.status_code, ok.text) == (200, "1158201444")
    assert api.get(account["webhook_path"], params={**params, "hub.verify_token": "wrong-token-000000"}).status_code == 403
    assert api.get(account["webhook_path"], params={**params, "hub.mode": "unsubscribe"}).status_code == 403
    assert api.get("/api/public/convohub/whatsapp/999/webhook", params=params).status_code == 403, \
        "unknown ids answer like a wrong token, so live account ids cannot be enumerated"


def test_fixture_dedupes_per_number_and_never_regresses_status(hub):
    api, _, get_db = hub
    account = connect(api)
    a, b = (number["channel_id"] for number in account["numbers"])
    with get_db() as db:
        thread = wa.WhatsAppThread(channel_id=a, wa_id="15551110000")
        db.add(thread)
        db.flush()
        db.add(wa.WhatsAppMessage(channel_id=a, thread_id=thread.id, wamid="wamid.OUT1", role="assistant",
                                  message_type="text", text="ok", status="sending",
                                  occurred_at=datetime(2025, 12, 13), received_at=datetime(2025, 12, 13)))

    first = post(api, account, FIXTURE)
    assert first.status_code == 200, first.text
    assert {key: value for key, value in first.json().items() if value} == {
        "messages": 2, "duplicate_messages": 1, "statuses": 5}
    replay = post(api, account, FIXTURE).json()
    assert {key: value for key, value in replay.items() if value} == {"duplicate_messages": 3, "duplicate_statuses": 5}

    with get_db() as db:
        inbound = {(row.channel_id, row.wamid): row for row in db.scalars(select(wa.WhatsAppMessage).where(
            wa.WhatsAppMessage.role == "user"))}
        outbound = db.scalar(select(wa.WhatsAppMessage).where(wa.WhatsAppMessage.wamid == "wamid.OUT1"))
        failed = db.scalar(select(wa.WhatsAppStatusEvent).where(wa.WhatsAppStatusEvent.status == "failed"))
        thread = db.scalar(select(wa.WhatsAppThread).where(wa.WhatsAppThread.channel_id == b))
    assert set(inbound) == {(a, "wamid.SAME"), (b, "wamid.SAME")}, "the same wamid on two numbers is two events"
    assert (inbound[(a, "wamid.SAME")].text, inbound[(a, "wamid.SAME")].occurred_at) == (
        "สั่งซื้อ 2 ชิ้น", datetime(2025, 12, 13, 0, 0))
    image = inbound[(b, "wamid.SAME")]
    assert (image.message_type, image.text, image.media) == (
        "image", "[image]", {"id": "MEDIA_TEST_1", "mime_type": "image/jpeg"})
    assert outbound.status == "read", "read arrived first; later sent and delivered must not move it back"
    assert (failed.wamid, failed.error_code) == ("wamid.OUT2", 131047)
    assert thread.display_name == "Test Customer"


def test_unsigned_unknown_and_cross_account_events_are_rejected(hub):
    api, actor, get_db = hub
    account = connect(api)
    raw = json.dumps(FIXTURE).encode()
    for header in ({}, {"X-Hub-Signature-256": "sha256=" + "0" * 64}, {"X-Hub-Signature-256": "sha1=abc"}):
        assert api.post(account["webhook_path"], content=raw, headers=header).status_code == 401
    assert post(api, account, FIXTURE, secret="attacker-secret-000000").status_code == 401
    assert count(get_db, wa.WhatsAppMessage) == 0

    stranger = {**FIXTURE, "entry": [{**FIXTURE["entry"][0], "id": "WABA_UNKNOWN"}]}
    assert {k: v for k, v in post(api, account, stranger).json().items() if v} == {"unknown_account": 1}

    actor[0] = "other"
    connect(api, workspace=2, waba="WABA_TEST_2", numbers=("PHONE_TEST_C",))
    entry = FIXTURE["entry"][0]
    foreign = {"id": "WABA_TEST_1", "changes": [{**entry["changes"][0], "value": {
        **entry["changes"][0]["value"], "metadata": {"display_phone_number": "1", "phone_number_id": "PHONE_TEST_C"}}}]}
    result = post(api, account, {**FIXTURE, "entry": [foreign]}).json()
    assert {k: v for k, v in result.items() if v} == {"unknown_number": 1}, "another Workspace's number is unknown here"
    assert count(get_db, wa.WhatsAppMessage) == 0
    assert post(api, account, {"object": "page", "entry": []}).status_code == 400


def test_secret_rotation_overlaps_then_revokes(hub):
    api, _, get_db = hub
    account = connect(api, numbers=("PHONE_TEST_A",))
    path = f"/api/admin/workspaces/1/whatsapp/accounts/{account['id']}"
    stale = api.put(f"{path}/credentials", json={"credential_version": 9, "app_secret": NEW_SECRET})
    assert stale.status_code == 409
    rotated = api.put(f"{path}/credentials", json={"credential_version": 1, "app_secret": NEW_SECRET,
                                                    "access_token": "access-token-rotated-000000"})
    assert rotated.status_code == 200, rotated.text
    assert (rotated.json()["credential_version"], rotated.json()["has_previous_secret"]) == (2, True)
    ping = {"object": "whatsapp_business_account", "entry": []}
    assert post(api, account, ping, secret=SECRET).status_code == 200, "in-flight retries signed with the old secret"
    assert post(api, account, ping, secret=NEW_SECRET).status_code == 200

    assert api.delete(f"{path}/previous-secret", params={"credential_version": 1}).status_code == 409
    revoked = api.delete(f"{path}/previous-secret", params={"credential_version": 2})
    assert (revoked.status_code, revoked.json()["has_previous_secret"]) == (200, False)
    assert post(api, account, ping, secret=SECRET).status_code == 401
    assert post(api, account, ping, secret=NEW_SECRET).status_code == 200
    with get_db() as db:
        assert wa.unseal(db.get(wa.WhatsAppAccount, account["id"]))["access_token"] == "access-token-rotated-000000"


def test_disconnect_revokes_intake_releases_ids_and_keeps_history(hub):
    api, _, get_db = hub
    account = connect(api)
    post(api, account, FIXTURE)
    assert api.delete(f"/api/admin/workspaces/1/whatsapp/accounts/{account['id']}").status_code == 204
    assert post(api, account, FIXTURE).status_code == 404
    assert api.get(account["webhook_path"], params={"hub.mode": "subscribe", "hub.verify_token": VERIFY,
                                                    "hub.challenge": "1"}).status_code == 403
    assert api.get("/api/admin/workspaces/1/whatsapp/accounts").json() == []
    assert count(get_db, wa.WhatsAppMessage) == 2
    again = connect(api)
    assert again["id"] != account["id"]


def test_whatsapp_events_join_the_ledger_and_reconcile(hub):
    api, _, get_db = hub
    account = connect(api)
    post(api, account, FIXTURE)
    with get_db() as db:
        ledger.sync(db)
        report = ledger.reconcile(db)
        events = db.scalars(select(ledger.ConversationEventRecord).order_by(ledger.ConversationEventRecord.id)).all()
    assert report["match"] is True, report
    assert [(event.channel_type, event.provider_event_id, event.customer_ref, event.message_type) for event in events] == [
        ("whatsapp", "wamid.SAME", "15551110000", "text"), ("whatsapp", "wamid.SAME", "15551110000", "image")]
    assert len({event.channel_id for event in events}) == 2
    assert [channel["convosight"] for channel in report["channels"]] == [{"incoming": 1, "human": 0, "ai": 0}] * 2

    number = account["numbers"][1]["channel_id"]
    api.delete(f"/api/admin/workspaces/1/whatsapp/accounts/{account['id']}/numbers/{number}")
    with get_db() as db:
        assert ledger.reconcile(db)["orphaned_ledger_rows"] == 1
        ledger.sync(db)
        after = ledger.reconcile(db)
    assert (after["match"], after["unscoped"]["whatsapp_messages"]) == (True, 1)


@pytest.mark.skipif(not os.getenv("CONVOHUB_TEST_DATABASE_URL"), reason="row locking needs PostgreSQL")
def test_concurrent_redeliveries_store_each_event_once(hub):
    from concurrent.futures import ThreadPoolExecutor
    api, _, get_db = hub
    account = connect(api)
    with ThreadPoolExecutor(8) as pool:
        codes = list(pool.map(lambda _: post(api, account, FIXTURE).status_code, range(8)))
    assert codes == [200] * 8
    assert (count(get_db, wa.WhatsAppMessage), count(get_db, wa.WhatsAppStatusEvent), count(get_db, wa.WhatsAppThread)) == (2, 5, 2)


def test_a_rotated_server_key_leaves_accounts_visible_and_disconnectable(hub, monkeypatch):
    api, _, _ = hub
    account = connect(api, numbers=("PHONE_TEST_A",))
    monkeypatch.setenv("JWT_SECRET_KEY", "a-different-server-key")
    listed = api.get("/api/admin/workspaces/1/whatsapp/accounts")
    assert listed.status_code == 200, listed.text
    assert [(item["id"], item["credentials_available"]) for item in listed.json()] == [(account["id"], False)]
    assert post(api, account, {"object": "whatsapp_business_account", "entry": []}).status_code == 503
    assert api.delete(f"/api/admin/workspaces/1/whatsapp/accounts/{account['id']}").status_code == 204


def test_location_and_reply_messages_keep_their_content(hub):
    api, _, get_db = hub
    account = connect(api, numbers=("PHONE_TEST_A",))

    def message(wamid, kind, body):
        return {"from": "15551110000", "id": wamid, "timestamp": "1765584000", "type": kind, kind: body}

    payload = {"object": "whatsapp_business_account", "entry": [{"id": "WABA_TEST_1", "changes": [{
        "field": "messages", "value": {"messaging_product": "whatsapp",
                                       "metadata": {"display_phone_number": "15550000000", "phone_number_id": "PHONE_TEST_A"},
                                       "messages": [
            message("wamid.LOC", "location", {"latitude": 13.7563, "longitude": 100.5018, "name": "Shop", "address": "Bangkok"}),
            message("wamid.BTN", "button", {"text": "Track order", "payload": "TRACK"}),
            message("wamid.LIST", "interactive", {"type": "list_reply", "list_reply": {"id": "size_m", "title": "Size M"}}),
            message("wamid.BAD", "location", {"latitude": 999, "longitude": "east"}),
        ]}}]}]}
    assert post(api, account, payload).json()["messages"] == 4
    with get_db() as db:
        stored = {row.wamid: (row.message_type, row.text, row.details) for row in db.scalars(select(wa.WhatsAppMessage))}
    assert stored == {
        "wamid.LOC": ("location", "Shop · Bangkok",
                      {"latitude": 13.7563, "longitude": 100.5018, "name": "Shop", "address": "Bangkok"}),
        "wamid.BTN": ("unsupported", "Track order", {"text": "Track order", "payload": "TRACK"}),
        "wamid.LIST": ("unsupported", "Size M", {"type": "list_reply", "id": "size_m", "title": "Size M"}),
        "wamid.BAD": ("location", "[location]", None),
    }


@pytest.mark.skipif(not os.getenv("CONVOHUB_TEST_DATABASE_URL"), reason="row locking needs PostgreSQL")
def test_unsigned_requests_are_rejected_without_waiting_for_the_account_lock(hub):
    from concurrent.futures import ThreadPoolExecutor
    api, _, get_db = hub
    account = connect(api, numbers=("PHONE_TEST_A",))
    raw = json.dumps(FIXTURE).encode()
    pool = ThreadPoolExecutor(1)
    with get_db() as db:
        db.get(wa.WhatsAppAccount, account["id"], with_for_update=True)
        rejected = pool.submit(api.post, account["webhook_path"], content=raw,
                               headers={"X-Hub-Signature-256": "sha256=" + "0" * 64})
        try:
            status = rejected.result(timeout=10).status_code
        except TimeoutError:
            status = "blocked behind the account lock"
    pool.shutdown()
    assert status == 401
