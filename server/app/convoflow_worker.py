"""Dispatch and execute durable ConvoFlow schedules."""
import asyncio
from contextlib import contextmanager
import logging
from threading import Event, Thread
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.orm import aliased
from sqlalchemy.exc import OperationalError, TimeoutError as PoolTimeout

from app.convoflow import (
    BatchClaim, BatchPaused, InputLimit, RevisionChanged, SourceChanged, Run, Workflow, WorkspaceWorkflow, build_run, deliver_run, delivered,
    delivery_reason, now_utc, owned, principal, refuse_delivery, require_editor, run_info,
)
from app.convoflow_action import DestinationChanged
from app.convoflow_monitor import pulse
from app.convoflow_schedule_types import (
    ACTIVE, CONFIRMED, LEASE, RETRY_DELAYS, Job, JobPage, Schedule, audit_job, delivery_outcome, record_slots, stalled, stalled_filter,
)
from app.database import is_operator_only_user
from app.db_config import get_db
from app.orm_models import Admin

logger = logging.getLogger(__name__)
HEARTBEAT_SECONDS = 30


class DeliveryRetry(Exception):
    """A destination certainly did not take the request, so its receipt can be tried again."""


def _release(db, job, status, reason=None):
    job.status, job.failure_reason = status, reason
    job.claim_token = None
    audit_job(db, job, now_utc(), "job")
    if status != "retrying":
        job.retry_at = None
    if status not in {"queued", "retrying"}:
        db.execute(delete(JobPage).where(JobPage.job_id == job.id))
    # Pause a workspace schedule that lost access, unless some destinations still received this slot.
    if (status == "blocked" and reason == "access_changed" and db.get(WorkspaceWorkflow, job.workflow_id) is not None
            and not (job.run_id is not None and set(CONFIRMED) & set(delivered(db, job.run_id)))):
        db.execute(update(Schedule).where(Schedule.workflow_id == job.workflow_id, Schedule.generation == job.generation)
                   .values(enabled=False, next_at=None, generation=uuid4().hex))


def _recover(db, job, now, reason, *, retry=True):
    """Only repeat work for which we can rule out an external side effect."""
    states = delivered(db, job.run_id) if job.run_id is not None else []
    if job.run_id is None and job.model_started:
        _release(db, job, "dead_letter", "model_interrupted")
        return
    if retry and (not states or any(status in (None, "retryable") for status in states)):
        job.failures += 1
    else:
        retry = False
    if not retry or job.failures > len(RETRY_DELAYS):
        if states:
            status = delivery_outcome(status or "retryable" for status in states)
            _release(db, job, status, delivery_reason(status))
        else:
            _release(db, job, "dead_letter", reason)
    else:
        job.retry_at = now + RETRY_DELAYS[job.failures - 1]
        _release(db, job, "retrying", reason)


def enqueue_due(now):
    with get_db() as db:
        last_seen = func.coalesce(Job.heartbeat_at, Job.started_at)
        expired = db.scalars(select(Job).where(
            Job.status == "running", or_(last_seen.is_(None), last_seen <= now - LEASE, stalled_filter(now)),
        ).order_by(Job.id).limit(50).with_for_update(skip_locked=True)).all()
        for job in expired:
            if not job.claim_token:
                # Legacy jobs lack a trustworthy marker for an in-flight model request.
                _release(db, job, "interrupted", "legacy_claim")
            else:
                _recover(db, job, now, "stalled" if stalled(job, now) else "lease_expired")
        due = db.execute(select(Schedule, Workflow.owner_id, WorkspaceWorkflow.workflow_id)
                         .join(Workflow, Workflow.id == Schedule.workflow_id)
                         .outerjoin(WorkspaceWorkflow, Workflow.id == WorkspaceWorkflow.workflow_id)
                         .where(Schedule.enabled.is_(True), Schedule.next_at <= now)
                         .order_by(Schedule.next_at).limit(20).with_for_update(of=Schedule, skip_locked=True)).all()
        for schedule, owner_id, scoped_id in due:
            record_slots(db, schedule, now, owner_id=None if scoped_id else owner_id)


def claim(now) -> BatchClaim | None:
    with get_db() as db:
        # A locked, paused or delayed predecessor must still block later slots of this workflow.
        earlier = aliased(Job)
        pending = select(earlier.id).where(
            earlier.workflow_id == Job.workflow_id, earlier.due_at < Job.due_at,
            earlier.status.in_(ACTIVE),
        ).exists()
        job = db.scalar(select(Job).where(~pending, or_(
            Job.status == "queued", and_(Job.status == "retrying", Job.retry_at <= now),
        )).order_by(Job.due_at, Job.id).limit(1).with_for_update(skip_locked=True))
        pulse(db, now)
        if job is None:
            return None
        job.status, job.started_at, job.heartbeat_at = "running", now, now
        job.retry_at, job.failure_reason = None, None
        job.last_progress_at, job.current_node = now, "resume" if job.run_id else "input"
        job.claim_token = uuid4().hex
        audit_job(db, job, now, "claim")
        return BatchClaim(job.id, job.claim_token)


def _active(batch, now):
    return (Job.id == batch.job_id, Job.status == "running", Job.claim_token == batch.token,
            Job.heartbeat_at > now - LEASE, ~stalled_filter(now))


def heartbeat(batch: BatchClaim, now) -> bool:
    with get_db() as db:
        result = db.execute(update(Job).where(*_active(batch, now), Job.heartbeat_at <= now).values(heartbeat_at=now))
        if result.rowcount == 1:
            pulse(db, now)
            return True
        return False


@contextmanager
def _keep_alive(batch):
    stop = Event()

    def renew():
        while not stop.wait(HEARTBEAT_SECONDS):
            try:
                if not heartbeat(batch, now_utc()):
                    return
            except Exception as error:
                logger.warning("ConvoFlow heartbeat %s failed: %s", batch.job_id, type(error).__name__)

    thread = Thread(target=renew, name=f"convoflow-heartbeat-{batch.job_id}", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=1)


def _execute(batch):
    with get_db() as db:
        job = db.scalar(select(Job).where(*_active(batch, now_utc())))
        if job is None:
            return None
        workflow = db.get(Workflow, job.workflow_id)
        schedule = db.get(Schedule, job.workflow_id)
        if (not schedule or not schedule.enabled or schedule.revision != job.revision
                or workflow.revision != job.revision or schedule.generation != job.generation):
            raise RevisionChanged(409, "Queued schedule is no longer current.")
        workflow_id, revision, due, delivery = job.workflow_id, job.revision, job.due_at, job.deliver
        generation = job.generation
        scoped = db.get(WorkspaceWorkflow, workflow_id) is not None
        actor_id = schedule.run_as_id if scoped else workflow.owner_id
        if job.actor_id is not None and job.actor_id != actor_id:
            raise HTTPException(403, "Schedule authority changed.")
        actor = db.get(Admin, actor_id) if actor_id is not None else None
        if actor is None:
            raise HTTPException(403, "Schedule account no longer exists.")
        user = actor.username
        if not scoped:
            if is_operator_only_user(user):
                raise HTTPException(403, "Owner has no schedule access.")
            require_editor(user)
        run = None
        if job.run_id is not None:
            # The worker died after committing a Run but before creating a Delivery.
            owned(db, user, workflow_id, write=True)
            saved = db.get(Run, job.run_id)
            if not saved or saved.workflow_id != workflow_id or saved.revision != revision:
                raise RevisionChanged(409, "Saved run is no longer current.")
            run = run_info(db, user, saved)

    options = dict(schedule_generation=generation, actor_id=actor_id if scoped else None, claim=batch)
    if run is None:
        run = build_run(workflow_id, revision, user, due, **options)
    if not delivery or run["status"] != "succeeded":
        return run["status"]
    actions = [node for node in run["logic"] if node["kind"] == "action" and not node["skipped"]]
    if not actions:
        return "no_match"
    if any(node.get("action", {}).get("status") == "source_unavailable" for node in actions):
        raise SourceChanged()
    states = []
    for node in actions:
        state = node.get("action", {}).get("status")
        if state in ("preview", "retryable"):
            try:
                state = deliver_run(workflow_id, run["id"], user, action_id=node["node_id"],
                                    operation="send" if state == "preview" else "retry", **options)["status"]
            except DestinationChanged:
                # One lost approval must not stop the other destinations.
                state = "blocked"
                with get_db() as db:
                    batch.lock(db, workflow_id, run_id=run["id"])
                    refuse_delivery(db, db.get(Run, run["id"]), node["node_id"], principal(db, user).id, batch.job_id)
        states.append(state)
    if "retryable" in states:
        raise DeliveryRetry()
    return delivery_outcome(states)


def _finish(batch, status, reason=None):
    now = now_utc()
    with get_db() as db:
        job = db.scalar(select(Job).where(*_active(batch, now)).with_for_update())
        if job is None:
            return
        if status in {"recover", "dead_letter"}:
            _recover(db, job, now, reason, retry=status == "recover")
            return
        # A block found later must not hide a request that may already have arrived.
        uncertain = status == "blocked" and job.run_id is not None and {"unconfirmed", "sending"} & set(delivered(db, job.run_id))
        _release(db, job, *(("unconfirmed", delivery_reason("unconfirmed")) if uncertain else (status, reason)))


def process(batch: BatchClaim):
    with _keep_alive(batch):
        try:
            status = _execute(batch)
        except BatchPaused:
            _finish(batch, "queued")
        except DeliveryRetry:
            _finish(batch, "recover", "delivery_retry")
        except InputLimit:
            _finish(batch, "blocked", "input_limit")
        except RevisionChanged:
            _finish(batch, "blocked", "revision_changed")
        except SourceChanged:
            _finish(batch, "blocked", "source_changed")
        except HTTPException as error:
            if error.status_code in {403, 404, 409}:
                _finish(batch, "blocked", "access_changed")
            elif error.status_code in {408, 429} or error.status_code >= 500:
                _finish(batch, "recover", "service_error")
            else:
                _finish(batch, "failed", "invalid_request")
        except (ConnectionError, TimeoutError, PoolTimeout, OperationalError) as error:
            _finish(batch, "recover", "connection_error" if isinstance(error, ConnectionError) else "service_error")
        except Exception as error:
            logger.warning("ConvoFlow job %s failed: %s", batch.job_id, type(error).__name__)
            # Unexpected code failures should not be retried blindly. A receipt takes precedence.
            _finish(batch, "dead_letter", "worker_error")
        else:
            if status is not None:
                _finish(batch, status, delivery_reason(status))


def work_once():
    now = now_utc()
    enqueue_due(now)
    batch = claim(now)
    if batch is not None:
        process(batch)
    return batch is not None


async def schedule_loop():
    while True:
        try:
            worked = await asyncio.to_thread(work_once)
        except Exception as error:
            logger.warning("ConvoFlow scheduler tick failed: %s", type(error).__name__)
            worked = False
        await asyncio.sleep(1 if worked else 5)


async def incident_loop():
    from app.convoflow_incidents import dispatch
    while True:
        try:
            await asyncio.to_thread(dispatch, get_db, now_utc())
        except Exception as error:
            logger.warning("Incident worker tick failed: %s", type(error).__name__)
        await asyncio.sleep(2)


async def worker_loop():
    await asyncio.gather(schedule_loop(), incident_loop())


if __name__ == "__main__":
    asyncio.run(worker_loop())
