"""Explicit ownership of a legacy Web Chat source for Workspace reports."""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError

from app.auth import get_current_user
from app.convohub_registry import HubChannel, WorkspaceChannel, WorkspaceWebSource, principal, workspace_only_request
from app.db_config import get_db
from app.orm_models import ApiKey, TeamAgent, TeamUserMembership
from app.workspace_access import require_owner

router = APIRouter(prefix="/workspaces/{workspace_id}/convosight/web-sources", tags=["convosight"])


class WebSourceDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    api_key_id: Annotated[int, Field(strict=True, gt=0)]


def key_owner(owner_id):
    return and_(TeamUserMembership.admin_id == owner_id, TeamUserMembership.team_agent_id == ApiKey.team_agent_id,
                TeamUserMembership.role == "owner")


def eligible_keys(actor_id):
    return select(ApiKey.id, ApiKey.name, ApiKey.team_agent_id, TeamAgent.name.label("team_name")).join(
        TeamAgent, TeamAgent.id == ApiKey.team_agent_id,
    ).join(TeamUserMembership, key_owner(actor_id)).where(ApiKey.channel_type == "web_widget")


@router.get("")
def web_sources(workspace_id: int, user: str = Depends(get_current_user)):
    with get_db() as db:
        actor = principal(db, user)
        require_owner(db, workspace_id, actor)
        if workspace_only_request.get():
            raise HTTPException(404, "Web Chat ownership required")
        keys = eligible_keys(actor.id).outerjoin(WorkspaceWebSource, WorkspaceWebSource.api_key_id == ApiKey.id).outerjoin(
            WorkspaceChannel, WorkspaceChannel.channel_id == WorkspaceWebSource.channel_id,
        ).where(or_(WorkspaceWebSource.channel_id.is_(None),
                    and_(WorkspaceChannel.workspace_id == workspace_id, WorkspaceWebSource.team_id == ApiKey.team_agent_id)))
        keys = keys.add_columns(WorkspaceWebSource.channel_id, WorkspaceWebSource.enabled)
        return [{"id": row.id, "name": row.name, "team_name": row.team_name,
                 "channel_id": row.channel_id, "enabled": bool(row.enabled)}
                for row in db.execute(keys.order_by(TeamAgent.name, ApiKey.name))]


@router.post("", status_code=201)
def attach_web_source(workspace_id: int, body: WebSourceDraft, user: str = Depends(get_current_user)):
    try:
        with get_db() as db:
            actor = principal(db, user)
            require_owner(db, workspace_id, actor)
            if workspace_only_request.get():
                raise HTTPException(404, "Web Chat ownership required")
            key = db.execute(eligible_keys(actor.id).where(ApiKey.id == body.api_key_id).with_for_update(of=ApiKey)).first()
            if key is None:
                raise HTTPException(404, "Web Chat source not found")
            existing = db.scalar(select(WorkspaceWebSource).where(WorkspaceWebSource.api_key_id == key.id).with_for_update())
            if existing:
                link = db.get(WorkspaceChannel, existing.channel_id)
                if not link or link.workspace_id != workspace_id or existing.team_id != key.team_agent_id:
                    raise HTTPException(409, "Web Chat source is unavailable")
                existing.enabled = True
                return {"id": existing.channel_id}
            channel = HubChannel(kind="team_agent", name=key.name)
            db.add(channel)
            db.flush()
            db.add(WorkspaceChannel(channel_id=channel.id, workspace_id=workspace_id))
            db.flush()
            db.add(WorkspaceWebSource(channel_id=channel.id, api_key_id=key.id, team_id=key.team_agent_id, enabled=True))
            return {"id": channel.id}
    except IntegrityError:
        raise HTTPException(409, "Web Chat source is unavailable") from None


@router.delete("/{channel_id}", status_code=204)
def pause_web_source(workspace_id: int, channel_id: int, user: str = Depends(get_current_user)):
    with get_db() as db:
        actor = principal(db, user)
        require_owner(db, workspace_id, actor)
        link = db.get(WorkspaceChannel, channel_id)
        source = db.get(WorkspaceWebSource, channel_id, with_for_update=True)
        if link is None or link.workspace_id != workspace_id or source is None:
            raise HTTPException(404, "Web Chat source not found")
        source.enabled = False
    return Response(status_code=204)
