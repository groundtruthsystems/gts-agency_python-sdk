# Test Plan — files list filters

Back to [design.md](./design.md).

## Strategy

The proof is offline and scoped to the SDK. Each scenario is a pytest test in `agency_sdk/test/test_files_client.py`
(`TestList`) on the existing `stub_requests` monkeypatch. The tests assert `call.kwargs["params"]` and its wire form. The stub records kwargs
without encoding, so wire-level tests build `requests.Request("GET", url, params=params).prepare().url` and decode it
with `parse_qs(urlsplit(url).query, keep_blank_values=True)`; without `keep_blank_values`, empty keys vanish. They never assert comand's matching. The server-owned criteria (AC-01, 03–06, 08, 10; glossary in [design.md](./design.md)) are
proven here only as pass-through; the server-side proof is cited from the gts-agency track.

The scenarios follow handover §4's six required tests, plus a signature check, a truthiness check, a paging check
and a source guard. Order per §6: TS-01, the compatibility snapshot, is written first and is green on today's code; the rest are
written red before the implementation. Logging is tested with urllib3's own logging running: TS-09 mocks only the network boundary below urllib3 (the
`http.client` connection), so urllib3 emits its real request line, and the redaction filter must remove the marker.
Exception text from `requests` is a documented residual ([security](./security-architecture.md) Decision 3). Live-stack runs (the release canary, a separate
gate) and performance are out of scope.

## Test Levels

| Level | Scope | Tooling | Where it runs |
|---|---|---|---|
| Unit (stubbed HTTP) | param mapping, literals, compat, empty result, errors, log/repr hygiene | pytest, `stub_requests`, `caplog` | CI/local, offline |
| Static | type, format and security gates; no new runtime dependency | mypy strict, black, bandit | CI / pre-push |
| External evidence | AC-01, 03–06, 08, 10 server semantics | gts-agency comand tests (cited, not run) | server track |

## Scenarios

| TS | Covers | Level | Pri | Given / When / Then | Evidence |
|---|---|---|---|---|---|
| TS-01 | UC-02, AC-02, AC-09; handover T3 | Unit | P0 first | Forms `(2)`, `(2, "a/")`, `(2, "a/", 1, 10)` and keyword equivalents; called; method, URL, headers, params and prepared URL equal recorded literals | parametrised snapshot, green pre- and post-change |
| TS-02 | UC-02, AC-09 | Unit | P0 | Signature inspected; existing names, order, defaults (`path=""`) unchanged; new args last, default `None` | `inspect.signature` |
| TS-03 | UC-01, UC-01a, AC-09; T1 | Unit | P0 | prefix × name each {omitted, `""`, set}; listed; dict and prepared query show keys absent / present-empty / present-exact | 9-case dict + prepared-URL equality |
| TS-04 | UC-01, AC-01, 03–06, 08 | Unit | P1 | `prefix="a/b/"`, `name` `"*.json"`, `"hello*.json"`, `"hello.json"`; listed; each sent verbatim | params equality + server citation |
| TS-05 | UC-01b, AC-12/NFR-02, threats T and E; T2 | Unit | P0 | Each of `* ? [ . + ! % _ / ..`, `%41`, leading `/`, spaces, mixed case; listed; dict holds input, prepared query decodes to it exactly (no trim, fold or double-decode) | parametrised round trip |
| TS-06 | UC-03, AC-10 | Unit | P1 | Filters with `page=0..2`; listed per page; each request has the same filters and string `p`/`s`; each result is the stubbed page unmodified | call list + result identity |
| TS-07 | UC-01c, AC-07; T4 | Unit | P0 | Mocked 200 `items: []`, `total: 0`; listed with a filter; `items == []`, `page.total == 0`, no exception | result assertions |
| TS-08 | UC-01d; T5, threat I (SDK text) | Unit | P0 | `queue(status_code=400/403)` (stub raises a status-only `HTTPError`), marker filter; listed; `HTTPError` with that status; `str(exc)`, `exc.args` and SDK log records hold no marker | `pytest.raises`, message + `caplog` scan |
| TS-09 | T6, threat I (SDK + urllib3 log/repr) | Unit | P0 | Real `requests`/urllib3 over a mocked `http.client` connection; alphanumeric marker filters (survive encoding unchanged, so the scan cannot pass vacuously); `caplog` DEBUG on root; 200, 400 and a forced connection error (retry line); no record or result `repr` holds the marker | `caplog` scan |
| TS-10 | data risk 1 (truthiness), UC-01a | Unit | P0 | `prefix=""`, `name=""`; listed; both keys present in dict and prepared query | params contain empty keys |
| TS-11 | threat I (future logging), sec Decision 5 | Unit | P1 | Source of `AgencyFilesClient.list` and `base_client.py`; inspected; no log-emitting (`.debug/.info/.warning/.error/.exception`) or `print` call | `inspect.getsource` scan |
| TS-12 | sec Decision 4, app risk 4; operator answer 01MACXPNQCWC1HRZYZR3VD6V6W | Unit | P0 | Two threads in filtered calls, one exits early; the other's records stay redacted; an unfiltered thread's record is untouched; the same for asyncio tasks; counter is 0 after success, HTTP error and transport error; outside filtered calls `msg`/`args` are unchanged by identity; when redacting, `msg` holds the redacted text and `args == ()`; the filter is installed once per logger; a failing redaction yields `<redacted>` | thread + counter + fail-closed checks |

## Traceability

| Item | TS |
|---|---|
| UC-01 | TS-03, 04 |
| UC-01a | TS-03, 10 |
| UC-01b | TS-05 |
| UC-01c | TS-07 |
| UC-01d | TS-08 |
| UC-02 | TS-01, 02 |
| UC-03 | TS-06 |
| AC-01, 03–06, 08 | TS-04 + server evidence |
| AC-02 | TS-01, 02 |
| AC-07 | TS-07 + server evidence |
| AC-09 | TS-01, 02, 03 |
| AC-10 | TS-06 + server evidence |
| AC-12 / NFR-02 (SDK side) | TS-05 |
| Handover §4 required tests 1–6 (T1–T6) | TS-03, 05, 01, 07, 08, 09 |
| Threat I: SDK log/message/repr (High) | TS-08, 09, 11 |
| Threat I: urllib3 request lines | TS-09, 12 |
| Threat I: `HTTPError` / transport-error text | not tested: documented residual (security Decision 3) |
| Threats T, E | TS-05 (+ server evidence for E) |
| Threats S/D/R | unchanged by design; static gate shows no new dependency |
| Data R1 truthiness | TS-10 |
| App R1 encoding | TS-05 |

## Test Data & Environments

- Synthetic values only: literals, the special-character set, and a unique marker (e.g. `ZZMARK-7f3a`) standing in for PHI.
- Responses are inline JSON fixtures (`PAGED_JSON`, an empty page, 400/403 envelopes) via `stub_requests`; the existing `test-token`.
- TS-01 literals are recorded from current code and committed before the implementation.
- TS-09 patches `http.client.HTTPConnection` (no socket, no loopback server); everything else uses `stub_requests`.

## Entry & Exit Criteria

- Entry: TS-01 is committed and green on unmodified code (handover §6.1).
- Entry: TS-02–TS-10 and TS-12 are observed failing for the right reason before the implementation (TS-11 is green before and after).
- Exit: TS-01–TS-12 pass; the existing suite is unchanged and green.
- Exit: new code coverage is ≥ 80%; mypy strict, black and bandit are clean; no new runtime dependency.
- Exit: every UC-nn and SDK-side criterion maps to a passing TS; no real PHI or credential is in any fixture.
- Exit (merge): the solution's §4.4 reconciliation record and the server evidence for AC-01, 03–06, 08, 10 are cited; the release canary is a separate gate.

## Coverage Map

Not produced: the traceability table already shows the fan-out, which is close to 1:1.

## Open Questions

1. Docs dependency: handover §7 OQ-3 (`*` only wildcard, case-sensitive) must be settled before the docstring/README wording is final.
