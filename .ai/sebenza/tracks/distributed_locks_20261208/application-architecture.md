# Application Architecture — distributed named lock (SDK)

Back to [design.md](./design.md).

## Narrative

`AgencyClient` gets a `structures` attribute: a plain `StructuresClient` holder whose only member is `locks`. `LocksClient` is the public lock surface. It validates inputs before any network call, builds the `{action, payload}` envelope and parses replies into typed results.

It does not use `BaseDelegateClient._send_with_retry`, whose waits and retry rules do not fit (design OQ-3). Instead a private send loop is given its HTTP call, clock and sleep, so tests can replace them. The default HTTP call looks up `requests.request` at call time, so the repository's `stub_requests` test fixture (`agency_sdk/test/conftest.py`) intercepts it.

Inside one error boundary, the loop:
- fetches the bearer token;
- sends with `allow_redirects=False`;
- maps status and body to a `LockError` subclass.

It records the outcome inside the `except` block and raises only after leaving it, so no exception carries the original `requests` error, which holds the request headers and the client secret. `LockError` derives from `Exception`, not `HTTPError`, so callers catching `HTTPError` will not see lock errors. `locks_dto.py` holds `AcquireResult` (token `repr=False, exclude=True`), the action constants (`renew` reserved) and the exception tree. `_uuid7()` is a private function.

## Diagram

```mermaid
flowchart LR
  subgraph SDK[agency_sdk]
    F[AgencyClient<br/>structures attribute] --> S[StructuresClient<br/>plain holder]
    S --> L[LocksClient<br/>try_acquire / is_held / release]
    L --> V[Validators + _uuid7]
    L --> D[locks_dto.py<br/>AcquireResult, action constants, LockError tree]
    L --> X[Send loop<br/>per-method rules, deadline, no redirects]
    X --> M[Error mapper<br/>status + code to LockError]
    X --> CS[CredentialsSupplier<br/>bearer_token]
    X --> RA[session_templates_client._retry_after, imported as-is]
  end
  X -- HTTPS --> C[comand Structures API<br/>POST locks/_command, GET locks/name]
  B[BaseDelegateClient<br/>unchanged] -. not used by locks .- L
```

## Method rules

Attempts include the first. "Ambiguous" means comand may have committed: transport error, timeout, 504 or other 5xx. "n/a" means comand never returns that code for that method; if it does, the unknown-shape row applies.

| | `try_acquire` | `is_held` | `release` |
|---|---|---|---|
| Deadline / attempts | 5 s best-effort, ≤ 3, 0.2 s between ambiguous/503 retries | one attempt, timeout (2, 5) | one attempt, timeout (2, 5) |
| Retried | transport, timeout, 503, 504, 429 `rate_limited` | never | never |
| `request_id` | same on every attempt | none | none |
| Retries exhausted | any ambiguous → `LockOutcomeUnknown(request_id)`; else all 503 → `LockBackendUnavailable`; else `LockRateLimited` | n/a | n/a |
| Other 5xx | `LockOutcomeUnknown(request_id)`, not retried | `LockBackendUnavailable` | `LockOutcomeUnknown` |
| Transport, timeout, 503, 504 | (retried) | `LockBackendUnavailable` | `LockOutcomeUnknown` |
| 404 (no Structures API) | `LockBackendUnavailable` | `LockBackendUnavailable` | `LockBackendUnavailable` |
| 400, 409 `request_id_conflict` | `LockValidationError(field)` | `LockValidationError` | `LockValidationError` |
| 409 `lease_ended` | `LockLeaseEnded` | n/a | n/a |
| 401 / 403 | `LockAuthError` | `LockAuthError` | `LockAuthError` |
| 429 quota / capacity | `LockQuotaExceeded` | `LockQuotaExceeded` | `LockQuotaExceeded` |
| 429 `rate_limited` | (retried) | `LockRateLimited` | `LockRateLimited` |
| 3xx, unknown 200 shape, non-JSON | `LockError` | `LockError` | `LockError` |
| Bearer fetch fails | `LockAuthError` (IdP 4xx) / `LockBackendUnavailable` | same | same |

The mapper keys on the error code, because two 409 codes and two 429 codes map to different exceptions (design OQ-4).

## Decisions

1. No `BaseDelegateClient` subclass; only `CredentialsSupplier` and the base URL are reused, and `_send_with_retry` stays unchanged.
2. The send loop is given its HTTP call, clock and sleep; the HTTP call is looked up at call time, so the stubs and the `no_sleep` fixture work.
3. One error boundary covers token fetch, send and parse. Errors are raised outside the `except` block, so no `requests` error is attached as `__cause__` or `__context__`.
4. The parser accepts only the handover's reply shapes (design OQ-1). `Retry-After` comes from the existing `_retry_after()`, imported unchanged.
5. `structures` is an attribute set in `__init__` (the handover chose attribute access, unlike the method-style accessors); no I/O, no lock. Exports go in `agency_sdk/__init__.py`.

## Risks

1. If design OQ-1 to OQ-4 are answered differently, the mapper or payload need rework.
2. Callers must treat `replayed=True` and `LockLeaseEnded` as normal outcomes; docs and tests show both.
3. `LockOutcomeUnknown` stays possible; a lost `release` reply leaves the lock held until its TTL ends.
4. Attribute-style `structures` differs from the other delegates' accessor methods.
5. SDK/comand contract drift is invisible to offline stubs until integration fixtures are refreshed.
