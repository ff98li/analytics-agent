# analytics-agent (CP5105)

The **analytics-agent plug point** of the local lakehouse agent, built on Lumilake OSS: natural
language in, an analytics workflow DAG over a local lakehouse out, with private data and locally
derived insights staying local.

Four pluggable functions:

| Function | Status |
|---|---|
| `nl2workflow(nl_request, context) -> workflow_dag` | **baseline shipped** — rule-based; the `context` seam is reserved for memory/inference |
| `execute(workflow_dag) -> {results, provenance}` | exercised through Lumilake's runtime path onto FlowMesh |
| `learn(outcome) -> updated_policy` | not started (wk 3–5) |
| `publish_gate(item) -> {private\|public}` | not started (wk 4–6); the storage partition it attaches to is in place |

**Phase 1 (wk 1–2) is complete.** Lumilake runs a Q1–Q6 workflow end-to-end on a local lakehouse
(PostgreSQL + MinIO), and the baseline `nl2workflow` emits DAGs that both score against a
ground-truth set and run on the live stack.

## Layout

```
src/analytics_agent/
  lumid_gateway/     lumid-data-app-compatible data plane (PostgreSQL + MinIO)
  nl2workflow/       baseline NL -> DAG generator + structural scorer
nl-requests/         ground-truth NL-request set
scripts/             workflow-YAML emitter
tests/               pytest suite
vendor/flowmesh/     patch adding a container-less worker provider to FlowMesh
```

The reproducible SoC deployment source-of-truth lives in `deploy/soc/`. Project,
phase, and audit documents live in the parent CP5105 workspace's `docs/`
directory and are intentionally not part of this code repository.

## `lumid_gateway`

A lumid-data-app-compatible data-plane service for the local lakehouse, reimplemented because the
upstream app ships only as a Docker image and the deployment target — the NUS SoC cluster — has no
container runtime available (rootless user namespaces are blocked, and the proot/podman fallbacks
fail too). With this gateway plus a native FlowMesh worker provider, the entire stack runs as plain
processes: no Docker anywhere.

Phase-1 endpoints, with the wire contract extracted from `lumid_data_client.py` (Lumilake, server
side) and `lumid_data_connector.py` (FlowMesh, worker side):

- `POST /retrieve` `{sql, output_format="jsonl"|"csv"}` → `{materialized_uri, output_format,
  rowcount, size_bytes, access_chain, run_id}`; `GET <materialized_uri>` serves the rows.
  Read-only SQL is enforced; results are materialized to object storage.
- `GET /blobs?prefix=&delimiter=&limit=` → `{objects:[{key,size}], truncated}`
- `PUT /blobs/<key>` / `GET /blobs/<key>` (404 when missing; 413 over quota)
- `GET /catalog/tables/<schema>/<table>` → `{columns:[{name}]}` (404 when absent)
- `GET /livez` reports process/event-loop liveness without touching external
  services.
- `GET /readyz` verifies PostgreSQL with a read-only `SELECT 1` and verifies
  authenticated access to both configured S3 buckets with `HEAD Bucket`.
  It returns `ok: true` only when both checks pass, or HTTP 503 with
  per-dependency `error`/`unconfigured` status when the gateway cannot serve
  requests. `GET /healthz` is a compatibility alias for this readiness check.

Bucket routing implements the two-tier storage partition the privacy gate will build on: a
public-read-only bucket and a private-read-write bucket, routed on the first key segment.

Deferred: `POST /profile` (data profiling — `LUMILAKE_DISABLE_DATA_PROFILE=1` in Phase 1) and
`POST /agent/v1` (NL→SQL agent — dovetails with `nl2workflow`, so it lands with that work).

Run:

```
uv run uvicorn analytics_agent.lumid_gateway.app:create_app --factory --host 127.0.0.1 --port 9102
```

Config (env): `LUMID_GATEWAY_DATABASE_URL`, `LUMID_GATEWAY_S3_ENDPOINT_URL`,
`LUMID_GATEWAY_S3_ACCESS_KEY`, `LUMID_GATEWAY_S3_SECRET_KEY`, `LUMID_GATEWAY_S3_BUCKET`,
`LUMID_GATEWAY_S3_PUBLIC_BUCKET`, `LUMID_GATEWAY_S3_REGION`, `LUMID_GATEWAY_TOKEN`
(optional; unset = no auth, local mode),
`LUMID_GATEWAY_MAX_BLOB_BYTES` (default 1 GiB), `LUMID_GATEWAY_MAX_RESULT_BYTES` (default 512 MiB).
Readiness probes default to a two-second timeout, configurable from 0.1 to 10 seconds with
`LUMID_GATEWAY_HEALTH_TIMEOUT_SECONDS`; probe failures never echo backend exception text or
credentials in the response.

## `nl2workflow`

```python
from analytics_agent.nl2workflow import nl2workflow, workflow_to_yaml

workflow = nl2workflow("Should I buy AAPL right now?")
print(workflow_to_yaml(workflow))
```

**Generator (`baseline.py`).** Deterministic symbol detection and intent classification over six
canonical Lumilake-format DAG templates (profile, news, fundamentals, market, trading, compare).
The trading intent emits the full 11-operator structure with its data wiring — prompt templates,
`aggregate_table`, `structural_outputs` — not a stub. Generated DAGs have been dispatched to the
live stack and returned data-grounded results, so "runnable" here means executed, not just
well-formed.

**Scorer (`scoring.py`).** Structural accuracy against a ground-truth DAG:
`0.5 × op-set Jaccard + 0.5 × edge-set Jaccard`, where edges are operator inputs plus output
references, with an `exact` flag for a full structural match. `evaluate_set` reports over a whole
request set.

**Ground truth (`nl-requests/ground_truth.json`).** Eight NL requests with reference DAGs; Lumilake
ships none, so this set is purpose-built. The baseline reproduces these structures by construction
(8/8 exact) — it is the zero point of the improvement curve, not a result. Out-of-set requests are
what will exercise the loop.

Emit submission-ready YAML:

```
uv run python scripts/gen_nl2workflow_yaml.py generated-workflows/
```

## FlowMesh native worker provider

FlowMesh spawns workers as Docker containers. `vendor/flowmesh/0001-native-worker-provider.patch`
adds a `native` provider that spawns them as processes instead, plus a host `nvidia-smi` fallback
for GPU enumeration, a `FLOWMESH_COLLECT_GPU` toggle so CPU workers report no GPU (Lumilake groups
workers by hardware, and data-retrieval operators need a CPU-group worker), and defensive provider
loading, since `docker.from_env()` raises eagerly on hosts without Docker.

Applied upstream-style on a fork branch:
<https://github.com/ff98li/FlowMesh/tree/feat/native-worker-provider> (4 files, +449/−49;
`mlsys-io/FlowMesh` itself is untouched).

## Dynamic planning entry (logical DAG; mock and local-http)

One logical entry: typed generation input/context plus an injected configured adapter and planner
config go through `analytics_agent.api.plan_dynamic(...)`, which returns the existing logical
`PlannerOutcome` (a `dynamic-plan/v1` DAG candidate). It is **not** a `JobSpec`: the frozen B0
`plan()`/`nl2workflow` baseline is unchanged and separate, and nothing here emits SQL or executes a
workflow.

### Mock / fixture mode (test-only)

`generate` takes **one** generation input, not the case collection. Extract a
single case first, plus the context the CLI resolves as
`{context_ref}.json` inside `--contexts-dir`:

```sh
mkdir -p /tmp/dynamic-demo/contexts
python - <<'PY'
import json, pathlib
fixtures = pathlib.Path("tests/fixtures/dynamic_v1")
out = pathlib.Path("/tmp/dynamic-demo")
case = json.loads((fixtures / "fixture_requests.json").read_text())["requests"][0]
context = json.loads((fixtures / "fixture_contexts.json").read_text())
(out / "single_case.json").write_text(json.dumps(case))
(out / "contexts" / f"{context['context_id']}.json").write_text(json.dumps(context))
print("case_id:", case["case_id"], "context_ref:", case["context_ref"])
PY
```

```sh
python scripts/run_dynamic_pilot.py generate \
  --provider mock-fixture \
  --generation-input /tmp/dynamic-demo/single_case.json \
  --contexts-dir /tmp/dynamic-demo/contexts \
  --candidate-script tests/fixtures/dynamic_v1/fixture_candidates_valid.json \
  --run-id demo-mock --out-dir /tmp/dynamic-demo
```

The extracted case (`fixture-a-news-summary`, context `fixture`) is a key of
`fixture_candidates_valid.json`, so input, context and scripted candidate stay
aligned; this recipe exits `0`. Scripted candidates are a **test double**: the
report says `test_double=true`, `evidence_eligible=false`,
`live_configured_transport=false`, and no model is called. The recipe is
executed as printed by `test_readme_mock_recipe_runs_as_documented`, and the
same extraction with `nl-requests/dynamic-v1/generation-inputs.json`
`["cases"][0]` (case `dyn-f1-stored-news-summary`, context `finance`) feeds the
local-http example below — those dev cases have no scripted candidate.

### Local HTTP endpoint (numeric loopback only)

The run needs two trusted documents. Config (`--local-http-config`):

```json
{
  "host": "127.0.0.1", "port": 8000, "path": "/v1/chat/completions",
  "expected_server_alias": "<served model alias>",
  "model_artifact": "<artifact id>", "model_revision": "<revision>",
  "api_key_env": "<API_KEY_ENV_NAME>",
  "socket_timeout_seconds": 30.0, "total_deadline_seconds": 120.0,
  "max_response_bytes": 1048576
}
```

Optional typed field: `"enable_thinking": false` (added to the request body as
`chat_template_kwargs.enable_thinking`; when omitted the body is byte-identical to before).

Manifest (`--serving-manifest`), operator-reviewed:

```json
{
  "expected_server_alias": "<served model alias>",
  "model_artifact": "<artifact id>", "model_revision": "<revision>",
  "origin": "http://127.0.0.1:8000",
  "runtime": "<runtime>", "lifecycle_owner": "<owner>",
  "resource_owner": "<owner>", "reviewed_by": "<reviewer>",
  "reviewed_at": "<ISO-8601>"
}
```

```sh
mkdir -p /tmp/dynamic-demo
python - <<'PY'
import json, pathlib
src = pathlib.Path("nl-requests/dynamic-v1/generation-inputs.json")
case = json.loads(src.read_text())["cases"][0]
pathlib.Path("/tmp/dynamic-demo/live_case.json").write_text(json.dumps(case))
print("case_id:", case["case_id"], "context_ref:", case["context_ref"])
PY

python scripts/run_dynamic_pilot.py generate \
  --provider local-http \
  --local-http-config /path/to/local-http.json \
  --serving-manifest /path/to/serving-manifest.json \
  --generation-input /tmp/dynamic-demo/live_case.json \
  --contexts-dir nl-requests/dynamic-v1/contexts \
  --run-id demo-live --out-dir /tmp/dynamic-demo
```

The extracted case (`dyn-f1-stored-news-summary`) has `context_ref=finance`, and
`nl-requests/dynamic-v1/contexts/finance.json` is that context. No endpoint or
server is contacted by this repository's tests: the recipe is exercised through
the CLI with a test-only fake adapter seam
(`test_readme_local_http_recipe_runs_with_a_fake_seam`).

- The secret is read from the environment variable **named** in `api_key_env`; it is never stored,
  printed or captured. Environment proxies are disabled and redirects are never followed.
- The CLI never starts a model server and never probes the endpoint: config/manifest validation is
  local, and the single bounded call happens inside the run. One call per run — no retry, repair,
  fallback or fixture mixing (each mode rejects the other's flags).
- A trusted config/manifest is configuration, **not** execution attestation: `evidence_eligible`
  stays false, and the report separates *live configured transport*, *observed complete response*,
  *model response*, *structural validity* and *business `not_run`*.
- Transport labels come from the adapter's validated metadata, not from the code path alone:
  `live_configured_transport=true` requires an un-injected, manifest-bound adapter, while an
  injected opener or a scripted candidate is reported as `test_double=true`; when the metadata is
  unavailable the classification is reported as **unknown** (`null` labels, `unknown` wording)
  rather than guessed. `assess` inherits the classification and the bounded observation only from
  the generation record whose identity pins it verified — missing legacy fields read as unknown,
  and a contradictory saved record is never promoted.

### Exit status (true process status — use `pipefail` in pipelines)

| Code | Meaning |
|---|---|
| 0 | candidate persisted and structurally valid (never a semantic-correctness claim) |
| 1 | no candidate, in two distinct cases. **(a)** the generation input or context could not be loaded or validated (for example the 4-case collection passed where a single case is required): nothing is transmitted and **no bundle is written**. **(b)** a valid input was attempted and the call or parse failed, or the secret env var was absent: the failure bundle is retained for diagnosis |
| 2 | CLI usage/flag error, invalid or missing local-http config/manifest, config↔manifest mismatch, or mode mixing — nothing transmitted, no bundle |
| 3 | candidate persisted but structurally invalid (retained for diagnosis) |

### Protected raw capture

`--capture-raw` (default **on** for `local-http`, off for `mock-fixture`; `--no-capture-raw` opts
out) writes a labeled `raw_capture.json` (mode 0600) with the request/input/context, the candidate,
the bounded observation, and observed wire/content bytes. Captures are bounded (64 KiB per field):
the observed/captured byte counts and `*_capture_truncated` flags disclose any bound, and capture
truncation is never model truncation (see `finish_reason`). The raw contract checks the captured
payload itself — strict Base64/UTF-8 byte lengths, the 64 KiB ceiling and, for an untruncated
capture, the recorded digest — while a truncated capture keeps its digest of the full observation
unverifiable and an absent capture claims nothing. Raw payloads never appear in the default report,
provenance, planner result or stdout.

## Tests

```
uv sync --group dev
uv run pytest
```

Requires Python ≥ 3.12. The gateway tests stub PostgreSQL and object storage, so they need no live
services.
