"""Contact consent (PRD P2.3): an append-only record whose latest row is the current state.

Consent belongs to the customer's identity on one provider inside a Workspace, not to a channel row: a number that is
removed and connected again, or a deleted channel, must not forget an opt-out. The channel it was recorded through
is kept as evidence and becomes NULL if that channel is deleted.

Any staff member who can reply may record an opt-out, because that only makes Servio send less. Recording an
opt-in or clearing a record needs the Workspace owner or a manager, and an opt-in needs a note of its evidence.
"""
from datetime import datetime, timezone
import logging
import re
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import CheckConstraint, ForeignKey, Index, String, Text, inspect, select
from sqlalchemy.orm import Mapped, mapped_column

from app.auth import get_current_user
from app.convohub_registry import HubChannel, RegistryBase, Workspace, WorkspaceChannel, channel_role, principal
from app.db_config import get_db
from app.omnichannel import ChannelType
from app.omnichannel_policy import Consent

logger = logging.getLogger(__name__)
CustomerRef = Annotated[str, Path(min_length=1, max_length=128)]
CHANNEL_TYPES = {"line": "line", "whatsapp": "whatsapp", "team_agent": "web_chat"}
# The identity each provider sends in webhooks; staff input is normalized to it before it is stored or looked up.
CONTACT_REF: dict[ChannelType, re.Pattern] = {
    "whatsapp": re.compile(r"[0-9]{5,20}\Z"),
    "line": re.compile(r"U[0-9a-fA-F]{32}\Z"),
    "web_chat": re.compile(r"[A-Za-z0-9_.:@-]{1,128}\Z"),
}
Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class ContactConsent(RegistryBase):
    __tablename__ = "servio_contact_consent"
    __table_args__ = (
        CheckConstraint("state IN ('unknown','opted_in','opted_out')", name="ck_servio_contact_consent_state"),
        CheckConstraint("channel_type IN ('web_chat','line','whatsapp')", name="ck_servio_contact_consent_type"),
        Index("ix_servio_contact_consent_contact", "workspace_id", "channel_type", "customer_ref", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey(Workspace.id, ondelete="RESTRICT"))
    channel_type: Mapped[str] = mapped_column(String(16))
    channel_id: Mapped[int | None] = mapped_column(ForeignKey(HubChannel.id, ondelete="SET NULL"))
    customer_ref: Mapped[str] = mapped_column(String(128))
    state: Mapped[str] = mapped_column(String(16))
    source: Mapped[str] = mapped_column(String(32))
    note: Mapped[str | None] = mapped_column(Text)
    actor_id: Mapped[int | None]
    at: Mapped[datetime]


def contact_ref(channel_type: ChannelType, raw: str) -> str | None:
    ref = re.sub(r"[\s()+-]", "", raw) if channel_type == "whatsapp" else raw.strip()
    return ref if CONTACT_REF[channel_type].fullmatch(ref) else None


def contact(workspace_id: int, channel_type: ChannelType, customer_ref: str):
    ref = contact_ref(channel_type, customer_ref)
    if ref is None:
        raise ValueError(f"not a {channel_type} contact id")
    return (ContactConsent.workspace_id == workspace_id, ContactConsent.channel_type == channel_type,
            ContactConsent.customer_ref == ref), ref


def consent_state(db, workspace_id: int, channel_type: ChannelType, customer_ref: str) -> Consent:
    where, _ = contact(workspace_id, channel_type, customer_ref)
    return db.scalar(select(ContactConsent.state).where(*where).order_by(ContactConsent.id.desc()).limit(1)) or "unknown"


def record_consent(db, channel: HubChannel, workspace_id: int, customer_ref: str, state: Consent, source: str, *,
                   actor_id: int | None = None, note: str | None = None, at: datetime | None = None) -> ContactConsent:
    channel_type = CHANNEL_TYPES[channel.kind]
    _, ref = contact(workspace_id, channel_type, customer_ref)
    row = ContactConsent(workspace_id=workspace_id, channel_type=channel_type, channel_id=channel.id, customer_ref=ref,
                         state=state, source=source, note=note, actor_id=actor_id,
                         at=at or datetime.now(timezone.utc).replace(tzinfo=None))
    db.add(row)
    db.flush()
    return row


installed = False


def consent_installed(db) -> bool:
    """Whether the consent table exists. Without it sends behave as before P2.3.4 instead of failing every reply."""
    global installed
    if not installed:
        installed = inspect(db.get_bind()).has_table(ContactConsent.__tablename__)
        if not installed:
            logger.warning("servio_contact_consent is missing; run scripts/install_convohub_registry_schema.py")
    return installed


def channel_consent(db, channel_id: int, customer_ref: str) -> Consent:
    """Consent for a send through one channel. Channels outside a Workspace and non-person recipients (a LINE group) have none."""
    link = db.get(WorkspaceChannel, channel_id)
    channel = db.get(HubChannel, channel_id)
    if link is None or channel is None or not consent_installed(db):
        return "unknown"
    channel_type = CHANNEL_TYPES[channel.kind]
    if contact_ref(channel_type, customer_ref) is None:
        return "unknown"
    return consent_state(db, link.workspace_id, channel_type, customer_ref)


def provider_consent(db, channel_id: int, customer_ref: str, state: Consent, source: str, at: datetime) -> None:
    """Records what the provider reported (a LINE unfollow or follow) at its event time, without overriding a staff decision.

    An unfollow is recorded once. A later follow clears only an opt-out that came from an unfollow. An event older than
    the latest record (a redelivered or late webhook) changes nothing.
    """
    link = db.get(WorkspaceChannel, channel_id)
    channel = db.get(HubChannel, channel_id)
    if link is None or channel is None or not consent_installed(db):
        return
    where, _ = contact(link.workspace_id, CHANNEL_TYPES[channel.kind], customer_ref)
    latest = db.scalar(select(ContactConsent).where(*where).order_by(ContactConsent.id.desc()).limit(1))
    if latest is not None and latest.at > at:
        return
    if (state == "opted_out" and (latest is None or latest.state != "opted_out")
            or state == "unknown" and latest is not None and latest.source == "line_unfollow"):
        record_consent(db, channel, link.workspace_id, customer_ref, state, source, at=at)


RECORDERS: dict[Consent, frozenset[str]] = {
    "opted_out": frozenset({"owner", "manager", "operator"}),
    "opted_in": frozenset({"owner", "manager"}),
    "unknown": frozenset({"owner", "manager"}),
}

router = APIRouter(prefix="/workspaces/{workspace_id}/channels/{channel_id}/contacts/{customer_ref}/consent")


class ConsentChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    state: Consent
    note: Note | None = None


def contact_role(db, workspace_id: int, channel_id: int, username: str):
    actor = principal(db, username)
    link = db.get(WorkspaceChannel, channel_id)
    channel = db.get(HubChannel, channel_id)
    role = channel_role(db, channel, actor, operator_only=True) \
        if link and link.workspace_id == workspace_id and channel and channel.deleted_at is None else None
    if role is None:
        raise HTTPException(404, "Channel not found")
    return actor, role, channel


def history(db, workspace_id: int, channel: HubChannel, customer_ref: str) -> dict:
    try:
        where, ref = contact(workspace_id, CHANNEL_TYPES[channel.kind], customer_ref)
    except ValueError:
        raise HTTPException(422, "This is not a contact id for this channel") from None
    rows = db.scalars(select(ContactConsent).where(*where).order_by(ContactConsent.id.desc()).limit(20)).all()
    return {
        "customer_ref": ref,
        "state": rows[0].state if rows else "unknown",
        "history": [{"state": row.state, "source": row.source, "note": row.note, "actor_id": row.actor_id,
                     "channel_id": row.channel_id, "at": row.at.replace(tzinfo=timezone.utc).isoformat()}
                    for row in rows],
    }


@router.get("")
def read_consent(workspace_id: int, channel_id: int, customer_ref: CustomerRef, user: str = Depends(get_current_user)):
    with get_db() as db:
        _, _, channel = contact_role(db, workspace_id, channel_id, user)
        return history(db, workspace_id, channel, customer_ref)


@router.put("")
def change_consent(workspace_id: int, channel_id: int, customer_ref: CustomerRef, body: ConsentChange,
                   user: str = Depends(get_current_user)):
    with get_db() as db:
        actor, role, channel = contact_role(db, workspace_id, channel_id, user)
        ref = history(db, workspace_id, channel, customer_ref)["customer_ref"]
        if role not in RECORDERS[body.state]:
            raise HTTPException(403, "Only the Workspace owner or a manager can record this consent")
        if body.state == "opted_in" and not body.note:
            raise HTTPException(422, "Describe the customer's opt-in evidence")
        record_consent(db, channel, workspace_id, ref, body.state, "staff", actor_id=actor.id, note=body.note)
        return history(db, workspace_id, channel, ref)
