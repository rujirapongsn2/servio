"""Shared incident inbox. The source channel remains the authority for sending."""
from datetime import datetime
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, func

from app import convoflow as flow, convoflow_incidents as hub
from app.auth import get_current_user
from app.convohub_registry import HubChannel, Workspace, WorkspaceAccess, WorkspaceChannel, principal
from app.convoflow_sources import Part, reader
from app.omnichannel_ledger import scoped_channels
from app.orm_models import Admin, ApiKey, Conversation, TeamUserMembership

router = APIRouter(prefix="/convoflow", dependencies=[Depends(flow.private_response)])
BASE = "/workspaces/{workspace_id}/incidents/{channel_id}"


def access(db, user, workspace, channel):
    actor = principal(db, user)
    scope = next((s for s in scoped_channels(db, workspace) if s.channel_id == channel), None)
    roles = hub.staff(db, workspace, channel) if scope else {}
    if actor.id not in roles:
        raise HTTPException(404, "Channel not found")
    return actor, scope, roles


@router.get("/incident-channels")
def channels(workspace_id: int | None = None, user: str = Depends(get_current_user)):
    with flow.get_db() as db:
        actor = principal(db, user)
        case = hub.Incident
        count = select(func.count(case.id)).where(case.channel_id == HubChannel.id,
            case.workspace_id == Workspace.id, case.active.is_(True)).scalar_subquery()
        query = (select(HubChannel, Workspace, WorkspaceAccess.role, count.label("count"))
            .join_from(HubChannel, WorkspaceChannel, WorkspaceChannel.channel_id == HubChannel.id)
            .join(Workspace, Workspace.id == WorkspaceChannel.workspace_id)
            .outerjoin(WorkspaceAccess, (WorkspaceAccess.channel_id == HubChannel.id) &
                       (WorkspaceAccess.user_id == actor.id))
            .where((Workspace.owner_id == actor.id) | WorkspaceAccess.role.in_(("manager","operator")))
            .order_by(Workspace.id, HubChannel.id))
        scopes = {(s.workspace_id,s.channel_id):s for s in scoped_channels(db, workspace_id)}
        if workspace_id is not None:
            query = query.where(Workspace.id == workspace_id)
        return [dict(workspace=ws.id, workspace_name=ws.name, id=channel.id, name=channel.name, count=total,
                     kind=scopes[ws.id,channel.id].channel_type, role="owner" if ws.owner_id == actor.id else role)
                for channel,ws,role,total in db.execute(query) if (ws.id, channel.id) in scopes]


@router.put(BASE + "/rule")
def configure(workspace_id: int, channel_id: int, body: hub.Rule, user: str = Depends(flow.require_editor)):
    with flow.get_db() as db:
        actor, scope, roles = access(db, user, workspace_id, channel_id)
        flow.lock_workspace(db, workspace_id, actor.id)
        if not set(body.team) <= roles.keys():
            raise HTTPException(422, "Team members must have channel access")
        policy = db.get(hub.Policy, channel_id, with_for_update=True)
        if policy and policy.workspace_id != workspace_id:
            raise HTTPException(409, "Reconcile the previous workspace before enabling")
        if body.revision != (policy.config["revision"] if policy else 0):
            raise HTTPException(409, "Rule changed. Refresh first.")
        if not policy:
            policy = hub.Policy(workspace_id=workspace_id, channel_id=channel_id)
            db.add(policy)
        body.revision += 1
        policy.enabled, policy.config = body.enabled, body.model_dump(mode="json")
        policy.actor_id, policy.updated_at = actor.id, flow.now_utc()
        return body


@router.get(BASE)
def inbox(workspace_id: int, channel_id: int, before: int | None = Query(None, gt=0),
          closed: bool = False, user: str = Depends(get_current_user)):
    with flow.get_db() as db:
        actor, scope, roles = access(db, user, workspace_id, channel_id)
        policy = db.get(hub.Policy, channel_id)
        if policy and policy.workspace_id != workspace_id:
            policy = None
        case = hub.Incident
        query = select(case).where(case.workspace_id == workspace_id, case.channel_id == channel_id,
                                   case.active.is_(None if closed else True))
        if before:
            query = query.where(case.id < before)
        page = list(db.scalars(query.order_by(case.id.desc()).limit(21)))
        history = {}
        if page:
            entry = hub.Entry
            recent = (select(entry.id, func.row_number().over(partition_by=entry.incident_id,
                        order_by=entry.id.desc()).label("rank"))
                      .where(entry.incident_id.in_([c.id for c in page[:20]])).subquery())
            for row in db.scalars(select(entry).join(recent, recent.c.id == entry.id)
                                  .where(recent.c.rank <= 30).order_by(entry.id.desc())):
                events = history.setdefault(row.incident_id, [])
                if len(events) < 30:
                    events.append(dict(action=row.action, at=row.at, actor=row.actor_id, detail=row.detail,
                                       target=row.target, failed=row.failed, mine=actor.id in (row.recipients or [])))
        eligible = hub.operators(db, scope)
        items = []
        for item in page[:20]:
            link = reader(db, scope.channel_type).href(Part.of(scope, None), item.room, item.source_id)
            revoked = item.owner_id and item.owner_id not in roles
            items.append(dict(id=item.id, room=item.room, timezone=item.config["timezone"], priority=item.priority, status="revoked" if revoked else item.status,
                opened_at=item.opened_at, due_at=item.due_at, acknowledged_at=item.acknowledged_at,
                first_reply_at=item.first_reply_at, awaiting_since=item.awaiting_since, paused_at=item.paused_at,
                owner=None if revoked else item.owner_id, assigned=None if revoked else item.assigned_to, revision=item.revision, kinds=item.kinds,
                level=item.escalation_level, history=history.get(item.id, []), href=link,
                resolved_at=item.resolved_at, reason=item.reason, timers=item.timers))
        failed = list(db.scalars(select(hub.Signal.id).where(hub.Signal.channel_id == channel_id,
            hub.Signal.workspace_id == workspace_id, hub.Signal.state == "failed").limit(50)))
        return dict(items=items, before=page[19].id if len(page)>20 else None, failed=failed,
                    me=actor.id, enabled=bool(policy and policy.enabled),
                    staff=[dict(id=a.id, name=a.username, assignable=a.id in eligible) for a in db.scalars(select(Admin).where(Admin.id.in_(roles)))],
                    rule=(policy.config if policy else hub.Rule().model_dump(mode="json"))
                         if roles[actor.id] == "owner" else None)


@router.post(BASE + "/signals/{signal_id}/retry")
def retry(workspace_id: int, channel_id: int, signal_id: int, user: str = Depends(flow.require_editor)):
    with flow.get_db() as db:
        actor, _, roles = access(db, user, workspace_id, channel_id)
        policy = db.get(hub.Policy, channel_id, with_for_update=True)
        signal = db.get(hub.Signal, signal_id, with_for_update=True)
        if not signal or signal.channel_id != channel_id or signal.workspace_id != workspace_id:
            raise HTTPException(404, "Signal not found")
        if (not policy or not policy.enabled or policy.workspace_id != workspace_id
                or roles[actor.id] != "owner" or signal.state != "failed"):
            raise HTTPException(409, "Cannot retry")
        signal.state = "pending"
        return {"state":"pending"}


class Report(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["ai_failed", "ai_uncertain", "complaint", "negative", "human_requested"]
    room: int = Field(gt=0)
    message: int = Field(gt=0)


@router.post(BASE + "/signals")
def report(workspace_id: int, channel_id: int, body: Report, user: str = Depends(get_current_user)):
    with flow.get_db() as db:
        actor, scope, roles = access(db, user, workspace_id, channel_id)
        policy = db.get(hub.Policy, channel_id, with_for_update=True)
        if not policy or not policy.enabled or policy.workspace_id != workspace_id:
            raise HTTPException(409, "Rule disabled")
        if not hub.source_message(db, scope, body.message, body.room):
            raise HTTPException(404, "Message not found")
        key = f"report-{body.kind}-{body.message}"
        signal = db.scalar(select(hub.Signal).where(hub.Signal.channel_id == channel_id,
                           hub.Signal.workspace_id == workspace_id, hub.Signal.key == key))
        if not signal:
            signal = hub.Signal(workspace_id=workspace_id, channel_id=channel_id, room=body.room, key=key,
                                kind=body.kind, source_id=body.message, at=flow.now_utc())
            db.add(signal)
            db.flush()
        return {"id":signal.id, "state":signal.state}


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    action: Literal["assign", "claim", "transfer", "return_ai", "approval", "approve", "follow_up",
                    "pause", "resume", "close"]
    revision: int = Field(ge=1)
    target: int | None = Field(None, gt=0)
    reason: str = Field("", max_length=500)
    minutes: hub.Minute = 30


def change_room(db, scope, case, user, target, ai=False):
    """Lock using the same order and generation checks as the native inbox."""
    operator_id = principal(db, user).id
    if scope.channel_type == "line":
        from app import convohub_registry_line as line
        line.receive_access(db, scope.channel_id, user, lock=True, write=True)
        thread = line.require_thread(db, scope.channel_id, case.room)
        line.require_idle_delivery(db, case.room)
        if ai and not line.active_binding(db, scope.channel_id):
            raise HTTPException(409, "Connect a LINE agent first")
        override = db.get(line.HubLineMode, case.room)
        if not override:
            override = line.HubLineMode(thread_id=case.room)
            db.add(override)
    elif scope.channel_type == "whatsapp":
        from app import convohub_whatsapp_inbox as wa
        _, thread = wa.operating(db, scope.workspace_id, case.room, user)
        if thread.channel_id != scope.channel_id:
            raise HTTPException(404, "Wrong number")
        if ai and not wa.active_agent(db, scope.channel_id):
            raise HTTPException(409, "Connect a WhatsApp agent first")
        override = thread
    else:
        from app import convohub_inbox as web
        conversation = db.get(Conversation, case.room)
        if not conversation or (conversation.api_key_id, conversation.team_agent_id) != (scope.api_key_id, scope.team_id):
            raise HTTPException(404, "Conversation not found")
        live = web.live_chat(conversation)
        if not live or live.reply_busy or live.pending_operator:
            raise HTTPException(409, "Web Chat offline or busy")
        if live.operator_username not in (None, user) and db.scalar(select(Admin.id).where(
                Admin.username == live.operator_username)) in hub.operators(db, scope):
            raise HTTPException(409, "Web Chat offline or busy")
        key = db.get(ApiKey, scope.api_key_id)
        if not key or not key.is_active or key.team_agent_id != scope.team_id or (key.expires_at and key.expires_at <= flow.now_utc()):
            raise HTTPException(409, "Inactive source")
        actor = principal(db, user)
        for uid in {actor.id, target} - {None}:
            member = db.get(TeamUserMembership, (uid, scope.team_id))
            if not db.get(Admin, uid).is_super_admin and (not member or member.role not in ("owner","admin","operator")):
                raise HTTPException(403, "Web Chat operator access required")
        # Executed synchronously after commit on the session's event loop.
        name = db.get(Admin, target).username if target else None
        db.add(hub.Signal(workspace_id=case.workspace_id, channel_id=case.channel_id, room=case.room,
            key="web-mode-"+uuid4().hex, kind="takeover" if target else "released",
            source_id=target or 0, at=flow.now_utc()))
        return lambda: web.session_manager.set_mode(live.session_id, "AI" if ai else "MANUAL", operator=name, record_incident=False)
    if thread.operator_id not in (None, operator_id) and thread.operator_id in hub.staff(db, scope.workspace_id, scope.channel_id):
        raise HTTPException(409, "Another operator owns this conversation")
    thread.operator_id = target
    override.mode, override.generation = ("AI" if ai else "MANUAL"), str(uuid4())


@router.post(BASE + "/{incident_id}")
async def act(workspace_id: int, channel_id: int, incident_id: int, body: Action,
              user: str = Depends(get_current_user)):
    update_live = None
    with flow.get_db() as db:
        actor, scope, roles = access(db, user, workspace_id, channel_id)
        policy = db.get(hub.Policy, channel_id, with_for_update=True)
        case = db.get(hub.Incident, incident_id, with_for_update=True)
        if not policy or not case or case.workspace_id != workspace_id or case.channel_id != channel_id:
            raise HTTPException(404, "Incident not found")
        if not case.active or body.revision != case.revision:
            raise HTTPException(409, "Incident changed. Refresh first.")
        action, target, now = body.action, body.target, flow.now_utc()
        rule = hub.Rule.model_validate(case.config)
        supervisor = roles[actor.id] in ("owner", "manager")
        if target and target not in hub.operators(db, scope):
            raise HTTPException(422, "Recipient cannot operate this channel")
        if action in ("assign","approve") and not supervisor:
            raise HTTPException(403, "Manager required")
        if case.owner_id and case.owner_id not in roles and supervisor and action == "claim":
            hub.release(db, case, now, "revoked")
        if case.owner_id not in (None, actor.id) and action != "approve":
            raise HTTPException(409, "Another operator owns this incident")
        if action == "claim":
            if case.owner_id or case.assigned_to not in (None, actor.id):
                raise HTTPException(409, "Already assigned")
            if rule.team and actor.id not in rule.team and not supervisor and case.assigned_to != actor.id:
                raise HTTPException(403, "Not in the assigned team")
            update_live = change_room(db, scope, case, user, actor.id)
            hub.acknowledge(db, case, now, actor.id)
        elif action == "assign":
            if case.owner_id:
                raise HTTPException(409, "Use transfer")
            case.assigned_to = target
            if case.status not in ("approval", "approved"):
                case.status = "assigned" if target else "unassigned"
            entry = hub.log(db, case, now, "assigned", actor.id, body.reason)
            entry.recipients = [target] if target else rule.team
        elif action == "transfer":
            if case.owner_id != actor.id or not target or target == actor.id:
                raise HTTPException(409, "Choose a different operator after claiming")
            update_live = change_room(db, scope, case, user, target)
            case.owner_id = case.assigned_to = target
            hub.log(db, case, now, action, actor.id, body.reason).recipients = [target]
        elif action in ("close", "return_ai"):
            if db.scalar(select(hub.Signal.id).where(hub.Signal.workspace_id == workspace_id,
                    hub.Signal.channel_id == channel_id, hub.Signal.room == case.room,
                    hub.Signal.state == "pending", hub.Signal.kind.not_in(hub.MODE_EVENTS)).limit(1)):
                raise HTTPException(409, "Waiting for incoming events. Refresh first.")
            if not body.reason or (not case.owner_id and not supervisor):
                raise HTTPException(422, "Claim the incident and give a reason")
            if action == "return_ai" or case.owner_id:
                # A disconnected Web Chat has no live sender to release.
                if scope.channel_type == "web_chat" and action == "close":
                    from app.convohub_inbox import live_chat
                    record = db.get(Conversation, case.room)
                    if record and live_chat(record):
                        update_live = change_room(db, scope, case, user, None)
                else:
                    update_live = change_room(db, scope, case, user, None, ai=action == "return_ai")
            if action == "return_ai":
                hub.log(db, case, now, action, actor.id, body.reason)
            hub.finish(db, case, now, actor.id, body.reason)
        else:
            if case.owner_id != actor.id and not supervisor:
                raise HTTPException(403, "Claim this incident first")
            if action == "approval":
                if case.status == "approval" or not body.reason:
                    raise HTTPException(422, "Give a reason for a new approval")
                case.status = "approval"
                hub.notify(db, case, now, "approval_requested", "manager", exclude=actor.id)
            elif action == "approve":
                if case.status != "approval":
                    raise HTTPException(409, "No pending approval")
                requester = db.scalar(select(hub.Entry.actor_id).where(hub.Entry.incident_id == case.id,
                    hub.Entry.action == "approval").order_by(hub.Entry.id.desc()).limit(1))
                if requester == actor.id:
                    raise HTTPException(409, "Another manager must approve this request")
                case.status = "approved"
            elif action == "follow_up":
                hub.schedule_after(case, rule, "follow_up", now, body.minutes)
            elif action == "pause":
                if case.paused_at or not body.reason:
                    raise HTTPException(422, "A new pause requires a reason")
                case.paused_at, case.due_at = now, None
            elif action == "resume":
                if not case.paused_at:
                    raise HTTPException(409, "Not paused")
                paused, case.paused_at = case.paused_at, None
                for name, (iso, level) in list(case.timers.items()):
                    left = hub.working_time(rule, paused, datetime.fromisoformat(iso))
                    hub.schedule(case, name, hub.deadline(rule, now, left), level)
            hub.log(db, case, now, action, actor.id, body.reason)
        case.revision += 1
        result = {"status":case.status, "revision":case.revision}
    if update_live:
        update_live()
    return result
