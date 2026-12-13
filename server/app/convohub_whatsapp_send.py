"""WhatsApp sending (PRD P2.3.2): text inside the service window and approved templates, after the policy check.

Meta documents no idempotency key, so a send is reserved as a row keyed by request_id before the call and is never
retried automatically: a timeout or a 5xx is stored as "unconfirmed" for a person to check before sending again.
"""
import asyncio
from dataclasses import dataclass
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
import httpx
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import CheckConstraint, ForeignKey, String, UniqueConstraint, func, select
from sqlalchemy.orm import Mapped, mapped_column

from app.auth import get_current_user
from app.convohub_registry import HubChannel, RegistryBase, WorkspaceChannel, channel_role, principal
from app.convohub_whatsapp import (
    GRAPH_VERSION, PROVIDER_ID, PROVIDER_STATUS, SEND_WINDOW, WhatsAppAccount, WhatsAppMessage, WhatsAppNumber,
    WhatsAppStatusEvent, WhatsAppThread, delivery_status, now, owned_account, unseal,
)
from app.db_config import get_db
from app.omnichannel import merge_status
from app.omnichannel_consent import consent_state
from app.omnichannel_policy import Outbound, SendFacts, TemplateSpec, check

GRAPH = "https://graph.facebook.com"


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

    def outbound(self) -> Outbound:
        if self.template is None:
            return Outbound("text")
        return Outbound("template", self.template.name, self.template.language, tuple(self.template.variables))

    def details(self) -> dict | None:
        return {"template": self.template.model_dump()} if self.template else None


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


def payload_for(wa_id: str, body: SendDraft) -> dict:
    if body.template is None:
        return {"messaging_product": "whatsapp", "recipient_type": "individual", "to": wa_id, "type": "text",
                "text": {"preview_url": False, "body": body.text}}
    template = {"name": body.template.name, "language": {"code": body.template.language}}
    if body.template.variables:
        template["components"] = [{"type": "body", "parameters": [
            {"type": "text", "text": value} for value in body.template.variables]}]
    return {"messaging_product": "whatsapp", "recipient_type": "individual", "to": wa_id, "type": "template",
            "template": template}


def reserve(workspace_id: int, thread_id: int, body: SendDraft, username: str) -> Reservation | dict:
    """Checks access, replays and the policy under the number's row lock, then stores the send as "sending".

    The lock is per number, not per thread, because request_id is unique per number.
    """
    with get_db() as db:
        actor = principal(db, username)
        thread = db.get(WhatsAppThread, thread_id)
        if thread is not None:
            db.get(WhatsAppNumber, thread.channel_id, with_for_update=True)
        link = db.get(WorkspaceChannel, thread.channel_id) if thread else None
        channel = db.get(HubChannel, thread.channel_id) if thread else None
        role = channel_role(db, channel, actor, operator_only=True) \
            if link and link.workspace_id == workspace_id and channel.deleted_at is None else None
        if role is None:
            raise HTTPException(404, "Conversation not found")
        request_id = str(body.request_id)
        existing = db.scalar(select(WhatsAppMessage).where(WhatsAppMessage.channel_id == thread.channel_id,
                                                           WhatsAppMessage.request_id == request_id))
        if existing is not None:
            sent_template = (existing.details or {}).get("template")
            same = (existing.thread_id, existing.sender_id, sent_template) == (
                thread.id, actor.id, body.template.model_dump() if body.template else None,
            ) and (body.text is None or existing.text == body.text)
            if not same:
                raise HTTPException(409, "This request id was already used for a different message")
            return message_view(existing)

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
        decision = check("whatsapp", body.outbound(), facts)
        if not decision.allowed:
            raise HTTPException(422, {"reasons": list(decision.reasons), "alternatives": list(decision.alternatives)})
        token = unseal(account)["access_token"]
        row = WhatsAppMessage(
            channel_id=thread.channel_id, thread_id=thread.id, wamid=None, request_id=request_id, sender_id=actor.id,
            role="assistant", message_type="text" if body.template is None else "template",
            text=body.text if body.template is None else f"[template {body.template.name}]",
            status="sending", details=body.details(), occurred_at=at, received_at=at,
        )
        db.add(row)
        db.flush()
        return Reservation(row.id, token, number.phone_number_id, payload_for(thread.wa_id, body))


async def post_message(token: str, phone_number_id: str, payload: dict, *,
                       transport: httpx.AsyncBaseTransport | None = None) -> tuple[str, str | None, int | None]:
    """Returns (accepted|failed|unconfirmed, wamid, Meta error code). Never retries: Meta may already have sent it."""
    try:
        async with asyncio.timeout(15), httpx.AsyncClient(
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
    reservation = await asyncio.to_thread(reserve, workspace_id, thread_id, body, user)
    if not isinstance(reservation, Reservation):
        return reservation
    status, wamid, code = await post_message(reservation.token, reservation.phone_number_id, reservation.payload)
    return await asyncio.to_thread(finish, reservation.message_id, status, wamid, code)
