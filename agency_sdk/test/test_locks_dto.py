"""Offline tests for the lock DTOs, validators, UUIDv7 and reply parser (locks_dto.py)."""

import re
from datetime import UTC, datetime, timedelta

import pydantic
import pytest
import requests

from agency_sdk.delegates import locks_dto as dto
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
)

CANARY_TOKEN = "CANARY-TOKEN-0001"
UUID7_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")


# --- exception tree -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cls",
    [
        LockValidationError,
        LockAuthError,
        LockQuotaExceeded,
        LockRateLimited,
        LockBackendUnavailable,
        LockOutcomeUnknown,
        LockLeaseEnded,
    ],
)
def test_every_lock_error_derives_from_lock_error_not_http_error(cls):
    assert issubclass(cls, LockError)
    assert issubclass(LockError, Exception)
    assert not issubclass(cls, requests.HTTPError)


def test_exception_attributes():
    assert LockValidationError("ttl").field == "ttl"
    assert LockOutcomeUnknown("rid").request_id == "rid"
    assert LockOutcomeUnknown(None).request_id is None
    when = datetime(2026, 12, 8, tzinfo=UTC)
    ended = LockLeaseEnded("rid", when)
    assert (ended.request_id, ended.expires_at) == ("rid", when)
    assert LockLeaseEnded("rid").expires_at is None
    assert LockLeaseEnded("rid", None).expires_at is None
    assert LockQuotaExceeded("scope").limit == "scope"
    assert LockQuotaExceeded(None).limit is None
    auth = LockAuthError("denied", status=404, code="NOT_FOUND")
    assert (auth.status, auth.code) == (404, "NOT_FOUND")
    assert (LockAuthError("idp").status, LockAuthError("idp").code) == (None, None)


def test_outcome_unknown_message_omits_request_id():
    err = LockOutcomeUnknown("0190a0b0-0000-7000-8000-000000000000")
    assert "0190a0b0" not in str(err)
    assert "0190a0b0" not in repr(err)


def test_action_constants_reserve_renew():
    assert (LockAction.ACQUIRE, LockAction.RELEASE, LockAction.RENEW) == ("acquire", "release", "renew")


# --- AcquireResult redaction ----------------------------------------------------------------------


def test_acquire_result_hides_token_from_repr_str_and_dump():
    result = AcquireResult(acquired=True, token=CANARY_TOKEN, expires_at=datetime.now(UTC), replayed=False)
    assert result.token == CANARY_TOKEN
    assert CANARY_TOKEN not in repr(result)
    assert CANARY_TOKEN not in str(result)
    assert CANARY_TOKEN not in str(result.model_dump())
    assert CANARY_TOKEN not in result.model_dump_json()


def test_acquire_result_hides_token_from_validation_errors():
    with pytest.raises(pydantic.ValidationError) as info:
        AcquireResult(acquired="not-a-bool-" + CANARY_TOKEN, token=CANARY_TOKEN)  # type: ignore[arg-type]
    assert CANARY_TOKEN not in str(info.value)


# --- validators -----------------------------------------------------------------------------------


@pytest.mark.parametrize("ttl", [None, 0, -1, 30, "30s", 30.0, timedelta(0), timedelta(seconds=-1)])
def test_ttl_rejected(ttl):
    with pytest.raises(LockValidationError) as info:
        dto.ttl_to_ms(ttl)
    assert info.value.field == "ttl"


@pytest.mark.parametrize(
    "ttl, expected",
    [
        (timedelta(microseconds=400), 1),
        (timedelta(milliseconds=1), 1),
        (timedelta(microseconds=1001), 2),
        (timedelta(seconds=30), 30_000),
        (timedelta(hours=24), 86_400_000),
    ],
)
def test_ttl_ceiling(ttl, expected):
    assert dto.ttl_to_ms(ttl) == expected


def test_ttl_over_24h_rejected():
    with pytest.raises(LockValidationError) as info:
        dto.ttl_to_ms(timedelta(hours=24, microseconds=1))
    assert info.value.field == "ttl"


@pytest.mark.parametrize("name", ["", "a" * 201, "job 1", "job.1", "job:1", "job/1", "jöb", "job\n", None, 42, b"job"])
def test_name_rejected(name):
    with pytest.raises(LockValidationError) as info:
        dto.validate_name(name)
    assert info.value.field == "name"


@pytest.mark.parametrize("name", ["a", "Z" * 200, "job-1_A9"])
def test_name_accepted(name):
    assert dto.validate_name(name) == name


@pytest.mark.parametrize("token", ["", "t" * 65, None, 7, b"tok"])
def test_token_rejected(token):
    with pytest.raises(LockValidationError) as info:
        dto.validate_token(token)
    assert info.value.field == "token"


@pytest.mark.parametrize("token", ["t", "t" * 64])
def test_token_accepted(token):
    assert dto.validate_token(token) == token


@pytest.mark.parametrize(
    "rid",
    [
        "",
        "0190A0B0-0000-7000-8000-000000000000",  # uppercase
        "0190a0b000007000800000000000000",  # unhyphenated
        "0190a0b0-0000-4000-8000-000000000000",  # UUIDv4
        "0190a0b0-0000-7000-c000-000000000000",  # wrong variant
        None,
        123,
    ],
)
def test_request_id_rejected(rid):
    with pytest.raises(LockValidationError) as info:
        dto.validate_request_id(rid)
    assert info.value.field == "request_id"


def test_request_id_accepted():
    rid = "0190a0b0-0000-7000-8000-000000000000"
    assert dto.validate_request_id(rid) == rid


# --- UUIDv7 (TS-08) -------------------------------------------------------------------------------


def test_uuid7_is_canonical_and_unique():
    ids = [dto._uuid7() for _ in range(1000)]
    assert len(set(ids)) == 1000
    for value in ids:
        assert UUID7_RE.fullmatch(value), value
        dto.validate_request_id(value)


def test_uuid7_carries_current_millisecond_timestamp():
    before = int(datetime.now(UTC).timestamp() * 1000)
    value = dto._uuid7()
    after = int(datetime.now(UTC).timestamp() * 1000)
    stamp = int(value.replace("-", "")[:12], 16)
    assert before <= stamp <= after


@pytest.mark.parametrize("org", [None, "2", 2.0, True, False, [2]])
def test_organisation_rejected(org):
    with pytest.raises(LockValidationError) as info:
        dto.validate_organisation(org)
    assert info.value.field == "organisation"


@pytest.mark.parametrize("org", [1, 2, 10**12])
def test_organisation_accepted(org):
    assert dto.validate_organisation(org) == org


# --- reply parsing (TS-02, TS-15 shapes, TS-28) ---------------------------------------------------

EXPIRES = "2026-12-08T10:00:00.123Z"


def test_parse_enveloped_acquire_success():
    payload = {"acquired": True, "token": CANARY_TOKEN, "expires_at": EXPIRES, "replayed": False}
    result = dto.parse_acquire({"action": "acquire", "payload": payload})
    assert result.acquired is True
    assert result.token == CANARY_TOKEN
    assert result.expires_at == datetime(2026, 12, 8, 10, 0, 0, 123000, tzinfo=UTC)
    assert result.replayed is False


def test_parse_acquire_replayed_passes_through():
    result = dto.parse_acquire(
        {"action": "acquire", "payload": {"acquired": True, "token": "t", "expires_at": EXPIRES, "replayed": True}}
    )
    assert result.replayed is True


def test_parse_enveloped_not_acquired():
    result = dto.parse_acquire({"action": "acquire", "payload": {"acquired": False}})
    assert (result.acquired, result.token, result.expires_at, result.replayed) == (False, None, None, False)


@pytest.mark.parametrize(
    "body",
    [
        {"acquired": True, "token": "t", "expires_at": EXPIRES, "replayed": False},  # flat: not the contract
        {"acquired": False},
        {"action": "acquire", "payload": {"acquired": True, "expires_at": EXPIRES, "replayed": False}},  # no token
        {"action": "acquire", "payload": {"acquired": True, "token": "", "expires_at": EXPIRES, "replayed": False}},
        {"action": "acquire", "payload": {"acquired": True, "token": "t", "replayed": False}},  # no expires_at
        {"action": "acquire", "payload": {"acquired": True, "token": "t", "expires_at": "2026-12-08T10:00:00"}},
        {"action": "acquire", "payload": {"acquired": True, "token": "t", "expires_at": "not-a-date"}},
        {"action": "acquire", "payload": {"acquired": True, "token": "t", "expires_at": EXPIRES, "replayed": "yes"}},
        {"action": "acquire", "payload": {"acquired": "true", "token": "t", "expires_at": EXPIRES}},
        {"action": "release", "payload": {"acquired": True, "token": "t", "expires_at": EXPIRES}},
        {"action": "release", "payload": {"acquired": False}},
        {"action": "acquire", "payload": {}},
        {"action": "acquire", "payload": None},
        [],
        None,
        "acquired",
    ],
)
def test_parse_acquire_rejects_other_shapes(body):
    with pytest.raises(LockError) as info:
        dto.parse_acquire(body)
    assert type(info.value) is LockError


def test_parse_acquire_error_never_echoes_token():
    with pytest.raises(LockError) as info:
        dto.parse_acquire(
            {"action": "acquire", "payload": {"acquired": True, "token": CANARY_TOKEN, "expires_at": "bad"}}
        )
    assert CANARY_TOKEN not in str(info.value)
    assert CANARY_TOKEN not in repr(info.value.args)
    assert info.value.__cause__ is None and info.value.__context__ is None


@pytest.mark.parametrize("released", [True, False])
def test_parse_release(released):
    assert dto.parse_release({"action": "release", "payload": {"released": released}}) is released


@pytest.mark.parametrize(
    "body",
    [
        {"released": True},
        {"action": "acquire", "payload": {"released": True}},
        {"action": "release", "payload": {"released": "true"}},
        {"action": "release", "payload": {}},
        None,
    ],
)
def test_parse_release_rejects_other_shapes(body):
    with pytest.raises(LockError):
        dto.parse_release(body)


@pytest.mark.parametrize("held", [True, False])
def test_parse_held(held):
    assert dto.parse_held({"held": held}) is held


@pytest.mark.parametrize("body", [{"held": "true"}, {"held": 1}, {}, {"action": "held", "payload": {"held": True}}, []])
def test_parse_held_rejects_other_shapes(body):
    with pytest.raises(LockError):
        dto.parse_held(body)


def test_parse_timestamp_millis_and_offset():
    assert dto.parse_timestamp("2026-12-08T12:00:00.500+02:00") == datetime(2026, 12, 8, 10, 0, 0, 500000, tzinfo=UTC)
    assert dto.parse_timestamp(EXPIRES).tzinfo is UTC


@pytest.mark.parametrize("value", ["2026-12-08T10:00:00.123", "", None, 1765188000])
def test_parse_timestamp_rejects_naive_or_garbage(value):
    with pytest.raises(LockError):
        dto.parse_timestamp(value)


# --- renew (TS-44) --------------------------------------------------------------------------------


def test_parse_renew_success():
    result = dto.parse_renew({"action": "renew", "payload": {"renewed": True, "expires_at": EXPIRES}})
    assert result == RenewResult(renewed=True, expires_at=datetime(2026, 12, 8, 10, 0, 0, 123000, tzinfo=UTC))


def test_parse_renew_not_renewed():
    assert dto.parse_renew({"action": "renew", "payload": {"renewed": False}}) == RenewResult(renewed=False)


@pytest.mark.parametrize(
    "body",
    [
        {"renewed": True, "expires_at": EXPIRES},
        {"action": "acquire", "payload": {"renewed": True, "expires_at": EXPIRES}},
        {"action": "renew", "payload": {"renewed": True}},
        {"action": "renew", "payload": {"renewed": True, "expires_at": "2026-12-08T10:00:00"}},
        {"action": "renew", "payload": {"renewed": "true", "expires_at": EXPIRES}},
        {"action": "renew", "payload": {}},
        None,
    ],
)
def test_parse_renew_rejects_other_shapes(body):
    with pytest.raises(LockError) as info:
        dto.parse_renew(body)
    assert type(info.value) is LockError


def test_renew_result_is_frozen():
    result = RenewResult(renewed=False)
    with pytest.raises(pydantic.ValidationError):
        result.renewed = True  # type: ignore[misc]
