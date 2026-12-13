"""Private S3 storage for LINE photos. Browsers receive only authenticated JPEG previews."""
import os
from contextlib import closing
from functools import cache
from urllib.parse import urlsplit

MAX_PHOTO_BYTES = 10 * 1024 * 1024
MAX_FILE_BYTES = 25 * 1024 * 1024


@cache
def _client(endpoint: str | None, region: str | None):
    import boto3
    from botocore.config import Config

    return boto3.client("s3", endpoint_url=endpoint, region_name=region, config=Config(
        connect_timeout=3, read_timeout=6, retries={"total_max_attempts": 1},
    ))


def _storage():
    bucket = os.getenv("CONVOHUB_S3_BUCKET", "").strip()
    endpoint = os.getenv("CONVOHUB_S3_ENDPOINT_URL", "").strip() or None
    if not bucket:
        raise RuntimeError("LINE image storage is not configured")
    if endpoint:
        url = urlsplit(endpoint)
        if (url.scheme != "https" or not url.hostname or url.username or url.password
                or url.query or url.fragment):
            raise RuntimeError("S3 endpoint must use HTTPS")
    return _client(endpoint, os.getenv("CONVOHUB_S3_REGION") or None), bucket


def store_photo(key: str, data: bytes, mime: str):
    store_attachment(key, data, mime, limit=MAX_PHOTO_BYTES)


def store_attachment(key: str, data: bytes, mime: str, *, limit: int = MAX_FILE_BYTES):
    if not 0 < len(data) <= limit:
        raise ValueError("Invalid attachment size")
    client, bucket = _storage()
    client.put_object(Bucket=bucket, Key=key, Body=data, ContentType=mime)


def read_photo(key: str) -> bytes:
    return read_attachment(key, limit=MAX_PHOTO_BYTES)


def read_attachment(key: str, *, limit: int = MAX_FILE_BYTES) -> bytes:
    client, bucket = _storage()
    result = client.get_object(Bucket=bucket, Key=key)
    with closing(result["Body"]) as body:
        data = body.read(limit + 1)
    if not 0 < len(data) <= limit:
        raise ValueError("Invalid stored attachment size")
    return data


def delete_photo(key: str):
    client, bucket = _storage()
    client.delete_object(Bucket=bucket, Key=key)
