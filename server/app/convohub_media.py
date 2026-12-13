"""Bounded image previews attached to existing conversation message metadata."""
import base64
import io

from PIL import Image, ImageOps

PREVIEW_BYTES = 160 * 1024
MAX_SOURCE_BYTES = 10 * 1024 * 1024
MAX_SOURCE_PIXELS = 20_000_000
IMAGE_PREFIXES = ("data:image/jpeg;base64,", "data:image/png;base64,")


def image_preview(data_url: object) -> dict | None:
    if not isinstance(data_url, str) or not data_url.startswith(IMAGE_PREFIXES):
        return None
    encoded = data_url.split(",", 1)[1]
    if len(encoded) > 4 * ((MAX_SOURCE_BYTES + 2) // 3):
        return None
    try:
        data = base64.b64decode(encoded, validate=True)
        if not data or len(data) > MAX_SOURCE_BYTES:
            return None
        with Image.open(io.BytesIO(data)) as source:
            if (source.format not in ("JPEG", "PNG") or source.width * source.height > MAX_SOURCE_PIXELS
                    or getattr(source, "n_frames", 1) != 1):
                return None
            image = ImageOps.exif_transpose(source).convert("RGB")
            image.thumbnail((960, 960))
            for quality in (83, 64, 44):
                output = io.BytesIO()
                image.save(output, format="JPEG", quality=quality, optimize=True)
                if output.tell() <= PREVIEW_BYTES:
                    return {"convohub_image": {"kind": "jpeg", "data": base64.b64encode(output.getvalue()).decode("ascii")}}
    except (ValueError, OSError, SyntaxError, Image.DecompressionBombError):
        return None
    return None


def preview_bytes(metadata: object) -> bytes | None:
    if not isinstance(metadata, dict) or not isinstance(image := metadata.get("convohub_image"), dict):
        return None
    if image.get("kind") != "jpeg" or not isinstance(encoded := image.get("data"), str):
        return None
    if len(encoded) > 4 * ((PREVIEW_BYTES + 2) // 3):
        return None
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError:
        return None
    return data if 0 < len(data) <= PREVIEW_BYTES and data.startswith(b"\xff\xd8\xff") else None
