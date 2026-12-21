# Agency Python SDK

Python client SDK for the GTS Agency platform. Provides typed HTTP clients for datasets, datasources, files, ontologies, prompts, and rules APIs.

## Installation

```bash
pip install gts-agency-python-sdk
```

For development:

```bash
pip install -e ".[dev]"
```

Optional OpenTelemetry tracing support (Langfuse backend):

```bash
pip install gts-agency-python-sdk[observability]
```

Optional Google ADK 2 support (durable agent sessions on the GTS session vault):

```bash
pip install gts-agency-python-sdk[adk]
```

## Configuration

The examples in this repository use the following environment variables for authentication and configuration:

- `AGENCY_AUTH_URL`: The OAuth2 token endpoint URL.
- `AGENCY_API_URL`: The base URL for the Agency API.
- `AGENCY_ORG_ID`: The organization ID to use for requests.
- `AGENCY_CLIENT_ID`: Your OAuth2 client ID.
- `AGENCY_CLIENT_SECRET`: Your OAuth2 client secret.

## Usage

```python
from agency_sdk.client import AgencyClient, CredentialsSupplier

credentials = CredentialsSupplier(
    auth_base_url="https://auth.example.com",
    client_id="your-client-id",
    client_secret="your-client-secret",
)
client = AgencyClient(token_supplier=credentials, base_url="https://api.example.com")
```

### Delegate Clients

Access each API domain through the facade:

- `client.dataset()` — datasets CRUD, filesystem traversal, clone, and the write lifecycle `draft` → `push` → `publish` (`.agency/` workspace shared with `gts-cli`; [docs/datasets.md](docs/datasets.md))
- `client.datasource()` — datasource and table introspection
- `client.files()` — tenant file storage: list, upload, folder management, delete, signed URLs, `gtsf://` URI resolution, streamed download
- `client.ontology()` — list ontologies (name → id, optional `kind` filter), export (JSON snapshot, Turtle/OWL, SHACL, package, package-zip), and entity-datasource mappings
- `client.prompts()` — prompt CRUD via command pattern
- `client.rules()` — rule listing, detail, execution, and execution history
- `client.session_vault()` — session-scoped key/value vault for agent state (classification-based encryption, audited reveal); per-key `version`, conditional writes (`if_version` / `if_absent` → `ConditionalWriteFailed`), `prefix` listing and `scope="app"|"user"`
- `client.work_queues()` — work-queue ingestion: create items with exactly-once external refs, publish, claim by ref, queue-scoped owner lookup (`get_items_by_ref`), unblock, resume/restart/reprocess (`retry` was removed; `resumable` on an item says which applies), delete, and `list()` to resolve a queue name→id (409 returns a typed claim-lost result from the error envelope's `error.details`, plus a `contended` flag — not an exception)
- `client.sessions()` — report progress on a dispatched control-plane session: `attach` to the inherited session then `update` its status/result/events/metrics; also `search` by task (`correlation_id`), owner, template or status (the agent inherits the session, never self-registers — no `register`)
- `client.session_templates()` — list session templates to resolve a template name → id, `register` a session from a template by name (optionally with a task `correlation_id`; comand sets the owner), and `resolve_session` (find / create / attach an agent's session by correlation id — template agent's service account only)
- `client.session_hitl()` — human-input requests: the agent creates/lists them; a client built with a human's own token `respond`s (first answer wins, service principals refused)
- `client.annotations()` — publish a knowledge graph as annotator work: `push_graph()` does resolve-workflow → create-batch → bind-workflow → multipart upload → read-back in one call (one job per `class: "rule"` vertex), plus the individual legs, `bind_workflow`/`list_workflows` (a batch cannot hold jobs until a workflow is bound to it), batch reads, and the job specifications that seed each job's checklist. Reading the work back is read-only and four calls: `list_jobs` (paged summaries — the payloads live on the single read), `get_job`, `list_job_transitions` (approval evidence; its `note` is PHI-capable and must never be logged), `get_graph`, and `list_batch_members` (who held which role on a batch and when — role-per-row, and the display fields are PII) ([docs/annotations.md](docs/annotations.md))
- `client.structures.locks` — distributed named locks held by comand: `try_acquire(organisation_id, name, ttl)` returns at once with an owner token or a refusal, `renew(organisation_id, name, token, ttl)` extends the lease, `is_held(organisation_id, name)` (advisory) and `release(organisation_id, name, token)`; every lock has a TTL, no Redis configuration is needed, and errors are a typed `LockError` tree ([docs/locks.md](docs/locks.md))
- `client.gateway(org_id=..., gateway_base_url=...)` — OpenAI-compatible LLM calls routed through the org's agentgateway (shared credentials + `x-org` routing header)

### Google ADK 2: `GtsSessionService` quick-start

Swap `InMemorySessionService` for the GTS-backed service — a configuration change only — and sessions
survive restarts and move between workers. `DurableRunner` adds resume-by-correlation-id and human
input answered in comand. Full guide: [docs/adk_sessions.md](docs/adk_sessions.md).

<!-- adk-quickstart -->
```python
from google.adk.runners import Runner

from agency_sdk.adk import DurableRunner, GtsSessionService

session_service = GtsSessionService.from_client(client, organisation_id=2, template_name="adk-agent")
runner = Runner(app=app, session_service=session_service)  # was: InMemorySessionService()

# Durable runs (the app needs ResumabilityConfig(is_resumable=True)):
durable = DurableRunner(app=app, session_service=session_service, hitl=client.session_hitl())
outcome = await durable.run("a-high-entropy-correlation-id", user_id="user-1", message="Review case 42")
if outcome.status == "awaiting_input":
    # A reviewer answers in comand; a re-dispatched worker later continues the same run:
    outcome = await durable.resume("a-high-entropy-correlation-id", user_id="user-1")
```

### Dataset Write Example

`clone_dataset` writes an `.agency/` workspace. `push` uploads the tree's diff against it into the
current draft. A new dataset starts as a draft, so you only need `draft` after a publish.

```python
datasets = client.dataset()

datasets.clone_dataset(dataset_id="ds-id", organisation_id=2, target_path="./samples")
datasets.draft(dataset_id="ds-id", organisation_id=2, root="./samples")  # next mutable version

# ... edit files under ./samples (never inside .agency/) ...

result = datasets.push(organisation_id=2, root="./samples")  # upload changed, delete removed
print(f"uploaded={result.uploaded} deleted={result.deleted}")

datasets.publish(dataset_id="ds-id", organisation_id=2, comment="Added Q1", root="./samples")
```

A self-checking end-to-end run is in [`examples/quick_dataset_draft_push_publish.py`](examples/quick_dataset_draft_push_publish.py)
(set `AGENCY_DATASET_ID`; each run publishes one new version).

### Rules Example

```python
from agency_sdk.delegates.rules_dto import ExecuteRequest

rules = client.rules()

# List rules
result = rules.list(organisation_id=2)
for rule in result.items:
    print(f"{rule.name} (status={rule.active_version_status})")

# Get rule detail
detail = rules.get(rule_id="rule-id", organisation_id=2)

# Execute a rule
response = rules.execute(
    rule_id="rule-id",
    request=ExecuteRequest(organisation=2, context={"key": "value"}, trace=True),
)
print(f"Result: {response.result}")

# List execution history
executions = rules.list_executions(rule_id="rule-id", organisation_id=2)
```

### Files Example

```python
files = client.files()

# Upload into a folder. Files at or under the org's proxied threshold (GET /api/files/_limits,
# 1 MiB by default) go through comand in batches; larger ones, up to 5 GiB, go straight to the
# bucket through an upload session. On failure, FilesUploadError.uploaded lists what succeeded.
result = files.upload(organisation_id=2, file_paths=["report.pdf", "scan.tiff"], path="guidelines")
file_id = result.uploaded[0].id

# Resolve a gtsf:// reference (as found in configurations and rule annotations)
signed = files.resolve_gtsf_uri(f"gtsf://{file_id}", organisation_id=2)
print(f"Download until {signed.expires_at}: {signed.signed_url}")

# Or download directly (streamed to disk via the signed URL)
files.download(file_id=file_id, organisation_id=2, target_path="./report.pdf")

# List a folder, optionally filtered by the server. prefix is a literal, case-sensitive
# starts-with on the full path; name is a whole-name match where * is the only wildcard.
# Leaving a filter out (None) applies none; "" is a real filter (name="" matches only an empty name).
page = files.list(organisation_id=2, path="guidelines", prefix="guidelines/2026/", name="*.json")
```

Filter values are sent unchanged and may be sensitive: the SDK keeps them out of its own
messages and redacts the query from urllib3's log lines during a filtered call, but
`requests.HTTPError` text and `exc.request.url` still contain them, as do URLs you or other
libraries log. Log the exception type and status, not `str(exc)`.

See [docs/files_storage_flows.md](docs/files_storage_flows.md) for the full
upload/download architecture.

### Ontology Export Example

Agents retrieve a typed JSON snapshot and use its classes, relations, and
properties to decide how to treat data. Text formats (`turtle`, `shacl`,
`package`) return `str`; `package-zip` is binary and must go through
`export_bytes()`.

```python
ontology = client.ontology()

listed = ontology.list(organisation_id=2)
ontology_id = next(item.id for item in listed.items if item.name == "claims")

snapshot = ontology.export_snapshot(ontology_id=ontology_id, organisation_id=2)
for entity in snapshot.entities.values():
    print(f"{entity.entity_type}: {entity.label}")

turtle = ontology.export(ontology_id=ontology_id, organisation_id=2, export_format="turtle")
zip_bytes = ontology.export_bytes(ontology_id=ontology_id, organisation_id=2, export_format="package-zip")
```

### Observability Example

Opt-in OpenTelemetry tracing + log correlation, shipped to a Langfuse backend and
authenticated with the same credentials as the API client. Requires the
`[observability]` extra.

```python
obs = client.observability("gts-myagent")   # reuses credentials; host defaults to base_url
tracer = obs.init()                          # exporters live; stdlib logging bridged

with obs.agent_run("agent.myagent", correlation_id=cid) as span:
    logger.info("doing work")                # stamped with the span's trace id
    result = do_work()
```

See [docs/observability.md](docs/observability.md) for the full setup, the API,
and migration from a per-agent bootstrap.

### Distributed Lock Example

```python
from datetime import timedelta

from agency_sdk import LockOutcomeUnknown

locks = client.structures.locks
org, name, ttl = 2, "invoice-batch-0042", timedelta(seconds=60)   # opaque, non-PHI name
try:
    result = locks.try_acquire(org, name, ttl)
except LockOutcomeUnknown as err:
    result = locks.try_acquire(org, name, ttl, request_id=err.request_id)
if result.acquired:
    try:
        do_work()
        locks.renew(org, name, result.token, ttl)   # extend the lease for more work
        do_more_work()
    finally:
        locks.release(org, name, result.token)
```

See [docs/locks.md](docs/locks.md) for errors, retries, renew, TTL headroom and the NTP requirement.

### Agent Gateway Example

LLM calls routed through the org's deployed agentgateway — one m2m credential
instead of per-provider API keys. The gateway lives on its own host (not the
control-plane `base_url`); the SDK wires the rotating bearer, the `x-org` routing
header, and the URL into a standard **`openai`** client and hands it back.

```python
gateway = client.gateway(org_id="2", gateway_base_url="http://localhost:4000")

oai = gateway.openai_client()   # standard openai.OpenAI, pre-wired to the gateway
r = oai.chat.completions.create(
    model="biglambda1",         # virtual-model name from the org's gateway config
    messages=[{"role": "user", "content": "Summarize this rule ..."}],
    temperature=0.0,
)

# Streaming / tools / structured outputs — plain openai SDK
for chunk in oai.chat.completions.create(model="biglambda1", messages=[...], stream=True):
    ...

# Async (e.g. httpx-based agents)
aoai = gateway.async_openai_client()
```

See [docs/gateway.md](docs/gateway.md) for prod/test URL selection, URL
discovery, rotation-safe DIY openai wiring, and error semantics.

## Examples

```bash
export AGENCY_AUTH_URL="http://localhost:8080/realms/agency/protocol/openid-connect/token"
export AGENCY_API_URL="http://localhost:13001"
export AGENCY_ORG_ID="2"
export AGENCY_CLIENT_ID="your-client-id"
export AGENCY_CLIENT_SECRET="your-client-secret"

python examples/quick_clone_dataset.py
python examples/quick_create_prompt.py
python examples/quick_export_ontology.py
python examples/quick_execute_rule.py
python examples/quick_files.py
python examples/quick_annotations.py
python examples/quick_observability.py   # requires the [observability] extra
python examples/quick_gateway.py         # needs GATEWAY_BASE_URL (+ GATEWAY_MODEL); local gateway on :4000
```

To verify the SDK end to end against the local platform stack
(`gts-local-environment`), follow [docs/local_e2e.md](docs/local_e2e.md).

