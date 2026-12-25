"""ConvoHub inbox for Servio Web Chat channels."""
import asyncio
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import case, func, inspect, select
from sqlalchemy.orm import aliased

from app.auth import get_current_user
from app.channel_overview import FIELDS as MESSAGING_FIELDS
from app.carousel_marker import MARKER
from app.convohub_media import preview_bytes
from app.convohub_products import restore_carousel
from app.convohub_registry import WorkspaceWebSource
from app.database import has_team_access
from app.db_config import get_db
from app.omnichannel_consent import channel_consent
from app.omnichannel_policy import Decision, Outbound, SendFacts, check, refusal
from app.orm_models import ApiKey, ChannelConfig, Conversation, ConversationMessage
from app.session_manager import SessionInfo, session_manager

router = APIRouter(prefix="/team-agents/{team_id}/convohub", tags=["convohub"])
CHAT_CHANNEL = "web_widget"
PAGE_SIZE = 50
MESSAGE_LIMIT = 200


def require_operator(team_id: int, user: str = Depends(get_current_user)) -> str:
    if not has_team_access(user, team_id, "operator"):
        raise HTTPException(403, "You do not have access to this Team Agent")
    return user


def live_chat(conversation: Conversation):
    live = session_manager.sessions.get(conversation.session_id)
    if (
        live is not None
        and live.team_agent_id == conversation.team_agent_id
        and live.api_key_id == conversation.api_key_id
        and live.channel_type == CHAT_CHANNEL
        and conversation.session_id in session_manager.active_helpers
    ):
        return live
    return None


def web_send_check(live: SessionInfo, sender: str) -> Decision:
    """The pre-send policy for a live Web Chat session; consent applies when the widget belongs to a Workspace."""
    with get_db() as db:
        # The Workspace registry is installed separately; a deployment without it keeps today's Web Chat replies.
        registry = inspect(db.get_bind()).has_table(WorkspaceWebSource.__tablename__)
        channel_id = db.scalar(select(WorkspaceWebSource.channel_id).where(
            WorkspaceWebSource.api_key_id == live.api_key_id, WorkspaceWebSource.enabled.is_(True),
        )) if live.api_key_id and registry else None
        consent = channel_consent(db, channel_id, live.channel_user_id or live.session_id) if channel_id else "unknown"
    return check("web_chat", Outbound("text"), SendFacts(
        sender=sender, consent=consent, now=datetime.utcnow(), session_open=True))


def conversation_summary(conversation: Conversation, preview: str | None, time: datetime | None, opening: str | None = None):
    live = live_chat(conversation)
    return {
        "id": conversation.id,
        "title": " ".join((opening or "").split())[:80] or None,
        "last_message": (preview or "")[:160],
        "last_at": (time or conversation.started_at).isoformat(),
        "mode": live.mode if live else "OFFLINE",
        "operator": live.operator_username if live else None,
    }


@router.get("/channels")
def channels(team_id: int, user: str = Depends(require_operator)):
    # Select only public labels and IDs, never load an API key into the response.
    with get_db() as db:
        rows = db.execute(select(ApiKey.id, ApiKey.name, ApiKey.is_active, ApiKey.expires_at).where(
            ApiKey.team_agent_id == team_id, ApiKey.channel_type == CHAT_CHANNEL,
        ).order_by(ApiKey.name, ApiKey.id)).all()
        messaging = db.execute(select(
            ChannelConfig.id, ChannelConfig.name, ChannelConfig.type,
            ChannelConfig.is_active, ChannelConfig.config,
        ).where(ChannelConfig.team_agent_id == team_id, ChannelConfig.type.in_(MESSAGING_FIELDS))
            .order_by(ChannelConfig.name, ChannelConfig.id)).all()
    now = datetime.utcnow()
    web = [
        {"id": row.id, "name": row.name, "channel_type": CHAT_CHANNEL, "active": bool(row.is_active and (
            row.expires_at is None or row.expires_at > now
        ))}
        for row in rows
    ]
    external = []
    from app.convohub_line import configured_bot_id, pilot_enabled

    for row in messaging:
        configuration = row.config or {}
        required = [bool(configuration.get(field)) for field in MESSAGING_FIELDS[row.type]]
        if not row.is_active and not any(required):
            continue
        active = bool(row.is_active and all(required))
        channel = {"id": row.id, "name": row.name, "channel_type": row.type, "active": active}
        if row.type == "line" and active and pilot_enabled(team_id) and configured_bot_id(configuration):
            channel["inbox_available"] = True
        external.append(channel)
    return web + external


def channel_filter(team_id: int, channel_id: int):
    return (
        Conversation.team_agent_id == team_id,
        Conversation.api_key_id == channel_id,
        Conversation.channel_type == CHAT_CHANNEL,
    )


def check_channel(db, team_id: int, channel_id: int):
    if db.scalar(select(ApiKey.id).where(
        ApiKey.id == channel_id, ApiKey.team_agent_id == team_id, ApiKey.channel_type == CHAT_CHANNEL,
    )) is None:
        raise HTTPException(404, "Channel not found")


@router.get("/channels/{channel_id}/conversations")
def conversations(
    team_id: int, channel_id: int, user: str = Depends(require_operator),
    before: int | None = Query(None, gt=0), active_only: bool = False,
):
    latest = select(ConversationMessage.id).where(
        ConversationMessage.conversation_id == Conversation.id,
        ConversationMessage.role.in_(("user", "assistant")),
    ).order_by(ConversationMessage.id.desc()).limit(1).correlate(Conversation).scalar_subquery()
    preview = case(
        (ConversationMessage.role == "assistant", func.replace(ConversationMessage.content, MARKER, "")),
        else_=ConversationMessage.content,
    )
    opening_message = aliased(ConversationMessage)
    # The customer's first message names the room better than its number.
    opening = select(func.substr(opening_message.content, 1, 200)).where(
        opening_message.conversation_id == Conversation.id, opening_message.role == "user",
    ).order_by(opening_message.id).limit(1).correlate(Conversation).scalar_subquery()
    query = select(Conversation, func.substr(preview, 1, 160), ConversationMessage.timestamp).join(
        ConversationMessage, ConversationMessage.id == latest,
    ).where(*channel_filter(team_id, channel_id))
    if before is not None:
        query = query.where(ConversationMessage.id < before)
    with get_db() as db:
        check_channel(db, team_id, channel_id)
        query = query.add_columns(ConversationMessage.id, opening).order_by(ConversationMessage.id.desc())
        active_sessions = [
            session.session_id for session in session_manager.get_all_sessions(team_agent_id=team_id)
            if session.channel_type == CHAT_CHANNEL and session.api_key_id == channel_id
            and session.session_id in session_manager.active_helpers
        ]
        live_rows = list(db.execute(query.where(Conversation.session_id.in_(active_sessions)))) if active_sessions else []
        if active_only:
            return {"items": [conversation_summary(record, preview, timestamp, first)
                              for record, preview, timestamp, _, first in live_rows if live_chat(record)], "next_before": None}
        rows = list(db.execute(query.limit(PAGE_SIZE + 1)))
        page = rows[:PAGE_SIZE]
        if before is None:
            # A connected customer whose last message is older than the first page must still reach the queue.
            shown = {record.id for record, *_ in page}
            page += [row for row in live_rows if row[0].id not in shown and live_chat(row[0])]
        return {
            "items": [conversation_summary(record, preview, timestamp, first) for record, preview, timestamp, _, first in page],
            "next_before": rows[PAGE_SIZE - 1][3] if len(rows) > PAGE_SIZE else None,
        }


def get_conversation(db, team_id: int, channel_id: int, conversation_id: int) -> Conversation:
    check_channel(db, team_id, channel_id)
    result = db.scalar(select(Conversation).where(*channel_filter(team_id, channel_id), Conversation.id == conversation_id))
    if result is None:
        raise HTTPException(404, "Conversation not found")
    return result


@router.get("/channels/{channel_id}/conversations/{conversation_id}")
def conversation(
    team_id: int, channel_id: int, conversation_id: int, user: str = Depends(require_operator),
    before: int | None = Query(None, gt=0),
):
    with get_db() as db:
        record = get_conversation(db, team_id, channel_id, conversation_id)
        query = select(
            ConversationMessage.id, ConversationMessage.role, ConversationMessage.content,
            ConversationMessage.timestamp, ConversationMessage.agent_name,
            ConversationMessage.tool_calls["convohub_image"]["kind"].as_string().label("image_kind"),
            ConversationMessage.tool_calls["convohub_carousel"].label("carousel"),
        ).where(
            ConversationMessage.conversation_id == record.id,
            ConversationMessage.role.in_(("user", "assistant")),
        )
        if before is not None:
            query = query.where(ConversationMessage.id < before)
        messages = list(db.execute(query.order_by(ConversationMessage.id.desc()).limit(MESSAGE_LIMIT + 1)))
        summary = conversation_summary(record, None, None)
        live = live_chat(record)
        return {
            "pending_operator": live.pending_operator if live else None,
            "mode": summary["mode"], "operator": summary["operator"],
            "can_reply": summary["operator"] == user and summary["mode"] == "MANUAL",
            "messages": [{
                "id": message.id, "role": message.role,
                "text": message.content.replace(MARKER, "").rstrip() if message.role == "assistant" else message.content,
                "at": message.timestamp.isoformat(),
                "sender": message.agent_name,
                "has_image": message.role == "user" and message.image_kind == "jpeg",
                "carousel": restore_carousel(message.carousel, team_id) if message.role == "assistant" else None,
            } for message in reversed(messages[:MESSAGE_LIMIT])],
            "next_before": messages[MESSAGE_LIMIT - 1].id if len(messages) > MESSAGE_LIMIT else None,
        }


@router.get("/channels/{channel_id}/conversations/{conversation_id}/messages/{message_id}/image")
def conversation_image(team_id: int, channel_id: int, conversation_id: int, message_id: int,
                       user: str = Depends(require_operator)):
    with get_db() as db:
        record = get_conversation(db, team_id, channel_id, conversation_id)
        metadata = db.scalar(select(ConversationMessage.tool_calls).where(
            ConversationMessage.id == message_id, ConversationMessage.conversation_id == record.id,
            ConversationMessage.role == "user",
        ))
    data = preview_bytes(metadata)
    if data is None:
        raise HTTPException(404, "Image not found")
    return Response(data, media_type="image/jpeg", headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
    })


class ModeAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["AI", "MANUAL"]


class ReplyAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


def require_live(team_id: int, channel_id: int, conversation_id: int):
    with get_db() as db:
        record = get_conversation(db, team_id, channel_id, conversation_id)
        enabled = db.scalar(select(ApiKey.id).where(
            ApiKey.id == channel_id, ApiKey.team_agent_id == team_id, ApiKey.is_active.is_(True),
            (ApiKey.expires_at.is_(None) | (ApiKey.expires_at > datetime.utcnow())),
        ))
        if enabled is None:
            raise HTTPException(409, "Channel is inactive")
        live = live_chat(record)
    if live is None:
        raise HTTPException(409, "Conversation is offline")
    return live


def finish_takeover(live: SessionInfo) -> None:
    """Only the last stream may transfer this same live session, without yielding."""
    user = live.pending_operator
    if not user or live.reply_busy:
        return
    socket = live.pending_socket
    live.pending_operator = live.pending_socket = None
    via = None
    if socket is not None:
        via = next((ws for ws in session_manager.admin_connections.get(live.session_id, []) if id(ws) == socket), None)
        if not via or session_manager.monitor_users.get(socket) != (user, live.session_id):
            return
    if (session_manager.sessions.get(live.session_id) is live and live.mode == "AI"
            and live.operator_username is None and live.session_id in session_manager.active_helpers
            and live.team_agent_id is not None and has_team_access(user, live.team_agent_id, "admin" if via else "operator")):
        session_manager.set_mode(live.session_id, "MANUAL", operator=user, via=via)
    elif via and session_manager.sessions.get(live.session_id) is live:
        asyncio.create_task(session_manager.broadcast_mode_update(live.session_id, live.mode))


@router.put("/channels/{channel_id}/conversations/{conversation_id}/mode")
async def change_mode(team_id: int, channel_id: int, conversation_id: int,
                      action: ModeAction, user: str = Depends(require_operator)):
    live = require_live(team_id, channel_id, conversation_id)
    if live.operator_username not in (None, user) or live.pending_operator not in (None, user):
        raise HTTPException(409, "Another operator owns this conversation")
    if live.reply_busy:
        if action.mode == "MANUAL" and live.mode == "AI" and not live.operator_reply_in_progress:
            live.pending_socket = None
            live.pending_operator = user
            return {"mode": "AI", "pending": True}
        raise HTTPException(409, "A reply is in progress. Try again in a moment.")
    session_manager.set_mode(live.session_id, action.mode, operator=user if action.mode == "MANUAL" else None)
    return {"mode": live.mode}


@router.delete("/channels/{channel_id}/conversations/{conversation_id}/operator")
async def release_operator(team_id: int, channel_id: int, conversation_id: int,
                           user: str = Depends(require_operator)):
    live = require_live(team_id, channel_id, conversation_id)
    if live.reply_busy:
        raise HTTPException(409, "A reply is in progress. Try again in a moment.")
    # A team admin or super admin may release another operator's room, so no room stays held after its holder leaves.
    may_release = live.operator_username == user or has_team_access(user, team_id, "admin")
    if live.mode != "MANUAL" or not may_release:
        raise HTTPException(409, "Conversation cannot be released")
    session_manager.set_mode(live.session_id, "MANUAL")
    return {"mode": live.mode}


@router.post("/channels/{channel_id}/conversations/{conversation_id}/replies")
async def reply(team_id: int, channel_id: int, conversation_id: int,
                action: ReplyAction, user: str = Depends(require_operator)):
    live = require_live(team_id, channel_id, conversation_id)
    if live.mode != "MANUAL" or live.operator_username != user or live.reply_busy:
        raise HTTPException(409, "Take over this conversation before replying")
    decision = web_send_check(live, "operator")
    if not decision.allowed:
        raise HTTPException(422, refusal(decision))
    live.operator_reply_in_progress = True
    try:
        await session_manager.send_to_user(live.session_id, action.text)
    except Exception:
        raise HTTPException(502, "Delivery could not be confirmed") from None
    finally:
        live.operator_reply_in_progress = False
    return {"status": "sent"}
