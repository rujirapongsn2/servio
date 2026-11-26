from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
import os
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app import admin_routes, convoflow, convoflow_action, convoflow_worker
from app.convoflow_artifacts import ArtifactFile, MIME_TYPES
from app.convoflow_schedule_types import Delivery, Job, Schedule, ScheduleInput, next_occurrence
from app.convohub_registry import HubChannel, HubGrant, HubLineAccount, RegistryBase
from app.convohub_registry_line import HubLineMessage, HubLineThread
from app.orm_models import Admin, ApiKey, TeamAgent, TeamToolAssignment, Tool

URL = "/api/admin/convoflow"
WORKFLOWS = f"{URL}/workflows"
CLOCK = datetime(2026, 11, 26, 12)


def message(key, thread, at, body, status="received", role="user"):
    return HubLineMessage(id=key, thread_id=thread, at=at, text=body, status=status, role=role)


@pytest.fixture
def client(monkeypatch):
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
        for model in (Admin, TeamAgent, ApiKey, convoflow.Workflow, convoflow.Run, Schedule, Job, Delivery, ArtifactFile, Tool, TeamToolAssignment):
            model.__table__.create(engine)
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
        monkeypatch.setattr(convoflow_worker, "is_operator_only_user", lambda user: False)
        monkeypatch.setattr(convoflow_action, "get_accessible_team_ids", lambda user, role: None if user == "owner" else [])
        monkeypatch.setattr(convoflow, "is_viewer_only_user", lambda user: user == "viewer")
        app = FastAPI()
        app.include_router(admin_routes.router)
        actor = ["owner"]
        app.dependency_overrides[convoflow.get_current_user] = lambda: actor[0]
        with TestClient(app) as api:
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
        db.add(Delivery(run_id=run_id, status="sending", key="fixture", started_at=CLOCK))
    assert api.delete(path, params={"revision": 1}).status_code == 409
    with get_db() as db:
        db.get(Delivery, run_id).status = "accepted"
    assert api.delete(path, params={"revision": 1}).status_code == 204
    assert api.get(WORKFLOWS).json() == []
    assert api.get(path + "/runs/latest").status_code == 404
    with get_db() as db:
        assert db.get(HubLineMessage, 1) is not None
        if db.bind.dialect.name == "postgresql":
            assert db.get(Schedule, key) is None
            assert db.get(convoflow.Run, run_id) is None
            assert db.get(Delivery, run_id) is None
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
    assert set(integration) == {"id", "name", "version"}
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
        assert response.json() == {"status": "unconfirmed"}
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
        job_id = next(key for key in claims if key is not None)
    else:
        convoflow_worker.enqueue_due(due)
        convoflow_worker.enqueue_due(due)
        job_id = convoflow_worker.claim(due)
    convoflow_worker.process(job_id)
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
    assert api.put(path, json={"enabled": False, "local_time": "19:01", "revision": 2}).status_code == 200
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
    assert api.put(path, json={**config, "local_time": "20:00"}).status_code == 200
    convoflow_worker.process(job)
    assert api.get(path).json()["last"]["status"] == "blocked"
    assert api.get(f"{WORKFLOWS}/{workflow_id}/runs/latest").json() is None


def test_scheduled_delivery_only_when_explicitly_selected(client, monkeypatch):
    api, _, db_session = client
    calls = []

    async def send(config, args, key):
        calls.append((args, key))
        return "sent"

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

    assert api.put(path, json={**config, "local_time": "19:02", "deliver": True}).status_code == 200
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
    assert output["logic"][-1]["action"]["status"] == "sent"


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
    assert nodes[-1]["action"]["status"] == "preview"
    result = nodes[-2]["artifacts"]
    assert result["status"] == "partial" and result["failed"] == ["pdf"]
    assert [item["format"] for item in result["files"]] == ["md"]
