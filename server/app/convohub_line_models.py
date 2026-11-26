"""Pilot schema, installed explicitly before enabling the LINE inbox."""
from datetime import datetime
from sqlalchemy import DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.orm_models import ChannelConfig


class LineBase(DeclarativeBase):
    pass


class LineThread(LineBase):
    __tablename__ = "convohub_line_threads"
    __table_args__ = (UniqueConstraint("channel_id", "account", "customer_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey(ChannelConfig.id, ondelete="CASCADE"), index=True)
    account: Mapped[str] = mapped_column(String(257))
    customer_id: Mapped[str] = mapped_column(String(128))
    mode: Mapped[str] = mapped_column(String(10), default="AI")
    operator: Mapped[str | None] = mapped_column(String(255))
    revision: Mapped[int] = mapped_column(Integer, default=0)


class LineEntry(LineBase):
    __tablename__ = "convohub_line_entries"
    __table_args__ = (
        UniqueConstraint("thread_id", "event_id"),
        UniqueConstraint("thread_id", "provider_message_id"),
        UniqueConstraint("thread_id", "request_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    thread_id: Mapped[int] = mapped_column(ForeignKey(LineThread.id, ondelete="CASCADE"), index=True)
    event_id: Mapped[str | None] = mapped_column(String(128))
    provider_message_id: Mapped[str | None] = mapped_column(String(128))
    request_id: Mapped[str | None] = mapped_column(String(36))
    role: Mapped[str] = mapped_column(String(12))
    sender: Mapped[str | None] = mapped_column(String(255))
    text: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(24), default="received")
    image_key: Mapped[str | None] = mapped_column(String(255))
    at: Mapped[datetime] = mapped_column(DateTime)
