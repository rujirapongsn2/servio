"""WhatsApp sending (PRD P2.3.2): text inside the service window and approved templates, after the policy check.

Meta documents no idempotency key, so a send is reserved as a row keyed by request_id before the call and is never
retried automatically: a timeout or a 5xx is stored as "unconfirmed" for a person to check before sending again.
"""
import asyncio
from dataclasses import dataclass
import hashlib
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
import httpx
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import CheckConstraint, ForeignKey, String, UniqueConstraint, func, select
from sqlalchemy.orm import Mapped, mapped_column

from app.auth import get_current_user
from app.convohub_line_attachments import clean_file_name
from app.convohub_registry import HubChannel, RegistryBase, WorkspaceChannel, channel_role, principal
from app.convohub_whatsapp import (
    GRAPH, GRAPH_VERSION, PROVIDER_ID, PROVIDER_STATUS, SEND_WINDOW, WhatsAppAccount, WhatsAppMessage, WhatsAppNumber,
    WhatsAppStatusEvent, WhatsAppThread, delivery_status, now, owned_account, unseal,
)
from app.convohub_s3 import MAX_FILE_BYTES
from app.db_config import get_db
from app.omnichannel import MessageType, merge_status
from app.omnichannel_consent import consent_state
from app.omnichannel_policy import Outbound, SendFacts, TemplateSpec, check, refusal


# Upload plus send must finish inside SEND_WINDOW, or a send still in progress would read as unconfirmed and stop
# blocking a second send to the same customer.
SEND_TIMEOUT = 15
UPLOAD_TIMEOUT = 35
assert UPLOAD_TIMEOUT + SEND_TIMEOUT < SEND_WINDOW.total_seconds()


class WhatsAppTemplate(RegistryBase):
    """Templates an owner has confirmed as approved in Meta. Entered by hand until Meta's template API is verified."""
    __tablename__ = "servio_whatsapp_templates"
    __table_args__ = (
        UniqueConstraint("account_id", "name", "language"),
        CheckConstraint("category IN ('marketing','utility','authentication')", name="ck_servio_whatsapp_templates_category"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey(WhatsAppAccount.id, ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    language: Mapped[str] = mapped_column(String(16))
    category: Mapped[str] = mapped_column(String(16))
    variables: Mapped[int]
    approved: Mapped[bool]


TemplateName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_]{1,128}$")]
Language = Annotated[str, StringConstraints(pattern=r"^[A-Za-z]{2,3}(_[A-Za-z]{2,4})?$")]
Variable = Annotated[str, StringConstraints(max_length=1024)]


class TemplateDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: TemplateName
    language: Language
    category: Literal["marketing", "utility", "authentication"]
    variables: int = Field(ge=0, le=20)
    approved: bool


class TemplateUse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: TemplateName
    language: Language
    variables: list[Variable] = Field(default_factory=list, max_length=20)


class SendDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    text: Annotated[str, StringConstraints(min_length=1, max_length=4096)] | None = None
    template: TemplateUse | None = None

    @model_validator(mode="after")
    def one_kind(self):
        if (self.text is None) == (self.template is None):
            raise ValueError("Send either text or a template")
        return self

    def draft(self) -> "Draft":
        if self.template is None:
            return Draft(str(self.request_id), Outbound("text"), "text", self.text, None,
                         {"type": "text", "text": {"preview_url": False, "body": self.text}})
        use = self.template
        template = {"name": use.name, "language": {"code": use.language}}
        if use.variables:
            template["components"] = [{"type": "body", "parameters": [
                {"type": "text", "text": value} for value in use.variables]}]
        return Draft(str(self.request_id), Outbound("template", use.name, use.language, tuple(use.variables)),
                     "template", f"[template {use.name}]", {"template": use.model_dump()},
                     {"type": "template", "template": template})


@dataclass(frozen=True)
class Draft:
    """One outbound message whatever its kind: what the policy checks, what is stored, and what Meta receives."""
    request_id: str
    outbound: Outbound
    message_type: str
    text: str
    details: dict | None
    content: dict


# The form field names the WhatsApp send API uses, mapped to Servio's message types.
MEDIA_KINDS: dict[str, MessageType] = {"image": "image", "document": "file", "audio": "audio", "video": "video"}


router = APIRouter(prefix="/workspaces/{workspace_id}/whatsapp")


def template_info(template: WhatsAppTemplate) -> dict:
    return {"id": template.id, "name": template.name, "language": template.language, "category": template.category,
            "variables": template.variables, "approved": template.approved}


@router.get("/accounts/{account_id}/templates")
def list_templates(workspace_id: int, account_id: int, user: str = Depends(get_current_user)):
    """Readable by anyone who can send on one of the account's numbers; only the owner can change templates."""
    with get_db() as db:
        actor = principal(db, user)
        account = db.get(WhatsAppAccount, account_id)
        channels = db.scalars(select(HubChannel).join(WhatsAppNumber, WhatsAppNumber.channel_id == HubChannel.id).where(
            WhatsAppNumber.account_id == account_id, HubChannel.deleted_at.is_(None))).all()
        readable = account is not None and account.workspace_id == workspace_id and account.deleted_at is None and any(
            channel_role(db, channel, actor, operator_only=True) in ("owner", "manager", "operator") for channel in channels)
        if not readable:
            owned_account(db, workspace_id, account_id, user)
        return [template_info(row) for row in db.scalars(select(WhatsAppTemplate).where(
            WhatsAppTemplate.account_id == account_id).order_by(WhatsAppTemplate.name, WhatsAppTemplate.language))]


@router.put("/accounts/{account_id}/templates")
def save_template(workspace_id: int, account_id: int, body: TemplateDraft, user: str = Depends(get_current_user)):
    with get_db() as db:
        owned_account(db, workspace_id, account_id, user)
        row = db.scalar(select(WhatsAppTemplate).where(WhatsAppTemplate.account_id == account_id,
                                                       WhatsAppTemplate.name == body.name,
                                                       WhatsAppTemplate.language == body.language))
        if row is None:
            row = WhatsAppTemplate(account_id=account_id, name=body.name, language=body.language)
            db.add(row)
        row.category, row.variables, row.approved = body.category, body.variables, body.approved
        db.flush()
        return template_info(row)


@router.delete("/accounts/{account_id}/templates/{template_id}", status_code=204)
def delete_template(workspace_id: int, account_id: int, template_id: int, user: str = Depends(get_current_user)):
    with get_db() as db:
        owned_account(db, workspace_id, account_id, user)
        row = db.get(WhatsAppTemplate, template_id)
        if row is None or row.account_id != account_id:
            raise HTTPException(404, "Template not found")
        db.delete(row)


def message_view(row: WhatsAppMessage) -> dict:
    return {"id": row.id, "request_id": row.request_id, "wamid": row.wamid, "message_type": row.message_type,
            "text": row.text, "status": delivery_status(row),
            "error_code": (row.details or {}).get("error_code")}


@dataclass(frozen=True)
class Reservation:
    message_id: int
    token: str
    phone_number_id: str
    payload: dict


def settled_details(details: dict | None) -> dict | None:
    """What the sender asked for, without the outcome fields finish() adds."""
    kept = {key: value for key, value in (details or {}).items() if key != "error_code"}
    return kept or None


def conversation(db, workspace_id: int, thread_id: int, actor, *, lock: bool = False):
    thread = db.get(WhatsAppThread, thread_id)
    if thread is not None and lock:
        db.get(WhatsAppNumber, thread.channel_id, with_for_update=True)
        # Read the room again: the copy loaded before the lock may predate another operator's takeover.
        thread = db.get(WhatsAppThread, thread_id, populate_existing=True)
    link = db.get(WorkspaceChannel, thread.channel_id) if thread else None
    channel = db.get(HubChannel, thread.channel_id) if thread else None
    role = channel_role(db, channel, actor, operator_only=True) \
        if link and link.workspace_id == workspace_id and channel.deleted_at is None else None
    if role is None:
        raise HTTPException(404, "Conversation not found")
    return thread, role


def can_reach(workspace_id: int, thread_id: int, username: str) -> None:
    """A cheap access check before a large upload is read into memory; reserve() checks everything again."""
    with get_db() as db:
        actor = principal(db, username)
        thread, _ = conversation(db, workspace_id, thread_id, actor)
        if thread.operator_id != actor.id:
            raise HTTPException(409, "Take over this conversation before replying")


def reserve(workspace_id: int, thread_id: int, draft: Draft, username: str) -> Reservation | dict:
    """Checks access, replays and the policy under the number's row lock, then stores the send as "sending".

    The lock is per number, not per thread, because request_id is unique per number.
    """
    with get_db() as db:
        actor = principal(db, username)
        thread, role = conversation(db, workspace_id, thread_id, actor, lock=True)
        existing = db.scalar(select(WhatsAppMessage).where(WhatsAppMessage.channel_id == thread.channel_id,
                                                           WhatsAppMessage.request_id == draft.request_id))
        if existing is not None:
            same = (existing.thread_id, existing.sender_id, existing.message_type, existing.text,
                    settled_details(existing.details)) == (thread.id, actor.id, draft.message_type, draft.text, draft.details)
            if not same:
                raise HTTPException(409, "This request id was already used for a different message")
            return message_view(existing)
        if thread.operator_id != actor.id:
            raise HTTPException(409, "Take over this conversation before replying")

        number = db.get(WhatsAppNumber, thread.channel_id)
        account = db.get(WhatsAppAccount, number.account_id)
        if number.phone_number_id is None or not account.enabled or account.deleted_at is not None:
            raise HTTPException(409, "This WhatsApp number is disconnected")
        at = now()
        if db.scalar(select(WhatsAppMessage.id).where(
                WhatsAppMessage.thread_id == thread.id, WhatsAppMessage.status == "sending",
                WhatsAppMessage.occurred_at > at - SEND_WINDOW).limit(1)):
            raise HTTPException(409, "Another message to this customer is still being sent")

        templates = tuple(TemplateSpec(row.name, row.language, row.variables, row.approved) for row in db.scalars(
            select(WhatsAppTemplate).where(WhatsAppTemplate.account_id == account.id)))
        facts = SendFacts(
            sender=role, consent=consent_state(db, workspace_id, "whatsapp", thread.wa_id), now=at,
            last_inbound_at=db.scalar(select(func.max(WhatsAppMessage.occurred_at)).where(
                WhatsAppMessage.thread_id == thread.id, WhatsAppMessage.role == "user")),
            templates=templates,
        )
        decision = check("whatsapp", draft.outbound, facts)
        if not decision.allowed:
            raise HTTPException(422, refusal(decision))
        token = unseal(account)["access_token"]
        row = WhatsAppMessage(
            channel_id=thread.channel_id, thread_id=thread.id, wamid=None, request_id=draft.request_id,
            sender_id=actor.id, role="assistant", message_type=draft.message_type, text=draft.text,
            status="sending", details=draft.details, occurred_at=at, received_at=at,
        )
        db.add(row)
        db.flush()
        payload = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": thread.wa_id,
                   **draft.content}
        return Reservation(row.id, token, number.phone_number_id, payload)


async def post_message(token: str, phone_number_id: str, payload: dict, *,
                       transport: httpx.AsyncBaseTransport | None = None) -> tuple[str, str | None, int | None]:
    """Returns (accepted|failed|unconfirmed, wamid, Meta error code). Never retries: Meta may already have sent it."""
    try:
        async with asyncio.timeout(SEND_TIMEOUT), httpx.AsyncClient(
                transport=transport, trust_env=False, follow_redirects=False) as client:
            response = await client.post(f"{GRAPH}/{GRAPH_VERSION}/{phone_number_id}/messages", json=payload,
                                         headers={"Authorization": f"Bearer {token}"})
    except (httpx.HTTPError, TimeoutError):
        return "unconfirmed", None, None
    if response.status_code >= 500:
        return "unconfirmed", None, None
    try:
        body = response.json()
    except ValueError:
        body = None
    body = body if isinstance(body, dict) else {}
    if response.is_success:
        messages = body.get("messages")
        wamid = messages[0].get("id") if isinstance(messages, list) and messages and isinstance(messages[0], dict) else None
        if isinstance(wamid, str) and PROVIDER_ID.fullmatch(wamid):
            return "accepted", wamid, None
        return "unconfirmed", None, None
    error = body.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    return "failed", None, code if type(code) is int else None


async def upload_media(token: str, phone_number_id: str, data: bytes, mime: str, name: str, *,
                       transport: httpx.AsyncBaseTransport | None = None) -> tuple[str | None, int | None]:
    """Uploads a file for one send. Nothing reaches the customer here, so every failure is a clean "failed"."""
    try:
        async with asyncio.timeout(UPLOAD_TIMEOUT), httpx.AsyncClient(
                transport=transport, trust_env=False, follow_redirects=False) as client:
            response = await client.post(f"{GRAPH}/{GRAPH_VERSION}/{phone_number_id}/media",
                                         data={"messaging_product": "whatsapp", "type": mime},
                                         files={"file": (name, data, mime)},
                                         headers={"Authorization": f"Bearer {token}"})
        body = response.json()
    except (httpx.HTTPError, TimeoutError, ValueError):
        return None, None
    body = body if isinstance(body, dict) else {}
    media_id = body.get("id")
    if response.is_success and isinstance(media_id, str) and PROVIDER_ID.fullmatch(media_id):
        return media_id, None
    error = body.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    return None, code if type(code) is int else None


def finish(message_id: int, status: str, wamid: str | None, code: int | None) -> dict:
    with get_db() as db:
        # The webhook holds the account lock while it stores status events; taking it here means that either this
        # finish sees an event already committed, or the webhook finds this row by its wamid. Neither can miss both.
        number = db.get(WhatsAppNumber, db.scalar(select(WhatsAppMessage.channel_id).where(WhatsAppMessage.id == message_id)))
        db.get(WhatsAppAccount, number.account_id, with_for_update=True)
        row = db.get(WhatsAppMessage, message_id, with_for_update=True)
        row.status, row.wamid = status, wamid
        if code is not None:
            row.details = {**(row.details or {}), "error_code": code}
        if wamid is not None:
            # Status callbacks can arrive before Meta's response reaches us; they were kept for this moment.
            for event in db.scalars(select(WhatsAppStatusEvent).where(
                    WhatsAppStatusEvent.channel_id == row.channel_id, WhatsAppStatusEvent.wamid == wamid)):
                row.status = merge_status(row.status, PROVIDER_STATUS[event.status])
        db.flush()
        return message_view(row)


@router.post("/threads/{thread_id}/messages")
async def send_message(workspace_id: int, thread_id: int, body: SendDraft, user: str = Depends(get_current_user)):
    reservation = await asyncio.to_thread(reserve, workspace_id, thread_id, body.draft(), user)
    if not isinstance(reservation, Reservation):
        return reservation
    status, wamid, code = await post_message(reservation.token, reservation.phone_number_id, reservation.payload)
    return await asyncio.to_thread(finish, reservation.message_id, status, wamid, code)


@router.post("/threads/{thread_id}/media")
async def send_media(workspace_id: int, thread_id: int, request_id: Annotated[UUID, Form()],
                     kind: Annotated[Literal["image", "document", "audio", "video"], Form()],
                     file: Annotated[UploadFile, File()],
                     caption: Annotated[str | None, Form(min_length=1, max_length=1024)] = None,
                     user: str = Depends(get_current_user)):
    """Servio keeps the file's name, size, type and checksum, not a copy of what was sent (PRD 3.8)."""
    if caption is not None and kind == "audio":
        raise HTTPException(422, "Audio messages have no caption")
    await asyncio.to_thread(can_reach, workspace_id, thread_id, user)
    data = await file.read(MAX_FILE_BYTES + 1)
    if not data:
        raise HTTPException(422, "The file is empty")
    if len(data) > MAX_FILE_BYTES:
        raise HTTPException(413, "Servio sends files up to 25 MB")
    name = clean_file_name(file.filename, f"WhatsApp-{kind}")
    mime = file.content_type or "application/octet-stream"
    body = ({"caption": caption} if caption else {}) | ({"filename": name} if kind == "document" else {})
    checksum = await asyncio.to_thread(lambda: hashlib.sha256(data).hexdigest())
    draft = Draft(str(request_id), Outbound(MEDIA_KINDS[kind], size=len(data)), MEDIA_KINDS[kind], caption or f"[{kind}]",
                  {"media": {"kind": kind, "name": name, "mime_type": mime, "size": len(data), "sha256": checksum}},
                  {"type": kind, kind: body})
    reservation = await asyncio.to_thread(reserve, workspace_id, thread_id, draft, user)
    if not isinstance(reservation, Reservation):
        return reservation
    media_id, code = await upload_media(reservation.token, reservation.phone_number_id, data, mime, name)
    if media_id is None:
        return await asyncio.to_thread(finish, reservation.message_id, "failed", None, code)
    reservation.payload[kind]["id"] = media_id
    status, wamid, code = await post_message(reservation.token, reservation.phone_number_id, reservation.payload)
    return await asyncio.to_thread(finish, reservation.message_id, status, wamid, code)
