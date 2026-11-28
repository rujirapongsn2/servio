"""Aggregate communication reporting within Workspace channel permissions."""
import csv
from datetime import datetime, timedelta, timezone
from io import StringIO
import os
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import and_, case, extract, func, literal, or_, select, union_all

from app.auth import get_current_user
from app.convohub_registry import HubChannel, Workspace, WorkspaceAccess, WorkspaceChannel, WorkspaceWebSource, principal
from app.convohub_registry_line import HubLineMessage, HubLineThread, WorkspaceLineReplyTeam
from app.convosight_sources import key_owner
from app.orm_models import ApiKey, Conversation, ConversationMessage, TeamAgent, TeamUserMembership
from app.workspace_teams import WorkspaceTeam
from app.db_config import get_db

router = APIRouter(prefix="/workspaces", tags=["convosight"])
REPORT_ZONE = ZoneInfo("Asia/Bangkok")
Period = Literal["7d", "30d", "90d"]
ChannelFilter = Annotated[int | None, Query(gt=0)]
COUNT_KEYS = ("incoming", "human", "ai")


def authorized_channels(actor_id, workspace_id=None):
    query = (select(HubChannel.id.label("channel_id"), HubChannel.name, WorkspaceChannel.workspace_id,
                    case((HubChannel.kind == "line", "line"), else_="web_chat").label("kind"),
                    WorkspaceWebSource.api_key_id, WorkspaceWebSource.team_id)
             .join(WorkspaceChannel, WorkspaceChannel.channel_id == HubChannel.id)
             .join(Workspace, Workspace.id == WorkspaceChannel.workspace_id)
             .outerjoin(WorkspaceAccess, and_(WorkspaceAccess.channel_id == HubChannel.id,
                                             WorkspaceAccess.user_id == actor_id))
             .outerjoin(WorkspaceWebSource, WorkspaceWebSource.channel_id == HubChannel.id)
             .outerjoin(ApiKey, and_(ApiKey.id == WorkspaceWebSource.api_key_id,
                                    ApiKey.team_agent_id == WorkspaceWebSource.team_id, ApiKey.channel_type == "web_widget"))
             .outerjoin(TeamUserMembership, key_owner(Workspace.owner_id))
             .where(HubChannel.deleted_at.is_(None),
                    or_(HubChannel.kind == "line", and_(HubChannel.kind == "team_agent",
                         WorkspaceWebSource.enabled.is_(True), TeamUserMembership.admin_id.is_not(None))),
                    or_(Workspace.owner_id == actor_id, WorkspaceAccess.role == "manager")))
    if workspace_id is not None:
        query = query.where(WorkspaceChannel.workspace_id == workspace_id)
    return query


def reporting_workspaces(actor_id):
    managed = authorized_channels(actor_id).subquery()
    return select(Workspace.id, Workspace.name, Workspace.owner_id).where(or_(
        Workspace.owner_id == actor_id,
        Workspace.id.in_(select(managed.c.workspace_id)),
    ))


def can_view_convosight(username: str) -> bool:
    with get_db() as db:
        actor = principal(db, username)
        return db.execute(reporting_workspaces(actor.id).limit(1)).first() is not None


@router.get("/convosight")
def available_workspaces(user: str = Depends(get_current_user)):
    with get_db() as db:
        actor = principal(db, user)
        return [{"id": row.id, "name": row.name, **({"can_manage_sources": True} if row.owner_id == actor.id else {})}
                for row in db.execute(reporting_workspaces(actor.id).order_by(Workspace.name, Workspace.id))]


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
    message = HubLineMessage
    line_rows = (select(
        selected.c.channel_id, selected.c.kind, message.id.label("message_id"),
        message.thread_id, message.at.label("at"),
        case((message.role == "user", "incoming"), (message.request_id.is_not(None), "human"), else_="ai").label("speaker"),
    ).select_from(message).join(HubLineThread).join(selected, selected.c.channel_id == HubLineThread.channel_id)
        .where(selected.c.kind == "line", message.at < end,
               or_(and_(message.role == "user", message.status == "received"),
                   and_(message.role == "assistant", message.status == "accepted"))))
    if not include_web:
        return line_rows.cte("sight_events")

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
    return union_all(line_rows, web_rows).cte("sight_events")


def volume_by_day(db, events, start):
    day = (func.date(events.c.at, "+7 hours") if db.bind.dialect.name == "sqlite"
           else func.date(events.c.at + literal(timedelta(hours=7))))
    return db.execute(select(
        events.c.channel_id, day.label("day"),
        *(func.count().filter(events.c.speaker == key).label(key) for key in COUNT_KEYS),
    ).where(events.c.at >= start).group_by(events.c.channel_id, day))


def conversation_stats(db, events, start):
    incoming = events.c.speaker == "incoming"
    threads = (select(
        events.c.channel_id, events.c.thread_id,
        func.min(events.c.message_id).filter(incoming).label("first_inbound"),
        func.max(events.c.message_id).filter(incoming).label("last_inbound"),
        func.max(events.c.message_id).filter(~incoming).label("last_reply"),
        func.count().filter(incoming, events.c.at >= start).label("period_inbound"),
    ).group_by(events.c.channel_id, events.c.thread_id).cte("sight_threads"))
    first = events.alias("first_message")
    reply = events.alias("reply_candidate")
    timing = (select(
        threads.c.channel_id, threads.c.period_inbound, threads.c.last_inbound, threads.c.last_reply,
        first.c.at.label("started"), func.min(reply.c.at).label("answered"),
    ).select_from(threads).join(first, and_(first.c.channel_id == threads.c.channel_id,
                                         first.c.thread_id == threads.c.thread_id,
                                         first.c.message_id == threads.c.first_inbound))
        .outerjoin(reply, and_(reply.c.channel_id == threads.c.channel_id, reply.c.thread_id == threads.c.thread_id,
                              reply.c.message_id > threads.c.first_inbound, reply.c.at >= first.c.at,
                              reply.c.speaker != "incoming", first.c.at >= start))
        .group_by(threads.c.channel_id, threads.c.thread_id, threads.c.period_inbound, threads.c.last_inbound,
                  threads.c.last_reply, first.c.at).subquery())
    delay = ((func.julianday(timing.c.answered) - func.julianday(timing.c.started)) * 86400 if db.bind.dialect.name == "sqlite"
             else extract("epoch", timing.c.answered - timing.c.started))
    return db.execute(select(
        timing.c.channel_id,
        func.count().filter(timing.c.period_inbound > 0).label("conversations"),
        func.count().filter(timing.c.last_inbound > func.coalesce(timing.c.last_reply, 0)).label("awaiting"),
        func.count(timing.c.answered).label("reply_samples"),
        func.sum(delay).label("reply_seconds"),
    ).group_by(timing.c.channel_id))


def team_breakdown(db, selected, events, start):
    accepted = select(events.c.channel_id, events.c.kind, events.c.message_id).where(
        events.c.speaker == "ai", events.c.at >= start,
    ).subquery()
    rows = []
    for kind, team, attribution in (
        ("web_chat", TeamAgent, selected.c.team_id == TeamAgent.id),
        ("line", WorkspaceTeam, and_(WorkspaceLineReplyTeam.team_id == WorkspaceTeam.id,
                                     WorkspaceTeam.workspace_id == selected.c.workspace_id)),
    ):
        query = select(team.id, team.name, func.count().label("ai_replies")).select_from(accepted).join(
            selected, selected.c.channel_id == accepted.c.channel_id,
        ).where(accepted.c.kind == kind)
        if kind == "line":
            query = query.join(WorkspaceLineReplyTeam, WorkspaceLineReplyTeam.message_id == accepted.c.message_id)
        query = query.join(team, attribution).group_by(team.id, team.name).order_by(team.name, team.id)
        rows.extend({"id": row.id, "name": row.name, "kind": kind, "ai": row.ai_replies} for row in db.execute(query))
    return rows


def average(seconds, samples):
    return round(seconds / samples) if samples else None


def make_report(db, user, workspace_id, period, channel_id):
    actor = principal(db, user)
    workspace = db.execute(reporting_workspaces(actor.id).where(Workspace.id == workspace_id)).first()
    if workspace is None:
        raise HTTPException(404, "Workspace report not available")
    scope = authorized_channels(actor.id, workspace_id)
    channels = [{"id": row.channel_id, "name": row.name, "kind": row.kind}
                for row in db.execute(scope.order_by(HubChannel.name, HubChannel.id))]
    if channel_id is not None and all(channel["id"] != channel_id for channel in channels):
        raise HTTPException(404, "Channel report not available")
    selected_ids = [channel["id"] for channel in channels if channel_id is None or channel_id == channel["id"]]
    selected = scope.where(HubChannel.id.in_(selected_ids)).subquery()
    end = utc_now()
    today = end.replace(tzinfo=timezone.utc).astimezone(REPORT_ZONE).date()
    days = int(period[:-1])
    first_day = today - timedelta(days=days - 1)
    start = datetime.combine(first_day, datetime.min.time(), tzinfo=REPORT_ZONE).astimezone(timezone.utc).replace(tzinfo=None)
    daily = {str(first_day + timedelta(days=offset)): dict.fromkeys(COUNT_KEYS, 0) for offset in range(days)}
    counts = {key: dict.fromkeys(COUNT_KEYS, 0) for key in selected_ids}
    events = report_ledger(db, selected, end, include_web=any(channel["kind"] == "web_chat" and channel["id"] in counts for channel in channels))
    for row in volume_by_day(db, events, start):
        bucket = daily[str(row.day)]
        target = counts[row.channel_id]
        for key in COUNT_KEYS:
            bucket[key] += getattr(row, key)
            target[key] += getattr(row, key)
    stats = {row.channel_id: row for row in conversation_stats(db, events, start)}
    rows = []
    all_samples = 0
    all_seconds = 0
    for channel in channels:
        if channel["id"] not in counts:
            continue
        stat = stats.get(channel["id"])
        samples = stat.reply_samples if stat else 0
        seconds = (stat.reply_seconds or 0) if stat else 0
        all_samples += samples
        all_seconds += seconds
        rows.append({**channel, **counts[channel["id"]], "conversations": stat.conversations if stat else 0,
                     "awaiting": stat.awaiting if stat else 0, "reply_samples": samples,
                     "first_reply_seconds": average(seconds, samples)})
    rows.sort(key=lambda row: (-row["awaiting"], -row["incoming"], row["id"]))
    return {
        "workspace": {"id": workspace.id, "name": workspace.name},
        "timezone": REPORT_ZONE.key, "first_day": str(first_day), "last_day": str(today),
        "as_of": end.replace(tzinfo=timezone.utc).isoformat(),
        "channels": channels, "breakdown": rows, "teams": team_breakdown(db, selected, events, start),
        "daily": [{"day": day, **count} for day, count in daily.items()],
        "totals": {**{key: sum(row[key] for row in rows) for key in (*COUNT_KEYS, "conversations", "awaiting")},
                   "reply_samples": all_samples, "first_reply_seconds": average(all_seconds, all_samples)},
    }


@router.get("/{workspace_id}/convosight")
def insight(workspace_id: int, response: Response, period: Period = "7d", channel_id: ChannelFilter = None,
            user: str = Depends(get_current_user)):
    response.headers["Cache-Control"] = "private, no-store"
    with get_db() as db:
        return make_report(db, user, workspace_id, period, channel_id)


def safe_csv_text(value: str):
    return f"'{value}" if value.startswith(("\t", "\n", "\r")) or value.lstrip().startswith(("=", "+", "-", "@")) else value


@router.get("/{workspace_id}/convosight/export")
def export(workspace_id: int, period: Period = "7d", channel_id: ChannelFilter = None,
           user: str = Depends(get_current_user)):
    with get_db() as db:
        report = make_report(db, user, workspace_id, period, channel_id)
    output = StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["workspace", "from", "through", "timezone", "as_of", "channel", "source_type", "conversations", "incoming",
                     "human_replies", "ai_replies", "awaiting_reply_now", "average_first_reply_seconds", "first_reply_samples"])
    meta = [safe_csv_text(report["workspace"]["name"]), report["first_day"], report["last_day"], report["timezone"], report["as_of"]]
    for row in report["breakdown"]:
        writer.writerow([*meta, safe_csv_text(row["name"]), row["kind"], row["conversations"], row["incoming"], row["human"],
                         row["ai"], row["awaiting"], row["first_reply_seconds"], row["reply_samples"]])
    return Response("\ufeff" + output.getvalue(), media_type="text/csv", headers={
        "Cache-Control": "private, no-store", "Content-Disposition": 'attachment; filename="convosight.csv"',
    })
