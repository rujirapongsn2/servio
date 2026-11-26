from enum import Enum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints, Field, field_validator

from app.intent_contract import CONVERSATION_TOPICS, DECISION_MAX_CONTEXT_BYTES
from app.intent_decision import DecisionUnavailable, classify_conversation_topic

Topic = Enum("Topic", {topic.upper(): topic for topic in CONVERSATION_TOPICS}, type=str)
Destination = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]


class ChoicePreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=DECISION_MAX_CONTEXT_BYTES)]
    branches: dict[Topic, Destination] = Field(default_factory=dict, max_length=len(CONVERSATION_TOPICS))
    fallback: Destination
    on_error: Destination

    @field_validator("message")
    @classmethod
    def check_context_size(cls, value: str) -> str:
        try:
            size = len(f"user: {value}".encode("utf-8"))
        except UnicodeError:
            raise ValueError("Invalid message encoding") from None
        if size > DECISION_MAX_CONTEXT_BYTES:
            raise ValueError("Message exceeds Decision Maker context limit")
        return value


class ChoicePreviewResult(BaseModel):
    status: Literal["matched", "fallback", "error"]
    intent: Topic | None
    destination: Destination


async def preview_choice(request: ChoicePreviewRequest) -> ChoicePreviewResult:
    try:
        selected = await classify_conversation_topic(request.message)
    except DecisionUnavailable:
        return ChoicePreviewResult(status="error", intent=None, destination=request.on_error)

    intent = Topic(selected) if selected is not None else None
    if intent is not None and intent.value != "unknown" and intent in request.branches:
        return ChoicePreviewResult(status="matched", intent=intent, destination=request.branches[intent])
    return ChoicePreviewResult(status="fallback", intent=intent, destination=request.fallback)
