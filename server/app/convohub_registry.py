"""ConvoHub channel registry. Team Agent links point to existing inboxes."""
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import Boolean, CheckConstraint, ForeignKey, Integer, String, Text, UniqueConstraint, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.auth import get_current_user
from app.database import get_accessible_team_ids, has_team_access, is_viewer_only_user
from app.db_config import get_db
from app.orm_models import Admin, ApiKey, TeamAgent

router = APIRouter(prefix="/convohub/registry", tags=["convohub"])


class RegistryBase(DeclarativeBase):
    pass


class HubChannel(RegistryBase):
    __tablename__ = "convohub_channels"
    __table_args__ = (
        CheckConstraint("kind IN ('team_agent', 'line', 'facebook')"),
        CheckConstraint("kind = 'team_agent' OR source_id IS NULL"),
        UniqueConstraint("source_id", name="uq_convohub_team_source"),
        UniqueConstraint("owner_id", "kind", "external_id", name="uq_convohub_owner_external"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int | None] = mapped_column(ForeignKey(Admin.id, ondelete="SET NULL"), index=True)
    kind: Mapped[str] = mapped_column(String(16))
    name: Mapped[str] = mapped_column(String(255))
    source_id: Mapped[int | None] = mapped_column(ForeignKey(ApiKey.id, ondelete="SET NULL"))
    external_id: Mapped[str | None] = mapped_column(String(128))
    deleted_at: Mapped[datetime | None]


class HubGrant(RegistryBase):
    __tablename__ = "convohub_channel_grants"
    channel_id: Mapped[int] = mapped_column(ForeignKey(HubChannel.id, ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey(Admin.id, ondelete="CASCADE"), primary_key=True, index=True)


class HubLineAccount(RegistryBase):
    __tablename__ = "convohub_registry_line_accounts"

    channel_id: Mapped[int] = mapped_column(ForeignKey(HubChannel.id, ondelete="CASCADE"), primary_key=True)
    bot_id: Mapped[str | None] = mapped_column(String(33), unique=True)
    credentials: Mapped[str] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean)
    last_webhook_at: Mapped[datetime | None]


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
ExternalId = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[A-Za-z0-9_-]{1,128}$")]


class ChannelName(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Name


class TeamLink(ChannelName):
    type: Literal["team_agent"]
    source_id: int = Field(gt=0)


class ExternalDraft(ChannelName):
    type: Literal["facebook"]
    external_id: ExternalId


class LineDraft(ChannelName):
    type: Literal["line"]
    external_id: ExternalId | None = None


ChannelInput = Annotated[TeamLink | ExternalDraft | LineDraft, Field(discriminator="type")]


class GrantInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: Name


def principal(db, username: str):
    actor = db.scalar(select(Admin).where(Admin.username == username))
    if actor is None:
        raise HTTPException(403, "Servio account required")
    return actor


def source_info(db, source_id: int | None):
    if source_id is None:
        return None
    return db.execute(select(
        ApiKey.id, ApiKey.name, ApiKey.is_active, ApiKey.expires_at,
        TeamAgent.id.label("team_id"), TeamAgent.name.label("team_name"), TeamAgent.status.label("team_status"),
    ).join(TeamAgent, TeamAgent.id == ApiKey.team_agent_id).where(
        ApiKey.id == source_id, ApiKey.channel_type == "web_widget",
    )).one_or_none()


def info(channel, source, manage, *, line_enabled=False):
    status = "draft"
    if channel.kind == "team_agent":
        active = bool(source and source.is_active and source.team_status == "active" and
                      (source.expires_at is None or source.expires_at > datetime.utcnow()))
        status = "linked" if active else "unavailable"
    elif line_enabled:
        status = "linked"
    return {
        "id": channel.id, "type": channel.kind, "name": channel.name,
        "external_id": channel.external_id, "status": status, "can_manage": manage,
        "source": {"id": source.id, "name": source.name, "team_id": source.team_id,
                   "team_name": source.team_name} if source else None,
    }


def require_source(username, source):
    if source is None or not has_team_access(username, source.team_id, "operator"):
        raise HTTPException(404, "Team Agent channel not available")


def manage_channel(db, channel_id: int, username: str):
    actor = principal(db, username)
    row = db.scalar(select(HubChannel).where(HubChannel.id == channel_id, HubChannel.deleted_at.is_(None)).with_for_update())
    if row is None or (row.owner_id != actor.id and not actor.is_super_admin):
        raise HTTPException(404, "Channel not found")
    source = source_info(db, row.source_id)
    if row.source_id is not None:
        require_source(username, source)
    return row, source


@router.get("")
def list_channels(username: str = Depends(get_current_user)):
    with get_db() as db:
        actor = principal(db, username)
        query = select(HubChannel, HubLineAccount.enabled).outerjoin(HubLineAccount).where(HubChannel.deleted_at.is_(None))
        if not actor.is_super_admin:
            grants = select(HubGrant.channel_id).where(HubGrant.user_id == actor.id)
            query = query.where((HubChannel.owner_id == actor.id) | HubChannel.id.in_(grants))
        result = []
        for row, line_enabled in db.execute(query.order_by(HubChannel.name, HubChannel.id)):
            manage = actor.is_super_admin or row.owner_id == actor.id
            source = source_info(db, row.source_id)
            if row.kind == "team_agent" and (
                (row.source_id is not None and (source is None or not has_team_access(username, source.team_id, "operator")))
                or (row.source_id is None and not manage)
            ):
                continue
            result.append(info(row, source, manage, line_enabled=line_enabled))
        return result


@router.get("/team-sources")
def team_sources(username: str = Depends(get_current_user)):
    with get_db() as db:
        principal(db, username)
        teams = get_accessible_team_ids(username, "operator")
        query = select(ApiKey.id, ApiKey.name, TeamAgent.id.label("team_id"), TeamAgent.name.label("team_name")).join(
            TeamAgent, TeamAgent.id == ApiKey.team_agent_id,
        ).where(TeamAgent.status == "active", ApiKey.channel_type == "web_widget", ApiKey.is_active.is_(True),
                (ApiKey.expires_at.is_(None) | (ApiKey.expires_at > datetime.utcnow())))
        if teams is not None:
            query = query.where(TeamAgent.id.in_(teams))
        return [{"id": row.id, "name": row.name, "team_id": row.team_id, "team_name": row.team_name}
                for row in db.execute(query.order_by(TeamAgent.name, ApiKey.name, ApiKey.id))
                if has_team_access(username, row.team_id, "operator")]


@router.post("", status_code=201)
def create_channel(action: ChannelInput, username: str = Depends(get_current_user)):
    try:
        with get_db() as db:
            actor = principal(db, username)
            source = source_info(db, action.source_id) if isinstance(action, TeamLink) else None
            row = HubChannel(owner_id=actor.id, name=action.name, kind=action.type)
            if isinstance(action, TeamLink):
                require_source(username, source)
                if not source.is_active or source.team_status != "active" or (
                    source.expires_at and source.expires_at <= datetime.utcnow()
                ):
                    raise HTTPException(409, "Team Agent channel is inactive")
                row.source_id = action.source_id
            else:
                row.external_id = action.external_id
            db.add(row)
            db.flush()
            return info(row, source, True)
    except IntegrityError:
        raise HTTPException(409, "Channel already exists") from None


@router.patch("/{channel_id}")
def rename_channel(channel_id: int, action: ChannelName, username: str = Depends(get_current_user)):
    with get_db() as db:
        row, source = manage_channel(db, channel_id, username)
        row.name = action.name
        account = db.get(HubLineAccount, channel_id) if row.kind == "line" else None
        return info(row, source, True, line_enabled=bool(account and account.enabled))


@router.delete("/{channel_id}", status_code=204)
def delete_channel(channel_id: int, username: str = Depends(get_current_user)):
    if is_viewer_only_user(username):
        raise HTTPException(403, "Deleting a channel requires write access.")
    with get_db() as db:
        row, _ = manage_channel(db, channel_id, username)
        account = db.get(HubLineAccount, channel_id)
        if account is None:
            db.delete(row)
        else:
            # Retain the conversation and attachment records, but release the LINE identity.
            account.enabled = False
            account.bot_id = None
            account.credentials = ""
            row.external_id = None
            row.deleted_at = datetime.utcnow()
    return Response(status_code=204)


@router.get("/{channel_id}/members")
def members(channel_id: int, username: str = Depends(get_current_user)):
    with get_db() as db:
        manage_channel(db, channel_id, username)
        return list(db.scalars(select(Admin.username).join(HubGrant, HubGrant.user_id == Admin.id).where(
            HubGrant.channel_id == channel_id,
        ).order_by(Admin.username)))


@router.put("/{channel_id}/members")
def grant(channel_id: int, action: GrantInput, username: str = Depends(get_current_user)):
    with get_db() as db:
        row, source = manage_channel(db, channel_id, username)
        user = db.scalar(select(Admin).where(Admin.username == action.username))
        if user is None or (row.kind == "team_agent" and (source is None or not has_team_access(user.username, source.team_id, "operator"))):
            raise HTTPException(404, "User not available for this channel")
        if user.id != row.owner_id and db.get(HubGrant, (row.id, user.id)) is None:
            db.add(HubGrant(channel_id=row.id, user_id=user.id))
        return {"status": "saved"}


@router.delete("/{channel_id}/members")
def revoke(channel_id: int, member: str, username: str = Depends(get_current_user)):
    with get_db() as db:
        manage_channel(db, channel_id, username)
        existing = db.scalar(select(HubGrant).join(Admin, Admin.id == HubGrant.user_id).where(
            HubGrant.channel_id == channel_id, Admin.username == member,
        ))
        if existing is not None:
            db.delete(existing)
        return {"status": "saved"}
