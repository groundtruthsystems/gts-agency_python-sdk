# Application Architecture — files list filters

Back to [design.md](./design.md).

## Narrative

The change is confined to `AgencyFilesClient.list` (`agency_sdk/delegates/files_client.py`; the handover's
"`FilesClient`"). It builds the existing query dict `{o, path, p, s}`, then adds `prefix` and `name` only when each
`is not None`: `""` is sent as an empty key, `None` omits it. The dict goes unchanged through
`BaseDelegateClient._make_request` → `_request`, which hands it to `requests` as `params=`; `requests`' standard
percent-encoding is the only transformation. The body parses into the existing `FilesPagedResult`.

Nothing local validates, filters or re-pages. `_request` calls `raise_for_status()` after the retry loop
(`base_client.py`), so comand's 400 and 403 surface as the existing `requests.HTTPError`, and an empty 200 is an
ordinary empty page. The base client and its retry loop emit no log lines. When either filter is set, `list` wraps
the request in a private context manager in `files_client.py` that raises a `ContextVar` depth counter, which
activates the urllib3 redaction filter for that context, and lowers it in `finally`
([security](./security-architecture.md) Decision 4). Appending both parameters last with
`None` defaults keeps every existing positional and keyword call byte-identical on the wire.

## Diagram

```mermaid
flowchart LR
  Caller["SDK caller"] -->|"list(org, path, page, size, prefix=None, name=None)"| L
  subgraph SDK["agency_sdk.delegates"]
    L["AgencyFilesClient.list<br/>add prefix/name only if not None"]
    B["BaseDelegateClient._make_request / _request<br/>(unchanged: auth, retry, raise_for_status)"]
    D["FilesPagedResult (unchanged DTO)"]
    L -->|"params dict"| B
    B -->|"JSON body"| D
  end
  B -->|"GET /api/files?o&path&p&s[&prefix][&name]"| C1[("comand C1 list_files_handler")]
  C1 -->|"200 PagedResult / 400 / 403"| B
  B -.->|"requests.HTTPError (existing path)"| Caller
  D --> Caller
```

## Decisions

1. Omission is `is not None`, never truthiness: `""` is a real filter (C1, C3).
2. `prefix: str | None = None`, `name: str | None = None` appended last; existing names, order and defaults untouched.
3. Values enter `params` as given; no manual encoding, trimming, case-folding or glob handling (FR-13, AC-12).
4. No client-side validation and no new exception type; server 400/403 use the existing `raise_for_status` path.
5. `FilesPagedResult`, `_make_request` and other delegates unchanged; no local merge or re-paging (AC-07, AC-10).

## Risks

1. `requests` encodes a space as `+` and `+` as `%2B`; tests must decode with `parse_qs` to prove the round trip.
2. Docs could imply an SDK guarantee for server-owned semantics (`*`, case) — word them as comand behaviour (OQ-3).
3. `name=""` matches only an empty name and is easy to pass by mistake — the docstring calls it out.
4. The redaction context must not leak: the counter returns to zero on success and on error, and it has no effect on other threads or unfiltered calls (TS-12).
