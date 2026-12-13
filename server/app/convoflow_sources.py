"""The messages a ConvoFlow run reads from LINE accounts, WhatsApp numbers and Web Chat sources.

Every message and room carries one key across matching, frozen pages, projections, evidence and Run records. A LINE
key is the integer message (or thread) id, which is what every Run, page and citation stored before cross-channel
Sources holds. Other channels use the ledger's event_key form, "whatsapp:<id>" and "web:<id>", so keys never collide.
"""
from dataclasses import dataclass
from datetime import timedelta, timezone

from sqlalchemy import DateTime, Select, and_, func, literal, or_, select, union_all
from sqlalchemy.orm import Session

from app.convohub_registry_line import HubLineMessage, HubLineThread
from app.convohub_whatsapp import WhatsAppMessage, WhatsAppThread
from app.convosight_events import REPLIED, utc_now, web_clock
from app.omnichannel import ChannelType
from app.omnichannel_ledger import ScopedChannel
from app.orm_models import Conversation, ConversationMessage

Key = int | str
PREFIXES: dict[ChannelType, str] = {"whatsapp": "whatsapp", "web_chat": "web"}
CHANNELS = {prefix: channel for channel, prefix in PREFIXES.items()}


def encode(channel_type: ChannelType, row_id: int) -> Key:
    return row_id if channel_type == "line" else f"{PREFIXES[channel_type]}:{row_id}"


def decode(key: Key) -> tuple[ChannelType, int]:
    if isinstance(key, int):
        return "line", key
    prefix, _, row_id = key.partition(":")
    return CHANNELS[prefix], int(row_id)


def order(key: Key):
    """A total order over mixed keys, so sorted evidence lists are deterministic."""
    channel_type, row_id = decode(key)
    return channel_type != "line", channel_type, row_id


@dataclass(frozen=True)
class Part:
    """One readable account, and the rooms selected in it (None reads every room)."""
    channel_type: ChannelType
    channel_id: int
    rooms: tuple[int, ...] | None
    # The Web Chat source a Web Chat account reads, as in ScopedChannel.
    api_key_id: int | None = None
    team_id: int | None = None

    @classmethod
    def of(cls, scope: ScopedChannel, rooms: tuple[int, ...] | None):
        return cls(scope.channel_type, scope.channel_id, rooms, scope.api_key_id, scope.team_id)

    def record(self) -> dict:
        return {"channel_type": self.channel_type, "channel_id": self.channel_id,
                "rooms": list(self.rooms) if self.rooms is not None else None}


@dataclass(frozen=True)
class Reader:
    """Column expressions and visibility rules of one channel type's message table."""
    channel_type: ChannelType
    id: object
    at: object
    room: object
    text: object
    role: object

    def frame(self, parts: list[Part], *columns) -> Select:
        raise NotImplementedError

    def room_info(self, db: Session, part: Part, room_ids: set[int]) -> dict[int, tuple[str | None, str]]:
        raise NotImplementedError

    def href(self, part: Part, room_id: int, row_id: int) -> str:
        raise NotImplementedError


def rooms_clause(column, rooms):
    if rooms is None:
        return True
    return column == rooms[0] if len(rooms) == 1 else column.in_(rooms)


class LineReader(Reader):
    def frame(self, parts, *columns):
        return select(*columns).select_from(HubLineMessage).join(HubLineThread).where(
            or_(*(and_(HubLineThread.channel_id == part.channel_id, rooms_clause(HubLineThread.id, part.rooms))
                  for part in parts)),
            or_(
                and_(HubLineMessage.role == "user", HubLineMessage.status == "received"),
                and_(HubLineMessage.role == "assistant", HubLineMessage.status == "accepted"),
            ),
        )

    def room_info(self, db, part, room_ids):
        return {row.id: (row.display_name, row.kind) for row in db.execute(select(
            HubLineThread.id, HubLineThread.display_name, HubLineThread.kind).where(HubLineThread.id.in_(room_ids)))}

    def href(self, part, room_id, row_id):
        return f"/admin/convohub?line_channel_id={part.channel_id}&thread_id={room_id}&message_id={row_id}"


class WhatsAppReader(Reader):
    # The same rows ConvoSight counts: received customer messages and replies the provider accepted.
    def frame(self, parts, *columns):
        message = WhatsAppMessage
        return select(*columns).select_from(message).where(
            or_(*(and_(message.channel_id == part.channel_id, rooms_clause(message.thread_id, part.rooms))
                  for part in parts)),
            or_(and_(message.role == "user", message.status == "received"),
                and_(message.role != "user", message.status.in_(REPLIED))),
        )

    def room_info(self, db, part, room_ids):
        # A WhatsApp conversation is always with one customer.
        return {row.id: (row.display_name, "user") for row in db.execute(select(
            WhatsAppThread.id, WhatsAppThread.display_name).where(WhatsAppThread.id.in_(room_ids)))}

    def href(self, part, room_id, row_id):
        return f"/admin/convohub?whatsapp_channel_id={part.channel_id}&thread_id={room_id}&message_id={row_id}"


class WebReader(Reader):
    def frame(self, parts, *columns):
        message = ConversationMessage
        return select(*columns).select_from(message).join(Conversation, Conversation.id == message.conversation_id).where(
            or_(*(and_(Conversation.api_key_id == part.api_key_id, Conversation.team_agent_id == part.team_id,
                       rooms_clause(Conversation.id, part.rooms)) for part in parts)),
            Conversation.channel_type == "web_widget", message.role.in_(("user", "assistant")),
        )

    def room_info(self, db, part, room_ids):
        # Web Chat sessions have no display name, and the visitor identifier is not shown.
        return dict.fromkeys(room_ids, (None, "user"))

    def href(self, part, room_id, row_id):
        return (f"/admin/convohub?team_agent_id={part.team_id}&web_source_id={part.api_key_id}"
                f"&conversation_id={room_id}&message_id={row_id}")


def web_at(db: Session):
    """Legacy Web Chat stores naive host-local timestamps. Compare them in UTC like every other channel."""
    zone = web_clock()
    timestamp = ConversationMessage.timestamp
    if db.get_bind().dialect.name == "postgresql":
        return func.timezone("UTC", func.timezone(zone.key, timestamp))
    offset = utc_now().replace(tzinfo=timezone.utc).astimezone(zone).utcoffset() or timedelta()
    return func.datetime(timestamp, f"{-int(offset.total_seconds()):+d} seconds", type_=DateTime)


def reader(db: Session, channel_type: ChannelType) -> Reader:
    if channel_type == "line":
        line = HubLineMessage
        return LineReader("line", line.id, line.at, line.thread_id, line.text, line.role)
    if channel_type == "whatsapp":
        wa = WhatsAppMessage
        return WhatsAppReader("whatsapp", wa.id, wa.occurred_at, wa.thread_id, wa.text, wa.role)
    web = ConversationMessage
    return WebReader("web_chat", web.id, web_at(db), web.conversation_id, web.content, web.role)


class Messages:
    """Queries over the visible messages of a set of parts. Rows carry channel_type, id and the requested columns."""

    def __init__(self, db: Session, parts: tuple[Part, ...]):
        self.parts = parts
        groups: dict[ChannelType, list[Part]] = {}
        for part in parts:
            groups.setdefault(part.channel_type, []).append(part)
        self.groups = [(reader(db, channel_type), group) for channel_type, group in groups.items()]

    def select(self, names: tuple[str, ...], where=lambda reader: ()) -> Select:
        """One statement over every part, so an ordered read is one snapshot even across channel types."""
        statements = [reader.frame(group, literal(reader.channel_type).label("channel_type"),
                                   *(getattr(reader, name).label(name) for name in names)).where(*where(reader))
                      for reader, group in self.groups]
        if len(statements) == 1:
            return statements[0]
        return select(union_all(*statements).subquery())

    def ordered(self, where) -> Select:
        """Newest first. Ties keep the LINE order (id descending), then channel type."""
        statement = self.select(("id", "at"), where)
        if len(self.groups) == 1:
            reader = self.groups[0][0]
            return statement.order_by(reader.at.desc(), reader.id.desc())
        columns = statement.selected_columns
        return statement.order_by(columns.at.desc(), columns.channel_type, columns.id.desc())

    def keyed(self, keys: list[Key]):
        """Per channel type, a filter to the given keys. Types with no key are left out."""
        ids: dict[ChannelType, list[int]] = {}
        for key in keys:
            channel_type, row_id = decode(key)
            ids.setdefault(channel_type, []).append(row_id)
        return ids

    def rows(self, db: Session, keys: list[Key], names: tuple[str, ...]):
        """Visible rows for the keys, by key. Keys outside the parts or no longer visible are absent."""
        ids = self.keyed(keys)
        found = {}
        for reader, group in self.groups:
            if reader.channel_type not in ids:
                continue
            statement = reader.frame(group, literal(reader.channel_type).label("channel_type"), reader.id.label("id"),
                                     *(getattr(reader, name).label(name) for name in names))
            for row in db.execute(statement.where(reader.id.in_(ids[reader.channel_type]))):
                found[encode(reader.channel_type, row.id)] = row
        return found


    def counts(self, db: Session, where=lambda reader: (), join=None) -> tuple[int, int]:
        """Messages and distinct rooms. Room ids are unique per table, so per-type room counts add up."""
        messages = rooms = 0
        for reader, group in self.groups:
            statement = reader.frame(group, func.count(reader.id), func.count(func.distinct(reader.room))).where(*where(reader))
            if join is not None:
                statement = join(reader, statement)
            count, distinct = db.execute(statement).one()
            messages, rooms = messages + count, rooms + distinct
        return messages, rooms

    def records(self, db: Session, keys: list[Key]) -> dict[Key, dict]:
        """What a citation shows: text, time, room and a link back to the room in the Inbox."""
        ids = self.keyed(keys)
        found = {}
        for reader, group in self.groups:
            for part in group if reader.channel_type in ids else ():
                rows = db.execute(reader.frame([part], reader.id.label("id"), reader.text.label("text"), reader.at.label("at"),
                                               reader.room.label("room")).where(reader.id.in_(ids[reader.channel_type]))).all()
                rooms = reader.room_info(db, part, {row.room for row in rows})
                for row in rows:
                    name, kind = rooms[row.room]
                    found[encode(reader.channel_type, row.id)] = {
                        "text": row.text, "at": row.at, "room": name, "kind": kind, "href": reader.href(part, row.room, row.id)}
        return found
