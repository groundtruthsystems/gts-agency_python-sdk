# Data Architecture — distributed named lock (SDK)

Back to [design.md](./design.md).

## Narrative

The SDK persists nothing. comand owns lock state in Redis; the SDK validates, sends and parses, all in memory. Pydantic v2 DTOs in snake_case model the `_command` envelope, its payloads and its replies.

`AcquireResult` enforces these invariants:
- `acquired=True` ⇒ a 1–64-character token and an aware `expires_at`;
- `acquired=False` ⇒ `token is None` and `replayed=False`.

The token is a field with `repr=False, exclude=True`. Callers read `.token`; the release request DTO serialises it normally. `expires_at` arrives as RFC3339 UTC with milliseconds and is parsed to an aware `datetime`; a naive value raises.

The lock name travels in the acquire and release bodies, and in the `is_held` **URL path**. The path is a second channel the SDK does not control: urllib3's DEBUG logs, OpenTelemetry `requests` spans and ingress access logs can all record it. The SDK itself never attaches the name to a log record or span at any level. Names must therefore be opaque, non-PHI resource ids.

Retention is all on comand's side:
- a lock record lives ≤ its TTL (≤ 24 h);
- a replay record outlives the lease long enough to answer `lease_ended`;
- audit rows are kept under comand's policy (design OQ-5, OQ-7).

## Diagram

```mermaid
flowchart LR
  A[Agent code<br/>name, ttl, token] -->|validate, ceil ttl_ms, mint UUIDv7| S[SDK LocksClient<br/>in-memory DTOs only]
  S -->|body: name, ttl_ms, request_id, token on release| C[comand<br/>source of truth]
  S -->|URL path: name on is_held| P[(urllib3 DEBUG, OTel spans, ingress logs)]
  C -->|lock record ≤ TTL; replay record; audit| R[(Redis + comand audit)]
  C -->|acquired, token, expires_at, replayed / released / held| S
  S -->|AcquireResult: aware datetime, token hidden| A
```

## Decisions

1. Stateless SDK with no cache: `is_held` always reads comand live.
2. `ttl_ms` is the integer ceiling of the `timedelta`, within (0, 24 h]: no sub-millisecond truncation to 0 and no floats on the wire.
3. `request_id` is the idempotency key, reused across one acquire's retries. It is treated as sensitive: never logged, and carried only on `LockOutcomeUnknown` and `LockLeaseEnded`.
4. Timestamps become aware `datetime`s at the DTO boundary.
5. The token is `Field(repr=False, exclude=True)` on `AcquireResult` only, plus `hide_input_in_errors`.

## Risks

1. Names are caller-chosen and up to 2000 characters. They land in comand logs, Redis keys and URL paths, and the charset cannot stop PHI such as `mrn123456`.
2. A caller may log the token or `request_id` after `LockOutcomeUnknown`.
3. If a 2000-character name exceeds comand's key or URL limits, the SDK sees an unmapped 4xx (design OQ-5).
4. `expires_at` is server time; comparing it locally is advisory only.
5. Within a lease, a `request_id` plus the name can recover the token if comand's replay scoping is loose (design OQ-5).

## Classification

| Field | Class | Handling |
|---|---|---|
| `token` | Secret (bearer) | `repr=False, exclude=True`, hidden in validation errors; never logged, traced or put in exception text; sent only in the release body |
| `request_id` | Sensitive (replay handle) | Never logged; only on `LockOutcomeUnknown` / `LockLeaseEnded` |
| `name` | Internal, caller-chosen; non-PHI by contract | `re.fullmatch` regex; docs require opaque ids; never in SDK logs or spans; URL-path exposure documented |
| `ttl_ms`, `expires_at`, `acquired`, `released`, `replayed`, `held`, `action` | Internal | Typed and validated |
| Bearer JWT, client secret | Secret | Existing `CredentialsSupplier`; never attached to lock errors |
| Lock record / replay record / audit (comand) | Secret-bearing (may hold the owner token), comand-owned | ≤ TTL / replay window / comand policy (design OQ-5, OQ-7) |

Open questions for this domain are carried as design OQ-5 and OQ-7.
