"""Dispatch and execute durable ConvoFlow schedules."""
import asyncio
from datetime import timedelta
import logging

from fastapi import HTTPException
from sqlalchemy import select, update

from app.convoflow import Workflow, WorkspaceWorkflow, build_run, deliver_run, now_utc, require_editor
from app.convoflow_schedule_types import Job, Schedule, next_occurrence
from app.database import is_operator_only_user
from app.db_config import get_db
from app.orm_models import Admin

logger = logging.getLogger(__name__)
LEASE = timedelta(minutes=5)


def enqueue_due(now):
    with get_db() as db:
        db.execute(update(Job).where(Job.status == "running", Job.started_at <= now - LEASE)
                   .values(status="interrupted"))
        due = db.scalars(select(Schedule).join(Workflow, Workflow.id == Schedule.workflow_id)
                         .where(Schedule.enabled.is_(True), Schedule.next_at <= now)
                         .order_by(Schedule.next_at).limit(20).with_for_update(of=Schedule, skip_locked=True)).all()
        for schedule in due:
            slot = schedule.next_at
            schedule.next_at = next_occurrence(schedule, now)
            existing = db.scalar(select(Job.id).where(Job.workflow_id == schedule.workflow_id, Job.due_at == slot))
            if existing is not None:
                continue
            active = db.scalar(select(Job.id).where(Job.workflow_id == schedule.workflow_id,
                                                    Job.status.in_(("queued", "running"))).limit(1))
            db.add(Job(workflow_id=schedule.workflow_id, revision=schedule.revision, generation=schedule.generation, due_at=slot,
                       deliver=schedule.deliver, status="skipped" if active or slot <= now - LEASE else "queued"))


def claim(now):
    with get_db() as db:
        job = db.scalar(select(Job).where(Job.status == "queued").order_by(Job.due_at, Job.id)
                        .limit(1).with_for_update(skip_locked=True))
        if job is None:
            return None
        job.status, job.started_at = "running", now
        return job.id


def process(job_id):
    status, run_id = "failed", None
    scoped = False
    try:
        with get_db() as db:
            job = db.get(Job, job_id)
            workflow = db.get(Workflow, job.workflow_id)
            schedule = db.get(Schedule, job.workflow_id)
            if (not schedule or not schedule.enabled or schedule.revision != job.revision
                    or workflow.revision != job.revision or schedule.generation != job.generation):
                raise HTTPException(409, "Queued schedule is no longer current.")
            workflow_id, revision, due, delivery = job.workflow_id, job.revision, job.due_at, job.deliver
            generation = job.generation
            scoped = db.get(WorkspaceWorkflow, workflow_id) is not None
            actor_id = schedule.run_as_id if scoped else workflow.owner_id
            actor = db.get(Admin, actor_id) if actor_id is not None else None
            if actor is None:
                raise HTTPException(403, "Schedule account no longer exists.")
            user = actor.username
        if scoped:
            run = build_run(workflow_id, revision, user, due, schedule_generation=generation, actor_id=actor_id)
        else:
            if is_operator_only_user(user):
                raise HTTPException(403, "Owner has no schedule access.")
            require_editor(user)
            run = build_run(workflow_id, revision, user, due)
        run_id = run["id"]
        processing = run["status"]
        action = next((node for node in run["logic"] if node["kind"] == "action"), None)
        if not delivery or processing != "succeeded":
            status = processing
        elif not action or action["skipped"]:
            status = "no_match"
        elif action.get("action", {}).get("status") != "preview":
            status = "blocked"
        else:
            options = {"actor_id": actor_id} if scoped else {}
            # Once dispatch begins an unexpected transport failure may follow a successful send.
            status = "unconfirmed"
            outcome = deliver_run(workflow_id, run_id, user, schedule_generation=generation, **options)["status"]
            status = {"sent": "succeeded", "unconfirmed": "unconfirmed", "rejected": "delivery_failed",
                      "blocked": "blocked"}.get(outcome, "delivery_issue")
    except HTTPException as error:
        status = "blocked" if error.status_code in {403, 404, 409} else "failed"
    except Exception as error:
        logger.warning("ConvoFlow job %s failed: %s", job_id, type(error).__name__)
    finally:
        with get_db() as db:
            if scoped and status == "blocked":
                db.execute(update(Schedule).where(Schedule.workflow_id == workflow_id, Schedule.generation == generation)
                           .values(enabled=False, next_at=None))
            db.execute(update(Job).where(Job.id == job_id, Job.status == "running")
                       .values(status=status, run_id=run_id))


def work_once():
    now = now_utc()
    enqueue_due(now)
    job_id = claim(now)
    if job_id is not None:
        process(job_id)
    return job_id is not None


async def worker_loop():
    while True:
        try:
            worked = await asyncio.to_thread(work_once)
        except Exception as error:
            logger.warning("ConvoFlow scheduler tick failed: %s", type(error).__name__)
            worked = False
        await asyncio.sleep(1 if worked else 5)


if __name__ == "__main__":
    asyncio.run(worker_loop())
