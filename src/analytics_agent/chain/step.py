"""Step contract ``dynamic-chain-step/v1`` and its validation.

A final step is projected back to ``dynamic-plan/v1`` and checked by the
unchanged :func:`analytics_agent.dynamic.validation.validate_candidate`.  A
continue step is checked by the same function through a projection whose only
output binding points at the materialized node, so the graph, typing and
literal rules are the v1 rules by construction with that node as the
reachability root; the output-binding issues of that synthetic binding are
dropped, and the chain's own rules (one materialized relation, no text node,
step budget) are checked here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from pydantic import Field, ValidationError

from analytics_agent.dynamic.models import (
    MAX_NODES,
    MAX_OUTPUTS,
    MAX_UNSUPPORTED,
    ColumnDecl,
    ContextPackage,
    DerivedColumn,
    GenerationInput,
    OutputNeed,
    PlanNode,
    PlanOutput,
    StrictContract,
    TableDecl,
    ValidationIssue,
)
from analytics_agent.dynamic.operators import OperatorError, derive_node_schema
from analytics_agent.dynamic.validation import (
    allowed_comparison_ranges,
    allowed_literal_domains,
    validate_candidate,
)

STEP_SCHEMA_VERSION = "dynamic-chain-step/v1"
PLAN_SCHEMA_VERSION = "dynamic-plan/v1"
STEP_BUDGET = 3
MATERIALIZE_MAX = 1
MATERIALIZE_MAX_COLUMNS = 64
TEXT_OPS = ("summarize", "synthesize")
NAME_MATERIALIZE = r"^[a-z][a-z0-9_]{0,23}$"

_ROOT_NEED = "chain_materialize_root"
_ROOT_FIELD = "chain_materialize_root_field"


class MaterializeDecl(StrictContract):
    name: str = Field(pattern=NAME_MATERIALIZE)
    from_node: str = Field(alias="from", min_length=1, max_length=64)


class ChainStep(StrictContract):
    """Field shapes only; the payload rules are issued by :func:`validate_step`."""

    schema_version: Literal["dynamic-chain-step/v1"] = "dynamic-chain-step/v1"
    disposition: Literal["generate", "clarify", "reject"]
    continuation: Literal["continue", "final"] | None = None
    reason: str | None = Field(default=None, min_length=1, max_length=4000)
    nodes: list[PlanNode] = Field(default_factory=list, max_length=MAX_NODES)
    materialize: list[MaterializeDecl] = Field(default_factory=list, max_length=16)
    outputs: list[PlanOutput] = Field(default_factory=list, max_length=MAX_OUTPUTS)
    unsupported: list[Annotated[str, Field(min_length=1, max_length=500)]] = Field(
        default_factory=list, max_length=MAX_UNSUPPORTED
    )
    unresolved: list[Annotated[str, Field(min_length=1, max_length=500)]] = Field(
        default_factory=list, max_length=MAX_UNSUPPORTED
    )
    private_scope: Literal["private", "local"] = "private"


@dataclass
class Materialized:
    """One intermediate relation of a trajectory."""

    step_index: int
    name: str
    from_node: str
    columns: list[DerivedColumn]

    @property
    def table(self) -> str:
        return chain_table_name(self.step_index, self.name)


@dataclass
class StepValidation:
    valid: bool
    kind: str | None  # continue | final | clarify | reject
    layer: str  # contract | validation | ok
    issues: list[ValidationIssue] = field(default_factory=list)
    step: ChainStep | None = None
    projection: dict[str, Any] | None = None
    schemas: dict[str, list[DerivedColumn]] | None = None
    materialized: Materialized | None = None
    # Where a reply breaks the step contract: one entry per pydantic error with
    # its loc joined by dots, its type and its message. pydantic's copy of the
    # input is not kept.
    contract_errors: list[dict[str, str]] = field(default_factory=list)
    contract_error_count: int = 0

    def issue_codes(self) -> list[str]:
        return [entry.code for entry in self.issues]


def chain_table_name(step_index: int, name: str) -> str:
    return f"chain.s{step_index}_{name}"


def step_context(
    base: ContextPackage, materialized: list[Materialized]
) -> ContextPackage:
    """The base context plus one table per relation materialized so far."""

    tables = list(base.tables)
    for relation in materialized:
        tables.append(
            TableDecl(
                name=relation.table,
                columns=[
                    ColumnDecl(name=c.name, type=c.type, nullable=c.nullable)
                    for c in relation.columns
                ],
            )
        )
    return ContextPackage(
        context_id=base.context_id,
        synthetic=base.synthetic,
        source_attribution=base.source_attribution,
        tables=tables,
        notes=list(base.notes),
    )


def project_to_plan(candidate: dict[str, Any]) -> dict[str, Any]:
    """Final-step projection: drop the chain fields, restore the v1 version tag."""

    projection = {
        key: value
        for key, value in candidate.items()
        if key not in ("continuation", "materialize", "schema_version")
    }
    projection["schema_version"] = PLAN_SCHEMA_VERSION
    return projection


def derive_schemas(
    nodes: list[PlanNode],
    generation_input: GenerationInput,
    context: ContextPackage,
) -> dict[str, list[DerivedColumn]]:
    """Per-node output schemas of a step that already passed validation."""

    literals = allowed_literal_domains(generation_input)
    ranges = allowed_comparison_ranges(generation_input)
    schemas: dict[str, list[DerivedColumn]] = {}
    pending = {node.node_id: node for node in nodes}
    while pending:
        progressed = False
        for node_id in list(pending):
            node = pending[node_id]
            if not all(ref in schemas for ref in node.inputs):
                continue
            schemas[node_id] = derive_node_schema(
                node, [schemas[ref] for ref in node.inputs], context, literals, ranges
            )
            del pending[node_id]
            progressed = True
        if not progressed:
            raise OperatorError("REF_MISSING", "nodes", "node inputs never resolve")
    return schemas


def _issue(code: str, path: str, message: str) -> ValidationIssue:
    return ValidationIssue(code=code, path=path, message=message)


def _contract_issues(step: ChainStep) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    if step.disposition != "generate":
        if step.continuation is not None:
            issues.append(_issue(
                "CONTINUATION_ON_DECISION", "continuation",
                "clarify/reject cannot carry a continuation"))
        if step.nodes or step.outputs or step.materialize:
            issues.append(_issue(
                "DECISION_PAYLOAD", "$",
                "clarify/reject cannot carry nodes, outputs or materialize"))
        if step.reason is None:
            issues.append(_issue(
                "REASON_MISSING", "reason", "clarify/reject require a reason"))
        return issues
    if step.reason is not None:
        issues.append(_issue(
            "REASON_ON_GENERATE", "reason", "generate cannot carry a decision reason"))
    if not step.nodes:
        issues.append(_issue("NODES_MISSING", "nodes", "generate requires nodes"))
    if step.continuation is None:
        issues.append(_issue(
            "CONTINUATION_MISSING", "continuation",
            "generate requires continuation continue or final"))
    elif step.continuation == "continue":
        if step.outputs:
            issues.append(_issue(
                "OUTPUTS_ON_CONTINUE", "outputs",
                "a continue step binds no outputs"))
        if not 1 <= len(step.materialize) <= MATERIALIZE_MAX:
            issues.append(_issue(
                "MATERIALIZE_COUNT", "materialize",
                f"a continue step materializes 1..{MATERIALIZE_MAX} relation(s), "
                f"got {len(step.materialize)}"))
    else:
        if step.materialize:
            issues.append(_issue(
                "MATERIALIZE_ON_FINAL", "materialize",
                "a final step materializes nothing"))
        if not step.outputs:
            issues.append(_issue(
                "OUTPUTS_MISSING", "outputs", "a final step binds the outputs"))
    return issues


def validate_step(
    candidate: object,
    generation_input: GenerationInput,
    context: ContextPackage,
    *,
    step_index: int,
    step_budget: int = STEP_BUDGET,
) -> StepValidation:
    """Validate one step reply against the case and the step's context."""

    if not isinstance(candidate, dict):
        return StepValidation(
            False, None, "contract",
            [_issue("SCHEMA_INVALID", "$", "step is not a JSON object")],
        )
    try:
        step = ChainStep.model_validate(candidate)
    except ValidationError as exc:
        errors = exc.errors()
        kinds = sorted({str(error["type"]) for error in errors})
        return StepValidation(
            False, None, "contract",
            [_issue(
                "SCHEMA_INVALID", "$",
                f"step failed contract validation: {len(errors)} errors; "
                f"types: {', '.join(kinds[:8])}",
            )],
            contract_errors=[
                {
                    "loc": ".".join(str(part) for part in error["loc"]),
                    "type": str(error["type"]),
                    "msg": str(error["msg"]),
                }
                for error in errors
            ],
            contract_error_count=len(errors),
        )
    kind = step.continuation if step.disposition == "generate" else step.disposition
    issues = _contract_issues(step)
    if issues:
        return StepValidation(False, kind, "contract", issues, step=step)
    if step.disposition != "generate":
        return StepValidation(True, kind, "ok", step=step)

    if step.continuation == "final":
        projection = project_to_plan(candidate)
        result = validate_candidate(projection, generation_input, context)
        if not result.valid:
            return StepValidation(
                False, kind, "validation", list(result.issues),
                step=step, projection=projection,
            )
        schemas = derive_schemas(step.nodes, generation_input, context)
        return StepValidation(
            True, kind, "ok", step=step, projection=projection, schemas=schemas
        )

    # continue step
    decl = step.materialize[0]
    node_ids = {node.node_id for node in step.nodes}
    if step_index >= step_budget:
        issues.append(_issue(
            "STEP_BUDGET_EXCEEDED", "continuation",
            f"step {step_index} of {step_budget} must be final"))
    for node in step.nodes:
        if node.op in TEXT_OPS:
            issues.append(_issue(
                "CONTINUE_TEXT_OP", f"nodes[{node.node_id}]",
                "summarize/synthesize may only appear in the final step"))
    if decl.from_node not in node_ids:
        issues.append(_issue(
            "MATERIALIZE_FROM_UNKNOWN", "materialize[0].from",
            "materialize.from does not resolve to a node"))
        return StepValidation(False, kind, "validation", issues, step=step)

    projection = project_to_plan(candidate)
    projection["outputs"] = [
        {"name": _ROOT_NEED, "from": decl.from_node, "field": _ROOT_FIELD,
         "nullable": False}
    ]
    root_input = generation_input.model_copy(update={
        "output_needs": [OutputNeed(
            name=_ROOT_NEED,
            description="reachability root of a continue step",
            format="text",
            nullable=True,
        )]
    })
    result = validate_candidate(projection, root_input, context)
    issues.extend(
        entry for entry in result.issues if not entry.path.startswith("outputs")
    )
    if issues:
        return StepValidation(
            False, kind, "validation", issues, step=step, projection=projection
        )
    schemas = derive_schemas(step.nodes, generation_input, context)
    columns = schemas[decl.from_node]
    if len(columns) > MATERIALIZE_MAX_COLUMNS:
        return StepValidation(
            False, kind, "validation",
            [_issue("MATERIALIZE_TOO_WIDE", "materialize[0]",
                    f"materialized relation has {len(columns)} columns")],
            step=step, projection=projection,
        )
    return StepValidation(
        True, kind, "ok", step=step, projection=projection, schemas=schemas,
        materialized=Materialized(step_index, decl.name, decl.from_node, list(columns)),
    )


__all__ = [
    "ChainStep",
    "MATERIALIZE_MAX",
    "Materialized",
    "MaterializeDecl",
    "STEP_BUDGET",
    "STEP_SCHEMA_VERSION",
    "StepValidation",
    "TEXT_OPS",
    "chain_table_name",
    "derive_schemas",
    "project_to_plan",
    "step_context",
    "validate_step",
]
