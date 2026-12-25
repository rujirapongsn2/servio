"""Civil-time schedules and durable queue records for ConvoFlow."""
from functools import lru_cache
from datetime import datetime, time, timedelta, timezone
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator
from sqlalchemy import ForeignKey, JSON, String, UniqueConstraint, false, func, select
from sqlalchemy.orm import Mapped, mapped_column

from app.orm_models import Base


@lru_cache(maxsize=256)
def cron_fields(expression):
    fields = expression.split()
    if len(fields) != 5:
        raise ValueError("Use five numeric cron fields")
    values = []
    for field, (low, high) in zip(fields, ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))):
        selected = set()
        for token in field.split(","):
            span, slash, stride = token.partition("/")
            if slash and (not stride.isdecimal() or int(stride) < 1):
                raise ValueError("Invalid cron step")
            start, dash, stop = span.partition("-")
            if span == "*":
                left, right = low, high
            elif start.isdecimal() and (not dash or stop.isdecimal()):
                left = int(start)
                right = int(stop) if dash else high if slash else left
            else:
                raise ValueError("Invalid cron range")
            if not low <= left <= right <= high:
                raise ValueError("Cron value out of range")
            selected.update(range(left, right + 1, int(stride) if slash else 1))
        values.append(sorted(selected))
    return values


def cron_next(expression, zone, after):
    minutes, hours, days, months, weekdays = cron_fields(expression)
    fields = expression.split()
    local = after.replace(tzinfo=timezone.utc).astimezone(zone)
    # Recurring schedules also run in the repeated hour. A fixed time runs once, on its first pass.
    folds = (0, 1) if any(field.startswith("*") for field in fields[:2]) else (0,)
    # Include the longest gap between leap days across a non-leap century.
    for offset in range(366 * 9):
        day = local.date() + timedelta(days=offset)
        if day.month not in months:
            continue
        dom = day.day in days
        dow = day.isoweekday() in weekdays or (day.isoweekday() == 7 and 0 in weekdays)
        if not ((dom and dow) if fields[2].startswith("*") or fields[4].startswith("*") else (dom or dow)):
            continue
        for hour in hours:
            if offset == 0 and hour < local.hour:
                continue
            for fold in folds:
                for minute in minutes:
                    wall = datetime.combine(day, time(hour, minute))
                    utc = wall.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
                    if utc.replace(tzinfo=None) > after and utc.astimezone(zone).replace(tzinfo=None) == wall:
                        return utc.replace(tzinfo=None)
    raise ValueError("Cron expression has no calendar occurrence")


class ScheduleInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    frequency: Literal["daily", "weekly", "interval", "cron"] = "daily"
    interval_minutes: int = Field(60, ge=1, le=10080)
    cron: str = Field("0 9 * * *", max_length=100)

    @model_validator(mode="after")
    def valid_cron(self):
        if self.frequency == "cron":
            cron_next(self.cron, ZoneInfo(self.timezone), datetime(2024, 1, 1))
        return self

    local_time: Annotated[str, StringConstraints(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")] = "09:00"
    timezone: Annotated[str, StringConstraints(max_length=64)] = "Asia/Bangkok"
    weekday: Annotated[int, Field(ge=0, le=6)] = 0
    missed_policy: Literal["backfill", "run_once", "coalesce", "skip"] = "backfill"
    deliver: bool = False
    revision: Annotated[int, Field(gt=0)]
    generation: str | None = Field(None, max_length=32)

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
    interval_minutes: Mapped[int] = mapped_column(server_default="60")
    cron: Mapped[str] = mapped_column(String(100), server_default="0 9 * * *")
    frequency: Mapped[str] = mapped_column(String(8))
    local_time: Mapped[str] = mapped_column(String(5))
    timezone: Mapped[str] = mapped_column(String(64))
    weekday: Mapped[int]
    deliver: Mapped[bool]
    missed_policy: Mapped[str] = mapped_column(String(16), server_default="skip")
    next_at: Mapped[datetime | None] = mapped_column(index=True)
    # The review code of each Action a person accepted. A send whose destination or recipient differs is refused.
    reviewed: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}")


LEASE = timedelta(minutes=5)
STALL_AFTER = timedelta(minutes=10)
MAX_EXECUTION = timedelta(minutes=30)
RETRY_DELAYS = (timedelta(seconds=30), timedelta(minutes=2))
REVIEW_STATES = ("failed", "partial", "blocked", "delivery_failed", "dead_letter", "unconfirmed", "delivery_issue", "interrupted")


class Job(Base):
    __tablename__ = "convoflow_jobs"
    __table_args__ = (UniqueConstraint("workflow_id", "due_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    workflow_id: Mapped[int] = mapped_column(ForeignKey("convoflow_workflows.id", ondelete="CASCADE"), index=True)
    revision: Mapped[int]
    generation: Mapped[str] = mapped_column(String(32))
    actor_id: Mapped[int | None]
    due_at: Mapped[datetime]
    slot_reason: Mapped[str | None] = mapped_column(String(32))
    merged_into_at: Mapped[datetime | None]
    deliver: Mapped[bool]
    status: Mapped[str] = mapped_column(String(24), index=True)
    started_at: Mapped[datetime | None]
    claim_token: Mapped[str | None] = mapped_column(String(32))
    heartbeat_at: Mapped[datetime | None]
    last_progress_at: Mapped[datetime | None]
    current_node: Mapped[str | None] = mapped_column(String(64))
    input_count: Mapped[int | None]
    next_page: Mapped[int] = mapped_column(default=0, server_default="0")
    processed_count: Mapped[int] = mapped_column(default=0, server_default="0")
    reviewed_at: Mapped[datetime | None]
    reviewed_by: Mapped[int | None]
    retry_at: Mapped[datetime | None]
    failures: Mapped[int] = mapped_column(default=0, server_default="0")
    failure_reason: Mapped[str | None] = mapped_column(String(48))
    model_started: Mapped[bool] = mapped_column(default=False, server_default=false())
    run_id: Mapped[int | None] = mapped_column(ForeignKey("convoflow_runs.id", ondelete="SET NULL"))
    # The accounts this slot reads and the ones it could not, fixed when its input is first frozen.
    sources: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))


def stalled(job, now):
    progress = job.last_progress_at or job.started_at
    return job.status == "running" and bool(
        (progress and progress <= now - STALL_AFTER)
        or (job.started_at and job.started_at <= now - MAX_EXECUTION))


def stalled_filter(now):
    return (Job.status == "running") & (
        (func.coalesce(Job.last_progress_at, Job.started_at) <= now - STALL_AFTER) | (Job.started_at <= now - MAX_EXECUTION))


class WorkerPulse(Base):
    """Latest successful check-in across workers sharing this queue."""

    __tablename__ = "convoflow_worker_pulse"

    id: Mapped[int] = mapped_column(primary_key=True)
    seen_at: Mapped[datetime]


class AuditEvent(Base):
    """Append-only execution metadata. Never persist payloads, credentials or exception text."""

    __tablename__ = "convoflow_audit_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    workflow_id: Mapped[int] = mapped_column(ForeignKey("convoflow_workflows.id", ondelete="CASCADE"), index=True)
    revision: Mapped[int]
    actor_id: Mapped[int | None]
    job_id: Mapped[int | None] = mapped_column(index=True)
    run_id: Mapped[int | None] = mapped_column(index=True)
    at: Mapped[datetime]
    due_at: Mapped[datetime | None]
    stage: Mapped[str] = mapped_column(String(24))
    node_id: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(32))
    reason: Mapped[str | None] = mapped_column(String(48))


def audit_job(db, job, at, stage):
    db.add(AuditEvent(workflow_id=job.workflow_id, revision=job.revision, actor_id=job.actor_id,
                      job_id=job.id, run_id=job.run_id, at=at, due_at=job.due_at, stage=stage,
                      status=job.status, reason=job.slot_reason if stage == "schedule" else job.failure_reason))


class JobPage(Base):
    """Frozen membership and committed per-message projections, never chat text."""

    __tablename__ = "convoflow_job_pages"

    job_id: Mapped[int] = mapped_column(ForeignKey("convoflow_jobs.id", ondelete="CASCADE"), primary_key=True)
    position: Mapped[int] = mapped_column(primary_key=True)
    message_ids: Mapped[list[int | str]] = mapped_column(JSON)
    results: Mapped[list | None] = mapped_column(JSON(none_as_null=True))


class Delivery(Base):
    """One receipt per run and Action, so per recipient. The key never changes between attempts."""
    __tablename__ = "convoflow_deliveries"

    run_id: Mapped[int] = mapped_column(ForeignKey("convoflow_runs.id", ondelete="CASCADE"), primary_key=True)
    action_id: Mapped[str] = mapped_column(String(64), primary_key=True, server_default="")
    status: Mapped[str] = mapped_column(String(24))
    key: Mapped[str] = mapped_column(String(48))
    started_at: Mapped[datetime]
    attempts: Mapped[int] = mapped_column(default=1, server_default="1")
    payload_hash: Mapped[str | None] = mapped_column(String(64))


# How far a destination got. HTTP 2xx proves only the first; the others need a provider report.
CONFIRMED = ("accepted", "delivered", "read")


def delivery_outcome(statuses) -> str:
    """The job status for a set of receipts. The most uncertain or restrictive result wins."""
    found = {"unconfirmed" if status == "sending" else status for status in statuses}
    if "unconfirmed" in found:
        return "unconfirmed"
    if "blocked" in found:
        return "blocked"
    failed = found & {"rejected", "retryable"}
    if not found or found - failed - set(CONFIRMED):
        return "delivery_issue"
    if failed:
        return "partial" if found - failed else "delivery_failed"
    return "succeeded"


def next_occurrence(schedule: Schedule | ScheduleInput, after: datetime) -> datetime:
    """Return the first eligible wall-clock time strictly after a naive UTC instant."""
    zone = ZoneInfo(schedule.timezone)
    if schedule.frequency == "interval":
        return after + timedelta(minutes=schedule.interval_minutes)
    if schedule.frequency == "cron":
        return cron_next(schedule.cron, zone, after)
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


LATE_AFTER = timedelta(minutes=5)
ACTIVE = ("queued", "running", "retrying")


def record_slots(db, schedule: Schedule, now: datetime, *, owner_id, retiring=False):
    """Advance the locked schedule and record each civil-time slot in the same transaction."""
    if not schedule.enabled or schedule.next_at is None or schedule.next_at > now:
        return
    slots = []
    while schedule.next_at <= now:
        slots.append(schedule.next_at)
        schedule.next_at = next_occurrence(schedule, schedule.next_at)
    existing = set(db.scalars(select(Job.due_at).where(
        Job.workflow_id == schedule.workflow_id, Job.due_at.between(slots[0], slots[-1]))))
    slots = [slot for slot in slots if slot not in existing]
    if not slots:
        return
    busy = db.scalar(select(Job.id).where(
        Job.workflow_id == schedule.workflow_id, Job.status.in_(ACTIVE)).limit(1)) is not None
    policy = schedule.missed_policy
    latest = slots[-1]
    jobs = []
    for slot in slots:
        late = slot <= now - LATE_AFTER
        status, reason, target = "queued", "wait_previous" if busy else None, None
        if retiring:
            status, reason = "skipped", "schedule_changed"
        elif policy == "skip" and late:
            status, reason = "skipped", "late_skip"
        elif policy == "run_once" and slot != latest:
            status, reason = "skipped", "newer_slot"
        elif policy == "coalesce" and slot != latest:
            status, reason, target = "merged", "merged_into", latest
        elif late or (len(slots) > 1 and policy != "skip"):
            reason = policy
        jobs.append(Job(actor_id=schedule.run_as_id or owner_id, workflow_id=schedule.workflow_id,
                        revision=schedule.revision, generation=schedule.generation, due_at=slot,
                        deliver=schedule.deliver, status=status, slot_reason=reason, merged_into_at=target))
    db.add_all(jobs)
    db.flush()
    for job in jobs:
        audit_job(db, job, now, "schedule")
