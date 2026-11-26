"""Persist ConvoFlow definitions and run read-only LINE workflows."""
import asyncio
import logging
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, StringConstraints
from sqlalchemy import ForeignKey, JSON, String, and_, func, or_, select, text
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.auth import get_current_user
from app.convoflow_artifacts import ArtifactFile, ArtifactFormat, FILENAME, MAX_FILE_BYTES, MIME_TYPES, RENDERERS, make_report
from app.convoflow_action import action_integration, available_integrations, send_report, version
from app.convoflow_schedule_types import Delivery, Job, Schedule, ScheduleInput, next_occurrence
from app.convoflow_summary import SourceExcerpt, summarize
from app.convohub_registry import HubChannel, HubGrant, HubLineAccount, principal
from app.convohub_registry_line import HubLineMessage, HubLineThread, receive_access, require_thread
from app.database import is_viewer_only_user
from app.db_config import get_db
from app.intent_contract import DECISION_MAX_CONTEXT_BYTES, WORKFLOW_TOPICS
from app.intent_decision import DecisionUnavailable, classify_workflow_context
from app.orm_models import Admin, Base

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/convoflow", tags=["convoflow"])
RESULT_LIMIT = 50
DECISION_CALL_LIMIT = 12
NodeId = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Keyword = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
PositiveId = Annotated[int, Field(gt=0)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Step(StrictModel):
    id: NodeId
    x: FiniteFloat
    y: FiniteFloat


class Manual(Step):
    kind: Literal["manual"]


class Source(Step):
    kind: Literal["source"]
    channel_id: PositiveId | None = None
    thread_id: PositiveId | None = None


class Window(Step):
    kind: Literal["window"]
    days: Literal[1, 7] = 1


class Keywords(Step):
    kind: Literal["keyword"]
    words: list[Keyword] = Field(default_factory=list, max_length=10)
    match: Literal["any", "all"] = "any"


class Semantic(Step):
    kind: Literal["semantic"]
    rule: Annotated[str, StringConstraints(strip_whitespace=True, max_length=240)] = ""


class Choice(Step):
    kind: Literal["choice"]


class Condition(Step):
    kind: Literal["condition"]
    minimum: Annotated[int, Field(ge=1, le=50)] = 1


class Summary(Step):
    kind: Literal["summary"]
    language: Literal["th", "en"] = "th"
    focus: Annotated[str, StringConstraints(strip_whitespace=True, max_length=240)] = ""


class Action(Step):
    kind: Literal["action"]
    integration_id: PositiveId | None = None
    integration_version: Annotated[str, StringConstraints(max_length=48)] = ""


class Artifacts(Step):
    kind: Literal["artifacts"]
    formats: list[ArtifactFormat] = Field(default_factory=lambda: ["md"], max_length=5)


Logic = Semantic | Choice | Condition | Summary | Action | Artifacts
Node = Annotated[Manual | Source | Window | Keywords | Logic, Field(discriminator="kind")]
LOGIC_TYPES = (Semantic, Choice, Condition, Summary, Action, Artifacts)
BRANCHES = {
    "semantic": ("match", "no_match", "uncertain", "error"),
    "choice": (*WORKFLOW_TOPICS, "uncertain", "error"),
    "condition": ("true", "false"),
    "summary": ("success", "artifacts"),
    "artifacts": (),
    "action": (),
}


class Edge(StrictModel):
    source: NodeId
    target: NodeId
    branch: NodeId | None = None


class Definition(StrictModel):
    version: Literal[1] = 1
    nodes: list[Node] = Field(max_length=10)
    edges: list[Edge] = Field(max_length=9)


class Draft(StrictModel):
    name: Name
    definition: Definition


class Edit(Draft):
    revision: PositiveId


class RunRequest(StrictModel):
    revision: PositiveId


class Workflow(Base):
    __tablename__ = "convoflow_workflows"

    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey(Admin.id, ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    revision: Mapped[int] = mapped_column(default=1)
    definition: Mapped[dict] = mapped_column(JSON)


class Run(Base):
    __tablename__ = "convoflow_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    workflow_id: Mapped[int] = mapped_column(ForeignKey(Workflow.id, ondelete="CASCADE"), index=True)
    revision: Mapped[int]
    definition: Mapped[dict] = mapped_column(JSON)
    at: Mapped[datetime]
    start_at: Mapped[datetime]
    channel_id: Mapped[int]
    thread_id: Mapped[int | None]
    matched_count: Mapped[int]
    message_ids: Mapped[list[int]] = mapped_column(JSON)
    logic: Mapped[list[dict]] = mapped_column(JSON, default=list, server_default=text("'[]'"))


def require_editor(user: str = Depends(get_current_user)) -> str:
    if is_viewer_only_user(user):
        raise HTTPException(403, "Workflow editing requires write access.")
    return user


def graph_steps(definition: Definition):
    by_id = {node.id: node for node in definition.nodes}
    by_kind = {node.kind: node for node in definition.nodes}
    expected = ["manual", "source", "window"]
    if "keyword" in by_kind:
        expected.append("keyword")
    if len(by_id) != len(definition.nodes) or len(by_kind) != len(definition.nodes) or not set(expected) <= by_kind.keys():
        raise HTTPException(422, "Add one Run now, Channel Source, and Time Range node.")

    chain = [by_kind[kind].id for kind in expected]
    children: dict[tuple[str, str | None], Node] = {}
    targets = set()
    for edge in definition.edges:
        parent, child = by_id.get(edge.source), by_id.get(edge.target)
        key = edge.source, edge.branch
        if parent is None or child is None or key in children or edge.target in targets:
            raise HTTPException(422, "Each input and branch can have one connection.")
        if isinstance(parent, LOGIC_TYPES) and edge.branch not in BRANCHES[parent.kind]:
            raise HTTPException(422, "Select a valid logic branch.")
        if not isinstance(parent, LOGIC_TYPES) and edge.branch is not None:
            raise HTTPException(422, "Only logic nodes have branches.")
        children[key] = child
        targets.add(edge.target)

    for parent, child in zip(chain, chain[1:]):
        if children.get((parent, None)) != by_id[child]:
            raise HTTPException(422, "Connect Run now → Channel Source → Time Range → Keyword (optional).")
    if len(targets) != len(by_id) - 1 or chain[0] in targets:
        raise HTTPException(422, "Connect each node to the workflow.")

    visited = set(chain)
    logic_root = children.get((chain[-1], None))
    summary = by_kind.get("summary")
    allowed_action = children.get((summary.id, "success")) if summary else None
    allowed_artifacts = children.get((summary.id, "artifacts")) if summary else None

    def visit(node):
        if not isinstance(node, LOGIC_TYPES) or node.id in visited:
            raise HTTPException(422, "Connect logic nodes after the time or keyword filter. Cycles are not supported.")
        if isinstance(node, Semantic) and not node.rule:
            raise HTTPException(422, "Enter a condition for Semantic Rule.")
        if isinstance(node, Action) and (node != allowed_action or node.integration_id is None or not node.integration_version):
            raise HTTPException(422, "Connect a configured Action to LLM Summary's success output.")
        if isinstance(node, Artifacts) and (node != allowed_artifacts or not node.formats):
            raise HTTPException(422, "Connect Artifacts to the LLM Summary export output and select a format.")
        if isinstance(node, Summary) and (
            (allowed_action is not None and not isinstance(allowed_action, Action))
            or (allowed_artifacts is not None and not isinstance(allowed_artifacts, Artifacts))
        ):
            raise HTTPException(422, "Connect Summary output to its matching Action or Artifacts node.")
        visited.add(node.id)
        for branch in BRANCHES[node.kind]:
            child = children.get((node.id, branch))
            if child is not None:
                visit(child)

    if logic_root is not None:
        visit(logic_root)
    if visited != by_id.keys():
        raise HTTPException(422, "Connect all logic nodes to the workflow.")
    source = by_kind["source"]
    if source.channel_id is None:
        raise HTTPException(422, "Select a ConvoHub channel in Channel Source.")
    return source, by_kind["window"], by_kind.get("keyword"), logic_root, children


def workflow_info(row: Workflow) -> dict:
    return {"id": row.id, "name": row.name, "revision": row.revision, "definition": row.definition}


def owned(db: Session, username: str, workflow_id: int, *, lock: bool = False) -> Workflow:
    actor = principal(db, username)
    query = select(Workflow).where(Workflow.id == workflow_id, Workflow.owner_id == actor.id)
    row = db.scalar(query.with_for_update() if lock else query)
    if row is None:
        raise HTTPException(404, "Workflow not found.")
    return row


def verify_sources(db: Session, username: str, definition: Definition) -> None:
    for node in definition.nodes:
        if not isinstance(node, Source):
            continue
        if node.channel_id is None:
            if node.thread_id is not None:
                raise HTTPException(422, "Select the channel before selecting a conversation.")
            continue
        receive_access(db, node.channel_id, username)
        if node.thread_id is not None:
            require_thread(db, node.channel_id, node.thread_id)


@router.get("/sources")
def sources(user: str = Depends(get_current_user)):
    with get_db() as db:
        actor = principal(db, user)
        query = select(HubChannel.id, HubChannel.name).join(HubLineAccount).where(
            HubChannel.kind == "line", HubChannel.deleted_at.is_(None), HubLineAccount.enabled.is_(True),
        )
        if not actor.is_super_admin:
            grants = select(HubGrant.channel_id).where(HubGrant.user_id == actor.id)
            query = query.where(or_(HubChannel.owner_id == actor.id, HubChannel.id.in_(grants)))
        return [{"id": key, "name": name} for key, name in db.execute(query.order_by(HubChannel.name, HubChannel.id))]


@router.get("/sources/{channel_id}/rooms")
def rooms(channel_id: int, after: int = Query(0, ge=0), user: str = Depends(get_current_user)):
    with get_db() as db:
        receive_access(db, channel_id, user)
        records = db.scalars(select(HubLineThread).where(
            HubLineThread.channel_id == channel_id, HubLineThread.id > after,
        ).order_by(HubLineThread.id).limit(101)).all()
        return {"items": [{"id": row.id, "name": row.display_name, "kind": row.kind}
                          for row in records[:100]], "next_after": records[99].id if len(records) > 100 else None}


@router.get("/workflows")
def workflows(user: str = Depends(get_current_user)):
    with get_db() as db:
        actor = principal(db, user)
        rows = db.scalars(select(Workflow).where(Workflow.owner_id == actor.id).order_by(Workflow.id.desc()))
        return [workflow_info(row) for row in rows]


@router.post("/workflows", status_code=201)
def create(draft: Draft, user: str = Depends(require_editor)):
    with get_db() as db:
        actor = principal(db, user)
        verify_sources(db, user, draft.definition)
        row = Workflow(owner_id=actor.id, name=draft.name, definition=draft.definition.model_dump())
        db.add(row)
        db.flush()
        return workflow_info(row)


@router.put("/workflows/{workflow_id}")
def edit(workflow_id: int, draft: Edit, user: str = Depends(require_editor)):
    with get_db() as db:
        row = owned(db, user, workflow_id, lock=True)
        if row.revision != draft.revision:
            raise HTTPException(409, "Workflow changed. Reload before saving.")
        verify_sources(db, user, draft.definition)
        row.name = draft.name
        row.definition = draft.definition.model_dump()
        row.revision += 1
        if (schedule := db.get(Schedule, row.id)) and schedule.enabled:
            schedule.enabled = False
            schedule.paused_by_edit = True
            schedule.next_at = None
        return workflow_info(row)


@router.delete("/workflows/{workflow_id}", status_code=204)
def delete_workflow(workflow_id: int, revision: Annotated[int, Query(gt=0)], user: str = Depends(require_editor)):
    with get_db() as db:
        row = owned(db, user, workflow_id, lock=True)
        if row.revision != revision:
            raise HTTPException(409, "Workflow changed. Reload before deleting.")
        running = db.scalar(select(Job.id).where(Job.workflow_id == row.id, Job.status == "running").limit(1))
        delivery = db.scalar(select(Delivery.run_id).join(Run, Run.id == Delivery.run_id).where(
            Run.workflow_id == row.id, Delivery.status == "sending",
            Delivery.started_at >= now_utc() - timedelta(minutes=2),
        ).limit(1))
        if running is not None or delivery is not None:
            raise HTTPException(409, "The workflow is running or sending a report. Try again after it finishes.")
        db.delete(row)
    return Response(status_code=204)


def visible_messages(channel_id: int, thread_id: int | None):
    query = select(HubLineMessage.id).join(HubLineThread).where(
        HubLineThread.channel_id == channel_id,
        or_(
            and_(HubLineMessage.role == "user", HubLineMessage.status == "received"),
            and_(HubLineMessage.role == "assistant", HubLineMessage.status == "accepted"),
        ),
    )
    if thread_id is not None:
        query = query.where(HubLineThread.id == thread_id)
    return query


def read_matches(db: Session, source: Source, start: datetime, end: datetime, keyword: Keywords | None):
    query = visible_messages(source.channel_id, source.thread_id).where(
        HubLineMessage.at >= start, HubLineMessage.at < end,
    )
    if keyword and keyword.words:
        matches = [func.lower(HubLineMessage.text).contains(word.lower(), autoescape=True) for word in keyword.words]
        query = query.where(and_(*matches) if keyword.match == "all" else or_(*matches))
    records = db.execute(query.add_columns(func.count().over()).order_by(
        HubLineMessage.at.desc(), HubLineMessage.id.desc(),
    ).limit(RESULT_LIMIT)).all()
    return (records[0][1] if records else 0), [record[0] for record in records]


def decision_context(messages: list[HubLineMessage]) -> str:
    context = []
    remaining = DECISION_MAX_CONTEXT_BYTES
    customer_text = False
    for message in messages:
        body = message.text.strip()
        if not body:
            continue
        prefix = "ลูกค้า: " if message.role == "user" else "ผู้ช่วย: "
        line = (prefix + body).encode("utf-8")[:remaining - 1].decode("utf-8", errors="ignore")
        if len(line) <= len(prefix):
            break
        context.append(line)
        customer_text |= message.role == "user"
        remaining -= len(line.encode("utf-8")) + 1
        if remaining <= 1 or len(context) == 6:
            break
    return "\n".join(reversed(context)) if customer_text else ""


async def execute_logic(root, children, rooms, excerpts: list[SourceExcerpt], workflow_name):
    trace = []
    deadline = asyncio.get_running_loop().time() + 18
    decisions = 0

    async def classify(context, rule):
        nonlocal decisions
        if not context:
            return "uncertain"
        budget = deadline - asyncio.get_running_loop().time()
        if decisions >= DECISION_CALL_LIMIT or budget <= 0:
            return "error"
        decisions += 1
        try:
            async with asyncio.timeout(budget):
                return await classify_workflow_context(context, rule) or "uncertain"
        except (DecisionUnavailable, TimeoutError):
            return "error"

    async def visit(node, selected, *, skipped=False):
        if isinstance(node, Summary):
            entry = {"node_id": node.id, "kind": node.kind, "input_count": len(selected), "skipped": skipped, "branches": []}
            if not skipped:
                selected_ids = {key for room in selected for key in rooms[room][0]}
                entry["summary"] = await summarize(
                    [item for item in excerpts if item["id"] in selected_ids], language=node.language, focus=node.focus,
                )
            trace.append(entry)
            report = entry.get("summary")
            files = children.get((node.id, "artifacts"))
            if isinstance(files, Artifacts):
                file_entry = {"node_id": files.id, "kind": "artifacts", "input_count": len(selected),
                              "skipped": not report or report["status"] != "ready", "branches": []}
                if not file_entry["skipped"]:
                    file_entry["artifacts"] = {"input_ids": report["input_ids"], "formats": files.formats}
                trace.append(file_entry)
            action = children.get((node.id, "success"))
            if action is not None:
                action_entry = {"node_id": action.id, "kind": "action", "input_count": len(selected),
                                "skipped": not report or report["status"] != "ready", "branches": []}
                if not action_entry["skipped"]:
                    action_entry["action"] = {"status": "preview", "arguments": {
                        "workflow_name": workflow_name, "message_count": len(report["input_ids"]),
                        "report": "\n".join(point["text"] for point in report["points"]),
                    }, "input_ids": report["input_ids"]}
                trace.append(action_entry)
            return

        branches = {branch: [] for branch in BRANCHES[node.kind]}
        taken = None
        if not skipped:
            if isinstance(node, Condition):
                taken = "true" if sum(len(rooms[key][0]) for key in selected) >= node.minimum else "false"
                branches[taken] = selected
            else:
                for key in selected:
                    rule = node.rule if isinstance(node, Semantic) else None
                    outcome = await classify(rooms[key][1], rule)
                    branches[outcome if outcome in branches else "error"].append(key)
        trace.append({
            "node_id": node.id, "kind": node.kind, "input_count": len(selected), "skipped": skipped,
            "branches": [{"key": branch, "selected": branch == taken or bool(keys),
                          "room_count": len(keys), "message_ids": [key for room in keys for key in rooms[room][0]]}
                         for branch, keys in branches.items()],
        })
        for branch, keys in branches.items():
            child = children.get((node.id, branch))
            if child is not None:
                await visit(child, keys, skipped=skipped or (branch != taken and not keys))

    await visit(root, list(rooms))
    return trace


def utc_string(value: datetime) -> str:
    return value.replace(tzinfo=timezone.utc).isoformat()


def build_artifacts(trace: list[dict], definition: Definition, name: str, at: datetime) -> dict[str, bytes]:
    entry = next((node.get("artifacts") for node in trace if node.get("artifacts")), None)
    if entry is None:
        return {}
    summary = next(node for node in definition.nodes if isinstance(node, Summary))
    points = next(node["summary"]["points"] for node in trace if "summary" in node)
    report = make_report(name, at, summary.language, points)
    files = {}
    errors = []
    for fmt in dict.fromkeys(entry.pop("formats")):
        try:
            content = RENDERERS[fmt](report)
            if not content or len(content) > MAX_FILE_BYTES:
                errors.append(fmt)
                continue
            files[fmt] = content
        except Exception as error:
            logger.warning("ConvoFlow artifact renderer %s failed: %s", fmt, type(error).__name__)
            errors.append(fmt)
    entry["files"] = [{"format": fmt, "size": len(content)} for fmt, content in files.items()]
    entry["failed"] = errors
    return files


def artifact_result(row: Run, visible_ids: set[int]) -> dict | None:
    result = next((node.get("artifacts") for node in row.logic if node.get("artifacts")), None)
    if result is None:
        return None
    if not set(result["input_ids"]) <= visible_ids:
        return {"status": "source_unavailable", "files": [], "failed": []}
    return {
        "status": "partial" if result["failed"] else "ready",
        "files": result["files"],
        "failed": result["failed"],
    }


def visible_node_results(row: Run, visible_ids: set[int], delivery_status: str | None):
    results = []
    for node in row.logic:
        public = {**node, "branches": [
            {**branch, "message_ids": [key for key in branch["message_ids"] if key in visible_ids]}
            for branch in node["branches"]
        ]}
        if summary := node.get("summary"):
            # A removed input could have contributed to uncited details in the prose.
            # Suppress the whole report rather than exposing any of that input.
            if not set(summary["input_ids"]) <= visible_ids:
                public["summary"] = {"status": "source_unavailable", "points": [], "limited": summary["limited"]}
            else:
                public["summary"] = {key: value for key, value in summary.items() if key != "input_ids"}
        if action := node.get("action"):
            if set(action["input_ids"]) <= visible_ids:
                public["action"] = {"status": delivery_status or "preview", "arguments": action["arguments"]}
            else:
                public["action"] = {"status": "source_unavailable"}
        if "artifacts" in node:
            public["artifacts"] = artifact_result(row, visible_ids)
        results.append(public)
    return results


def run_info(db: Session, user: str, row: Run) -> dict:
    _, channel, _ = receive_access(db, row.channel_id, user)
    if row.thread_id is not None:
        require_thread(db, row.channel_id, row.thread_id)
    query = visible_messages(row.channel_id, row.thread_id).where(
        HubLineMessage.id.in_(row.message_ids),
    ).add_columns(HubLineMessage.text, HubLineMessage.at, HubLineThread.id, HubLineThread.display_name, HubLineThread.kind)
    messages = {record[0]: record for record in db.execute(query)}
    receipt = db.get(Delivery, row.id)
    receipt_status = current_delivery_status(receipt) if receipt else None
    return {
        "id": row.id, "revision": row.revision, "at": utc_string(row.at), "start_at": utc_string(row.start_at),
        "matched_count": row.matched_count, "channel": channel.name,
        "logic": visible_node_results(row, set(messages), receipt_status),
        "messages": [{"id": key, "text": text[:600], "at": utc_string(at),
                      "room": name, "kind": kind,
                      "href": f"/admin/convohub?line_channel_id={channel.id}&thread_id={thread_id}&message_id={key}"}
                     for key in row.message_ids if key in messages
                     for _, text, at, thread_id, name, kind in (messages[key],)],
    }


def now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@router.post("/workflows/{workflow_id}/runs", status_code=201)
def run(workflow_id: int, request: RunRequest, user: str = Depends(require_editor)):
    return build_run(workflow_id, request.revision, user, now_utc())


def build_run(workflow_id: int, expected_revision: int, user: str, now: datetime):
    with get_db() as db:
        workflow = owned(db, user, workflow_id)
        if workflow.revision != expected_revision:
            raise HTTPException(409, "Workflow changed. Reload before running.")
        definition = Definition.model_validate(workflow.definition)
        source, window, keyword, logic_root, connections = graph_steps(definition)
        assert source.channel_id is not None
        verify_sources(db, user, definition)
        for node in definition.nodes:
            if isinstance(node, Action):
                action_integration(db, user, node.integration_id, node.integration_version)
        start = now - timedelta(days=window.days)
        count, ids = read_matches(db, source, start, now, keyword)
        workflow_key, revision, snapshot, name = workflow.id, workflow.revision, workflow.definition, workflow.name
        room_inputs = {}
        excerpts: list[SourceExcerpt] = []
        if logic_root is not None:
            if count > RESULT_LIMIT:
                raise HTTPException(422, "Logic supports up to 50 matched messages. Narrow the room, date range, or keywords.")
            allowed = visible_messages(source.channel_id, source.thread_id).where(HubLineMessage.id.in_(ids))
            selected = db.scalars(select(HubLineMessage).where(HubLineMessage.id.in_(allowed))
                                  .order_by(HubLineMessage.at.desc(), HubLineMessage.id.desc())).all()
            by_room = defaultdict(list)
            has_summary = any(isinstance(node, Summary) for node in definition.nodes)
            for message in selected:
                by_room[message.thread_id].append(message)
                if has_summary:
                    excerpts.append({"id": message.id, "role": message.role, "text": message.text})
            room_inputs = {key: ([message.id for message in messages], decision_context(messages))
                           for key, messages in by_room.items()}

    trace = asyncio.run(execute_logic(logic_root, connections, room_inputs, excerpts, name)) if logic_root is not None else []
    files = build_artifacts(trace, definition, name, now)
    with get_db() as db:
        owned(db, user, workflow_id, lock=True)
        verify_sources(db, user, definition)
        row = Run(workflow_id=workflow_key, revision=revision, definition=snapshot,
                  at=now, start_at=start, channel_id=source.channel_id, thread_id=source.thread_id,
                  matched_count=count, message_ids=ids, logic=trace)
        db.add(row)
        db.flush()
        db.add_all(ArtifactFile(run_id=row.id, format=fmt, content=content) for fmt, content in files.items())
        return run_info(db, user, row)


@router.get("/workflows/{workflow_id}/runs/latest")
def latest_run(workflow_id: int, user: str = Depends(get_current_user)):
    with get_db() as db:
        workflow = owned(db, user, workflow_id)
        row = db.scalar(select(Run).where(Run.workflow_id == workflow.id).order_by(Run.id.desc()).limit(1))
        return run_info(db, user, row) if row else None


@router.get("/integrations")
def integrations(user: str = Depends(require_editor)):
    with get_db() as db:
        principal(db, user)
        return [{"id": tool.id, "name": tool.name, "version": version(tool)} for tool in available_integrations(db, user)]


def schedule_info(schedule: Schedule | None, job: Job | None):
    config = None
    if schedule is not None:
        config = {name: getattr(schedule, name) for name in ScheduleInput.model_fields}
        config["paused_by_edit"] = schedule.paused_by_edit
        config["next_at"] = utc_string(schedule.next_at) if schedule.next_at else None
    return {"config": config, "last": {
        "status": job.status, "at": utc_string(job.due_at), "run_id": job.run_id,
    } if job else None}


@router.get("/workflows/{workflow_id}/schedule")
def read_schedule(workflow_id: int, user: str = Depends(get_current_user)):
    with get_db() as db:
        owned(db, user, workflow_id)
        last = db.scalar(select(Job).where(Job.workflow_id == workflow_id).order_by(Job.id.desc()).limit(1))
        return schedule_info(db.get(Schedule, workflow_id), last)


@router.put("/workflows/{workflow_id}/schedule")
def save_schedule(workflow_id: int, request: ScheduleInput, user: str = Depends(require_editor)):
    with get_db() as db:
        workflow = owned(db, user, workflow_id, lock=True)
        if workflow.revision != request.revision:
            raise HTTPException(409, "Workflow changed. Reload before scheduling.")
        if request.enabled:
            definition = Definition.model_validate(workflow.definition)
            graph_steps(definition)
            verify_sources(db, user, definition)
            action = next((node for node in definition.nodes if isinstance(node, Action)), None)
            if request.deliver and action is None:
                raise HTTPException(422, "Schedule delivery requires an Action node.")
            if action is not None:
                action_integration(db, user, action.integration_id, action.integration_version)
        schedule = db.get(Schedule, workflow_id, with_for_update=True)
        if schedule is None:
            schedule = Schedule(workflow_id=workflow_id)
            db.add(schedule)
        for key, value in request.model_dump().items():
            setattr(schedule, key, value)
        schedule.paused_by_edit = False
        schedule.generation = uuid4().hex
        schedule.next_at = next_occurrence(request, now_utc()) if request.enabled else None
        last = db.scalar(select(Job).where(Job.workflow_id == workflow_id).order_by(Job.id.desc()).limit(1))
        return schedule_info(schedule, last)


def current_delivery_status(row: Delivery):
    if row.status == "sending" and row.started_at < now_utc() - timedelta(minutes=2):
        return "unconfirmed"
    return row.status


@router.post("/workflows/{workflow_id}/runs/{run_id}/deliver")
def deliver(workflow_id: int, run_id: int, user: str = Depends(require_editor)):
    return deliver_run(workflow_id, run_id, user)


def deliver_run(workflow_id: int, run_id: int, user: str, *, schedule_generation: str | None = None):
    with get_db() as db:
        workflow = owned(db, user, workflow_id, lock=True)
        row = db.scalar(select(Run).where(Run.id == run_id, Run.workflow_id == workflow_id).with_for_update())
        if row is None:
            raise HTTPException(404, "Run not found.")
        if row.revision != workflow.revision:
            raise HTTPException(409, "Workflow changed. Run a new preview before sending.")
        if schedule_generation is not None:
            schedule = db.get(Schedule, workflow_id)
            if (not schedule or not schedule.enabled or not schedule.deliver
                    or schedule.revision != row.revision or schedule.generation != schedule_generation):
                raise HTTPException(409, "Scheduled delivery is disabled.")
        definition = Definition.model_validate(row.definition)
        verify_sources(db, user, definition)
        action = next((node for node in definition.nodes if isinstance(node, Action)), None)
        preview = next((node["action"] for node in row.logic if "action" in node), None)
        if action is None or preview is None:
            raise HTTPException(422, "This run has no report to send.")
        tool = action_integration(db, user, action.integration_id, action.integration_version)
        visible = set(db.scalars(visible_messages(row.channel_id, row.thread_id).where(
            HubLineMessage.id.in_(preview["input_ids"]),
        )))
        if not set(preview["input_ids"]) <= visible:
            raise HTTPException(409, "Source messages changed. Run a new preview before sending.")
        existing = db.get(Delivery, run_id)
        if existing is not None:
            return {"status": current_delivery_status(existing)}
        key = "convoflow-" + uuid4().hex
        db.add(Delivery(run_id=run_id, status="sending", key=key, started_at=now_utc()))
        config, arguments = tool.config, preview["arguments"]

    status = asyncio.run(send_report(config, arguments, key))
    with get_db() as db:
        receipt = db.get(Delivery, run_id)
        if receipt is not None:
            receipt.status = status
    return {"status": status}


@router.get("/workflows/{workflow_id}/runs/{run_id}")
def get_run(workflow_id: int, run_id: int, user: str = Depends(get_current_user)):
    with get_db() as db:
        owned(db, user, workflow_id)
        row = db.scalar(select(Run).where(Run.id == run_id, Run.workflow_id == workflow_id))
        if row is None:
            raise HTTPException(404, "Run not found.")
        return run_info(db, user, row)



def artifact_access(db: Session, user: str, run: Run):
    receive_access(db, run.channel_id, user)
    if run.thread_id is not None:
        require_thread(db, run.channel_id, run.thread_id)
    entry = next((node["artifacts"] for node in run.logic if "artifacts" in node), None)
    if entry is None:
        return None
    visible = set(db.scalars(visible_messages(run.channel_id, run.thread_id).where(
        HubLineMessage.id.in_(entry["input_ids"]),
    )))
    return artifact_result(run, visible)


@router.get("/workflows/{workflow_id}/artifacts")
def list_artifacts(workflow_id: int, before: int | None = Query(None, gt=0), user: str = Depends(get_current_user)):
    with get_db() as db:
        owned(db, user, workflow_id)
        query = select(Run).where(Run.workflow_id == workflow_id, Run.id.in_(select(ArtifactFile.run_id)))
        if before is not None:
            query = query.where(Run.id < before)
        runs = db.scalars(query.order_by(Run.id.desc()).limit(21)).all()
        result = []
        for run in runs[:20]:
            try:
                files = artifact_access(db, user, run)
            except HTTPException as error:
                if error.status_code not in {403, 404}:
                    raise
                continue
            if files is not None and files["files"]:
                result.append({"run_id": run.id, "at": utc_string(run.at), "files": files["files"]})
        return {"items": result, "next_before": runs[19].id if len(runs) > 20 else None}


@router.get("/workflows/{workflow_id}/runs/{run_id}/artifacts/{fmt}")
def download_artifact(workflow_id: int, run_id: int, fmt: ArtifactFormat, user: str = Depends(get_current_user)):
    with get_db() as db:
        owned(db, user, workflow_id)
        run = db.scalar(select(Run).where(Run.id == run_id, Run.workflow_id == workflow_id))
        if run is None:
            raise HTTPException(404, "Run not found.")
        files = artifact_access(db, user, run)
        if not files or not files["files"]:
            raise HTTPException(404, "Artifact is unavailable.")
        stored = db.get(ArtifactFile, (run_id, fmt))
        if stored is None:
            raise HTTPException(404, "Artifact is unavailable.")
        return Response(stored.content, media_type=MIME_TYPES[fmt], headers={
            "Content-Disposition": f'attachment; filename="{FILENAME}-{run_id}.{fmt}"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'",
        })
