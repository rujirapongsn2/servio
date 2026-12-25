"""P6.3: one result to several destinations, each with its own receipt, retry and recovery. Never contact a provider."""
import asyncio
from base64 import b64decode
from datetime import timedelta
import os

import httpx
import pytest
from sqlalchemy import select, text

from app import convoflow, convoflow_worker
from app.convoflow_action import WorkspaceDestination, send_report, version
from app.convoflow_artifacts import ArtifactFile
from app.convoflow_schedule_types import AuditEvent, Delivery, Job, Schedule, delivery_outcome
from app.orm_models import Tool
from tests.test_convoflow import CLOCK, URL, WORKFLOWS, client, draft  # noqa: F401
from tests.test_convoflow_action import integration
from tests.test_convoflow_simulation import operation, preview, sandbox  # noqa: F401
from tests.test_convoflow_simulation import draft as simulated_draft
from tests.test_convoflow_sources import flow, shop  # noqa: F401

TABLE = {"kind": "table", "id": "table", "x": 0, "y": 0}
ALERT = {"operator": "all", "rules": [{"kind": "count", "minimum": 1}]}


@pytest.fixture
def outbox(client, monkeypatch):
    """Destinations 21-24. outcomes[tool id] lists the result of each attempt; the last one repeats."""
    api, _, get_db = client
    with get_db() as db:
        for key in (21, 22, 23, 24):
            config = {**integration(), "endpoint": f"https://integration.invalid/{key}"}
            if key == 24:
                config["request"]["body"]["value"] |= {"file": "{{args.attachment_base64}}", "name": "{{args.attachment_name}}"}
            db.add(Tool(id=key, name=f"Destination {key}", type="custom_api", visibility="global", config=config))
    versions = {item["id"]: item["version"] for item in api.get(f"{URL}/integrations").json()}
    calls, outcomes = [], {}

    async def send(config, arguments, key):
        tool = int(config["endpoint"].rsplit("/", 1)[1])
        calls.append((tool, key, arguments))
        results = outcomes.get(tool, ["accepted"])
        result = results.pop(0) if len(results) > 1 else results[0]
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(convoflow, "send_report", send)

    def action(tool, name=None, **extra):
        return {"kind": "action", "id": name or f"to{tool}", "x": 0, "y": 0,
                "integration_id": tool, "integration_version": versions[tool], **extra}

    return api, get_db, calls, outcomes, action


def graph(nodes, edges):
    body = draft()
    body["definition"]["nodes"] += nodes
    body["definition"]["edges"] += edges
    return body


def fan_out(actions, extra=(), edges=()):
    return graph([TABLE, *actions, *extra], [{"source": "keyword", "target": "table"}, *edges,
                 *({"source": "table", "target": a["id"], "branch": "success"} for a in actions)])


def start(api, body):
    created = api.post(WORKFLOWS, json=body)
    assert created.status_code == 201, created.text
    path = f"{WORKFLOWS}/{created.json()['id']}"
    result = api.post(path + "/runs", json={"revision": 1})
    assert result.status_code == 201, result.text
    return path, result.json()


def schedule(api, body):
    created = api.post(WORKFLOWS, json=body)
    assert created.status_code == 201, created.text
    path = f"{WORKFLOWS}/{created.json()['id']}"
    saved = api.put(path + "/schedule", json={"enabled": True, "local_time": "19:01", "revision": 1, "deliver": True})
    assert saved.status_code == 200, saved.text
    due = CLOCK + timedelta(minutes=1)
    convoflow_worker.enqueue_due(due)
    return path, due


def statuses(run):
    return {node["node_id"]: node["action"]["status"] for node in run["logic"] if node["kind"] == "action" and not node["skipped"]}


def job_of(get_db):
    with get_db() as db:
        job = db.scalar(select(Job))
        return job.status, job.failure_reason, job.retry_at


def test_t11_four_destinations_keep_their_own_receipts_and_only_safe_ones_repeat(outbox, monkeypatch):
    api, get_db, calls, outcomes, action = outbox
    outcomes.update({22: ["retryable", "accepted"], 23: ["unconfirmed"], 21: ["accepted"]})
    path, due = schedule(api, fan_out([action(21), action(22), action(23), action(21, "again")]))
    convoflow_worker.process(convoflow_worker.claim(due))
    status, reason, retry_at = job_of(get_db)
    assert (status, reason) == ("retrying", "delivery_retry")
    assert statuses(api.get(path + "/runs/latest").json()) == {
        "to21": "accepted", "to22": "retryable", "to23": "unconfirmed", "again": "accepted"}

    monkeypatch.setattr(convoflow, "now_utc", lambda: retry_at)
    monkeypatch.setattr(convoflow_worker, "now_utc", lambda: retry_at)
    convoflow_worker.process(convoflow_worker.claim(retry_at))
    assert [tool for tool, _, _ in calls] == [21, 22, 23, 21, 22]
    keys = [key for _, key, _ in calls]
    assert keys[1] == keys[4] and len(set(keys)) == 4
    assert job_of(get_db)[:2] == ("unconfirmed", "check_destination")
    run = api.get(path + "/runs/latest").json()
    assert statuses(run)["to22"] == "accepted"
    assert next(n for n in run["logic"] if n["node_id"] == "to22")["action"]["attempts"] == 2
    events = api.get(path + "/audit").json()["events"]
    assert {e["node_id"] for e in events if e["stage"] == "delivery"} == {"to21", "to22", "to23", "again"}
    assert not any(key in str(events) for key in keys)


@pytest.mark.parametrize("results,expected", [
    (["accepted", "rejected"], "partial"), (["rejected", "rejected"], "delivery_failed"),
    (["accepted", "read"], "succeeded"), (["blocked", "accepted"], "blocked"),
    (["blocked", "sending"], "unconfirmed"), (["surprise"], "delivery_issue"), ([], "delivery_issue"),
])
def test_mixed_results_show_the_most_uncertain_status_first(results, expected):
    assert delivery_outcome(results) == expected


def test_exhausted_retries_end_as_partial_not_dead_letter(outbox, monkeypatch):
    api, get_db, calls, outcomes, action = outbox
    outcomes[22] = ["retryable"]
    _, now = schedule(api, fan_out([action(21), action(22)]))
    while True:
        monkeypatch.setattr(convoflow, "now_utc", lambda: now)
        monkeypatch.setattr(convoflow_worker, "now_utc", lambda: now)
        convoflow_worker.process(convoflow_worker.claim(now))
        status, _, retry_at = job_of(get_db)
        if status != "retrying":
            break
        now = retry_at
    assert status == "partial"
    assert [tool for tool, _, _ in calls] == [21, 22, 22, 22]


def test_worker_loss_between_destinations_resumes_with_the_unsent_one(outbox, monkeypatch):
    api, get_db, calls, _, action = outbox
    _, due = schedule(api, fan_out([action(21), action(22)]))
    deliver = convoflow_worker.deliver_run

    def crash(*args, action_id, **kwargs):
        if action_id == "to22":
            raise SystemExit
        return deliver(*args, action_id=action_id, **kwargs)

    monkeypatch.setattr(convoflow_worker, "deliver_run", crash)
    with pytest.raises(SystemExit):
        convoflow_worker.process(convoflow_worker.claim(due))
    monkeypatch.setattr(convoflow_worker, "deliver_run", deliver)
    later = due + convoflow_worker.LEASE + timedelta(seconds=1)
    for _ in range(2):
        monkeypatch.setattr(convoflow, "now_utc", lambda: later)
        monkeypatch.setattr(convoflow_worker, "now_utc", lambda: later)
        convoflow_worker.enqueue_due(later)
        if batch := convoflow_worker.claim(later):
            convoflow_worker.process(batch)
        later += timedelta(minutes=5)
    assert [tool for tool, _, _ in calls] == [21, 22]
    assert job_of(get_db)[0] == "succeeded"


def test_losing_one_approval_does_not_stop_the_other_destination(outbox, monkeypatch):
    api, get_db, calls, _, action = outbox
    path, due = schedule(api, fan_out([action(21), action(22)]))
    build = convoflow_worker.build_run

    def change_after_build(*args, **kwargs):
        result = build(*args, **kwargs)
        with get_db() as db:
            db.get(Tool, 21).updated_at += timedelta(seconds=1)
        return result

    monkeypatch.setattr(convoflow_worker, "build_run", change_after_build)
    convoflow_worker.process(convoflow_worker.claim(due))
    assert [tool for tool, _, _ in calls] == [22]
    assert job_of(get_db)[:2] == ("blocked", "access_changed")


def test_a_person_resolves_an_unconfirmed_request_before_it_can_repeat(outbox):
    api, get_db, calls, outcomes, action = outbox
    outcomes[21] = ["unconfirmed", "accepted"]
    path, run = start(api, fan_out([action(21), action(22)]))
    url = f"{path}/runs/{run['id']}/deliver"
    assert api.post(url).status_code == 422
    body = {"action_id": "to21"}
    assert api.post(url, json={**body, "operation": "retry"}).status_code == 409
    assert api.post(url, json={**body, "operation": "not_received"}).status_code == 409
    assert api.post(url, json=body).json() == {"status": "unconfirmed", "attempts": 1}
    for op in ("send", "retry"):
        assert api.post(url, json={**body, "operation": op}).json()["status"] == "unconfirmed"
    assert len(calls) == 1
    assert api.post(url, json={**body, "operation": "not_received"}).json()["status"] == "retryable"
    assert api.post(url, json={**body, "operation": "retry"}).json() == {"status": "accepted", "attempts": 2}
    assert calls[0][1] == calls[1][1]
    assert api.post(url, json={**body, "operation": "retry"}).json() == {"status": "accepted", "attempts": 2}
    assert len(calls) == 2
    assert statuses(api.get(f"{path}/runs/{run['id']}").json()) == {"to21": "accepted", "to22": "preview"}
    with get_db() as db:
        checked = db.scalars(select(AuditEvent).where(AuditEvent.reason == "checked_by_person")).all()
        assert [(e.node_id, e.actor_id, e.status) for e in checked] == [("to21", 1, "retryable")]


def alert_flow(action, **condition):
    """Alert beside a summary that sits on the other branch."""
    return graph(
        [{"kind": "condition", "id": "check", "x": 0, "y": 0, "scope": "dataset", "conditions": ALERT, **condition},
         action(21, message="มีข้อร้องเรียนใหม่"), action(22, message="Second team")],
        [{"source": "keyword", "target": "check"},
         {"source": "check", "target": "to21", "branch": "true"}, {"source": "check", "target": "to22", "branch": "true"}])


@pytest.mark.parametrize("scheduled", [False, True])
@pytest.mark.parametrize("scope", ["dataset", "conversation"])
@pytest.mark.parametrize("limit", [None, 0])
def test_alerts_need_no_summary_in_every_execution_mode(outbox, monkeypatch, scheduled, scope, limit):
    api, _, calls, _, action = outbox
    monkeypatch.setattr(convoflow, "summarize", lambda *_, **__: pytest.fail("no summary"))
    if limit is not None:
        monkeypatch.setattr(convoflow, "TRACE_LIMIT", limit)
    body = alert_flow(action, scope=scope)
    if scheduled:
        path, due = schedule(api, body)
        convoflow_worker.process(convoflow_worker.claim(due))
        run = api.get(path + "/runs/latest").json()
        assert statuses(run) == {"to21": "accepted", "to22": "accepted"}
    else:
        path, run = start(api, body)
        for name in ("to21", "to22"):
            assert api.post(f"{path}/runs/{run['id']}/deliver", json={"action_id": name}).json()["status"] == "accepted"
    assert [(tool, args["report"], args["message_count"]) for tool, _, args in calls] == [
        (21, "มีข้อร้องเรียนใหม่", run["matched_count"]), (22, "Second team", run["matched_count"])]


def test_alert_is_sent_when_only_the_other_branch_has_a_summary(outbox):
    api, _, calls, _, action = outbox
    body = alert_flow(action)
    body["definition"]["nodes"].append({"kind": "summary", "id": "summary", "x": 0, "y": 0})
    body["definition"]["edges"].append({"source": "check", "target": "summary", "branch": "false"})
    path, run = start(api, body)
    assert run["status"] == "succeeded"
    assert api.post(f"{path}/runs/{run['id']}/deliver", json={"action_id": "to21"}).json()["status"] == "accepted"
    body["definition"]["nodes"][-4]["conditions"] = {"operator": "all", "rules": [{"kind": "count", "minimum": 999}]}
    body["definition"]["nodes"].pop()
    body["definition"]["edges"].pop()
    path, run = start(api, body)
    assert statuses(run) == {}
    assert api.post(f"{path}/runs/{run['id']}/deliver", json={"action_id": "to21"}).status_code == 422
    assert len(calls) == 1


def test_alert_step_previews_and_needs_a_message(outbox):
    api, _, calls, _, action = outbox
    body = alert_flow(action)
    path, run = start(api, body)
    step = api.post(path + "/steps/to21/runs", json={"revision": 1})
    assert step.status_code == 201, step.text
    assert step.json()["entry"]["action"]["arguments"]["report"] == "มีข้อร้องเรียนใหม่"
    assert calls == []
    body["definition"]["nodes"][-1]["message"] = "  "
    path = f"{WORKFLOWS}/{api.post(WORKFLOWS, json=body).json()['id']}"
    assert api.post(path + "/runs", json={"revision": 1}).status_code == 422


def test_attachment_is_the_file_of_the_same_run(outbox):
    api, get_db, calls, _, action = outbox
    files = {"kind": "artifacts", "id": "files", "x": 0, "y": 0, "formats": ["csv"]}
    edge = {"source": "table", "target": "files", "branch": "artifacts"}
    path, run = start(api, fan_out([action(24, attachment="csv"), action(21)], [files], [edge]))
    url = f"{path}/runs/{run['id']}/deliver"
    for name in ("to24", "to21"):
        assert api.post(url, json={"action_id": name}).json()["status"] == "accepted"
    with get_db() as db:
        stored = db.get(ArtifactFile, (run["id"], "csv")).content
    assert b64decode(calls[0][2]["attachment_base64"]) == stored
    assert calls[0][2]["attachment_name"].endswith(".csv")
    assert "attachment_base64" not in calls[1][2]
    assert "attachment" not in str(api.get(f"{path}/runs/{run['id']}").json()["logic"][-1]["action"])

    for bad in ([action(24)], [action(21, attachment="csv")], [action(24, attachment="pdf")]):
        workflow = f"{WORKFLOWS}/{api.post(WORKFLOWS, json=fan_out(bad, [files], [edge])).json()['id']}"
        assert api.post(workflow + "/runs", json={"revision": 1}).status_code == 422

    path, run = start(api, fan_out([action(24, attachment="csv")], [files], [edge]))
    with get_db() as db:
        db.delete(db.get(ArtifactFile, (run["id"], "csv")))
    assert api.post(f"{path}/runs/{run['id']}/deliver").status_code == 409
    assert len(calls) == 2


@pytest.mark.parametrize("result,expected", [
    (httpx.Response(202), "accepted"), (httpx.Response(429), "retryable"), (httpx.Response(400), "rejected"),
    (httpx.Response(503), "unconfirmed"), (httpx.ConnectError("refused"), "retryable"),
    (httpx.ConnectTimeout("slow"), "retryable"), (httpx.ReadTimeout("slow"), "unconfirmed"),
])
def test_only_requests_that_never_arrived_can_repeat(result, expected):
    async def respond(request):
        if isinstance(result, Exception):
            raise result
        return result

    arguments = {"report": "fixture", "message_count": 1}
    assert asyncio.run(send_report(integration(), arguments, "key", transport=httpx.MockTransport(respond))) == expected


def test_large_file_does_not_count_against_the_report_limit():
    config = integration()
    config["request"]["body"]["value"]["file"] = "{{args.attachment_base64}}"
    sent = []

    async def respond(request):
        sent.append(len(request.content))
        return httpx.Response(200)

    arguments = {"report": "fixture", "message_count": 1, "attachment_base64": "A" * 200_000}
    transport = httpx.MockTransport(respond)
    assert asyncio.run(send_report(config, arguments, "key", transport=transport)) == "accepted" and sent[0] > 200_000
    assert asyncio.run(send_report(config, {**arguments, "report": "x" * 70_000}, "key", transport=transport)) == "rejected"


def test_levels_come_only_from_a_provider_report(sandbox):
    api, _, _, refs = sandbox
    body = simulated_draft((refs[k] for k in ("wa_template", "wa_document", "line_text")), ["pdf"])
    _, run = preview(api, body)
    assert {r["status"] for r in operation(api, run).values()} == {"accepted"}
    final = operation(api, run, "reconcile")
    assert {key: r["status"] for key, r in final.items()} == {
        "wa_template": "read", "wa_document": "delivered", "line_text": "accepted"}
    assert operation(api, run, "retry") == final


def test_simulated_actions_are_separate_and_never_mix_with_live(sandbox):
    api, _, _, refs = sandbox
    body = simulated_draft([refs["line_text"]])
    second = {"kind": "action", "id": "second", "x": 0, "y": 0, "simulation": [refs["email"]]}
    body["definition"]["nodes"].append(second)
    body["definition"]["edges"].append({"source": "table", "target": "second", "branch": "success"})
    _, run = preview(api, body)
    assert api.post(run + "/simulate", json={"operation": "simulate"}).status_code == 422
    result = api.post(run + "/simulate", json={"operation": "simulate", "action_id": "second"}).json()
    assert [row["id"] for row in result["results"]] == ["email"]
    second["simulation"] = [refs["line_text"]]
    assert api.post(WORKFLOWS, json=body).status_code == 422
    second.update(simulation=[], integration_id=9, integration_version="x")
    assert api.post(WORKFLOWS, json=body).status_code == 422


@pytest.mark.skipif(not os.getenv("CONVOHUB_TEST_DATABASE_URL"), reason="PostgreSQL migration")
def test_upgrade_gives_old_receipts_their_action(outbox):
    from scripts.install_convoflow_schema import QUEUE_UPGRADES
    api, get_db, calls, _, action = outbox
    path, run = start(api, fan_out([action(21)]))
    upgrades = [statement for statement in QUEUE_UPGRADES if "convoflow_deliveries" in statement]
    with get_db() as db:
        db.execute(text("DROP TABLE convoflow_deliveries"))
        db.execute(text("""CREATE TABLE convoflow_deliveries (run_id INTEGER PRIMARY KEY REFERENCES convoflow_runs(id)
                           ON DELETE CASCADE, status VARCHAR(24) NOT NULL, key VARCHAR(48) NOT NULL, started_at TIMESTAMP NOT NULL)"""))
        db.execute(text("INSERT INTO convoflow_deliveries VALUES (:run, 'sent', 'old-key', now())"), {"run": run["id"]})
    for _ in range(2):
        with get_db() as db:
            for statement in upgrades:
                db.execute(text(statement))
    with get_db() as db:
        receipt = db.scalar(select(Delivery))
        assert (receipt.action_id, receipt.status, receipt.key, receipt.attempts) == ("to21", "accepted", "old-key", 1)
        assert db.scalar(text("""SELECT array_length(conkey, 1) FROM pg_constraint
                                 WHERE conrelid = 'convoflow_deliveries'::regclass AND contype = 'p'""")) == 2
    assert api.post(f"{path}/runs/{run['id']}/deliver").json() == {"status": "accepted", "attempts": 1}
    assert calls == []


def at(monkeypatch, moment):
    monkeypatch.setattr(convoflow, "now_utc", lambda: moment)
    monkeypatch.setattr(convoflow_worker, "now_utc", lambda: moment)


def run_slot(monkeypatch, moment):
    """Work one slot until it stops retrying, and return when it ended."""
    at(monkeypatch, moment)
    convoflow_worker.enqueue_due(moment)
    while batch := convoflow_worker.claim(moment):
        convoflow_worker.process(batch)
        with convoflow_worker.get_db() as db:
            retry_at = db.get(Job, batch.job_id).retry_at
        if retry_at is None:
            return moment
        moment = retry_at
        at(monkeypatch, moment)


def jobs(get_db):
    with get_db() as db:
        return [(job.status, job.failure_reason) for job in db.scalars(select(Job).order_by(Job.id))]


def since_success(body):
    next(n for n in body["definition"]["nodes"] if n["kind"] == "window").update(period="since_success")
    return body


def starts(get_db):
    with get_db() as db:
        return [(run.start_at, run.at) for run in db.scalars(select(convoflow.Run).order_by(convoflow.Run.id))]


def test_a_destination_that_accepted_is_not_sent_the_same_period_again(outbox, monkeypatch):
    api, get_db, calls, outcomes, action = outbox
    outcomes[22] = ["rejected", "rejected", "accepted"]
    path, due = schedule(api, since_success(fan_out([action(21), action(22)])))
    run_slot(monkeypatch, due)
    run_slot(monkeypatch, due + timedelta(days=1))
    assert jobs(get_db)[0][0] == "partial"
    first, second = starts(get_db)
    assert second[0] == first[1]
    # The refused destination catches up through its own receipt, with the same key.
    with get_db() as db:
        run_id = db.scalar(select(convoflow.Run.id).order_by(convoflow.Run.id))
    sent = len(calls)
    body = {"action_id": "to22", "operation": "retry"}
    for _ in range(2):
        result = api.post(f"{path}/runs/{run_id}/deliver", json=body).json()
        if result["status"] == "accepted":
            break
    assert result["status"] == "accepted"
    assert {key for _, key, _ in calls[sent:]} == {calls[1][1]}
    assert jobs(get_db)[0] == ("succeeded", None)


def test_a_period_no_destination_took_stays_in_the_next_window(outbox, monkeypatch):
    api, get_db, _, outcomes, action = outbox
    outcomes.update({21: ["rejected"], 22: ["unconfirmed"]})
    _, due = schedule(api, since_success(fan_out([action(21), action(22)])))
    run_slot(monkeypatch, due)
    run_slot(monkeypatch, due + timedelta(days=1))
    first, second = starts(get_db)
    assert second[0] == first[0]


def test_a_person_confirming_a_scheduled_send_settles_its_job(outbox, monkeypatch):
    api, get_db, _, outcomes, action = outbox
    outcomes[21] = ["unconfirmed", "accepted"]
    path, due = schedule(api, since_success(fan_out([action(21)])))
    run_slot(monkeypatch, due)
    assert jobs(get_db) == [("unconfirmed", "check_destination")]
    url = f"{path}/runs/{api.get(path + '/runs/latest').json()['id']}/deliver"
    assert api.post(url, json={"operation": "not_received"}).status_code == 200
    assert jobs(get_db) == [("delivery_failed", None)]
    assert api.post(url, json={"operation": "retry"}).json()["status"] == "accepted"
    assert jobs(get_db) == [("succeeded", None)]
    run_slot(monkeypatch, due + timedelta(days=1))
    first, second = starts(get_db)
    assert second[0] == first[1]


def test_received_settles_the_job_but_a_manual_send_leaves_a_preview_job_alone(outbox, monkeypatch):
    api, get_db, _, outcomes, action = outbox
    outcomes[21] = ["unconfirmed"]
    path, due = schedule(api, fan_out([action(21)]))
    run_slot(monkeypatch, due)
    url = f"{path}/runs/{api.get(path + '/runs/latest').json()['id']}/deliver"
    assert api.post(url, json={"operation": "received"}).json()["status"] == "accepted"
    assert jobs(get_db) == [("succeeded", None)]
    with get_db() as db:
        db.scalar(select(Job)).deliver = False
        db.scalar(select(Delivery)).status = "retryable"
    outcomes[21] = ["rejected"]
    assert api.post(url, json={"operation": "retry"}).json()["status"] == "rejected"
    assert jobs(get_db) == [("succeeded", None)]


def test_lost_approval_is_still_reported_after_another_destination_runs_out_of_retries(outbox, monkeypatch):
    api, get_db, calls, outcomes, action = outbox
    outcomes[22] = ["retryable"]
    _, due = schedule(api, fan_out([action(21), action(22)]))
    build = convoflow_worker.build_run

    def change_after_build(*args, **kwargs):
        result = build(*args, **kwargs)
        with get_db() as db:
            db.get(Tool, 21).updated_at += timedelta(seconds=1)
        return result

    monkeypatch.setattr(convoflow_worker, "build_run", change_after_build)
    run_slot(monkeypatch, due)
    assert {tool for tool, _, _ in calls} == {22}
    assert jobs(get_db) == [("blocked", "access_changed")]


@pytest.fixture
def workspace(shop, outbox):
    """Workspace 11 approves destinations 21 and 22 for LINE channel 1."""
    api, get_db, calls, outcomes, action = outbox
    with get_db() as db:
        db.add_all([WorkspaceDestination(workspace_id=11, channel_id=1, tool_id=key, recipient="Sales team",
                                         tool_version=version(db.get(Tool, key)))
                    for key in (21, 22)])

    def body(*tools):
        actions = [action(tool, message="Alert") for tool in tools]
        check = {"kind": "condition", "id": "check", "scope": "dataset", "conditions": ALERT}
        result = flow({"kind": "accounts", "channel_ids": [1]}, extra=[check, *actions], edges=[
            {"source": "keyword", "target": "check"},
            *({"source": "check", "target": a["id"], "branch": "true"} for a in actions)])
        # Long enough for a second daily slot to read the same fixture messages.
        result["definition"]["nodes"][2]["days"] = 7
        return result

    return api, get_db, calls, outcomes, body


@pytest.mark.parametrize("changed,sent,enabled", [([21], [22, 22], True), ([21, 22], [], False)])
def test_an_approval_lost_between_runs_stops_only_that_destination(workspace, monkeypatch, changed, sent, enabled):
    api, get_db, calls, _, body = workspace
    path, due = schedule(api, body(21, 22))
    with get_db() as db:
        for key in changed:
            db.get(Tool, key).updated_at += timedelta(seconds=1)
    run_slot(monkeypatch, due)
    assert jobs(get_db) == [("blocked", "access_changed")]
    with get_db() as db:
        assert db.scalar(select(Schedule.enabled)) is enabled
    run_slot(monkeypatch, due + timedelta(days=1))
    assert [tool for tool, _, _ in calls] == sent
    # A person running the same workflow still learns about the change before anything is read.
    assert api.post(path + "/runs", json={"revision": 1}).status_code == 409


def test_shared_destinations_are_locked_in_one_order(workspace, monkeypatch):
    api, _, _, _, body = workspace
    locked = []
    check = convoflow.workspace_integration

    def record(db, workspace_id, channel_id, tool_id, expected):
        locked.append(tool_id)
        return check(db, workspace_id, channel_id, tool_id, expected)

    monkeypatch.setattr(convoflow, "workspace_integration", record)
    for tools in ((21, 22), (22, 21)):
        locked.clear()
        start(api, body(*tools))
        assert locked and locked == [21, 22] * (len(locked) // 2)


def test_a_connection_that_never_opens_is_safe_to_repeat():
    """TCP opens but TLS never answers, against the real clock, so the two time limits are compared for real."""
    async def attempt():
        server = await asyncio.start_server(lambda *_: asyncio.sleep(30), "127.0.0.1", 0)
        try:
            endpoint = f"https://127.0.0.1:{server.sockets[0].getsockname()[1]}/report"
            return await send_report({**integration(), "endpoint": endpoint}, {"report": "x", "message_count": 1}, "key")
        finally:
            server.close()

    assert asyncio.run(attempt()) == "retryable"
