"""Run a saved report against an administrator-configured Custom API."""
import asyncio
from datetime import datetime
import json
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException
from sqlalchemy import ForeignKey, String, or_, select
from sqlalchemy.orm import Mapped, mapped_column

from app.custom_api import _bind, api_result, validate_custom_api_config
from app.database import get_accessible_team_ids
from app.orm_models import Admin, Base, TeamToolAssignment, Tool
from app.tool_secrets import map_credentials, mask_address, mask_request

ARGUMENTS = frozenset({"report", "message_count", "workflow_name"})
ATTACHMENT_ARGUMENTS = frozenset({"attachment_name", "attachment_type", "attachment_base64"})
BODY_LIMIT = 65_536
# TCP and TLS each get this long, so both must fit inside the whole-request limit in send_report.
CONNECT_SECONDS = 4


class DestinationChanged(HTTPException):
    """One destination lost its approval. Other destinations of the same run are unaffected."""


class Approval:
    """Who receives reports at a destination, and who said so. A destination without a named recipient is not approved."""
    recipient: Mapped[str] = mapped_column(String(80), default="", server_default="")
    approved_by: Mapped[int | None]
    approved_at: Mapped[datetime | None]


class WorkspaceDestination(Approval, Base):
    __tablename__ = "convoflow_workspace_destinations"

    workspace_id: Mapped[int] = mapped_column(primary_key=True)
    channel_id: Mapped[int] = mapped_column(primary_key=True)
    tool_id: Mapped[int] = mapped_column(ForeignKey("tools.id", ondelete="CASCADE"), primary_key=True)
    tool_version: Mapped[str] = mapped_column(String(32))


class WorkspaceReportGrant(Approval, Base):
    """Workspace owner approval is independent of grants delegated to a channel."""
    __tablename__ = "convoflow_workspace_report_grants"

    workspace_id: Mapped[int] = mapped_column(primary_key=True)
    tool_id: Mapped[int] = mapped_column(ForeignKey("tools.id", ondelete="CASCADE"), primary_key=True)
    tool_version: Mapped[str] = mapped_column(String(32))


def workspace_integrations(workspace_id: int, channel_id: int | None):
    if channel_id is None:
        return select(Tool, WorkspaceReportGrant).join(
            WorkspaceReportGrant, WorkspaceReportGrant.tool_id == Tool.id,
        ).where(WorkspaceReportGrant.workspace_id == workspace_id)
    return select(Tool, WorkspaceDestination).join(
        WorkspaceDestination, WorkspaceDestination.tool_id == Tool.id,
    ).where(WorkspaceDestination.workspace_id == workspace_id, WorkspaceDestination.channel_id == channel_id)


def approved(tool: Tool, grant) -> bool:
    return bool(grant.recipient) and grant.tool_version == version(tool) and eligible(tool)


def workspace_integration(db, workspace_id: int, channel_id: int | None, tool_id: int, expected: str) -> Tool:
    row = db.execute(workspace_integrations(workspace_id, channel_id)
                     .where(Tool.id == tool_id).with_for_update(of=Tool)).one_or_none()
    if row is None or version(row[0]) != expected or not approved(*row):
        raise DestinationChanged(409, "Workspace report destination is unavailable or changed.")
    return row[0]


def version(tool: Tool) -> str:
    return tool.updated_at.isoformat()


def accepts_attachment(tool: Tool) -> bool:
    body = json.dumps(tool.config["request"]["body"]["value"])
    return any("{{args.%s}}" % name in body for name in ATTACHMENT_ARGUMENTS)


def eligible(tool: Tool) -> bool:
    config = tool.config or {}
    request = config.get("request")
    if tool.type != "custom_api" or not isinstance(request, dict):
        return False
    try:
        validate_custom_api_config(config)
        endpoint = urlsplit(config["endpoint"])
        if endpoint.scheme != "https" or config["method"] not in {"POST", "PUT", "PATCH"}:
            return False
        if any("{{" in row["value"] for key in ("headers", "query") for row in request[key]):
            return False
        if request["body"]["kind"] != "json" or not isinstance(request["body"]["value"], dict):
            return False
        serialized = json.dumps(request["body"]["value"])
        if "{{query}}" in serialized or "{{args.report}}" not in serialized:
            return False
        sample = _bind(request["body"]["value"], "", {key: "sample" if key == "report" else 1 for key in ARGUMENTS | ATTACHMENT_ARGUMENTS})
        return sample != request["body"]["value"]
    except (KeyError, ValueError, TypeError):
        return False


SAMPLE = {"workflow_name": "Workflow", "message_count": 1, "report": "…",
          "attachment_name": "convoflow-report.pdf", "attachment_type": "application/pdf"}


def credential_kind(config: dict) -> str:
    if config.get("auth_token"):
        return "token"
    found = []
    map_credentials(config, lambda value: found.append(value) or value)
    return "header" if found else "none"


def destination_card(db, tool: Tool, grant=None, arguments: dict | None = None) -> dict:
    """What a person checks before real sends: sender, recipient and the masked request. Holds no credential."""
    values = {**SAMPLE, **(arguments or {})}
    size = len(values.get("attachment_base64", "")) * 3 // 4
    values["attachment_base64"] = f"[{size} bytes]" if size else "[file]"
    people = [tool.created_by_admin_id, grant.approved_by if grant else None]
    names = dict(db.execute(select(Admin.id, Admin.username).where(Admin.id.in_([key for key in people if key]))).all())
    return {
        "destination": tool.name, "sender": names.get(people[0]), "credential": credential_kind(tool.config),
        "recipient": grant.recipient if grant else "", "approved_by": names.get(people[1]),
        "approved_at": grant.approved_at.isoformat() + "Z" if grant and grant.approved_at else None,
        "method": tool.config["method"], "address": mask_address(tool.config["endpoint"]),
        "payload": mask_request(tool.config["request"]["body"]["value"], lambda value: _bind(value, "", values)),
    }


def available_integrations(db, username: str):
    team_ids = get_accessible_team_ids(username, "admin")
    query = select(Tool).where(Tool.type == "custom_api")
    if team_ids is not None:
        if not team_ids:
            return []
        shared = select(TeamToolAssignment.tool_id).where(TeamToolAssignment.team_agent_id.in_(team_ids),
                                                          TeamToolAssignment.relationship == "shared_in")
        query = query.where(or_(Tool.visibility == "global", Tool.owner_team_agent_id.in_(team_ids), Tool.id.in_(shared)))
    return [tool for tool in db.scalars(query.order_by(Tool.name, Tool.id)) if eligible(tool)]


def action_integration(db, username: str, tool_id: int, expected: str) -> Tool:
    tool = next((item for item in available_integrations(db, username) if item.id == tool_id), None)
    if tool is None or version(tool) != expected:
        raise DestinationChanged(409, "Integration is unavailable or changed. Select it again before sending.")
    return tool


async def send_report(config: dict, arguments: dict, key: str, *, transport=None) -> str:
    request = config["request"]
    headers = {row["name"]: row["value"] for row in request["headers"]
               if row["name"].lower() != "idempotency-key"}
    token = config.get("auth_token")
    if token:
        headers["Authorization"] = token if token.lower().startswith("bearer ") else f"Bearer {token}"
    headers["Idempotency-Key"] = key
    params = [(row["name"], row["value"]) for row in request["query"]]
    body = _bind(request["body"]["value"], "", arguments)
    try:
        # The artifact renderer already caps the file, so only the rest of the body is limited here.
        attachment = arguments.get("attachment_base64", "")
        if len(json.dumps(body, ensure_ascii=False).encode("utf-8")) > BODY_LIMIT + len(attachment):
            return "rejected"
        seconds = 30 if attachment else 10
        async with asyncio.timeout(seconds):
            async with httpx.AsyncClient(transport=transport, trust_env=False, follow_redirects=False,
                                         timeout=httpx.Timeout(seconds, connect=CONNECT_SECONDS)) as client:
                async with client.stream(config["method"], config["endpoint"], headers=headers, params=params, json=body) as response:
                    if response.status_code == 429:
                        return "retryable"
                    if not 200 <= response.status_code < 300:
                        return "rejected" if 400 <= response.status_code < 500 and response.status_code != 408 else "unconfirmed"
                    if config.get("result_contract") is None:
                        return "accepted"
                    content = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(content) + len(chunk) > 32_768:
                            return "unconfirmed"
                        content.extend(chunk)
                    result = api_result(config, json.loads(content))
                    return "accepted" if result["status"] == "succeeded" else "rejected"
    except (httpx.ConnectError, httpx.ConnectTimeout):
        # No request left this host, so another attempt cannot duplicate one.
        return "retryable"
    except (httpx.HTTPError, TimeoutError, ValueError):
        return "unconfirmed"
