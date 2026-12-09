# Distributed named locks (`client.structures.locks`)

A TTL-bounded named lock that agents on different hosts can use to make sure only one of them works on a
resource at a time. The lock lives in comand (backed by Redis on the server side). The SDK never talks to
Redis and needs no Redis configuration. Every call uses the client's existing credential.

`client.structures` is a namespace for comand's distributed data structures. `locks` is its first member.

## Requirements

- **comand version:** a comand build that serves the Structures API (`POST /api/structures/locks/_command`
  and `GET /api/structures/locks/{name}`), from the gts-agency distributed-locks release onward. An older
  comand answers 404, which the SDK raises as `LockBackendUnavailable`.
- **NTP on agent hosts:** each acquire carries a time-ordered `request_id` (UUIDv7). comand rejects ids
  outside its replay window (30 s), so a host clock skewed by more than that makes every acquire fail
  with `LockValidationError(field="request_id")`.
- **Credential:** the agent's service account must be allowed `structures.locks`. comand takes the
  organisation from the token; the SDK never sends one.

## Quick start

```python
from datetime import timedelta

from agency_sdk import LockOutcomeUnknown

locks = client.structures.locks

result = locks.try_acquire("invoice-batch-0042", timedelta(seconds=60))
if result.acquired:
    try:
        do_work()                                   # finish well inside the TTL
    finally:
        locks.release("invoice-batch-0042", result.token)
else:
    pass                                            # someone else holds it: skip, or try later
```

| Method | Returns | Network |
|---|---|---|
| `try_acquire(name, ttl, *, request_id=None)` | `AcquireResult(acquired, token, expires_at, replayed)` | ≤ 3 attempts, best-effort 5 s |
| `is_held(name)` | `bool` | one `GET`, never retried |
| `release(name, token)` | `True` released, `False` wrong or expired token | one `POST`, never retried |

`try_acquire` never waits for another holder: `acquired=False` comes back at once. There is no blocking
acquire and no renew in this version (`renew` is reserved on the server's command endpoint).

## Inputs

- **`name`:** 1–2000 characters of `[A-Za-z0-9_-]`. Use **opaque, non-PHI names** such as a job id or
  a hash. Never use patient names, MRNs or SSNs: the name travels in the URL path of `is_held`, where
  proxies and access logs can record it.
- **`ttl`:** a required `timedelta`, more than 0 and at most 24 h. It is rounded **up** to whole
  milliseconds. Leave **headroom**: pick a TTL well above your worst-case work time (and the 5 s acquire
  budget). The lock expires on its own when the TTL ends, even if your work is still running, and
  another agent can then take it.
- **`token`:** the owner token from `AcquireResult.token`, 1–64 characters. Keep it to yourself. It is
  hidden from `repr`, `model_dump` and validation errors.
- **`request_id`:** optional, a canonical lowercase UUIDv7. Pass your own only to retry an acquire
  whose outcome was unknown (see below).

Invalid input raises `LockValidationError` (its `field` names the argument) **before** any network call.

## Outcomes and errors

Every lock error derives from `LockError`. None of them is a `requests.HTTPError`, so code that catches
`HTTPError` will not see them. No error carries the token, the bearer credential or the lock name.

| Error | Meaning | What to do |
|---|---|---|
| `LockValidationError(field)` | Bad argument, or comand rejected one (`request_id` reused for another name, or outside the window) | Fix the input; check NTP for `request_id` |
| `LockOutcomeUnknown(request_id)` | The call may have taken effect (timeout, lost reply, 504, other 5xx) | See below |
| `LockLeaseEnded(request_id, expires_at)` | A retried acquire found its lease already ended | Treat as not acquired; start again with a new `request_id` |
| `LockBackendUnavailable` | comand (or its store) was unavailable and the call had no effect; also 404 from an old comand | Try later |
| `LockRateLimited` | comand's per-organisation rate limit, and no retry fitted in the budget | Back off |
| `LockQuotaExceeded` | The organisation's lock quota or capacity is used up | Release locks you no longer need |
| `LockAuthError` | The credential was refused (comand or the identity provider) | Check the service account |
| `LockError` | Any reply the SDK does not recognise (unknown shape, redirect, non-JSON) | Report it |

### Handling `LockOutcomeUnknown`

For **acquire**, comand may have granted the lock without the reply reaching you. Retry with the same
id: comand replays the original result, so you never get two grants.

```python
try:
    result = locks.try_acquire(name, ttl)
except LockOutcomeUnknown as err:
    result = locks.try_acquire(name, ttl, request_id=err.request_id)   # replayed=True if it had been granted
```

A replayed grant has `replayed=True` and the same token. If its lease has meanwhile ended you get
`LockLeaseEnded`.

For **release**, `LockOutcomeUnknown` (with `request_id=None`) means the lock may still be held. It is
never retried automatically. Call `release` again, or let the TTL end it.

**Never log a whole `LockOutcomeUnknown` object** (for example its `__dict__` or a structured dump of
its attributes): it carries the `request_id`, which acts as a replay key until comand's window passes.
Its message (`str(err)`) is safe to log.

## `is_held` is advisory

`is_held(name)` reports the state at the moment comand answers. It changes neither the holder's token
nor its expiry. By the time you act on the answer the lock may have been taken or released, so **only
`try_acquire` decides** who gets the lock. Use `is_held` for monitoring and skipping obvious work.

## Retries and timing

- `try_acquire` makes at most 3 attempts under one `request_id`, within a best-effort 5 s that starts
  after the bearer token is fetched. Each attempt's connect and read timeouts are `min(time left, 2 s)`.
  It retries transport errors, timeouts, 503 and 504 after 0.2 s, and a 429 `rate_limited` after its
  `Retry-After` (1 s when missing, capped at 5 s) if that fits in the time left.
- When retries run out: if any attempt might have reached comand the result is `LockOutcomeUnknown`;
  if every attempt got 503 it is `LockBackendUnavailable`; otherwise it is `LockRateLimited`.
- `is_held` and `release` are sent once with `timeout=(2, 5)`.
- A cold token fetch (up to 30 s in `CredentialsSupplier`) happens before the 5 s budget starts.
- Requests never follow redirects. TLS verification is never disabled. An `http://` base URL is used as
  given, so use `https://` outside local development.

## Logging

The SDK logs lock calls only at DEBUG, on the `agency_sdk.delegates.locks_client` logger: operation,
attempt number, status and elapsed time. It never logs the name, token, `request_id` or bearer.

## Testing

Unit tests run offline (`pytest`). The integration suite runs against comand on gts-local-environment
(`pytest -m integration`, see [local_e2e.md](local_e2e.md)). It checks the 50-way race, expiry, a comand
restart and lost replies, and it skips when comand or comand-proxy is not reachable.
