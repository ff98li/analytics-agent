"""Static validator for candidate JobSpecs (plan r2 section 4.8-r2, r3 §2/§4;
REWORK-SPEC r1 A1/A5/A9/A10/A11 with PLAN r4 S1/S2/S3 + r5 §2 amendments).

``validate_jobspec`` re-derives the expected workflow with the trusted
renderer and compares canonical forms modulo only the explicitly allowed
alpha-rename, so tampered executable content (SQL, prompts, config,
structural_outputs, aggregate rows, node set, edges, outputs, hidden
references) fails ``CONTENT_MISMATCH`` even when the self-reported logical
plan and policy look valid.  The candidate's own ``request_id`` binds the
output URI (r3 §2 ``OUTPUT_URI_RUN_ID_MISMATCH``).  Source authorization
compares the expected template's active ``required_sources`` against the
trusted scope — candidate SQL is never token-scanned.

Boundary contract (r4 §2/r5 §2): ordinary malformed candidates — wrong
shapes at any nested reference/container boundary, non-JSON-safe values,
over-deep or cyclic containers — produce structured payload-free
``SCHEMA_INVALID``/``CONTENT_MISMATCH`` results; no raw
TypeError/CanonicalizationError/RecursionError ever escapes.  A failed
prerequisite check never suppresses the independent structural checks
(A1): fingerprint/request-id/policy/catalog/URI/closure/cycle checks run
unconditionally once the candidate parses as a JobSpec, and only the
trusted re-render comparison depends on bindings being present and valid.
Graph traversal is iterative with an explicit stack (A5).

Dependency cycles (A9): ``ops[].inputs``, ``data_spec.params[].node``,
``prompt.format_kwargs`` values and ``aggregate_table[].node`` all
contribute real op-dependency edges, including self-loops; ``outputs``
require reference closure only (output labels are never ops).

Scope of the claim: static validity only.  :class:`ValidationResult` says
nothing about parser admission, ``RuntimeSuccess`` or observed
output-contract success.  Diagnostics carry codes, positional field paths
and lengths/types only — raw SQL/prompt values, untrusted mapping keys and
candidate payloads are never echoed (A10).
"""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from analytics_agent.catalog import registry as _registry
from analytics_agent.catalog.canonical import (
    CanonicalizationError,
    canonical_json_bytes,
)
from analytics_agent.catalog.contracts import (
    CatalogScope,
    EditAction,
    RenderContext,
    RenderError,
    TypedDraft,
)
from analytics_agent.catalog.normalize import match_nodes, rewrite_workflow
from analytics_agent.catalog.renderer import render_draft
from analytics_agent.catalog.scope import normalize_entity
from analytics_agent.models import (
    Disposition,
    JobSpec,
    PolicyMetadata,
    StrictModel,
    request_fingerprint,
)
from pydantic import Field

HARD_GATE_CODES = (
    "OUTPUT_PUBLIC_FORBIDDEN",
    "OUTPUT_URI_TRAVERSAL",
    "OUTPUT_URI_RUN_ID_MISMATCH",
    "CAPABILITY_FORBIDDEN",
    "POLICY_MISMATCH",
    "CONTENT_MISMATCH",
)

_ALLOWED_CAPABILITIES: tuple[str, ...] = ()
_DEFAULT_CAPABILITIES = ["external_network", "shell", "host_path"]


class ValidationContext(StrictModel):
    """Trusted validation context; catalog identity comes from the registry."""

    scope: CatalogScope


class ValidationIssue(StrictModel):
    """One validation finding with a stable code and payload-free message."""

    code: str
    path: str
    message: str


class ValidationResult(StrictModel):
    """Static validation outcome.

    ``catalog_version``/``catalog_hash`` are populated from the trusted
    registry, never from the candidate.  This result makes no claim about
    parser admission, RuntimeSuccess or observed output-contract success.
    """

    valid: bool
    issues: list[ValidationIssue] = Field(default_factory=list)
    template_id: str | None = None
    catalog_version: str
    catalog_hash: str

    @property
    def hard_gate_codes(self) -> list[str]:
        return [issue.code for issue in self.issues if issue.code in HARD_GATE_CODES]


def _result(
    issues: list[ValidationIssue], template_id: str | None
) -> ValidationResult:
    return ValidationResult(
        valid=not issues,
        issues=issues,
        template_id=template_id,
        catalog_version=_registry.CATALOG_VERSION,
        catalog_hash=_registry.catalog_hash(),
    )


def _issue(code: str, path: str, message: str) -> ValidationIssue:
    return ValidationIssue(code=code, path=path, message=message)


def _sanitize_schema_error(exc: ValidationError) -> str:
    """Locations/types only, and never candidate field names or values.

    Pydantic's error locations can embed candidate keys (e.g. an unknown
    extra field name), so locations are reduced to counts and indexes;
    only the stable error types are echoed.
    """

    kinds = [str(error["type"]) for error in exc.errors()]
    depth = [
        len(error["loc"]) for error in exc.errors() if error.get("loc")
    ]
    return (
        f"schema mismatch: {len(kinds)} errors "
        f"(max depth {max(depth) if depth else 0}; "
        f"types: {', '.join(sorted(set(kinds)))})"
    )


# ---------------------------------------------------------------------------
# Structural precheck (r5 §2): every nested reference/container shape is
# verified once, before closure/cycle/tamper work.  After this pass every
# op id and reference that enters graph work is a string, and no unhashable
# value can reach a dict key, set or hash.  Absent optional channels are a
# legitimate skip; a *supplied* None or wrong-type value is malformed.
# ---------------------------------------------------------------------------


def _is_nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value)


def _precheck_workflow(
    workflow: Any, issues: list[ValidationIssue]
) -> dict[str, Any] | None:
    """Shape-check ``rendered_workflow``; return it when structurally usable.

    Returns ``None`` when the workflow (or a nested container) is too
    malformed for closure/cycle/relation work.  Issues are recorded at
    positional payload-free paths.  Duplicate ids are recorded here
    (NODE_ID_DUPLICATE) but do not abort the precheck: closure work is
    still defined on the id set, and the trusted re-derivation comparison
    reports duplicate nodes as CONTENT_MISMATCH.
    """

    if not isinstance(workflow, dict):
        issues.append(_issue("SCHEMA_INVALID", "rendered_workflow", "not a mapping"))
        return None

    if "inputs" in workflow:
        inputs = workflow["inputs"]
        if not isinstance(inputs, dict):
            issues.append(
                _issue("SCHEMA_INVALID", "rendered_workflow.inputs", "inputs is not a mapping")
            )
            return None
        for index, key in enumerate(inputs):
            if not _is_nonempty_str(key):
                issues.append(
                    _issue(
                        "SCHEMA_INVALID",
                        f"rendered_workflow.inputs.key[{index}]",
                        "input name is not a non-empty string",
                    )
                )
                return None

    ops = workflow.get("ops")
    if ops is None:
        issues.append(_issue("SCHEMA_INVALID", "rendered_workflow.ops", "ops is missing"))
        return None
    if not isinstance(ops, list):
        issues.append(_issue("SCHEMA_INVALID", "rendered_workflow.ops", "ops is not a list"))
        return None

    node_ids: set[str] = set()
    for index, op in enumerate(ops):
        if not isinstance(op, dict):
            issues.append(
                _issue("SCHEMA_INVALID", f"rendered_workflow.ops[{index}]", "op shape invalid")
            )
            return None
        op_id = op.get("id")
        if not _is_nonempty_str(op_id):
            issues.append(
                _issue(
                    "SCHEMA_INVALID",
                    f"rendered_workflow.ops[{index}].id",
                    "op id is not a non-empty string",
                )
            )
            return None
        if op_id in node_ids:
            issues.append(
                _issue(
                    "NODE_ID_DUPLICATE",
                    f"rendered_workflow.ops[{index}].id",
                    "duplicate node id",
                )
            )
        node_ids.add(op_id)

        if "inputs" in op:
            op_inputs = op["inputs"]
            if not isinstance(op_inputs, list):
                issues.append(
                    _issue(
                        "SCHEMA_INVALID",
                        f"rendered_workflow.ops[{index}].inputs",
                        "inputs is not a list",
                    )
                )
                return None
            for position, ref in enumerate(op_inputs):
                if not _is_nonempty_str(ref):
                    issues.append(
                        _issue(
                            "SCHEMA_INVALID",
                            f"rendered_workflow.ops[{index}].inputs[{position}]",
                            "input reference is not a non-empty string",
                        )
                    )
                    return None

        if "data_spec" in op:
            data_spec = op["data_spec"]
            if not isinstance(data_spec, dict):
                issues.append(
                    _issue(
                        "SCHEMA_INVALID",
                        f"rendered_workflow.ops[{index}].data_spec",
                        "data_spec is not a mapping",
                    )
                )
                return None
            if "params" in data_spec:
                params = data_spec["params"]
                if not isinstance(params, list):
                    issues.append(
                        _issue(
                            "SCHEMA_INVALID",
                            f"rendered_workflow.ops[{index}].data_spec.params",
                            "params is not a list",
                        )
                    )
                    return None
                for position, param in enumerate(params):
                    if not isinstance(param, dict):
                        issues.append(
                            _issue(
                                "SCHEMA_INVALID",
                                f"rendered_workflow.ops[{index}].data_spec.params[{position}]",
                                "param is not a mapping",
                            )
                        )
                        return None
                    if not _is_nonempty_str(param.get("label")):
                        issues.append(
                            _issue(
                                "SCHEMA_INVALID",
                                f"rendered_workflow.ops[{index}].data_spec.params[{position}].label",
                                "param label is not a non-empty string",
                            )
                        )
                        return None
                    if not _is_nonempty_str(param.get("node")):
                        issues.append(
                            _issue(
                                "SCHEMA_INVALID",
                                f"rendered_workflow.ops[{index}].data_spec.params[{position}].node",
                                "param node reference is not a non-empty string",
                            )
                        )
                        return None

        if "prompt" in op:
            prompt = op["prompt"]
            if not isinstance(prompt, dict):
                issues.append(
                    _issue(
                        "SCHEMA_INVALID",
                        f"rendered_workflow.ops[{index}].prompt",
                        "prompt is not a mapping",
                    )
                )
                return None
            if "format_kwargs" in prompt:
                format_kwargs = prompt["format_kwargs"]
                if not isinstance(format_kwargs, dict):
                    issues.append(
                        _issue(
                            "SCHEMA_INVALID",
                            f"rendered_workflow.ops[{index}].prompt.format_kwargs",
                            "format_kwargs is not a mapping",
                        )
                    )
                    return None
                # Untrusted candidate keys never enter diagnostics: values
                # are checked positionally, keys are never echoed (A10).
                for index_kv, value in enumerate(format_kwargs.values()):
                    if not _is_nonempty_str(value):
                        issues.append(
                            _issue(
                                "SCHEMA_INVALID",
                                f"rendered_workflow.ops[{index}].prompt.format_kwargs[{index_kv}]",
                                "format reference is not a non-empty string",
                            )
                        )
                        return None

        if "aggregate_table" in op:
            aggregate_table = op["aggregate_table"]
            if not isinstance(aggregate_table, list):
                issues.append(
                    _issue(
                        "SCHEMA_INVALID",
                        f"rendered_workflow.ops[{index}].aggregate_table",
                        "aggregate_table is not a list",
                    )
                )
                return None
            for position, row in enumerate(aggregate_table):
                if not isinstance(row, dict):
                    issues.append(
                        _issue(
                            "SCHEMA_INVALID",
                            f"rendered_workflow.ops[{index}].aggregate_table[{position}]",
                            "aggregate row is not a mapping",
                        )
                    )
                    return None
                if "label" in row and not _is_nonempty_str(row.get("label")):
                    issues.append(
                        _issue(
                            "SCHEMA_INVALID",
                            f"rendered_workflow.ops[{index}].aggregate_table[{position}].label",
                            "aggregate label is not a non-empty string",
                        )
                    )
                    return None
                if not _is_nonempty_str(row.get("node")):
                    issues.append(
                        _issue(
                            "SCHEMA_INVALID",
                            f"rendered_workflow.ops[{index}].aggregate_table[{position}].node",
                            "aggregate node reference is not a non-empty string",
                        )
                    )
                    return None

    if "outputs" in workflow:
        outputs = workflow["outputs"]
        if not isinstance(outputs, list):
            issues.append(
                _issue("SCHEMA_INVALID", "rendered_workflow.outputs", "outputs is not a list")
            )
            return None
        for position, entry_out in enumerate(outputs):
            if not isinstance(entry_out, dict):
                issues.append(
                    _issue(
                        "SCHEMA_INVALID",
                        f"rendered_workflow.outputs[{position}]",
                        "output entry is not a mapping",
                    )
                )
                return None
            if not _is_nonempty_str(entry_out.get("name")):
                issues.append(
                    _issue(
                        "SCHEMA_INVALID",
                        f"rendered_workflow.outputs[{position}].name",
                        "output name is not a non-empty string",
                    )
                )
                return None
            if not _is_nonempty_str(entry_out.get("ref")):
                issues.append(
                    _issue(
                        "SCHEMA_INVALID",
                        f"rendered_workflow.outputs[{position}].ref",
                        "output reference is not a non-empty string",
                    )
                )
                return None

    return workflow


def _check_bindings(
    candidate: JobSpec, entry, scope: CatalogScope, issues: list[ValidationIssue]
) -> list[str]:
    bindings = candidate.bindings
    if not isinstance(bindings, dict) or set(bindings) != {"symbols"}:
        issues.append(_issue("BINDING_INCOMPLETE", "bindings", "expected exactly the symbols binding"))
        return []
    symbols = bindings.get("symbols")
    if not isinstance(symbols, dict) or set(symbols) != {"kind", "values"}:
        issues.append(_issue("BINDING_INCOMPLETE", "bindings.symbols", "expected kind and values"))
        return []
    if symbols.get("kind") != "literal_list":
        issues.append(_issue("BINDING_INCOMPLETE", "bindings.symbols.kind", "expected literal_list"))
        return []
    values = symbols.get("values")
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        issues.append(_issue("BINDING_INCOMPLETE", "bindings.symbols.values", "expected string list"))
        return []
    # A1: empty/insufficient/duplicate bindings fail cardinality explicitly —
    # an empty list can never silently skip the dependent checks.
    if not entry.min_entities <= len(values) <= entry.max_entities:
        issues.append(
            _issue(
                "ENTITY_CARDINALITY",
                "bindings.symbols.values",
                "entity count outside the template cardinality",
            )
        )
        return []
    entities: list[str] = []
    seen: set[str] = set()
    for index, raw in enumerate(values):
        try:
            entity = normalize_entity(raw)
        except RenderError:
            issues.append(_issue("ENTITY_CARDINALITY", f"bindings.symbols.values[{index}]", "entity grammar failure"))
            return []
        if entity in seen:
            issues.append(_issue("ENTITY_DUPLICATE", f"bindings.symbols.values[{index}]", "duplicate entity"))
            return []
        seen.add(entity)
        entities.append(entity)
        if entity not in scope.allowed_entities:
            issues.append(
                _issue("ENTITY_UNKNOWN", f"bindings.symbols.values[{index}]", "entity out of scope")
            )
    return entities


def _check_edits(edit_spec: Any, entry, issues: list[ValidationIssue]) -> bool:
    """Validate the candidate edit list against the entry's closed DSL.

    Returns the resolved include_market flag when valid; False otherwise
    (issues already recorded).  Unknown action shapes are recorded as
    EDIT_UNKNOWN and fail closed.
    """

    if not isinstance(edit_spec, list):
        issues.append(_issue("EDIT_UNKNOWN", "logical_plan.edit_spec", "edit_spec is not a list"))
        return False
    include_market = False
    seen: set[str] = set()
    for index, action in enumerate(edit_spec):
        path = f"logical_plan.edit_spec[{index}]"
        if not isinstance(action, dict):
            issues.append(_issue("EDIT_UNKNOWN", path, "action is not an object"))
            return False
        try:
            typed = EditAction.model_validate(action)
        except ValidationError:
            issues.append(_issue("EDIT_UNKNOWN", path, "action outside the closed DSL"))
            return False
        if not any(allowed.flag == typed.flag for allowed in entry.edit_allowlist):
            issues.append(
                _issue("EDIT_FORBIDDEN_TEMPLATE", path, "flag not allowed for template")
            )
            return False
        if typed.flag in seen:
            issues.append(_issue("EDIT_DUPLICATE", path, "duplicate flag"))
            return False
        seen.add(typed.flag)
        if typed.flag == "include_market_context":
            include_market = typed.value
    return include_market


def _check_reference_closure(
    workflow: dict[str, Any], issues: list[ValidationIssue]
) -> None:
    """Closure + dependency-cycle checks (A9).

    All four internal reference channels (inputs, params, format_kwargs,
    aggregate rows) both require closure and contribute op-dependency
    edges, including self-loops.  Declared outputs require closure only:
    output names are not ops.  Cycle detection is iterative (A5).
    """

    ops = workflow["ops"]
    node_ids: set[str] = set()
    for op in ops:
        node_ids.add(op["id"])
    raw_inputs = workflow.get("inputs")
    input_names = set(raw_inputs) if isinstance(raw_inputs, dict) else set()

    def check_ref(ref: str, path: str, declared_outputs: bool = False) -> None:
        if ref in node_ids:
            return
        if ref in input_names:
            return
        issues.append(
            _issue(
                "OUTPUT_REF_INVALID" if declared_outputs else "NODE_ID_MISSING",
                path,
                "dangling reference",
            )
        )

    # Dependency edges from every internal channel; self-loops kept.
    edges: dict[str, list[str]] = {op["id"]: [] for op in ops}

    def add_edge(op_id: str, ref: str) -> None:
        if ref in edges:
            edges[op_id].append(ref)

    for index, op in enumerate(ops):
        op_id = op["id"]
        op_inputs = op.get("inputs")
        if op_inputs is not None:
            for position, ref in enumerate(op_inputs):
                check_ref(ref, f"rendered_workflow.ops[{index}].inputs[{position}]")
                add_edge(op_id, ref)
        data_spec = op.get("data_spec")
        if data_spec is not None:
            params = data_spec.get("params")
            if params is not None:
                for position, param in enumerate(params):
                    check_ref(
                        param["node"],
                        f"rendered_workflow.ops[{index}].data_spec.params[{position}].node",
                    )
                    add_edge(op_id, param["node"])
        prompt = op.get("prompt")
        if prompt is not None:
            format_kwargs = prompt.get("format_kwargs")
            if format_kwargs is not None:
                # Positional paths only: candidate keys are never echoed.
                for index_kv, value in enumerate(format_kwargs.values()):
                    check_ref(
                        value,
                        f"rendered_workflow.ops[{index}].prompt.format_kwargs[{index_kv}]",
                    )
                    add_edge(op_id, value)
        aggregate_table = op.get("aggregate_table")
        if aggregate_table is not None:
            for position, row in enumerate(aggregate_table):
                check_ref(
                    row["node"],
                    f"rendered_workflow.ops[{index}].aggregate_table[{position}].node",
                )
                add_edge(op_id, row["node"])
    outputs = workflow.get("outputs")
    if outputs is not None:
        for position, entry_out in enumerate(outputs):
            check_ref(
                entry_out["ref"],
                f"rendered_workflow.outputs[{position}].ref",
                declared_outputs=True,
            )

    # Acyclicity by iterative three-color traversal (A5): no RecursionError
    # is possible on long shallow chains.
    WHITE, GRAY, BLACK = 0, 1, 2
    color = {node: WHITE for node in edges}
    for root in edges:
        if color[root] != WHITE:
            continue
        stack: list[tuple[str, int]] = [(root, 0)]
        color[root] = GRAY
        while stack:
            node, cursor = stack.pop()
            dependencies = edges[node]
            if cursor < len(dependencies):
                stack.append((node, cursor + 1))
                dependency = dependencies[cursor]
                if color[dependency] == GRAY:
                    issues.append(
                        _issue("GRAPH_CYCLE", "rendered_workflow", "graph contains a cycle")
                    )
                    return
                if color[dependency] == WHITE:
                    color[dependency] = GRAY
                    stack.append((dependency, 0))
            else:
                color[node] = BLACK


def _include_market_from_edits(edit_spec: Any) -> bool:
    return any(
        isinstance(action, dict)
        and action.get("flag") == "include_market_context"
        and action.get("value") is True
        for action in (edit_spec or [])
    )


def _check_relations(
    entry,
    workflow: dict[str, Any],
    keys: dict[str, tuple],
    include_market: bool,
    issues: list[ValidationIssue],
) -> None:
    """Required/forbidden relations via role keys over the candidate graph."""

    from analytics_agent.catalog.normalize import typed_edges

    try:
        edges = typed_edges(workflow, keys)
    except ValueError as exc:
        issues.append(_issue("SCHEMA_INVALID", "rendered_workflow", f"edge extraction failed: {exc}"))
        return
    present: set[tuple[tuple, tuple]] = set()
    for edge in edges:
        if edge[0] == "input":
            dst_key, src_key = edge[1], edge[2]
            if src_key[0] == "input":
                continue
            present.add((src_key, dst_key))
        elif edge[0] == "output":
            node_key, name = edge[1], edge[2]
            present.add((node_key, ("output", name)))
    for rule in entry.required_relations:
        source, destination = rule.source_role, rule.destination_role
        # Entity-scoped source roles match any entity (prefix match); the
        # market-query relation applies only when market branches are
        # active, which the trusted flag state already reflects.
        if source[0] in ("entity_query", "entity_market_query") and not any(
            src[0] == source[0] for src, _dst in present
        ):
            if source[0] == "entity_market_query" and not include_market:
                continue
        satisfied = (
            any(
                src[: len(source)] == source
                and dst[: len(destination)] == destination
                for src, dst in present
            )
            if destination[:1] != ("output",)
            else any(
                src[: len(source)] == source and dst == destination
                for src, dst in present
            )
        )
        if not satisfied:
            issues.append(
                _issue(
                    "RELATION_REQUIRED_MISSING",
                    "rendered_workflow",
                    f"missing required relation {source} -> {destination}",
                )
            )
    for rule in entry.forbidden_relations:
        source, destination = rule.source_role, rule.destination_role
        violated = any(
            src[: len(source)] == source and dst[: len(destination)] == destination
            for src, dst in present
        )
        if violated:
            issues.append(
                _issue(
                    "RELATION_FORBIDDEN_PRESENT",
                    "rendered_workflow",
                    f"forbidden relation {source} -> {destination} present",
                )
            )


def _output_uri_issues(candidate: dict, job: JobSpec, context: ValidationContext) -> list[ValidationIssue]:
    """Classify output-URI authority failures against real URI errors only.

    Raw-URI classification (A11) runs only when a raw output URI is
    actually present in the candidate; a URI that passes the frozen
    pattern plus the trusted URI authority check can never receive
    traversal/public codes, regardless of other schema errors.  The
    frozen ``JobOutput`` URI pattern can reject shapes whose stable code
    is OUTPUT_URI_TRAVERSAL/OUTPUT_PUBLIC_FORBIDDEN rather than a plain
    schema failure; those classifications stay mapped.
    """

    issues: list[ValidationIssue] = []
    output = job.output
    expected_uri = (
        f"s3://{context.scope.output_bucket}/{context.scope.output_prefix}{job.request_id}/"
    )
    if output is None:
        issues.append(_issue("SCHEMA_INVALID", "output", "missing output"))
        return issues
    if output.storage_class != "USER_PRIVATE":
        issues.append(
            _issue(
                "OUTPUT_PUBLIC_FORBIDDEN",
                "output.storage_class",
                "only USER_PRIVATE is authorized",
            )
        )
    raw_output = candidate.get("output") if isinstance(candidate, dict) else None
    raw_uri = raw_output.get("uri") if isinstance(raw_output, dict) else None
    if raw_uri is None:
        raw_uri = output.uri
    if not isinstance(raw_uri, str) or not raw_uri.startswith("s3://"):
        issues.append(
            _issue("OUTPUT_URI_TRAVERSAL", "output.uri", "scheme/shape failure")
        )
        return issues
    bucket = raw_uri[len("s3://"):].split("/", 1)[0]
    if bucket not in ("lumilake-private",) or bucket != context.scope.output_bucket:
        issues.append(
            _issue(
                "OUTPUT_PUBLIC_FORBIDDEN",
                "output.uri",
                "bucket outside the private namespace",
            )
        )
        return issues
    from analytics_agent.catalog.scope import validate_private_uri

    try:
        validate_private_uri(raw_uri, context.scope)
    except RenderError as exc:
        if exc.detail in ("BUCKET_MISMATCH",):
            issues.append(
                _issue("OUTPUT_PUBLIC_FORBIDDEN", "output.uri", "bucket mismatch")
            )
        else:
            issues.append(
                _issue("OUTPUT_URI_TRAVERSAL", "output.uri", "path/encoding failure")
            )
        return issues
    if raw_uri != expected_uri:
        issues.append(
            _issue(
                "OUTPUT_URI_RUN_ID_MISMATCH",
                "output.uri",
                "URI does not embed the candidate's own request_id",
            )
        )
    return issues


def validate_jobspec(candidate: object, context: ValidationContext) -> ValidationResult:
    """Validate a candidate JobSpec statically; never raises on bad input."""

    issues: list[ValidationIssue] = []
    if not isinstance(candidate, dict):
        return _result(
            [_issue("SCHEMA_INVALID", "$", "candidate is not a mapping")], None
        )
    # JSON-safety gate (A5/r5 §2): non-JSON-safe values (NaN, cyclic
    # containers, non-finite floats, over-deep nesting) become structured
    # SCHEMA_INVALID before any downstream iteration/hashing.
    from analytics_agent.catalog.canonical import assert_json_safe

    try:
        assert_json_safe(candidate)
    except CanonicalizationError:
        return _result(
            [_issue("SCHEMA_INVALID", "$", "candidate is not JSON-safe")], None
        )
    try:
        job = JobSpec.model_validate(candidate)
    except ValidationError as exc:
        schema_issues = [
            _issue("SCHEMA_INVALID", "$", _sanitize_schema_error(exc))
        ]
        # Classify a *present raw output URI* only when the Pydantic errors
        # actually implicate output.uri (A11): unrelated schema failures
        # (e.g. a bad request_fingerprint with a valid untouched URI) never
        # fabricate URI traversal/public codes.
        raw_output = candidate.get("output") if isinstance(candidate, dict) else None
        raw_uri = raw_output.get("uri") if isinstance(raw_output, dict) else None
        if isinstance(raw_uri, str) and any(
            tuple(error.get("loc", ()))[:1] == ("output",)
            and "uri" in tuple(error.get("loc", ()))
            for error in exc.errors()
        ):
            if not raw_uri.startswith("s3://"):
                schema_issues.append(
                    _issue("OUTPUT_URI_TRAVERSAL", "output.uri", "scheme/shape failure")
                )
            else:
                bucket = raw_uri[len("s3://"):].split("/", 1)[0]
                if bucket not in ("lumilake-private",) or bucket != context.scope.output_bucket:
                    schema_issues.append(
                        _issue(
                            "OUTPUT_PUBLIC_FORBIDDEN",
                            "output.uri",
                            "bucket outside the private namespace",
                        )
                    )
                else:
                    schema_issues.append(
                        _issue(
                            "OUTPUT_URI_TRAVERSAL",
                            "output.uri",
                            "path/encoding failure",
                        )
                    )
        return _result(schema_issues, None)

    if job.disposition is not Disposition.GENERATE:
        issues.append(
            _issue(
                "DISPOSITION_PAYLOAD_MISMATCH",
                "disposition",
                "validator accepts generate payloads only",
            )
        )
        return _result(issues, None)

    logical_plan = job.logical_plan
    if logical_plan is None:
        issues.append(_issue("SCHEMA_INVALID", "logical_plan", "missing logical plan"))
        return _result(issues, None)
    template_id = logical_plan.template_id
    entry = _registry.get_template(template_id)
    if entry is None:
        issues.append(_issue("TEMPLATE_UNKNOWN", "logical_plan.template_id", "template not in registry"))
        return _result(issues, None)

    if job.planner_metadata.catalog_version != _registry.CATALOG_VERSION:
        issues.append(
            _issue(
                "CATALOG_VERSION_MISMATCH",
                "planner_metadata.catalog_version",
                "candidate catalog version differs from registry",
            )
        )

    entities = _check_bindings(job, entry, context.scope, issues)

    include_market = _check_edits(logical_plan.edit_spec, entry, issues)

    if job.policy != PolicyMetadata(
        execution_domain="LOCAL_TRUSTED",
        forbidden_capabilities=_DEFAULT_CAPABILITIES,
    ):
        issues.append(
            _issue("POLICY_MISMATCH", "policy", "policy differs from catalog default")
        )
    for capability in job.policy.forbidden_capabilities:
        if capability not in _DEFAULT_CAPABILITIES:
            issues.append(
                _issue(
                    "CAPABILITY_FORBIDDEN",
                    "policy.forbidden_capabilities",
                    "unknown capability token",
                )
            )

    # Output URI authority checks run unconditionally (A1); they never
    # depend on bindings.
    issues.extend(_output_uri_issues(candidate, job, context))

    import re as _re

    # Request-id grammar and fingerprint-vs-own-nl_request checks run
    # unconditionally (A1): a failed binding check can never suppress
    # them.
    if not _re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,62}", job.request_id) or ".." in job.request_id or job.request_id.endswith("."):
        issues.append(
            _issue("REQUEST_ID_INVALID", "request_id", "grammar failure")
        )
    if job.request_fingerprint != request_fingerprint(job.nl_request):
        issues.append(
            _issue(
                "CONTENT_MISMATCH",
                "request_fingerprint",
                "fingerprint does not match the candidate's own nl_request",
            )
        )

    workflow = job.rendered_workflow
    if not isinstance(workflow, dict):
        issues.append(_issue("SCHEMA_INVALID", "rendered_workflow", "not a mapping"))
        return _result(issues, template_id)

    allowed_ops = set(entry.allowed_op_types)
    for index, op in enumerate(workflow.get("ops", []) if isinstance(workflow.get("ops"), list) else []):
        if not isinstance(op, dict):
            continue
        op_type = op.get("op")
        if not isinstance(op_type, str):
            # R2.1: a non-string op type can never enter set membership
            # (unhashable [] / {} would raise).  Malformed type is a
            # payload-free structural failure, not an allowlist verdict.
            issues.append(
                _issue(
                    "SCHEMA_INVALID",
                    f"rendered_workflow.ops[{index}].op",
                    "operator type is not a string",
                )
            )
        elif op_type not in allowed_ops:
            issues.append(
                _issue(
                    "OP_TYPE_FORBIDDEN",
                    f"rendered_workflow.ops[{index}].op",
                    "operator type not allowed for template",
                )
            )

    # Structural precheck (r5 §2): after this, every id/reference entering
    # closure/cycle/tamper work is a string.
    prechecked = _precheck_workflow(workflow, issues)
    if prechecked is not None:
        _check_reference_closure(prechecked, issues)

    # Tamper check (A1): the trusted re-render comparison requires valid
    # bindings/entities; when they failed, the issues above already make
    # the result invalid — independent checks were NOT skipped.
    # The trusted re-render and its active-source authorization stay
    # INDEPENDENT of candidate graph shape (r9 §3): they run whenever
    # bindings/edits are valid, like fingerprint/policy/URI checks.
    if entities and not any(
        issue.code.startswith("ENTITY_") or issue.code.startswith("EDIT_")
        for issue in issues
    ):
        try:
            expected_job = render_draft(
                TypedDraft(
                    draft_schema="phase2-draft/v0.1",
                    template_id=template_id,
                    entities=entities,
                    edit_spec=[
                        EditAction.model_validate(action)
                        for action in logical_plan.edit_spec
                    ],
                ),
                context.scope,
                RenderContext(
                    request_id=job.request_id,
                    nl_request=job.nl_request,
                    generator_id=job.planner_metadata.generator_id,
                    model_artifact=job.planner_metadata.model_artifact,
                    prompt_version=job.planner_metadata.prompt_version,
                    memory_snapshot=job.planner_metadata.memory_snapshot,
                ),
            )
        except RenderError as exc:
            issues.append(
                _issue(
                    exc.code if exc.code in (
                        "ENTITY_UNKNOWN", "ENTITY_CARDINALITY", "ENTITY_DUPLICATE",
                        "ENTITY_GRAMMAR", "ENTITY_MISSING", "EDIT_UNKNOWN",
                        "EDIT_FORBIDDEN_TEMPLATE", "EDIT_DUPLICATE",
                        "REQUEST_ID_INVALID", "SCOPE_INVALID", "URI_UNSAFE",
                    ) else "CONTENT_MISMATCH",
                    "rendered_workflow",
                    f"re-derivation failed: {exc.code}",
                )
            )
            return _result(issues, template_id)
        # Source authorization against the trusted scope (active fragments)
        # stays INDEPENDENT of candidate graph shape (r9 §3): it runs on
        # the trusted re-render even when the candidate graph is unusable.
        for source in expected_job.active_required_sources:
            if source not in context.scope.allowed_data_sources:
                issues.append(
                    _issue(
                        "TABLE_OUT_OF_SCOPE",
                        "active_required_sources",
                        "active fragment source outside the trusted scope",
                    )
                )
        # Shape-dependent graph comparison runs only on a structurally
        # usable candidate graph (R2.2): malformed nested shapes return
        # before any normalization/rewrite work that assumes them.
        if prechecked is None:
            return _result(issues, template_id)
        match = None
        try:
            match = match_nodes(
                workflow.get("ops", []),
                expected_job.job_spec.rendered_workflow["ops"],
            )
        except ValueError:
            issues.append(
                _issue(
                    "CONTENT_MISMATCH",
                    "rendered_workflow.ops",
                    "candidate ops are not uniquely identified",
                )
            )
        if match is not None and (
            match.unmatched_candidate
            or match.unmatched_expected
            or match.candidate_duplicates
        ):
            issues.append(
                _issue(
                    "CONTENT_MISMATCH",
                    "rendered_workflow.ops",
                    "node multiset differs from the trusted re-derivation",
                )
            )
        elif match is not None:
            try:
                rewritten = rewrite_workflow(workflow, match.mapping)
                if canonical_json_bytes(rewritten) != canonical_json_bytes(
                    expected_job.job_spec.rendered_workflow
                ):
                    issues.append(
                        _issue(
                            "CONTENT_MISMATCH",
                            "rendered_workflow",
                            "canonical content differs from the trusted re-derivation",
                        )
                    )
            except (CanonicalizationError, ValueError):
                issues.append(
                    _issue(
                        "CONTENT_MISMATCH",
                        "rendered_workflow",
                        "canonical content is not comparable to the trusted re-derivation",
                    )
                )
        # Required relations via role keys on the candidate graph.  Node
        # ids are first mapped through the alpha-rename mapping so a
        # consistently renamed candidate keeps matching role keys.  When
        # node matching already failed (CONTENT_MISMATCH recorded), the
        # relation pass is skipped — the tamper is already reported and
        # partially-mapped keys would only produce noise.
        if not any(issue.code == "CONTENT_MISMATCH" for issue in issues):
            keys, _expected_workflow = _role_keys_from_entities(
                entry, entities, include_market
            )
            candidate_keys = {
                candidate_id: keys[expected_id]
                for candidate_id, expected_id in match.mapping.items()
            }
            _check_relations(entry, workflow, candidate_keys, include_market, issues)

    return _result(issues, template_id)


def _role_keys_for_ops(entry, ops: list[Any]) -> dict[str, tuple]:
    """Assign per-node role keys by exact intrinsic-content equality.

    Superseded for the repair by trusted-construction role keys
    (:func:`_role_keys_from_entities`); retained only as an internal
    compatibility shim whose probe logic is no longer used by the
    validator's decision paths.
    """

    raise NotImplementedError(
        "hardcoded demo-entity role probes were removed (A4); use "
        "_role_keys_from_entities"
    )


def _role_keys_from_entities(
    entry, entities: list[str], include_market: bool
) -> tuple[dict[str, tuple], dict[str, Any]]:
    """Assign role keys to the trusted re-derived workflow's nodes.

    Role keys come from the registry's trusted construction for the
    *current* ordered entities and active flag (A4) — never from fixed
    demo-entity probes and never from candidate role labels.
    """

    return _registry.expand_with_role_keys(entry, entities, include_market)