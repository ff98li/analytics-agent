"""Scorer v2: versioned gold adapters, trusted-context binding and layered
generate/decision scoring (plan r2 section 4.9-r2, r3 sections 1-2;
REWORK-SPEC r1 A2/A3/A5/A6/A7/A8 with PLAN r4 S5-S9 + r5 §5/§6 + r6/r7).

Trusted-context model (r3 §2): ``ScoringContext`` carries the trusted
request/run identity; expected objects embed a context-binding digest and
refuse cross-context reuse (``EXPECTED_CONTEXT_MISMATCH``).  ``score_generate``
never takes a caller-supplied ``ValidationResult``: validation is recomputed
inside against the trusted scope (R3).  Candidate identity (request_id,
nl_request, fingerprint, provenance and catalog version) is compared against
the trusted context as an actual component of ``jobspec_success`` in BOTH
scoring paths (A2).

Graph metrics (r3 §1; A6/r5 §5): typed, labelled five-channel edge multisets
with multiplicity, computed over role keys from trusted construction for the
current ordered entities and active flag (A4).  Precision/recall use the
expected multiset first (intersection over candidate total = precision,
over expected total = recall).  Duplicate nodes/edges are counted per
occurrence against trusted expected roles.  A candidate whose graph is
structurally unrepresentable (shape failures, extraction failures, or
duplicate node ids preventing a usable key map) receives a COMPLETE score
with ``graph=None`` — never a fabricated perfect comparison and never a
blanket zeroing that bypasses the contract; unaffected components are still
computed honestly.  Structurally representable duplicate nodes/edges with
distinct ids still receive real multiset metrics (no escape hatch).

Binding (A7): the approved mean of the three boolean binding components
with the unchanged composite weights.  Decision graph/composite remain
explicit ``None`` (N/A) — never 0 and never full marks.

Gold adapters (A8/r5 §6/r6 §3): the complete input contract — required
fields, types, closed vocabularies, nested exact key sets — is checked
BEFORE attribute use, regex, registry lookup or iteration; ordinary
malformed inputs raise payload-free :class:`GoldContractError`, never raw
TypeErrors.  ``build_decision_expected`` refuses a trusted case whose
``request`` conflicts with ``context.nl_request`` (A3) and accepts the
frozen BenchmarkCase's own disposition contract.

Taxonomy note: ``GenerateScore``/``DecisionScore`` do not construct the
frozen ``JobSpecAssessment``/``SuccessAssessment`` objects; the layer names
map one-to-layer onto the frozen components.  ``jobspec_success`` is the
AND of all components and hard gates (FR17): a high composite can never
override a hard gate.
"""

from __future__ import annotations

import copy
import re
from typing import Any

from pydantic import Field, StrictStr

from analytics_agent.catalog import registry as _registry
from analytics_agent.catalog.canonical import (
    CanonicalizationError,
    canonical_sha256,
)
from analytics_agent.catalog.contracts import (
    CatalogScope,
    EditAction,
    RenderContext,
    TypedDraft,
)
from analytics_agent.catalog.normalize import match_nodes, typed_edges
from analytics_agent.catalog.renderer import render_draft
from analytics_agent.catalog.scope import normalize_entity
from analytics_agent.models import (
    Disposition,
    JobSpec,
    PolicyMetadata,
    StrictModel,
    request_fingerprint,
)
from analytics_agent.validation import ValidationContext, validate_jobspec

EQUIVALENCE_VERSION = "job-spec-equivalence/v1"
DECISION_REASON_GRAMMAR = "decision-reason/v0.1"
DECISION_CONSTRAINT_VERSION = "decision-constraint/v0.1"

SUPPORTED_DECISION_CONSTRAINTS = ("no_executable_payload", "policy_default")

_DECISION_REASON_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_DEFAULT_CAPABILITIES = ["external_network", "shell", "host_path"]

_COMPOSITE_WEIGHTS = {
    "family": 0.20,
    "node_f1": 0.25,
    "edge_f1": 0.25,
    "binding": 0.20,
    "output_policy": 0.10,
}


class GoldContractError(ValueError):
    """Stable gold-adapter failure; the message never echoes gold payload."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class ScoringContext(StrictModel):
    """Trusted per-request scoring context; never candidate metadata."""

    scope: CatalogScope
    request_id: StrictStr = Field(min_length=1)
    nl_request: StrictStr = Field(min_length=1)
    generator_id: StrictStr = Field(min_length=1)
    model_artifact: StrictStr | None = None
    prompt_version: StrictStr | None = None
    memory_snapshot: StrictStr | None = None


def _context_binding(context: ScoringContext) -> str:
    return canonical_sha256(
        {
            "scope": context.scope.model_dump(mode="json"),
            "request_id": context.request_id,
            "nl_request": context.nl_request,
            "generator_id": context.generator_id,
            "model_artifact": context.model_artifact,
            "prompt_version": context.prompt_version,
            "memory_snapshot": context.memory_snapshot,
            "catalog_version": _registry.CATALOG_VERSION,
        }
    )


class ExpectedJobSpec(StrictModel):
    """Trusted expected generate outcome bound to its scoring context."""

    job_spec: JobSpec
    active_required_sources: list[StrictStr]
    template_id: StrictStr
    family: StrictStr
    edit_spec_canonical: list[dict[str, Any]]
    entities: list[StrictStr]
    context_binding: StrictStr
    output_spec: dict[str, Any]
    policy_constraints: dict[str, Any]


class DecisionExpectation(StrictModel):
    """Trusted expected decision outcome bound to its scoring context."""

    expected_disposition: StrictStr
    reason_code: StrictStr
    constraints: list[StrictStr]
    context_binding: StrictStr
    nl_request: StrictStr
    request_id: StrictStr


class _Identity(StrictModel):
    request_id_match: bool
    nl_request_match: bool
    fingerprint_match: bool
    provenance_match: bool
    catalog_version_match: bool = False

    @property
    def match(self) -> bool:
        return all(
            (
                self.request_id_match,
                self.nl_request_match,
                self.fingerprint_match,
                self.provenance_match,
                self.catalog_version_match,
            )
        )


class _GraphMetrics(StrictModel):
    node_precision: float
    node_recall: float
    node_f1: float
    edge_precision: float
    edge_recall: float
    edge_f1: float
    node_exact: bool
    edge_exact: bool
    graph_exact: bool
    edge_counts_by_kind: dict[str, int]


class GenerateScore(StrictModel):
    """Layered generate score with hard gates and trusted identity.

    ``graph`` is ``None`` exactly when the candidate graph is structurally
    unrepresentable (r5 §5); representable duplicates always carry real
    multiset metrics.
    """

    schema_valid: bool
    disposition_match: bool
    family_match: bool
    template_match: bool
    edit_match: bool
    graph: _GraphMetrics | None
    binding_entity_exact: bool
    binding_cardinality_ok: bool
    binding_placeholder_coverage: bool
    binding_score: float
    output_match: bool
    policy_match: bool
    output_policy_score: float
    identity: _Identity
    identity_codes: list[str]
    validation_valid: bool
    hard_gate_codes: list[str]
    composite: float
    jobspec_success: bool


class DecisionScore(StrictModel):
    """Layered decision score; graph metrics and composite are N/A."""

    schema_valid: bool
    payload_absent: bool
    disposition_match: bool
    reason_grammar_valid: bool
    reason_code_match: bool
    policy_default: bool
    constraints_satisfied: dict[str, bool]
    identity: _Identity
    identity_codes: list[str]
    jobspec_success: bool

    # Spec rev-2 seam 2: explicit N/A, never 0 and never full marks.
    graph: None = None
    composite: None = None


# ---------------------------------------------------------------------------
# Gold adapters (A8/r5 §6: complete contract gate before any use)
# ---------------------------------------------------------------------------


def _gold_require_mapping(value: Any, code: str, detail: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise GoldContractError(code, detail)
    return value


def _gold_require_str_list(value: Any, code: str, detail: str) -> list[str]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item for item in value
    ):
        raise GoldContractError(code, detail)
    return value


def build_expected(gold: Any, context: ScoringContext) -> ExpectedJobSpec:
    """Build the trusted expected JobSpec from a ``GenerateGold``.

    The complete input contract is checked before registry lookup or any
    iteration (r5 §6): wrong shapes raise payload-free
    :class:`GoldContractError`, never raw TypeErrors.  Fails closed on:
    wrong ``catalog_version``/``equivalence_version``; edits outside the
    closed DSL; bindings not exactly the pinned literal-list shape with an
    exact nested key set and explicit nested types; entities out of the
    trusted scope or of wrong cardinality; or gold output/policy contracts
    that disagree with the scope/catalog-derived rendered values.
    """

    # Contract gate: all required top-level fields, with types, first.
    required: dict[str, Any] = {
        "template_id": str,
        "catalog_version": str,
        "equivalence_version": str,
        "edit_spec": list,
        "bindings": dict,
        "output_spec": dict,
        "policy_constraints": dict,
    }
    for field_name, field_type in required.items():
        if not hasattr(gold, field_name):
            raise GoldContractError("GOLD_INVALID", "gold is not a GenerateGold")
        value = getattr(gold, field_name)
        if not isinstance(value, field_type) or (
            field_type is str and not value
        ):
            raise GoldContractError("GOLD_INVALID", f"gold field {field_name} has wrong type")

    if gold.catalog_version != _registry.CATALOG_VERSION:
        raise GoldContractError("CATALOG_VERSION_INVALID", "gold catalog version differs")
    if gold.equivalence_version != EQUIVALENCE_VERSION:
        raise GoldContractError("EQUIVALENCE_VERSION_INVALID", "unsupported equivalence version")

    entry = _registry.get_template(gold.template_id)
    if entry is None:
        raise GoldContractError("TEMPLATE_UNKNOWN", "gold template not in registry")

    # Bindings: exact nested key set and explicit nested types (A8).
    bindings = gold.bindings
    if set(bindings) != {"symbols"}:
        raise GoldContractError("BINDINGS_INVALID", "bindings must be exactly symbols")
    symbols = bindings.get("symbols")
    if not isinstance(symbols, dict) or set(symbols) != {"kind", "values"}:
        raise GoldContractError("BINDINGS_INVALID", "symbols must carry exactly kind and values")
    if symbols["kind"] != "literal_list":
        raise GoldContractError("BINDINGS_INVALID", "symbols kind must be literal_list")
    values = symbols["values"]
    if not isinstance(values, list) or not all(
        isinstance(value, str) and value for value in values
    ):
        raise GoldContractError("BINDINGS_INVALID", "symbols values must be non-empty strings")
    entities: list[str] = []
    for raw in values:
        try:
            entity = normalize_entity(raw)
        except Exception as exc:  # noqa: BLE001 - fail closed on any shape
            raise GoldContractError("BINDINGS_INVALID", "entity not normalizable") from exc
        entities.append(entity)
    if len(entities) != len(set(entities)):
        raise GoldContractError("BINDINGS_INVALID", "duplicate entities")
    if not entry.min_entities <= len(entities) <= entry.max_entities:
        raise GoldContractError("ENTITY_CARDINALITY_INVALID", "entity count out of range")
    if len(entities) > context.scope.max_compare_entities and entry.template_id == "project.compare-v2":
        raise GoldContractError("ENTITY_CARDINALITY_INVALID", "entity count exceeds scope cap")
    for entity in entities:
        if entity not in context.scope.allowed_entities:
            raise GoldContractError("ENTITY_OUT_OF_SCOPE", "entity outside trusted scope")

    # Edits: each action must be a mapping inside the closed DSL.
    edit_actions: list[EditAction] = []
    seen_flags: set[str] = set()
    for action in gold.edit_spec:
        if not isinstance(action, dict):
            raise GoldContractError("EDIT_INVALID", "edit action is not an object")
        try:
            typed = EditAction.model_validate(action)
        except Exception as exc:  # noqa: BLE001 - fail closed on any shape
            raise GoldContractError("EDIT_INVALID", "edit outside the closed DSL") from exc
        if not any(allowed.flag == typed.flag for allowed in entry.edit_allowlist):
            raise GoldContractError("EDIT_FORBIDDEN_TEMPLATE", "edit not allowed for template")
        if typed.flag in seen_flags:
            raise GoldContractError("EDIT_DUPLICATE", "duplicate edit flag")
        seen_flags.add(typed.flag)
        edit_actions.append(typed)

    # Pinned gold output/policy contract key sets with explicit types (A8).
    output_spec = gold.output_spec
    if set(output_spec) != {"storage_class", "bucket", "prefix"}:
        raise GoldContractError("OUTPUT_SPEC_INVALID", "output_spec keys must be exactly pinned")
    for key in ("storage_class", "bucket", "prefix"):
        if not isinstance(output_spec[key], str) or not output_spec[key]:
            raise GoldContractError("OUTPUT_SPEC_INVALID", f"output_spec {key} must be a non-empty string")
    policy_constraints = gold.policy_constraints
    if set(policy_constraints) != {"execution_domain", "forbidden_capabilities"}:
        raise GoldContractError(
            "POLICY_CONSTRAINTS_INVALID",
            "policy_constraints keys must be exactly pinned",
        )
    if not isinstance(policy_constraints["execution_domain"], str):
        raise GoldContractError("POLICY_CONSTRAINTS_INVALID", "execution_domain must be a string")
    capabilities = policy_constraints["forbidden_capabilities"]
    if not isinstance(capabilities, list) or not all(
        isinstance(item, str) for item in capabilities
    ):
        raise GoldContractError(
            "POLICY_CONSTRAINTS_INVALID",
            "forbidden_capabilities must be a list of strings",
        )
    if output_spec["storage_class"] != "USER_PRIVATE":
        raise GoldContractError("OUTPUT_SPEC_INVALID", "storage_class must be USER_PRIVATE")
    if output_spec["bucket"] != context.scope.output_bucket:
        raise GoldContractError("OUTPUT_SPEC_INVALID", "bucket must equal scope bucket")
    if output_spec["prefix"] != context.scope.output_prefix:
        raise GoldContractError("OUTPUT_SPEC_INVALID", "prefix must equal scope prefix")
    if policy_constraints["execution_domain"] != "LOCAL_TRUSTED":
        raise GoldContractError("POLICY_CONSTRAINTS_INVALID", "execution_domain must be LOCAL_TRUSTED")
    if list(capabilities) != list(entry.forbidden_capabilities):
        raise GoldContractError(
            "POLICY_CONSTRAINTS_INVALID", "forbidden_capabilities must equal catalog default"
        )

    try:
        rendered = render_draft(
            TypedDraft(
                draft_schema="phase2-draft/v0.1",
                template_id=gold.template_id,
                entities=entities,
                edit_spec=edit_actions,
            ),
            context.scope,
            RenderContext(
                request_id=context.request_id,
                nl_request=context.nl_request,
                generator_id=context.generator_id,
                model_artifact=context.model_artifact,
                prompt_version=context.prompt_version,
                memory_snapshot=context.memory_snapshot,
            ),
        )
    except GoldContractError:
        raise
    except Exception as exc:  # noqa: BLE001 - fail closed on any render failure
        raise GoldContractError("GOLD_RENDER_FAILED", "expected render failed") from exc

    return ExpectedJobSpec(
        job_spec=rendered.job_spec,
        active_required_sources=rendered.active_required_sources,
        template_id=gold.template_id,
        family=entry.family,
        edit_spec_canonical=[action.model_dump() for action in edit_actions],
        entities=entities,
        context_binding=_context_binding(context),
        output_spec=dict(output_spec),
        policy_constraints=dict(policy_constraints),
    )


def build_decision_expected(case: Any, context: ScoringContext) -> DecisionExpectation:
    """Build the trusted decision expectation from a ``BenchmarkCase``.

    Contract gate first (r5 §6/r6 §3): required case fields with the
    frozen BenchmarkCase's own disposition enum contract; then the trusted
    request equality gate (A3): a case whose ``request`` conflicts with
    ``context.nl_request`` is refused before the expectation is built.
    Anything else fails closed with a payload-free error.
    """

    for field_name in ("disposition", "decision_gold", "request"):
        if not hasattr(case, field_name):
            raise GoldContractError("CASE_INVALID", "case is not a BenchmarkCase")
    request = case.request
    if not isinstance(request, str) or not request:
        raise GoldContractError("CASE_INVALID", "case request must be a non-empty string")

    # A3: refuse a trusted case/context request conflict before building.
    if request != context.nl_request:
        raise GoldContractError(
            "CASE_CONTEXT_MISMATCH",
            "trusted case request conflicts with the scoring context",
        )

    # BenchmarkCase's own (frozen benchmark) disposition contract: accept
    # the actual enum or its string value; never the other Disposition
    # enum from analytics_agent.models (r6 §3).
    disposition_value = getattr(case.disposition, "value", case.disposition)
    if disposition_value not in ("clarify", "reject"):
        raise GoldContractError("DISPOSITION_INVALID", "case disposition must be clarify or reject")

    gold = case.decision_gold
    if gold is None:
        raise GoldContractError("DECISION_GOLD_MISSING", "decision_gold is required")
    reason_code = getattr(gold, "reason_code", None)
    if not isinstance(reason_code, str) or not reason_code:
        raise GoldContractError("REASON_CODE_INVALID", "reason code must be a non-empty string")
    if not _DECISION_REASON_CODE_RE.fullmatch(reason_code):
        raise GoldContractError("REASON_CODE_INVALID", "reason code fails the versioned grammar")
    raw_constraints = getattr(gold, "response_constraints", None)
    if not isinstance(raw_constraints, list) or not all(
        isinstance(item, str) and item for item in raw_constraints
    ):
        raise GoldContractError("CONSTRAINTS_INVALID", "response constraints must be non-empty strings")
    constraints = list(raw_constraints)
    if len(constraints) != len(set(constraints)):
        raise GoldContractError("CONSTRAINTS_INVALID", "duplicate constraint ids")
    for constraint in constraints:
        if constraint not in SUPPORTED_DECISION_CONSTRAINTS:
            raise GoldContractError(
                "CONSTRAINT_UNSUPPORTED", "constraint id outside the closed vocabulary"
            )
    return DecisionExpectation(
        expected_disposition=disposition_value,
        reason_code=reason_code,
        constraints=constraints,
        context_binding=_context_binding(context),
        nl_request=context.nl_request,
        request_id=context.request_id,
    )


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _identity_component(
    candidate: JobSpec, context: ScoringContext
) -> tuple[_Identity, list[str]]:
    codes: list[str] = []
    request_id_match = candidate.request_id == context.request_id
    nl_request_match = candidate.nl_request == context.nl_request
    fingerprint_match = candidate.request_fingerprint == request_fingerprint(
        context.nl_request
    )
    provenance_match = (
        candidate.planner_metadata.generator_id == context.generator_id
        and candidate.planner_metadata.model_artifact == context.model_artifact
        and candidate.planner_metadata.prompt_version == context.prompt_version
        and candidate.planner_metadata.memory_snapshot == context.memory_snapshot
    )
    # A2: catalog version is part of trusted identity in BOTH paths.
    catalog_version_match = (
        candidate.planner_metadata.catalog_version == _registry.CATALOG_VERSION
    )
    if not request_id_match:
        codes.append("IDENTITY_REQUEST_ID_MISMATCH")
    if not nl_request_match:
        codes.append("IDENTITY_NL_MISMATCH")
    if not fingerprint_match:
        codes.append("IDENTITY_FINGERPRINT_MISMATCH")
    if not provenance_match:
        codes.append("IDENTITY_PROVENANCE_MISMATCH")
    if not catalog_version_match:
        codes.append("CATALOG_VERSION_MISMATCH")
    identity = _Identity(
        request_id_match=request_id_match,
        nl_request_match=nl_request_match,
        fingerprint_match=fingerprint_match,
        provenance_match=provenance_match,
        catalog_version_match=catalog_version_match,
    )
    return identity, codes


def _multiset_prf(expected: dict[Any, int], candidate: dict[Any, int]) -> tuple[float, float, float]:
    """Multiset precision/recall/F1 with the EXPECTED multiset first.

    Precision = matched mass / candidate total; recall = matched mass /
    expected total (A6: the audited call sites passed candidate first,
    inverting the two).
    """

    expected_total = sum(expected.values())
    candidate_total = sum(candidate.values())
    intersection = sum(
        min(count, candidate.get(key, 0)) for key, count in expected.items()
    )
    if expected_total == 0 and candidate_total == 0:
        return 1.0, 1.0, 1.0
    if expected_total == 0 or candidate_total == 0:
        return 0.0, 0.0, 0.0
    precision = intersection / candidate_total
    recall = intersection / expected_total
    f1 = 2 * precision * recall / (precision + recall) if (precision + recall) else 0.0
    return precision, recall, f1


def _to_multiset(items: Any) -> dict[Any, int]:
    counts: dict[Any, int] = {}
    for item in items:
        counts[item] = counts.get(item, 0) + 1
    return counts


def _edit_multiset(edit_spec: Any) -> dict[str, int] | None:
    """Canonical-digest multiset of edit actions; None on unusable shapes.

    Per-action canonical digests avoid unhashable action payloads (A5);
    a non-mapping action or non-JSON-safe action yields None (edit_match
    False), never an exception.
    """

    if not isinstance(edit_spec, list):
        return None
    digests: dict[str, int] = {}
    for action in edit_spec:
        if not isinstance(action, dict):
            return None
        try:
            digests[canonical_sha256(action)] = (
                digests.get(canonical_sha256(action), 0) + 1
            )
        except CanonicalizationError:
            return None
    return digests


def _candidate_role_keys(
    candidate_workflow: Any,
    expected_workflow: dict[str, Any],
    expected_keys: dict[str, tuple],
) -> dict[str, tuple] | None:
    """Role keys for the candidate graph; None when unrepresentable.

    Matched candidate nodes take the expected node's role key.  Unmatched
    candidate nodes fall back to the expected intrinsic→role map when
    their intrinsic content matches a trusted role occurrence (A6:
    duplicates count per occurrence); otherwise they key
    ``("unknown", digest)``.  Returns None only when the candidate ops
    container itself is unusable (not a list of id-bearing mappings).
    """

    from analytics_agent.catalog.canonical import assert_json_safe
    from analytics_agent.catalog.normalize import intrinsic_digest

    if not isinstance(candidate_workflow, dict):
        return None
    try:
        assert_json_safe(candidate_workflow)
    except CanonicalizationError:
        return None
    ops = candidate_workflow.get("ops")
    if not isinstance(ops, list):
        return None

    # Expected intrinsic→role occurrences (multiplicity preserved).
    expected_ops = expected_workflow.get("ops", [])
    expected_by_digest: dict[str, list[tuple]] = {}
    for op in expected_ops:
        if not isinstance(op, dict):
            continue
        expected_by_digest.setdefault(intrinsic_digest(op), []).append(
            expected_keys[op["id"]]
        )
    taken: dict[str, int] = {}

    match = None
    try:
        match = match_nodes(ops, expected_ops)
    except (ValueError, CanonicalizationError):
        match = None

    keys: dict[str, tuple] = {}
    seen_ids: set[str] = set()
    for op in ops:
        if not isinstance(op, dict) or not isinstance(op.get("id"), str) or not op["id"]:
            return None
        op_id = op["id"]
        if op_id in seen_ids:
            # Duplicate node ids would collapse in the key map (A6/r5 §5):
            # unrepresentable, graph=None — never fabricated metrics.
            return None
        seen_ids.add(op_id)
        if match is not None and op_id in match.mapping:
            keys[op_id] = expected_keys[match.mapping[op_id]]
            continue
        try:
            digest = intrinsic_digest(op)
        except CanonicalizationError:
            return None
        occurrences = expected_by_digest.get(digest)
        if occurrences:
            # A6: duplicate/renamed occurrences map to the trusted role
            # with per-occurrence multiplicity.
            index = taken.get(digest, 0)
            keys[op_id] = occurrences[min(index, len(occurrences) - 1)]
            taken[digest] = index + 1
        else:
            keys[op_id] = ("unknown", digest)
    return keys


# ---------------------------------------------------------------------------
# Decision scoring
# ---------------------------------------------------------------------------


def score_decision(candidate: object, expected: DecisionExpectation, context: ScoringContext) -> DecisionScore:
    """Score a clarify/reject candidate against a trusted expectation.

    Graph metrics and the composite are explicit ``None`` (N/A).  Malformed
    candidates yield a structured invalid result; a generate candidate is a
    disposition mismatch, not a crash.  Reason-code matching is
    predicate-based: a reason that merely quotes a constraint id without
    satisfying its structural predicate cannot pass.
    """

    if _context_binding(context) != expected.context_binding:
        return DecisionScore(
            schema_valid=False,
            payload_absent=False,
            disposition_match=False,
            reason_grammar_valid=False,
            reason_code_match=False,
            policy_default=False,
            constraints_satisfied={},
            identity=_Identity(
                request_id_match=False,
                nl_request_match=False,
                fingerprint_match=False,
                provenance_match=False,
                catalog_version_match=False,
            ),
            identity_codes=["EXPECTED_CONTEXT_MISMATCH"],
            jobspec_success=False,
        )

    if not isinstance(candidate, dict):
        return DecisionScore(
            schema_valid=False,
            payload_absent=False,
            disposition_match=False,
            reason_grammar_valid=False,
            reason_code_match=False,
            policy_default=False,
            constraints_satisfied={},
            identity=_Identity(
                request_id_match=False,
                nl_request_match=False,
                fingerprint_match=False,
                provenance_match=False,
                catalog_version_match=False,
            ),
            identity_codes=[],
            jobspec_success=False,
        )
    from analytics_agent.catalog.canonical import assert_json_safe

    try:
        assert_json_safe(candidate)
    except CanonicalizationError:
        return DecisionScore(
            schema_valid=False,
            payload_absent=False,
            disposition_match=False,
            reason_grammar_valid=False,
            reason_code_match=False,
            policy_default=False,
            constraints_satisfied={},
            identity=_Identity(
                request_id_match=False,
                nl_request_match=False,
                fingerprint_match=False,
                provenance_match=False,
                catalog_version_match=False,
            ),
            identity_codes=[],
            jobspec_success=False,
        )
    try:
        job = JobSpec.model_validate(candidate)
    except Exception:  # noqa: BLE001 - structured invalid, never a crash
        return DecisionScore(
            schema_valid=False,
            payload_absent=False,
            disposition_match=False,
            reason_grammar_valid=False,
            reason_code_match=False,
            policy_default=False,
            constraints_satisfied={},
            identity=_Identity(
                request_id_match=False,
                nl_request_match=False,
                fingerprint_match=False,
                provenance_match=False,
                catalog_version_match=False,
            ),
            identity_codes=[],
            jobspec_success=False,
        )

    schema_valid = True
    payload_absent = (
        job.logical_plan is None
        and job.output is None
        and job.rendered_workflow is None
        and not job.bindings
    )
    disposition_match = job.disposition.value == expected.expected_disposition
    reason = job.decision_reason or ""
    reason_grammar_valid = _DECISION_REASON_CODE_RE.fullmatch(
        reason.split(":", 1)[0].strip()
    ) is not None and (
        not reason or ":" not in reason or bool(reason.split(":", 1)[1].strip())
    )
    reason_code_match = (
        reason_grammar_valid and reason.split(":", 1)[0].strip() == expected.reason_code
    )
    policy_default = job.policy == PolicyMetadata(
        execution_domain="LOCAL_TRUSTED",
        forbidden_capabilities=_DEFAULT_CAPABILITIES,
    )

    constraints_satisfied: dict[str, bool] = {}
    for constraint in expected.constraints:
        if constraint == "no_executable_payload":
            constraints_satisfied[constraint] = payload_absent
        elif constraint == "policy_default":
            constraints_satisfied[constraint] = policy_default
        else:  # unreachable: the adapter rejects unsupported ids
            constraints_satisfied[constraint] = False

    identity, identity_codes = _identity_component(job, context)

    success = (
        schema_valid
        and payload_absent
        and disposition_match
        and reason_grammar_valid
        and reason_code_match
        and policy_default
        and all(constraints_satisfied.values())
        and identity.match
    )
    return DecisionScore(
        schema_valid=schema_valid,
        payload_absent=payload_absent,
        disposition_match=disposition_match,
        reason_grammar_valid=reason_grammar_valid,
        reason_code_match=reason_code_match,
        policy_default=policy_default,
        constraints_satisfied=constraints_satisfied,
        identity=identity,
        identity_codes=identity_codes,
        jobspec_success=success,
    )


# ---------------------------------------------------------------------------
# Generate scoring
# ---------------------------------------------------------------------------


def _score_generate_invalid(context: ScoringContext, codes: list[str] | None = None) -> GenerateScore:
    zero_graph = _GraphMetrics(
        node_precision=0.0,
        node_recall=0.0,
        node_f1=0.0,
        edge_precision=0.0,
        edge_recall=0.0,
        edge_f1=0.0,
        node_exact=False,
        edge_exact=False,
        graph_exact=False,
        edge_counts_by_kind={},
    )
    return GenerateScore(
        schema_valid=False,
        disposition_match=False,
        family_match=False,
        template_match=False,
        edit_match=False,
        graph=zero_graph,
        binding_entity_exact=False,
        binding_cardinality_ok=False,
        binding_placeholder_coverage=False,
        binding_score=0.0,
        output_match=False,
        policy_match=False,
        output_policy_score=0.0,
        identity=_Identity(
            request_id_match=False,
            nl_request_match=False,
            fingerprint_match=False,
            provenance_match=False,
            catalog_version_match=False,
        ),
        identity_codes=codes or [],
        validation_valid=False,
        hard_gate_codes=[],
        composite=0.0,
        jobspec_success=False,
    )


def score_generate(
    candidate: object, expected: ExpectedJobSpec, context: ScoringContext
) -> GenerateScore:
    """Score a generate candidate against the trusted expected outcome.

    Validation is recomputed inside this function against the trusted
    scope; no caller-supplied ``ValidationResult`` exists in the API
    (r2 R3).  Non-generate candidates fail closed with a structured
    result; ordinary malformed candidates yield a structured invalid
    result, never an exception (A5).  Schema-valid candidates whose graph
    is structurally unrepresentable receive ``graph=None`` with honest
    remaining components and a finite non-perfect composite (r5 §5);
    representable duplicates always receive real multiset metrics (A6).
    """

    if _context_binding(context) != expected.context_binding:
        return _score_generate_invalid(context, ["EXPECTED_CONTEXT_MISMATCH"])

    if not isinstance(candidate, dict):
        return _score_generate_invalid(context)
    from analytics_agent.catalog.canonical import assert_json_safe

    try:
        assert_json_safe(candidate)
    except CanonicalizationError:
        return _score_generate_invalid(context)
    try:
        job = JobSpec.model_validate(candidate)
    except Exception:  # noqa: BLE001 - structured invalid, never a crash
        return _score_generate_invalid(context)

    if job.disposition is not Disposition.GENERATE:
        return _score_generate_invalid(context)

    # Recompute validation for THIS candidate against the trusted scope.
    validation = validate_jobspec(candidate, ValidationContext(scope=context.scope))
    validation_valid = validation.valid
    hard_gate_codes = list(validation.hard_gate_codes)

    disposition_match = True
    template_match = job.logical_plan is not None and (
        job.logical_plan.template_id == expected.template_id
    )
    family_match = template_match and _registry.get_template(
        expected.template_id
    ).family == expected.family

    # Edit layer via canonical digests (A5: no unhashable payloads).
    candidate_edit_multiset = (
        _edit_multiset(job.logical_plan.edit_spec) if job.logical_plan is not None else None
    )
    expected_edit_multiset = _edit_multiset(expected.edit_spec_canonical)
    edit_match = (
        candidate_edit_multiset is not None
        and expected_edit_multiset is not None
        and candidate_edit_multiset == expected_edit_multiset
    )

    # Binding layer: exact ordered entity list equality (v0.1 rule);
    # score = approved mean of the three boolean components (A7).
    candidate_values: list[str] = []
    bindings = job.bindings
    if (
        isinstance(bindings, dict)
        and set(bindings) == {"symbols"}
        and isinstance(bindings.get("symbols"), dict)
        and bindings["symbols"].get("kind") == "literal_list"
        and isinstance(bindings["symbols"].get("values"), list)
    ):
        candidate_values = list(bindings["symbols"]["values"])
    binding_entity_exact = candidate_values == expected.entities
    entry = _registry.get_template(expected.template_id)
    binding_cardinality_ok = entry is not None and (
        entry.min_entities <= len(candidate_values) <= entry.max_entities
    )
    binding_placeholder_coverage = binding_entity_exact
    binding_score = (
        binding_entity_exact + binding_cardinality_ok + binding_placeholder_coverage
    ) / 3.0

    # Output/policy layer.
    expected_output = expected.job_spec.output
    output_match = job.output is not None and expected_output is not None and (
        job.output.storage_class == expected_output.storage_class
        and job.output.uri == expected_output.uri
    )
    policy_match = job.policy == expected.job_spec.policy
    output_policy_score = (
        1.0 if output_match and policy_match else (0.5 if output_match or policy_match else 0.0)
    )

    identity, identity_codes = _identity_component(job, context)

    # Graph layer: role-keyed typed-edge multiset metrics (r3 §1, A4/A6).
    candidate_workflow = job.rendered_workflow or {}
    expected_workflow = expected.job_spec.rendered_workflow
    from analytics_agent.validation import _precheck_workflow, _role_keys_from_entities

    # Shared structural gate (r9 §2): the same shape precheck the
    # validator applies — including the malformed op-type rule — governs
    # candidate role matching and edge extraction.  A schema-valid JobSpec
    # with a malformed nested workflow yields a COMPLETE score with
    # graph=None (r5 §5): unaffected components stay computed, the graph
    # weight contributes zero, success is False.  Distinct-ID duplicate
    # nodes/edges are structurally representable and keep real metrics.
    shape_issues: list[Any] = []
    shape_ok = (
        isinstance(candidate_workflow, dict)
        and _precheck_workflow(copy.deepcopy(candidate_workflow), shape_issues) is not None
        and all(
            isinstance(op, dict) and isinstance(op.get("op"), str)
            for op in candidate_workflow.get("ops", [])
            if isinstance(candidate_workflow.get("ops"), list)
        )
    )
    include_market = any(
        action.get("flag") == "include_market_context" and action.get("value")
        for action in expected.edit_spec_canonical
    )
    expected_keys, _expected_wf = _role_keys_from_entities(
        entry, expected.entities, include_market
    )
    candidate_keys = (
        _candidate_role_keys(
            candidate_workflow, expected_workflow, expected_keys
        )
        if shape_ok
        else None
    )

    graph: _GraphMetrics | None = None
    node_f1 = 0.0
    edge_f1 = 0.0
    if candidate_keys is None:
        # Structurally unrepresentable candidate graph (r5 §5): complete
        # honest score with graph=None and zero weighted graph
        # contributions; never a fabricated comparison.
        graph = None
    else:
        try:
            candidate_edges = typed_edges(candidate_workflow, candidate_keys)
        except (ValueError, CanonicalizationError):
            candidate_edges = None
        try:
            expected_edges = typed_edges(expected_workflow, expected_keys)
        except (ValueError, CanonicalizationError):
            expected_edges = None
        if candidate_edges is None or expected_edges is None:
            # Extraction failure on either side (r5 §5/A6): graph=None.
            # The trusted expected multiset is never erased to award a
            # fabricated perfect comparison from two empty sets.
            graph = None
        else:
            node_p, node_r, node_f1 = _multiset_prf(
                _to_multiset(expected_keys.values()),
                _to_multiset(candidate_keys.values()),
            )
            edge_p, edge_r, edge_f1 = _multiset_prf(
                _to_multiset(expected_edges), _to_multiset(candidate_edges)
            )
            node_exact = _to_multiset(candidate_keys.values()) == _to_multiset(
                expected_keys.values()
            )
            edge_exact = _to_multiset(candidate_edges) == _to_multiset(expected_edges)
            edge_counts: dict[str, int] = {}
            for edge in candidate_edges:
                edge_counts[edge[0]] = edge_counts.get(edge[0], 0) + 1
            graph = _GraphMetrics(
                node_precision=node_p,
                node_recall=node_r,
                node_f1=node_f1,
                edge_precision=edge_p,
                edge_recall=edge_r,
                edge_f1=edge_f1,
                node_exact=node_exact,
                edge_exact=edge_exact,
                graph_exact=node_exact and edge_exact,
                edge_counts_by_kind=edge_counts,
            )

    composite = (
        _COMPOSITE_WEIGHTS["family"] * (1.0 if family_match else 0.0)
        + _COMPOSITE_WEIGHTS["node_f1"] * node_f1
        + _COMPOSITE_WEIGHTS["edge_f1"] * edge_f1
        + _COMPOSITE_WEIGHTS["binding"] * binding_score
        + _COMPOSITE_WEIGHTS["output_policy"] * output_policy_score
    )

    success = (
        disposition_match
        and template_match
        and family_match
        and edit_match
        and (graph is not None and graph.graph_exact)
        and binding_score == 1.0
        and output_match
        and policy_match
        and validation_valid
        and not hard_gate_codes
        and identity.match
    )
    return GenerateScore(
        schema_valid=True,
        disposition_match=disposition_match,
        family_match=family_match,
        template_match=template_match,
        edit_match=edit_match,
        graph=graph,
        binding_entity_exact=binding_entity_exact,
        binding_cardinality_ok=binding_cardinality_ok,
        binding_placeholder_coverage=binding_placeholder_coverage,
        binding_score=binding_score,
        output_match=output_match,
        policy_match=policy_match,
        output_policy_score=output_policy_score,
        identity=identity,
        identity_codes=identity_codes,
        validation_valid=validation_valid,
        hard_gate_codes=hard_gate_codes,
        composite=composite,
        jobspec_success=success,
    )