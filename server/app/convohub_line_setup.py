"""Team admins configure and diagnose the LINE pilot without reading back secrets."""
import asyncio
import os
from typing import Annotated
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError
from sqlalchemy import inspect, select

from app.auth import get_current_user
from app.convohub_line import configured_bot_id, pilot_enabled
from app.convohub_line_models import LineBase
from app.database import has_team_access
from app.db_config import get_db
from app.orm_models import ChannelConfig, TeamAgent

router = APIRouter(prefix="/team-agents/{team_id}/convohub/line-setup", tags=["convohub"])
CREDENTIALS = ("channel_secret", "channel_access_token")
OBSERVATIONS = ("convohub_last_webhook_at", "convohub_last_message_at")


class SetupInput(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
    channel_id: Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[0-9]{1,32}$")]
    bot_user_id: Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^(U[0-9a-fA-F]{32})?$")]
    active: bool
    channel_secret: Annotated[str, StringConstraints(strip_whitespace=True, max_length=1024)] = ""
    channel_access_token: Annotated[str, StringConstraints(strip_whitespace=True, max_length=4096)] = ""


def require_admin(team_id: int, user: str = Depends(get_current_user)):
    if not has_team_access(user, team_id, "admin"):
        raise HTTPException(403, "Team admin permission required")
    return user


def team_channel(db, team_id: int, *, lock: bool = False):
    query = select(TeamAgent).where(TeamAgent.id == team_id)
    team = db.scalar(query.with_for_update() if lock else query)
    if team is None:
        raise HTTPException(404, "Team not found")
    query = select(ChannelConfig).where(ChannelConfig.team_agent_id == team_id, ChannelConfig.type == "line")
    channel = db.scalar(query.with_for_update() if lock else query)
    return team, channel


def schema_ready(db):
    schema = inspect(db.connection())
    return all(schema.has_table(name) for name in LineBase.metadata.tables)


def setup_state(db, team, channel):
    config = (channel.config or {}) if channel else {}
    return {
        "name": channel.name if channel else "LINE Official Account",
        "channel_id": config.get("channel_id") or "",
        "bot_user_id": configured_bot_id(config) if pilot_enabled(team.id) else config.get("bot_user_id") or "",
        "secret_saved": bool(config.get("channel_secret")),
        "token_saved": bool(config.get("channel_access_token")),
        "active": bool(channel and channel.is_active),
        "pilot_enabled": pilot_enabled(team.id),
        "schema_ready": pilot_enabled(team.id) and schema_ready(db),
        "team_active": team.status == "active",
        "s3_configured": bool(os.getenv("CONVOHUB_S3_BUCKET", "").strip()),
        "webhook_path": f"/api/public/teams/{quote(team.slug, safe='')}/channels/line/webhook",
        "last_webhook_at": config.get(OBSERVATIONS[0]),
        "last_message_at": config.get(OBSERVATIONS[1]),
    }


@router.get("")
def get_setup(team_id: int, response: Response, user: str = Depends(require_admin)):
    response.headers["Cache-Control"] = "no-store"
    with get_db() as db:
        return setup_state(db, *team_channel(db, team_id))


async def parse_setup_input(request: Request) -> SetupInput:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 16384:
            raise HTTPException(413, "LINE configuration is too large")
        body.extend(chunk)
    try:
        return SetupInput.model_validate_json(body)
    except ValidationError:
        raise HTTPException(422, "Check the Channel ID, Bot User ID, and credential format") from None


@router.put("")
def save_setup(team_id: int, response: Response, user: str = Depends(require_admin),
               action: SetupInput = Depends(parse_setup_input)):
    response.headers["Cache-Control"] = "no-store"
    with get_db() as db:
        team, channel = team_channel(db, team_id, lock=True)
        settings = (channel.config or {}) if channel else {}
        credential_changes = {name: getattr(action, name) for name in CREDENTIALS if getattr(action, name)}
        if (settings.get("channel_id") not in (None, "", action.channel_id)
                or (configured_bot_id(settings) if settings.get("channel_id") else "") not in ("", action.bot_user_id)):
            if len(credential_changes) != len(CREDENTIALS):
                raise HTTPException(422, "Enter both credentials when changing the LINE account")
        updated = {**settings, **credential_changes, "channel_id": action.channel_id, "bot_user_id": action.bot_user_id}
        if action.active:
            if not pilot_enabled(team_id) or team.status != "active" or not schema_ready(db):
                raise HTTPException(409, "LINE Inbox is not enabled on this server for the team")
            if not configured_bot_id(updated) or not all(updated.get(name) for name in CREDENTIALS):
                raise HTTPException(422, "Bot User ID, Channel Secret and Channel Access Token are required")
        if any(updated.get(name) != settings.get(name) for name in (*CREDENTIALS, "channel_id", "bot_user_id")):
            for key in OBSERVATIONS:
                updated.pop(key, None)
        if channel is None:
            channel = ChannelConfig(team_agent_id=team_id, type="line")
            db.add(channel)
        channel.name, channel.config, channel.is_active = action.name, updated, action.active
        db.flush()
        return setup_state(db, team, channel)


async def lookup_bot_id(token: str) -> tuple[str, str]:
    try:
        async with asyncio.timeout(5), httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
            response = await client.get("https://api.line.me/v2/bot/info", headers={"Authorization": f"Bearer {token}"})
        if response.status_code in (401, 403):
            return "invalid_token", ""
        if response.is_success:
            data = response.json()
            if isinstance(data, dict) and isinstance(data.get("userId"), str) and len(data["userId"]) == 33 and data["userId"].startswith("U"):
                return "ok", data["userId"]
    except (httpx.HTTPError, TimeoutError, ValueError):
        pass
    return "unavailable", ""


@router.post("/check")
async def check_setup(team_id: int, user: str = Depends(require_admin)):
    with get_db() as db:
        _, channel = team_channel(db, team_id)
        settings = (channel.config or {}) if channel else {}
    token = settings.get("channel_access_token")
    bot_id = configured_bot_id(settings)
    if not isinstance(token, str) or not token.strip():
        return {"status": "incomplete"}
    status, remote = await lookup_bot_id(token.strip())
    if status == "ok" and not bot_id:
        return {"status": "identified", "bot_user_id": remote}
    return {"status": "account_mismatch" if status == "ok" and remote != bot_id else status}
