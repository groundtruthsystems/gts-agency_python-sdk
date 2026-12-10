# Distributed named locks (`client.structures.locks`)

A TTL-bounded named lock that agents on different hosts can use to make sure only one of them works on a
resource at a time. The lock lives in comand (backed by Redis on the server side). The SDK never talks to
Redis and needs no Redis configuration. Every call uses the client's existing credential.

`client.structures` is a namespace for comand's distributed data structures. `locks` is its first member.

The wire format is comand's frozen locks contract. The SDK's tests replay a pinned, sha256-checked copy of
comand's own fixture (`agency_sdk/test/fixtures/locks/structures_locks_contract.json`, from gts-agency
`9de4ba37`), so the SDK and comand cannot drift apart unnoticed.

## Requirements

- **comand version:** a comand build that serves the Structures API (`POST /api/structures/locks/_command`
  and `GET /api/structures/locks/{name}`), from the gts-agency distributed-locks release onward, with the
  locks feature enabled. A disabled feature, or a lock store comand cannot reach, answers 503 and the SDK
  raises `LockBackendUnavailable`.
- **Organisation and role:** every call names the organisation (`organisation_id`). The caller must be a
  member of it and hold comand's datastructures role there. comand never takes the organisation from the
  token.
- **NTP on agent hosts:** each acquire carries a time-ordered `request_id` (UUIDv7). comand accepts ids
  from 90 s before to 30 s after its own clock, so a host clock skewed by more than that makes every
  acquire fail with `LockValidationError(field="request_id")`.

## Quick start

```python
from datetime import timedelta

from agency_sdk import LockOutcomeUnknown

locks = client.structures.locks
org = 2                                             # the organisation that owns the lock

result = locks.try_acquire(org, "invoice-batch-0042", timedelta(seconds=60))
if result.acquired:
    try:
        do_work()                                   # finish well inside the TTL, or renew
        locks.renew(org, "invoice-batch-0042", result.token, timedelta(seconds=60))
        do_more_work()
    finally:
        locks.release(org, "invoice-batch-0042", result.token)
else:
    pass                                            # someone else holds it: skip, or try later
```

| Method | Returns | Network |
|---|---|---|
| `try_acquire(organisation_id, name, ttl, *, request_id=None)` | `AcquireResult(acquired, token, expires_at, replayed)` | ≤ 3 attempts, best-effort 5 s |
| `renew(organisation_id, name, token, ttl)` | `RenewResult(renewed, expires_at)` | ≤ 3 attempts, best-effort 5 s |
| `is_held(organisation_id, name)` | `bool` | one `GET`, never retried |
| `release(organisation_id, name, token)` | `True` released, `False` wrong or expired token | one `POST`, never retried |

`organisation_id` comes first, as in the other delegates' `list(organisation_id)`. `try_acquire` never
waits for another holder: `acquired=False` comes back at once. There is no blocking acquire.

### Renewing a lease

`renew` extends the lease to at least `ttl` from now, if `token` still holds the lock. comand **never
shortens** a lease: a renew for less time than is left keeps the current expiry. The token does not
change. A wrong or already expired token gives `renewed=False` (not an error); the lock is then gone or
someone else's, so stop working on it.

## Inputs

- **`organisation_id`:** an `int`, required.
- **`name`:** 1–200 characters of `[A-Za-z0-9_-]` (comand's own rule). Use **opaque, non-PHI names**
  such as a job id or a hash. Never use patient names, MRNs or SSNs: the name travels in the URL path of
  `is_held`, where proxies and access logs can record it.
- **`ttl`:** a required `timedelta`, more than 0 and at most 24 h. It is rounded **up** to whole
  milliseconds. Leave **headroom**: pick a TTL well above your worst-case work time (and the 5 s call
  budget), or renew in time. The lock expires on its own when the TTL ends, even if your work is still
  running, and another agent can then take it.
- **`token`:** the owner token from `AcquireResult.token`, 1–64 characters. Keep it to yourself. It is
  hidden from `repr`, `model_dump` and validation errors.
- **`request_id`:** optional, a canonical lowercase UUIDv7. Pass your own only to retry an acquire
  whose outcome was unknown (see below).

Invalid input raises `LockValidationError` (its `field` names the argument) **before** any network call.

## Outcomes and errors

Every lock error derives from `LockError`. None of them is a `requests.HTTPError`, so code that catches
`HTTPError` will not see them. No error carries the token, the bearer credential or the lock name.

| Error | comand reply | Meaning | What to do |
|---|---|---|---|
| `LockValidationError(field)` | 400 `validation_error` | Bad argument, or comand rejected one (`request_id` reused for another name, or outside the window) | Fix the input; check NTP for `request_id` |
| `LockOutcomeUnknown(request_id)` | timeout, lost reply, 504, other 5xx; a 400 after one of these | The call may have taken effect | See below |
| `LockLeaseEnded(request_id, expires_at)` | 409 `lease_ended` on acquire | A retried acquire found its lease already ended. `expires_at` is `None`: comand does not send it | Treat as not acquired; start again with a new `request_id` |
| `LockBackendUnavailable` | 503 `backend_unavailable` | comand's lock store was unavailable (or the feature is off) and the call had no effect | Try later |
| `LockRateLimited` | 429 `TOO_MANY_REQUESTS` | The organisation's rate limit, and no retry fitted in the budget | Back off |
| `LockQuotaExceeded(limit)` | 409 `limit_exceeded` | Too many live locks. `limit` is `"scope"` (this organisation) or `"global"` (all of comand). Not retried | Release locks you no longer need |
| `LockAuthError(status, code)` | 401; 403 `forbidden`; 404 `NOT_FOUND` | Refused. 403 `forbidden`: a member without the datastructures role. 404: not a member of that organisation (comand hides whether it exists). `status`/`code` are `None` when the identity provider refused the credential | Check the service account and `organisation_id` |
| `LockError` | anything else | A reply the SDK does not recognise (unknown shape, redirect, non-JSON) | Report it |

### Handling `LockOutcomeUnknown`

For **acquire**, comand may have granted the lock without the reply reaching you. Retry with the same
id: comand replays the original result, so you never get two grants.

```python
try:
    result = locks.try_acquire(org, name, ttl)
except LockOutcomeUnknown as err:
    result = locks.try_acquire(org, name, ttl, request_id=err.request_id)   # replayed=True if it had been granted
```

A replayed grant has `replayed=True` and the same token. If its lease has meanwhile ended you get
`LockLeaseEnded`.

For **renew**, `LockOutcomeUnknown` (with `request_id=None`: renew has no request id) means the lease may
or may not have been extended. Calling `renew` again with the same token is safe, because a renew only
ever extends.

For **release**, `LockOutcomeUnknown` (with `request_id=None`) means the lock may still be held. It is
never retried automatically. Call `release` again, or let the TTL end it.

**Never log a whole `LockOutcomeUnknown` object** (for example its `__dict__` or a structured dump of
its attributes): it carries the `request_id`, which acts as a replay key until comand's window passes.
Its message (`str(err)`) is safe to log.

## `is_held` is advisory

`is_held(organisation_id, name)` reports the state at the moment comand answers. It changes neither the
holder's token nor its expiry. By the time you act on the answer the lock may have been taken or
released, so **only `try_acquire` decides** who gets the lock. Use `is_held` for monitoring and skipping
obvious work.

## Retries and timing

- `try_acquire` and `renew` make at most 3 attempts, within a best-effort 5 s that starts after the
  bearer token is fetched. Acquire keeps one `request_id`; renew resends the identical body. Each
  attempt's connect and read timeouts are `min(time left, 2 s)`. They retry transport errors, timeouts,
  503 and 504 after 0.2 s, and a 429 after its `Retry-After` (1 s when missing, capped at 5 s) if that
  fits in the time left.
- When retries run out: if any attempt might have reached comand the result is `LockOutcomeUnknown`;
  if every attempt got 503 it is `LockBackendUnavailable`; otherwise it is `LockRateLimited`.
- A 400 on a retry after a timeout or 504 is `LockOutcomeUnknown`, not `LockValidationError`: the
  earlier attempt may have applied, and comand's `request_id` check cannot tell. Only a 400 on the first
  attempt, or after nothing but 503s, is `LockValidationError`.
- `is_held` and `release` are sent once with `timeout=(2, 5)`.
- A cold token fetch (up to 30 s in `CredentialsSupplier`) happens before the 5 s budget starts.
- Requests never follow redirects. TLS verification is never disabled. An `http://` base URL is used as
  given, so use `https://` outside local development.

## Logging

The SDK logs lock calls only at DEBUG, on the `agency_sdk.delegates.locks_client` logger: operation,
attempt number, status and elapsed time. It never logs the name, token, `request_id` or bearer.

## Testing

Unit and contract tests run offline (`pytest`). `test_locks_contract.py` checks the pinned fixture's
sha256 and replays all of its steps. The integration suite runs against comand on gts-local-environment
(`pytest -m integration`, see [local_e2e.md](local_e2e.md)) with `AGENCY_ORG_ID` set to an organisation
where the service account has the datastructures role. It checks the 50-way race, expiry, a comand
restart, lost replies and live reply shapes against the pinned fixture, and it skips when comand is not
reachable. `LOCKS_CAPTURE_FIXTURES=1` writes scrubbed live replies to `LOCKS_CAPTURE_DIR` for diagnosis
only; the pinned fixture is never overwritten.
