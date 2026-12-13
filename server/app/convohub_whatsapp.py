"""WhatsApp Business Platform (Meta Cloud API) accounts and webhook intake for Workspaces (PRD P2.2).

Facts used here were checked against Meta's documentation on 2026-12-13; see docs/whatsapp-cloud-api.md.
Sending, media download and templates belong to P2.3.
"""
import asyncio
import base64
from datetime import datetime, timedelta, timezone
import hmac
import json
import os
import re
from typing import Annotated

from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints
from sqlalchemy import JSON, CheckConstraint, ForeignKey, String, Text, UniqueConstraint, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from app.auth import get_current_user
from app.convohub_registry import HubChannel, RegistryBase, Workspace, WorkspaceChannel, principal
from app.convohub_line_attachments import clean_file_name
from app.convohub_registry_line import limited_body
from app.db_config import get_db
from app.omnichannel import MessageType, merge_status
from app.orm_models import Admin

router = APIRouter(prefix="/workspaces/{workspace_id}/whatsapp", tags=["convohub"])
public_router = APIRouter(prefix="/convohub/whatsapp", tags=["convohub"])

# Meta documents payloads of up to 3 MB.
WEBHOOK_LIMIT = 3 * 1024 * 1024 + 65536
GRAPH = "https://graph.facebook.com"
GRAPH_VERSION = "v27.0"
INBOUND_TYPES: dict[str, MessageType] = {
    "text": "text", "image": "image", "document": "file", "audio": "audio", "video": "video",
    "sticker": "sticker", "location": "location",
}
MEDIA_TYPES = ("image", "document", "audio", "video", "sticker")
# Meta's maximum sizes (docs/whatsapp-cloud-api.md). Servio also caps what it stores at convohub_s3.MAX_FILE_BYTES.
MEDIA_LIMITS = {"image": 5 * 1024 * 1024, "audio": 16 * 1024 * 1024, "video": 16 * 1024 * 1024,
                "document": 100 * 1024 * 1024}
# "played" is a voice-message read receipt.
PROVIDER_STATUS = {"sent": "accepted", "delivered": "delivered", "read": "read", "played": "read", "failed": "failed"}
PROVIDER_ID = re.compile(r"[A-Za-z0-9_.=:+-]{1,128}\Z")
WA_ID = re.compile(r"[0-9]{5,20}\Z")


class WhatsAppAccount(RegistryBase):
    __tablename__ = "servio_whatsapp_accounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey(Workspace.id, ondelete="RESTRICT"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    waba_id: Mapped[str | None] = mapped_column(String(32), unique=True)
    credentials: Mapped[str] = mapped_column(Text)
    credential_version: Mapped[int] = mapped_column(default=1)
    enabled: Mapped[bool] = mapped_column(default=True)
    last_webhook_at: Mapped[datetime | None]
    deleted_at: Mapped[datetime | None]


class WhatsAppNumber(RegistryBase):
    __tablename__ = "servio_whatsapp_numbers"

    channel_id: Mapped[int] = mapped_column(ForeignKey(WorkspaceChannel.channel_id, ondelete="CASCADE"), primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey(WhatsAppAccount.id, ondelete="CASCADE"), index=True)
    phone_number_id: Mapped[str | None] = mapped_column(String(32), unique=True)
    display_phone_number: Mapped[str] = mapped_column(String(32))


class WhatsAppThread(RegistryBase):
    __tablename__ = "convohub_whatsapp_threads"
    __table_args__ = (UniqueConstraint("channel_id", "wa_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey(WhatsAppNumber.channel_id, ondelete="CASCADE"), index=True)
    wa_id: Mapped[str] = mapped_column(String(20))
    display_name: Mapped[str | None] = mapped_column(String(255))
    # The staff member who took the conversation over; only they may send to it (PRD P2.4).
    operator_id: Mapped[int | None] = mapped_column(ForeignKey(Admin.id, ondelete="SET NULL"))
    # "MANUAL" once staff took over or released the room; NULL or "AI" lets a connected Team Agent answer (P2.4.2).
    mode: Mapped[str | None] = mapped_column(String(6))
    # Renewed on takeover and on return to AI, so an AI answer started before a handover is discarded.
    generation: Mapped[str | None] = mapped_column(String(36))


class WhatsAppMessage(RegistryBase):
    __tablename__ = "convohub_whatsapp_messages"
    __table_args__ = (
        UniqueConstraint("channel_id", "wamid"),
        UniqueConstraint("channel_id", "request_id", name="uq_convohub_whatsapp_messages_request"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey(WhatsAppNumber.channel_id, ondelete="CASCADE"))
    thread_id: Mapped[int] = mapped_column(ForeignKey(WhatsAppThread.id, ondelete="CASCADE"), index=True)
    # NULL while an outbound send is reserved and Meta has not returned its id.
    wamid: Mapped[str | None] = mapped_column(String(128))
    request_id: Mapped[str | None] = mapped_column(String(36))
    sender_id: Mapped[int | None]
    role: Mapped[str] = mapped_column(String(12))
    message_type: Mapped[str] = mapped_column(String(16))
    text: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16))
    media: Mapped[dict | None] = mapped_column(JSON)
    # Structured non-media content (location, button and list replies); kept here, never copied to the ledger.
    details: Mapped[dict | None] = mapped_column(JSON)
    occurred_at: Mapped[datetime]
    received_at: Mapped[datetime]


class WhatsAppMedia(RegistryBase):
    """Where an inbound media file stands in Servio's private storage. The provider reference stays in message.media."""
    __tablename__ = "convohub_whatsapp_media"
    __table_args__ = (
        CheckConstraint("status IN ('pending','saving','ready','failed','unsupported')",
                        name="ck_convohub_whatsapp_media_status"),
    )

    message_id: Mapped[int] = mapped_column(ForeignKey(WhatsAppMessage.id, ondelete="CASCADE"), primary_key=True)
    kind: Mapped[str] = mapped_column(String(12))
    name: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(12))
    size: Mapped[int | None]
    has_preview: Mapped[bool] = mapped_column(default=False)
    updated_at: Mapped[datetime]


class WhatsAppStatusEvent(RegistryBase):
    """Every distinct provider status, kept even before the outbound message it describes is known."""
    __tablename__ = "convohub_whatsapp_status_events"
    __table_args__ = (UniqueConstraint("channel_id", "wamid", "status"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey(WhatsAppNumber.channel_id, ondelete="CASCADE"))
    wamid: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(16))
    occurred_at: Mapped[datetime]
    received_at: Mapped[datetime]
    error_code: Mapped[int | None]


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
MetaId = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[A-Za-z0-9_]{1,32}$")]
Phone = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^\+?[0-9 ]{5,24}$")]


class AccountDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    name: Name
    waba_id: MetaId
    app_secret: Annotated[SecretStr, Field(min_length=16, max_length=256)]
    access_token: Annotated[SecretStr, Field(min_length=16, max_length=4096)]
    verify_token: Annotated[SecretStr, Field(min_length=16, max_length=256)]


class CredentialUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    credential_version: int = Field(gt=0)
    app_secret: Annotated[SecretStr, Field(min_length=16, max_length=256)] | None = None
    access_token: Annotated[SecretStr, Field(min_length=16, max_length=4096)] | None = None
    verify_token: Annotated[SecretStr, Field(min_length=16, max_length=256)] | None = None


class NumberDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Name
    phone_number_id: MetaId
    display_phone_number: Phone


def now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# A send reservation older than this whose call never finished counts as unconfirmed, for every reader.
SEND_WINDOW = timedelta(seconds=60)


def delivery_status(message: "WhatsAppMessage") -> str:
    stale = message.status == "sending" and now() - message.occurred_at >= SEND_WINDOW
    return "unconfirmed" if stale else message.status


def cipher() -> Fernet:
    secret = os.getenv("JWT_SECRET_KEY")
    if not secret:
        raise HTTPException(503, "WhatsApp credential storage is unavailable")
    key = hmac.digest(secret.encode(), b"servio-whatsapp-credentials-v1", "sha256")
    return Fernet(base64.urlsafe_b64encode(key))


def seal(values: dict) -> str:
    return cipher().encrypt(json.dumps(values).encode()).decode()


def unseal(account: WhatsAppAccount) -> dict:
    try:
        return json.loads(cipher().decrypt(account.credentials.encode()))
    except (InvalidToken, ValueError):
        raise HTTPException(503, "WhatsApp credentials are unavailable") from None


def secret_count(account: WhatsAppAccount) -> int | None:
    """None when the stored secrets no longer decrypt, so the owner can still see and disconnect the account."""
    try:
        return len(unseal(account)["app_secrets"])
    except HTTPException:
        return None


def account_info(db, account: WhatsAppAccount) -> dict:
    numbers = db.execute(select(WhatsAppNumber, HubChannel.name).join(HubChannel, HubChannel.id == WhatsAppNumber.channel_id)
                         .where(WhatsAppNumber.account_id == account.id, HubChannel.deleted_at.is_(None))
                         .order_by(HubChannel.name, HubChannel.id))
    secrets = secret_count(account)
    return {
        "id": account.id, "name": account.name, "waba_id": account.waba_id, "enabled": account.enabled,
        "credential_version": account.credential_version,
        "credentials_available": secrets is not None,
        "has_previous_secret": (secrets or 0) > 1,
        "last_webhook_at": account.last_webhook_at.replace(tzinfo=timezone.utc).isoformat() if account.last_webhook_at else None,
        "webhook_path": f"/api/public/convohub/whatsapp/{account.id}/webhook",
        "graph_version": GRAPH_VERSION,
        "numbers": [{"channel_id": number.channel_id, "name": name, "phone_number_id": number.phone_number_id,
                     "display_phone_number": number.display_phone_number} for number, name in numbers],
    }


def owned_workspace(db, workspace_id: int, username: str):
    actor = principal(db, username)
    workspace = db.get(Workspace, workspace_id)
    if workspace is None or workspace.owner_id != actor.id:
        raise HTTPException(404, "Workspace not found")
    return workspace


def owned_account(db, workspace_id: int, account_id: int, username: str) -> WhatsAppAccount:
    owned_workspace(db, workspace_id, username)
    account = db.get(WhatsAppAccount, account_id, with_for_update=True)
    if account is None or account.workspace_id != workspace_id or account.deleted_at is not None:
        raise HTTPException(404, "WhatsApp account not found")
    return account


@router.get("/accounts")
def list_accounts(workspace_id: int, user: str = Depends(get_current_user)):
    with get_db() as db:
        owned_workspace(db, workspace_id, user)
        accounts = db.scalars(select(WhatsAppAccount).where(
            WhatsAppAccount.workspace_id == workspace_id, WhatsAppAccount.deleted_at.is_(None),
        ).order_by(WhatsAppAccount.name, WhatsAppAccount.id))
        return [account_info(db, account) for account in accounts]


@router.post("/accounts", status_code=201)
def create_account(workspace_id: int, body: AccountDraft, user: str = Depends(get_current_user)):
    try:
        with get_db() as db:
            owned_workspace(db, workspace_id, user)
            account = WhatsAppAccount(workspace_id=workspace_id, name=body.name, waba_id=body.waba_id, enabled=True,
                                      credentials=seal({"app_secrets": [body.app_secret.get_secret_value()],
                                                        "access_token": body.access_token.get_secret_value(),
                                                        "verify_token": body.verify_token.get_secret_value()}))
            db.add(account)
            db.flush()
            return account_info(db, account)
    except IntegrityError:
        raise HTTPException(409, "This WhatsApp Business Account is already connected") from None


@router.put("/accounts/{account_id}/credentials")
def rotate_credentials(workspace_id: int, account_id: int, body: CredentialUpdate, user: str = Depends(get_current_user)):
    """A new app secret becomes primary; the previous one keeps verifying in-flight retries until it is revoked."""
    with get_db() as db:
        account = owned_account(db, workspace_id, account_id, user)
        if body.credential_version != account.credential_version:
            raise HTTPException(409, "WhatsApp credentials changed. Reload before saving.")
        values = unseal(account)
        if body.app_secret is not None:
            values["app_secrets"] = [body.app_secret.get_secret_value(), values["app_secrets"][0]]
        if body.access_token is not None:
            values["access_token"] = body.access_token.get_secret_value()
        if body.verify_token is not None:
            values["verify_token"] = body.verify_token.get_secret_value()
        account.credentials = seal(values)
        account.credential_version += 1
        return account_info(db, account)


@router.delete("/accounts/{account_id}/previous-secret")
def revoke_previous_secret(workspace_id: int, account_id: int, credential_version: int = Query(gt=0),
                           user: str = Depends(get_current_user)):
    with get_db() as db:
        account = owned_account(db, workspace_id, account_id, user)
        if credential_version != account.credential_version:
            raise HTTPException(409, "WhatsApp credentials changed. Reload before saving.")
        values = unseal(account)
        values["app_secrets"] = values["app_secrets"][:1]
        account.credentials = seal(values)
        account.credential_version += 1
        return account_info(db, account)


@router.delete("/accounts/{account_id}", status_code=204)
def disconnect_account(workspace_id: int, account_id: int, user: str = Depends(get_current_user)):
    """Revokes every stored secret and releases the Meta IDs; conversation history is retained."""
    with get_db() as db:
        account = owned_account(db, workspace_id, account_id, user)
        for number in db.scalars(select(WhatsAppNumber).where(WhatsAppNumber.account_id == account.id)):
            release_number(db, number)
        account.credentials, account.waba_id, account.enabled = "", None, False
        account.deleted_at = now()
    return Response(status_code=204)


@router.post("/accounts/{account_id}/numbers", status_code=201)
def add_number(workspace_id: int, account_id: int, body: NumberDraft, user: str = Depends(get_current_user)):
    try:
        with get_db() as db:
            account = owned_account(db, workspace_id, account_id, user)
            channel = HubChannel(kind="whatsapp", name=body.name, owner_id=None)
            db.add(channel)
            db.flush()
            db.add(WorkspaceChannel(channel_id=channel.id, workspace_id=workspace_id))
            db.flush()
            db.add(WhatsAppNumber(channel_id=channel.id, account_id=account.id, phone_number_id=body.phone_number_id,
                                  display_phone_number=body.display_phone_number.replace(" ", "")))
            db.flush()
            return account_info(db, account)
    except IntegrityError:
        raise HTTPException(409, "This WhatsApp phone number is already connected") from None


@router.delete("/accounts/{account_id}/numbers/{channel_id}", status_code=204)
def remove_number(workspace_id: int, account_id: int, channel_id: int, user: str = Depends(get_current_user)):
    with get_db() as db:
        account = owned_account(db, workspace_id, account_id, user)
        number = db.get(WhatsAppNumber, channel_id)
        if number is None or number.account_id != account.id or number.phone_number_id is None:
            raise HTTPException(404, "WhatsApp number not found")
        release_number(db, number)
    return Response(status_code=204)


def release_number(db, number: WhatsAppNumber):
    number.phone_number_id = None
    channel = db.get(HubChannel, number.channel_id)
    if channel.deleted_at is None:
        channel.deleted_at = now()


# Webhook -------------------------------------------------------------------------------------------------

def signed(raw: bytes, header: str, secrets: list[str]) -> bool:
    scheme, _, signature = header.partition("=")
    if scheme != "sha256" or not signature:
        return False
    return any(hmac.compare_digest(hmac.new(secret.encode(), raw, "sha256").hexdigest(), signature) for secret in secrets)


def live_account(db, account_id: int, *, lock=False) -> WhatsAppAccount:
    account = db.get(WhatsAppAccount, account_id, with_for_update=lock)
    if account is None or not account.enabled or account.deleted_at is not None:
        raise HTTPException(404, "WhatsApp account is unavailable")
    return account


@public_router.get("/{account_id}/webhook")
def verify_webhook(account_id: int, mode: str = Query("", alias="hub.mode"), token: str = Query("", alias="hub.verify_token"),
                   challenge: str = Query("", alias="hub.challenge", max_length=128)):
    try:
        with get_db() as db:
            expected = unseal(live_account(db, account_id))["verify_token"]
    except HTTPException:
        expected = None
    # One answer for every failure, so the public endpoint does not reveal which account ids are live.
    if mode != "subscribe" or not challenge or expected is None \
            or not hmac.compare_digest(token.encode(), expected.encode()):
        raise HTTPException(403, "Webhook verification failed")
    return PlainTextResponse(challenge)


@public_router.post("/{account_id}/webhook")
async def webhook(account_id: int, request: Request, background: BackgroundTasks):
    from app.convohub_whatsapp_media import save_all

    raw = await limited_body(request, WEBHOOK_LIMIT)
    counts, media, replies = await asyncio.to_thread(
        persist_webhook, account_id, raw, request.headers.get("X-Hub-Signature-256", ""))
    if media:
        background.add_task(save_all, media)
    if replies:
        from app.convohub_whatsapp_agent import reply_all
        background.add_task(reply_all, replies)
    return counts


def persist_webhook(account_id: int, raw: bytes, header: str) -> tuple[dict, list[tuple[int, int, int]], list]:
    """The signature is checked before the account row lock, so unsigned floods cannot hold up Meta's deliveries.

    The lock then serializes overlapping deliveries and Meta's retries for one account.
    """
    with get_db() as db:
        version = verified_version(db, account_id, raw, header)
    with get_db() as db:
        account = live_account(db, account_id, lock=True)
        if account.credential_version != version and not signed(raw, header, unseal(account)["app_secrets"]):
            raise HTTPException(401, "Invalid WhatsApp signature")
        try:
            payload = json.loads(raw)
        except (ValueError, RecursionError):
            raise HTTPException(400, "Invalid WhatsApp payload") from None
        if not isinstance(payload, dict) or payload.get("object") != "whatsapp_business_account" \
                or not isinstance(payload.get("entry"), list):
            raise HTTPException(400, "Invalid WhatsApp payload")
        media: list[tuple[int, int, int]] = []
        texts: list[tuple[int, int, int]] = []
        counts = ingest(db, account, payload["entry"], media, texts)
        account.last_webhook_at = now()
        from app.convohub_whatsapp_agent import plan_replies
        replies = plan_replies(db, texts)
    return counts, media, replies


def verified_version(db, account_id: int, raw: bytes, header: str) -> int:
    account = live_account(db, account_id)
    if not signed(raw, header, unseal(account)["app_secrets"]):
        raise HTTPException(401, "Invalid WhatsApp signature")
    return account.credential_version


def ingest(db, account: WhatsAppAccount, entries: list, media: list, texts: list) -> dict:
    counts = dict.fromkeys(("messages", "duplicate_messages", "statuses", "duplicate_statuses",
                            "unknown_account", "unknown_number", "invalid", "ignored"), 0)
    numbers = {number.phone_number_id: number.channel_id for number in db.scalars(select(WhatsAppNumber).where(
        WhatsAppNumber.account_id == account.id, WhatsAppNumber.phone_number_id.is_not(None)))}
    received = now()
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("changes"), list):
            counts["invalid"] += 1
            continue
        if entry.get("id") != account.waba_id:
            counts["unknown_account"] += 1
            continue
        for change in entry["changes"]:
            value = change.get("value") if isinstance(change, dict) else None
            if not isinstance(value, dict) or change.get("field") != "messages":
                counts["ignored"] += 1
                continue
            metadata = value.get("metadata")
            channel_id = numbers.get(metadata.get("phone_number_id")) if isinstance(metadata, dict) else None
            if channel_id is None:
                counts["unknown_number"] += 1
                continue
            names = {contact.get("wa_id"): (contact.get("profile") or {}).get("name")
                     for contact in value.get("contacts") or [] if isinstance(contact, dict)}
            for item in value.get("messages") or []:
                counts[ingest_message(db, channel_id, item, names, received, media, texts)] += 1
            for item in value.get("statuses") or []:
                counts[ingest_status(db, channel_id, item, received)] += 1
    return counts


def event_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.isdigit() or len(value) > 12:
        return None
    return datetime.fromtimestamp(int(value), timezone.utc).replace(tzinfo=None)


def ingest_message(db, channel_id: int, item: object, names: dict, received: datetime, jobs: list, texts: list) -> str:
    if not isinstance(item, dict):
        return "invalid"
    wamid, sender, kind, at = item.get("id"), item.get("from"), item.get("type"), event_time(item.get("timestamp"))
    if not (isinstance(wamid, str) and PROVIDER_ID.fullmatch(wamid) and isinstance(sender, str)
            and WA_ID.fullmatch(sender) and isinstance(kind, str) and at):
        return "invalid"
    if db.scalar(select(WhatsAppMessage.id).where(WhatsAppMessage.channel_id == channel_id, WhatsAppMessage.wamid == wamid)):
        return "duplicate_messages"
    thread = db.scalar(select(WhatsAppThread).where(WhatsAppThread.channel_id == channel_id, WhatsAppThread.wa_id == sender))
    if thread is None:
        thread = WhatsAppThread(channel_id=channel_id, wa_id=sender)
        db.add(thread)
    name = names.get(sender)
    if isinstance(name, str) and name.strip():
        thread.display_name = name.strip()[:255]
    db.flush()
    message_type = INBOUND_TYPES.get(kind, "unsupported")
    body = item.get(kind) if isinstance(item.get(kind), dict) else {}
    media = None
    if kind in MEDIA_TYPES:
        # Stored as a reference only; content is fetched and checked in P2.3 and never analysed by AI.
        media = {key: body[key] for key in ("id", "mime_type", "sha256", "filename", "caption")
                 if isinstance(body.get(key), str)}
    text, details = message_content(kind, body)
    message = WhatsAppMessage(channel_id=channel_id, thread_id=thread.id, wamid=wamid, role="user",
                              message_type=message_type, text=(text if isinstance(text, str) and text else f"[{kind}]")[:5000],
                              status="received", media=media, details=details, occurred_at=at, received_at=received)
    db.add(message)
    db.flush()
    if message_type == "text":
        texts.append((channel_id, thread.id, message.id))
    if kind in MEDIA_TYPES:
        # Sticker size limits are not in the verified Meta record, so stickers stay a reference only.
        savable = kind in MEDIA_LIMITS and bool(media.get("id"))
        db.add(WhatsAppMedia(message_id=message.id, kind=kind, status="pending" if savable else "unsupported",
                             name=clean_file_name(media.get("filename"), f"WhatsApp-{kind}-{message.id}"),
                             size=None, updated_at=received))
        if savable:
            jobs.append((channel_id, thread.id, message.id))
    return "messages"


def strings(body: dict, *keys: str) -> dict:
    return {key: body[key][:1000] for key in keys if isinstance(body.get(key), str)}


def message_content(kind: str, body: dict) -> tuple[object, dict | None]:
    """Readable text plus structured details for each inbound type Meta documents."""
    if kind == "text":
        return body.get("body"), None
    if kind in MEDIA_TYPES:
        return body.get("caption"), None
    if kind == "location":
        details = strings(body, "name", "address", "url") | {
            key: body[key] for key in ("latitude", "longitude")
            if type(body.get(key)) in (int, float) and abs(body[key]) <= (90 if key == "latitude" else 180)}
        return " · ".join(details[key] for key in ("name", "address") if details.get(key)), details or None
    if kind == "button":
        details = strings(body, "text", "payload")
        return details.get("text"), details or None
    if kind == "interactive":
        reply = body.get(body.get("type")) if body.get("type") in ("button_reply", "list_reply") else None
        details = (strings(reply, "id", "title", "description") | {"type": body["type"]}) if isinstance(reply, dict) else None
        return (details or {}).get("title"), details
    return None, None


def ingest_status(db, channel_id: int, item: object, received: datetime) -> str:
    if not isinstance(item, dict):
        return "invalid"
    wamid, status, at = item.get("id"), PROVIDER_STATUS.get(item.get("status")), event_time(item.get("timestamp"))
    if not (isinstance(wamid, str) and PROVIDER_ID.fullmatch(wamid) and at):
        return "invalid"
    if status is None:
        return "ignored"
    if db.scalar(select(WhatsAppStatusEvent.id).where(WhatsAppStatusEvent.channel_id == channel_id,
                                                      WhatsAppStatusEvent.wamid == wamid,
                                                      WhatsAppStatusEvent.status == item["status"])):
        return "duplicate_statuses"
    errors = item.get("errors")
    code = errors[0].get("code") if isinstance(errors, list) and errors and isinstance(errors[0], dict) else None
    db.add(WhatsAppStatusEvent(channel_id=channel_id, wamid=wamid, status=item["status"], occurred_at=at,
                               received_at=received, error_code=code if type(code) is int else None))
    outbound = db.scalar(select(WhatsAppMessage).where(WhatsAppMessage.channel_id == channel_id,
                                                       WhatsAppMessage.wamid == wamid, WhatsAppMessage.role == "assistant"))
    if outbound is not None:
        outbound.status = merge_status(outbound.status, status)
    db.flush()
    return "statuses"
