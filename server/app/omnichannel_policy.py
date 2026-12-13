"""The check every outbound send passes first (PRD P2.3).

check() is pure: callers load the facts, and the decision lists every reason a send is refused plus the choices
that stay on the same channel. It never suggests another channel; switching channels is the customer's call.
"""
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from app.omnichannel import CAPABILITIES, ChannelType, MessageType

Consent = Literal["unknown", "opted_in", "opted_out"]
Sender = Literal["owner", "manager", "operator", "viewer", "ai"]
Reason = Literal[
    "no_permission", "opted_out", "unsupported_content", "session_closed", "window_closed",
    "template_unknown", "template_not_approved", "template_variables", "opt_in_required", "media_too_large",
]
Alternative = Literal["send_text", "send_template", "wait_for_customer", "record_opt_in", "ask_manager"]

SENDERS: frozenset[Sender] = frozenset({"owner", "manager", "operator", "ai"})


@dataclass(frozen=True)
class TemplateSpec:
    name: str
    language: str
    variables: int
    approved: bool


@dataclass(frozen=True)
class Outbound:
    kind: MessageType
    template: str | None = None
    language: str | None = None
    variables: tuple[str, ...] = ()
    size: int | None = None


@dataclass(frozen=True)
class SendFacts:
    sender: Sender | None
    consent: Consent
    now: datetime
    last_inbound_at: datetime | None = None
    session_open: bool = False
    templates: tuple[TemplateSpec, ...] = ()


@dataclass(frozen=True)
class Decision:
    reasons: tuple[Reason, ...] = ()
    alternatives: tuple[Alternative, ...] = field(default=())

    @property
    def allowed(self) -> bool:
        return not self.reasons


def refusal(decision: Decision) -> dict:
    return {"reasons": list(decision.reasons), "alternatives": list(decision.alternatives)}


def check(channel: ChannelType, message: Outbound, facts: SendFacts) -> Decision:
    caps = CAPABILITIES[channel]
    reasons: list[Reason] = []
    alternatives: list[Alternative] = []
    if facts.sender not in SENDERS:
        reasons.append("no_permission")
        alternatives.append("ask_manager")
    if facts.consent == "opted_out":
        reasons.append("opted_out")
    if message.kind not in caps.outbound:
        reasons.append("unsupported_content")
        if "text" in caps.outbound:
            alternatives.append("send_text")
    elif message.size is not None and message.size > caps.media_limits.get(message.kind, message.size):
        reasons.append("media_too_large")

    # A provider template is the only message a business may start; a free-form message answers the customer.
    provider_template = message.kind == "template" and caps.templates
    if provider_template:
        spec = next((spec for spec in facts.templates
                     if (spec.name, spec.language) == (message.template, message.language)), None)
        if spec is None:
            reasons.append("template_unknown")
        elif not spec.approved:
            reasons.append("template_not_approved")
        elif spec.variables != len(message.variables) or not all(value.strip() for value in message.variables):
            reasons.append("template_variables")
        if facts.consent == "unknown":
            reasons.append("opt_in_required")
            alternatives.append("record_opt_in")
    elif caps.session_window is not None:
        if facts.last_inbound_at is None or facts.now - facts.last_inbound_at >= caps.session_window:
            reasons.append("window_closed")
            alternatives.extend(["send_template", "wait_for_customer"] if caps.templates else ["wait_for_customer"])
    elif caps.requires_open_session and not facts.session_open:
        reasons.append("session_closed")
        alternatives.append("wait_for_customer")

    if "opted_out" in reasons:
        # Nothing on this channel can reach a customer who opted out, so no workaround is offered.
        alternatives = [choice for choice in alternatives if choice == "ask_manager"]
    return Decision(tuple(reasons), tuple(dict.fromkeys(alternatives)))
