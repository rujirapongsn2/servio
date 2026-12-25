"""ConvoFlow Sources as Workspace selections (PRD P2.5.3): cross-channel reads, permissions and stored-config migration."""
import os
import time
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete, select, text

from tests.test_convoflow import CLOCK, URL, WORKFLOWS, client, draft, message  # noqa: F401  (client is a fixture)
from app import convoflow, convoflow_worker
from app.convoflow_artifacts import ArtifactFile
from app.convoflow_schedule_types import AuditEvent, Delivery, Job
from app.convohub_registry import HubChannel, HubLineAccount, Workspace, WorkspaceAccess, WorkspaceChannel, WorkspaceWebSource
from app.convohub_whatsapp import WhatsAppAccount, WhatsAppMessage, WhatsAppNumber, WhatsAppThread
from app.orm_models import Admin, ApiKey, Conversation, ConversationMessage, TeamAgent, TeamUserMembership, Tool

BANGKOK = ZoneInfo("Asia/Bangkok")
WORKSPACE = 11
WHATSAPP = 5
WEB = 6


def wa_message(key, thread, at, body, status="received", role="user", channel=WHATSAPP):
    return WhatsAppMessage(id=key, channel_id=channel, thread_id=thread, role=role, message_type="text", text=body,
                           status=status, occurred_at=at, received_at=at)


def add_number(db, channel_id, name, phone, group=1):
    db.add(HubChannel(id=channel_id, name=name, kind="whatsapp"))
    db.flush()
    db.add(WorkspaceChannel(channel_id=channel_id, workspace_id=WORKSPACE))
    db.flush()
    db.add(WhatsAppNumber(channel_id=channel_id, account_id=group, phone_number_id=phone, display_phone_number="+1555"))
    db.flush()


@pytest.fixture
def shop(client, monkeypatch):
    """Workspace 11 owns LINE channel 1, WhatsApp number 5 and Web Chat source 6. Message, room and conversation ids
    deliberately repeat across the three tables. Manager 3 manages LINE 1 and WhatsApp 5."""
    api, actor, get_db = client
    monkeypatch.setenv("CONVOSIGHT_WEB_TIMEZONE", "Asia/Bangkok")
    with get_db() as db:
        for model in (TeamUserMembership, Conversation, ConversationMessage):
            model.__table__.create(db.connection())
        db.add_all([Admin(id=3, username="manager", password_hash="unused"), TeamAgent(id=7, name="Team", slug="team-7")])
        db.add(Workspace(id=WORKSPACE, name="Shop A", owner_id=1))
        db.flush()
        db.add(WorkspaceChannel(channel_id=1, workspace_id=WORKSPACE))
        db.add(WhatsAppAccount(id=1, workspace_id=WORKSPACE, name="Sales WABA", waba_id="WABA_A", credentials=""))
        db.add(ApiKey(id=20, name="Shop Web", key="fixture-web", team_agent_id=7, channel_type="web_widget"))
        db.add(TeamUserMembership(admin_id=1, team_agent_id=7, role="owner"))
        db.flush()
        add_number(db, WHATSAPP, "WA Sales", "PHONE_5")
        db.add(HubChannel(id=WEB, name="Shop Web", kind="team_agent"))
        db.flush()
        db.add(WorkspaceChannel(channel_id=WEB, workspace_id=WORKSPACE))
        db.flush()
        db.add(WorkspaceWebSource(channel_id=WEB, api_key_id=20, team_id=7, enabled=True))
        db.add_all([WorkspaceAccess(channel_id=1, user_id=3, role="manager"),
                    WorkspaceAccess(channel_id=WHATSAPP, user_id=3, role="manager")])
        # Room A on LINE asks to order; room B on WhatsApp cancels an appointment (T06).
        db.add(message(9, 12, CLOCK - timedelta(hours=3), "สั่งซื้อ 2 ชิ้น"))
        db.add(WhatsAppThread(id=11, channel_id=WHATSAPP, wa_id="15550001", display_name="Wan"))
        db.flush()
        db.add_all([
            wa_message(1, 11, CLOCK - timedelta(hours=1), "ยกเลิกนัด"),
            # The window is [now - 1 day, now): the first message is inside it, the second is not.
            wa_message(3, 11, CLOCK - timedelta(days=1), "ยกเลิกนัด รอบเช้า"),
            wa_message(4, 11, CLOCK, "ยกเลิกนัด ตอนนี้"),
            # ConvoSight's rule: delivered replies count, failed and unsent ones do not.
            wa_message(2, 11, CLOCK - timedelta(minutes=30), "ยกเลิกนัด ให้แล้ว", status="delivered", role="assistant"),
            wa_message(6, 11, CLOCK - timedelta(minutes=20), "ยกเลิกนัด ไม่สำเร็จ", status="failed", role="assistant"),
        ])
        db.add(Conversation(id=11, session_id="web-1", api_key_id=20, team_agent_id=7, channel_type="web_widget",
                            started_at=CLOCK))
        db.flush()
        # Web Chat stores host-local time: 17:00 Bangkok is 10:00 UTC, two hours before the run.
        local = (CLOCK - timedelta(hours=2)).replace(tzinfo=ZoneInfo("UTC")).astimezone(BANGKOK).replace(tzinfo=None)
        db.add(ConversationMessage(id=1, conversation_id=11, role="user", content="ยกเลิกนัด ด่วน", timestamp=local))
    return api, actor, get_db


def flow(selection, *, words=("ยกเลิกนัด", "สั่งซื้อ"), match="any", channel=1, extra=(), edges=()):
    nodes = [
        {"kind": "manual", "id": "manual"},
        {"kind": "source", "id": "source", "selection": selection},
        {"kind": "window", "id": "window", "days": 1},
        {"kind": "keyword", "id": "keyword", "words": list(words), "match": match},
        *extra,
    ]
    chain = [{"source": a["id"], "target": b["id"]} for a, b in zip(nodes[:4], nodes[1:4])]
    return {"name": "Orders and cancellations", "workspace_id": WORKSPACE, "channel_id": channel, "definition": {
        "nodes": [{"x": 0, "y": 0, **node} for node in nodes], "edges": chain + list(edges)}}


DATASET = {"kind": "condition", "id": "both", "conditions": {"operator": "all", "rules": [
    {"kind": "keyword", "term": "สั่งซื้อ"}, {"kind": "keyword", "term": "ยกเลิกนัด"}]}}
SUMMARY = [{"kind": "summary", "id": "summary", "x": 0, "y": 0},
           {"kind": "artifacts", "id": "artifacts", "x": 0, "y": 0, "formats": ["md"]}]
SUMMARY_EDGES = [{"source": "keyword", "target": "summary"},
                 {"source": "summary", "target": "artifacts", "branch": "artifacts"}]


def cite_everything(monkeypatch):
    async def summarize(excerpts, **_):
        ids = [item["id"] for item in excerpts]
        return {"status": "ready", "limited": False, "input_ids": ids, "points": [{"text": "รวม", "message_ids": ids}]}

    monkeypatch.setattr(convoflow, "summarize", summarize)


def test_one_workflow_reads_line_whatsapp_and_web_chat_under_distinct_keys(shop):
    api, _, get_db = shop
    created = api.post(WORKFLOWS, json=flow({"kind": "workspace", "membership": "include_new"},
                                            extra=[DATASET], edges=[{"source": "keyword", "target": "both"}]))
    assert created.status_code == 201, created.text
    path = f"{WORKFLOWS}/{created.json()['id']}"
    first = api.post(path + "/runs", json={"revision": 1})
    assert first.status_code == 201, first.text
    run = first.json()
    # Newest first across channels; the boundary message at now - 1 day is in, the one at now is out.
    expected = ["whatsapp:2", "whatsapp:1", "web:1", 9, "whatsapp:3"]
    assert [item["id"] for item in run["messages"]] == expected
    assert run["matched_count"] == 5 and run["status"] == "succeeded"
    hrefs = {item["id"]: item["href"] for item in run["messages"]}
    assert hrefs["whatsapp:1"] == "/admin/convohub?whatsapp_channel_id=5&thread_id=11&message_id=1"
    assert hrefs["web:1"] == "/admin/convohub?team_agent_id=7&web_source_id=20&conversation_id=11&message_id=1"
    assert hrefs[9] == "/admin/convohub?line_channel_id=1&thread_id=12&message_id=9"
    # The words sit in different rooms of different channels, so the Dataset condition holds over three rooms.
    (condition,) = run["logic"]
    by_room = ["whatsapp:2", "whatsapp:1", "whatsapp:3", "web:1", 9]
    assert condition["branches"][0] == {"key": "true", "selected": True, "room_count": 3, "message_ids": by_room}
    with get_db() as db:
        saved = db.get(convoflow.Run, run["id"])
        assert saved.message_ids == expected
        assert saved.sources == {"accounts": [
            {"channel_type": "line", "channel_id": 1, "rooms": None},
            {"channel_type": "whatsapp", "channel_id": WHATSAPP, "rooms": None},
            {"channel_type": "web_chat", "channel_id": WEB, "rooms": None}], "excluded": []}
    replay = api.post(path + "/runs", json={"revision": 1}).json()
    assert (replay["messages"], replay["logic"]) == (run["messages"], run["logic"])

    # A per-message AND finds no single message with both words.
    both = api.post(WORKFLOWS, json=flow({"kind": "workspace", "membership": "include_new"}, match="all")).json()
    assert api.post(f"{WORKFLOWS}/{both['id']}/runs", json={"revision": 1}).json()["matched_count"] == 0


def test_room_selection_reads_only_its_rooms_and_ids_never_collide(shop):
    api, _, _ = shop
    selection = {"kind": "rooms", "rooms": [{"channel_id": 1, "room_id": 11}, {"channel_id": WHATSAPP, "room_id": 11}]}
    created = api.post(WORKFLOWS, json=flow(selection, words=("ร้องเรียน", "ยกเลิกนัด")))
    assert created.status_code == 201, created.text
    run = api.post(f"{WORKFLOWS}/{created.json()['id']}/runs", json={"revision": 1}).json()
    # LINE message 1 and WhatsApp message 1 share an id; LINE room 12 and Web conversation 11 are not selected.
    # At a tied time LINE sorts first, as LINE alone always sorted by id.
    assert [item["id"] for item in run["messages"]] == ["whatsapp:2", "whatsapp:1", 6, 1, "whatsapp:3"]
    rejected = flow({"kind": "rooms", "rooms": [{"channel_id": WHATSAPP, "room_id": 12}]})
    assert api.post(WORKFLOWS, json=rejected).status_code == 404


def test_summary_cites_every_channel_and_evidence_follows_each_account(shop, monkeypatch):
    api, actor, get_db = shop
    cite_everything(monkeypatch)
    payload = flow({"kind": "accounts", "channel_ids": [1, WHATSAPP]}, extra=SUMMARY, edges=SUMMARY_EDGES)
    created = api.post(WORKFLOWS, json=payload)
    assert created.status_code == 201, created.text
    path = f"{WORKFLOWS}/{created.json()['id']}"
    run = api.post(path + "/runs", json={"revision": 1}).json()
    summary = next(entry for entry in run["logic"] if entry["kind"] == "summary")
    assert summary["summary"]["points"][0]["message_ids"] == ["whatsapp:2", "whatsapp:1", 9, "whatsapp:3"]
    file_path = f"{path}/runs/{run['id']}/artifacts/md"
    assert api.get(file_path).status_code == 200

    # The manager loses WhatsApp: the LINE evidence stays visible, the report that used WhatsApp does not.
    with get_db() as db:
        db.delete(db.get(WorkspaceAccess, (WHATSAPP, 3)))
    actor[0] = "manager"
    viewed = api.get(f"{path}/runs/{run['id']}").json()
    assert [item["id"] for item in viewed["messages"]] == [9]
    summary = next(entry for entry in viewed["logic"] if entry["kind"] == "summary")
    assert summary["summary"] == {"status": "source_unavailable", "points": [], "limited": False}
    assert api.get(file_path).status_code == 404
    # Losing every recorded account hides the run, as losing the one LINE channel did.
    actor[0] = "owner"
    with get_db() as db:
        db.delete(db.get(WorkspaceAccess, (1, 3)))
        db.add(WorkspaceAccess(channel_id=1, user_id=3, role="viewer"))
        db.add(WorkspaceAccess(channel_id=WEB, user_id=3, role="manager"))
    actor[0] = "manager"
    assert api.get(f"{path}/runs/{run['id']}").status_code == 404


def test_account_lost_between_publish_and_run_is_partial_never_silent(shop, monkeypatch):
    api, actor, get_db = shop
    cite_everything(monkeypatch)
    sent = []

    async def send(config, args, key):
        sent.append(args)
        return "accepted"

    monkeypatch.setattr(convoflow, "send_report", send)
    actor[0] = "manager"
    payload = flow({"kind": "accounts", "channel_ids": [1, WHATSAPP]}, extra=SUMMARY, edges=SUMMARY_EDGES)
    created = api.post(WORKFLOWS, json=payload)
    assert created.status_code == 201, created.text
    path = f"{WORKFLOWS}/{created.json()['id']}"
    with get_db() as db:
        db.delete(db.get(WorkspaceAccess, (WHATSAPP, 3)))

    run = api.post(path + "/runs", json={"revision": 1}).json()
    assert run["status"] == "partial"
    source = run["logic"][0]
    assert source["kind"] == "source" and source["node_id"] == "source"
    assert source["excluded"] == [{"channel_id": WHATSAPP, "reason": "no_permission"}]
    assert source["coverage"] == {"total": 2, "incomplete": 1, "reasons": {"no_permission": 1}, "unit": "accounts"}
    assert {"node_id": "source", "status": "partial", "branches": []} in run["node_progress"]
    assert [item["id"] for item in run["messages"]] == [9]
    # Files and sends require complete inputs.
    assert next(entry for entry in run["logic"] if entry["kind"] == "artifacts")["skipped"] is True
    assert api.post(f"{path}/runs/{run['id']}/deliver").status_code == 409
    with get_db() as db:
        assert db.scalar(select(ArtifactFile.run_id)) is None
        assert db.scalars(select(AuditEvent.reason).where(AuditEvent.stage == "run")).all() == ["source_incomplete"]
    # A step result cannot show which account it missed, so it stops instead.
    assert api.post(f"{path}/steps/keyword/runs", json={"revision": 1}).status_code == 409
    # Saving again is refused while a selected account is unreadable.
    resave = {**payload, "revision": 1}
    resave.pop("workspace_id"), resave.pop("channel_id")
    assert api.put(path, json=resave).status_code == 404

    # Losing every selected account stops the run.
    actor[0] = "owner"
    with get_db() as db:
        db.get(WorkspaceAccess, (1, 3)).role = "viewer"
        db.add(WorkspaceAccess(channel_id=WEB, user_id=3, role="manager"))
    actor[0] = "manager"
    assert api.post(path + "/runs", json={"revision": 1}).status_code == 404
    assert sent == []


def test_account_lost_during_a_run_stops_it(shop, monkeypatch):
    api, _, get_db = shop

    async def revoke(excerpts, **_):
        with get_db() as db:
            db.delete(db.get(WorkspaceAccess, (WHATSAPP, 3)))
        ids = [item["id"] for item in excerpts]
        return {"status": "ready", "limited": False, "input_ids": ids, "points": [{"text": "x", "message_ids": ids}]}

    monkeypatch.setattr(convoflow, "summarize", revoke)
    payload = flow({"kind": "accounts", "channel_ids": [1, WHATSAPP]}, extra=SUMMARY, edges=SUMMARY_EDGES)
    _, actor, _ = shop
    actor[0] = "manager"
    key = api.post(WORKFLOWS, json=payload).json()["id"]
    assert api.post(f"{WORKFLOWS}/{key}/runs", json={"revision": 1}).status_code == 404
    with get_db() as db:
        assert db.scalar(select(convoflow.Run.id)) is None


def reporting_flow(api, get_db, selection, channel=1):
    """A flow that summarizes into a destination of its owning LINE channel, added by the Workspace owner."""
    with get_db() as db:
        db.add(Tool(id=9, name="Destination", type="custom_api", visibility="global", created_by_admin_id=1,
                              config={"type": "custom_api", "method": "POST", "endpoint": "https://integration.invalid/r",
                                      "request": {"version": 1, "headers": [], "query": [],
                                                  "body": {"kind": "json", "value": {"s": "{{args.report}}"}}}}))
    assert api.put(f"{URL}/workspaces/{WORKSPACE}/channels/{channel}/destinations/9").status_code == 204
    tool = api.get(f"{URL}/integrations?workspace_id={WORKSPACE}&channel_id={channel}").json()[0]
    action = {"kind": "action", "id": "action", "integration_id": 9, "integration_version": tool["version"]}
    return flow(selection, channel=channel, extra=[{"kind": "summary", "id": "summary"}, action],
                edges=[{"source": "keyword", "target": "summary"},
                       {"source": "summary", "target": "action", "branch": "success"}])


def test_scheduled_partial_run_is_reviewed_and_never_delivered(shop, monkeypatch):
    api, actor, get_db = shop
    cite_everything(monkeypatch)
    payload = reporting_flow(api, get_db, {"kind": "accounts", "channel_ids": [1, WHATSAPP]})
    actor[0] = "manager"
    key = api.post(WORKFLOWS, json=payload).json()["id"]
    schedule = {"enabled": True, "local_time": "19:01", "revision": 1, "deliver": True}
    assert api.put(f"{WORKFLOWS}/{key}/schedule", json=schedule).status_code == 200
    with get_db() as db:
        db.delete(db.get(WorkspaceAccess, (WHATSAPP, 3)))
    due = CLOCK + timedelta(minutes=1)
    convoflow_worker.enqueue_due(due)
    convoflow_worker.process(convoflow_worker.claim(due))
    with get_db() as db:
        job = db.scalar(select(Job))
        assert job.status == "partial"
        assert job.sources["excluded"] == [{"channel_id": WHATSAPP, "reason": "no_permission"}]
        assert db.scalar(select(Delivery.run_id)) is None
    assert api.get(f"{WORKFLOWS}/{key}/schedule").json()["last"]["reason"] == "source_incomplete"


def test_static_selection_stays_pinned_while_include_new_reads_a_new_number(shop):
    api, _, get_db = shop
    static = api.post(WORKFLOWS, json=flow({"kind": "channel_types", "membership": "static", "channel_types": ["whatsapp"]}))
    growing = api.post(WORKFLOWS, json=flow({"kind": "channel_types", "membership": "include_new",
                                             "channel_types": ["whatsapp"]}))
    assert static.status_code == growing.status_code == 201, static.text
    # Publishing pins what the static rule matched.
    assert static.json()["definition"]["nodes"][1]["selection"]["pinned"] == [WHATSAPP]
    assert "pinned" not in growing.json()["definition"]["nodes"][1]["selection"] or \
        growing.json()["definition"]["nodes"][1]["selection"]["pinned"] is None
    with get_db() as db:
        add_number(db, 7, "WA Support", "PHONE_7")
        db.add(WhatsAppThread(id=71, channel_id=7, wa_id="15550007", display_name="New"))
        db.flush()
        db.add(wa_message(70, 71, CLOCK - timedelta(minutes=5), "ยกเลิกนัด เบอร์ใหม่", channel=7))
    pinned = api.post(f"{WORKFLOWS}/{static.json()['id']}/runs", json={"revision": 1}).json()
    current = api.post(f"{WORKFLOWS}/{growing.json()['id']}/runs", json={"revision": 1}).json()
    assert [item["id"] for item in pinned["messages"]] == ["whatsapp:2", "whatsapp:1", "whatsapp:3"]
    assert [item["id"] for item in current["messages"]] == ["whatsapp:70", "whatsapp:2", "whatsapp:1", "whatsapp:3"]
    assert pinned["status"] == current["status"] == "succeeded"


def test_a_resumed_slot_reads_the_accounts_it_froze(shop, monkeypatch):
    api, _, get_db = shop
    monkeypatch.setattr(convoflow, "BATCH_SIZE", 2)
    monkeypatch.setattr(convoflow, "BATCH_SLICE_SECONDS", 0)
    key = api.post(WORKFLOWS, json=flow({"kind": "channel_types", "membership": "include_new",
                                          "channel_types": ["whatsapp"]})).json()["id"]
    assert api.put(f"{WORKFLOWS}/{key}/schedule", json={"enabled": True, "local_time": "19:01", "revision": 1}).status_code == 200
    due = CLOCK + timedelta(minutes=1)
    convoflow_worker.enqueue_due(due)
    convoflow_worker.process(convoflow_worker.claim(due))
    with get_db() as db:
        assert db.scalar(select(Job.status)) == "queued"
        add_number(db, 7, "WA Support", "PHONE_7")
        db.add(WhatsAppThread(id=71, channel_id=7, wa_id="15550007", display_name="New"))
        db.flush()
        db.add(wa_message(70, 71, due - timedelta(minutes=5), "ยกเลิกนัด เบอร์ใหม่", channel=7))
    while (batch := convoflow_worker.claim(due)) is not None:
        convoflow_worker.process(batch)
    with get_db() as db:
        run = db.scalar(select(convoflow.Run))
        # The slot ends at its due time, so the message at CLOCK is in and the one at CLOCK - 1 day is out.
        assert run.message_ids == ["whatsapp:4", "whatsapp:2", "whatsapp:1"]
        assert [account["channel_id"] for account in run.sources["accounts"]] == [WHATSAPP]


def test_publish_rules(shop):
    api, actor, _ = shop
    personal = draft()
    personal["definition"]["nodes"][1] = {"kind": "source", "id": "source", "x": 0, "y": 0,
                                          "selection": {"kind": "accounts", "channel_ids": [1]}}
    assert api.post(WORKFLOWS, json=personal).status_code == 422
    both = flow({"kind": "accounts", "channel_ids": [1]})
    both["definition"]["nodes"][1]["channel_id"] = 1
    assert api.post(WORKFLOWS, json=both).status_code == 422
    actor[0] = "manager"
    # A rule ranges over what the manager can read: no Web Chat, so nothing to read rather than an exclusion.
    nothing = flow({"kind": "channel_types", "membership": "include_new", "channel_types": ["web_chat"]})
    assert api.post(WORKFLOWS, json=nothing).status_code == 422
    assert api.post(WORKFLOWS, json=flow({"kind": "accounts", "channel_ids": [WEB]})).status_code == 404
    unowned = flow({"kind": "accounts", "channel_ids": [1]})
    unowned.pop("channel_id")
    assert api.post(WORKFLOWS, json=unowned).status_code == 422


def test_legacy_workspace_source_converts_and_runs_identically(shop, monkeypatch):
    api, _, get_db = shop
    cite_everything(monkeypatch)
    legacy = draft(room=11)
    legacy["definition"]["nodes"].extend(SUMMARY)
    legacy["definition"]["edges"].extend(SUMMARY_EDGES)
    legacy_definition = convoflow.Definition.model_validate(legacy["definition"]).model_dump(mode="json")
    assert legacy_definition["nodes"][1] == {"kind": "source", "id": "source", "x": 200.0, "y": 0.0,
                                             "channel_id": 1, "thread_id": 11}
    with get_db() as db:
        # A Workspace workflow saved before Sources were selections, which the installer has not reached yet.
        row = convoflow.Workflow(owner_id=1, name="Legacy", definition=legacy_definition)
        db.add(row)
        db.flush()
        db.add(convoflow.WorkspaceWorkflow(workflow_id=row.id, workspace_id=WORKSPACE, channel_id=1))
        legacy_id = row.id
    converted = convoflow.workspace_sources(legacy_definition)
    assert converted["nodes"][1] == {"kind": "source", "id": "source", "x": 200.0, "y": 0.0,
                                     "selection": {"kind": "rooms", "rooms": [{"channel_id": 1, "room_id": 11}]}}
    assert convoflow.workspace_sources(converted) == converted
    assert api.get(WORKFLOWS, params={"workspace_id": WORKSPACE}).json()[0]["definition"] == converted
    before = api.post(f"{WORKFLOWS}/{legacy_id}/runs", json={"revision": 1}).json()
    saved = api.post(WORKFLOWS, json={"name": "Legacy", "workspace_id": WORKSPACE, "channel_id": 1,
                                      "definition": converted}).json()
    after = api.post(f"{WORKFLOWS}/{saved['id']}/runs", json={"revision": 1}).json()
    volatile = ("id",)
    assert {k: v for k, v in before.items() if k not in volatile} == {k: v for k, v in after.items() if k not in volatile}
    assert [item["id"] for item in before["messages"]] == [1]

    # A run saved before runs recorded their accounts still opens from its channel and room.
    with get_db() as db:
        old = db.get(convoflow.Run, before["id"])
        old.sources, old.thread_id = None, 11
    assert api.get(f"{WORKFLOWS}/{legacy_id}/runs/{before['id']}").json() == before

    if os.getenv("CONVOHUB_TEST_DATABASE_URL"):
        from scripts.install_convohub_registry_schema import convert_workspace_sources
        with get_db() as db:
            connection = db.connection()
            assert convert_workspace_sources(connection) == 1
            assert convert_workspace_sources(connection) == 0
            assert db.get(convoflow.Workflow, legacy_id).definition == converted
            assert db.get(convoflow.Workflow, legacy_id).revision == 1


def test_losing_the_only_selected_account_stops_runs_and_hides_evidence(shop):
    """The owning LINE channel stays manageable, so only the Source guards decide."""
    api, actor, get_db = shop
    actor[0] = "manager"
    created = api.post(WORKFLOWS, json=flow({"kind": "accounts", "channel_ids": [WHATSAPP]}))
    assert created.status_code == 201, created.text
    path = f"{WORKFLOWS}/{created.json()['id']}"
    run = api.post(path + "/runs", json={"revision": 1}).json()
    assert [item["id"] for item in run["messages"]] == ["whatsapp:2", "whatsapp:1", "whatsapp:3"]
    with get_db() as db:
        db.delete(db.get(WorkspaceAccess, (WHATSAPP, 3)))
    assert api.post(path + "/runs", json={"revision": 1}).status_code == 404
    assert api.get(f"{path}/runs/{run['id']}").status_code == 404
    # The workflow still belongs to its owning LINE channel: losing that channel stops runs of a WhatsApp-only Source.
    actor[0] = "owner"
    with get_db() as db:
        db.add(WorkspaceAccess(channel_id=WHATSAPP, user_id=3, role="manager"))
        db.get(WorkspaceAccess, (1, 3)).role = "viewer"
    actor[0] = "manager"
    assert api.post(path + "/runs", json={"revision": 1}).status_code == 404


def test_sending_needs_every_account_the_run_read(shop):
    api, actor, get_db = shop
    actor[0] = "manager"
    key = api.post(WORKFLOWS, json=flow({"kind": "accounts", "channel_ids": [1, WHATSAPP]})).json()["id"]
    run = api.post(f"{WORKFLOWS}/{key}/runs", json={"revision": 1}).json()
    assert run["status"] == "succeeded"
    url = f"{WORKFLOWS}/{key}/runs/{run['id']}/deliver"
    assert api.post(url).status_code == 422
    with get_db() as db:
        db.delete(db.get(WorkspaceAccess, (WHATSAPP, 3)))
    assert api.post(url).status_code == 404


def test_a_room_removed_during_a_run_stops_it(shop, monkeypatch):
    api, _, get_db = shop

    async def remove(excerpts, **_):
        with get_db() as db:
            db.execute(delete(WhatsAppMessage).where(WhatsAppMessage.thread_id == 11))
            db.execute(delete(WhatsAppThread).where(WhatsAppThread.id == 11))
        ids = [item["id"] for item in excerpts]
        return {"status": "ready", "limited": False, "input_ids": ids, "points": [{"text": "x", "message_ids": ids}]}

    monkeypatch.setattr(convoflow, "summarize", remove)
    rooms = {"kind": "rooms", "rooms": [{"channel_id": 1, "room_id": 12}, {"channel_id": WHATSAPP, "room_id": 11}]}
    key = api.post(WORKFLOWS, json=flow(rooms, extra=SUMMARY, edges=SUMMARY_EDGES)).json()["id"]
    assert api.post(f"{WORKFLOWS}/{key}/runs", json={"revision": 1}).status_code == 404
    with get_db() as db:
        assert db.scalar(select(convoflow.Run.id)) is None


def test_each_conversation_is_judged_on_its_own_channel_messages(shop, monkeypatch):
    seen = []

    async def decide(context, rule=None, **_):
        seen.append(context)
        return "match"

    monkeypatch.setattr(convoflow, "classify_workflow_context", decide)
    api, _, _ = shop
    semantic = {"kind": "semantic", "id": "semantic", "rule": "cancels"}
    key = api.post(WORKFLOWS, json=flow({"kind": "workspace", "membership": "include_new"}, extra=[semantic],
                                        edges=[{"source": "keyword", "target": "semantic"}])).json()["id"]
    assert api.post(f"{WORKFLOWS}/{key}/runs", json={"revision": 1}).status_code == 201
    # WhatsApp room 11 and Web Chat conversation 11 share an id but are separate conversations.
    assert len(seen) == 3
    assert sum("ด่วน" in context for context in seen) == 1
    assert all(context.strip() for context in seen)
    assert not any("ด่วน" in context and "ให้แล้ว" in context for context in seen)


def wait_for_lock_waiter(db):
    """Returns once another session waits on a row lock this session holds, so the race is set up, not timed. The
    activity snapshot is cleared on every poll, because PostgreSQL keeps one per transaction."""
    for _ in range(200):
        db.execute(text("SELECT pg_stat_clear_snapshot()"))
        if db.scalar(text("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND datname = current_database()")):
            return
        time.sleep(0.05)
    raise AssertionError("the send never waited for the account's channel lock")


def recording_sends(monkeypatch):
    sent = []

    async def send(config, args, key):
        sent.append(args)
        return "accepted"

    monkeypatch.setattr(convoflow, "send_report", send)
    return sent


def revoke_while_waiting(get_db, request):
    """Runs the request while a revoke holds WhatsApp's channel row, as access changes lock it first, and commits the
    revoke only once the request waits for that lock."""
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(1) as pool:
        with get_db() as db:
            db.scalar(select(HubChannel.id).where(HubChannel.id == WHATSAPP).with_for_update())
            pending = pool.submit(request)
            wait_for_lock_waiter(db)
            db.delete(db.get(WorkspaceAccess, (WHATSAPP, 3)))
        return pending.result(10)


@pytest.mark.skipif(not os.getenv("CONVOHUB_TEST_DATABASE_URL"), reason="row locking needs PostgreSQL")
def test_a_revoke_committed_while_the_send_waits_for_the_account_lock_stops_the_send(shop, monkeypatch):
    api, actor, get_db = shop
    cite_everything(monkeypatch)
    sent = recording_sends(monkeypatch)
    payload = reporting_flow(api, get_db, {"kind": "accounts", "channel_ids": [1, WHATSAPP]})
    actor[0] = "manager"
    key = api.post(WORKFLOWS, json=payload).json()["id"]
    run = api.post(f"{WORKFLOWS}/{key}/runs", json={"revision": 1}).json()
    assert run["status"] == "succeeded"
    response = revoke_while_waiting(get_db, lambda: api.post(f"{WORKFLOWS}/{key}/runs/{run['id']}/deliver"))
    assert response.status_code == 404
    assert sent == [], "a report that read an account revoked before the send checked it must not go out"
    with get_db() as db:
        assert db.scalar(select(Delivery.run_id)) is None


@pytest.mark.skipif(not os.getenv("CONVOHUB_TEST_DATABASE_URL"), reason="row locking needs PostgreSQL")
def test_a_revoke_committed_while_saving_waits_for_the_account_lock_refuses_the_save(shop):
    api, actor, get_db = shop
    actor[0] = "manager"
    payload = flow({"kind": "accounts", "channel_ids": [1, WHATSAPP]})
    assert revoke_while_waiting(get_db, lambda: api.post(WORKFLOWS, json=payload)).status_code == 404
    with get_db() as db:
        assert db.scalar(select(convoflow.Workflow.id)) is None


@pytest.mark.skipif(not os.getenv("CONVOHUB_TEST_DATABASE_URL"), reason="row locking needs PostgreSQL")
def test_a_send_waiting_for_a_lower_channel_holds_no_higher_one(shop, monkeypatch):
    """Channels are locked in one ascending pass over the owning channel and the read accounts. A send owned by LINE 8
    that waits for LINE 1 must not already hold 8, or a holder of 1 waiting for 8 would deadlock with it."""
    from concurrent.futures import ThreadPoolExecutor
    api, _, get_db = shop
    cite_everything(monkeypatch)
    sent = recording_sends(monkeypatch)
    with get_db() as db:
        db.add(HubChannel(id=8, name="Branch OA", kind="line"))
        db.flush()
        db.add(WorkspaceChannel(channel_id=8, workspace_id=WORKSPACE))
        db.add(HubLineAccount(channel_id=8, bot_id="U" + "8" * 32, credentials="fixture", enabled=True))
    payload = reporting_flow(api, get_db, {"kind": "accounts", "channel_ids": [1, WHATSAPP]}, channel=8)
    key = api.post(WORKFLOWS, json=payload).json()["id"]
    run = api.post(f"{WORKFLOWS}/{key}/runs", json={"revision": 1}).json()
    assert run["status"] == "succeeded"
    with ThreadPoolExecutor(1) as pool:
        with get_db() as db:
            db.scalar(select(HubChannel.id).where(HubChannel.id == 1).with_for_update())
            sending = pool.submit(api.post, f"{WORKFLOWS}/{key}/runs/{run['id']}/deliver")
            wait_for_lock_waiter(db)
            db.scalar(select(HubChannel.id).where(HubChannel.id == 8).with_for_update(nowait=True))
        assert sending.result(10).json() == {"status": "accepted", "attempts": 1}
    assert len(sent) == 1


def test_a_manager_cannot_create_a_workflow_owned_by_a_channel_they_do_not_manage(shop, monkeypatch):
    api, actor, get_db = shop
    sent = recording_sends(monkeypatch)
    with get_db() as db:
        db.add(HubChannel(id=8, name="Branch OA", kind="line"))
        db.flush()
        db.add(WorkspaceChannel(channel_id=8, workspace_id=WORKSPACE))
        db.flush()
        db.add(WorkspaceAccess(channel_id=8, user_id=3, role="viewer"))
    actor[0] = "manager"
    # WhatsApp is readable, so only the owning-channel check can refuse: a viewer of channel 8 does not manage it.
    refused = api.post(WORKFLOWS, json=flow({"kind": "accounts", "channel_ids": [WHATSAPP]}, channel=8))
    assert refused.status_code == 404, refused.text
    assert api.post(WORKFLOWS, json=flow({"kind": "accounts", "channel_ids": [WHATSAPP]})).status_code == 201
    with get_db() as db:
        assert db.scalars(select(convoflow.WorkspaceWorkflow.channel_id)).all() == [1]
    assert sent == []


def test_a_large_scheduled_dataset_counts_line_and_whatsapp_keys_from_frozen_pages(shop, monkeypatch):
    """Above TRACE_LIMIT the Dataset reads the frozen keys back per channel type. LINE keys are bare integers and
    must never be cast from a prefixed key, which PostgreSQL rejects."""
    api, _, get_db = shop
    monkeypatch.setattr(convoflow, "TRACE_LIMIT", 1)
    payload = flow({"kind": "accounts", "channel_ids": [1, WHATSAPP]}, extra=[DATASET],
                   edges=[{"source": "keyword", "target": "both"}])
    key = api.post(WORKFLOWS, json=payload).json()["id"]
    assert api.put(f"{WORKFLOWS}/{key}/schedule", json={"enabled": True, "local_time": "19:01", "revision": 1}).status_code == 200
    due = CLOCK + timedelta(minutes=1)
    convoflow_worker.enqueue_due(due)
    while (batch := convoflow_worker.claim(due)) is not None:
        convoflow_worker.process(batch)
    with get_db() as db:
        job = db.scalar(select(Job))
        assert job.status == "succeeded", (job.status, job.reason)
        run = db.get(convoflow.Run, job.run_id)
        (condition,) = run.logic
        # LINE 9 in room 12 and WhatsApp 4, 2, 1 in room 11: the slot is [due - 1 day, due), so 3 is out and 4 is in.
        assert run.matched_count == 4
    assert condition["branches"][0]["selected"] and condition["branches"][0]["room_count"] == 2


def test_each_citation_links_to_its_own_whatsapp_number(shop):
    api, _, get_db = shop
    with get_db() as db:
        add_number(db, 7, "WA Support", "PHONE_7")
        db.add(WhatsAppThread(id=71, channel_id=7, wa_id="15550007", display_name="New"))
        db.flush()
        db.add(wa_message(70, 71, CLOCK - timedelta(minutes=5), "ยกเลิกนัด เบอร์ใหม่", channel=7))
    created = api.post(WORKFLOWS, json=flow({"kind": "accounts", "channel_ids": [WHATSAPP, 7]}))
    assert created.status_code == 201, created.text
    run = api.post(f"{WORKFLOWS}/{created.json()['id']}/runs", json={"revision": 1}).json()
    hrefs = {item["id"]: item["href"] for item in run["messages"]}
    assert hrefs == {
        "whatsapp:70": "/admin/convohub?whatsapp_channel_id=7&thread_id=71&message_id=70",
        "whatsapp:2": "/admin/convohub?whatsapp_channel_id=5&thread_id=11&message_id=2",
        "whatsapp:1": "/admin/convohub?whatsapp_channel_id=5&thread_id=11&message_id=1",
        "whatsapp:3": "/admin/convohub?whatsapp_channel_id=5&thread_id=11&message_id=3",
    }


@pytest.mark.parametrize("account", [WHATSAPP, WEB])
def test_workspace_without_line_owns_flow_and_delegates_separately(shop, account, monkeypatch):
    cite_everything(monkeypatch)
    api, actor, get_db = shop
    with get_db() as db:
        db.delete(db.get(WorkspaceChannel, 1))
        if account == WEB:
            db.add(WorkspaceAccess(channel_id=WEB, user_id=3, role="manager"))
    payload = flow({"kind": "accounts", "channel_ids": [account]}, channel=None,
                   extra=SUMMARY, edges=SUMMARY_EDGES)
    created = api.post(WORKFLOWS, json=payload)
    assert created.status_code == 201, created.text
    assert created.json()["channel_id"] is None
    path = f"{WORKFLOWS}/{created.json()['id']}"
    run = api.post(path + "/runs", json={"revision": 1}).json()
    assert run["status"] == "succeeded" and run["channel"] == "Shop A"
    artifact = f"{path}/runs/{run['id']}/artifacts/md"
    assert api.get(artifact).status_code == 200
    assert api.get(path + "/artifacts").json()["items"][0]["run_id"] == run["id"]
    assert api.get(path + "/runs").json()[0]["id"] == run["id"]
    assert api.put(path + "/schedule", json={"enabled": True, "local_time": "19:01", "revision": 1}).is_success
    due = CLOCK + timedelta(minutes=1)
    convoflow_worker.enqueue_due(due)
    convoflow_worker.process(convoflow_worker.claim(due))
    assert api.get(path + "/schedule").json()["last"]["status"] == "succeeded"
    assert len(api.get(WORKFLOWS, params={"workspace_id": WORKSPACE}).json()) == 1
    actor[0] = "manager"
    assert api.get(WORKFLOWS, params={"workspace_id": WORKSPACE}).json() == []
    assert api.post(WORKFLOWS, json=payload).status_code == 404
    assert api.get(path + "/runs/latest").status_code == 404
    assert api.get(artifact).status_code == 404
    assert account in [a["id"] for a in api.get(URL + "/sources?workspace_id=11").json()]
    delegated = api.post(WORKFLOWS, json={**payload, "channel_id": account})
    assert delegated.status_code == 201, delegated.text
    delegated_path = f"{WORKFLOWS}/{delegated.json()['id']}"
    assert api.post(delegated_path + "/runs", json={"revision": 1}).json()["status"] == "succeeded"
    with get_db() as db:
        db.get(WorkspaceAccess, (account, 3)).role = "operator"
    assert api.get(delegated_path + "/runs").status_code == 404


def test_workspace_destinations_are_independent_from_channel_grants(shop, monkeypatch):
    api, actor, get_db = shop
    cite_everything(monkeypatch)
    payload = reporting_flow(api, get_db, {"kind": "accounts", "channel_ids": [WHATSAPP]})
    payload["channel_id"] = None
    path = f"{URL}/workspaces/{WORKSPACE}/destinations"
    integrations = f"{URL}/integrations?workspace_id={WORKSPACE}"
    assert api.get(integrations).json() == []
    assert api.post(WORKFLOWS, json=payload).status_code == 409
    assert api.put(path + "/9").status_code == 204
    assert api.get(integrations).json()[0]["id"] == 9
    assert api.get(path).json()[0]["granted"]
    assert api.get(integrations + f"&channel_id={WHATSAPP}").json() == []
    actor[0] = "manager"
    assert api.get(integrations).status_code == 404
    assert api.delete(path + "/9").status_code == 404
    actor[0] = "owner"
    created = api.post(WORKFLOWS, json=payload)
    assert created.status_code == 201, created.text
    runs = f"{WORKFLOWS}/{created.json()['id']}/runs"
    run = api.post(runs, json={"revision": 1}).json()
    assert run["status"] == "succeeded"
    assert api.delete(path + "/9").status_code == 204
    assert api.post(f"{runs}/{run['id']}/deliver").status_code == 409
    assert api.get(integrations + "&channel_id=1").json()[0]["id"] == 9


def scoped_run(api, condition, window=None, *, repeat=False):
    body = flow({"kind": "workspace", "membership": "include_new"},
                extra=[condition], edges=[{"source": "keyword", "target": "both"}])
    if window:
        body["definition"]["nodes"][2].update(window)
    saved = api.post(WORKFLOWS, json=body)
    assert saved.status_code == 201, saved.text
    path = f"{WORKFLOWS}/{saved.json()['id']}/runs"
    result = api.post(path, json={"revision": 1})
    assert result.status_code == 201, result.text
    if repeat:
        replay = api.post(path, json={"revision": 1})
        assert replay.status_code == 201
        for key in ("logic", "messages", "matched_count", "start_at", "end_at"):
            assert replay.json()[key] == result.json()[key]
    return result.json()


@pytest.mark.parametrize("scope,passed", [
    ("dataset", 5), ("conversation", 0), ("message", 0), ("channel", 0), ("customer", 0),
])
def test_t06_scope_never_combines_different_rooms_by_accident(shop, scope, passed):
    run = scoped_run(shop[0], {**DATASET, "scope": scope})
    condition, = run["logic"]
    assert condition["scope"] == scope
    yes, no = condition["branches"]
    assert len(yes["message_ids"]) == passed
    assert len(no["message_ids"]) == 5 - passed


def test_switch_matches_first_and_does_not_leak_sibling_messages(shop):
    condition = {**DATASET, "scope": "message", "conditions": {"operator": "switch", "rules": [
        {"kind": "compare", "field": "sender", "op": "eq", "value": "ai"},
        {"kind": "compare", "field": "message_type", "op": "eq", "value": "text"},
    ]}}
    run = scoped_run(shop[0], condition)
    first, second, other = run["logic"][0]["branches"]
    assert first["key"] == "case_1" and first["message_ids"] == ["whatsapp:2"]
    assert len(second["message_ids"]) == 4 and not other["selected"]


def test_messages_without_an_order_are_out_of_scope_never_false(shop):
    run = scoped_run(shop[0], {**DATASET, "scope": "order"})
    assert run["status"] == "succeeded"
    entry, = run["logic"]
    assert "coverage" not in entry
    assert all(not branch["selected"] for branch in entry["branches"])


def test_not_and_compares_filter_before_summary(shop, monkeypatch):
    cite_everything(monkeypatch)
    condition = {**DATASET, "scope": "message", "conditions": {"operator": "all", "rules": [
        {"kind": "compare", "field": "sender", "value": "ai", "negate": True},
        {"kind": "compare", "field": "status", "value": "received"},
        {"kind": "compare", "field": "date", "op": "ge", "value": "2026-11-26T17:30:00+07:00"},
        {"kind": "compare", "field": "count", "op": "gt", "value": "0"},
    ]}}
    api = shop[0]
    created = api.post(WORKFLOWS, json=flow({"kind": "workspace", "membership": "include_new"},
        extra=[condition, SUMMARY[0]], edges=[{"source": "keyword", "target": "both"},
                                             {"source": "both", "target": "summary", "branch": "true"}]))
    run = api.post(f"{WORKFLOWS}/{created.json()['id']}/runs", json={"revision": 1}).json()
    assert run["logic"][1]["summary"]["points"][0]["message_ids"] == ["whatsapp:1"]


def test_t06_yesterday_at_eight_bangkok_includes_start_only(shop, monkeypatch):
    api, _, factory = shop
    now = CLOCK.replace(hour=1)
    monkeypatch.setattr(convoflow, "now_utc", lambda: now)
    end = now - timedelta(hours=8)
    with factory() as db:
        db.add(message(21, 12, end - timedelta(days=1), "สั่งซื้อ 2 ชิ้น"))
        db.add(message(22, 12, end, "ยกเลิกนัด"))
        db.add(message(23, 12, end - timedelta(days=1, microseconds=1), "ยกเลิกนัด"))
    for scope in ("conversation", "dataset"):
        run = scoped_run(api, {**DATASET, "scope": scope}, {"period":"yesterday"}, repeat=True)
        assert [m["id"] for m in run["messages"]] == ["whatsapp:3", 21]
        assert run["logic"][0]["branches"][0]["selected"] == (scope == "dataset")
        assert run["end_at"].startswith("2026-11-25T17:00")


@pytest.mark.parametrize("period,instant,start,end", [
    ("yesterday", "2026-03-09T12", "2026-03-08T05", "2026-03-09T04"),
    ("yesterday", "2026-11-02T12", "2026-11-01T04", "2026-11-02T05"),
    ("rolling", "2026-11-02T12", "2026-11-01T12", "2026-11-02T12"),
    ("today", "2026-11-02T12", "2026-11-02T05", "2026-11-02T12"),
    ("last_week", "2026-11-02T12", "2026-10-26T04", "2026-11-02T05"),
    ("this_week", "2026-11-04T12", "2026-11-02T05", "2026-11-04T12"),
    ("last_month", "2026-01-02T12", "2025-12-01T05", "2026-01-01T05"),
    ("this_month", "2026-11-02T12", "2026-11-01T04", "2026-11-02T12"),
])
def test_business_windows_across_dst_and_year(period, instant, start, end):
    from datetime import datetime
    window = convoflow.Window(id="window", kind="window", x=0, y=0, timezone="America/New_York", period=period)
    assert window.bounds(datetime.fromisoformat(instant)) == (datetime.fromisoformat(start), datetime.fromisoformat(end))


def test_custom_preview_and_last_success(shop, monkeypatch):
    api, _, _ = shop
    body = flow({"kind": "workspace", "membership": "include_new"})
    window = body["definition"]["nodes"][2]
    window.update(period="custom", start="2026-11-26T00:00", end="2026-11-27T00:00")
    path = URL + "/windows/preview"
    assert api.post(path, json={"window":window}).json()["start"].startswith("2026-11-25T17:00")
    assert api.post(path, json={"window":{**window, "timezone":"Unknown/Zone"}}).status_code == 422
    for start in ("2026-03-08T02:30", "2026-11-01T01:30", "2026-11-28T00:00"):
        assert api.post(path, json={"window":{**window, "timezone":"America/New_York", "start":start}}).status_code == 422
    window.update(period="since_success", start=None, end=None)
    saved = api.post(WORKFLOWS, json=body).json()
    runs = f"{WORKFLOWS}/{saved['id']}/runs"
    first = api.post(runs, json={"revision":1}).json()
    assert first["matched_count"] == 5
    monkeypatch.setattr(convoflow, "now_utc", lambda: CLOCK + timedelta(hours=2))
    second = api.post(runs, json={"revision":1}).json()
    assert second["start_at"] == first["at"]
    assert [row["id"] for row in second["messages"]] == ["whatsapp:4"]


def test_schedule_preview_and_worker_agree_on_yesterday(shop):
    api, _, factory = shop
    body = flow({"kind":"workspace","membership":"include_new"}, extra=[{**DATASET,"scope":"conversation"}],
                edges=[{"source":"keyword","target":"both"}])
    window = body["definition"]["nodes"][2]
    window.update(period="yesterday")
    key = api.post(WORKFLOWS, json=body).json()["id"]
    schedule = {"enabled":True,"local_time":"08:00","revision":1}
    bounds = api.post(f"{URL}/windows/preview?workflow_id={key}", json={"window":window,"schedule":schedule}).json()
    assert api.put(f"{WORKFLOWS}/{key}/schedule", json=schedule).status_code == 200
    due = CLOCK + timedelta(hours=13)
    convoflow_worker.enqueue_due(due)
    while (batch := convoflow_worker.claim(due)) is not None:
        convoflow_worker.process(batch)
    with factory() as db:
        job = db.scalar(select(Job))
        assert job.status == "succeeded"
        info = convoflow.run_info(db, "owner", db.get(convoflow.Run, job.run_id))
        assert (info["start_at"], info["end_at"]) == (bounds["start"], bounds["end"])
        assert not info["logic"][0]["branches"][0]["selected"]
