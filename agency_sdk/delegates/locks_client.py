"""Distributed named lock client for comand's Structures API (``client.structures.locks``).

Agents never talk to Redis: every call goes to comand with the client's bearer token and the caller's organisation.
``try_acquire`` retries a lost reply under one ``request_id`` so comand replays the original outcome instead of
granting twice; ``renew`` retries with the same token, which is safe because a renew only ever extends a lease;
``is_held`` and ``release`` are sent exactly once. The wire shapes are comand's frozen contract (pinned in
``agency_sdk/test/fixtures/locks/``); per-method retry and error rules are in ``docs/locks.md``.

Secrecy: no ``requests`` exception is ever chained to a lock error (they can carry request headers and the
client secret), errors are raised only after leaving the ``except`` block, and logs carry only the operation,
attempt number, status and elapsed time.
"""

import logging
import math
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, Protocol, TypeVar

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
    RenewResult,
    _uuid7,
    parse_acquire,
    parse_held,
    parse_release,
    parse_renew,
    parse_timestamp,
    ttl_to_ms,
    validate_name,
    validate_organisation,
    validate_request_id,
    validate_token,
)
from agency_sdk.delegates.session_templates_client import _retry_after

_LOG = logging.getLogger(__name__)

_COMMAND_DEADLINE_S = 5.0
_COMMAND_MAX_ATTEMPTS = 3
_ATTEMPT_TIMEOUT_S = 2.0
_RETRY_SLEEP_S = 0.2
_SINGLE_SHOT_TIMEOUT = (2, 5)
_KNOWN_FIELDS = frozenset({"name", "token", "ttl", "request_id", "organisation"})
_FIELD_ALIASES = {"ttl_ms": "ttl"}
_LIMITS = frozenset({"scope", "global"})

_OP_ACQUIRE = "acquire"
_OP_RENEW = "renew"
_OP_RELEASE = "release"
_OP_HELD = "is_held"

_T = TypeVar("_T")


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


class _AttemptState:
    """What the attempts of one retried command so far imply if retries run out."""

    def __init__(self) -> None:
        self.ambiguous = False
        self.all_unavailable = True

    def note(self, sent: _Sent) -> None:
        status = sent.response.status_code if sent.response is not None else None
        if status != 503:
            self.all_unavailable = False
        if status is None or status == 504:
            self.ambiguous = True

    def exhausted(self, request_id: str | None) -> LockError:
        if self.ambiguous:
            return LockOutcomeUnknown(request_id)
        if self.all_unavailable:
            return LockBackendUnavailable("lock service unavailable")
        return LockRateLimited("lock service rate limit")


class LocksClient:
    """Try-acquire, check, renew and release TTL-bounded named locks held by comand.

    Every method takes the caller's ``organisation_id`` first, as the other delegates' ``list`` does; comand
    never reads it from the token.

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

    def try_acquire(
        self, organisation_id: int, name: str, ttl: timedelta | None = None, *, request_id: str | None = None
    ) -> AcquireResult:
        """Try once to take the lock ``name`` for ``ttl``; never waits for another holder.

        A lost reply is retried (at most 3 attempts within a best-effort 5 s) under the same ``request_id``, so a
        retry that lands after comand committed returns the original grant with ``replayed=True``.

        Args:
            organisation_id: The organisation the lock belongs to.
            name: 1–200 characters of ``[A-Za-z0-9_-]``. Use opaque, non-PHI names: they travel in URLs.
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
        org = validate_organisation(organisation_id)
        payload = {"name": validate_name(name), "ttl_ms": ttl_to_ms(ttl)}
        rid = _uuid7() if request_id is None else validate_request_id(request_id)
        body = {"action": LockAction.ACQUIRE, "organisation": org, "payload": {**payload, "request_id": rid}}
        return self._command_loop(_OP_ACQUIRE, body, rid, parse_acquire)

    def renew(self, organisation_id: int, name: str, token: str, ttl: timedelta | None = None) -> RenewResult:
        """Extend the lease on ``name`` to at least ``ttl`` from now if ``token`` still holds it.

        comand never shortens a lease, so a lost reply is retried (at most 3 attempts within 5 s) with the same
        body. The token is unchanged.

        Returns:
            ``RenewResult(renewed=True, expires_at)``, or ``renewed=False`` for a wrong or expired token.

        Raises:
            LockValidationError: An argument is invalid (no network call is made).
            LockOutcomeUnknown: comand may have renewed the lease; ``request_id`` is ``None``.
            LockBackendUnavailable, LockRateLimited, LockQuotaExceeded, LockAuthError, LockError: see docs/locks.md.
        """
        org = validate_organisation(organisation_id)
        payload = {"name": validate_name(name), "token": validate_token(token), "ttl_ms": ttl_to_ms(ttl)}
        body = {"action": LockAction.RENEW, "organisation": org, "payload": payload}
        return self._command_loop(_OP_RENEW, body, None, parse_renew)

    def is_held(self, organisation_id: int, name: str) -> bool:
        """Report whether ``name`` is held right now. Advisory only: ``try_acquire`` alone decides.

        Sent once with no retry; changes neither the holder's token nor its expiry.
        """
        org = validate_organisation(organisation_id)
        url = f"{self._base_url}/api/structures/locks/{validate_name(name)}"
        sent = self._send_once(_OP_HELD, "GET", url, params={"o": org})
        return parse_held(self._json(sent))

    def release(self, organisation_id: int, name: str, token: str) -> bool:
        """Release ``name`` if ``token`` is its current owner token. Sent exactly once, never retried.

        Returns:
            ``True`` if released; ``False`` for a wrong or expired token (the lock is unchanged).

        Raises:
            LockOutcomeUnknown: No usable reply; the lock may still be held until its TTL ends.
        """
        org = validate_organisation(organisation_id)
        payload = {"name": validate_name(name), "token": validate_token(token)}
        body = {"action": LockAction.RELEASE, "organisation": org, "payload": payload}
        sent = self._send_once(_OP_RELEASE, "POST", self._command_url(), json=body)
        return parse_release(self._json(sent))

    # --- transport ------------------------------------------------------------------------------

    def _command_url(self) -> str:
        return f"{self._base_url}/api/structures/locks/_command"

    def _command_loop(self, op: str, body: dict[str, Any], request_id: str | None, parse: Callable[[object], _T]) -> _T:
        bearer = self._bearer()
        deadline = self._clock() + _COMMAND_DEADLINE_S
        state = _AttemptState()
        for attempt in range(1, _COMMAND_MAX_ATTEMPTS + 1):
            timeout = min(deadline - self._clock(), _ATTEMPT_TIMEOUT_S)
            sent = self._send(op, attempt, bearer, "POST", self._command_url(), (timeout, timeout), json=body)
            wait = self._retry_wait(op, sent, state, request_id)
            if wait is None:
                return parse(self._json(sent))
            state.note(sent)
            if attempt == _COMMAND_MAX_ATTEMPTS or wait >= deadline - self._clock():
                break
            self._sleep(wait)
        raise state.exhausted(request_id)

    def _retry_wait(self, op: str, sent: _Sent, state: _AttemptState, request_id: str | None) -> float | None:
        """Seconds to wait before retrying, ``None`` for a 200, or raise the final mapped error."""
        response = sent.response
        if response is None or response.status_code in (503, 504):
            return _RETRY_SLEEP_S
        if response.status_code == 200:
            return None
        if response.status_code == 429:
            return _rate_limit_wait(response)
        if response.status_code == 400 and state.ambiguous:
            # The earlier attempt may have applied; comand's 400 (request_id window or conflict) cannot say.
            raise LockOutcomeUnknown(request_id)
        raise _map_error(op, response, request_id)

    def _send_once(
        self,
        op: str,
        method: str,
        url: str,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> _Sent:
        sent = self._send(op, 1, self._bearer(), method, url, _SINGLE_SHOT_TIMEOUT, json=json, params=params)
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
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> _Sent:
        kwargs: dict[str, Any] = {
            "headers": {"Authorization": f"Bearer {bearer}"},
            "timeout": timeout,
            "allow_redirects": False,
        }
        if json is not None:
            kwargs["json"] = json
        if params is not None:
            kwargs["params"] = params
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


def _error(body: object) -> dict[str, Any]:
    error = body.get("error") if isinstance(body, dict) else None
    return error if isinstance(error, dict) else {}


def _error_fields(body: object) -> dict[str, Any]:
    """``error.details`` of comand's standard error envelope, or ``{}``."""
    details = _error(body).get("details")
    return details if isinstance(details, dict) else {}


def _error_code(body: object) -> str | None:
    code = _error_fields(body).get("code")
    return code if isinstance(code, str) else None


def _server_code(body: object) -> str | None:
    """The most specific code comand sent: ``details.code``, else ``error.type``."""
    error_type = _error(body).get("type")
    return _error_code(body) or (error_type if isinstance(error_type, str) else None)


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
    if status in (401, 403, 404):
        return LockAuthError("lock access refused by comand", status=status, code=_server_code(body))
    if status == 400:
        return _validation_error(_error_fields(body).get("field"))
    if status == 409:
        return _conflict_error(op, body, request_id)
    if status == 429:
        return LockRateLimited("lock service rate limit")
    if status >= 500:
        return _no_reply(op) if op not in (_OP_ACQUIRE, _OP_RENEW) else LockOutcomeUnknown(request_id)
    return LockError("unexpected reply from the lock service")


def _validation_error(field: object) -> LockValidationError:
    name = _FIELD_ALIASES.get(field, field) if isinstance(field, str) else None
    return LockValidationError(name if name in _KNOWN_FIELDS else "request")


def _conflict_error(op: str, body: object, request_id: str | None) -> LockError:
    code = _error_code(body)
    if code == "limit_exceeded":
        limit = _error_fields(body).get("field")
        return LockQuotaExceeded(limit if limit in _LIMITS else None)
    if code == "lease_ended" and op == _OP_ACQUIRE and request_id is not None:
        return LockLeaseEnded(request_id, _optional_timestamp(_error_fields(body).get("expires_at")))
    return LockError("unexpected reply from the lock service")


def _optional_timestamp(value: object) -> datetime | None:
    try:
        return parse_timestamp(value)
    except LockError:
        return None
