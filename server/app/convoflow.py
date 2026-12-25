"""Persist ConvoFlow definitions and run read-only workflows over LINE, WhatsApp and Web Chat Sources."""
import asyncio
from base64 import b64encode
import json
import logging
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import monotonic
from typing import Annotated, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, StringConstraints, model_serializer, model_validator
from sqlalchemy import insert, ForeignKey, Index, Integer, JSON, true, String, and_, delete, func, not_, or_, select, text
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.auth import get_current_user
from app import convoflow_simulation as simulator
from app.convoflow_artifacts import (
    ArtifactFile, ArtifactFormat, FILENAME, MAX_FILE_BYTES, MAX_LINKS, MIME_TYPES, RENDERERS,
    ReportTemplate, ReportTooLarge, WorkspaceTemplate, compose_report,
)
from app.convoflow_action import (
    DestinationChanged, WorkspaceDestination, WorkspaceReportGrant, accepts_attachment, approved, destination_card, action_integration, available_integrations, eligible, send_report, version,
    workspace_integration, workspace_integrations,
)
from app import convoflow_business as business, convoflow_orders as orders
from app.convoflow_conditions import CompareRule, event_facts, partition
from app.convoflow_paged import paged_trace
from app.convoflow_table import table_report
from app.convoflow_monitor import health
from app.convoflow_schedule_types import (
    ACTIVE, CONFIRMED, LEASE, REVIEW_STATES, AuditEvent, Delivery, Job, JobPage, Schedule, ScheduleInput, audit_job, delivery_outcome,
    next_occurrence, record_slots, stalled,
)
from app.convoflow_sources import PREFIXES, Key, Messages, Part, decode, encode, order
from app.convoflow_summary import MAX_EXCERPT_CHARS, MAX_INPUT_CHARS, SourceExcerpt, summarize
from app.convohub_registry import (
    HubChannel, HubGrant, HubLineAccount, Workspace, WorkspaceAccess, WorkspaceChannel,
    channel_role, principal, workspace_only_request,
)
from app.convohub_registry_line import HubLineThread, receive_access, require_thread
from app.database import is_viewer_only_user
from app.db_config import get_db
from app.intent_contract import DECISION_MAX_CONTEXT_BYTES, WORKFLOW_TOPICS, WorkflowChoiceSettings
from app.intent_decision import DecisionUnavailable, classify_workflow_context
from app.omnichannel_ledger import scoped_channels
from app.orm_models import Admin, Base, Tool
from app.tool_secrets import SecretError, reveal
from app.source_selection import (
    MAX_ITEMS, AccountSelection, Exclusion, Resolution, RoomRef, RoomSelection, RuleSelection, Selection, resolve, room_names,
)

logger = logging.getLogger(__name__)


def private_response(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(prefix="/convoflow", tags=["convoflow"], dependencies=[Depends(private_response)])
RESULT_LIMIT = 50  # Preview only
REPORT_LIMIT = 100_000  # Full evidence keys remain available for export and delivery authorization.
TRACE_LIMIT = 10_000  # Larger condition trees use paged routing or compact Dataset aggregates.
BATCH_SIZE = 500
BATCH_SLICE_SECONDS = 90
DECISION_CALL_LIMIT = 12
EARLIER_CONTEXT = timedelta(days=1)
SUMMARY_CALL_LIMIT = 6
MODEL_TIME_LIMIT = 60
MAX_WORKFLOW_NODES = 30
SINGLE_INSTANCE_KINDS = ("manual", "source", "window", "keyword", "artifacts")
NodeId = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Keyword = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
PositiveId = Annotated[int, Field(gt=0)]
NodeProgress = Callable[[str, str, list[str]], None]


def ignore_progress(node_id: str, status: str, branches: list[str]) -> None:
    pass


def completed_node(entry: dict) -> tuple[str, list[str]]:
    branches = [branch["key"] for branch in entry["branches"] if branch["selected"]]
    if entry["skipped"]:
        return "skipped", branches
    if "summary" in entry:
        summary = entry["summary"]
        if summary.get("limited") and summary["status"] in {"ready", "no_evidence"}:
            return "partial", branches
        status = {"ready": "succeeded", "no_evidence": "skipped"}.get(summary["status"], "failed")
        return status, branches
    if "artifacts" in entry:
        files = entry["artifacts"]
        status = "succeeded" if not files["failed"] else "partial" if files["files"] else "failed"
        return status, branches
    if "action" in entry:
        return "preview", branches
    if entry.get("coverage", {}).get("incomplete") and "error" not in branches:
        return "partial", branches
    return ("partial" if len(branches) > 1 else "failed") if "error" in branches else "succeeded", branches


def processing_status(matched_count: int, logic: list[dict]) -> str:
    """Evaluate the saved trace independently of a later manual delivery."""
    statuses = {completed_node(entry)[0] for entry in logic}
    if "failed" in statuses:
        # Successful routing alone does not constitute a usable output.
        usable = any(entry.get("summary", {}).get("status") == "ready"
                     or entry.get("artifacts", {}).get("files") for entry in logic)
        return "partial" if usable else "failed"
    if "partial" in statuses:
        return "partial"
    if not matched_count:
        return "no_data"
    summaries = [entry for entry in logic if entry["kind"] in ("summary", "table")]
    if summaries and not any(entry.get("summary", {}).get("status") == "ready" or entry.get("action") for entry in logic):
        return "no_match"
    return "succeeded"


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
    # A personal workflow reads one LINE channel outside any Workspace, or one conversation in it.
    channel_id: PositiveId | None = None
    thread_id: PositiveId | None = None
    # A Workspace workflow reads a Source selection: accounts of any channel type, resolved per reader at each read.
    selection: Selection | None = None

    @model_validator(mode="after")
    def one_shape(self):
        if self.selection is not None and (self.channel_id is not None or self.thread_id is not None):
            raise ValueError("A Source reads either a selection or one personal LINE channel.")
        return self

    @model_serializer(mode="wrap")
    def stored_shape(self, handler):
        data = handler(self)
        for key in ("channel_id", "thread_id") if self.selection is not None else ("selection",):
            data.pop(key)
        return data


class Window(Step):
    kind: Literal["window"]
    days: Literal[1, 7] = 1
    period: Literal["rolling", "today", "yesterday", "this_week", "last_week", "this_month",
                    "last_month", "since_success", "custom"] = "rolling"
    timezone: str = Field(default="Asia/Bangkok", max_length=64)
    start: str | None = Field(None, max_length=40)
    end: str | None = Field(None, max_length=40)

    @model_validator(mode="after")
    def valid_range(self):
        ScheduleInput.known_timezone(self.timezone)
        if self.period == "custom":
            if not self.start or not self.end or self.instant(self.start) >= self.instant(self.end):
                raise ValueError("Enter a start before the exclusive end.")
        return self

    def instant(self, value):
        local = datetime.fromisoformat(value)
        if local.tzinfo is None:
            zone = ZoneInfo(self.timezone)
            local = local.replace(tzinfo=zone)
            if local.utcoffset() != local.replace(fold=1).utcoffset():
                raise ValueError("Ambiguous or missing local time. Supply an explicit UTC offset.")
        return local.astimezone(timezone.utc).replace(tzinfo=None)

    def bounds(self, now, previous=None):
        """UTC naive [start, end). Calendar arithmetic is local, rolling arithmetic is UTC."""
        if self.period == "rolling":
            return now - timedelta(days=self.days), now
        if self.period == "since_success":
            return previous or now - timedelta(days=1), now
        if self.period == "custom":
            return self.instant(self.start), self.instant(self.end)
        local = now.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(self.timezone))
        day = local.replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
        start, end = day, local
        if self.period == "yesterday":
            start, end = day - timedelta(days=1), day
        elif self.period in ("this_week", "last_week"):
            start = day - timedelta(days=day.weekday())
            if self.period == "last_week":
                start, end = start - timedelta(days=7), start
        elif self.period in ("this_month", "last_month"):
            start = day.replace(day=1)
            if self.period == "last_month":
                start, end = (start - timedelta(days=1)).replace(day=1), start
        return tuple(t.astimezone(timezone.utc).replace(tzinfo=None) for t in (start, end))


class Keywords(Step):
    kind: Literal["keyword"]
    words: list[Keyword] = Field(default_factory=list, max_length=10)
    match: Literal["any", "all"] = "any"


class Semantic(Step):
    kind: Literal["semantic"]
    rule: Annotated[str, StringConstraints(strip_whitespace=True, max_length=240)] = ""


class Choice(Step):
    kind: Literal["choice"]
    decision: WorkflowChoiceSettings | None = None


class MessageCountRule(StrictModel):
    negate: bool = False
    kind: Literal["count"]
    minimum: Annotated[int, Field(ge=1, le=2_147_483_647)] = 1


class KeywordRule(StrictModel):
    negate: bool = False
    kind: Literal["keyword"]
    term: Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)] = ""
    match: Literal["contains", "not_contains"] = "contains"


class BranchRule(StrictModel):
    negate: bool = False
    kind: Literal["branch"]
    node_id: NodeId | None = None
    branch: NodeId | None = None


ConditionRule = Annotated[MessageCountRule | KeywordRule | BranchRule | CompareRule, Field(discriminator="kind")]


class ConditionGroup(StrictModel):
    operator: Literal["all", "any", "switch"] = "all"
    rules: list[ConditionRule] = Field(min_length=1, max_length=8)


class Condition(Step):
    scope: Literal["dataset", "conversation", "message", "customer", "channel", "order"] = "dataset"
    kind: Literal["condition"]
    minimum: Annotated[int, Field(ge=1, le=2_147_483_647)] = 1
    conditions: ConditionGroup | None = None


class Split(Step):
    kind: Literal["split"]
    mode: Literal["sender", "copy"] = "sender"


class Merge(Step):
    kind: Literal["merge"]
    empty: Literal["continue", "stop", "fail"] = "continue"


class Loop(Step):
    kind: Literal["loop"]
    batch_size: int = Field(100, ge=1, le=10000)
    max_iterations: int = Field(100, ge=1, le=10000)
    until: str = Field("", max_length=100)


class Stop(Step):
    kind: Literal["stop"]


class Wait(Step):
    kind: Literal["wait"]
    seconds: int = Field(1, ge=1, le=10)


TableField = Literal["channel", "conversation", "customer", "sender", "message_type", "status", "characters", "date", "order_amount", "order_quantity", "order_count"]


class Table(Step):
    kind: Literal["table"]
    group_by: Literal["sku", "channel", "sender", "message_type", "status", "date"] = "channel"
    field: TableField = "conversation"
    metric: Literal["count", "distinct", "sum", "average", "min", "max"] = "distinct"
    sort: Literal["group", "asc", "desc"] = "group"
    deduplicate: Literal["none", "conversation", "customer"] = "none"
    required: list[TableField] = Field(default_factory=list, max_length=8)
    transform: Literal["none", "upper", "lower"] = "none"
    labels: dict[Keyword, Keyword] = Field(default_factory=dict, max_length=50)
    timezone: str = Field("Asia/Bangkok", max_length=64)
    retries: int = Field(0, ge=0, le=3)
    language: Literal["th", "en"] = "th"

    @model_validator(mode="after")
    def valid_metric(self):
        ScheduleInput.known_timezone(self.timezone)
        if self.field in orders.SALES:
            if (self.metric != "sum" or self.group_by not in ("channel", "sku")
                    or self.field == "order_count" and self.group_by == "sku"
                    or self.deduplicate != "none" or self.required or self.labels or self.transform != "none"):
                raise ValueError("Order totals require sum by channel or SKU without transforms")
        elif self.group_by == "sku" or any(field in orders.SALES for field in self.required):
            raise ValueError("Choose an order total to group by SKU")
        elif self.metric not in ("count", "distinct") and self.field != "characters":
            raise ValueError("Numeric aggregation needs a numeric field")
        return self


class Extract(Step):
    kind: Literal["extract"]
    task: business.Task = "order"
    instruction: str = Field("", max_length=240)


class Summary(Step):
    kind: Literal["summary"]
    language: Literal["th", "en"] = "th"
    focus: Annotated[str, StringConstraints(strip_whitespace=True, max_length=240)] = ""


class Action(Step):
    kind: Literal["action"]
    simulation: list[simulator.Target] = Field(default_factory=list, max_length=16)
    integration_id: PositiveId | None = None
    integration_version: Annotated[str, StringConstraints(max_length=48)] = ""
    # An alert follows a logic branch directly and sends this text instead of a report.
    message: Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)] = ""
    attachment: ArtifactFormat | None = None

    @model_validator(mode="after")
    def one_transport(self):
        if self.simulation and (self.integration_id is not None or self.integration_version):
            raise ValueError("Select either simulation or live delivery.")
        if self.simulation and self.attachment:
            raise ValueError("Simulated destinations choose their own attachment.")
        return self


class Artifacts(Step):
    kind: Literal["artifacts"]
    formats: list[ArtifactFormat] = Field(default_factory=lambda: ["md"], max_length=6)
    template: ReportTemplate = Field(default_factory=ReportTemplate)


Logic = Extract | Table | Semantic | Choice | Condition | Summary | Action | Artifacts | Split | Merge | Loop | Stop | Wait
Node = Annotated[Manual | Source | Window | Keywords | Logic, Field(discriminator="kind")]
LOGIC_TYPES = (Extract, Table, Semantic, Choice, Condition, Summary, Action, Artifacts, Split, Merge, Loop, Stop, Wait)
BRANCHES = {
    "extract": ("valid", "uncertain", "invalid", "unavailable"),
    "split": ("customer", "reply"),
    "merge": ("done", "error"),
    "loop": ("done", "error"),
    "stop": (),
    "wait": ("done",),
    "semantic": ("match", "no_match", "uncertain", "error"),
    "choice": (*WORKFLOW_TOPICS, "uncertain", "error"),
    "condition": ("true", "false"),
    "summary": ("success", "artifacts"),
    "table": ("success", "artifacts"),
    "artifacts": (),
    "action": (),
}


def branches_for(node: Logic) -> tuple[str, ...]:
    if isinstance(node, Choice) and node.decision is not None:
        return (*(option.key for option in node.decision.options), "uncertain", "error")
    if isinstance(node, Condition) and node.conditions and node.conditions.operator == "switch":
        return (*(f"case_{i}" for i in range(1, len(node.conditions.rules) + 1)), "default")
    if isinstance(node, Split) and node.mode == "copy":
        return ("left", "right")
    return BRANCHES[node.kind]


class Edge(StrictModel):
    source: NodeId
    target: NodeId
    branch: NodeId | None = None


class Definition(StrictModel):
    version: Literal[1] = 1
    nodes: list[Node] = Field(max_length=MAX_WORKFLOW_NODES)
    edges: list[Edge] = Field(max_length=MAX_WORKFLOW_NODES * 2)


class Draft(StrictModel):
    name: Name
    definition: Definition


class CreateDraft(Draft):
    workspace_id: PositiveId | None = None
    # Optional delegation to managers of a specific channel. No channel means owner-only.
    channel_id: PositiveId | None = None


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


class WorkspaceWorkflow(Base):
    __tablename__ = "convoflow_workspace_workflows"

    workflow_id: Mapped[int] = mapped_column(ForeignKey(Workflow.id, ondelete="CASCADE"), primary_key=True)
    workspace_id: Mapped[int] = mapped_column(index=True)
    channel_id: Mapped[int | None] = mapped_column(index=True)


class Run(Base):
    __tablename__ = "convoflow_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    workflow_id: Mapped[int] = mapped_column(ForeignKey(Workflow.id, ondelete="CASCADE"), index=True)
    actor_id: Mapped[int | None]
    revision: Mapped[int]
    definition: Mapped[dict] = mapped_column(JSON)
    at: Mapped[datetime]
    start_at: Mapped[datetime]
    channel_id: Mapped[int | None]
    thread_id: Mapped[int | None]
    matched_count: Mapped[int]
    message_ids: Mapped[list[Key]] = mapped_column(JSON)
    logic: Mapped[list[dict]] = mapped_column(JSON, default=list, server_default=text("'[]'"))
    # The accounts the run read and the selected ones it could not. Older runs read channel_id/thread_id only.
    sources: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))


class StepRun(Base):
    __tablename__ = "convoflow_step_runs"
    __table_args__ = (Index("ix_convoflow_step_runs_lookup", "workflow_id", "revision", "node_id", "at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    workflow_id: Mapped[int] = mapped_column(ForeignKey(Workflow.id, ondelete="CASCADE"), index=True)
    actor_id: Mapped[int | None]
    revision: Mapped[int]
    node_id: Mapped[str] = mapped_column(String(64))
    at: Mapped[datetime]
    entry: Mapped[dict] = mapped_column(JSON)


def require_editor(user: str = Depends(get_current_user)) -> str:
    if is_viewer_only_user(user):
        raise HTTPException(403, "Workflow editing requires write access.")
    return user


def sales_graph(definition):
    return any(isinstance(n, Table) and n.field in orders.SALES for n in definition.nodes)


def graph_steps(definition: Definition):
    by_id = {node.id: node for node in definition.nodes}
    single_nodes = [node for node in definition.nodes if node.kind in SINGLE_INSTANCE_KINDS]
    by_kind = {node.kind: node for node in single_nodes}
    if len(by_id) != len(definition.nodes):
        raise HTTPException(422, "Each node must have a unique ID.")
    if len(by_kind) != len(single_nodes):
        raise HTTPException(422, "Use at most one Manual trigger, Channel Source, Time Range, Keyword, and Artifacts node.")
    expected = ["manual", "source", "window"]
    if "keyword" in by_kind:
        expected.append("keyword")
    if not set(expected) <= by_kind.keys():
        raise HTTPException(422, "Add one Run now, Channel Source, and Time Range node.")

    chain = [by_kind[kind].id for kind in expected]
    children: dict[tuple[str, str | None], Node] = {}
    # One output continues to at most one node, and can also feed any number of Actions.
    actions: dict[tuple[str, str | None], list[Action]] = defaultdict(list)
    targets = set()
    indegree = defaultdict(int)
    for edge in definition.edges:
        parent, child = by_id.get(edge.source), by_id.get(edge.target)
        key = edge.source, edge.branch
        if parent is None or child is None or (key in children and not isinstance(child, Action)) or (edge.target in targets and not isinstance(child, Merge)):
            raise HTTPException(422, "Each input and branch can have one connection.")
        if isinstance(parent, LOGIC_TYPES) and edge.branch not in branches_for(parent):
            raise HTTPException(422, "Select a valid logic branch.")
        if not isinstance(parent, LOGIC_TYPES) and edge.branch is not None:
            raise HTTPException(422, "Only logic nodes have branches.")
        if isinstance(child, Action):
            actions[key].append(child)
        else:
            children[key] = child
        targets.add(edge.target)
        indegree[edge.target] += 1

    for parent, child in zip(chain, chain[1:]):
        if children.get((parent, None)) != by_id[child]:
            raise HTTPException(422, "Connect Run now → Channel Source → Time Range → Keyword (optional).")
    if len(targets) != len(by_id) - 1 or chain[0] in targets:
        raise HTTPException(422, "Connect each node to the workflow.")

    visited = set(chain)
    arrivals = defaultdict(int)
    logic_root = children.get((chain[-1], None))
    def visit(node, parent=None, branch=None, upstream=None):
        upstream = {**(upstream or {}), parent.id: parent} if parent is not None else {}
        if isinstance(node, Merge):
            if indegree[node.id] < 2:
                raise HTTPException(422, "Merge requires at least two inputs.")
            arrivals[node.id] += 1
            if arrivals[node.id] < indegree[node.id]:
                return
            # No branch result from only one input is valid after a join.
            upstream = {}
        if not isinstance(node, LOGIC_TYPES) or node.id in visited:
            raise HTTPException(422, "Connect logic nodes after the time or keyword filter. Cycles are not supported.")
        if isinstance(node, Semantic) and not node.rule:
            raise HTTPException(422, "Enter a question for Ask AI.")
        if isinstance(node, Condition) and node.conditions:
            for rule in node.conditions.rules:
                if (isinstance(rule, CompareRule) and rule.field in ("order_amount", "order_quantity", "order_status", "currency")
                        and node.scope != "order"):
                    raise HTTPException(422, "Choose Order scope for order comparisons.")
                if isinstance(rule, KeywordRule) and not rule.term:
                    raise HTTPException(422, "Enter a keyword for each If/Else keyword condition.")
                if isinstance(rule, BranchRule):
                    source = upstream.get(rule.node_id)
                    if not isinstance(source, (Condition, Semantic, Choice)) or rule.branch not in branches_for(source):
                        raise HTTPException(422, "Select a valid output from an upstream node on the same path.")
        if isinstance(node, Artifacts) and (not isinstance(parent, (Summary, Table)) or branch != "artifacts" or not node.formats):
            raise HTTPException(422, "Connect Artifacts to the LLM Summary export output and select a format.")
        visited.add(node.id)
        for branch in branches_for(node):
            for action in actions[node.id, branch]:
                if not action.simulation and (action.integration_id is None or not action.integration_version):
                    raise HTTPException(422, "Select a destination for each Action.")
                if isinstance(node, (Summary, Table)):
                    if branch != "success":
                        raise HTTPException(422, "Connect Action to the report's success output.")
                elif not action.message:
                    raise HTTPException(422, "Enter the message for each alert Action.")
                visited.add(action.id)
            child = children.get((node.id, branch))
            if child is not None:
                if isinstance(node, (Summary, Table)) and (branch != "artifacts" or not isinstance(child, Artifacts)):
                    raise HTTPException(422, "Connect Summary output to its matching Action or Artifacts node.")
                visit(child, node, branch, upstream)

    if logic_root is not None:
        visit(logic_root)
    if visited != by_id.keys():
        raise HTTPException(422, "Connect all logic nodes to the workflow.")
    if sales_graph(definition):
        for node in definition.nodes:
            if isinstance(node, Condition) and node.scope == "order":
                continue
            if isinstance(node, Table) and node.field in orders.SALES:
                continue
            if isinstance(node, LOGIC_TYPES) and not isinstance(node, (Action, Artifacts, Stop)):
                raise HTTPException(422, "Sales tables only accept Order conditions and approved order data.")
        if by_kind.get("keyword") and by_kind["keyword"].words:
            raise HTTPException(422, "Remove keyword filters when reporting approved orders.")
    source = by_kind["source"]
    if source.channel_id is None and source.selection is None:
        raise HTTPException(422, "Select a ConvoHub channel in Channel Source.")
    return source, by_kind["window"], by_kind.get("keyword"), logic_root, children


def workspace_sources(definition: dict) -> dict:
    """A Workspace Source saved as one LINE channel, or one room in it, becomes the equivalent explicit selection.

    The installer stores the result. Reads convert too, so a definition the installer has not reached yet, and the
    definition snapshot of an older Run, read exactly the channel or room they read before. Idempotent.
    """
    nodes = []
    for node in definition.get("nodes", []):
        if node.get("kind") == "source" and node.get("channel_id") is not None and node.get("selection") is None:
            channel, room = node["channel_id"], node.get("thread_id")
            node = {key: value for key, value in node.items() if key not in ("channel_id", "thread_id")}
            node["selection"] = ({"kind": "accounts", "channel_ids": [channel]} if room is None
                                 else {"kind": "rooms", "rooms": [{"channel_id": channel, "room_id": room}]})
        nodes.append(node)
    return {**definition, "nodes": nodes}


def load_definition(stored: dict, scope: "WorkspaceWorkflow | None") -> Definition:
    return Definition.model_validate(workspace_sources(stored) if scope else stored)


def stored(definition: Definition) -> dict:
    return definition.model_dump(mode="json")


def workflow_info(row: Workflow, scope: WorkspaceWorkflow | None = None) -> dict:
    definition = stored(load_definition(row.definition, scope)) if scope else {
        **row.definition, "nodes": [({"scope": "dataset", **n} if n.get("kind") == "condition" else n)
                                    for n in row.definition["nodes"]]}
    info = {"id": row.id, "name": row.name, "revision": row.revision, "definition": definition}
    if scope:
        info.update(workspace_id=scope.workspace_id, channel_id=scope.channel_id)
    return info


def lease_expired(job: Job, checked: datetime) -> bool:
    last = job.heartbeat_at or job.started_at
    return job.status == "running" and (last is None or last <= checked - LEASE)


def activity(db: Session, ids: list[int]) -> dict[int, dict]:
    """Load schedule, activity and unresolved reviews without a query per workflow."""
    if not ids:
        return {}
    schedules = {row.workflow_id: row for row in db.scalars(select(Schedule).where(Schedule.workflow_id.in_(ids)))}
    last_runs = dict(db.execute(select(Run.workflow_id, func.max(Run.at)).where(Run.workflow_id.in_(ids)).group_by(Run.workflow_id)).all())
    reviews = dict(db.execute(select(Job.workflow_id, func.count()).where(
        Job.workflow_id.in_(ids), Job.status.in_(REVIEW_STATES), Job.reviewed_at.is_(None)
    ).group_by(Job.workflow_id)).all())
    # A newer queued slot must not hide a lost heartbeat or a retry at the head of the queue.
    displayed = func.coalesce(func.min(Job.id).filter(Job.status.in_(ACTIVE)), func.max(Job.id))
    newest = select(displayed).where(Job.workflow_id.in_(ids)).group_by(Job.workflow_id)
    jobs = {row.workflow_id: row for row in db.scalars(select(Job).where(Job.id.in_(newest)))}
    result = {}
    checked = now_utc()
    for key in ids:
        schedule, job, run_at = schedules.get(key), jobs.get(key), last_runs.get(key)
        result[key] = {
            **({"review_count": reviews[key]} if key in reviews else {}),
            "schedule": {"enabled": schedule.enabled, "paused_by_edit": schedule.paused_by_edit,
                         "next_at": utc_string(schedule.next_at) if schedule.next_at else None} if schedule else None,
            "last_run_at": utc_string(run_at) if run_at else None,
            "last_job": {"status": job.status, "at": utc_string(job.due_at), "lease_expired": lease_expired(job, checked),
                         "stalled": stalled(job, checked)} if job else None,
        }
    return result


def listed(db: Session, rows: list[tuple[Workflow, WorkspaceWorkflow | None]]) -> list[dict]:
    status = activity(db, [row.id for row, _ in rows])
    return [{**workflow_info(row, scope), "activity": status[row.id]} for row, scope in rows]


def managed_channels(actor_id: int, workspace_id: int | None = None):
    query = (select(HubChannel.id, HubChannel.name, WorkspaceChannel.workspace_id)
             .join(WorkspaceChannel, WorkspaceChannel.channel_id == HubChannel.id)
             .join(Workspace, Workspace.id == WorkspaceChannel.workspace_id)
             .outerjoin(WorkspaceAccess, and_(WorkspaceAccess.channel_id == HubChannel.id,
                                             WorkspaceAccess.user_id == actor_id))
             .where(HubChannel.kind.in_(("line", "whatsapp", "team_agent")), HubChannel.deleted_at.is_(None),
                    or_(Workspace.owner_id == actor_id, WorkspaceAccess.role == "manager")))
    return query if workspace_id is None else query.where(WorkspaceChannel.workspace_id == workspace_id)


def eligible_workspaces(actor_id: int):
    managed = managed_channels(actor_id).subquery()
    return select(Workspace.id, Workspace.name, Workspace.owner_id).where(or_(
        Workspace.owner_id == actor_id, Workspace.id.in_(select(managed.c.workspace_id)),
    ))


def can_view_workspace_flows(username: str) -> bool:
    with get_db() as db:
        actor = principal(db, username)
        return db.execute(eligible_workspaces(actor.id).limit(1)).first() is not None


def owned(db: Session, username: str, workflow_id: int, *, lock: bool = False, write: bool = False) -> Workflow:
    """lock holds the Workflow row. A Workspace workflow's channels are held afterwards by hold(), together."""
    actor = principal(db, username)
    query = select(Workflow).where(Workflow.id == workflow_id)
    row = db.scalar(query.with_for_update() if lock else query)
    if row:
        scope = db.get(WorkspaceWorkflow, row.id)
        if scope:
            if db.scalar(accessible_ids(db, username, scope.workspace_id).where(WorkspaceWorkflow.workflow_id == row.id)):
                return row
        elif not workspace_only_request.get() and row.owner_id == actor.id:
            if write:
                require_editor(username)
            return row
    raise HTTPException(404, "Workflow not found.")


def source_channel(db: Session, username: str, channel_id: int, scope: WorkspaceWorkflow | None, *, lock=False):
    if scope and scope.channel_id != channel_id:
        raise HTTPException(404, "LINE channel not found")
    actor, channel, _ = receive_access(db, channel_id, username, lock=lock)
    link = db.get(WorkspaceChannel, channel.id)
    if scope:
        if not link or link.workspace_id != scope.workspace_id or channel_role(db, channel, actor) not in ("owner", "manager"):
            raise HTTPException(404, "LINE channel not found")
    elif link:
        raise HTTPException(404, "LINE channel not found")
    return channel


@dataclass(frozen=True)
class Reading:
    """The accounts a run reads, and the selected accounts it cannot read with the reason."""
    parts: tuple[Part, ...]
    excluded: tuple[Exclusion, ...] = ()

    def record(self) -> dict:
        return {"accounts": [part.record() for part in self.parts],
                "excluded": [{"channel_id": item.channel_id, "reason": item.reason,
                              **({"room_id": item.room_id} if item.room_id is not None else {})} for item in self.excluded]}


def personal_reading(db: Session, username: str, channel_id: int, thread_id: int | None, *, lock=False) -> Reading:
    source_channel(db, username, channel_id, None, lock=lock)
    if thread_id is not None:
        require_thread(db, channel_id, thread_id)
    return Reading((Part("line", channel_id, None if thread_id is None else (thread_id,)),))


ACCESS_ROWS = (HubChannel, HubGrant, Workspace, WorkspaceAccess, WorkspaceChannel)


def hold(db: Session, username: str, scope: WorkspaceWorkflow, ids=()) -> None:
    """Lock the owning channel and every read account before any role is read, as access changes lock the channel row
    first. One ascending pass over the union, so two holders cannot deadlock. Access rows this session cached before the
    lock are expired, so the roles checked after it are the committed ones."""
    channel_ids = sorted({scope.channel_id, *ids} - {None})
    db.scalars(select(HubChannel.id).where(HubChannel.id.in_(channel_ids)).order_by(HubChannel.id).with_for_update()).all()
    for row in list(db.identity_map.values()):
        if isinstance(row, ACCESS_ROWS):
            db.expire(row)
    workflow_authority(db, username, scope, lock=True)


def workflow_authority(db, username, scope, *, lock=False):
    """Authorize an owner-only workspace or its explicitly delegated channel."""
    if scope.channel_id is None:
        actor = principal(db, username)
        query = select(Workspace).where(Workspace.id == scope.workspace_id, Workspace.owner_id == actor.id)
        workspace = db.scalar(query.with_for_update() if lock else query)
        if workspace is None:
            raise HTTPException(404, "Workspace not found")
        return workspace
    channel = db.get(HubChannel, scope.channel_id)
    if channel is not None and channel.kind == "line":
        return source_channel(db, username, scope.channel_id, scope)
    result = resolve(db, principal(db, username), scope.workspace_id,
                     AccountSelection(kind="accounts", channel_ids=(scope.channel_id,)))
    if not result.complete or not result.accounts:
        raise HTTPException(404, "Channel not found")
    return channel


def selected_channels(db: Session, workspace_id: int, selection: Selection) -> set[int]:
    """Every channel the selection could read. A rule without a pin can match any channel in the Workspace."""
    if isinstance(selection, AccountSelection):
        return set(selection.channel_ids)
    if isinstance(selection, RoomSelection):
        return {ref.channel_id for ref in selection.rooms}
    if selection.pinned is not None:
        return set(selection.pinned)
    return set(db.scalars(select(WorkspaceChannel.channel_id).where(WorkspaceChannel.workspace_id == workspace_id)))


def held_resolution(db: Session, username: str, scope: WorkspaceWorkflow, selection: Selection) -> Resolution:
    """Resolve under the locks of every channel it could read. An account linked to the Workspace after the channels
    were listed is locked as soon as it resolves, and the selection is resolved again under that lock."""
    held: set[int] = set()
    wanted = selected_channels(db, scope.workspace_id, selection)
    while True:
        held |= wanted
        hold(db, username, scope, held)
        resolution = resolve(db, principal(db, username), scope.workspace_id, selection)
        wanted = {account.scope.channel_id for account in resolution.accounts}
        if wanted <= held:
            return resolution


def read_source(db: Session, username: str, source: Source | None, scope: WorkspaceWorkflow | None,
                *, lock=False) -> Reading | None:
    """What this user may read through the Source now, or None for a draft that has not chosen one."""
    if scope is None:
        if source is not None and source.selection is not None:
            raise HTTPException(422, "Select Sources in a Workspace workflow.")
        if source is None or source.channel_id is None:
            if source is not None and source.thread_id is not None:
                raise HTTPException(422, "Select the channel before selecting a conversation.")
            return None
        return personal_reading(db, username, source.channel_id, source.thread_id, lock=lock)
    if source is None or source.selection is None:
        # The Workspace channel that owns the workflow still authorizes it, as when it was also the only Source.
        if lock:
            hold(db, username, scope)
        else:
            workflow_authority(db, username, scope)
        if source is None:
            return None
        raise HTTPException(422, "Select the Workspace Sources.")
    if lock:
        resolution = held_resolution(db, username, scope, source.selection)
    else:
        workflow_authority(db, username, scope)
        resolution = resolve(db, principal(db, username), scope.workspace_id, source.selection)
    parts = tuple(Part.of(account.scope, None if account.rooms is None else tuple(room.id for room in account.rooms))
                  for account in resolution.accounts)
    return Reading(parts, resolution.excluded)


def publish_sources(db: Session, username: str, definition: Definition, scope: WorkspaceWorkflow | None) -> Definition:
    """Saving or scheduling requires every selected account to be readable, and pins a static selection."""
    nodes = []
    for node in definition.nodes:
        if isinstance(node, Source):
            reading = read_source(db, username, node, scope, lock=True)
            if reading is not None and scope is not None:
                if reading.excluded:
                    raise HTTPException(404, "Source account not found")
                if not reading.parts:
                    raise HTTPException(422, "The Source selection matches no account you can read.")
                selection = node.selection
                if isinstance(selection, RuleSelection) and selection.membership == "static" and selection.pinned is None:
                    pinned = tuple(part.channel_id for part in reading.parts)
                    node = node.model_copy(update={"selection": selection.model_copy(update={"pinned": pinned})})
        nodes.append(node)
    if scope and not any(isinstance(node, Source) for node in definition.nodes):
        # Preserve the authorization lock even when a draft temporarily omits its Source node.
        hold(db, username, scope)
    return definition.model_copy(update={"nodes": nodes})


def run_record(row: Run) -> dict:
    """A Run saved before Sources were selections read one LINE channel, or one room in it."""
    if row.sources is not None:
        return row.sources
    return Reading((Part("line", row.channel_id, None if row.thread_id is None else (row.thread_id,)),)).record()


def recorded_parts(db: Session, username: str, scope: WorkspaceWorkflow | None, record: dict,
                   *, strict=True, lock=False) -> tuple[Part, ...]:
    """The recorded accounts this user may read now. Running on and sending need every one, viewing evidence one."""
    accounts = record["accounts"]
    if scope is None:
        (account,) = accounts
        rooms = account["rooms"]
        return personal_reading(db, username, account["channel_id"], rooms[0] if rooms else None, lock=lock).parts
    ids = list(dict.fromkeys(account["channel_id"] for account in accounts))
    if lock:
        hold(db, username, scope, ids)
    actor = principal(db, username)
    readable = {}
    for offset in range(0, len(ids), MAX_ITEMS):
        selection = AccountSelection(kind="accounts", channel_ids=tuple(ids[offset:offset + MAX_ITEMS]))
        readable.update((account.scope.channel_id, account.scope)
                        for account in resolve(db, actor, scope.workspace_id, selection).accounts)
    parts = []
    for account in accounts:
        channel = readable.get(account["channel_id"])
        rooms = None if account["rooms"] is None else tuple(account["rooms"])
        if channel is not None and (rooms is None or len(room_names(db, channel, list(rooms))) == len(set(rooms))):
            parts.append(Part.of(channel, rooms))
    if (len(parts) != len(accounts)) if strict else not parts:
        raise HTTPException(404, "Source account not found")
    return tuple(parts)


def source_entry(source: Source, record: dict) -> dict | None:
    """Selected accounts the run could not read make the run partial, with each account and reason on the Source."""
    excluded = record["excluded"]
    if not excluded:
        return None
    reasons = defaultdict(int)
    for item in excluded:
        reasons[item["reason"]] += 1
    return {"node_id": source.id, "kind": "source", "input_count": len(record["accounts"]), "skipped": False,
            "branches": [], "excluded": excluded,
            "coverage": {"total": len(record["accounts"]) + len(excluded), "incomplete": len(excluded),
                         "reasons": dict(reasons), "unit": "accounts"}}


def report_formats(definition: Definition, action: Action) -> set[str]:
    """File formats built from the same report the Action sends."""
    parent = next((e.source for e in definition.edges if e.target == action.id), None)
    files = {e.target for e in definition.edges if e.source == parent and e.branch == "artifacts"}
    return {fmt for n in definition.nodes if isinstance(n, Artifacts) and n.id in files for fmt in n.formats}


def workflow_actions(definition: Definition) -> list[Action]:
    return [node for node in definition.nodes if isinstance(node, Action)]


def verify_action(db: Session, user: str, definition: Definition, scope: WorkspaceWorkflow | None, action: Action,
                  *, draft=False) -> Tool | None:
    """Recheck one destination's current approval. Returns the live integration, or None for a simulation."""
    if action.simulation:
        # Drafts validate grants now and defer attachment wiring until execution.
        simulator.validate(scope, action.simulation, None if draft else report_formats(definition, action))
        return None
    if draft and action.integration_id is None:
        return None
    tool = (workspace_integration(db, scope.workspace_id, scope.channel_id, action.integration_id, action.integration_version)
            if scope else action_integration(db, user, action.integration_id, action.integration_version))
    if not draft:
        if accepts_attachment(tool) != (action.attachment is not None):
            raise HTTPException(422, "Choose a file for this destination." if action.attachment is None
                                else "This destination does not accept files.")
        if action.attachment and action.attachment not in report_formats(definition, action):
            raise HTTPException(422, f"Connect matching Artifacts output ({action.attachment}).")
    return tool


def verify_actions(db: Session, user: str, definition: Definition, scope: WorkspaceWorkflow | None, *, draft=False,
                   tolerate=False) -> set[str]:
    """Recheck every destination. A tolerant caller gets the refused Actions back while at least one remains."""
    actions = workflow_actions(definition)
    simulated = [ref.id for action in actions for ref in action.simulation]
    if len(set(simulated)) != len(simulated):
        raise HTTPException(422, "Duplicate simulation destination.")
    live = [action.integration_id for action in actions if action.integration_id is not None]
    if simulated and live:
        raise HTTPException(422, "Use either simulated or live destinations in one workflow.")
    refused = set()
    # Each check locks its destination, so workflows that share several must lock them in one order.
    for action in sorted(actions, key=lambda item: item.integration_id or 0):
        try:
            verify_action(db, user, definition, scope, action, draft=draft)
        except DestinationChanged:
            refused.add(action.id)
            if not tolerate or len(refused) == len(actions):
                raise
    return refused


def delivery_card(db: Session, scope: WorkspaceWorkflow | None, action: Action, tool: Tool, arguments: dict | None = None) -> dict:
    """One Action as a person reviews it, with a code for exactly this destination, recipient and content."""
    row = db.execute(workspace_integrations(scope.workspace_id, scope.channel_id).where(Tool.id == tool.id)).first() if scope else None
    grant = row[1] if row else None
    seen = arguments if arguments is not None else {"message": action.message, "attachment": action.attachment}
    return {"action_id": action.id, **destination_card(db, tool, grant, arguments or ({"report": action.message} if action.message else None)),
            "review": business.digest([action.id, tool.id, version(tool), grant.recipient if grant else "", seen])}


def require_review(given: str | None, expected: str):
    if given is None:
        raise HTTPException(422, "Review the recipient and content before sending.")
    if given != expected:
        raise HTTPException(409, "The recipient or content changed. Review it again before sending.")


def schedule_review(db: Session, user: str, definition: Definition, scope: WorkspaceWorkflow | None) -> dict:
    """Call verify_actions first: it locks every destination in the shared order."""
    cards = [delivery_card(db, scope, action, tool) for action in workflow_actions(definition)
             if (tool := verify_action(db, user, definition, scope, action)) is not None]
    return {"actions": cards, "review": business.digest([card["review"] for card in cards])}


@router.get("/scopes")
def scopes(user: str = Depends(get_current_user)):
    with get_db() as db:
        actor = principal(db, user)
        rows = db.execute(eligible_workspaces(actor.id).order_by(Workspace.name, Workspace.id))
        return {"personal": not workspace_only_request.get() and not is_viewer_only_user(user),
                "workspaces": [{"id": row.id, "name": row.name,
                                **({"can_manage_destinations": True} if row.owner_id == actor.id else {})} for row in rows]}


@router.get("/sources")
def sources(workspace_id: int | None = Query(None, gt=0), user: str = Depends(get_current_user)):
    with get_db() as db:
        actor = principal(db, user)
        if workspace_id is not None:
            if not db.execute(eligible_workspaces(actor.id).where(Workspace.id == workspace_id)).first():
                raise HTTPException(404, "Workspace not found")
            live = {part.channel_id for part in scoped_channels(db, workspace_id)}
            query = managed_channels(actor.id, workspace_id).outerjoin(
                HubLineAccount, HubLineAccount.channel_id == HubChannel.id
            ).where(or_(HubChannel.kind != "line", HubLineAccount.enabled.is_(True)))
            return [{"id": row.id, "name": row.name} for row in db.execute(query.order_by(HubChannel.name, HubChannel.id))
                    if row.id in live]
        if workspace_only_request.get():
            return []
        query = select(HubChannel.id, HubChannel.name).join(HubLineAccount).where(
            HubChannel.kind == "line", HubChannel.deleted_at.is_(None), HubLineAccount.enabled.is_(True),
            HubChannel.id.not_in(select(WorkspaceChannel.channel_id)),
        )
        if not actor.is_super_admin:
            grants = select(HubGrant.channel_id).where(HubGrant.user_id == actor.id)
            query = query.where(or_(HubChannel.owner_id == actor.id, HubChannel.id.in_(grants)))
        return [{"id": key, "name": name} for key, name in db.execute(query.order_by(HubChannel.name, HubChannel.id))]


@router.get("/sources/{channel_id}/rooms")
def rooms(channel_id: int, after: int = Query(0, ge=0), workspace_id: int | None = Query(None, gt=0),
          user: str = Depends(get_current_user)):
    with get_db() as db:
        scope = WorkspaceWorkflow(workspace_id=workspace_id, channel_id=channel_id) if workspace_id is not None else None
        source_channel(db, user, channel_id, scope)
        records = db.scalars(select(HubLineThread).where(
            HubLineThread.channel_id == channel_id, HubLineThread.id > after,
        ).order_by(HubLineThread.id).limit(101)).all()
        return {"items": [{"id": row.id, "name": row.display_name, "kind": row.kind}
                          for row in records[:100]], "next_after": records[99].id if len(records) > 100 else None}


def accessible_ids(db, user, workspace_id):
    actor = principal(db, user)
    if workspace_id is not None:
        if not db.execute(eligible_workspaces(actor.id).where(Workspace.id == workspace_id)).first():
            raise HTTPException(404, "Workspace not found")
        delegated = managed_channels(actor.id, workspace_id).with_only_columns(HubChannel.id)
        return select(WorkspaceWorkflow.workflow_id).join(Workspace, Workspace.id == WorkspaceWorkflow.workspace_id).where(
            WorkspaceWorkflow.workspace_id == workspace_id,
            or_(WorkspaceWorkflow.channel_id.in_(delegated),
                and_(WorkspaceWorkflow.channel_id.is_(None), Workspace.owner_id == actor.id)))
    if workspace_only_request.get():
        raise HTTPException(404, "Workspace required")
    return select(Workflow.id).where(
        Workflow.owner_id == actor.id, Workflow.id.not_in(select(WorkspaceWorkflow.workflow_id)))


@router.get("/health")
def worker_health(workspace_id: int | None = Query(None, gt=0), user: str = Depends(get_current_user)):
    with get_db() as db:
        return health(db, now_utc(), accessible_ids(db, user, workspace_id))


@router.get("/workflows/{workflow_id}/audit")
def audit_history(workflow_id: int, job_id: int | None = Query(None, gt=0),
                  run_id: int | None = Query(None, gt=0), before: int | None = Query(None, gt=0),
                  user: str = Depends(get_current_user)):
    if job_id and run_id:
        raise HTTPException(422, "Choose one execution identifier.")
    with get_db() as db:
        owned(db, user, workflow_id)
        query = select(AuditEvent).where(AuditEvent.workflow_id == workflow_id)
        # Include events before Run creation and subsequent manual delivery of a scheduled Run.
        if run_id:
            job_id = db.scalar(select(Job.id).where(Job.workflow_id == workflow_id, Job.run_id == run_id))
        elif job_id:
            run_id = db.scalar(select(Job.run_id).where(Job.workflow_id == workflow_id, Job.id == job_id))
        if job_id or run_id:
            query = query.where(or_(AuditEvent.job_id == job_id if job_id else False,
                                    AuditEvent.run_id == run_id if run_id else False))
        if before:
            query = query.where(AuditEvent.id < before)
        events = db.scalars(query.order_by(AuditEvent.id.desc()).limit(31)).all()
        return {"more": len(events) > 30, "events": [
            {"id": e.id, "at": utc_string(e.at), "stage": e.stage, "status": e.status,
             "job_id": e.job_id, "run_id": e.run_id, "node_id": e.node_id, "actor_id": e.actor_id, "revision": e.revision,
             "due_at": utc_string(e.due_at) if e.due_at else None, "reason": e.reason}
            for e in events[:30]
        ]}


@router.get("/workflows")
def workflows(workspace_id: int | None = Query(None, gt=0), user: str = Depends(get_current_user)):
    with get_db() as db:
        actor = principal(db, user)
        if workspace_id is not None:
            ids = accessible_ids(db, user, workspace_id)
            rows = db.execute(select(Workflow, WorkspaceWorkflow).join(WorkspaceWorkflow)
                              .where(Workflow.id.in_(ids)).order_by(Workflow.id.desc()))
            return listed(db, [(row, scope) for row, scope in rows])
        if workspace_only_request.get():
            return []
        rows = db.scalars(select(Workflow).where(
            Workflow.owner_id == actor.id, Workflow.id.not_in(select(WorkspaceWorkflow.workflow_id)),
        ).order_by(Workflow.id.desc()))
        return listed(db, [(row, None) for row in rows])


@router.get("/choice-defaults")
def choice_defaults(user: str = Depends(get_current_user)):
    return [{"key": key, "criterion": criterion} for key, criterion in WORKFLOW_TOPICS.items()]


@router.post("/workflows", status_code=201)
def create(draft: CreateDraft, user: str = Depends(get_current_user)):
    with get_db() as db:
        actor = principal(db, user)
        scope = None
        owner_id = actor.id
        definition = draft.definition
        if draft.workspace_id is not None:
            # A client that predates selections names the owning channel as its Source.
            legacy = next((node.channel_id for node in definition.nodes if isinstance(node, Source) and node.channel_id), None)
            if "channel_id" not in draft.model_fields_set and legacy is None:
                raise HTTPException(422, "Select a channel or explicitly choose workspace ownership.")
            channel_id = draft.channel_id if "channel_id" in draft.model_fields_set else legacy
            workspace = db.get(Workspace, draft.workspace_id)
            if workspace is None:
                raise HTTPException(404, "Workspace not found")
            scope = WorkspaceWorkflow(workspace_id=workspace.id, channel_id=channel_id)
            owner_id = workspace.owner_id
            definition = load_definition(stored(definition), scope)
        else:
            if workspace_only_request.get():
                raise HTTPException(404, "Workspace workflow required.")
            require_editor(user)
        definition = publish_sources(db, user, definition, scope)
        if scope or any(n.simulation for n in workflow_actions(definition)):
            verify_actions(db, user, definition, scope, draft=True)
        row = Workflow(owner_id=owner_id, name=draft.name, definition=stored(definition))
        db.add(row)
        db.flush()
        if scope:
            scope.workflow_id = row.id
            db.add(scope)
        return workflow_info(row, scope)


@router.put("/workflows/{workflow_id}")
def edit(workflow_id: int, draft: Edit, user: str = Depends(get_current_user)):
    with get_db() as db:
        row = owned(db, user, workflow_id, lock=True, write=True)
        if row.revision != draft.revision:
            raise HTTPException(409, "Workflow changed. Reload before saving.")
        scope = db.get(WorkspaceWorkflow, row.id)
        definition = publish_sources(db, user, load_definition(stored(draft.definition), scope), scope)
        if scope or any(n.simulation for n in workflow_actions(definition)):
            verify_actions(db, user, definition, scope, draft=True)
        row.name = draft.name
        row.definition = stored(definition)
        row.revision += 1
        if (schedule := db.get(Schedule, row.id, with_for_update=True)) and schedule.enabled:
            record_slots(db, schedule, now_utc(), owner_id=None if scope else row.owner_id, retiring=True)
            schedule.enabled = False
            schedule.paused_by_edit = True
            schedule.next_at = None
        return workflow_info(row, scope)


@router.delete("/workflows/{workflow_id}", status_code=204)
def delete_workflow(workflow_id: int, revision: Annotated[int, Query(gt=0)], user: str = Depends(get_current_user)):
    with get_db() as db:
        row = owned(db, user, workflow_id, lock=True, write=True)
        if row.revision != revision:
            raise HTTPException(409, "Workflow changed. Reload before deleting.")
        if scope := db.get(WorkspaceWorkflow, row.id):
            hold(db, user, scope)
        running = db.scalar(select(Job.id).where(Job.workflow_id == row.id, Job.status == "running").limit(1))
        delivery = db.scalar(select(Delivery.run_id).join(Run, Run.id == Delivery.run_id).where(
            Run.workflow_id == row.id, Delivery.status == "sending",
            Delivery.started_at >= now_utc() - timedelta(minutes=2),
        ).limit(1))
        if running is not None or delivery is not None:
            raise HTTPException(409, "The workflow is running or sending a report. Try again after it finishes.")
        db.delete(row)
    return Response(status_code=204)


def filters(start: datetime, end: datetime, keyword: Keywords | None, ranges=None):
    def where(reader):
        clauses = [reader.at >= start, reader.at < end]
        if keyword and keyword.words:
            matches = [func.lower(reader.text).contains(word.lower(), autoescape=True) for word in keyword.words]
            clauses.append(and_(*matches) if keyword.match == "all" else or_(*matches))
        if ranges and len(ranges) > 1:
            # Weekly triggers can have a one-day window. Keep gaps out of a combined report.
            clauses.append(or_(*(and_(reader.at >= left, reader.at < right) for left, right in ranges)))
        return clauses
    return where


def pages(ids: list):
    for offset in range(0, len(ids), BATCH_SIZE):
        yield ids[offset:offset + BATCH_SIZE]


def visible_ids(db: Session, messages: Messages, ids: list[Key]) -> set[Key]:
    return {key for page in pages(ids) for key in messages.rows(db, page, ())}


def ordered_matches(messages: Messages, start: datetime, end: datetime, keyword: Keywords | None, *, ranges=None):
    # One ordered statement gives one snapshot even when new, backdated events arrive.
    return messages.ordered(filters(start, end, keyword, ranges))


def read_matches(db: Session, messages: Messages, start: datetime, end: datetime, keyword: Keywords | None):
    rows = db.execute(ordered_matches(messages, start, end, keyword).limit(TRACE_LIMIT + 1)).all()
    if len(rows) > TRACE_LIMIT:
        raise HTTPException(413, "Too many messages for an interactive run. Narrow the time range or schedule a rule.")
    return [encode(row.channel_type, row.id) for row in rows]


def keyword_terms(nodes):
    return sorted({node.until.casefold() for node in nodes if isinstance(node, Loop) and node.until} | {rule.term.casefold() for node in nodes if isinstance(node, Condition) and node.conditions
                   for rule in node.conditions.rules if isinstance(rule, KeywordRule)})


class RevisionChanged(HTTPException):
    """This claim belongs to an earlier version of the workflow or schedule."""


class SourceChanged(HTTPException):
    """The frozen input changed for this slot, not the authority of future slots."""

    def __init__(self):
        super().__init__(409, "Source messages changed. Run a new preview before sending.")


def project_page(db: Session, messages: Messages, ids: list[Key], terms: list[str]) -> list:
    """Only keep room membership and which predicates matched, in frozen source order."""
    rows = messages.rows(db, ids, ("room", "text") if terms else ("room",))
    if len(rows) != len(ids):
        raise SourceChanged()
    records = {}
    for key, row in rows.items():
        folded = row.text.casefold() if terms else ""
        records[key] = [encode(row.channel_type, row.room), [index for index, term in enumerate(terms) if term in folded]]
    return [records[key] for key in ids]


@dataclass(frozen=True)
class BatchClaim:
    job_id: int
    token: str

    def lock(self, db, workflow_id, *, run_id=None):
        job = db.get(Job, self.job_id, with_for_update=True)
        if (not job or job.workflow_id != workflow_id or job.status != "running"
                or job.claim_token != self.token or job.run_id != run_id
                or not job.heartbeat_at or job.heartbeat_at <= now_utc() - LEASE or stalled(job, now_utc())):
            raise HTTPException(409, "Scheduled batch no longer belongs to this worker.")
        return job


# An empty period was still read in full, so the next window can start after it.
READ_IN_FULL = ("succeeded", "no_data", "no_match")


def delivered(db, run_id) -> list[str | None]:
    """Status of every Action a run had to deliver, None for one never attempted. Empty before any attempt."""
    receipts = dict(db.execute(select(Delivery.action_id, Delivery.status).where(Delivery.run_id == run_id)).all())
    if not receipts:
        return []
    logic = db.scalar(select(Run.logic).where(Run.id == run_id)) or []
    return [receipts.get(entry["node_id"]) for entry in logic if "action" in entry]


def delivery_reason(status):
    return {"unconfirmed": "check_destination", "blocked": "access_changed"}.get(status)


def lock_job(db, run_id) -> Job | None:
    """Take a run's job before its receipts, the order the worker uses."""
    return db.scalar(select(Job).where(Job.run_id == run_id).with_for_update())


def settle_job(db, job: Job | None):
    """Bring a finished delivery job in line with receipts a person changed. A live job settles itself."""
    if job is None or not job.deliver or job.status in ACTIVE:
        return
    db.flush()
    status = delivery_outcome(item or "retryable" for item in delivered(db, job.run_id))
    if status != job.status:
        job.status, job.failure_reason = status, delivery_reason(status)
        audit_job(db, job, now_utc(), "job")


INVALID_ATTEMPTS = 3


def extracts_orders_only(nodes) -> bool:
    """Workflows that remember which messages were read. Their only output is the order review queue."""
    steps = [node for node in nodes if isinstance(node, LOGIC_TYPES)]
    return bool(steps) and all(isinstance(node, Extract) and node.task == "order" for node in steps)


@dataclass
class Progress:
    """What earlier runs of an order extraction already settled, per step and message."""
    done: dict[str, dict[Key, str]]
    attempts: dict[str, dict[Key, int]]
    broken: set[int]


def extraction_items(db: Session, workflow_id: int, revision: int, *where):
    """Review items with whether a person closed them."""
    index, review = orders.ReviewItem, orders.Review
    closed = select(review.revision).where(
        review.run_id == index.run_id, review.node_id == index.node_id, review.position == index.position,
        review.action.in_(("approve", "reject"))).exists()
    return db.execute(select(index, closed.label("closed"), Run.start_at).join(Run, Run.id == index.run_id).where(
        Run.workflow_id == workflow_id, Run.revision == revision, *where)).all()


def superseded(queued) -> bool:
    """A later run read this group again."""
    return queued.finished_at is not None and queued.started_at is None


def unanswered(queued) -> bool:
    """The next run must read this group: no answer, an unusable one, or it already moved to a later run."""
    item = queued.proposal
    return superseded(queued) or item["status"] == "unavailable" or (
        item["status"] == "invalid" and item.get("attempts", INVALID_ATTEMPTS) < INVALID_ATTEMPTS)


def broken_items(db: Session, messages: Messages, rows) -> list:
    """Open items that lost some messages. Nobody can review them, so what is left needs another read."""
    opened = [row for row in rows if not row.closed and not superseded(row[0])]
    visible = visible_ids(db, messages, list(dict.fromkeys(key for row in opened for key in row[0].proposal["input_ids"])))
    return [row for row in opened if 0 < len(visible & set(row[0].proposal["input_ids"])) < len(row[0].proposal["input_ids"])]


def reopened_from(db: Session, messages: Messages, workflow_id: int, revision: int, previous: datetime) -> datetime:
    """Move the window back over groups that a removed message broke during the last day."""
    rows = extraction_items(db, workflow_id, revision, Run.at >= previous - EARLIER_CONTEXT)
    return min([previous, *(row.start_at for row in broken_items(db, messages, rows))])


def read_progress(db: Session, messages: Messages, workflow_id: int, revision: int, start: datetime) -> Progress:
    rows = extraction_items(db, workflow_id, revision, Run.at >= start)
    progress = Progress(defaultdict(dict), defaultdict(dict), {row[0].id for row in broken_items(db, messages, rows)})
    for queued, closed, _ in rows:
        item, node = queued.proposal, queued.node_id
        for key in item["input_ids"]:
            if closed:
                progress.done[node][key] = "valid"
            elif not unanswered(queued) and queued.id not in progress.broken:
                progress.done[node].setdefault(key, item["status"])
            progress.attempts[node][key] = max(progress.attempts[node].get(key, 0), item.get("attempts", 0))
    return progress


def supersede(db: Session, workflow_id: int, revision: int, start: datetime, run_id: int, pending: list[dict], broken: set[int]):
    """Leave one open item per group: the one from the run that just read it."""
    now = now_utc()
    groups = [(item["node_id"], set(item["proposal"]["input_ids"])) for item in pending]
    for item, closed, _ in extraction_items(db, workflow_id, revision, Run.at >= start, Run.id != run_id):
        busy = item.started_at and not item.finished_at and now < item.started_at + timedelta(minutes=1)
        if not closed and not busy and (unanswered(item) or item.id in broken) and any(
                node == item.node_id and set(item.proposal["input_ids"]) & keys for node, keys in groups):
            item.started_at, item.finished_at = None, now


def queued_in_full(db: Session, workflow_id: int, revision: int, run_id: int, logic: list[dict]) -> bool:
    """An order extraction that read every group. Unclear results wait in the review queue, not in the window."""
    steps = [entry for entry in logic if entry["kind"] == "extract"]
    if not steps or any(entry["kind"] not in ("source", "extract") for entry in logic) or any(
            entry.get("coverage", {}).get("incomplete") for entry in logic if entry["kind"] == "source") or any(
            item["task"] != "order" for entry in steps for item in entry.get("proposals", [])):
        return False
    return not any(unanswered(row[0]) and not row.closed
                   for row in extraction_items(db, workflow_id, revision, Run.id == run_id))


def previous_success(db, workflow, window, now, *, scheduled=False):
    """Where the next window starts: the last complete read, else the first period never read in full."""
    if window.period != "since_success" or workflow is None:
        return None
    received = select(Delivery.run_id).where(Delivery.run_id == Run.id, Delivery.status.in_(CONFIRMED)).exists()
    query = select(Run.id, Run.at, Run.start_at, Run.matched_count, Run.logic, Job.status, received).outerjoin(Job, Job.run_id == Run.id).where(
        Run.workflow_id == workflow.id, Run.revision == workflow.revision, Run.at < now,
        Job.id.is_not(None) if scheduled else Job.id.is_(None),
    ).order_by(Run.at.desc()).execution_options(yield_per=20)
    remembers = db.get(WorkspaceWorkflow, workflow.id) is not None and extracts_orders_only(
        Definition.model_validate(workflow.definition).nodes)
    unread = None
    for run_id, at, start, count, logic, job_status, sent in db.execute(query):
        if remembers and queued_in_full(db, workflow.id, workflow.revision, run_id, logic):
            return at
        # A scheduled report that no destination took stays in the next window. Once one has it, repeating
        # the period would send it twice there, so the others catch up through their own receipts.
        if processing_status(count, logic) in READ_IN_FULL and (not scheduled or sent or job_status in READ_IN_FULL):
            return at
        unread = min(unread or start, start)
    return unread


@router.post("/windows/preview")
def preview_window(window: Window, schedule: ScheduleInput | None = None, workflow_id: int | None = None, user: str = Depends(require_editor)):
    now = now_utc()
    with get_db() as db:
        workflow = owned(db, user, workflow_id, write=True) if workflow_id else None
        if schedule:
            now = next_occurrence(schedule, now)
        previous = previous_success(db, workflow, window, now, scheduled=schedule is not None)
        start, end = window.bounds(now, previous)
        return {"start": utc_string(start), "end": utc_string(end), "timezone": window.timezone,
                "first": window.period == "since_success" and previous is None}


def scheduled_ranges(db, job, window, previous=None):
    if job.sources and job.sources.get("ranges"):
        return [tuple(datetime.fromisoformat(t) for t in pair) for pair in job.sources["ranges"]]
    ends = []
    if job.slot_reason == "coalesce":
        ends = list(db.scalars(select(Job.due_at).where(
            Job.workflow_id == job.workflow_id, Job.generation == job.generation,
            Job.merged_into_at == job.due_at, Job.status == "merged",
        ).order_by(Job.due_at)))
    ranges = []
    for due in [*ends, job.due_at]:
        start, end = window.bounds(due, previous)
        if ranges and ranges[-1][1] >= start:
            left, right = ranges.pop()
            start, end = min(start, left), max(end, right)
        ranges.append((start, end))
    return ranges


def frozen_pages(db, job, messages, ranges, keyword):
    """Stream a single ordered snapshot. Persist membership without buffering all IDs."""
    existing = db.scalar(select(func.count()).select_from(JobPage).where(JobPage.job_id == job.id))
    if existing:
        if job.input_count is None:  # P1.5 checkpoint
            job.input_count = sum(len(page) for page in db.scalars(select(JobPage.message_ids).where(
                JobPage.job_id == job.id).execution_options(yield_per=8)))
        return existing, job.input_count
    query = ordered_matches(messages, ranges[0][0], ranges[-1][1], keyword, ranges=ranges)
    count = total = 0
    with db.execute(query.execution_options(yield_per=BATCH_SIZE)) as cursor:
        for rows in cursor.partitions(BATCH_SIZE):
            chunk = [encode(row.channel_type, row.id) for row in rows]
            db.add(JobPage(job_id=job.id, position=count, message_ids=chunk))
            total += len(chunk)
            count += 1
            if count % 16 == 0:
                db.flush()
    if not count:
        db.add(JobPage(job_id=job.id, position=0, message_ids=[]))
    job.input_count = total
    job.last_progress_at = now_utc()
    return max(1, count), total


class BatchPaused(Exception):
    """The next worker can continue at the first uncommitted page."""


class InputLimit(Exception):
    """A model cannot safely consume a compact dataset in place of its source."""


def process_pages(claim, workflow_id, messages, terms, page_count, compact):
    deadline = monotonic() + BATCH_SLICE_SECONDS
    with get_db() as db:
        cursor = claim.lock(db, workflow_id).next_page
    while cursor < page_count:
        with get_db() as db:
            job = claim.lock(db, workflow_id)
            page = db.get(JobPage, (claim.job_id, cursor))
            if page.results is None:
                results = project_page(db, messages, page.message_ids, terms)
                if compact:
                    # A Dataset condition only needs presence for each distinct keyword.
                    page.results = sorted({index for _, indexes in results for index in indexes})
                else:
                    page.results = results
            cursor += 1
            job.next_page = cursor
            job.processed_count += len(page.message_ids)
            job.current_node, job.last_progress_at = "input", now_utc()
        if cursor < page_count and monotonic() >= deadline:
            raise BatchPaused


def projection_pages(db, job_id):
    """Read by the checkpoint primary key, including on drivers that buffer results."""
    after = -1
    query = select(JobPage.position, JobPage.message_ids, JobPage.results).where(
        JobPage.job_id == job_id).order_by(JobPage.position).limit(16)
    while rows := db.execute(query.where(JobPage.position > after)).all():
        for position, ids, results in rows:
            yield ids, results
            after = position


def read_projection(db, job_id, compact, terms):
    ids, projections, matched = [], [], set()
    for page, results in projection_pages(db, job_id):
        if not compact:
            ids.extend(page)
            projections.extend(results)
        else:
            ids.extend(page[:max(0, RESULT_LIMIT - len(ids))])
            # Older checkpoint pages can still contain the original per-message projections.
            for item in results:
                matched.update(item[1] if isinstance(item, list) else [item])
    return ids, projections, {terms[i] for i in matched}


def frozen_members(db, job_id, channel_type):
    """The row ids of one channel type among a job's frozen keys."""
    function = "json_array_elements_text" if db.get_bind().dialect.name == "postgresql" else "json_each"
    items = getattr(func, function)(JobPage.message_ids).table_valued("value")
    value = items.c.value
    if channel_type == "line":
        row_id, kind = value.cast(Integer), not_(value.like("%:%"))
    else:
        prefix = PREFIXES[channel_type] + ":"
        row_id, kind = func.substr(value, len(prefix) + 1).cast(Integer), value.like(prefix + "%")
    return select(row_id).select_from(JobPage).join(items, true()).where(JobPage.job_id == job_id, kind).subquery()


def count_frozen_rooms(db, messages, job_id, expected):
    """Recheck every frozen message and count distinct rooms in the database."""
    # Frozen pages are disjoint. Join directly to avoid PostgreSQL materializing
    # an unindexed IN subplan and scanning it for every channel message.
    def frozen(reader, statement):
        members = frozen_members(db, job_id, reader.channel_type)
        return statement.join(members, reader.id == members.c[0])

    count, rooms = messages.counts(db, join=frozen)
    if count != expected:
        raise SourceChanged()
    return rooms


def dataset_trace(root, children, ids, count, rooms, terms):
    """Evaluate the condition tree from exact aggregates, with only a preview of evidence."""
    trace = []

    def visit(node, selected, outcomes):
        taken = None
        if selected:
            taken = "true" if matches_dataset(node, count, terms, outcomes) else "false"
        branches = []
        for key in branches_for(node):
            active = key == taken
            branches.append({"key": key, "selected": active, "room_count": rooms if active else 0,
                             "message_count": count if active else 0, "message_ids": ids if active else []})
        trace.append({"node_id": node.id, "kind": node.kind, "input_count": rooms if selected else 0,
                      "scope": node.scope, "condition_group": bool(node.conditions), "skipped": not selected, "branches": branches})
        for key in branches_for(node):
            child = children.get((node.id, key))
            if child:
                visit(child, key == taken, {**outcomes, node.id: key})

    if root:
        visit(root, True, {})
    return trace


def decision_context(messages) -> tuple[str, int]:
    context = []
    complete = 0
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
        complete += int(line == prefix + body)
        context.append(line)
        customer_text |= message.role == "user"
        remaining -= len(line.encode("utf-8")) + 1
        if remaining <= 1 or len(context) == 6:
            break
    return ("\n".join(reversed(context)), complete) if customer_text else ("", 0)


def condition_matches(node: Condition, selected_ids: set[int], hits: dict[int, set[str]], outcomes: dict[str, str]) -> bool:
    terms = {term for key in selected_ids for term in hits.get(key, ())}
    return matches_dataset(node, len(selected_ids), terms, outcomes)


def matches_dataset(node, count, terms, outcomes):
    if node.conditions is None:
        return count >= node.minimum

    def matches(rule: ConditionRule) -> bool:
        if isinstance(rule, MessageCountRule):
            return count >= rule.minimum
        if isinstance(rule, KeywordRule):
            term = rule.term.casefold()
            found = term in terms
            return found if rule.match == "contains" else not found
        return outcomes.get(rule.node_id) == rule.branch

    evaluate = all if node.conditions.operator == "all" else any
    return evaluate(matches(rule) for rule in node.conditions.rules)


def action_preview(report: dict, workflow_name: str) -> dict:
    return {"status": "preview", "arguments": {
        "workflow_name": workflow_name, "message_count": len(report["input_ids"]),
        "report": (json.dumps(report["rows"], ensure_ascii=False) if "rows" in report
                   else "\n".join(point["text"] for point in report["points"])),
    }, "input_ids": report["input_ids"]}


def action_entry(action: Action, parent: dict | None, branch: str, workflow_name: str) -> dict:
    """What an Action would send, from the saved result of the node before it."""
    entry = {"node_id": action.id, "kind": "action", "skipped": True, "branches": [],
             "input_count": parent["input_count"] if parent else 0}
    if parent is None or parent["skipped"]:
        return entry
    if parent["kind"] in ("summary", "table"):
        if parent["summary"]["status"] == "ready":
            entry.update(skipped=False, action=action_preview(parent["summary"], workflow_name))
        return entry
    output = next(item for item in parent["branches"] if item["key"] == branch)
    count = output.get("message_count", len(output["message_ids"]))
    entry["input_count"] = output["room_count"]
    if output["selected"] and count:
        entry.update(skipped=False, action={"status": "preview", "arguments": {
            "workflow_name": workflow_name, "message_count": count, "report": action.message,
        }, "input_ids": output["message_ids"]})
    return entry


def action_entries(definition: Definition, trace: list[dict], workflow_name: str, progress: NodeProgress) -> list[dict]:
    done = {entry["node_id"]: entry for entry in trace}
    origin = {edge.target: (edge.source, edge.branch) for edge in definition.edges}
    entries = []
    for action in workflow_actions(definition):
        parent, branch = origin[action.id]
        entry = action_entry(action, done.get(parent), branch, workflow_name)
        if not entry["skipped"]:
            progress(action.id, "running", [])
        progress(action.id, *completed_node(entry))
        entries.append(entry)
    return entries


async def execute_logic(root, children, rooms, excerpts: list[SourceExcerpt], progress: NodeProgress,
                        outcomes: dict[str, str] | None = None, *, hits, facts=None, context_rows=None, earlier=None, read=None):
    facts, earlier = facts or {}, earlier or {}
    trace = []
    clock = asyncio.get_running_loop().time
    deadline = clock() + 18
    model_deadline = clock() + MODEL_TIME_LIMIT
    decisions = summaries = 0

    async def classify(context, node: Choice | Semantic):
        nonlocal decisions
        if not context:
            return "uncertain"
        budget = deadline - asyncio.get_running_loop().time()
        if decisions >= DECISION_CALL_LIMIT or budget <= 0:
            return "error"
        decisions += 1
        try:
            async with asyncio.timeout(budget):
                if isinstance(node, Choice) and node.decision is not None:
                    return await classify_workflow_context(context, choice=node.decision) or "uncertain"
                rule = node.rule if isinstance(node, Semantic) else None
                return await classify_workflow_context(context, rule) or "uncertain"
        except (DecisionUnavailable, TimeoutError):
            return "error"

    joins = defaultdict(list)
    original = rooms

    def subset(source, members):
        result = {}
        for room, (keys, context, complete) in source.items():
            retained = [key for key in keys if key in members]
            if retained:
                if len(retained) != len(keys) and context_rows:
                    context, complete = decision_context([context_rows[key] for key in retained])
                result[room] = retained, context, complete
        return result

    async def visit(node, selected, outcomes, *, skipped=False, rooms=rooms):
        merge_failed = False
        if isinstance(node, Merge):
            incoming = joins[node.id]
            incoming.append({key for room in selected for key in rooms[room][0]})
            if len(incoming) < sum(child.id == node.id for child in children.values()):
                return
            rooms = subset(original, set().union(*incoming))
            selected, outcomes = list(rooms), {}
            merge_failed = node.empty == "fail" and not all(incoming)
            skipped = (not all(incoming) if node.empty == "stop" else not selected) and not merge_failed
        nonlocal summaries, decisions
        if not skipped:
            progress(node.id, "running", [])
        if isinstance(node, (Summary, Table)):
            entry = {"node_id": node.id, "kind": node.kind, "input_count": len(selected), "skipped": skipped, "branches": []}
            if not skipped and isinstance(node, Table):
                selected_ids = {key for room in selected for key in rooms[room][0]}
                ids = [key for key in hits.order if key in selected_ids]
                for attempt in range(node.retries + 1):
                    entry["attempts"] = attempt + 1
                    try:
                        aggregate = orders.report if node.field in orders.SALES else table_report
                        entry["summary"], missing = aggregate(node, ids, facts)
                        if missing:
                            entry["coverage"] = {"total": len(ids), "incomplete": missing,
                                                 "reasons": {"missing_identity_or_field": missing}}
                        break
                    except (TimeoutError, OSError):
                        if attempt == node.retries:
                            entry["summary"] = {"status":"unavailable", "limited":False, "input_ids":[], "points":[]}
                        else:
                            await asyncio.sleep(0.1 * (attempt + 1))
            elif not skipped:
                selected_ids = {key for room in selected for key in rooms[room][0]}
                inputs = [item for item in excerpts if item["id"] in selected_ids]
                remaining = model_deadline - clock()
                exhausted = summaries >= SUMMARY_CALL_LIMIT or remaining <= 0
                if inputs and not exhausted:
                    summaries += 1
                    try:
                        async with asyncio.timeout(remaining):
                            entry["summary"] = await summarize(inputs, language=node.language, focus=node.focus)
                    except TimeoutError:
                        exhausted = True
                if not inputs or exhausted:
                    entry["summary"] = {"status": "unavailable" if inputs else "no_evidence", "input_ids": [],
                                        "limited": False, "points": []}
                report = entry["summary"]
                failed = report["status"] in {"unavailable", "invalid_response"}
                complete = 0
                chars = MAX_INPUT_CHARS
                used = set(report["input_ids"])
                for item in inputs:
                    if item["id"] in used and not failed:
                        size = len(item["text"])
                        complete += int(0 < size <= min(MAX_EXCERPT_CHARS, chars))
                        chars -= min(size, MAX_EXCERPT_CHARS, chars)
                if inputs and complete < len(inputs):
                    if not failed:
                        report["limited"] = True
                    reason = "budget" if exhausted else "model_error" if failed else "context"
                    entry["coverage"] = {"total": len(inputs), "incomplete": len(inputs) - complete,
                                         "reasons": {reason: len(inputs) - complete}}
            trace.append(entry)
            progress(node.id, *completed_node(entry))
            report = entry.get("summary")
            files = children.get((node.id, "artifacts"))
            if isinstance(files, Artifacts):
                file_entry = {"node_id": files.id, "kind": "artifacts", "input_count": len(selected),
                              "skipped": not report or report["status"] != "ready", "branches": []}
                if not file_entry["skipped"]:
                    file_entry["artifacts"] = {"input_ids": report["input_ids"], "formats": files.formats}
                else:
                    progress(files.id, "skipped", [])
                trace.append(file_entry)
            return

        branches = {branch: [] for branch in branches_for(node)}
        labels = {option.key: option.label for option in node.decision.options} if isinstance(node, Choice) and node.decision else {}
        taken = None
        routed_rooms = {}
        incomplete = defaultdict(int)
        iterations = 0
        proposals = []
        if not skipped:
            if isinstance(node, (Extract, Condition, Split, Merge, Loop, Wait, Stop)):
                selected_rooms = {room: rooms[room] for room in selected}
                keys = [key for room in selected for key in rooms[room][0]]
                routed = defaultdict(set)
                if isinstance(node, Extract):
                    groups = defaultdict(list)
                    for room in selected:
                        for key in rooms[room][0]:
                            fact = facts.get(key, {})
                            if fact.get("sender") == "customer":
                                groups[room, fact.get("customer") or key].append(key)
                            elif not fact.get("sender"):
                                incomplete["missing_identity_or_field"] += 1
                    done = read.done[node.id] if read else {}
                    served = list(groups.items())
                    if read:
                        # The longest waiting message goes first, so the call limit starves nobody.
                        place = {key: index for index, key in enumerate(hits.order)}
                        served.sort(key=lambda pair: -max((place[key] for key in pair[1] if key not in done), default=0))
                    for group, members in served:
                        for key in members:
                            if key in done:
                                routed[done[key]].add(key)
                                if done[key] != "valid":
                                    incomplete["context"] += 1
                        fresh = [key for key in members if key not in done]
                        if not fresh:
                            continue
                        older = [key for key in members[members.index(fresh[-1]):] if key in done
                                 and facts[key].get("message_type") == "text" and (context_rows[key].text or "").strip()
                                 ] + earlier.get(group, [])
                        proposal, calls = await business.read_group(
                            node, fresh, older, facts, context_rows,
                            lambda used=decisions: 0 if used >= DECISION_CALL_LIMIT else model_deadline - clock())
                        decisions += calls
                        if read and proposal["status"] == "invalid":
                            proposal["attempts"] = 1 + max(read.attempts[node.id].get(key, 0) for key in fresh)
                        proposals.append(proposal)
                        status = proposal["status"]
                        if proposal.get("deferred"):
                            incomplete["budget"] += len(fresh)
                        elif status != "valid":
                            incomplete["model_error" if status != "uncertain" else "context"] += len(fresh)
                        routed[status].update(fresh)
                elif isinstance(node, Condition):
                    routed, missing = partition(node, selected_rooms, hits, facts, outcomes)
                    if missing:
                        incomplete["missing_identity_or_field"] = missing
                    if node.scope == "dataset":
                        taken = next(iter(routed), None)
                elif isinstance(node, Split):
                    if node.mode == "copy":
                        routed = {"left": set(keys), "right": set(keys)}
                    else:
                        for key in keys:
                            sender = facts.get(key, {}).get("sender")
                            if not sender:
                                incomplete["missing_identity_or_field"] += 1
                            else:
                                routed["customer" if sender == "customer" else "reply"].add(key)
                elif isinstance(node, Loop):
                    # Iterate in source order, including the message that satisfies the stop predicate.
                    members = set(keys)
                    ordered = [key for key in hits.order if key in members]
                    for offset in range(0, len(ordered), node.batch_size):
                        if iterations == node.max_iterations:
                            routed = {"error": members}
                            break
                        iterations += 1
                        stop = False
                        for key in ordered[offset:offset + node.batch_size]:
                            routed["done"].add(key)
                            if node.until and node.until.casefold() in hits.get(key, ()):
                                stop = True
                                break
                        if stop:
                            break
                elif isinstance(node, (Wait, Merge)):
                    if isinstance(node, Wait):
                        await asyncio.sleep(node.seconds)
                    taken = "error" if merge_failed else "done"
                    routed[taken] = set(keys)
                for branch, members in routed.items():
                    routed_rooms[branch] = subset(selected_rooms, members)
                    branches[branch] = list(routed_rooms[branch])
            else:
                for key in selected:
                    ids, context, complete = rooms[key]
                    exhausted = decisions >= DECISION_CALL_LIMIT or clock() >= deadline
                    outcome = await classify(context, node)
                    if outcome not in branches:
                        outcome = "error"
                    if outcome == "error":
                        incomplete["budget" if exhausted else "model_error"] += len(ids)
                    elif complete < len(ids):
                        incomplete["context"] += len(ids) - complete
                    branches[outcome].append(key)
        trace.append({
            "node_id": node.id, "kind": node.kind, "input_count": len(selected), "skipped": skipped,
            **({"proposals": proposals} if isinstance(node, Extract) else {}),
            **({"iterations": iterations} if isinstance(node, Loop) else {}),
            **({"scope": node.scope} if isinstance(node, Condition) else {}),
            **({"condition_group": True} if isinstance(node, Condition) and node.conditions and (
                len(node.conditions.rules) != 1 or not isinstance(node.conditions.rules[0], MessageCountRule)
            ) else {}),
            "branches": [{"key": branch, "selected": branch == taken or bool(keys),
                          **({"label": labels[branch]} if branch in labels else {}),
                          "room_count": len(keys), "message_ids": [key for room in keys for key in routed_rooms.get(branch, rooms)[room][0]]}
                         for branch, keys in branches.items()],
        })
        if incomplete:
            trace[-1]["coverage"] = {"total": sum(len(rooms[key][0]) for key in selected),
                                     "incomplete": sum(incomplete.values()), "reasons": dict(incomplete)}
        progress(node.id, *completed_node(trace[-1]))
        for branch, keys in branches.items():
            child = children.get((node.id, branch))
            if child is not None:
                await visit(child, keys, {**outcomes, node.id: branch}, skipped=skipped or (branch != taken and not keys),
                            rooms=routed_rooms.get(branch, rooms))

    await visit(root, list(rooms), outcomes or {})
    return trace


def utc_string(value: datetime) -> str:
    return value.replace(tzinfo=timezone.utc).isoformat()


def complete_inputs(trace):
    # Renderer errors are independent of the completeness of the underlying evidence.
    return all(completed_node(entry)[0] not in {"failed", "partial"}
               for entry in trace if entry["kind"] != "artifacts")


def build_artifacts(trace, definition, name, at, progress, *, workflow_id, workspace_id, revision, ranges, messages) -> dict[str, bytes]:
    node_result = next((node for node in trace if node.get("artifacts")), None)
    if node_result is None:
        return {}
    if not complete_inputs(trace):
        node_result.pop("artifacts")
        node_result["skipped"] = True
        progress(node_result["node_id"], "skipped", [])
        return {}
    progress(node_result["node_id"], "running", [])
    entry = node_result["artifacts"]
    summary_id = next(edge.source for edge in definition.edges if edge.target == node_result["node_id"])
    summary = next(node for node in definition.nodes if node.id == summary_id and isinstance(node, (Summary, Table)))
    data = next(node["summary"] for node in trace if node["node_id"] == summary_id)
    output = next(n for n in definition.nodes if n.id == node_result["node_id"])
    window = next(n for n in definition.nodes if isinstance(n, Window))
    columns = (summary.group_by, f"{summary.metric}({summary.field})") if isinstance(summary, Table) else None
    evidence = set(data["input_ids"])
    keys = list(dict.fromkeys(key for point in data["points"] for key in point["message_ids"]
                              if key in evidence))[:MAX_LINKS]
    with get_db() as db:
        records = messages.records(db, keys)
    report = compose_report(name, at, summary.language, data, output.template, columns=columns, ranges=ranges,
                            zone=window.timezone, accounts=len(messages.parts), workflow_id=workflow_id,
                            workspace_id=workspace_id, revision=revision, citations={key: records[key] for key in keys if key in records})
    files = {}
    errors = []
    limits = {}
    for fmt in dict.fromkeys(entry.pop("formats")):
        try:
            content = RENDERERS[fmt](report)
            if len(content) > MAX_FILE_BYTES:
                raise ReportTooLarge()
            if not content:
                errors.append(fmt)
                continue
            files[fmt] = content
        except ReportTooLarge as error:
            errors.append(fmt)
            limits[fmt] = error.reason
        except Exception as error:
            logger.warning("ConvoFlow artifact renderer %s failed: %s", fmt, type(error).__name__)
            errors.append(fmt)
    entry["files"] = [{"format": fmt, "size": len(content)} for fmt, content in files.items()]
    entry["failed"] = errors
    if limits:
        entry["oversized"] = list(limits)
        entry["limits"] = limits
    progress(node_result["node_id"], *completed_node(node_result))
    return files


def artifact_result(row: Run, visible_ids: set[int]) -> dict | None:
    result = next((node.get("artifacts") for node in row.logic if node.get("artifacts")), None)
    if result is None:
        return None
    if not complete_inputs(row.logic):
        return {"status": "incomplete", "files": [], "failed": []}
    if not set(result["input_ids"]) <= visible_ids:
        return {"status": "source_unavailable", "files": [], "failed": []}
    return {
        "status": "partial" if result["failed"] else "ready",
        "files": result["files"],
        "failed": result["failed"],
        **({"limits": result["limits"]} if result.get("limits") else {}),
        **({"oversized": result["oversized"]} if result.get("oversized") else {}),
    }


def visible_entry(node: dict, visible_ids: set[int], delivery: dict | None = None) -> dict:
    public = {**node, "branches": [
        {**branch, "message_ids": [key for key in branch["message_ids"] if key in visible_ids]}
        for branch in node["branches"]
    ]}
    if "proposals" in node:
        public["proposals"] = [
            {k:v for k,v in item.items() if k not in ("fingerprint", "input_ids", "subject", "context_ids", "attempts")}
            if set(item["input_ids"]) <= visible_ids else {"status":"source_unavailable"}
            for item in node["proposals"]]
    if summary := node.get("summary"):
        # A removed input could have contributed to uncited details in the prose.
        # Suppress the whole report rather than exposing any of that input.
        if not set(summary["input_ids"]) <= visible_ids:
            public["summary"] = {"status": "source_unavailable", "points": [], "limited": summary["limited"]}
        else:
            public["summary"] = {key: value for key, value in summary.items() if key not in ("input_ids", "versions")}
    if action := node.get("action"):
        if set(action["input_ids"]) <= visible_ids:
            public["action"] = {"status": "preview", **(delivery or {}), "arguments": action["arguments"]}
        else:
            public["action"] = {"status": "source_unavailable"}
    return public


def entry_message_ids(node: dict) -> set[int]:
    ids = {key for branch in node["branches"] for key in branch["message_ids"]}
    for item in node.get("proposals", []):
        ids.update(item["input_ids"])
    for part in ("summary", "action"):
        if part in node:
            ids.update(node[part]["input_ids"])
    return ids


def visible_node_results(row: Run, visible_ids: set[int], receipts: dict[str, dict]):
    unsent = {"status": "incomplete"} if processing_status(row.matched_count, row.logic) != "succeeded" else None
    return [{**visible_entry(node, visible_ids, receipts.get(node["node_id"], unsent)),
             **({"artifacts": artifact_result(row, visible_ids)} if "artifacts" in node else {})} for node in row.logic]


def run_messages(db: Session, user: str, row: Run) -> Messages:
    """The run's evidence this user may open now: messages of recorded accounts they can still read."""
    return Messages(db, recorded_parts(db, user, db.get(WorkspaceWorkflow, row.workflow_id), run_record(row), strict=False))


def run_authority(db: Session, user: str, row: Run):
    scope = db.get(WorkspaceWorkflow, row.workflow_id)
    if scope:
        if row.channel_id != scope.channel_id:
            raise HTTPException(404, "Run not found.")
        return workflow_authority(db, user, scope)
    return source_channel(db, user, row.channel_id, None)


def run_info(db: Session, user: str, row: Run) -> dict:
    channel = run_authority(db, user, row)
    messages = run_messages(db, user, row)
    visible = visible_ids(db, messages, row.message_ids)
    cited = {key for node in row.logic for point in node.get("summary", {}).get("points", [])
             for key in point["message_ids"]}
    cited.update(key for node in row.logic for item in node.get("proposals", []) for key in item["evidence"])
    preview_set = set()
    for prefer_cited in (True, False):
        for key in row.message_ids:
            if len(preview_set) >= RESULT_LIMIT:
                break
            if key in visible and (key in cited) == prefer_cited:
                preview_set.add(key)
    preview_ids = [key for key in row.message_ids if key in preview_set]
    records = messages.records(db, preview_ids)
    receipts = {receipt.action_id: {"status": current_delivery_status(receipt), "attempts": receipt.attempts}
                for receipt in db.scalars(select(Delivery).where(Delivery.run_id == row.id))}
    logic = visible_node_results(row, visible, receipts)
    # Historical runs keep their own delivery mode even after editing the workflow.
    targets = {n["id"]: n["simulation"] for n in row.definition["nodes"]
               if n["kind"] == "action" and n.get("simulation")}
    for node in logic:
        if node.get("action") and node["node_id"] in targets:
            action = node["action"]
            action["simulation"] = (simulator.history(db, row.id, targets[node["node_id"]])
                                    if "arguments" in action else [])
    completed = {node["node_id"]: completed_node(node) for node in row.logic}
    window = next(n for n in row.definition["nodes"] if n["kind"] == "window")
    ranges = (row.sources or {}).get("ranges")
    end = datetime.fromisoformat(ranges[-1][1]) if ranges else row.at
    return {
        "id": row.id, "actor_id": row.actor_id, "revision": row.revision, "at": utc_string(row.at), "start_at": utc_string(row.start_at),
        "end_at": utc_string(end), "timezone": window.get("timezone", "Asia/Bangkok"),
        "matched_count": row.matched_count, "channel": channel.name,
        **({"unit":"order"} if any(n["kind"] == "table" and n.get("field") in orders.SALES
                                   for n in row.definition["nodes"]) else {}),
        "status": processing_status(row.matched_count, row.logic),
        "logic": logic,
        "node_progress": [
            {"node_id": node["id"], "status": status, "branches": branches}
            for node in row.definition["nodes"]
            for status, branches in [completed.get(node["id"], ("succeeded", []) if node["kind"] in
                                                  {"manual", "source", "window", "keyword"} else ("skipped", []))]
        ],
        "messages": message_refs(preview_ids, records),
    }


def message_refs(ids: list[Key], records: dict) -> list[dict]:
    return [{"id": key, "text": record["text"][:600], "at": utc_string(record["at"]), "room": record["room"],
             "kind": record["kind"], "href": record["href"]}
            for key in ids if (record := records.get(key)) is not None]


def now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@router.post("/workflows/{workflow_id}/runs", status_code=201)
def run(workflow_id: int, request: RunRequest, user: str = Depends(get_current_user)):
    return build_run(workflow_id, request.revision, user, now_utc())


@router.post("/workflows/{workflow_id}/runs/stream")
async def run_stream(workflow_id: int, request: RunRequest, user: str = Depends(get_current_user)):
    async def events():
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[dict] = asyncio.Queue()
        active: set[str] = set()

        def emit(event):
            loop.call_soon_threadsafe(queue.put_nowait, event)

        def progress(node_id, status, branches):
            if status == "running":
                active.add(node_id)
            else:
                active.discard(node_id)
            emit({"type": "node", "node_id": node_id, "status": status, "branches": branches})

        def execute():
            try:
                result = build_run(workflow_id, request.revision, user, now_utc(), progress)
            except Exception as error:
                for node_id in tuple(active):
                    progress(node_id, "failed", [])
                detail = "Workflow execution failed."
                if isinstance(error, HTTPException) and isinstance(error.detail, str):
                    detail = error.detail
                else:
                    logger.error("ConvoFlow execution failed: %s", type(error).__name__)
                emit({"type": "error", "detail": detail})
            else:
                emit({"type": "result", "run": result})

        worker = asyncio.create_task(asyncio.to_thread(execute))
        try:
            while True:
                event = await queue.get()
                yield json.dumps(event, ensure_ascii=False) + "\n"
                if event["type"] != "node":
                    break
        finally:
            # The run saves its normal result even if the browser closes the stream.
            await asyncio.shield(worker)

    return StreamingResponse(events(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-store, no-transform", "X-Accel-Buffering": "no"})


def require_current_schedule(db: Session, workflow: Workflow, generation: str, actor_id: int | None, *, deliver=False):
    schedule = db.get(Schedule, workflow.id)
    if (not schedule or not schedule.enabled or schedule.revision != workflow.revision or schedule.generation != generation):
        raise RevisionChanged(409, "Scheduled run is no longer current.")
    if ((actor_id is not None and schedule.run_as_id != actor_id) or (deliver and not schedule.deliver)):
        raise HTTPException(409, "Scheduled run is no longer authorized.")


class PredicateHits(dict):
    def __init__(self, ids):
        super().__init__()
        self.order = ids


def needs_facts(node):
    if isinstance(node, (Table, Extract)):
        return True
    if isinstance(node, Split):
        return node.mode == "sender"
    return isinstance(node, Condition) and (node.scope in ("channel", "customer", "order") or (
        node.conditions and any(isinstance(rule, CompareRule) and rule.field != "count" for rule in node.conditions.rules)))


def needs_detail(node):
    if isinstance(node, (Extract, Table, Split, Merge, Loop, Stop, Wait)):
        return True
    return (not isinstance(node, Condition) and isinstance(node, (Extract, Semantic, Choice, Summary))) or (
        isinstance(node, Condition) and (node.scope != "dataset" or node.conditions and (
            node.conditions.operator == "switch" or any(isinstance(r, CompareRule) or r.negate for r in node.conditions.rules))))


def load_rooms(db: Session, messages: Messages, ids: list[Key], nodes, projections=None):
    terms = keyword_terms(nodes)
    if projections is None:
        projections = [result for page in pages(ids) for result in project_page(db, messages, page, terms)]
    by_room = defaultdict(list)
    hits = PredicateHits(ids)
    for key, (room_id, matched) in zip(ids, projections, strict=True):
        by_room[room_id].append(key)
        if matched:
            hits[key] = {terms[index] for index in matched}

    # Merge all pages before running a condition or calling a model. A page boundary
    # must never produce a second decision for the same conversation.
    facts, context_rows = {}, {}
    if any(needs_facts(node) for node in nodes):
        for page in pages(ids):
            facts.update(event_facts(db, messages, page))
    contexts = defaultdict(list)
    excerpts = []
    want_summary = any(isinstance(node, Summary) for node in nodes)
    want_context = any(isinstance(node, (Extract, Choice, Semantic)) for node in nodes)
    want_table = any(isinstance(node, Table) for node in nodes)
    if want_summary or want_context or want_table:
        for page in pages(ids):
            records = messages.rows(db, page, ("room", "role", "text"))
            if len(records) != len(page):
                raise SourceChanged()
            for key in page:
                message = records[key]
                if want_table and key in facts:
                    facts[key].update(conversation=encode(message.channel_type, message.room),
                                      characters=len(message.text or ""))
                if want_context:
                    context_rows[key] = message
                room = encode(message.channel_type, message.room)
                if want_summary:
                    excerpts.append({"id": key, "role": message.role,
                                     "text": message.text.strip()[:MAX_EXCERPT_CHARS + 1]})
                if want_context and len(contexts[room]) < 6 and message.text.strip():
                    contexts[room].append(message)
    rooms = {key: (keys, *(decision_context(contexts[key]) if want_context else ("", 0)))
             for key, keys in by_room.items()}
    return rooms, excerpts, hits, facts, context_rows


def earlier_messages(db: Session, messages: Messages, window, keyword, nodes, start: datetime, rooms, facts, context_rows) -> dict:
    """What the same customers wrote in the same rooms during the day before an incremental window, newest first.

    An order and its confirmation can fall in different runs. Only customers with new messages are looked up.
    """
    if window.period != "since_success" or (keyword and keyword.words) or not any(
            isinstance(node, Extract) and node.task == "order" for node in nodes):
        return {}
    current = {(room, facts[key]["customer"]) for room, (keys, *_) in rooms.items() for key in keys
               if facts.get(key, {}).get("sender") == "customer" and facts[key].get("customer")}
    wanted = defaultdict(list)
    for channel_type, room in map(decode, {room for room, _ in current}):
        wanted[channel_type].append(room)
    if not wanted:
        return {}
    rows = db.execute(messages.ordered(lambda reader: [
        reader.at >= start - EARLIER_CONTEXT, reader.at < start, reader.role == "user",
        reader.room.in_(wanted.get(reader.channel_type, []))]).limit(TRACE_LIMIT)).all()
    earlier = defaultdict(list)
    for page in pages([encode(row.channel_type, row.id) for row in rows]):
        found = dict(event_facts(db, messages, page))
        records = messages.rows(db, page, ("room", "role", "text"))
        for key in page:
            fact, record = found.get(key), records.get(key)
            if not fact or not record or fact["message_type"] != "text" or not (record.text or "").strip():
                continue
            group = encode(record.channel_type, record.room), fact["customer"]
            if group in current:
                facts[key], context_rows[key] = fact, record
                earlier[group].append(key)
    return earlier


def build_run(workflow_id: int, expected_revision: int, user: str, now: datetime, progress: NodeProgress = ignore_progress,
              *, schedule_generation: str | None = None, actor_id: int | None = None,
              claim: BatchClaim | None = None):
    with get_db() as db:
        workflow = owned(db, user, workflow_id, write=True)
        scope = db.get(WorkspaceWorkflow, workflow.id)
        if workflow.revision != expected_revision:
            raise RevisionChanged(409, "Workflow changed. Reload before running.")
        definition = load_definition(workflow.definition, scope)
        source, window, keyword, logic_root, connections = graph_steps(definition)
        batch_report = any(isinstance(n, Table) for n in definition.nodes) and not any(
            isinstance(n, (Extract, Summary, Semantic, Choice)) for n in definition.nodes)
        if schedule_generation is not None:
            require_current_schedule(db, workflow, schedule_generation, actor_id)
        reading = read_source(db, user, source, scope)
        if not reading.parts:
            raise HTTPException(404, "Source account not found")
        # A scheduled send reports a refused destination on its own receipt and still serves the others.
        tolerate = bool(claim) and bool(db.scalar(select(Job.deliver).where(Job.id == claim.job_id)))
        refused = verify_actions(db, user, definition, scope, tolerate=tolerate)
        record = reading.record()
        parts = reading.parts
        if claim:
            job = claim.lock(db, workflow_id)
            if job.sources is None:
                job.sources = record
            elif job.sources != record:
                # A resumed slot reads the accounts it froze, even if a rule now matches more or fewer.
                record = job.sources
                parts = recorded_parts(db, user, scope, record)
        sales = sales_graph(definition)
        if sales and not scope:
            raise HTTPException(422, "Order reports require a workspace.")
        messages = Messages(db, parts)
        entry = source_entry(source, record)
        trigger = next(node for node in definition.nodes if isinstance(node, Manual))
        progress(trigger.id, "running", [])
        progress(trigger.id, "succeeded", [])
        progress(source.id, "running", [])
        progress(source.id, *(completed_node(entry) if entry else ("succeeded", [])))
        progress(window.id, "running", [])
        previous = previous_success(db, workflow, window, now, scheduled=bool(claim))
        incremental = scope is not None and window.period == "since_success" and extracts_orders_only(definition.nodes)
        if incremental and previous:
            previous = reopened_from(db, messages, workflow.id, workflow.revision, previous)
        start, end = window.bounds(now, previous)
        if keyword:
            # The query applies both filters together. With a keyword node, it owns the query.
            progress(window.id, "succeeded", [])
            progress(keyword.id, "running", [])
        authorized_id = principal(db, user).id
        workflow_key, revision, snapshot, name = workflow.id, workflow.revision, workflow.definition, workflow.name
        report_workspace = scope.workspace_id if scope else None
        if claim:
            ranges = scheduled_ranges(db, job, window, previous)
            start, end = ranges[0][0], ranges[-1][1]
            if window.period != "rolling":
                record = {**record, "ranges": [[a.isoformat(), b.isoformat()] for a, b in ranges]}
                job.sources = record
        else:
            ranges = [(start, end)]
        if sales:
            sales_rows = orders.ledger(db, scope.workspace_id, parts, ranges)
            ids = list(dict.fromkeys(item["anchor"] for item in sales_rows.values()))
            total = len(sales_rows)
            proof = {k for item in sales_rows.values() for k in item["proof"]}
            if len(proof) > REPORT_LIMIT:
                if claim:
                    raise InputLimit()
                raise HTTPException(413, "Narrow the order report window.")
            if visible_ids(db, messages, list(proof)) != proof:
                raise SourceChanged()
        elif claim:
            page_count, total = frozen_pages(db, job, messages, ranges, keyword)
        else:
            trace = []
            if batch_report:
                query = ordered_matches(messages, start, end, keyword).limit(REPORT_LIMIT + 1)
                ids = [encode(row.channel_type, row.id) for row in
                       db.execute(query.execution_options(yield_per=BATCH_SIZE))]
                total = len(ids)
                if total > REPORT_LIMIT:
                    raise HTTPException(413, f"Report exceeds {REPORT_LIMIT} messages. Narrow the time range.")
            elif logic_root and all(isinstance(n, (Condition, Action)) for n in definition.nodes if isinstance(n, LOGIC_TYPES)):
                # Switch to a disk-backed projection without re-reading the source or losing the first page.
                cursor = db.execute(ordered_matches(messages, start, end, keyword).execution_options(yield_per=BATCH_SIZE))
                ids = [encode(r.channel_type, r.id) for r in cursor.fetchmany(TRACE_LIMIT + 1)]
                total = len(ids)
                if total > TRACE_LIMIT:
                    terms = keyword_terms(definition.nodes)

                    def manual_pages():
                        nonlocal total
                        for page in pages(ids):
                            yield page, project_page(db, messages, page, terms)
                        for batch in cursor.partitions(BATCH_SIZE):
                            page = [encode(r.channel_type, r.id) for r in batch]
                            total += len(page)
                            yield page, project_page(db, messages, page, terms)

                    ids, trace = paged_trace(db, messages, manual_pages(), logic_root, connections,
                                             terms, branches_for, RESULT_LIMIT)
            else:
                ids = read_matches(db, messages, start, end, keyword)
                total = len(ids)

    if batch_report and total > REPORT_LIMIT:
        raise InputLimit()
    if total > TRACE_LIMIT and not batch_report and any(
            isinstance(n, Condition) and n.scope == "order" for n in definition.nodes):
        if claim:
            raise InputLimit()
        raise HTTPException(413, "Narrow the order condition window.")
    compact = total > TRACE_LIMIT and not batch_report
    projections = None
    paged = compact and any(needs_detail(node) for node in definition.nodes)
    if claim and not sales:
        trace = []
        if paged and any(isinstance(node, LOGIC_TYPES) and not isinstance(node, (Condition, Action)) for node in definition.nodes):
            raise InputLimit()
        terms = keyword_terms(definition.nodes)
        process_pages(claim, workflow_id, messages, terms, page_count, compact and not paged)
        with get_db() as db:
            claim.lock(db, workflow_id)
        with get_db() as db:
            if paged:
                recorded_parts(db, user, db.get(WorkspaceWorkflow, workflow_id), record)
                ids, trace = paged_trace(db, messages, projection_pages(db, claim.job_id), logic_root,
                                         connections, terms, branches_for, RESULT_LIMIT)
            else:
                ids, projections, matched_terms = read_projection(db, claim.job_id, compact, terms)
    earlier, read = {}, None
    if logic_root is not None and not compact:
        with get_db() as db:
            current = owned(db, user, workflow_id, write=True)
            if current.revision != revision:
                raise RevisionChanged(409, "Workflow changed during processing.")
            recorded_parts(db, user, db.get(WorkspaceWorkflow, workflow_id), record)
            if claim:
                require_current_schedule(db, current, schedule_generation, actor_id)
                if len(visible_ids(db, messages, ids)) != len(ids):
                    raise SourceChanged()
            rooms, excerpts, hits, facts, context_rows = load_rooms(db, messages, ids, definition.nodes, projections)
            earlier = earlier_messages(db, messages, window, keyword, definition.nodes, start, rooms, facts, context_rows)
            if incremental:
                read = read_progress(db, messages, workflow_id, revision, start)
            if sales:
                rooms, hits, facts = orders.expand(sales_rows, rooms, hits, facts)
            elif scope and any(isinstance(n, Condition) and n.scope == "order" for n in definition.nodes):
                orders.attach(db, db.get(WorkspaceWorkflow, workflow_id).workspace_id, facts, end)
            if claim and ids and any(isinstance(node, (Extract, Semantic, Choice, Summary)) for node in definition.nodes):
                # Commit this boundary before any potentially billable call. Never replay an
                # interrupted model stage without a saved Run to establish what completed.
                claim.lock(db, workflow_id).model_started = True
    progress(keyword.id if keyword else window.id, "succeeded", [])
    if logic_root is not None and not compact:
        def track(node, status, branches):
            if claim and status == "running":
                with get_db() as db:
                    job = claim.lock(db, workflow_id)
                    job.current_node, job.last_progress_at = node, now_utc()
            progress(node, status, branches)

        trace = asyncio.run(execute_logic(logic_root, connections, rooms, excerpts, track, hits=hits, facts=facts, context_rows=context_rows,
                                          earlier=earlier, read=read))
        # Later access checks and evidence links cover the earlier messages a proposal used.
        ids = list(dict.fromkeys([*ids, *(key for entry in trace for item in entry.get("proposals", []) for key in item["input_ids"])]))
    if sales:
        orders.cite(trace, sales_rows)
    if batch_report and total > TRACE_LIMIT:
        # Keep complete input_ids on reports for every subsequent access check.
        for item in trace:
            for branch in item["branches"]:
                branch.setdefault("message_count", len(branch["message_ids"]))
                branch["message_ids"] = branch["message_ids"][:RESULT_LIMIT]
    trace += action_entries(definition, trace, name, progress)
    if entry:
        trace.insert(0, entry)
    if sales:
        ids = list(dict.fromkeys([*ids, *sorted(proof, key=str)]))
    files = build_artifacts(trace, definition, name, now, progress, workflow_id=workflow_id,
                            workspace_id=report_workspace, revision=revision, ranges=ranges, messages=messages)
    with get_db() as db:
        if compact and claim:
            room_count = count_frozen_rooms(db, messages, claim.job_id, total)
            if not paged:
                trace = ([entry] if entry else []) + dataset_trace(logic_root, connections, ids, total, room_count, matched_terms)
                trace += action_entries(definition, trace, name, progress)
        current = owned(db, user, workflow_id, lock=True, write=True)
        scope = db.get(WorkspaceWorkflow, current.id)
        if current.revision != revision:
            raise RevisionChanged(409, "Workflow changed while running. Run the latest revision.")
        if schedule_generation is not None:
            require_current_schedule(db, current, schedule_generation, actor_id)
            if len(visible_ids(db, messages, ids)) != len(ids):
                raise SourceChanged()
        recorded_parts(db, user, scope, record, lock=True)
        if scope:
            refused |= verify_actions(db, user, definition, scope, tolerate=tolerate)
        if principal(db, user).id != authorized_id:
            raise HTTPException(403, "Run authority changed.")
        if not claim and window.period != "rolling":
            record = {**record, "ranges": [[start.isoformat(), end.isoformat()]]}
        row = Run(workflow_id=workflow_key, actor_id=authorized_id, revision=revision, definition=snapshot,
                  at=now, start_at=start, channel_id=scope.channel_id if scope else source.channel_id,
                  thread_id=None if scope else source.thread_id, sources=record,
                  matched_count=total, message_ids=ids, logic=trace)
        db.add(row)
        db.flush()
        if scope:
            pending = [
                dict(workspace_id=scope.workspace_id, run_id=row.id, node_id=node["node_id"],
                     position=position, proposal=item)
                for node in trace for position, item in enumerate(node.get("proposals", []))
            ]
            if pending:
                db.execute(insert(orders.ReviewItem), pending)
                if read:
                    supersede(db, workflow_key, revision, start, row.id, pending, read.broken)
        if claim:
            job = claim.lock(db, workflow_id)
            if job.actor_id is not None and job.actor_id != authorized_id:
                raise HTTPException(403, "Job authority changed.")
            # The worker releases checkpoint pages after commit, outside channel locks.
            job.run_id = row.id
            for item in trace:
                if "action" in item and item["node_id"] in refused:
                    refuse_delivery(db, row, item["node_id"], authorized_id, claim.job_id)
            db.flush()
        db.add_all(ArtifactFile(run_id=row.id, format=fmt, content=content) for fmt, content in files.items())
        result = run_info(db, user, row)
        audit = dict(workflow_id=workflow_id, actor_id=authorized_id, revision=revision, run_id=row.id)
        if not claim:
            db.add(AuditEvent(**audit, at=now, stage="manual", status="started"))
        issue = next((entry["node_id"] for entry in trace if completed_node(entry)[0] in {"failed", "partial"}), None)
        db.add(AuditEvent(**audit, at=now_utc(), stage="run", status=result["status"], node_id=issue,
                          reason=logic_reason(trace) if issue else None, job_id=claim.job_id if claim else None))
        return result


@dataclass(frozen=True)
class Fresh:
    """The node reads the fixed chain's query directly."""


@dataclass(frozen=True)
class Upstream:
    entry: dict
    branch: str


@dataclass(frozen=True)
class Missing:
    node_id: str


@dataclass(frozen=True)
class Skipped:
    """The parent ran, but sent nothing down this node's branch, so a full run would skip the node."""
    parent_id: str


StepInput = Fresh | Upstream | Missing | Skipped


def latest_entry(db: Session, workflow_id: int, revision: int, node_id: str) -> dict | None:
    step = db.execute(select(StepRun.at, StepRun.entry).where(
        StepRun.workflow_id == workflow_id, StepRun.revision == revision, StepRun.node_id == node_id,
    ).order_by(StepRun.at.desc(), StepRun.id.desc()).limit(1)).first()
    # Every run of one revision traces every logic node, skipped ones included, so the newest run is enough.
    run = db.execute(select(Run.at, Run.logic).where(Run.workflow_id == workflow_id, Run.revision == revision)
                     .order_by(Run.at.desc(), Run.id.desc()).limit(1)).first()
    candidates = []
    if run and (entry := next((item for item in run.logic if item["node_id"] == node_id), None)):
        candidates.append((run.at, 0, entry))
    if step:
        candidates.append((step.at, 1, step.entry))
    return max(candidates, key=lambda candidate: candidate[:2])[2] if candidates else None


def usable(entry: dict, branch: str) -> bool:
    if entry["skipped"]:
        return False
    if branch == "success":
        summary = entry.get("summary", {})
        return summary.get("status") == "ready" and not summary.get("limited")
    return any(item["key"] == branch and item["selected"] for item in entry["branches"])


def step_input(db: Session, workflow: Workflow, parents: dict[str, tuple[str, str]], node_id: str) -> StepInput:
    if node_id not in parents:
        return Fresh()
    parent_id, branch = parents[node_id]
    entry = latest_entry(db, workflow.id, workflow.revision, parent_id)
    if entry is None:
        above = step_input(db, workflow, parents, parent_id)
        return above if isinstance(above, Missing) else Missing(parent_id)
    if any(item.get("message_count", 0) > len(item["message_ids"]) for item in entry["branches"]):
        raise HTTPException(409, "Run the upstream step again. Only a preview is available for this large run.")
    return Upstream(entry, branch) if usable(entry, branch) else Skipped(parent_id)


def path_outcomes(parents: dict[str, tuple[str, str]], node_id: str) -> dict[str, str]:
    outcomes = {}
    while node_id in parents:
        parent_id, branch = parents[node_id]
        outcomes[parent_id] = branch
        node_id = parent_id
    return outcomes


@router.post("/workflows/{workflow_id}/steps/{node_id}/runs", status_code=201)
def run_step(workflow_id: int, node_id: NodeId, request: RunRequest, user: str = Depends(get_current_user)):
    return build_step(workflow_id, node_id, request.revision, user, now_utc())


def build_step(workflow_id: int, node_id: str, expected_revision: int, user: str, now: datetime):
    with get_db() as db:
        workflow = owned(db, user, workflow_id, write=True)
        scope = db.get(WorkspaceWorkflow, workflow.id)
        if workflow.revision != expected_revision:
            raise RevisionChanged(409, "Workflow changed. Reload before running.")
        definition = load_definition(workflow.definition, scope)
        source, window, keyword, _, _ = graph_steps(definition)
        by_id = {node.id: node for node in definition.nodes}
        node = by_id.get(node_id)
        if node is None:
            raise HTTPException(404, "Node not found.")
        if sales_graph(definition) or isinstance(node, Condition) and node.scope == "order":
            raise HTTPException(422, "Run the full workflow to evaluate approved orders.")
        if isinstance(node, Merge):
            raise HTTPException(422, "Run the full workflow to join all branches from one snapshot.")
        if isinstance(node, Artifacts):
            raise HTTPException(422, "Run the whole workflow to build files.")
        reading = read_source(db, user, source, scope, lock=True)
        if reading.excluded or not reading.parts:
            # A step result has no place to show which accounts it missed, so it does not run on a partial Source.
            raise HTTPException(409, "Some Source accounts cannot be read. Run the whole workflow to see which.")
        record = reading.record()
        messages = Messages(db, reading.parts)
        if isinstance(node, Action):
            verify_action(db, user, definition, scope, node)
        parents = {edge.target: (edge.source, edge.branch) for edge in definition.edges
                   if isinstance(by_id[edge.source], LOGIC_TYPES)}
        if any(isinstance(by_id[parent], Merge) for parent in path_outcomes(parents, node.id)):
            raise HTTPException(422, "Run the full workflow to evaluate a joined input.")
        found = step_input(db, workflow, parents, node.id)
        if isinstance(found, Missing):
            raise HTTPException(409, {"code": "upstream_required", "node_id": found.node_id})
        authorized_id = principal(db, user).id
        revision, name = workflow.revision, workflow.name
        start, end = window.bounds(now, previous_success(db, workflow, window, now))
        entry = None
        if isinstance(found, Skipped):
            branches = [] if isinstance(node, (Summary, Action)) else [
                {"key": key, "selected": False, "room_count": 0, "message_ids": []} for key in branches_for(node)]
            entry = {"node_id": node.id, "kind": node.kind, "input_count": 0, "skipped": True, "branches": branches}
        elif not isinstance(node, LOGIC_TYPES):
            count, room_count = messages.counts(db, filters(start, end, keyword if isinstance(node, Keywords) else None))
            entry = {"node_id": node.id, "kind": node.kind, "input_count": count, "room_count": room_count,
                     "skipped": False, "branches": []}
        elif isinstance(node, Action):
            assert isinstance(found, Upstream)
            entry = action_entry(node, found.entry, found.branch, name)
        else:
            if isinstance(found, Upstream):
                ids = next(item["message_ids"] for item in found.entry["branches"] if item["key"] == found.branch)
            else:
                ids = read_matches(db, messages, start, end, keyword)
            rooms, excerpts, hits, facts, context_rows = load_rooms(db, messages, ids, [node])
            earlier = earlier_messages(db, messages, window, keyword, [node], start, rooms, facts, context_rows)

    if entry is None:
        trace = asyncio.run(execute_logic(node, {}, rooms, excerpts, ignore_progress, path_outcomes(parents, node.id), hits=hits, facts=facts, context_rows=context_rows,
                                          earlier=earlier))
        entry = trace[0]
    with get_db() as db:
        current = owned(db, user, workflow_id, lock=True, write=True)
        if current.revision != revision:
            raise RevisionChanged(409, "Workflow changed while running. Run the latest revision.")
        scope = db.get(WorkspaceWorkflow, current.id)
        messages = Messages(db, recorded_parts(db, user, scope, record, lock=True))
        if isinstance(node, Action):
            verify_action(db, user, definition, scope, node)
        # Only the newest result of a node is ever read, so older ones are replaced.
        db.execute(delete(StepRun).where(StepRun.workflow_id == current.id, StepRun.node_id == node.id))
        if principal(db, user).id != authorized_id:
            raise HTTPException(403, "Step authority changed.")
        db.add(StepRun(workflow_id=current.id, revision=revision, actor_id=authorized_id,
                       node_id=node.id, at=now, entry=entry))
        public = visible_entry(entry, visible_ids(db, messages, sorted(entry_message_ids(entry), key=order)))
        cited = sorted({key for point in public.get("summary", {}).get("points", []) for key in point["message_ids"]}, key=order)
        records = messages.records(db, cited)
        status, branches = completed_node(entry)
        db.add(AuditEvent(workflow_id=current.id, revision=revision, actor_id=authorized_id,
                          at=now, stage="step", node_id=node.id, status=status))
        return {"node_id": node.id, "at": utc_string(now), "entry": public,
                "progress": {"node_id": node.id, "status": status, "branches": branches},
                "messages": message_refs(cited, records),
                **({"skipped_by": found.parent_id} if isinstance(found, Skipped) else {})}


@router.get("/workflows/{workflow_id}/runs")
def recent_runs(workflow_id: int, user: str = Depends(get_current_user)):
    with get_db() as db:
        workflow = owned(db, user, workflow_id)
        scope = db.get(WorkspaceWorkflow, workflow.id)
        query = select(Run.id, Run.at, Run.revision).where(Run.workflow_id == workflow.id)
        if not scope:
            raise HTTPException(404, "Workspace workflow required.")
        workflow_authority(db, user, scope)
        query = query.where(Run.channel_id == scope.channel_id)
        return [{"id": row.id, "at": utc_string(row.at), "revision": row.revision}
                for row in db.execute(query.order_by(Run.id.desc()).limit(20))]


@router.get("/workflows/{workflow_id}/runs/latest")
def latest_run(workflow_id: int, user: str = Depends(get_current_user)):
    with get_db() as db:
        workflow = owned(db, user, workflow_id)
        row = db.scalar(select(Run).where(Run.workflow_id == workflow.id).order_by(Run.id.desc()).limit(1))
        return run_info(db, user, row) if row else None


@router.get("/simulation-destinations")
def simulation_destinations(workspace_id: int, channel_id: int | None = None, user: str = Depends(get_current_user)):
    with get_db() as db:
        scope = WorkspaceWorkflow(workspace_id=workspace_id, channel_id=channel_id)
        workflow_authority(db, user, scope)
        return list(simulator.catalog(scope).values())


@router.get("/integrations")
def integrations(workspace_id: Annotated[int | None, Query(gt=0)] = None,
                 channel_id: Annotated[int | None, Query(gt=0)] = None, user: str = Depends(get_current_user)):
    with get_db() as db:
        if workspace_id is not None:
            workflow_authority(db, user, WorkspaceWorkflow(workspace_id=workspace_id, channel_id=channel_id))
            tools = [tool for tool, grant in db.execute(workspace_integrations(workspace_id, channel_id)
                     .order_by(Tool.name, Tool.id)) if approved(tool, grant)]
        elif channel_id is not None:
            raise HTTPException(422, "Select a Workspace.")
        elif workspace_only_request.get():
            return []
        else:
            require_editor(user)
            principal(db, user)
            tools = available_integrations(db, user)
        return [{"id": tool.id, "name": tool.name, "version": version(tool), "attachment": accepts_attachment(tool)} for tool in tools]


WORKSPACE_DESTINATIONS = "/workspaces/{workspace_id}/destinations"
DESTINATIONS = "/workspaces/{workspace_id}/channels/{channel_id}/destinations"


def destination_admin(db: Session, user: str, workspace_id: int, channel_id: int | None, *, lock=False):
    actor = principal(db, user)
    if channel_id is None:
        workflow_authority(db, user, WorkspaceWorkflow(workspace_id=workspace_id, channel_id=None), lock=lock)
        return actor
    query = select(HubChannel.id).join(WorkspaceChannel, WorkspaceChannel.channel_id == HubChannel.id).join(
        Workspace, Workspace.id == WorkspaceChannel.workspace_id,
    ).where(HubChannel.id == channel_id, Workspace.id == workspace_id,
            HubChannel.kind.in_(("line", "whatsapp", "team_agent")), HubChannel.deleted_at.is_(None))
    if not (actor.is_super_admin and not workspace_only_request.get()):
        query = query.where(Workspace.owner_id == actor.id)
    if db.scalar(query.with_for_update(of=HubChannel) if lock else query) is None:
        raise HTTPException(404, "LINE channel not found")
    return actor


def version_review(tool: Tool) -> str:
    return business.digest([tool.id, version(tool)])


class ApproveDestination(StrictModel):
    """Reports go to people or systems inside the organization. Customer replies belong to Inbox."""
    recipient: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    audience: Literal["internal"]
    review: str = Field(max_length=64)


@router.get(WORKSPACE_DESTINATIONS)
def workspace_report_destinations(workspace_id: int, user: str = Depends(get_current_user)):
    return report_destinations(workspace_id, None, user)


@router.get(DESTINATIONS)
def report_destinations(workspace_id: int, channel_id: int | None, user: str = Depends(get_current_user)):
    with get_db() as db:
        actor = destination_admin(db, user, workspace_id, channel_id)
        result = {tool.id: {"id": tool.id, "name": tool.name, "granted": True,
                            "current": approved(tool, grant), "can_grant": False,
                            "card": destination_card(db, tool, grant) if eligible(tool) else None, "review": version_review(tool)}
                  for tool, grant in db.execute(workspace_integrations(workspace_id, channel_id))}
        for tool in db.scalars(select(Tool).where(Tool.type == "custom_api", Tool.created_by_admin_id == actor.id)):
            if eligible(tool):
                result.setdefault(tool.id, {"id": tool.id, "name": tool.name, "granted": False, "current": False,
                                            "card": destination_card(db, tool), "review": version_review(tool)})
                result[tool.id]["can_grant"] = True
        return sorted(result.values(), key=lambda item: (item["name"].casefold(), item["id"]))


@router.put(WORKSPACE_DESTINATIONS + "/{tool_id}", status_code=204)
def workspace_allow_report_destination(workspace_id: int, tool_id: int, request: ApproveDestination, user: str = Depends(get_current_user)):
    return allow_report_destination(workspace_id, None, tool_id, request, user)


@router.put(DESTINATIONS + "/{tool_id}", status_code=204)
def allow_report_destination(workspace_id: int, channel_id: int | None, tool_id: int, request: ApproveDestination, user: str = Depends(get_current_user)):
    with get_db() as db:
        actor = destination_admin(db, user, workspace_id, channel_id, lock=True)
        tool = db.scalar(select(Tool).where(Tool.id == tool_id, Tool.created_by_admin_id == actor.id).with_for_update())
        if tool is None or not eligible(tool):
            raise HTTPException(404, "Report destination not found.")
        require_review(request.review, version_review(tool))
        model = WorkspaceReportGrant if channel_id is None else WorkspaceDestination
        key = {"workspace_id": workspace_id, "tool_id": tool_id}
        if channel_id is not None:
            key["channel_id"] = channel_id
        grant = db.get(model, key)
        if grant is None:
            grant = model(**key)
            db.add(grant)
        grant.tool_version, grant.recipient = version(tool), request.recipient
        grant.approved_by, grant.approved_at = actor.id, now_utc()


@router.delete(WORKSPACE_DESTINATIONS + "/{tool_id}", status_code=204)
def workspace_revoke_report_destination(workspace_id: int, tool_id: int, user: str = Depends(get_current_user)):
    return revoke_report_destination(workspace_id, None, tool_id, user)


@router.delete(DESTINATIONS + "/{tool_id}", status_code=204)
def revoke_report_destination(workspace_id: int, channel_id: int | None, tool_id: int, user: str = Depends(get_current_user)):
    with get_db() as db:
        destination_admin(db, user, workspace_id, channel_id, lock=True)
        grant = (db.get(WorkspaceReportGrant, (workspace_id, tool_id)) if channel_id is None
                 else db.get(WorkspaceDestination, (workspace_id, channel_id, tool_id)))
        if grant is not None:
            db.delete(grant)


WORKSPACE_TEMPLATES = "/workspaces/{workspace_id}/report-templates"
MAX_TEMPLATES = 50


class TemplateInput(StrictModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
    template: ReportTemplate


def template_info(row: WorkspaceTemplate):
    return {"id": row.id, "name": row.name, "template": row.template}


@router.get(WORKSPACE_TEMPLATES)
def report_templates(workspace_id: int, channel_id: Annotated[int | None, Query(gt=0)] = None, user: str = Depends(get_current_user)):
    with get_db() as db:
        workflow_authority(db, user, WorkspaceWorkflow(workspace_id=workspace_id, channel_id=channel_id))
        return [template_info(row) for row in db.scalars(select(WorkspaceTemplate).where(
            WorkspaceTemplate.workspace_id == workspace_id).order_by(WorkspaceTemplate.name, WorkspaceTemplate.id))]


@router.post(WORKSPACE_TEMPLATES)
def save_report_template(workspace_id: int, request: TemplateInput, user: str = Depends(get_current_user)):
    """Create a template or replace the one with this name. Only the Workspace owner shares templates."""
    with get_db() as db:
        workflow_authority(db, user, WorkspaceWorkflow(workspace_id=workspace_id, channel_id=None), lock=True)
        mine = select(WorkspaceTemplate).where(WorkspaceTemplate.workspace_id == workspace_id)
        actor = principal(db, user)
        row = db.scalar(mine.where(WorkspaceTemplate.name == request.name))
        if row is None:
            if db.scalar(select(func.count()).select_from(mine.subquery())) >= MAX_TEMPLATES:
                raise HTTPException(422, f"A Workspace can keep {MAX_TEMPLATES} templates.")
            row = WorkspaceTemplate(workspace_id=workspace_id, name=request.name)
            db.add(row)
        row.template, row.updated_by, row.updated_at = request.template.model_dump(), actor.id, now_utc()
        db.flush()
        return template_info(row)


@router.delete(WORKSPACE_TEMPLATES + "/{template_id}", status_code=204)
def delete_report_template(workspace_id: int, template_id: int, user: str = Depends(get_current_user)):
    with get_db() as db:
        workflow_authority(db, user, WorkspaceWorkflow(workspace_id=workspace_id, channel_id=None), lock=True)
        db.execute(delete(WorkspaceTemplate).where(WorkspaceTemplate.id == template_id, WorkspaceTemplate.workspace_id == workspace_id))


def schedule_reason(db: Session, job: Job) -> str | None:
    """Expose a stable reason code without returning report contents or exception text."""
    if job.failure_reason:
        return job.failure_reason
    if job.status not in {"failed", "partial"} or not job.run_id:
        return job.slot_reason
    logic = db.scalar(select(Run.logic).where(Run.id == job.run_id, Run.workflow_id == job.workflow_id))
    return logic_reason(logic)


def logic_reason(logic):
    for entry in logic or []:
        if entry["kind"] == "source":
            return "source_incomplete"
        if "budget" in entry.get("coverage", {}).get("reasons", {}):
            return "model_budget"
        summary = entry.get("summary", {})
        if summary.get("status") in {"unavailable", "invalid_response"}:
            return "summary_" + summary["status"]
        if summary.get("limited"):
            return "summary_limited"
        if entry.get("artifacts", {}).get("failed"):
            return "artifact_error"
        if any(branch["selected"] and branch["key"] == "error" for branch in entry["branches"]):
            return "decision_error"
    return None


def schedule_info(db: Session, schedule: Schedule | None, job: Job | None,
                  review_before: int | None = None, slots_before: int | None = None):
    if schedule is None and job is None:
        return {"config": None, "last": None}
    config = None
    if schedule is not None:
        config = {name: getattr(schedule, name) for name in ScheduleInput.model_fields}
        config["paused_by_edit"] = schedule.paused_by_edit
        config["next_at"] = utc_string(schedule.next_at) if schedule.next_at else None
    batches = None
    if job:
        head = db.scalar(select(Job).where(Job.workflow_id == job.workflow_id, Job.status.in_(ACTIVE))
                         .order_by(Job.due_at).limit(1))
        job = head or job
    if job and job.status in ACTIVE:
        total, done = db.execute(select(func.count(), func.count(JobPage.results))
                                 .where(JobPage.job_id == job.id)).one()
        if total:
            batches = {"total": total, "done": done}
    checked = now_utc()
    review = []
    slots = []
    if job:
        history = select(Job).where(Job.workflow_id == job.workflow_id)
        if slots_before is not None:
            history = history.where(Job.id < slots_before)
        slots = db.scalars(history.order_by(Job.id.desc()).limit(11)).all()
        query = select(Job).where(Job.workflow_id == job.workflow_id, Job.status.in_(REVIEW_STATES), Job.reviewed_at.is_(None))
        if review_before is not None:
            query = query.where(Job.id < review_before)
        review = db.scalars(query.order_by(Job.id.desc()).limit(11)).all()
    return {"config": config, "checked_at": utc_string(checked),
            "slots_more": len(slots) > 10, "slots": [
        {"id": item.id, "at": utc_string(item.due_at), "status": item.status, "reason": item.slot_reason,
         "lease_expired": lease_expired(item, checked), "stalled": stalled(item, checked), "run_id": item.run_id,
         "merged_into_at": utc_string(item.merged_into_at) if item.merged_into_at else None}
        for item in slots[:10]
    ], "review_more": len(review) > 10, "review": [
        {"id": item.id, "status": item.status, "reason": item.failure_reason, "failures": item.failures,
         "at": utc_string(item.due_at), "run_id": item.run_id} for item in review[:10]
    ], "last": {
        "failures": job.failures, "current_node": job.current_node, "processed_count": job.processed_count, "input_count": job.input_count,
        "last_progress_at": utc_string(job.last_progress_at) if job.last_progress_at else None,
        "stalled": stalled(job, checked),
        "heartbeat_at": utc_string(job.heartbeat_at) if job.heartbeat_at else None,
        "lease_expired": lease_expired(job, checked),
        "retry_at": utc_string(job.retry_at) if job.retry_at else None,
        "batches": batches,
        "reason": schedule_reason(db, job),
        "status": job.status, "at": utc_string(job.due_at), "run_id": job.run_id,
    } if job else None}


@router.post("/workflows/{workflow_id}/jobs/{job_id}/acknowledge")
def acknowledge_job(workflow_id: int, job_id: int, user: str = Depends(get_current_user)):
    with get_db() as db:
        owned(db, user, workflow_id, write=True)
        job = db.scalar(select(Job).where(Job.id == job_id, Job.workflow_id == workflow_id).with_for_update())
        if job is None:
            raise HTTPException(404, "Job not found.")
        if job.status not in REVIEW_STATES:
            raise HTTPException(409, "Job does not require review.")
        if job.reviewed_at is None:
            job.reviewed_by, job.reviewed_at = principal(db, user).id, now_utc()
            db.add(AuditEvent(workflow_id=workflow_id, revision=job.revision, actor_id=job.reviewed_by,
                              job_id=job.id, run_id=job.run_id, at=job.reviewed_at, stage="review",
                              status="acknowledged", due_at=job.due_at))
        return {"status": "acknowledged"}


@router.get("/workflows/{workflow_id}/schedule")
def read_schedule(workflow_id: int, user: str = Depends(get_current_user),
                  review_before: int | None = None, slots_before: int | None = None):
    with get_db() as db:
        owned(db, user, workflow_id)
        last = db.scalar(select(Job).where(Job.workflow_id == workflow_id).order_by(Job.id.desc()).limit(1))
        return schedule_info(db, db.get(Schedule, workflow_id), last, review_before, slots_before)


@router.get("/workflows/{workflow_id}/delivery-review")
def review_schedule(workflow_id: int, user: str = Depends(get_current_user)):
    """Everything a schedule of the saved revision would send to, before real sends are enabled."""
    with get_db() as db:
        workflow = owned(db, user, workflow_id, write=True)
        scope = db.get(WorkspaceWorkflow, workflow.id)
        definition = load_definition(workflow.definition, scope)
        graph_steps(definition)
        verify_actions(db, user, definition, scope)
        return schedule_review(db, user, definition, scope)


class ScheduleSave(ScheduleInput):
    # Proves that the person saw the current recipients and content before enabling real sends.
    review: str | None = Field(None, max_length=64)


@router.put("/workflows/{workflow_id}/schedule")
def save_schedule(workflow_id: int, request: ScheduleSave, user: str = Depends(get_current_user)):
    with get_db() as db:
        workflow = owned(db, user, workflow_id, lock=True, write=True)
        scope = db.get(WorkspaceWorkflow, workflow.id)
        if workflow.revision != request.revision:
            raise HTTPException(409, "Workflow changed. Reload before scheduling.")
        reviewed = {}
        if request.enabled:
            definition = load_definition(workflow.definition, scope)
            graph_steps(definition)
            publish_sources(db, user, definition, scope)
            if request.deliver and not workflow_actions(definition):
                raise HTTPException(422, "Schedule delivery requires an Action node.")
            verify_actions(db, user, definition, scope)
            if request.deliver and any(action.simulation for action in workflow_actions(definition)):
                raise HTTPException(422, "Simulations cannot be scheduled for live delivery.")
            if request.deliver:
                current = schedule_review(db, user, definition, scope)
                require_review(request.review, current["review"])
                reviewed = {card["action_id"]: card["review"] for card in current["actions"]}
        elif scope:
            hold(db, user, scope)
        schedule = db.get(Schedule, workflow_id, with_for_update=True)
        if request.generation != (schedule.generation if schedule else None):
            raise HTTPException(409, "Schedule changed. Reload before saving.")
        saved_at = now_utc()
        if schedule is not None:
            record_slots(db, schedule, saved_at, owner_id=None if scope else workflow.owner_id, retiring=True)
        if schedule is None:
            schedule = Schedule(workflow_id=workflow_id)
            db.add(schedule)
        elif "missed_policy" not in request.model_fields_set:
            # Older editors must not enable historical deliveries on existing schedules.
            request.missed_policy = schedule.missed_policy
        for key, value in request.model_dump(exclude={"generation", "review"}).items():
            setattr(schedule, key, value)
        schedule.paused_by_edit = False
        schedule.reviewed = reviewed
        schedule.generation = uuid4().hex
        schedule.run_as_id = principal(db, user).id if scope and request.enabled else None
        schedule.next_at = next_occurrence(request, saved_at) if request.enabled else None
        db.add(AuditEvent(workflow_id=workflow_id, revision=workflow.revision, actor_id=principal(db, user).id,
                          at=saved_at, stage="settings", status="enabled" if request.enabled else "disabled",
                          due_at=schedule.next_at, reason=("deliver_" if request.deliver else "preview_") + request.missed_policy))
        last = db.scalar(select(Job).where(Job.workflow_id == workflow_id).order_by(Job.id.desc()).limit(1))
        return schedule_info(db, schedule, last)


def current_delivery_status(row: Delivery):
    if row.status == "sending" and row.started_at < now_utc() - timedelta(minutes=2):
        return "unconfirmed"
    return row.status


def refuse_delivery(db, run: Run, action_id: str, actor_id: int, job_id: int | None):
    """Keep a refusal on the receipt, so later attempts and the job status still know its cause."""
    receipt = db.get(Delivery, (run.id, action_id))
    if receipt is None:
        receipt = Delivery(run_id=run.id, action_id=action_id, key="convoflow-" + uuid4().hex, attempts=0)
        db.add(receipt)
    elif receipt.status == "blocked":
        return
    receipt.status, receipt.started_at = "blocked", now_utc()
    db.add(AuditEvent(workflow_id=run.workflow_id, revision=run.revision, actor_id=actor_id, stage="delivery", node_id=action_id,
                      run_id=run.id, job_id=job_id, at=now_utc(), status="blocked", reason="access_changed"))


class DeliverRequest(StrictModel):
    # Omitting the Action is allowed only while the run has one.
    action_id: NodeId | None = None
    operation: Literal["send", "retry", "received", "not_received"] = "send"
    review: str | None = Field(None, max_length=64)


@router.post("/workflows/{workflow_id}/runs/{run_id}/deliver")
def deliver(workflow_id: int, run_id: int, request: DeliverRequest | None = None, user: str = Depends(get_current_user)):
    request = request or DeliverRequest()
    if request.operation in ("received", "not_received"):
        return resolve_delivery(workflow_id, run_id, user, request.action_id, request.operation == "received")
    return deliver_run(workflow_id, run_id, user, action_id=request.action_id, operation=request.operation, review=request.review)


@router.get("/workflows/{workflow_id}/runs/{run_id}/review")
def review_delivery(workflow_id: int, run_id: int, action_id: NodeId | None = None, user: str = Depends(get_current_user)):
    """The sender, recipient and masked request of one Action. Sending needs the returned code."""
    with get_db() as db:
        action, _, arguments = authorized_report(db, workflow_id, run_id, user, None, None, action_id)
        return delivery_card(db, db.get(WorkspaceWorkflow, workflow_id), action, db.get(Tool, action.integration_id), arguments)


def resolve_delivery(workflow_id: int, run_id: int, user: str, action_id: str | None, received: bool):
    """Record what a person found at a destination that offers no lookup. Only then can the request be repeated."""
    with get_db() as db:
        owned(db, user, workflow_id, lock=True, write=True)
        run = db.scalar(select(Run).where(Run.id == run_id, Run.workflow_id == workflow_id).with_for_update())
        if run is None:
            raise HTTPException(404, "Run not found.")
        run_authority(db, user, run)
        job = lock_job(db, run_id)
        receipt = db.get(Delivery, (run_id, sent_action(run, action_id)["node_id"]), with_for_update=True)
        if receipt is None or current_delivery_status(receipt) != "unconfirmed":
            raise HTTPException(409, "Only an unconfirmed delivery can be resolved.")
        receipt.status = "accepted" if received else "retryable"
        db.add(AuditEvent(workflow_id=workflow_id, revision=run.revision, actor_id=principal(db, user).id, stage="delivery",
                          node_id=receipt.action_id, run_id=run_id, at=now_utc(), status=receipt.status, reason="checked_by_person"))
        settle_job(db, job)
        return {"status": receipt.status, "attempts": receipt.attempts}


@router.post("/workflows/{workflow_id}/runs/{run_id}/simulate")
def simulate_run(workflow_id: int, run_id: int, command: simulator.Command, user: str = Depends(get_current_user)):
    try:
        with get_db() as db:
            action, _, arguments = authorized_report(db, workflow_id, run_id, user, None, None, command.action_id, mock=True)
            return simulator.simulate(db, db.get(Run, run_id), action, arguments,
                                      principal(db, user).id, now_utc(), command.operation)
    except HTTPException as exc:
        # Record a denial separately after rolling back any partial fixture receipts.
        with get_db() as db:
            try:
                owned(db, user, workflow_id, lock=True, write=True)
            except HTTPException:
                # Security log only. Never write an outsider into the tenant's timeline.
                logger.warning("Simulation access denied (HTTP %s)", exc.status_code)
                raise exc from None
            run = db.get(Run, run_id)
            if run and run.workflow_id == workflow_id:
                db.add(AuditEvent(workflow_id=workflow_id, revision=run.revision, actor_id=principal(db, user).id,
                    stage="simulation", run_id=run_id, at=now_utc(), status="blocked", reason=f"http_{exc.status_code}"))
        raise


def sent_action(run: Run, action_id: str | None) -> dict:
    entries = [entry for entry in run.logic if "action" in entry and action_id in (None, entry["node_id"])]
    if len(entries) > 1:
        raise HTTPException(422, "Choose which Action to send.")
    if not entries:
        raise HTTPException(422, "This run has no report to send.")
    return entries[0]


def attachment_arguments(db, run_id: int, action: Action) -> dict:
    if not action.attachment:
        return {}
    file = db.get(ArtifactFile, (run_id, action.attachment))
    if file is None:
        raise HTTPException(409, "Attachment is unavailable.")
    return {"attachment_name": f"{FILENAME}-{run_id}.{action.attachment}", "attachment_type": MIME_TYPES[action.attachment],
            "attachment_base64": b64encode(file.content).decode()}


def authorized_report(db, workflow_id, run_id, user, schedule_generation, actor_id, action_id, *, mock=False):
    workflow = owned(db, user, workflow_id, lock=True, write=True)
    scope = db.get(WorkspaceWorkflow, workflow.id)
    row = db.scalar(select(Run).where(Run.id == run_id, Run.workflow_id == workflow_id).with_for_update())
    if row is None:
        raise HTTPException(404, "Run not found.")
    if row.revision != workflow.revision:
        raise RevisionChanged(409, "Workflow changed. Run a new preview before sending.")
    if schedule_generation is not None:
        require_current_schedule(db, workflow, schedule_generation, actor_id, deliver=True)
    if processing_status(row.matched_count, row.logic) != "succeeded":
        raise HTTPException(409, "Only complete reports can be delivered.")
    definition = load_definition(row.definition, scope)
    # Every account the run read must still be readable by the sender, not only those its report cites.
    messages = Messages(db, recorded_parts(db, user, scope, run_record(row), lock=True))
    entry = sent_action(row, action_id)
    preview = entry["action"]
    action = next(node for node in workflow_actions(definition) if node.id == entry["node_id"])
    if bool(action.simulation) != mock:
        raise HTTPException(409, "Simulation and live delivery cannot be interchanged.")
    tool = verify_action(db, user, definition, scope, action)
    visible = visible_ids(db, messages, preview["input_ids"])
    if not set(preview["input_ids"]) <= visible:
        raise SourceChanged()
    if mock:
        return action, None, preview["arguments"]
    if schedule_generation is not None and (
            db.get(Schedule, workflow_id).reviewed.get(action.id) != delivery_card(db, scope, action, tool)["review"]):
        raise DestinationChanged(409, "The recipient changed after this schedule was reviewed. Review and save the schedule again.")
    try:
        config = reveal(db, tool.config)
    except SecretError as error:
        raise DestinationChanged(409, str(error)) from None
    return action, config, {**preview["arguments"], **attachment_arguments(db, run_id, action)}


def deliver_run(workflow_id: int, run_id: int, user: str, *, action_id: str | None = None,
                operation: Literal["send", "retry"] = "send", schedule_generation: str | None = None,
                actor_id: int | None = None, claim: BatchClaim | None = None, review: str | None = None):
    """Send one Action's report. Its receipt keeps one idempotency key across every attempt."""
    with get_db() as db:
        action, _, arguments = authorized_report(db, workflow_id, run_id, user, schedule_generation, actor_id, action_id)
        action_id = action.id
        if claim:
            job = claim.lock(db, workflow_id, run_id=run_id)
            job.current_node, job.last_progress_at = action_id, now_utc()
        receipt = db.get(Delivery, (run_id, action_id))
        # These attempts left nothing at the destination. Anything else is never repeated.
        if receipt is not None and not (operation == "retry" and receipt.status in ("retryable", "blocked", "rejected")):
            return {"status": current_delivery_status(receipt), "attempts": receipt.attempts}
        if receipt is None and operation == "retry":
            raise HTTPException(409, "Send the report before retrying it.")
        payload_hash = business.digest(arguments)
        if receipt is not None and receipt.payload_hash not in (None, payload_hash):
            raise HTTPException(409, "The report changed. Run the workflow again.")
        if claim is None:
            # authorized_report compares a scheduled send with the review saved on its schedule.
            require_review(review, delivery_card(db, db.get(WorkspaceWorkflow, workflow_id), action,
                                                 db.get(Tool, action.integration_id), arguments)["review"])
        run = db.get(Run, run_id)
        sender_id = principal(db, user).id
        if claim and run.actor_id is not None and run.actor_id != sender_id:
            raise HTTPException(403, "Delivery authority changed.")
        audit = dict(workflow_id=workflow_id, revision=run.revision, actor_id=sender_id,
                     stage="delivery", node_id=action_id,
                     run_id=run_id, job_id=claim.job_id if claim else None)
        started = now_utc()
        if receipt is None:
            receipt = Delivery(run_id=run_id, action_id=action_id, key="convoflow-" + uuid4().hex, attempts=0)
            db.add(receipt)
        receipt.status, receipt.started_at, receipt.payload_hash = "sending", started, payload_hash
        receipt.attempts += 1
        key, attempt = receipt.key, receipt.attempts
        db.add(AuditEvent(**audit, at=started, status="sending", reason=f"attempt_{attempt}" if attempt > 1 else None))

    def record(status):
        with get_db() as db:
            job = None if claim else lock_job(db, run_id)
            receipt = db.get(Delivery, (run_id, action_id), with_for_update=True)
            # A newer attempt owns the receipt once a person allowed one.
            if receipt is not None and receipt.attempts == attempt:
                receipt.status = status
                db.add(AuditEvent(**audit, at=now_utc(), status=status))
                settle_job(db, job)

    # The unique receipt reserves this send. Reauthorize at dispatch, then release the
    # channel and destination locks before the remote call so LINE can keep ingesting.
    try:
        with get_db() as db:
            _, config, arguments = authorized_report(db, workflow_id, run_id, user, schedule_generation, actor_id, action_id)
            if principal(db, user).id != sender_id:
                raise HTTPException(403, "Delivery authority changed.")
            if claim:
                claim.lock(db, workflow_id, run_id=run_id)
    except HTTPException:
        record("blocked")
        raise
    status = asyncio.run(send_report(config, arguments, key))
    record(status)
    return {"status": status, "attempts": attempt}


@router.get("/workflows/{workflow_id}/runs/{run_id}")
def get_run(workflow_id: int, run_id: int, user: str = Depends(get_current_user)):
    with get_db() as db:
        owned(db, user, workflow_id)
        row = db.scalar(select(Run).where(Run.id == run_id, Run.workflow_id == workflow_id))
        if row is None:
            raise HTTPException(404, "Run not found.")
        return run_info(db, user, row)



def artifact_access(db: Session, user: str, run: Run):
    run_authority(db, user, run)
    messages = run_messages(db, user, run)
    entry = next((node["artifacts"] for node in run.logic if "artifacts" in node), None)
    if entry is None:
        return None
    visible = visible_ids(db, messages, entry["input_ids"])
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


BUSINESS_PATH = "/workflows/{workflow_id}/runs/{run_id}/proposals/{node_id}/{position}"


def verified_proposal(item, rows, facts):
    keys = item["input_ids"]
    customers = {fact["customer"] for fact in facts.values() if fact["sender"] == "customer"}
    if (len(rows) != len(keys) or len(facts) != len(keys) or len(customers) != 1
            or any(f["sender"] != "customer" for f in facts.values())
            or business.digest([keys, [rows[k].text or "" for k in keys]]) != item["fingerprint"]):
        raise HTTPException(409, "Source changed.")
    customer = customers.pop()
    if (not customer and item["status"] == "valid") or business.digest(customer) != item["subject"]:
        raise HTTPException(409, "Customer changed.")
    return customer, {**item, "account":list(facts[keys[0]]["channel"])}


def review_summary(item, queued):
    result = {k:item[k] for k in ("task", "status", "data", "evidence", "model")}
    if item.get("deferred") and not superseded(queued):
        result["deferred"] = queued.started_at is None
        result["retrying"] = queued.started_at is not None
    return result


def proposal_context(db, user, workflow_id, run_id, node_id, position, *, lock=False, lookup=None, entry=None):
    workflow = owned(db, user, workflow_id, write=True, lock=lock)
    scope = db.get(WorkspaceWorkflow, workflow.id)
    actor = principal(db, user)
    if not scope or not db.scalar(select(Workspace.id).where(
            Workspace.id == scope.workspace_id, Workspace.owner_id == actor.id)):
        raise HTTPException(403, "Workspace owner required.")
    run = db.execute(select(Run.revision, Run.sources, Run.channel_id, Run.thread_id)
                     .where(Run.id == run_id, Run.workflow_id == workflow.id)).first()
    if not run:
        raise HTTPException(404, "Run not found.")
    if lock and run.revision != workflow.revision:
        raise HTTPException(409, "Workflow changed. Run the latest revision.")
    index = orders.ReviewItem
    queued = db.scalar(select(index).where(index.run_id == run_id, index.node_id == node_id,
                                           index.position == position, index.workspace_id == scope.workspace_id))
    if not queued:
        raise HTTPException(404, "Proposal not found.")
    item = queued.proposal
    source = Messages(db, recorded_parts(db, user, scope, run_record(run), lock=lock))
    keys = item["input_ids"]
    rows = source.rows(db, keys, ("text", "at", "room"))
    facts = dict(event_facts(db, source, keys))
    customer, item = verified_proposal(item, rows, facts)
    if extra := item.get("context_ids"):
        # Context is optional. Whatever was removed since is simply not offered again.
        known = dict(event_facts(db, source, extra))
        for key, record in source.rows(db, extra, ("text", "at", "room")).items():
            if known.get(key, {}).get("customer") == customer:
                rows[key], facts[key] = record, known[key]
    if entry:
        if not customer or superseded(queued):
            raise HTTPException(409, "This group cannot take an entered order.")
        try:
            item = business.entered(item, entry, rows)
        except ValueError as exc:
            detail = "Invalid order." if isinstance(exc, business.ValidationError) else str(exc) + "."
            raise HTTPException(422, detail) from None
    reference = (item["data"] or {}).get("reference") or lookup or (
        "customer" if item["task"] == "customer" else business.digest(sorted(item["evidence"], key=order)))
    record_id = business.digest([scope.workspace_id, customer, item["task"], reference])
    versions = list(db.scalars(select(business.BusinessVersion).where(
        business.BusinessVersion.record_id == record_id).order_by(business.BusinessVersion.version.desc())))
    return actor.id, scope.workspace_id, record_id, item, versions, rows, facts, queued


@router.get(BUSINESS_PATH)
def review_proposal(workflow_id: int, run_id: int, node_id: NodeId, position: int,
                    reference: business.Code | None = Query(None), user: str = Depends(require_editor)):
    with get_db() as db:
        _, _, record_id, item, versions, rows, _, queued = proposal_context(
            db, user, workflow_id, run_id, node_id, position, lookup=reference)
        decisions = orders.reviews(db, run_id, node_id, position)
        return {"record_id":record_id, "version":len(versions), "proposal":review_summary(item, queued),
                "reviews":[{"revision":d.revision, "action":d.action, "at":d.at, "reason":d.reason,
                            "actor_id":d.actor_id, "correction":d.correction} for d in decisions],
                "messages":[{"id":k, "text":rows[k].text, "cited":k in item["evidence"]} for k in business.review_keys(item, rows)],
                "history":[{"version":v.version, "status":v.status, "at":v.at, "actor_id":v.actor_id,
                            "run_id":v.run_id, "data":v.data, "reason":v.reason} for v in versions]}


@router.post(BUSINESS_PATH + "/retry")
def retry_proposal(workflow_id: int, run_id: int, node_id: NodeId, position: int,
                   user: str = Depends(require_editor)):
    """Claim once before I/O. Never replay the graph or retry an ambiguous provider call."""
    args = user, workflow_id, run_id, node_id, position
    with get_db() as db:
        actor, _, _, item, _, rows, facts, queued = proposal_context(db, *args, lock=True)
        if superseded(queued):
            raise HTTPException(409, "A later run read this group.")
        if queued.finished_at:
            return review_summary(item, queued)
        decisions = orders.reviews(db, run_id, node_id, position)
        if (not item.get("deferred") or queued.started_at
                or (decisions and decisions[0].action in ("approve", "reject"))):
            raise HTTPException(409, "No unprocessed group.")
        definition = db.scalar(select(Run.definition).where(Run.id == run_id))
        node = Extract.model_validate(next(n for n in definition["nodes"] if n["id"] == node_id))
        queued.started_at, queued.started_by = now_utc(), actor
        revision = len(decisions)
    older = [key for key in item.get("context_ids", []) if key in rows]
    result, _ = asyncio.run(business.read_group(node, item["input_ids"], older, facts, rows, lambda: 12))
    with get_db() as db:
        current, _, _, original, _, _, _, queued = proposal_context(db, *args, lock=True)
        if (actor != current or queued.started_by != actor or queued.finished_at
                or item["fingerprint"] != original["fingerprint"]
                or revision != len(orders.reviews(db, run_id, node_id, position))):
            raise HTTPException(409, "Review changed during extraction.")
        queued.finished_at, queued.proposal = now_utc(), result
        return review_summary(result, queued)


@router.post(BUSINESS_PATH)
def approve_proposal(workflow_id: int, run_id: int, node_id: NodeId, position: int, body: business.Approval,
                     user: str = Depends(require_editor)):
    from sqlalchemy.exc import IntegrityError
    with get_db() as db:
        actor, workspace, record_id, item, versions, rows, _, queued = proposal_context(
            db, user, workflow_id, run_id, node_id, position, lock=True,
            entry=body if body.action == "approve" and body.evidence is not None else None)
        if queued.started_at and not queued.finished_at and now_utc() < queued.started_at + timedelta(minutes=1):
            raise HTTPException(409, "Extraction in progress.")
        decisions = orders.reviews(db, run_id, node_id, position)
        terminal = decisions and decisions[0].action in ("approve", "reject")
        if terminal and decisions[0].action != body.action:
            raise HTTPException(409, "Review already closed.")
        if not terminal and body.review_revision != len(decisions):
            raise HTTPException(409, "Review changed. Reload it.")
        decision = orders.Review(run_id=run_id, node_id=node_id, position=position, actor_id=actor,
                                 at=now_utc(), reason=body.reason, action=body.action,
                                 revision=len(decisions)+1, correction=body.correction)
        if body.action != "approve":
            if body.correction is not None:
                raise HTTPException(422, "Corrections require approval.")
            if not terminal:
                db.add(decision)
            return {"status":body.action, "duplicate":bool(terminal)}
        if item["status"] != "valid" or not item["evidence"]:
            raise HTTPException(409, "Insufficient evidence.")
        typed = body.evidence is not None
        original = None if typed else item["data"]
        if body.correction is not None and not typed:
            try:
                schema = business.SCHEMAS.get(item["task"], business.Finding)
                corrected = schema.model_validate(body.correction)
            except ValueError:
                raise HTTPException(422, "Invalid correction.") from None
            data = corrected.model_dump()
            if (data.get("reference") != original.get("reference")
                    or data.get("intent") != original.get("intent")
                    or data.get("currency") != original.get("currency")):
                raise HTTPException(422, "Cannot change reference, currency or intent.")
            item = {**item, "data":data}
        if not typed and (item["task"] in ("order", "feedback", "product") or body.correction is not None):
            schema = business.SCHEMAS.get(item["task"], business.Finding)
            if not business.supported(schema.model_validate(item["data"]), item["input_ids"], rows, item["evidence"]):
                raise HTTPException(422, "Insufficient evidence for the reviewed data.")
        event = business.digest(sorted(item["evidence"], key=order))
        previous = versions[0] if versions else None
        duplicate = next((v for v in versions if v.event_key == event), None)
        if duplicate:
            if not business.same_data(item["task"], duplicate.evidence["proposal"], item["data"]):
                raise HTTPException(409, "Evidence already used with different data.")
            if not terminal:
                db.add(decision)
            return {"record_id":record_id, "version":previous.version, "status":previous.status, "duplicate":True}
        source_at = max(rows[k].at for k in item["evidence"])
        if previous and source_at < previous.source_at:
            raise HTTPException(409, "This proposal predates the latest approved change.")
        if body.version != len(versions):
            raise HTTPException(409, "Review the latest record version.")
        try:
            status, data = business.transition(item["task"], item["data"], previous, record_id)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        if item["task"] == "order":
            lock_workspace(db, workspace, actor)
            rules = orders.policy(db, workspace)
            rules.check(data)
            decision.at = now_utc()
            if rules.closed_until and decision.at < datetime.fromisoformat(rules.closed_until).replace(tzinfo=None):
                raise HTTPException(409, "Accounting period closed.")
            data["adjustment"] = orders.adjustment(data, previous)
            data["policy_revision"] = rules.revision
        db.add(decision)
        row = business.BusinessVersion(
            record_id=record_id, version=body.version+1, workspace_id=workspace, workflow_id=workflow_id,
            run_id=run_id, task=item["task"], actor_id=actor, at=decision.at, reason=body.reason,
            status=status, data=data, event_key=event, source_at=source_at,
            evidence={"account":item["account"], "room":rows[item["input_ids"][0]].room, "original":original,
                      "input_ids":item["input_ids"], "node_id":node_id, "position":position, "proposal":item["data"],
                      **{k:item[k] for k in ("evidence","model","prompt_version","schema_version","fingerprint")}})
        db.add(row)
        try:
            db.flush()
        except IntegrityError:
            raise HTTPException(409, "Concurrent approval. Reload the record.") from None
        return {"record_id":record_id, "version":row.version, "status":status, "duplicate":False}


def lock_workspace(db, workspace_id, actor_id, *, lock=True):
    query = select(Workspace.id).where(Workspace.id == workspace_id, Workspace.owner_id == actor_id)
    if not db.scalar(query.with_for_update() if lock else query):
        raise HTTPException(403, "Workspace owner required.")


@router.get("/workspaces/{workspace_id}/order-policy")
def get_order_policy(workspace_id: int, user: str = Depends(require_editor)):
    with get_db() as db:
        lock_workspace(db, workspace_id, principal(db, user).id, lock=False)
        return orders.policy(db, workspace_id)


@router.put("/workspaces/{workspace_id}/order-policy")
def set_order_policy(workspace_id: int, rules: orders.Rules, user: str = Depends(require_editor)):
    with get_db() as db:
        actor = principal(db, user).id
        lock_workspace(db, workspace_id, actor)
        old = orders.policy(db, workspace_id)
        if rules.revision != old.revision:
            raise HTTPException(409, "Policy changed.")
        now = now_utc()
        if rules.closed_until is not None:
            try:
                end = datetime.fromisoformat(rules.closed_until)
                if end.tzinfo is None:
                    raise ValueError
                end = end.astimezone(timezone.utc).replace(tzinfo=None)
            except ValueError:
                raise HTTPException(422, "Supply an ISO timestamp with offset.") from None
            if end > now:
                raise HTTPException(422, "Cannot close a future period.")
            rules.closed_until = end.isoformat() + "+00:00"
        if old.closed_until and (not rules.closed_until or
                                 datetime.fromisoformat(rules.closed_until) < datetime.fromisoformat(old.closed_until)):
            raise HTTPException(409, "Closed periods cannot be reopened.")
        rules.revision += 1
        db.add(orders.Policy(workspace_id=workspace_id, revision=rules.revision,
                             actor_id=actor, at=now, config=rules.model_dump()))
        return rules


@router.get("/workspaces/{workspace_id}/business-reviews")
def business_queue(workspace_id: int, before: int | None = Query(None, gt=0),
                   user: str = Depends(require_editor)):
    with get_db() as db:
        lock_workspace(db, workspace_id, principal(db, user).id, lock=False)
        index, review = orders.ReviewItem, orders.Review
        decisions = select(review.revision).where(review.run_id == index.run_id,
            review.node_id == index.node_id, review.position == index.position)
        query = (select(index, Run.at, Run.sources, Run.channel_id, Run.thread_id,
                        WorkspaceWorkflow, Workflow.name, decisions.exists().label("waiting"))
                 .join_from(index, Run, Run.id == index.run_id)
                 .join(Workflow, Workflow.id == Run.workflow_id)
                 .join(WorkspaceWorkflow, WorkspaceWorkflow.workflow_id == Workflow.id)
                 .where(index.workspace_id == workspace_id, WorkspaceWorkflow.workspace_id == workspace_id,
                        Workflow.id.in_(accessible_ids(db, user, workspace_id)), Run.revision == Workflow.revision,
                        or_(index.finished_at.is_(None), index.started_at.is_not(None)),
                        ~decisions.where(review.action.in_(("approve", "reject"))).exists()))
        if before:
            query = query.where(index.id < before)
        page = db.execute(query.order_by(index.id.desc()).limit(21)).all()
        groups = defaultdict(list)
        for row in page[:20]:
            groups[business.digest(run_record(row)["accounts"])].append(row)
        visible = {}
        for group in groups.values():
            first = group[0]
            scope = first.WorkspaceWorkflow
            try:
                source = Messages(db, recorded_parts(db, user, scope, run_record(first)))
            except HTTPException as exc:
                if exc.status_code not in (403, 404, 409):
                    raise
                continue
            keys = list(dict.fromkeys(k for row in group for k in row[0].proposal["input_ids"]))
            rows = source.rows(db, keys, ("text", "at", "room"))
            facts = dict(event_facts(db, source, keys))
            for row in group:
                queued = row[0]
                item = queued.proposal
                keys = item["input_ids"]
                try:
                    verified_proposal(item, {k:rows[k] for k in keys if k in rows},
                                      {k:facts[k] for k in keys if k in facts})
                except HTTPException as exc:
                    if exc.status_code != 409:
                        raise
                    continue
                visible[queued.id] = {"workflow_id":row.WorkspaceWorkflow.workflow_id, "name":row.name, "run_id":queued.run_id,
                                      "node_id":queued.node_id, "position":queued.position, "at":row.at,
                                      "waiting":row.waiting, "proposal":review_summary(item, queued)}
        return {"items":[visible[r[0].id] for r in page[:20] if r[0].id in visible],
                "before":page[19][0].id if len(page)>20 else None}
