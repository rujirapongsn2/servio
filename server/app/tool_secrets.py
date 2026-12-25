"""Credentials of Custom API and MCP tools, sealed apart from settings that keep only a reference."""
import base64
import hmac
import os
import re
from urllib.parse import urlsplit
from uuid import uuid4

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import delete, select

from app.orm_models import ToolSecret

PREFIX = "secret:"
REFERENCE = re.compile(r"secret:[0-9a-f]{32}")
SENSITIVE = re.compile(r"(?:authorization|cookie|api[-_]?key|access[-_]?key|token|secret|password)$", re.I)


class SecretError(ValueError):
    """Safe to show: never carries a credential."""


def cipher() -> Fernet:
    key = os.getenv("JWT_SECRET_KEY")
    if not key:
        raise SecretError("Credential storage is unavailable.")
    return Fernet(base64.urlsafe_b64encode(hmac.digest(key.encode(), b"servio-tool-secrets-v1", "sha256")))


def is_credential(name, value) -> bool:
    """A literal credential or a reference to one. Placeholders are filled at call time and hold nothing."""
    return isinstance(value, str) and bool(value) and (
        bool(REFERENCE.fullmatch(value)) or ("{{" not in value and bool(SENSITIVE.search(str(name)))))


def map_credentials(config: dict, change) -> dict:
    """A copy of the settings with change(value) applied wherever a credential can be stored."""
    def named(name, value):
        if is_credential(name, value):
            return change(value)
        if isinstance(value, dict):
            return {key: named(key, item) for key, item in value.items()}
        if isinstance(value, list):
            return [named(name, item) for item in value]
        return value

    def rows(items):
        return [{**row, "value": named(row.get("name", ""), row.get("value"))} if isinstance(row, dict) else row for row in items]

    result = dict(config)
    if result.get("auth_token"):
        result["auth_token"] = named("token", result["auth_token"])
    if "payload_template" in result:
        result["payload_template"] = named("", result["payload_template"])
    request = result.get("request")
    if isinstance(request, dict):
        request = {**request, **{key: rows(request[key]) for key in ("headers", "query") if isinstance(request.get(key), list)}}
        body = request.get("body")
        if isinstance(body, dict) and body.get("kind") == "json":
            request["body"] = {**body, "value": named("", body.get("value"))}
        elif isinstance(body, dict) and body.get("kind") == "form" and isinstance(body.get("fields"), list):
            request["body"] = {**body, "fields": rows(body["fields"])}
        result["request"] = request
    return result


def references(config: dict) -> set[str]:
    found = set()
    map_credentials(config, lambda value: found.add(value) or value)
    return {value for value in found if REFERENCE.fullmatch(value)}


def same_origin(before, after) -> bool:
    """Whether both addresses surely reach one host. HTTP clients disagree about odd addresses, so those never match."""
    if before == after:
        return True

    def origin(endpoint):
        if not isinstance(endpoint, str) or re.search(r"[\\\s\x00-\x1f\x7f]", endpoint):
            return None
        try:
            url = urlsplit(endpoint)
            if not url.hostname or "@" in url.netloc:
                return None
            return url.scheme, url.hostname, url.port or {"https": 443, "http": 80}.get(url.scheme)
        except ValueError:
            return None

    return origin(after) is not None and origin(before) == origin(after)


def protect(db, tool, config: dict) -> dict:
    """Seal new credentials of a saved tool. A kept reference must be its own and stay with the same host."""
    kept = references(config)
    if kept:
        owned = set(db.scalars(select(ToolSecret.ref).where(ToolSecret.tool_id == tool.id)))
        if not kept <= owned:
            raise SecretError("Enter the credential again.")
        if not same_origin((tool.config or {}).get("endpoint"), config.get("endpoint")):
            raise SecretError("The destination host changed. Enter the credential again.")

    def seal(value):
        if REFERENCE.fullmatch(value):
            return value
        ref = PREFIX + uuid4().hex
        db.add(ToolSecret(ref=ref, tool_id=tool.id, sealed=cipher().encrypt(value.encode()).decode()))
        return ref

    result = map_credentials(config, seal)
    db.flush()
    db.execute(delete(ToolSecret).where(ToolSecret.tool_id == tool.id, ToolSecret.ref.not_in(references(result))))
    return result


def reveal(db, config: dict) -> dict:
    """Settings with real credentials, only for the moment of a call. Never store or return the result."""
    refs = references(config)
    if not refs:
        return config
    try:
        box = cipher()
        values = {row.ref: box.decrypt(row.sealed.encode()).decode()
                  for row in db.scalars(select(ToolSecret).where(ToolSecret.ref.in_(refs)))}
    except InvalidToken:
        raise SecretError("The stored credential cannot be read. Enter it again.") from None
    if refs - values.keys():
        raise SecretError("The stored credential is unavailable. Enter it again.")
    return map_credentials(config, lambda value: values.get(value, value))


def resolve(config: dict) -> dict:
    if not references(config):
        return config
    from app.db_config import get_db
    with get_db() as db:
        return reveal(db, config)


# Masking for people who review a request before it is sent. It hides contact details, not names.
NOT_DATE = r"(?!\(?(?:\d{4}[-.]\d{2}[-.]\d{2}|\d{1,2}[-.]\d{1,2}[-.]\d{4})(?!\d))"
GAP = r"[ \t\u00a0.()\u2010-\u2015\u2212-]"
CONTACTS = (
    (re.compile(r"(https?://[^\s?#]+)[?#]\S+"), r"\1?•••"),
    (re.compile(r"[\w.+-]+@([\w-]+(?:\.[\w-]+)+)"), r"•••@\1"),
    (re.compile(r"\b[UCR][0-9a-f]{32}\b"), "•••"),
    # Phone punctuation. Only after a sign that starts a phone number, so amounts stay readable.
    (re.compile(rf"(?<![\w.,-]){NOT_DATE}(?:\+\d|\(\+?\d|[0๐](?!\.))(?:{GAP}{{0,3}}\d){{8,}}"), "•••"),
    (re.compile(rf"(?<![\d-]){NOT_DATE}\+?\d(?:[ -]?\d){{8,}}"), "•••"),
    (re.compile(r"(?<![\w.,-])(?=\d(?:\.?\d){8,})\d{1,4}(?:\.\d{2,4}){2,}"), "•••"),
)


def mask_text(value: str, limit=600) -> str:
    for pattern, replacement in CONTACTS:
        value = pattern.sub(replacement, value)
    return value if len(value) <= limit else value[:limit] + "…"


def mask_payload(value, name=""):
    if is_credential(name, value):
        return "•••"
    if isinstance(value, str):
        return mask_text(value)
    if isinstance(value, dict):
        return {key: mask_payload(item, key) for key, item in value.items()}
    if isinstance(value, list):
        return [mask_payload(item, name) for item in value]
    return value


def mask_request(template, bind, name=""):
    """A request as it will be sent, with fixed values hidden: they may be keys under any name."""
    if isinstance(template, dict):
        return {key: mask_request(item, bind, key) for key, item in template.items()}
    if isinstance(template, list):
        return [mask_request(item, bind, name) for item in template]
    if isinstance(template, str) and "{{" in template:
        return mask_payload(bind(template), name)
    return template if template in ("", None) or isinstance(template, bool) else "•••"


def mask_address(endpoint: str) -> str:
    """Host and path for recognising a destination. Long path parts are often the secret of a webhook."""
    url = urlsplit(endpoint)
    path = "/".join("•••" if len(part) >= 16 else part for part in url.path.split("/"))
    port = f":{url.port}" if url.port else ""
    return f"{url.scheme}://{url.hostname}{port}{path}" + ("?•••" if url.query else "")
