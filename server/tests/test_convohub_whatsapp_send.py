"""P2.3.2 WhatsApp sending: policy gate, request_id replay, fake Meta outcomes and early status callbacks."""
import hashlib
import hmac
import json
import os
import time
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from app import convohub_whatsapp as wa, convohub_whatsapp_send as send, omnichannel_ledger as ledger
from app.convohub_registry import WorkspaceAccess
from app.omnichannel_consent import record_consent
from test_convohub_whatsapp import SECRET, TOKEN, connect, count, hub, post  # noqa: F401  hub is a fixture

CUSTOMER = "15551110000"


class FakeMeta:
    def __init__(self, respond=None):
        self.requests: list[httpx.Request] = []
        self.respond = respond or (lambda request: httpx.Response(200, json={
            "messaging_product": "whatsapp", "contacts": [{"input": CUSTOMER, "wa_id": CUSTOMER}],
            "messages": [{"id": f"wamid.OUT{len(self.requests)}"}]}))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.respond(request)


@pytest.fixture
def sender(hub, monkeypatch):
    api, actor, get_db = hub
    monkeypatch.setattr(send, "get_db", get_db)
    api.app.include_router(send.router, prefix="/api/admin")
    meta = FakeMeta()
    original = send.post_message
    monkeypatch.setattr(send, "post_message", lambda *args: original(*args, transport=httpx.MockTransport(meta)))
    account = connect(api)
    return api, actor, get_db, account, meta


def inbound(api, account, wamid, *, ago=0, phone="PHONE_TEST_A"):
    message = {"from": CUSTOMER, "id": wamid, "timestamp": str(int(time.time()) - ago), "type": "text",
               "text": {"body": "hello"}}
    payload = {"object": "whatsapp_business_account", "entry": [{"id": "WABA_TEST_1", "changes": [{
        "field": "messages", "value": {"messaging_product": "whatsapp",
                                       "metadata": {"display_phone_number": "15550000000", "phone_number_id": phone},
                                       "messages": [message]}}]}]}
    assert post(api, account, payload).json()["messages"] == 1


def thread_id(get_db, phone="PHONE_TEST_A"):
    with get_db() as db:
        return db.scalar(select(wa.WhatsAppThread.id).join(wa.WhatsAppNumber, wa.WhatsAppNumber.channel_id ==
                                                          wa.WhatsAppThread.channel_id)
                         .where(wa.WhatsAppNumber.phone_number_id == phone))


def send_to(api, thread, **body):
    return api.post(f"/api/admin/workspaces/1/whatsapp/threads/{thread}/messages",
                    json={"request_id": str(uuid4())} | body)


def outbound(get_db):
    with get_db() as db:
        return db.scalars(select(wa.WhatsAppMessage).where(wa.WhatsAppMessage.role == "assistant")
                          .order_by(wa.WhatsAppMessage.id)).all()


def test_text_inside_the_window_is_sent_once_per_request_id(sender):
    api, _, get_db, account, meta = sender
    inbound(api, account, "wamid.IN1", ago=60)
    thread = thread_id(get_db)
    request_id = str(uuid4())
    sent = send_to(api, thread, request_id=request_id, text="ได้รับคำสั่งซื้อแล้วค่ะ")
    assert sent.status_code == 200, sent.text
    assert (sent.json()["status"], sent.json()["wamid"]) == ("accepted", "wamid.OUT1")
    request = meta.requests[0]
    assert (request.url.path, request.headers["Authorization"]) == ("/v27.0/PHONE_TEST_A/messages", f"Bearer {TOKEN}")
    assert json.loads(request.content) == {"messaging_product": "whatsapp", "recipient_type": "individual",
                                           "to": CUSTOMER, "type": "text",
                                           "text": {"preview_url": False, "body": "ได้รับคำสั่งซื้อแล้วค่ะ"}}

    replay = send_to(api, thread, request_id=request_id, text="ได้รับคำสั่งซื้อแล้วค่ะ")
    assert (replay.status_code, replay.json()) == (200, sent.json())
    assert len(meta.requests) == 1, "a retried request must not reach Meta again"
    assert send_to(api, thread, request_id=request_id, text="different").status_code == 409

    with get_db() as db:
        ledger.sync(db)
        assert ledger.reconcile(db)["match"] is True
        event = db.scalar(select(ledger.ConversationEventRecord).where(
            ledger.ConversationEventRecord.provider_event_id == "wamid.OUT1"))
    assert (event.sender_type, event.operator_id, event.delivery_status) == ("operator", 1, "accepted")


def test_policy_refusals_never_reach_meta(sender):
    api, actor, get_db, account, meta = sender
    inbound(api, account, "wamid.OLD", ago=25 * 3600)
    thread = thread_id(get_db)
    closed = send_to(api, thread, text="hello again")
    assert closed.status_code == 422
    assert closed.json()["detail"] == {"reasons": ["window_closed"], "alternatives": ["send_template", "wait_for_customer"]}
    with get_db() as db:
        db.add(wa.WhatsAppMessage(channel_id=account["numbers"][0]["channel_id"], thread_id=thread, role="assistant",
                                  wamid="wamid.TEMPLATE", message_type="template", text="[template order_update]",
                                  status="delivered", occurred_at=wa.now(), received_at=wa.now()))
    assert send_to(api, thread, text="hello again").json()["detail"]["reasons"] == ["window_closed"], \
        "only a customer message opens the window, not one Servio sent"

    use = {"name": "order_update", "language": "th", "variables": ["A-1001"]}
    unknown = send_to(api, thread, template=use)
    assert unknown.json()["detail"]["reasons"] == ["template_unknown", "opt_in_required"]

    with get_db() as db:
        record_consent(db, db.get(send.HubChannel, account["numbers"][0]["channel_id"]), 1, CUSTOMER, "opted_out", "staff")
    inbound(api, account, "wamid.NEW")
    assert send_to(api, thread, text="hi").json()["detail"] == {"reasons": ["opted_out"], "alternatives": []}

    actor[0] = "other"
    assert send_to(api, thread, text="hi").status_code == 404, "another Workspace cannot see the conversation"
    assert meta.requests == []
    assert [row.wamid for row in outbound(get_db)] == ["wamid.TEMPLATE"], "a refused send stores nothing"


def test_an_approved_template_is_sent_after_a_recorded_opt_in(sender):
    api, _, get_db, account, meta = sender
    inbound(api, account, "wamid.OLD", ago=25 * 3600)
    thread = thread_id(get_db)
    templates = f"/api/admin/workspaces/1/whatsapp/accounts/{account['id']}/templates"
    saved = api.put(templates, json={"name": "order_update", "language": "th", "category": "utility",
                                     "variables": 1, "approved": True})
    assert saved.status_code == 200, saved.text
    with get_db() as db:
        record_consent(db, db.get(send.HubChannel, account["numbers"][0]["channel_id"]), 1, "+" + CUSTOMER,
                       "opted_in", "staff", note="signed form")
    use = {"name": "order_update", "language": "th", "variables": ["A-1001"]}
    sent = send_to(api, thread, template=use)
    assert sent.json()["status"] == "accepted", sent.text
    assert json.loads(meta.requests[0].content)["template"] == {
        "name": "order_update", "language": {"code": "th"},
        "components": [{"type": "body", "parameters": [{"type": "text", "text": "A-1001"}]}]}

    api.put(templates, json={"name": "order_update", "language": "th", "category": "utility",
                             "variables": 1, "approved": False})
    assert send_to(api, thread, template=use).json()["detail"]["reasons"] == ["template_not_approved"]


@pytest.mark.parametrize(("respond", "status", "code"), [
    (lambda request: httpx.Response(503), "unconfirmed", None),
    (lambda request: (_ for _ in ()).throw(httpx.ReadTimeout("slow", request=request)), "unconfirmed", None),
    (lambda request: httpx.Response(200, json={"messages": []}), "unconfirmed", None),
    (lambda request: httpx.Response(400, json={"error": {"code": 131047, "message": "Re-engagement message"}}),
     "failed", 131047),
])
def test_meta_outcomes_are_recorded_without_automatic_retry(sender, respond, status, code):
    api, _, get_db, account, meta = sender
    meta.respond = respond
    inbound(api, account, "wamid.IN1")
    sent = send_to(api, thread_id(get_db), text="hello")
    assert (sent.json()["status"], sent.json()["error_code"], sent.json()["wamid"]) == (status, code, None)
    assert len(meta.requests) == 1
    assert send_to(api, thread_id(get_db), text="next").status_code == 200, "a finished attempt does not block the thread"


def test_status_callbacks_that_beat_the_send_response_are_merged(sender):
    api, _, get_db, account, meta = sender
    inbound(api, account, "wamid.IN1")

    def respond(request):
        status = {"id": "wamid.EARLY", "status": "read", "timestamp": str(int(time.time())), "recipient_id": CUSTOMER}
        raw = json.dumps({"object": "whatsapp_business_account", "entry": [{"id": "WABA_TEST_1", "changes": [{
            "field": "messages", "value": {"metadata": {"phone_number_id": "PHONE_TEST_A"}, "statuses": [status]}}]}]}).encode()
        signature = "sha256=" + hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()
        assert wa.persist_webhook(account["id"], raw, signature)["statuses"] == 1
        return httpx.Response(200, json={"messages": [{"id": "wamid.EARLY"}]})

    meta.respond = respond
    sent = send_to(api, thread_id(get_db), text="hello")
    assert (sent.json()["status"], sent.json()["wamid"]) == ("read", "wamid.EARLY")


def test_disconnected_numbers_and_sends_in_flight_are_refused(sender):
    api, _, get_db, account, meta = sender
    inbound(api, account, "wamid.IN1")
    thread = thread_id(get_db)
    with get_db() as db:
        db.add(wa.WhatsAppMessage(channel_id=account["numbers"][0]["channel_id"], thread_id=thread, role="assistant",
                                  message_type="text", text="pending", status="sending",
                                  occurred_at=wa.now(), received_at=wa.now()))
    assert send_to(api, thread, text="hello").status_code == 409

    api.delete(f"/api/admin/workspaces/1/whatsapp/accounts/{account['id']}/numbers/{account['numbers'][0]['channel_id']}")
    assert send_to(api, thread, text="hello").status_code == 404
    assert meta.requests == []


def test_a_reservation_that_never_finished_is_unconfirmed_for_every_reader(sender):
    api, _, get_db, account, _ = sender
    inbound(api, account, "wamid.IN1")
    with get_db() as db:
        db.add(wa.WhatsAppMessage(channel_id=account["numbers"][0]["channel_id"], thread_id=thread_id(get_db),
                                  request_id=str(uuid4()), role="assistant", message_type="text", text="lost",
                                  status="sending", occurred_at=wa.now() - wa.SEND_WINDOW, received_at=wa.now()))
    with get_db() as db:
        ledger.sync(db)
        statuses = db.scalars(select(ledger.ConversationEventRecord.delivery_status).where(
            ledger.ConversationEventRecord.sender_type != "customer")).all()
    assert statuses == ["unconfirmed"], "the ledger must not report a crashed send as still sending"
    assert send_to(api, thread_id(get_db), text="next").status_code == 200


def test_templates_are_readable_by_senders_and_writable_by_the_owner(sender):
    api, actor, get_db, account, _ = sender
    templates = f"/api/admin/workspaces/1/whatsapp/accounts/{account['id']}/templates"
    draft = {"name": "order_update", "language": "th", "category": "utility", "variables": 1, "approved": True}
    assert api.put(templates, json=draft).status_code == 200
    actor[0] = "other"
    assert api.get(templates).status_code == 404
    with get_db() as db:
        db.add(WorkspaceAccess(channel_id=account["numbers"][0]["channel_id"], user_id=2, role="operator"))
    assert [row["name"] for row in api.get(templates).json()] == ["order_update"]
    assert api.put(templates, json=draft | {"approved": False}).status_code == 404


postgres_only = pytest.mark.skipif(not os.getenv("CONVOHUB_TEST_DATABASE_URL"), reason="row locking needs PostgreSQL")


@postgres_only
def test_a_status_committed_while_finish_waits_is_not_lost(sender):
    from concurrent.futures import ThreadPoolExecutor
    api, _, get_db, account, _ = sender
    inbound(api, account, "wamid.IN1")
    channel = account["numbers"][0]["channel_id"]
    with get_db() as db:
        row = wa.WhatsAppMessage(channel_id=channel, thread_id=thread_id(get_db), request_id=str(uuid4()),
                                 role="assistant", message_type="text", text="hi", status="sending",
                                 occurred_at=wa.now(), received_at=wa.now())
        db.add(row)
    pool = ThreadPoolExecutor(1)
    with get_db() as webhook:
        webhook.get(wa.WhatsAppAccount, account["id"], with_for_update=True)
        webhook.add(wa.WhatsAppStatusEvent(channel_id=channel, wamid="wamid.RACE", status="delivered",
                                           occurred_at=wa.now(), received_at=wa.now()))
        webhook.flush()
        finished = pool.submit(send.finish, row.id, "accepted", "wamid.RACE", None)
        time.sleep(0.5)
    assert finished.result(timeout=10)["status"] == "delivered"
    pool.shutdown()


@postgres_only
def test_one_request_id_on_two_threads_at_once_gives_one_send_and_one_conflict(sender):
    from concurrent.futures import ThreadPoolExecutor
    api, _, get_db, account, meta = sender
    inbound(api, account, "wamid.IN1")
    first = thread_id(get_db)
    payload = {"object": "whatsapp_business_account", "entry": [{"id": "WABA_TEST_1", "changes": [{
        "field": "messages", "value": {"metadata": {"phone_number_id": "PHONE_TEST_A"},
                                       "messages": [{"from": "15552220000", "id": "wamid.IN2", "type": "text",
                                                     "timestamp": str(int(time.time())), "text": {"body": "hi"}}]}}]}]}
    post(api, account, payload)
    with get_db() as db:
        second = db.scalar(select(wa.WhatsAppThread.id).where(wa.WhatsAppThread.wa_id == "15552220000"))
    request_id = str(uuid4())
    pool = ThreadPoolExecutor(2)
    with get_db() as db:
        db.get(wa.WhatsAppNumber, account["numbers"][0]["channel_id"], with_for_update=True)
        futures = [pool.submit(send_to, api, thread, request_id=request_id, text="hello") for thread in (first, second)]
        time.sleep(0.5)
    codes = sorted(future.result(timeout=10).status_code for future in futures)
    pool.shutdown()
    assert codes == [200, 409] and len(meta.requests) == 1
