"""LINE Messaging API for standalone ConvoHub channels."""
import asyncio
import base64
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
import hmac
from hashlib import sha256
import json
import logging
import os
import re
from time import monotonic
from typing import Annotated, Literal
from urllib.parse import quote
from uuid import uuid4

from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from sqlalchemy import CheckConstraint, ForeignKey, String, Text, UniqueConstraint, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, aliased, mapped_column

from app.auth import get_current_user
from app.convohub_inbox import ModeAction
from app.convoflow_summary import SourceExcerpt, assist_inbox
from app.convohub_line_attachments import LineAttachment, attachment_info, metadata_for, object_key, remove_objects, save_attachment
from app.convohub_s3 import MAX_PHOTO_BYTES, read_attachment
from app.convohub_line import DELIVERY_WINDOW, WEBHOOK_LIMIT, LineReply, event_time, now, public_time
from app.convohub_line_products import agent_reply
from app.convohub_line_setup import lookup_bot_id
from app.convohub_line_transport import ChatProfile, deliver, lookup_chat_name, lookup_chat_profile, signed, valid_id
from app.convohub_registry import (
    HubChannel, HubLineAccount, RegistryBase, Workspace, WorkspaceChannel,
    channel_role, manage_channel, principal, workspace_only_request,
)
from app.database import get_accessible_team_ids, has_team_access
from app.db_config import get_db
from app.omnichannel_consent import channel_consent, provider_consent
from app.omnichannel_policy import Outbound, SendFacts, check, refusal
from app.orm_models import Admin, TeamAgent, TeamUserMembership
from app.workspace_teams import TeamDraft, WorkspaceLineAgent, WorkspaceTeam, bindable_teams, reply_workspace_team

router = APIRouter(prefix="/convohub/registry/{channel_id}/line", tags=["convohub"])
public_router = APIRouter(prefix="/convohub/line", tags=["convohub"])
logger = logging.getLogger(__name__)
ProfileKey = tuple[int, int, str | None, str, str | None]
avatar_cache: OrderedDict[ProfileKey, tuple[float, ChatProfile | None]] = OrderedDict()
LINE_USER_ID = re.compile(r"U[0-9a-fA-F]{32}\Z")


class HubLineThread(RegistryBase):
    __tablename__ = "convohub_registry_line_threads"
    __table_args__ = (
        CheckConstraint("kind IN ('user', 'group')"),
        UniqueConstraint("channel_id", "kind", "recipient"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey(HubLineAccount.channel_id, ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(8))
    recipient: Mapped[str] = mapped_column(String(33))
    display_name: Mapped[str | None] = mapped_column(String(255))
    operator_id: Mapped[int | None] = mapped_column(ForeignKey(Admin.id, ondelete="SET NULL"))


class HubLineMessage(RegistryBase):
    __tablename__ = "convohub_registry_line_messages"
    __table_args__ = (
        UniqueConstraint("thread_id", "provider_id"),
        UniqueConstraint("thread_id", "event_id"),
        UniqueConstraint("thread_id", "request_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    thread_id: Mapped[int] = mapped_column(ForeignKey(HubLineThread.id, ondelete="CASCADE"), index=True)
    provider_id: Mapped[str | None] = mapped_column(String(128))
    event_id: Mapped[str | None] = mapped_column(String(128))
    request_id: Mapped[str | None] = mapped_column(String(36))
    role: Mapped[str] = mapped_column(String(12))
    sender: Mapped[str | None] = mapped_column(String(255))
    sender_provider_id: Mapped[str | None] = mapped_column(String(33))
    text: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(24))
    at: Mapped[datetime]


class WorkspaceLineReplyTeam(RegistryBase):
    __tablename__ = "servio_workspace_line_reply_teams"
    message_id: Mapped[int] = mapped_column(ForeignKey(HubLineMessage.id, ondelete="CASCADE"), primary_key=True)
    team_id: Mapped[int] = mapped_column(ForeignKey(WorkspaceTeam.id, ondelete="CASCADE"), index=True)



class HubLineNote(RegistryBase):
    __tablename__ = "convohub_registry_line_notes"

    id: Mapped[int] = mapped_column(primary_key=True)
    thread_id: Mapped[int] = mapped_column(ForeignKey(HubLineThread.id, ondelete="CASCADE"), index=True)
    author: Mapped[str] = mapped_column(String(255))
    text: Mapped[str] = mapped_column(Text)
    at: Mapped[datetime]


class HubLineAgent(RegistryBase):
    __tablename__ = "convohub_registry_line_agents"

    channel_id: Mapped[int] = mapped_column(ForeignKey(HubLineAccount.channel_id, ondelete="CASCADE"), primary_key=True)
    team_id: Mapped[int] = mapped_column(ForeignKey(TeamAgent.id, ondelete="CASCADE"))
    configured_by: Mapped[int] = mapped_column(ForeignKey(Admin.id, ondelete="CASCADE"))
    generation: Mapped[str] = mapped_column(String(36))


class RetainedLineTeam(RegistryBase):
    __tablename__ = "servio_workspace_retained_line_teams"

    channel_id: Mapped[int] = mapped_column(ForeignKey(WorkspaceChannel.channel_id, ondelete="CASCADE"), primary_key=True)
    team_id: Mapped[int] = mapped_column(ForeignKey(TeamAgent.id, ondelete="CASCADE"))


class HubLineMode(RegistryBase):
    __tablename__ = "convohub_registry_line_modes"
    __table_args__ = (CheckConstraint("mode IN ('AI', 'MANUAL')"),)

    thread_id: Mapped[int] = mapped_column(ForeignKey(HubLineThread.id, ondelete="CASCADE"), primary_key=True)
    mode: Mapped[str] = mapped_column(String(10))
    generation: Mapped[str] = mapped_column(String(36))


class HubLineRead(RegistryBase):
    __tablename__ = "convohub_registry_line_reads"

    thread_id: Mapped[int] = mapped_column(ForeignKey(HubLineThread.id, ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey(Admin.id, ondelete="CASCADE"), primary_key=True, index=True)
    last_seen_id: Mapped[int]


class ReadThrough(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message_id: int = Field(gt=0)


class AgentBinding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    team_id: int | None = Field(gt=0)


class LineSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    enabled: bool
    secret: Annotated[str, StringConstraints(strip_whitespace=True, max_length=1024)] = ""
    token: Annotated[str, StringConstraints(strip_whitespace=True, max_length=4096)] = ""


async def limited_body(request: Request, limit: int) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise HTTPException(413, "Request is too large")
        body.extend(chunk)
    return bytes(body)


async def parse_settings(request: Request) -> LineSettings:
    try:
        return LineSettings.model_validate_json(await limited_body(request, 16384))
    except ValidationError:
        raise HTTPException(422, "Check LINE configuration fields") from None


def cipher() -> Fernet:
    secret = os.getenv("JWT_SECRET_KEY")
    if not secret:
        raise HTTPException(503, "LINE credential storage is unavailable")
    key = hmac.digest(secret.encode(), b"servio-convohub-line-credentials-v1", "sha256")
    return Fernet(base64.urlsafe_b64encode(key))


def credentials(account: HubLineAccount) -> tuple[str, str]:
    try:
        secret, token = json.loads(cipher().decrypt(account.credentials.encode()))
    except (InvalidToken, ValueError):
        raise HTTPException(503, "LINE credentials are unavailable") from None
    return secret, token


def settings_info(channel_id: int, account: HubLineAccount | None):
    return {
        "enabled": bool(account and account.enabled),
        "bot_id": account.bot_id if account else None,
        "last_webhook_at": public_time(account.last_webhook_at) if account and account.last_webhook_at else None,
        "webhook_path": f"/api/public/convohub/line/{channel_id}/webhook",
    }


def manage_line(db, channel_id: int, user: str):
    channel, _ = manage_channel(db, channel_id, user)
    if channel.kind != "line":
        raise HTTPException(404, "LINE channel not found")
    return channel


@dataclass(frozen=True)
class ActiveLineAgent:
    team_id: int
    generation: str
    workspace_team: TeamDraft | None = None


def retainable_line_team(db, binding: HubLineAgent, owner_id: int, *, lock=False):
    if binding.configured_by != owner_id:
        return None
    query = select(TeamAgent).join(TeamUserMembership, TeamUserMembership.team_agent_id == TeamAgent.id).where(
        TeamAgent.id == binding.team_id, TeamAgent.status == "active",
        TeamUserMembership.admin_id == owner_id, TeamUserMembership.role == "owner",
    )
    return db.scalar(query.with_for_update(read=True) if lock else query)


def active_binding(db, channel_id: int, *, lock_team=False) -> ActiveLineAgent | None:
    if link := db.get(WorkspaceChannel, channel_id):
        binding = db.get(WorkspaceLineAgent, channel_id)
        if not binding:
            retained = db.get(RetainedLineTeam, channel_id)
            legacy = db.get(HubLineAgent, channel_id) if retained else None
            if legacy and legacy.team_id == retained.team_id:
                owner_id = db.get(Workspace, link.workspace_id).owner_id
                if retainable_line_team(db, legacy, owner_id, lock=lock_team):
                    return ActiveLineAgent(legacy.team_id, f"workspace:{legacy.generation}")
            return None
        query = bindable_teams(link).where(WorkspaceTeam.id == binding.team_id)
        team = db.scalar(query.with_for_update() if lock_team else query)
        if team:
            return ActiveLineAgent(binding.team_id, f"{binding.generation}:{team.revision}",
                                   TeamDraft(name=team.name, members=team.members))
        return None
    binding = db.get(HubLineAgent, channel_id)
    if binding:
        team = db.get(TeamAgent, binding.team_id)
        actor = db.get(Admin, binding.configured_by)
        if team and team.status == "active" and actor and has_team_access(actor.username, team.id, "admin"):
            return ActiveLineAgent(binding.team_id, binding.generation)
    return None


def binding_settings(db, channel_id: int, user: str):
    retained_name = None
    if link := db.get(WorkspaceChannel, channel_id):
        teams = [{"id": team.id, "name": team.name} for team in db.scalars(bindable_teams(link).order_by(WorkspaceTeam.name))]
        binding = db.get(WorkspaceLineAgent, channel_id)
        if retained := db.get(RetainedLineTeam, channel_id):
            team = db.get(TeamAgent, retained.team_id)
            if team and active_binding(db, channel_id):
                retained_name = team.name
    else:
        available = get_accessible_team_ids(user, "admin")
        query = select(TeamAgent.id, TeamAgent.name).where(TeamAgent.status == "active")
        if available is not None:
            query = query.where(TeamAgent.id.in_(available))
        teams = [{"id": team_id, "name": name} for team_id, name in db.execute(query.order_by(TeamAgent.name))
                 if has_team_access(user, team_id, "admin")]
        binding = db.get(HubLineAgent, channel_id)
    selected = binding and any(team["id"] == binding.team_id for team in teams)
    return {
        "team_id": binding.team_id if selected else None,
        "restricted": bool(binding and not selected),
        "ready": bool(db.get(HubLineAccount, channel_id)),
        "teams": teams,
        **({"retained_team_name": retained_name} if retained_name else {}),
    }


@router.get("/agent")
def read_agent(channel_id: int, user: str = Depends(get_current_user)):
    with get_db() as db:
        manage_line(db, channel_id, user)
        return binding_settings(db, channel_id, user)


@router.put("/agent")
def save_agent(channel_id: int, action: AgentBinding, user: str = Depends(get_current_user)):
    with get_db() as db:
        manage_line(db, channel_id, user)
        if db.get(HubLineAccount, channel_id) is None:
            raise HTTPException(409, "Connect the LINE account first")
        if link := db.get(WorkspaceChannel, channel_id):
            binding = db.get(WorkspaceLineAgent, channel_id)
            if action.team_id is None:
                if binding:
                    db.delete(binding)
            else:
                team = db.scalar(bindable_teams(link).where(WorkspaceTeam.id == action.team_id).with_for_update())
                if team is None:
                    raise HTTPException(404, "Team Agent is unavailable")
                if binding is None:
                    binding = WorkspaceLineAgent(channel_id=channel_id)
                    db.add(binding)
                binding.team_id = team.id
                binding.generation = str(uuid4())
            if retained := db.get(RetainedLineTeam, channel_id):
                db.delete(retained)
                if legacy := db.get(HubLineAgent, channel_id):
                    db.delete(legacy)
            db.flush()
            return binding_settings(db, channel_id, user)
        binding = db.get(HubLineAgent, channel_id)
        if action.team_id is None:
            if binding:
                db.delete(binding)
        else:
            team = db.get(TeamAgent, action.team_id)
            if team is None or team.status != "active" or not has_team_access(user, team.id, "admin"):
                raise HTTPException(404, "Team Agent is unavailable")
            configured_by = principal(db, user).id
            if binding is None:
                binding = HubLineAgent(channel_id=channel_id)
                db.add(binding)
            binding.team_id = team.id
            binding.configured_by = configured_by
            binding.generation = str(uuid4())
        db.flush()
        return binding_settings(db, channel_id, user)


def response_mode(thread: HubLineThread, override: HubLineMode | None, binding: ActiveLineAgent | None) -> str:
    return "AI" if binding and not thread.operator_id and override and override.mode == "AI" else "MANUAL"


@router.get("/settings")
def read_settings(channel_id: int, response: Response, user: str = Depends(get_current_user)):
    response.headers["Cache-Control"] = "no-store"
    with get_db() as db:
        manage_line(db, channel_id, user)
        return settings_info(channel_id, db.get(HubLineAccount, channel_id))


@router.put("/settings")
async def save_settings(channel_id: int, response: Response, user: str = Depends(get_current_user),
                        action: LineSettings = Depends(parse_settings)):
    response.headers["Cache-Control"] = "no-store"
    with get_db() as db:
        manage_line(db, channel_id, user)
        account = db.get(HubLineAccount, channel_id)
        old_values = (account.bot_id, account.credentials, account.enabled) if account else None
        if not action.secret and not action.token:
            if account is None:
                raise HTTPException(422, "Channel Secret and Channel Access Token are required")
            account.enabled = action.enabled
            return settings_info(channel_id, account)
    if not action.secret or not action.token:
        raise HTTPException(422, "Enter both LINE credentials")
    encrypt = cipher()
    result, bot_id = await lookup_bot_id(action.token)
    if result != "ok" or not re.fullmatch(r"U[0-9a-fA-F]{32}", bot_id):
        code = 422 if result == "invalid_token" else 503
        raise HTTPException(code, "Could not verify LINE Access Token")
    encrypted = encrypt.encrypt(json.dumps([action.secret, action.token]).encode()).decode()
    try:
        with get_db() as db:
            channel = manage_line(db, channel_id, user)
            account = db.get(HubLineAccount, channel_id)
            current = (account.bot_id, account.credentials, account.enabled) if account else None
            if current != old_values:
                raise HTTPException(409, "LINE settings changed. Reload and try again.")
            if account and account.bot_id != bot_id:
                raise HTTPException(409, "Use a new ConvoHub channel for a different LINE account")
            if channel.external_id and re.fullmatch(r"U[0-9a-fA-F]{32}", channel.external_id) and channel.external_id != bot_id:
                raise HTTPException(409, "The token belongs to a different Bot User ID")
            if account is None:
                account = HubLineAccount(channel_id=channel_id, bot_id=bot_id)
                db.add(account)
            account.credentials = encrypted
            account.enabled = action.enabled
            account.last_webhook_at = None
            db.flush()
            return settings_info(channel_id, account)
    except IntegrityError:
        raise HTTPException(409, "This LINE account is already connected to ConvoHub") from None


def enabled_account(db, channel_id: int):
    account = db.get(HubLineAccount, channel_id)
    if account is None or not account.enabled:
        raise HTTPException(404, "LINE channel is unavailable")
    return account


def has_access(db, channel: HubChannel, actor: Admin) -> bool:
    return channel_role(db, channel, actor) in ("owner", "manager", "operator")


def receive_access(db, channel_id: int, username: str, *, lock=False, write=False):
    actor = principal(db, username)
    query = select(HubChannel).where(
        HubChannel.id == channel_id, HubChannel.kind == "line", HubChannel.deleted_at.is_(None),
    )
    channel = db.scalar(query.with_for_update() if lock else query)
    role = channel_role(db, channel, actor, operator_only=workspace_only_request.get()) if channel else None
    if role is None:
        raise HTTPException(404, "LINE channel not found")
    if write and role == "viewer":
        raise HTTPException(403, "Conversation access is read-only")
    return actor, channel, enabled_account(db, channel_id)


def ingest_event(db, channel_id: int, event: object, binding: ActiveLineAgent | None):
    if not isinstance(event, dict) or event.get("mode") != "active":
        return None
    source = event.get("source")
    if not isinstance(source, dict):
        return None
    kind = source.get("type")
    if kind == "user":
        recipient, prefix = source.get("userId"), "U"
    elif kind == "group":
        recipient, prefix = source.get("groupId"), "C"
    else:
        return None
    if not isinstance(recipient, str) or not re.fullmatch(prefix + r"[0-9a-fA-F]{32}", recipient):
        return None
    event_id = event.get("webhookEventId")
    if not valid_id(event_id):
        return None
    if event.get("type") in ("follow", "unfollow"):
        # An unfollow (block) means the customer no longer wants this account's messages; follow is not an opt-in.
        if kind == "user":
            provider_consent(db, channel_id, recipient, "opted_out" if event["type"] == "unfollow" else "unknown",
                             f"line_{event['type']}", event_time(event))
        return None
    unsend = event.get("type") == "unsend"
    message = event.get("unsend" if unsend else "message")
    if not isinstance(message, dict) or event.get("type") not in ("unsend", "message"):
        return None
    provider_id = message.get("messageId" if unsend else "id")
    if not valid_id(provider_id):
        return None
    media_kind = message.get("type") if message.get("type") in ("image", "file") else None
    content = message.get("text") if message.get("type") == "text" else ""
    if not unsend and not media_kind and (not isinstance(content, str) or not content.strip()):
        return None

    thread = db.scalar(select(HubLineThread).where(HubLineThread.channel_id == channel_id,
                                                  HubLineThread.kind == kind,
                                                  HubLineThread.recipient == recipient))
    if thread is None:
        thread = HubLineThread(channel_id=channel_id, kind=kind, recipient=recipient)
        db.add(thread)
        db.flush()
        if binding:
            db.add(HubLineMode(thread_id=thread.id, mode="AI", generation=str(uuid4())))
    existing = db.scalar(select(HubLineMessage).where(HubLineMessage.thread_id == thread.id, or_(
        HubLineMessage.provider_id == provider_id, HubLineMessage.event_id == event_id,
    )))
    inbound = None
    attachment_job = None
    if existing is None:
        sender_id = source.get("userId")
        sender_id = sender_id if kind == "group" and not unsend and isinstance(sender_id, str) and LINE_USER_ID.fullmatch(sender_id) else None
        row = HubLineMessage(thread_id=thread.id, provider_id=provider_id, event_id=event_id, role="user",
                             sender_provider_id=sender_id,
                             text="" if unsend else ("[image]" if media_kind == "image" else "[file]" if media_kind else content[:5000]), status="removed" if unsend else "received",
                             at=event_time(event))
        db.add(row)
        if not unsend:
            db.flush()
            inbound = row.id
            if media_kind:
                asset = metadata_for(row.id, provider_id, media_kind, message)
                db.add(asset)
                if asset.status == "pending":
                    attachment_job = ("save", thread.id, row.id, provider_id)
    elif unsend:
        existing.text, existing.status = "", "removed"
        existing.sender_provider_id = None
        asset = db.get(LineAttachment, existing.id, with_for_update=True)
        if asset:
            asset.status = "removed"
            attachment_job = ("remove", thread.id, existing.id, provider_id)
    elif media_kind and existing.status != "removed":
        asset = db.get(LineAttachment, existing.id)
        if asset and asset.status in ("pending", "failed", "saving"):
            attachment_job = ("save", thread.id, existing.id, provider_id)
    return thread, inbound, attachment_job, media_kind


def persist_webhook(channel_id: int, raw: bytes, signature: str):
    """The signature is checked before the channel row lock, so unsigned floods cannot hold it."""
    with get_db() as db:
        if not signed(raw, signature, credentials(enabled_account(db, channel_id))[0]):
            raise HTTPException(401, "Invalid LINE signature")
    with get_db() as db:
        db.scalar(select(HubChannel.id).where(HubChannel.id == channel_id, HubChannel.kind == "line").with_for_update())
        account = enabled_account(db, channel_id)
        secret, _ = credentials(account)
        # The secret may have been rotated since the unlocked check.
        if not signed(raw, signature, secret):
            raise HTTPException(401, "Invalid LINE signature")
        try:
            payload = json.loads(raw)
        except (ValueError, RecursionError):
            raise HTTPException(400, "Invalid LINE payload") from None
        if not isinstance(payload, dict) or payload.get("destination") != account.bot_id:
            raise HTTPException(403, "LINE destination does not match this account")
        events = payload.get("events")
        if not isinstance(events, list) or len(events) > 100:
            raise HTTPException(400, "Invalid LINE events")
        binding = active_binding(db, channel_id) if events else None
        labels = set()
        jobs = {}
        attachment_jobs = {}
        for event in events:
            result = ingest_event(db, channel_id, event, binding)
            if result is None:
                continue
            thread, inbound, attachment_job, media_kind = result
            if attachment_job:
                attachment_jobs[attachment_job[2]] = attachment_job
            if inbound is None:
                continue
            if thread.display_name is None:
                labels.add((thread.id, thread.kind, thread.recipient))
            if binding and not media_kind:
                override = db.get(HubLineMode, thread.id)
                token = event.get("replyToken")
                if response_mode(thread, override, binding) == "AI" and valid_id(token):
                    jobs[thread.id] = (thread.id, inbound, binding.generation, override.generation if override else None, token)
        account.last_webhook_at = now()
        return sorted(labels)[:20], list(jobs.values()), list(attachment_jobs.values())


async def update_names(channel_id: int, labels: list[tuple[int, str, str]]) -> None:
    try:
        with get_db() as db:
            _, token = credentials(enabled_account(db, channel_id))
    except HTTPException:
        return
    names = await asyncio.gather(*(lookup_chat_name(token, kind, recipient) for _, kind, recipient in labels))
    with get_db() as db:
        for (thread_id, _, _), name in zip(labels, names):
            thread = db.get(HubLineThread, thread_id)
            if name and thread and thread.display_name is None:
                thread.display_name = name


@public_router.post("/{channel_id}/webhook")
async def webhook(channel_id: int, request: Request, background: BackgroundTasks):
    body = await limited_body(request, WEBHOOK_LIMIT)
    labels, jobs, attachment_jobs = await asyncio.to_thread(persist_webhook, channel_id, body, request.headers.get("X-Line-Signature", ""))
    if labels or jobs or attachment_jobs:
        background.add_task(process_webhook, channel_id, labels, jobs, attachment_jobs)
    return {"success": True}


async def process_webhook(channel_id, labels, jobs, attachment_jobs):
    calls = [reply_with_agent(channel_id, *job) for job in jobs]
    for action, thread_id, message_id, provider_id in attachment_jobs:
        calls.append(remove_objects(channel_id, thread_id, message_id) if action == "remove"
                     else save_attachment(channel_id, thread_id, message_id, provider_id))
    if labels:
        calls.append(update_names(channel_id, labels))
    for result in await asyncio.gather(*calls, return_exceptions=True):
        if isinstance(result, Exception):
            logger.warning("ConvoHub LINE background operation failed for channel %s", channel_id)


def reply_state(db, channel_id, thread_id, inbound, binding_generation, mode_generation, *, lock_team=False):
    binding = active_binding(db, channel_id, lock_team=lock_team)
    thread = require_thread(db, channel_id, thread_id)
    override = db.get(HubLineMode, thread_id)
    if (not binding or binding.generation != binding_generation
            or response_mode(thread, override, binding) != "AI"
            or (override.generation if override else None) != mode_generation):
        return None
    latest = db.scalar(select(func.max(HubLineMessage.id)).where(
        HubLineMessage.thread_id == thread_id, HubLineMessage.role == "user", HubLineMessage.status == "received",
        ~select(LineAttachment.message_id).where(LineAttachment.message_id == HubLineMessage.id).exists(),
    ))
    return binding if latest == inbound else None


async def reply_with_agent(channel_id, thread_id, inbound, binding_generation, mode_generation, reply_token):
    with get_db() as db:
        enabled_account(db, channel_id)
        binding = reply_state(db, channel_id, thread_id, inbound, binding_generation, mode_generation)
        if not binding or not line_send_check(db, channel_id, require_thread(db, channel_id, thread_id), "ai", "text").allowed:
            return
        rows = list(db.scalars(select(HubLineMessage).where(
            HubLineMessage.thread_id == thread_id, HubLineMessage.id <= inbound,
            HubLineMessage.status.in_(("received", "accepted")),
            ~select(LineAttachment.message_id).where(LineAttachment.message_id == HubLineMessage.id).exists(),
        ).order_by(HubLineMessage.id.desc()).limit(25)))
        context = [{"role": row.role, "content": row.text} for row in reversed(rows)]
    from app.convoflow_incidents import agent_signal
    try:
        async with asyncio.timeout(25):
            if binding.workspace_team is None:
                answer = await agent_reply(binding.team_id, context)
            else:
                answer = await reply_workspace_team(binding.workspace_team, context)
    except Exception:
        await asyncio.to_thread(agent_signal, get_db, channel_id, thread_id, inbound, "ai_failed")
        raise
    if not (answer.text or answer.carousel):
        await asyncio.to_thread(agent_signal, get_db, channel_id, thread_id, inbound, "ai_uncertain")
        return
    with get_db() as db:
        db.scalar(select(HubChannel.id).where(HubChannel.id == channel_id).with_for_update())
        account = enabled_account(db, channel_id)
        if not reply_state(db, channel_id, thread_id, inbound, binding_generation, mode_generation, lock_team=True):
            return
        if not line_send_check(db, channel_id, require_thread(db, channel_id, thread_id), "ai",
                               "text" if answer.text else "template").allowed:
            return
        require_idle_delivery(db, thread_id)
        _, token = credentials(account)
        row = HubLineMessage(thread_id=thread_id, role="assistant", sender="AI",
                             text=answer.text or answer.carousel["altText"], status="sending", at=now())
        db.add(row)
        db.flush()
        message_id = row.id
        if binding.workspace_team is not None:
            db.add(WorkspaceLineReplyTeam(message_id=message_id, team_id=binding.team_id))
    status = await deliver(token, answer.text, reply_token=reply_token, flex=answer.carousel)
    finish_reply(message_id, status)


def require_thread(db, channel_id: int, thread_id: int):
    thread = db.get(HubLineThread, thread_id)
    if thread is None or thread.channel_id != channel_id:
        raise HTTPException(404, "LINE conversation not found")
    return thread


@router.put("/conversations/{thread_id}/read")
def mark_read(channel_id: int, thread_id: int, action: ReadThrough, user: str = Depends(get_current_user)):
    with get_db() as db:
        actor, _, _ = receive_access(db, channel_id, user, lock=True)
        require_thread(db, channel_id, thread_id)
        message = db.get(HubLineMessage, action.message_id)
        if not message or message.thread_id != thread_id:
            raise HTTPException(404, "Message not found")
        receipt = db.get(HubLineRead, (thread_id, actor.id))
        if receipt is None:
            db.add(HubLineRead(thread_id=thread_id, user_id=actor.id, last_seen_id=message.id))
        else:
            receipt.last_seen_id = max(receipt.last_seen_id, message.id)
    return {"status": "saved"}


@router.get("/conversations")
def queue(channel_id: int, before: int | None = Query(None, gt=0), user: str = Depends(get_current_user)):
    with get_db() as db:
        actor, _, _ = receive_access(db, channel_id, user)
        binding = active_binding(db, channel_id)
        latest = select(func.max(HubLineMessage.id)).where(
            HubLineMessage.thread_id == HubLineThread.id, HubLineMessage.status != "removed",
        ).correlate(HubLineThread).scalar_subquery()
        accepted = aliased(HubLineMessage)
        last_reply = select(func.max(accepted.id)).where(
            accepted.thread_id == HubLineThread.id, accepted.role == "assistant", accepted.status == "accepted",
        ).correlate(HubLineThread).scalar_subquery()
        incoming = aliased(HubLineMessage)
        counts = select(func.count(incoming.id)).where(
            incoming.thread_id == HubLineThread.id, incoming.role == "user", incoming.status == "received",
        ).correlate(HubLineThread, HubLineRead)
        unanswered = counts.where(incoming.id > func.coalesce(last_reply, 0)).scalar_subquery()
        unread = counts.where(incoming.id > func.coalesce(HubLineRead.last_seen_id, 0)).scalar_subquery()
        query = select(HubLineThread, HubLineMessage.id, HubLineMessage.at, func.substr(HubLineMessage.text, 1, 160),
                       Admin.username, HubLineMode, unanswered, unread).join(HubLineMessage, HubLineMessage.id == latest).outerjoin(
            Admin, Admin.id == HubLineThread.operator_id,
        ).outerjoin(
            HubLineMode, HubLineMode.thread_id == HubLineThread.id,
        ).outerjoin(
            HubLineRead, (HubLineRead.thread_id == HubLineThread.id) & (HubLineRead.user_id == actor.id),
        ).where(HubLineThread.channel_id == channel_id)
        if before:
            query = query.where(HubLineMessage.id < before)
        rows = list(db.execute(query.order_by(HubLineMessage.id.desc()).limit(51)))
        return {"items": [{"id": thread.id, "mode": response_mode(thread, override, binding), "operator": operator, "last_message": text,
                           "last_at": public_time(at), "title": thread.display_name, "source_kind": thread.kind,
                           "waiting_count": waiting_count, "unread_count": unread_count}
                          for thread, _, at, text, operator, override, waiting_count, unread_count in rows[:50]],
                "next_before": rows[49][1] if len(rows) > 50 else None}


def message_status(message: HubLineMessage) -> str:
    if message.status == "sending" and now() - message.at > DELIVERY_WINDOW:
        return "unconfirmed"
    return message.status


def avatar_scope(db, channel_id: int, thread_id: int, user: str, message_id: int | None):
    _, _, account = receive_access(db, channel_id, user)
    thread = require_thread(db, channel_id, thread_id)
    member_id = None
    if message_id is not None:
        message = db.get(HubLineMessage, message_id)
        if (thread.kind != "group" or message is None or message.thread_id != thread_id
                or message.role != "user" or message.status != "received"):
            raise HTTPException(404, "Message not found")
        member_id = message.sender_provider_id
    return account, thread, member_id


async def chat_profile(channel_id: int, thread_id: int, user: str, message_id: int | None = None) -> ChatProfile | None:
    with get_db() as db:
        account, thread, member = avatar_scope(db, channel_id, thread_id, user, message_id)
        if message_id is not None and not member:
            return None
        kind, recipient = thread.kind, thread.recipient
        key = (channel_id, thread_id, account.bot_id, recipient, member)
        cached = avatar_cache.get(key)
        if cached and cached[0] > monotonic():
            avatar_cache.move_to_end(key)
            return cached[1]
        _, token = credentials(account)

    profile = await lookup_chat_profile(token, kind, recipient, member_id=member) if member else await lookup_chat_profile(token, kind, recipient)
    with get_db() as db:
        account, thread, member = avatar_scope(db, channel_id, thread_id, user, message_id)
        if key != (channel_id, thread_id, account.bot_id, thread.recipient, member):
            return None
    avatar_cache[key] = (monotonic() + (900 if profile and (profile.name or profile.picture_url) else 60), profile)
    avatar_cache.move_to_end(key)
    if len(avatar_cache) > 1024:
        avatar_cache.popitem(last=False)
    return profile


@router.get("/conversations/{thread_id}/avatar")
async def conversation_avatar(channel_id: int, thread_id: int, response: Response,
                              user: str = Depends(get_current_user)):
    response.headers["Cache-Control"] = "private, no-store"
    profile = await chat_profile(channel_id, thread_id, user)
    return {"display_name": profile.name if profile else None, "picture_url": profile.picture_url if profile else None}


@router.get("/conversations/{thread_id}/messages/{message_id}/sender-profile")
async def message_sender_profile(channel_id: int, thread_id: int, message_id: int, response: Response,
                                 user: str = Depends(get_current_user)):
    response.headers["Cache-Control"] = "private, no-store"
    profile = await chat_profile(channel_id, thread_id, user, message_id)
    return {"display_name": profile.name if profile else None, "picture_url": profile.picture_url if profile else None}


def sender_key(thread_id: int, provider_id: str | None) -> str | None:
    return sha256(f"{thread_id}:{provider_id}".encode()).hexdigest() if provider_id else None


@router.get("/conversations/{thread_id}")
def history(channel_id: int, thread_id: int, before: int | None = Query(None, gt=0),
            anchor: int | None = Query(None, gt=0),
            user: str = Depends(get_current_user)):
    with get_db() as db:
        actor, channel, _ = receive_access(db, channel_id, user)
        can_operate = has_access(db, channel, actor)
        thread = require_thread(db, channel_id, thread_id)
        operator = db.get(Admin, thread.operator_id) if thread.operator_id else None
        if operator and not has_access(db, channel, operator):
            operator = None
        binding = active_binding(db, channel_id)
        mode = response_mode(thread, db.get(HubLineMode, thread_id), binding)
        query = select(HubLineMessage, LineAttachment).outerjoin(LineAttachment).where(
            HubLineMessage.thread_id == thread.id, HubLineMessage.status != "removed",
        )
        if anchor:
            source = db.get(HubLineMessage, anchor)
            if source is None or source.thread_id != thread_id or source.status == "removed":
                raise HTTPException(404, "Source message not found")
            query = query.where(HubLineMessage.id <= anchor)
        if before:
            query = query.where(HubLineMessage.id < before)
        rows = list(db.execute(query.order_by(HubLineMessage.id.desc()).limit(201)))
        return {"mode": mode, "operator": operator.username if operator else None,
                "can_operate": can_operate,
                "can_enable_ai": bool(can_operate and binding and mode == "MANUAL" and (operator is None or operator.id == actor.id)),
                "can_reply": can_operate and thread.operator_id == actor.id, "title": thread.display_name, "source_kind": thread.kind,
                "note_count": db.scalar(select(func.count(HubLineNote.id)).where(HubLineNote.thread_id == thread.id)),
                "messages": [{"id": row.id, "role": row.role, "sender": row.sender, "text": row.text,
                              "at": public_time(row.at), "delivery_status": message_status(row),
                              "sender_key": sender_key(thread.id, row.sender_provider_id),
                              "attachment": attachment_info(asset)}
                             for row, asset in reversed(rows[:200])], "next_before": rows[199][0].id if len(rows) > 200 else None}


class InboxAssistRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_message_id: Annotated[int, Field(strict=True, gt=0)] | None = None


ASSIST_PLACEHOLDERS = ("", "[image]", "[file]", "[LINE Sticker]")


@router.post("/conversations/{thread_id}/assist")
async def conversation_assist(channel_id: int, thread_id: int, action: InboxAssistRequest,
                              user: str = Depends(get_current_user)):
    with get_db() as db:
        receive_access(db, channel_id, user, write=True)
        require_thread(db, channel_id, thread_id)
        target_query = select(HubLineMessage, LineAttachment.kind).outerjoin(LineAttachment).where(
            HubLineMessage.thread_id == thread_id, HubLineMessage.role == "user", HubLineMessage.status == "received",
        )
        if action.target_message_id is not None:
            target_query = target_query.where(HubLineMessage.id == action.target_message_id)
        latest = db.execute(target_query.order_by(HubLineMessage.id.desc()).limit(1)).first()
        if latest is None:
            raise HTTPException(422, "Select a customer text message")
        target, attachment_kind = latest
        if attachment_kind or target.text.strip() in ASSIST_PLACEHOLDERS:
            raise HTTPException(422, "Select a customer text message")
        target_id = target.id
        rows = db.execute(select(HubLineMessage.id, HubLineMessage.role, HubLineMessage.text).outerjoin(LineAttachment)
                          .where(HubLineMessage.thread_id == thread_id,
                                 HubLineMessage.id <= target_id, LineAttachment.message_id.is_(None),
                                 or_(HubLineMessage.status == "received", HubLineMessage.status == "accepted"),
                                 func.trim(HubLineMessage.text).not_in(ASSIST_PLACEHOLDERS))
                          .order_by(HubLineMessage.id.desc()).limit(20)).all()
    messages: list[SourceExcerpt] = [
        {"id": row.id, "role": row.role, "text": row.text.replace("[[carousel]]", "").strip()} for row in rows
    ]
    result = await assist_inbox(messages, target_message_id=target_id)
    if result is None:
        raise HTTPException(503, "AI assistance is unavailable")
    with get_db() as db:
        receive_access(db, channel_id, user, write=True)
        require_thread(db, channel_id, thread_id)
        visible_ids = set(db.scalars(select(HubLineMessage.id).where(
            HubLineMessage.thread_id == thread_id, HubLineMessage.status != "removed",
            HubLineMessage.id.in_([message["id"] for message in messages]),
        )))
    if len(visible_ids) != len(messages):
        raise HTTPException(409, "Conversation changed. Generate a new draft.")
    return {**result, "target_message_id": target_id}


class InboxNoteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


@router.get("/conversations/{thread_id}/notes")
def conversation_notes(channel_id: int, thread_id: int, before: int | None = Query(None, gt=0),
                       user: str = Depends(get_current_user)):
    with get_db() as db:
        receive_access(db, channel_id, user)
        require_thread(db, channel_id, thread_id)
        query = select(HubLineNote).where(HubLineNote.thread_id == thread_id)
        if before is not None:
            query = query.where(HubLineNote.id < before)
        rows = db.scalars(query.order_by(HubLineNote.id.desc()).limit(51)).all()
        return {"items": [{"id": row.id, "author": row.author, "text": row.text, "at": public_time(row.at)}
                          for row in rows[:50]],
                "next_before": rows[49].id if len(rows) > 50 else None}


@router.post("/conversations/{thread_id}/notes", status_code=201)
def post_conversation_note(channel_id: int, thread_id: int, action: InboxNoteRequest,
                           user: str = Depends(get_current_user)):
    with get_db() as db:
        actor, _, _ = receive_access(db, channel_id, user, lock=True, write=True)
        require_thread(db, channel_id, thread_id)
        db.add(HubLineNote(thread_id=thread_id, author=actor.username, text=action.text, at=now()))
    return {"status": "saved"}


@router.get("/attachments")
def attachments(channel_id: int, q: str = Query("", max_length=160),
                kind: Literal["image", "file"] | None = None,
                room: Literal["user", "group"] | None = None,
                after: datetime | None = None, until: datetime | None = None,
                before: int | None = Query(None, gt=0), user: str = Depends(get_current_user)):
    with get_db() as db:
        receive_access(db, channel_id, user)
        query = select(LineAttachment, HubLineThread, HubLineMessage.at).join(
            HubLineMessage, HubLineMessage.id == LineAttachment.message_id,
        ).join(HubLineThread, HubLineThread.id == HubLineMessage.thread_id).where(
            HubLineThread.channel_id == channel_id, HubLineMessage.status != "removed",
        )
        if name := q.strip().lower():
            query = query.where(or_(func.lower(LineAttachment.name).contains(name, autoescape=True),
                                    func.lower(HubLineThread.display_name).contains(name, autoescape=True)))
        if kind:
            query = query.where(LineAttachment.kind == kind)
        if room:
            query = query.where(HubLineThread.kind == room)
        if after:
            query = query.where(HubLineMessage.at >= utc_naive(after))
        if until:
            query = query.where(HubLineMessage.at < utc_naive(until))
        if before:
            query = query.where(LineAttachment.message_id < before)
        rows = list(db.execute(query.order_by(LineAttachment.message_id.desc()).limit(51)))
        return {"items": [{**attachment_info(asset), "message_id": asset.message_id,
                           "thread_id": thread.id, "title": thread.display_name,
                           "room": thread.kind, "at": public_time(at)} for asset, thread, at in rows[:50]],
                "next_before": rows[49][0].message_id if len(rows) > 50 else None}


def utc_naive(value: datetime) -> datetime:
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


def visible_asset(db, channel_id: int, thread_id: int, message_id: int, user: str,
                  preview: bool) -> LineAttachment:
    receive_access(db, channel_id, user)
    require_thread(db, channel_id, thread_id)
    asset = db.scalar(select(LineAttachment).join(HubLineMessage).where(
        LineAttachment.message_id == message_id, HubLineMessage.thread_id == thread_id,
        HubLineMessage.status != "removed", LineAttachment.status == "ready",
    ))
    if not asset or (preview and asset.kind != "image"):
        raise HTTPException(404, "Attachment unavailable")
    return asset


@router.get("/conversations/{thread_id}/messages/{message_id}/attachment")
def fetch_attachment(channel_id: int, thread_id: int, message_id: int, preview: bool = False,
                     user: str = Depends(get_current_user)):
    with get_db() as db:
        asset = visible_asset(db, channel_id, thread_id, message_id, user, preview)
        name, kind = asset.name, asset.kind
    try:
        key = object_key(channel_id, thread_id, message_id, preview=preview)
        data = read_attachment(key, limit=MAX_PHOTO_BYTES) if kind == "image" else read_attachment(key)
        if preview and not data.startswith(b"\xff\xd8\xff"):
            raise ValueError("Invalid image preview")
    except Exception:
        raise HTTPException(503, "Attachment storage unavailable") from None
    # Recheck rights and unsend after the object fetch.
    with get_db() as db:
        visible_asset(db, channel_id, thread_id, message_id, user, preview)
    headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
    if not preview:
        headers["Content-Disposition"] = "attachment; filename*=UTF-8''" + quote(name, safe="")
    return Response(data, media_type="image/jpeg" if preview else "application/octet-stream", headers=headers)


def set_operator(channel_id: int, thread_id: int, user: str, *, mode: str, claim: bool = False):
    with get_db() as db:
        actor, channel, _ = receive_access(db, channel_id, user, lock=True, write=True)
        thread = require_thread(db, channel_id, thread_id)
        operator = db.get(Admin, thread.operator_id) if thread.operator_id else None
        if operator and operator.id != actor.id and has_access(db, channel, operator):
            raise HTTPException(409, "Another operator is responding")
        require_idle_delivery(db, thread.id)
        if mode == "AI" and not active_binding(db, channel_id):
            raise HTTPException(409, "No active Team Agent is connected")
        thread.operator_id = actor.id if claim else None
        override = db.get(HubLineMode, thread.id)
        if override is None:
            override = HubLineMode(thread_id=thread.id)
            db.add(override)
        override.mode, override.generation = mode, str(uuid4())
    return {"mode": mode}


@router.put("/conversations/{thread_id}/mode")
def claim(channel_id: int, thread_id: int, action: ModeAction, user: str = Depends(get_current_user)):
    return set_operator(channel_id, thread_id, user, mode=action.mode, claim=action.mode == "MANUAL")


@router.delete("/conversations/{thread_id}/operator")
def release(channel_id: int, thread_id: int, user: str = Depends(get_current_user)):
    return set_operator(channel_id, thread_id, user, mode="MANUAL")


@router.post("/conversations/{thread_id}/replies")
async def reply(channel_id: int, thread_id: int, action: LineReply, user: str = Depends(get_current_user)):
    request_id = str(action.request_id)
    with get_db() as db:
        actor, _, account = receive_access(db, channel_id, user, lock=True, write=True)
        thread = require_thread(db, channel_id, thread_id)
        previous = db.scalar(select(HubLineMessage).where(HubLineMessage.thread_id == thread_id,
                                                         HubLineMessage.request_id == request_id))
        if previous:
            if previous.sender != user or previous.text != action.text:
                raise HTTPException(409, "Reply identifier already in use")
            return {"status": message_status(previous)}
        role = channel_role(db, db.get(HubChannel, channel_id), actor, operator_only=workspace_only_request.get())
        decision = line_send_check(db, channel_id, thread, role, "text")
        if not decision.allowed:
            raise HTTPException(422, refusal(decision))
        if thread.operator_id != actor.id:
            raise HTTPException(409, "Take over this conversation before replying")
        require_idle_delivery(db, thread.id)
        _, token = credentials(account)
        row = HubLineMessage(thread_id=thread_id, request_id=request_id, role="assistant", sender=user,
                             text=action.text, status="sending", at=now())
        db.add(row)
        db.flush()
        message_id, recipient = row.id, thread.recipient
    status = await deliver(token, action.text, recipient=recipient, request_id=request_id)
    finish_reply(message_id, status)
    return {"status": status}


def line_send_check(db, channel_id: int, thread, sender, kind):
    consent = channel_consent(db, channel_id, thread.recipient)
    return check("line", Outbound(kind), SendFacts(sender=sender, consent=consent, now=now()))


def finish_reply(message_id: int, status: str) -> None:
    with get_db() as db:
        row = db.get(HubLineMessage, message_id)
        if row is not None:
            row.status = status


def require_idle_delivery(db, thread_id: int):
    pending = select(HubLineMessage.id).where(
        HubLineMessage.thread_id == thread_id, HubLineMessage.status == "sending",
        HubLineMessage.at >= now() - DELIVERY_WINDOW,
    ).limit(1)
    if db.scalar(pending) is not None:
        raise HTTPException(409, "A LINE reply is still sending")
