"""Workspace Source selection shared by ConvoFlow and ConvoSight (PRD P2.5).

A selection names what to read: the whole Workspace, channel types, one account group (a WhatsApp Business account
and its numbers), explicit accounts, or explicit rooms. resolve() turns it into the accounts one user may read now.
Accounts that are selected but unreadable are returned as exclusions with a reason, so no total is silently partial.
"""
from dataclasses import dataclass
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import and_, func, null, or_, select
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.convohub_registry import (
    HubChannel, Workspace, WorkspaceAccess, WorkspaceChannel, WorkspaceWebSource, channel_role, principal,
)
from app.convohub_registry_line import HubLineThread
from app.convohub_whatsapp import WhatsAppAccount, WhatsAppNumber, WhatsAppThread
from app.db_config import get_db
from app.omnichannel import ChannelType
from app.omnichannel_ledger import ADAPTERS, ScopedChannel, scoped_channels
from app.orm_models import Admin, ApiKey, Conversation, TeamUserMembership

router = APIRouter(prefix="/workspaces/{workspace_id}/sources", tags=["sources"])

PositiveId = Annotated[int, Field(strict=True, gt=0)]
MAX_ITEMS = 200
READ_ROLES = ("owner", "manager")
KINDS: dict[str, ChannelType] = {"line": "line", "whatsapp": "whatsapp", "team_agent": "web_chat"}

# static: the accounts matching at publish time are pinned and only those are read later.
# include_new: the rule is evaluated again at every read, so accounts added later are read too.
Membership = Literal["static", "include_new"]
Reason = Literal["no_permission", "inactive", "not_found", "room_not_found"]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RuleSelection(StrictModel):
    membership: Membership
    # Set when a static selection is published. A static selection without it is a draft: resolve() proposes the pin.
    pinned: Annotated[tuple[PositiveId, ...], Field(max_length=MAX_ITEMS)] | None = None

    @model_validator(mode="after")
    def pin_only_static(self):
        if self.membership == "include_new" and self.pinned is not None:
            raise ValueError("Only a static selection has a pinned account list.")
        return self


class WorkspaceSelection(RuleSelection):
    kind: Literal["workspace"]


class ChannelTypeSelection(RuleSelection):
    kind: Literal["channel_types"]
    channel_types: Annotated[frozenset[ChannelType], Field(min_length=1)]


class AccountGroupSelection(RuleSelection):
    """A WhatsApp Business account groups its phone numbers. LINE and Web Chat have no account grouping."""
    kind: Literal["account_group"]
    group_id: PositiveId


class AccountSelection(StrictModel):
    kind: Literal["accounts"]
    channel_ids: Annotated[tuple[PositiveId, ...], Field(min_length=1, max_length=MAX_ITEMS)]


class RoomRef(StrictModel):
    channel_id: PositiveId
    room_id: PositiveId


class RoomSelection(StrictModel):
    kind: Literal["rooms"]
    rooms: Annotated[tuple[RoomRef, ...], Field(min_length=1, max_length=MAX_ITEMS)]


Selection = Annotated[
    WorkspaceSelection | ChannelTypeSelection | AccountGroupSelection | AccountSelection | RoomSelection,
    Field(discriminator="kind"),
]


@dataclass(frozen=True)
class Room:
    id: int
    name: str | None


@dataclass(frozen=True)
class ReadableAccount:
    scope: ScopedChannel
    name: str
    # None reads every room of the account.
    rooms: tuple[Room, ...] | None


@dataclass(frozen=True)
class Exclusion:
    reason: Reason
    channel_id: int | None
    # Type and name are withheld unless the user may read the account, so an exclusion never discloses more.
    channel_type: ChannelType | None = None
    name: str | None = None
    room_id: int | None = None


@dataclass(frozen=True)
class Resolution:
    workspace_id: int
    membership: Membership
    accounts: tuple[ReadableAccount, ...]
    excluded: tuple[Exclusion, ...]
    pinned: tuple[int, ...] | None

    @property
    def complete(self) -> bool:
        return not self.excluded


def readable_workspaces(actor_id: int):
    """Owners, and managers of at least one account in the Workspace, may select Sources in it."""
    managed = select(WorkspaceChannel.workspace_id).join(
        WorkspaceAccess, WorkspaceAccess.channel_id == WorkspaceChannel.channel_id,
    ).join(HubChannel, HubChannel.id == WorkspaceChannel.channel_id).where(
        WorkspaceAccess.user_id == actor_id, WorkspaceAccess.role == "manager", HubChannel.deleted_at.is_(None))
    return select(Workspace).where(or_(Workspace.owner_id == actor_id, Workspace.id.in_(managed)))


def readable_workspace(db: Session, actor: Admin, workspace_id: int) -> Workspace:
    workspace = db.scalar(readable_workspaces(actor.id).where(Workspace.id == workspace_id))
    if workspace is None:
        raise HTTPException(404, "Workspace not found")
    return workspace


def key_owner(owner_id):
    return and_(TeamUserMembership.admin_id == owner_id, TeamUserMembership.team_agent_id == ApiKey.team_agent_id,
                TeamUserMembership.role == "owner")


def web_key_held(db: Session, workspace: Workspace, scope: ScopedChannel) -> bool:
    """A Web Chat source stays readable only while the Workspace owner still owns the key's team, as in ConvoSight."""
    return db.scalar(select(ApiKey.id).join(TeamUserMembership, key_owner(workspace.owner_id)).where(
        ApiKey.id == scope.api_key_id, ApiKey.team_agent_id == scope.team_id, ApiKey.channel_type == "web_widget",
    )) is not None


def readable(db: Session, actor: Admin, channel_id: int) -> bool:
    channel = db.get(HubChannel, channel_id)
    return channel is not None and channel_role(db, channel, actor) in READ_ROLES


def fits_rule(db: Session, workspace_id: int, selection, channel_id: int) -> bool:
    """Whether an account belongs to the rule regardless of whether it is active, so a pinned list cannot widen it."""
    link = db.get(WorkspaceChannel, channel_id)
    channel = db.get(HubChannel, channel_id)
    if link is None or link.workspace_id != workspace_id or channel is None or channel.kind not in KINDS:
        return False
    if isinstance(selection, ChannelTypeSelection):
        return KINDS[channel.kind] in selection.channel_types
    if isinstance(selection, AccountGroupSelection):
        number = db.get(WhatsAppNumber, channel_id)
        return number is not None and number.account_id == selection.group_id
    return True


def rule_matches(db: Session, actor: Admin, workspace_id: int, selection) -> tuple[list[int], list[Exclusion]]:
    """Accounts the rule covers that this user may read. A rule ranges only over what the user can read, so it never
    lists, counts or types accounts the user has no role on; only a named account they lost is reported."""
    live = scoped_channels(db, workspace_id)
    if isinstance(selection, WorkspaceSelection):
        candidates = [scope.channel_id for scope in live]
    elif isinstance(selection, ChannelTypeSelection):
        candidates = [scope.channel_id for scope in live if scope.channel_type in selection.channel_types]
    else:
        group = db.get(WhatsAppAccount, selection.group_id)
        numbers = [] if group is None or group.workspace_id != workspace_id else list(
            db.scalars(select(WhatsAppNumber.channel_id).where(WhatsAppNumber.account_id == group.id)))
        if not any(readable(db, actor, number) for number in numbers):
            return [], [Exclusion("not_found", None)]
        if group.deleted_at is not None:
            return [], [Exclusion("inactive", None)]
        candidates = [scope.channel_id for scope in live if scope.channel_id in set(numbers)]
    return [channel_id for channel_id in candidates if readable(db, actor, channel_id)], []


def classify(db: Session, actor: Admin, workspace: Workspace, live: dict[int, ScopedChannel], channel_id: int):
    channel = db.get(HubChannel, channel_id)
    link = db.get(WorkspaceChannel, channel_id)
    if channel is None or link is None or link.workspace_id != workspace.id or channel.kind not in KINDS or (
        channel.kind == "team_agent" and db.get(WorkspaceWebSource, channel_id) is None
    ):
        return Exclusion("not_found", channel_id)
    if channel_role(db, channel, actor) not in READ_ROLES:
        return Exclusion("no_permission", channel_id)
    kind = KINDS[channel.kind]
    scope = live.get(channel_id)
    if scope is None:
        return Exclusion("inactive", channel_id, kind, channel.name)
    if kind == "web_chat" and not web_key_held(db, workspace, scope):
        return Exclusion("no_permission", channel_id, kind, channel.name)
    return ReadableAccount(scope, channel.name, None)


def room_names(db: Session, scope: ScopedChannel, room_ids: list[int]) -> dict[int, str | None]:
    if scope.channel_type == "line":
        query = select(HubLineThread.id, HubLineThread.display_name).where(
            HubLineThread.channel_id == scope.channel_id, HubLineThread.id.in_(room_ids))
    elif scope.channel_type == "whatsapp":
        query = select(WhatsAppThread.id, WhatsAppThread.display_name).where(
            WhatsAppThread.channel_id == scope.channel_id, WhatsAppThread.id.in_(room_ids))
    else:
        # Web Chat sessions have no display name; the visitor identifier is not shown in a preview.
        return dict.fromkeys(db.scalars(select(Conversation.id).where(
            Conversation.api_key_id == scope.api_key_id, Conversation.team_agent_id == scope.team_id,
            Conversation.channel_type == "web_widget", Conversation.id.in_(room_ids))))
    return dict(db.execute(query).tuples().all())


def resolve(db: Session, actor: Admin, workspace_id: int, selection: Selection) -> Resolution:
    """The concrete accounts and rooms to read for this user now. Callers read only `accounts`."""
    workspace = readable_workspace(db, actor, workspace_id)
    live = {scope.channel_id: scope for scope in scoped_channels(db, workspace_id)}
    excluded: list[Exclusion] = []
    requested_rooms: dict[int, list[int]] = {}
    membership: Membership = "static"
    if isinstance(selection, RuleSelection):
        membership = selection.membership
        matching, excluded = rule_matches(db, actor, workspace_id, selection)
        if selection.pinned is None:
            wanted = matching
        else:
            pinned_ids = list(dict.fromkeys(selection.pinned))
            excluded.extend(Exclusion("not_found", channel_id) for channel_id in pinned_ids
                            if not fits_rule(db, workspace_id, selection, channel_id))
            wanted = [channel_id for channel_id in pinned_ids if fits_rule(db, workspace_id, selection, channel_id)]
    elif isinstance(selection, AccountSelection):
        wanted = list(dict.fromkeys(selection.channel_ids))
    else:
        for ref in selection.rooms:
            requested_rooms.setdefault(ref.channel_id, []).append(ref.room_id)
        wanted = list(requested_rooms)

    accounts: list[ReadableAccount] = []
    for channel_id in wanted:
        result = classify(db, actor, workspace, live, channel_id)
        if isinstance(result, Exclusion):
            excluded.append(result)
            continue
        if channel_id in requested_rooms:
            ids = list(dict.fromkeys(requested_rooms[channel_id]))
            names = room_names(db, result.scope, ids)
            excluded.extend(Exclusion("room_not_found", channel_id, result.scope.channel_type, result.name, room)
                            for room in ids if room not in names)
            if not names:
                continue
            result = ReadableAccount(result.scope, result.name, tuple(Room(room, names[room]) for room in ids if room in names))
        accounts.append(result)

    draft_pin = isinstance(selection, RuleSelection) and membership == "static" and selection.pinned is None
    pinned = (tuple(account.scope.channel_id for account in accounts) if draft_pin
              else tuple(wanted) if isinstance(selection, RuleSelection) and selection.pinned is not None else None)
    return Resolution(workspace_id, membership, tuple(accounts), tuple(excluded), pinned)


def account_counts(db: Session, account: ReadableAccount) -> dict:
    """Stored messages and rooms the adapter would read, from the same source rows the ledger projects."""
    adapter = ADAPTERS[account.scope.channel_type]
    rows = adapter.rows(account.scope).subquery()
    room = rows.c[adapter.room]
    query = select(func.count(func.distinct(rows.c.id)), func.count(func.distinct(room)))
    if account.rooms is not None:
        query = query.where(room.in_([item.id for item in account.rooms]))
    messages, rooms = db.execute(query).one()
    return {"messages": messages, "rooms": rooms}


def preview(db: Session, resolution: Resolution) -> dict:
    accounts = []
    for account in resolution.accounts:
        accounts.append({
            "channel_id": account.scope.channel_id, "channel_type": account.scope.channel_type, "name": account.name,
            **account_counts(db, account),
            "selected_rooms": None if account.rooms is None else [{"id": room.id, "name": room.name} for room in account.rooms],
        })
    return {
        "workspace_id": resolution.workspace_id, "membership": resolution.membership,
        "pinned": list(resolution.pinned) if resolution.pinned is not None else None,
        "complete": resolution.complete, "accounts": accounts,
        "excluded": [{"channel_id": item.channel_id, "channel_type": item.channel_type, "name": item.name,
                      "room_id": item.room_id, "reason": item.reason} for item in resolution.excluded],
        "totals": {"accounts": len(accounts), **{key: sum(item[key] for item in accounts) for key in ("rooms", "messages")}},
    }


class PreviewRequest(StrictModel):
    selection: Selection


@router.post("/preview")
def preview_selection(workspace_id: int, body: PreviewRequest, response: Response, user: str = Depends(get_current_user)):
    """Read-only: exactly the accounts and rooms a workflow or report with this selection would read now."""
    response.headers["Cache-Control"] = "private, no-store"
    with get_db() as db:
        actor = principal(db, user)
        return preview(db, resolve(db, actor, workspace_id, body.selection))


def readable_accounts(db: Session, actor: Admin, workspace: Workspace) -> list[ReadableAccount]:
    """The accounts an `accounts` selection would read for this user now, without any exclusion."""
    live = {scope.channel_id: scope for scope in scoped_channels(db, workspace.id)}
    found = [result for result in (classify(db, actor, workspace, live, channel_id) for channel_id in live)
             if isinstance(result, ReadableAccount)]
    return sorted(found, key=lambda account: (account.name, account.scope.channel_id))


@router.get("/options")
def selection_options(workspace_id: int, response: Response, user: str = Depends(get_current_user)):
    """What a Source picker may offer: only accounts this user reads now, and the WhatsApp Business accounts that
    group at least one of them, so the picker never names an account or group the user cannot read."""
    response.headers["Cache-Control"] = "private, no-store"
    with get_db() as db:
        actor = principal(db, user)
        accounts = readable_accounts(db, actor, readable_workspace(db, actor, workspace_id))
        numbers = {number.channel_id: number.account_id for number in db.scalars(select(WhatsAppNumber).where(
            WhatsAppNumber.channel_id.in_([account.scope.channel_id for account in accounts])))}
        groups = db.scalars(select(WhatsAppAccount).where(
            WhatsAppAccount.id.in_(set(numbers.values())), WhatsAppAccount.workspace_id == workspace_id,
            WhatsAppAccount.deleted_at.is_(None)).order_by(WhatsAppAccount.name, WhatsAppAccount.id)).all()
        listed = {group.id for group in groups}
        return {
            "accounts": [{"channel_id": account.scope.channel_id, "channel_type": account.scope.channel_type,
                          "name": account.name,
                          "group_id": group if (group := numbers.get(account.scope.channel_id)) in listed else None}
                         for account in accounts],
            "groups": [{"id": group.id, "name": group.name} for group in groups],
        }


@router.get("/accounts/{channel_id}/rooms")
def selection_rooms(workspace_id: int, channel_id: int, response: Response, after: int = Query(0, ge=0),
                    user: str = Depends(get_current_user)):
    """Rooms of one readable account, by id, for a `rooms` selection. The ids are the ones RoomRef names."""
    response.headers["Cache-Control"] = "private, no-store"
    with get_db() as db:
        actor = principal(db, user)
        workspace = readable_workspace(db, actor, workspace_id)
        live = {scope.channel_id: scope for scope in scoped_channels(db, workspace_id)}
        account = classify(db, actor, workspace, live, channel_id)
        if not isinstance(account, ReadableAccount):
            raise HTTPException(404, "Source account not found")
        scope = account.scope
        if scope.channel_type == "line":
            query = select(HubLineThread.id, HubLineThread.display_name, HubLineThread.kind).where(
                HubLineThread.channel_id == channel_id, HubLineThread.id > after).order_by(HubLineThread.id)
        elif scope.channel_type == "whatsapp":
            query = select(WhatsAppThread.id, WhatsAppThread.display_name, null()).where(
                WhatsAppThread.channel_id == channel_id, WhatsAppThread.id > after).order_by(WhatsAppThread.id)
        else:
            query = select(Conversation.id, null(), null()).where(
                Conversation.api_key_id == scope.api_key_id, Conversation.team_agent_id == scope.team_id,
                Conversation.channel_type == "web_widget", Conversation.id > after).order_by(Conversation.id)
        rows = db.execute(query.limit(101)).all()
        return {"items": [{"id": row[0], "name": row[1], "kind": row[2]} for row in rows[:100]],
                "next_after": rows[99][0] if len(rows) > 100 else None}
