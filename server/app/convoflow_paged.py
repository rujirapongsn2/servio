"""Exact condition-tree routing above the trace limit. Scratch storage contains no chat text."""
from contextlib import closing
from hashlib import sha256
import sqlite3

from app.convoflow_conditions import decide, event_facts

UNITS = {"dataset": "'all'", "message": "seq", "conversation": "room", "customer": "customer",
         "channel": "account", "order": "NULL"}


def paged_trace(db, messages, pages, root, children, terms, branches_for, limit):
    nodes = [root, *[node for node in children.values() if node.kind == "condition" and node != root]]
    comparisons = [r for n in nodes if n.conditions for r in n.conditions.rules
                   if r.kind == "compare" and r.field != "count"]
    indexes = {id(rule): len(terms) + i for i, rule in enumerate(comparisons)}
    need_events = comparisons or any(n.scope in ("customer", "channel") for n in nodes)
    preview, trace = [], []

    # An unnamed temporary database is deleted on close, including on claim loss.
    with closing(sqlite3.connect("")) as scratch:
        scratch.execute("PRAGMA temp_store=FILE")
        scratch.execute("CREATE TABLE evidence(seq INTEGER PRIMARY KEY, mid, room, account, customer, bits TEXT, path)")
        for ids, projections in pages:
            preview.extend(ids[:max(0, limit - len(preview))])
            facts = dict(event_facts(db, messages, ids)) if need_events else {}
            rows = []
            for key, (room, matches) in zip(ids, projections, strict=True):
                row = facts.get(key, {})
                customer = row.get("customer")
                if customer:
                    customer = sha256(repr(customer).encode()).digest()
                # max over 0=false, 1=missing and 2=true implements existential comparison.
                bits = ["0"] * len(terms)
                for i in matches:
                    bits[i] = "2"
                for rule in comparisons:
                    result = rule.evaluate([key], facts)
                    bits.append("1" if result is None else "2" if result else "0")
                rows.append((key, room, (row.get("channel") or (None, None))[1], customer, "".join(bits)))
            scratch.executemany("INSERT INTO evidence(mid,room,account,customer,bits,path) VALUES (?,?,?,?,?,0)", rows)

        scratch.execute("CREATE INDEX by_path ON evidence(path)")
        scratch.execute("CREATE TABLE choices(unit PRIMARY KEY, destination)")
        next_path = 0

        def visit(node, path, outcomes, active):
            nonlocal next_path
            destinations = {}
            for branch in branches_for(node):
                next_path += 1
                destinations[branch] = next_path
            count, rooms = scratch.execute(
                "SELECT count(*),count(distinct room) FROM evidence WHERE path=?", (path,)).fetchone()
            entry = {"node_id":node.id, "kind":"condition", "scope":node.scope, "input_count":rooms,
                     "condition_group":bool(node.conditions), "skipped":not active, "branches":[]}
            trace.append(entry)
            taken = None
            if active:
                rules = node.conditions.rules if node.conditions else []
                keywords = {r.term.casefold(): terms.index(r.term.casefold()) for r in rules if r.kind == "keyword"}
                checks = {id(r):indexes[id(r)] for r in rules if id(r) in indexes}
                positions = [*keywords.values(), *checks.values()]
                # Only internal column names and integer positions are interpolated.
                unit = UNITS[node.scope]
                columns = "".join(f",max(substr(bits,{i+1},1))" for i in positions)
                groups = scratch.execute(f"SELECT {unit},count(*){columns} FROM evidence WHERE path=? GROUP BY 1", (path,))
                scratch.execute("DELETE FROM choices")

                def decisions():
                    nonlocal taken
                    for key, size, *results in groups:
                        if key is None:
                            continue
                        matched = {word for word, flag in zip(keywords, results) if flag == "2"}
                        flags = dict(zip(checks, results[len(keywords):]))
                        choice = decide(node, size, matched, outcomes,
                                        lambda r: {"0":False, "1":None, "2":True}[flags[id(r)]])
                        if node.scope == "dataset":
                            taken = choice
                        if choice:
                            yield key, destinations[choice]

                scratch.executemany("INSERT INTO choices VALUES (?,?)", decisions())
                scratch.execute(f"UPDATE evidence SET path=(SELECT destination FROM choices WHERE unit={unit}) WHERE path=?",
                                (path,))
            assigned = 0
            for branch, dest in destinations.items():
                n, conversations = scratch.execute(
                    "SELECT count(*),count(distinct room) FROM evidence WHERE path=?", (dest,)).fetchone()
                assigned += n
                sample = [row[0] for row in scratch.execute(
                    "SELECT mid FROM evidence WHERE path=? ORDER BY seq LIMIT ?", (dest, limit))]
                entry["branches"].append({"key":branch, "selected":bool(n) or branch == taken,
                    "room_count":conversations, "message_count":n, "message_ids":sample})
            if assigned < count:
                entry["coverage"] = {"total":count, "incomplete":count-assigned,
                                     "reasons":{"missing_identity_or_field":count-assigned}}
            for branch in entry["branches"]:
                key = branch["key"]
                child = children.get((node.id, key))
                if child:
                    visit(child, destinations[key], {**outcomes, node.id:key}, branch["selected"])

        visit(root, 0, {}, True)
    return preview, trace
