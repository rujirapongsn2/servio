"""Civil-time schedules and durable queue records for ConvoFlow."""
from datetime import datetime, time, timedelta, timezone
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from sqlalchemy import ForeignKey, JSON, String, UniqueConstraint, false
from sqlalchemy.orm import Mapped, mapped_column

from app.orm_models import Base


class ScheduleInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    frequency: Literal["daily", "weekly"] = "daily"
    local_time: Annotated[str, StringConstraints(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")] = "09:00"
    timezone: Annotated[str, StringConstraints(max_length=64)] = "Asia/Bangkok"
    weekday: Annotated[int, Field(ge=0, le=6)] = 0
    deliver: bool = False
    revision: Annotated[int, Field(gt=0)]

    @field_validator("timezone")
    @classmethod
    def known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Use an IANA timezone.") from None
        return value


class Schedule(Base):
    __tablename__ = "convoflow_schedules"

    workflow_id: Mapped[int] = mapped_column(ForeignKey("convoflow_workflows.id", ondelete="CASCADE"), primary_key=True)
    run_as_id: Mapped[int | None] = mapped_column(ForeignKey("admins.id", ondelete="SET NULL"))
    revision: Mapped[int]
    generation: Mapped[str] = mapped_column(String(32))
    enabled: Mapped[bool]
    paused_by_edit: Mapped[bool] = mapped_column(default=False, server_default=false())
    frequency: Mapped[str] = mapped_column(String(8))
    local_time: Mapped[str] = mapped_column(String(5))
    timezone: Mapped[str] = mapped_column(String(64))
    weekday: Mapped[int]
    deliver: Mapped[bool]
    next_at: Mapped[datetime | None] = mapped_column(index=True)


LEASE = timedelta(minutes=5)
RETRY_DELAYS = (timedelta(seconds=30), timedelta(minutes=2))
REVIEW_STATES = ("dead_letter", "unconfirmed", "delivery_issue", "interrupted")


class Job(Base):
    __tablename__ = "convoflow_jobs"
    __table_args__ = (UniqueConstraint("workflow_id", "due_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    workflow_id: Mapped[int] = mapped_column(ForeignKey("convoflow_workflows.id", ondelete="CASCADE"), index=True)
    revision: Mapped[int]
    generation: Mapped[str] = mapped_column(String(32))
    due_at: Mapped[datetime]
    deliver: Mapped[bool]
    status: Mapped[str] = mapped_column(String(24), index=True)
    started_at: Mapped[datetime | None]
    claim_token: Mapped[str | None] = mapped_column(String(32))
    heartbeat_at: Mapped[datetime | None]
    retry_at: Mapped[datetime | None]
    failures: Mapped[int] = mapped_column(default=0, server_default="0")
    failure_reason: Mapped[str | None] = mapped_column(String(48))
    model_started: Mapped[bool] = mapped_column(default=False, server_default=false())
    run_id: Mapped[int | None] = mapped_column(ForeignKey("convoflow_runs.id", ondelete="SET NULL"))


class JobPage(Base):
    """Frozen membership and committed per-message projections, never chat text."""

    __tablename__ = "convoflow_job_pages"

    job_id: Mapped[int] = mapped_column(ForeignKey("convoflow_jobs.id", ondelete="CASCADE"), primary_key=True)
    position: Mapped[int] = mapped_column(primary_key=True)
    message_ids: Mapped[list[int]] = mapped_column(JSON)
    results: Mapped[list | None] = mapped_column(JSON(none_as_null=True))


class Delivery(Base):
    __tablename__ = "convoflow_deliveries"

    run_id: Mapped[int] = mapped_column(ForeignKey("convoflow_runs.id", ondelete="CASCADE"), primary_key=True)
    status: Mapped[str] = mapped_column(String(24))
    key: Mapped[str] = mapped_column(String(48))
    started_at: Mapped[datetime]


def next_occurrence(schedule: Schedule | ScheduleInput, after: datetime) -> datetime:
    """Return the first eligible wall-clock time strictly after a naive UTC instant."""
    zone = ZoneInfo(schedule.timezone)
    local_day = after.replace(tzinfo=timezone.utc).astimezone(zone).date()
    for offset in range(15):
        day = local_day + timedelta(days=offset)
        if schedule.frequency == "weekly" and day.weekday() != schedule.weekday:
            continue
        wall_time = datetime.combine(day, time.fromisoformat(schedule.local_time))
        # Skip nonexistent DST times and use the first occurrence of repeated times.
        utc = wall_time.replace(tzinfo=zone, fold=0).astimezone(timezone.utc)
        if utc.astimezone(zone).replace(tzinfo=None) == wall_time and utc.replace(tzinfo=None) > after:
            return utc.replace(tzinfo=None)
    raise ValueError("No scheduled occurrence found.")
