"""Tenant-scoped Team Agent configuration and execution for standalone LINE."""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import ForeignKey, JSON, String, or_, select
from sqlalchemy.orm import Mapped, mapped_column

from app.auth import get_current_user
from app.convohub_line_products import LineAgentReply, clean_line_answer
from app.convohub_registry import (
    HubChannel, HubLineAccount, RegistryBase, Workspace, WorkspaceAccess, WorkspaceChannel, channel_role, principal,
)
from app.db_config import get_db

router = APIRouter(prefix="/workspaces/{workspace_id}/teams", tags=["workspace team agents"])
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
PositiveID = Annotated[int, Field(strict=True, gt=0)]


class MemberDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Name
    instructions: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]


class TeamDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Name
    members: list[MemberDraft] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def unique_members(self):
        if len({member.name.casefold() for member in self.members}) != len(self.members):
            raise ValueError("Agent names must be distinct")
        return self


class NewTeam(TeamDraft):
    channel_id: PositiveID | None = None


class TeamEdit(TeamDraft):
    revision: PositiveID


class WorkspaceTeam(RegistryBase):
    __tablename__ = "servio_workspace_teams"
    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey(Workspace.id, ondelete="RESTRICT"), index=True)
    channel_id: Mapped[int | None] = mapped_column(ForeignKey(WorkspaceChannel.channel_id, ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    members: Mapped[list[dict]] = mapped_column(JSON)
    revision: Mapped[int] = mapped_column(default=1)
    archived: Mapped[bool] = mapped_column(default=False)


class WorkspaceLineAgent(RegistryBase):
    __tablename__ = "servio_workspace_line_agents"
    channel_id: Mapped[int] = mapped_column(ForeignKey(HubLineAccount.channel_id, ondelete="CASCADE"), primary_key=True)
    team_id: Mapped[int] = mapped_column(ForeignKey(WorkspaceTeam.id, ondelete="CASCADE"), index=True)
    generation: Mapped[str] = mapped_column(String(36))


def bindable_teams(link: WorkspaceChannel):
    return select(WorkspaceTeam).where(
        WorkspaceTeam.workspace_id == link.workspace_id,
        WorkspaceTeam.archived.is_(False),
        or_(WorkspaceTeam.channel_id.is_(None), WorkspaceTeam.channel_id == link.channel_id),
    )


def workspace_owner(db, workspace_id, actor):
    return db.scalar(select(Workspace.id).where(Workspace.id == workspace_id, Workspace.owner_id == actor.id)) is not None


def managed_channels(db, workspace_id, actor, owner):
    channels = select(HubChannel.id, HubChannel.name).join(WorkspaceChannel).where(
        WorkspaceChannel.workspace_id == workspace_id, HubChannel.kind == "line", HubChannel.deleted_at.is_(None),
    )
    if not owner:
        channels = channels.join(WorkspaceAccess, WorkspaceAccess.channel_id == HubChannel.id).where(
            WorkspaceAccess.user_id == actor.id, WorkspaceAccess.role == "manager",
        )
    return channels.order_by(HubChannel.name, HubChannel.id)


def require_team_scope(db, workspace_id, channel_id, actor):
    owner = workspace_owner(db, workspace_id, actor)
    if channel_id is None:
        if not owner:
            raise HTTPException(404, "Team scope not found")
        return
    channel = db.scalar(select(HubChannel).join(WorkspaceChannel).where(
        WorkspaceChannel.workspace_id == workspace_id, HubChannel.id == channel_id,
        HubChannel.kind == "line", HubChannel.deleted_at.is_(None),
    ).with_for_update(of=HubChannel))
    if channel is None or channel_role(db, channel, actor) not in ("owner", "manager"):
        raise HTTPException(404, "Team scope not found")


def editable_team(db, workspace_id, team_id, actor, revision):
    query = select(WorkspaceTeam).where(
        WorkspaceTeam.id == team_id, WorkspaceTeam.workspace_id == workspace_id, WorkspaceTeam.archived.is_(False),
    )
    team = db.scalar(query)
    if team is None:
        raise HTTPException(404, "Team not found")
    require_team_scope(db, workspace_id, team.channel_id, actor)
    team = db.scalar(query.with_for_update().execution_options(populate_existing=True))
    if team is None:
        raise HTTPException(404, "Team not found")
    if team.revision != revision:
        raise HTTPException(409, "Team changed. Reload and try again.")
    return team


def team_info(team):
    return {"id": team.id, "name": team.name, "channel_id": team.channel_id,
            "members": team.members, "revision": team.revision}


@router.get("")
def list_teams(workspace_id: int, user: str = Depends(get_current_user)):
    with get_db() as db:
        actor = principal(db, user)
        owner = workspace_owner(db, workspace_id, actor)
        channels = [{"id": key, "name": name} for key, name in db.execute(managed_channels(db, workspace_id, actor, owner))]
        if not owner and not channels:
            raise HTTPException(404, "Team scope not found")
        query = select(WorkspaceTeam).where(
            WorkspaceTeam.workspace_id == workspace_id, WorkspaceTeam.archived.is_(False),
        )
        dedicated = WorkspaceTeam.channel_id.in_([channel["id"] for channel in channels])
        query = query.where(or_(WorkspaceTeam.channel_id.is_(None), dedicated) if owner else dedicated)
        teams = db.scalars(query.order_by(WorkspaceTeam.name, WorkspaceTeam.id))
        return {"can_create_shared": owner, "channels": channels, "items": [team_info(team) for team in teams]}


@router.post("", status_code=201)
def create_team(workspace_id: int, body: NewTeam, user: str = Depends(get_current_user)):
    with get_db() as db:
        require_team_scope(db, workspace_id, body.channel_id, principal(db, user))
        team = WorkspaceTeam(workspace_id=workspace_id, channel_id=body.channel_id,
                             name=body.name, members=[member.model_dump() for member in body.members])
        db.add(team)
        db.flush()
        return team_info(team)


@router.put("/{team_id}")
def update_team(workspace_id: int, team_id: int, body: TeamEdit, user: str = Depends(get_current_user)):
    with get_db() as db:
        team = editable_team(db, workspace_id, team_id, principal(db, user), body.revision)
        team.name = body.name
        team.members = [member.model_dump() for member in body.members]
        team.revision += 1
        return team_info(team)


@router.delete("/{team_id}", status_code=204)
def archive_team(workspace_id: int, team_id: int, revision: int, user: str = Depends(get_current_user)):
    with get_db() as db:
        team = editable_team(db, workspace_id, team_id, principal(db, user), revision)
        team.archived = True
    return Response(status_code=204)


async def reply_workspace_team(team: TeamDraft, context: list) -> LineAgentReply:
    from agents import Agent, handoff
    from app.agent_execution import execution_scope, run_agent, runtime_secrets
    from app.model_settings import default_agent_model
    from app.tool_execution import redact

    model = default_agent_model()
    agents = [Agent(
        name=member.name, model=model,
        instructions=member.instructions + "\n\nAnswer the customer directly. Ask when information is missing.",
    ) for member in team.members]
    if len(agents) == 1:
        entry = agents[0]
    else:
        routes = [
            handoff(agent, tool_name_override=f"assign_member_{index}",
                    tool_description_override=f"Assign to {member.name}. Scope: {member.instructions[:300]}")
            for index, (agent, member) in enumerate(zip(agents, team.members), 1)
        ]
        entry = Agent(
            name="Workspace team coordinator", model=model, handoffs=routes,
            instructions="Assign the newest customer message to the most relevant member. "
                         "If uncertain, use assign_member_1. Transfer without announcing the routing.",
        )
    with execution_scope(entry):
        result = await run_agent(entry, context)
    return LineAgentReply(clean_line_answer(redact(str(result.final_output or ""), runtime_secrets(entry))))
