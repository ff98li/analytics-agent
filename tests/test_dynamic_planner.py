"""Planner behavior (plan r2 S3/S7; r3 A2; r4 B1/B3)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).parent))

from analytics_agent.dynamic.models import (
    ContextPackage,
    GenerationInput,
    PlannerConfig,
    snapshot_sha256,
)
from analytics_agent.dynamic.planner import (
    build_prompt,
    generate_plan,
    parse_candidate_text,
)
from analytics_agent.dynamic.validation import validate_candidate
from analytics_agent.inference import FakeInferenceAdapter

# Reuse the shared validation-test builders (same directory; self-contained).
from test_dynamic_validation import (  # noqa: F401  (fixtures reuse)
    CONTEXT_RAW,
    INPUTS,
    _context,
    _input,
    _valid_plan_a,
    _valid_plan_b,
    _valid_plan_c,
)


def _config() -> PlannerConfig:
    return PlannerConfig(seed=17, temperature=0.0, max_tokens=2048)


# ---------------------------------------------------------------------------
# Prompt allowlist and gold noninterference (sentinel)
# ---------------------------------------------------------------------------


def test_prompt_contains_only_generation_fields() -> None:
    case = _input(INPUTS["a"])
    context = _context()
    messages = build_prompt(case, context)
    assert len(messages) == 2
    assert messages[0].role == "system"
    assert messages[1].role == "user"
    user_text = messages[1].content
    assert "dynamic-plan/v1" in user_text
    assert "demo" not in user_text or "fixture" in user_text
    # No evaluator vocabulary may appear in the prompt.  (The word
    # "mandatory" may legitimately describe schema fields; evaluator
    # concepts like requirement IDs/counterexamples/equivalence must not.)
    for forbidden in (
        "requirement_id", "counterexample", "rubric",
        "equivalence", "gold", "expected_nodes", "wrong examples",
    ):
        assert forbidden not in user_text, forbidden
    # Request and needs do appear.
    assert case.request in user_text
    assert "summary" in user_text


def test_gold_sentinel_noninterference(tmp_path) -> None:
    """Changing evaluator/gold content must not change prompt bytes."""

    case = _input(INPUTS["a"])
    context = _context()
    original_prompt = build_prompt(case, context)
    original_bytes = json.dumps(
        [m.model_dump() for m in original_prompt], sort_keys=True
    ).encode("utf-8")

    # Rewrite an evaluator-like file with different content: prompts must be
    # byte-identical because generate_plan cannot even be handed evaluator data.
    gold_dir = tmp_path / "evaluator"
    gold_dir.mkdir()
    (gold_dir / "evaluation-gold.json").write_text(
        json.dumps({"requirement_id": "r1", "mandatory": True, "gold": "secret"})
    )
    same_prompt = build_prompt(case, context)
    same_bytes = json.dumps(
        [m.model_dump() for m in same_prompt], sort_keys=True
    ).encode("utf-8")
    assert same_bytes == original_bytes
    assert b"secret" not in original_bytes
    assert b"requirement_id" not in original_bytes


def test_prompt_is_deterministic() -> None:
    first = build_prompt(_input(INPUTS["a"]), _context())
    second = build_prompt(_input(INPUTS["a"]), _context())
    assert [m.content for m in first] == [m.content for m in second]


def test_prompt_has_no_complete_graph_examples() -> None:
    user_text = build_prompt(_input(INPUTS["b"]), _context())[1].content
    # Operator descriptions are parameter shapes, not full graph examples:
    # no ready-made node_id lists from the fixture plans.
    for graph_marker in ("scan_ohlc", "news_scan", "agg_by_symbol", "join_entities"):
        assert graph_marker not in user_text


# ---------------------------------------------------------------------------
# One call, no repair, no fallback
# ---------------------------------------------------------------------------


class CountingAdapter:
    def __init__(self, content):
        self.calls = 0
        self._content = content

    @property
    def metadata(self):
        from analytics_agent.inference import FakeInferenceAdapter

        return FakeInferenceAdapter({}).metadata

    def readiness(self):
        from analytics_agent.inference import InferenceReadiness

        return InferenceReadiness(state="test_only", detail_code="SCRIPTED")

    def generate(self, request):
        self.calls += 1
        from analytics_agent.inference import InferenceResult
        from analytics_agent.inference import FakeInferenceAdapter

        return InferenceResult(
            content=self._content,
            provider=FakeInferenceAdapter({}).metadata,
            latency_ms=0,
        )


def test_one_call_per_request_and_no_repair() -> None:
    plan_c = _valid_plan_c()
    adapter = CountingAdapter(plan_c)
    outcome = generate_plan(
        _input(INPUTS["c"]), _context(), adapter, _config()
    )
    assert adapter.calls == 1
    assert outcome.generation_status == "model_response"
    assert outcome.disposition == "generate"
    assert outcome.candidate == plan_c
    assert outcome.candidate_canonical_sha256 == snapshot_sha256(plan_c)


def test_three_distinct_requests_yield_distinct_valid_dags() -> None:
    plans = {
        "a": _valid_plan_a(),
        "b": _valid_plan_b(),
        "c": _valid_plan_c(),
    }
    for letter, plan in plans.items():
        adapter = CountingAdapter(plan)
        outcome = generate_plan(
            _input(INPUTS[letter]), _context(), adapter, _config()
        )
        assert outcome.generation_status == "model_response"
        result = validate_candidate(outcome.candidate, _input(INPUTS[letter]), _context())
        assert result.valid, (letter, result.issues)
    hashes = {snapshot_sha256(plan) for plan in plans.values()}
    assert len(hashes) == 3


def test_transport_failure_preserved_not_converted() -> None:
    class FailingAdapter:
        calls = 0

        def readiness(self):
            from analytics_agent.inference import InferenceReadiness

            return InferenceReadiness(state="not_ready", detail_code="DOWN")

        @property
        def metadata(self):
            from analytics_agent.inference import FakeInferenceAdapter

            return FakeInferenceAdapter({}).metadata

        def generate(self, request):
            type(self).calls += 1
            raise RuntimeError("endpoint down")

    outcome = generate_plan(
        _input(INPUTS["a"]), _context(), FailingAdapter(), _config()
    )
    assert outcome.generation_status == "transport_failure"
    assert outcome.disposition is None
    assert outcome.candidate is None
    assert outcome.error_code == "ADAPTER_RAISED"
    assert outcome.transport_trace.raw_state == "unavailable"
    assert outcome.transport_trace.raw_wire_sha256 is None


def test_parse_failure_not_converted_to_disposition() -> None:
    # A non-dict cannot pass InferenceResult validation, so it surfaces
    # as an adapter-raise (transport failure) — preserved, not converted.
    class BadContentAdapter:
        def readiness(self):
            from analytics_agent.inference import InferenceReadiness

            return InferenceReadiness(state="test_only", detail_code="SCRIPTED")

        @property
        def metadata(self):
            from analytics_agent.inference import FakeInferenceAdapter

            return FakeInferenceAdapter({}).metadata

        def generate(self, request):
            from analytics_agent.inference import InferenceResult
            from pydantic import ValidationError

            try:
                return InferenceResult(
                    content=[1, 2, 3],
                    provider=FakeInferenceAdapter({}).metadata,
                    latency_ms=0,
                )
            except ValidationError:
                raise RuntimeError("adapter contract violation") from None

    outcome = generate_plan(
        _input(INPUTS["a"]), _context(), BadContentAdapter(), _config()
    )
    assert outcome.generation_status == "transport_failure"
    assert outcome.disposition is None

    # A dict with a bad node shape (non-list nodes) is now a structured
    # parse failure before any len() call (DP-05) — never preserved as a
    # model_response with an invalid graph.
    adapter = CountingAdapter({"disposition": "generate", "nodes": "not-a-list", "outputs": []})
    outcome = generate_plan(
        _input(INPUTS["a"]), _context(), adapter, _config()
    )
    assert outcome.generation_status == "parse_failure"
    assert outcome.error_code == "CANDIDATE_SHAPE_INVALID"
    assert outcome.disposition is None

    # A well-shaped but semantically wrong plan stays model_response and
    # fails structural validation honestly.
    adapter = CountingAdapter({"disposition": "generate", "nodes": [], "outputs": []})
    outcome = generate_plan(
        _input(INPUTS["a"]), _context(), adapter, _config()
    )
    assert outcome.generation_status == "model_response"
    result = validate_candidate(outcome.candidate, _input(INPUTS["a"]), _context())
    assert not result.valid

    # DP-05: a non-list nodes value (e.g. int) is a structured parse
    # failure before any len() call — never a raw TypeError.
    adapter = CountingAdapter({"disposition": "generate", "nodes": 1, "outputs": []})
    outcome = generate_plan(
        _input(INPUTS["a"]), _context(), adapter, _config()
    )
    assert outcome.generation_status == "parse_failure"
    assert outcome.error_code == "CANDIDATE_SHAPE_INVALID"
    assert outcome.disposition is None


def test_malformed_output_never_becomes_reject_or_clarify() -> None:
    adapter = CountingAdapter({"disposition": "reject", "reason": "x", "nodes": []})
    outcome = generate_plan(
        _input(INPUTS["a"]), _context(), adapter, _config()
    )
    assert outcome.disposition == "reject"  # model-proposed, verbatim
    # But a *malformed* payload claiming reject with smuggled nodes:
    adapter = CountingAdapter(
        {"disposition": "reject", "reason": "x", "nodes": [{"bad": 1}]}
    )
    outcome = generate_plan(
        _input(INPUTS["a"]), _context(), adapter, _config()
    )
    result = validate_candidate(outcome.candidate, _input(INPUTS["a"]), _context())
    assert not result.valid  # never accepted as a valid model-proposed reject


# ---------------------------------------------------------------------------
# Transport trace (r3 A2 / r4 B3)
# ---------------------------------------------------------------------------


def test_dict_adapter_raw_state_unavailable_never_fabricated() -> None:
    adapter = FakeInferenceAdapter(_valid_plan_a())
    outcome = generate_plan(
        _input(INPUTS["a"]), _context(), adapter, _config()
    )
    assert outcome.generation_status == "model_response"
    trace = outcome.transport_trace
    assert trace.raw_state == "unavailable"
    assert trace.raw_wire_sha256 is None
    assert trace.raw_content_sha256 is None
    assert trace.adapter_kind == "injected"
    # Canonical hash is separate and recomputed from the frozen snapshot.
    assert trace.candidate_canonical_sha256 == snapshot_sha256(_valid_plan_a())


def test_raw_hash_differs_from_canonical_hash() -> None:
    """Raw bytes vs canonical reserialization are distinct concepts (r7 C3).

    attach_raw_trace was removed; the layered TransportTrace fields carry
    observed hashes from the transport's typed attempt only.
    """

    from analytics_agent.dynamic.models import TransportTrace

    raw_text = '{ "disposition" : "reject", "reason": "spacing" }'
    canonical = parse_candidate_text(raw_text)
    import hashlib

    raw_sha = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
    canonical_sha = snapshot_sha256(canonical)
    assert raw_sha != canonical_sha  # reserialization must never stand in

    # A trace carrying observed hashes is constructed from actual bytes.
    trace = TransportTrace(
        adapter_kind="local_http",
        raw_state="available",
        raw_wire_sha256=raw_sha,
        raw_content_sha256=raw_sha,
        wire_state="complete",
        wire_bytes_observed=len(raw_text.encode("utf-8")),
        content_state="extracted",
        candidate_canonical_sha256=canonical_sha,
    )
    assert trace.raw_wire_sha256 == raw_sha
    assert trace.candidate_canonical_sha256 == canonical_sha


def test_response_and_error_retained_in_memory() -> None:
    adapter = CountingAdapter(_valid_plan_b())
    outcome = generate_plan(
        _input(INPUTS["b"]), _context(), adapter, _config()
    )
    # PlannerOutcome retains the verbatim candidate dict for validation.
    assert outcome.candidate is not None
    assert outcome.candidate["disposition"] == "generate"
    assert len(outcome.candidate["nodes"]) > 0
    # Config snapshot recorded.
    assert outcome.config_snapshot["seed"] == 17
    assert outcome.config_snapshot["concurrency"] == 1


def test_candidate_bounds_enforced() -> None:
    oversized = {"disposition": "generate", "nodes": [{"node_id": f"n{i}", "op": "scan", "inputs": [], "params": {"op": "scan", "table": "news"}} for i in range(40)], "outputs": []}
    adapter = CountingAdapter(oversized)
    config = PlannerConfig(seed=1, temperature=0.0, max_tokens=10, max_nodes=16)
    outcome = generate_plan(
        _input(INPUTS["a"]), _context(), adapter, config
    )
    assert outcome.generation_status == "parse_failure"
    assert outcome.error_code == "CANDIDATE_SHAPE_INVALID"


def test_input_and_context_hashes_recorded() -> None:
    case = _input(INPUTS["c"])
    context = _context()
    outcome = generate_plan(
        case, context, CountingAdapter(_valid_plan_c()), _config()
    )
    assert outcome.input_sha256 == snapshot_sha256(case)
    assert outcome.context_sha256 == snapshot_sha256(context)
    assert outcome.prompt_sha256
    assert len(outcome.prompt_sha256) == 64


def test_fake_adapter_never_evidence_eligible() -> None:
    from analytics_agent.inference.base import (
        EvidenceIneligibleError,
        require_evidence_eligible,
    )

    adapter = FakeInferenceAdapter(_valid_plan_a())
    outcome = generate_plan(
        _input(INPUTS["a"]), _context(), adapter, _config()
    )
    assert outcome.transport_trace.adapter_kind == "injected"
    with pytest.raises(EvidenceIneligibleError):
        from analytics_agent.inference.base import InferenceResult

        result = adapter.generate(
            __import__(
                "analytics_agent.inference", fromlist=["InferenceRequest"]
            ).InferenceRequest(
                messages=[
                    {"role": "user", "content": "x"},
                ],
                response_schema={"type": "object"},
                seed=1,
                temperature=0.0,
                max_tokens=8,
            )
        )
        require_evidence_eligible(
            result, adapter=adapter, approved_provider=adapter.metadata
        )

# ---------------------------------------------------------------------------
# Rework regressions (DP-01, DP-06, DP-05; r6 A2/A4; r7 C2/C3)
# ---------------------------------------------------------------------------


def test_dp01_no_reference_gold_in_any_generation_prompt() -> None:
    """DP-01: reference totals and derivation hints never enter prompts."""

    import json as _json
    from analytics_agent.dynamic.models import ContextPackage, GenerationInput

    dev = Path(__file__).resolve().parent.parent / "nl-requests" / "dynamic-v1"
    contexts = {}
    for name in ("finance", "insurance"):
        contexts[name] = ContextPackage.model_validate(
            _json.loads((dev / "contexts" / f"{name}.json").read_text())
        )
    cases = _json.loads((dev / "generation-inputs.json").read_text())["cases"]
    gold_markers = [
        "Motor (1,150,150)",
        "Home (0,0,null)",
        "(1,150,150)",
        "hand-derived reference",
        "reference calculation",
    ]
    evaluator_markers = [
        "requirement_id", "counterexample", "rubric", "equivalence",
    ]
    for raw in cases:
        case = GenerationInput.model_validate(raw)
        context = contexts[case.context_ref]
        prompt = "\n".join(m.content for m in build_prompt(case, context))
        for marker in gold_markers:
            assert marker not in prompt, (case.case_id, marker)
        for marker in evaluator_markers:
            assert marker not in prompt, (case.case_id, marker)
        # Neutral schema facts stay (do not remove the case to hide leaks).
        if case.context_ref == "insurance":
            assert "Motor" in prompt and "posted" in prompt


def test_dp06_every_described_operator_shape_parses() -> None:
    """DP-06: each advertised minimal params shape satisfies the contract.

    Builds a node per operator directly from the prompt's described shape
    (including nested params.op) and validates it against the real PlanNode
    contract — the audit's union_tag_not_found trap is closed.
    """

    from analytics_agent.dynamic.models import PlanNode

    described = {
        "scan": {"op": "scan", "table": "news"},
        "filter": {
            "op": "filter",
            "predicates": [{"column": "symbol", "op": "eq", "value": "AAPL"}],
        },
        "project": {"op": "project", "columns": ["id", "title"]},
        "derive": {
            "op": "derive",
            "columns": [
                {
                    "name": "flag",
                    "declared_type": "boolean",
                    "expr": {
                        "kind": "is_null",
                        "operand": {"kind": "column", "name": "url"},
                    },
                }
            ],
        },
        "sort": {"op": "sort", "keys": [{"column": "id", "direction": "asc"}]},
        "limit": {"op": "limit", "count": 3},
        "aggregate": {
            "op": "aggregate",
            "group_by": ["symbol"],
            "measures": [
                {
                    "name": "first_open",
                    "func": "first",
                    "column": "open",
                    "declared_type": "number",
                    "order_by": [{"column": "timestamp", "direction": "asc"}],
                }
            ],
        },
        "join": {
            "op": "join",
            "how": "left",
            "keys": [{"left_column": "k", "right_column": "k_b"}],
        },
        "summarize": {
            "op": "summarize",
            "instruction": "Summarize.",
            "output_fields": [{"name": "out", "type": "text"}],
        },
        "synthesize": {
            "op": "synthesize",
            "instruction": "Combine.",
            "output_fields": [{"name": "out", "type": "json"}],
        },
    }
    for op_name, params in described.items():
        node = PlanNode.model_validate(
            {"node_id": f"n_{op_name}", "op": op_name, "inputs": [], "params": params}
        )
        assert node.params.op == op_name

    # The prompt itself advertises params.op and declared_type (DP-06).
    system_text = build_prompt(_input(INPUTS["a"]), _context())[0].content
    user_text = build_prompt(_input(INPUTS["a"]), _context())[1].content
    assert "'op':" in user_text
    assert "declared_type" in user_text
    assert "'op' field" in system_text or "op" in system_text


def test_structured_output_claim_recorded_on_outcome() -> None:
    from analytics_agent.dynamic.planner import STRUCTURED_OUTPUT_CLAIM

    assert STRUCTURED_OUTPUT_CLAIM == {
        "requested": "json_object",
        "server_enforcement": "unverified",
        "local_validation": "strict_json_object",
    }
    outcome = generate_plan(
        _input(INPUTS["a"]), _context(), FakeInferenceAdapter(_valid_plan_a()), _config()
    )
    assert outcome.structured_output == STRUCTURED_OUTPUT_CLAIM


def test_plan_input_error_on_forged_model_construct_inputs() -> None:
    """r6 A4: model_construct bypasses raise the typed safe-domain error."""

    from analytics_agent.dynamic.planner import PlanInputError

    good = _input(INPUTS["a"])
    forged = GenerationInput.model_construct(
        **{**good.model_dump(mode="python", warnings=False), "case_id": "../evil"}
    )
    with pytest.raises(PlanInputError, match="INPUT_CONTRACT_INVALID"):
        generate_plan(forged, _context(), FakeInferenceAdapter(_valid_plan_a()), _config())

    forged_ctx = _context().model_copy(
        update={"context_id": "bad id with spaces!"}
    )
    with pytest.raises(PlanInputError, match="INPUT_CONTRACT_INVALID"):
        generate_plan(_input(INPUTS["a"]), forged_ctx, FakeInferenceAdapter(_valid_plan_a()), _config())


def test_plan_input_error_payload_free_on_surrogate_request() -> None:
    """r6 A4/DP-05: encoding failures raise typed errors, never Unicode."""

    from analytics_agent.dynamic.planner import PlanInputError

    raw = _input(INPUTS["a"]).model_dump(mode="python", warnings=False)
    raw["request"] = "bad \udcff surrogate"
    forged = GenerationInput.model_construct(**raw)
    with pytest.raises(PlanInputError) as excinfo:
        generate_plan(forged, _context(), FakeInferenceAdapter(_valid_plan_a()), _config())
    assert "surrogate" not in str(excinfo.value)
    assert excinfo.value.code in ("INPUT_CONTRACT_INVALID", "PROMPT_CONSTRUCTION_FAILED")


def test_exact_class_dispatch_subclass_spoof_uses_legacy_once() -> None:
    """r7 C3: only the exact class takes the trace route; subclasses don't."""

    from analytics_agent.inference.local_http import LocalHttpInferenceAdapter

    class SpoofAdapter(LocalHttpInferenceAdapter):
        calls = 0

        def generate_with_trace(self, request):
            type(self).calls += 1
            raise AssertionError("subclass must not take the trace route")

        def generate(self, request):
            type(self).calls += 1
            return FakeInferenceAdapter(_valid_plan_a()).generate(request)

    spoof = SpoofAdapter.__new__(SpoofAdapter)
    # The exact-type check happens on type(adapter); this actual subclass
    # instance must route through legacy generate() exactly once, so the
    # overridden trace method (which raises) is never called.
    outcome = generate_plan(
        _input(INPUTS["a"]),
        _context(),
        spoof,
        _config(),
    )
    assert outcome.generation_status == "model_response"
    assert outcome.transport_trace.adapter_kind == "injected"
    assert outcome.transport_trace.raw_state == "unavailable"
    assert spoof.calls == 1  # the subclass was actually exercised, once
    assert outcome.transport_trace.raw_wire_sha256 is None


def test_local_http_route_carries_observed_hashes_through_planner() -> None:
    """r7 C3: exact-class route maps attempt traces into the outcome."""

    import io
    import json as _json

    from analytics_agent.inference.local_http import (
        LocalHttpConfig,
        LocalHttpInferenceAdapter,
        ServingManifest,
    )

    config = LocalHttpConfig.create(
        host="127.0.0.1",
        port=8077,
        path="/v1/chat/completions",
        expected_server_alias="local-model",
        model_artifact="org/local-model",
        model_revision="sha256:fixed",
        api_key_env="TEST_LOCAL_HTTP_KEY",
        socket_timeout_seconds=2.0,
        total_deadline_seconds=2.0,
        max_response_bytes=1024 * 1024,
    )
    manifest = ServingManifest.for_config(
        config,
        runtime="test",
        lifecycle_owner="pytest",
        resource_owner="pytest",
        reviewed_by="r",
        reviewed_at="2026-09-10T00:00:00Z",
    )
    raw = _json.dumps(
        {
            "model": "local-model",
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"content": _json.dumps(_valid_plan_a())},
                }
            ],
        }
    ).encode("utf-8")

    opener = _StreamOpener(raw)

    os.environ["TEST_LOCAL_HTTP_KEY"] = "k"
    adapter = LocalHttpInferenceAdapter(
        config, serving_manifest=manifest, opener_factory=lambda: opener
    )
    outcome = generate_plan(_input(INPUTS["a"]), _context(), adapter, _config())
    assert outcome.generation_status == "model_response"
    trace = outcome.transport_trace
    assert trace.adapter_kind == "local_http"
    assert trace.wire_state == "complete"
    assert trace.content_state == "extracted"
    import hashlib

    assert trace.raw_wire_sha256 == hashlib.sha256(raw).hexdigest()
    assert opener.calls == 1


def test_local_http_parse_failure_keeps_content_hash_in_outcome() -> None:
    """r7 C3: content parse failure is parse_failure with observed hashes."""

    import json as _json

    from analytics_agent.inference.local_http import (
        LocalHttpConfig,
        LocalHttpInferenceAdapter,
        ServingManifest,
    )

    config = LocalHttpConfig.create(
        host="127.0.0.1",
        port=8077,
        path="/v1/chat/completions",
        expected_server_alias="local-model",
        model_artifact="org/local-model",
        model_revision="sha256:fixed",
        api_key_env="TEST_LOCAL_HTTP_KEY",
        socket_timeout_seconds=2.0,
        total_deadline_seconds=2.0,
        max_response_bytes=1024 * 1024,
    )
    manifest = ServingManifest.for_config(
        config,
        runtime="test",
        lifecycle_owner="pytest",
        resource_owner="pytest",
        reviewed_by="r",
        reviewed_at="2026-09-10T00:00:00Z",
    )
    raw = _json.dumps(
        {
            "model": "local-model",
            "choices": [
                {"finish_reason": "stop", "message": {"content": "not-json"}}
            ],
        }
    ).encode("utf-8")

    opener = _StreamOpener(raw)

    os.environ["TEST_LOCAL_HTTP_KEY"] = "k"
    adapter = LocalHttpInferenceAdapter(
        config, serving_manifest=manifest, opener_factory=lambda: opener
    )
    outcome = generate_plan(_input(INPUTS["a"]), _context(), adapter, _config())
    assert outcome.generation_status == "parse_failure"
    assert outcome.error_code == "CONTENT_PARSE_FAILURE"
    trace = outcome.transport_trace
    assert trace.wire_state == "complete"
    assert trace.content_state == "parse_failed"
    import hashlib

    assert trace.raw_content_sha256 == hashlib.sha256(b"not-json").hexdigest()
    assert opener.calls == 1  # single call, no fallback


class _StreamOpener:
    """Size-aware fake opener: one scripted body, then EOF (never re-reads)."""

    def __init__(self, raw: bytes):
        self._raw = raw
        self.calls = 0

    def open(self, request, timeout=None):
        self.calls += 1
        import io as _io

        raw = self._raw

        class _Resp:
            status = 200

            def __init__(self):
                self._stream = _io.BytesIO(raw)

            def read(self, size=-1):
                return self._stream.read(size)

            def getcode(self):
                return 200

        return _Resp()


def _http_config(**overrides):
    """Valid local-HTTP config for public-boundary planner integration tests."""


    from analytics_agent.inference.local_http import LocalHttpConfig

    kwargs = dict(
        host="127.0.0.1",
        port=8077,
        path="/v1/chat/completions",
        expected_server_alias="local-model",
        model_artifact="org/local-model",
        model_revision="sha256:fixed",
        api_key_env="TEST_LOCAL_HTTP_KEY",
        socket_timeout_seconds=2.0,
        total_deadline_seconds=2.0,
        max_response_bytes=1024 * 1024,
    )
    kwargs.update(overrides)
    return LocalHttpConfig.create(**kwargs)


def _http_manifest(config):
    from analytics_agent.inference.local_http import ServingManifest

    return ServingManifest.for_config(
        config,
        runtime="test",
        lifecycle_owner="pytest",
        resource_owner="pytest",
        reviewed_by="r",
        reviewed_at="2026-09-10T00:00:00Z",
    )


def test_local_http_transport_failure_phase_through_planner() -> None:
    """P-01: transport failures reach the public planner phase-coded, one call."""

    import urllib.error

    from analytics_agent.inference.local_http import LocalHttpInferenceAdapter

    class FailingOpener:
        calls = 0

        def open(self, request, timeout=None):
            type(self).calls += 1
            raise urllib.error.URLError("connection refused")

    os.environ["TEST_LOCAL_HTTP_KEY"] = "k"
    config = _http_config()
    adapter = LocalHttpInferenceAdapter(
        config,
        serving_manifest=_http_manifest(config),
        opener_factory=FailingOpener,
    )
    outcome = generate_plan(_input(INPUTS["a"]), _context(), adapter, _config())
    assert outcome.generation_status == "transport_failure"
    assert outcome.error_code == "CONNECTION_FAILED"
    assert outcome.candidate is None
    trace = outcome.transport_trace
    assert trace.adapter_kind == "local_http"
    assert trace.wire_state == "unavailable"
    assert trace.wire_bytes_observed == 0
    assert trace.raw_state == "unavailable"
    assert FailingOpener.calls == 1


def test_local_http_prefix_read_failure_reaches_planner_with_observed_bytes() -> None:
    """P-01/P-03: the observed prefix survives the public planner boundary."""

    from analytics_agent.inference.local_http import LocalHttpInferenceAdapter

    class PrefixFailure:
        status = 200

        def __init__(self):
            self.reads = 0

        def getcode(self):
            return 200

        def read(self, size=-1):
            self.reads += 1
            if self.reads == 1:
                return b"abc"
            raise OSError("synthetic read failure")

        def close(self):
            pass

    response = PrefixFailure()

    class PrefixOpener:
        calls = 0

        def open(self, request, timeout=None):
            type(self).calls += 1
            return response

    os.environ["TEST_LOCAL_HTTP_KEY"] = "k"
    config = _http_config()
    adapter = LocalHttpInferenceAdapter(
        config,
        serving_manifest=_http_manifest(config),
        opener_factory=PrefixOpener,
    )
    outcome = generate_plan(_input(INPUTS["a"]), _context(), adapter, _config())
    assert outcome.generation_status == "transport_failure"
    assert outcome.error_code == "READ_FAILURE"
    trace = outcome.transport_trace
    assert trace.wire_state == "incomplete"
    assert trace.wire_bytes_observed == 3
    assert trace.raw_wire_sha256 == __import__("hashlib").sha256(b"abc").hexdigest()
    assert PrefixOpener.calls == 1


def test_model_construct_forged_attempt_fails_closed_at_planner_boundary() -> None:
    """r6 A2/P-01: a model_construct-forged attempt never yields success."""

    from analytics_agent.inference.local_http import (
        LocalHttpAttempt,
        LocalHttpInferenceAdapter,
    )

    os.environ["TEST_LOCAL_HTTP_KEY"] = "k"
    config = _http_config()
    adapter = LocalHttpInferenceAdapter(
        config, serving_manifest=_http_manifest(config)
    )
    forged = LocalHttpAttempt.model_construct(
        ok=True, result=None, trace={"adapter_kind": "bogus"}
    )
    adapter.generate_with_trace = lambda request: forged  # type: ignore[assignment]
    outcome = generate_plan(_input(INPUTS["a"]), _context(), adapter, _config())
    assert outcome.generation_status == "transport_failure"
    assert outcome.error_code == "ATTEMPT_INVALID"
    assert outcome.candidate is None


def test_r2_03_substituted_attempt_model_fails_closed() -> None:
    """R2-03: a returned object cannot select its own schema."""

    from pydantic import BaseModel

    from analytics_agent.inference.local_http import LocalHttpInferenceAdapter

    class Substitute(BaseModel):
        ok: bool
        result: dict | None = None
        trace: dict | None = None

    os.environ["TEST_LOCAL_HTTP_KEY"] = "k"
    config = _http_config()
    adapter = LocalHttpInferenceAdapter(
        config, serving_manifest=_http_manifest(config)
    )
    calls = 0

    def fake_generate_with_trace(request):
        nonlocal calls
        calls += 1
        return Substitute(ok=True, result={"content": _valid_plan_a()}, trace={})

    adapter.generate_with_trace = fake_generate_with_trace  # type: ignore[assignment]
    outcome = generate_plan(_input(INPUTS["a"]), _context(), adapter, _config())
    assert outcome.generation_status == "transport_failure"
    assert outcome.error_code == "ATTEMPT_INVALID"
    assert outcome.candidate is None
    assert calls == 1  # exactly one call, no fallback


def test_r2_03_impossible_trace_claim_fails_closed() -> None:
    """R2-03: hash/state contradictions are rejected at the boundary."""

    from analytics_agent.inference.local_http import (
        LocalHttpAttempt,
        LocalHttpInferenceAdapter,
    )

    os.environ["TEST_LOCAL_HTTP_KEY"] = "k"
    config = _http_config()
    adapter = LocalHttpInferenceAdapter(
        config, serving_manifest=_http_manifest(config)
    )
    forged = LocalHttpAttempt.model_construct(
        ok=True,
        result=None,
        trace={
            "adapter_kind": "local_http",
            "raw_state": "available",
            "wire_state": "incomplete",
            "wire_bytes_observed": 3,
            "content_state": "unavailable",
            "raw_wire_sha256": "not-a-sha256",
        },
    )
    calls = 0

    def fake_generate_with_trace(request):
        nonlocal calls
        calls += 1
        return forged

    adapter.generate_with_trace = fake_generate_with_trace  # type: ignore[assignment]
    outcome = generate_plan(_input(INPUTS["a"]), _context(), adapter, _config())
    assert outcome.generation_status == "transport_failure"
    assert outcome.error_code == "ATTEMPT_INVALID"
    assert outcome.candidate is None
    assert calls == 1


# ---------------------------------------------------------------------------
# Live-entry: observation data path and truthful pre-send codes
# ---------------------------------------------------------------------------


def test_observation_carried_on_success_and_raw_excluded() -> None:
    """The bounded observation reaches the outcome; raw never dumps."""

    import json as _json

    from analytics_agent.inference.local_http import LocalHttpInferenceAdapter

    raw = _json.dumps(_ok_body_for_planner()).encode("utf-8")
    opener = _StreamOpener(raw)
    os.environ["TEST_LOCAL_HTTP_KEY"] = "k"
    config = _http_config()
    adapter = LocalHttpInferenceAdapter(
        config, serving_manifest=_http_manifest(config), opener_factory=lambda: opener
    )
    outcome = generate_plan(_input(INPUTS["a"]), _context(), adapter, _config())
    assert outcome.generation_status == "model_response"
    observation = outcome.observation
    assert observation is not None
    trace = outcome.transport_trace
    # The observation mirrors the authoritative trace exactly.
    assert observation.wire_state == trace.wire_state == "complete"
    assert observation.wire_bytes_observed == trace.wire_bytes_observed
    assert observation.raw_wire_sha256 == trace.raw_wire_sha256
    assert observation.content_state == trace.content_state == "extracted"
    assert observation.raw_content_sha256 == trace.raw_content_sha256
    assert observation.finish_reason == trace.finish_reason == "stop"
    assert observation.error_code is None
    # Raw evidence is on the outcome object but never in any dump.
    assert outcome.raw_observation is not None
    dumped = outcome.model_dump(mode="python")
    assert "raw_observation" not in dumped
    assert "raw_observation" not in _json.dumps(dumped)
    assert observation.model_dump(mode="python") == dumped["observation"]


def test_presend_refusal_maps_to_its_own_code() -> None:
    """Missing secret: pre-send refusal, zero sends, truthful code."""

    import json as _json

    from analytics_agent.inference.local_http import LocalHttpInferenceAdapter

    os.environ.pop("TEST_LOCAL_HTTP_KEY", None)
    opener = _StreamOpener(_json.dumps(_ok_body_for_planner()).encode("utf-8"))
    config = _http_config()
    adapter = LocalHttpInferenceAdapter(
        config, serving_manifest=_http_manifest(config), opener_factory=lambda: opener
    )
    outcome = generate_plan(_input(INPUTS["a"]), _context(), adapter, _config())
    assert outcome.generation_status == "transport_failure"
    assert outcome.error_code == "AUTH_NOT_CONFIGURED"
    assert outcome.observation is not None
    assert outcome.observation.error_code == "AUTH_NOT_CONFIGURED"
    assert outcome.observation.phase == "pre_send"
    assert outcome.observation.wire_state == "unavailable"
    assert opener.calls == 0


def test_observation_on_candidate_limit_path() -> None:
    """Every local-route return carries an observation, limits included."""

    import json as _json

    from analytics_agent.inference.local_http import LocalHttpInferenceAdapter

    raw = _json.dumps(_ok_body_for_planner()).encode("utf-8")
    opener = _StreamOpener(raw)
    os.environ["TEST_LOCAL_HTTP_KEY"] = "k"
    config = _http_config()
    adapter = LocalHttpInferenceAdapter(
        config, serving_manifest=_http_manifest(config), opener_factory=lambda: opener
    )
    tight = PlannerConfig(
        seed=17, temperature=0.0, max_tokens=2048, max_candidate_bytes=16
    )
    outcome = generate_plan(_input(INPUTS["a"]), _context(), adapter, tight)
    assert outcome.generation_status == "parse_failure"
    assert outcome.error_code == "CANDIDATE_OVERSIZE"
    assert outcome.observation is not None
    assert outcome.observation.error_code == "CANDIDATE_OVERSIZE"
    assert outcome.observation.wire_state == "complete"
    assert outcome.observation.content_state == "extracted"
    assert outcome.observation.raw_wire_sha256 == outcome.transport_trace.raw_wire_sha256


def test_legacy_route_observation_is_honestly_unavailable() -> None:
    """Dict-adapter runs report an unavailable observation, not a fake one."""

    outcome = generate_plan(
        _input(INPUTS["a"]), _context(), CountingAdapter(_valid_plan_a()), _config()
    )
    assert outcome.generation_status == "model_response"
    observation = outcome.observation
    assert observation is not None
    assert observation.wire_state == "unavailable"
    assert observation.wire_bytes_observed == 0
    assert observation.raw_wire_sha256 is None
    assert observation.content_state == "unavailable"
    assert observation.error_code is None


def _ok_body_for_planner() -> dict:
    """Body carrying the valid plan A as the model content (planner tests)."""

    return {
        "model": "local-model",
        "choices": [
            {
                "finish_reason": "stop",
                "message": {"content": json.dumps(_valid_plan_a())},
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }
