# Tech Stack — GTS Agency Python SDK

## Language

- **Python ≥ 3.12** — required minimum; the codebase uses PEP 604 union syntax
  (`X | None`) exclusively. `Optional[X]` / `Dict[...]` style annotations are not
  used.

## Runtime Dependencies

| Dependency | Version | Role |
|---|---|---|
| `requests` | ≥ 2.32.0 | Synchronous HTTP client for all API calls |
| `pydantic` | ≥ 2.9.2 | DTO models, validation, JSON (de)serialisation |
| `pyjwt` | ≥ 2.3.0, < 3.0.0 | Decoding cached JWTs to check `exp` (no signature verification) |
| `openai` | ≥ 1.0.0 | Official openai SDK — the gateway routes exclusively through it (`gateway.openai_client()` / `async_openai_client()`); brings `httpx`. *Promoted from the `[openai]` extra to a core dep 2026-07-07 when the gateway's zero-dep client was removed.* |

Pydantic v2 API only: `model_dump(mode="json")`, `ConfigDict`, `Field`.

## Optional Dependencies

Installed via the `[observability]` extra
(`pip install gts-agency-python-sdk[observability]`); all imported lazily, so the
SDK core never requires them:

| Dependency | Version | Role |
|---|---|---|
| `opentelemetry-sdk` | ≥ 1.27.0 | Tracer/Logger providers + span/log processors |
| `opentelemetry-exporter-otlp-proto-http` | ≥ 1.27.0 | OTLP HTTP span/log exporters |
| `opentelemetry-instrumentation-logging` | ≥ 0.48b0 | Inject trace/span ids into stdlib log records |
| `langfuse` | ≥ 3.8.1 | Langfuse client (prompt mgmt/scoring); brings `httpx` |

Installed via the `[adk]` extra (`pip install gts-agency-python-sdk[adk]`, *added 2026-10-12,
agent_vault_adk_sessions track*); imported lazily from `agency_sdk.adk`, so `import agency_sdk`
never loads it:

| Dependency | Version | Role |
|---|---|---|
| `google-adk` | ≥ 2.11, < 3 | Google ADK 2 — `GtsSessionService` implements its `BaseSessionService`; `DurableRunner` builds on its `ResumabilityConfig` and long-running tools. Heavy (fastapi, google-genai) and pins `opentelemetry-api/sdk` ≤ 1.42.1, which overlaps the `[observability]` floor; CI installs `[dev,adk,observability]` plus `pip check` to prove the pins coexist |

## Development Tooling

| Tool | Version | Role |
|---|---|---|
| `mypy` | 1.4.1 | Type checking, **strict mode** for all production code; `agency_sdk.test.*` relaxed |
| `black` | 23.12.1 | Formatting, line length **120** |
| `pytest` | 7.4.0 | Test runner; offline suite in `agency_sdk/test/` stubs `requests` via monkeypatch |
| `pytest-cov` | 4.1.0 | Coverage measurement for the >80% workflow gate (added 2026-06-10, files_client track) |
| `pre-commit` | 3.8.0 | Git hook management |

## Build & Distribution

- **Build backend:** setuptools via `pyproject.toml` (`python -m build`).
- **Publishing:** GitHub Actions workflow (`.github/workflows/publish.yaml`)
  triggered by `v*` tags; publishes to PyPI through OIDC trusted publishing.
- **CI security gate:** `bandit -r agency_sdk/` runs as a required job before publish.

## Architecture

- **Pattern:** single-package client library. `AgencyClient` (`client.py`) is a
  facade composing per-domain delegate clients; each domain is a client + DTO module
  pair under `agency_sdk/delegates/`.
- **Observability (optional):** `agency_sdk/observability/` (`bootstrap.py` +
  `auth.py`) adds OTLP tracing/logging to a Langfuse backend via
  `AgencyClient.observability(...)`; OpenTelemetry/Langfuse imports are deferred to
  the lifecycle methods, and the per-request bearer hooks reuse `CredentialsSupplier`.
- **Agent gateway (core, 2026-07-07, openai-SDK-only):** `delegates/gateway_client.py`
  + `gateway_dto.py`. `AgencyClient.gateway(*, org_id, gateway_base_url=None,
  environment=None)` (DCL cache keyed by `(org_id, gateway_base_url/environment)` for
  correct multi-org routing; URL and environment are mutually exclusive) returns an
  `AgencyGatewayClient` that is a thin **factory**, not an HTTP client:
  `openai_client()`/`async_openai_client()` return standard `openai.OpenAI`/`AsyncOpenAI`
  wired to the gateway's own host (never the control-plane `base_url`) at the fixed
  `/v1` path, with the `x-org` routing header and a per-request rotating-bearer httpx
  auth hook (shared core module `agency_sdk/auth_hooks.py`; the construction-time
  `api_key` is a placeholder). *Simplified 2026-07-07:* the earlier zero-dependency
  built-in client (`complete`/`complete_stream`/`chat_completions[_stream]` + hand-rolled
  chat DTOs + native SSE parsing) was **removed** to unify on one path — `openai` owns
  the LLM surface (streaming, tools, structured outputs, retries, async) and was
  promoted to a core dependency. `gateway_dto.py` now holds only the discovery DTOs
  (`AgentGatewayStatusResponse`, `extra="allow"`). Omitting `gateway_base_url` resolves
  the URL from `GET /api/agentgateways?o={org}`; *live-verified 2026-07-07* against the
  control-plane image built 2026-07-06 (Page-wrapped response; discovery → completion
  chain passes).
- **Annotations (2026-08-04, rc14; workflow binding added 2026-08-22, rc15):**
  `delegates/annotations_client.py` + `annotations_dto.py`, via `AgencyClient.annotations()`.
  Publishes a knowledge graph as annotator work. Four contract facts drive the design, all read
  from gts-comand (`8d64a64a`, re-verified at `eda4f9ca`) and live-verified: (1) there is **no
  single publish endpoint** — `create_batch`
  (`POST /api/annotations/_command`) leaves the batch in DRAFT with 0 jobs, and the multipart
  `upload_graph` is what materialises one job per vertex matching `target_class` (default
  `rule`) and flips it to ACTIVE; (1b) **a batch is created governed by nothing**, and the
  server's `annotation_job_before_insert` trigger resolves each job's workflow from the batch —
  `(batch_id, job_type)` then `(batch_id, '*')` — refusing the insert when neither binding
  exists, so `bind_workflow` sits between create and upload or the upload 500s (issue #14).
  Workflow ids are resolved via `list_workflows`, never hardcoded, since the system workflows are
  seeded per organisation; binding stays an explicit step because the server gates it on
  workflow-execute rather than batch admin, making it a policy choice rather than a default the
  SDK may invent. (2) the upload's response body is **`null`**, so the job
  count exists only after a `get_batch` read-back — hence `push_graph` is four calls, and is
  the agent-facing one-liner (graph accepted as a dict or a file path, validated before the
  batch is created); (3) the job specifications hang off a **different root**
  (`/api/annotation-specs`), reached through a module-private sibling delegate so they keep
  the shared request plumbing, and `get_spec` resolves its path segment by **`code`** despite
  the server naming it `{id}`. The multipart upload posts outside `_request` (whose JSON
  content type would corrupt the body) at no cost in retry coverage, since a `POST` is not
  auto-retried either way. A failed upload leaves an empty DRAFT batch server-side by design —
  documented rather than auto-archived, since deleting server state the caller did not ask
  about is not the SDK's call. Batch job counters are **generation-dependent**: comand replaced
  `completed_jobs` with `resolved_jobs` / `accepted_jobs` / `rejected_jobs`, so all four are
  optional on the model and one SDK parses both server generations.
- **Annotation reads (2026-09-17, 0.0.2rc1):** the read half of the same delegate —
  `list_jobs`, `get_job`, `list_job_transitions`, `get_graph`, `list_batch_members` — verified
  against gts-comand `90f95ad8`. **Read-only is a design constraint, not an omission:** a consumer
  of annotation output that could write back could manufacture the approval it is checking. Four
  contract facts, each mirrored rather than normalised: (1) **query-param names differ per
  endpoint** — jobs and members bind `o`/`p`/`s`, transitions binds `organisation`/`page`/`size` —
  so the SDK follows the wire and a test asserts the abbreviations are *absent* on that route;
  (2) the **edit columns are opaque `Any`**, because comand replaces them wholesale and two
  front-ends write different structures into the same column, so a model that parsed one would
  reject the other and blind the consumer's contamination check; (3) the **list and single reads
  are different server structs**, so `AnnotationJob` does not subclass `AnnotationJobSummary`;
  (4) `list_batch_members` is **role-per-row** with an open, workflow-declared `role` vocabulary,
  and is the server's record of who held review authority when. Paged reads on this delegate —
  and **only** this delegate — validate rows individually (`_parse_page` / `TolerantPage`),
  reporting failures as `rejected` rather than losing the page; `row_count` (items + rejected) is
  the paging unit everywhere except `list_batch_members`, which the server pages by distinct user.
  Two fields carry regulated data: `JobTransitionEntry.note` is **PHI-capable** and the member
  display fields are **PII**.
- **ADK sessions (optional `[adk]`, 2026-10-12):** `agency_sdk/adk/` provides `GtsSessionService`
  (an ADK 2 session service persisted in the GTS session vault) and `DurableRunner` (correlation-id
  resume, HITL answered by an authenticated human in comand). The ADK API is async while the SDK's
  delegates are sync, so a single `VaultStore` seam bridges them with `asyncio.to_thread` rather than
  adding a second HTTP stack. Design and backend contract: `docs/agent_vault_gap_analysis.md`.
- **Distributed locks (2026-12-09, 0.0.4rc4):** `delegates/locks_client.py` + `locks_dto.py`, reached as
  the attribute `AgencyClient.structures.locks` (`try_acquire`/`renew`/`is_held`/`release`, each taking
  `organisation_id` first). The wire format is comand's frozen locks contract, pinned in the tests as an
  unchanged sha256-checked copy of gts-agency's fixture. Two deliberate exceptions to the HTTP conventions
  below: acquire and renew run their own bounded retry loop (3 attempts, 5 s, replay by `request_id`), and
  errors are a `LockError(Exception)` tree rather than `HTTPError`, so no `requests` exception (headers,
  client secret) is ever chained. No Redis client in the SDK. See `docs/locks.md`.
- **Authentication:** shared `CredentialsSupplier` (`credentials.py`) implementing
  OAuth2 client-credentials with in-memory token caching and expiry-based refresh.
  - *Implemented (2026-06-17, observability track):* an early-refresh buffer
    (`refresh_buffer`, default 30 s) treats a token as expired shortly before its
    real `exp`. Rationale: the observability OTLP per-request auth hook
    re-reads this token on every export in a long-running process; refreshing at
    the exact `exp` risks stamping a token that expires in transit. Backward
    compatible — it only refreshes slightly sooner. An `insecure`/`verify=False`
    option was considered and **deferred** (token endpoint is plain HTTP locally;
    exporter-level TLS control, if needed, belongs in the observability module).
- **HTTP conventions:** every delegate owns a `_make_request` helper; errors
  propagate via `raise_for_status()`; 30 s default timeout; connection failures
  auto-retry for reads (GET/HEAD/OPTIONS) with backoff while writes opt in per call
  (read timeouts and HTTP status codes are never retried — preserving 409-as-control-flow,
  added 2026-07-18 with the session-reporting delegate); query parameter
  abbreviations `o` (org), `s` (size), `p` (page), `v` (version).
- **DTO conventions:** Pydantic v2 `BaseModel` throughout. Datasource/ontology/rules
  DTOs map camelCase JSON via `alias_generator=_to_camel`; dataset/prompt/files DTOs
  use snake_case matching the API. Shared `Page` pagination type lives in
  `datasets_dto.py`.
