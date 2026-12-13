"""WhatsApp conversations for staff (PRD P2.4.1, P2.4.2): queue, history, takeover, read markers and response mode.

The shapes match the LINE registry inbox so the unified inbox can render both. Only the operator who took a
conversation over may send to it. Taking over, releasing and sending all lock the number's row, so a reply is never
reserved after another operator took the conversation.

A room answers with AI when its number is connected to a Workspace Team Agent and nobody took the room over or set it
to manual. Taking over or returning the room to AI renews its generation, and binding a team or editing it renews
the agent's, so an AI answer started before a handover is discarded even when the room is back on AI.
"""
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import ForeignKey, String, func, select
from sqlalchemy.orm import Mapped, aliased, mapped_column

from app.auth import get_current_user
from app.convohub_line import public_time
from app.convohub_registry import HubChannel, RegistryBase, Workspace, WorkspaceChannel, channel_role, principal
from app.convohub_whatsapp import (
    SEND_WINDOW, WhatsAppAccount, WhatsAppMedia, WhatsAppMessage, WhatsAppNumber, WhatsAppThread, delivery_status, now,
)
from app.convohub_whatsapp_media import media_status
from app.convohub_whatsapp_send import conversation
from app.db_config import get_db
from app.omnichannel import CAPABILITIES
from app.orm_models import Admin
from app.workspace_teams import TeamDraft, WorkspaceTeam, bindable_teams

router = APIRouter(prefix="/workspaces/{workspace_id}/whatsapp", tags=["convohub"])
numbers_router = APIRouter(prefix="/whatsapp", tags=["convohub"])
REPLIERS = frozenset({"owner", "manager", "operator"})
REPLIED = ("accepted", "delivered", "read")
PAGE = 50
HISTORY_PAGE = 200


class WhatsAppRead(RegistryBase):
    __tablename__ = "convohub_whatsapp_reads"

    thread_id: Mapped[int] = mapped_column(ForeignKey(WhatsAppThread.id, ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey(Admin.id, ondelete="CASCADE"), primary_key=True)
    last_seen_id: Mapped[int]


class WhatsAppAgent(RegistryBase):
    __tablename__ = "servio_workspace_whatsapp_agents"

    channel_id: Mapped[int] = mapped_column(ForeignKey(WhatsAppNumber.channel_id, ondelete="CASCADE"), primary_key=True)
    team_id: Mapped[int] = mapped_column(ForeignKey(WorkspaceTeam.id, ondelete="CASCADE"), index=True)
    generation: Mapped[str] = mapped_column(String(36))


@dataclass(frozen=True)
class ActiveAgent:
    team_id: int
    generation: str
    team: TeamDraft


def active_agent(db, channel_id: int, *, lock_team: bool = False) -> ActiveAgent | None:
    """The Team Agent answering on this number, if it is still bound and usable. Its generation changes with the
    binding and with every edit of the team."""
    link = db.get(WorkspaceChannel, channel_id)
    binding = db.get(WhatsAppAgent, channel_id)
    if link is None or binding is None:
        return None
    query = bindable_teams(link).where(WorkspaceTeam.id == binding.team_id)
    team = db.scalar(query.with_for_update() if lock_team else query)
    if team is None:
        return None
    return ActiveAgent(team.id, f"{binding.generation}:{team.revision}", TeamDraft(name=team.name, members=team.members))


def response_mode(db, thread: WhatsAppThread, agent: ActiveAgent | None) -> Literal["AI", "MANUAL"]:
    if agent is None or thread.mode == "MANUAL" or current_operator(db, thread) is not None:
        return "MANUAL"
    return "AI"


class ModeChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["AI", "MANUAL"]


class ReadThrough(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message_id: int = Field(gt=0)


def number_role(db, workspace_id: int, channel_id: int, actor) -> str:
    link = db.get(WorkspaceChannel, channel_id)
    channel = db.get(HubChannel, channel_id)
    role = channel_role(db, channel, actor, operator_only=True) if (
        link and link.workspace_id == workspace_id and channel.kind == "whatsapp" and channel.deleted_at is None) else None
    if role is None:
        raise HTTPException(404, "WhatsApp number not found")
    return role


def current_operator(db, thread: WhatsAppThread) -> Admin | None:
    """The operator holding the conversation, or None when nobody does or the holder lost reply access."""
    operator = db.get(Admin, thread.operator_id) if thread.operator_id else None
    if operator and channel_role(db, db.get(HubChannel, thread.channel_id), operator, operator_only=True) in REPLIERS:
        return operator
    return None


def title(thread: WhatsAppThread) -> str:
    return thread.display_name or f"+{thread.wa_id}"


def window_closes_at(db, thread_id: int) -> datetime | None:
    last = db.scalar(select(func.max(WhatsAppMessage.occurred_at)).where(
        WhatsAppMessage.thread_id == thread_id, WhatsAppMessage.role == "user"))
    return last + CAPABILITIES["whatsapp"].session_window if last else None


@numbers_router.get("/channels")
def my_numbers(user: str = Depends(get_current_user)):
    """Every connected WhatsApp number the user has a role on, across Workspaces, for the unified inbox."""
    with get_db() as db:
        actor = principal(db, user)
        rows = db.execute(select(HubChannel, WhatsAppNumber, WhatsAppAccount, Workspace).join(
            WhatsAppNumber, WhatsAppNumber.channel_id == HubChannel.id,
        ).join(WhatsAppAccount, WhatsAppAccount.id == WhatsAppNumber.account_id).join(
            Workspace, Workspace.id == WhatsAppAccount.workspace_id,
        ).where(HubChannel.deleted_at.is_(None), WhatsAppNumber.phone_number_id.is_not(None),
                WhatsAppAccount.deleted_at.is_(None)).order_by(Workspace.name, HubChannel.name, HubChannel.id))
        items = []
        for channel, number, account, workspace in rows:
            role = channel_role(db, channel, actor, operator_only=True)
            if role is not None:
                items.append({"workspace_id": workspace.id, "workspace_name": workspace.name, "channel_id": channel.id,
                              "name": channel.name, "display_phone_number": number.display_phone_number,
                              "account_id": account.id, "account_name": account.name, "enabled": account.enabled,
                              "role": role})
        return items


@router.get("/channels/{channel_id}/conversations")
def queue(workspace_id: int, channel_id: int, before: int | None = Query(None, gt=0),
          user: str = Depends(get_current_user)):
    with get_db() as db:
        actor = principal(db, user)
        number_role(db, workspace_id, channel_id, actor)
        latest = select(func.max(WhatsAppMessage.id)).where(
            WhatsAppMessage.thread_id == WhatsAppThread.id).correlate(WhatsAppThread).scalar_subquery()
        replied = aliased(WhatsAppMessage)
        last_reply = select(func.max(replied.id)).where(
            replied.thread_id == WhatsAppThread.id, replied.role == "assistant", replied.status.in_(REPLIED),
        ).correlate(WhatsAppThread).scalar_subquery()
        incoming = aliased(WhatsAppMessage)
        counts = select(func.count(incoming.id)).where(
            incoming.thread_id == WhatsAppThread.id, incoming.role == "user").correlate(WhatsAppThread, WhatsAppRead)
        waiting = counts.where(incoming.id > func.coalesce(last_reply, 0)).scalar_subquery()
        unread = counts.where(incoming.id > func.coalesce(WhatsAppRead.last_seen_id, 0)).scalar_subquery()
        query = select(WhatsAppThread, WhatsAppMessage.id, WhatsAppMessage.occurred_at,
                       func.substr(WhatsAppMessage.text, 1, 160), waiting, unread).join(
            WhatsAppMessage, WhatsAppMessage.id == latest,
        ).outerjoin(
            WhatsAppRead, (WhatsAppRead.thread_id == WhatsAppThread.id) & (WhatsAppRead.user_id == actor.id),
        ).where(WhatsAppThread.channel_id == channel_id)
        if before:
            query = query.where(WhatsAppMessage.id < before)
        rows = list(db.execute(query.order_by(WhatsAppMessage.id.desc()).limit(PAGE + 1)))
        agent = active_agent(db, channel_id)
        items = []
        for thread, _, at, text, waiting_count, unread_count in rows[:PAGE]:
            operator = current_operator(db, thread)
            items.append({"id": thread.id, "mode": response_mode(db, thread, agent),
                          "operator": operator.username if operator else None,
                          "last_message": text, "last_at": public_time(at), "title": title(thread),
                          "source_kind": "user", "waiting_count": waiting_count, "unread_count": unread_count})
        return {"items": items, "next_before": rows[PAGE - 1][1] if len(rows) > PAGE else None}


def attachment(media: WhatsAppMedia | None) -> dict | None:
    if media is None:
        return None
    return {"kind": "image" if media.kind == "image" else "file", "name": media.name,
            "status": media_status(media), "size": media.size}


@router.get("/threads/{thread_id}")
def history(workspace_id: int, thread_id: int, before: int | None = Query(None, gt=0),
            anchor: int | None = Query(None, gt=0), user: str = Depends(get_current_user)):
    with get_db() as db:
        actor = principal(db, user)
        thread, role = conversation(db, workspace_id, thread_id, actor)
        operator = current_operator(db, thread)
        query = select(WhatsAppMessage, WhatsAppMedia).outerjoin(
            WhatsAppMedia, WhatsAppMedia.message_id == WhatsAppMessage.id).where(WhatsAppMessage.thread_id == thread.id)
        if anchor:
            source = db.get(WhatsAppMessage, anchor)
            if source is None or source.thread_id != thread.id:
                raise HTTPException(404, "Source message not found")
            query = query.where(WhatsAppMessage.id <= anchor)
        if before:
            query = query.where(WhatsAppMessage.id < before)
        rows = list(db.execute(query.order_by(WhatsAppMessage.id.desc()).limit(HISTORY_PAGE + 1)))
        page = list(reversed(rows[:HISTORY_PAGE]))
        senders = {row.sender_id for row, _ in page if row.sender_id}
        names = dict(db.execute(select(Admin.id, Admin.username).where(Admin.id.in_(senders))).tuples().all()) if senders else {}
        closes = window_closes_at(db, thread.id)
        agent = active_agent(db, thread.channel_id)
        mode = response_mode(db, thread, agent)
        return {"mode": mode, "operator": operator.username if operator else None,
                "can_operate": role in REPLIERS,
                "can_enable_ai": bool(role in REPLIERS and agent and mode == "MANUAL"
                                      and (operator is None or operator.id == actor.id)),
                "can_reply": role in REPLIERS and operator is not None and operator.id == actor.id,
                "title": title(thread), "source_kind": "user", "note_count": 0,
                "window_closes_at": public_time(closes) if closes else None,
                "messages": [{"id": row.id, "role": row.role, "sender": names.get(row.sender_id),
                              "text": row.text, "at": public_time(row.occurred_at), "message_type": row.message_type,
                              "delivery_status": delivery_status(row), "attachment": attachment(media)}
                             for row, media in page],
                "next_before": rows[HISTORY_PAGE - 1][0].id if len(rows) > HISTORY_PAGE else None}


def operating(db, workspace_id: int, thread_id: int, user: str):
    actor = principal(db, user)
    thread, role = conversation(db, workspace_id, thread_id, actor, lock=True)
    if role not in REPLIERS:
        raise HTTPException(403, "Conversation access is read-only")
    operator = current_operator(db, thread)
    if operator is not None and operator.id != actor.id:
        raise HTTPException(409, "Another operator is responding")
    if db.scalar(select(WhatsAppMessage.id).where(
            WhatsAppMessage.thread_id == thread.id, WhatsAppMessage.status == "sending",
            WhatsAppMessage.occurred_at > now() - SEND_WINDOW).limit(1)):
        raise HTTPException(409, "A WhatsApp message is still being sent")
    return actor, thread


@router.put("/threads/{thread_id}/mode")
def take_over(workspace_id: int, thread_id: int, action: ModeChange, user: str = Depends(get_current_user)):
    with get_db() as db:
        actor, thread = operating(db, workspace_id, thread_id, user)
        if action.mode == "AI" and active_agent(db, thread.channel_id) is None:
            raise HTTPException(409, "No AI agent is connected to this WhatsApp number")
        thread.operator_id = actor.id if action.mode == "MANUAL" else None
        thread.mode, thread.generation = action.mode, str(uuid4())
    return {"mode": action.mode}


@router.delete("/threads/{thread_id}/operator")
def release(workspace_id: int, thread_id: int, user: str = Depends(get_current_user)):
    with get_db() as db:
        _, thread = operating(db, workspace_id, thread_id, user)
        thread.operator_id = None
        thread.mode = "MANUAL"
    return {"mode": "MANUAL"}


@router.put("/threads/{thread_id}/read")
def mark_read(workspace_id: int, thread_id: int, action: ReadThrough, user: str = Depends(get_current_user)):
    with get_db() as db:
        actor = principal(db, user)
        thread, _ = conversation(db, workspace_id, thread_id, actor, lock=True)
        message = db.get(WhatsAppMessage, action.message_id)
        if message is None or message.thread_id != thread.id:
            raise HTTPException(404, "Message not found")
        receipt = db.get(WhatsAppRead, (thread.id, actor.id))
        if receipt is None:
            db.add(WhatsAppRead(thread_id=thread.id, user_id=actor.id, last_seen_id=message.id))
        else:
            receipt.last_seen_id = max(receipt.last_seen_id, message.id)
    return {"status": "saved"}
