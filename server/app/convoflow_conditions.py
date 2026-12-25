"""Evaluate only authorized message IDs. A missing identity never forms a shared bucket."""
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
import re
from operator import eq, ge, gt, le, lt

from pydantic import BaseModel, ConfigDict, Field, model_validator
from typing import Literal

from app.convoflow_sources import encode
from app.omnichannel_ledger import ADAPTERS, ScopedChannel

OPS = {"eq": eq, "gt": gt, "ge": ge, "lt": lt, "le": le}


class CompareRule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["compare"]
    field: Literal["sender", "status", "message_type", "date", "count", "order_amount", "order_quantity", "currency", "order_status"]
    op: Literal["eq", "gt", "ge", "lt", "le"] = "eq"
    value: str = Field(min_length=1, max_length=100)
    negate: bool = False

    @model_validator(mode="after")
    def validate_operand(self):
        if self.field == "date":
            if datetime.fromisoformat(self.value).tzinfo is None:
                raise ValueError("Include a UTC offset in the date")
        elif self.field in ("order_amount", "order_quantity"):
            if not re.fullmatch(r"-?[0-9]{1,20}(?:\.[0-9]{1,2})?", self.value):
                raise ValueError("Use a decimal order value")
        elif self.field == "count":
            if not self.value.isascii() or not self.value.isdecimal():
                raise ValueError("Use a nonnegative message count")
        elif self.op != "eq" or not self.value.strip():
            raise ValueError("Use equality for categorical fields")
        return self

    def evaluate(self, keys, facts):
        op = OPS[self.op]
        if self.field == "count":
            return op(len(keys), int(self.value))
        expected = Decimal(self.value) if self.field in ("order_amount","order_quantity") else self.value
        if self.field == "date":
            expected = datetime.fromisoformat(expected).astimezone(timezone.utc).replace(tzinfo=None)
        values = [facts.get(key, {}).get(self.field) for key in keys]
        if any(op(value, expected) for value in values if value is not None):
            return True
        return None if None in values else False


def event_facts(db, messages, page):
    """Reuse the ledger mapping without depending on an asynchronous ledger sync."""
    keyed = messages.keyed(page)
    for part in messages.parts:
        ids = keyed.get(part.channel_type)
        if not ids:
            continue
        scope = ScopedChannel(0, part.channel_id, part.channel_type, part.api_key_id, part.team_id)
        adapter = ADAPTERS[part.channel_type]
        mapper = adapter.mapper(scope)
        for row in db.execute(adapter.rows(scope).where(adapter.table.id.in_(ids))):
            event = mapper(row)
            account = (part.channel_type, part.channel_id)
            yield encode(part.channel_type, event.source_id), {
                "channel": account, "customer": (account, event.customer_ref) if event.customer_ref else None,
                "sender": event.sender_type, "status": event.delivery_status,
                "message_type": event.message_type, "date": event.occurred_at,
            }


def partition(node, rooms, hits, facts, outcomes):
    """Group by the selected unit, route each unit once, preserve room and evidence order."""
    units = defaultdict(list)
    missing = 0
    for room, (keys, _, _) in rooms.items():
        for key in keys:
            unit = {"dataset": "all", "conversation": room, "message": key}.get(
                node.scope, facts.get(key, {}).get(node.scope))
            if unit is None:
                # A message about no approved order is outside an order rule, not missing data.
                if node.scope != "order" or facts.get(key, {}).get("ambiguous_order"):
                    missing += 1
            else:
                units[unit].append(key)
    routed = defaultdict(set)
    if node.scope == "dataset" and not units:
        units["all"] = []
    for keys in units.values():
        terms = {term for key in keys for term in hits.get(key, ())}
        branch = decide(node, len(keys), terms, outcomes, lambda rule: rule.evaluate(keys, facts))
        if branch is None:
            missing += len(keys)
        else:
            routed[branch].update(keys)
    return routed, missing


def decide(node, count, terms, outcomes, compare):
    """Shared three-valued evaluation for in-memory and paged groups."""
    if node.conditions is None:
        return "true" if count >= node.minimum else "false"

    def test(rule):
        if rule.kind == "compare":
            result = OPS[rule.op](count, int(rule.value)) if rule.field == "count" else compare(rule)
        elif rule.kind == "keyword":
            result = (rule.term.casefold() in terms) == (rule.match == "contains")
        elif rule.kind == "count":
            result = count >= rule.minimum
        else:
            result = outcomes.get(rule.node_id) == rule.branch
        return None if result is None else result != rule.negate

    results = [test(rule) for rule in node.conditions.rules]
    if node.conditions.operator == "switch":
        return next((None if result is None else f"case_{i}"
                     for i, result in enumerate(results, 1) if result is not False), "default")
    if node.conditions.operator == "all":
        return "false" if False in results else None if None in results else "true"
    return "true" if True in results else None if None in results else "false"
