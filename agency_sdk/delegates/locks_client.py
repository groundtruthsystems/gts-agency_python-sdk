"""Distributed named lock client for comand's Structures API (``client.structures.locks``).

Agents never talk to Redis: every call goes to comand with the client's bearer token. ``try_acquire`` retries a
lost reply under one ``request_id`` so comand replays the original outcome instead of granting twice; ``is_held``
and ``release`` are sent exactly once. Per-method retry and error rules are in ``docs/locks.md``.

Secrecy: no ``requests`` exception is ever chained to a lock error (they can carry request headers and the
client secret), errors are raised only after leaving the ``except`` block, and logs carry only the operation,
attempt number, status and elapsed time.
"""

import logging
import math
import time
from collections.abc import Callable
from datetime import timedelta
from typing import Any, Protocol

import requests

from agency_sdk.delegates.locks_dto import (
    AcquireResult,
    LockAction,
    LockAuthError,
    LockBackendUnavailable,
    LockError,
    LockLeaseEnded,
    LockOutcomeUnknown,
    LockQuotaExceeded,
    LockRateLimited,
    LockValidationError,
    _uuid7,
    parse_acquire,
    parse_held,
    parse_release,
    parse_timestamp,
    ttl_to_ms,
    validate_name,
    validate_request_id,
    validate_token,
)
from agency_sdk.delegates.session_templates_client import _retry_after

_LOG = logging.getLogger(__name__)

_ACQUIRE_DEADLINE_S = 5.0
_ACQUIRE_MAX_ATTEMPTS = 3
_ATTEMPT_TIMEOUT_S = 2.0
_RETRY_SLEEP_S = 0.2
_SINGLE_SHOT_TIMEOUT = (2, 5)
_KNOWN_FIELDS = frozenset({"name", "token", "ttl", "request_id"})
_QUOTA_CODES = frozenset({"quota_exceeded", "capacity_exceeded"})

_OP_ACQUIRE = "acquire"
_OP_RELEASE = "release"
_OP_HELD = "is_held"


class _TokenSupplier(Protocol):
    def bearer_token(self) -> str:
        ...


HttpCall = Callable[..., requests.Response]


def _requests_request(method: str, url: str, **kwargs: Any) -> requests.Response:
    # Looked up at call time so tests that monkeypatch ``requests.request`` intercept it.
    return requests.request(method, url, **kwargs)


class _Sent:
    """One attempt's outcome: a response, or the kind of transport failure (never the exception itself)."""

    def __init__(self, response: requests.Response | None, failure: str | None) -> None:
        self.response = response
        self.failure = failure

    @property
    def label(self) -> str:
        return str(self.response.status_code) if self.response is not None else str(self.failure)


class _AcquireState:
    """What the acquire attempts so far imply if retries run out."""

    def __init__(self) -> None:
        self.ambiguous = False
        self.all_unavailable = True

    def note(self, sent: _Sent) -> None:
        status = sent.response.status_code if sent.response is not None else None
        if status != 503:
            self.all_unavailable = False
        if status is None or status == 504:
            self.ambiguous = True

    def exhausted(self, request_id: str) -> LockError:
        if self.ambiguous:
            return LockOutcomeUnknown(request_id)
        if self.all_unavailable:
            return LockBackendUnavailable("lock service unavailable")
        return LockRateLimited("lock service rate limit")


class LocksClient:
    """Try-acquire, check and release TTL-bounded named locks held by comand.

    Args:
        token_supplier: The client's ``CredentialsSupplier`` (anything with ``bearer_token()``).
        base_url: comand's base URL, used as given.
        http: Optional replacement for ``requests.request`` (tests).
        clock: Optional monotonic clock in seconds (tests).
        sleep: Optional sleep function (tests).
    """

    def __init__(
        self,
        token_supplier: _TokenSupplier,
        base_url: str,
        *,
        http: HttpCall | None = None,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self._token_supplier = token_supplier
        self._base_url = base_url.rstrip("/")
        self._http: HttpCall = http or _requests_request
        self._clock = clock or time.monotonic
        self._sleep = sleep or time.sleep

    def try_acquire(self, name: str, ttl: timedelta | None = None, *, request_id: str | None = None) -> AcquireResult:
        """Try once to take the lock ``name`` for ``ttl``; never waits for another holder.

        A lost reply is retried (at most 3 attempts within a best-effort 5 s) under the same ``request_id``, so a
        retry that lands after comand committed returns the original grant with ``replayed=True``.

        Args:
            name: 1–2000 characters of ``[A-Za-z0-9_-]``. Use opaque, non-PHI names: they travel in URLs.
            ttl: Required lease length, > 0 and ≤ 24 h; rounded up to whole milliseconds.
            request_id: Optional canonical UUIDv7; generated when omitted.

        Returns:
            ``AcquireResult(acquired=True, token, expires_at, replayed)``, or ``acquired=False`` when held elsewhere.

        Raises:
            LockValidationError: An argument is invalid (no network call is made).
            LockOutcomeUnknown: comand may have granted the lock; retry with ``err.request_id``.
            LockLeaseEnded: A retry found the lease for this ``request_id`` already ended.
            LockBackendUnavailable, LockRateLimited, LockQuotaExceeded, LockAuthError, LockError: see docs/locks.md.
        """
        name = validate_name(name)
        ttl_ms = ttl_to_ms(ttl)
        rid = _uuid7() if request_id is None else validate_request_id(request_id)
        body = {"action": LockAction.ACQUIRE, "payload": {"name": name, "ttl_ms": ttl_ms, "request_id": rid}}
        bearer = self._bearer()
        return self._acquire_loop(bearer, body, rid)

    def is_held(self, name: str) -> bool:
        """Report whether ``name`` is held right now. Advisory only: ``try_acquire`` alone decides.

        Sent once with no retry; changes neither the holder's token nor its expiry.
        """
        name = validate_name(name)
        sent = self._send_once(_OP_HELD, "GET", f"{self._base_url}/api/structures/locks/{name}")
        return parse_held(self._json(sent))

    def release(self, name: str, token: str) -> bool:
        """Release ``name`` if ``token`` is its current owner token. Sent exactly once, never retried.

        Returns:
            ``True`` if released; ``False`` for a wrong or expired token (the lock is unchanged).

        Raises:
            LockOutcomeUnknown: No usable reply; the lock may still be held until its TTL ends.
        """
        name = validate_name(name)
        token = validate_token(token)
        body = {"action": LockAction.RELEASE, "payload": {"name": name, "token": token}}
        sent = self._send_once(_OP_RELEASE, "POST", self._command_url(), json=body)
        return parse_release(self._json(sent))

    # --- transport ------------------------------------------------------------------------------

    def _command_url(self) -> str:
        return f"{self._base_url}/api/structures/locks/_command"

    def _acquire_loop(self, bearer: str, body: dict[str, Any], request_id: str) -> AcquireResult:
        deadline = self._clock() + _ACQUIRE_DEADLINE_S
        state = _AcquireState()
        for attempt in range(1, _ACQUIRE_MAX_ATTEMPTS + 1):
            left = deadline - self._clock()
            timeout = min(left, _ATTEMPT_TIMEOUT_S)
            sent = self._send(_OP_ACQUIRE, attempt, bearer, "POST", self._command_url(), (timeout, timeout), body)
            wait = self._acquire_retry_wait(sent, request_id)
            if wait is None:
                return parse_acquire(self._json(sent))
            state.note(sent)
            if attempt == _ACQUIRE_MAX_ATTEMPTS or wait >= deadline - self._clock():
                break
            self._sleep(wait)
        raise state.exhausted(request_id)

    def _acquire_retry_wait(self, sent: _Sent, request_id: str) -> float | None:
        """Seconds to wait before retrying, ``None`` for a 200, or raise the final mapped error."""
        response = sent.response
        if response is None or response.status_code in (503, 504):
            return _RETRY_SLEEP_S
        if response.status_code == 200:
            return None
        if response.status_code == 429 and _error_code(_body(response)) not in _QUOTA_CODES:
            return _rate_limit_wait(response)
        raise _map_error(_OP_ACQUIRE, response, request_id)

    def _send_once(self, op: str, method: str, url: str, json: dict[str, Any] | None = None) -> _Sent:
        sent = self._send(op, 1, self._bearer(), method, url, _SINGLE_SHOT_TIMEOUT, json)
        if sent.response is None:
            raise _no_reply(op)
        if sent.response.status_code != 200:
            raise _map_error(op, sent.response, None)
        return sent

    def _send(
        self,
        op: str,
        attempt: int,
        bearer: str,
        method: str,
        url: str,
        timeout: tuple[float, float],
        json: dict[str, Any] | None,
    ) -> _Sent:
        kwargs: dict[str, Any] = {
            "headers": {"Authorization": f"Bearer {bearer}"},
            "timeout": timeout,
            "allow_redirects": False,
        }
        if json is not None:
            kwargs["json"] = json
        started = self._clock()
        failure: str | None = None
        try:
            response = self._http(method, url, **kwargs)
        except requests.Timeout:
            failure = "timeout"
        except requests.RequestException:
            failure = "transport"
        sent = _Sent(None, failure) if failure else _Sent(response, None)
        _LOG.debug("lock %s attempt %d: %s after %.3fs", op, attempt, sent.label, self._clock() - started)
        return sent

    def _bearer(self) -> str:
        failure: LockError | None = None
        try:
            return self._token_supplier.bearer_token()
        except requests.HTTPError as err:
            status = err.response.status_code if err.response is not None else None
            failure = _bearer_failure(status)
        except (requests.RequestException, ValueError, KeyError):
            failure = _bearer_failure(None)
        raise failure

    @staticmethod
    def _json(sent: _Sent) -> object:
        return _body(sent.response) if sent.response is not None else _NOT_JSON


class StructuresClient:
    """Namespace for comand's distributed data structures; ``locks`` is the first member."""

    def __init__(self, token_supplier: _TokenSupplier, base_url: str) -> None:
        self.locks = LocksClient(token_supplier=token_supplier, base_url=base_url)


# --- error mapping ----------------------------------------------------------------------------------

_NOT_JSON = object()


def _body(response: requests.Response) -> object:
    try:
        return response.json()
    except ValueError:
        return _NOT_JSON


def _error_fields(body: object) -> dict[str, Any]:
    """The error's own fields: flat ``{code, field, …}`` or the standard ``error.details`` envelope."""
    if not isinstance(body, dict):
        return {}
    error = body.get("error")
    details = error.get("details") if isinstance(error, dict) else None
    return details if isinstance(details, dict) else body


def _error_code(body: object) -> str | None:
    code = _error_fields(body).get("code")
    return code if isinstance(code, str) else None


def _rate_limit_wait(response: requests.Response) -> float:
    wait = _retry_after(response)
    return 1.0 if math.isnan(wait) else wait


def _bearer_failure(status: int | None) -> LockError:
    if status is not None and 400 <= status < 500:
        return LockAuthError("credential refused by the identity provider")
    return LockBackendUnavailable("identity provider unavailable")


def _no_reply(op: str) -> LockError:
    if op == _OP_HELD:
        return LockBackendUnavailable("lock service unavailable")
    return LockOutcomeUnknown(None)


def _map_error(op: str, response: requests.Response, request_id: str | None) -> LockError:
    """Map a non-200, non-retried reply to exactly one lock error. Server text is never copied into it."""
    status = response.status_code
    body = _body(response)
    code = _error_code(body)
    if status in (401, 403):
        return LockAuthError("credential refused by the lock service")
    if status == 404:
        return LockBackendUnavailable("lock service not found")
    if status == 400:
        return _validation_error(code, _error_fields(body).get("field"))
    if status == 409:
        return _conflict_error(op, code, body, request_id)
    if status == 429:
        if code in _QUOTA_CODES:
            return LockQuotaExceeded("lock quota exceeded")
        return LockRateLimited("lock service rate limit")
    if status >= 500:
        return _no_reply(op) if op != _OP_ACQUIRE else LockOutcomeUnknown(request_id)
    return LockError("unexpected reply from the lock service")


def _validation_error(code: str | None, field: object) -> LockValidationError:
    if code == "request_id_out_of_window":
        return LockValidationError("request_id")
    return LockValidationError(field if isinstance(field, str) and field in _KNOWN_FIELDS else "request")


def _conflict_error(op: str, code: str | None, body: object, request_id: str | None) -> LockError:
    if code == "request_id_conflict":
        return LockValidationError("request_id")
    if code == "lease_ended" and op == _OP_ACQUIRE and request_id is not None:
        expires_at = _error_fields(body).get("expires_at")
        try:
            when = parse_timestamp(expires_at)
        except LockError:
            when = None
        if when is not None:
            return LockLeaseEnded(request_id, when)
    return LockError("unexpected reply from the lock service")
