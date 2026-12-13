"""P2.4.1 WhatsApp conversations for staff: queue, history, takeover, read markers and reply ownership."""
import time
from uuid import uuid4

from sqlalchemy import select

from app import convohub_whatsapp as wa, convohub_whatsapp_send as send
from app.convohub_registry import WorkspaceAccess
from app.orm_models import Admin
from test_convohub_whatsapp_send import (  # noqa: F401  hub and sender are fixtures
    CUSTOMER, hub, inbound, outbound, postgres_only, send_file, sender, take_over, thread_id,
)

ROOT = "/api/admin/workspaces/1/whatsapp"


def queue_of(api, account, index=0):
    response = api.get(f"{ROOT}/channels/{account['numbers'][index]['channel_id']}/conversations")
    assert response.status_code == 200, response.text
    return response.json()


def reply(api, thread, text="hello"):
    return api.post(f"{ROOT}/threads/{thread}/messages", json={"request_id": str(uuid4()), "text": text})


def grant(get_db, account, user_id, role):
    with get_db() as db:
        if db.get(Admin, user_id) is None:
            db.add(Admin(id=user_id, username=f"user{user_id}", password_hash="unused"))
            db.flush()
        db.add(WorkspaceAccess(channel_id=account["numbers"][0]["channel_id"], user_id=user_id, role=role))


def test_queue_and_history_use_the_inbox_shapes_and_stay_on_their_number(sender):
    api, _, get_db, account, _ = sender
    inbound(api, account, "wamid.IN1", ago=120)
    inbound(api, account, "wamid.IN2", ago=60)
    inbound(api, account, "wamid.B1", phone="PHONE_TEST_B")
    room, = queue_of(api, account)["items"]
    assert room == {"id": thread_id(get_db), "mode": "MANUAL", "operator": None, "last_message": "hello",
                    "last_at": room["last_at"], "title": f"+{CUSTOMER}", "source_kind": "user",
                    "waiting_count": 2, "unread_count": 2}
    assert [row["id"] for row in queue_of(api, account, 1)["items"]] == [thread_id(get_db, "PHONE_TEST_B")], \
        "the same customer on another number is another conversation"

    chat = api.get(f"{ROOT}/threads/{room['id']}").json()
    assert (chat["mode"], chat["operator"], chat["can_operate"], chat["can_reply"], chat["can_enable_ai"]) == (
        "MANUAL", None, True, False, False)
    assert [(m["role"], m["text"], m["delivery_status"]) for m in chat["messages"]] == [
        ("user", "hello", "received"), ("user", "hello", "received")]
    assert chat["window_closes_at"] is not None and chat["next_before"] is None
    first = chat["messages"][0]["id"]
    anchored = api.get(f"{ROOT}/threads/{room['id']}", params={"anchor": first}).json()
    assert [m["id"] for m in anchored["messages"]] == [first]
    other_room = thread_id(get_db, "PHONE_TEST_B")
    other_message = api.get(f"{ROOT}/threads/{other_room}").json()["messages"][0]["id"]
    assert api.get(f"{ROOT}/threads/{room['id']}", params={"anchor": other_message}).status_code == 404


def test_only_the_operator_who_took_over_can_reply(sender):
    api, actor, get_db, account, meta = sender
    inbound(api, account, "wamid.IN1")
    thread = thread_id(get_db)
    grant(get_db, account, 2, "operator")
    refused = reply(api, thread)
    assert (refused.status_code, refused.json()["detail"]) == (409, "Take over this conversation before replying")
    assert meta.requests == [] and outbound(get_db) == []

    assert take_over(api, thread).json() == {"mode": "MANUAL"}
    assert api.get(f"{ROOT}/threads/{thread}").json()["can_reply"] is True
    with get_db() as db:
        db.add(wa.WhatsAppMessage(channel_id=account["numbers"][0]["channel_id"], thread_id=thread, role="assistant",
                                  wamid="wamid.FAILED", sender_id=1, message_type="text", text="lost",
                                  status="failed", occurred_at=wa.now(), received_at=wa.now()))
    assert queue_of(api, account)["items"][0]["waiting_count"] == 1, "a failed reply leaves the customer waiting"
    actor[0] = "other"
    assert take_over(api, thread).status_code == 409, "a conversation has one responding operator"
    assert api.delete(f"{ROOT}/threads/{thread}/operator").status_code == 409
    assert reply(api, thread).status_code == 409
    assert api.get(f"{ROOT}/threads/{thread}").json()["operator"] == "owner"

    actor[0] = "owner"
    assert reply(api, thread).json()["status"] == "accepted"
    assert queue_of(api, account)["items"][0]["waiting_count"] == 0, "an accepted reply answers the customer"
    assert api.delete(f"{ROOT}/threads/{thread}/operator").json() == {"mode": "MANUAL"}
    assert reply(api, thread).status_code == 409, "releasing gives up the right to reply"
    actor[0] = "other"
    assert take_over(api, thread).status_code == 200
    assert reply(api, thread).json()["status"] == "accepted"
    assert [row.sender_id for row in outbound(get_db)] == [1, 1, 2]
    assert [m["sender"] for m in api.get(f"{ROOT}/threads/{thread}").json()["messages"][2:]] == ["owner", "other"]


def test_takeover_waits_for_a_send_in_flight_and_ai_mode_is_unavailable(sender):
    api, _, get_db, account, _ = sender
    inbound(api, account, "wamid.IN1")
    thread = thread_id(get_db)
    assert api.put(f"{ROOT}/threads/{thread}/mode", json={"mode": "AI"}).status_code == 409
    with get_db() as db:
        assert db.get(wa.WhatsAppThread, thread).operator_id is None, "asking for AI does not take the room"
    assert take_over(api, thread).status_code == 200
    with get_db() as db:
        db.add(wa.WhatsAppMessage(channel_id=account["numbers"][0]["channel_id"], thread_id=thread, role="assistant",
                                  request_id=str(uuid4()), sender_id=1, message_type="text", text="in flight",
                                  status="sending", occurred_at=wa.now(), received_at=wa.now()))
    assert api.delete(f"{ROOT}/threads/{thread}/operator").status_code == 409, \
        "the room cannot change hands while a reply may still go out"


def test_viewers_read_but_cannot_operate_and_lost_access_frees_the_room(sender, monkeypatch):
    api, actor, get_db, account, _ = sender
    inbound(api, account, "wamid.IN1")
    thread = thread_id(get_db)
    grant(get_db, account, 2, "operator")
    grant(get_db, account, 3, "viewer")
    actor[0] = "user3"
    chat = api.get(f"{ROOT}/threads/{thread}").json()
    assert (chat["can_operate"], chat["can_reply"]) == (False, False)
    assert take_over(api, thread).status_code == 403
    with monkeypatch.context() as patch:
        patch.setattr(send.hashlib, "sha256", lambda data: (_ for _ in ()).throw(AssertionError("file was hashed")))
        assert send_file(api, thread, b"png").status_code == 409, "an upload without the room is refused before it is read"

    actor[0] = "other"
    assert take_over(api, thread).status_code == 200
    with get_db() as db:
        db.delete(db.get(WorkspaceAccess, (account["numbers"][0]["channel_id"], 2)))
    actor[0] = "owner"
    assert queue_of(api, account)["items"][0]["operator"] is None, "an operator without access holds nothing"
    assert take_over(api, thread).status_code == 200

    actor[0] = "user3"
    assert api.get(f"{ROOT}/threads/{thread}").json()["operator"] == "owner"


def test_read_markers_are_per_person_and_per_conversation(sender):
    api, actor, get_db, account, _ = sender
    inbound(api, account, "wamid.IN1")
    inbound(api, account, "wamid.B1", phone="PHONE_TEST_B")
    thread, other = thread_id(get_db), thread_id(get_db, "PHONE_TEST_B")
    grant(get_db, account, 2, "operator")
    latest = api.get(f"{ROOT}/threads/{thread}").json()["messages"][-1]["id"]
    elsewhere = api.get(f"{ROOT}/threads/{other}").json()["messages"][-1]["id"]
    read = f"{ROOT}/threads/{thread}/read"
    assert api.put(read, json={"message_id": elsewhere}).status_code == 404
    assert api.put(read, json={"message_id": latest}).json() == {"status": "saved"}
    assert queue_of(api, account)["items"][0]["unread_count"] == 0
    actor[0] = "other"
    assert queue_of(api, account)["items"][0]["unread_count"] == 1, "reading is recorded per person"


def test_another_workspace_sees_no_whatsapp_conversations(sender):
    api, actor, get_db, account, _ = sender
    inbound(api, account, "wamid.IN1")
    thread = thread_id(get_db)
    channel = account["numbers"][0]["channel_id"]
    assert api.get(f"/api/admin/workspaces/2/whatsapp/channels/{channel}/conversations").status_code == 404, \
        "a number is only listed under its own Workspace"
    actor[0] = "other"
    assert api.get(f"{ROOT}/channels/{channel}/conversations").status_code == 404
    assert api.get(f"/api/admin/workspaces/2/whatsapp/channels/{channel}/conversations").status_code == 404
    for response in (api.get(f"{ROOT}/threads/{thread}"), take_over(api, thread),
                     api.put(f"{ROOT}/threads/{thread}/read", json={"message_id": 1})):
        assert response.status_code == 404
    with get_db() as db:
        assert db.scalar(select(wa.WhatsAppThread.operator_id).where(wa.WhatsAppThread.id == thread)) is None


@postgres_only
def test_a_request_waiting_for_the_number_lock_sees_who_took_the_room(sender):
    from concurrent.futures import ThreadPoolExecutor
    api, _, get_db, account, meta = sender
    inbound(api, account, "wamid.IN1")
    thread = thread_id(get_db)
    grant(get_db, account, 2, "operator")
    channel = account["numbers"][0]["channel_id"]
    pool = ThreadPoolExecutor(1)

    def taken_by_other_while(request):
        with get_db() as db:
            db.get(wa.WhatsAppNumber, channel, with_for_update=True)
            future = pool.submit(request)
            time.sleep(0.5)
            db.get(wa.WhatsAppThread, thread).operator_id = 2
        return future.result(timeout=10)

    assert taken_by_other_while(lambda: take_over(api, thread)).status_code == 409, \
        "a takeover that waited for the lock must not replace the new holder"
    with get_db() as db:
        db.get(wa.WhatsAppThread, thread).operator_id = 1
    assert taken_by_other_while(lambda: reply(api, thread)).status_code == 409, \
        "a reply that waited for the lock must not go out after the room changed hands"
    pool.shutdown()
    assert meta.requests == []


def test_each_person_lists_only_the_numbers_they_can_open(sender):
    api, actor, get_db, account, _ = sender
    channels = [number["channel_id"] for number in account["numbers"]]
    listed = api.get("/api/admin/whatsapp/channels").json()
    assert [(row["channel_id"], row["role"], row["workspace_name"], row["account_name"]) for row in listed] == [
        (channels[0], "owner", "Shop A", "Sales WhatsApp"), (channels[1], "owner", "Shop A", "Sales WhatsApp")]
    assert listed[0]["display_phone_number"] == account["numbers"][0]["display_phone_number"]
    assert {row["account_id"] for row in listed} == {account["id"]}, "the inbox needs the account to list its templates"
    templates = api.get(f"{ROOT}/accounts/{listed[0]['account_id']}/templates")
    assert templates.status_code == 200
    actor[0] = "other"
    assert api.get("/api/admin/whatsapp/channels").json() == []
    grant(get_db, account, 2, "operator")
    assert [(row["channel_id"], row["role"]) for row in api.get("/api/admin/whatsapp/channels").json()] == [
        (channels[0], "operator")]
    actor[0] = "owner"
    assert api.delete(f"{ROOT}/accounts/{account['id']}/numbers/{channels[1]}").status_code == 204
    assert [row["channel_id"] for row in api.get("/api/admin/whatsapp/channels").json()] == [channels[0]], \
        "a removed number is not listed"
