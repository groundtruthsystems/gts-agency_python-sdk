# Spec — files list filters (SDK half)

Track `files_list_filters_20261221`. Design: [design.md](./design.md) · test plan: [test-plan.md](./test-plan.md) ·
brief: [solution handover](../../solution-handover.md).

## Overview

comand's `GET /api/files` (contract C1) gains optional `prefix` and `name` filters. Callers of
`AgencyFilesClient.list` need to send them without breaking existing calls. The SDK passes the values through
unchanged and leaves matching, authorisation and paging to comand. Filter values are PHI-capable, so no log line the
SDK writes, nor urllib3's own request lines during a filtered call, may contain them.

## Functional Requirements

- **FR-01** `list` gains `prefix: str | None = None` and `name: str | None = None` as its last parameters; existing names, order and defaults are unchanged.
- **FR-02** A filter that is not `None`, including `""`, is added to the query under its own key; `None` omits the key.
- **FR-03** Filter values are sent unchanged; `requests`' percent-encoding is the only transformation.
- **FR-04** The SDK does no client-side validation, filtering, merging or re-paging, and returns the server's page as today.
- **FR-05** Server 400/403 surface through the existing `requests.HTTPError` path; an empty 200 returns an empty `FilesPagedResult`.
- **FR-06** No log line, exception message or repr that the SDK creates contains a filter value or a query-bearing URL.
- **FR-07** During a filtered `list` call, urllib3 records on `connectionpool`, `util.retry` and `poolmanager` from that context have every query replaced with `?<redacted>`.
- **FR-08** The redaction filter is attached once under a lock and never removed. A `ContextVar` depth keeps it inert outside filtered calls. It never drops a record, and fails closed to `<redacted>`.
- **FR-09** The `list` docstring and the README Files section describe: `*` wildcard, literal case-sensitive matching (per C1), omitted vs empty, `prefix=""` listing all descendants, and caller log guidance.
- **FR-10** `CHANGE_LOG.md` gains an entry and `pyproject.toml` moves to `0.1.0` _(assumption: handover "minor bump")_.

## Non-Functional Requirements

- **NFR-01** No new runtime dependency; mypy strict, black (120) and bandit are clean.
- **NFR-02** New code coverage is above 80% (workflow).
- **NFR-03** Unfiltered calls produce byte-identical requests to today's (handover test 3).

## Acceptance Criteria

IDs follow the solution requirements (glossary in design.md). AC-01…AC-10 fold in the items of the note "Acceptance
Criteria". AC-11 is server-only and not in this track.

- **AC-01** (FR-02, FR-03; note item 1) `prefix="a/b/"` is sent verbatim — TS-04; server proof cited.
- **AC-02** (NFR-03; note item 2) Calls without filters are unchanged — TS-01, TS-02.
- **AC-03** (FR-03; note item 3) `name="*.json"` is sent verbatim — TS-04; server proof cited.
- **AC-04** (FR-03; note item 4) `name="hello*.json"` is sent verbatim — TS-04; server proof cited.
- **AC-05** (FR-02; note item 5) The name filter is sent regardless of entry type — TS-04; server proof cited.
- **AC-06** (FR-02; note item 6) Both filters are sent together — TS-03, TS-04; server proof cited.
- **AC-07** (FR-05; note item 7) An empty filtered page returns normally — TS-07.
- **AC-08** (FR-03; note item 8) A name without `*` is sent verbatim — TS-04; server proof cited.
- **AC-09** (FR-01, FR-02; note item 9) The optional parameters map to the API and old calls still work — TS-01, TS-02, TS-03, TS-10.
- **AC-10** (FR-04; note item 10) Each page request carries the same filters, unmerged — TS-06; server proof cited.
- **AC-12** (FR-03) Special characters reach the server as exact literals — TS-05.
- **AC-13** (FR-05, FR-06) 400/403 raise `HTTPError` whose SDK-side text holds no filter value — TS-08.
- **AC-14** (FR-06, FR-07, FR-08) No captured log record at DEBUG, urllib3's included, holds a filter value; redaction is scoped and fails closed — TS-09, TS-11, TS-12.

## Out of Scope

- Server matching, authorisation, validation and paging (gts-agency).
- Changing `requests`/transport exception text or types (handover §5); documented instead.
- `http.client` `debuglevel` output and callers' own HTTP instrumentation; documented only.
- Release: gated on C1 deployed and the release canary; merge gated on the §4.4 reconciliation record.

## Open Questions

- Handover §7 OQ-3: confirm `*` is the only wildcard and that matching is case-sensitive. This affects FR-09 wording only.
