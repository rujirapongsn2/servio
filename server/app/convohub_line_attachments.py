"""File metadata and private object storage for ConvoHub LINE messages."""
import asyncio
import base64
from datetime import datetime, timedelta
import logging
import re
import unicodedata
from typing import Literal

from sqlalchemy import CheckConstraint, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app import convohub_s3 as storage
from app.convohub_line import now
from app.convohub_line_transport import download_attachment, valid_id
from app.convohub_media import image_preview, preview_bytes
from app.convohub_registry import RegistryBase
from app.db_config import get_db

logger = logging.getLogger(__name__)
ASSET_PREFIX = "convohub/registry-line"
SAVE_WINDOW = timedelta(minutes=2)
download_slots = asyncio.Semaphore(3)


class LineAttachment(RegistryBase):
    __tablename__ = "convohub_registry_line_attachments"
    __table_args__ = (
        CheckConstraint("kind IN ('image', 'file')"),
        CheckConstraint("status IN ('pending', 'saving', 'ready', 'failed', 'unsupported', 'removed')"),
    )

    message_id: Mapped[int] = mapped_column(ForeignKey("convohub_registry_line_messages.id", ondelete="CASCADE"), primary_key=True)
    kind: Mapped[str] = mapped_column(String(8))
    name: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(12))
    size: Mapped[int | None]
    updated_at: Mapped[datetime]


def attachment_info(attachment: LineAttachment | None):
    if attachment is None:
        return None
    status = attachment.status
    if status == "saving":
        status = "pending" if now() - attachment.updated_at < SAVE_WINDOW else "failed"
    return {"kind": attachment.kind, "name": attachment.name, "status": status, "size": attachment.size}


def clean_file_name(value: object, fallback: str) -> str:
    if not isinstance(value, str):
        return fallback
    name = re.split(r"[/\\]", value)[-1]
    name = "".join(char for char in name if not unicodedata.category(char).startswith("C")).strip()
    return name[:250].strip() if name and name not in (".", "..") else fallback


def metadata_for(message_id: int, provider_id: str, kind: Literal["image", "file"], payload: dict) -> LineAttachment:
    provider = payload.get("contentProvider", {})
    external = isinstance(provider, dict) and provider.get("type") == "external"
    size = payload.get("fileSize")
    size = size if type(size) is int and size > 0 else None
    limit = storage.MAX_PHOTO_BYTES if kind == "image" else storage.MAX_FILE_BYTES
    fallback = f"LINE-image-{provider_id}" if kind == "image" else f"LINE-file-{provider_id}"
    return LineAttachment(
        message_id=message_id, kind=kind, name=clean_file_name(payload.get("fileName"), fallback),
        status="unsupported" if external or (size is not None and size > limit) else "pending",
        size=size if size is not None and size < 2**31 else None, updated_at=now(),
    )


def object_key(channel_id: int, thread_id: int, message_id: int, *, preview: bool = False) -> str:
    return f"{ASSET_PREFIX}/{channel_id}/{thread_id}/{message_id}/" + ("preview.jpg" if preview else "original")


async def remove_objects(channel_id: int, thread_id: int, message_id: int) -> None:
    for preview in (False, True):
        try:
            await asyncio.to_thread(storage.delete_photo, object_key(channel_id, thread_id, message_id, preview=preview))
        except Exception:
            logger.warning("Could not remove LINE attachment object for message %s", message_id)


async def save_attachment(channel_id: int, thread_id: int, message_id: int, provider_id: str) -> None:
    from app.convohub_registry_line import HubLineMessage, credentials, enabled_account

    if not valid_id(provider_id):
        return
    async with download_slots:
        with get_db() as db:
            meta = db.get(LineAttachment, message_id, with_for_update=True)
            if not meta or meta.status not in ("pending", "failed", "saving"):
                return
            if meta.status == "saving" and now() - meta.updated_at < SAVE_WINDOW:
                return
            meta.status, meta.updated_at = "saving", now()
            kind = meta.kind
        status, size = "failed", None
        uploaded = False
        try:
            with get_db() as db:
                _, token = credentials(enabled_account(db, channel_id))
            limit = storage.MAX_PHOTO_BYTES if kind == "image" else storage.MAX_FILE_BYTES
            data = await download_attachment(token, provider_id, limit)
            # Inline media is always a decoded and re-encoded JPEG, never original upload bytes.
            if kind == "image":
                mime = "image/png" if data.startswith(b"\x89PNG") else "image/jpeg"
                preview = preview_bytes(image_preview(f"data:{mime};base64," + base64.b64encode(data).decode("ascii")))
                if preview is None:
                    raise ValueError("Unsupported image")
                uploaded = True
                await asyncio.to_thread(storage.store_photo, object_key(channel_id, thread_id, message_id, preview=True),
                                        preview, "image/jpeg")
            else:
                mime = "application/octet-stream"
            uploaded = True
            await asyncio.to_thread(storage.store_attachment, object_key(channel_id, thread_id, message_id), data, mime, limit=limit)
            size, status = len(data), "ready"
        except Exception:
            logger.warning("Could not save LINE attachment for message %s", message_id)
        if uploaded and status != "ready":
            await remove_objects(channel_id, thread_id, message_id)
            uploaded = False

        with get_db() as db:
            meta = db.get(LineAttachment, message_id, with_for_update=True)
            message = db.get(HubLineMessage, message_id)
            keep = bool(meta and meta.status == "saving" and message and message.status != "removed")
            if keep and meta:
                meta.status, meta.updated_at = status, now()
                if size is not None:
                    meta.size = size
                    if kind == "image" and meta.name == f"LINE-image-{provider_id}":
                        meta.name += ".png" if mime == "image/png" else ".jpg"
        if uploaded and not keep:
            await remove_objects(channel_id, thread_id, message_id)
