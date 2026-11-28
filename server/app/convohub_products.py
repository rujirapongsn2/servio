"""Store Web Chat product cards without persisting expiring image URLs."""

import time
from dataclasses import asdict

from pydantic import ValidationError

from app.knowledge_image_search import KnowledgeCarousel
from app.local_image_rag import _grant


def snapshot_carousel(presentation, references):
    cards = []
    for product in presentation["products"]:
        ref = references.get(product["id"])
        if ref is None or ref.asset != product["asset_id"]:
            return None
        card = {key: value for key, value in product.items() if key != "image_url"}
        cards.append({"product": card, "reference": asdict(ref)})
    return {**presentation, "products": cards}


def restore_carousel(snapshot, team_id):
    if not isinstance(snapshot, dict) or snapshot.get("type") != "knowledge_product_carousel":
        return None
    cards = snapshot.get("products")
    if not isinstance(cards, list) or not 1 <= len(cards) <= 5:
        return None
    try:
        # Keep image URLs stable between inbox polls.
        expires_at = int(time.time()) // 300 * 300 + 900
        products = []
        for card in cards:
            ref = card["reference"]
            product = card["product"]
            asset = ref["asset"]
            if asset != product["asset_id"]:
                return None
            token = _grant(ref["bundle"], ref["concept"], asset, ref["source"], team_id, expires_at=expires_at)
            products.append({**product, "image_url": f"/api/knowledge-images/{asset}?token={token}"})
        return KnowledgeCarousel.model_validate({**snapshot, "products": products}).model_dump(exclude_none=True)
    except (KeyError, TypeError, ValidationError):
        return None
