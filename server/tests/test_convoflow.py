from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
import json
import os
from uuid import uuid4

from fastapi import FastAPI
import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app import admin_routes, convoflow, convoflow_action, convoflow_worker
from app.convoflow_action import WorkspaceDestination
from app.convoflow_artifacts import ArtifactFile, MIME_TYPES, WorkspaceTemplate
from app.convoflow_schedule_types import AuditEvent, Delivery, Job, JobPage, Schedule, ScheduleInput, WorkerPulse, next_occurrence
from app.auth import create_access_token
from server import enforce_admin_scope
from app.convohub_registry import Workspace, WorkspaceAccess, WorkspaceChannel, HubChannel, HubGrant, HubLineAccount, RegistryBase
from app.convohub_registry_line import HubLineMessage, HubLineThread
from app.orm_models import Admin, ApiKey, TeamAgent, TeamToolAssignment, Tool, ToolSecret
from tests.reviewing import ReviewingClient

URL = "/api/admin/convoflow"
WORKFLOWS = f"{URL}/workflows"
CLOCK = datetime(2026, 11, 26, 12)


def message(key, thread, at, body, status="received", role="user"):
    return HubLineMessage(id=key, thread_id=thread, at=at, text=body, status=status, role=role)


@pytest.fixture
def client(monkeypatch):
    # A full graph may reach a summary even when testing an unrelated step.
    for key in ("OPENAI_API_KEY", "ENRICHMENT_API_KEY"):
        monkeypatch.setenv(key, "")
    postgres = os.getenv("CONVOHUB_TEST_DATABASE_URL")
    base = create_engine(postgres) if postgres else None
    schema = "convoflow_test_" + uuid4().hex
    if base:
        with base.begin() as connection:
            connection.execute(text(f"CREATE SCHEMA {schema}"))
        engine = create_engine(postgres, connect_args={"options": f"-csearch_path={schema}"})
    else:
        engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    try:
        for model in (convoflow.business.BusinessVersion, convoflow.orders.Policy, convoflow.orders.Review, Admin, TeamAgent, ApiKey, convoflow.Workflow, convoflow.WorkspaceWorkflow, convoflow.Run, convoflow.orders.ReviewItem, convoflow.StepRun, Schedule, Job, JobPage, Delivery, AuditEvent, WorkerPulse, ArtifactFile, convoflow.simulator.Receipt, Tool, TeamToolAssignment, WorkspaceDestination, convoflow_action.WorkspaceReportGrant, WorkspaceTemplate, ToolSecret):
            model.__table__.create(engine)
        from app.convoflow_incidents import TABLES
        for table in TABLES:
            table.create(engine)
        RegistryBase.metadata.create_all(engine)

        @contextmanager
        def get_db():
            with Session(engine) as db, db.begin():
                yield db

        with get_db() as db:
            db.add_all(Admin(id=key, username=user, password_hash="unused") for key, user in [(1, "owner"), (2, "other")])
            db.flush()
            db.add_all(HubChannel(id=key, owner_id=owner, name=name, kind="line") for key, owner, name in [
                (1, 1, "Test OA"), (2, 2, "Other OA"),
            ])
            db.flush()
            db.add_all(HubLineAccount(channel_id=key, bot_id="U" + str(key) * 32, credentials="fixture", enabled=True) for key in (1, 2))
            db.flush()
            db.add_all([
                HubLineThread(id=11, channel_id=1, recipient="C" + "1" * 32, display_name="Chaiyo", kind="group"),
                HubLineThread(id=12, channel_id=1, recipient="U" + "2" * 32, display_name="Direct", kind="user"),
                HubLineThread(id=21, channel_id=2, recipient="C" + "3" * 32, display_name="Other group", kind="group"),
            ])
            db.flush()
            db.add_all([
                message(1, 11, CLOCK - timedelta(days=1), "ร้องเรียน CASE 50%"),
                message(2, 11, CLOCK - timedelta(days=7), "ร้องเรียน CASE 50%"),
                message(3, 12, CLOCK - timedelta(hours=1), "ร้องเรียน CASE 50%"),
                message(4, 21, CLOCK - timedelta(hours=1), "ร้องเรียน CASE 50%"),
                message(5, 11, CLOCK, "ร้องเรียน CASE 50%"),
                message(6, 11, CLOCK - timedelta(hours=2), "ร้องเรียน CASE 500"),
                message(7, 11, CLOCK - timedelta(hours=2), "ร้องเรียน CASE 50%", status="removed"),
                message(8, 11, CLOCK - timedelta(hours=2), "ร้องเรียน CASE 50%", status="failed", role="assistant"),
            ])

        monkeypatch.setattr(convoflow, "get_db", get_db)
        monkeypatch.setattr(convoflow, "now_utc", lambda: CLOCK)
        monkeypatch.setattr(convoflow_worker, "get_db", get_db)
        monkeypatch.setattr(convoflow_worker, "now_utc", lambda: CLOCK)
        monkeypatch.setattr(convoflow_worker, "is_operator_only_user", lambda user: False)
        monkeypatch.setattr(convoflow_action, "get_accessible_team_ids", lambda user, role: None if user == "owner" else [])
        monkeypatch.setattr(convoflow, "is_viewer_only_user", lambda user: user == "viewer")
        app = FastAPI()
        app.middleware("http")(enforce_admin_scope)
        app.include_router(admin_routes.router)
        actor = ["owner"]
        app.dependency_overrides[convoflow.get_current_user] = lambda: actor[0]
        with ReviewingClient(app) as api:
            yield api, actor, get_db
    finally:
        engine.dispose()
        if base:
            with base.begin() as connection:
                connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
            base.dispose()


def draft(*, channel=1, room=11, days=1):
    nodes = [
        {"kind": "manual"},
        {"kind": "source", "channel_id": channel, "thread_id": room},
        {"kind": "window", "days": days},
        {"kind": "keyword", "words": ["case", "50%"], "match": "all"},
    ]
    return {"name": "Find complaints", "definition": {
        "nodes": [{**node, "id": node["kind"], "x": i * 200, "y": 0} for i, node in enumerate(nodes)],
        "edges": [{"source": a["kind"], "target": b["kind"]} for a, b in zip(nodes, nodes[1:])],
    }}


def test_delete_workflow_checks_access_revision_and_active_work(client):
    api, actor, get_db = client
    key = api.post(WORKFLOWS, json=draft()).json()["id"]
    path = f"{WORKFLOWS}/{key}"
    run_id = api.post(path + "/runs", json={"revision": 1}).json()["id"]
    assert api.put(path + "/schedule", json={"revision": 1, "enabled": True}).status_code == 200
    with get_db() as db:
        schedule = db.get(Schedule, key)
        db.add(Job(workflow_id=key, revision=1, generation=schedule.generation, due_at=CLOCK,
                   deliver=False, status="running", started_at=CLOCK))
        db.add(ArtifactFile(run_id=run_id, format="md", content=b"fixture"))
    actor[0] = "other"
    assert api.delete(path, params={"revision": 1}).status_code == 404
    actor[0] = "viewer"
    assert api.delete(path, params={"revision": 1}).status_code == 403
    actor[0] = "owner"
    assert api.delete(path, params={"revision": 2}).status_code == 409
    assert api.delete(path, params={"revision": 1}).status_code == 409
    with get_db() as db:
        db.scalar(select(Job).where(Job.workflow_id == key)).status = "queued"
        db.add(Delivery(run_id=run_id, action_id="action", status="sending", key="fixture", started_at=CLOCK))
    assert api.delete(path, params={"revision": 1}).status_code == 409
    with get_db() as db:
        db.get(Delivery, (run_id, "action")).status = "accepted"
    assert api.delete(path, params={"revision": 1}).status_code == 204
    assert api.get(WORKFLOWS).json() == []
    assert api.get(path + "/runs/latest").status_code == 404
    with get_db() as db:
        assert db.get(HubLineMessage, 1) is not None
        if db.bind.dialect.name == "postgresql":
            assert db.get(Schedule, key) is None
            assert db.get(convoflow.Run, run_id) is None
            assert db.get(Delivery, (run_id, "action")) is None
            assert db.get(ArtifactFile, (run_id, "md")) is None
            assert db.scalar(select(Job).where(Job.workflow_id == key)) is None


def test_run_by_group_and_channel_includes_exact_time_and_keyword_boundaries(client):
    api, _, db_session = client
    assert api.get(f"{URL}/sources").json() == [{"id": 1, "name": "Test OA"}]
    assert [item["id"] for item in api.get(f"{URL}/sources/1/rooms").json()["items"]] == [11, 12]
    created = api.post(WORKFLOWS, json=draft())
    assert created.status_code == 201, created.text
    workflow = f"{WORKFLOWS}/{created.json()['id']}"
    first = api.post(f"{workflow}/runs", json={"revision": 1})
    assert first.status_code == 201, first.text
    run = first.json()
    assert run["matched_count"] == 1
    assert run["messages"][0]["href"] == "/admin/convohub?line_channel_id=1&thread_id=11&message_id=1"
    assert run == api.get(f"{workflow}/runs/latest").json()
    edit = api.put(workflow, json={**draft(room=None, days=7), "revision": 1})
    assert edit.status_code == 200, edit.text
    assert edit.json()["revision"] == 2
    assert api.post(f"{workflow}/runs", json={"revision": 1}).status_code == 409
    assert api.put(workflow, json={**draft(), "revision": 1}).status_code == 409
    second = api.post(f"{workflow}/runs", json={"revision": 2}).json()
    assert [item["id"] for item in second["messages"]] == [3, 1, 2]
    assert second["matched_count"] == 3
    with db_session() as db:
        assert db.get(convoflow.Run, run["id"]).definition["nodes"][1]["thread_id"] == 11
        db.get(HubLineMessage, 3).status = "removed"
    assert [item["id"] for item in api.get(f"{workflow}/runs/latest").json()["messages"]] == [1, 2]


def test_acl_rechecked_on_save_run_and_history(client):
    api, actor, db_session = client
    assert api.get(f"{URL}/sources/2/rooms").status_code == 404
    assert api.post(WORKFLOWS, json=draft(room=21)).status_code == 404
    assert api.post(WORKFLOWS, json=draft(channel=2, room=21)).status_code == 404
    with db_session() as db:
        db.add(HubGrant(channel_id=2, user_id=1))
    created = api.post(WORKFLOWS, json=draft(channel=2, room=21)).json()
    workflow = f"{WORKFLOWS}/{created['id']}"
    assert api.post(f"{workflow}/runs", json={"revision": 1}).status_code == 201
    with db_session() as db:
        db.delete(db.get(HubGrant, (2, 1)))
    assert api.post(f"{workflow}/runs", json={"revision": 1}).status_code == 404
    assert api.get(f"{workflow}/runs/latest").status_code == 404
    actor[0] = "other"
    assert api.get(WORKFLOWS).json() == []
    assert api.get(f"{workflow}/runs/latest").status_code == 404
    assert api.put(workflow, json={**draft(), "revision": 1}).status_code == 404


def test_incomplete_and_cyclic_drafts_do_not_run(client):
    api, _, db_session = client
    payload = draft()
    payload["definition"]["edges"][2] = {"source": "window", "target": "source"}
    saved = api.post(WORKFLOWS, json=payload)
    assert saved.status_code == 201
    assert api.post(f"{WORKFLOWS}/{saved.json()['id']}/runs", json={"revision": 1}).status_code == 422
    with db_session() as db:
        assert db.scalar(select(convoflow.Run.id)) is None


def test_viewer_cannot_create_workflow(client):
    api, actor, _ = client
    actor[0] = "viewer"
    assert api.post(WORKFLOWS, json=draft()).status_code == 403


def logic_draft():
    payload = draft(room=None)
    steps = payload["definition"]["nodes"]
    steps[-1]["words"] = ["50%"]
    for kind, params in [
        ("semantic", {"rule": "ลูกค้าแจ้งปัญหาสินค้า"}),
        ("choice", {}),
        ("condition", {"minimum": 2}),
    ]:
        steps.append({"kind": kind, "id": kind, "x": 0, "y": 0, **params})
    payload["definition"]["edges"].extend([
        {"source": "keyword", "target": "semantic"},
        {"source": "semantic", "target": "choice", "branch": "match"},
        {"source": "choice", "target": "condition", "branch": "product_usage"},
    ])
    return payload


def test_repeated_conditions_run_with_their_own_thresholds(client):
    api, _, _ = client
    payload = draft(room=None)
    definition = payload["definition"]
    for index, minimum in enumerate((1, 2, 3, 4, 5, 6, 7), 1):
        key = "condition" if index == 1 else f"condition-{index}"
        parent = "keyword" if index == 1 else definition["nodes"][-1]["id"]
        definition["nodes"].append({"kind": "condition", "id": key, "x": 0, "y": index * 200, "minimum": minimum})
        branch = None if index == 1 else ("true" if index <= 3 else "false")
        definition["edges"].append({"source": parent, "target": key, "branch": branch})
    created = api.post(WORKFLOWS, json=payload)
    assert created.status_code == 201, created.text
    path = f"{WORKFLOWS}/{created.json()['id']}"
    result = api.post(path + "/runs", json={"revision": 1})
    assert result.status_code == 201, result.text
    trace = result.json()["logic"]
    assert [node["node_id"] for node in trace] == ["condition", *(f"condition-{i}" for i in range(2, 8))]
    assert [next(branch["key"] for branch in node["branches"] if branch["selected"]) for node in trace] == [
        "true", "true", "false", "false", "false", "false", "false",
    ]
    assert api.get(path + "/runs/latest").json()["logic"] == trace


def test_manual_run_stream_emits_node_states_and_persists_final_history(client):
    api, actor, _ = client
    payload = draft(room=None)
    graph = payload["definition"]
    graph["nodes"].extend([
        {"kind": "condition", "id": "condition", "x": 0, "y": 0, "minimum": 1},
        {"kind": "condition", "id": "condition-2", "x": 0, "y": 200, "minimum": 5},
        {"kind": "summary", "id": "summary", "x": 0, "y": 400},
    ])
    graph["edges"].extend([
        {"source": "keyword", "target": "condition"},
        {"source": "condition", "target": "condition-2", "branch": "true"},
        {"source": "condition", "target": "summary", "branch": "false"},
    ])
    created = api.post(WORKFLOWS, json=payload)
    path = f"{WORKFLOWS}/{created.json()['id']}/runs"
    assert created.status_code == 201, created.text
    actor[0] = "other"
    assert [json.loads(line) for line in api.post(path + "/stream", json={"revision": 1}).iter_lines()] == [
        {"type": "error", "detail": "Workflow not found."},
    ]
    actor[0] = "owner"
    with api.stream("POST", path + "/stream", json={"revision": 1}) as response:
        assert response.status_code == 200
        assert response.headers["x-accel-buffering"] == "no"
        assert response.headers["content-type"].startswith("application/x-ndjson")
        events = [json.loads(line) for line in response.iter_lines()]
    states = [(event["node_id"], event["status"]) for event in events[:-1]]
    assert states == [
        ("manual", "running"), ("manual", "succeeded"), ("source", "running"), ("source", "succeeded"),
        ("window", "running"), ("window", "succeeded"), ("keyword", "running"), ("keyword", "succeeded"),
        ("condition", "running"), ("condition", "succeeded"), ("condition-2", "running"),
        ("condition-2", "succeeded"), ("summary", "skipped"),
    ]
    assert events[-3]["branches"] == ["false"]
    result = events[-1]["run"]
    assert events[-1]["type"] == "result"
    assert api.get(path + "/latest").json() == result
    assert result["node_progress"][-1] == {"node_id": "summary", "status": "skipped", "branches": []}


def test_manual_run_stream_reports_failure_without_exposing_exception(client, monkeypatch):
    api, _, _ = client
    created = api.post(WORKFLOWS, json=draft())
    path = f"{WORKFLOWS}/{created.json()['id']}/runs"

    def fail(*args):
        raise RuntimeError("private detail")

    monkeypatch.setattr(convoflow, "read_matches", fail)
    response = api.post(path + "/stream", json={"revision": 1})
    events = [json.loads(line) for line in response.iter_lines()]
    assert [(event["node_id"], event["status"]) for event in events[-5:-1]] == [
        ("window", "running"), ("window", "succeeded"), ("keyword", "running"), ("keyword", "failed"),
    ]
    assert events[-1] == {"type": "error", "detail": "Workflow execution failed."}
    assert "private detail" not in response.text
    assert api.get(path + "/latest").json() is None


@pytest.mark.parametrize("operator,upstream,term,match,expected", [
    ("all", "true", "CASE", "contains", "true"),
    ("all", "false", "CASE", "contains", "false"),
    ("any", "false", "CASE", "contains", "true"),
    ("all", "true", "unrelated", "not_contains", "true"),
    ("all", "true", "CASE", "not_contains", "false"),
    ("any", "false", "removed secret", "contains", "false"),
])
def test_if_else_combines_count_keyword_and_upstream_branch(client, operator, upstream, term, match, expected):
    api, _, db_session = client
    payload = draft(room=None)
    with db_session() as db:
        db.get(HubLineMessage, 7).text = "CASE 50% removed secret"
    graph = payload["definition"]
    graph["nodes"].extend([
        {"kind": "condition", "id": "condition", "x": 0, "y": 0, "minimum": 2},
        {"kind": "condition", "id": "condition-2", "x": 0, "y": 0, "conditions": {
            "operator": operator, "rules": [
                {"kind": "count", "minimum": 2 if operator == "all" else 3},
                {"kind": "keyword", "term": term, "match": match},
                {"kind": "branch", "node_id": "condition", "branch": upstream},
            ],
        }},
    ])
    graph["edges"].extend([
        {"source": "keyword", "target": "condition"},
        {"source": "condition", "target": "condition-2", "branch": "true"},
    ])
    saved = api.post(WORKFLOWS, json=payload)
    assert saved.status_code == 201, saved.text
    result = api.post(f"{WORKFLOWS}/{saved.json()['id']}/runs", json={"revision": 1})
    assert result.status_code == 201, result.text
    result_node = result.json()["logic"][1]
    assert result_node["condition_group"] is True and result_node["node_id"] == "condition-2"
    chosen = next(branch for branch in result_node["branches"] if branch["selected"])
    assert chosen["key"] == expected and set(chosen["message_ids"]) == {1, 3}


@pytest.mark.parametrize("rule", [
    {"kind": "branch", "node_id": "condition", "branch": "true"},
    {"kind": "branch", "node_id": "window", "branch": "true"},
    {"kind": "keyword", "term": "  "},
])
def test_if_else_rejects_unusable_conditions_before_run(client, rule):
    api, _, _ = client
    payload = draft()
    graph = payload["definition"]
    graph["nodes"].append({"kind": "condition", "id": "condition", "x": 0, "y": 0,
                           "conditions": {"rules": [rule]}})
    graph["edges"].append({"source": "keyword", "target": "condition"})
    saved = api.post(WORKFLOWS, json=payload)
    assert saved.status_code == 201
    assert api.post(f"{WORKFLOWS}/{saved.json()['id']}/runs", json={"revision": 1}).status_code == 422


def test_artifact_uses_its_connected_summary_when_two_summaries_execute(client, monkeypatch):
    api, _, _ = client
    payload = draft(room=None)
    graph = payload["definition"]
    graph["nodes"].extend([
        {"kind": "choice", "id": "choice", "x": 0, "y": 0},
        {"kind": "summary", "id": "summary", "x": 0, "y": 0, "language": "en", "focus": "First"},
        {"kind": "summary", "id": "summary-2", "x": 0, "y": 100, "language": "th", "focus": "Second"},
        {"kind": "artifacts", "id": "artifacts", "x": 0, "y": 0, "formats": ["md"]},
    ])
    graph["edges"].extend([
        {"source": "keyword", "target": "choice"},
        {"source": "choice", "target": "summary", "branch": "complaint"},
        {"source": "choice", "target": "summary-2", "branch": "product_info"},
        {"source": "summary-2", "target": "artifacts", "branch": "artifacts"},
    ])
    answers = iter(["complaint", "product_info"])

    async def decide(*args):
        return next(answers)

    async def summarize(excerpts, *, language, focus):
        ids = [entry["id"] for entry in excerpts]
        return {"status": "ready", "points": [{"text": focus, "message_ids": ids}], "limited": False, "input_ids": ids}

    monkeypatch.setattr(convoflow, "classify_workflow_context", decide)
    monkeypatch.setattr(convoflow, "summarize", summarize)
    created = api.post(WORKFLOWS, json=payload)
    assert created.status_code == 201, created.text
    path = f"{WORKFLOWS}/{created.json()['id']}"
    result = api.post(path + "/runs", json={"revision": 1})
    assert result.status_code == 201, result.text
    run = result.json()
    assert [entry["node_id"] for entry in run["logic"]] == ["choice", "summary", "summary-2", "artifacts"]
    report = api.get(f"{path}/runs/{run['id']}/artifacts/md")
    assert report.status_code == 200
    assert "ผลสรุป" in report.text and "Second" in report.text and "First" not in report.text


def test_logic_routes_scoped_conversations_and_persists_results(client, monkeypatch):
    api, _, _ = client
    calls = []

    async def decide(context, rule):
        calls.append((context, rule))
        assert "CASE 500" not in context
        if rule is not None:
            return "match"
        return "product_usage"

    monkeypatch.setattr(convoflow, "classify_workflow_context", decide)
    saved = api.post(WORKFLOWS, json=logic_draft())
    assert saved.status_code == 201, saved.text
    path = f"{WORKFLOWS}/{saved.json()['id']}/runs"
    run = api.post(path, json={"revision": 1})
    assert run.status_code == 201, run.text
    trace = run.json()["logic"]
    assert len(calls) == 4
    assert all(rule == "ลูกค้าแจ้งปัญหาสินค้า" for _, rule in calls[:2])
    assert all(rule is None for _, rule in calls[2:])
    assert [node["kind"] for node in trace] == ["semantic", "choice", "condition"]
    assert next(out for out in trace[1]["branches"] if out["key"] == "product_usage")["room_count"] == 2
    assert trace[2]["branches"][0] == {"key": "true", "selected": True, "room_count": 2, "message_ids": [3, 1]}
    assert api.get(f"{path}/latest").json()["logic"] == trace


def test_custom_choice_routes_stable_key_and_keeps_historical_label(client, monkeypatch):
    api, _, _ = client
    payload = logic_draft()
    choice_node = next(node for node in payload["definition"]["nodes"] if node["kind"] == "choice")
    choice_node["decision"] = {
        "options": [{"key": "shipping", "label": "การจัดส่ง"}, {"key": "returns", "label": "คืนสินค้า"}],
        "min_confidence": .8,
    }
    edge = next(edge for edge in payload["definition"]["edges"] if edge["source"] == "choice")
    edge["branch"] = "shipping"
    assert len(api.get(URL + "/choice-defaults").json()) == 4

    async def decide(context, rule=None, *, choice=None):
        if rule:
            return "match"
        assert choice.min_confidence == .8
        return "shipping"

    monkeypatch.setattr(convoflow, "classify_workflow_context", decide)
    saved = api.post(WORKFLOWS, json=payload)
    assert saved.status_code == 201, saved.text
    path = f"{WORKFLOWS}/{saved.json()['id']}"
    run = api.post(path + "/runs", json={"revision": 1})
    assert run.status_code == 201, run.text
    branch = run.json()["logic"][1]["branches"][0]
    assert (branch["key"], branch["label"], branch["room_count"]) == ("shipping", "การจัดส่ง", 2)
    assert run.json()["logic"][2]["branches"][0]["selected"] is True
    choice_node["decision"]["options"][0]["label"] = "ติดตามการจัดส่ง"
    assert api.put(path, json={**payload, "revision": 1}).status_code == 200
    assert api.get(path + "/runs/latest").json()["logic"][1]["branches"][0]["label"] == "การจัดส่ง"
    edge["branch"] = "missing"
    assert api.put(path, json={**payload, "revision": 2}).status_code == 200
    assert api.post(path + "/runs", json={"revision": 3}).status_code == 422


@pytest.mark.parametrize("outcome", ["uncertain", "error"])
def test_uncertain_and_service_error_skip_downstream(client, monkeypatch, outcome):
    api, _, _ = client

    async def decide(context, rule):
        assert rule is not None
        if outcome == "error":
            raise convoflow.DecisionUnavailable()
        return None

    monkeypatch.setattr(convoflow, "classify_workflow_context", decide)
    payload = logic_draft()
    saved = api.post(WORKFLOWS, json=payload).json()
    trace = api.post(f"{WORKFLOWS}/{saved['id']}/runs", json={"revision": 1}).json()["logic"]
    assert next(branch for branch in trace[0]["branches"] if branch["selected"])["key"] == outcome
    assert trace[1]["skipped"] and trace[2]["skipped"]


def test_invalid_branch_rejected_without_model_call(client):
    api, _, _ = client
    payload = logic_draft()
    payload["definition"]["edges"][-1]["branch"] = "unknown"
    created = api.post(WORKFLOWS, json=payload).json()
    assert api.post(f"{WORKFLOWS}/{created['id']}/runs", json={"revision": 1}).status_code == 422


def test_summary_follows_one_branch_and_redacts_unavailable_evidence(client, monkeypatch):
    api, _, db_session = client

    async def decide(context, rule):
        return "product_info" if "แชตส่วนตัว" in context else "complaint"

    async def summarize(excerpts, *, language, focus):
        assert [row["id"] for row in excerpts] == [1]
        assert language == "en" and focus == "Returns"
        return {"status": "ready", "limited": False, "input_ids": [1],
                "points": [{"text": "A customer reports a problem.", "message_ids": [1]}]}

    with db_session() as db:
        db.get(HubLineMessage, 3).text = "สอบถามในแชตส่วนตัว case 50%"
    monkeypatch.setattr(convoflow, "classify_workflow_context", decide)
    monkeypatch.setattr(convoflow, "summarize", summarize)
    payload = draft(room=None)
    payload["definition"]["nodes"].extend([
        {"kind": "choice", "id": "choice", "x": 0, "y": 0},
        {"kind": "summary", "id": "summary", "x": 0, "y": 0, "language": "en", "focus": "Returns"},
    ])
    payload["definition"]["edges"].extend([
        {"source": "keyword", "target": "choice"},
        {"source": "choice", "target": "summary", "branch": "complaint"},
    ])
    saved = api.post(WORKFLOWS, json=payload)
    assert saved.status_code == 201, saved.text
    path = f"{WORKFLOWS}/{saved.json()['id']}/runs"
    response = api.post(path, json={"revision": 1})
    assert response.status_code == 201, response.text
    result = response.json()
    assert result["logic"][-1]["summary"] == {"status": "ready", "limited": False,
                                               "points": [{"text": "A customer reports a problem.", "message_ids": [1]}]}
    assert result["messages"][-1]["href"].endswith("&message_id=1")

    with db_session() as db:
        db.get(HubLineMessage, 1).status = "removed"
    latest = api.get(f"{path}/latest")
    assert latest.json()["logic"][-1]["summary"]["status"] == "source_unavailable"
    assert "A customer reports a problem." not in latest.text


def test_summary_in_unselected_branch_is_not_called(client, monkeypatch):
    api, _, _ = client

    async def summarize(*args, **kwargs):
        raise AssertionError("Skipped summary called the model")

    monkeypatch.setattr(convoflow, "summarize", summarize)
    payload = draft()
    payload["definition"]["nodes"].extend([
        {"kind": "condition", "id": "condition", "x": 0, "y": 0, "minimum": 50},
        {"kind": "summary", "id": "summary", "x": 0, "y": 0},
    ])
    payload["definition"]["edges"].extend([
        {"source": "keyword", "target": "condition"},
        {"source": "condition", "target": "summary", "branch": "true"},
    ])
    saved = api.post(WORKFLOWS, json=payload).json()
    response = api.post(f"{WORKFLOWS}/{saved['id']}/runs", json={"revision": 1})
    assert response.status_code == 201, response.text
    assert response.json()["logic"][-1]["skipped"] is True
    assert "summary" not in response.json()["logic"][-1]


def action_draft(api, db_session, monkeypatch):
    async def summarize(excerpts, **_):
        assert excerpts
        return {"status": "ready", "limited": False, "input_ids": [excerpts[0]["id"]],
                "points": [{"text": "Synthetic report", "message_ids": [excerpts[0]["id"]]}]}

    monkeypatch.setattr(convoflow, "summarize", summarize)
    with db_session() as db:
        db.add(Tool(id=9, name="Mock Report Destination", type="custom_api", visibility="global", config={
            "type": "custom_api", "method": "POST", "endpoint": "https://integration.invalid/reports",
            "auth_token": "fixture-secret", "request": {
                "version": 1, "headers": [], "query": [],
                "body": {"kind": "json", "value": {"summary": "{{args.report}}"}},
            },
        }))
    integration = api.get(f"{URL}/integrations").json()[0]
    assert set(integration) == {"id", "name", "version", "attachment"}
    payload = draft()
    payload["definition"]["nodes"].extend([
        {"kind": "summary", "id": "summary", "x": 0, "y": 0},
        {"kind": "action", "id": "action", "x": 0, "y": 0,
         "integration_id": integration["id"], "integration_version": integration["version"]},
    ])
    payload["definition"]["edges"].extend([
        {"source": "keyword", "target": "summary"},
        {"source": "summary", "target": "action", "branch": "success"},
    ])
    return payload


def test_preview_and_unconfirmed_delivery_never_repeat(client, monkeypatch):
    api, _, db_session = client
    calls = []

    async def send(config, args, key):
        calls.append(key)
        assert args == {"report": "Synthetic report", "message_count": 1, "workflow_name": "Find complaints"}
        assert config["auth_token"] == "fixture-secret"
        return "unconfirmed"

    monkeypatch.setattr(convoflow, "send_report", send)
    payload = action_draft(api, db_session, monkeypatch)
    workflow = f"{WORKFLOWS}/{api.post(WORKFLOWS, json=payload).json()['id']}"
    run = api.post(f"{workflow}/runs", json={"revision": 1})
    assert run.status_code == 201, run.text
    result = run.json()
    assert result["logic"][-1]["action"]["status"] == "preview"
    assert "fixture-secret" not in run.text
    assert calls == []
    url = f"{workflow}/runs/{result['id']}/deliver"
    for _ in range(2):
        response = api.post(url)
        assert response.json() == {"status": "unconfirmed", "attempts": 1}
    assert len(calls) == 1
    assert api.get(f"{workflow}/runs/latest").json()["logic"][-1]["action"]["status"] == "unconfirmed"


def test_delivery_rechecks_integration_version(client, monkeypatch):
    api, _, db_session = client
    payload = action_draft(api, db_session, monkeypatch)
    workflow = f"{WORKFLOWS}/{api.post(WORKFLOWS, json=payload).json()['id']}"
    run_id = api.post(f"{workflow}/runs", json={"revision": 1}).json()["id"]
    with db_session() as db:
        db.get(Tool, 9).updated_at = CLOCK
    assert api.post(f"{workflow}/runs/{run_id}/deliver").status_code == 409


def test_schedule_creates_one_run_at_due_time(client, monkeypatch):
    api, _, db_session = client
    saved = api.post(WORKFLOWS, json=draft())
    workflow_id = saved.json()["id"]
    path = f"{WORKFLOWS}/{workflow_id}/schedule"
    response = api.put(path, json={
        "enabled": True, "local_time": "19:01", "timezone": "Asia/Bangkok", "revision": 1,
    })
    assert response.status_code == 200, response.text
    assert response.json()["config"]["next_at"] == "2026-11-26T12:01:00+00:00"
    due = CLOCK + timedelta(minutes=1)
    if os.getenv("CONVOHUB_TEST_DATABASE_URL"):
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(convoflow_worker.enqueue_due, [due, due]))
            claims = list(pool.map(convoflow_worker.claim, [due, due]))
        assert len([key for key in claims if key is not None]) == 1
        batch = next(key for key in claims if key is not None)
    else:
        convoflow_worker.enqueue_due(due)
        convoflow_worker.enqueue_due(due)
        batch = convoflow_worker.claim(due)
    convoflow_worker.process(batch)
    status = api.get(path).json()
    assert status["last"]["status"] == "succeeded"
    assert status["last"]["at"] == "2026-11-26T12:01:00+00:00"
    assert api.get(f"{WORKFLOWS}/{workflow_id}/runs/latest").json()["at"] == status["last"]["at"]
    assert convoflow_worker.claim(due) is None
    with db_session() as db:
        assert len(db.scalars(select(Job)).all()) == 1
    assert api.put(f"{WORKFLOWS}/{workflow_id}", json={**draft(), "revision": 1}).status_code == 200
    assert api.get(path).json()["config"]["enabled"] is False
    assert api.get(path).json()["config"]["paused_by_edit"] is True
    assert api.put(path, json={"enabled": False, "local_time": "19:01", "revision": 2, "generation": status["config"]["generation"]}).status_code == 200
    assert api.get(path).json()["config"]["paused_by_edit"] is False


def test_weekly_schedule_skips_nonexistent_local_time():
    schedule = ScheduleInput(revision=1, frequency="weekly", weekday=6,
                             timezone="America/New_York", local_time="02:30")
    assert next_occurrence(schedule, datetime(2026, 3, 7, 12)) == datetime(2026, 3, 15, 6, 30)


def test_resaving_schedule_blocks_already_queued_slot(client):
    api, _, _ = client
    workflow_id = api.post(WORKFLOWS, json=draft()).json()["id"]
    path = f"{WORKFLOWS}/{workflow_id}/schedule"
    config = {"enabled": True, "local_time": "19:01", "revision": 1}
    assert api.put(path, json=config).status_code == 200
    due = CLOCK + timedelta(minutes=1)
    convoflow_worker.enqueue_due(due)
    job = convoflow_worker.claim(due)
    assert api.put(path, json={**config, "local_time": "20:00", "generation": api.get(path).json()["config"]["generation"]}).status_code == 200
    convoflow_worker.process(job)
    assert api.get(path).json()["last"]["status"] == "blocked"
    assert api.get(f"{WORKFLOWS}/{workflow_id}/runs/latest").json() is None


def test_scheduled_delivery_only_when_explicitly_selected(client, monkeypatch):
    api, _, db_session = client
    calls = []

    async def send(config, args, key):
        calls.append((args, key))
        return "accepted"

    monkeypatch.setattr(convoflow, "send_report", send)
    payload = action_draft(api, db_session, monkeypatch)
    workflow_id = api.post(WORKFLOWS, json=payload).json()["id"]
    path = f"{WORKFLOWS}/{workflow_id}/schedule"
    config = {"enabled": True, "local_time": "19:01", "revision": 1}
    assert api.put(path, json=config).status_code == 200
    due = CLOCK + timedelta(minutes=1)
    convoflow_worker.enqueue_due(due)
    convoflow_worker.process(convoflow_worker.claim(due))
    assert calls == []
    assert api.get(f"{WORKFLOWS}/{workflow_id}/runs/latest").json()["logic"][-1]["action"]["status"] == "preview"

    assert api.put(path, json={**config, "local_time": "19:02", "deliver": True, "generation": api.get(path).json()["config"]["generation"]}).status_code == 200
    due = CLOCK + timedelta(minutes=2)
    convoflow_worker.enqueue_due(due)
    convoflow_worker.process(convoflow_worker.claim(due))
    convoflow_worker.enqueue_due(due)
    assert convoflow_worker.claim(due) is None
    assert len(calls) == 1
    info = api.get(path).json()["last"]
    assert info["status"] == "succeeded"
    assert info["run_id"] is not None
    output = api.get(f"{WORKFLOWS}/{workflow_id}/runs/{info['run_id']}").json()
    assert output["logic"][-1]["action"]["status"] == "accepted"


def test_artifacts_are_stored_per_run_and_follow_source_permissions(client, monkeypatch):
    api, actor, db_session = client

    async def summarize(excerpts, **_):
        key = excerpts[0]["id"]
        return {"status": "ready", "limited": False, "input_ids": [key],
                "points": [{"text": "ลูกค้าต้องการเปลี่ยนสินค้า", "message_ids": [key]}]}

    monkeypatch.setattr(convoflow, "summarize", summarize)
    with db_session() as db:
        db.add(HubGrant(channel_id=2, user_id=1))
    payload = draft(channel=2, room=21)
    payload["definition"]["nodes"].extend([
        {"kind": "summary", "id": "summary", "x": 0, "y": 0},
        {"kind": "artifacts", "id": "artifacts", "x": 0, "y": 0, "formats": list(MIME_TYPES)},
    ])
    payload["definition"]["edges"].extend([
        {"source": "keyword", "target": "summary"},
        {"source": "summary", "target": "artifacts", "branch": "artifacts"},
    ])
    created = api.post(WORKFLOWS, json=payload)
    assert created.status_code == 201, created.text
    workflow = f"{WORKFLOWS}/{created.json()['id']}"
    runs = [api.post(f"{workflow}/runs", json={"revision": 1}) for _ in range(2)]
    assert all(run.status_code == 201 for run in runs), [run.text for run in runs]
    older, newer = [run.json() for run in runs]
    info = older["logic"][-1]["artifacts"]
    assert info["status"] == "ready" and set(file["format"] for file in info["files"]) == MIME_TYPES.keys()
    history = api.get(f"{workflow}/artifacts").json()["items"]
    assert [item["run_id"] for item in history] == [newer["id"], older["id"]]
    for fmt, media in MIME_TYPES.items():
        url = f"{workflow}/runs/{older['id']}/artifacts/{fmt}"
        downloaded = api.get(url)
        assert downloaded.status_code == 200, downloaded.text
        assert downloaded.headers["content-type"] == media
        assert downloaded.headers["cache-control"] == "private, no-store"
        assert downloaded.headers["content-disposition"].endswith(f'.{fmt}"')
        with db_session() as db:
            assert db.get(ArtifactFile, (older["id"], fmt)).content == downloaded.content

    actor[0] = "other"  # Owns the LINE channel but does not own the workflow.
    assert api.get(f"{workflow}/artifacts").status_code == 404
    assert api.get(f"{workflow}/runs/{older['id']}/artifacts/md").status_code == 404
    actor[0] = "owner"
    with db_session() as db:
        grant = db.get(HubGrant, (2, 1))
        db.delete(grant)
    assert api.get(f"{workflow}/artifacts").json()["items"] == []
    assert api.get(f"{workflow}/runs/{older['id']}/artifacts/md").status_code == 404
    with db_session() as db:
        db.add(HubGrant(channel_id=2, user_id=1))
        db.get(HubLineMessage, 4).status = "removed"
    assert api.get(f"{workflow}/artifacts").json()["items"] == []
    assert api.get(f"{workflow}/runs/{older['id']}/artifacts/md").status_code == 404
    assert api.get(f"{workflow}/runs/latest").json()["logic"][-1]["artifacts"]["status"] == "source_unavailable"


def test_artifacts_can_run_alongside_action_and_isolate_a_format_failure(client, monkeypatch):
    api, _, db_session = client
    payload = action_draft(api, db_session, monkeypatch)
    payload["definition"]["nodes"].append({
        "kind": "artifacts", "id": "artifacts", "x": 0, "y": 0, "formats": ["md", "pdf"],
    })
    payload["definition"]["edges"].append({"source": "summary", "target": "artifacts", "branch": "artifacts"})

    def broken(_report):
        raise ValueError("Fixture generator failure")

    monkeypatch.setitem(convoflow.RENDERERS, "pdf", broken)
    saved = api.post(WORKFLOWS, json=payload).json()
    response = api.post(f"{WORKFLOWS}/{saved['id']}/runs", json={"revision": 1})
    assert response.status_code == 201, response.text
    nodes = response.json()["logic"]
    assert nodes[-1]["action"]["status"] == "incomplete"
    result = nodes[-2]["artifacts"]
    assert result["status"] == "partial" and result["failed"] == ["pdf"]
    assert [item["format"] for item in result["files"]] == ["md"]


def test_workspace_flow_pins_sources_and_rechecks_run_and_artifact_access(client, monkeypatch):
    api, actor, db_session = client
    personal = api.post(WORKFLOWS, json=draft()).json()["id"]
    with db_session() as db:
        db.add_all([Admin(id=3, username="manager", password_hash="unused"),
                    Admin(id=4, username="auditor", password_hash="unused")])
        db.add_all([Workspace(id=11, name="Shop A", owner_id=1), Workspace(id=22, name="Shop B", owner_id=2)])
        db.add(HubChannel(id=3, name="Shop A restricted", kind="line"))
        db.flush()
        db.add_all([WorkspaceChannel(channel_id=num, workspace_id=scope) for num, scope in [(1, 11), (2, 22), (3, 11)]])
        db.add(HubLineAccount(channel_id=3, credentials="fixture", enabled=True))
        db.flush()
        db.add_all([WorkspaceAccess(channel_id=1, user_id=3, role="manager"),
                    WorkspaceAccess(channel_id=3, user_id=3, role="viewer"),
                    WorkspaceAccess(channel_id=1, user_id=4, role="viewer")])

    async def summarize(excerpts, **_):
        key = excerpts[0]["id"]
        return {"status": "ready", "limited": False, "input_ids": [key],
                "points": [{"text": "Scoped order question", "message_ids": [key]}]}

    monkeypatch.setattr(convoflow, "summarize", summarize)
    monkeypatch.setattr(convoflow, "is_viewer_only_user", lambda user: user == "manager")
    payload = draft()
    payload["definition"]["nodes"].extend([
        {"kind": "summary", "id": "summary", "x": 0, "y": 0},
        {"kind": "artifacts", "id": "artifacts", "x": 0, "y": 0, "formats": ["md"]},
    ])
    payload["definition"]["edges"].extend([
        {"source": "keyword", "target": "summary"},
        {"source": "summary", "target": "artifacts", "branch": "artifacts"},
    ])
    actor[0] = "manager"
    headers = {"Authorization": "Bearer " + create_access_token({"sub": actor[0], "is_workspace_only": True})}
    workspace = {"workspace_id": 11}
    assert api.get(f"{URL}/scopes", headers=headers).json() == {"personal": False, "workspaces": [{"id": 11, "name": "Shop A"}]}
    assert api.get(f"{URL}/sources", params=workspace, headers=headers).json() == [{"id": 1, "name": "Test OA"}]
    assert api.get(f"{URL}/sources", params={"workspace_id": 22}, headers=headers).status_code == 404
    assert api.get(f"{URL}/sources/3/rooms", params=workspace, headers=headers).status_code == 404
    assert api.get(f"{URL}/sources/1/rooms", headers=headers).status_code == 404
    assert [row["id"] for row in api.get(f"{URL}/sources/1/rooms", params=workspace, headers=headers).json()["items"]] == [11, 12]
    assert api.post(WORKFLOWS, json=payload, headers=headers).status_code == 404
    assert api.post(WORKFLOWS, json={**draft(channel=2, room=21), **workspace}, headers=headers).status_code == 404
    assert api.post(WORKFLOWS, json={**draft(channel=1, room=21), **workspace}, headers=headers).status_code == 404
    assert api.post(f"{WORKFLOWS}/{personal}/runs/stream", json={"revision": 1}, headers=headers).json()["type"] == "error"

    created = api.post(WORKFLOWS, json={**payload, **workspace}, headers=headers)
    assert created.status_code == 201, created.text
    key = created.json()["id"]
    assert created.json()["workspace_id"] == 11 and created.json()["channel_id"] == 1
    with db_session() as db:
        assert db.get(convoflow.Workflow, key).owner_id == 1
    path = f"{WORKFLOWS}/{key}"
    assert [row["id"] for row in api.get(WORKFLOWS, params=workspace, headers=headers).json()] == [key]
    assert api.get(WORKFLOWS, headers=headers).json() == []
    assert api.put(path, json={**draft(channel=3, room=None), "revision": 1}, headers=headers).status_code == 404
    edited = api.put(path, json={**payload, "name": "Workspace order report", "revision": 1}, headers=headers)
    assert edited.status_code == 200, edited.text
    forbidden = draft()
    forbidden["definition"]["nodes"].append({"kind": "action", "id": "action", "x": 0, "y": 0,
                                                  "integration_id": 999, "integration_version": "unapproved"})
    assert api.put(path, json={**forbidden, "revision": 2}, headers=headers).status_code == 409
    assert api.get(path + "/schedule", headers=headers).json() == {"config": None, "last": None}

    streamed = api.post(path + "/runs/stream", json={"revision": 2}, headers=headers)
    assert streamed.status_code == 200
    events = [json.loads(entry) for entry in streamed.text.splitlines()]
    assert events[-1]["type"] == "result", events[-1]
    run = events[-1]["run"]
    assert [row["id"] for row in run["messages"]] == [1]
    run_path = f"{path}/runs/{run['id']}"
    file_path = run_path + "/artifacts/md"
    downloaded = api.get(file_path, headers=headers)
    assert downloaded.status_code == 200
    assert b"Scoped order question" in downloaded.content
    assert api.get(f"{path}/runs", headers=headers).json()[0]["id"] == run["id"]
    assert api.get(f"{path}/artifacts", headers=headers).json()["items"][0]["run_id"] == run["id"]
    assert api.post(run_path + "/deliver", headers=headers).status_code == 422

    actor[0] = "owner"
    assert api.get(file_path).content == downloaded.content
    assert [row["id"] for row in api.get(WORKFLOWS).json()] == [personal]
    for unauthorized in ("other", "auditor"):
        actor[0] = unauthorized
        for endpoint in (f"{path}/runs", f"{path}/runs/latest", run_path, f"{path}/artifacts", file_path):
            assert api.get(endpoint).status_code == 404
        assert api.post(f"{path}/runs", json={"revision": 2}).status_code == 404

    async def revoke_after_start(excerpts, **kwargs):
        with db_session() as db:
            db.delete(db.get(WorkspaceAccess, (1, 3)))
        return await summarize(excerpts, **kwargs)

    monkeypatch.setattr(convoflow, "summarize", revoke_after_start)
    actor[0] = "manager"
    assert api.post(path + "/runs", json={"revision": 2}, headers=headers).status_code == 404
    for endpoint in (f"{path}/runs", run_path, f"{path}/artifacts", file_path):
        assert api.get(endpoint, headers=headers).status_code == 404
    actor[0] = "owner"
    assert [row["id"] for row in api.get(f"{path}/runs").json()] == [run["id"]]


@pytest.mark.parametrize("revoked", ["manager_before_run", "actor_changed", "destination_before_run", "destination_before_send", "tool_changed", None])
def test_workspace_schedule_rechecks_authority(client, monkeypatch, revoked):
    api, actor, db_session = client
    payload = {**action_draft(api, db_session, monkeypatch), "workspace_id": 11}
    with db_session() as db:
        db.get(Tool, 9).created_by_admin_id = 1
        db.add(Admin(id=3, username="manager", password_hash="unused"))
        db.add_all([Workspace(id=11, name="Shop A", owner_id=1), Workspace(id=22, name="Shop B", owner_id=2)])
        db.flush()
        db.add_all([WorkspaceChannel(channel_id=1, workspace_id=11), WorkspaceChannel(channel_id=2, workspace_id=22)])
        db.flush()
        db.add(WorkspaceAccess(channel_id=1, user_id=3, role="manager"))
        db.flush()
        payload["definition"]["nodes"][-1]["integration_version"] = convoflow_action.version(db.get(Tool, 9))
    grants = f"{URL}/workspaces/11/channels/1/destinations"
    integration_list = f"{URL}/integrations?workspace_id=11&channel_id=1"
    assert api.get(integration_list).json() == []
    assert api.put(grants + "/9").status_code == 204
    actor[0] = "other"
    assert api.get(grants).status_code == 404
    assert api.get(integration_list).status_code == 404
    assert api.put(f"{URL}/workspaces/22/channels/2/destinations/9").status_code == 404
    assert api.get(f"{URL}/integrations?workspace_id=22&channel_id=2").json() == []
    actor[0] = "manager"
    assert api.put(grants + "/9").status_code == 404
    assert api.get(integration_list).json() == [{
        "id": 9, "name": "Mock Report Destination", "version": payload["definition"]["nodes"][-1]["integration_version"], "attachment": False,
    }]
    created = api.post(WORKFLOWS, json=payload)
    assert created.status_code == 201, created.text
    workflow_id = created.json()["id"]
    path = f"{WORKFLOWS}/{workflow_id}/schedule"
    assert api.put(path, json={"enabled": True, "local_time": "19:01", "revision": 1, "deliver": True}).status_code == 200
    with db_session() as db:
        assert db.get(Schedule, workflow_id).run_as_id == 3

    due = CLOCK + timedelta(minutes=1)
    convoflow_worker.enqueue_due(due)
    batch = convoflow_worker.claim(due)

    assert api.get(URL + "/health?workspace_id=11").json()["oldest_at"] == convoflow.utc_string(due)
    assert api.get(URL + "/health?workspace_id=22").status_code == 404
    assert api.get(URL + "/health").json()["oldest_at"] is None
    assert api.get(f"{WORKFLOWS}/{workflow_id}/audit").json()["events"][0]["actor_id"] == 3

    def revoke_destination():
        actor[0] = "owner"
        assert api.delete(grants + "/9").status_code == 204
        assert api.get(integration_list).json() == []

    if revoked == "actor_changed":
        with db_session() as db:
            db.get(Schedule, workflow_id).run_as_id = 1
    if revoked == "manager_before_run":
        with db_session() as db:
            db.delete(db.get(WorkspaceAccess, (1, 3)))
    if revoked == "destination_before_run":
        revoke_destination()
    if revoked == "tool_changed":
        with db_session() as db:
            db.get(Tool, 9).updated_at += timedelta(seconds=1)
    if revoked == "destination_before_send":
        build_run = convoflow_worker.build_run

        def build_then_revoke(*args, **kwargs):
            result = build_run(*args, **kwargs)
            revoke_destination()
            return result

        monkeypatch.setattr(convoflow_worker, "build_run", build_then_revoke)
    calls = []

    if os.getenv("CONVOHUB_TEST_DATABASE_URL"):
        freeze = convoflow.frozen_pages

        def check_snapshot(*args):
            with db_session() as other:
                assert other.scalar(select(HubChannel.id).where(HubChannel.id == 1).with_for_update(nowait=True)) == 1
            return freeze(*args)

        monkeypatch.setattr(convoflow, "frozen_pages", check_snapshot)

    async def send(config, args, key):
        if os.getenv("CONVOHUB_TEST_DATABASE_URL"):
            with db_session() as other:
                assert other.scalar(select(HubChannel.id).where(HubChannel.id == 1).with_for_update(nowait=True)) == 1
        calls.append(args["report"])
        return "accepted"

    monkeypatch.setattr(convoflow, "send_report", send)
    convoflow_worker.process(batch)
    with db_session() as db:
        job = db.get(Job, batch.job_id)
        expected_run = revoked in (None, "destination_before_send")
        assert job.status == ("succeeded" if revoked is None else "blocked")
        assert job.actor_id == 3
        if expected_run:
            assert db.get(convoflow.Run, job.run_id).actor_id == 3
        assert db.get(Schedule, workflow_id).enabled == (revoked is None)
        assert (job.run_id is not None) == expected_run
        assert (db.scalar(select(convoflow.Run.id).where(convoflow.Run.workflow_id == workflow_id)) is not None) == expected_run
        assert (db.scalar(select(Delivery.status)) == "accepted") == (revoked is None)
    assert calls == (["Synthetic report"] if revoked is None else [])


def step_draft(*extra):
    payload = draft(room=None)
    graph = payload["definition"]
    graph["nodes"].extend([
        {"kind": "semantic", "id": "semantic", "x": 0, "y": 0, "rule": "ลูกค้าแจ้งปัญหา"},
        {"kind": "condition", "id": "condition", "x": 0, "y": 0, "minimum": 1},
        {"kind": "summary", "id": "summary", "x": 0, "y": 0},
        *extra,
    ])
    graph["edges"].extend([
        {"source": "keyword", "target": "semantic"},
        {"source": "semantic", "target": "condition", "branch": "match"},
        {"source": "condition", "target": "summary", "branch": "true"},
    ])
    return payload


def step_path(key, node):
    return f"{WORKFLOWS}/{key}/steps/{node}/runs"


def test_step_on_chain_and_fresh_logic_reads_the_filtered_query(client):
    api, _, _ = client
    payload = draft(room=None)
    payload["definition"]["nodes"].append({"kind": "condition", "id": "condition", "x": 0, "y": 0, "minimum": 2})
    payload["definition"]["edges"].append({"source": "keyword", "target": "condition"})
    key = api.post(WORKFLOWS, json=payload).json()["id"]
    window = api.post(step_path(key, "window"), json={"revision": 1})
    assert window.status_code == 201, window.text
    assert window.json()["entry"] == {
        "node_id": "window", "kind": "window", "input_count": 3, "room_count": 2, "skipped": False, "branches": []}
    assert api.post(step_path(key, "keyword"), json={"revision": 1}).json()["entry"]["input_count"] == 2
    result = api.post(step_path(key, "condition"), json={"revision": 1})
    assert result.status_code == 201, result.text
    body = result.json()
    assert body["progress"] == {"node_id": "condition", "status": "succeeded", "branches": ["true"]}
    assert body["entry"]["branches"][0] == {"key": "true", "selected": True, "room_count": 2, "message_ids": [3, 1]}


def test_step_uses_the_newest_parent_output(client, monkeypatch):
    api, _, db_session = client
    moments = iter(CLOCK + timedelta(minutes=1, seconds=second) for second in range(100))
    monkeypatch.setattr(convoflow, "now_utc", lambda: next(moments))
    answer = {11: "match", 12: "match"}

    async def decide(context, rule):
        return answer[12 if "ผู้ช่วย" in context else 11]

    monkeypatch.setattr(convoflow, "classify_workflow_context", decide)
    key = api.post(WORKFLOWS, json=step_draft()).json()["id"]
    with db_session() as db:
        db.add(message(9, 12, CLOCK - timedelta(minutes=30), "case 50% ตอบแล้ว", status="accepted", role="assistant"))
    assert api.post(f"{WORKFLOWS}/{key}/runs", json={"revision": 1}).status_code == 201
    answer[12] = "no_match"
    assert api.post(step_path(key, "semantic"), json={"revision": 1}).status_code == 201
    narrowed = api.post(step_path(key, "condition"), json={"revision": 1}).json()["entry"]
    assert (narrowed["input_count"], narrowed["branches"][0]["message_ids"]) == (1, [5])
    answer[12] = "match"
    assert api.post(f"{WORKFLOWS}/{key}/runs", json={"revision": 1}).status_code == 201
    widened = api.post(step_path(key, "condition"), json={"revision": 1}).json()["entry"]
    assert widened["input_count"] == 2


def test_step_names_the_topmost_upstream_node_to_run(client, monkeypatch):
    api, _, _ = client

    async def decide(context, rule):
        return "match"

    monkeypatch.setattr(convoflow, "classify_workflow_context", decide)
    key = api.post(WORKFLOWS, json=step_draft()).json()["id"]
    blocked = api.post(step_path(key, "summary"), json={"revision": 1})
    assert blocked.status_code == 409
    assert blocked.json()["detail"] == {"code": "upstream_required", "node_id": "semantic"}
    assert api.post(step_path(key, "semantic"), json={"revision": 1}).status_code == 201
    assert api.post(step_path(key, "summary"), json={"revision": 1}).json()["detail"]["node_id"] == "condition"


def test_step_condition_sees_the_branches_on_its_path(client, monkeypatch):
    api, _, _ = client

    async def decide(context, rule):
        return "match"

    monkeypatch.setattr(convoflow, "classify_workflow_context", decide)
    payload = step_draft()
    condition = next(node for node in payload["definition"]["nodes"] if node["id"] == "condition")
    condition["conditions"] = {"operator": "all", "rules": [{"kind": "branch", "node_id": "semantic", "branch": "match"}]}
    key = api.post(WORKFLOWS, json=payload).json()["id"]
    assert api.post(step_path(key, "semantic"), json={"revision": 1}).status_code == 201
    result = api.post(step_path(key, "condition"), json={"revision": 1}).json()
    assert result["progress"]["branches"] == ["true"]


def test_a_branch_the_parent_did_not_send_to_is_skipped_not_run(client, monkeypatch):
    api, _, db_session = client
    answer = {"value": None}

    async def decide(context, rule):
        return answer["value"]

    monkeypatch.setattr(convoflow, "classify_workflow_context", decide)
    key = api.post(WORKFLOWS, json=step_draft()).json()["id"]
    trace = api.post(f"{WORKFLOWS}/{key}/runs", json={"revision": 1}).json()["logic"]
    assert next(entry for entry in trace if entry["node_id"] == "condition")["skipped"] is True
    skipped = api.post(step_path(key, "summary"), json={"revision": 1})
    assert skipped.status_code == 201, skipped.text
    assert skipped.json()["skipped_by"] == "condition"
    assert skipped.json()["progress"]["status"] == "skipped"
    assert skipped.json()["entry"]["skipped"] is True
    answer["value"] = "no_match"
    condition = api.post(step_path(key, "condition"), json={"revision": 1}).json()
    assert condition["entry"]["skipped"] is True and condition["skipped_by"] == "semantic"
    with db_session() as db:
        rows = db.scalars(select(convoflow.StepRun.node_id).where(convoflow.StepRun.workflow_id == key)).all()
    assert sorted(rows) == ["condition", "summary"]


def test_step_room_count_covers_matches_beyond_the_result_limit(client, monkeypatch):
    api, _, _ = client
    monkeypatch.setattr(convoflow, "RESULT_LIMIT", 1)
    key = api.post(WORKFLOWS, json=draft(room=None)).json()["id"]
    entry = api.post(step_path(key, "window"), json={"revision": 1}).json()["entry"]
    assert (entry["input_count"], entry["room_count"]) == (3, 2)


def test_step_keeps_only_the_newest_result_and_cites_summary_sources(client, monkeypatch):
    api, _, db_session = client

    async def decide(context, rule):
        return "match"

    async def summarize(excerpts, *, language, focus):
        ids = [entry["id"] for entry in excerpts]
        return {"status": "ready", "points": [{"text": "ok", "message_ids": ids[:1]}], "limited": False, "input_ids": ids}

    monkeypatch.setattr(convoflow, "classify_workflow_context", decide)
    monkeypatch.setattr(convoflow, "summarize", summarize)
    key = api.post(WORKFLOWS, json=step_draft()).json()["id"]
    for node in ("semantic", "semantic", "condition"):
        assert api.post(step_path(key, node), json={"revision": 1}).status_code == 201
    body = api.post(step_path(key, "summary"), json={"revision": 1}).json()
    cited = body["entry"]["summary"]["points"][0]["message_ids"]
    assert [item["id"] for item in body["messages"]] == cited and body["messages"][0]["href"].endswith(f"message_id={cited[0]}")
    with db_session() as db:
        rows = db.scalars(select(convoflow.StepRun.node_id).where(convoflow.StepRun.workflow_id == key)).all()
    assert sorted(rows) == ["condition", "semantic", "summary"]


def test_full_run_feeds_steps_of_its_own_revision_only(client, monkeypatch):
    api, _, _ = client

    async def decide(context, rule):
        return "match"

    monkeypatch.setattr(convoflow, "classify_workflow_context", decide)
    payload = step_draft()
    key = api.post(WORKFLOWS, json=payload).json()["id"]
    assert api.post(f"{WORKFLOWS}/{key}/runs", json={"revision": 1}).status_code == 201
    assert api.post(step_path(key, "condition"), json={"revision": 1}).status_code == 201
    assert api.put(f"{WORKFLOWS}/{key}", json={**payload, "revision": 1}).status_code == 200
    blocked = api.post(step_path(key, "condition"), json={"revision": 2})
    assert blocked.status_code == 409
    assert blocked.json()["detail"] == {"code": "upstream_required", "node_id": "semantic"}


def test_step_checks_revision_access_and_artifacts(client):
    api, actor, get_db = client
    payload = step_draft({"kind": "artifacts", "id": "artifacts", "x": 0, "y": 0, "formats": ["md"]})
    payload["definition"]["edges"].append({"source": "summary", "target": "artifacts", "branch": "artifacts"})
    key = api.post(WORKFLOWS, json=payload).json()["id"]
    stale = api.post(step_path(key, "keyword"), json={"revision": 2})
    assert (stale.status_code, stale.json()["detail"]) == (409, "Workflow changed. Reload before running.")
    actor[0] = "viewer"
    assert api.post(step_path(key, "keyword"), json={"revision": 1}).status_code == 403
    actor[0] = "other"
    assert api.post(step_path(key, "keyword"), json={"revision": 1}).status_code == 404
    actor[0] = "owner"
    files = api.post(step_path(key, "artifacts"), json={"revision": 1})
    assert (files.status_code, files.json()["detail"]) == (422, "Run the whole workflow to build files.")
    with get_db() as db:
        assert db.scalar(select(convoflow.StepRun.id)) is None


def test_action_step_previews_the_latest_ready_summary(client, monkeypatch):
    api, _, db_session = client
    key = api.post(WORKFLOWS, json=action_draft(api, db_session, monkeypatch)).json()["id"]
    blocked = api.post(step_path(key, "action"), json={"revision": 1})
    assert blocked.json()["detail"] == {"code": "upstream_required", "node_id": "summary"}
    summary = api.post(step_path(key, "summary"), json={"revision": 1}).json()
    assert summary["entry"]["summary"]["points"][0]["text"] == "Synthetic report"
    assert "input_ids" not in summary["entry"]["summary"]
    preview = api.post(step_path(key, "action"), json={"revision": 1})
    assert preview.status_code == 201, preview.text
    assert preview.json()["entry"]["action"] == {"status": "preview", "arguments": {
        "workflow_name": "Find complaints", "message_count": 1, "report": "Synthetic report"}}
    assert preview.json()["progress"]["status"] == "preview"


def test_workflow_list_reports_schedule_and_latest_runs(client):
    api, _, get_db = client
    quiet = api.post(WORKFLOWS, json=draft()).json()["id"]
    busy = api.post(WORKFLOWS, json=draft()).json()["id"]
    api.post(f"{WORKFLOWS}/{busy}/runs", json={"revision": 1})
    assert api.put(f"{WORKFLOWS}/{busy}/schedule", json={"revision": 1, "enabled": True}).status_code == 200
    with get_db() as db:
        generation = db.get(Schedule, busy).generation
        for hours, status in [(48, "succeeded"), (24, "failed")]:
            db.add(Job(workflow_id=busy, revision=1, generation=generation, due_at=CLOCK - timedelta(hours=hours),
                       deliver=False, status=status))
    rows = {row["id"]: row["activity"] for row in api.get(WORKFLOWS).json()}
    assert rows[quiet] == {"schedule": None, "last_run_at": None, "last_job": None}
    assert rows[busy]["schedule"]["enabled"] is True and rows[busy]["schedule"]["next_at"]
    assert rows[busy]["last_run_at"] is not None
    assert rows[busy]["last_job"]["status"] == "failed", "the newest scheduled round is reported"


@pytest.mark.parametrize("summary_status,expected", [
    ("unavailable", "failed"),
    ("invalid_response", "failed"),
    ("no_evidence", "no_match"),
    ("empty", "no_data"),
])
def test_scheduled_summary_outcome(client, monkeypatch, summary_status, expected):
    api, _, get_db = client
    payload = action_draft(api, get_db, monkeypatch)
    if summary_status == "empty":
        payload["definition"]["nodes"][3]["words"] = ["absent keyword"]

    async def summarize(excerpts, **kwargs):
        return {"status": "no_evidence" if not excerpts else summary_status,
                "limited": False, "input_ids": [item["id"] for item in excerpts], "points": []}

    async def unexpected_send(*args):
        pytest.fail("A missing report must never reach a destination")

    monkeypatch.setattr(convoflow, "summarize", summarize)
    monkeypatch.setattr(convoflow, "send_report", unexpected_send)
    workflow_id = api.post(WORKFLOWS, json=payload).json()["id"]
    path = f"{WORKFLOWS}/{workflow_id}"
    config = {"enabled": True, "local_time": "19:01", "revision": 1, "deliver": True}
    assert api.put(path + "/schedule", json=config).status_code == 200
    due = CLOCK + timedelta(minutes=1)
    convoflow_worker.enqueue_due(due)
    convoflow_worker.process(convoflow_worker.claim(due))
    schedule = api.get(path + "/schedule").json()
    assert schedule["checked_at"]
    job = schedule["last"]
    assert job["status"] == expected
    assert job["reason"] == ("summary_" + summary_status if expected == "failed" else None)
    assert api.get(WORKFLOWS).json()[0]["activity"]["last_job"]["status"] == expected
    run = api.get(path + "/runs/latest").json()
    assert run["id"] == job["run_id"]
    assert run["status"] == expected
    assert run["logic"][-1]["skipped"]
    with get_db() as db:
        assert db.get(Delivery, (job["run_id"], "action")) is None


@pytest.mark.parametrize("outcome,expected", [
    ("rejected", "delivery_failed"),
    ("unconfirmed", "unconfirmed"),
    ("limited", "partial"),
    ("error", "unconfirmed"),
])
def test_schedule_distinguishes_incomplete_reports_and_delivery(client, monkeypatch, outcome, expected):
    api, _, get_db = client
    payload = action_draft(api, get_db, monkeypatch)
    calls = []

    async def send(*args):
        calls.append(args)
        if outcome == "error":
            raise RuntimeError("fake transport failed")
        return outcome

    original = convoflow.summarize

    async def summarize(*args, **kwargs):
        return {**await original(*args, **kwargs), "limited": outcome == "limited"}

    monkeypatch.setattr(convoflow, "summarize", summarize)
    monkeypatch.setattr(convoflow, "send_report", send)
    key = api.post(WORKFLOWS, json=payload).json()["id"]
    path = f"{WORKFLOWS}/{key}/schedule"
    config = {"enabled": True, "local_time": "19:01", "revision": 1, "deliver": True}
    assert api.put(path, json=config).status_code == 200
    due = CLOCK + timedelta(minutes=1)
    convoflow_worker.enqueue_due(due)
    convoflow_worker.process(convoflow_worker.claim(due))
    assert api.get(path).json()["last"]["status"] == expected
    assert len(calls) == (0 if outcome == "limited" else 1)
    if outcome == "limited":
        events = api.get(f"{WORKFLOWS}/{key}/audit").json()["events"]
        event = next(e for e in events if e["stage"] == "run")
        assert event["node_id"] == "summary" and event["reason"] == "summary_limited"


def volume_draft(get_db, count):
    payload = draft(room=None)
    graph = payload["definition"]
    graph["nodes"][-1]["words"] = ["T02"]
    graph["nodes"].append({
        "kind": "condition", "id": "check", "x": 0, "y": 0,
        "conditions": {"operator": "all", "rules": [
            {"kind": "count", "minimum": max(1, count)},
            {"kind": "keyword", "term": "oldest"},
            {"kind": "keyword", "term": "newest"},
        ]},
    })
    graph["edges"].append({"source": "keyword", "target": "check"})
    with get_db() as db:
        # Tied timestamps, interleaved rooms, evidence on opposite ends of the cursor.
        for i in range(count):
            body = "T02" + (" oldest" if i == 0 else "") + (" newest" if i == count - 1 else "")
            row = message(100 + i, 11 + i % 2, CLOCK - timedelta(minutes=1), body)
            row.event_id = f"event-{i}"
            db.add(row)
    return payload


@pytest.mark.parametrize("count", [0, 1, 50, 51, 10_000])
def test_volume_processing_and_step_preview(client, count):
    api, _, get_db = client
    key = api.post(WORKFLOWS, json=volume_draft(get_db, count)).json()["id"]
    path = f"{WORKFLOWS}/{key}/runs"
    result = api.post(path, json={"revision": 1})
    assert result.status_code == 201, result.text[:200]
    run = result.json()
    assert run["matched_count"] == count
    assert run["status"] == ("succeeded" if count else "no_data")
    assert [item["id"] for item in run["messages"]] == list(reversed(range(100, 100 + count)))[:50]
    with get_db() as db:
        saved = db.get(convoflow.Run, run["id"])
        assert saved.message_ids == list(reversed(range(100, 100 + count)))
        selected = next(branch for branch in saved.logic[0]["branches"] if branch["selected"])
        assert selected["key"] == ("true" if count else "false")
        assert selected["room_count"] == min(count, 2)
        assert sorted(selected["message_ids"]) == list(range(100, 100 + count))
    assert api.get(path + "/latest").json() == run
    step = api.post(step_path(key, "check"), json={"revision": 1})
    assert step.status_code == 201
    assert step.json()["entry"]["branches"] == run["logic"][0]["branches"]


def schedule_at_eight(client, policy=None, **extra):
    api, _, _ = client
    key = api.post(WORKFLOWS, json=draft()).json()["id"]
    path = f"{WORKFLOWS}/{key}/schedule"
    config = {"enabled": True, "local_time": "08:00", "revision": 1, **extra}
    if policy:
        config["missed_policy"] = policy
    result = api.put(path, json=config)
    assert result.status_code == 200, result.text
    assert result.json()["config"]["missed_policy"] == (policy or "backfill")
    return path, datetime(2026, 11, 27, 1)  # Bangkok 08:00


def test_late_slot_is_visible_in_schedule_history(client):
    api, _, _ = client
    path, due = schedule_at_eight(client, "skip")
    convoflow_worker.enqueue_due(due + timedelta(minutes=6))
    last = api.get(path).json()["last"]
    assert last["status"] == "skipped" and last["run_id"] is None
    assert last["at"] == convoflow.utc_string(due)
    assert last["reason"] == "late_skip"


@pytest.mark.parametrize("policy, expected", [
    (None, ["queued"] * 3),
    ("run_once", ["skipped", "skipped", "queued"]),
    ("coalesce", ["merged", "merged", "queued"]),
    ("skip", ["skipped"] * 3),
])
def test_missed_slots_preserve_windows_and_serialize_workers(client, policy, expected):
    api, _, get_db = client
    path, due = schedule_at_eight(client, policy)
    day = timedelta(days=1)
    now = due + 2 * day + timedelta(minutes=6)
    with get_db() as db:
        db.add_all(message(100 + i, 11, due + (i - 1) * day, "case 50%") for i in range(4))
    if os.getenv("CONVOHUB_TEST_DATABASE_URL"):
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(convoflow_worker.enqueue_due, [now, now]))
    else:
        convoflow_worker.enqueue_due(now)
    convoflow_worker.enqueue_due(now)
    state = api.get(path).json()
    assert state["config"]["next_at"] == convoflow.utc_string(due + 3 * day)
    assert [item["status"] for item in reversed(state["slots"])] == expected
    assert all(item["reason"] for item in state["slots"])
    with get_db() as db:
        jobs = db.scalars(select(Job).order_by(Job.due_at)).all()
        assert [j.due_at for j in jobs] == [due + i * day for i in range(3)]
        ids = [j.id for j in jobs if j.status == "queued"]
    for key in ids:
        batch = convoflow_worker.claim(now)
        assert batch.job_id == key
        assert convoflow_worker.claim(now) is None
        convoflow_worker.process(batch)
    assert convoflow_worker.claim(now) is None
    with get_db() as db:
        runs = db.scalars(select(convoflow.Run).order_by(convoflow.Run.at)).all()
        assert len(runs) == len(ids)
        if policy == "coalesce":
            assert (runs[0].start_at, runs[0].at) == (due - day, due + 2 * day)
            assert runs[0].message_ids == [102, 101, 5, 100]
        else:
            for i, run in enumerate(runs, start=3 - len(ids)):
                assert (run.start_at, run.at) == (due + (i - 1) * day, due + i * day)
                assert run.message_ids == ([5, 100] if i == 0 else [100 + i])


def test_coalesced_weekly_windows_exclude_gaps(client):
    _, _, get_db = client
    _, due = schedule_at_eight(client, "coalesce", frequency="weekly", weekday=4)
    now = due + timedelta(days=7, minutes=6)
    with get_db() as db:
        db.add(message(100, 11, due + timedelta(days=3), "case 50%"))
        db.add(message(101, 11, due + timedelta(days=6), "case 50%"))
    convoflow_worker.enqueue_due(now)
    convoflow_worker.process(convoflow_worker.claim(now))
    with get_db() as db:
        assert db.scalars(select(convoflow.Run)).one().message_ids == [101, 5]


def test_active_slot_does_not_lose_next_slot_or_bypass_retry(client):
    api, _, _ = client
    path, due = schedule_at_eight(client)
    convoflow_worker.enqueue_due(due)
    first = convoflow_worker.claim(due)
    tomorrow = due + timedelta(days=1)
    convoflow_worker.enqueue_due(tomorrow)
    assert [s["status"] for s in api.get(path).json()["slots"]] == ["queued", "retrying"]
    assert convoflow_worker.claim(tomorrow) is None
    assert convoflow_worker.claim(tomorrow + timedelta(seconds=30)).job_id == first.job_id


def test_legacy_condition_evaluates_the_dataset_across_rooms(client):
    # Keep this result for migrated Dataset rules. P3.2 adds per-conversation scope.
    api, _, get_db = client
    with get_db() as db:
        db.get(HubLineMessage, 1).text = "CASE 50% สั่งซื้อ 2 ชิ้น"
        db.get(HubLineMessage, 3).text = "CASE 50% ยกเลิกนัด"
    payload = draft(room=None)
    graph = payload["definition"]
    graph["nodes"].append({
        "kind": "condition", "id": "check", "x": 0, "y": 0,
        "conditions": {"operator": "all", "rules": [
            {"kind": "keyword", "term": "สั่งซื้อ"}, {"kind": "keyword", "term": "ยกเลิก"},
        ]},
    })
    graph["edges"].append({"source": "keyword", "target": "check"})
    key = api.post(WORKFLOWS, json=payload).json()["id"]
    run = api.post(f"{WORKFLOWS}/{key}/runs", json={"revision": 1}).json()
    selected = next(branch for branch in run["logic"][0]["branches"] if branch["selected"])
    assert selected["key"] == "true" and selected["room_count"] == 2


def test_scheduled_batch_resume_freezes_membership_and_commits_once(client, monkeypatch):
    from app.convohub_registry_line import ingest_event

    class PowerLoss(BaseException):
        pass

    api, _, get_db = client
    count = 10_000
    payload = volume_draft(get_db, count)
    key = api.post(WORKFLOWS, json=payload).json()["id"]
    path = f"{WORKFLOWS}/{key}"
    config = {"enabled": True, "local_time": "19:01", "revision": 1}
    assert api.put(path + "/schedule", json=config).status_code == 200
    due = CLOCK + timedelta(minutes=1)
    convoflow_worker.enqueue_due(due)
    batch = convoflow_worker.claim(due)
    project = convoflow.project_page
    attempts = []

    def interrupt(db, source, ids, terms):
        attempts.append(ids[0])
        result = project(db, source, ids, terms)
        if len(attempts) == 2:
            raise PowerLoss()
        return result

    monkeypatch.setattr(convoflow, "project_page", interrupt)
    with pytest.raises(PowerLoss):
        convoflow_worker.process(batch)

    with get_db() as db:
        first = db.get(JobPage, (batch.job_id, 0))
        assert first.results and "T02" not in json.dumps(first.results)
        assert db.get(JobPage, (batch.job_id, 1)).results is None
        assert db.get(Job, batch.job_id).run_id is None
        # A backdated insert and a repeated webhook cannot change this slot.
        db.add(message(20000, 11, CLOCK, "T02 late"))
        event = {"mode": "active", "type": "message", "source": {"type": "group", "groupId": "C" + "1" * 32},
                 "webhookEventId": "event-0", "message": {"id": "repeat", "type": "text", "text": "T02 duplicate"}}
        ingest_event(db, 1, event, None)
        db.flush()
        assert len(db.scalars(select(HubLineMessage.id).where(HubLineMessage.event_id == "event-0")).all()) == 1

    assert api.get(path + "/schedule").json()["last"]["batches"] == {"done": 1, "total": 20}
    later = due + convoflow_worker.LEASE
    convoflow_worker.enqueue_due(later)
    assert convoflow_worker.claim(later) is None
    replacement = convoflow_worker.claim(later + timedelta(seconds=30))
    assert replacement.job_id == batch.job_id
    with get_db() as db, pytest.raises(convoflow.HTTPException):
        batch.lock(db, key)
    convoflow_worker.process(replacement)
    convoflow_worker.process(replacement)
    first_key = count + 99
    assert attempts.count(first_key) == 1
    assert attempts.count(first_key - convoflow.BATCH_SIZE) == 2
    assert len(attempts) == count // convoflow.BATCH_SIZE + 1
    assert api.get(path + "/schedule").json()["last"]["status"] == "succeeded"
    with get_db() as db:
        run = db.scalars(select(convoflow.Run)).one()
        assert run.message_ids == list(reversed(range(100, count + 100)))
        assert sorted(run.logic[0]["branches"][0]["message_ids"]) == list(range(100, count + 100))
        assert db.get(Job, batch.job_id).run_id == run.id
        assert db.scalar(select(JobPage.job_id)) is None


def test_decision_budget_counts_unprocessed_messages_across_pages(client, monkeypatch):
    api, _, get_db = client
    payload = volume_draft(get_db, 51)
    graph = payload["definition"]
    graph["nodes"][-1] = {"kind": "semantic", "id": "check", "rule": "Order?", "x": 0, "y": 0}
    seen = []

    async def decide(context, rule):
        seen.append(context)
        return "match"

    monkeypatch.setattr(convoflow, "BATCH_SIZE", 3)
    monkeypatch.setattr(convoflow, "DECISION_CALL_LIMIT", 1)
    monkeypatch.setattr(convoflow, "classify_workflow_context", decide)
    key = api.post(WORKFLOWS, json=payload).json()["id"]
    run = api.post(f"{WORKFLOWS}/{key}/runs", json={"revision": 1}).json()
    assert run["status"] == "partial"
    assert len(seen) == 1 and seen[0].count("T02") == 6
    assert run["logic"][0]["coverage"] == {
        "total": 51, "incomplete": 45, "reasons": {"budget": 25, "context": 20},
    }


def test_large_report_retains_citation_and_never_auto_sends_partial_input(client, monkeypatch):
    api, _, get_db = client
    payload = action_draft(api, get_db, monkeypatch)
    volume_draft(get_db, 501)
    payload["definition"]["nodes"][1]["thread_id"] = None
    payload["definition"]["nodes"][3]["words"] = ["T02"]
    seen = []

    async def summarize(excerpts, **kwargs):
        seen.extend(row["id"] for row in excerpts)
        return {"status": "ready", "input_ids": [100], "limited": True,
                "points": [{"text": "example", "message_ids": [100]}]}

    monkeypatch.setattr(convoflow, "summarize", summarize)
    monkeypatch.setattr(convoflow, "send_report", lambda *args: pytest.fail("partial report sent"))
    key = api.post(WORKFLOWS, json=payload).json()["id"]
    path = f"{WORKFLOWS}/{key}"
    config = {"enabled": True, "local_time": "19:01", "revision": 1, "deliver": True}
    assert api.put(path + "/schedule", json=config).status_code == 200
    due = CLOCK + timedelta(minutes=1)
    convoflow_worker.enqueue_due(due)
    convoflow_worker.process(convoflow_worker.claim(due))
    run = api.get(path + "/runs/latest").json()
    assert seen == list(reversed(range(100, 601)))
    assert run["status"] == api.get(path + "/schedule").json()["last"]["status"] == "partial"
    assert run["logic"][0]["coverage"]["incomplete"] == 500
    assert len(run["messages"]) == 50 and run["messages"][-1]["id"] == 100
    with get_db() as db:
        db.get(HubLineMessage, 100).status = "removed"
    assert api.get(path + "/runs/latest").json()["logic"][0]["summary"]["status"] == "source_unavailable"


@pytest.mark.parametrize("withdraw", [False, True])
def test_batch_slice_preserves_checkpoint_and_rechecks_withdrawals(client, monkeypatch, withdraw):
    api, _, get_db = client
    payload = volume_draft(get_db, 51)
    key = api.post(WORKFLOWS, json=payload).json()["id"]
    path = f"{WORKFLOWS}/{key}/schedule"
    assert api.put(path, json={"enabled": True, "local_time": "19:01", "revision": 1}).status_code == 200
    monkeypatch.setattr(convoflow, "BATCH_SIZE", 50)
    monkeypatch.setattr(convoflow, "BATCH_SLICE_SECONDS", 0)
    due = CLOCK + timedelta(minutes=1)
    convoflow_worker.enqueue_due(due)
    job = convoflow_worker.claim(due)
    convoflow_worker.process(job)
    last = api.get(path).json()["last"]
    assert last["status"] == "queued" and last["batches"] == {"done": 1, "total": 2}
    if withdraw:
        with get_db() as db:
            db.get(HubLineMessage, 150).status = "removed"
    next_claim = convoflow_worker.claim(due + timedelta(seconds=1))
    assert next_claim.job_id == job.job_id
    convoflow_worker.process(next_claim)
    last = api.get(path).json()["last"]
    assert last["status"] == ("blocked" if withdraw else "succeeded")
    assert (last["run_id"] is None) == withdraw
    with get_db() as db:
        assert db.scalar(select(JobPage.job_id)) is None


def test_worker_loss_after_dispatch_never_resumes_as_input_batch(client, monkeypatch):
    class PowerLoss(BaseException):
        pass

    api, _, get_db = client
    payload = action_draft(api, get_db, monkeypatch)
    key = api.post(WORKFLOWS, json=payload).json()["id"]
    path = f"{WORKFLOWS}/{key}/schedule"
    config = {"enabled": True, "local_time": "19:01", "revision": 1, "deliver": True}
    assert api.put(path, json=config).status_code == 200
    calls = []

    async def send(config, arguments, delivery_key):
        calls.append(delivery_key)
        raise PowerLoss()

    monkeypatch.setattr(convoflow, "send_report", send)
    due = CLOCK + timedelta(minutes=1)
    convoflow_worker.enqueue_due(due)
    batch = convoflow_worker.claim(due)
    with pytest.raises(PowerLoss):
        convoflow_worker.process(batch)
    later = due + convoflow_worker.LEASE
    convoflow_worker.enqueue_due(later)
    assert convoflow_worker.claim(later) is None
    assert len(calls) == 1
    with get_db() as db:
        job = db.get(Job, batch.job_id)
        assert job.status == "unconfirmed"
        assert db.get(Delivery, (job.run_id, "action")).key == calls[0]
        assert db.scalar(select(JobPage.job_id)) is None


def queue_fixture(client, payload=None, *, deliver=False):
    api, _, _ = client
    key = api.post(WORKFLOWS, json=payload or draft()).json()["id"]
    path = f"{WORKFLOWS}/{key}"
    config = {"enabled": True, "local_time": "19:01", "revision": 1, "deliver": deliver}
    assert api.put(path + "/schedule", json=config).status_code == 200
    due = CLOCK + timedelta(minutes=1)
    convoflow_worker.enqueue_due(due)
    return path, due


def test_transient_failure_backs_off_and_enters_review_queue(client, monkeypatch):
    api, actor, _ = client
    path, due = queue_fixture(client)
    current = due
    monkeypatch.setattr(convoflow_worker, "now_utc", lambda: current)
    calls = []

    def unavailable(*args, **kwargs):
        calls.append(current)
        raise ConnectionError("private connection details")

    monkeypatch.setattr(convoflow_worker, "build_run", unavailable)
    for attempt, delay in enumerate([30, 120, None], start=1):
        claim = convoflow_worker.claim(current)
        assert claim is not None
        convoflow_worker.process(claim)
        state = api.get(path + "/schedule").json()
        last = state["last"]
        assert last["failures"] == attempt
        assert "private connection" not in str(state)
        if delay:
            current += timedelta(seconds=delay)
            assert last["status"] == "retrying"
            assert last["retry_at"] == convoflow.utc_string(current)
            assert convoflow_worker.claim(current - timedelta(microseconds=1)) is None
    assert last["status"] == "dead_letter" and last["retry_at"] is None
    assert len(calls) == 3 and convoflow_worker.claim(current + timedelta(days=1)) is None
    assert state["review"][0]["reason"] == "connection_error"
    audit = api.get(path + f"/audit?job_id={claim.job_id}").json()
    assert "private connection" not in str(audit)
    assert [e["status"] for e in audit["events"] if e["stage"] == "job"] == ["dead_letter", "retrying", "retrying"]
    assert api.get(WORKFLOWS).json()[0]["activity"]["last_job"]["status"] == "dead_letter"
    actor[0] = "other"
    assert api.get(path + "/schedule").status_code == 404


def test_live_heartbeat_prevents_reclaim_and_old_token_is_fenced(client, monkeypatch):
    api, _, _ = client
    path, due = queue_fixture(client)
    first = convoflow_worker.claim(due)
    refreshed = due + timedelta(minutes=4)
    assert convoflow_worker.heartbeat(first, refreshed)
    later = due + convoflow_worker.LEASE
    convoflow_worker.enqueue_due(later)
    assert convoflow_worker.claim(later) is None
    expired = refreshed + convoflow_worker.LEASE
    monkeypatch.setattr(convoflow, "now_utc", lambda: expired)
    assert api.get(path + "/schedule").json()["last"]["lease_expired"]
    assert not convoflow_worker.heartbeat(first, expired)
    convoflow_worker.enqueue_due(expired)
    second = convoflow_worker.claim(expired + timedelta(seconds=30))
    assert second.job_id == first.job_id and second.token != first.token
    assert not convoflow_worker.heartbeat(first, expired + timedelta(seconds=31))
    convoflow_worker.process(first)
    assert api.get(path + "/runs/latest").json() is None
    convoflow_worker.process(second)
    assert api.get(path + "/schedule").json()["last"]["status"] == "succeeded"


@pytest.mark.parametrize("stop_at", ["model", "run", "receipt"])
def test_recover_exact_commit_boundaries(client, monkeypatch, stop_at):
    class PowerLoss(BaseException):
        pass

    api, _, db_session = client
    payload = action_draft(api, db_session, monkeypatch)
    path, due = queue_fixture(client, payload, deliver=True)
    original = convoflow.summarize
    model_calls, sends = [], []

    async def summarize(*args, **kwargs):
        model_calls.append(1)
        return await original(*args, **kwargs)

    async def send(config, arguments, key):
        sends.append(key)
        return "accepted"

    def stop(*args, **kwargs):
        raise PowerLoss()

    monkeypatch.setattr(convoflow, "summarize", summarize)
    monkeypatch.setattr(convoflow, "send_report", send)
    with monkeypatch.context() as crash:
        # Stop after model completion, after Run commit, or after the final receipt.
        if stop_at == "model":
            crash.setattr(convoflow, "build_artifacts", stop)
        elif stop_at == "run":
            crash.setattr(convoflow_worker, "deliver_run", stop)
        else:
            crash.setattr(convoflow_worker, "_finish", stop)
        with pytest.raises(PowerLoss):
            convoflow_worker.process(convoflow_worker.claim(due))
    later = due + convoflow_worker.LEASE
    convoflow_worker.enqueue_due(later)
    replacement = convoflow_worker.claim(later + timedelta(seconds=30))
    if stop_at == "run":
        assert replacement
        convoflow_worker.process(replacement)
    else:
        assert replacement is None
    result = api.get(path + "/schedule").json()
    assert len(model_calls) == 1
    if stop_at == "model":
        assert result["last"]["status"] == "dead_letter"
        assert result["review"][0]["reason"] == "model_interrupted"
        assert not sends
    else:
        assert result["last"]["status"] == "succeeded"
        with db_session() as db:
            assert db.scalars(select(convoflow.Run)).one().id == result["last"]["run_id"]
            assert sends == [db.scalars(select(Delivery)).one().key]


@pytest.mark.skipif(not os.getenv("CONVOHUB_TEST_DATABASE_URL"), reason="Requires concurrent PostgreSQL sessions")
def test_two_workers_and_real_heartbeat_during_slow_call(client, monkeypatch):
    from threading import Barrier, Event

    api, _, db_session = client
    payload = action_draft(api, db_session, monkeypatch)
    path, due = queue_fixture(client, payload, deliver=True)
    renewed = Event()
    barrier = Barrier(2)
    original = convoflow_worker.heartbeat
    calls = []
    refreshed = due + timedelta(minutes=4)
    monkeypatch.setattr(convoflow_worker, "now_utc", lambda: refreshed)
    monkeypatch.setattr(convoflow_worker, "HEARTBEAT_SECONDS", 0.05)

    def heartbeat(batch, now):
        result = original(batch, now)
        if result:
            renewed.set()
        return result

    async def send(config, args, key):
        calls.append(key)
        assert renewed.wait(5)
        convoflow_worker.enqueue_due(due + convoflow_worker.LEASE)
        assert convoflow_worker.claim(due + convoflow_worker.LEASE) is None
        return "accepted"

    def compete():
        barrier.wait(timeout=5)
        batch = convoflow_worker.claim(due)
        if batch:
            convoflow_worker.process(batch)
        return batch

    monkeypatch.setattr(convoflow_worker, "heartbeat", heartbeat)
    monkeypatch.setattr(convoflow, "send_report", send)
    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = [pool.submit(compete) for _ in range(2)]
        assert sum(task.result() is not None for task in tasks) == 1
    last = api.get(path + "/schedule").json()["last"]
    assert last["status"] == "succeeded" and len(calls) == 1
    assert last["heartbeat_at"] == convoflow.utc_string(refreshed)


def test_retry_does_not_switch_to_new_workflow_revision(client, monkeypatch):
    api, _, _ = client
    path, due = queue_fixture(client)
    monkeypatch.setattr(convoflow_worker, "now_utc", lambda: due)
    with monkeypatch.context() as fault:
        def offline(*args, **kwargs):
            raise TimeoutError()
        fault.setattr(convoflow, "project_page", offline)
        convoflow_worker.process(convoflow_worker.claim(due))
    assert api.get(path + "/schedule").json()["last"]["status"] == "retrying"
    assert api.put(path, json={**draft(), "revision": 1}).status_code == 200
    convoflow_worker.process(convoflow_worker.claim(due + timedelta(seconds=30)))
    last = api.get(path + "/schedule").json()["last"]
    assert last["status"] == "blocked" and last["reason"] == "revision_changed"
    assert api.get(path + "/runs/latest").json() is None


def test_review_queue_pages_by_job_id(client):
    api, _, _ = client
    path, due = queue_fixture(client)
    with convoflow_worker.get_db() as db:
        job = db.scalar(select(Job))
        job.status = "dead_letter"
        for offset in range(1, 11):
            db.add(Job(workflow_id=job.workflow_id, revision=job.revision, generation=job.generation,
                       due_at=due + timedelta(days=offset), deliver=False, status="unconfirmed"))
    first = api.get(path + "/schedule").json()
    assert len(first["review"]) == 10 and first["review_more"]
    cursor = first["review"][-1]["id"]
    second = api.get(path + f"/schedule?review_before={cursor}").json()
    assert len(second["review"]) == 1 and not second["review_more"]
    assert second["review"][0]["status"] == "dead_letter"
    assert second["last"] == first["last"]


def test_schedule_edit_records_missed_slots_and_preserves_legacy_policy(client, monkeypatch):
    api, _, _ = client
    path, due = schedule_at_eight(client, "skip")
    monkeypatch.setattr(convoflow, "now_utc", lambda: due + timedelta(days=12))
    state = api.put(path, json={"enabled": False, "revision": 1, "generation": api.get(path).json()["config"]["generation"]}).json()
    assert state["config"]["missed_policy"] == "skip"
    assert len(state["slots"]) == 10 and state["slots_more"]
    cursor = state["slots"][-1]["id"]
    rest = api.get(path + f"?slots_before={cursor}").json()
    assert len(rest["slots"]) == 3 and not rest["slots_more"]
    assert all(s["reason"] == "schedule_changed" for s in state["slots"] + rest["slots"])
    assert convoflow_worker.claim(due + timedelta(days=13)) is None


def test_on_time_slot_waits_behind_live_worker(client):
    api, _, get_db = client
    path, due = schedule_at_eight(client)
    convoflow_worker.enqueue_due(due)
    tomorrow = due + timedelta(days=1)
    first = convoflow_worker.claim(tomorrow)
    convoflow_worker.enqueue_due(tomorrow)
    assert convoflow_worker.claim(tomorrow) is None
    assert api.get(WORKFLOWS).json()[0]["activity"]["last_job"]["status"] == "running"
    assert api.get(path).json()["slots"][0]["reason"] == "wait_previous"
    convoflow_worker.process(first)
    second = convoflow_worker.claim(tomorrow)
    with get_db() as db:
        assert db.get(Job, second.job_id).due_at == tomorrow


@pytest.mark.skipif(not os.getenv("CONVOHUB_TEST_DATABASE_URL"), reason="Requires concurrent PostgreSQL sessions")
@pytest.mark.parametrize("policy, complete, deliveries", [
    ("backfill", True, 3), ("coalesce", True, 1), ("run_once", True, 1), ("skip", True, 0),
    ("coalesce", False, 0),
])
def test_two_workers_dispatch_missed_reports_once(client, monkeypatch, policy, complete, deliveries):
    from threading import Barrier

    api, _, get_db = client
    payload = action_draft(api, get_db, monkeypatch)
    workflow_id = api.post(WORKFLOWS, json=payload).json()["id"]
    path = f"{WORKFLOWS}/{workflow_id}/schedule"
    config = {"enabled": True, "local_time": "08:00", "revision": 1, "deliver": True, "missed_policy": policy}
    assert api.put(path, json=config).status_code == 200
    due = datetime(2026, 11, 27, 1)
    now = due + timedelta(days=2, minutes=6)
    with get_db() as db:
        db.add_all(message(200 + i, 11, due + timedelta(days=i), "case 50%") for i in range(2))
    monkeypatch.setattr(convoflow, "now_utc", lambda: now)
    monkeypatch.setattr(convoflow_worker, "now_utc", lambda: now)
    # action_draft normally simulates a model that only consumed the first excerpt.
    original = convoflow.summarize

    async def summarize(inputs, **kwargs):
        report = await original(inputs, **kwargs)
        if complete:
            report["input_ids"] = [item["id"] for item in inputs]
        return report

    monkeypatch.setattr(convoflow, "summarize", summarize)
    sent = []
    start = Barrier(2)

    async def send(config, args, key):
        sent.append(key)
        return "accepted"

    def work():
        start.wait(timeout=5)
        for _ in range(4):
            convoflow_worker.work_once()

    monkeypatch.setattr(convoflow, "send_report", send)
    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = [pool.submit(work) for _ in range(2)]
        for task in tasks:
            task.result()
    assert not convoflow_worker.work_once()
    assert len(sent) == len(set(sent)) == deliveries
    with get_db() as db:
        assert db.scalars(select(Delivery.key).order_by(Delivery.run_id)).all() == sent
        assert len(db.scalars(select(Job)).all()) == 3
        if policy == "coalesce":
            assert db.scalars(select(convoflow.Run)).one().message_ids == [201, 200, 5]
            assert api.get(path).json()["last"]["status"] == ("succeeded" if complete else "partial")


def test_independent_monitor_detects_idle_worker_loss_and_recovery(client, monkeypatch, caplog):
    from app import convoflow_monitor as monitor

    api, actor, _ = client
    path, due = queue_fixture(client)
    health = URL + "/health"
    assert api.get(health).json()["status"] == "missing"
    assert api.get(health).json()["oldest_at"] == convoflow.utc_string(due)
    actor[0] = "other"
    assert api.get(health).json()["oldest_at"] is None
    assert api.get(path + "/audit").status_code == 404
    actor[0] = "owner"
    clock = due
    monkeypatch.setattr(convoflow_worker, "now_utc", lambda: clock)
    monkeypatch.setattr(convoflow, "now_utc", lambda: clock)
    assert convoflow_worker.work_once()
    clock += timedelta(seconds=40)
    assert not convoflow_worker.work_once()
    assert api.get(health).json()["last_seen_at"] == convoflow.utc_string(clock)
    assert api.get(health).json()["status"] == "healthy"
    clock += timedelta(seconds=91)
    assert api.get(health).json()["status"] == "stale"
    with convoflow.get_db() as db:
        state = monitor.check(db, clock, None)
        assert state == "stale"
        assert monitor.check(db, clock, state) == state
    assert caplog.text.count("ConvoFlow alert") == 1
    assert not convoflow_worker.work_once()
    with convoflow.get_db() as db:
        assert monitor.check(db, clock, state) == "healthy"


def test_audit_links_trigger_run_delivery_without_payload_or_tokens(client, monkeypatch):
    api, actor, get_db = client
    payload = action_draft(api, get_db, monkeypatch)
    path, due = queue_fixture(client, payload, deliver=True)
    keys = []

    async def send(config, args, key):
        keys.append(key)
        return "accepted"

    monkeypatch.setattr(convoflow, "send_report", send)
    batch = convoflow_worker.claim(due)
    convoflow_worker.process(batch)
    run = api.get(path + "/runs/latest").json()
    assert run["actor_id"] == 1 and run["revision"] == 1
    assert api.put(path, json={**payload, "revision": 1}).status_code == 200
    audit = api.get(path + f"/audit?run_id={run['id']}").json()
    assert audit == api.get(path + f"/audit?job_id={batch.job_id}").json()
    assert [e["stage"] for e in reversed(audit["events"])] == [
        "schedule", "claim", "run", "delivery", "delivery", "job"]
    assert all(e["revision"] == 1 and e["actor_id"] == 1 for e in audit["events"])
    assert all(value not in str(audit) for value in [batch.token, keys[0], "fixture-secret", "Synthetic report"])
    assert api.get(path + "/audit?run_id=9999").json()["events"] == []
    actor[0] = "other"
    assert api.get(path + "/audit").status_code == 404


def test_manual_audit_and_unclaimed_overdue_slot(client, monkeypatch):
    api, _, _ = client
    path, due = schedule_at_eight(client)
    workflow = path.removesuffix("/schedule")
    result = api.post(workflow + "/runs", json={"revision": 1}).json()
    assert result["actor_id"] == 1
    events = api.get(workflow + f"/audit?run_id={result['id']}").json()["events"]
    assert [e["stage"] for e in events] == ["run", "manual"]
    assert not convoflow_worker.work_once()
    monkeypatch.setattr(convoflow, "now_utc", lambda: due + timedelta(minutes=6))
    state = api.get(URL + "/health").json()
    assert state["oldest_at"] == convoflow.utc_string(due)
    assert state["status"] == "stale"


def test_monitor_detects_overdue_slots_and_expired_leases_with_other_workers_alive(client, monkeypatch):
    from app.convoflow_monitor import pulse

    api, _, get_db = client
    _, due = schedule_at_eight(client)
    now = due + timedelta(minutes=6)
    monkeypatch.setattr(convoflow, "now_utc", lambda: now)
    with get_db() as db:
        pulse(db, now)
        pulse(db, due)
    info = api.get(URL + "/health").json()
    assert info["status"] == "overdue" and info["last_seen_at"] == convoflow.utc_string(now)
    convoflow_worker.enqueue_due(due)
    convoflow_worker.claim(due)
    assert api.get(URL + "/health").json()["status"] == "expired"


def test_audit_cursor_and_scope(client):
    api, _, _ = client
    path, due = schedule_at_eight(client, "skip")
    convoflow_worker.enqueue_due(due + timedelta(days=34, minutes=6))
    url = path.removesuffix("/schedule") + "/audit"
    first = api.get(url).json()
    assert len(first["events"]) == 30 and first["more"]
    last = api.get(url + f"?before={first['events'][-1]['id']}").json()
    assert len(last["events"]) == 6 and not last["more"]
    assert last["events"][-1]["stage"] == "settings"
    events = first["events"] + last["events"][:-1]
    assert len({e["id"] for e in events}) == 35
    assert all(e["status"] == "skipped" and e["reason"] == "late_skip" for e in events)
    assert api.get(url + "?run_id=1&job_id=1").status_code == 422


@pytest.mark.parametrize("limit", [10_000, 25])
def test_withdrawal_blocks_only_affected_workspace_slot(client, monkeypatch, limit):
    monkeypatch.setattr(convoflow, "TRACE_LIMIT", limit)
    api, _, get_db = client
    with get_db() as db:
        db.add(Workspace(id=11, name="Shop", owner_id=1))
        db.flush()
        db.add(WorkspaceChannel(channel_id=1, workspace_id=11))
    path, due = queue_fixture(client, {**volume_draft(get_db, 101), "workspace_id": 11})
    # Message 150 falls in the committed first page but outside the 50-row preview.
    monkeypatch.setattr(convoflow, "BATCH_SIZE", 75)
    monkeypatch.setattr(convoflow, "BATCH_SLICE_SECONDS", 0)
    convoflow_worker.process(convoflow_worker.claim(due))
    with get_db() as db:
        db.get(HubLineMessage, 150).status = "removed"
    convoflow_worker.process(convoflow_worker.claim(due))
    state = api.get(path + "/schedule").json()
    assert state["last"]["reason"] == "source_changed"
    assert state["config"]["enabled"] and state["config"]["next_at"]
    tomorrow = due + timedelta(days=1)
    convoflow_worker.enqueue_due(tomorrow)
    convoflow_worker.process(convoflow_worker.claim(tomorrow))
    assert api.get(path + "/schedule").json()["last"]["status"] == "no_data"


def test_schedule_compare_and_swap(client, monkeypatch):
    api, _, db = client
    path, _ = queue_fixture(client, action_draft(api, db, monkeypatch), deliver=True)
    url = path + "/schedule"
    old = api.get(url).json()["config"]["generation"]
    params = {"revision": 1, "enabled": True, "generation": old, "missed_policy": "skip"}
    assert api.put(url, json=params).status_code == 200
    for token in (old, None):
        stale = {**params, "generation": token, "deliver": True, "missed_policy": "backfill"}
        assert api.put(url, json=stale).status_code == 409
    saved = api.get(url).json()["config"]
    assert not saved["deliver"] and saved["missed_policy"] == "skip" and saved["generation"] != old
    assert any(e["stage"] == "settings" for e in api.get(path + "/audit").json()["events"])


def test_incomplete_summary_blocks_manual_and_artifact_exports(client, monkeypatch):
    api, _, get_db = client
    payload = action_draft(api, get_db, monkeypatch)
    graph = payload["definition"]
    graph["nodes"].append({"kind": "artifacts", "id": "files", "formats": ["md"], "x": 0, "y": 0})
    graph["edges"].append({"source": "summary", "target": "files", "branch": "artifacts"})
    with get_db() as db:
        db.add(message(99, 11, CLOCK - timedelta(minutes=12), "case 50%"))
    monkeypatch.setattr(convoflow, "send_report", lambda *a: pytest.fail("incomplete delivery"))
    path, due = queue_fixture(client, payload, deliver=True)
    convoflow_worker.process(convoflow_worker.claim(due))
    run = api.get(path + "/runs/latest").json()
    assert run["status"] == "partial" and run["logic"][-1]["action"]["status"] == "incomplete"
    url = path + f"/runs/{run['id']}"
    assert api.post(url + "/deliver").status_code == 409
    assert api.get(url + "/artifacts/md").status_code == 404
    assert not api.get(path + "/artifacts").json()["items"]
    with get_db() as db:
        assert db.scalar(select(ArtifactFile.run_id)) is None
        assert db.scalar(select(Delivery.run_id)) is None


def test_stalled_job_has_bounded_heartbeat(client, monkeypatch):
    api, _, _ = client
    path, due = queue_fixture(client)
    batch = convoflow_worker.claim(due)
    for i in range(1, 20):
        assert convoflow_worker.heartbeat(batch, due + timedelta(seconds=30*i))
    now = due + timedelta(minutes=10)
    monkeypatch.setattr(convoflow, "now_utc", lambda: now)
    assert api.get(URL + "/health").json()["status"] == "stalled"
    assert api.get(WORKFLOWS).json()[0]["activity"]["last_job"]["stalled"]
    assert api.get(path + "/schedule").json()["last"]["stalled"]
    assert not convoflow_worker.heartbeat(batch, now)
    convoflow_worker.enqueue_due(now)
    assert api.get(path + "/schedule").json()["last"]["reason"] == "stalled"
    assert not convoflow_worker.heartbeat(batch, now + timedelta(seconds=1))


def test_claim_deadline_applies_even_when_nodes_keep_progressing(client):
    api, _, get_db = client
    path, due = queue_fixture(client)
    batch = convoflow_worker.claim(due)
    for minute in range(1, 31):
        now = due + timedelta(minutes=minute)
        with get_db() as db:
            db.get(Job, batch.job_id).last_progress_at = now
        assert convoflow_worker.heartbeat(batch, now) == (minute < 30)
    convoflow_worker.enqueue_due(now)
    assert api.get(path + "/schedule").json()["last"]["reason"] == "stalled"


def test_review_survives_new_run_and_acknowledgement_is_audited(client):
    api, actor, get_db = client
    path, due = queue_fixture(client)
    with get_db() as db:
        job = db.scalar(select(Job))
        key = job.id
        job.status = "dead_letter"
    tomorrow = due + timedelta(days=1)
    convoflow_worker.enqueue_due(tomorrow)
    convoflow_worker.process(convoflow_worker.claim(tomorrow))
    assert api.get(WORKFLOWS).json()[0]["activity"]["review_count"] == 1
    url = path + f"/jobs/{key}/acknowledge"
    actor[0] = "other"
    assert api.post(url).status_code == 404
    actor[0] = "owner"
    for _ in range(2):
        assert api.post(url).status_code == 200
    assert api.get(WORKFLOWS).json()[0]["activity"].get("review_count", 0) == 0
    assert not api.get(path + "/schedule").json()["review"]
    events = api.get(path + f"/audit?job_id={key}").json()["events"]
    assert [e["actor_id"] for e in events if e["stage"] == "review"] == [1]
    with get_db() as db:
        assert db.get(Job, key).status == "dead_letter"


def test_oversized_rule_job_uses_bounded_trace_and_resumes(client, monkeypatch):
    api, _, get_db = client
    payload = volume_draft(get_db, 123)
    monkeypatch.setattr(convoflow, "TRACE_LIMIT", 100)
    monkeypatch.setattr(convoflow, "BATCH_SIZE", 25)
    monkeypatch.setattr(convoflow, "BATCH_SLICE_SECONDS", 0)
    path, due = queue_fixture(client, payload)
    # Pure conditions now page manual input too. Compare with the recovered scheduled run below.
    manual = api.post(path + "/runs", json={"revision": 1})
    assert manual.status_code == 201, manual.text
    assert manual.json()["matched_count"] == 123
    assert manual.json()["logic"][0]["branches"][0]["message_count"] == 123
    for count in [25, 50, 75, 100, 123]:
        convoflow_worker.process(convoflow_worker.claim(due))
        assert api.get(path + "/schedule").json()["last"]["processed_count"] == count
    run = api.get(path + "/runs/latest").json()
    assert run["matched_count"] == 123 and run["status"] == "succeeded"
    branch = run["logic"][0]["branches"][0]
    assert branch["selected"] and branch["room_count"] == 2 and branch["message_count"] == 123
    assert len(run["messages"]) == len(branch["message_ids"]) == 50


def test_over_limit_model_job_fails_closed(client, monkeypatch):
    api, _, get_db = client
    payload = action_draft(api, get_db, monkeypatch)
    with get_db() as db:
        db.add(message(99, 11, CLOCK - timedelta(minutes=12), "case 50%"))
    monkeypatch.setattr(convoflow, "TRACE_LIMIT", 1)
    monkeypatch.setattr(convoflow, "summarize", lambda *args: pytest.fail("unexpected AI call"))
    path, due = queue_fixture(client, payload, deliver=True)
    convoflow_worker.process(convoflow_worker.claim(due))
    state = api.get(path + "/schedule").json()
    assert state["config"]["enabled"] and state["last"]["reason"] == "input_limit"
    assert state["last"]["input_count"] == 2 and state["last"]["run_id"] is None


@pytest.mark.skipif(not os.getenv("CONVOHUB_TEST_DATABASE_URL") or os.getenv("CONVOFLOW_LOAD_TEST") != "1",
                    reason="Opt-in PostgreSQL load test")
@pytest.mark.parametrize("size", [100_000, 1_000_000])
def test_large_dataset_two_flows_and_line_ingestion(client, size):
    import resource
    import sys
    from time import monotonic, sleep

    api, _, get_db = client
    payload = volume_draft(get_db, 0)
    payload["definition"]["nodes"][-1]["conditions"]["rules"][0]["minimum"] = size
    with get_db() as db:
        db.execute(text("""
            INSERT INTO convohub_registry_line_messages (id, thread_id, role, status, at, text)
            SELECT n+100, 11+n%2, 'user', 'received', :at,
                   CASE WHEN n=1 THEN 'T02 oldest' WHEN n=:size THEN 'T02 newest' ELSE 'T02' END
            FROM generate_series(1, :size) n
        """), {"size": size, "at": CLOCK})
    paths = [queue_fixture(client, payload)[0] for _ in range(2)]
    due = CLOCK + timedelta(minutes=1)
    started = monotonic()
    probes = []

    def consume():
        while (batch := convoflow_worker.claim(due)) is not None:
            convoflow_worker.process(batch)

    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = [pool.submit(consume) for _ in paths]
        while not all(task.done() for task in tasks):
            t = monotonic()
            with get_db() as db:
                db.execute(text("SET LOCAL lock_timeout = '2s'"))
                db.scalar(select(HubChannel.id).where(HubChannel.id == 1).with_for_update())
                db.add(message(size + 200 + len(probes), 11, CLOCK, "unrelated inbound"))
            probes.append(monotonic() - t)
            sleep(.1)
        for task in tasks:
            task.result()
    for path in paths:
        run = api.get(path + "/runs/latest").json()
        assert run and run["matched_count"] == size and run["status"] == "succeeded"
        branch = run["logic"][0]["branches"][0]
        assert branch["selected"] and branch["message_count"] == size and branch["room_count"] == 2
        assert len(branch["message_ids"]) == 50
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024**2 if sys.platform == "darwin" else 1024)
    print(f"LOAD rows={size} flows=2 seconds={monotonic()-started:.2f} peak_rss_mib={peak:.1f} "
          f"probes={len(probes)} max_insert_ms={max(probes)*1000:.1f}")
