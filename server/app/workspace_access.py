"""Workspace and channel access for standalone LINE inboxes."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import re
from secrets import token_urlsafe
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from app.auth import get_current_user, get_password_hash
from app.convoflow import Run, Workflow, WorkspaceWorkflow, workspace_sources
from app.convoflow_schedule_types import Delivery, Job, Schedule
from app.convohub_registry import (
    HubChannel, HubGrant, Workspace, WorkspaceAccess, WorkspaceAccount, WorkspaceChannel, WorkspaceInvite, WorkspaceWebSource,
    channel_role, principal, workspace_only_request,
)
from app.convohub_registry_line import HubLineAgent, HubLineMessage, HubLineThread, RetainedLineTeam, retainable_line_team
from app.db_config import get_db
from app.orm_models import Admin

router = APIRouter(prefix="/workspaces", tags=["workspace access"])
public_router = APIRouter(prefix="/workspace-invites", tags=["workspace access"])
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Username = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
Role = Literal["manager", "operator", "viewer"]


class WorkspaceDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Name
    owner: Username


class ChannelDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Name


class LegacyChannel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    channel_id: Annotated[int, Field(strict=True, gt=0)]
    preview_revision: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")] | None = None


INVITE_USERNAME = r"^[a-zA-Z0-9_.@-]{3,120}$"


class InviteGrant(BaseModel):
    model_config = ConfigDict(extra="forbid")
    channel_id: Annotated[int, Field(strict=True, gt=0)]
    role: Role


MAX_INVITE_GRANTS = 100


class InviteDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: Annotated[str, StringConstraints(strip_whitespace=True, pattern=INVITE_USERNAME)]
    grants: Annotated[list[InviteGrant], Field(min_length=1, max_length=MAX_INVITE_GRANTS)]


# token_digest is unique per row, so each row of one link stores the digest of the token plus its position.
def invite_digest(token: str, position: int) -> str:
    return sha256((token if position == 0 else f"{token}#{position}").encode()).hexdigest()


class AcceptInvite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{43}$")]
    password: SecretStr


class Assignment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: Username
    role: Role


def workspace_channel(db, workspace_id: int, channel_id: int):
    channel = db.scalar(select(HubChannel).join(WorkspaceChannel).where(
        HubChannel.id == channel_id, WorkspaceChannel.workspace_id == workspace_id, HubChannel.deleted_at.is_(None),
    ).with_for_update(of=HubChannel))
    if channel is None:
        raise HTTPException(404, "Channel not found")
    return channel


def delegation(actor_role: str | None, old_role: str | None, new_role: str | None):
    if actor_role not in ("owner", "manager"):
        raise HTTPException(404, "Channel not found")
    if actor_role == "manager" and (new_role == "manager" or old_role == "manager"):
        raise HTTPException(403, "Only the workspace owner can assign channel managers")


@router.get("")
def list_workspaces(user: str = Depends(get_current_user)):
    with get_db() as db:
        actor = principal(db, user)
        assigned = select(WorkspaceChannel.workspace_id).join(WorkspaceAccess).join(
            HubChannel, HubChannel.id == WorkspaceChannel.channel_id,
        ).where(WorkspaceAccess.user_id == actor.id, HubChannel.deleted_at.is_(None))
        rows = db.scalars(select(Workspace).where(
            (Workspace.owner_id == actor.id) | Workspace.id.in_(assigned),
        ).order_by(Workspace.name, Workspace.id))
        return {"can_provision": bool(actor.is_super_admin),
                "items": [{"id": row.id, "name": row.name, "can_create_channel": row.owner_id == actor.id} for row in rows]}


@router.post("", status_code=201)
def provision(body: WorkspaceDraft, user: str = Depends(get_current_user)):
    with get_db() as db:
        actor = principal(db, user)
        if not actor.is_super_admin or workspace_only_request.get():
            raise HTTPException(403, "Platform admin required")
        owner = principal(db, body.owner)
        if db.get(WorkspaceAccount, owner.id):
            raise HTTPException(409, "Workspace account cannot own a different workspace")
        workspace = Workspace(name=body.name, owner_id=owner.id)
        db.add(workspace)
        db.flush()
        return {"id": workspace.id, "visible": owner.id == actor.id}


@router.get("/owner-candidates")
def owner_candidates(q: Annotated[str, Query(max_length=255)] = "", user: str = Depends(get_current_user)):
    with get_db() as db:
        actor = principal(db, user)
        if not actor.is_super_admin or workspace_only_request.get():
            raise HTTPException(403, "Platform admin required")
        owned = select(func.count(Workspace.id)).where(Workspace.owner_id == Admin.id).scalar_subquery()
        # An invited account is bound to its own workspace, so provisioning would reject it as an owner.
        term = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        # Shortest names first, so an exact match always makes the cut.
        rows = db.execute(select(Admin.username, owned).where(
            Admin.id.not_in(select(WorkspaceAccount.user_id)), Admin.username.ilike(f"%{term}%", escape="\\"),
        ).order_by(func.length(Admin.username), Admin.username).limit(20)).all()
        return {"items": [{"username": username, "workspaces": count} for username, count in rows]}


@router.get("/{workspace_id}/access")
def access_overview(workspace_id: int, user: str = Depends(get_current_user)):
    with get_db() as db:
        actor = principal(db, user)
        workspace = db.get(Workspace, workspace_id)
        if workspace is None:
            raise HTTPException(404, "Workspace not found")
        channels = []
        owners = workspace.owner_id == actor.id
        rows = db.scalars(select(HubChannel).join(WorkspaceChannel).where(
            WorkspaceChannel.workspace_id == workspace_id, HubChannel.deleted_at.is_(None),
        ).order_by(HubChannel.name, HubChannel.id))
        people = []
        for channel in rows:
            role = channel_role(db, channel, actor)
            if not role:
                continue
            item = {"id": channel.id, "name": channel.name, "role": role}
            if db.get(WorkspaceWebSource, channel.id):
                item["kind"] = "web_chat"
            elif channel.kind == "whatsapp":
                item["kind"] = "whatsapp"
            channels.append(item)
            if role in ("operator", "viewer"):
                people.append({"username": actor.username, "role": role, "channel_id": channel.id})
            else:
                members = db.execute(select(Admin.username, WorkspaceAccess.role).join(WorkspaceAccess).where(
                    WorkspaceAccess.channel_id == channel.id,
                ).order_by(Admin.username))
                people.extend({"username": name, "role": assigned, "channel_id": channel.id} for name, assigned in members)
        if not owners and not channels:
            raise HTTPException(404, "Workspace not found")
        owner = db.get(Admin, workspace.owner_id)
        if owners or any(channel["role"] == "manager" for channel in channels):
            people.insert(0, {"username": owner.username, "role": "owner", "channel_id": None})
        invitations = []
        if owners:
            pending = db.scalars(select(WorkspaceInvite).join(WorkspaceChannel).join(HubChannel).where(
                WorkspaceChannel.workspace_id == workspace_id, HubChannel.deleted_at.is_(None),
                WorkspaceInvite.closed_at.is_(None), WorkspaceInvite.expires_at > utc_now(),
            ).order_by(WorkspaceInvite.id.desc()))
            invitations = [{"id": row.id, "channel_id": row.channel_id, "username": row.username, "role": row.role,
                            "expires_at": row.expires_at.replace(tzinfo=timezone.utc).isoformat()} for row in pending]
        return {"channels": channels, "people": people, "invitations": invitations}


@router.get("/{workspace_id}/people/lookup")
def lookup_person(workspace_id: int, username: Username, user: str = Depends(get_current_user)):
    """Tell an owner or manager whether a username can be granted access or needs an invitation."""
    with get_db() as db:
        actor = principal(db, user)
        workspace = db.get(Workspace, workspace_id)
        manages = workspace is not None and (workspace.owner_id == actor.id or db.scalar(
            select(WorkspaceAccess.user_id).join(WorkspaceChannel, WorkspaceChannel.channel_id == WorkspaceAccess.channel_id).join(
                HubChannel, HubChannel.id == WorkspaceChannel.channel_id,
            ).where(WorkspaceChannel.workspace_id == workspace_id, WorkspaceAccess.user_id == actor.id,
                    WorkspaceAccess.role == "manager", HubChannel.deleted_at.is_(None)).limit(1)) is not None)
        if not manages:
            raise HTTPException(404, "Workspace not found")
        target = db.scalar(select(Admin).where(Admin.username == username))
        if target is None:
            return {"status": "new" if re.fullmatch(INVITE_USERNAME, username) else "invalid"}
        if target.id == workspace.owner_id:
            return {"status": "owner"}
        account = db.get(WorkspaceAccount, target.id)
        return {"status": "unavailable" if account and account.workspace_id != workspace_id else "existing"}


@router.post("/{workspace_id}/channels", status_code=201)
def create_line_channel(workspace_id: int, body: ChannelDraft, user: str = Depends(get_current_user)):
    with get_db() as db:
        actor = principal(db, user)
        workspace = db.get(Workspace, workspace_id)
        if workspace is None or workspace.owner_id != actor.id:
            raise HTTPException(404, "Workspace not found")
        channel = HubChannel(name=body.name, kind="line")
        db.add(channel)
        db.flush()
        db.add(WorkspaceChannel(workspace_id=workspace.id, channel_id=channel.id))
        return {"id": channel.id}


@router.put("/{workspace_id}/channels/{channel_id}/access")
def assign(workspace_id: int, channel_id: int, body: Assignment, user: str = Depends(get_current_user)):
    with get_db() as db:
        actor = principal(db, user)
        channel = workspace_channel(db, workspace_id, channel_id)
        role = channel_role(db, channel, actor)
        delegation(role, None, body.role)
        target = principal(db, body.username)
        account = db.get(WorkspaceAccount, target.id)
        if account and account.workspace_id != workspace_id:
            raise HTTPException(404, "Account is unavailable in this workspace")
        existing = db.get(WorkspaceAccess, (channel.id, target.id))
        delegation(role, existing.role if existing else None, body.role)
        if channel_role(db, channel, target) == "owner":
            raise HTTPException(409, "Workspace ownership cannot be changed here")
        if existing:
            existing.role = body.role
        else:
            db.add(WorkspaceAccess(channel_id=channel.id, user_id=target.id, role=body.role))
    return {"status": "saved"}


@router.delete("/{workspace_id}/channels/{channel_id}/access", status_code=204)
def revoke(workspace_id: int, channel_id: int, username: str, user: str = Depends(get_current_user)):
    with get_db() as db:
        actor = principal(db, user)
        channel = workspace_channel(db, workspace_id, channel_id)
        role = channel_role(db, channel, actor)
        delegation(role, None, None)
        target = principal(db, username)
        existing = db.get(WorkspaceAccess, (channel.id, target.id))
        if existing:
            delegation(role, existing.role, None)
            db.delete(existing)
    return Response(status_code=204)


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def require_owner(db, workspace_id: int, actor: Admin):
    workspace = db.get(Workspace, workspace_id)
    if workspace is None or workspace.owner_id != actor.id:
        raise HTTPException(404, "Workspace not found")
    return workspace


def legacy_lines(owner_id: int):
    return select(HubChannel).where(
        HubChannel.kind == "line", HubChannel.owner_id == owner_id, HubChannel.deleted_at.is_(None),
    ).outerjoin(WorkspaceChannel).where(WorkspaceChannel.channel_id.is_(None))


@router.get("/{workspace_id}/legacy-line-channels")
def migration_candidates(workspace_id: int, user: str = Depends(get_current_user)):
    with get_db() as db:
        actor = principal(db, user)
        require_owner(db, workspace_id, actor)
        if workspace_only_request.get():
            return []
        return [{"id": row.id, "name": row.name} for row in db.scalars(legacy_lines(actor.id).order_by(HubChannel.name))]


def dependent_workflows(db, channel_id: int) -> set[int]:
    keys = set(db.scalars(select(Run.workflow_id).where(Run.channel_id == channel_id).distinct()))
    for workflow_id, definition in db.execute(select(Workflow.id, Workflow.definition)).yield_per(100):
        if any(node.get("kind") == "source" and node.get("channel_id") == channel_id
               for node in definition.get("nodes", [])):
            keys.add(workflow_id)
    return keys


def migration_plan(db, workspace: Workspace, channel: HubChannel, workflows: list[Workflow], *, lock=False):
    blockers = set()
    binding = db.get(HubLineAgent, channel.id)
    team = retainable_line_team(db, binding, workspace.owner_id, lock=lock) if binding else None
    if binding and team is None:
        blockers.add("team_ownership")
    grants = db.scalars(select(HubGrant).where(HubGrant.channel_id == channel.id).order_by(HubGrant.user_id)).all()
    permitted = {workspace.owner_id, *(grant.user_id for grant in grants)}
    assigned = select(HubLineThread.operator_id).where(HubLineThread.channel_id == channel.id,
        HubLineThread.operator_id.is_not(None), HubLineThread.operator_id.not_in(permitted))
    if db.scalar(assigned.limit(1)) is not None:
        blockers.add("unassigned_access")
    history = dict(db.execute(select(Run.workflow_id, func.count()).where(Run.channel_id == channel.id)
                              .group_by(Run.workflow_id)).all())
    workflow_rows = []
    schedules = []
    for flow in workflows:
        if flow.owner_id != workspace.owner_id or db.get(WorkspaceWorkflow, flow.id):
            blockers.add("workflow_ownership")
            continue
        definition = flow.definition.get("nodes", [])
        sources = [node.get("channel_id") for node in definition if node.get("kind") == "source"]
        if sources != [channel.id] or db.scalar(select(Run.id).where(
                Run.workflow_id == flow.id, Run.channel_id != channel.id).limit(1)) is not None:
            blockers.add("workflow_source")
        if any(node.get("kind") == "action" and node.get("integration_id") is not None for node in definition):
            blockers.add("workflow_destination")
        schedule = db.get(Schedule, flow.id, with_for_update=lock)
        if schedule:
            schedules.append(schedule)
        if (db.scalar(select(Job.id).where(Job.workflow_id == flow.id, Job.status.in_(("queued", "running"))).limit(1))
                or db.scalar(select(Delivery.run_id).join(Run, Run.id == Delivery.run_id).where(
                    Run.workflow_id == flow.id, Delivery.status == "sending",
                    Delivery.started_at > datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=2)).limit(1))):
            blockers.add("workflow_running")
        workflow_rows.append({"id": flow.id, "name": flow.name, "revision": flow.revision,
                              "runs": history.get(flow.id, 0), "pause_schedule": bool(schedule and schedule.enabled)})

    plan = {"team": {"id": team.id, "name": team.name} if team else None,
            "workflows": workflow_rows, "runs": sum(history.values()),
            "members": [{"username": db.get(Admin, grant.user_id).username, "role": "operator"}
                        for grant in grants if grant.user_id != workspace.owner_id],
            "blockers": sorted(blockers)}
    revision = [workspace.id, workspace.owner_id, channel.id, plan, binding.generation if binding else None,
                [grant.user_id for grant in grants], [schedule.generation for schedule in schedules]]
    plan["preview_revision"] = sha256(json.dumps(revision, sort_keys=True).encode()).hexdigest()
    return plan, team, grants, schedules


def legacy_migration_channel(db, workspace_id: int, channel_id: int, actor, *, lock=False):
    query = select(HubChannel).where(
        HubChannel.id == channel_id, HubChannel.kind == "line", HubChannel.deleted_at.is_(None),
        (HubChannel.owner_id == actor.id) | HubChannel.id.in_(select(WorkspaceChannel.channel_id).where(
            WorkspaceChannel.workspace_id == workspace_id,
        )),
    )
    channel = db.scalar(query.with_for_update(of=HubChannel) if lock else query)
    if channel is None:
        raise HTTPException(404, "Channel not found")
    return channel


@router.get("/{workspace_id}/legacy-line-channels/{channel_id}/preview")
def preview_legacy_line(workspace_id: int, channel_id: int, response: Response, user: str = Depends(get_current_user)):
    response.headers["Cache-Control"] = "no-store"
    with get_db() as db:
        actor = principal(db, user)
        workspace = require_owner(db, workspace_id, actor)
        if workspace_only_request.get():
            raise HTTPException(404, "Channel not found")
        channel = legacy_migration_channel(db, workspace_id, channel_id, actor)
        if db.get(WorkspaceChannel, channel.id):
            raise HTTPException(409, "Channel is already in a Workspace")
        ids = dependent_workflows(db, channel.id)
        flows = db.scalars(select(Workflow).where(Workflow.id.in_(ids)).order_by(Workflow.id)).all()
        plan, _, _, _ = migration_plan(db, workspace, channel, flows)
        plan["messages"] = db.scalar(select(func.count()).select_from(HubLineMessage).join(HubLineThread).where(
            HubLineThread.channel_id == channel.id))
        return plan


@router.post("/{workspace_id}/legacy-line-channels", status_code=201)
def migrate_legacy_line(workspace_id: int, body: LegacyChannel, user: str = Depends(get_current_user)):
    with get_db() as db:
        actor = principal(db, user)
        workspace = require_owner(db, workspace_id, actor)
        if workspace_only_request.get():
            raise HTTPException(404, "Channel not found")

        legacy_migration_channel(db, workspace_id, body.channel_id, actor)
        ids = dependent_workflows(db, body.channel_id)
        # ConvoFlow edits acquire workflow locks before channel locks.
        flows = db.scalars(select(Workflow).where(Workflow.id.in_(ids)).order_by(Workflow.id)
                           .with_for_update(key_share=True)).all()
        channel = legacy_migration_channel(db, workspace_id, body.channel_id, actor, lock=True)
        if link := db.get(WorkspaceChannel, channel.id):
            if link.workspace_id == workspace_id:
                return {"id": channel.id}
            raise HTTPException(404, "Channel not found")
        if {flow.id for flow in flows} != dependent_workflows(db, channel.id):
            raise HTTPException(409, "Migration preview changed. Review it again.")
        plan, team, grants, schedules = migration_plan(db, workspace, channel, flows, lock=True)
        if plan["blockers"]:
            raise HTTPException(409, "Resolve migration blockers before moving this channel.")
        if (body.preview_revision is not None or team or flows or grants) and body.preview_revision != plan["preview_revision"]:
            raise HTTPException(409, "Migration preview changed. Review it again.")
        db.add(WorkspaceChannel(workspace_id=workspace_id, channel_id=channel.id))
        db.flush()
        if team:
            db.add(RetainedLineTeam(channel_id=channel.id, team_id=team.id))
        for flow in flows:
            db.add(WorkspaceWorkflow(workflow_id=flow.id, workspace_id=workspace_id, channel_id=channel.id))
            flow.definition = workspace_sources(flow.definition)
            flow.revision += 1
        for schedule in schedules:
            schedule.paused_by_edit = schedule.paused_by_edit or schedule.enabled
            schedule.enabled = False
            schedule.next_at = None
            schedule.run_as_id = None
            schedule.generation = uuid4().hex
        for grant in grants:
            if grant.user_id != actor.id:
                db.add(WorkspaceAccess(channel_id=channel.id, user_id=grant.user_id, role="operator"))
            db.delete(grant)
        channel.owner_id = None
        return {"id": channel.id}


@router.post("/{workspace_id}/invitations", status_code=201)
def create_invite(workspace_id: int, body: InviteDraft, response: Response, user: str = Depends(get_current_user)):
    channel_ids = [grant.channel_id for grant in body.grants]
    if len(set(channel_ids)) != len(channel_ids):
        raise HTTPException(422, "Choose each channel once")
    with get_db() as db:
        actor = principal(db, user)
        require_owner(db, workspace_id, actor)
        for channel_id in sorted(channel_ids):
            workspace_channel(db, workspace_id, channel_id)
        if db.scalar(select(Admin.id).where(Admin.username == body.username)) is not None:
            raise HTTPException(409, "Servio account already exists")
        now = utc_now()
        db.execute(update(WorkspaceInvite).where(
            WorkspaceInvite.channel_id.in_(select(WorkspaceChannel.channel_id).where(WorkspaceChannel.workspace_id == workspace_id)),
            WorkspaceInvite.username == body.username, WorkspaceInvite.closed_at.is_(None),
        ).values(closed_at=now))
        token = token_urlsafe(32)
        for position, grant in enumerate(body.grants):
            db.add(WorkspaceInvite(channel_id=grant.channel_id, username=body.username, role=grant.role,
                                   token_digest=invite_digest(token, position), expires_at=now + timedelta(days=1)))
        response.headers["Cache-Control"] = "no-store"
        return {"token": token}


@router.delete("/{workspace_id}/channels/{channel_id}/invitations/{invite_id}", status_code=204)
def cancel_invite(workspace_id: int, channel_id: int, invite_id: int, user: str = Depends(get_current_user)):
    with get_db() as db:
        require_owner(db, workspace_id, principal(db, user))
        workspace_channel(db, workspace_id, channel_id)
        invite = db.get(WorkspaceInvite, invite_id)
        if not invite or invite.channel_id != channel_id:
            raise HTTPException(404, "Invitation not found")
        if invite.closed_at is None:
            invite.closed_at = utc_now()
    return Response(status_code=204)


@public_router.post("/accept", status_code=201)
def accept_invite(body: AcceptInvite):
    password = body.password.get_secret_value()
    if len(password) < 12 or len(password.encode()) > 72:
        raise HTTPException(422, "Use at least 12 characters and at most 72 UTF-8 bytes")
    digests = [invite_digest(body.token, position) for position in range(MAX_INVITE_GRANTS)]
    try:
        with get_db() as db:
            # Any open row of the link works, so cancelling or deleting one channel leaves the rest usable.
            def open_invite():
                return db.scalar(select(WorkspaceInvite).join(HubChannel, HubChannel.id == WorkspaceInvite.channel_id).where(
                    WorkspaceInvite.token_digest.in_(digests), WorkspaceInvite.closed_at.is_(None),
                    WorkspaceInvite.expires_at > utc_now(), HubChannel.deleted_at.is_(None),
                ).order_by(WorkspaceInvite.id).execution_options(populate_existing=True))
            # A sibling can close while we wait for its channel lock; then move on to the next open row.
            for _ in range(3):
                invite = open_invite()
                if not invite:
                    raise HTTPException(404, "Invitation is unavailable")
                channel_id = invite.channel_id
                channel = db.get(HubChannel, channel_id, with_for_update=True, populate_existing=True)
                db.refresh(invite)
                link = db.get(WorkspaceChannel, channel_id)
                if link and channel and not channel.deleted_at and invite.closed_at is None and invite.expires_at > utc_now():
                    break
            else:
                raise HTTPException(404, "Invitation is unavailable")
            now = utc_now()
            account = Admin(username=invite.username, password_hash=get_password_hash(password), is_super_admin=False)
            db.add(account)
            db.flush()
            siblings = db.scalars(select(WorkspaceInvite).join(WorkspaceChannel).join(
                HubChannel, HubChannel.id == WorkspaceChannel.channel_id,
            ).where(
                WorkspaceChannel.workspace_id == link.workspace_id, WorkspaceInvite.username == invite.username,
                WorkspaceInvite.closed_at.is_(None), WorkspaceInvite.expires_at > now, HubChannel.deleted_at.is_(None),
            ).order_by(WorkspaceInvite.id)).all()
            db.add(WorkspaceAccount(user_id=account.id, workspace_id=link.workspace_id))
            for row in siblings:
                db.add(WorkspaceAccess(channel_id=row.channel_id, user_id=account.id, role=row.role))
                row.closed_at = now
            username = account.username
    except IntegrityError:
        raise HTTPException(409, "Invitation is unavailable") from None
    return {"username": username}
