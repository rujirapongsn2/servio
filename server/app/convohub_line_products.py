"""Render current-turn knowledge product cards as a LINE Flex Message."""
from dataclasses import dataclass
import logging
import os
import re
from urllib.parse import urlsplit
from uuid import uuid4

from app.carousel_marker import MARKER, strip_marker
from app.product_presentations import safe_product_url

logger = logging.getLogger(__name__)
_DISPLAY_CLAIM = re.compile(
    r"(?:(?:ผม|เรา|ระบบ)\s*)?(?:"
    r"(?:รูปภาพ|รูป|ภาพ)(?:สินค้า|ตัวเลือก|ประกอบ)?\s*(?:ได้)?(?:ถูก)?แสดง(?:อยู่ด้านล่าง|ด้านล่าง|ไว้แล้ว|ไว้|แล้ว)"
    r"|(?:ได้)?แสดง(?:รูปภาพ|รูป|ภาพ)(?:สินค้า|ตัวเลือก|ประกอบ)?\s*(?:ไว้แล้ว|ด้านล่าง|แล้ว)"
    r"|(?:ดู|เลื่อนดู)(?:รูปภาพ|รูป|ภาพ)(?:สินค้า|ตัวเลือก|ประกอบ)?\s*(?:ได้จากการ์ด|ด้านล่าง|ที่แสดง)"
    r")(?:ครับ|ค่ะ|นะครับ|นะคะ)?\s*[.!。]?"
    r"|\b(?:i\s+have\s+shown\s+(?:the\s+)?(?:product\s+)?(?:images?|photos?)"
    r"|(?:the\s+)?(?:product\s+)?(?:images?|photos?)\s+(?:are|have been)\s+shown(?:\s+below)?"
    r"|(?:see|browse)\s+(?:the\s+)?(?:product\s+)?(?:images?|photos?)\s+below)\b[.!]?",
    re.IGNORECASE,
)
_KNOWLEDGE_IMAGE = re.compile(r"/api/knowledge-images/[a-f0-9]{64}\?token=[A-Za-z0-9_.-]+")


@dataclass(frozen=True)
class LineAgentReply:
    text: str
    carousel: dict | None = None


def clean_line_answer(text: str) -> str:
    text, _ = strip_marker(text)
    text = _DISPLAY_CLAIM.sub("", text)
    return re.sub(r"[ \t]{2,}", " ", text).strip()[:2000]


def public_base_url() -> str:
    value = (os.getenv("CONVOHUB_PUBLIC_BASE_URL") or os.getenv("NEXT_PUBLIC_API_URL") or "").strip().rstrip("/")
    try:
        safe_product_url(value)
        parts = urlsplit(value)
        if not (parts.path or parts.query or parts.fragment):
            return value
    except ValueError:
        pass
    return ""


def line_carousel(presentations: dict, base_url: str) -> dict | None:
    if not base_url:
        return None
    bubbles = []
    seen = set()
    for presentation in presentations.values():
        if presentation.get("type") != "knowledge_product_carousel":
            continue
        for product in presentation["products"]:
            image = product["image_url"]
            if image in seen or not _KNOWLEDGE_IMAGE.fullmatch(image) or len(base_url + image) > 2000:
                continue
            seen.add(image)
            name = product["title"].strip()[:200]
            if not name:
                continue
            body = [{"type": "text", "text": name, "weight": "bold", "wrap": True}]
            if product.get("part_number"):
                body.append({"type": "text", "text": product["part_number"][:128],
                             "size": "sm", "color": "#555555", "wrap": True})
            bubbles.append({
                "type": "bubble",
                "hero": {"type": "image", "url": base_url + image, "size": "full",
                         "aspectRatio": "4:3", "aspectMode": "fit"},
                "body": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": body},
            })
            if len(bubbles) == 5:
                break
        if len(bubbles) == 5:
            break
    if not bubbles:
        return None
    return {"type": "flex", "altText": "รูปสินค้าที่เกี่ยวข้อง", "contents": {"type": "carousel", "contents": bubbles}}


async def agent_reply(team_id: int, context: list) -> LineAgentReply:
    from app.agent_config import get_runtime_starting_agent
    from app.agent_execution import execution_scope, run_agent, runtime_secrets
    from app.chat_presentations import MemoryTransport, present_result
    from app.tool_execution import redact
    from app.utils import WebsocketHelper

    agent = get_runtime_starting_agent(team_id)
    with execution_scope(agent):
        result = await run_agent(agent, context)
    text = redact(str(result.final_output or ""), runtime_secrets(agent) | runtime_secrets(result.last_agent))
    visible = clean_line_answer(text)
    base_url = public_base_url()
    if MARKER not in text or not base_url:
        return LineAgentReply(visible)
    try:
        presenter = WebsocketHelper(MemoryTransport(), context.copy(), agent, uuid4().hex,
                                    team_agent_id=team_id, channel_type="line", persist_analytics=False)
        presentations, _ = await present_result(presenter, result)
        carousel = line_carousel(presentations, base_url)
    except Exception:
        logger.warning("LINE product cards unavailable for Team Agent %s", team_id)
        carousel = None
    return LineAgentReply(visible, carousel)
