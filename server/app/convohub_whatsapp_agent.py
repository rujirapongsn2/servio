"""WhatsApp AI replies (PRD P2.4.2): a Workspace Team Agent answers rooms that are in AI mode.

The newest customer text in a room is answered once. The state is checked before the model is called and again under
the number's row lock before the reply is reserved: the binding and the room must still be on the generations the
job started with, the message must still be the newest one from the customer, and the pre-send policy (consent and
the 24-hour window) must pass. A takeover during generation therefore discards the answer. Sending uses the same
reservation, Meta call and outcome handling as staff replies, and is never retried.
"""
import asyncio
from dataclasses import dataclass
import logging
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select

from app import convohub_whatsapp_send as send
from app.auth import get_current_user
from app.convohub_registry import WorkspaceChannel, principal
from app.convohub_whatsapp import (
    SEND_WINDOW, WhatsAppAccount, WhatsAppMessage, WhatsAppNumber, WhatsAppThread, now, unseal,
)
from app.convohub_whatsapp_inbox import (
    ActiveAgent, WhatsAppAgent, active_agent, number_role, response_mode,
)
from app.db_config import get_db
from app.omnichannel_consent import consent_state
from app.omnichannel_policy import Outbound, SendFacts, check
from app.workspace_teams import WorkspaceTeam, bindable_teams, reply_workspace_team

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/workspaces/{workspace_id}/whatsapp", tags=["convohub"])
CONTEXT_MESSAGES = 25
AGENT_TIMEOUT = 25
MANAGERS = frozenset({"owner", "manager"})


@dataclass(frozen=True)
class ReplyJob:
    channel_id: int
    thread_id: int
    inbound_id: int
    agent_generation: str
    thread_generation: str | None


def newest_from_customer(db, thread_id: int) -> WhatsAppMessage | None:
    """By the customer's send time: Meta may deliver an older message after a newer one."""
    return db.scalar(select(WhatsAppMessage).where(
        WhatsAppMessage.thread_id == thread_id, WhatsAppMessage.role == "user",
    ).order_by(WhatsAppMessage.occurred_at.desc(), WhatsAppMessage.id.desc()).limit(1))


def plan_replies(db, texts: list[tuple[int, int, int]]) -> list[ReplyJob]:
    """One job per room answering with AI, when its newest customer message is a text from this delivery.

    A message delivered late, after a newer one, is not answered on its own.
    """
    delivered = {message_id for _, _, message_id in texts}
    jobs = []
    for channel_id, thread_id in dict.fromkeys((channel_id, thread_id) for channel_id, thread_id, _ in texts):
        agent = active_agent(db, channel_id)
        thread = db.get(WhatsAppThread, thread_id)
        newest = newest_from_customer(db, thread_id)
        if response_mode(db, thread, agent) == "AI" and newest.id in delivered:
            jobs.append(ReplyJob(channel_id, thread_id, newest.id, agent.generation, thread.generation))
    return jobs


def reply_state(db, job: ReplyJob, *, lock_team: bool = False) -> tuple[ActiveAgent, WhatsAppThread] | None:
    agent = active_agent(db, job.channel_id, lock_team=lock_team)
    thread = db.get(WhatsAppThread, job.thread_id)
    if (agent is None or thread is None or agent.generation != job.agent_generation
            or thread.generation != job.thread_generation or response_mode(db, thread, agent) != "AI"):
        return None
    newest = newest_from_customer(db, thread.id)
    return (agent, thread) if newest is not None and newest.id == job.inbound_id else None


def allowed(db, thread: WhatsAppThread) -> bool:
    link = db.get(WorkspaceChannel, thread.channel_id)
    at = now()
    facts = SendFacts(
        sender="ai", consent=consent_state(db, link.workspace_id, "whatsapp", thread.wa_id), now=at,
        last_inbound_at=db.scalar(select(func.max(WhatsAppMessage.occurred_at)).where(
            WhatsAppMessage.thread_id == thread.id, WhatsAppMessage.role == "user")),
    )
    return check("whatsapp", Outbound("text"), facts).allowed


def prepare(job: ReplyJob) -> tuple[ActiveAgent, list[dict]] | None:
    with get_db() as db:
        state = reply_state(db, job)
        if state is None or not allowed(db, state[1]):
            return None
        inbound = db.get(WhatsAppMessage, job.inbound_id)
        rows = list(db.scalars(select(WhatsAppMessage).where(
            WhatsAppMessage.thread_id == job.thread_id, WhatsAppMessage.occurred_at <= inbound.occurred_at,
            WhatsAppMessage.status.not_in(("sending", "failed", "unconfirmed")),
        ).order_by(WhatsAppMessage.occurred_at.desc(), WhatsAppMessage.id.desc()).limit(CONTEXT_MESSAGES)))
        return state[0], [{"role": row.role, "content": row.text} for row in reversed(rows)]


def reserve_reply(job: ReplyJob, text: str) -> send.Reservation | None:
    """Checks the state again under the number's lock, then stores the answer as "sending"."""
    with get_db() as db:
        db.get(WhatsAppNumber, job.channel_id, with_for_update=True)
        state = reply_state(db, job, lock_team=True)
        if state is None:
            return None
        agent, thread = state
        number = db.get(WhatsAppNumber, job.channel_id)
        account = db.get(WhatsAppAccount, number.account_id)
        if number.phone_number_id is None or not account.enabled or account.deleted_at is not None:
            return None
        at = now()
        if not allowed(db, thread) or db.scalar(select(WhatsAppMessage.id).where(
                WhatsAppMessage.thread_id == thread.id, WhatsAppMessage.status == "sending",
                WhatsAppMessage.occurred_at > at - SEND_WINDOW).limit(1)):
            return None
        row = WhatsAppMessage(
            channel_id=job.channel_id, thread_id=thread.id, wamid=None, request_id=None, sender_id=None,
            role="assistant", message_type="text", text=text, status="sending",
            details={"agent_team": agent.team_id}, occurred_at=at, received_at=at,
        )
        db.add(row)
        db.flush()
        payload = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": thread.wa_id,
                   "type": "text", "text": {"preview_url": False, "body": text}}
        return send.Reservation(row.id, unseal(account)["access_token"], number.phone_number_id, payload)


async def reply_with_agent(job: ReplyJob) -> None:
    prepared = await asyncio.to_thread(prepare, job)
    if prepared is None:
        return
    agent, context = prepared
    from app.convoflow_incidents import agent_signal
    try:
        async with asyncio.timeout(AGENT_TIMEOUT):
            answer = await reply_workspace_team(agent.team, context)
    except Exception:
        await asyncio.to_thread(agent_signal, get_db, job.channel_id, job.thread_id, job.inbound_id, "ai_failed")
        raise
    text = answer.text.strip()[:4096]
    if not text:
        await asyncio.to_thread(agent_signal, get_db, job.channel_id, job.thread_id, job.inbound_id, "ai_uncertain")
        return
    reservation = await asyncio.to_thread(reserve_reply, job, text)
    if reservation is None:
        return
    status, wamid, code = await send.post_message(reservation.token, reservation.phone_number_id, reservation.payload)
    await asyncio.to_thread(send.finish, reservation.message_id, status, wamid, code)


async def reply_all(jobs: list[ReplyJob]) -> None:
    for job in jobs:
        try:
            await reply_with_agent(job)
        except Exception:
            logger.warning("WhatsApp AI reply failed for conversation %s", job.thread_id, exc_info=True)


class AgentBinding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    team_id: Annotated[int, Field(strict=True, gt=0)] | None


def managed_number(db, workspace_id: int, channel_id: int, user: str) -> WorkspaceChannel:
    if number_role(db, workspace_id, channel_id, principal(db, user)) not in MANAGERS:
        raise HTTPException(404, "WhatsApp number not found")
    return db.get(WorkspaceChannel, channel_id)


def binding_info(db, link: WorkspaceChannel) -> dict:
    binding = db.get(WhatsAppAgent, link.channel_id)
    agent = active_agent(db, link.channel_id)
    return {"team_id": binding.team_id if binding and agent else None,
            "teams": [{"id": team.id, "name": team.name}
                      for team in db.scalars(bindable_teams(link).order_by(WorkspaceTeam.name))]}


@router.get("/channels/{channel_id}/agent")
def read_agent(workspace_id: int, channel_id: int, user: str = Depends(get_current_user)):
    with get_db() as db:
        return binding_info(db, managed_number(db, workspace_id, channel_id, user))


@router.put("/channels/{channel_id}/agent")
def save_agent(workspace_id: int, channel_id: int, action: AgentBinding, user: str = Depends(get_current_user)):
    with get_db() as db:
        link = managed_number(db, workspace_id, channel_id, user)
        db.get(WhatsAppNumber, channel_id, with_for_update=True)
        binding = db.get(WhatsAppAgent, channel_id)
        if action.team_id is None:
            if binding:
                db.delete(binding)
        else:
            team = db.scalar(bindable_teams(link).where(WorkspaceTeam.id == action.team_id).with_for_update())
            if team is None:
                raise HTTPException(404, "Team Agent is unavailable")
            if binding is None:
                binding = WhatsAppAgent(channel_id=channel_id)
                db.add(binding)
            binding.team_id, binding.generation = team.id, str(uuid4())
        db.flush()
        return binding_info(db, link)
