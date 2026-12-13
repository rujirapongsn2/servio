"""Aggregate communication reporting within Workspace channel permissions."""
import csv
from datetime import datetime, timedelta, timezone
from io import StringIO
import os
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import Integer, and_, case, cast, extract, func, literal, or_, select, union_all

from app.auth import get_current_user
from app.convohub_registry import HubChannel, Workspace, WorkspaceAccess, WorkspaceChannel, WorkspaceWebSource, principal
from app.convohub_registry_line import HubLineMessage, HubLineThread, WorkspaceLineReplyTeam
from app.convosight_sources import key_owner
from app.orm_models import Admin, ApiKey, Conversation, ConversationMessage, TeamAgent, TeamUserMembership
from app.workspace_teams import WorkspaceTeam
from app.db_config import get_db

router = APIRouter(prefix="/workspaces", tags=["convosight"])
REPORT_ZONE = ZoneInfo("Asia/Bangkok")
Period = Literal["7d", "30d", "90d"]
ChannelFilter = Annotated[int | None, Query(gt=0)]
TargetFilter = Annotated[int | None, Query(ge=1, le=10080)]
COUNT_KEYS = ("incoming", "human", "ai")
QUEUE_LIMIT = 100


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


def hourly_incoming(db, events, start):
    hour = (cast(func.strftime("%H", events.c.at, "+7 hours"), Integer) if db.bind.dialect.name == "sqlite"
            else extract("hour", events.c.at + literal(timedelta(hours=7))))
    rows = db.execute(select(hour.label("hour"), func.count().label("incoming"))
                      .where(events.c.speaker == "incoming", events.c.at >= start).group_by(hour))
    return {int(row.hour): row.incoming for row in rows}


def first_reply_delays(db, events, start):
    """One row per conversation with period incoming; delay is null unless it is a first-reply sample."""
    incoming = events.c.speaker == "incoming"
    threads = (select(
        events.c.channel_id, events.c.thread_id,
        func.min(events.c.message_id).filter(incoming).label("first_inbound"),
    ).group_by(events.c.channel_id, events.c.thread_id)
        .having(func.count().filter(incoming, events.c.at >= start) > 0).cte("sight_threads"))
    first = events.alias("first_message")
    reply = events.alias("reply_candidate")
    timing = (select(
        threads.c.channel_id, first.c.at.label("started"), func.min(reply.c.at).label("answered"),
    ).select_from(threads).join(first, and_(first.c.channel_id == threads.c.channel_id,
                                         first.c.thread_id == threads.c.thread_id,
                                         first.c.message_id == threads.c.first_inbound))
        .outerjoin(reply, and_(reply.c.channel_id == threads.c.channel_id, reply.c.thread_id == threads.c.thread_id,
                              reply.c.message_id > threads.c.first_inbound, reply.c.at >= first.c.at,
                              reply.c.speaker != "incoming", first.c.at >= start))
        .group_by(threads.c.channel_id, threads.c.thread_id, first.c.at).subquery())
    delay = ((func.julianday(timing.c.answered) - func.julianday(timing.c.started)) * 86400 if db.bind.dialect.name == "sqlite"
             else extract("epoch", timing.c.answered - timing.c.started))
    return db.execute(select(timing.c.channel_id, delay.label("delay")))


def waiting_rooms(db, selected, events):
    """Threads whose newest incoming message is after their last counted reply, as of the ledger end."""
    incoming = events.c.speaker == "incoming"
    replied = (select(events.c.channel_id, events.c.thread_id,
                      func.coalesce(func.max(events.c.message_id).filter(~incoming), 0).label("last_reply"))
               .group_by(events.c.channel_id, events.c.thread_id).subquery())
    waits = (select(events.c.channel_id, events.c.thread_id,
                    func.min(events.c.message_id).label("message_id"), func.count().label("pending"))
             .select_from(events).join(replied, and_(replied.c.channel_id == events.c.channel_id,
                                                     replied.c.thread_id == events.c.thread_id))
             .where(incoming, events.c.message_id > replied.c.last_reply)
             .group_by(events.c.channel_id, events.c.thread_id).subquery())
    opened = events.alias("wait_start")
    return db.execute(select(
        waits.c.channel_id, waits.c.thread_id, waits.c.message_id, waits.c.pending, opened.c.at.label("waiting_since"),
        selected.c.name, selected.c.kind, selected.c.team_id, selected.c.api_key_id,
        HubLineThread.display_name, Admin.username.label("assignee"),
    ).select_from(waits).join(opened, and_(opened.c.channel_id == waits.c.channel_id, opened.c.thread_id == waits.c.thread_id,
                                         opened.c.message_id == waits.c.message_id))
        .join(selected, selected.c.channel_id == waits.c.channel_id)
        .outerjoin(HubLineThread, and_(selected.c.kind == "line", HubLineThread.id == waits.c.thread_id))
        .outerjoin(Admin, Admin.id == HubLineThread.operator_id))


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


def nearest_rank(ordered, percent):
    return round(ordered[-(-percent * len(ordered) // 100) - 1]) if ordered else None


def reply_times(delays):
    ordered = sorted(delays)
    return {"reply_samples": len(ordered),
            "first_reply_seconds": round(sum(ordered) / len(ordered)) if ordered else None,
            "first_reply_p50_seconds": nearest_rank(ordered, 50), "first_reply_p90_seconds": nearest_rank(ordered, 90)}


def queue_item(row, end, target_seconds):
    waited = int((end - row.waiting_since).total_seconds())
    if row.kind == "line":
        destination = {"kind": "line", "line_channel_id": row.channel_id, "thread_id": row.thread_id, "message_id": row.message_id}
    else:
        destination = {"kind": "web_chat", "team_agent_id": row.team_id, "web_source_id": row.api_key_id,
                  "conversation_id": row.thread_id, "message_id": row.message_id}
    return {"channel_id": row.channel_id, "channel_name": row.name, "kind": row.kind, "thread_id": row.thread_id,
            "title": row.display_name, "waiting_since": row.waiting_since.replace(tzinfo=timezone.utc).isoformat(),
            "waiting_seconds": waited, "pending": row.pending, "assignee": row.assignee,
            "overdue": None if target_seconds is None else waited > target_seconds, "open": destination}


def make_report(db, user, workspace_id, period, channel_id, target_minutes):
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
    target_seconds = target_minutes * 60 if target_minutes else None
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
    conversations = dict.fromkeys(selected_ids, 0)
    delays = {key: [] for key in selected_ids}
    for row in first_reply_delays(db, events, start):
        conversations[row.channel_id] += 1
        if row.delay is not None:
            delays[row.channel_id].append(float(row.delay))
    rooms = [queue_item(row, end, target_seconds)
             for row in sorted(waiting_rooms(db, selected, events), key=lambda row: (row.waiting_since, row.thread_id))]

    def overdue(items):
        return None if target_seconds is None else sum(item["overdue"] for item in items)

    rows = []
    for channel in channels:
        if channel["id"] not in counts:
            continue
        waiting = [room for room in rooms if room["channel_id"] == channel["id"]]
        rows.append({**channel, **counts[channel["id"]], "conversations": conversations[channel["id"]],
                     "awaiting": len(waiting), "overdue": overdue(waiting), **reply_times(delays[channel["id"]])})
    rows.sort(key=lambda row: (-row["awaiting"], -row["incoming"], row["id"]))
    hourly = hourly_incoming(db, events, start)
    return {
        "workspace": {"id": workspace.id, "name": workspace.name},
        "timezone": REPORT_ZONE.key, "first_day": str(first_day), "last_day": str(today),
        "as_of": end.replace(tzinfo=timezone.utc).isoformat(), "target_seconds": target_seconds,
        "channels": channels, "breakdown": rows, "teams": team_breakdown(db, selected, events, start),
        "daily": [{"day": day, **count} for day, count in daily.items()],
        "hourly": [{"hour": hour, "incoming": hourly.get(hour, 0)} for hour in range(24)],
        "totals": {**{key: sum(row[key] for row in rows) for key in (*COUNT_KEYS, "conversations")},
                   "awaiting": len(rooms), "overdue": overdue(rooms),
                   **reply_times([delay for values in delays.values() for delay in values])},
        "queue": {"total": len(rooms), "limit": QUEUE_LIMIT, "items": rooms[:QUEUE_LIMIT]},
    }


@router.get("/{workspace_id}/convosight")
def insight(workspace_id: int, response: Response, period: Period = "7d", channel_id: ChannelFilter = None,
            target_minutes: TargetFilter = None, user: str = Depends(get_current_user)):
    response.headers["Cache-Control"] = "private, no-store"
    with get_db() as db:
        return make_report(db, user, workspace_id, period, channel_id, target_minutes)


def safe_csv_text(value: str):
    return f"'{value}" if value.startswith(("\t", "\n", "\r")) or value.lstrip().startswith(("=", "+", "-", "@")) else value


@router.get("/{workspace_id}/convosight/export")
def export(workspace_id: int, period: Period = "7d", channel_id: ChannelFilter = None,
           target_minutes: TargetFilter = None, user: str = Depends(get_current_user)):
    with get_db() as db:
        report = make_report(db, user, workspace_id, period, channel_id, target_minutes)
    output = StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["workspace", "from", "through", "timezone", "as_of", "channel", "source_type", "conversations", "incoming",
                     "human_replies", "ai_replies", "awaiting_reply_now", "average_first_reply_seconds", "first_reply_samples",
                     "overdue_now", "target_seconds", "p50_first_reply_seconds", "p90_first_reply_seconds"])
    meta = [safe_csv_text(report["workspace"]["name"]), report["first_day"], report["last_day"], report["timezone"], report["as_of"]]
    for row in report["breakdown"]:
        writer.writerow([*meta, safe_csv_text(row["name"]), row["kind"], row["conversations"], row["incoming"], row["human"],
                         row["ai"], row["awaiting"], row["first_reply_seconds"], row["reply_samples"], row["overdue"],
                         report["target_seconds"], row["first_reply_p50_seconds"], row["first_reply_p90_seconds"]])
    return Response("\ufeff" + output.getvalue(), media_type="text/csv", headers={
        "Cache-Control": "private, no-store", "Content-Disposition": 'attachment; filename="convosight.csv"',
    })
