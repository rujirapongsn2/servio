"""The messages ConvoSight counts, one row per message with its speaker. The ledger reconciles against this query."""
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException
from sqlalchemy import and_, case, func, or_, select, union_all

from app.convohub_registry_line import HubLineMessage, HubLineThread
from app.convohub_whatsapp import WhatsAppMessage
from app.orm_models import Conversation, ConversationMessage

COUNT_KEYS = ("incoming", "human", "ai")
# A reply counts once the provider accepted it. Only WhatsApp reports the later delivered and read receipts.
REPLIED = ("accepted", "delivered", "read")


def utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def web_clock():
    """Legacy Web Chat writes naive timestamps in the application host's local time."""
    configured = os.getenv("CONVOSIGHT_WEB_TIMEZONE") or os.getenv("TZ")
    localtime = str(Path("/etc/localtime").resolve())
    name = (configured or localtime.partition("/zoneinfo/")[2] or "UTC").lstrip(":")
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        raise HTTPException(503, "Web Chat reporting timezone is unavailable") from None


def report_ledger(db, selected, end, *, include_web):
    """`selected` has channel_id, kind, api_key_id and team_id for each account to read."""
    message = HubLineMessage
    line_rows = (select(
        selected.c.channel_id, selected.c.kind, message.id.label("message_id"),
        message.thread_id, message.at.label("at"),
        case((message.role == "user", "incoming"), (message.request_id.is_not(None), "human"), else_="ai").label("speaker"),
    ).select_from(message).join(HubLineThread).join(selected, selected.c.channel_id == HubLineThread.channel_id)
        .where(selected.c.kind == "line", message.at < end,
               or_(and_(message.role == "user", message.status == "received"),
                   and_(message.role == "assistant", message.status == "accepted"))))

    wa = WhatsAppMessage
    whatsapp_rows = (select(
        selected.c.channel_id, selected.c.kind, wa.id.label("message_id"), wa.thread_id, wa.occurred_at.label("at"),
        case((wa.role == "user", "incoming"), (wa.sender_id.is_not(None), "human"), else_="ai").label("speaker"),
    ).select_from(wa).join(selected, selected.c.channel_id == wa.channel_id)
        .where(selected.c.kind == "whatsapp", wa.occurred_at < end,
               or_(and_(wa.role == "user", wa.status == "received"), and_(wa.role != "user", wa.status.in_(REPLIED)))))
    if not include_web:
        return union_all(line_rows, whatsapp_rows).cte("sight_events")

    web = ConversationMessage
    zone = web_clock()
    if db.bind.dialect.name == "sqlite":
        offset = end.replace(tzinfo=timezone.utc).astimezone(zone).utcoffset() or timedelta()
        at = func.datetime(web.timestamp, f"{-int(offset.total_seconds()):+d} seconds")
        cutoff = end.strftime("%Y-%m-%d %H:%M:%S")
    else:
        at = func.timezone("UTC", func.timezone(zone.key, web.timestamp))
        cutoff = end
    web_rows = (select(
        selected.c.channel_id, selected.c.kind, web.id.label("message_id"),
        web.conversation_id.label("thread_id"), at.label("at"),
        case((web.role == "user", "incoming"), (web.agent_name == "Admin (Manual Mode)", "human"), else_="ai").label("speaker"),
    ).select_from(web).join(Conversation, Conversation.id == web.conversation_id).join(
        selected, and_(selected.c.api_key_id == Conversation.api_key_id, selected.c.team_id == Conversation.team_agent_id),
    ).where(selected.c.kind == "web_chat", Conversation.channel_type == "web_widget",
            web.role.in_(("user", "assistant")), at < cutoff))
    return union_all(line_rows, whatsapp_rows, web_rows).cte("sight_events")
