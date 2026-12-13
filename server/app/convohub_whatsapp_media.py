"""Inbound WhatsApp media (PRD P2.3.3): copied into Servio's private storage, served only to people with access.

Meta's media URL lives 5 minutes and the media id 7 days, so files are fetched right after the webhook and can be
retried by staff. Files are stored as opaque bytes and never analysed by AI.
"""
import asyncio
import base64
from datetime import timedelta
import hashlib
import logging
import re
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response
import httpx

from app import convohub_s3 as storage
from app.auth import get_current_user
from app.convohub_media import image_preview, preview_bytes
from app.convohub_registry import HubChannel, WorkspaceChannel, channel_role, principal
from app.convohub_whatsapp import (
    GRAPH, GRAPH_VERSION, MEDIA_LIMITS, PROVIDER_ID, WhatsAppAccount, WhatsAppMedia, WhatsAppMessage, WhatsAppNumber,
    WhatsAppThread, now, unseal,
)
from app.db_config import get_db

logger = logging.getLogger(__name__)
ASSET_PREFIX = "convohub/whatsapp"
SAVE_WINDOW = timedelta(minutes=2)
SENDERS = ("owner", "manager", "operator")
download_slots = asyncio.Semaphore(3)


class TooLarge(ValueError):
    pass


def limit_for(kind: str) -> int:
    return min(MEDIA_LIMITS[kind], storage.MAX_FILE_BYTES)


def object_key(channel_id: int, thread_id: int, message_id: int, *, preview: bool = False) -> str:
    return f"{ASSET_PREFIX}/{channel_id}/{thread_id}/{message_id}/" + ("preview.jpg" if preview else "original")


def media_status(media: WhatsAppMedia) -> str:
    """A save that has not finished within SAVE_WINDOW (the process may have restarted) reads as failed, so it can be retried."""
    if media.status in ("pending", "saving"):
        return "pending" if now() - media.updated_at < SAVE_WINDOW else "failed"
    return media.status


def media_info(media: WhatsAppMedia) -> dict:
    return {"kind": media.kind, "name": media.name, "status": media_status(media), "size": media.size}


async def fetch_media(token: str, media_id: str, limit: int, *,
                      transport: httpx.AsyncBaseTransport | None = None) -> tuple[bytes, str | None]:
    """GET /{media-id} for a short-lived URL, then stream the file with the same token, refusing anything too large."""
    headers = {"Authorization": f"Bearer {token}"}
    async with asyncio.timeout(60), httpx.AsyncClient(transport=transport, trust_env=False, follow_redirects=False) as client:
        response = await client.get(f"{GRAPH}/{GRAPH_VERSION}/{media_id}", headers=headers)
        response.raise_for_status()
        info = response.json()
        url = info.get("url") if isinstance(info, dict) else None
        if not isinstance(url, str) or urlsplit(url).scheme != "https" or not urlsplit(url).hostname:
            raise ValueError("Meta returned no HTTPS media URL")
        declared = info.get("file_size")
        if type(declared) is int and declared > limit:
            raise TooLarge("Media is larger than Servio stores")
        async with client.stream("GET", url, headers=headers) as download:
            download.raise_for_status()
            data = bytearray()
            async for chunk in download.aiter_bytes():
                if len(data) + len(chunk) > limit:
                    raise TooLarge("Media is larger than Servio stores")
                data.extend(chunk)
    mime = info.get("mime_type")
    return bytes(data), mime if isinstance(mime, str) else None


def claim(message_id: int):
    """Marks a file as saving unless another worker holds a fresh claim. Returns what the download needs."""
    with get_db() as db:
        media = db.get(WhatsAppMedia, message_id, with_for_update=True)
        if media is None or media.status not in ("pending", "failed", "saving") or \
                (media.status == "saving" and now() - media.updated_at < SAVE_WINDOW):
            return None
        message = db.get(WhatsAppMessage, message_id)
        account = db.get(WhatsAppAccount, db.get(WhatsAppNumber, message.channel_id).account_id)
        reference = message.media or {}
        if not account.enabled or account.deleted_at is not None or not PROVIDER_ID.fullmatch(reference.get("id", "")):
            media.status, media.updated_at = "failed", now()
            return None
        media.status, media.updated_at = "saving", now()
        return unseal(account)["access_token"], reference["id"], reference.get("sha256"), media.kind


def checked_preview(kind: str, data: bytes, checksum: object) -> bytes | None:
    """CPU-bound checks run off the event loop: the checksum, then a re-encoded JPEG preview for images."""
    # Only a 64-character hex checksum is compared; Meta's checksum format is not in the verified record.
    if isinstance(checksum, str) and re.fullmatch(r"[0-9a-fA-F]{64}", checksum) \
            and hashlib.sha256(data).hexdigest() != checksum.lower():
        raise ValueError("Media checksum mismatch")
    if kind != "image":
        return None
    source = "image/png" if data.startswith(b"\x89PNG") else "image/jpeg"
    return preview_bytes(image_preview(f"data:{source};base64," + base64.b64encode(data).decode("ascii")))


def remove_objects(channel_id: int, thread_id: int, message_id: int) -> None:
    for preview in (False, True):
        try:
            storage.delete_photo(object_key(channel_id, thread_id, message_id, preview=preview))
        except Exception:
            logger.warning("Could not remove WhatsApp media object for message %s", message_id)


async def save_media(channel_id: int, thread_id: int, message_id: int) -> None:
    async with download_slots:
        try:
            claimed = await asyncio.to_thread(claim, message_id)
        except Exception:
            logger.warning("Could not start saving WhatsApp media for message %s", message_id)
            await asyncio.to_thread(finish_save, message_id, "failed", None, False)
            return
        if claimed is None:
            return
        token, media_id, checksum, kind = claimed
        status, size, preview, stored = "failed", None, None, False
        try:
            data, _ = await fetch_media(token, media_id, limit_for(kind))
            preview = await asyncio.to_thread(checked_preview, kind, data, checksum)
            stored = True
            if preview is not None:
                await asyncio.to_thread(storage.store_photo, object_key(channel_id, thread_id, message_id, preview=True),
                                        preview, "image/jpeg")
            await asyncio.to_thread(storage.store_attachment, object_key(channel_id, thread_id, message_id), data,
                                    "application/octet-stream", limit=limit_for(kind))
            status, size = "ready", len(data)
        except TooLarge:
            status = "unsupported"
        except Exception:
            logger.warning("Could not save WhatsApp media for message %s", message_id)
        kept = await asyncio.to_thread(finish_save, message_id, status, size, preview is not None)
        if stored and (status != "ready" or not kept):
            await asyncio.to_thread(remove_objects, channel_id, thread_id, message_id)


def finish_save(message_id: int, status: str, size: int | None, has_preview: bool) -> bool:
    """Returns False when the message was deleted meanwhile, so the caller removes what it stored."""
    with get_db() as db:
        media = db.get(WhatsAppMedia, message_id, with_for_update=True)
        if media is None:
            return False
        media.status, media.size, media.has_preview, media.updated_at = status, size, has_preview, now()
        return True


async def save_all(jobs: list[tuple[int, int, int]]) -> None:
    for result in await asyncio.gather(*(save_media(*job) for job in jobs), return_exceptions=True):
        if isinstance(result, Exception):
            logger.warning("WhatsApp media background save failed")


router = APIRouter(prefix="/workspaces/{workspace_id}/whatsapp/threads/{thread_id}/messages/{message_id}/media")


def visible_media(db, workspace_id: int, thread_id: int, message_id: int, username: str):
    actor = principal(db, username)
    message = db.get(WhatsAppMessage, message_id)
    thread = db.get(WhatsAppThread, thread_id)
    media = db.get(WhatsAppMedia, message_id)
    link = db.get(WorkspaceChannel, thread.channel_id) if thread else None
    channel = db.get(HubChannel, thread.channel_id) if thread else None
    role = channel_role(db, channel, actor, operator_only=True) if (
        message and media and message.thread_id == thread_id and link and link.workspace_id == workspace_id
        and channel.deleted_at is None) else None
    if role is None:
        raise HTTPException(404, "Media not found")
    return role, thread, media


@router.get("")
def download_media(workspace_id: int, thread_id: int, message_id: int, preview: bool = Query(False),
                   user: str = Depends(get_current_user)):
    with get_db() as db:
        _, thread, media = visible_media(db, workspace_id, thread_id, message_id, user)
        if media_status(media) != "ready" or (preview and not media.has_preview):
            raise HTTPException(404, "Media unavailable")
        channel_id, name, kind = thread.channel_id, media.name, media.kind
    try:
        key = object_key(channel_id, thread_id, message_id, preview=preview)
        data = storage.read_photo(key) if preview else storage.read_attachment(key, limit=limit_for(kind))
    except Exception:
        raise HTTPException(503, "Media storage unavailable") from None
    with get_db() as db:
        visible_media(db, workspace_id, thread_id, message_id, user)
    headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
    if not preview:
        headers["Content-Disposition"] = "attachment; filename*=UTF-8''" + quote(name, safe="")
    return Response(data, media_type="image/jpeg" if preview else "application/octet-stream", headers=headers)


@router.post("/retry")
def retry_media(workspace_id: int, thread_id: int, message_id: int, background: BackgroundTasks,
                user: str = Depends(get_current_user)):
    with get_db() as db:
        role, thread, media = visible_media(db, workspace_id, thread_id, message_id, user)
        if role not in SENDERS:
            raise HTTPException(403, "Conversation access is read-only")
        if media_status(media) != "failed":
            raise HTTPException(409, "Only a failed download can be retried")
        info = media_info(media) | {"status": "pending"}
        background.add_task(save_media, thread.channel_id, thread_id, message_id)
    return info

