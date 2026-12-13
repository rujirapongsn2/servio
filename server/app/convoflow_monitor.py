"""Read-only watchdog independent of the scheduler. Also usable as a one-shot probe."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.convoflow_schedule_types import ACTIVE, LATE_AFTER, LEASE, Job, Schedule, WorkerPulse, stalled_filter
from app.db_config import get_db

logger = logging.getLogger(__name__)
STALE_AFTER = timedelta(seconds=90)
CHECK_SECONDS = 30


def pulse(db, now):
    # Multiple workers can finish ticks out of order. Never move the shared clock backwards.
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    db.execute(insert(WorkerPulse).values(id=1, seen_at=now).on_conflict_do_update(
        index_elements=[WorkerPulse.id], set_={"seen_at": now}, where=WorkerPulse.seen_at < now))


def health(db, now, workflows=None):
    def scoped(query, model):
        return query if workflows is None else query.where(model.workflow_id.in_(workflows))

    seen = db.scalar(select(WorkerPulse.seen_at).where(WorkerPulse.id == 1))
    scheduled = db.scalar(scoped(select(func.min(Schedule.next_at)).where(Schedule.enabled.is_(True)), Schedule))
    oldest, expired, stalled = db.execute(scoped(select(
        func.min(Job.due_at), func.count().filter(Job.status == "running", func.coalesce(
            Job.heartbeat_at, Job.started_at, Job.due_at) <= now - LEASE),
        func.count().filter(stalled_filter(now)),
    ).where(Job.status.in_(ACTIVE)), Job)).one()
    if scheduled and scheduled <= now:
        oldest = min(scheduled, oldest) if oldest else scheduled
    if seen is None:
        status = "missing"
    elif seen <= now - STALE_AFTER:
        status = "stale"
    elif expired:
        status = "expired"
    elif stalled:
        status = "stalled"
    elif scheduled and scheduled <= now - LATE_AFTER:
        status = "overdue"
    else:
        status = "healthy"

    def iso(value):
        return value.replace(tzinfo=timezone.utc).isoformat() if value else None

    return {"status": status, "required": scheduled is not None or oldest is not None,
            "checked_at": iso(now), "last_seen_at": iso(seen), "oldest_at": iso(oldest)}


def check(db, now, previous):
    info = health(db, now)
    state = info["status"] if info["required"] else "idle"
    if state != previous:
        if state not in {"healthy", "idle"}:
            logger.error("ConvoFlow alert status=%s last_seen=%s oldest=%s",
                         state, info["last_seen_at"], info["oldest_at"])
        elif previous not in {None, "healthy", "idle"}:
            logger.info("ConvoFlow alert cleared status=%s", state)
    return state


def inspect_queue(previous):
    with get_db() as db:
        return check(db, datetime.now(timezone.utc).replace(tzinfo=None), previous)


async def monitor_loop():
    previous = None
    while True:
        try:
            previous = await asyncio.to_thread(inspect_queue, previous)
        except Exception as error:
            if previous != "unavailable":
                logger.error("ConvoFlow monitor unavailable: %s", type(error).__name__)
            previous = "unavailable"
        await asyncio.sleep(CHECK_SECONDS)


if __name__ == "__main__":
    try:
        with get_db() as session:
            result = health(session, datetime.now(timezone.utc).replace(tzinfo=None))
    except Exception:
        print(json.dumps({"status": "unavailable"}))
        raise SystemExit(2)
    print(json.dumps(result))
    raise SystemExit(0 if result["status"] == "healthy" else 1)
