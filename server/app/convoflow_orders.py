"""Order accounting uses immutable approval timestamps and half-open UTC periods."""
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from typing import Literal

from fastapi import HTTPException
from pydantic import Field
from sqlalchemy import JSON, String, select, and_, or_, Index, ForeignKey, UniqueConstraint, cast, literal_column
from sqlalchemy.orm import Mapped, mapped_column, aliased

from app.convoflow_business import Base, BusinessVersion, Code, Strict

SALES = ("order_amount", "order_quantity", "order_count")


class Rules(Strict):
    skus: list[Code] = Field(default_factory=list, max_length=500)
    currencies: list[Literal["THB", "USD", "EUR"]] = Field(default_factory=lambda: ["THB","USD","EUR"], min_length=1)
    max_quantity: int = Field(default=1000000, ge=1, le=1000000)
    closed_until: str | None = None
    revision: int = Field(default=0, ge=0)

    def check(self, data):
        if data["intent"] in ("cancel", "complete"):
            return
        if data["currency"] not in self.currencies:
            raise HTTPException(422, "Currency outside workspace policy.")
        for item in data["items"]:
            if self.skus and item["sku"] not in self.skus:
                raise HTTPException(422, "SKU outside workspace policy.")
            if item["quantity"] > self.max_quantity or Decimal(item["unit_price"]) <= 0:
                raise HTTPException(422, "Quantity or unit price outside workspace policy.")


class Policy(Base):
    __tablename__ = "convoflow_order_policies"
    workspace_id: Mapped[int] = mapped_column(primary_key=True)
    revision: Mapped[int] = mapped_column(primary_key=True)
    actor_id: Mapped[int]
    at: Mapped[datetime]
    config: Mapped[dict] = mapped_column(JSON)


class ReviewItem(Base):
    """Indexed projection of a run proposal. The original trace never changes."""
    __tablename__ = "convoflow_review_items"
    __table_args__ = (
        UniqueConstraint("run_id", "node_id", "position"),
        Index("ix_review_page", "workspace_id", "id"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int]
    run_id: Mapped[int] = mapped_column(ForeignKey("convoflow_runs.id", ondelete="CASCADE"))
    node_id: Mapped[str] = mapped_column(String(64))
    position: Mapped[int]
    proposal: Mapped[dict] = mapped_column(JSON)
    started_at: Mapped[datetime | None]
    started_by: Mapped[int | None]
    finished_at: Mapped[datetime | None]


class Review(Base):
    __tablename__ = "convoflow_proposal_reviews"
    run_id: Mapped[int] = mapped_column(primary_key=True)
    node_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    position: Mapped[int] = mapped_column(primary_key=True)
    revision: Mapped[int] = mapped_column(primary_key=True)
    actor_id: Mapped[int]
    at: Mapped[datetime]
    action: Mapped[str] = mapped_column(String(24))
    reason: Mapped[str] = mapped_column(String(500))
    correction: Mapped[dict | None] = mapped_column(JSON)


def policy(db, workspace):
    latest = db.scalar(select(Policy).where(Policy.workspace_id == workspace).order_by(Policy.revision.desc()).limit(1))
    return Rules.model_validate(latest.config) if latest else Rules()


def reviews(db, run_id, node_id, position):
    return list(db.scalars(select(Review).where(Review.run_id == run_id, Review.node_id == node_id,
                                               Review.position == position).order_by(Review.revision.desc())))


def balance(data):
    if not data or data["intent"] not in {"confirm", "complete"}:
        return {}
    return {i["sku"]: (i["quantity"], Decimal(i["unit_price"]) * i["quantity"]) for i in data["items"]}


def adjustment(data, previous):
    before = balance(previous.data if previous else None)
    after = balance(data)
    lines = []
    for sku in sorted(before.keys() | after.keys()):
        q, amount = after.get(sku, (0, Decimal(0)))
        old_q, old_amount = before.get(sku, (0, Decimal(0)))
        if q != old_q or amount != old_amount:
            lines.append({"sku":sku, "quantity":q-old_q, "amount":format(amount-old_amount, ".2f")})
    return {"previous_version":previous.version if previous else None,
            "count":int(bool(after))-int(bool(before)), "lines":lines}


def ledger(db, workspace, parts, ranges):
    """Net postings per order. Reversals carry both original and correcting evidence."""
    from app.convoflow import Run, run_record
    prior_version = aliased(BusinessVersion)
    query = (select(BusinessVersion, prior_version, Run.sources, Run.channel_id, Run.thread_id, Run.id)
             .outerjoin(prior_version, and_(prior_version.record_id == BusinessVersion.record_id,
                                           prior_version.version == BusinessVersion.version - 1))
             .outerjoin(Run, and_(Run.id == BusinessVersion.run_id,
                                  BusinessVersion.evidence["account"].as_string().is_(None)))
             .where(BusinessVersion.workspace_id == workspace, BusinessVersion.task == "order",
                    or_(*(and_(BusinessVersion.at >= a, BusinessVersion.at < b) for a, b in ranges)))
             .order_by(BusinessVersion.record_id, BusinessVersion.version))
    allowed = {(part.channel_type, part.channel_id):part.rooms for part in parts}
    results = {}
    for row in db.execute(query.execution_options(yield_per=500)):
        version, prior = row[:2]
        proof = version.evidence
        account = tuple(proof.get("account", ()))
        if not account:
            # P4.2 approvals predate the explicit account snapshot.
            from app.convoflow_sources import decode
            if row.id is None:
                raise HTTPException(409, "Legacy order needs its original source.")
            kind, _ = decode(proof["evidence"][0])
            choices = [a for a in run_record(row)["accounts"] if a["channel_type"] == kind]
            if len(choices) != 1:
                raise HTTPException(409, "Legacy order requires account reconciliation.")
            account = (kind, choices[0]["channel_id"])
        if account not in allowed:
            continue
        if allowed[account] is not None:
            if "room" not in proof:
                raise HTTPException(409, "Legacy order requires room reconciliation.")
            if proof["room"] not in allowed[account]:
                continue
        change = version.data.get("adjustment") or adjustment(version.data, prior)
        if not change["lines"]:
            continue
        entry = results.setdefault(version.record_id, {
            "order":version.record_id, "channel":account, "currency":version.data["currency"],
            "order_count":0, "lines":defaultdict(lambda:[0, Decimal(0)]), "proof":set(), "versions":[]})
        entry.update(date=version.at, status=version.status, anchor=proof["evidence"][0])
        entry["versions"].append(version.version)
        entry["order_count"] += change["count"]
        for v in (prior, version):
            if v:
                entry["proof"].update(v.evidence.get("input_ids", v.evidence["evidence"]))
        for line in change["lines"]:
            values = entry["lines"][line["sku"]]
            values[0] += line["quantity"]
            values[1] += Decimal(line["amount"])
    for entry in results.values():
        entry["order_amount"] = sum(v[1] for v in entry["lines"].values())
        entry["order_quantity"] = sum(v[0] for v in entry["lines"].values())
    return results


def expand(sales, rooms, hits, facts):
    """Route orders instead of messages. One message can be the evidence of several orders."""
    members = defaultdict(list)
    for record, entry in sales.items():
        members[entry["anchor"]].append(record)
    rooms = {room: ([record for key in keys for record in members[key]], *rest)
             for room, (keys, *rest) in rooms.items()}
    terms = type(hits)(list(sales))
    terms.update({record: hits[entry["anchor"]] for record, entry in sales.items() if entry["anchor"] in hits})
    return rooms, terms, {record: {**facts[entry["anchor"]], **entry, "order_status":entry["status"]}
                          for record, entry in sales.items()}


def cite(trace, sales):
    """Save message keys only, so every later access check still covers the evidence."""
    for branch in (branch for entry in trace for branch in entry["branches"]):
        branch["message_count"] = len(branch["message_ids"])
        branch["message_ids"] = list(dict.fromkeys(sales[record]["anchor"] for record in branch["message_ids"]))


def report(node, ids, facts):
    groups = defaultdict(lambda: [Decimal(0), []])
    proof = set()
    versions = {}
    for key in ids:
        entry = facts[key]
        account = "%s:%s" % entry["channel"]
        proof.update(entry["proof"])
        versions[entry["order"]] = entry["versions"]
        for sku, (quantity, amount) in entry["lines"].items():
            label = account if node.group_by == "channel" else f"{account} · {sku}"
            group = groups[f'{label} · {entry["currency"]}']
            group[0] += {"order_amount":amount, "order_quantity":quantity, "order_count":entry["order_count"]}[node.field]
            if entry["anchor"] not in group[1][-1:]:
                group[1].append(entry["anchor"])
            if node.field == "order_count":
                break
    rows = [{"group":k, "value":format(v[0], ".2f") if node.field == "order_amount" else int(v[0])}
            for k,v in sorted(groups.items())]
    if node.sort != "group":
        rows.sort(key=lambda row:Decimal(row["value"]), reverse=node.sort == "desc")
    points = [{"text":f'{r["group"]} · {node.field} = {r["value"]}', "message_ids":groups[r["group"]][1][:5]}
              for r in rows]
    return {"status":"ready" if rows else "no_evidence", "limited":False, "rows":rows, "points":points,
            "input_ids":sorted(proof, key=str), "versions":versions, "metric":"sum", "field":node.field}, 0


def attach(db, workspace, facts, end):
    """Message-mode conditions group only messages linked to an approved order."""
    if not facts:
        return
    scope = (BusinessVersion.workspace_id == workspace, BusinessVersion.task == "order", BusinessVersion.at < end)
    query = select(BusinessVersion.record_id, BusinessVersion.evidence["evidence"]).where(*scope)
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy import any_, bindparam
        from sqlalchemy.dialects.postgresql import JSONB, ARRAY
        keys = cast(BusinessVersion.evidence.op("->")(literal_column("'evidence'")), JSONB)
        query = query.where(keys.bool_op("@>")(any_(bindparam("inputs", [[k] for k in facts], type_=ARRAY(JSONB)))))
    membership = defaultdict(set)
    for record_id, evidence in db.execute(query.execution_options(yield_per=500)):
        for key in evidence:
            if key in facts:
                membership[key].add(record_id)
    for key, ids in membership.items():
        if len(ids) > 1:
            facts[key]["ambiguous_order"] = True
    records = {next(iter(ids)) for ids in membership.values() if len(ids) == 1}
    if not records:
        return
    from sqlalchemy import func
    newest = (select(BusinessVersion.record_id, func.max(BusinessVersion.version).label("version"))
              .where(*scope, BusinessVersion.record_id.in_(records)).group_by(BusinessVersion.record_id).subquery())
    latest = {v.record_id:v for v in db.scalars(select(BusinessVersion).join(newest, and_(
        newest.c.record_id == BusinessVersion.record_id, newest.c.version == BusinessVersion.version)))}
    for key, ids in membership.items():
        if len(ids) != 1:
            continue
        row = latest[next(iter(ids))]
        if row.status not in ("confirmed", "completed"):
            continue
        facts[key].update(order=row.record_id, currency=row.data["currency"], order_status=row.status,
                          order_amount=Decimal(row.data["confirmed_total"]),
                          order_quantity=sum(i["quantity"] for i in row.data["items"]))
