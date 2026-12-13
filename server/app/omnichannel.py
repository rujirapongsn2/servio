"""Channel-neutral conversation event contract (PRD P2.1).

Every provider adapter maps its own records into ConversationEvent and declares what it can do in CAPABILITIES.
Policy values that have not been verified against provider documentation stay None, never a guessed number.
"""
from dataclasses import dataclass, field
from types import MappingProxyType
from datetime import datetime, timedelta
from typing import Literal, get_args

ChannelType = Literal["web_chat", "line", "whatsapp"]
SenderType = Literal["customer", "ai", "operator"]
MessageType = Literal["text", "image", "file", "audio", "video", "sticker", "location", "template", "unsupported"]
DeliveryStatus = Literal["received", "queued", "sending", "accepted", "delivered", "read", "failed", "unconfirmed"]
Withdrawal = Literal["unsent"]

CHANNEL_TYPES: tuple[ChannelType, ...] = get_args(ChannelType)
OUTBOUND_RANK = {"queued": 0, "sending": 1, "accepted": 2, "delivered": 3, "read": 4}


@dataclass(frozen=True)
class ConversationEvent:
    """One message-level fact. event_key is stable across reruns: it is derived from the provider-side record."""
    workspace_id: int
    channel_type: ChannelType
    channel_id: int
    conversation_id: str
    event_key: str
    source_table: str
    source_id: int
    provider_event_id: str | None
    message_id: str | None
    customer_ref: str | None
    sender_type: SenderType
    operator_id: int | None
    agent_ref: str | None
    message_type: MessageType
    occurred_at: datetime
    received_at: datetime | None
    reply_to: str | None
    delivery_status: DeliveryStatus
    withdrawn: Withdrawal | None = None
    metadata: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Capabilities:
    channel_type: ChannelType
    inbound: frozenset[MessageType]
    outbound: frozenset[MessageType]
    # The strongest outbound status the provider can report. "accepted" means no delivery or read receipts.
    receipts: DeliveryStatus
    # Outbound needs a customer-initiated session: a live socket (Web Chat) or a provider window (WhatsApp).
    requires_open_session: bool
    session_window: timedelta | None
    idempotent_send: bool
    templates: bool
    inbound_unsend: bool
    verified: bool
    notes: str = ""
    # Largest outbound file per message type, in bytes, where the provider documents one.
    media_limits: MappingProxyType = field(default_factory=lambda: MappingProxyType({}))


CAPABILITIES: dict[ChannelType, Capabilities] = {
    "web_chat": Capabilities(
        channel_type="web_chat",
        inbound=frozenset({"text", "image"}), outbound=frozenset({"text"}),
        receipts="accepted", requires_open_session=True, session_window=None,
        idempotent_send=False, templates=False, inbound_unsend=False, verified=True,
        notes="Operator replies only reach a live widget session; nothing is queued for a closed session.",
    ),
    "line": Capabilities(
        channel_type="line",
        inbound=frozenset({"text", "image", "file"}), outbound=frozenset({"text", "template"}),
        receipts="accepted", requires_open_session=False, session_window=None,
        idempotent_send=True, templates=False, inbound_unsend=True, verified=True,
        notes="Push uses X-Line-Retry-Key. Outbound 'template' is a Flex carousel from an Agent reply.",
    ),
    "whatsapp": Capabilities(
        channel_type="whatsapp",
        inbound=frozenset({"text", "image", "file", "audio", "video", "sticker", "location"}),
        outbound=frozenset({"text", "template", "image", "file", "audio", "video"}),
        receipts="read", requires_open_session=True, session_window=timedelta(hours=24),
        idempotent_send=False, templates=True, inbound_unsend=False, verified=False,
        notes="From Meta docs checked 2026-12-13 (Graph v27.0, docs/whatsapp-cloud-api.md). Outside the window only "
              "approved templates may be sent. Not yet confirmed with a live test account.",
        media_limits=MappingProxyType({"image": 5 * 1024 * 1024, "audio": 16 * 1024 * 1024,
                                       "video": 16 * 1024 * 1024, "file": 100 * 1024 * 1024}),
    ),
}


def merge_status(current: DeliveryStatus, incoming: DeliveryStatus) -> DeliveryStatus:
    """Combine provider status callbacks that may arrive late or out of order without moving backwards."""
    if current == "received" or incoming == "received":
        return current
    if incoming == "unconfirmed":
        confirmed = current == "failed" or OUTBOUND_RANK.get(current, -1) >= OUTBOUND_RANK["accepted"]
        return current if confirmed else "unconfirmed"
    if incoming == "failed":
        return current if current in ("delivered", "read") else "failed"
    if current == "failed":
        return incoming if OUTBOUND_RANK[incoming] >= OUTBOUND_RANK["delivered"] else current
    if current == "unconfirmed":
        return incoming if OUTBOUND_RANK[incoming] >= OUTBOUND_RANK["accepted"] else current
    return incoming if OUTBOUND_RANK[incoming] > OUTBOUND_RANK[current] else current
