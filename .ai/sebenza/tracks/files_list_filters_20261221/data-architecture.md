# Data Architecture — files list filters

Back to [design.md](./design.md).

## Narrative

No entity, DTO or schema changes: `FilesPagedResult` and `FileEntry` are untouched. comand remains the sole
owner and source of truth for files, filtering, authorisation and pagination. The two new values, `prefix` and
`name`, are transient request data. They live in caller memory and on the wire, and the SDK persists nothing.

Quality rests on literal fidelity and a three-state distinction. `None` means the key is absent. `""` means the key
is present with an empty value, which is a real filter. Any other value is sent exactly as given, with `requests`'
percent-encoding as the only transformation.

Both values are PHI-capable: a path or file name can embed patient or case identifiers. The surfaces where they
could escape are SDK log lines, SDK-authored exception text and reprs. The SDK writes none of these with the values.
Third-party surfaces sit outside SDK code: `requests.HTTPError` and transport-error (`ConnectionError`/`Timeout`)
text embed the full URL with its query (documented residual), and urllib3 logs request lines, which a call-scoped
filter redacts (see [security](./security-architecture.md)).

## Diagram

```mermaid
flowchart LR
  C["Caller: prefix, name ∈ {None, '', literal}"] -->|"in memory"| L["AgencyFilesClient.list<br/>key added only if not None"]
  L -->|"params dict"| R["requests: percent-encode only"]
  R -->|"GET /api/files?…[&prefix][&name] over TLS"| S[("comand: source of truth<br/>filter, authz, paging")]
  S -->|"200 PagedResult&lt;FileEntry&gt; (unchanged)"| L
  S -->|"400 / 403 ErrorResponse"| E["raise_for_status → HTTPError"]
  L -->|"parsed result"| C
  E -.->|"third-party text carries URL+query"| X["Residual: HTTPError / ConnectionError str<br/>(urllib3 log lines redacted)"]
```

## Decisions

1. No new entity, DTO or SDK storage; the filters are ephemeral request parameters.
2. Three-state omission rule: `None` → absent, `""` → empty key, otherwise the value as given.
3. `requests` is the only encoder: no hand-built query string, no normalisation (AC-12).
4. The SDK adds no logging of URLs, params or filter values, and no text of its own around the existing `HTTPError`.
5. Server is the only validator and paginator; the SDK returns the server page as-is.

## Risks

1. A truthiness check (`if prefix:`) would drop `""` and silently widen the result set to unfiltered.
2. A hand-built query would change the literal bytes; the parameters are typed `str | None` (unvalidated) and TS-01/TS-05 guard the encoding.
3. `HTTPError`/transport-error text exposes the query to any caller that prints or logs it (urllib3 lines are redacted).
4. A consumer that enables OpenTelemetry `requests` instrumentation may record `http.url`; the SDK's `[observability]` extra instruments logging only.

## Classification

| Element | Classification | Where it travels | Handling |
|---|---|---|---|
| `prefix` value | PHI-capable | caller memory, URL query, TLS, comand | Pass through unchanged; never in SDK logs, messages or reprs; not stored |
| `name` value | PHI-capable | same as `prefix` | same as `prefix` |
| Request URL with query | PHI-capable (derived) | `requests`, urllib3 DEBUG, `HTTPError` / transport-error text | Never logged by the SDK; urllib3 lines redacted during the call; exception text documented |
| `o`, `path`, `p`, `s` | Internal (`path` PHI-capable, as today) | URL query | Unchanged |
| `FilesPagedResult` / `FileEntry` | Unchanged (names/paths PHI-capable) | response body → caller | Unchanged |
| 400 `ErrorResponse` (comand's error envelope, handover §2) | Expected to name the field only (unconfirmed); treat the body as PHI-capable | `HTTPError.response` | Existing path; no SDK text added |
