# Design — files list filters (SDK half)

Brief: [solution handover](../../solution-handover.md). **C1** is comand's `GET /api/files` contract (handover §2);
**C3** is the SDK signature this track provides (§3).

**Criteria.** `AC-01`…`AC-10` are the inbox note's acceptance criteria 1–10, numbered as in the solution requirements:
AC-01 prefix `a/b/` returns only entries under it · AC-02 no prefix behaves as today · AC-03 `*.json` · AC-04
`hello*.json` matches `hello.json`, `hello-world.json`, not `world.json` · AC-05 name filter applies to files and
folders · AC-06 combined filters · AC-07 no match → empty list, success · AC-08 no `*` → exact name · AC-09 SDK
exposes optional `prefix`/`name`, existing calls unchanged · AC-10 paging returns the same filtered set. AC-12 (from
the solution requirements, via handover §4): special characters reach the server as the exact literal. The SDK proves
AC-07, AC-09 and AC-12 on its side; gts-agency proves the rest (handover §4). FR-13 = pass values through unchanged. Scenarios are in [test-plan.md](./test-plan.md).

## Overview

comand's `GET /api/files` (query `o` org, `path` folder, `p` page, `s` size) gains
optional `prefix` (literal starts-with on the entry's full path) and `name` (whole-name match, `*` the only wildcard,
per C1). How `prefix` combines with `path` is comand's (the solution design's path × prefix scope table; `prefix=`
lists all descendants); the SDK sends both independently. `AgencyFilesClient.list` gets them as its last two arguments, default `None`. Any
non-`None` value, `""` included, is sent unchanged; `None` omits the key. comand owns matching, authorisation and
paging. Values are PHI-capable, so the SDK never puts them in its own logs, messages or reprs; `requests`' own
error text still echoes the URL (documented residual), and urllib3's request lines are redacted for the duration of a
filtered call ([security](./security-architecture.md)).

## Actors

- **SDK caller** — system: an agent or script using `AgencyClient.files()`.
- **comand Files API** — system: `GET /api/files` (C1), the authority for filtering, auth and paging.

## Use Cases

| ID | Actor | Trigger | Main flow (≤ 5 steps) | Covers |
|---|---|---|---|---|
| UC-01 | SDK caller | Needs entries under a prefix and/or matching a name | 1. Call `list(org, …, prefix=, name=)` 2. SDK adds each non-`None` filter to the query unchanged 3. comand filters 4. SDK parses `FilesPagedResult` as today | AC-09; AC-01, 03–06, 08 proven by the server |
| UC-01a | SDK caller | Passes `""` for a filter | 2'. Key sent with an empty value (`name=` matches only an empty name; `prefix=` lists all descendants) | handover §3 |
| UC-01b | SDK caller | Filter holds `* ? [ . + ! % _ / ..`, a leading `/` or spaces | 2'. Value reaches comand as the exact literal; only standard percent-encoding applied | AC-12 / NFR-02 |
| UC-01c | comand | Filter matches nothing | 4'. 200 with empty `items`, `total: 0`; returned as a normal result, no exception | AC-07 |
| UC-01d | comand | Rejects a filter (400 `invalid parameter: …`) or the caller (403) | 4'. Existing `requests.HTTPError` path; no SDK-authored text carries the value | Constraints (auth) |
| UC-02 | SDK caller | Existing positional or keyword call, no filters | 1. Call as today 2. Query byte-for-byte identical to the pre-change request | AC-02, AC-09; Constraints (compat) |
| UC-03 | SDK caller | Pages a filtered listing | 1. Repeat `list` with the same filters and `page=` 0…n 2. SDK sends `p`/`s` with the filters; no local merge or re-paging | AC-10 (server proves) |

Diagram: `flowchart LR` approximation of a use-case diagram.

```mermaid
flowchart LR
  caller([SDK caller])
  comand([comand Files API])
  UC01["UC-01 List with prefix/name"]
  UC01a["UC-01a Empty-string filter"]
  UC01b["UC-01b Special characters literal"]
  UC01c["UC-01c No match → empty result"]
  UC01d["UC-01d 400 / 403 propagated"]
  UC02["UC-02 Unfiltered call unchanged"]
  UC03["UC-03 Page filtered results"]
  caller --> UC01 & UC02 & UC03
  UC01 -.-> UC01a & UC01b
  comand --> UC01c & UC01d
  UC01c -.-> UC01
  UC01d -.-> UC01
```

## Activity

```mermaid
flowchart TD
  A["list(org, path, page, size, prefix, name)"] --> B["params = {o, path, p, s} (unchanged)"]
  B --> C{"prefix is None?"}
  C -- no --> D["params['prefix'] = prefix (as given)"]
  C -- yes --> E
  D --> E{"name is None?"}
  E -- no --> F["params['name'] = name (as given)"]
  E -- yes --> G
  F --> G["_make_request GET /api/files"]
  G --> H{"HTTP status"}
  H -- 200 --> I["FilesPagedResult (maybe empty)"]
  H -- "400 / 403" --> J["requests.HTTPError (existing path)"]
```

## Class

Not produced: no new or changed entities; only the `list` signature grows.

## Component

```mermaid
flowchart LR
  caller["SDK caller"] --> fc["AgencyFilesClient.list"]
  fc --> base["BaseDelegateClient._make_request"]
  base --> req["requests (+ urllib3)"]
  req -->|"GET /api/files?o&path&p&s[&prefix][&name]"| api["comand list_files_handler (C1)"]
```

## Architecture

| Domain | Document | In scope |
|---|---|---|
| Business | [business-architecture.md](./business-architecture.md) | No — SDK pass-through; capability owned by comand |
| Application | [application-architecture.md](./application-architecture.md) | Yes |
| Technical | [technical-architecture.md](./technical-architecture.md) | No — no runtime, dependency or NFR change |
| Data | [data-architecture.md](./data-architecture.md) | Yes |
| Security | [security-architecture.md](./security-architecture.md) | Yes |

## Impact Analysis

- `files_client.py`: `list` signature, docstring (`*`, literal, omitted vs empty, caller log guidance), private urllib3 redaction context manager.
- `test_files_client.py`: compatibility snapshot first, then wire, literal, empty, error and logging tests.
- `README.md` Files section (usage + caller log guidance), `docs/files_storage_flows.md`, `CHANGE_LOG.md`, `pyproject.toml` (minor bump).
- Unchanged: `BaseDelegateClient`, DTOs, error types, other delegates, dependencies.
- Merge gated on the solution's §4.4 reconciliation record (FR-13/AC-09 met by extending `list`), still open: the operator answers it separately.
- Release gate for 0.1.0, all open; no tag, publish or PyPI upload before every item is closed:
  1. gts-agency deployed with C1, and the release canary passed (a check against deployed comand, solution design §5, outside this repo);
  2. manual verification pending: `python examples/verify_filters.py` against that deployment exits 0 (deferred by the operator, request 01MACYF52TQ8SH3PA5R9F0H2HW, because C1 is not yet deployed);
  3. OQ-1, OQ-2, OQ-3 and Q5 closed (OQ-3 is docs-only here);
  4. the §4.4 requirements reconciliation recorded.

## Open Questions for Refinement

Assumption: handover §6's "minor bump" is 0.0.4 → 0.1.0.

1. Handover §7 OQ-3 (the solution's numbering; OQ-1/2 are server-side): confirm `*` is the only wildcard and matching is case-sensitive. Docs only; a dependency of the docs task.
