# Design — distributed named lock (SDK half)

Track `distributed_locks_20261208`. Brief: [solution handover](../../solution-handover.md) ("handover §n" below cites its sections; its error table and the IDs AC-01…AC-10 and NFR-05 come from it). The server half, comand, lives in the **gts-agency** repository and is built in a sibling worktree.

> **Status.** The *operator* (the person who approves this inbox item and answers its requests) answered both design requests on 2026-12-08: lock names are `^[A-Za-z0-9_-]{1,2000}$`; gts-agency builds `renew` on the `_command` pattern, and the SDK only reserves it. **Revised 2026-12-09 (phase-3a): names are `^[A-Za-z0-9_-]{1,200}$` and the SDK implements `renew`, both per comand's frozen contract.** The answers are recorded on the inbox item. Open points are OQ-1…OQ-8 below: the operator confirms OQ-1–3 and OQ-8; comand's team answers OQ-4, OQ-5 and OQ-7; OQ-6 is for the gts-agency handover.

**Terms.** *gts-local-environment*: the local Docker stack running comand and Redis. *comand-proxy*: a fault-injection HTTP proxy in that stack that can drop or delay replies. *T-0nn*: rows of this repository's threat register, [SECURITY.md](../../SECURITY.md). *Inbox AC n*: the eight acceptance criteria in [inbox-note.md](../../inbox-note.md). *CredentialsSupplier*: the SDK's existing OAuth2 client-credentials token cache.

## Overview

The SDK adds `client.structures.locks` with `try_acquire(name, ttl=None, *, request_id=None)` (`None` is accepted by the signature and rejected at runtime), `is_held(name)` and `release(name, token)`. Each call uses the client's existing bearer token. Acquire retries a lost reply under the same `request_id`, so comand replays the original result rather than granting a second lock. `structures` is a namespace for later structure types. No Redis in the SDK. Per-method retry and error rules are in [application-architecture.md § Method rules](./application-architecture.md#method-rules).

## Actors

- **Agent**: system. Python code using `AgencyClient` with a service-account credential.
- **comand**: system. Serves the Structures API; owns lock state in Redis.
- **Operator**: person. Answers design requests; runs agent hosts (NTP) and reads errors.

## Use Cases

| ID | Actor | Trigger | Main flow (≤ 5 steps) | Covers |
|----|-------|---------|-----------------------|--------|
| UC-01 | Agent | Needs exclusive work on a resource | 1. `try_acquire(name, ttl)` 2. SDK validates, ceils TTL to ms, mints UUIDv7 3. `POST /api/structures/locks/_command` `{action: acquire, payload}` 4. Returns `AcquireResult(acquired=True, token, expires_at)` at once | Inbox AC 1, 4 |
| UC-01a | Agent | Lock held by another agent | 4'. Returns `acquired=False`, no token, no retry | Inbox AC 2, 7 |
| UC-01b | Agent | TTL missing, not a `timedelta`, ≤ 0 or > 24 h | 2'. `LockValidationError(field="ttl")`, no network call | Inbox AC 6 |
| UC-01c | Agent | Name fails `re.fullmatch(^[A-Za-z0-9_-]{1,2000}$)`, token not 1–64 chars, or caller `request_id` not canonical UUIDv7 | 2'. `LockValidationError(field=…)`, no network call | handover §2, operator |
| UC-01d | Agent | Retryable attempt: transport error, timeout or 504 (ambiguous: comand may have committed), or 503 (comand not reached) | 3'. Retry with the same `request_id`, ≤ 3 attempts in all, inside 5 s; then `LockBackendUnavailable` if every attempt got 503, else `LockOutcomeUnknown(request_id)` | handover §2 |
| UC-01e | Agent | Retry lands after comand committed the first attempt | 4'. comand replays: `acquired=True, replayed=True`, same token | handover §2 |
| UC-01f | Agent | Replayed lease already ended | 4'. `LockLeaseEnded(request_id, expires_at)` | handover §2 |
| UC-01g | Agent | Any other reply | 4'. Final, mapped per Method rules (other 5xx is ambiguous → `LockOutcomeUnknown(request_id)`) | handover §2 |
| UC-01h | Agent | 429 `rate_limited` | 3'. Wait per `Retry-After`, retry (counts toward the 3 attempts) if the wait fits the time left; else `LockRateLimited` | OQ-3 |
| UC-02 | Agent | Wants to know if a lock is taken | 1. `is_held(name)` 2. `GET /api/structures/locks/{name}` 3. Returns `bool`; no token, no state change. Advisory: only `try_acquire` decides | Inbox AC 3 |
| UC-02a | Agent | GET fails | 2'. Sent once, never retried: transport/5xx → `LockBackendUnavailable`, 401/403 → `LockAuthError`, 429 → `LockRateLimited` | Method rules |
| UC-03 | Agent (holder) | Work done | 1. `release(name, token)` 2. `_command` `{action: release}` sent once (5 s timeout) 3. Returns `True` | Inbox AC 5 |
| UC-03a | Agent | Wrong or expired token | 3'. Returns `False`; lock unchanged | Inbox AC 5 |
| UC-03b | Agent | No reply, or 5xx, to release | 2'. `LockOutcomeUnknown`; never retried | handover §2 |
| UC-04 | Agent | Holder crashed | SDK role: none beyond UC-01. comand expires the lock; another agent's `try_acquire` succeeds | Inbox AC 4 |
| UC-05 | Agent | comand restarted while lock held | SDK role: none beyond UC-03. The holder's token still releases it | Inbox AC 8 |
| UC-06 | Agent | Runs with no Redis variables set | UC-01–03 work through comand only | Inbox AC 7 (comand's atomicity), handover AC-10 |
| UC-07 | Agent (holder) | Needs a longer lease | 1. `renew(organisation_id, name, token, ttl)` 2. comand extends the lease (never shortens it) 3. `RenewResult(renewed, expires_at)`; token unchanged; wrong/expired token → `renewed=False`; a lost reply is retried with the same token (revision phase-3a) | operator |

_Use-case diagram: `flowchart LR` approximates UML (actors left, use cases as nodes)._

```mermaid
flowchart LR
  A([Agent])
  C([comand])
  A --> U1[UC-01 try_acquire]
  U1 -.-> U1a[UC-01a held elsewhere]
  U1 -.-> U1b[UC-01b bad TTL]
  U1 -.-> U1c[UC-01c bad name/token/request_id]
  U1 -.-> U1d[UC-01d retry ambiguous attempt]
  U1d -.-> U1e[UC-01e replayed]
  U1d -.-> U1f[UC-01f lease ended]
  U1 -.-> U1g[UC-01g final error mapped]
  U1 -.-> U1h[UC-01h rate limited, backoff]
  A --> U2[UC-02 is_held]
  U2 -.-> U2a[UC-02a GET fails]
  A --> U3[UC-03 release]
  U3 -.-> U3a[UC-03a wrong/expired token]
  U3 -.-> U3b[UC-03b release outcome unknown]
  A --> U4[UC-04 acquire after expiry]
  A --> U5[UC-05 release after restart]
  A --> U6[UC-06 no Redis config]
  A --> U7[UC-07 renew]
  U1 --> C
  U2 --> C
  U3 --> C
```

## Activity

Acquire send loop (UC-01, UC-01d–h). One `request_id`, at most 3 attempts, one best-effort 5 s deadline started after the bearer token is in hand.

```mermaid
flowchart TD
  S[try_acquire name, ttl] --> V{valid?}
  V -- no --> VE[raise LockValidationError]
  V -- yes --> B[get bearer token]
  B -- fails --> BE[raise LockAuthError / LockBackendUnavailable]
  B -- ok --> D[start 5 s deadline] --> P[POST _command action=acquire, timeout = min of time left, 2 s]
  P --> R{reply}
  R -- 200 acquired --> OK[AcquireResult acquired=True, replayed?]
  R -- 200 not acquired --> NO[AcquireResult acquired=False]
  R -- 409 lease_ended --> LE[raise LockLeaseEnded]
  R -- 4xx, 3xx, unknown shape --> MAP[raise mapped LockError]
  R -- other 5xx --> OU1[raise LockOutcomeUnknown]
  R -- 429 rate_limited --> RL{attempts < 3 and Retry-After fits?}
  R -- transport / timeout / 503 / 504 --> T{attempts < 3 and time left?}
  RL -- yes --> W1[sleep Retry-After] --> P
  RL -- no --> RLE[raise LockRateLimited, or LockOutcomeUnknown if an earlier attempt was ambiguous]
  T -- yes --> W2[sleep 0.2 s] --> P
  T -- no --> UE[raise LockBackendUnavailable if every attempt got 503, else LockOutcomeUnknown]
```

## Class

```mermaid
classDiagram
  class AgencyClient { +structures: StructuresClient }
  class StructuresClient { +locks: LocksClient }
  class LocksClient {
    +try_acquire(organisation_id, name, ttl=None, *, request_id=None) AcquireResult
    +is_held(organisation_id, name) bool
    +release(organisation_id, name, token) bool
    +renew(organisation_id, name, token, ttl) RenewResult
  }
  class RenewResult { renewed: bool; expires_at: datetime|None }
  class AcquireResult { acquired: bool; token: str|None (repr=False, exclude=True); expires_at: datetime|None; replayed: bool }
  class LockAction { <<constants>> ACQUIRE; RELEASE; RENEW }
  class LockError
  class LockValidationError { field: str }
  class LockOutcomeUnknown { request_id: str|None }
  class LockLeaseEnded { request_id: str; expires_at: datetime|None }
  LockError <|-- LockValidationError
  LockError <|-- LockAuthError
  LockError <|-- LockQuotaExceeded
  LockError <|-- LockRateLimited
  LockError <|-- LockBackendUnavailable
  LockError <|-- LockOutcomeUnknown
  LockError <|-- LockLeaseEnded
  AgencyClient --> StructuresClient
  StructuresClient --> LocksClient
  LocksClient ..> AcquireResult
  LocksClient ..> LockAction
  LocksClient ..> LockError
```

## Component

```mermaid
flowchart LR
  subgraph Agent process
    AG[Agent code] --> AC[AgencyClient.structures.locks]
    AC --> LC[LocksClient: validation, UUIDv7, send loop, error map]
    LC --> CS[CredentialsSupplier bearer_token]
  end
  LC -- HTTPS Bearer, no redirects: POST /api/structures/locks/_command, GET /api/structures/locks/name --> CM[comand Structures API]
  CM --> RD[(Redis: lock state)]
```

## Architecture

| Domain | Document | In scope |
|---|---|---|
| Business | [business-architecture.md](./business-architecture.md) | In scope |
| Application | [application-architecture.md](./application-architecture.md) | In scope |
| Technical | [technical-architecture.md](./technical-architecture.md) | In scope |
| Data | [data-architecture.md](./data-architecture.md) | In scope |
| Security | [security-architecture.md](./security-architecture.md) | In scope |

## Impact Analysis

- New: `agency_sdk/delegates/locks_client.py` (StructuresClient, LocksClient, send loop, error mapper, private `_uuid7()`) and `locks_dto.py` (reply DTOs, `AcquireResult`, action constants, `LockError` tree).
- `agency_sdk/client.py`: `__init__` sets `self.structures = StructuresClient(...)`; signature unchanged.
- `agency_sdk/__init__.py`: exports `AcquireResult` and the lock exceptions.
- `BaseDelegateClient`, `CredentialsSupplier` and every existing delegate unchanged; `locks_client.py` imports `_retry_after()` from `session_templates_client.py` as it is.
- No new dependency; no Redis client or configuration.
- Docs: README section, `docs/locks.md` (checklist in TS-29), CLAUDE.md delegate entry.
- Release `0.0.4rc3`. The SDK maintainer publishes it after a manual pre-tag check that comand serves `/api/structures/locks` and that `pytest -m integration` ran with no P0 skipped.

## Open Questions for Refinement

Other documents cite these as "design OQ-n".

- **OQ-1 (A1):** the SDK parses exactly the reply shapes in handover §2: flat acquire success, `{action, payload:{acquired:false}}`, `{action, payload:{released}}`, and GET `{held}`. Anything else raises. comand must confirm the mixed acquire shapes.
- **OQ-2 (A2):** organisation comes from the token only; the SDK sends none. Before release, comand must confirm this in writing, or a two-org integration test must prove it. **Resolved 2026-12-09 by comand's frozen contract: the caller sends `organisation`/`o`; the SDK takes a required `organisation_id` (revision phase-3a).**
- **OQ-3 (A3):** the 429 retry follows the operator's review answer "retry with backoff". Handover §2 says no retry. The operator should confirm.
- **OQ-4:** exact comand error-body keys (`code`/`field` per handover, or `error.type`/`error.details.code`).
- **OQ-5:** does comand scope replay by (organisation, name, `request_id`) with 409 on reuse? Does it reject PHI-shaped names? Does it cap key and URL length for 2000-character names? Does the replay record store the owner token, and how is it protected at rest?
- **OQ-6:** handover §2 says names are `[A-Za-z0-9._:-]{1,200}`; the operator's answer wins. The gts-agency handover must match.
- **OQ-7:** confirm comand audits acquire/release (subject, org, time, `request_id`) and its per-org rate limit (operator: 500/s, configurable).
- **OQ-8:** handover §0 also gates delivery on comand's catalogue registration and on the credential issuer. Who confirms those?
