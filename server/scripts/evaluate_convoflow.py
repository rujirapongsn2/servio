"""Offline regression benchmark. Neither a network provider nor database access is needed."""
import argparse
import asyncio
import hashlib
import json
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

from pydantic import Field

from app import convoflow_business as biz

FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures"
LABELS = {"order":"intent", "sentiment":"sentiment", "lead":"qualification",
          "product":"intent", "intent":"value", "complaint":"severity"}


class Case(biz.Strict):
    id: biz.Code
    lang: Literal["th", "en", "mixed"]
    task: biz.Task
    messages: list[str] = Field(min_length=1)
    message_type: Literal["text", "image"] = "text"
    identified: bool = True
    expected: dict | None


class Mock(biz.Strict):
    id: biz.Code
    response: dict | str | None


def load(path, schema):
    records = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        item = schema.model_validate_json(line)
        if item.id in records:
            raise ValueError(f"Duplicate case {item.id}")
        records[item.id] = item
    if not records:
        raise ValueError("Empty dataset")
    return records


def fields(task, data):
    if data is None:
        return {}
    model = biz.SCHEMAS.get(task, biz.Finding).model_validate(data)
    result = model.model_dump(exclude_none=True)
    if task == "order":
        items = result.pop("items")
        # Compare every line by SKU, independent of the model's list ordering.
        for field in ("sku", "quantity", "unit_price"):
            if items:
                result["items."+field] = {i["sku"]:Decimal(i[field]) if field == "unit_price" else i[field]
                                         for i in items}
    return result


def ratio(n, d):
    return n/d if d else None


def detection(counts):
    tp, fp, fn = (counts[k] for k in ("tp","fp","fn"))
    n = sum(counts.values())
    return {"n":n, "tp":tp, "fp":fp, "fn":fn, "tn":counts["tn"],
            "precision":ratio(tp,tp+fp), "recall":ratio(tp,tp+fn),
            "withheld":n-tp-fp, "withheld_rate":ratio(n-tp-fp,n)}


def outcome(truth, found):
    return ("tp" if found else "fn") if truth else ("fp" if found else "tn")


def score(results):
    counts, langs, labels = defaultdict(Counter), defaultdict(Counter), defaultdict(list)
    statuses, accuracy, errors = Counter(), defaultdict(Counter), []
    for case, output in results:
        task = case.task
        expected = fields(task, case.expected)
        actual = fields(task, output["data"])
        valid = output["status"] == "valid"
        if valid != (output["data"] is not None):
            raise ValueError("Inconsistent extraction status")
        flag = outcome(case.expected is not None, valid)
        counts[task][flag] += 1
        langs[case.lang][flag] += 1
        statuses[output["status"]] += 1
        if task in LABELS:
            key = LABELS[task]
            labels[task].append((expected.get(key),actual.get(key)))
        wrong = []
        for name in sorted(expected.keys() | actual.keys()):
            correct = expected.get(name) == actual.get(name)
            accuracy[task+"."+name]["correct" if correct else "wrong"] += 1
            if not correct:
                wrong.append(name)
        if wrong or flag in ("fp","fn") or output["status"] in ("invalid","unavailable"):
            errors.append({"id":case.id, "status":output["status"], "error":flag if flag in ("fp","fn") else "field",
                           "fields":wrong})
    classes = {}
    for task, pairs in labels.items():
        for label in sorted({v for pair in pairs for v in pair if v is not None}):
            stats = detection(Counter(outcome(a == label,b == label) for a,b in pairs))
            classes[task+"."+label] = {k:stats[k] for k in ("tp","fp","fn","precision","recall")}
    return {"overall":detection(sum(counts.values(),Counter())), "statuses":dict(statuses),
            "tasks":{k:detection(v) for k,v in sorted(counts.items())},
            "languages":{k:detection(v) for k,v in sorted(langs.items())}, "classes":classes,
            "fields":{k:{"correct":v["correct"],"n":sum(v.values()),"accuracy":ratio(v["correct"],sum(v.values()))}
                      for k,v in sorted(accuracy.items())}, "errors":errors}


async def evaluate(folder=FIXTURES):
    gold = load(folder/"convoflow_gold.jsonl", Case)
    mocks = load(folder/"convoflow_mock.jsonl", Mock)
    if gold.keys() != mocks.keys():
        raise ValueError("Mismatched case IDs")
    results = []
    for key, case in gold.items():
        reply = mocks[key].response

        async def fake(*args):
            return json.dumps(reply, ensure_ascii=False) if isinstance(reply,dict) else reply

        rows = {i:SimpleNamespace(text=text) for i,text in enumerate(case.messages,1)}
        facts = {i:{"customer":"fixture" if case.identified else None,"message_type":case.message_type} for i in rows}
        node = SimpleNamespace(task=case.task,instruction="")
        output = await biz.extract(node,list(rows),facts,rows,12,provider=fake)
        results.append((case,output))
    return {"source":"synthetic-mock", "prompt_version":biz.PROMPT_VERSION,
            "schema_version":biz.SCHEMA_VERSION,
            "sha256":{f:hashlib.sha256((folder/f).read_bytes()).hexdigest()
                      for f in ("convoflow_gold.jsonl","convoflow_mock.jsonl")}, **score(results)}


def pct(value):
    return "—" if value is None else f"{value:.1%}"


def markdown(report):
    overall = report["overall"]
    lines = ["# P4.5 · ผลทดสอบ ConvoFlow ด้วยข้อมูลจำลอง", "",
             "ใช้ผลตอบจำลองที่จงใจใส่ข้อผิดพลาด ผ่านตัวตรวจข้อมูลจริงของ Extract ไม่ได้เรียกโมเดลจริง "
             "ตัวเลขใช้ทดสอบเครื่องมือวัดเท่านั้น ป้ายกำกับรอผู้รับผิดชอบยืนยัน", "",
             f"ชุดทดสอบ {overall['n']} กรณี · prompt {report['prompt_version']} · schema {report['schema_version']}",
             "", "## สถานะการตรวจ", ""]
    for status in ("valid","uncertain","invalid","unavailable"):
        lines.append(f"- {status} {report['statuses'].get(status,0)}")
    lines += ["", f"ต้องตรวจเพิ่ม {overall['withheld']}/{overall['n']} ({pct(overall['withheld_rate'])}) "
              "นับทุกผลที่ไม่ใช่ valid รวมกรณีที่ควรงดตอบ ไม่ใช่จำนวนงานค้างจริงใน Workspace "
              "ทุกรายการที่ต้องการลงยอดยังต้องผ่านคนอนุมัติ", "",
              "## การตรวจพบข้อมูล", "",
              "ผลบวกหมายถึงควรสกัดข้อมูลได้ เทียบกับผล valid โดยแยกความถูกต้องของค่าไปวัดรายฟิลด์ "
              "Precision = TP/(TP+FP) และ Recall = TP/(TP+FN) เครื่องหมาย — หมายถึงตัวหารเป็นศูนย์", "",
              "| กลุ่ม | N | TP | FP | FN | TN | Precision | Recall | ตรวจเพิ่ม |",
              "|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for k,v in {"ทั้งหมด":overall, **report["languages"], **report["tasks"]}.items():
        lines.append(f"| {k} | {v['n']} | {v['tp']} | {v['fp']} | {v['fn']} | {v['tn']} | "
                     f"{pct(v['precision'])} | {pct(v['recall'])} | {pct(v['withheld_rate'])} |")
    lines += ["", "## จำแนกประเภทเทียบกับกรณีอื่นในงานเดียวกัน", "",
              "| ประเภท | TP | FP | FN | Precision | Recall |","|---|---:|---:|---:|---:|---:|"]
    for k,v in report["classes"].items():
        lines.append(f"| {k} | {v['tp']} | {v['fp']} | {v['fn']} | {pct(v['precision'])} | {pct(v['recall'])} |")
    lines += ["","## ความถูกต้องรายฟิลด์", "",
              "นับทุกกรณีที่มีฟิลด์ในเฉลยหรือในผลจริง ค่าที่หายหรือเกินนับผิด เทียบรายการสินค้าทั้งชุดตาม SKU "
              "ราคาใช้ Decimal ข้อความเทียบตรงตัว", "",
              "| ฟิลด์ | ถูก/ทั้งหมด | Accuracy |","|---|---:|---:|"]
    for k,v in report["fields"].items():
        lines.append(f"| {k} | {v['correct']}/{v['n']} | {pct(v['accuracy'])} |")
    lines += ["","## รายการคลาดเคลื่อน", "", "| ID | ผล | ประเภท | ฟิลด์ |","|---|---|---|---|"]
    for e in report["errors"]:
        lines.append(f"| {e['id']} | {e['status']} | {e['error']} | {', '.join(e['fields'])} |")
    lines += ["","## ข้อมูลที่ใช้ทดสอบ", ""]
    for f,h in report["sha256"].items():
        lines.append(f"- [{f}](../../server/tests/fixtures/{f}) · SHA-256 `{h}`")
    return "\n".join(lines)+"\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    result = asyncio.run(evaluate())
    print(json.dumps(result, ensure_ascii=False, indent=2) if parser.parse_args().json else markdown(result), end="")
