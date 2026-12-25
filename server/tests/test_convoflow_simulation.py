"""P6.1 synthetic grants and T11/T12. Never contact a provider."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from sqlalchemy import select

from app import convoflow, convoflow_simulation as sim
from app.convoflow_schedule_types import AuditEvent, Delivery
from app.convohub_registry_line import HubLineMessage
from tests.test_convoflow import client, URL, WORKFLOWS  # noqa: F401
from tests.test_convoflow_sources import shop, flow  # noqa: F401


CATALOG = URL + "/simulation-destinations?workspace_id=11&channel_id=1"


@pytest.fixture
def sandbox(shop, monkeypatch):
    api, actor, factory = shop
    monkeypatch.setenv("CONVOFLOW_SIMULATION_WORKSPACE", "11")
    monkeypatch.setattr(convoflow, "send_report", lambda *_: pytest.fail("real send"))
    destinations = api.get(CATALOG).json()
    assert len(destinations) == len(sim.FIXTURES)
    refs = {d["id"]: {"id": d["id"], "version": d["version"]} for d in destinations}
    return api, actor, factory, refs


def draft(refs, formats=()):
    nodes = [{"kind":"table", "id":"table"}, {"kind":"action", "id":"act", "simulation":list(refs)}]
    edges = [{"source":"keyword","target":"table"}, {"source":"table","target":"act","branch":"success"}]
    if formats:
        nodes.append({"kind":"artifacts","id":"files","formats":list(formats)})
        edges.append({"source":"table","target":"files","branch":"artifacts"})
    return flow({"kind":"accounts","channel_ids":[1]}, extra=nodes, edges=edges)


def preview(api, body):
    saved = api.post(WORKFLOWS, json=body)
    assert saved.status_code == 201, saved.text
    path = f"{WORKFLOWS}/{saved.json()['id']}"
    run = api.post(path+"/runs", json={"revision":1})
    assert run.status_code == 201, run.text
    assert run.json()["status"] == "succeeded", run.text
    return path, path+"/runs/"+str(run.json()["id"])


def operation(api, run, op="simulate"):
    response = api.post(run+"/simulate", json={"operation":op})
    assert response.status_code == 200, response.text
    assert response.json()["simulated"]
    return {item["id"]:item for item in response.json()["results"]}


def test_t11_replay_retry_and_verify(sandbox):
    api, _, factory, refs = sandbox
    path, run = preview(api, draft(refs[k] for k in ("line_text","wa_text","email","webhook")))
    assert api.post(run+"/deliver").status_code == 409
    assert api.put(path+"/schedule", json={"enabled":True,"local_time":"19:01","revision":1,"deliver":True}).status_code == 422
    with factory() as db:
        assert db.scalar(select(sim.Receipt)) is None and db.scalar(select(Delivery)) is None
    with ThreadPoolExecutor(2) as pool:
        first, replay = pool.map(lambda _:operation(api,run),range(2))
    assert first == replay
    assert {key:r["status"] for key,r in first.items()} == {
        "line_text":"accepted","wa_text":"restricted","email":"retryable","webhook":"unconfirmed"}
    assert first["wa_text"]["attempts"] == 0
    second = operation(api,run,"retry")
    assert second["email"]["attempts"] == 2 and second["email"]["status"] == "accepted"
    assert second["email"]["key"] == first["email"]["key"]
    for key in ("line_text","wa_text","webhook"):
        assert first[key] == second[key]
    final = operation(api,run,"reconcile")
    assert final["webhook"]["status"] == "accepted" and final["webhook"]["attempts"] == 1
    assert operation(api,run,"retry") == operation(api,run) == final
    with factory() as db:
        assert len(list(db.scalars(select(sim.Receipt)))) == 4
        assert len(list(db.scalars(select(AuditEvent).where(AuditEvent.stage=="simulation")))) == 6
        assert db.scalar(select(Delivery)) is None


def test_capabilities_and_files(sandbox):
    api, _, _, refs = sandbox
    incomplete = api.post(WORKFLOWS, json=draft(refs.values()))
    assert incomplete.status_code == 201
    result = api.post(f"{WORKFLOWS}/{incomplete.json()['id']}/runs", json={"revision": 1})
    assert result.status_code == 422 and "Artifacts" in result.text
    _, run = preview(api,draft(refs.values(),["pdf","xlsx"]))
    results = operation(api,run)
    assert set(results) == set(refs)
    assert "contents" in results["line_flex"]["fields"]
    assert "template" in results["wa_template"]["fields"]
    assert results["wa_document"]["attachment"] == "pdf"
    assert {"html","cc","file"} <= set(results["email_xlsx"]["fields"])
    assert results["artifact"]["attachment"] == "pdf"


def test_t12_scope_version_and_permission(sandbox,monkeypatch):
    api, actor, factory, refs = sandbox
    body = draft([refs["web_chat"]])
    _, run = preview(api,body)
    actor[0] = "other"
    assert api.get(CATALOG).status_code == 404
    assert api.post(run+"/simulate",json={"operation":"simulate"}).status_code == 404
    with factory() as db:
        assert db.scalar(select(AuditEvent).where(AuditEvent.stage == "simulation")) is None
    actor[0] = "owner"
    monkeypatch.setitem(sim.FIXTURES,"web_chat",replace(sim.FIXTURES["web_chat"],recipient="unapproved"))
    assert api.post(run+"/simulate",json={"operation":"simulate"}).status_code == 409
    assert api.post(WORKFLOWS,json=body).status_code == 409
    changed = next(d for d in api.get(CATALOG).json() if d["id"]=="web_chat")
    assert api.post(WORKFLOWS,json=draft([{"id":"web_chat","version":changed["version"]}])).status_code == 422
    monkeypatch.delenv("CONVOFLOW_SIMULATION_WORKSPACE")
    assert api.get(CATALOG).json() == []
    assert api.post(WORKFLOWS,json=body).status_code == 409
    with factory() as db:
        assert db.scalar(select(sim.Receipt)) is None


def test_t12_withdrawal_and_invalid_destinations(sandbox):
    api, _, factory, refs = sandbox
    ref = refs["task"]
    for bad in ([ref,ref],[dict(ref,recipient="external")],[dict(ref,secret="fixture")]):
        assert api.post(WORKFLOWS,json=draft(bad)).status_code == 422
    body = draft([ref])
    body["definition"]["nodes"][-1]["integration_id"] = 9
    assert api.post(WORKFLOWS,json=body).status_code == 422
    _, run = preview(api,draft([ref]))
    with factory() as db:
        db.get(HubLineMessage,9).status = "removed"
    assert api.post(run+"/simulate",json={"operation":"simulate"}).status_code == 409
    with factory() as db:
        assert db.scalar(select(sim.Receipt)) is None
        assert db.scalar(select(AuditEvent.reason).where(AuditEvent.stage=="simulation")) == "http_409"


def test_mapping_and_html_escape():
    args = dict(report="<script>",message_count=2,workflow_name="Fixture")
    assert sim.payload(sim.FIXTURES["webhook"],args,None)["body"] == {"summary":"<script>","count":2,"title":"Fixture"}
    assert "&lt;script&gt;" in sim.payload(sim.FIXTURES["email"],args,None)["html"]


def test_run_step_only_previews_and_scope_cannot_be_reused(sandbox):
    api, _, factory, refs = sandbox
    body = draft([refs["task"],refs["notification"],refs["webhook"]])
    body["channel_id"] = None
    assert api.post(WORKFLOWS,json=body).status_code == 409
    body["channel_id"] = 1
    saved = api.post(WORKFLOWS,json=body)
    assert saved.status_code == 201
    path = WORKFLOWS + "/" + str(saved.json()["id"])
    for node in ("table", "act"):
        result = api.post(f"{path}/steps/{node}/runs",json={"revision":1})
        assert result.status_code == 201, result.text
    assert result.json()["entry"]["action"]["status"] == "preview"
    with factory() as db:
        assert db.scalar(select(sim.Receipt)) is None
        assert db.scalar(select(Delivery)) is None


def test_attachment_loss_rolls_back_and_preserves_privacy(sandbox):
    from app.convoflow_artifacts import ArtifactFile
    api, _, factory, refs = sandbox
    _, run = preview(api,draft([refs["task"],refs["email_xlsx"]],["xlsx"]))
    with factory() as db:
        db.delete(db.get(ArtifactFile,(int(run.split("/")[-1]),"xlsx")))
    assert api.post(run+"/simulate",json={"operation":"simulate"}).status_code == 409
    with factory() as db:
        assert db.scalar(select(sim.Receipt)) is None
        event = db.scalar(select(AuditEvent).where(AuditEvent.stage=="simulation"))
        assert event.status == "blocked" and event.reason == "http_409"


def test_retry_without_first_attempt_is_blocked(sandbox):
    api, _, factory, refs = sandbox
    _, run = preview(api,draft([refs["email"]]))
    assert api.post(run+"/simulate",json={"operation":"retry"}).status_code == 409
    assert api.post(run+"/simulate",json={"operation":"simulate","status":"accepted"}).status_code == 422
    with factory() as db:
        assert db.scalar(select(sim.Receipt)) is None


def test_report_limits_and_download_revocation(sandbox, monkeypatch):
    api, _, factory, refs = sandbox
    monkeypatch.setitem(convoflow.RENDERERS,"pdf",lambda _: b"a"*(convoflow.MAX_FILE_BYTES+1))
    body = draft([refs["email"]], ["pdf","csv"])
    body["definition"]["nodes"][-1]["template"] = {"layout":"executive","header":"{workflow}"}
    saved = api.post(WORKFLOWS,json=body)
    path = f"{WORKFLOWS}/{saved.json()['id']}/runs"
    run = api.post(path,json={"revision":1}).json()
    files = next(n["artifacts"] for n in run["logic"] if n["kind"]=="artifacts")
    assert files["oversized"] == files["failed"] == ["pdf"]
    assert files["status"] == "partial" and run["status"] == "partial"
    url = f"{path}/{run['id']}/artifacts/"
    assert api.get(url+"pdf").status_code == 404
    assert api.get(url+"csv").content.startswith(b"\xef\xbb\xbf")
    assert api.post(f"{path}/{run['id']}/simulate",json={"operation":"simulate"}).status_code == 409
    with factory() as db:
        db.get(HubLineMessage,9).status = "removed"
    assert api.get(url+"csv").status_code == 404


@pytest.mark.parametrize("field", ["header", "footer"])
def test_pdf_expanded_template_limit(sandbox, field):
    api, _, _, refs = sandbox
    body = draft([refs["email"]], ["pdf", "csv"])
    body["definition"]["nodes"][-1]["template"] = {field: "{period}" * 10}
    saved = api.post(WORKFLOWS, json=body).json()
    run = api.post(f"{WORKFLOWS}/{saved['id']}/runs", json={"revision": 1}).json()
    files = next(n["artifacts"] for n in run["logic"] if n["kind"] == "artifacts")
    assert files["limits"] == {"pdf": field}
    assert [f["format"] for f in files["files"]] == ["csv"]


def test_detached_simulation_draft_still_checks_grants_and_blocks_run(sandbox):
    api, _, _, refs = sandbox
    body = draft([refs["email"]])
    body["definition"]["edges"].pop()
    saved = api.post(WORKFLOWS, json=body)
    assert saved.status_code == 201
    path = f"{WORKFLOWS}/{saved.json()['id']}"
    assert api.post(path + "/runs", json={"revision": 1}).status_code == 422
    body["definition"]["nodes"][-1]["simulation"][0]["version"] = "0" * 32
    assert api.post(WORKFLOWS, json=body).status_code == 409


def test_simulation_history_follows_snapshot_and_revocation(sandbox):
    api, actor, factory, refs = sandbox
    path, run = preview(api, draft([refs["webhook"], refs["email"]]))
    operation(api, run)
    operation(api, run, "retry")
    operation(api, run, "reconcile")
    updated = draft([])
    assert api.put(path, json=dict(name="Edited", definition=updated["definition"], revision=1)).status_code == 200
    actor[0] = "other"
    assert api.get(run).status_code == 404
    actor[0] = "owner"
    action = api.get(run).json()["logic"][-1]["action"]
    assert action["simulation"] == [
        {"id": "webhook", "status": "accepted", "attempts": 1},
        {"id": "email", "status": "accepted", "attempts": 2},
    ]
    with factory() as db:
        db.get(HubLineMessage, 9).status = "removed"
    assert api.get(run).json()["logic"][-1]["action"] == {"status": "source_unavailable", "simulation": []}
