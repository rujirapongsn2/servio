"""Channel-scoped incident rules, transactional source queue and internal notifications."""
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import logging
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import JSON, Index, String, UniqueConstraint, select, func, update
from sqlalchemy.orm import Mapped, mapped_column

from app.orm_models import Base
from app.convohub_registry import Workspace, WorkspaceAccess
from app.omnichannel_ledger import ADAPTERS, scoped_channels
from app.convosight_events import REPLIED

Minute = Annotated[int, Field(ge=1, le=43200)]
Term = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
URGENT = {"complaint", "vip", "human_requested", "ai_failed", "ai_uncertain", "high_order"}
MODE_EVENTS = ("takeover", "released")
Target = Literal["team", "manager", "owner"]


class Rule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    revision: int = Field(0, ge=0)
    timezone: str = "Asia/Bangkok"
    weekdays: list[Annotated[int, Field(ge=0, le=6)]] = Field(default_factory=lambda: list(range(7)), min_length=1, max_length=7)
    holidays: list[date] = Field(default_factory=list, max_length=366)
    start: int = Field(0, ge=0, lt=1440)
    end: int = Field(1440, gt=0, le=1440)
    ack: Minute = 5
    reply: Minute = 5
    escalate: Minute = 15
    repeat: Minute | None = None
    quiet: Minute | None = None
    count_ai: bool = True
    first: Target = "team"
    backup: Target = "manager"
    team: list[Annotated[int, Field(gt=0)]] = Field(default_factory=list, max_length=100)
    human: list[Term] = Field(default_factory=lambda: ["ขอคุยกับคน", "ขอคุยกับเจ้าหน้าที่", "human agent"], max_length=50)
    complaints: list[Term] = Field(default_factory=lambda: ["ร้องเรียน", "complaint"], max_length=50)
    vip: list[Term] = Field(default_factory=list, max_length=500)
    high: dict[Literal["THB","USD","EUR"], Annotated[Decimal, Field(gt=0, max_digits=16, decimal_places=2)]] = {}

    @model_validator(mode="after")
    def valid(self):
        try:
            ZoneInfo(self.timezone)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError("Unknown timezone") from exc
        if self.end <= self.start or self.escalate <= max(self.ack, self.reply):
            raise ValueError("Invalid business hours or escalation interval")
        return self


class Policy(Base):
    __tablename__ = "convoflow_incident_rules"
    channel_id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(index=True)
    enabled: Mapped[bool]
    config: Mapped[dict] = mapped_column(JSON)
    actor_id: Mapped[int]
    updated_at: Mapped[datetime]


class IncidentPulse(Base):
    __tablename__ = "convoflow_incident_pulses"
    channel_id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int]
    seen_at: Mapped[datetime]


class Signal(Base):
    __tablename__ = "convoflow_signals"
    __table_args__ = (UniqueConstraint("workspace_id", "channel_id", "key"),
                      Index("ix_signal_room", "channel_id", "room", "kind", "id"),
                      Index("ix_signal_pending", "channel_id", "state", "id"))
    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int]
    channel_id: Mapped[int]
    room: Mapped[int]
    key: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(32))
    source_id: Mapped[int]
    at: Mapped[datetime]
    state: Mapped[str] = mapped_column(String(16), default="pending")
    incident_id: Mapped[int | None] = mapped_column(index=True)


class Incident(Base):
    __tablename__ = "convoflow_incidents"
    __table_args__ = (UniqueConstraint("workspace_id", "channel_id", "room", "active"),
                      Index("ix_incident_timers", "channel_id", "active", "due_at"))
    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int]
    channel_id: Mapped[int]
    room: Mapped[int]
    active: Mapped[bool | None]  # NULL for closed episodes
    revision: Mapped[int] = mapped_column(default=1)
    config: Mapped[dict] = mapped_column(JSON)
    kinds: Mapped[list] = mapped_column(JSON)
    source_id: Mapped[int]
    priority: Mapped[str]
    opened_at: Mapped[datetime]
    owner_id: Mapped[int | None]
    assigned_to: Mapped[int | None]
    acknowledged_at: Mapped[datetime | None]
    first_reply_at: Mapped[datetime | None]
    awaiting_since: Mapped[datetime | None]
    last_inbound: Mapped[datetime | None]
    last_reply: Mapped[datetime | None]
    paused_at: Mapped[datetime | None]
    timers: Mapped[dict] = mapped_column(JSON)
    due_at: Mapped[datetime | None]
    escalation_level: Mapped[int] = mapped_column(default=0)
    resolved_at: Mapped[datetime | None]
    reason: Mapped[str | None]
    status: Mapped[str]


class Entry(Base):
    __tablename__ = "convoflow_incident_history"
    id: Mapped[int] = mapped_column(primary_key=True)
    incident_id: Mapped[int] = mapped_column(index=True)
    at: Mapped[datetime]
    action: Mapped[str]
    actor_id: Mapped[int | None]
    detail: Mapped[str | None]
    target: Mapped[str | None]
    recipients: Mapped[list | None] = mapped_column(JSON)
    failed: Mapped[bool] = mapped_column(default=False)


TABLES = [model.__table__ for model in (Policy, Signal, Incident, Entry, IncidentPulse)]


def windows(rule, start):
    zone = ZoneInfo(rule.timezone)
    day = start.replace(tzinfo=timezone.utc).astimezone(zone).date()
    while True:
        if day.weekday() in rule.weekdays and day not in rule.holidays:
            midnight = datetime.combine(day, time.min, zone)
            begin, end = [(midnight + timedelta(minutes=m)).astimezone(timezone.utc).replace(tzinfo=None)
                          for m in (rule.start, rule.end)]
            if end > max(begin, start):
                yield max(begin, start), end
        day += timedelta(days=1)


def deadline(rule, start, remaining):
    for begin, end in windows(rule, start):
        if end - begin >= remaining:
            return begin + remaining
        remaining -= end - begin


def working_time(rule, start, stop):
    elapsed = timedelta()
    for begin, end in windows(rule, start):
        if begin >= stop:
            break
        elapsed += min(end, stop) - begin
        if end >= stop:
            break
    return elapsed


def schedule(case, name, due, level=1):
    timers = dict(case.timers)
    if due is None:
        timers.pop(name, None)
    else:
        timers[name] = [due.isoformat(), level]
    case.timers = timers
    case.due_at = None if case.paused_at else min((datetime.fromisoformat(t[0]) for t in timers.values()), default=None)


def schedule_after(case, rule, name, start, minutes):
    # Paused deadlines share a frozen business clock, including newly created timers.
    anchor = min(start, case.paused_at) if case.paused_at else start
    schedule(case, name, deadline(rule, anchor, timedelta(minutes=minutes)))


def log(db, case, now, action, actor=None, detail=None):
    entry = Entry(incident_id=case.id, at=now, action=action, actor_id=actor, detail=detail)
    db.add(entry)
    return entry


def staff(db, workspace, channel):
    owner = db.get(Workspace, workspace).owner_id
    roles = dict(db.execute(select(WorkspaceAccess.user_id, WorkspaceAccess.role).where(
        WorkspaceAccess.channel_id == channel, WorkspaceAccess.role.in_(("manager","operator")))).all())
    roles[owner] = "owner"
    return roles


def notify(db, case, now, action, target, exclude=None, detail=None):
    roles = staff(db, case.workspace_id, case.channel_id)
    team = case.config["team"]
    recipients = [uid for uid, role in roles.items() if uid != exclude and (role == target or
                  (target == "team" and (not team or uid in team)))]
    entry = log(db, case, now, action, detail=detail)
    entry.target, entry.recipients, entry.failed = target, recipients, not recipients
    if not recipients and target != "owner":
        notify(db, case, now, "fallback", "owner", exclude, detail)


def acknowledge(db, case, now, actor):
    case.owner_id = case.assigned_to = actor
    case.acknowledged_at = case.acknowledged_at or now
    if case.status not in ("approval", "approved"):
        case.status = "claimed"
    schedule(case, "ack", None)
    log(db, case, now, "takeover", actor)


def operators(db, scope):
    roles = staff(db, scope.workspace_id, scope.channel_id)
    if scope.channel_type != "web_chat":
        return set(roles)
    from app.orm_models import Admin, TeamUserMembership as Member
    eligible = select(Member.admin_id).where(Member.team_agent_id == scope.team_id,
                                             Member.role.in_(("owner", "admin", "operator")))
    return set(db.scalars(select(Admin.id).where(Admin.id.in_(roles),
        Admin.is_super_admin.is_(True) | Admin.id.in_(eligible))))


def release(db, case, now, reason):
    previous = case.owner_id or case.assigned_to
    case.owner_id = case.assigned_to = case.acknowledged_at = None
    if case.status not in ("approval", "approved"):
        case.status = "unassigned"
    rule = Rule.model_validate(case.config)
    schedule_after(case, rule, "ack", now, rule.ack)
    log(db, case, now, reason, detail=str(previous))
    case.revision += 1


def sync_holder(db, scope, case, now):
    # Receipts can lag behind multiple transfers. Only the current holder is authoritative.
    latest = db.scalar(select(Signal).where(Signal.workspace_id == scope.workspace_id,
        Signal.channel_id == scope.channel_id, Signal.room == case.room,
        Signal.kind.in_(MODE_EVENTS)).order_by(Signal.id.desc()).limit(1))
    if scope.channel_type == "web_chat":
        holder = latest.source_id if latest else None
    else:
        from app.convohub_registry_line import HubLineThread
        from app.convohub_whatsapp import WhatsAppThread
        model = HubLineThread if scope.channel_type == "line" else WhatsAppThread
        holder = db.scalar(select(model.operator_id).where(model.id == case.room, model.channel_id == case.channel_id))
    if holder and holder != case.owner_id and holder in operators(db, scope):
        acknowledge(db, case, now, holder)
        case.revision += 1
    elif not holder and case.owner_id:
        at = min(now, latest.at) if latest and latest.kind == "released" else now
        release(db, case, at, "released")


def finish(db, case, now, actor, reason):
    # A failed receipt from this episode must never start a new one on retry.
    failed = update(Signal).where(Signal.workspace_id == case.workspace_id,
        Signal.channel_id == case.channel_id, Signal.room == case.room, Signal.state == "failed")
    if actor is None:
        # An automatic reply may precede a later, unrelated failure in this same batch.
        cutoff = db.scalar(select(func.max(Signal.id)).where(Signal.incident_id == case.id))
        failed = failed.where(Signal.id <= (cutoff or 0))
    db.execute(failed.values(state="superseded", incident_id=case.id))
    case.active, case.resolved_at, case.reason = None, now, reason
    case.status, case.due_at, case.timers = "closed", None, {}
    log(db, case, now, "close", actor, reason)


def tick(db, case, now):
    if not case.active or case.paused_at:
        return
    rule = Rule.model_validate(case.config)
    next_open, _ = next(windows(rule, now))
    if next_open > now:
        # Keep the original deadlines for escalation but do not alert after hours.
        case.due_at = next_open
        return
    alerted = set()
    for name, (iso, level) in list(case.timers.items()):
        due = datetime.fromisoformat(iso)
        if due > now:
            continue
        if name == "quiet":
            schedule(case, name, None)
            notify(db, case, now, "quiet", rule.first)
            case.revision += 1
            continue
        if (name == "ack" and case.acknowledged_at) or (name == "reply" and not case.awaiting_since):
            schedule(case, name, None)
            continue
        if name == "follow_up":
            schedule(case, name, None)
            notify(db, case, now, name, rule.first)
            case.revision += 1
            continue
        # Coalesce missed intervals after downtime. Never replay a burst of alerts.
        if level == 1:
            second = deadline(rule, due, timedelta(minutes=rule.escalate - getattr(rule, name)))
            if second <= now:
                level = 2
        target = rule.first if level == 1 else rule.backup
        action = f"sla_{name}_{level}"
        if (target, level) in alerted:
            log(db, case, now, action, detail="combined")
        else:
            notify(db, case, now, action, target)
            alerted.add((target, level))
        case.escalation_level = max(case.escalation_level, level)
        case.revision += 1
        later = second if level == 1 else deadline(rule, now, timedelta(minutes=rule.repeat)) if rule.repeat else None
        schedule(case, name, later, 2)


def source_batch(db, scope, ids):
    adapter = ADAPTERS[scope.channel_type]
    table = adapter.table
    body = table.content if scope.channel_type == "web_chat" else table.text
    query = adapter.rows(scope).add_columns(body.label("body")).where(table.id.in_(ids))
    mapper = adapter.mapper(scope)
    sources = {}
    for row in db.execute(query):
        event = mapper(row)
        if not event.withdrawn:
            sources[int(event.conversation_id), event.source_id] = event, row.body or ""
    return sources


def source_message(db, scope, source_id, room):
    return source_batch(db, scope, [source_id]).get((room, source_id))


def open_case(db, scope, signal, rule, at):
    case = Incident(workspace_id=scope.workspace_id, channel_id=scope.channel_id, room=signal.room,
                    source_id=signal.source_id, opened_at=at, status="unassigned", priority="normal",
                    active=True, config=rule.model_dump(mode="json", exclude={"vip"}), kinds=[], timers={})
    db.add(case)
    db.flush()
    log(db, case, at, "opened", detail=signal.key)
    schedule_after(case, rule, "ack", at, rule.ack)
    return case


def message_tags(rule, vip, event, body):
    tags = ["incoming"]
    folded = body.casefold()
    if any(t.casefold() in folded for t in rule.human):
        tags.append("human_requested")
    if any(t.casefold() in folded for t in rule.complaints):
        tags.append("complaint")
    if event.customer_ref and event.customer_ref in vip:
        tags.append("vip")
    return tags


def consume(db, scope, signal, current, now, cases, sources):
    case = cases.get(signal.room)
    if case and not case.active:
        case = None
    rule = Rule.model_validate(case.config) if case else current
    signal.state = "done"
    if signal.incident_id is not None:
        return  # Already applied, even if this receipt was requeued.
    kind = signal.kind
    if kind in MODE_EVENTS:
        if case:
            signal.incident_id = case.id
            sync_holder(db, scope, case, now)
        return
    source = sources.get((signal.room, signal.source_id))
    if not source:
        signal.state = "removed"
        if case and kind == "message" and db.scalar(select(Signal.id).where(
                Signal.incident_id == case.id, Signal.source_id == signal.source_id,
                Signal.state == "done", Signal.kind.not_in(MODE_EVENTS)).limit(1)):
            rebuild_evidence(db, scope, case, current, now)
            reconcile_inputs(db, scope, case, now)
        return
    event, body = source
    at = event.occurred_at if kind == "message" else signal.at
    if kind == "message" and event.sender_type != "customer":
        if event.sender_type == "ai" and event.delivery_status == "failed":
            kind = "ai_failed"
        elif event.delivery_status in REPLIED and (rule.count_ai or event.sender_type == "operator"):
            if case and case.awaiting_since and at >= case.awaiting_since:
                signal.incident_id = case.id
                if case.last_inbound and at < case.last_inbound:
                    # A provider delivered an older reply after a newer customer message.
                    reconcile_inputs(db, scope, case, now)
                    return
                case.first_reply_at = case.first_reply_at or at
                case.last_reply, case.awaiting_since = at, None
                schedule(case, "reply", None)
                schedule(case, "quiet", None)
                log(db, case, at, "reply", event.operator_id, event.event_key)
                case.revision += 1
                if (set(case.kinds) <= {"incoming", "conversation_started"} and case.status == "unassigned"
                        and "follow_up" not in case.timers):
                    finish(db, case, at, None, "answered")
            return
        else:
            return
    kinds = [kind]
    if kind == "message":
        if event.delivery_status != "received":
            return
        kinds = message_tags(rule, current.vip, event, body)
        if not case:
            previous = db.scalar(select(Incident.id).where(Incident.workspace_id == scope.workspace_id,
                Incident.channel_id == scope.channel_id, Incident.room == signal.room).limit(1))
            if not previous:
                kinds.append("conversation_started")
    if kind == "high_order":
        kinds.append("order_confirmed")
    if not case:
        case = cases[signal.room] = open_case(db, scope, signal, rule, at)
        sync_holder(db, scope, case, now)
    signal.incident_id = case.id
    fresh = [k for k in kinds if k not in case.kinds]
    case.kinds = [*case.kinds, *fresh]
    case.revision += 1
    if kind == "message":
        if not case.last_inbound or at >= case.last_inbound:
            case.last_inbound, case.source_id = at, signal.source_id
        if not case.last_reply or at > case.last_reply:
            if not case.awaiting_since or at < case.awaiting_since:
                case.awaiting_since = at
                schedule_after(case, rule, "reply", at, rule.reply)
            if rule.quiet:
                schedule_after(case, rule, "quiet", case.last_inbound, rule.quiet)
    # Unique signal key includes order ID and version. Room tags stay compact.
    business = kind in ("high_order", "order_confirmed")
    detail = signal.key if business else event.event_key
    for name in (kinds if business else fresh):
        log(db, case, at, name, detail=detail)
    if URGENT.intersection(fresh) or kind == "high_order":
        case.priority = "high"
        notify(db, case, now, "attention", rule.first, detail=detail)
    elif (fresh and kind == "negative") or kind == "order_confirmed":
        notify(db, case, now, kind, rule.first, detail=detail)


def rebuild_evidence(db, scope, case, current, now):
    """Reclassify surviving inputs after withdrawal, preserving the original audit trail."""
    rule = Rule.model_validate(case.config)
    receipts = list(db.scalars(select(Signal).where(Signal.incident_id == case.id,
        Signal.kind.not_in(MODE_EVENTS), Signal.state == "done").order_by(Signal.id)))
    sources = source_batch(db, scope, {s.source_id for s in receipts})
    tags, anchors = set(), []
    for receipt in receipts:
        source = sources.get((case.room, receipt.source_id))
        if not source:
            receipt.state = "removed"
            continue
        event, body = source
        if receipt.kind != "message":
            tags.add(receipt.kind)
            if receipt.kind == "high_order":
                tags.add("order_confirmed")
            anchors.append((receipt.at, receipt.source_id))
        elif event.sender_type == "customer":
            tags.update(message_tags(rule, current.vip, event, body))
            tags.add("conversation_started")
            anchors.append((event.occurred_at, receipt.source_id))
        elif event.sender_type == "ai" and event.delivery_status == "failed":
            tags.add("ai_failed")
            anchors.append((event.occurred_at, receipt.source_id))
    case.kinds = [tag for tag in case.kinds if tag in tags]
    case.priority = "high" if URGENT.intersection(case.kinds) else "normal"
    case.revision += 1
    log(db, case, now, "source_removed")
    if anchors:
        first, _ = min(anchors)
        case.source_id = max(anchors)[1]
        if not case.acknowledged_at and first > case.opened_at:
            start = min(first, case.paused_at) if case.paused_at else first
            due = deadline(rule, start, timedelta(minutes=rule.ack))
            previous = case.timers.get("ack")
            if previous and due > datetime.fromisoformat(previous[0]):
                schedule(case, "ack", due)


def reconcile_inputs(db, scope, case, now):
    """Check the live source before a reminder, including withdrawals and late replies."""
    from app.convoflow_sources import reader
    adapter = ADAPTERS[scope.channel_type]
    table = adapter.table
    at = reader(db, scope.channel_type).at
    room = getattr(table, adapter.room) == case.room
    if not case.last_inbound:
        if not case.owner_id and not source_message(db, scope, case.source_id, case.room):
            finish(db, case, now, None, "source_removed")
        return
    linked = select(Signal.source_id).where(Signal.incident_id == case.id, Signal.kind == "message", Signal.state == "done")
    live = [room, table.id.in_(linked), table.role == "user"]
    if scope.channel_type == "line":
        live.append(table.status == "received")
    first, last = db.execute(select(func.min(at), func.max(at)).where(*live)).one()
    # A withdrawal receipt may still be behind the batch cutoff when a timer is due.
    if scope.channel_type == "line" and db.scalar(select(table.id).where(
            room, table.id.in_(linked), table.status == "removed").limit(1)):
        current = Rule.model_validate(db.get(Policy, case.channel_id).config)
        rebuild_evidence(db, scope, case, current, now)
    if first is None:
        if not case.owner_id and not case.kinds:
            finish(db, case, now, None, "source_removed")
        else:
            case.last_inbound = case.awaiting_since = None
            schedule(case, "reply", None)
            schedule(case, "quiet", None)
        return
    rule = Rule.model_validate(case.config)
    if last != case.last_inbound:
        case.last_inbound = last
        case.source_id = db.scalar(select(table.id).where(*live).order_by(at.desc(), table.id.desc()).limit(1))
        if "quiet" in case.timers:
            schedule_after(case, rule, "quiet", last, rule.quiet)
    if not case.awaiting_since:
        return
    if case.last_reply:
        first = db.scalar(select(func.min(at)).where(*live, at > case.last_reply))
        if first is None:
            case.awaiting_since = None
            schedule(case, "reply", None)
            schedule(case, "quiet", None)
            return
    if first > case.awaiting_since:
        case.awaiting_since = first
        schedule_after(case, rule, "reply", first, rule.reply)
    query = adapter.rows(scope).where(room, table.role == "assistant", at >= case.awaiting_since).order_by(at, table.id)
    mapper = adapter.mapper(scope)
    for row in db.execute(query):
        event = mapper(row)
        if (event.withdrawn or event.delivery_status not in REPLIED or event.agent_ref == "servio:ai_failed"
                or (event.sender_type == "ai" and not rule.count_ai)):
            continue
        case.last_reply = event.occurred_at
        case.first_reply_at = case.first_reply_at or case.last_reply
        case.awaiting_since = db.scalar(select(func.min(at)).where(*live, at > case.last_reply))
        case.revision += 1
        log(db, case, event.occurred_at, "reply", event.operator_id, event.event_key)
        if not case.awaiting_since:
            schedule(case, "reply", None)
            schedule(case, "quiet", None)
            if (set(case.kinds) <= {"incoming","conversation_started"} and case.status == "unassigned"
                    and "follow_up" not in case.timers):
                finish(db, case, now, None, "answered")
            break
        schedule_after(case, rule, "reply", case.awaiting_since, rule.reply)


def consume_batch(db, scope, signals, rule, now):
    rooms = {signal.room for signal in signals}
    sources = source_batch(db, scope, {s.source_id for s in signals if s.kind not in MODE_EVENTS})
    cases = {case.room: case for case in db.scalars(select(Incident).where(
        Incident.workspace_id == scope.workspace_id, Incident.channel_id == scope.channel_id,
        Incident.room.in_(rooms), Incident.active.is_(True)).with_for_update())}
    for signal in signals:
        consume(db, scope, signal, rule, now, cases, sources)


def consume_isolated(db, scope, signals, rule, now):
    if not signals:
        return
    try:
        with db.begin_nested():
            consume_batch(db, scope, signals, rule, now)
    except Exception as exc:
        # Bisect in source order. Healthy ranges still benefit from batch reads.
        if len(signals) == 1:
            signals[0].state = "failed"
            logging.warning("Incident signal %s failed (%s)", signals[0].id, type(exc).__name__)
            return
        middle = len(signals) // 2
        consume_isolated(db, scope, signals[:middle], rule, now)
        consume_isolated(db, scope, signals[middle:], rule, now)


def process_channel(db, channel, now, limit=100):
    """One consumer per channel. Commit receipts, timers and queue progress together."""
    policy = db.scalar(select(Policy).where(Policy.channel_id == channel, Policy.enabled.is_(True))
                       .with_for_update(skip_locked=True))
    if not policy:
        return
    scope = next((s for s in scoped_channels(db, policy.workspace_id) if s.channel_id == channel), None)
    if not scope:
        return
    rule = Rule.model_validate(policy.config)
    eligible = operators(db, scope)
    revoked = select(Incident).where(Incident.workspace_id == scope.workspace_id, Incident.channel_id == channel,
        Incident.active.is_(True), Incident.assigned_to.is_not(None), Incident.assigned_to.not_in(eligible))
    for case in db.scalars(revoked.limit(limit).with_for_update()):
        release(db, case, now, "revoked")
    pending = select(Signal).where(Signal.workspace_id == scope.workspace_id, Signal.channel_id == channel,
                                    Signal.state == "pending").order_by(Signal.id)
    signals = list(db.scalars(pending.limit(limit)))
    consume_isolated(db, scope, signals, rule, now)
    db.flush()
    due = select(Incident).where(Incident.workspace_id == scope.workspace_id, Incident.channel_id == channel,
        Incident.active.is_(True), Incident.due_at <= now)
    for case in db.scalars(due.order_by(Incident.due_at).limit(limit).with_for_update()):
        try:
            with db.begin_nested():
                sync_holder(db, scope, case, now)
                reconcile_inputs(db, scope, case, now)
                tick(db, case, now)
        except Exception as exc:
            # Keep the original overdue deadline visible to the watchdog and retry next pass.
            logging.warning("Incident timer %s failed (%s)", case.id, type(exc).__name__)

    # The policy lock serializes writers. A rollback must also roll back the heartbeat.
    beat = db.get(IncidentPulse, channel)
    if not beat:
        db.add(IncidentPulse(channel_id=channel, workspace_id=scope.workspace_id, seen_at=now))
    elif beat.workspace_id != scope.workspace_id or now > beat.seen_at:
        beat.workspace_id, beat.seen_at = scope.workspace_id, now


def dispatch(factory, now):
    with factory() as db:
        channels = list(db.scalars(select(Policy.channel_id).where(Policy.enabled.is_(True))))
    for channel in channels:
        try:
            with factory() as db:
                process_channel(db, channel, now)
        except Exception as exc:
            logging.warning("Incident channel %s failed (%s)", channel, type(exc).__name__)


def agent_signal(factory, channel, room, message, kind):
    """Generation failures have no outgoing message row. Link them to the triggering input."""
    from app.convohub_registry import WorkspaceChannel
    try:
        with factory() as db:
            policy = db.get(Policy, channel, with_for_update=True)
            link = db.get(WorkspaceChannel, channel)
            if not policy or not policy.enabled or not link or link.workspace_id != policy.workspace_id:
                return
            key = f"agent-{kind}-{message}"
            if not db.scalar(select(Signal.id).where(Signal.channel_id == channel,
                    Signal.workspace_id == policy.workspace_id, Signal.key == key)):
                db.add(Signal(workspace_id=policy.workspace_id, channel_id=channel, key=key,
                              kind=kind, room=room, source_id=message, at=datetime.now(timezone.utc).replace(tzinfo=None)))
    except Exception as exc:
        logging.warning("Incident signal for channel %s failed (%s)", channel, type(exc).__name__)


def web_mode(session, operator):
    """Mirror native Web Chat handovers, including releases from the live monitor."""
    from uuid import uuid4
    from app.convoflow import get_db, now_utc
    from app.convohub_registry import WorkspaceWebSource, WorkspaceChannel
    from app.orm_models import Conversation, Admin

    with get_db() as db:
        query = (select(Policy, Conversation.id)
                 .join(WorkspaceWebSource, WorkspaceWebSource.channel_id == Policy.channel_id)
                 .join(WorkspaceChannel, WorkspaceChannel.channel_id == Policy.channel_id)
                 .join(Conversation, Conversation.api_key_id == WorkspaceWebSource.api_key_id)
                 .where(Policy.enabled.is_(True), WorkspaceChannel.workspace_id == Policy.workspace_id,
                        WorkspaceWebSource.enabled.is_(True), WorkspaceWebSource.team_id == session.team_agent_id,
                        Conversation.team_agent_id == session.team_agent_id, Conversation.channel_type == "web_widget",
                        Conversation.api_key_id == session.api_key_id, Conversation.session_id == session.session_id))
        match = db.execute(query).first()
        if not match:
            return
        policy, room = match
        uid = db.scalar(select(Admin.id).where(Admin.username == operator)) if operator else 0
        if operator and not uid:
            return
        db.add(Signal(workspace_id=policy.workspace_id, channel_id=policy.channel_id, room=room,
                      key="web-mode-"+uuid4().hex, kind="takeover" if uid else "released",
                      source_id=uid, at=now_utc()))
