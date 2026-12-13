"""Rerunnable projection of legacy LINE and Web Chat messages into the omnichannel event ledger (PRD P2.1).

The ledger keeps references and metadata only. Message text stays in the source tables, so a withdrawal or
deletion there is never outlived by a copy. Reading paths still use the legacy tables until reconcile() matches.
"""
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, NamedTuple

from sqlalchemy import JSON, Index, Integer, String, and_, delete, func, inspect, literal, or_, select, true
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.convohub_line_attachments import LineAttachment
from app.convohub_registry import HubChannel, RegistryBase, WorkspaceChannel, WorkspaceWebSource
from app.convohub_registry_line import HubLineMessage, HubLineThread, WorkspaceLineReplyTeam
from app.convohub_whatsapp import WhatsAppMessage, WhatsAppNumber, WhatsAppThread, delivery_status
from app.convosight import COUNT_KEYS, report_ledger, utc_now, web_clock
from app.omnichannel import ChannelType, ConversationEvent, MessageType
from app.orm_models import Admin, Conversation, ConversationMessage

BATCH = 1000
WEB_OPERATOR = "Admin (Manual Mode)"
LINE_STATUS = {"sending": "sending", "accepted": "accepted", "failed": "failed", "unconfirmed": "unconfirmed"}


class ConversationEventRecord(RegistryBase):
    __tablename__ = "servio_conversation_events"
    __table_args__ = (Index("ix_servio_conversation_events_channel", "channel_id", "occurred_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    event_key: Mapped[str] = mapped_column(String(64), unique=True)
    workspace_id: Mapped[int] = mapped_column(index=True)
    channel_type: Mapped[str] = mapped_column(String(16))
    channel_id: Mapped[int]
    conversation_id: Mapped[str] = mapped_column(String(64))
    source_table: Mapped[str] = mapped_column(String(64))
    source_id: Mapped[int]
    provider_event_id: Mapped[str | None] = mapped_column(String(128))
    message_id: Mapped[str | None] = mapped_column(String(128))
    customer_ref: Mapped[str | None] = mapped_column(String(255))
    sender_type: Mapped[str] = mapped_column(String(12))
    operator_id: Mapped[int | None]
    agent_ref: Mapped[str | None] = mapped_column(String(255))
    message_type: Mapped[str] = mapped_column(String(16))
    occurred_at: Mapped[datetime]
    received_at: Mapped[datetime | None]
    reply_to: Mapped[str | None] = mapped_column(String(128))
    delivery_status: Mapped[str] = mapped_column(String(16))
    withdrawn: Mapped[str | None] = mapped_column(String(16))
    event_metadata: Mapped[dict] = mapped_column("metadata", JSON)
    synced_at: Mapped[datetime]


class ScopedChannel(NamedTuple):
    workspace_id: int
    channel_id: int
    channel_type: ChannelType
    api_key_id: int | None
    team_id: int | None


def scoped_channels(db: Session, workspace_id: int | None = None) -> list[ScopedChannel]:
    """Workspace-owned LINE accounts, WhatsApp numbers and Web Chat sources. Other channels stay out."""
    query = (select(WorkspaceChannel.workspace_id, HubChannel.id, HubChannel.kind,
                    WorkspaceWebSource.api_key_id, WorkspaceWebSource.team_id)
             .join(HubChannel, HubChannel.id == WorkspaceChannel.channel_id)
             .outerjoin(WorkspaceWebSource, WorkspaceWebSource.channel_id == HubChannel.id)
             .outerjoin(WhatsAppNumber, WhatsAppNumber.channel_id == HubChannel.id)
             .where(HubChannel.deleted_at.is_(None),
                    or_(HubChannel.kind == "line", WorkspaceWebSource.enabled.is_(True),
                        and_(HubChannel.kind == "whatsapp", WhatsAppNumber.phone_number_id.is_not(None)))))
    if workspace_id is not None:
        query = query.where(WorkspaceChannel.workspace_id == workspace_id)
    kinds = {"line": "line", "whatsapp": "whatsapp", "team_agent": "web_chat"}
    return [ScopedChannel(row.workspace_id, row.id, kinds[row.kind], row.api_key_id, row.team_id)
            for row in db.execute(query.order_by(HubChannel.id))]


# LINE adapter ---------------------------------------------------------------------------------------------

def line_rows(channel_id: int):
    return (select(HubLineMessage, HubLineThread.kind.label("thread_kind"), HubLineThread.recipient,
                   LineAttachment.kind.label("asset_kind"), LineAttachment.status.label("asset_status"),
                   LineAttachment.size.label("asset_size"), Admin.id.label("operator_id"),
                   WorkspaceLineReplyTeam.team_id.label("reply_team_id"))
            .join(HubLineThread, HubLineThread.id == HubLineMessage.thread_id)
            .outerjoin(LineAttachment, LineAttachment.message_id == HubLineMessage.id)
            .outerjoin(Admin, and_(HubLineMessage.request_id.is_not(None), Admin.username == HubLineMessage.sender))
            .outerjoin(WorkspaceLineReplyTeam, WorkspaceLineReplyTeam.message_id == HubLineMessage.id)
            .where(HubLineThread.channel_id == channel_id, HubLineMessage.role.in_(("user", "assistant"))))


def line_event(scope: ScopedChannel, row) -> ConversationEvent:
    message: HubLineMessage = row.HubLineMessage
    inbound = message.role == "user"
    removed = message.status == "removed"
    sender = "customer" if inbound else "operator" if message.request_id else "ai"
    kind: MessageType = row.asset_kind if row.asset_kind in ("image", "file") else "text"
    if inbound:
        customer = message.sender_provider_id if row.thread_kind == "group" else row.recipient
    else:
        customer = row.recipient if row.thread_kind == "user" else None
    metadata = {"thread_kind": row.thread_kind}
    if row.asset_kind:
        metadata["attachment"] = {"kind": row.asset_kind, "status": "removed" if removed else row.asset_status,
                                  "size": row.asset_size}
    return ConversationEvent(
        workspace_id=scope.workspace_id, channel_type="line", channel_id=scope.channel_id,
        conversation_id=str(message.thread_id), event_key=f"line:{message.id}",
        source_table=HubLineMessage.__tablename__, source_id=message.id,
        provider_event_id=message.event_id or message.request_id, message_id=message.provider_id,
        customer_ref=customer, sender_type=sender,
        operator_id=row.operator_id if sender == "operator" else None,
        agent_ref=f"workspace_team:{row.reply_team_id}" if sender == "ai" and row.reply_team_id else None,
        message_type=kind, occurred_at=message.at, received_at=message.at if inbound else None, reply_to=None,
        delivery_status="received" if inbound else LINE_STATUS.get(message.status, "unconfirmed"),
        withdrawn="unsent" if removed else None, metadata=metadata,
    )


# Web Chat adapter -----------------------------------------------------------------------------------------

def web_rows(scope: ScopedChannel):
    return (select(ConversationMessage.id, ConversationMessage.role, ConversationMessage.agent_name,
                   ConversationMessage.timestamp, ConversationMessage.conversation_id,
                   Conversation.session_id, Conversation.channel_user_id)
            .join(Conversation, Conversation.id == ConversationMessage.conversation_id)
            .where(Conversation.api_key_id == scope.api_key_id, Conversation.team_agent_id == scope.team_id,
                   Conversation.channel_type == "web_widget", ConversationMessage.role.in_(("user", "assistant"))))


def web_event(scope: ScopedChannel, row, zone) -> ConversationEvent:
    inbound = row.role == "user"
    sender = "customer" if inbound else "operator" if row.agent_name == WEB_OPERATOR else "ai"
    # Legacy Web Chat writes naive host-local time; the ledger is UTC like every other channel.
    at = row.timestamp.replace(tzinfo=zone).astimezone(timezone.utc).replace(tzinfo=None)
    return ConversationEvent(
        workspace_id=scope.workspace_id, channel_type="web_chat", channel_id=scope.channel_id,
        conversation_id=str(row.conversation_id), event_key=f"web:{row.id}",
        source_table=ConversationMessage.__tablename__, source_id=row.id,
        provider_event_id=None, message_id=str(row.id),
        customer_ref=row.channel_user_id or row.session_id, sender_type=sender, operator_id=None,
        agent_ref=row.agent_name if sender == "ai" else None, message_type="text",
        occurred_at=at, received_at=at if inbound else None, reply_to=None,
        delivery_status="received" if inbound else "accepted", metadata={},
    )


# WhatsApp adapter -----------------------------------------------------------------------------------------

def whatsapp_rows(scope: ScopedChannel):
    return (select(WhatsAppMessage, WhatsAppThread.wa_id)
            .join(WhatsAppThread, WhatsAppThread.id == WhatsAppMessage.thread_id)
            .where(WhatsAppMessage.channel_id == scope.channel_id))


def whatsapp_event(scope: ScopedChannel, row) -> ConversationEvent:
    message: WhatsAppMessage = row.WhatsAppMessage
    inbound = message.role == "user"
    return ConversationEvent(
        workspace_id=scope.workspace_id, channel_type="whatsapp", channel_id=scope.channel_id,
        conversation_id=str(message.thread_id), event_key=f"whatsapp:{message.id}",
        source_table=WhatsAppMessage.__tablename__, source_id=message.id,
        provider_event_id=message.wamid, message_id=message.wamid, customer_ref=row.wa_id,
        sender_type="customer" if inbound else "operator" if message.sender_id else "ai",
        operator_id=None if inbound else message.sender_id, agent_ref=None,
        message_type=message.message_type, occurred_at=message.occurred_at,
        received_at=message.received_at if inbound else None, reply_to=None, delivery_status=delivery_status(message),
        metadata={"media": message.media} if message.media else {},
    )


def web_mapper(scope: ScopedChannel):
    zone = web_clock()
    return lambda row: web_event(scope, row, zone)


# Sync -----------------------------------------------------------------------------------------------------

class Adapter(NamedTuple):
    table: type
    rows: Callable[[ScopedChannel], Any]
    # Returns the row mapper for one channel, so per-run context such as the Web Chat clock is read once.
    mapper: Callable[[ScopedChannel], Callable[[Any], ConversationEvent]]
    in_convosight: bool
    # The rows() column that identifies the room (conversation) a message belongs to.
    room: str


ADAPTERS: dict[ChannelType, Adapter] = {
    "line": Adapter(HubLineMessage, lambda scope: line_rows(scope.channel_id),
                    lambda scope: lambda row: line_event(scope, row), True, "thread_id"),
    "web_chat": Adapter(ConversationMessage, web_rows, web_mapper, True, "conversation_id"),
    # ConvoSight reads WhatsApp from P2.5; until then only source and ledger rows are compared.
    "whatsapp": Adapter(WhatsAppMessage, whatsapp_rows, lambda scope: lambda row: whatsapp_event(scope, row), False,
                        "thread_id"),
}


def source_table(scope: ScopedChannel):
    return ADAPTERS[scope.channel_type].table


def source_query(scope: ScopedChannel):
    return ADAPTERS[scope.channel_type].rows(scope)


def upsert(db: Session, events: Iterable[ConversationEvent], synced_at: datetime) -> int:
    values = [{**asdict(event), "synced_at": synced_at} for event in events]
    if not values:
        return 0
    insert = postgresql.insert if db.bind.dialect.name == "postgresql" else sqlite.insert
    statement = insert(ConversationEventRecord.__table__).values(values)
    columns = {key: statement.excluded[key] for key in values[0] if key != "event_key"}
    db.execute(statement.on_conflict_do_update(index_elements=["event_key"], set_=columns))
    return len(values)


def sync_channel(db: Session, scope: ScopedChannel, *, batch: int = BATCH) -> dict:
    """Converges the ledger for one channel. Safe to rerun and to interrupt: each batch is an idempotent upsert."""
    table = source_table(scope)
    query = source_query(scope)
    frozen = db.scalar(select(func.max(query.subquery().c.id)))
    to_event = ADAPTERS[scope.channel_type].mapper(scope)
    synced_at = utc_now()
    cursor, written = 0, 0
    while frozen is not None:
        rows = db.execute(query.where(table.id > cursor, table.id <= frozen).order_by(table.id).limit(batch)).all()
        if not rows:
            break
        events = [to_event(row) for row in rows]
        written += upsert(db, events, synced_at)
        cursor = events[-1].source_id
    live_ids = select(query.subquery().c.id)
    pruned = db.execute(delete(ConversationEventRecord).where(
        ConversationEventRecord.channel_id == scope.channel_id,
        or_(ConversationEventRecord.source_table != table.__tablename__,
            ConversationEventRecord.workspace_id != scope.workspace_id,
            ConversationEventRecord.source_id.not_in(live_ids)),
    ).execution_options(synchronize_session=False)).rowcount
    return {"channel_id": scope.channel_id, "written": written, "pruned": pruned, "through_id": frozen}


def sync(db: Session, workspace_id: int | None = None) -> dict:
    scopes = scoped_channels(db, workspace_id)
    results = [sync_channel(db, scope) for scope in scopes]
    stale = delete(ConversationEventRecord).where(
        ConversationEventRecord.channel_id.not_in([scope.channel_id for scope in scopes]))
    if workspace_id is not None:
        stale = stale.where(ConversationEventRecord.workspace_id == workspace_id)
    unscoped = db.execute(stale.execution_options(synchronize_session=False)).rowcount
    return {"channels": results, "pruned_unscoped": unscoped}


# Reconcile ------------------------------------------------------------------------------------------------

def ledger_speaker():
    record = ConversationEventRecord
    counted = or_(and_(record.sender_type == "customer", record.delivery_status == "received"),
                  and_(record.sender_type != "customer", record.delivery_status == "accepted"))
    return counted, {"incoming": record.sender_type == "customer", "human": record.sender_type == "operator",
                     "ai": record.sender_type == "ai"}


def reconcile(db: Session, workspace_id: int | None = None, *, end: datetime | None = None) -> dict:
    """Compare the ledger with its sources and with ConvoSight's own counting query before any reader switches."""
    end = end or utc_now()
    scopes = scoped_channels(db, workspace_id)
    record = ConversationEventRecord
    counted, speakers = ledger_speaker()
    channels = []
    for scope in scopes:
        table = source_table(scope)
        ids = source_query(scope).subquery().c.id
        mine = and_(record.channel_id == scope.channel_id, record.workspace_id == scope.workspace_id,
                    record.source_table == table.__tablename__)
        source_rows = db.scalar(select(func.count(ids)))
        ledger_rows = db.scalar(select(func.count()).where(mine))
        missing = db.scalar(select(func.count(ids)).where(ids.not_in(select(record.source_id).where(mine))))
        stale = db.scalar(select(func.count()).where(mine, record.source_id.not_in(select(ids))))
        expected = convosight_counts(db, scope, end) if ADAPTERS[scope.channel_type].in_convosight else None
        actual = db.execute(select(*(func.count().filter(test).label(key) for key, test in speakers.items()))
                            .where(mine, counted, record.withdrawn.is_(None), record.occurred_at < end)).one()
        actual = {key: getattr(actual, key) for key in COUNT_KEYS}
        channels.append({"workspace_id": scope.workspace_id, "channel_id": scope.channel_id,
                         "channel_type": scope.channel_type, "source_rows": source_rows, "ledger_rows": ledger_rows,
                         "missing": missing, "stale": stale, "convosight": expected, "ledger": actual,
                         "match": missing == 0 and stale == 0 and expected in (None, actual)})
    # Rows left behind by a deleted, unlinked, paused or moved channel would leak into a switched reader.
    everything = select(func.count()).select_from(record)
    if workspace_id is not None:
        everything = everything.where(record.workspace_id == workspace_id)
    orphaned = db.scalar(everything) - sum(channel["ledger_rows"] for channel in channels)
    return {"end": end.isoformat(), "channels": channels, "orphaned_ledger_rows": orphaned,
            "unscoped": unscoped_counts(db, scopes, workspace_id),
            "match": orphaned == 0 and all(channel["match"] for channel in channels)}


def convosight_counts(db: Session, scope: ScopedChannel, end: datetime) -> dict:
    selected = select(HubChannel.id.label("channel_id"), literal(scope.channel_type).label("kind"),
                      literal(scope.api_key_id, Integer).label("api_key_id"),
                      literal(scope.team_id, Integer).label("team_id"),
                      ).where(HubChannel.id == scope.channel_id).subquery()
    events = report_ledger(db, selected, end, include_web=scope.channel_type == "web_chat")
    row = db.execute(select(*(func.count().filter(events.c.speaker == key).label(key) for key in COUNT_KEYS))).one()
    return {key: getattr(row, key) for key in COUNT_KEYS}


def unscoped_counts(db: Session, scopes: list[ScopedChannel], workspace_id: int | None) -> dict:
    """Messages no Workspace owns. They are reported, not projected, so nothing disappears silently."""
    if workspace_id is not None:
        return {}
    line_channels = [scope.channel_id for scope in scopes if scope.channel_type == "line"]
    web_keys = [(scope.api_key_id, scope.team_id) for scope in scopes if scope.channel_type == "web_chat"]
    line = db.scalar(select(func.count()).select_from(HubLineMessage).join(HubLineThread).where(
        HubLineThread.channel_id.not_in(line_channels), HubLineMessage.role.in_(("user", "assistant"))))
    web_scope = [and_(Conversation.api_key_id == key, Conversation.team_agent_id == team) for key, team in web_keys]
    web = db.scalar(select(func.count()).select_from(ConversationMessage).join(Conversation).where(
        Conversation.channel_type == "web_widget", ConversationMessage.role.in_(("user", "assistant")),
        ~func.coalesce(or_(*web_scope), False) if web_scope else true()))
    whatsapp_channels = [scope.channel_id for scope in scopes if scope.channel_type == "whatsapp"]
    whatsapp = db.scalar(select(func.count()).select_from(WhatsAppMessage).where(
        WhatsAppMessage.channel_id.not_in(whatsapp_channels)))
    result = {"registry_line_messages": line, "web_chat_messages": web, "whatsapp_messages": whatsapp}
    if inspect(db.connection()).has_table("convohub_line_entries"):
        from app.convohub_line_models import LineEntry
        result["legacy_line_entries"] = db.scalar(select(func.count()).select_from(LineEntry))
    return result
