"""Bounded LINE provider calls for the Inbox pilot."""
import asyncio
import base64
import hmac
import re
from typing import NamedTuple
from urllib.parse import urlsplit

import httpx

from app.convohub_s3 import MAX_PHOTO_BYTES

PROVIDER_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")


def valid_id(value: object) -> bool:
    return isinstance(value, str) and PROVIDER_ID.fullmatch(value) is not None


def signed(body: bytes, signature: str, secret: str) -> bool:
    expected = base64.b64encode(hmac.digest(secret.encode(), body, "sha256"))
    return hmac.compare_digest(expected, signature.encode("utf-8"))


class ChatProfile(NamedTuple):
    name: str | None
    picture_url: str | None


def line_picture_url(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 2048 or any(char.isspace() for char in value) or "\\" in value:
        return None
    try:
        url = urlsplit(value)
        host = url.hostname or ""
        if (url.scheme == "https" and host.endswith(".line-scdn.net") and url.port in (443, None)
                and not url.username and not url.password and url.path.startswith("/")):
            return value
    except ValueError:
        pass
    return None


async def lookup_chat_profile(token: str, kind: str, recipient: str, *,
                              member_id: str | None = None,
                              transport: httpx.AsyncBaseTransport | None = None) -> ChatProfile | None:
    if kind not in ("group", "user") or not valid_id(recipient):
        return None
    if member_id is not None:
        if kind != "group" or not valid_id(member_id):
            return None
        path, field = f"group/{recipient}/member/{member_id}", "displayName"
    else:
        path, field = (f"group/{recipient}/summary", "groupName") if kind == "group" else (f"profile/{recipient}", "displayName")
    try:
        async with asyncio.timeout(5), httpx.AsyncClient(transport=transport, trust_env=False, follow_redirects=False) as client:
            response = await client.get(f"https://api.line.me/v2/bot/{path}", headers={"Authorization": f"Bearer {token}"})
            if response.is_success:
                data = response.json()
                if isinstance(data, dict):
                    name = data.get(field)
                    label = name.strip()[:255] if isinstance(name, str) else ""
                    return ChatProfile(label or None, line_picture_url(data.get("pictureUrl")))
    except (httpx.HTTPError, TimeoutError, ValueError):
        pass
    return None


async def lookup_chat_name(token: str, kind: str, recipient: str) -> str | None:
    profile = await lookup_chat_profile(token, kind, recipient)
    return profile.name if profile else None


async def deliver(token: str, text: str, *, recipient: str | None = None,
                  reply_token: str | None = None, request_id: str | None = None,
                  flex: dict | None = None, transport: httpx.AsyncBaseTransport | None = None) -> str:
    headers = {"Authorization": f"Bearer {token}"}
    plain = [{"type": "text", "text": text}] if text else []
    payload = {"messages": [*plain, flex] if flex else plain}
    endpoint = "reply" if reply_token else "push"
    if reply_token:
        payload["replyToken"] = reply_token
    else:
        payload["to"] = recipient
        if request_id:
            headers["X-Line-Retry-Key"] = request_id
    try:
        async with asyncio.timeout(12), httpx.AsyncClient(
            transport=transport, trust_env=False, follow_redirects=False,
        ) as client:
            url = f"https://api.line.me/v2/bot/message/{endpoint}"
            response = await client.post(url, json=payload, headers=headers)
            # A 400 definitively rejected the whole request. An uncertain delivery must never be retried.
            if flex and plain and reply_token and response.status_code == 400:
                response = await client.post(url, json={**payload, "messages": plain}, headers=headers)
    except (httpx.HTTPError, TimeoutError, ValueError):
        return "unconfirmed"
    if response.is_success or (request_id and response.status_code == 409
                               and response.headers.get("x-line-accepted-request-id")):
        return "accepted"
    return "unconfirmed" if response.status_code >= 500 else "failed"


async def download_photo(token: str, message_id: str) -> bytes:
    return await download_attachment(token, message_id, MAX_PHOTO_BYTES)


async def download_attachment(token: str, message_id: str, limit: int) -> bytes:
    if not valid_id(message_id):
        raise ValueError("Invalid LINE message ID")
    async with asyncio.timeout(15), httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
        async with client.stream("GET", f"https://api-data.line.me/v2/bot/message/{message_id}/content",
                                 headers={"Authorization": f"Bearer {token}"}) as response:
            response.raise_for_status()
            result = bytearray()
            async for chunk in response.aiter_bytes():
                if len(result) + len(chunk) > limit:
                    raise ValueError("Attachment too large")
                result.extend(chunk)
    return bytes(result)
