"""P6.4: sealed credentials, named recipients, review before sending, Workspace templates and formula safety."""
import asyncio
from concurrent.futures import ThreadPoolExecutor, wait
import csv
from datetime import timedelta
from io import BytesIO, StringIO
import json
import threading

from agents import RunContextWrapper
from openpyxl import load_workbook
import pytest
from sqlalchemy import select

from app import agent_config, convoflow, convoflow_worker, custom_api, database
from app.convoflow_action import WorkspaceDestination
from app.convoflow_artifacts import make_report, render_csv, render_xlsx, spreadsheet_text
from app.convoflow_schedule_types import Schedule
from app.orm_models import Tool, ToolSecret
from app.tool_secrets import SecretError, mask_address, mask_request, mask_text, protect, references, reveal
from app.tool_execution import credential_values, redact
from scripts.seal_tool_secrets import convert
from tests.test_convoflow import CLOCK, URL, WORKFLOWS, client  # noqa: F401
from tests.test_convoflow_action import integration
from tests.test_convoflow_delivery import fan_out, outbox, start, workspace  # noqa: F401
from tests.test_convoflow_sources import shop  # noqa: F401

TOKEN = "live-token-7431"


@pytest.fixture(autouse=True)
def key(monkeypatch):
    monkeypatch.setenv("JWT_SECRET_KEY", "test-only-key-" * 4)


def config(**extra):
    value = {**integration(), "auth_token": TOKEN, **extra}
    value["request"] = {"version": 1, "headers": [{"name": "X-API-Key", "value": "header-9912"}, {"name": "Prefer", "value": "minimal"}],
                        "query": [{"name": "apikey", "value": "query-5510"}],
                        "body": {"kind": "json", "value": {"report": "{{args.report}}", "count": "{{args.message_count}}",
                                                           "auth": {"client_secret": "body-3307", "token": "{{args.workflow_name}}"}}}}
    return value


SECRETS = (TOKEN, "header-9912", "query-5510", "body-3307")


def add_tool(db, value, key=60):
    tool = Tool(id=key, name=f"Tool {key}", type="custom_api", visibility="global", created_by_admin_id=1, config={})
    db.add(tool)
    db.flush()
    tool.config = protect(db, tool, value)
    db.flush()
    return tool


def test_saved_settings_hold_references_and_only_a_call_sees_the_credential(client):
    _, _, get_db = client
    original = config()
    with get_db() as db:
        tool = add_tool(db, original)
        saved = json.dumps(tool.config)
        assert not any(secret in saved for secret in SECRETS)
        assert not any(secret in row.sealed for row in db.scalars(select(ToolSecret)) for secret in SECRETS)
        assert len(references(tool.config)) == 4
        assert tool.config["request"]["headers"][1]["value"] == "minimal"
        assert tool.config["request"]["body"]["value"]["auth"]["token"] == "{{args.workflow_name}}"
        assert reveal(db, tool.config) == original
        custom_api.validate_custom_api_config(tool.config)


def test_editing_keeps_replaces_and_removes_credentials(client):
    _, _, get_db = client
    with get_db() as db:
        tool = add_tool(db, config())
        first = tool.config
        tool.config = protect(db, tool, {**first, "description": "renamed"})
        assert tool.config["auth_token"] == first["auth_token"]
        tool.config = protect(db, tool, {**tool.config, "auth_token": "rotated-1"})
        assert reveal(db, tool.config)["auth_token"] == "rotated-1"
        assert first["auth_token"] not in set(db.scalars(select(ToolSecret.ref)))
        tool.config = protect(db, tool, {**tool.config, "auth_token": ""})
        assert reveal(db, tool.config)["auth_token"] == "" and len(references(tool.config)) == 3


@pytest.mark.parametrize("endpoint", ["https://attacker.invalid/reports", "http://integration.invalid/reports",
                                      "https://integration.invalid:8443/reports"])
def test_a_stored_credential_cannot_follow_a_new_host(client, endpoint):
    _, _, get_db = client
    with get_db() as db:
        tool = add_tool(db, config())
        with pytest.raises(SecretError) as error:
            protect(db, tool, {**tool.config, "endpoint": endpoint})
        assert TOKEN not in str(error.value)
        protect(db, tool, {**tool.config, "endpoint": "https://integration.invalid:443/other"})


def test_another_tools_reference_is_refused(client):
    _, _, get_db = client
    with get_db() as db:
        victim = add_tool(db, config(), 60)
        thief = add_tool(db, {**integration(), "auth_token": ""}, 61)
        with pytest.raises(SecretError):
            protect(db, thief, {**thief.config, "auth_token": victim.config["auth_token"]})


def test_agents_call_with_the_real_credential_and_failures_do_not_leak_it(client, monkeypatch):
    _, _, get_db = client
    monkeypatch.setattr("app.db_config.get_db", get_db)
    with get_db() as db:
        saved = add_tool(db, config()).config
    seen = []

    class Reply:
        status_code = 200
        text = "{}"

        def raise_for_status(self):
            return None

        def json(self):
            return {"ok": True}

    monkeypatch.setattr(custom_api.requests, "request", lambda method, url, **kwargs: seen.append(kwargs) or Reply())
    custom_api.execute_custom_api_request(agent_config.resolve(saved), "q", {"report": "r", "message_count": 1, "workflow_name": "w"})
    assert seen[0]["headers"]["Authorization"] == f"Bearer {TOKEN}" and seen[0]["headers"]["X-API-Key"] == "header-9912"
    assert seen[0]["params"] == [("apikey", "query-5510")] and b"body-3307" in seen[0]["data"]
    monkeypatch.setenv("JWT_SECRET_KEY", "another-key-" * 4)
    with pytest.raises(SecretError):
        agent_config.resolve(saved)


def test_existing_tools_are_sealed_and_restored_without_losing_their_approval(client):
    _, _, get_db = client
    with get_db() as db:
        db.add(Tool(id=70, name="Old", type="custom_api", visibility="global", config=config()))
        db.add(Tool(id=71, name="Open", type="custom_api", visibility="global", config={"endpoint": "https://x.invalid"}))
    with get_db() as db:
        before = db.get(Tool, 70).updated_at
        assert convert(db) == 1 and convert(db, apply=True) == 1
    with get_db() as db:
        tool = db.get(Tool, 70)
        assert TOKEN not in json.dumps(tool.config) and tool.updated_at == before
        assert convert(db, apply=True) == 0
        assert convert(db, restore=True, apply=True) == 1
    with get_db() as db:
        assert db.get(Tool, 70).config == config() and db.scalar(select(ToolSecret)) is None


def test_delivery_sends_the_sealed_credential_and_blocks_when_it_is_unreadable(outbox, monkeypatch):
    api, get_db, calls, _, action = outbox
    received = []

    async def send(settings, arguments, key):
        received.append(settings["auth_token"])
        return "accepted"

    monkeypatch.setattr(convoflow, "send_report", send)
    with get_db() as db:
        assert convert(db, apply=True) == 4
    path, run = start(api, fan_out([action(21)]))
    assert api.post(f"{path}/runs/{run['id']}/deliver").json()["status"] == "accepted"
    assert received == ["fixture-only"]
    path, run = start(api, fan_out([action(21)]))
    monkeypatch.setenv("JWT_SECRET_KEY", "another-key-" * 4)
    assert api.post(f"{path}/runs/{run['id']}/deliver").status_code == 409
    assert received == ["fixture-only"]


def test_a_person_cannot_send_what_they_did_not_review(outbox):
    api, get_db, calls, outcomes, action = outbox
    path, run = start(api, fan_out([action(21), action(22)]))
    base = f"{path}/runs/{run['id']}"
    card = api.get(f"{base}/review?action_id=to21").json()
    assert (card["destination"], card["method"], card["address"], card["credential"]) == (
        "Destination 21", "POST", "https://integration.invalid/21", "token")
    assert "fixture-only" not in json.dumps(card)
    assert api.get(f"{base}/review").status_code == 422
    other = api.get(f"{base}/review?action_id=to22").json()["review"]
    assert api.post(base + "/deliver", json={"action_id": "to21", "review": None}).status_code == 422
    assert api.post(base + "/deliver", json={"action_id": "to21", "review": other}).status_code == 409
    assert calls == []
    outcomes[21] = ["retryable", "accepted"]
    body = {"action_id": "to21", "review": card["review"]}
    assert api.post(base + "/deliver", json=body).json()["status"] == "retryable"
    assert api.post(base + "/deliver", json={**body, "operation": "retry", "review": None}).status_code == 422
    assert api.post(base + "/deliver", json={**body, "operation": "retry"}).json()["status"] == "accepted"
    assert len(calls) == 2


def test_enabling_a_schedule_needs_a_current_review(workspace, monkeypatch):
    api, get_db, calls, _, body = workspace
    flow = body(21, 22)
    path = f"{WORKFLOWS}/{api.post(WORKFLOWS, json=flow).json()['id']}"
    review = api.get(path + "/delivery-review").json()
    assert [(card["action_id"], card["recipient"], card["payload"]["report"]) for card in review["actions"]] == [
        ("to21", "Sales team", "Alert"), ("to22", "Sales team", "Alert")]
    settings = {"enabled": True, "local_time": "19:01", "revision": 1, "deliver": True}
    assert api.put(path + "/schedule", json={**settings, "review": None}).status_code == 422
    with get_db() as db:
        db.get(WorkspaceDestination, (11, 1, 22)).recipient = "Someone else"
    assert api.put(path + "/schedule", json={**settings, "review": review["review"]}).status_code == 409
    with get_db() as db:
        assert db.scalar(select(Schedule)) is None
    assert api.put(path + "/schedule", json={**settings, "deliver": False, "review": None}).status_code == 200
    generation = api.get(path + "/schedule").json()["config"]["generation"]
    current = api.get(path + "/delivery-review").json()["review"]
    assert api.put(path + "/schedule", json={**settings, "generation": generation, "review": current}).status_code == 200


def test_approval_names_an_internal_recipient_and_the_current_settings(shop, outbox):
    api, get_db, _, _, _ = outbox
    with get_db() as db:
        db.get(Tool, 21).created_by_admin_id = 1
    listing = f"{URL}/workspaces/11/destinations"
    row = next(item for item in api.get(listing).json() if item["id"] == 21)
    assert not row["granted"] and row["card"]["sender"] == "owner" and row["card"]["address"] == "https://integration.invalid/21"
    good = {"recipient": "หัวหน้าฝ่ายขาย", "audience": "internal", "review": row["review"]}
    for bad in ({"recipient": "  "}, {"audience": "customer"}, {"audience": None}):
        assert api.put(f"{listing}/21", json={**good, **bad}).status_code == 422
    assert api.put(f"{listing}/21", json={**good, "review": "old"}).status_code == 409
    assert api.get(f"{URL}/integrations?workspace_id=11").json() == []
    assert api.put(f"{listing}/21", json=good).status_code == 204
    row = next(item for item in api.get(listing).json() if item["id"] == 21)
    assert row["current"] and (row["card"]["recipient"], row["card"]["approved_by"]) == ("หัวหน้าฝ่ายขาย", "owner")
    assert row["card"]["approved_at"].startswith("2026-11-26T12:00")
    with get_db() as db:
        db.get(Tool, 21).updated_at += timedelta(seconds=1)
    assert api.put(f"{listing}/21", json=good).status_code == 409


def test_an_approval_from_before_recipients_must_be_given_again(workspace):
    api, get_db, calls, _, body = workspace
    path, run = start(api, body(21, 22))
    with get_db() as db:
        db.get(WorkspaceDestination, (11, 1, 21)).recipient = ""
    assert api.post(f"{path}/runs/{run['id']}/deliver", json={"action_id": "to21"}).status_code == 409
    assert {row["id"] for row in api.get(f"{URL}/integrations?workspace_id=11&channel_id=1").json()} == {22}
    assert calls == []


@pytest.mark.parametrize("text,expected", [
    ("โทร 081-234-5678 ด่วน", "โทร ••• ด่วน"), ("+66 81 234 5678", "•••"), ("a.b+c@shop.co.th", "•••@shop.co.th"),
    ("U" + "a1" * 16, "•••"), ("https://x.invalid/a?token=1 ok", "https://x.invalid/a?••• ok"),
    ("2026-12-25 19:00 ยอด 1,250.00 (12 ข้อความ)", "2026-12-25 19:00 ยอด 1,250.00 (12 ข้อความ)"),
])
def test_review_hides_contact_details_but_keeps_dates_and_totals(text, expected):
    assert mask_text(text) == expected


def test_review_hides_webhook_paths_and_long_text():
    assert mask_address("https://hooks.invalid/services/T01/abcdefghijklmnopqrst?key=1") == "https://hooks.invalid/services/T01/•••?•••"
    assert len(mask_text("ก" * 5000)) == 601


def test_templates_belong_to_one_workspace_and_only_its_owner_shares_them(shop):
    api, actor, _ = shop
    path = f"{URL}/workspaces/11/report-templates"
    template = {"layout": "executive", "header": "ทีมขาย · {workflow}", "footer": "", "logo": True, "chart": False}
    saved = api.post(path, json={"name": "ผู้บริหาร", "template": template})
    assert saved.status_code == 200, saved.text
    assert api.get(path).json() == [{"id": saved.json()["id"], "name": "ผู้บริหาร", "template": template}]
    again = api.post(path, json={"name": " ผู้บริหาร ", "template": {**template, "logo": False}}).json()
    assert again["id"] == saved.json()["id"] and len(api.get(path).json()) == 1
    assert api.post(path, json={"name": "x", "template": {**template, "header": "{password}"}}).status_code == 422
    actor[0] = "manager"
    assert api.get(path).status_code == 404
    assert len(api.get(path + "?channel_id=1").json()) == 1
    assert api.post(path, json={"name": "mine", "template": template}).status_code == 404
    assert api.delete(f"{path}/{again['id']}").status_code == 404
    actor[0] = "other"
    assert api.get(path + "?channel_id=1").status_code == 404
    actor[0] = "owner"
    assert api.delete(f"{path}/{again['id']}").status_code == 204 and api.get(path).json() == []


@pytest.mark.parametrize("text", ["=1+1", " =1+1", "\u200d=1+1", "\u2060@SUM(A1)", "\u00ad-2+3", "\u202e+1", "＝1+1", "\t1", "\u00a0=1"])
def test_customer_text_never_becomes_a_formula(text):
    assert spreadsheet_text(text) == "'" + text
    report = make_report("=cmd()", CLOCK, "th", [{"text": text, "message_ids": [1]}])
    rows = list(csv.reader(StringIO(render_csv(report).decode("utf-8-sig"))))
    assert rows[-1][0].startswith("'")
    sheet = load_workbook(BytesIO(render_xlsx(report))).worksheets[0]
    cell = sheet.cell(sheet.max_row, 1)
    assert cell.data_type == "s" and cell.quotePrefix and sheet["A1"].quotePrefix


def test_ordinary_text_is_left_alone():
    for text in ("สั่งซื้อ 2 ชิ้น", "a=b", "ราคา -5", "", "'quoted"):
        assert spreadsheet_text(text) == text


@pytest.mark.parametrize("before,after", [
    ("https://good.invalid/x", "https://evil.invalid\\@good.invalid/x"), ("https://good.invalid/x", "https://a:b@good.invalid/x"),
    ("https://good.invalid/x", "https://good.invalid/\nx"), ("not a url", "https:///x"),
])
def test_an_address_clients_read_differently_never_keeps_a_credential(client, before, after):
    _, _, get_db = client
    legacy = {"type": "custom_api", "endpoint": before, "method": "POST", "auth_token": TOKEN}
    with get_db() as db:
        tool = add_tool(db, legacy)
        with pytest.raises(SecretError):
            protect(db, tool, {**tool.config, "endpoint": after})
        assert protect(db, tool, {**tool.config, "description": "same address"})["auth_token"] == tool.config["auth_token"]


def test_an_echoed_sealed_credential_is_still_redacted(client, monkeypatch):
    _, _, get_db = client
    monkeypatch.setattr("app.db_config.get_db", get_db)
    with get_db() as db:
        saved = add_tool(db, config()).config
    secrets = credential_values([{"tools": [{"config": json.dumps(saved)}]}])
    assert redact({"echo": f"Bearer {' '.join(SECRETS)}"}, secrets) == {"echo": "Bearer " + " ".join(["[REDACTED]"] * 4)}


def test_schedule_review_locks_destinations_in_the_shared_order(workspace, monkeypatch):
    api, _, _, _, body = workspace
    path = f"{WORKFLOWS}/{api.post(WORKFLOWS, json=body(22, 21)).json()['id']}"
    locked, real = [], convoflow.workspace_integration

    def record(db, workspace_id, channel_id, tool_id, expected):
        locked.append(tool_id)
        return real(db, workspace_id, channel_id, tool_id, expected)

    monkeypatch.setattr(convoflow, "workspace_integration", record)
    assert [card["action_id"] for card in api.get(path + "/delivery-review").json()["actions"]] == ["to22", "to21"]
    assert locked[:2] == [21, 22]


def test_a_schedule_stops_sending_to_a_recipient_nobody_reviewed(workspace):
    api, get_db, calls, _, body = workspace
    path = f"{WORKFLOWS}/{api.post(WORKFLOWS, json=body(21, 22)).json()['id']}"
    assert api.put(path + "/schedule", json={"enabled": True, "local_time": "19:01", "revision": 1, "deliver": True}).status_code == 200
    with get_db() as db:
        db.get(WorkspaceDestination, (11, 1, 21)).recipient = "External accounting"
    due = CLOCK + timedelta(minutes=1)
    convoflow_worker.enqueue_due(due)
    convoflow_worker.process(convoflow_worker.claim(due))
    assert len(calls) == 1 and calls[0][0] == 22
    with get_db() as db:
        assert {row.action_id: row.status for row in db.scalars(select(convoflow.Delivery))} == {"to21": "blocked", "to22": "accepted"}


def test_text_that_only_looks_like_a_reference_is_ordinary_text(client):
    _, _, get_db = client
    value = {**integration(), "auth_token": ""}
    value["request"]["body"]["value"]["text"] = "secret: {{args.report}}"
    with get_db() as db:
        tool = add_tool(db, value)
        assert tool.config == value and reveal(db, tool.config) == value


def test_two_edits_at_once_never_lose_the_stored_credential(client, monkeypatch):
    _, _, get_db = client
    monkeypatch.setattr(database, "get_db", get_db)
    with get_db() as db:
        first = add_tool(db, integration()).config
    entered, release, real = threading.Event(), threading.Event(), protect

    def slow(db, tool, value):
        if value.get("description") == "slow":
            entered.set()
            release.wait(2)
        return real(db, tool, value)

    monkeypatch.setattr(database, "protect", slow)
    # The first edit read the old credential. The second replaces it while the first is still saving.
    with ThreadPoolExecutor(2) as pool:
        kept = pool.submit(database.update_custom_tool, 60, "Tool 60", {**first, "description": "slow"})
        assert entered.wait(5)
        replaced = pool.submit(database.update_custom_tool, 60, "Tool 60", {**first, "auth_token": "rotated-2"})
        wait([replaced], timeout=1)
        release.set()
        assert kept.result() and replaced.result()
    with get_db() as db:
        assert reveal(db, db.get(Tool, 60).config)["auth_token"] == "rotated-2"


def test_review_hides_every_fixed_value_of_a_request():
    template = {"private_key": "pk-live-9", "pin": 4321, "text": "ยอด {{args.report}}", "rows": ["fixed", {"n": "{{args.message_count}}"}], "on": True}
    shown = mask_request(template, lambda value: custom_api._bind(value, "", {"report": "081-234-5678", "message_count": 3}))
    assert shown == {"private_key": "•••", "pin": "•••", "text": "ยอด •••", "rows": ["•••", {"n": 3}], "on": True}


@pytest.mark.parametrize("phone", ["081.234.5678", "(081) 234-5678", "081–234–5678", "+66 (0)81 234 5678", "02 - 123 - 4567", "66.81.234.5678"])
def test_review_hides_phone_numbers_in_common_forms(phone):
    assert mask_text(f"โทร {phone} ด่วน") == "โทร ••• ด่วน"


@pytest.mark.parametrize("text", ["(2026-12-25 19:00)", "25.12.2026 19:00", "25-12-2026 19:00", "1250.00 3400.50", "0.50 1250.00 300", "2026.12.25"])
def test_review_keeps_dates_and_amounts(text):
    assert mask_text(text) == text


def test_legacy_payload_keys_are_sealed_and_still_sent(client, monkeypatch):
    _, _, get_db = client
    monkeypatch.setattr("app.db_config.get_db", get_db)
    legacy = {"type": "custom_api", "endpoint": "https://legacy.invalid/s", "method": "POST", "payload_template": {"api_key": "legacy-77", "query": ""}}
    with get_db() as db:
        db.add(Tool(id=72, name="Legacy", type="custom_api", visibility="global", config=legacy))
    with get_db() as db:
        assert convert(db, apply=True) == 1
    with get_db() as db:
        saved = db.get(Tool, 72).config
    assert "legacy-77" not in json.dumps(saved)
    sent = []

    class Reply:
        def raise_for_status(self):
            return None

        def json(self):
            return {"ok": True}

    monkeypatch.setattr(agent_config.requests, "post", lambda url, **kwargs: sent.append(kwargs["json"]) or Reply())
    tool = agent_config.create_custom_api_tool("legacy", saved)
    asyncio.run(tool.on_invoke_tool(RunContextWrapper(None), '{"query": "hi"}'))
    assert sent == [{"api_key": "legacy-77", "query": "hi"}]
