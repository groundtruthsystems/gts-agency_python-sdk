# Business Architecture — distributed named lock (SDK)

Back to [design.md](./design.md).

## Narrative

The SDK gives agents a capability they lack today: exclusive work on a shared resource across distributed agents, with no lock infrastructure of their own. Agents call `client.structures.locks`; comand owns lock state.

Value: no duplicate or conflicting agent work, and a crashed agent never blocks others, because every lock has a TTL. Agents never touch Redis, so storage can change without agent changes.

Who does what:
- **Agent authors** consume the API.
- **The comand team** owns atomicity, durability, expiry, limits and the evidence for inbox AC 7–8.
- **The SDK maintainer** owns the release gate.
- **The operator** confirms design OQ-1 to OQ-3 and OQ-8, and keeps agent hosts on NTP.

Rules for agents:
- "Held elsewhere" is a normal result, not an error.
- `is_held` is advisory; only `try_acquire` decides.
- Choose a TTL with headroom, because overrunning it silently loses exclusivity.
- Lock names never carry PHI.
- Under rate limiting, agents see a bounded backoff, then `LockRateLimited`.

Success: inbox AC 1–8 pass, and the 50-way integration race has exactly one winner on every run.

## Diagram

```mermaid
flowchart LR
  subgraph Capabilities
    C1[Mutual exclusion on named resource]
    C2[Advisory lock visibility]
    C3[Safe hand-back by holder]
    C4[Self-healing via TTL expiry]
  end
  Agent([Agent author]) --> C1 --> C3
  Agent --> C2
  C1 -. held elsewhere: normal result .-> Agent
  C1 -. outcome unknown: agent decides .-> Agent
  C4 --> C1
  C1 & C2 & C3 --> SDK[SDK: validate, retry, typed errors]
  SDK -->|external dependency| comand[comand: atomicity, durability, limits]
  comand --> C4
  Operator([Operator]) -. NTP on agent hosts .-> SDK
  Maint([SDK maintainer]) -. release gate .-> SDK
  Future[Later structure types] -.-> SDK
```

## Decisions

1. `client.structures.locks` is a namespace (handover): later structure types are additive.
2. No Redis in the SDK; agents reach locks only through comand.
3. "Held by another agent" returns `acquired=False`; contention is normal flow.
4. Acquire retries a lost reply under one `request_id`; release is never retried.
5. Lock names are opaque, non-PHI resource ids: a business rule stated in `docs/locks.md`.

## Risks

1. Hard dependency on the comand build; AC 7–8 cannot be proven in this repository.
2. Unconfirmed design OQ-1 to OQ-3; overturning any means SDK rework.
3. Handover §0 preconditions, comand's catalogue registration and the credential issuer, are unconfirmed (design OQ-8).
4. A holder that overruns its TTL loses exclusivity; until gts-agency ships renew, long jobs need TTL headroom.
5. `LockOutcomeUnknown` leaves lock state ambiguous; agent authors need the documented handling.

Open questions for this domain: design OQ-1 to OQ-3 and OQ-8 (the operator confirms them).
