"""DTOs, validators and reply parsing for the distributed named lock (comand Structures API).

Nothing here talks to the network. Every check runs before a request is built, and every reply is parsed
strictly against the shapes comand documents: anything else raises :class:`LockError` rather than being
read as success. No message, ``repr`` or pydantic error carries an owner token, a lock name or a
``request_id``.
"""

import re
import secrets
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,2000}")
_UUID7_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_MAX_TOKEN_LEN = 64
_MAX_TTL_MS = 86_400_000
_ONE_MS = timedelta(milliseconds=1)


class LockAction:
    """The ``action`` values of ``POST /api/structures/locks/_command``.

    ``RENEW`` is reserved: comand has not settled its shape, so the SDK never sends it.
    """

    ACQUIRE = "acquire"
    RELEASE = "release"
    RENEW = "renew"


class LockError(Exception):
    """Base class of every lock error. Not an ``HTTPError``: no response or request is attached."""


class LockValidationError(LockError):
    """An argument (or comand's view of one) is invalid. ``field`` names it; the value is never echoed."""

    def __init__(self, field: str) -> None:
        super().__init__(f"invalid lock argument: {field}")
        self.field = field


class LockAuthError(LockError):
    """The credential was refused (401/403), by comand or by the identity provider."""


class LockQuotaExceeded(LockError):
    """comand refused the call because the organisation's lock quota or capacity is used up."""


class LockRateLimited(LockError):
    """comand rate-limited the call, and no retry fitted inside the deadline."""


class LockBackendUnavailable(LockError):
    """comand (or its lock store) was unavailable, and the call certainly had no effect."""


class LockOutcomeUnknown(LockError):
    """The call may or may not have taken effect.

    For an acquire, retrying with the same ``request_id`` (attribute only, never in the message) lets comand
    replay the original outcome. Do not log the whole exception object's ``__dict__``.
    """

    def __init__(self, request_id: str | None) -> None:
        super().__init__("lock outcome unknown")
        self.request_id = request_id


class LockLeaseEnded(LockError):
    """A retried acquire found that the lease granted to its ``request_id`` has already ended."""

    def __init__(self, request_id: str, expires_at: datetime) -> None:
        super().__init__("lock lease already ended")
        self.request_id = request_id
        self.expires_at = expires_at


class AcquireResult(BaseModel):
    """Outcome of ``try_acquire``.

    ``acquired=False`` is a definitive refusal (another holder). ``token`` is the owner token needed to release;
    it is kept out of ``repr``, ``model_dump`` and validation errors.
    """

    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    acquired: bool
    token: str | None = Field(default=None, repr=False, exclude=True)
    expires_at: datetime | None = None
    replayed: bool = False


# --- validators -----------------------------------------------------------------------------------


def validate_name(name: object) -> str:
    """Return ``name`` if it is 1–2000 characters of ``[A-Za-z0-9_-]``, else raise ``field="name"``."""
    if isinstance(name, str) and _NAME_RE.fullmatch(name):
        return name
    raise LockValidationError("name")


def validate_token(token: object) -> str:
    """Return ``token`` if it is a string of 1–64 characters, else raise ``field="token"``."""
    if isinstance(token, str) and 1 <= len(token) <= _MAX_TOKEN_LEN:
        return token
    raise LockValidationError("token")


def validate_request_id(request_id: object) -> str:
    """Return ``request_id`` if it is a canonical lowercase hyphenated UUIDv7, else raise ``field="request_id"``."""
    if isinstance(request_id, str) and _UUID7_RE.fullmatch(request_id):
        return request_id
    raise LockValidationError("request_id")


def ttl_to_ms(ttl: object) -> int:
    """Convert a positive ``timedelta`` of at most 24 h to whole milliseconds, rounding up.

    Raises:
        LockValidationError: ``field="ttl"`` when ``ttl`` is missing, not a ``timedelta``, ``<= 0`` or over 24 h.
    """
    if not isinstance(ttl, timedelta) or ttl <= timedelta(0):
        raise LockValidationError("ttl")
    ttl_ms = -((-ttl) // _ONE_MS)
    if not 1 <= ttl_ms <= _MAX_TTL_MS:
        raise LockValidationError("ttl")
    return ttl_ms


def _uuid7() -> str:
    """Generate an RFC 9562 UUIDv7: 48-bit Unix milliseconds, version 7, 74 random bits, RFC variant."""
    value = (time.time_ns() // 1_000_000) << 80
    value |= 0x7 << 76
    value |= secrets.randbits(12) << 64
    value |= 0b10 << 62
    value |= secrets.randbits(62)
    hexed = f"{value:032x}"
    return f"{hexed[:8]}-{hexed[8:12]}-{hexed[12:16]}-{hexed[16:20]}-{hexed[20:]}"


# --- reply parsing --------------------------------------------------------------------------------


def _unexpected() -> LockError:
    return LockError("unexpected reply from the lock service")


def parse_timestamp(value: object) -> datetime:
    """Parse an RFC 3339 timestamp that carries an offset into an aware UTC ``datetime``."""
    if not isinstance(value, str):
        raise _unexpected()
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        parsed = None
    if parsed is None or parsed.tzinfo is None:
        raise _unexpected()
    return parsed.astimezone(UTC)


def _enveloped_payload(body: object, action: str) -> dict[str, Any] | None:
    if not isinstance(body, dict) or body.get("action") != action:
        return None
    payload = body.get("payload")
    return payload if isinstance(payload, dict) else None


def parse_acquire(body: object) -> AcquireResult:
    """Parse an acquire reply: flat ``{acquired: true, token, expires_at, replayed}`` or enveloped refusal."""
    refusal = _enveloped_payload(body, LockAction.ACQUIRE)
    if refusal is not None:
        if refusal.get("acquired") is False:
            return AcquireResult(acquired=False)
        raise _unexpected()
    if not isinstance(body, dict) or body.get("acquired") is not True or "action" in body:
        raise _unexpected()
    token = body.get("token")
    replayed = body.get("replayed", False)
    if not isinstance(token, str) or not 1 <= len(token) <= _MAX_TOKEN_LEN or not isinstance(replayed, bool):
        raise _unexpected()
    return AcquireResult(
        acquired=True, token=token, expires_at=parse_timestamp(body.get("expires_at")), replayed=replayed
    )


def parse_release(body: object) -> bool:
    """Parse ``{action: "release", payload: {released: bool}}``."""
    payload = _enveloped_payload(body, LockAction.RELEASE)
    released = payload.get("released") if payload is not None else None
    if not isinstance(released, bool):
        raise _unexpected()
    return released


def parse_held(body: object) -> bool:
    """Parse ``GET /api/structures/locks/{name}``'s ``{held: bool}``."""
    held = body.get("held") if isinstance(body, dict) else None
    if not isinstance(held, bool):
        raise _unexpected()
    return held
