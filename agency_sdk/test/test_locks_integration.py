"""Integration scenarios against a local comand (``pytest -m integration``): TS-30..TS-36, TS-38, TS-40.

A session probe skips the whole suite, naming the gap, while comand does not serve ``/api/structures/locks``; a
skipped scenario is blocked, never passed. A lost reply is injected in-process: the request reaches comand and
the reply is discarded, which is what comand-proxy's drop-after-commit does. TS-36 checks live reply shapes
against the pinned copy of comand's own contract fixture (``fixtures/locks/structures_locks_contract.json``);
``LOCKS_CAPTURE_FIXTURES=1`` also writes the scrubbed live replies to ``LOCKS_CAPTURE_DIR`` (default: a pytest
temporary directory) for diagnosis only, never over the pinned fixture.

Environment: ``AGENCY_AUTH_URL``, ``AGENCY_API_URL``, ``AGENCY_CLIENT_ID``, ``AGENCY_CLIENT_SECRET``,
``AGENCY_ORG_ID`` (default 2; the service account needs comand's datastructures role there); for TS-33
``LOCKS_COMAND_RESTART_CMD`` (restarts comand only, Redis keeps running) and optional
``LOCKS_COMAND_READY_TIMEOUT`` seconds (default 120).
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
from typing import Any

import pytest
import requests

from agency_sdk.delegates import locks_dto
from agency_sdk.delegates.locks_client import LocksClient
from agency_sdk.delegates.locks_dto import AcquireResult, LockError, LockLeaseEnded, LockValidationError

CONTRACT = json.loads(
    (pathlib.Path(__file__).parent / "fixtures" / "locks" / "structures_locks_contract.json").read_text()
)
REQUIRED_ENV = ("AGENCY_AUTH_URL", "AGENCY_API_URL", "AGENCY_CLIENT_ID", "AGENCY_CLIENT_SECRET")


def _org() -> int:
    return int(os.environ.get("AGENCY_ORG_ID", "2"))


# --- integration helpers --------------------------------------------------------------------------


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
    """Records raw replies (status, headers, body) so TS-36 can compare them with the contract."""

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
        _locks().is_held(_org(), _name("probe"))
    except locks_dto.LockBackendUnavailable:
        pytest.skip("comand's lock routes are closed (structures.locks disabled, or its Redis not ready)")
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
        result = client.try_acquire(_org(), name, timedelta(seconds=30))
        with guard:
            results.append(result)

    threads = [threading.Thread(target=contender) for _ in range(50)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    winners = [result for result in results if result.acquired]
    assert len(results) == 50 and len(winners) == 1
    assert _locks().release(_org(), name, winners[0].token) is True


@pytest.mark.integration
def test_ts31_full_flow_without_redis_env(comand, monkeypatch):
    for key in [k for k in os.environ if k.upper().startswith("REDIS")]:
        monkeypatch.delenv(key)
    locks = _locks()
    name = _name("flow")
    result = locks.try_acquire(_org(), name, timedelta(seconds=30))
    assert result.acquired and result.token and result.expires_at is not None
    assert locks.is_held(_org(), name) is True
    assert locks.release(_org(), name, "wrong-token") is False
    assert locks.release(_org(), name, result.token) is True
    assert locks.is_held(_org(), name) is False


@pytest.mark.integration
def test_ts32_lock_expires_and_old_token_no_longer_releases(comand):
    locks = _locks()
    name = _name("expiry")
    first = locks.try_acquire(_org(), name, timedelta(seconds=1))
    assert first.acquired
    time.sleep(1.5)
    second = locks.try_acquire(_org(), name, timedelta(seconds=30))
    assert second.acquired
    assert locks.release(_org(), name, first.token) is False
    assert locks.release(_org(), name, second.token) is True


@pytest.mark.integration
def test_ts33_token_survives_comand_restart(comand):
    command = os.environ.get("LOCKS_COMAND_RESTART_CMD")
    if not command:
        pytest.skip("LOCKS_COMAND_RESTART_CMD is not set (container control needed)")
    locks = _locks()
    name = _name("restart")
    result = locks.try_acquire(_org(), name, timedelta(seconds=300))
    assert result.acquired
    subprocess.run(shlex.split(command), check=True)  # nosec B603 - operator-supplied, no shell
    _wait_until_ready(locks, name)
    assert locks.is_held(_org(), name) is True
    assert locks.release(_org(), name, result.token) is True


def _wait_until_ready(locks: LocksClient, name: str) -> None:
    deadline = time.monotonic() + float(os.environ.get("LOCKS_COMAND_READY_TIMEOUT", "120"))
    while time.monotonic() < deadline:
        try:
            locks.is_held(_org(), name)
            return
        except LockError:
            time.sleep(1)
    pytest.fail("comand did not come back after the restart")


@pytest.mark.integration
def test_ts34_lost_reply_is_replayed_with_the_same_token(comand):
    dropper = _DropFirstReply()
    locks = _locks(http=dropper)
    name = _name("replay")
    result = locks.try_acquire(_org(), name, timedelta(seconds=30))
    assert dropper.calls == 2
    assert result.acquired and result.replayed and result.token
    assert _locks().release(_org(), name, result.token) is True


@pytest.mark.integration
def test_ts35_request_id_reused_on_another_name_is_rejected(comand):
    locks = _locks()
    request_id = locks_dto._uuid7()
    first_name = _name("rid-a")
    first = locks.try_acquire(_org(), first_name, timedelta(seconds=30), request_id=request_id)
    assert first.acquired
    with pytest.raises(LockValidationError) as info:
        locks.try_acquire(_org(), _name("rid-b"), timedelta(seconds=30), request_id=request_id)
    assert info.value.field == "request_id"
    assert locks.release(_org(), first_name, first.token) is True


def _shape(value: Any) -> Any:
    """The key structure of a body: placeholders and values are ignored, keys and nesting are not."""
    if isinstance(value, dict):
        return {key: _shape(item) for key, item in value.items()}
    return None


_CONTRACT_SEQUENCE = {"same_request_id_other_name": "phase2_request_id"}


def _contract_reply(step_id: str) -> dict:
    """The reply for ``step_id`` in ``lock_lifecycle`` (or the sequence named above): step ids repeat across sequences."""
    sequence_id = _CONTRACT_SEQUENCE.get(step_id, "lock_lifecycle")
    (sequence,) = [sequence for sequence in CONTRACT["sequences"] if sequence["id"] == sequence_id]
    (step,) = [step for step in sequence["steps"] if step["id"] == step_id]
    return step["response"]


@pytest.mark.integration
def test_ts36_live_replies_match_the_pinned_contract(comand, tmp_path):
    capture = _Capture()
    locks = _locks(http=capture)
    org = _org()
    name = _name("contract")
    observed: dict[str, requests.Response] = {}

    def record(step_id: str) -> None:
        observed[step_id] = capture.replies[-1]

    granted = locks.try_acquire(org, name, timedelta(seconds=30))
    record("acquire_free")
    locks.try_acquire(org, name, timedelta(seconds=30))
    record("acquire_held_by_another")
    locks.is_held(org, name)
    record("is_held_true")
    locks.renew(org, name, granted.token, timedelta(seconds=60))
    record("renew_to_60s")
    locks.renew(org, name, "0" * 32, timedelta(seconds=60))
    record("renew_wrong_token")
    locks.release(org, name, "0" * 32)
    record("release_wrong_token")
    locks.release(org, name, granted.token)
    record("release")
    locks.is_held(org, name)
    record("is_held_false")
    request_id = locks_dto._uuid7()
    other_name = _name("contract-x")
    other = locks.try_acquire(org, other_name, timedelta(seconds=30), request_id=request_id)
    with pytest.raises(LockValidationError):
        locks.try_acquire(org, _name("contract-y"), timedelta(seconds=30), request_id=request_id)
    record("same_request_id_other_name")
    for step_id, response in observed.items():
        expected = _contract_reply(step_id)
        assert response.status_code == expected["status"], step_id
        assert _shape(response.json()) == _shape(expected["body"]), step_id
    assert locks.release(org, other_name, other.token) is True
    if os.environ.get("LOCKS_CAPTURE_FIXTURES") == "1":
        _write_captures(observed, pathlib.Path(os.environ.get("LOCKS_CAPTURE_DIR", str(tmp_path))))


def _write_captures(observed: dict[str, requests.Response], directory: pathlib.Path) -> None:
    """Diagnosis only: scrubbed live replies, never written over the pinned contract fixture."""
    directory.mkdir(parents=True, exist_ok=True)
    for step_id, response in observed.items():
        body = response.json()
        payload = body.get("payload") if isinstance(body, dict) else None
        if isinstance(payload, dict) and "token" in payload:
            body = {**body, "payload": {**payload, "token": "SCRUBBED"}}
        captured = {"step": step_id, "status": response.status_code, "body": body}
        (directory / f"{step_id}.json").write_text(json.dumps(captured, indent=2) + "\n")


@pytest.mark.integration
def test_ts38_retry_after_lease_end_raises_lease_ended(comand):
    dropper = _DropFirstReply(retry_delay=1.5)
    locks = _locks(http=dropper)
    started = time.monotonic()
    with pytest.raises(LockLeaseEnded) as info:
        locks.try_acquire(_org(), _name("ended"), timedelta(seconds=1))
    assert time.monotonic() - started < 5.0
    assert info.value.request_id is not None


@pytest.mark.integration
def test_ts40_is_held_changes_nothing(comand):
    locks = _locks()
    name = _name("probe-only")
    result = locks.try_acquire(_org(), name, timedelta(seconds=2))
    for _ in range(5):
        assert locks.is_held(_org(), name) is True
    assert locks.release(_org(), name, result.token) is True
    other = _name("no-extend")
    locks.try_acquire(_org(), other, timedelta(seconds=2))
    deadline = time.monotonic() + 2.5
    while time.monotonic() < deadline:
        locks.is_held(_org(), other)
        time.sleep(0.25)
    assert locks.is_held(_org(), other) is False
