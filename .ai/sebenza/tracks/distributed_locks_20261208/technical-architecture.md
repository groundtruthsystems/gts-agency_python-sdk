# Technical Architecture — distributed named lock (SDK)

Back to [design.md](./design.md).

## Narrative

This is an in-process library change. It adds no infrastructure, no dependency and no Redis client. `AgencyClient.structures` is a plain attribute built in `__init__`, and construction does no I/O. Calls use synchronous `requests`. `LocksClient` keeps no state beyond the shared `CredentialsSupplier`, which already has a refresh lock, so it is thread-safe.

The 5 s deadline for `try_acquire` is **best-effort**:
- It is measured on `time.monotonic()`. It starts once the bearer token is in hand, and that token is reused for every attempt of the call. A cold token fetch can take up to `CredentialsSupplier`'s 30 s; this is accepted and documented.
- Each attempt's `timeout=(connect, read)` is `min(time left, 2 s)` for each phase.
- `requests` timeouts apply per phase, so a DNS lookup or a slow trickle can still overrun.

Between retries the loop sleeps a fixed 0.2 s. On a 429 it waits per the existing `_retry_after()` instead: 1 s when the header is missing or unparseable, capped at 5 s, and it stops if the wait is longer than the time left. `is_held` and `release` each make a single attempt with `timeout=(2, 5)`, so they take 7 s at worst.

The SDK logs at DEBUG only: attempt number, status and elapsed time. It never logs the name, token, `request_id` or bearer. Hosts run NTP, because skew over 30 s (comand's `request_id` window) makes comand reject acquires. UUIDv7 does not promise ordering within one millisecond.

## Diagram

```mermaid
flowchart LR
  subgraph Host[Agent host: Python 3.12+, NTP-synced]
    AG[Agent threads] --> AC[AgencyClient.structures]
    AC --> LC[LocksClient: validate, UUIDv7, acquire: best-effort 5s, <=3 attempts]
    LC --> CS[CredentialsSupplier bearer cache]
  end
  LC -- HTTPS, per-attempt timeout, no redirects --> GW[Ingress / LB - external]
  GW --> CM[comand Structures API - external]
  CM --> RD[(Redis - external)]
  subgraph CI[CI]
    G[mypy strict, black 120, bandit, offline pytest] --> P[v* tag: PyPI via OIDC]
  end
  M[Manual pre-tag check: comand serves locks API, pytest -m integration ran, no P0 skipped] -.-> P
```

## Decisions

1. The acquire deadline is best-effort, on a monotonic clock that starts after a once-per-call token fetch. Each phase timeout is `min(time left, 2 s)`; `is_held` and `release` get `(2, 5)`.
2. A fixed 0.2 s sleep between retries: no jitter for at most two retries, and no `random`.
3. UUIDv7 is generated in-package from `secrets` plus wall-clock milliseconds and the version/variant bits, adding no dependency.
4. Version `0.0.4rc3`, additive. Rollback is yanking the rc; no consumer is affected unless it calls `structures`.
5. The release gate is a manual pre-tag check owned by the SDK maintainer: comand is deployed, and the integration run passed without skips. CI does not enforce it, because `publish.yaml` runs no integration step.

## Risks

1. Exactly-once acquire depends on comand replaying a retried `request_id` (design OQ-5).
2. 5 s may be too tight under comand load; callers then see `LockRateLimited` or `LockBackendUnavailable`.
3. A paused holder (GC, suspended VM) can outlive its lease undetected.
4. A cold token fetch or a slow DNS lookup can overrun the 5 s deadline.
5. Each attempt opens a new connection (no `Session`), so TLS handshakes eat into the deadline.
