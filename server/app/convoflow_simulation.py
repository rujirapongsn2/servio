"""P6.1 delivery contracts. Only synthetic destinations, no network or business writes."""
from dataclasses import asdict, dataclass
from hashlib import sha256
from html import escape
import json
import os
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import ForeignKey, select
from sqlalchemy.orm import Mapped, mapped_column

from app.convoflow_artifacts import ArtifactFile, MAX_FILE_BYTES
from app.convoflow_schedule_types import AuditEvent
from app.orm_models import Base


class Target(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str = Field(pattern=r"^[a-z_]{1,32}$")
    version: str = Field(pattern=r"^[a-f0-9]{32}$")


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: Literal["simulate", "retry", "reconcile"]
    action_id: str | None = Field(default=None, max_length=64)


class Receipt(Base):
    __tablename__ = "convoflow_simulation_receipts"
    run_id: Mapped[int] = mapped_column(ForeignKey("convoflow_runs.id", ondelete="CASCADE"), primary_key=True)
    destination: Mapped[str] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(unique=True)
    status: Mapped[str]
    attempts: Mapped[int]
    payload_hash: Mapped[str]


@dataclass(frozen=True)
class Destination:
    provider: str
    mode: str
    sender: str
    recipient: str
    audience: str = "internal"
    attachment: str = ""
    cc: str = ""
    template: str = ""
    mapping: tuple = ()
    outcome: str = "accepted"
    # What the provider's own status report says later. Empty when it only acknowledges requests.
    reported: str = ""


# The server owns the whole allowlist, including addresses, rooms and mapping.
# These limits and outcomes are fixture policies, not live provider guarantees.
CAPABILITIES = {
    "line": {"text", "flex"}, "whatsapp": {"text", "template", "document"},
    "email": {"html"}, "web_chat": {"text"}, "http": {"json"},
    "task": {"create"}, "notification": {"create"}, "artifact": {"store"},
}
FIXTURES = {
    "line_text": Destination("line", "text", "demo-oa", "sales"),
    "line_flex": Destination("line", "flex", "demo-oa", "managers"),
    "wa_text": Destination("whatsapp", "text", "demo-number", "expired-window", "customer", outcome="restricted"),
    "wa_template": Destination("whatsapp", "template", "demo-number", "opted-in", "customer", template="report_th", reported="read"),
    "wa_document": Destination("whatsapp", "document", "demo-number", "sales", attachment="pdf", reported="delivered"),
    "email": Destination("email", "html", "reports.invalid", "sales@example.invalid",
                         cc="lead@example.invalid", outcome="retryable"),
    "email_xlsx": Destination("email", "html", "reports.invalid", "sales@example.invalid",
                              cc="lead@example.invalid", attachment="xlsx"),
    "web_chat": Destination("web_chat", "text", "demo-widget", "demo-room", "customer"),
    "webhook": Destination("http", "json", "demo-hook", "demo-crm", mapping=(
        ("summary", "report"), ("count", "message_count"), ("title", "workflow_name")), outcome="unconfirmed"),
    "task": Destination("task", "create", "demo-team", "sales"),
    "notification": Destination("notification", "create", "demo-team", "managers"),
    "artifact": Destination("artifact", "store", "demo-team", "reports", attachment="pdf"),
}


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def catalog(scope):
    if not scope or os.getenv("CONVOFLOW_SIMULATION_WORKSPACE") != str(scope.workspace_id):
        return {}
    return {name: dict(id=name, version=digest([scope.workspace_id, scope.channel_id, name, asdict(d)])[:32],
                       provider=d.provider, mode=d.mode, audience=d.audience, attachment=d.attachment,
                       sender=d.sender, recipient=d.recipient, cc=d.cc,
                       confirms="read" if d.provider == "whatsapp" else "accepted")
            for name, d in FIXTURES.items()}


def validate(scope, targets, formats):
    available = catalog(scope)
    if len({t.id for t in targets}) != len(targets):
        raise HTTPException(422, "Duplicate simulation destination.")
    for ref in targets:
        if available.get(ref.id, {}).get("version") != ref.version:
            raise HTTPException(409, "Simulation destination unavailable or changed.")
        d = FIXTURES[ref.id]
        if (d.mode not in CAPABILITIES.get(d.provider, set())
                or (d.provider == "web_chat" and d.recipient != "demo-room")
                or (d.mode == "template" and d.template != "report_th")
                or (d.provider == "http" and (not d.mapping or any(
                    src not in {"report", "message_count", "workflow_name"} for _, src in d.mapping)))):
            raise HTTPException(422, "Unsupported simulation capability.")
        if formats is not None and d.attachment and d.attachment not in formats:
            raise HTTPException(422, f"Connect matching Artifacts output ({d.attachment}).")


def payload(d, arguments, attachment):
    report = arguments["report"]
    data = {"from": d.sender, "to": d.recipient, "type": d.mode}
    if d.mode == "html":
        data.update(cc=[d.cc], subject=arguments["workflow_name"], html="<pre>"+escape(report)+"</pre>")
    elif d.mode == "flex":
        data.update(altText=arguments["workflow_name"], contents={"type": "bubble", "body": {
            "type": "box", "layout": "vertical", "contents": [{"type": "text", "text": report, "wrap": True}]}})
    elif d.mode == "template":
        data.update(template=d.template, parameters=[report])
    elif d.provider == "http":
        data["body"] = {key: arguments[source] for key, source in d.mapping}
    elif d.mode == "create":
        data.update(kind=d.provider, title=arguments["workflow_name"], description=report)
    elif d.mode == "text":
        data["text"] = report
    if d.attachment:
        if not attachment or len(attachment) > MAX_FILE_BYTES:
            raise HTTPException(409, "Attachment unavailable or too large.")
        data["file"] = {"format": d.attachment, "bytes": len(attachment), "digest": sha256(attachment).hexdigest()}
    return data


def history(db, run_id, targets):
    """Read only public receipt fields in the frozen target order, without replay."""
    rows = db.execute(select(Receipt.destination, Receipt.status, Receipt.attempts)
                      .where(Receipt.run_id == run_id))
    results = {dest: dict(id=dest, status=status, attempts=count) for dest, status, count in rows}
    return [results[t["id"]] for t in targets if t["id"] in results]


def simulate(db, run, action, arguments, actor_id, now, operation):
    """Caller holds the run lock. Replays return receipts without advancing attempts."""
    results = []
    for ref in action.simulation:
        d = FIXTURES[ref.id]
        file = db.get(ArtifactFile, (run.id, d.attachment)) if d.attachment else None
        body = payload(d, arguments, file.content if file else None)
        fingerprint = digest(body)
        receipt = db.get(Receipt, (run.id, ref.id))
        changed = False
        if not receipt:
            if operation != "simulate":
                raise HTTPException(409, "Simulate first.")
            key = digest([run.id, run.revision, action.id, ref.id, ref.version])
            receipt = Receipt(run_id=run.id, destination=ref.id, key=key, payload_hash=fingerprint,
                              status=d.outcome, attempts=int(d.outcome != "restricted"))
            db.add(receipt)
            changed = True
        elif receipt.payload_hash != fingerprint:
            raise HTTPException(409, "Simulation input changed.")
        elif operation == "retry" and receipt.status == "retryable":
            receipt.attempts += 1
            receipt.status = "accepted"
            changed = True
        elif operation == "reconcile" and receipt.status == "unconfirmed":
            # Fixture API accepted the original key before timing out. Lookup only.
            receipt.status = "accepted"
            changed = True
        elif operation == "reconcile" and receipt.status == "accepted" and d.reported:
            receipt.status = d.reported
            changed = True
        if changed:
            db.add(AuditEvent(workflow_id=run.workflow_id, revision=run.revision, actor_id=actor_id,
                stage="simulation", node_id=action.id, run_id=run.id, at=now, status=receipt.status, reason=ref.id))
        results.append(dict(id=ref.id, status=receipt.status, attempts=receipt.attempts, key=receipt.key,
                            fields=sorted(body), attachment=d.attachment))
    return {"simulated": True, "results": results}
