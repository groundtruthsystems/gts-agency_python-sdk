# Security Architecture — distributed named lock (SDK)

Back to [design.md](./design.md).

## Narrative

The SDK is a thin client; comand is the only enforcement point. Each call carries the existing `CredentialsSupplier` bearer (audience `comand`) over HTTPS, with certificate verification on and `allow_redirects=False`. A 3xx is a `LockError`, so a redirect can never re-send the owner token elsewhere. comand enforces the `structures.locks` permission and takes the organisation from the token (design OQ-2). 401 and 403 become `LockAuthError`.

Secrets are the owner token, the bearer and the client secret (NFR-05):
- One error boundary covers the bearer fetch, the send and the parse. The outcome is recorded inside the `except` and raised after it, so no lock error carries a `requests` exception, whose `.request` holds the bearer or the client secret, in `__cause__` or `__context__`.
- `AcquireResult` hides the token (`repr=False, exclude=True`), models use `hide_input_in_errors`, and exception text never copies a server error body.
- `request_id` can recover a token by replay, so it is never logged.

Lock names are checked with `re.fullmatch` and never logged; their URL-path exposure is documented. Retries are capped, and `release` is sent once.

## Diagram

```mermaid
flowchart LR
  subgraph Agent[Agent process - semi-trusted: bearer, client secret, owner token]
    AG[Agent code] --> LC[LocksClient: validate, UUIDv7, capped retry, one error boundary]
    LC --> CS[CredentialsSupplier]
  end
  subgraph Edge[Network - untrusted]
    TLS{{HTTPS, verify on, no redirects}}
  end
  subgraph CP[Control plane - trusted]
    CM[comand Structures API: authn, structures.locks, org from token, limits, audit]
  end
  subgraph DZ[Data zone]
    RD[(Redis lock state)]
  end
  LC -->|Bearer; name, ttl, request_id; token only in release| TLS --> CM
  CM -->|org-scoped keys| RD
  LC -. DEBUG logs: attempt, status, elapsed only .-> LOG[(Agent logs / OTLP)]
```

## Decisions

1. Authorization is server-side only; the SDK sends no organisation (design OQ-2), and 401/403 are never retried.
2. One error boundary includes `bearer_token()`. Exceptions are raised outside the `except` block, which canary tests check for the token, bearer and client secret.
3. `allow_redirects=False`, verification always on, no `http` rewriting.
4. Names are checked with `re.fullmatch`; the SDK never logs or traces them, and third-party sinks (urllib3, OTel, ingress) are documented. Docs require opaque non-PHI ids. Any PHI-shape check waits on design OQ-5.
5. `request_id` is sensitive: it is never logged, and appears only on `LockOutcomeUnknown` / `LockLeaseEnded`.

## Risks

1. A caller who logs a whole exception or response, or who puts PHI in a name, defeats the documentation-only controls.
2. The shared machine-to-machine JWT (T-018) now also controls locks, and it is not refreshed on 401 until it expires.
3. Any holder of `structures.locks` can squat on, probe or hoard any name in its org; only comand's quota limits this.
4. Tenant isolation rests on design OQ-2, which is unconfirmed.
5. `http://` base URLs remain accepted (T-004); no SDK-wide HTTPS guard exists. A cold bearer fetch can block for up to 30 s, outside the deadline (accepted).

## Threat Model

| STRIDE | Threat | Asset / Boundary | Severity | Likelihood | Status | Mitigation | Owner |
|---|---|---|---|---|---|---|---|
| Spoofing | Stolen bearer used to take or release locks | Bearer ↔ comand | High | Low | Mitigated | Short-lived JWT, aud `comand`, `structures.locks` check; no retry on 401/403 | comand + SDK |
| Elevation of privilege | Naming another organisation to reach its locks | Request ↔ comand org scope | High | Low | Open | SDK sends no org. Missing control: comand confirmation or a two-org test (design OQ-2) | comand |
| Elevation of privilege | Releasing a lock without its token | Lock record | Medium | Low | Mitigated | Server-side token comparison; wrong token → `False` | comand |
| Information disclosure | Token, bearer or client secret leaks via repr, logs, exception text, chained `requests` errors or an echoed error body | Agent process ↔ logs/traces | High | Medium | Mitigated | Hidden fields, one error boundary raising outside `except`, no body text in messages, canary tests | SDK |
| Information disclosure | PHI in a lock name reaches logs, spans or Redis | Name ↔ URL path, comand logs | Medium | Medium | Open | Regex, docs, no SDK logging. Missing control: PHI-shape check (design OQ-5) | SDK + comand |
| Tampering | `request_id` reuse replays another lease's token | Replay record | Medium | Low | Open | SDK mints UUIDv7, never logs it. Missing control: confirmed replay scoping (design OQ-5) | comand + SDK |
| Information disclosure | Token sent to a redirect target or over plain HTTP | Network | High | Low | Mitigated | `allow_redirects=False`, verify on; plain `http` remains a configuration risk (T-004) | SDK + deploy |
| Denial of service | Retry storm trips the org rate limit for peers | comand capacity | Medium | Medium | Mitigated | ≤ 3 acquire attempts, best-effort 5 s, `Retry-After`; `is_held` and release never retried | SDK |
| Denial of service | Squatting or hoarding names with 24 h TTLs | Lock namespace | Medium | Medium | Accepted | Max TTL, per-org quota (`LockQuotaExceeded`) | comand |
| Repudiation | Lost release reply leaves the caller unsure | Lock record | Low | Medium | Open | `LockOutcomeUnknown`. Missing control: comand audit confirmed (design OQ-7) | SDK + comand |
| Tampering | Spoofed error body or `Retry-After` forces long sleeps or a false success | Reply ↔ parser | Low | Low | Mitigated | Strict shapes; sleep capped at 5 s and the time left | SDK |

## Compliance

- Minimum necessary (164.502(b)): opaque name, TTL and token only; names must not carry PHI.
- Access control (164.312(a)): enforced by comand (design OQ-2).
- Audit (164.312(b)): comand's, unconfirmed (design OQ-7); SDK logs carry no ids or names.
- Transmission (164.312(e)): TLS, verification on, no redirects.
