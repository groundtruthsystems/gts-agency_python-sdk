"""TS-43: replay comand's frozen locks contract through ``LocksClient``, offline.

``fixtures/locks/structures_locks_contract.json`` is an unchanged copy of gts-agency's
``crates/comand/tests/fixtures/structures_locks_contract.json``; its provenance file records the source commit
and sha256, and the first test fails if the copy drifts. Every step of every sequence is then classified and
checked:

- **sent**: the SDK can make this request. It is called with the step's arguments, the request it builds must
  equal the fixture's (placeholders resolved), and the fixture's reply must give the expected result or error.
  A step answered 503/504 that is followed by the identical request is one attempt of a retried call, so such
  steps are replayed together as one SDK call (TS-79/80/81).
- **refused locally**: the arguments are expressible but invalid, so the SDK raises ``LockValidationError`` for
  the same field comand names, with no request.
- **inexpressible**: the request cannot be built from typed SDK arguments (a string ``ttl_ms``, no ``name``,
  an unknown action, malformed JSON); comand's reply must still map to ``LockValidationError`` for that field.

Expected outcomes come from the table below, written from the contract, not from the SDK's own mapper.
"""

import hashlib
import json
import pathlib
import secrets
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from requests.structures import CaseInsensitiveDict

from agency_sdk.delegates import locks_client
from agency_sdk.delegates.locks_client import LocksClient
from agency_sdk.delegates.locks_dto import (
    AcquireResult,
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
)
from agency_sdk.test.conftest import StubResponse

FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "locks"
CONTRACT_PATH = FIXTURES / "structures_locks_contract.json"
PROVENANCE = json.loads((FIXTURES / "structures_locks_contract.provenance.json").read_text())
CONTRACT = json.loads(CONTRACT_PATH.read_text())
BASE = "https://comand.example"
ORG = 2
TS_FIELD = {"ttl_ms": "ttl", "name": "name", "token": "token", "request_id": "request_id"}
TS_FIELD |= {"organisation": "organisation"}


def test_ts43_pinned_copy_is_unchanged():
    assert hashlib.sha256(CONTRACT_PATH.read_bytes()).hexdigest() == PROVENANCE["sha256"]
    assert PROVENANCE["source_commit"].startswith("9de4ba37")
    assert PROVENANCE["source_path"] == "crates/comand/tests/fixtures/structures_locks_contract.json"


def test_ts43_contract_routes_match_the_client():
    routes = CONTRACT["routes"]
    assert routes["command"] == {
        "method": "POST",
        "path": "/api/structures/locks/_command",
        "org": "body field organisation",
    }
    assert routes["is_held"] == {"method": "GET", "path": "/api/structures/locks/{name}", "org": "query parameter o"}


# --- placeholder resolution ------------------------------------------------------------------------


class Bindings:
    """Values the placeholders stand for within one sequence."""

    def __init__(self) -> None:
        self.request_ids: dict[str, str] = {}
        self.tokens: dict[str, str] = {}
        self.timestamps: dict[str, str] = {}
        self.now_ms = time.time_ns() // 1_000_000

    def request_id(self, label: str) -> str:
        return self.request_ids.setdefault(label, _uuid7())

    def request_id_at(self, offset_ms: int) -> str:
        value = ((self.now_ms + offset_ms) << 80) | (0x7 << 76) | (0b10 << 62) | secrets.randbits(62)
        hexed = f"{value:032x}"
        return f"{hexed[:8]}-{hexed[8:12]}-{hexed[12:16]}-{hexed[16:20]}-{hexed[20:]}"

    def request(self, value: Any) -> Any:
        """Resolve request placeholders: the values the SDK will be asked to send."""
        if isinstance(value, dict):
            return {key: self.request(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self.request(item) for item in value]
        if not isinstance(value, str) or "{{" not in value:
            return value
        if value == "{{org}}":
            return ORG
        kind, _, label = value[2:-2].partition(":")
        if kind == "request_id":
            return self.request_id(label)
        if kind == "request_id_upper":
            return self.request_id(label).upper()
        if kind == "request_id_at":
            return self.request_id_at(int(label))
        if kind == "token":
            return self.tokens[label]
        return value.replace("{{org}}", str(ORG))

    def response(self, value: Any) -> Any:
        """Resolve response placeholders to concrete values comand could send, capturing labelled ones."""
        if isinstance(value, dict):
            return {key: self.response(item) for key, item in value.items()}
        if not isinstance(value, str) or not value.startswith("{{"):
            return value
        kind, _, label = value[2:-2].partition(":")
        if kind == "capture_token":
            return self.tokens.setdefault(label, secrets.token_hex(16))
        if kind == "token":
            return self.tokens[label] if label else secrets.token_hex(16)
        if kind == "capture_timestamp":
            return self.timestamps.setdefault(label, _rfc3339(self.now_ms + 60_000))
        if kind == "timestamp":
            return self.timestamps[label] if label else _rfc3339(self.now_ms + 1_000)
        return {"uuid": "00000000-0000-4000-8000-000000000000", "string": "message", "integer": "1"}[kind]


def _rfc3339(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# --- the replay ------------------------------------------------------------------------------------


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class Replay:
    """Answers with the given replies in order, repeating the last one; records what the SDK sent."""

    def __init__(self, replies: list[StubResponse]) -> None:
        self.replies = replies
        self.sent: list[tuple[str, str, dict]] = []

    def __call__(self, method: str, url: str, **kwargs: Any) -> StubResponse:
        self.sent.append((method, url, kwargs))
        return self.replies[min(len(self.sent), len(self.replies)) - 1]


class Bearer:
    def bearer_token(self) -> str:
        return "contract-bearer"


def _stub(response: dict, bindings: Bindings) -> StubResponse:
    stub = StubResponse(json_data=bindings.response(response.get("body")), status_code=response["status"])
    stub.headers = CaseInsensitiveDict({k: bindings.response(v) for k, v in response.get("headers", {}).items()})
    return stub


def _client(replay: Replay) -> LocksClient:
    clock = FakeClock()
    return LocksClient(token_supplier=Bearer(), base_url=BASE, http=replay, clock=clock, sleep=clock.sleep)


def _call(request: dict) -> tuple[str, tuple, dict] | None:
    """The SDK method and arguments that make ``request``, or ``None`` if typed arguments cannot express it."""
    if request["method"] == "GET":
        path, _, query = request["path"].partition("?")
        return "is_held", (int(query.removeprefix("o=")), path.rsplit("/", 1)[1]), {}
    body = request.get("body")
    if not isinstance(body, dict) or not isinstance(body.get("payload"), dict):
        return None
    org, payload, action = body.get("organisation"), body["payload"], body.get("action")
    ttl = payload.get("ttl_ms")
    if "ttl_ms" in payload and (not isinstance(ttl, int) or isinstance(ttl, bool)):
        return None
    if not isinstance(payload.get("name"), str) or not isinstance(org, int):
        return None
    delta = timedelta(milliseconds=ttl) if isinstance(ttl, int) else None
    if action == "acquire":
        return "try_acquire", (org, payload["name"], delta), {"request_id": payload.get("request_id")}
    if action == "renew":
        return "renew", (org, payload["name"], payload.get("token"), delta), {}
    if action == "release":
        return "release", (org, payload["name"], payload.get("token")), {}
    return None


def _sent_request(method: str, url: str, kwargs: dict) -> dict:
    path = url.removeprefix(BASE)
    if method == "GET":
        return {"method": "GET", "path": f"{path}?o={kwargs['params']['o']}"}
    return {"method": "POST", "path": path, "body": kwargs["json"]}


def _expected_error(response: dict, method: str) -> tuple[type[LockError], dict]:
    """The SDK error comand's error reply must become, per the contract (not the SDK's mapper)."""
    status = response["status"]
    error = response["body"]["error"]
    details = error.get("details", {})
    if status == 400:
        return LockValidationError, {"field": TS_FIELD.get(details.get("field"), "request")}
    if status in (401, 403, 404):
        return LockAuthError, {"status": status, "code": details.get("code", error["type"])}
    if status == 409 and details["code"] == "lease_ended":
        return (LockLeaseEnded, {"expires_at": None}) if method == "try_acquire" else (LockError, {})
    if status == 409 and details["code"] == "limit_exceeded":
        return LockQuotaExceeded, {"limit": details["field"]}
    if status == 429:
        return LockRateLimited, {}
    if status == 503:
        return LockBackendUnavailable, {}
    if status == 504:
        return LockOutcomeUnknown, {}
    raise AssertionError(f"contract reply not in the table: {status} {details}")


def _check_success(result: Any, method: str, body: dict) -> None:
    payload = body.get("payload", body)
    if method == "try_acquire":
        assert isinstance(result, AcquireResult) and result.acquired is payload["acquired"]
        if result.acquired:
            assert result.token == payload["token"] and result.replayed is payload["replayed"]
            assert result.expires_at is not None
    elif method == "renew":
        assert isinstance(result, RenewResult) and result.renewed is payload["renewed"]
        expected = payload.get("expires_at")
        assert result.expires_at == (datetime.fromisoformat(expected) if expected else None)
    elif method == "release":
        assert result is payload["released"]
    else:
        assert result is payload["held"]


def _groups(steps: list[dict]) -> list[list[dict]]:
    """Group retried attempts: a 503/504 step followed by the identical request is the same SDK call."""
    groups: list[list[dict]] = []
    for step in steps:
        previous = groups[-1][-1] if groups else None
        retried = previous is not None and previous["response"]["status"] in (503, 504)
        if retried and previous["request"] == step["request"]:
            groups[-1].append(step)
        else:
            groups.append([step])
    return groups


def _replay_group(group: list[dict], bindings: Bindings) -> str:
    request = bindings.request(group[0]["request"])
    call = _call(request)
    final = group[-1]["response"]
    if call is None:
        expected, attrs = _expected_error(final, "")
        err = locks_client._map_error("acquire", _stub(final, bindings), None)
        _assert_error(err, expected, attrs)
        return "inexpressible"
    method, args, kwargs = call
    replay = Replay([_stub(step["response"], bindings) for step in group])
    try:
        result = getattr(_client(replay), method)(*args, **kwargs)
    except LockError as err:
        _assert_error(err, *_expected_error(final, method))
        if not replay.sent:
            assert isinstance(err, LockValidationError)
            return "refused locally"
        _assert_requests(replay, request)
        return "sent"
    assert final["status"] == 200, "the SDK returned a result for an error reply"
    _assert_requests(replay, request)
    assert len(replay.sent) == len(group)
    _check_success(result, method, replay.replies[-1].json())
    return "sent"


def _assert_requests(replay: Replay, request: dict) -> None:
    for sent in replay.sent:
        assert _sent_request(*sent) == {key: request[key] for key in ("method", "path", "body") if key in request}


def _assert_error(err: BaseException, expected: type[LockError], attrs: dict) -> None:
    assert isinstance(err, expected), f"{type(err).__name__} is not {expected.__name__}"
    for name, value in attrs.items():
        assert getattr(err, name) == value, name
    assert err.__cause__ is None


SEQUENCES = {sequence["id"]: sequence for sequence in CONTRACT["sequences"]}


@pytest.mark.parametrize("sequence_id", sorted(SEQUENCES))
def test_ts43_every_step_replays(sequence_id):
    bindings = Bindings()
    outcomes = [_replay_group(group, bindings) for group in _groups(SEQUENCES[sequence_id]["steps"])]
    assert outcomes and all(outcome in ("sent", "refused locally", "inexpressible") for outcome in outcomes)


def _covering(scenario: str) -> str:
    (sequence_id,) = [sid for sid, sequence in SEQUENCES.items() if scenario in sequence["covers"]]
    return sequence_id


def test_ts79_backend_unavailable_wins_over_a_stale_request_id():
    steps = SEQUENCES[_covering("TS-79")]["steps"]
    bindings = Bindings()
    assert [_replay_group(group, bindings) for group in _groups(steps)] == ["sent"]
    with pytest.raises(LockBackendUnavailable):
        _run(steps, bindings)


def test_ts80_lost_acquire_reply_recovers_by_replay():
    steps = SEQUENCES[_covering("TS-80")]["steps"]
    assert [step["response"]["status"] for step in steps] == [504, 503, 200]
    result = _run(steps, Bindings())
    assert result.acquired and result.replayed


def test_ts80_c1_p4_without_the_recovery_is_outcome_unknown():
    steps = SEQUENCES[_covering("TS-80")]["steps"][:2]
    with pytest.raises(LockOutcomeUnknown) as info:
        _run(steps, Bindings())
    assert info.value.request_id is not None


def test_ts81_lost_renew_reply_recovers_with_the_same_token():
    steps = SEQUENCES[_covering("TS-81")]["steps"]
    bindings = Bindings()
    assert [_replay_group(group, bindings) for group in _groups(steps)] == ["sent", "sent"]
    bindings = Bindings()
    _run(steps[:1], bindings)
    result = _run(steps[1:], bindings)
    assert isinstance(result, RenewResult) and result.renewed


def _run(steps: list[dict], bindings: Bindings) -> Any:
    request = bindings.request(steps[0]["request"])
    call = _call(request)
    assert call is not None
    method, args, kwargs = call
    replay = Replay([_stub(step["response"], bindings) for step in steps])
    return getattr(_client(replay), method)(*args, **kwargs)


def test_ts43_every_step_is_accounted_for():
    counts: dict[str, int] = {}
    for sequence in SEQUENCES.values():
        bindings = Bindings()
        for group in _groups(sequence["steps"]):
            outcome = _replay_group(group, bindings)
            counts[outcome] = counts.get(outcome, 0) + len(group)
    assert sum(counts.values()) == sum(len(sequence["steps"]) for sequence in SEQUENCES.values())
    assert counts["sent"] > counts.get("refused locally", 0) + counts.get("inexpressible", 0)
