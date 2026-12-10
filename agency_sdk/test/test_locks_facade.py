"""Facade tests for ``client.structures.locks``: wiring, exports, reserved renew, no Redis, unchanged code.

Scenario ids refer to the distributed_locks_20261208 test plan (TS-24, TS-25, TS-26).
"""

import inspect
import pathlib
import shutil
import subprocess  # nosec B404 - test-only: read-only git diff
import sys
from datetime import timedelta

import pytest

import agency_sdk
from agency_sdk.client import AgencyClient
from agency_sdk.delegates import locks_client, locks_dto
from agency_sdk.delegates.locks_client import LocksClient, StructuresClient

REPO = pathlib.Path(__file__).resolve().parents[2]
NAME = "job-1"
ACQUIRED = {
    "action": "acquire",
    "payload": {"acquired": True, "token": "tok", "expires_at": "2026-12-08T10:00:00.000Z", "replayed": False},
}
ORG = 2


@pytest.fixture
def client(fake_credentials):
    return AgencyClient(token_supplier=fake_credentials, base_url="https://comand.example/")


def test_ts26_structures_locks_is_stable_and_construction_makes_no_call(stub_requests, client):
    assert isinstance(client.structures, StructuresClient)
    assert isinstance(client.structures.locks, LocksClient)
    assert client.structures is client.structures
    assert client.structures.locks is client.structures.locks
    assert stub_requests.calls == []


def test_ts26_locks_use_the_client_base_url_and_credentials(stub_requests, client):
    stub_requests.queue({"held": True})
    assert client.structures.locks.is_held(ORG, NAME) is True
    call = stub_requests.calls[0]
    assert call.url == f"https://comand.example/api/structures/locks/{NAME}"
    assert call.kwargs["headers"]["Authorization"] == "Bearer test-token"


def test_ts26_constructor_signature_unchanged():
    assert list(inspect.signature(AgencyClient.__init__).parameters) == ["self", "token_supplier", "base_url"]


@pytest.mark.parametrize(
    "name",
    [
        "AcquireResult",
        "RenewResult",
        "LockError",
        "LockValidationError",
        "LockAuthError",
        "LockQuotaExceeded",
        "LockRateLimited",
        "LockBackendUnavailable",
        "LockOutcomeUnknown",
        "LockLeaseEnded",
    ],
)
def test_ts26_public_names_are_exported(name):
    assert getattr(agency_sdk, name) is getattr(locks_dto, name)
    assert name in agency_sdk.__all__


@pytest.mark.parametrize(
    "path",
    [
        "agency_sdk/delegates/session_templates_client.py",
        "agency_sdk/delegates/base_client.py",
        "agency_sdk/credentials.py",
    ],
)
def test_ts26_shared_modules_unmodified(path):
    git = shutil.which("git")
    if git is None or not (REPO / ".git").exists():
        pytest.skip("not a git checkout")
    base = subprocess.run(  # nosec B603 - fixed argv, no shell
        [git, "merge-base", "HEAD", "main"], cwd=REPO, capture_output=True, text=True, check=False
    )
    if base.returncode != 0:
        pytest.skip("no main branch to compare against")
    diff = subprocess.run(  # nosec B603 - fixed argv, no shell
        [git, "diff", "--quiet", base.stdout.strip(), "--", path], cwd=REPO, check=False
    )
    assert diff.returncode == 0, f"{path} changed"


def test_ts25_renew_is_public_and_sent_through_the_facade(stub_requests, client):
    locks = client.structures.locks
    assert locks_dto.LockAction.RENEW == "renew"
    stub_requests.queue(ACQUIRED)
    stub_requests.queue({"held": True})
    stub_requests.queue({"action": "renew", "payload": {"renewed": True, "expires_at": "2026-12-08T10:01:00.000Z"}})
    stub_requests.queue({"action": "release", "payload": {"released": True}})
    result = locks.try_acquire(ORG, NAME, timedelta(seconds=5))
    locks.is_held(ORG, NAME)
    assert locks.renew(ORG, NAME, result.token, timedelta(seconds=60)).renewed is True
    locks.release(ORG, NAME, result.token)
    actions = [call.kwargs["json"]["action"] for call in stub_requests.calls if "json" in call.kwargs]
    assert actions == ["acquire", "renew", "release"]
    renew = [call.kwargs["json"] for call in stub_requests.calls if "json" in call.kwargs][1]
    assert renew == {"action": "renew", "organisation": ORG, "payload": {"name": NAME, "token": "tok", "ttl_ms": 60000}}


def test_ts24_flow_needs_no_redis(monkeypatch, stub_requests, client):
    import os

    for key in [k for k in os.environ if k.upper().startswith("REDIS")]:
        monkeypatch.delenv(key)
    monkeypatch.setitem(sys.modules, "redis", None)  # any `import redis` now raises ImportError
    stub_requests.queue(ACQUIRED)
    stub_requests.queue({"held": True})
    stub_requests.queue({"action": "release", "payload": {"released": True}})
    locks = client.structures.locks
    token = locks.try_acquire(ORG, NAME, timedelta(seconds=5)).token
    assert locks.is_held(ORG, NAME) is True
    assert locks.release(ORG, NAME, token) is True
    for module in (locks_client, locks_dto):
        source = pathlib.Path(module.__file__).read_text()
        assert "import redis" not in source and "from redis" not in source


@pytest.mark.parametrize("method", ["try_acquire", "is_held", "release", "renew"])
def test_ts23_organisation_id_comes_first_like_the_delegates_list(method):
    from agency_sdk.delegates.graphs_client import AgencyGraphsClient

    expected = list(inspect.signature(AgencyGraphsClient.list).parameters)[1]
    params = inspect.signature(getattr(LocksClient, method)).parameters
    first = list(params)[1]
    assert first == expected == "organisation_id"
    assert params[first].annotation in (int, "int")
    assert params[first].default is inspect.Parameter.empty
