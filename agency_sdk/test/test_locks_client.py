"""Offline tests for LocksClient: the acquire send loop, single-shot is_held/release, error mapping and secrecy.

HTTP is a recorder (``FakeHttp``) or the shared ``stub_requests`` fixture; time is a ``FakeClock`` whose
``sleep`` advances it, so deadlines are exact and no test really waits. Scenario ids refer to test-plan.md.
"""

import logging
import threading
from datetime import UTC, datetime, timedelta

import pytest
import requests

from agency_sdk.delegates.locks_client import LocksClient
from agency_sdk.delegates.locks_dto import (
    LockAuthError,
    LockBackendUnavailable,
    LockError,
    LockLeaseEnded,
    LockOutcomeUnknown,
    LockQuotaExceeded,
    LockRateLimited,
    LockValidationError,
)
from agency_sdk.test.conftest import StubResponse

BASE = "https://comand.example"
COMMAND_URL = f"{BASE}/api/structures/locks/_command"
ORG = 2
NAME = "job-1"
TTL = timedelta(seconds=30)
RID = "0190a0b0-0000-7000-8000-000000000001"
EXPIRES = "2026-12-08T10:00:00.123Z"
CANARY_TOKEN = "CANARY-TOKEN-0001"
CANARY_BEARER = "CANARY-BEARER-0001"
CANARY_SECRET = "CANARY-SECRET-0001"
CANARY_NAME = "canary-name-0001"


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeHttp:
    """Records each call; replays queued replies. ``cost`` seconds pass per call (a timeout costs its timeout)."""

    def __init__(self, clock: FakeClock, cost: float = 0.0) -> None:
        self.clock = clock
        self.cost = cost
        self.calls: list[tuple[str, str, dict]] = []
        self.replies: list = []

    def reply(self, json_data=None, status: int = 200, headers: dict | None = None, body_error: bool = False):
        response = StubResponse(json_data=json_data, status_code=status, headers=headers)
        if body_error:
            response.json = _raise_value_error  # type: ignore[method-assign]
        self.replies.append(response)
        return self

    def fail(self, error: BaseException):
        self.replies.append(error)
        return self

    def __call__(self, method: str, url: str, **kwargs):
        self.calls.append((method, url, kwargs))
        reply = self.replies.pop(0)
        if isinstance(reply, requests.Timeout):
            self.clock.now += kwargs["timeout"][1]
            raise reply
        self.clock.now += self.cost
        if isinstance(reply, BaseException):
            raise reply
        return reply


def _raise_value_error():
    raise ValueError("not json")


class Bearer:
    def __init__(self, token: str = CANARY_BEARER, error: BaseException | None = None) -> None:
        self.token = token
        self.error = error
        self.calls = 0

    def bearer_token(self) -> str:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.token


def acquired(token: str = CANARY_TOKEN, replayed: bool = False) -> dict:
    payload = {"acquired": True, "token": token, "expires_at": EXPIRES, "replayed": replayed}
    return {"action": "acquire", "payload": payload}


NOT_ACQUIRED = {"action": "acquire", "payload": {"acquired": False}}


def error(code: str | None, error_type: str = "INVALID_PARAMS", **extra) -> dict:
    """comand's standard error envelope; ``code``/``extra`` go under ``error.details`` (absent when ``None``)."""
    body: dict = {"type": error_type, "req_uuid": "00000000-0000-4000-8000-000000000000", "message": "m"}
    if code is not None:
        body["details"] = {"code": code, **extra}
    return {"error": body}


TOO_MANY = error(None, "TOO_MANY_REQUESTS")


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def http(clock) -> FakeHttp:
    return FakeHttp(clock)


@pytest.fixture
def locks(http, clock) -> LocksClient:
    return LocksClient(token_supplier=Bearer(), base_url=BASE, http=http, clock=clock, sleep=clock.sleep)


def payloads(http: FakeHttp) -> list[dict]:
    return [kwargs["json"]["payload"] for _, _, kwargs in http.calls]


# --- TS-01 / TS-03: acquire happy paths -----------------------------------------------------------


def test_ts01_acquire_posts_command_and_returns_token(locks, http):
    http.reply(acquired())
    result = locks.try_acquire(ORG, NAME, TTL)
    assert len(http.calls) == 1
    method, url, kwargs = http.calls[0]
    assert (method, url) == ("POST", COMMAND_URL)
    body = kwargs["json"]
    assert set(body) == {"action", "organisation", "payload"}
    assert body["action"] == "acquire" and body["organisation"] == ORG
    assert body["payload"]["name"] == NAME and body["payload"]["ttl_ms"] == 30_000
    assert set(body["payload"]) == {"name", "ttl_ms", "request_id"}
    assert body["payload"]["request_id"][14] == "7"
    assert result.acquired and result.token == CANARY_TOKEN and not result.replayed
    assert result.expires_at == datetime(2026, 12, 8, 10, 0, 0, 123000, tzinfo=UTC)


def test_ts01_default_transport_is_requests_request_looked_up_at_call_time(stub_requests):
    stub_requests.queue(acquired())
    client = LocksClient(token_supplier=Bearer(), base_url=BASE + "/")
    result = client.try_acquire(ORG, NAME, TTL)
    assert result.acquired
    assert stub_requests.calls[0].method == "POST" and stub_requests.calls[0].url == COMMAND_URL


def test_ts01_caller_request_id_is_sent(locks, http):
    http.reply(acquired())
    locks.try_acquire(ORG, NAME, TTL, request_id=RID)
    assert payloads(http)[0]["request_id"] == RID


def test_ts03_refusal_is_final_without_retry(locks, http, clock):
    http.reply(NOT_ACQUIRED)
    result = locks.try_acquire(ORG, NAME, TTL)
    assert (result.acquired, result.token, result.expires_at, result.replayed) == (False, None, None, False)
    assert len(http.calls) == 1 and clock.sleeps == []


# --- TS-04..07, TS-21: validation before any call -------------------------------------------------


@pytest.mark.parametrize("ttl", [None, 0, -1, 30, "30s", timedelta(0), timedelta(hours=24, microseconds=1)])
def test_ts04_ts05_bad_ttl_makes_no_call(locks, http, ttl):
    with pytest.raises(LockValidationError) as info:
        locks.try_acquire(ORG, NAME, ttl)
    assert info.value.field == "ttl" and http.calls == []


def test_ts04_ttl_is_required(locks, http):
    with pytest.raises(LockValidationError) as info:
        locks.try_acquire(ORG, NAME)
    assert info.value.field == "ttl" and http.calls == []


@pytest.mark.parametrize("ttl, ms", [(timedelta(microseconds=400), 1), (timedelta(hours=24), 86_400_000)])
def test_ts05_ttl_ceiling_is_sent(locks, http, ttl, ms):
    http.reply(acquired())
    locks.try_acquire(ORG, NAME, ttl)
    assert payloads(http)[0]["ttl_ms"] == ms


@pytest.mark.parametrize("name", ["", "a" * 201, "job 1", "job.1", "job:1", "a/b", "jöb", "job\n"])
def test_ts06_bad_name_makes_no_call(locks, http, name):
    for call in (
        lambda: locks.try_acquire(ORG, name, TTL),
        lambda: locks.is_held(ORG, name),
        lambda: locks.release(ORG, name, "t"),
    ):
        with pytest.raises(LockValidationError) as info:
            call()
        assert info.value.field == "name"
    assert http.calls == []


@pytest.mark.parametrize("name", ["a", "Z" * 200])
def test_ts06_boundary_names_reach_comand(locks, http, name):
    http.reply(acquired())
    locks.try_acquire(ORG, name, TTL)
    assert payloads(http)[0]["name"] == name


@pytest.mark.parametrize("org", [None, "2", 2.0, True, [2]])
def test_ts23_bad_organisation_makes_no_call(locks, http, org):
    calls = (
        lambda: locks.try_acquire(org, NAME, TTL),
        lambda: locks.is_held(org, NAME),
        lambda: locks.release(org, NAME, "t"),
    )
    for call in calls:
        with pytest.raises(LockValidationError) as info:
            call()
        assert info.value.field == "organisation"
    assert http.calls == []


@pytest.mark.parametrize("rid", ["", RID.upper(), RID.replace("-", ""), "0190a0b0-0000-4000-8000-000000000001", 7])
def test_ts07_bad_request_id_makes_no_call(locks, http, rid):
    with pytest.raises(LockValidationError) as info:
        locks.try_acquire(ORG, NAME, TTL, request_id=rid)
    assert info.value.field == "request_id" and http.calls == []


@pytest.mark.parametrize("token", ["", "t" * 65, None, 5])
def test_ts07_ts21_bad_token_makes_no_call(locks, http, token):
    with pytest.raises(LockValidationError) as info:
        locks.release(ORG, NAME, token)
    assert info.value.field == "token" and http.calls == []


# --- TS-09..TS-13: retry loop ---------------------------------------------------------------------


def test_ts09_transport_errors_retry_with_same_request_id(locks, http):
    http.fail(requests.ConnectionError("down")).fail(requests.ConnectionError("down")).reply(acquired())
    assert locks.try_acquire(ORG, NAME, TTL).acquired
    ids = {p["request_id"] for p in payloads(http)}
    assert len(http.calls) == 3 and len(ids) == 1


def test_ts09_never_a_fourth_attempt(locks, http):
    for _ in range(3):
        http.fail(requests.ConnectionError("down"))
    http.reply(acquired())
    with pytest.raises(LockOutcomeUnknown):
        locks.try_acquire(ORG, NAME, TTL)
    assert len(http.calls) == 3


def test_ts10_all_503_is_backend_unavailable(locks, http, clock):
    for _ in range(3):
        http.reply(error("backend_unavailable"), status=503)
    with pytest.raises(LockBackendUnavailable):
        locks.try_acquire(ORG, NAME, TTL)
    assert len(http.calls) == 3
    assert clock.sleeps == [0.2, 0.2]


@pytest.mark.parametrize(
    "first",
    [requests.ReadTimeout("slow"), requests.ConnectionError("down"), (error("outcome_unknown"), 504)],
)
def test_ts10_any_ambiguous_attempt_makes_outcome_unknown(locks, http, first):
    if isinstance(first, tuple):
        http.reply(first[0], status=first[1])
    else:
        http.fail(first)
    http.reply(error("backend_unavailable"), status=503).reply(error("backend_unavailable"), status=503)
    with pytest.raises(LockOutcomeUnknown) as info:
        locks.try_acquire(ORG, NAME, TTL, request_id=RID)
    assert info.value.request_id == RID


def test_ts10_timeouts_shrink_to_time_left_and_stop_at_deadline(locks, http, clock):
    start = clock.now
    for _ in range(3):
        http.fail(requests.ReadTimeout("slow"))
    with pytest.raises(LockOutcomeUnknown):
        locks.try_acquire(ORG, NAME, TTL)
    timeouts = [kwargs["timeout"] for _, _, kwargs in http.calls]
    assert timeouts[0] == (2.0, 2.0) and timeouts[1] == (2.0, 2.0)
    assert timeouts[2] == pytest.approx((0.6, 0.6))
    assert clock.sleeps == [0.2, 0.2]
    assert clock.now - start == pytest.approx(5.0)


def test_ts10_no_attempt_starts_after_the_deadline(http, clock):
    http.cost = 2.4
    client = LocksClient(token_supplier=Bearer(), base_url=BASE, http=http, clock=clock, sleep=clock.sleep)
    for _ in range(3):
        http.reply(error("backend_unavailable"), status=503)
    with pytest.raises(LockBackendUnavailable):
        client.try_acquire(ORG, NAME, TTL)
    assert len(http.calls) == 2
    assert clock.sleeps == [0.2]


@pytest.mark.parametrize(
    "status, body, exc",
    [
        (400, error("validation_error", field="ttl"), LockValidationError),
        (401, error("unauthenticated"), LockAuthError),
        (403, error("forbidden", "NO_AUTH"), LockAuthError),
        (404, error(None, "NOT_FOUND"), LockAuthError),
        (409, error("limit_exceeded", field="scope"), LockQuotaExceeded),
        (409, error("lease_ended"), LockLeaseEnded),
        (500, None, LockOutcomeUnknown),
        (502, None, LockOutcomeUnknown),
    ],
)
def test_ts11_final_statuses_make_one_call(locks, http, clock, status, body, exc):
    http.reply(body, status=status)
    with pytest.raises(exc):
        locks.try_acquire(ORG, NAME, TTL, request_id=RID)
    assert len(http.calls) == 1 and clock.sleeps == []


def test_ts11_other_5xx_carries_request_id(locks, http):
    http.reply(None, status=500)
    with pytest.raises(LockOutcomeUnknown) as info:
        locks.try_acquire(ORG, NAME, TTL, request_id=RID)
    assert info.value.request_id == RID


def test_ts11_read_timeout_is_retried(locks, http):
    http.fail(requests.ReadTimeout("slow")).reply(acquired())
    assert locks.try_acquire(ORG, NAME, TTL).acquired
    assert len(http.calls) == 2


def test_ts12_replayed_success_passes_through(locks, http):
    http.fail(requests.ReadTimeout("slow")).reply(acquired(replayed=True))
    result = locks.try_acquire(ORG, NAME, TTL)
    assert result.acquired and result.replayed and result.token == CANARY_TOKEN
    assert len({p["request_id"] for p in payloads(http)}) == 1


def test_ts13_lease_ended_as_comand_sends_it_has_no_expiry(locks, http):
    http.fail(requests.ReadTimeout("slow")).reply(error("lease_ended"), status=409)
    with pytest.raises(LockLeaseEnded) as info:
        locks.try_acquire(ORG, NAME, TTL, request_id=RID)
    assert info.value.request_id == RID and info.value.expires_at is None


def test_ts13_lease_ended_expiry_is_parsed_when_present(locks, http):
    http.reply(error("lease_ended", expires_at=EXPIRES), status=409)
    with pytest.raises(LockLeaseEnded) as info:
        locks.try_acquire(ORG, NAME, TTL, request_id=RID)
    assert info.value.expires_at == datetime(2026, 12, 8, 10, 0, 0, 123000, tzinfo=UTC)


@pytest.mark.parametrize("expires_at", ["not-a-time", 5, "2026-12-08T10:00:00"])
def test_ts13_lease_ended_bad_expiry_is_dropped(locks, http, expires_at):
    http.reply(error("lease_ended", expires_at=expires_at), status=409)
    with pytest.raises(LockLeaseEnded) as info:
        locks.try_acquire(ORG, NAME, TTL, request_id=RID)
    assert info.value.expires_at is None


# --- TS-14: the error table, per method -----------------------------------------------------------

ERROR_TABLE = [
    (400, error("validation_error", field="name"), LockValidationError, "name"),
    (400, error("validation_error", field="ttl_ms"), LockValidationError, "ttl"),
    (400, error("validation_error", field="token"), LockValidationError, "token"),
    (400, error("validation_error", field="request_id"), LockValidationError, "request_id"),
    (400, error("validation_error", field="organisation"), LockValidationError, "organisation"),
    (400, error("validation_error", field="action"), LockValidationError, "request"),
    (400, error("validation_error", field="payload"), LockValidationError, "request"),
    (400, error("validation_error", field="body"), LockValidationError, "request"),
    (400, error("validation_error"), LockValidationError, "request"),
    (400, None, LockValidationError, "request"),
    (401, error(None, "NO_AUTH"), LockAuthError, None),
    (403, error("forbidden", "NO_AUTH"), LockAuthError, None),
    (404, error(None, "NOT_FOUND"), LockAuthError, None),
    (409, error("limit_exceeded", field="scope"), LockQuotaExceeded, None),
    (409, error("limit_exceeded", field="global"), LockQuotaExceeded, None),
]


@pytest.mark.parametrize("status, body, exc, field", ERROR_TABLE)
def test_ts14_error_table_acquire(locks, http, status, body, exc, field):
    http.reply(body, status=status)
    with pytest.raises(exc) as info:
        locks.try_acquire(ORG, NAME, TTL)
    if field:
        assert info.value.field == field


@pytest.mark.parametrize("status, body, exc, field", ERROR_TABLE)
def test_ts14_error_table_release(locks, http, status, body, exc, field):
    http.reply(body, status=status)
    with pytest.raises(exc):
        locks.release(ORG, NAME, "tok")
    assert len(http.calls) == 1


@pytest.mark.parametrize("limit", ["scope", "global"])
def test_ts14_limit_exceeded_names_the_limit_and_is_not_retried(locks, http, clock, limit):
    http.reply(error("limit_exceeded", field=limit), status=409)
    with pytest.raises(LockQuotaExceeded) as info:
        locks.try_acquire(ORG, NAME, TTL)
    assert info.value.limit == limit
    assert len(http.calls) == 1 and clock.sleeps == []


def test_ts14_limit_exceeded_with_unknown_field_has_no_limit(locks, http):
    http.reply(error("limit_exceeded", field="planet"), status=409)
    with pytest.raises(LockQuotaExceeded) as info:
        locks.try_acquire(ORG, NAME, TTL)
    assert info.value.limit is None


@pytest.mark.parametrize("code", ["quota_exceeded", "capacity_exceeded", "rate_limited", "request_id_conflict"])
def test_ts14_retired_codes_are_not_recognised(locks, http, code):
    http.reply(error(code), status=409)
    with pytest.raises(LockError) as info:
        locks.try_acquire(ORG, NAME, TTL)
    assert type(info.value) is LockError


def test_ts14_flat_error_bodies_are_not_read(locks, http):
    http.reply({"code": "limit_exceeded", "field": "scope"}, status=409)
    with pytest.raises(LockError) as info:
        locks.try_acquire(ORG, NAME, TTL)
    assert type(info.value) is LockError


def test_ts14_unknown_409_is_unexpected(locks, http):
    http.reply(error("something_new"), status=409)
    with pytest.raises(LockError) as info:
        locks.try_acquire(ORG, NAME, TTL)
    assert type(info.value) is LockError


def test_ts14_lease_ended_on_release_is_unexpected(locks, http):
    http.reply(error("lease_ended", expires_at=EXPIRES), status=409)
    with pytest.raises(LockError) as info:
        locks.release(ORG, NAME, "tok")
    assert type(info.value) is LockError


# --- TS-15: spoofed or unexpected bodies ----------------------------------------------------------


@pytest.mark.parametrize(
    "status, body, body_error",
    [
        (200, {"action": "acquire", "payload": {"acquired": True, "expires_at": EXPIRES, "replayed": False}}, False),
        (200, {"acquired": True, "token": "t", "expires_at": EXPIRES, "replayed": False}, False),
        (200, {"action": "release", "payload": {"acquired": False}}, False),
        (200, {"weird": True}, False),
        (200, None, True),
        (307, None, False),
        (302, {"acquired": True}, False),
        (418, None, False),
    ],
)
def test_ts15_unexpected_replies_raise_lock_error(locks, http, status, body, body_error):
    http.reply(body, status=status, body_error=body_error)
    with pytest.raises(LockError) as info:
        locks.try_acquire(ORG, NAME, TTL)
    assert type(info.value) is LockError
    assert len(http.calls) == 1


# --- TS-16: 429 TOO_MANY_REQUESTS --------------------------------------------------------------------


def rate_limited(http: FakeHttp, retry_after: str | None = "1"):
    headers = {"Retry-After": retry_after} if retry_after is not None else None
    return http.reply(TOO_MANY, status=429, headers=headers)


def test_ts16_rate_limited_waits_retry_after_and_retries(locks, http, clock):
    rate_limited(http, "1").reply(acquired())
    assert locks.try_acquire(ORG, NAME, TTL).acquired
    assert clock.sleeps == [1.0]
    assert len({p["request_id"] for p in payloads(http)}) == 1


@pytest.mark.parametrize("header", [None, "soon", "Wed, 09 Dec 2026 10:00:00 GMT", "nan"])
def test_ts16_missing_or_garbage_retry_after_defaults_to_one_second(locks, http, clock, header):
    rate_limited(http, header).reply(acquired())
    locks.try_acquire(ORG, NAME, TTL)
    assert clock.sleeps == [1.0]


def test_ts16_retry_after_capped_at_five_then_stops_when_it_exceeds_time_left(http, clock):
    http.cost = 0.1
    client = LocksClient(token_supplier=Bearer(), base_url=BASE, http=http, clock=clock, sleep=clock.sleep)
    rate_limited(http, "6")
    with pytest.raises(LockRateLimited):
        client.try_acquire(ORG, NAME, TTL)
    assert clock.sleeps == [] and len(http.calls) == 1


def test_ts16_wait_longer_than_time_left_raises_at_once(http, clock):
    http.cost = 2.0
    client = LocksClient(token_supplier=Bearer(), base_url=BASE, http=http, clock=clock, sleep=clock.sleep)
    rate_limited(http, "1")
    rate_limited(http, "3")
    with pytest.raises(LockRateLimited):
        client.try_acquire(ORG, NAME, TTL)
    assert clock.sleeps == [1.0] and len(http.calls) == 2


def test_ts16_rate_limits_count_toward_three_attempts(locks, http, clock):
    for _ in range(3):
        rate_limited(http, "0")
    with pytest.raises(LockRateLimited):
        locks.try_acquire(ORG, NAME, TTL)
    assert len(http.calls) == 3 and clock.sleeps == [0.0, 0.0]


def test_ts16_earlier_ambiguous_attempt_makes_outcome_unknown(locks, http):
    http.fail(requests.ReadTimeout("slow"))
    rate_limited(http, "5")
    with pytest.raises(LockOutcomeUnknown) as info:
        locks.try_acquire(ORG, NAME, TTL, request_id=RID)
    assert info.value.request_id == RID


def test_ts16_503_then_rate_limit_exhaustion_is_rate_limited(locks, http):
    http.reply(error("backend_unavailable"), status=503)
    rate_limited(http, "0")
    rate_limited(http, "0")
    with pytest.raises(LockRateLimited):
        locks.try_acquire(ORG, NAME, TTL)


# --- TS-17 / TS-39: is_held -----------------------------------------------------------------------


@pytest.mark.parametrize("held", [True, False])
def test_ts17_is_held_sends_one_get(locks, http, held):
    http.reply({"held": held})
    assert locks.is_held(ORG, NAME) is held
    method, url, kwargs = http.calls[0]
    assert (method, url) == ("GET", f"{BASE}/api/structures/locks/{NAME}")
    assert kwargs["params"] == {"o": ORG} and "json" not in kwargs
    assert kwargs["timeout"] == (2, 5)


@pytest.mark.parametrize(
    "reply, exc",
    [
        (requests.ConnectionError("down"), LockBackendUnavailable),
        (requests.ReadTimeout("slow"), LockBackendUnavailable),
        ((503, None), LockBackendUnavailable),
        ((504, None), LockBackendUnavailable),
        ((500, None), LockBackendUnavailable),
        ((503, error("backend_unavailable", "SERVICE_ERROR")), LockBackendUnavailable),
        ((404, error(None, "NOT_FOUND")), LockAuthError),
        ((401, error(None, "NO_AUTH")), LockAuthError),
        ((403, error("forbidden", "NO_AUTH")), LockAuthError),
        ((429, TOO_MANY), LockRateLimited),
        ((400, error("validation_error", field="name")), LockValidationError),
        ((200, {"held": "yes"}), LockError),
        ((200, {"action": "is_held", "payload": {"held": True}}), LockError),
    ],
)
def test_ts39_is_held_error_map_single_attempt(locks, http, clock, reply, exc):
    if isinstance(reply, tuple):
        http.reply(reply[1], status=reply[0])
    else:
        http.fail(reply)
    with pytest.raises(exc):
        locks.is_held(ORG, NAME)
    assert len(http.calls) == 1 and clock.sleeps == []


# --- TS-18..TS-20: release ------------------------------------------------------------------------


def test_ts18_release_posts_once_and_returns_true(locks, http):
    http.reply({"action": "release", "payload": {"released": True}})
    assert locks.release(ORG, NAME, CANARY_TOKEN) is True
    method, url, kwargs = http.calls[0]
    assert (method, url) == ("POST", COMMAND_URL)
    assert kwargs["json"] == {
        "action": "release",
        "organisation": ORG,
        "payload": {"name": NAME, "token": CANARY_TOKEN},
    }
    assert kwargs["timeout"] == (2, 5)


def test_ts19_release_false_is_not_an_error(locks, http):
    http.reply({"action": "release", "payload": {"released": False}})
    assert locks.release(ORG, NAME, "wrong") is False


@pytest.mark.parametrize(
    "reply, exc",
    [
        (requests.ReadTimeout("slow"), LockOutcomeUnknown),
        (requests.ConnectionError("down"), LockOutcomeUnknown),
        ((503, error("backend_unavailable")), LockOutcomeUnknown),
        ((504, error("outcome_unknown")), LockOutcomeUnknown),
        ((500, None), LockOutcomeUnknown),
        ((429, TOO_MANY), LockRateLimited),
        ((409, error("limit_exceeded", field="scope")), LockQuotaExceeded),
        ((409, error("lease_ended")), LockError),
    ],
)
def test_ts20_release_failures_are_never_retried(locks, http, clock, reply, exc):
    if isinstance(reply, tuple):
        http.reply(reply[1], status=reply[0])
    else:
        http.fail(reply)
    with pytest.raises(exc) as info:
        locks.release(ORG, NAME, "tok")
    assert len(http.calls) == 1 and clock.sleeps == []
    if exc is LockOutcomeUnknown:
        assert info.value.request_id is None


# --- TS-22: secrecy -------------------------------------------------------------------------------


def _assert_clean(err: BaseException, *canaries: str) -> None:
    for text in (str(err), repr(err), repr(err.args)):
        for canary in canaries:
            assert canary not in text
    assert err.__cause__ is None and err.__context__ is None


def test_ts22_success_logs_and_result_hold_no_secrets(locks, http, caplog):
    caplog.set_level(logging.DEBUG)
    http.reply(acquired())
    result = locks.try_acquire(ORG, CANARY_NAME, TTL, request_id=RID)
    assert CANARY_TOKEN not in repr(result) and CANARY_TOKEN not in str(result.model_dump())
    assert caplog.records, "attempts are logged at DEBUG"
    for canary in (CANARY_TOKEN, CANARY_BEARER, CANARY_NAME, RID):
        assert canary not in caplog.text
    assert all(record.levelno == logging.DEBUG for record in caplog.records)


@pytest.mark.parametrize("status", [400, 409, 429, 500, 503])
def test_ts22_error_bodies_echoing_token_never_leak(locks, http, caplog, status):
    caplog.set_level(logging.DEBUG)
    details = {"code": "validation_error", "field": CANARY_TOKEN, "token": CANARY_TOKEN}
    echo = {"error": {"type": "INVALID_PARAMS", "message": CANARY_TOKEN, "details": details}}
    for _ in range(3):
        http.reply(echo, status=status)
    with pytest.raises(LockError) as info:
        locks.release(ORG, CANARY_NAME, CANARY_TOKEN)
    _assert_clean(info.value, CANARY_TOKEN, CANARY_BEARER, CANARY_NAME)
    for canary in (CANARY_TOKEN, CANARY_BEARER, CANARY_NAME):
        assert canary not in caplog.text


@pytest.mark.parametrize(
    "failure",
    [
        requests.ConnectionError(f"connect to {CANARY_SECRET} {CANARY_BEARER}"),
        requests.ReadTimeout(f"read {CANARY_BEARER}"),
    ],
)
def test_ts22_transport_errors_are_not_chained(locks, http, failure):
    for _ in range(3):
        http.fail(failure)
    with pytest.raises(LockOutcomeUnknown) as info:
        locks.try_acquire(ORG, CANARY_NAME, TTL)
    _assert_clean(info.value, CANARY_SECRET, CANARY_BEARER, CANARY_NAME)


def test_ts22_parse_errors_are_not_chained(locks, http):
    http.reply(None, body_error=True)
    with pytest.raises(LockError) as info:
        locks.is_held(ORG, CANARY_NAME)
    _assert_clean(info.value, CANARY_NAME)


def test_ts22_failing_token_fetch_leaks_nothing(http, caplog):
    caplog.set_level(logging.DEBUG)
    bad = requests.HTTPError(f"401 for client_secret={CANARY_SECRET}", response=StubResponse(status_code=401))
    client = LocksClient(token_supplier=Bearer(error=bad), base_url=BASE, http=http)
    with pytest.raises(LockAuthError) as info:
        client.try_acquire(ORG, CANARY_NAME, TTL)
    _assert_clean(info.value, CANARY_SECRET, CANARY_NAME)
    assert CANARY_SECRET not in caplog.text


# --- TS-23 / TS-41: headers, org, transport safety ------------------------------------------------


def test_ts23_ts41_every_call_sends_bearer_and_org_no_redirects(locks, http):
    http.reply(acquired()).reply({"held": True}).reply({"action": "release", "payload": {"released": True}})
    locks.try_acquire(ORG, NAME, TTL)
    locks.is_held(ORG, NAME)
    locks.release(ORG, NAME, "tok")
    for _, url, kwargs in http.calls:
        assert kwargs["headers"]["Authorization"] == f"Bearer {CANARY_BEARER}"
        assert kwargs["allow_redirects"] is False
        assert kwargs.get("verify", True) is not False
        assert "?" not in url
        if "json" in kwargs:
            assert kwargs["json"]["organisation"] == ORG and "params" not in kwargs
            assert "organisation" not in kwargs["json"]["payload"]
        else:
            assert kwargs["params"] == {"o": ORG}


def test_ts23_org_is_never_read_from_the_token(http, clock):
    http.reply({"held": False})
    client = LocksClient(token_supplier=Bearer(token="h.eyJvcmciOjk5fQ.s"), base_url=BASE, http=http, clock=clock)
    client.is_held(7, NAME)
    assert http.calls[0][2]["params"] == {"o": 7}


@pytest.mark.parametrize("status", [401, 403])
def test_ts23_auth_refusal_after_one_call(locks, http, status):
    http.reply(error(None, "NO_AUTH"), status=status)
    with pytest.raises(LockAuthError):
        locks.try_acquire(ORG, NAME, TTL)
    assert len(http.calls) == 1


def test_ts41_plain_http_base_url_used_as_given(http, clock):
    client = LocksClient(token_supplier=Bearer(), base_url="http://localhost:9003", http=http, clock=clock)
    http.reply({"held": False})
    client.is_held(ORG, NAME)
    assert http.calls[0][1] == f"http://localhost:9003/api/structures/locks/{NAME}"


# --- TS-42: bearer fetch failure ------------------------------------------------------------------


@pytest.mark.parametrize(
    "failure, exc",
    [
        (requests.HTTPError("401", response=StubResponse(status_code=401)), LockAuthError),
        (requests.HTTPError("400", response=StubResponse(status_code=400)), LockAuthError),
        (requests.HTTPError("503", response=StubResponse(status_code=503)), LockBackendUnavailable),
        (requests.ConnectionError("idp down"), LockBackendUnavailable),
        (KeyError("access_token"), LockBackendUnavailable),
    ],
)
def test_ts42_token_fetch_failure_maps_and_makes_no_call(http, clock, failure, exc):
    bearer = Bearer(error=failure)
    client = LocksClient(token_supplier=bearer, base_url=BASE, http=http, clock=clock, sleep=clock.sleep)
    for call in (
        lambda: client.try_acquire(ORG, NAME, TTL),
        lambda: client.is_held(ORG, NAME),
        lambda: client.release(ORG, NAME, "t"),
    ):
        with pytest.raises(exc) as info:
            call()
        assert info.value.__context__ is None
    assert http.calls == [] and clock.sleeps == []


def test_ts42_bearer_fetched_once_per_acquire(http, clock):
    bearer = Bearer()
    client = LocksClient(token_supplier=bearer, base_url=BASE, http=http, clock=clock, sleep=clock.sleep)
    http.fail(requests.ConnectionError("x")).fail(requests.ConnectionError("x")).reply(acquired())
    client.try_acquire(ORG, NAME, TTL)
    assert bearer.calls == 1


# --- TS-37: retry storm ---------------------------------------------------------------------------


def test_ts37_concurrent_acquires_against_503_stay_bounded():
    lock = threading.Lock()
    calls: list[str] = []
    sleeps: list[float] = []

    def always_503(method, url, **kwargs):
        with lock:
            calls.append(kwargs["json"]["payload"]["request_id"])
        return StubResponse(json_data=error("backend_unavailable"), status_code=503)

    def record_sleep(seconds):
        with lock:
            sleeps.append(seconds)

    client = LocksClient(token_supplier=Bearer(), base_url=BASE, http=always_503, sleep=record_sleep)
    errors: list[BaseException] = []

    def worker():
        try:
            client.try_acquire(ORG, NAME, TTL)
        except LockError as err:
            errors.append(err)

    threads = [threading.Thread(target=worker) for _ in range(50)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(errors) == 50 and all(isinstance(err, LockBackendUnavailable) for err in errors)
    assert len(calls) <= 150
    assert all(count <= 3 for count in (calls.count(rid) for rid in set(calls)))
    assert set(sleeps) == {0.2} and len(sleeps) <= 100


# --- LockAuthError keeps status and code (TS-14) ---------------------------------------------------


@pytest.mark.parametrize(
    "status, body, code",
    [
        (403, error("forbidden", "NO_AUTH"), "forbidden"),
        (404, error(None, "NOT_FOUND"), "NOT_FOUND"),
        (401, error(None, "NO_AUTH"), "NO_AUTH"),
        (404, None, None),
    ],
)
def test_ts14_auth_error_carries_status_and_server_code(locks, http, status, body, code):
    http.reply(body, status=status)
    with pytest.raises(LockAuthError) as info:
        locks.is_held(ORG, NAME)
    assert (info.value.status, info.value.code) == (status, code)


# --- TS-44 / TS-45: renew -------------------------------------------------------------------------


def renewed(expires: str = EXPIRES) -> dict:
    return {"action": "renew", "payload": {"renewed": True, "expires_at": expires}}


def test_ts44_renew_posts_command_and_returns_new_expiry(locks, http):
    http.reply(renewed())
    result = locks.renew(ORG, NAME, CANARY_TOKEN, timedelta(seconds=60))
    assert result.renewed is True
    assert result.expires_at == datetime(2026, 12, 8, 10, 0, 0, 123000, tzinfo=UTC)
    method, url, kwargs = http.calls[0]
    assert (method, url) == ("POST", COMMAND_URL)
    assert kwargs["json"] == {
        "action": "renew",
        "organisation": ORG,
        "payload": {"name": NAME, "token": CANARY_TOKEN, "ttl_ms": 60_000},
    }
    assert kwargs["timeout"] == (2.0, 2.0) and kwargs["allow_redirects"] is False


def test_ts44_wrong_or_expired_token_is_not_renewed(locks, http):
    http.reply({"action": "renew", "payload": {"renewed": False}})
    result = locks.renew(ORG, NAME, "0" * 32, timedelta(seconds=60))
    assert (result.renewed, result.expires_at) == (False, None)
    assert len(http.calls) == 1


@pytest.mark.parametrize(
    "args, field",
    [
        ((None, NAME, "t", TTL), "organisation"),
        ((ORG, "a.b", "t", TTL), "name"),
        ((ORG, NAME, "", TTL), "token"),
        ((ORG, NAME, "t" * 65, TTL), "token"),
        ((ORG, NAME, "t", None), "ttl"),
        ((ORG, NAME, "t", timedelta(0)), "ttl"),
        ((ORG, NAME, "t", timedelta(hours=24, microseconds=1)), "ttl"),
    ],
)
def test_ts44_renew_validates_before_any_call(locks, http, args, field):
    with pytest.raises(LockValidationError) as info:
        locks.renew(*args)
    assert info.value.field == field and http.calls == []


def test_ts44_renew_result_hides_nothing_secret(locks, http, caplog):
    caplog.set_level(logging.DEBUG)
    http.reply(renewed())
    result = locks.renew(ORG, CANARY_NAME, CANARY_TOKEN, TTL)
    assert CANARY_TOKEN not in repr(result) and CANARY_TOKEN not in caplog.text and CANARY_NAME not in caplog.text


def test_ts45_lost_renew_reply_is_retried_with_the_same_body(locks, http, clock):
    http.reply(error("outcome_unknown", "SERVICE_ERROR"), status=504).reply(renewed())
    assert locks.renew(ORG, NAME, CANARY_TOKEN, TTL).renewed is True
    bodies = [kwargs["json"] for _, _, kwargs in http.calls]
    assert len(bodies) == 2 and bodies[0] == bodies[1]
    assert clock.sleeps == [0.2]


def test_ts45_renew_all_503_is_backend_unavailable(locks, http):
    for _ in range(3):
        http.reply(error("backend_unavailable", "SERVICE_ERROR"), status=503)
    with pytest.raises(LockBackendUnavailable):
        locks.renew(ORG, NAME, "t", TTL)
    assert len(http.calls) == 3


@pytest.mark.parametrize("first", [requests.ReadTimeout("slow"), (error("outcome_unknown"), 504)])
def test_ts45_renew_ambiguous_then_exhausted_is_outcome_unknown(locks, http, first):
    if isinstance(first, tuple):
        http.reply(first[0], status=first[1])
    else:
        http.fail(first)
    http.reply(error("backend_unavailable"), status=503).reply(error("backend_unavailable"), status=503)
    with pytest.raises(LockOutcomeUnknown) as info:
        locks.renew(ORG, NAME, "t", TTL)
    assert info.value.request_id is None


def test_ts45_renew_429_honours_retry_after(locks, http, clock):
    rate_limited(http, "1").reply(renewed())
    assert locks.renew(ORG, NAME, "t", TTL).renewed
    assert clock.sleeps == [1.0]


@pytest.mark.parametrize(
    "status, body, exc",
    [
        (409, error("lease_ended"), LockError),
        (409, error("limit_exceeded", field="scope"), LockQuotaExceeded),
        (403, error("forbidden", "NO_AUTH"), LockAuthError),
        (400, error("validation_error", field="ttl_ms"), LockValidationError),
    ],
)
def test_ts45_renew_final_errors_make_one_call(locks, http, clock, status, body, exc):
    http.reply(body, status=status)
    with pytest.raises(exc):
        locks.renew(ORG, NAME, "t", TTL)
    assert len(http.calls) == 1 and clock.sleeps == []


def test_ts45_renew_lease_ended_is_not_lock_lease_ended(locks, http):
    http.reply(error("lease_ended"), status=409)
    with pytest.raises(LockError) as info:
        locks.renew(ORG, NAME, "t", TTL)
    assert type(info.value) is LockError


# --- TS-46: a 400 after a lost reply --------------------------------------------------------------


@pytest.mark.parametrize("first", [requests.ReadTimeout("slow"), (error("outcome_unknown", "SERVICE_ERROR"), 504)])
def test_ts46_acquire_400_after_lost_reply_is_outcome_unknown(locks, http, first):
    if isinstance(first, tuple):
        http.reply(first[0], status=first[1])
    else:
        http.fail(first)
    http.reply(error("validation_error", field="request_id"), status=400)
    with pytest.raises(LockOutcomeUnknown) as info:
        locks.try_acquire(ORG, NAME, TTL, request_id=RID)
    assert info.value.request_id == RID
    assert len(http.calls) == 2


@pytest.mark.parametrize("first", [requests.ReadTimeout("slow"), (error("outcome_unknown", "SERVICE_ERROR"), 504)])
def test_ts46_renew_400_after_lost_reply_is_outcome_unknown(locks, http, first):
    if isinstance(first, tuple):
        http.reply(first[0], status=first[1])
    else:
        http.fail(first)
    http.reply(error("validation_error", field="token"), status=400)
    with pytest.raises(LockOutcomeUnknown) as info:
        locks.renew(ORG, NAME, "t", TTL)
    assert info.value.request_id is None


def test_ts46_acquire_400_on_first_attempt_is_validation_error(locks, http):
    http.reply(error("validation_error", field="request_id"), status=400)
    with pytest.raises(LockValidationError) as info:
        locks.try_acquire(ORG, NAME, TTL, request_id=RID)
    assert info.value.field == "request_id"


def test_ts46_400_after_only_503s_is_validation_error(locks, http):
    http.reply(error("backend_unavailable", "SERVICE_ERROR"), status=503)
    http.reply(error("validation_error", field="request_id"), status=400)
    with pytest.raises(LockValidationError) as info:
        locks.try_acquire(ORG, NAME, TTL, request_id=RID)
    assert info.value.field == "request_id"


def test_ts46_renew_400_on_first_attempt_is_validation_error(locks, http):
    http.reply(error("validation_error", field="token"), status=400)
    with pytest.raises(LockValidationError) as info:
        locks.renew(ORG, NAME, "t", TTL)
    assert info.value.field == "token"
