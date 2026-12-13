"""Team-scoped LINE pilot shared by the webhook and ConvoHub operator API."""
import asyncio
import base64
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from pydantic import ConfigDict
from sqlalchemy import func, or_, select

from app import convohub_s3
from app.convohub_inbox import ModeAction, ReplyAction, require_operator
from app.convohub_line_models import LineEntry, LineThread
from app.convohub_line_transport import deliver, download_photo, signed, valid_id
from app.convohub_media import image_preview, preview_bytes
from app.db_config import get_db
from app.orm_models import ChannelConfig
from app.session_manager import session_manager

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/team-agents/{team_id}/convohub/line-channels/{channel_id}", tags=["convohub"])
WEBHOOK_LIMIT = 1024 * 1024
DELIVERY_WINDOW = timedelta(seconds=30)
PHOTO_WINDOW = timedelta(seconds=90)


@dataclass(frozen=True)
class Account:
    channel_id: int
    key: str
    token: str
    secret: str
    bot_id: str


def pilot_enabled(team_id: int) -> bool:
    return os.getenv("CONVOHUB_LINE_TEAM_ID", "").strip() == str(team_id)


def configured_bot_id(settings: dict) -> str:
    value = settings.get("bot_user_id") or os.getenv("CONVOHUB_LINE_BOT_USER_ID", "")
    return value if valid_id(value) else ""


def get_account(db, team_id: int, channel_id: int | None = None, *, lock=False) -> Account:
    if not pilot_enabled(team_id):
        raise HTTPException(404, "LINE pilot is disabled for this team")
    query = select(ChannelConfig).where(ChannelConfig.team_agent_id == team_id, ChannelConfig.type == "line")
    if channel_id is not None:
        query = query.where(ChannelConfig.id == channel_id)
    row = db.scalar(query.with_for_update() if lock else query)
    settings = (row.config or {}) if row else {}
    bot_id = configured_bot_id(settings)
    channel_key, token, secret = (settings.get(key) for key in (
        "channel_id", "channel_access_token", "channel_secret",
    ))
    if not row or not row.is_active or not bot_id or not valid_id(channel_key) or not all(
        isinstance(value, str) and value.strip() for value in (token, secret)
    ):
        raise HTTPException(404, "LINE channel is unavailable")
    # The OA identity isolates old history when an existing config row is repointed.
    return Account(row.id, f"{channel_key}:{bot_id}", token.strip(), secret.strip(), bot_id)


def now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def event_time(event: dict) -> datetime:
    timestamp = event.get("timestamp")
    try:
        if type(timestamp) is int:
            return datetime.fromtimestamp(timestamp / 1000, timezone.utc).replace(tzinfo=None)
    except (ValueError, OverflowError, OSError):
        pass
    return now()


def public_time(value: datetime) -> str:
    return value.replace(tzinfo=timezone.utc).isoformat()


def thread_query(account: Account):
    return select(LineThread).where(LineThread.channel_id == account.channel_id, LineThread.account == account.key)


def require_thread(db, account, thread_id, *, lock=False):
    query = thread_query(account).where(LineThread.id == thread_id)
    thread = db.scalar(query.with_for_update() if lock else query)
    if thread is None:
        raise HTTPException(404, "Conversation not found")
    return thread


def store_event(db, account: Account, event: object):
    if not isinstance(event, dict) or event.get("mode") != "active":
        return None
    source = event.get("source")
    if not isinstance(source, dict) or source.get("type") != "user" or not valid_id(source.get("userId")):
        return None
    customer = source["userId"]
    event_id = event.get("webhookEventId")
    if not valid_id(event_id):
        return None
    event_type = event.get("type")
    message = event.get("message" if event_type == "message" else "unsend")
    if not isinstance(message, dict):
        return None
    provider_id = message.get("id" if event_type == "message" else "messageId")
    message_type = message.get("type")
    if not valid_id(provider_id) or (
        event_type != "unsend" and (event_type != "message" or message_type not in ("text", "image", "sticker"))
    ):
        return None
    value = message.get("text") if message_type == "text" else ""
    if not isinstance(value, str) or (message_type == "text" and not value.strip()):
        return None

    thread = db.scalar(thread_query(account).where(LineThread.customer_id == customer).with_for_update())
    if thread is None:
        thread = LineThread(channel_id=account.channel_id, account=account.key, customer_id=customer)
        db.add(thread)
        db.flush()
    row = db.scalar(select(LineEntry).where(LineEntry.thread_id == thread.id, or_(
        LineEntry.provider_message_id == provider_id, LineEntry.event_id == event_id,
    )))
    if event_type == "unsend":
        if row is None:
            db.add(LineEntry(thread_id=thread.id, provider_message_id=provider_id, event_id=event_id,
                             role="user", status="removed", at=event_time(event)))
            return ("removed", None)
        if row.status == "removed":
            # Repeated unsend can finish deletion after a transient S3 failure.
            return ("removed", row.image_key) if row.image_key else None
        row.text = ""
        row.status = "removed"
        thread.revision += 1
        return ("removed", row.image_key)
    if row is not None:
        return None
    status = "photo_pending" if message_type == "image" else "received"
    content = value[:2000] if message_type == "text" else "[LINE Sticker]" if message_type == "sticker" else "[image]"
    row = LineEntry(thread_id=thread.id, event_id=event_id, provider_message_id=provider_id,
                    role="user", text=content, status=status, at=event_time(event))
    db.add(row)
    db.flush()
    token = event.get("replyToken")
    if message_type == "image":
        return ("photo", thread.id, row.id, provider_id)
    if message_type == "text" and thread.mode == "AI" and valid_id(token):
        return ("ai", thread.id, row.id, thread.revision, token)
    return ("received",)


def persist_webhook(team_id: int, raw: bytes, signature: str):
    """The signature is checked before the channel row lock, so unsigned floods cannot hold it."""
    with get_db() as db:
        if not signed(raw, signature, get_account(db, team_id).secret):
            raise HTTPException(401, "Invalid LINE signature")
    with get_db() as db:
        account = get_account(db, team_id, lock=True)
        # The secret may have been rotated since the unlocked check.
        if not signed(raw, signature, account.secret):
            raise HTTPException(401, "Invalid LINE signature")
        try:
            payload = json.loads(raw)
        except (ValueError, RecursionError):
            raise HTTPException(400, "Invalid LINE payload") from None
        if not isinstance(payload, dict) or payload.get("destination") != account.bot_id:
            raise HTTPException(403, "LINE destination does not match this account")
        events = payload.get("events")
        if not isinstance(events, list) or len(events) > 100:
            raise HTTPException(400, "Invalid LINE events")
        tasks = [task for event in events if (task := store_event(db, account, event)) is not None]
        row = db.get(ChannelConfig, account.channel_id)
        updates = {"convohub_last_webhook_at": public_time(now())}
        if any(task[0] in ("received", "photo", "ai") for task in tasks):
            updates["convohub_last_message_at"] = updates["convohub_last_webhook_at"]
        row.config = {**(row.config or {}), **updates}
    return account.channel_id, account.key, tasks


async def receive_webhook(team_id: int, request: Request, background: BackgroundTasks):
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > WEBHOOK_LIMIT:
            raise HTTPException(413, "LINE payload is too large")
        raw.extend(chunk)
    channel_id, account_key, tasks = await asyncio.to_thread(
        persist_webhook, team_id, bytes(raw), request.headers.get("X-Line-Signature", ""),
    )
    if tasks:
        background.add_task(session_manager.broadcast_sessions_list)
    for task in tasks:
        if task[0] == "photo":
            background.add_task(save_inbound_photo, team_id, channel_id, account_key, *task[1:])
        elif task[0] == "ai":
            background.add_task(reply_as_agent, team_id, channel_id, account_key, *task[1:])
        elif task[0] == "removed" and task[1]:
            background.add_task(erase_photo, task[1])
    return {"success": True, "channel": "line", "events_processed": len(tasks)}


async def erase_photo(key: str):
    try:
        await asyncio.to_thread(convohub_s3.delete_photo, key)
    except Exception:
        logger.warning("LINE photo removal is pending storage cleanup")
        return
    with get_db() as db:
        row = db.scalar(select(LineEntry).where(LineEntry.image_key == key, LineEntry.status == "removed").with_for_update())
        if row is not None:
            row.image_key = None


async def save_inbound_photo(team_id, channel_id, key_at_ingest, thread_id, entry_id, provider_id):
    key = f"convohub/line/{team_id}/{channel_id}/{thread_id}/{entry_id}"
    status = "photo_failed"
    put_attempted = False
    try:
        with get_db() as db:
            account = get_account(db, team_id, channel_id)
            entry = db.get(LineEntry, entry_id)
            if account.key != key_at_ingest or entry is None or entry.status != "photo_pending":
                return
        data = await download_photo(account.token, provider_id)
        from app.local_image_rag import validated_image
        _, mime = await asyncio.to_thread(validated_image, data)
        put_attempted = True
        await asyncio.to_thread(convohub_s3.store_photo, key, data, mime)
        status = "photo_ready"
    except Exception:
        logger.warning("LINE photo could not be stored")
    removed = False
    with get_db() as db:
        entry = db.scalar(select(LineEntry).where(LineEntry.id == entry_id, LineEntry.thread_id == thread_id).with_for_update())
        if entry is not None and entry.status == "photo_pending":
            entry.status = status
            if put_attempted:
                entry.image_key = key
        else:
            removed = True
            if entry is not None and put_attempted:
                entry.image_key = key
    if removed and put_attempted:
        await erase_photo(key)
    await session_manager.broadcast_sessions_list()


def pending_delivery(db, thread_id: int) -> bool:
    pending = list(db.scalars(select(LineEntry).where(
        LineEntry.thread_id == thread_id, LineEntry.status == "sending",
    )))
    cutoff = now() - DELIVERY_WINDOW
    for row in pending:
        if row.at < cutoff:
            row.status = "unconfirmed"
    return any(row.status == "sending" for row in pending)


async def agent_reply(team_id: int, context: list) -> str:
    from app.agent_config import get_runtime_starting_agent
    from app.agent_execution import execution_scope, run_agent, runtime_secrets
    from app.tool_execution import redact

    agent = get_runtime_starting_agent(team_id)
    with execution_scope(agent):
        result = await run_agent(agent, context)
    return redact(str(result.final_output or "").strip(), runtime_secrets(agent))[:2000]


async def reply_as_agent(team_id, channel_id, key_at_ingest, thread_id, inbound_id, revision, reply_token):
    try:
        with get_db() as db:
            account = get_account(db, team_id, channel_id)
            if account.key != key_at_ingest:
                return
            thread = require_thread(db, account, thread_id)
            if thread.mode != "AI" or thread.revision != revision:
                return
            rows = list(db.scalars(select(LineEntry).where(
                LineEntry.thread_id == thread_id, LineEntry.id <= inbound_id,
                LineEntry.status.in_(("received", "accepted")),
            ).order_by(LineEntry.id.desc()).limit(25)))
            context = [{"role": row.role, "content": row.text} for row in reversed(rows)]
        async with asyncio.timeout(25):
            answer = await agent_reply(team_id, context)
        if not answer:
            return
        with get_db() as db:
            account = get_account(db, team_id, channel_id)
            if account.key != key_at_ingest:
                return
            thread = require_thread(db, account, thread_id, lock=True)
            inbound = db.get(LineEntry, inbound_id)
            latest = db.scalar(select(func.max(LineEntry.id)).where(
                LineEntry.thread_id == thread_id, LineEntry.role == "user", LineEntry.status != "removed",
            ))
            if (thread.mode != "AI" or thread.revision != revision or pending_delivery(db, thread_id)
                    or inbound is None or inbound.status != "received" or latest != inbound_id):
                return
            outgoing = LineEntry(thread_id=thread_id, role="assistant", sender="AI",
                                 text=answer, status="sending", at=now())
            db.add(outgoing)
            db.flush()
            outgoing_id = outgoing.id
        status = await deliver(account.token, answer, reply_token=reply_token)
        await finish_delivery(outgoing_id, status)
    except Exception:
        logger.warning("LINE agent response could not complete")


async def finish_delivery(entry_id: int, status: str):
    with get_db() as db:
        row = db.scalar(select(LineEntry).where(LineEntry.id == entry_id).with_for_update())
        if row is not None and row.status in ("sending", "unconfirmed"):
            row.status = status
    await session_manager.broadcast_sessions_list()


def public_status(row: LineEntry):
    age = now() - row.at
    if row.status == "sending" and age > DELIVERY_WINDOW:
        return "unconfirmed"
    if row.status == "photo_pending" and age > PHOTO_WINDOW:
        return "photo_failed"
    return row.status


@router.get("/conversations")
def line_queue(team_id: int, channel_id: int, user: str = Depends(require_operator),
               before: int | None = Query(None, gt=0)):
    with get_db() as db:
        account = get_account(db, team_id, channel_id)
        latest = select(func.max(LineEntry.id)).where(
            LineEntry.thread_id == LineThread.id, LineEntry.status != "removed",
        ).correlate(LineThread).scalar_subquery()
        query = thread_query(account).add_columns(
            LineEntry.id, LineEntry.at, func.substr(LineEntry.text, 1, 160),
        ).join(LineEntry, LineEntry.id == latest)
        if before:
            query = query.where(LineEntry.id < before)
        rows = list(db.execute(query.order_by(LineEntry.id.desc()).limit(51)))
        return {
            "items": [{"id": thread.id, "mode": thread.mode, "operator": thread.operator,
                       "last_message": text, "last_at": public_time(at)} for thread, _, at, text in rows[:50]],
            "next_before": rows[49][1] if len(rows) > 50 else None,
        }


@router.get("/conversations/{thread_id}")
def line_history(team_id: int, channel_id: int, thread_id: int, user: str = Depends(require_operator),
                 before: int | None = Query(None, gt=0)):
    with get_db() as db:
        thread = require_thread(db, get_account(db, team_id, channel_id), thread_id)
        query = select(LineEntry).where(LineEntry.thread_id == thread.id, LineEntry.status != "removed")
        if before:
            query = query.where(LineEntry.id < before)
        rows = list(db.scalars(query.order_by(LineEntry.id.desc()).limit(201)))
        return {
            "mode": thread.mode, "operator": thread.operator,
            "can_reply": thread.mode == "MANUAL" and thread.operator == user,
            "messages": [{"id": row.id, "role": row.role, "sender": row.sender, "text": row.text,
                          "at": public_time(row.at), "has_image": row.status == "photo_ready",
                          "delivery_status": public_status(row)} for row in reversed(rows[:200])],
            "next_before": rows[199].id if len(rows) > 200 else None,
        }


@router.put("/conversations/{thread_id}/mode")
async def line_mode(team_id: int, channel_id: int, thread_id: int, action: ModeAction,
                    user: str = Depends(require_operator)):
    with get_db() as db:
        thread = require_thread(db, get_account(db, team_id, channel_id), thread_id, lock=True)
        if thread.operator not in (None, user) or pending_delivery(db, thread_id):
            raise HTTPException(409, "Conversation is owned by another operator or sending a reply")
        thread.mode, thread.operator = action.mode, user if action.mode == "MANUAL" else None
        thread.revision += 1
    await session_manager.broadcast_sessions_list()
    return {"mode": action.mode}


@router.delete("/conversations/{thread_id}/operator")
async def line_release(team_id: int, channel_id: int, thread_id: int, user: str = Depends(require_operator)):
    with get_db() as db:
        thread = require_thread(db, get_account(db, team_id, channel_id), thread_id, lock=True)
        if thread.mode != "MANUAL" or thread.operator != user or pending_delivery(db, thread_id):
            raise HTTPException(409, "Conversation cannot be released")
        thread.operator = None
        thread.revision += 1
    await session_manager.broadcast_sessions_list()
    return {"mode": "MANUAL"}


class LineReply(ReplyAction):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID


@router.post("/conversations/{thread_id}/replies")
async def line_reply(team_id: int, channel_id: int, thread_id: int, action: LineReply,
                     user: str = Depends(require_operator)):
    request_id = str(action.request_id)
    with get_db() as db:
        account = get_account(db, team_id, channel_id)
        thread = require_thread(db, account, thread_id, lock=True)
        previous = db.scalar(select(LineEntry).where(LineEntry.thread_id == thread_id, LineEntry.request_id == request_id))
        if previous is not None:
            if previous.sender != user or previous.text != action.text:
                raise HTTPException(409, "Reply identifier already in use")
            return {"status": public_status(previous)}
        if thread.mode != "MANUAL" or thread.operator != user or pending_delivery(db, thread_id):
            raise HTTPException(409, "Take over this conversation before replying")
        row = LineEntry(thread_id=thread_id, request_id=request_id, role="assistant", sender=user,
                        text=action.text, status="sending", at=now())
        db.add(row)
        db.flush()
        entry_id, recipient = row.id, thread.customer_id
    status = await deliver(account.token, action.text, recipient=recipient, request_id=request_id)
    await finish_delivery(entry_id, status)
    return {"status": status}


@router.get("/conversations/{thread_id}/messages/{entry_id}/image")
def line_image(team_id: int, channel_id: int, thread_id: int, entry_id: int,
               user: str = Depends(require_operator)):
    with get_db() as db:
        thread = require_thread(db, get_account(db, team_id, channel_id), thread_id)
        key = db.scalar(select(LineEntry.image_key).where(
            LineEntry.thread_id == thread.id, LineEntry.id == entry_id, LineEntry.status == "photo_ready",
        ))
    if not key:
        raise HTTPException(404, "Image not found")
    try:
        data = convohub_s3.read_photo(key)
        mime = "image/png" if data.startswith(b"\x89PNG") else "image/jpeg"
        preview = preview_bytes(image_preview(f"data:{mime};base64," + base64.b64encode(data).decode("ascii")))
    except Exception:
        raise HTTPException(503, "Image is unavailable") from None
    if preview is None:
        raise HTTPException(503, "Image is unavailable")
    with get_db() as db:
        thread = require_thread(db, get_account(db, team_id, channel_id), thread_id)
        current = db.scalar(select(LineEntry.image_key).where(
            LineEntry.thread_id == thread.id, LineEntry.id == entry_id, LineEntry.status == "photo_ready",
        ))
    if current != key:
        raise HTTPException(404, "Image not found")
    return Response(preview, media_type="image/jpeg", headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
    })
