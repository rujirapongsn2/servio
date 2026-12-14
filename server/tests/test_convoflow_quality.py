"""The benchmark measures simulated answers, with no database or model credentials."""
import asyncio
import json
from pathlib import Path
from typing import get_args

import pytest

from app import convoflow_business as biz
from scripts import evaluate_convoflow as quality


def test_known_confusion_matrix_and_field_denominators():
    def sample(gold, prediction):
        case = quality.Case(id="sample", lang="en", task="sentiment", messages=["fixture"],
                            expected={"sentiment":gold} if gold else None)
        return case, {"status":"valid" if prediction else "uncertain",
                      "data":{"sentiment":prediction} if prediction else None}

    stats = quality.score([sample("negative","negative"), sample("negative","positive"),
                           sample("positive",None), sample(None,"positive"), sample(None,None)])
    assert stats["overall"] == {"n":5,"tp":2,"fp":1,"fn":1,"tn":1,"precision":2/3,"recall":2/3,
                                "withheld":2,"withheld_rate":0.4}
    assert stats["fields"]["sentiment.sentiment"] == {"correct":1,"n":4,"accuracy":0.25}
    assert stats["classes"]["sentiment.negative"] == {"tp":1,"fp":0,"fn":1,"precision":1,"recall":0.5}
    empty = quality.score([sample(None,None)])["overall"]
    assert empty["precision"] is None and empty["recall"] is None


def test_order_fields_are_keyed_by_sku_and_decimal():
    order = {"reference":"R1","intent":"confirm","currency":"THB","items":[
        {"sku":"A","quantity":1,"unit_price":"10.00"},{"sku":"B","quantity":2,"unit_price":"1.10"}]}
    expected = quality.fields("order",order)
    order["items"].reverse()
    order["items"][1]["unit_price"] = "10"
    assert quality.fields("order",order) == expected
    order["items"][1]["quantity"] = 2
    assert quality.fields("order",order)["items.quantity"] != expected["items.quantity"]


def test_offline_report_is_reproducible_and_covers_all_tasks(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Fixture evaluation must not use the configured provider")
    monkeypatch.setattr(biz, "propose", forbidden)
    monkeypatch.setattr(biz, "client_options", forbidden)
    monkeypatch.setattr(biz, "enrichment_model", forbidden)
    result = asyncio.run(quality.evaluate())
    assert result == asyncio.run(quality.evaluate())
    assert set(result["tasks"]) == set(get_args(biz.Task))
    assert set(result["languages"]) == {"th","en","mixed"}
    assert result["overall"]["n"] == sum(result["statuses"].values())
    assert result["tasks"]["order"]["fp"] == result["tasks"]["feedback"]["fp"] == 0
    assert result["statuses"]["invalid"] >= 2 and result["statuses"]["unavailable"] > 0
    assert result["overall"]["fp"] and result["overall"]["fn"]
    assert result["classes"]["sentiment.negative"]["fn"]
    assert result["fields"]["order.items.quantity"]["accuracy"] < 1
    report = Path(__file__).resolve().parents[2]/"docs/operations/convoflow-quality-report.md"
    assert quality.markdown(result) == report.read_text(encoding="utf-8")


def test_fixture_alignment_fails_closed(tmp_path):
    gold = tmp_path/"convoflow_gold.jsonl"
    response = tmp_path/"convoflow_mock.jsonl"
    gold.write_text(json.dumps({"id":"a","lang":"en","messages":["test"],"task":"intent","expected":None}))
    response.write_text('{"id":"b","response":null}')
    with pytest.raises(ValueError,match="Mismatched"):
        asyncio.run(quality.evaluate(tmp_path))
    response.write_text('{"id":"a","response":null}\n{"id":"a","response":null}')
    with pytest.raises(ValueError,match="Duplicate"):
        asyncio.run(quality.evaluate(tmp_path))


@pytest.mark.parametrize("newest,quantity,price", [
    ("Confirm REF99 A 8 x 1000 THB", 8, "1000"),
    ("Confirm REF42 A 8 x 1000 THB", 1000, "8"),
    ("ยืนยัน REF42 A 8 ชิ้น ราคา 1000 บาท", 1000, "8"),
    ("Cancel REF42 then confirm REF42 A 8 x 1000 THB", 8, "1000"),
])
def test_unsafe_confirmations_are_not_supported(newest, quantity, price):
    from types import SimpleNamespace
    records = {1:SimpleNamespace(text=newest),2:SimpleNamespace(text="REF42 A 8 x 1000 THB")}
    order = biz.Order.model_validate({"intent":"confirm","reference":"REF42","currency":"THB",
                                       "items":[{"sku":"A","quantity":quantity,"unit_price":price}]})
    assert not biz.supported(order,[1,2],records,[2,1])
