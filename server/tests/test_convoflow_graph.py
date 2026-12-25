"""Phase 3 graphs, tables, scheduling and compatibility. All inputs are synthetic."""
from datetime import datetime, timedelta
import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app import convoflow as cf, convoflow_worker as worker
from app.convoflow_schedule_types import ScheduleInput, next_occurrence, Job
from tests.test_convoflow import CLOCK, WORKFLOWS, client  # noqa: F401
from tests.test_convoflow_sources import shop, flow, DATASET  # noqa: F401


def test_interval_and_cron():
    interval = ScheduleInput(frequency="interval", interval_minutes=17, revision=1)
    assert next_occurrence(interval, CLOCK) == CLOCK + timedelta(minutes=17)
    cron = ScheduleInput(frequency="cron", cron="*/15 8-9 * * 1,5", revision=1)
    assert next_occurrence(cron, CLOCK) == datetime(2026, 11, 27, 1)
    assert next_occurrence(cron, datetime(2026, 11, 27, 1)) == datetime(2026, 11, 27, 1, 15)
    for expr in ("* * *", "0 32 * * *", "*/0 * * * *", "0 1 31 2 *", "0 ; * * *"):
        with pytest.raises(ValidationError):
            ScheduleInput(frequency="cron", cron=expr, revision=1)


def graph(nodes, links):
    return flow({"kind":"workspace", "membership":"include_new"}, words=[], extra=nodes,
                edges=[{"source":a, "target":b, "branch":c} for a,b,c in links])


def save(api, body):
    result = api.post(WORKFLOWS, json=body)
    assert result.status_code == 201, result.text
    return f"{WORKFLOWS}/{result.json()['id']}"


def run(api, body):
    result = api.post(save(api, body)+"/runs", json={"revision":1})
    assert result.status_code == 201, result.text
    return result.json()


def test_split_merge_control(shop):
    api = shop[0]
    body = graph([{"id":"fork","kind":"split"}, {"id":"batch","kind":"loop","batch_size":2},
                  {"id":"join","kind":"merge"}], [
        ("keyword","fork",None), ("fork","batch","customer"), ("batch","join","done"), ("fork","join","reply")])
    result = run(api,body)
    fork, batch, join = result["logic"]
    assert batch["iterations"] >= 2
    all_ids = join["branches"][0]["message_ids"]
    assert len(set(all_ids)) == len(all_ids) == result["matched_count"]
    assert set(all_ids) == {msg["id"] for msg in result["messages"]}
    body["definition"]["nodes"][-2]["max_iterations"] = 1
    assert run(api,body)["status"] == "failed"


def test_table_no_ai_and_xlsx(shop, monkeypatch):
    from openpyxl import load_workbook
    from io import BytesIO
    from app.convoflow_artifacts import ArtifactFile
    api, _, factory = shop
    monkeypatch.setattr(cf, "summarize", lambda *_: pytest.fail("must not use a model"))
    body = graph([{"kind":"table","id":"report"}, {"kind":"artifacts","id":"files","formats":["xlsx"]}],
                 [("keyword","report",None), ("report","files","artifacts")])
    result = run(api, body)
    assert result["status"] == "succeeded"
    rows = result["logic"][0]["summary"]["rows"]
    assert {r["group"]:r["value"] for r in rows} == {"line:1":2,"whatsapp:5":1,"web_chat:6":1}
    with factory() as db:
        content = db.get(ArtifactFile, (result["id"],"xlsx")).content
        sheet = load_workbook(BytesIO(content)).active
        assert sheet["B3"].value == 2 and sheet["B3"].data_type == "n"


def test_legacy_condition_requires_revision_to_change_scope(shop):
    api, _, factory = shop
    path = save(api, graph([DATASET],[("keyword","both",None)]))
    with factory() as db:
        workflow = db.get(cf.Workflow,int(path.split("/")[-1]))
        from copy import deepcopy
        old = deepcopy(workflow.definition)
        old["nodes"][-1].pop("scope", None)
        workflow.definition = old
    first = api.post(path + "/runs",json={"revision":1}).json()
    assert first["logic"][0]["branches"][0]["selected"]
    new = api.get(WORKFLOWS+"?workspace_id=11").json()[0]["definition"]
    assert new["nodes"][-1]["scope"] == "dataset"
    new["nodes"][-1]["scope"] = "conversation"
    edited = api.put(path,json={"name":"Revised","definition":new,"revision":1})
    assert edited.json()["revision"] == 2
    assert api.post(path+"/runs",json={"revision":1}).status_code == 409
    assert not api.post(path+"/runs",json={"revision":2}).json()["logic"][0]["branches"][0]["selected"]
    assert api.get(path+"/runs/"+str(first["id"])).json()["logic"] == first["logic"]


@pytest.mark.parametrize("scope", ["conversation","channel","customer","message","dataset"])
def test_scoped_schedule_matches_full_across_pages(shop, monkeypatch, scope):
    api, _, factory = shop
    condition = {**DATASET, "scope":scope, "conditions":{"operator":"switch","rules":[
        {"kind":"compare","field":"sender","value":"ai"},
        {"kind":"count","minimum":2},
        {"kind":"keyword","term":"ยกเลิกนัด"}]}}
    body = graph([condition, {**DATASET, "id":"second","scope":"conversation"}],
                 [("keyword","both",None), ("both","second","case_2")])
    path = save(api, body)
    assert api.put(path+"/schedule",json={"enabled":True,"revision":1,"local_time":"19:01"}).status_code == 200
    due = CLOCK + timedelta(minutes=1)
    monkeypatch.setattr(cf, "now_utc", lambda: due)
    small = api.post(path+"/runs",json={"revision":1}).json()
    monkeypatch.setattr(cf,"BATCH_SIZE",1)
    monkeypatch.setattr(cf,"TRACE_LIMIT",2)
    manual = api.post(path+"/runs",json={"revision":1})
    assert manual.status_code == 201, manual.text
    assert manual.json()["matched_count"] == small["matched_count"]
    worker.enqueue_due(due)
    batch = worker.claim(due)
    worker.process(batch)
    with factory() as db:
        job = db.scalar(select(Job))
        assert job.status == small["status"], job.failure_reason
        saved = db.get(cf.Run,job.run_id)
        for actual, expected in zip(saved.logic, small["logic"], strict=True):
            assert actual["skipped"] == expected["skipped"]
            for a, b in zip(actual["branches"],expected["branches"],strict=True):
                assert a["selected"] == b["selected"]
                assert a["message_count"] == len(b["message_ids"])
                assert a["room_count"] == b["room_count"]
                assert set(a["message_ids"]) == set(b["message_ids"])


def test_m1_yesterday_matches_convosight_without_models(shop, monkeypatch):
    from app import convosight as sight
    from collections import Counter
    from tests.test_convoflow_sources import reporting_flow
    import json

    api, _, factory = shop
    due = CLOCK + timedelta(hours=13)  # 08:00 Bangkok
    monkeypatch.setattr(cf, "now_utc", lambda: due)
    monkeypatch.setattr(cf, "summarize", lambda *_: pytest.fail("AI disabled"))
    monkeypatch.setattr(cf, "classify_workflow_context", lambda *_: pytest.fail("AI disabled"))
    body = reporting_flow(api, factory, {"kind":"workspace","membership":"include_new"})
    nodes = body["definition"]["nodes"]
    nodes[2].update(period="yesterday")
    nodes[3].update(words=[])
    nodes[4].update(kind="table")
    nodes.insert(4, {"kind":"split","id":"sender","x":0,"y":0})
    body["definition"]["edges"][-2:] = [
        {"source":"keyword","target":"sender"},
        {"source":"sender","branch":"customer","target":"summary"},
        {"source":"summary","branch":"success","target":"action"}]
    path = save(api,body)
    first, replay = [api.post(path+"/runs", json={"revision":1}).json() for _ in range(2)]
    assert first["logic"] == replay["logic"]
    rows = first["logic"][1]["summary"]["rows"]
    assert json.loads(first["logic"][2]["action"]["arguments"]["report"]) == rows
    with factory() as db:
        accounts = sight.resolve(db,sight.principal(db,"owner"),11,sight.EVERY_ACCOUNT)
        start = datetime(2026,11,25,17)
        events = sight.report_ledger(db,sight.report_scope(accounts.accounts),start+timedelta(days=1),include_web=True)
        counts = Counter(row.channel_id for row in sight.first_reply_delays(db,events,start))
    assert {int(row["group"].split(":")[1]): row["value"] for row in rows} == counts == {1:2,5:1,6:1}


def test_copy_merge_order_and_empty_policy(shop):
    api = shop[0]
    body = graph([{"id":"s","kind":"split","mode":"copy"}, {"id":"m","kind":"merge"}],
                 [("keyword","s",None), ("s","m","left"), ("s","m","right")])
    result = run(api,body)
    assert len(result["logic"][1]["branches"][0]["message_ids"]) == result["matched_count"]
    body["definition"]["edges"].pop()
    assert api.post(save(api,body)+"/runs",json={"revision":1}).status_code == 422


def test_cron_interval_persist(shop):
    api = shop[0]
    for config in ({"frequency":"interval","interval_minutes":20}, {"frequency":"cron","cron":"0 8 * * 1-5"}):
        path = save(api,graph([],[]))+"/schedule"
        assert api.put(path,json={**config,"revision":1,"enabled":True}).status_code == 200
        saved = api.get(path).json()["config"]
        assert all(saved[k] == v for k,v in config.items())


def test_numeric_mapping_validation_and_deduplication():
    from app.convoflow_table import table_report
    data = {1:dict(sender="ai",characters=3,conversation=1), 2:dict(sender="ai",characters=5,conversation=1),
            3:dict(sender="operator",characters=7,conversation=2)}
    node = cf.Table(id="t",kind="table",x=0,y=0,group_by="sender",field="characters",transform="upper",
                    labels={"AI":"team","OPERATOR":"team"})
    for metric, expected in {"sum":15,"min":3,"max":7,"count":3,"average":5,"distinct":3}.items():
        report, missing = table_report(node.model_copy(update={"metric":metric}),list(data),data)
        assert not missing and report["rows"] == [{"group":"team","value":expected}]
    report, _ = table_report(node.model_copy(update={"deduplicate":"conversation"}),list(data),data)
    assert report["rows"][0]["value"] == 2
    report, missing = table_report(node.model_copy(update={"required":["customer"]}),list(data),data)
    assert missing == 3 and report["limited"]
    with pytest.raises(ValidationError):
        cf.Table(id="t",kind="table",x=0,y=0,field="sender",metric="average")


def test_real_trace_limit_routes_oldest_and_newest_same_room(shop):
    from sqlalchemy import text
    api, _, factory = shop
    with factory() as db:
        if db.get_bind().dialect.name != "postgresql":
            pytest.skip("PostgreSQL generate_series")
        db.execute(text("""
            INSERT INTO convohub_registry_line_messages (id, thread_id, role, status, at, text)
            SELECT n+100, 11+n%2, 'user', 'received', :at,
                   CASE WHEN n=1 THEN 'first' WHEN n=12001 THEN 'last' ELSE 'middle' END
            FROM generate_series(1,12001) n
        """), {"at":CLOCK-timedelta(minutes=1)})
    node = {**DATASET, "scope":"conversation", "conditions":{"operator":"all","rules":[
        {"kind":"keyword","term":"first"}, {"kind":"keyword","term":"last"}]}}
    body = graph([node],[("keyword","both",None)])
    body["definition"]["nodes"][3]["words"] = ["first","last","middle"]
    result = run(api,body)
    yes, no = result["logic"][0]["branches"]
    assert result["matched_count"] == 12001 and len(result["messages"]) == 50
    assert (yes["message_count"], no["message_count"]) == (6001,6000)


def test_bounded_retry_and_stop(shop, monkeypatch):
    original = cf.table_report
    calls = []

    def flaky(*args):
        calls.append(1)
        if len(calls) == 1:
            raise TimeoutError
        return original(*args)

    monkeypatch.setattr(cf,"table_report",flaky)
    body = graph([{"id":"table","kind":"table","retries":1}],[("keyword","table",None)])
    result = run(shop[0],body)
    assert result["status"] == "succeeded" and result["logic"][0]["attempts"] == 2
    body = graph([{"id":"loop","kind":"loop","until":"ยกเลิกนัด","batch_size":1},
                  {"id":"stop","kind":"stop"}],[("keyword","loop",None),("loop","stop","done")])
    result = run(shop[0],body)
    assert result["logic"][0]["iterations"] == 1
    assert result["logic"][1]["branches"] == []


def test_large_report_keeps_all_evidence_and_exports(shop, monkeypatch):
    from sqlalchemy import text
    from tests.test_convoflow_sources import reporting_flow

    api, _, factory = shop
    with factory() as db:
        if db.get_bind().dialect.name != "postgresql":
            pytest.skip("PostgreSQL generate_series")
        db.execute(text("""
            INSERT INTO convohub_registry_line_messages (id, thread_id, role, status, at, text)
            SELECT n+100, 11+n%2, 'user', 'received', :at, 'big-report'
            FROM generate_series(1,12001) n
        """), {"at": CLOCK - timedelta(minutes=1)})
    body = reporting_flow(api, factory, {"kind":"workspace","membership":"include_new"})
    nodes = body["definition"]["nodes"]
    nodes[3].update(words=["big-report"])
    nodes[4].update(kind="table", metric="count")
    nodes.append({"id":"split","kind":"split","x":0,"y":0})
    nodes.append({"id":"file","kind":"artifacts","formats":["xlsx"],"x":0,"y":0})
    edges = body["definition"]["edges"]
    link = next(edge for edge in edges if edge["target"] == "summary")
    link["target"] = "split"
    edges.append({"source":"split","target":"summary","branch":"customer"})
    edges.append({"source":"summary","target":"file","branch":"artifacts"})
    path = save(api, body)
    result = api.post(path+"/runs", json={"revision":1}).json()
    assert result["matched_count"] == 12001
    branch = result["logic"][0]["branches"][0]
    assert len(branch["message_ids"]) == 50 and branch["message_count"] == 12001
    assert result["logic"][1]["summary"]["rows"] == [{"group":"line:1","value":12001}]
    assert result["logic"][-1]["action"]["arguments"]["message_count"] == 12001
    from io import BytesIO
    from openpyxl import load_workbook
    download = path+"/runs/"+str(result["id"])+"/artifacts/xlsx"
    assert load_workbook(BytesIO(api.get(download).content)).active["B3"].value == 12001
    assert api.put(path+"/schedule",json={"enabled":True,"revision":1,"local_time":"19:01"}).status_code == 200
    due = CLOCK + timedelta(minutes=1)
    worker.enqueue_due(due)
    worker.process(worker.claim(due))
    with factory() as db:
        job = db.scalar(select(Job))
        assert job.status == "succeeded", job.failure_reason
        assert len(db.get(cf.Run,job.run_id).logic[-1]["action"]["input_ids"]) == 12001
        db.execute(text("DELETE FROM convohub_registry_line_messages WHERE id=101"))
    redacted = api.get(path+"/runs/"+str(result["id"])).json()["logic"]
    assert redacted[-1]["action"]["status"] == "source_unavailable"
    assert redacted[-2]["artifacts"]["status"] == "source_unavailable"
    assert api.get(download).status_code in (403,404,409)
    monkeypatch.setattr(cf, "REPORT_LIMIT", 11000)
    assert api.post(path+"/runs",json={"revision":1}).status_code == 413


def test_report_limit_boundary(shop):
    import os
    from sqlalchemy import text
    api, _, factory = shop
    if os.getenv("CONVOFLOW_LOAD_TEST") != "1":
        pytest.skip("Opt-in PostgreSQL load test")
    with factory() as db:
        db.execute(text("""
            INSERT INTO convohub_registry_line_messages (id, thread_id, role, status, at, text)
            SELECT n+100, 12, 'user', 'received', :at, 'boundary'
            FROM generate_series(1,100000) n
        """), {"at": CLOCK - timedelta(minutes=1)})
    body = graph([{"id":"table","kind":"table","metric":"count"}], [("keyword","table",None)])
    body["definition"]["nodes"][3]["words"] = ["boundary"]
    path = save(api, body)
    result = api.post(path+"/runs", json={"revision":1}).json()
    assert result["logic"][0]["summary"]["rows"] == [{"group":"line:1","value":100000}]
    with factory() as db:
        from tests.test_convoflow import message
        db.add(message(100101,12,CLOCK-timedelta(minutes=1),"boundary"))
    assert api.post(path+"/runs",json={"revision":1}).status_code == 413


@pytest.mark.parametrize("cron,after,expected", [
    ("*/30 * * * *", "2026-11-01T05:10", "2026-11-01T05:30"),
    ("*/30 * * * *", "2026-11-01T05:30", "2026-11-01T06:00"),
    ("*/30 * * * *", "2026-11-01T06:10", "2026-11-01T06:30"),
    ("*/30 * * * *", "2026-11-01T06:30", "2026-11-01T07:00"),
    ("30 1 * * *", "2026-11-01T05:10", "2026-11-01T05:30"),
    ("30 1 * * *", "2026-11-01T06:10", "2026-11-02T06:30"),
    ("*/30 * * * *", "2026-03-08T06:30", "2026-03-08T07:00"),
    ("30 2 * * *", "2026-03-08T06:00", "2026-03-09T06:30"),
])
def test_cron_moves_forward_through_daylight_saving(cron, after, expected):
    schedule = ScheduleInput(frequency="cron", cron=cron, timezone="America/New_York", revision=1)
    assert next_occurrence(schedule, datetime.fromisoformat(after)) == datetime.fromisoformat(expected)


def since_success(api):
    body = flow({"kind":"workspace","membership":"include_new"}, words=["not-in-any-message"])
    body["definition"]["nodes"][2].update(period="since_success")
    return save(api, body)


def test_since_success_never_skips_an_unread_period(shop, monkeypatch):
    api, _, factory = shop
    path = since_success(api)

    def at(days):
        monkeypatch.setattr(cf, "now_utc", lambda: CLOCK+timedelta(days=days))
        result = api.post(path+"/runs", json={"revision":1})
        assert result.status_code == 201, result.text
        return result.json()

    def make_partial(run_id):
        with factory() as db:
            row = db.get(cf.Run, run_id)
            row.matched_count = 1
            row.logic = [{"node_id":"s","kind":"summary","skipped":False,"branches":[],
                          "summary":{"status":"ready","limited":True,"points":[],"input_ids":[]}}]

    first = at(0)
    assert first["status"] == "no_data"
    second = at(7)
    assert second["start_at"] == first["at"]
    make_partial(second["id"])
    assert at(14)["start_at"] == first["at"]
    with factory() as db:
        for row in db.scalars(select(cf.Run).where(cf.Run.id > second["id"])):
            db.delete(row)
    make_partial(first["id"])
    assert at(14)["start_at"] == first["start_at"]


def test_scheduled_since_success_advances_after_an_empty_run(shop, monkeypatch):
    api, _, factory = shop
    path = since_success(api)
    assert api.put(path+"/schedule", json={"enabled":True,"revision":1,"frequency":"interval",
                                           "interval_minutes":10080}).status_code == 200
    for week in (1, 2):
        due = CLOCK+timedelta(weeks=week)
        monkeypatch.setattr(cf, "now_utc", lambda: due)
        monkeypatch.setattr(worker, "now_utc", lambda: due)
        worker.enqueue_due(due)
        worker.process(worker.claim(due))
    with factory() as db:
        assert [job.status for job in db.scalars(select(Job))] == ["no_data","no_data"]
        first, second = db.scalars(select(cf.Run).order_by(cf.Run.at))
        assert second.start_at == first.at
        for job in db.scalars(select(Job)):
            job.status = "delivery_failed"
        db.flush()
        workflow = db.get(cf.Workflow, first.workflow_id)
        window = next(n for n in cf.load_definition(workflow.definition, None).nodes if n.kind == "window")
        assert cf.previous_success(db, workflow, window, CLOCK+timedelta(weeks=3), scheduled=True) == first.start_at
