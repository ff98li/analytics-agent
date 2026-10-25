"""Request-time dynamic planner over the existing ``InferenceAdapter`` seam.

Approved controlling rework plan r5+r6+r7.  One call per request,
concurrency 1, no repair, no B0/template/cloud fallback.  The prompt builder
allowlists generation fields only and derives every operator description
from the actual typed contracts in :mod:`analytics_agent.dynamic.models`
(DP-06: the described shapes are parser-consistent by construction,
including the mandatory nested ``params.op`` discriminator and aggregate
``declared_type``).  No parameter exists through which evaluator content can
be passed; the sentinel test proves evaluator edits cannot change prompt
bytes (DP-01).

Transport provenance (r6 A2 / r7 C3): the exact-class
``LocalHttpInferenceAdapter`` route uses ``generate_with_trace`` once and
carries observed wire/content hashes with layered completeness states;
generic adapters (including subclasses) use legacy ``generate()`` exactly
once with raw provenance honestly ``unavailable``.  No failure triggers a
second or fallback call.  Raw hashes come only from bytes actually received.

Safe-failure boundary (r6 A4): public input revalidation, prompt
construction and hashing raise the documented typed
:class:`PlanInputError` with payload-free codes — never raw
ValidationError/TypeError/Unicode payloads — because no valid case identity
may exist for a structured outcome.  Failures are never converted into a
model-proposed disposition.
"""

from __future__ import annotations

import hashlib
from typing import Any

from analytics_agent.catalog.canonical import (
    CanonicalizationError,
    loads_strict,
)
from analytics_agent.dynamic.models import (
    ContextPackage,
    GenerationInput,
    GenerationObservation,
    PlannerConfig,
    PlannerOutcome,
    StrictContract,
    TransportTrace,
    frozen_snapshot,
    snapshot_sha256,
)
from analytics_agent.inference.base import (
    InferenceMessage,
    InferenceRequest,
    InferenceResult,
)
from pydantic import ConfigDict, Field, ValidationError

from typing import Literal

_SYSTEM_INSTRUCTION = (
    "You are a workflow planner for a local lakehouse analytics agent. "
    "Read the request, the neutral schema package, the typed operator "
    "vocabulary, the allowed input literals and the required outputs. "
    "Compose a typed logical workflow DAG as strict JSON conforming to the "
    "dynamic-plan/v1 contract. Only use operators from the vocabulary with "
    "the exact parameter shapes described: every node's params object "
    "carries an 'op' field equal to the node's op, and aggregate measures "
    "carry their declared_type. Bind every declared output need exactly "
    "once. If the request is ambiguous, reply with disposition clarify and "
    "a reason. If the request is out of policy, reply with disposition "
    "reject and a reason. Never invent tables or columns outside the "
    "schema package. Output JSON only, no prose, no code fences."
)

STRUCTURED_OUTPUT_CLAIM: dict[str, str] = {
    "requested": "json_object",
    "server_enforcement": "unverified",
    "local_validation": "strict_json_object",
}


class PlanInputError(ValueError):
    """Documented typed safe-domain failure at the planner input boundary.

    Payload-free: only a stable code is carried, never raw candidate,
    request or Pydantic error content.
    """

    def __init__(self, code: str) -> None:
        super().__init__(f"plan input error: {code}")
        self.code = code


def _describe_column_type(type_name: str, nullable: bool) -> str:
    suffix = "" if nullable else " NOT NULL"
    return f"{type_name}{suffix}"


def _context_description(context: ContextPackage) -> dict[str, Any]:
    tables: dict[str, Any] = {}
    for table in context.tables:
        tables[table.name] = {
            "columns": {
                column.name: _describe_column_type(column.type, column.nullable)
                for column in table.columns
            }
        }
    description: dict[str, Any] = {
        "context_id": context.context_id,
        "synthetic": context.synthetic,
        "tables": tables,
    }
    if context.notes:
        description["notes"] = list(context.notes)
    return description


def _expr_description() -> str:
    return (
        "typed declaration AST, never code: "
        '{"kind":"literal","value_type":"text|integer|number|boolean|timestamp|date","value":<scalar>} | '
        '{"kind":"column","name":"<input column>"} | '
        '{"kind":"binary","operator":"add|subtract|multiply|divide|eq|ne|lt|le|gt|ge|and|or","operands":[<expr>,<expr>]} | '
        '{"kind":"is_null","operand":{"kind":"column","name":"<col>"}} | '
        '{"kind":"coalesce","operands":[<expr>,...2..8 same type]}; '
        "divide by zero or null operand yields null; neutral integer/number "
        "literals within [-1000, 1000] are permitted, others need an "
        "allowed-input binding of the same type"
    )


def _operator_vocabulary_description() -> dict[str, Any]:
    """Parser-consistent operator guidance (DP-06).

    Every ``params`` shape below is the exact typed contract from
    ``dynamic/models.py``: the mandatory nested ``op`` discriminator, exact
    field names, conditional fields and types.  These are parameter shapes,
    never complete per-request solution templates.
    """

    return {
        "version": "dynamic-operators/v1",
        "operators": {
            "scan": {
                "inputs": 0,
                "params": {
                    "op": "scan",
                    "table": "<context table>",
                    "columns": ["<optional column subset>"],
                },
            },
            "filter": {
                "inputs": 1,
                "params": {
                    "op": "filter",
                    "predicates": [
                        {
                            "column": "<input column>",
                            "op": "eq|ne|in|not_in|lt|le|gt|ge|between",
                            "value": "<scalar literal for eq/ne/lt/le/gt/ge>",
                            "values": ["<literal>", "..."],
                        }
                    ],
                },
                "semantics": (
                    "conjunctive; a null column value never satisfies a "
                    "predicate; value vs values shape is fixed per op "
                    "(between takes exactly two values)"
                ),
            },
            "project": {
                "inputs": 1,
                "params": {
                    "op": "project",
                    "columns": ["<input column>", "..."],
                    "rename": {"<selected column>": "<new name>"},
                },
                "semantics": (
                    "selection and renaming of existing columns only; "
                    "rename keys must be selected columns and rename "
                    "targets injective; rename is optional"
                ),
            },
            "derive": {
                "inputs": 1,
                "params": {
                    "op": "derive",
                    "columns": [
                        {
                            "name": "<new column>",
                            "declared_type": "text|integer|number|boolean|timestamp|date|json",
                            "expr": "<typed expr>",
                        }
                    ],
                },
                "expressions": _expr_description(),
            },
            "sort": {
                "inputs": 1,
                "params": {
                    "op": "sort",
                    "keys": [{"column": "<input column>", "direction": "asc|desc"}],
                },
            },
            "limit": {
                "inputs": 1,
                "params": {"op": "limit", "count": "<integer 0..10000>"},
            },
            "aggregate": {
                "inputs": 1,
                "params": {
                    "op": "aggregate",
                    "group_by": ["<input column>", "..."],
                    "measures": [
                        {
                            "name": "<new measure name>",
                            "func": "sum|min|max|count|count_distinct|first|last",
                            "column": "<input column, absent for row count>",
                            "declared_type": "integer|number|text|boolean|timestamp|date",
                            "order_by": [
                                {"column": "<non-null input column>", "direction": "asc|desc"}
                            ],
                        }
                    ],
                },
                "semantics": (
                    "declared_type is mandatory and must match the derived "
                    "measure type; order_by is required for first/last with "
                    "non-nullable key columns and forbidden otherwise; count "
                    "without a column counts rows; group_by may be empty"
                ),
            },
            "join": {
                "inputs": 2,
                "params": {
                    "op": "join",
                    "how": "inner|left",
                    "keys": [
                        {"left_column": "<left col>", "right_column": "<right col>"}
                    ],
                    "right_aliases": {"<right name>": "<output name>"},
                    "missing_flag": "<name, left join only>",
                },
                "semantics": (
                    "equijoin; duplicate matches multiply rows; output-name "
                    "collisions must be resolved via right_aliases; "
                    "right_aliases/missing_flag are optional"
                ),
            },
            "summarize": {
                "inputs": 1,
                "params": {
                    "op": "summarize",
                    "instruction": "<text instructions for the later text step>",
                    "output_fields": [{"name": "<new>", "type": "text|json"}],
                },
            },
            "synthesize": {
                "inputs": "2..4",
                "params": {
                    "op": "synthesize",
                    "instruction": "<text instructions for the later text step>",
                    "output_fields": [{"name": "<new>", "type": "text|json"}],
                },
            },
        },
        "output_contract_hint": (
            "disposition generate requires non-empty nodes and outputs; "
            "clarify/reject carry only a reason; unsupported/unresolved "
            "lists keep representation gaps explicit; private_scope is "
            "private|local"
        ),
    }


def build_prompt(
    generation_input: GenerationInput,
    context: ContextPackage,
) -> list[InferenceMessage]:
    """Deterministic allowlisted prompt; no evaluator content can enter."""

    payload = {
        "output_contract": {
            "schema_version": "dynamic-plan/v1",
            "disposition": "generate|clarify|reject",
            "nodes": [
                {
                    "node_id": "<id pattern [a-z0-9][a-z0-9_-]{0,63}>",
                    "op": "<operator>",
                    "inputs": ["<upstream node_id>..."],
                    "params": "<operator params carrying params.op>",
                }
            ],
            "outputs": [
                {"name": "<output need name>", "from": "<node_id>", "field": "<field>", "nullable": "<bool>"}
            ],
            "unsupported": ["<text>..."],
            "unresolved": ["<text>..."],
            "private_scope": "private|local",
        },
        "operator_vocabulary": _operator_vocabulary_description(),
        "schema_package": _context_description(context),
        "allowed_inputs": [
            {
                "name": entry.name,
                "type": entry.type,
                "binding": entry.binding.model_dump(mode="python", warnings=False),
            }
            for entry in generation_input.allowed_inputs
        ],
        "required_outputs": [
            {
                "name": need.name,
                "description": need.description,
                "format": need.format,
                "nullable": need.nullable,
            }
            for need in generation_input.output_needs
        ],
        "policy": generation_input.policy.model_dump(
            mode="python", warnings=False
        ),
        "request": generation_input.request,
    }
    serialized = (
        "{\n"
        + ",\n".join(f"{key}: {value}" for key, value in payload.items())
        + "\n}"
    )
    return [
        InferenceMessage(role="system", content=_SYSTEM_INSTRUCTION),
        InferenceMessage(role="user", content=serialized),
    ]


def _hash_messages(messages: list[InferenceMessage]) -> str:
    hasher = hashlib.sha256()
    for message in messages:
        hasher.update(message.role.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(message.content.encode("utf-8"))
        hasher.update(b"\x00")
    return hasher.hexdigest()


def prompt_sha256(
    generation_input: GenerationInput, context: ContextPackage
) -> str:
    """Deterministic prompt identity recomputable from the loaded inputs.

    R2-01: a provenance reader holding the same case and context can
    recompute exactly this digest, so a recorded ``prompt_sha256`` is
    checked against the actual inputs rather than trusted as a
    self-description.  This is an internal consistency check, not
    cryptographic attestation that generation executed.
    """

    try:
        return _hash_messages(build_prompt(generation_input, context))
    except (
        ValidationError,
        CanonicalizationError,
        UnicodeEncodeError,
        TypeError,
        ValueError,
    ):
        raise PlanInputError("PROMPT_CONSTRUCTION_FAILED") from None


def _legacy_trace(
    result: InferenceResult | None,
    error_code: str | None,
    candidate_snapshot: dict[str, Any] | None,
) -> TransportTrace:
    """Trace for generic-adapter routes: raw bytes are honestly unavailable."""

    if result is None:
        return TransportTrace(
            adapter_kind="other",
            raw_state="unavailable",
            candidate_canonical_sha256=(
                snapshot_sha256(candidate_snapshot)
                if candidate_snapshot is not None
                else None
            ),
            error_code=error_code,
        )
    return TransportTrace(
        adapter_kind="injected" if result.provider.test_double else "other",
        raw_state="unavailable",
        candidate_canonical_sha256=(
            snapshot_sha256(candidate_snapshot)
            if candidate_snapshot is not None
            else None
        ),
        error_code=error_code,
    )


def _trace_from_attempt(attempt: Any) -> TransportTrace:
    """Adopt the transport's own nested typed trace (r7 C3 / P-01).

    The attempt carries exactly one trusted trace; the planner validates it
    by reconstruction at the boundary and never re-derives individual
    fields, so the observed hashes, layered completeness states, phase-coded
    failures and test-only classification travel unchanged.
    ``candidate_canonical_sha256`` is transport-unknown and stays null in
    the trace (the outcome carries it).
    """

    return attempt.trace


def _safe_boundary_snapshot(value: object, code: str) -> dict[str, Any]:
    """Frozen-snapshot a model-produced dict or raise PlanInputError."""

    try:
        snapshot = frozen_snapshot(value)
    except (CanonicalizationError, ValidationError, TypeError, ValueError):
        raise PlanInputError(code) from None
    return snapshot


def generate_plan(
    generation_input: GenerationInput,
    context: ContextPackage,
    adapter: Any,
    config: PlannerConfig,
) -> PlannerOutcome:
    """One bounded generation call; model output preserved verbatim.

    Failures are preserved as failures (transport/parse), never converted
    into a model-proposed disposition or a repaired plan.  Input-boundary
    failures raise the documented :class:`PlanInputError` (no valid case
    identity exists for a structured outcome).
    """

    # --- Public input boundary (r6 A4): typed safe-domain failures. ---
    try:
        generation_input = GenerationInput.model_validate(
            generation_input.model_dump(mode="python", warnings=False)
        )
        context = ContextPackage.model_validate(
            context.model_dump(mode="python", warnings=False)
        )
        config = PlannerConfig.model_validate(
            config.model_dump(mode="python", warnings=False)
        )
    except (ValidationError, CanonicalizationError, AttributeError, TypeError):
        raise PlanInputError("INPUT_CONTRACT_INVALID") from None

    try:
        prompt = build_prompt(generation_input, context)
        prompt_sha = _hash_messages(prompt)
    except (ValidationError, CanonicalizationError, UnicodeEncodeError, TypeError, ValueError):
        raise PlanInputError("PROMPT_CONSTRUCTION_FAILED") from None

    request = InferenceRequest(
        messages=prompt,
        response_schema={"type": "object"},
        seed=config.seed,
        temperature=config.temperature,
        max_tokens=config.max_tokens,
    )

    # --- Exact-class dispatch (r7 C3): one call on either route. ---
    from analytics_agent.inference.local_http import LocalHttpInferenceAdapter

    if type(adapter) is LocalHttpInferenceAdapter:
        return _generate_via_local_http(
            generation_input, context, adapter, config, prompt_sha, request
        )
    return _generate_via_legacy(
        generation_input, context, adapter, config, prompt_sha, request
    )


def _generate_via_legacy(
    generation_input: GenerationInput,
    context: ContextPackage,
    adapter: Any,
    config: PlannerConfig,
    prompt_sha: str,
    request: InferenceRequest,
) -> PlannerOutcome:
    """Generic-adapter route: legacy ``generate()`` exactly once."""

    config_snapshot = config.model_dump(mode="python", warnings=False)
    context_sha = snapshot_sha256(context)
    input_sha = snapshot_sha256(generation_input)

    def finish(
        trace: TransportTrace,
        *,
        generation_status: str,
        error_code: str | None,
        result: InferenceResult | None = None,
        **fields: Any,
    ) -> PlannerOutcome:
        """One legacy-route return with its bounded observation attached."""

        return PlannerOutcome(
            case_id=generation_input.case_id,
            generation_status=generation_status,
            prompt_sha256=prompt_sha,
            context_sha256=context_sha,
            input_sha256=input_sha,
            config_snapshot=config_snapshot,
            transport_trace=trace,
            error_code=error_code,
            observation=_observation(trace, result=result, error_code=error_code),
            **fields,
        )

    try:
        result: InferenceResult | None = adapter.generate(request)
    except Exception:
        return finish(
            _legacy_trace(None, "ADAPTER_RAISED", None),
            generation_status="transport_failure",
            error_code="ADAPTER_RAISED",
            candidate=None,
        )

    content = result.content if result is not None else None
    if not isinstance(content, dict):
        return finish(
            _legacy_trace(result, "CONTENT_NOT_OBJECT", None),
            generation_status="parse_failure",
            error_code="CONTENT_NOT_OBJECT",
            candidate=None,
            result=result,
        )

    snapshot = _safe_boundary_snapshot(content, "CANDIDATE_NOT_JSON_SAFE")
    canonical = snapshot_sha256(snapshot)
    if _canonical_size(snapshot) > config.max_candidate_bytes:
        return finish(
            _legacy_trace(result, "CANDIDATE_OVERSIZE", None),
            generation_status="parse_failure",
            error_code="CANDIDATE_OVERSIZE",
            candidate=None,
            result=result,
        )
    nodes = snapshot.get("nodes")
    if nodes is not None and (type(nodes) is not list or len(nodes) > config.max_nodes):
        return finish(
            _legacy_trace(result, "CANDIDATE_SHAPE_INVALID", None),
            generation_status="parse_failure",
            error_code="CANDIDATE_SHAPE_INVALID",
            candidate=None,
            result=result,
        )

    disposition = snapshot.get("disposition")
    return finish(
        _legacy_trace(result, None, snapshot),
        generation_status="model_response",
        error_code=None,
        result=result,
        disposition=disposition if disposition in ("generate", "clarify", "reject") else None,
        candidate=snapshot,
        candidate_canonical_sha256=canonical,
    )


def _observation(
    trace: TransportTrace,
    *,
    result: InferenceResult | None = None,
    error_code: str | None = None,
    phase: str | None = None,
) -> GenerationObservation:
    """Bounded, payload-free observation mirroring the authoritative trace.

    The duplicated states/hashes are copied from the trace (which stays
    authoritative) and the tests assert they agree; nothing is invented and
    no raw payload can reach this contract.
    """

    return GenerationObservation(
        wire_state=trace.wire_state or "unavailable",
        wire_bytes_observed=trace.wire_bytes_observed or 0,
        raw_wire_sha256=trace.raw_wire_sha256,
        content_state=trace.content_state or "unavailable",
        raw_content_sha256=trace.raw_content_sha256,
        finish_reason=trace.finish_reason,
        prompt_tokens=trace.prompt_tokens,
        completion_tokens=trace.completion_tokens,
        latency_ms=result.latency_ms if result is not None else None,
        error_code=error_code if error_code is not None else trace.error_code,
        phase=phase,
    )


def _generate_via_local_http(
    generation_input: GenerationInput,
    context: ContextPackage,
    adapter: Any,
    config: PlannerConfig,
    prompt_sha: str,
    request: InferenceRequest,
) -> PlannerOutcome:
    """Exact local-HTTP route: ``generate_with_trace`` exactly once (r7 C3).

    Observed wire/content hashes and layered completeness states are
    carried through the transport's own typed attempt; parse failures keep
    the content hash and a phase-specific code; no second/fallback call.
    """

    config_snapshot = config.model_dump(mode="python", warnings=False)
    context_sha = snapshot_sha256(context)
    input_sha = snapshot_sha256(generation_input)

    from analytics_agent.inference.local_http import (
        LocalHttpAttempt,
        LocalHttpTransportError,
    )

    def finish(**fields: Any) -> PlannerOutcome:
        """One local-route return with its bounded observation attached."""

        attempt_obj = fields.pop("_attempt", None)
        phase_hint = fields.pop("_phase", None)
        trace_obj = fields.get("transport_trace")
        error_code = fields.get("error_code")
        observation = (
            _observation(
                trace_obj,
                result=(
                    attempt_obj.result if attempt_obj is not None else None
                ),
                error_code=error_code,
                phase=(
                    attempt_obj.phase
                    if attempt_obj is not None
                    else phase_hint
                ),
            )
            if trace_obj is not None
            else GenerationObservation(
                wire_state="unavailable",
                wire_bytes_observed=0,
                content_state="unavailable",
                error_code=error_code,
                phase=phase_hint,
            )
        )
        return PlannerOutcome(
            case_id=generation_input.case_id,
            prompt_sha256=prompt_sha,
            context_sha256=context_sha,
            input_sha256=input_sha,
            config_snapshot=config_snapshot,
            observation=observation,
            raw_observation=(
                attempt_obj.raw_observation if attempt_obj is not None else None
            ),
            **fields,
        )

    try:
        attempt = adapter.generate_with_trace(request)
        # Fixed-schema reconstruction (R2-03): the returned object must
        # reconstruct as the exact LocalHttpAttempt contract, with its nested
        # result/trace validated too; a substituted model can no longer
        # select its own schema, and every later field access is typed.  The
        # named raw observation survives this exact reconstruction boundary.
        attempt = LocalHttpAttempt.model_validate(
            attempt.model_dump(mode="python", warnings=False)
        )
    except LocalHttpTransportError as exc:
        # Pre-send refusal: truthful code/phase instead of ATTEMPT_INVALID;
        # nothing was transmitted (no send reaches this branch).
        return finish(
            generation_status="transport_failure",
            candidate=None,
            transport_trace=TransportTrace(
                adapter_kind="local_http",
                raw_state="unavailable",
                error_code=exc.code,
            ),
            error_code=exc.code,
            _phase=exc.phase,
        )
    except Exception:
        return finish(
            generation_status="transport_failure",
            candidate=None,
            transport_trace=TransportTrace(
                adapter_kind="local_http",
                raw_state="unavailable",
                error_code="ATTEMPT_INVALID",
            ),
            error_code="ATTEMPT_INVALID",
        )

    trace = _trace_from_attempt(attempt)

    if not attempt.ok:
        error_code = attempt.error_code or "TRANSPORT_FAILED"
        phase = attempt.phase or "unknown"
        parse_phases = {"body_parse", "content_parse"}
        status = "parse_failure" if phase in parse_phases else "transport_failure"
        return finish(
            _attempt=attempt,
            generation_status=status,
            candidate=None,
            transport_trace=trace,
            error_code=error_code,
        )

    content = attempt.result.content if attempt.result is not None else None
    if not isinstance(content, dict):
        return finish(
            _attempt=attempt,
            generation_status="parse_failure",
            candidate=None,
            transport_trace=trace,
            error_code="CONTENT_NOT_OBJECT",
        )

    snapshot = _safe_boundary_snapshot(content, "CANDIDATE_NOT_JSON_SAFE")
    canonical = snapshot_sha256(snapshot)
    if _canonical_size(snapshot) > config.max_candidate_bytes:
        return finish(
            _attempt=attempt,
            generation_status="parse_failure",
            candidate=None,
            transport_trace=trace,
            error_code="CANDIDATE_OVERSIZE",
        )
    nodes = snapshot.get("nodes")
    if nodes is not None and (type(nodes) is not list or len(nodes) > config.max_nodes):
        return finish(
            _attempt=attempt,
            generation_status="parse_failure",
            candidate=None,
            transport_trace=trace,
            error_code="CANDIDATE_SHAPE_INVALID",
        )

    disposition = snapshot.get("disposition")
    return finish(
        _attempt=attempt,
        generation_status="model_response",
        disposition=disposition if disposition in ("generate", "clarify", "reject") else None,
        candidate=snapshot,
        candidate_canonical_sha256=canonical,
        transport_trace=trace,
        error_code=None,
    )


def _canonical_size(snapshot: dict[str, Any]) -> int:
    from analytics_agent.catalog.canonical import canonical_json_bytes

    try:
        return len(canonical_json_bytes(snapshot))
    except (CanonicalizationError, TypeError, ValueError):
        raise PlanInputError("CANDIDATE_NOT_JSON_SAFE") from None


def parse_candidate_text(text: str) -> dict[str, Any]:
    """Strictly parse model text content into a candidate dict or raise."""

    parsed = loads_strict(text)
    if not isinstance(parsed, dict):
        raise ValueError("candidate content is not a JSON object")
    return parsed


__all__ = [
    "PlanInputError",
    "STRUCTURED_OUTPUT_CLAIM",
    "build_prompt",
    "generate_plan",
    "parse_candidate_text",
    "prompt_sha256",
]