"""P2.3.3 inbound WhatsApp media: fetched from a fake Meta into fake private storage, served by role."""
import asyncio
import hashlib
import io
import os
import time
from urllib.parse import unquote

import httpx
from PIL import Image
import pytest
from sqlalchemy import select

from app import convohub_s3 as storage, convohub_whatsapp as wa, convohub_whatsapp_media as media
from app.convohub_registry import WorkspaceAccess
from test_convohub_whatsapp import TOKEN, connect, hub, post  # noqa: F401  hub is a fixture


def picture(kind: str) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (200, 30, 30)).save(buffer, format=kind)
    return buffer.getvalue()


IMAGE = picture("PNG")
GIF = picture("GIF")
DOCUMENT = b"%PDF-1.4 invoice"


class FakeMeta:
    def __init__(self):
        self.files = {"MEDIA_IMG": (IMAGE, "image/png"), "MEDIA_DOC": (DOCUMENT, "application/pdf"),
                      "MEDIA_GIF": (GIF, "image/gif")}
        self.on_download = lambda: None
        self.declared: dict[str, int] = {}
        self.urls: dict[str, str] = {}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        media_id = request.url.path.rsplit("/", 1)[-1]
        if request.url.host == "graph.facebook.com":
            data, mime = self.files[media_id]
            body = {"id": media_id, "mime_type": mime, "sha256": hashlib.sha256(data).hexdigest(),
                    "url": self.urls.get(media_id, f"https://lookaside.example/{media_id}")}
            if media_id in self.declared:
                body["file_size"] = self.declared[media_id]
            return httpx.Response(200, json=body)
        self.on_download()
        return httpx.Response(200, content=self.files[media_id][0])


@pytest.fixture
def inbox(hub, monkeypatch):
    api, actor, get_db = hub
    monkeypatch.setattr(media, "get_db", get_db)
    api.app.include_router(media.router, prefix="/api/admin")
    if not os.getenv("CONVOHUB_TEST_DATABASE_URL"):
        # The SQLite test engine shares one connection across threads, so parallel saves would share a transaction.
        monkeypatch.setattr(media, "download_slots", asyncio.Semaphore(1))
    objects: dict[str, bytes] = {}

    def store(key, data, mime, *, limit=storage.MAX_FILE_BYTES):
        assert 0 < len(data) <= limit
        objects[key] = data

    monkeypatch.setattr(storage, "store_attachment", store)
    monkeypatch.setattr(storage, "store_photo", lambda key, data, mime: store(key, data, mime))
    monkeypatch.setattr(storage, "read_attachment", lambda key, *, limit=storage.MAX_FILE_BYTES: objects[key])
    monkeypatch.setattr(storage, "read_photo", lambda key: objects[key])
    monkeypatch.setattr(storage, "delete_photo", lambda key: objects.pop(key, None))
    meta = FakeMeta()
    original = media.fetch_media
    monkeypatch.setattr(media, "fetch_media", lambda *args: original(*args, transport=httpx.MockTransport(meta)))
    return api, actor, get_db, connect(api), meta, objects


def deliver(api, account, *items):
    messages = [{"from": "15551110000", "id": f"wamid.{kind}{index}", "timestamp": str(int(time.time())),
                 "type": kind, kind: body} for index, (kind, body) in enumerate(items)]
    payload = {"object": "whatsapp_business_account", "entry": [{"id": "WABA_TEST_1", "changes": [{
        "field": "messages", "value": {"metadata": {"phone_number_id": "PHONE_TEST_A"}, "messages": messages}}]}]}
    assert post(api, account, payload).status_code == 200


def deliver_from(api, account, customer):
    payload = {"object": "whatsapp_business_account", "entry": [{"id": "WABA_TEST_1", "changes": [{
        "field": "messages", "value": {"metadata": {"phone_number_id": "PHONE_TEST_A"}, "messages": [{
            "from": customer, "id": f"wamid.from{customer}", "timestamp": str(int(time.time())), "type": "text",
            "text": {"body": "hi"}}]}}]}]}
    assert post(api, account, payload).status_code == 200


def stored_thread(get_db, customer):
    with get_db() as db:
        return db.scalar(select(wa.WhatsAppThread.id).where(wa.WhatsAppThread.wa_id == customer))


def stored(get_db):
    with get_db() as db:
        rows = db.execute(select(wa.WhatsAppMessage.wamid, wa.WhatsAppMessage.thread_id, wa.WhatsAppMedia)
                          .join(wa.WhatsAppMedia, wa.WhatsAppMedia.message_id == wa.WhatsAppMessage.id)).all()
    return {wamid: (thread, row) for wamid, thread, row in rows}


def url(thread, message_id, suffix=""):
    return f"/api/admin/workspaces/1/whatsapp/threads/{thread}/messages/{message_id}/media{suffix}"


def test_inbound_media_is_copied_privately_and_served_by_role(inbox):
    api, actor, get_db, account, meta, objects = inbox
    deliver(api, account, ("image", {"id": "MEDIA_IMG", "mime_type": "image/png"}),
            ("document", {"id": "MEDIA_DOC", "mime_type": "application/pdf", "filename": "../invoice 12.pdf"}),
            ("sticker", {"id": "MEDIA_STK", "mime_type": "image/webp"}))
    rows = stored(get_db)
    assert {wamid: (row.status, row.size) for wamid, (_, row) in rows.items()} == {
        "wamid.image0": ("ready", len(IMAGE)), "wamid.document1": ("ready", len(DOCUMENT)),
        "wamid.sticker2": ("unsupported", None)}
    assert {request.headers["Authorization"] for request in meta.requests} == {f"Bearer {TOKEN}"}
    assert {request.url.path for request in meta.requests} == {
        "/v27.0/MEDIA_IMG", "/MEDIA_IMG", "/v27.0/MEDIA_DOC", "/MEDIA_DOC"}, "stickers are never fetched"

    thread, document = rows["wamid.document1"]
    _, image = rows["wamid.image0"]
    channel = account["numbers"][0]["channel_id"]
    with get_db() as db:
        db.add(WorkspaceAccess(channel_id=channel, user_id=2, role="viewer"))
    actor[0] = "other"
    got = api.get(url(thread, document.message_id))
    assert (got.status_code, got.content) == (200, DOCUMENT)
    assert unquote(got.headers["Content-Disposition"].split("''", 1)[1]) == "invoice 12.pdf"
    preview = api.get(url(thread, image.message_id), params={"preview": True})
    assert preview.status_code == 200 and preview.content.startswith(b"\xff\xd8\xff"), "previews are re-encoded JPEG"
    assert api.get(url(thread, document.message_id), params={"preview": True}).status_code == 404
    assert api.post(url(thread, document.message_id, "/retry")).status_code == 403, "viewers cannot retry"
    assert api.get(url(thread + 1000, document.message_id)).status_code == 404

    actor[0] = "owner"
    deliver_from(api, account, "15552220000")
    other_thread = stored_thread(get_db, "15552220000")
    assert api.get(url(other_thread, document.message_id)).status_code == 404, \
        "a message is only reachable through its own conversation"

    actor[0] = "other"

    def revoke_while_reading(key, *, limit=storage.MAX_FILE_BYTES):
        with get_db() as db:
            db.delete(db.get(WorkspaceAccess, (channel, 2)))
        return objects[key]

    storage.read_attachment = revoke_while_reading
    assert api.get(url(thread, document.message_id)).status_code == 404, "access is checked again after the read"
    assert api.get(url(thread, document.message_id)).status_code == 404
    assert len(objects) == 3


@pytest.mark.parametrize(("change", "status", "downloads"), [
    (lambda meta: meta.declared.update(MEDIA_DOC=media.limit_for("document") + 1), "unsupported", 0),
    (lambda meta: meta.files.update(MEDIA_DOC=(b"x" * (media.limit_for("document") + 1), "application/pdf")),
     "unsupported", 1),
    (lambda meta: meta.urls.update(MEDIA_DOC="http://lookaside.example/MEDIA_DOC"), "failed", 0),
])
def test_unsafe_or_oversized_downloads_are_not_stored(inbox, change, status, downloads):
    api, _, get_db, account, meta, objects = inbox
    change(meta)
    deliver(api, account, ("document", {"id": "MEDIA_DOC", "mime_type": "application/pdf"}))
    (_, row), = stored(get_db).values()
    assert (row.status, objects) == (status, {})
    assert sum(request.url.host != "graph.facebook.com" for request in meta.requests) == downloads


def test_a_checksum_mismatch_fails_and_staff_can_retry(inbox):
    api, _, get_db, account, meta, objects = inbox
    deliver(api, account, ("document", {"id": "MEDIA_DOC", "sha256": hashlib.sha256(b"other").hexdigest()}))
    (thread, row), = stored(get_db).values()
    assert (row.status, objects) == ("failed", {})
    with get_db() as db:
        message = db.get(wa.WhatsAppMessage, row.message_id)
        message.media = {"id": "MEDIA_DOC", "sha256": hashlib.sha256(DOCUMENT).hexdigest()}
    retried = api.post(url(thread, row.message_id, "/retry"))
    assert (retried.status_code, retried.json()["status"]) == (200, "pending")
    (_, row), = stored(get_db).values()
    assert row.status == "ready" and list(objects.values()) == [DOCUMENT]
    assert api.post(url(thread, row.message_id, "/retry")).status_code == 409


def test_a_save_that_never_ran_can_be_retried(inbox, monkeypatch):
    api, _, get_db, account, meta, objects = inbox

    def crash(message_id):
        raise RuntimeError("number row missing")

    claim = media.claim
    monkeypatch.setattr(media, "claim", crash)
    deliver(api, account, ("document", {"id": "MEDIA_DOC"}))
    (thread, row), = stored(get_db).values()
    assert row.status == "failed", "an unexpected error while claiming must not leave the file pending"

    monkeypatch.setattr(media, "claim", claim)
    with get_db() as db:
        lost = db.get(wa.WhatsAppMedia, row.message_id)
        lost.status, lost.updated_at = "pending", wa.now() - media.SAVE_WINDOW
    retried = api.post(url(thread, row.message_id, "/retry"))
    assert retried.status_code == 200, "a pending save older than SAVE_WINDOW (a restart) can be retried"
    (_, row), = stored(get_db).values()
    assert row.status == "ready" and list(objects.values()) == [DOCUMENT]


def test_an_image_without_a_preview_is_downloadable_but_has_no_preview(inbox):
    api, _, get_db, account, meta, objects = inbox
    deliver(api, account, ("image", {"id": "MEDIA_GIF", "mime_type": "image/gif"}))
    (thread, row), = stored(get_db).values()
    assert (row.status, row.has_preview) == ("ready", False)
    assert api.get(url(thread, row.message_id), params={"preview": True}).status_code == 404
    assert api.get(url(thread, row.message_id)).content == GIF


def test_a_message_deleted_during_download_leaves_no_stored_file(inbox):
    api, _, get_db, account, meta, objects = inbox

    def delete_message():
        with get_db() as db:
            db.execute(wa.WhatsAppMedia.__table__.delete())
            db.execute(wa.WhatsAppMessage.__table__.delete())

    meta.on_download = delete_message
    deliver(api, account, ("image", {"id": "MEDIA_IMG", "mime_type": "image/png"}))
    assert stored(get_db) == {} and objects == {}
