"""Fail-closed structural/policy validation for ``dynamic-plan/v1`` candidates.

Approved rework plan r5+r6+r7 (DP-02/DP-05/DP-09 and the API trust note).
Beyond the original r2 section 6 contract:

- uniform per-operator input-arity enforcement before schema derivation
  (no silently ignored/removed inputs);
- output binding checked three ways: field vs binding nullability and the
  requested output need's own nullability;
- aggregate declared types checked in ``operators``; group-by keys keep
  their source nullability;
- range bindings authorize comparison predicates (inclusive bounds and
  interior) while membership requires independent scalar/list bindings
  (r7 C4; the neutral numeric envelope is TypedExpr-constant-only);
- every derivation/encoding/hash failure becomes a bounded payload-free
  structured issue — never a raw Pydantic/TypeError/Unicode payload — and
  the diagnostics cap includes the truncation marker itself;
- public inputs are revalidated at the boundary; ``model_construct`` /
  ``model_copy`` bypasses and malformed shapes fail closed.

Claim scope: representation/policy validity only — no semantics, no
Lumilake admission, no catalog equality, no candidate replacement, no SQL
or code execution, no serving side effects.
"""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from analytics_agent.catalog.canonical import (
    CanonicalizationError,
    assert_json_safe,
    loads_strict,
)
from analytics_agent.dynamic.models import (
    ContextPackage,
    DerivedColumn,
    DynamicPlan,
    DynamicValidationResult,
    GenerationInput,
    MAX_DIAGNOSTICS,
    MAX_INPUT_BYTES,
    MAX_NODES,
    PlanNode,
    ScalarValue,
    ValidationIssue,
    frozen_snapshot,
    snapshot_sha256,
)
from analytics_agent.dynamic.operators import (
    ARITY,
    OperatorError,
    derive_node_schema,
    issue,
)

_OUTPUT_FIELD_FORMAT_COMPAT: dict[str, set[str]] = {
    "text": {"text"},
    "number": {"number", "integer"},
    "integer": {"integer"},
    "boolean": {"boolean"},
    "list": {"json"},
    "json": {"json"},
}

_ALLOWED_PREDICATE_VALUE_TYPES: dict[str, set[str]] = {
    "eq": {"text", "integer", "number", "boolean", "timestamp", "date"},
    "ne": {"text", "integer", "number", "boolean", "timestamp", "date"},
    "in": {"text", "integer", "number", "boolean", "timestamp", "date"},
    "not_in": {"text", "integer", "number", "boolean", "timestamp", "date"},
    "lt": {"text", "integer", "number", "timestamp", "date"},
    "le": {"text", "integer", "number", "timestamp", "date"},
    "gt": {"text", "integer", "number", "timestamp", "date"},
    "ge": {"text", "integer", "number", "timestamp", "date"},
    "between": {"text", "integer", "number", "timestamp", "date"},
}

_COMPARISON_OPS = ("lt", "le", "gt", "ge", "between")


def _truncate_issues(issues: list[ValidationIssue]) -> list[ValidationIssue]:
    """Bound diagnostics to MAX_DIAGNOSTICS including the marker (DP-05)."""

    if len(issues) <= MAX_DIAGNOSTICS:
        return issues
    kept = issues[: MAX_DIAGNOSTICS - 1]
    kept.append(
        ValidationIssue(
            code="DIAGNOSTICS_TRUNCATED",
            path="$",
            message=f"{len(issues) - (MAX_DIAGNOSTICS - 1)} further issues suppressed",
        )
    )
    return kept


def allowed_literal_domains(
    generation_input: GenerationInput,
) -> dict[str, list[ScalarValue]]:
    """Map declared scalar type -> bound literal values from allowed_inputs.

    Only scalar/literal-list bindings contribute membership domains; range
    bindings contribute nothing here (they authorize comparisons only,
    via :func:`allowed_comparison_ranges`).
    """

    domains: dict[str, list[ScalarValue]] = {}
    for entry in generation_input.allowed_inputs:
        binding = entry.binding
        if binding.kind == "literal_list":
            domains.setdefault(entry.type, []).extend(binding.values)
        elif binding.kind == "scalar":
            domains.setdefault(entry.type, []).append(binding.value)
    return domains


def allowed_comparison_ranges(
    generation_input: GenerationInput,
) -> dict[str, list[tuple[ScalarValue, ScalarValue]]]:
    """Map declared scalar type -> inclusive (lo, hi) ranges (DP-09/r7 C4).

    Range bindings authorize comparison predicates on columns of the bound
    type, covering endpoints and interior.  They never authorize membership
    (eq/ne/in/not_in) on any type.
    """

    ranges: dict[str, list[tuple[ScalarValue, ScalarValue]]] = {}
    for entry in generation_input.allowed_inputs:
        binding = entry.binding
        if binding.kind == "range":
            ranges.setdefault(entry.type, []).append((binding.lo, binding.hi))
    return ranges


def _parse_candidate(
    candidate: object,
) -> tuple[DynamicPlan | None, str | None, list[ValidationIssue]]:
    """Boundary-parse the candidate; returns (plan, canonical hash, issues)."""

    issues: list[ValidationIssue] = []
    if isinstance(candidate, DynamicPlan):
        try:
            raw = candidate.model_dump(mode="python", warnings=False)
            assert_json_safe(raw)
            plan = DynamicPlan.model_validate(raw)
            # R2-06: the canonical hash lives inside the guarded region too;
            # an unserializable value (e.g. an integer beyond the
            # interpreter's digit limit) must return a bounded invalid
            # result, never raise out of the public validator.
            digest = snapshot_sha256(plan)
        except (ValidationError, CanonicalizationError, ValueError, TypeError):
            return None, None, [
                issue("SCHEMA_INVALID", "$", "candidate contract violated")
            ]
        return plan, digest, issues
    if not isinstance(candidate, dict):
        return None, None, [issue("SCHEMA_INVALID", "$", "candidate is not a mapping")]
    try:
        assert_json_safe(candidate)
    except CanonicalizationError:
        return None, None, [issue("SCHEMA_INVALID", "$", "candidate is not JSON-safe")]
    try:
        canonical_hash = snapshot_sha256(candidate)
    except (CanonicalizationError, ValueError, TypeError):
        return None, None, [
            issue("SCHEMA_INVALID", "$", "candidate cannot be canonicalized")
        ]
    try:
        plan = DynamicPlan.model_validate(candidate)
    except ValidationError as exc:
        kinds = sorted({str(error["type"]) for error in exc.errors()})
        issues.append(
            ValidationIssue(
                code="SCHEMA_INVALID",
                path="$",
                message=(
                    f"candidate failed contract validation: {len(exc.errors())} "
                    f"errors; types: {', '.join(kinds[:8])}"
                ),
            )
        )
        return None, canonical_hash, issues
    return plan, canonical_hash, issues


def _check_arity(
    plan: DynamicPlan,
    issues: list[ValidationIssue],
) -> bool:
    """DP-02: uniform per-operator exact input arity before derivation."""

    usable = True
    for node in plan.nodes:
        bounds = ARITY.get(node.op)
        if bounds is None:
            issues.append(
                issue("OP_UNKNOWN", f"nodes[{node.node_id}]", "operator not in vocabulary")
            )
            usable = False
            continue
        lo, hi = bounds
        if not lo <= len(node.inputs) <= hi:
            issues.append(
                issue(
                    "ARITY_MISMATCH",
                    f"nodes[{node.node_id}]",
                    f"operator {node.op} requires {lo}..{hi} inputs, "
                    f"got {len(node.inputs)}",
                )
            )
            usable = False
    return usable


def _check_reference_closure_and_cycles(
    plan: DynamicPlan,
    issues: list[ValidationIssue],
) -> bool:
    node_ids = [node.node_id for node in plan.nodes]
    if len(node_ids) != len(set(node_ids)):
        seen: set[str] = set()
        for node_id in node_ids:
            if node_id in seen:
                issues.append(
                    issue("NODE_ID_DUPLICATE", f"nodes[{node_id}]", "duplicate node id")
                )
                break
            seen.add(node_id)
    id_set = set(node_ids)

    usable = True
    for node in plan.nodes:
        for position, ref in enumerate(node.inputs):
            if ref not in id_set:
                issues.append(
                    issue(
                        "REF_MISSING",
                        f"nodes[{node.node_id}].inputs[{position}]",
                        "input reference does not resolve to a node",
                    )
                )
                usable = False
    for output in plan.outputs:
        if output.from_node not in id_set:
            issues.append(
                issue(
                    "REF_MISSING",
                    f"outputs[{output.name}]",
                    "output binding does not resolve to a node",
                )
            )
            usable = False

    edges: dict[str, list[str]] = {node_id: [] for node_id in node_ids}
    for node in plan.nodes:
        for ref in node.inputs:
            if ref in edges:
                edges[node.node_id].append(ref)

    WHITE, GRAY, BLACK = 0, 1, 2
    color = {node_id: WHITE for node_id in node_ids}
    for root in node_ids:
        if color[root] != WHITE:
            continue
        stack: list[tuple[str, int]] = [(root, 0)]
        color[root] = GRAY
        while stack:
            node_id, cursor = stack.pop()
            dependencies = edges[node_id]
            if cursor < len(dependencies):
                stack.append((node_id, cursor + 1))
                dependency = dependencies[cursor]
                if color[dependency] == GRAY:
                    issues.append(
                        issue("GRAPH_CYCLE", "nodes", "graph contains a cycle")
                    )
                    return False
                if color[dependency] == WHITE:
                    color[dependency] = GRAY
                    stack.append((dependency, 0))
            else:
                color[node_id] = BLACK

    producers = {output.from_node for output in plan.outputs}
    reachable: set[str] = set()
    stack = [node_id for node_id in producers if node_id in id_set]
    while stack:
        current = stack.pop()
        if current in reachable:
            continue
        reachable.add(current)
        stack.extend(edges[current])
    unreachable = [node_id for node_id in node_ids if node_id not in reachable]
    if unreachable:
        issues.append(
            issue(
                "NODE_UNREACHABLE",
                "nodes",
                f"{len(unreachable)} node(s) not reachable from output bindings",
            )
        )
        usable = False
    return usable


def _check_policy(
    plan: DynamicPlan,
    generation_input: GenerationInput,
    issues: list[ValidationIssue],
) -> None:
    if plan.private_scope not in ("private", "local"):
        issues.append(
            issue("PRIVATE_SCOPE_INVALID", "private_scope", "scope must be private/local")
        )
    candidate_policy = generation_input.policy.model_dump(mode="python", warnings=False)
    if plan.private_scope == "local" and candidate_policy["execution_domain"] != "LOCAL_TRUSTED":
        issues.append(
            issue("POLICY_MISMATCH", "private_scope", "local scope requires LOCAL_TRUSTED")
        )


def _check_output_bindings(
    plan: DynamicPlan,
    generation_input: GenerationInput,
    schemas: dict[str, list[DerivedColumn]] | None,
    issues: list[ValidationIssue],
) -> None:
    """DP-02: field, binding and requested-need nullability are all checked."""

    needs_by_name = {need.name: need for need in generation_input.output_needs}

    names = [output.name for output in plan.outputs]
    if len(names) != len(set(names)):
        issues.append(
            issue("OUTPUT_DUPLICATE", "outputs", "output names must be unique")
        )

    covered: set[str] = set()
    for output in plan.outputs:
        need = needs_by_name.get(output.name)
        if need is None:
            issues.append(
                issue(
                    "OUTPUT_NEED_UNKNOWN",
                    f"outputs[{output.name}]",
                    "output name is not a declared output need",
                )
            )
            continue
        covered.add(output.name)
        if schemas is None or output.from_node not in schemas:
            continue
        fields = {column.name: column for column in schemas[output.from_node]}
        field = fields.get(output.field)
        if field is None:
            issues.append(
                issue(
                    "OUTPUT_FIELD_UNKNOWN",
                    f"outputs[{output.name}]",
                    "bound field is not produced by the referenced node",
                )
            )
            continue
        if field.nullable != output.nullable:
            issues.append(
                issue(
                    "OUTPUT_NULLABILITY_MISMATCH",
                    f"outputs[{output.name}]",
                    "binding nullability must exactly match the field",
                )
            )
            continue
        if field.nullable and not need.nullable:
            issues.append(
                issue(
                    "OUTPUT_NEED_NULLABILITY_MISMATCH",
                    f"outputs[{output.name}]",
                    "a nullable field cannot satisfy a non-nullable output need",
                )
            )
            continue
        if need.format == "list" or need.format == "json":
            compatible = field.type == "json"
        else:
            compatible = field.type in _OUTPUT_FIELD_FORMAT_COMPAT[need.format]
        if not compatible:
            issues.append(
                issue(
                    "TYPE_MISMATCH",
                    f"outputs[{output.name}]",
                    "field type is not compatible with the output need format",
                )
            )

    missing = [need.name for need in generation_input.output_needs if need.name not in covered]
    if missing:
        issues.append(
            issue(
                "OUTPUT_NEED_MISSING",
                "outputs",
                f"{len(missing)} declared output need(s) not covered",
            )
        )


def _check_filter_predicate_types(
    node: PlanNode,
    schemas: dict[str, list[DerivedColumn]],
    issues: list[ValidationIssue],
) -> None:
    """Column-type-aware predicate layer (DP-05-safe, payload-free)."""

    params = node.params
    columns = schemas[node.inputs[0]]
    by_name = {column.name: column for column in columns}
    for index, predicate in enumerate(params.predicates):
        path = f"nodes[{node.node_id}].predicates[{index}]"
        column = by_name.get(predicate.column)
        if column is None:
            issues.append(issue("COLUMN_UNKNOWN", path, "predicate column missing"))
            continue
        allowed_value_types = _ALLOWED_PREDICATE_VALUE_TYPES[predicate.op]
        if column.type not in allowed_value_types:
            issues.append(
                issue(
                    "TYPE_MISMATCH",
                    path,
                    f"predicate op {predicate.op} not valid for column type",
                )
            )


def validate_candidate(
    candidate: object,
    generation_input: GenerationInput,
    context: ContextPackage,
) -> DynamicValidationResult:
    """Validate one candidate against its input and neutral context.

    Fail-closed: malformed input returns structured issues, never raises on
    candidate content.  The result is representation/policy validity only.
    """

    issues: list[ValidationIssue] = []

    # Boundary revalidation of trusted inputs (r2 section 2.3 / r6 A4).
    try:
        generation_input = GenerationInput.model_validate(
            generation_input.model_dump(mode="python", warnings=False)
        )
        context = ContextPackage.model_validate(
            context.model_dump(mode="python", warnings=False)
        )
    except (ValidationError, CanonicalizationError, AttributeError, TypeError):
        return DynamicValidationResult(
            valid=False,
            issues=[issue("SCHEMA_INVALID", "$", "trusted inputs failed revalidation")],
            candidate_sha256=None,
        )

    plan, canonical_hash, parse_issues = _parse_candidate(candidate)
    issues.extend(parse_issues)
    if plan is None:
        return DynamicValidationResult(
            valid=False,
            issues=_truncate_issues(issues),
            candidate_sha256=canonical_hash,
        )

    if len(plan.nodes) > MAX_NODES:
        issues.append(issue("LIMIT_EXCEEDED", "nodes", "node budget exceeded"))
        return DynamicValidationResult(
            valid=False, issues=_truncate_issues(issues), candidate_sha256=canonical_hash
        )

    if plan.disposition != "generate":
        return DynamicValidationResult(
            valid=not issues,
            disposition=plan.disposition,
            issues=_truncate_issues(issues),
            candidate_sha256=canonical_hash,
        )

    if plan.private_scope not in ("private", "local"):
        issues.append(
            issue("PRIVATE_SCOPE_INVALID", "private_scope", "scope must be private/local")
        )

    # DP-02: uniform exact arity before any schema derivation.
    arity_ok = _check_arity(plan, issues)

    usable = _check_reference_closure_and_cycles(plan, issues)
    if not usable or not arity_ok:
        return DynamicValidationResult(
            valid=False,
            disposition=plan.disposition,
            issues=_truncate_issues(issues),
            candidate_sha256=canonical_hash,
        )

    # Schema derivation in reference (topological) order; every derivation
    # failure becomes a bounded payload-free issue (DP-05).
    schemas: dict[str, list[DerivedColumn]] = {}
    allowed_literals = allowed_literal_domains(generation_input)
    allowed_ranges = allowed_comparison_ranges(generation_input)
    pending = {node.node_id: node for node in plan.nodes}
    resolved: set[str] = set()
    progress = True
    while pending and progress:
        progress = False
        for node_id in list(pending):
            node = pending[node_id]
            if not all(ref in resolved for ref in node.inputs):
                continue
            input_schemas = [schemas[ref] for ref in node.inputs]
            try:
                schemas[node_id] = derive_node_schema(
                    node, input_schemas, context, allowed_literals, allowed_ranges
                )
            except OperatorError as exc:
                issues.append(issue(exc.code, exc.path, exc.message))
                schemas[node_id] = []
            except (ValidationError, TypeError, ValueError, KeyError):
                # DP-05: contract/shape failures inside derivation are
                # structured, bounded and payload-free — never raw
                # Pydantic/type payloads.
                issues.append(
                    issue(
                        "PARAM_INVALID",
                        f"nodes[{node_id}]",
                        "operator parameters failed the typed contract",
                    )
                )
                schemas[node_id] = []
            resolved.add(node_id)
            del pending[node_id]
            progress = True
    if pending:
        for node_id in pending:
            issues.append(
                issue("REF_MISSING", f"nodes[{node_id}]", "node inputs never resolve")
            )

    for node in plan.nodes:
        if node.op == "filter" and node.inputs and node.inputs[0] in schemas:
            _check_filter_predicate_types(node, schemas, issues)

    _check_policy(plan, generation_input, issues)
    _check_output_bindings(plan, generation_input, schemas, issues)

    return DynamicValidationResult(
        valid=not issues,
        disposition=plan.disposition,
        issues=_truncate_issues(issues),
        candidate_sha256=canonical_hash,
    )


def validate_candidate_json(
    text: str,
    generation_input: GenerationInput,
    context: ContextPackage,
) -> DynamicValidationResult:
    """Strict-JSON entry point: duplicate keys/non-finite/malformed rejected.

    Encoding failures (lone surrogates) become structured ``JSON_INVALID``
    results, never raw ``UnicodeEncodeError`` (DP-05).
    """

    if not isinstance(text, str):
        return DynamicValidationResult(
            valid=False,
            issues=[issue("JSON_INVALID", "$", "candidate input is not text")],
            candidate_sha256=None,
        )
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError:
        return DynamicValidationResult(
            valid=False,
            issues=[issue("JSON_INVALID", "$", "candidate text is not encodable UTF-8")],
            candidate_sha256=None,
        )
    if size > MAX_INPUT_BYTES:
        return DynamicValidationResult(
            valid=False,
            issues=[issue("INPUT_OVERSIZE", "$", "candidate exceeds the byte cap")],
            candidate_sha256=None,
        )
    try:
        candidate = loads_strict(text)
    except CanonicalizationError:
        return DynamicValidationResult(
            valid=False,
            issues=[issue("JSON_INVALID", "$", "candidate is not strict JSON")],
            candidate_sha256=None,
        )
    if not isinstance(candidate, dict):
        return DynamicValidationResult(
            valid=False,
            issues=[issue("SCHEMA_INVALID", "$", "candidate is not a JSON object")],
            candidate_sha256=None,
        )
    return validate_candidate(candidate, generation_input, context)


__all__ = [
    "allowed_comparison_ranges",
    "allowed_literal_domains",
    "validate_candidate",
    "validate_candidate_json",
]