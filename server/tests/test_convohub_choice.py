from functools import partial
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from app import admin_routes, convohub_choice
from app.auth import get_current_user
from app.intent_contract import CONVERSATION_TOPICS, DECISION_PROFILE, TOPIC_DECISION_PROFILE
from app.intent_decision import classify_conversation_topic


@pytest.fixture
def preview_api(monkeypatch):
    app = FastAPI()
    app.include_router(admin_routes.router)
    app.dependency_overrides[get_current_user] = lambda: "editor"
    monkeypatch.setattr(admin_routes.database, "has_team_access",
                        lambda user, team, role: (user, team, role) == ("editor", 7, "admin"))
    monkeypatch.setenv("INTENT_DECISION_ENABLED", "true")
    monkeypatch.setenv("INTENT_DECISION_BASE_URL", "https://decision.invalid")
    monkeypatch.setenv("INTENT_DECISION_API_KEY", "test-decision-key")
    monkeypatch.setenv("INTENT_DECISION_MIN_CONFIDENCE", ".75")
    monkeypatch.setenv("INTENT_DECISION_MIN_PROBABILITY", ".85")
    monkeypatch.setenv("INTENT_DECISION_MIN_MARGIN", ".30")
    with TestClient(app) as client:
        yield client


def install_transport(monkeypatch, response):
    calls = []

    def respond(request):
        calls.append(request)
        return response

    monkeypatch.setattr(convohub_choice, "classify_conversation_topic", partial(
        classify_conversation_topic, transport=httpx.MockTransport(respond),
    ))
    return calls


def decision_result(topic, *, confidence=.95, profile=TOPIC_DECISION_PROFILE):
    return {
        "schema_version": 1,
        "profile": profile,
        "selected_key": topic,
        "confidence": confidence,
        "probabilities": {key: .96 if key == topic else .01 for key in CONVERSATION_TOPICS},
    }


def preview(client, message, branches, team=7):
    return client.post(f"/api/admin/team-agents/{team}/convohub/choice/preview", json={
        "message": message, "branches": branches, "fallback": "review", "on_error": "support",
    })


@pytest.mark.parametrize(("topic", "message"), [
    ("complaint", "แจ้งปัญหาไปหลายครั้งแล้วยังไม่มีใครติดต่อกลับ"),
    ("pricing", "รุ่นนี้ราคาเท่าไร"),
    ("service_request", "ขอนัดช่างมาตรวจเครื่อง"),
    ("general_inquiry", "วันเสาร์เปิดกี่โมง"),
])
def test_choice_routes_the_shared_decision_maker_result(preview_api, monkeypatch, topic, message):
    calls = install_transport(monkeypatch, httpx.Response(200, json=decision_result(topic)))
    response = preview(preview_api, message, {topic: "configured-destination"})
    assert response.status_code == 200
    assert response.json() == {"status": "matched", "intent": topic, "destination": "configured-destination"}
    request, = calls
    assert str(request.url) == "https://decision.invalid/v1/conversation-topic"
    assert request.headers["Authorization"] == "Bearer test-decision-key"
    assert json.loads(request.content) == {"schema_version": 1, "context": f"user: {message}"}


@pytest.mark.parametrize(("topic", "confidence", "expected"), [
    ("unknown", .95, "unknown"),
    ("pricing", .95, "pricing"),
    ("pricing", .2, None),
])
def test_unmapped_or_uncertain_intent_uses_fallback(preview_api, monkeypatch, topic, confidence, expected):
    install_transport(monkeypatch, httpx.Response(200, json=decision_result(topic, confidence=confidence)))
    assert preview(preview_api, "ทดสอบ", {}).json() == {
        "status": "fallback", "intent": expected, "destination": "review",
    }


@pytest.mark.parametrize("failure", [
    httpx.Response(404, json={"detail": "old endpoint"}),
    httpx.Response(503, json={"detail": "secret"}),
    httpx.Response(200, json=decision_result("pricing", profile=DECISION_PROFILE)),
])
def test_unavailable_or_incompatible_service_uses_error_branch(preview_api, monkeypatch, failure):
    install_transport(monkeypatch, failure)
    response = preview(preview_api, "ทดสอบ", {})
    assert response.json() == {"status": "error", "intent": None, "destination": "support"}
    assert "secret" not in response.text


def test_choice_rejects_other_team_and_invalid_input_before_model_call(preview_api, monkeypatch):
    calls = install_transport(monkeypatch, httpx.Response(200, json=decision_result("pricing")))
    assert preview(preview_api, "ทดสอบ", {}, team=8).status_code == 403
    assert preview(preview_api, "ทดสอบ", {"invalid": "destination"}).status_code == 422
    assert preview(preview_api, "ก" * 681, {}).status_code == 422
    assert not calls
