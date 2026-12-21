# Security Architecture — files list filters

Back to [design.md](./design.md). `T-nnn` ids are rows of the project [threat register](../../SECURITY.md); `TS-nn` are [test-plan](./test-plan.md) scenarios.

## Narrative

Authentication is unchanged (bearer plus `o`). comand owns authorisation and filtering; a filter only adds AND
conditions, so it narrows and never widens. Filter values are PHI-capable: `list` adds no logging, and values reach
`requests` only through `params=`, never a string the SDK builds.

Third-party surfaces echo the full URL: urllib3's `connectionpool` request lines, the `requests.HTTPError` text,
and transport-error text (`ConnectionError`/`Timeout`), plus `exc.request.url`/`exc.response.url`. Handover §3
forbids logging a query-bearing URL at any level, so urllib3's lines get a **call-scoped redaction filter**. One
module-level `logging.Filter` is attached once, under a lock, to `urllib3.connectionpool`, `urllib3.util.retry` and
`urllib3.poolmanager`, and is never removed. It is inert unless a `ContextVar` depth counter, raised by a filtered
`list` call and lowered in `finally`, is above zero in the emitting context. When it is active, it formats the message
once, replaces each `?` up to the next whitespace, `"` or end of message with `?<redacted>`, and clears `args`. On any error it writes the constant
`<redacted>`, so it fails closed, and it never drops a record. No default, handler or level changes (§5). Exception text stays unchanged (§5; CLAUDE.md "no custom wrapping")
and is documented in the `list` docstring and the README "Files" section.

## Diagram

```mermaid
flowchart LR
  subgraph Caller["Caller process (PHI-capable)"]
    APP["Caller code"]
    LOG[("Caller log handlers / OTLP → Langfuse")]
  end
  subgraph SDK["SDK, in-process"]
    FC["AgencyFilesClient.list (pass-through)"]
    REQ["requests / urllib3"]
  end
  subgraph Server["comand (authority)"]
    API["GET /api/files: authz, validate, filter"]
    FS[("File metadata, PHI-capable names")]
  end
  APP -->|"prefix, name (opaque)"| FC --> REQ
  REQ -->|"TLS, Bearer, query string"| API
  API -->|"org-scoped read"| FS
  API -->|"200 narrowed page / 400 / 403"| REQ
  REQ -.->|"urllib3 request line, query redacted during filtered call"| LOG
  REQ -.->|"HTTPError str incl. URL"| APP
```

## Decisions

1. Authn/authz unchanged and server-authoritative; no local filtering or paging, so filters never widen access.
2. SDK surface: no filter value or query-bearing URL in any SDK log, exception message or repr; params via `params=` only.
3. Exceptions keep their types and text (§5). Docs: log the exception type and status/error code, never `str(exc)`, `repr(exc)` or `exc.request.url`/`exc.response.url`.
4. Permanent, inert-by-default filter on the three urllib3 loggers, active only in a context where a filtered `list` call is running (`ContextVar` depth, no add/remove race); unfiltered calls and other threads are untouched. Not covered and documented: `http.client` `debuglevel` (prints to stdout), and caller `requests` instrumentation `http.url` (T-014).
5. Proven by TS-09 (DEBUG capture with urllib3's own logging running over a mocked network boundary), TS-12 (filter scoping) and the TS-11 source guard (no log-emitting call in `list` or `base_client.py`).
6. Docstring warns that `prefix=""` lists all descendants, so a caller should pass `None`, not a computed empty string, to mean "no filter".

## Risks

1. Exception-text echo (`HTTPError`, transport errors) cannot be closed without changing error text (§5); residual risk rests on caller discipline.
2. Callers' own wrappers, APMs or `requests` hooks may log URLs; this is outside SDK control and is covered by docs only.
3. A urllib3 upgrade (2.6.3 today) could add a URL-bearing line on another logger; TS-09 scans real output, so it fails rather than silently passes.
4. A pre-C1 server that ignores unknown keys would return an unfiltered listing; the release gate (C1 deployed + canary) covers it.
5. Close-out: the new I-row extends T-007/T-014/T-044 (PHI in URLs/logs) with a new asset, the Files API query string; plain `http://` base URLs expose it in transit (T-004).

## Threat Model

| STRIDE | Threat | Boundary | Sev. | Lik. | Mitigation |
|---|---|---|---|---|---|
| I | Filter values leak via urllib3 DEBUG/WARNING request lines | transport → log sinks (incl. OTLP) | Med | Med | Call-scoped redaction filter (Decision 4); TS-09, TS-12 |
| I | Filter values leak via `HTTPError` / transport-error text or `exc.*.url` when callers log them | SDK error path → caller logs | Med | Med | Unchanged by §5; documented per Decision 3 |
| I | SDK's own log, message or repr carries a filter value | SDK → caller logs | High | Low | `list` adds no logging; TS-08, TS-09 marker scans; TS-11 source guard |
| T | SDK alters filter values (trim, escape, normalise), changing scope | caller → API | Low | Low | Pass-through; TS-05 round-trips special characters |
| E | Crafted `prefix` (`..`, leading `/`) reaches outside the caller's scope | API → file store | High | Low | SDK sends the value unchanged (TS-05); server authz and org predicate verified by gts-agency, not provable here |
| S/D/R | Credentials, load, audit | SDK → API | Low | Low | Unchanged: same bearer; reads already auto-retry and filters add no requests; length caps and audit are server-side |

## Compliance

- HIPAA minimum necessary: server filters narrow the set; the SDK never over-fetches to filter locally.
- No PHI in SDK logs, messages or reprs; no new dependency, so `bandit` stays clean.
