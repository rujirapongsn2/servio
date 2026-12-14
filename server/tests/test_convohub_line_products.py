import asyncio
from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app import agent_config, agent_execution, knowledge_image_search, product_catalog_labels
from app.convohub_line_products import agent_reply, clean_line_answer, line_carousel, public_base_url
from app.convohub_line_transport import deliver
from app import utils
from app.knowledge_image_presentations import KnowledgeImages

ASSET = "a" * 64
BASE = "https://servio.example.com"
ANSWER = "มีตู้เสื้อผ้าครับ ภาพตัวเลือกแสดงไว้แล้วครับ ส่วนราคาไม่มีระบุ [[carousel]]"


@pytest.mark.parametrize("has_images", [True, False])
def test_same_turn_knowledge_tools_drive_line_reply(monkeypatch, has_images):
    agent = SimpleNamespace(name="furniture shop", tools=[SimpleNamespace(
        name="search_knowledge", _servio_knowledge_bundle_id=15,
    )])
    ref = {"asset_id": ASSET, "bundle_id": 15, "concept_id": "wardrobe",
           "source_hash": "b" * 64, "title": "ตู้เสื้อผ้า", "source_label": "แค็ตตาล็อก"}
    run_items = [
        {"type": "function_call", "name": "search_knowledge", "call_id": "call_a", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "call_a",
         "output": {"type": "knowledge_image_refs", "version": 1, "response": "พบสินค้า", "images": [ref]}},
        {"type": "message", "id": "reply", "role": "assistant",
         "content": [{"type": "output_text", "text": ANSWER}]},
    ]
    ctx = [{"role": "user", "content": "มีตู้เสื้อผ้าไหม"}]
    result = SimpleNamespace(final_output=ANSWER, last_agent=agent,
                             new_items=[SimpleNamespace(agent=agent, to_input_item=lambda item=item: deepcopy(item))
                                        for item in run_items],
                             to_input_list=lambda: deepcopy(ctx + run_items))
    monkeypatch.setenv("CONVOHUB_PUBLIC_BASE_URL", BASE)
    monkeypatch.setattr(agent_config, "get_runtime_starting_agent", lambda team_id: agent)
    monkeypatch.setattr(agent_execution, "execution_scope", lambda value: nullcontext())
    monkeypatch.setattr(agent_execution, "run_agent", AsyncMock(return_value=result))
    monkeypatch.setattr(agent_execution, "runtime_secrets", lambda value: set())
    image = {"asset_id": ASSET, "title": "ตู้เสื้อผ้า", "source_label": "แค็ตตาล็อก",
             "image_url": f"/api/knowledge-images/{ASSET}?token=fixture.signed"}
    monkeypatch.setattr(utils, "hydrate_knowledge_images", lambda output, team, bundle:
                        KnowledgeImages(type="knowledge_images", version=1, response="พบสินค้า", images=[image])
                        if has_images and team == 7 and bundle == 15 else None)
    monkeypatch.setattr(product_catalog_labels, "catalog_labels", lambda assets, team:
                        {ASSET: {"title": "ตู้เสื้อผ้า 3 บาน", "part_number": "WD-3"}})
    # Exercise real product deduplication with no bundle metadata and the fixture catalog fallback.
    engine = create_engine("sqlite://")
    try:
        for table in (knowledge_image_search.OKFBundle, knowledge_image_search.OKFConceptIndex):
            table.__table__.create(engine)
        monkeypatch.setattr(knowledge_image_search, "get_db", lambda: Session(engine))
        response = asyncio.run(agent_reply(7, ctx))
    finally:
        engine.dispose()
    assert response.text == "มีตู้เสื้อผ้าครับ ส่วนราคาไม่มีระบุ"
    if has_images:
        assert response.carousel["type"] == "flex"
        bubble, = response.carousel["contents"]["contents"]
        assert bubble["hero"]["url"] == BASE + image["image_url"]
        assert [part["text"] for part in bubble["body"]["contents"]] == ["ตู้เสื้อผ้า 3 บาน", "WD-3"]
    else:
        assert response.carousel is None


def test_text_fallback_and_image_origin(monkeypatch):
    assert clean_line_answer("มีสินค้า ภาพสินค้าแสดงด้านล่างครับ [[carousel]]") == "มีสินค้า"
    assert clean_line_answer("Available. Product images are shown below. [[carousel]]") == "Available."
    assert clean_line_answer("ไม่มีรูปภาพประกอบครับ") == "ไม่มีรูปภาพประกอบครับ"
    monkeypatch.setenv("CONVOHUB_PUBLIC_BASE_URL", "https://localhost:18443")
    assert public_base_url() == ""
    assert line_carousel({"turn": {"type": "knowledge_product_carousel", "products": [
        {"title": "test", "image_url": "//untrusted.example/image.png"},
    ]}}, BASE) is None


@pytest.mark.parametrize("first_status, count, expected", [(200, 1, "accepted"), (400, 2, "accepted"),
                                                          (500, 1, "unconfirmed")])
def test_line_reply_sends_flex_and_falls_back_only_on_definitive_rejection(first_status, count, expected):
    import json
    requests = []
    flex = {"type": "flex", "altText": "สินค้า", "contents": {"type": "carousel", "contents": []}}

    def provider(request):
        requests.append(json.loads(request.content))
        return httpx.Response(first_status if len(requests) == 1 else 200)

    response = asyncio.run(deliver("fixture", "มีตู้เสื้อผ้าครับ", reply_token="fixture", flex=flex,
                                   transport=httpx.MockTransport(provider)))
    assert response == expected
    assert len(requests) == count
    assert requests[0]["messages"][-1] == flex
    if count > 1:
        assert requests[1] == {"replyToken": "fixture", "messages": [{"type": "text", "text": "มีตู้เสื้อผ้าครับ"}]}
