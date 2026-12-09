"""Lock contract fixtures (offline) and integration scenarios against a local comand (``pytest -m integration``).

Offline: every JSON file in ``fixtures/locks/`` is replayed through ``LocksClient`` and must produce its
``expect``ed outcome (TS-36 guard for design OQ-1/OQ-4). Hand-written files say ``provisional`` in their
provenance; ``LOCKS_CAPTURE_FIXTURES=1`` on an integration run overwrites the reachable ones with captured,
scrubbed replies.

Integration (TS-30..TS-36, TS-38, TS-40): a session probe skips the whole suite, naming the gap, while comand
does not serve ``/api/structures/locks``; a skipped scenario is blocked, never passed. A lost reply is
injected in-process: the request reaches comand and the reply is discarded, which is what comand-proxy's
drop-after-commit does. Environment: ``AGENCY_AUTH_URL``, ``AGENCY_API_URL``, ``AGENCY_CLIENT_ID``,
``AGENCY_CLIENT_SECRET``; for TS-33 ``LOCKS_COMAND_RESTART_CMD`` (restarts comand only, Redis keeps running)
and optional ``LOCKS_COMAND_READY_TIMEOUT`` seconds (default 120).
"""

import json
import os
import pathlib
import shlex
import subprocess  # nosec B404 - test-only: operator-supplied restart command
import threading
import time
import uuid
from datetime import timedelta

import pytest
import requests

from agency_sdk.delegates import locks_dto
from agency_sdk.delegates.locks_client import LocksClient
from agency_sdk.delegates.locks_dto import AcquireResult, LockError, LockLeaseEnded, LockValidationError
from agency_sdk.test.conftest import StubResponse

FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "locks"
REQUIRED_ENV = ("AGENCY_AUTH_URL", "AGENCY_API_URL", "AGENCY_CLIENT_ID", "AGENCY_CLIENT_SECRET")


# --- offline contract replay ----------------------------------------------------------------------


def _fixture_files() -> list[pathlib.Path]:
    return sorted(FIXTURES.glob("*.json"))


def _replay(fixture: dict):
    response = StubResponse(json_data=fixture["body"], status_code=fixture["status"], headers=fixture["headers"])
    sleeps: list[float] = []
    client = LocksClient(
        token_supplier=_StaticToken("fixture-bearer"),
        base_url="https://comand.example",
        http=lambda method, url, **kwargs: response,
        sleep=sleeps.append,
    )
    method = fixture["method"]
    if method == "acquire":
        return client.try_acquire("fixture-lock", timedelta(seconds=5), request_id=locks_dto._uuid7())
    if method == "release":
        return client.release("fixture-lock", "fixture-token")
    return client.is_held("fixture-lock")


@pytest.mark.parametrize("path", _fixture_files(), ids=lambda p: p.stem)
def test_ts36_fixture_replays_to_expected_outcome(path):
    fixture = json.loads(path.read_text())
    assert fixture["provenance"].startswith(("provisional", "captured"))
    expect = fixture["expect"]
    if expect.startswith("Lock"):
        with pytest.raises(getattr(locks_dto, expect)):
            _replay(fixture)
        return
    outcome = _replay(fixture)
    if expect == "acquired":
        assert isinstance(outcome, AcquireResult) and outcome.acquired and outcome.token
    elif expect == "refused":
        assert isinstance(outcome, AcquireResult) and not outcome.acquired
    else:
        assert outcome is (expect == "True")


def test_ts36_fixtures_cover_every_reply_kind():
    stems = {path.stem for path in _fixture_files()}
    for required in ("acquire_success", "acquire_refused", "release_true", "held_true", "error_409_lease_ended"):
        assert required in stems


# --- integration helpers --------------------------------------------------------------------------


class _StaticToken:
    def __init__(self, token: str) -> None:
        self._token = token

    def bearer_token(self) -> str:
        return self._token


def _locks(**kwargs) -> LocksClient:
    from agency_sdk.client import CredentialsSupplier

    credentials = CredentialsSupplier(
        auth_base_url=os.environ["AGENCY_AUTH_URL"],
        client_id=os.environ["AGENCY_CLIENT_ID"],
        client_secret=os.environ["AGENCY_CLIENT_SECRET"],
    )
    return LocksClient(token_supplier=credentials, base_url=os.environ["AGENCY_API_URL"], **kwargs)


def _name(tag: str) -> str:
    return f"test-lock-{tag}-{uuid.uuid4().hex}"


class _Capture:
    """Records raw replies (status, headers, body) so TS-36 can refresh the fixtures with captured ones."""

    def __init__(self) -> None:
        self.replies: list[requests.Response] = []

    def __call__(self, method: str, url: str, **kwargs):
        response = requests.request(method, url, **kwargs)
        self.replies.append(response)
        return response


class _DropFirstReply:
    """Sends every request to comand, but discards the first reply (lost after commit); optionally delays retries."""

    def __init__(self, retry_delay: float = 0.0) -> None:
        self.retry_delay = retry_delay
        self.calls = 0

    def __call__(self, method: str, url: str, **kwargs):
        self.calls += 1
        if self.calls > 1 and self.retry_delay:
            time.sleep(self.retry_delay)
        response = requests.request(method, url, **kwargs)
        if self.calls == 1:
            raise requests.ReadTimeout("reply dropped after comand received the request")
        return response


@pytest.fixture(scope="session")
def comand():
    """TS-40-style probe: skip the suite, naming the gap, unless comand serves the Structures API."""
    missing = [name for name in REQUIRED_ENV if not os.environ.get(name)]
    if missing:
        pytest.skip(f"local comand not configured: {', '.join(missing)}")
    try:
        _locks().is_held(_name("probe"))
    except locks_dto.LockBackendUnavailable:
        pytest.skip("comand does not serve /api/structures/locks yet (blocked on the gts-agency locks build)")
    except LockError as err:
        pytest.skip(f"comand locks probe failed: {type(err).__name__}")
    return True


# --- integration scenarios ------------------------------------------------------------------------


@pytest.mark.integration
def test_ts30_fifty_way_race_has_exactly_one_winner(comand):
    name = _name("race")
    results: list[AcquireResult] = []
    guard = threading.Lock()
    start = threading.Barrier(50)

    def contender():
        client = _locks()
        start.wait()
        result = client.try_acquire(name, timedelta(seconds=30))
        with guard:
            results.append(result)

    threads = [threading.Thread(target=contender) for _ in range(50)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    winners = [result for result in results if result.acquired]
    assert len(results) == 50 and len(winners) == 1
    assert _locks().release(name, winners[0].token) is True


@pytest.mark.integration
def test_ts31_full_flow_without_redis_env(comand, monkeypatch):
    for key in [k for k in os.environ if k.upper().startswith("REDIS")]:
        monkeypatch.delenv(key)
    locks = _locks()
    name = _name("flow")
    result = locks.try_acquire(name, timedelta(seconds=30))
    assert result.acquired and result.token and result.expires_at is not None
    assert locks.is_held(name) is True
    assert locks.release(name, "wrong-token") is False
    assert locks.release(name, result.token) is True
    assert locks.is_held(name) is False


@pytest.mark.integration
def test_ts32_lock_expires_and_old_token_no_longer_releases(comand):
    locks = _locks()
    name = _name("expiry")
    first = locks.try_acquire(name, timedelta(seconds=1))
    assert first.acquired
    time.sleep(1.5)
    second = locks.try_acquire(name, timedelta(seconds=30))
    assert second.acquired
    assert locks.release(name, first.token) is False
    assert locks.release(name, second.token) is True


@pytest.mark.integration
def test_ts33_token_survives_comand_restart(comand):
    command = os.environ.get("LOCKS_COMAND_RESTART_CMD")
    if not command:
        pytest.skip("LOCKS_COMAND_RESTART_CMD is not set (container control needed)")
    locks = _locks()
    name = _name("restart")
    result = locks.try_acquire(name, timedelta(seconds=300))
    assert result.acquired
    subprocess.run(shlex.split(command), check=True)  # nosec B603 - operator-supplied, no shell
    _wait_until_ready(locks, name)
    assert locks.is_held(name) is True
    assert locks.release(name, result.token) is True


def _wait_until_ready(locks: LocksClient, name: str) -> None:
    deadline = time.monotonic() + float(os.environ.get("LOCKS_COMAND_READY_TIMEOUT", "120"))
    while time.monotonic() < deadline:
        try:
            locks.is_held(name)
            return
        except LockError:
            time.sleep(1)
    pytest.fail("comand did not come back after the restart")


@pytest.mark.integration
def test_ts34_lost_reply_is_replayed_with_the_same_token(comand):
    dropper = _DropFirstReply()
    locks = _locks(http=dropper)
    name = _name("replay")
    result = locks.try_acquire(name, timedelta(seconds=30))
    assert dropper.calls == 2
    assert result.acquired and result.replayed and result.token
    assert _locks().release(name, result.token) is True


@pytest.mark.integration
def test_ts35_request_id_reused_on_another_name_is_rejected(comand):
    locks = _locks()
    request_id = locks_dto._uuid7()
    first_name = _name("rid-a")
    first = locks.try_acquire(first_name, timedelta(seconds=30), request_id=request_id)
    assert first.acquired
    with pytest.raises(LockValidationError) as info:
        locks.try_acquire(_name("rid-b"), timedelta(seconds=30), request_id=request_id)
    assert info.value.field == "request_id"
    assert locks.release(first_name, first.token) is True


@pytest.mark.integration
def test_ts36_capture_reachable_replies_as_fixtures(comand):
    if os.environ.get("LOCKS_CAPTURE_FIXTURES") != "1":
        pytest.skip("set LOCKS_CAPTURE_FIXTURES=1 to refresh fixtures from this comand")
    capture = _Capture()
    locks = _locks(http=capture)
    name = _name("capture")
    granted = locks.try_acquire(name, timedelta(seconds=30))
    _save("acquire_success", "acquire", capture.replies[-1], "acquired")
    locks.try_acquire(name, timedelta(seconds=30))
    _save("acquire_refused", "acquire", capture.replies[-1], "refused")
    locks.is_held(name)
    _save("held_true", "is_held", capture.replies[-1], "True")
    locks.release(name, "wrong-token")
    _save("release_false", "release", capture.replies[-1], "False")
    locks.release(name, granted.token)
    _save("release_true", "release", capture.replies[-1], "True")
    with pytest.raises(LockValidationError):
        locks.try_acquire(_name("capture"), timedelta(seconds=30), request_id=_stale_uuid7())
    _save("error_400_out_of_window", "acquire", capture.replies[-1], "LockValidationError")


def _stale_uuid7() -> str:
    """A UUIDv7 stamped an hour ago, outside comand's replay window."""
    fresh = locks_dto._uuid7().replace("-", "")
    stamp = f"{int(fresh[:12], 16) - 3_600_000:012x}"
    raw = stamp + fresh[12:]
    return f"{raw[:8]}-{raw[8:12]}-{raw[12:16]}-{raw[16:20]}-{raw[20:]}"


def _save(stem: str, method: str, response: requests.Response, expect: str) -> None:
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict) and "token" in body:
        body = {**body, "token": "FIXTURE-TOKEN"}
    headers = {key: value for key, value in response.headers.items() if key.lower() == "retry-after"}
    fixture = {
        "provenance": f"captured from local comand on {time.strftime('%Y-%m-%d')}; token scrubbed",
        "method": method,
        "status": response.status_code,
        "headers": headers,
        "body": body,
        "expect": expect,
    }
    (FIXTURES / f"{stem}.json").write_text(json.dumps(fixture, indent=2) + "\n")


@pytest.mark.integration
def test_ts38_retry_after_lease_end_raises_lease_ended(comand):
    dropper = _DropFirstReply(retry_delay=1.5)
    locks = _locks(http=dropper)
    started = time.monotonic()
    with pytest.raises(LockLeaseEnded) as info:
        locks.try_acquire(_name("ended"), timedelta(seconds=1))
    assert time.monotonic() - started < 5.0
    assert info.value.expires_at is not None


@pytest.mark.integration
def test_ts40_is_held_changes_nothing(comand):
    locks = _locks()
    name = _name("probe-only")
    result = locks.try_acquire(name, timedelta(seconds=2))
    for _ in range(5):
        assert locks.is_held(name) is True
    assert locks.release(name, result.token) is True
    other = _name("no-extend")
    locks.try_acquire(other, timedelta(seconds=2))
    deadline = time.monotonic() + 2.5
    while time.monotonic() < deadline:
        locks.is_held(other)
        time.sleep(0.25)
    assert locks.is_held(other) is False
