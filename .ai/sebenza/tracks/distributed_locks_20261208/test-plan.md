# Test Plan — distributed named lock (SDK)

Back to [design.md](./design.md). "Inbox AC n" is the inbox note's numbering (1–8). "AC-nn" and "NFR-05" are the handover's numbering. "OQ-n" refers to design.md's open questions. The method rules referred to below are the table in [application-architecture.md](./application-architecture.md#method-rules).

## Strategy

Most behaviour lives in the SDK: validation, the TTL ceiling, UUIDv7, the send loop, error mapping and redaction. Most tests are therefore offline unit tests on stubbed `requests` with a fake clock and sleep, following `test_stub_requests.py`.

A stub cannot prove comand's side of the contract. Two layers cover that:
- an integration suite (`-m integration`) run against gts-local-environment;
- recorded comand replies, replayed through the parser as contract fixtures.

Inbox AC 7 and 8 are proven only by the integration suite. Atomicity, replay scoping, quotas and org isolation belong to comand; we test only the SDK's half of each.

No new tooling.

## Test Levels

| Level | Scope | Tooling | Where it runs |
|---|---|---|---|
| Unit | Validation, UUIDv7, TTL ceiling, send loop with fake clock/sleep, method rules, parser, redaction, wiring | pytest, monkeypatched `requests`, `caplog`, pydantic | CI, offline (default `pytest`) |
| Contract | comand replies (success, each error, `Retry-After`) replayed through the parser; guards OQ-1 and OQ-4 | pytest with JSON fixtures (provenance per fixture: captured or hand-written provisional) | CI offline |
| Integration | Race, expiry, restart, lost reply and delayed retry via comand-proxy, `request_id` scoping, no-Redis-env flow | pytest `-m integration` | gts-local-environment + sibling comand build; opt-in |
| Static/security | bandit, mypy strict, black; no `verify=False`, no `random`, no `redis` import | Existing commands in CLAUDE.md | CI / release gate |
| Manual review | `docs/locks.md` content | Reviewer checklist | Track review |

## Scenarios

Priority: P0 = must pass to close; P1 = should; P2 = nice to have.

| TS | Covers | Level | Pri | Given / When / Then | Evidence |
|---|---|---|---|---|---|
| TS-01 | UC-01, Inbox AC 1 | Unit | P0 | Stub returns acquired; `try_acquire(2, "job-1", 30s)` → one POST to `/api/structures/locks/_command` with `organisation: 2`, `ttl_ms=30000`, UUIDv7 `request_id`; result has token and aware `expires_at`. | Recorded request; result fields |
| TS-02 | UC-01, frozen contract | Unit | P0 | Every `_command` reply is `{action, payload}`: enveloped acquire success and refusal, enveloped release, flat `{held}` parse. A flat acquire success, an `action` that differs from the request, `held` not a bool, or any other shape raises `LockError`. | Parametrised parse/raise |
| TS-03 | UC-01a, Inbox AC 2 | Unit | P0 | Stub returns `acquired:false` → `acquired=False`, `token None`, `replayed False`, one call, no sleep. | Count 1; sleep log empty |
| TS-04 | UC-01b, Inbox AC 6 | Unit | P0 | ttl `None`, `0`, negative, int `30`, `"30s"`, `timedelta(0)` → `LockValidationError(field="ttl")`, zero calls. | Field; count 0 |
| TS-05 | UC-01b | Unit | P0 | 0.4 ms → `ttl_ms=1`; 1 ms → 1; 1.0001 ms → 2; 24 h → 86400000; 24 h + 1 µs → `field="ttl"`. | Sent `ttl_ms`; no call on reject |
| TS-06 | UC-01c | Unit | P0 | Names `""`, 201 chars, space, `.`, `:`, `/`, unicode, `"job\n"` → `field="name"`, no call; 1- and 200-char `[A-Za-z0-9_-]` names accepted (comand's `^[A-Za-z0-9_-]{1,200}$`). | Exception; accepted names reach stub |
| TS-07 | UC-01c, UC-03 | Unit | P0 | Token `""`, 65 chars, non-str → `field="token"`; `request_id` uppercase, unhyphenated, UUIDv4, empty → `field="request_id"`; no call. | Field; count 0 |
| TS-08 | UC-01c | Unit | P1 | Generated ids are canonical lowercase UUIDv7 (version 7, RFC variant); 1000 are unique. | Regex/nibbles; set size |
| TS-09 | UC-01d | Unit | P0 | Two transport errors then success → three POSTs, same `request_id`; never a fourth. | Request log; count 3 |
| TS-10 | UC-01d | Unit | P0 | Fake clock: all 503 → `LockBackendUnavailable`; any 504/timeout/transport → `LockOutcomeUnknown(request_id)`. Connect and read timeouts each `min(time left, 2 s)`; sleep log exactly [0.2, 0.2]; no attempt starts after the deadline. | Exception; recorded `timeout` args; clock |
| TS-11 | UC-01d, UC-01g | Unit | P0 | `ReadTimeout` is retried; 400, 401, 403, 404 and 409 are final; other 5xx (500, 502) → `LockOutcomeUnknown(request_id)` after one call. | Counts; exception |
| TS-12 | UC-01e | Unit | P0 | First attempt times out; retry returns `replayed:true` with the same token → `acquired=True, replayed=True`. | Flags; token equal |
| TS-13 | UC-01f | Unit | P0 | Retry gets 409 `lease_ended` → `LockLeaseEnded` carrying `request_id`; `expires_at` is `None` when comand omits it (the frozen contract does) and parsed when present. | Attributes |
| TS-14 | UC-01g | Unit | P0 | Each frozen-contract error maps per the method rules: 400 `validation_error` → `LockValidationError(field)` (`ttl_ms` reported as `ttl`); 401/403 `forbidden` and 404 (not a member) → `LockAuthError`; 409 `limit_exceeded` → `LockQuotaExceeded(limit="scope"|"global")`, not retried; 429 → `LockRateLimited`; 503 → `LockBackendUnavailable`; 504 → `LockOutcomeUnknown`. Every class derives from `LockError`, not `HTTPError`. | Parametrised class + field |
| TS-15 | UC-01g, spoofed body | Unit | P0 | 200 `acquired:true` without token, unknown 200 shape, non-JSON body, 307 redirect → `LockError`; never a success or raw `requests` error. | Raises `LockError` |
| TS-16 | UC-01h, OQ-3 | Unit | P0 | 429 `TOO_MANY_REQUESTS` + `Retry-After: 1` → sleep 1, retry with same `request_id`, counts toward 3 attempts; missing, garbage or HTTP-date header → 1 s default; `Retry-After: 6` → capped at 5 s, which exceeds the time left, so stop; header > time left → `LockRateLimited` at once; earlier ambiguous attempt → `LockOutcomeUnknown`. | Sleep log; exception |
| TS-17 | UC-02, Inbox AC 3 | Unit | P0 | `is_held(2, "job-1")` → one GET `…/locks/job-1?o=2` with no body and no `request_id` → `bool`; invalid name raises with no call. | URL, method; bool |
| TS-18 | UC-03, Inbox AC 5 | Unit | P0 | `release(2, name, token)` → one POST `{action:release, organisation:2, payload:{name, token}}`, `timeout=(2, 5)`; `released:true` → `True`. | Body; timeout arg |
| TS-19 | UC-03a, Inbox AC 5 | Unit | P0 | `released:false` → `False`, no exception. | False |
| TS-20 | UC-03b | Unit | P0 | Timeout, transport, 503, 504, 500 → `LockOutcomeUnknown`; 429 → `LockRateLimited`; always exactly one POST. | Count 1; exception |
| TS-21 | UC-03 | Unit | P1 | Release with a bad name or token → `LockValidationError` before any call. | Count 0 |
| TS-22 | NFR-05, leak threat | Unit | P0 | Canary token, bearer, client secret and lock name appear nowhere (name: DEBUG `caplog` and exception text): `repr`, `str`, `args`, `model_dump`, pydantic errors, `__cause__`, `__context__` (must be `None`), DEBUG `caplog`. Includes a stub error body that echoes the canary token, and a failing token fetch. | Canaries absent; context None |
| TS-23 | Bearer / org threats, OQ-2 | Unit | P0 | Every request carries `Authorization: Bearer` and the caller's `organisation_id` (body `organisation` on `_command`, query `o` on GET), never one read from the token; a non-integer or missing `organisation_id` → `LockValidationError(field="organisation")` with no call. 401/403 → `LockAuthError` after one call. | Captures |
| TS-24 | UC-06, AC-10 | Unit | P1 | With `REDIS_*` env cleared and the `redis` import blocked, the stubbed flow passes and `redis` is never imported. | `sys.modules` |
| TS-25 | UC-07 | Unit | P1 | `renew` is public and sends `{action:"renew", organisation, payload:{name, token, ttl_ms}}` with no `request_id`; `LockAction.RENEW == "renew"`. | Request log |
| TS-26 | App R4, handover §1 | Unit | P1 | `client.structures.locks` is the same object each time and constructing it makes no call; errors are exported; the constructor signature is unchanged; `session_templates_client.py` is unmodified. | Identity; count 0; git diff |
| TS-27 | Sec decisions | Static | P0 | New module passes bandit (no B311/B501/B113), mypy strict and black. | Zero findings |
| TS-28 | Data R4 | Unit | P2 | `expires_at` with milliseconds parses to an aware UTC datetime; a naive value raises. | Equality; raise |
| TS-29 | Business rules | Manual | P1 | `docs/locks.md` covers: never logging a whole `LockOutcomeUnknown` (it carries `request_id`), TTL headroom, `is_held` is advisory, `LockOutcomeUnknown` handling, opaque non-PHI names (and why: URL-path exposure), minimum comand version, NTP. | Checklist |
| TS-30 | UC-01a, Inbox AC 2, 7 | Integration | P0 | 50 threads `try_acquire` the same fresh name → exactly one `acquired=True`, 49 `False`. | Counts |
| TS-31 | UC-01, 02, 03, 06; Inbox AC 1, 3, 5 | Integration | P0 | With Redis env unset: acquire → `is_held` True → wrong-token release False → release True → `is_held` False. | Values in order |
| TS-32 | UC-04, UC-03a, Inbox AC 4 | Integration | P0 | Acquire with a 1 s TTL, wait past it → a second agent acquires; old-token release → `False`. | Values |
| TS-33 | UC-05, Inbox AC 8 | Integration | P0 | Acquire, restart comand only (Redis keeps running), `is_held` True, `release(token)` → `True`. A Redis restart is out of scope. | Values after restart |
| TS-34 | UC-01d, UC-01e | Integration | P0 | comand-proxy drops the first acquire reply after commit → retry returns `replayed=True` with the same token. | Flags; token |
| TS-35 | Replay threat, OQ-5 | Integration | P0 | Reusing one `request_id` on a different name → `LockValidationError(field="request_id")`, no token. Same `request_id` from another org is deferred to comand's tests (OQ-5). | Exception |
| TS-36 | Contract drift | Integration | P0 | Live replies (success, not-acquired, release, held, 400, 401/403, 404, 409s, 429 via a burst) match the shapes in the pinned server fixture. `LOCKS_CAPTURE_FIXTURES=1` writes captures to a diagnosis directory only; it never replaces the pinned fixture. | Shape match |
| TS-37 | Retry storm | Unit | P1 | 50 concurrent `try_acquire` against an all-503 stub: each makes ≤ 3 calls with fixed 0.2 s sleeps inside the deadline. | Calls ≤ 150 |
| TS-38 | UC-01f | Integration | P0 | Acquire with a 1 s TTL. comand-proxy drops the reply and delays the retry 1.5 s, so the retry lands after the lease ends → `LockLeaseEnded`. Total time stays under 5 s. | Exception; elapsed < 5 s |
| TS-39 | UC-02a | Unit | P0 | `is_held` sends exactly one GET with `timeout=(2, 5)`: transport/timeout/503/504/500 → `LockBackendUnavailable`; 401/403/404 → `LockAuthError`; 429 → `LockRateLimited`. | Count 1; exception |
| TS-40 | UC-02, Inbox AC 3 | Integration | P1 | Acquire one lock with a 2 s TTL; call `is_held` 5×; its `expires_at` is unchanged and `release(token)` → `True`. On a second lock, `is_held` calls do not delay its expiry. | Values; timing |
| TS-41 | TLS / redirect threat | Unit | P0 | Every call, the `is_held` GET included, passes `allow_redirects=False` and never `verify=False`; an `http://` base URL is used as given. | Recorded kwargs; URL |
| TS-42 | Token-fetch failure | Unit | P0 | `bearer_token()` raises HTTP 401 → `LockAuthError`; a transport error → `LockBackendUnavailable`; no HTTP call to comand; no deadline started. | Exception; count 0 |
| TS-43 | Frozen contract | Contract | P0 | The pinned copy of comand's `structures_locks_contract.json` (gts-agency 9de4ba37) keeps its recorded sha256; every step is replayed offline, renew included: the request the SDK builds matches the fixture body, and the fixture's reply maps to the expected result or error. Sequences TS-79, TS-80 and TS-81 pass in full. | sha256; per-step match |
| TS-44 | UC-07 | Unit | P0 | `renew(2, name, token, 60s)` → `RenewResult(renewed=True, expires_at)` and the token is unchanged; `renewed:false` → `renewed=False, expires_at=None`, no exception; bad org, name, token or ttl → `LockValidationError` with no call. | Result; count 0 on reject |
| TS-45 | UC-07, c1-P-4 | Unit | P0 | Renew retries like acquire: 504 then 200 → `renewed=True` with the same body sent twice; all 503 → `LockBackendUnavailable`; any timeout/504 then exhaustion → `LockOutcomeUnknown(request_id=None)`; 429 honours `Retry-After`. | Request log; exception |
| TS-46 | c1-P-4, operator 01M9DKRZ6P3MDR6AQMT01NH7A0 | Unit | P0 | Acquire and renew: a 400 (`field=request_id` for acquire) on a retry after a timeout or 504 → `LockOutcomeUnknown`; the same 400 on the first attempt → `LockValidationError`. | Exception per case |

## Traceability

| Item | Scenarios |
|---|---|
| UC-01 | TS-01, TS-02, TS-08, TS-31 |
| UC-01a | TS-03, TS-30 |
| UC-01b | TS-04, TS-05 |
| UC-01c | TS-06, TS-07, TS-08, TS-21 |
| UC-01d | TS-09, TS-10, TS-11, TS-34 |
| UC-01e | TS-12, TS-34 |
| UC-01f | TS-13, TS-38 |
| UC-01g | TS-11, TS-14, TS-15, TS-23 |
| UC-01h | TS-16, TS-37 |
| UC-02 | TS-17, TS-31, TS-40 |
| UC-02a | TS-39 |
| UC-03 | TS-18, TS-21, TS-31 |
| UC-03a | TS-19, TS-31, TS-32 |
| UC-03b | TS-20 |
| UC-04 | TS-32 |
| UC-05 | TS-33 |
| UC-06 | TS-24, TS-31 |
| UC-07 | TS-25 |
| Inbox AC 1 / 2 / 3 / 4 | TS-01, TS-31 / TS-03, TS-30 / TS-17, TS-31, TS-40 / TS-32 |
| Inbox AC 5 / 6 / 7 / 8 | TS-18, TS-19, TS-31 / TS-04, TS-05 / TS-30 / TS-33 |
| Threat: stolen bearer; naming another org | TS-23, TS-42, TS-43 (`access_denied`: a non-member org answers 404) |
| Threat: token, bearer or client-secret leak | TS-22, TS-42 |
| Threat: PHI in lock name | TS-06, TS-29 (PHI-shape check is OQ-5) |
| Threat: `request_id` replay | TS-07, TS-35 |
| Threat: redirect or plain-HTTP token exposure | TS-15, TS-41 |
| Threat: retry storm | TS-10, TS-16, TS-37 |
| Threat: spoofed body / `Retry-After` | TS-15, TS-16 |
| Threat: lost release reply | TS-20 |
| Threat: squatting / hoarding (accepted) | TS-14 (quota mapping) |
| Risks: contract drift, OQ-1 to OQ-4 | TS-02, TS-16, TS-23, TS-36 |
| Risks: overrun, outcome unknown, advisory `is_held` | TS-10, TS-20, TS-29 |
| Risks: deadline overrun, cold token fetch | TS-10, TS-42 |
| Risk: clock skew | TS-28 |
| Risk: old comand (404) | TS-14, TS-39 |
| Risks accepted: shared JWT (T-018), no token revocation, `http://` (T-004), name length limits | TS-29 docs only; OQ-5 |

## Test Data & Environments

- All values are synthetic: names like `job-0001` or `test-lock-<uuid7>`. No MRN- or SSN-shaped names, and no real identifiers.
- Canary secrets are fixed fake strings (`CANARY-TOKEN-0001`, `CANARY-BEARER-0001`, `CANARY-SECRET-0001`).
- Unit and contract tests use stubbed `requests`, a fake clock and a fake `sleep`: no network and no real waits.
- The contract fixture is comand's own `structures_locks_contract.json`, pinned unchanged with its source commit and sha256 (revision phase-3a). The SDK keeps no contract fixtures of its own.
- Integration uses a throwaway org and service account on gts-local-environment, with lock names unique per run.
- TS-33 needs container control (`LOCKS_COMAND_RESTART_CMD`) and skips without it; the release run must have it. TS-34 and TS-38 drop the first reply in-process after comand received the request, which is what comand-proxy's drop-after-commit does, so they need no proxy (changed during implementation, phase-4-task-1).
- Only integration tests use real 1–2 s TTLs.
- Integration tests are excluded from the default run.

## Entry & Exit Criteria

- Entry (unit): the handover reply shapes and the method rules are fixed. Unit work does not wait for comand.
- Entry (integration): the sibling comand build is reachable on gts-local-environment, with comand-proxy.
- Exit: every P0 passes, and no P0 integration scenario is skipped on the release run.
- Exit: coverage of the new locks modules is above 80 % (`pytest --cov=agency_sdk`).
- Exit: bandit, mypy strict and black are clean on `agency_sdk/`.
- Exit: every UC and Inbox AC 1–8 has a passing scenario.
- Exit: the pinned contract fixture matches the comand release the SDK ships with (TS-43, TS-36).
- Exit: the TS-29 docs checklist is signed off.

## Coverage Map

Not produced: the Traceability table already shows each use case's fan-out, and a diagram of 42 scenarios would add nothing.

## Open Questions

1. Error-body keys and the `Retry-After` format are unconfirmed (OQ-4, OQ-3). TS-16 and the provisional TS-36 fixtures follow the handover until comand reports.
2. TS-35 assumes comand scopes replay by (organisation, name, `request_id`) (OQ-5).
3. If comand rejects PHI-shaped names, add a matching SDK check and scenario (OQ-5).
4. If the operator reverses the 429 retry (OQ-3), TS-16 becomes a no-retry mapping test.
5. Proving org isolation needs two orgs on local comand. Is a second tenant available, or does comand confirm in writing (OQ-2)?
