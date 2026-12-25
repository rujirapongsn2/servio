"""Typed aggregations over the evidence retained by an upstream branch."""
from collections import defaultdict
from datetime import timezone
from decimal import Decimal
from zoneinfo import ZoneInfo


def table_report(node, ids, facts):
    grouped = defaultdict(list)
    missing = 0
    seen = set()
    for key in ids:
        row = facts.get(key, {})
        if any(row.get(field) in (None, "") for field in (*node.required, node.group_by, node.field)):
            missing += 1
            continue
        group = row[node.group_by]
        if node.group_by == "channel":
            group = f"{group[0]}:{group[1]}"
        if node.group_by == "date":
            group = group.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(node.timezone)).date().isoformat()
        if node.transform == "upper":
            group = str(group).upper()
        elif node.transform == "lower":
            group = str(group).lower()
        group = node.labels.get(str(group), str(group))
        if node.deduplicate != "none":
            identity = row.get(node.deduplicate)
            if identity is None:
                missing += 1
                continue
            if (group, identity) in seen:
                continue
            seen.add((group, identity))
        grouped[group].append((key, row[node.field]))
    rows = []
    for group, entries in sorted(grouped.items()):
        values = [value for _, value in entries]
        if node.metric == "count":
            value = len(values)
        elif node.metric == "distinct":
            value = len(set(values))
        elif node.metric == "average":
            value = float(Decimal(sum(values)) / len(values))
        else:
            value = {"sum":sum, "min":min, "max":max}[node.metric](values)
        rows.append({"group":group, "value":value})
    if node.sort != "group":
        rows.sort(key=lambda r: r["value"], reverse=node.sort == "desc")
    points = [{"text": f"{row['group']} · {node.metric}({node.field}) = {row['value']}",
               "message_ids":[key for key, _ in grouped[row["group"]][:5]]} for row in rows]
    # Group-local deduplication is not additive across dates or channels.
    totals = {}
    if node.deduplicate != "none":
        totals["deduplicate"] = node.deduplicate
        if node.metric == "count":
            totals["period_unique"] = len({identity for _, identity in seen})
    return {**totals, "status":"ready" if rows else "no_evidence", "limited":bool(missing),
            "points":points, "input_ids":ids, "rows":rows, "metric":node.metric, "field":node.field}, missing
