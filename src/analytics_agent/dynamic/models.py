"""Versioned strict contracts for the dynamic planning tranche.

Contracts implemented here (approved plan r2 sections 2/3/5, r3 A1/A3,
r4 B2/B3):

- ``dynamic-plan/v1`` typed logical DAG candidates;
- ``generation-input/v1`` generation-side case inputs (no evaluator content);
- ``dynamic-context/v1`` neutral schema packages;
- ``dynamic-operators/v1`` typed operator parameter models (derivation and
  typing rules live in ``analytics_agent.dynamic.operators``);
- validation-issue, transport-trace, planner-config and planner-outcome
  contracts.

Trust boundaries (plan r2 section 2):

- ``StrictContract`` uses ``extra="forbid"`` plus ``strict=True`` so numeric
  strings, bool-as-int, tuple-for-list and other silent coercion are rejected
  at parse time.  The only intentional widening is int->float on explicitly
  annotated trusted-config float fields.
- Public boundaries revalidate every model instance via :func:`revalidate`,
  reconstructing from ``model_dump`` so ``model_construct``/``model_copy``
  bypass history with forged values cannot be trusted.
- :func:`frozen_snapshot` detaches nested mutable data through canonical
  bytes before hashing; post-hoc mutation can never diverge recorded hashes.
- Intended nullable fields are explicit ``X | None``; a null anywhere else is
  a validation error.

This module defines contracts only.  No existing analytics-agent model is
modified.  Logical-DAG only: nothing here executes SQL or business workflows.
"""

from __future__ import annotations

import base64
import binascii
import datetime as _dt
import hashlib
import re
from typing import Annotated, Any, Literal, Union

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from analytics_agent.catalog.canonical import (
    assert_json_safe,
    canonical_json_bytes,
    loads_strict,
)

# ---------------------------------------------------------------------------
# Frozen prototype limits (plan r2 section 6; r3 A3 neutral envelope)
# ---------------------------------------------------------------------------

MAX_INPUT_BYTES = 512 * 1024
MAX_REPORT_BYTES = 1024 * 1024
MAX_NODES = 64
MAX_EXPR_DEPTH = 16
MAX_EXPR_NODES = 64
MAX_DIAGNOSTICS = 64
MAX_PREDICATES = 8
MAX_PROJECT_COLUMNS = 32
MAX_DERIVE_COLUMNS = 16
MAX_GROUP_BY = 8
MAX_MEASURES = 16
MAX_JOIN_KEYS = 8
MAX_SUMMARIZE_FIELDS = 8
MAX_SORT_KEYS = 4
MAX_LIMIT_COUNT = 10000
MAX_OUTPUTS = 16
MAX_UNSUPPORTED = 16
NEUTRAL_NUMERIC_ENVELOPE = (-1000.0, 1000.0)

_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX64_PATTERN = r"^[0-9a-f]{64}$"
# Digest of zero observed bytes: a complete empty wire may record either no
# digest (the current producer) or this exact digest; neither is normalized.
ZERO_BYTE_SHA256 = hashlib.sha256(b"").hexdigest()

# Grammar patterns (positional, payload-free).  Table names may carry the
# sanitized projection's quoting verbatim (e.g. demo."fact_news-metadata");
# names are identifiers to us, never SQL text, and no SQL is emitted here.
NAME_CONTEXT_ID = r"^[a-z][a-z0-9-]{0,31}$"
NAME_CASE_ID = r"^[a-z0-9][a-z0-9._-]{0,62}$"
NAME_NODE_ID = r"^[a-z0-9][a-z0-9_-]{0,63}$"
NAME_TABLE_OR_COLUMN = r'^[A-Za-z_][A-Za-z0-9_."-]{0,127}$'
NAME_DERIVED_COLUMN = r"^[A-Za-z_][A-Za-z0-9_]{0,63}$"
NAME_NEED = r"^[a-z][a-z0-9_]{0,63}$"
NAME_ALLOWED_INPUT = r"^[a-z][a-z0-9_]{0,63}$"


class StrictContract(BaseModel):
    """Strict typed contract: no extra fields, no silent coercion."""

    model_config = ConfigDict(extra="forbid", strict=True, populate_by_name=True)


# ---------------------------------------------------------------------------
# Boundary helpers (plan r2 section 2.3/2.4)
# ---------------------------------------------------------------------------


def revalidate(value: object, model: type[BaseModel]) -> BaseModel:
    """Reconstruct and revalidate *value* as *model* at a public boundary.

    Model instances are dumped and reparsed, so instances built through
    ``model_construct`` or mutated via ``model_copy(update=...)`` with forged
    values are rejected exactly like raw untrusted input.  Raw values must be
    JSON-safe.  Raises ``pydantic.ValidationError`` (or
    ``CanonicalizationError``) on invalid input; never trusts prior history.
    """

    if isinstance(value, BaseModel):
        # warnings=False: dumping an unvalidated instance is the whole point
        # here (model_construct bypass), so serializer warnings are noise.
        raw = value.model_dump(mode="python", warnings=False)
    else:
        raw = value
    assert_json_safe(raw)
    return model.model_validate(raw)


def frozen_snapshot(value: object) -> Any:
    """Return a detached, canonical copy of *value* for hashing/inspection.

    The value round-trips through canonical JSON bytes, so nested mutable
    data cannot later diverge from hashes recorded over the snapshot.  Raw
    non-JSON-safe input raises ``CanonicalizationError``.
    """

    if isinstance(value, BaseModel):
        raw = value.model_dump(mode="python", warnings=False)
    else:
        raw = value
    return loads_strict(canonical_json_bytes(raw).decode("utf-8"))


def snapshot_sha256(value: object) -> str:
    """Canonical SHA-256 hex digest over the frozen snapshot of *value*."""

    return hashlib.sha256(
        canonical_json_bytes(frozen_snapshot(value))
    ).hexdigest()


def is_hex64(value: object) -> bool:
    return isinstance(value, str) and _HEX64_RE.fullmatch(value) is not None


# ---------------------------------------------------------------------------
# Scalar typing (plan r2 section 3.1)
# ---------------------------------------------------------------------------

ValueType = Literal["text", "integer", "number", "boolean", "timestamp", "date"]
ColumnType = Literal[
    "text", "integer", "number", "boolean", "timestamp", "date", "json"
]
OutputFormat = Literal["text", "number", "integer", "boolean", "list", "json"]

ScalarValue = Union[int, float, str, bool]


def scalar_matches_value_type(value: object, value_type: str) -> bool:
    """Exact scalar/type correspondence; no cross-type coercion."""

    if value_type == "integer":
        return type(value) is int
    if value_type == "number":
        return type(value) in (int, float)
    if value_type == "text":
        return type(value) is str
    if value_type == "boolean":
        return type(value) is bool
    if value_type == "timestamp":
        if type(value) is not str or _TIMESTAMP_RE.fullmatch(value) is None:
            return False
        try:
            _dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")  # type: ignore[arg-type]
        except ValueError:
            return False
        return True
    if value_type == "date":
        if type(value) is not str or _DATE_RE.fullmatch(value) is None:
            return False
        try:
            _dt.datetime.strptime(value, "%Y-%m-%d")  # type: ignore[arg-type]
        except ValueError:
            return False
        return True
    return False


# ---------------------------------------------------------------------------
# Context packages (plan r2 section 5; SCHEMA-REFERENCE projection)
# ---------------------------------------------------------------------------


class ColumnDecl(StrictContract):
    name: str = Field(pattern=NAME_TABLE_OR_COLUMN)
    type: ColumnType
    nullable: bool


class TableDecl(StrictContract):
    name: str = Field(pattern=NAME_TABLE_OR_COLUMN)
    columns: list[ColumnDecl] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def require_unique_columns(self) -> "TableDecl":
        names = [column.name for column in self.columns]
        if len(names) != len(set(names)):
            raise ValueError("table columns must be unique")
        return self


class ContextPackage(StrictContract):
    schema_version: Literal["dynamic-context/v1"] = "dynamic-context/v1"
    context_id: str = Field(pattern=NAME_CONTEXT_ID)
    synthetic: bool
    source_attribution: str = Field(min_length=1, max_length=2000)
    tables: list[TableDecl] = Field(min_length=1, max_length=16)
    notes: list[Annotated[str, Field(min_length=1, max_length=1000)]] = Field(
        default_factory=list, max_length=16
    )

    @model_validator(mode="after")
    def require_unique_tables(self) -> "ContextPackage":
        names = [table.name for table in self.tables]
        if len(names) != len(set(names)):
            raise ValueError("context tables must be unique")
        return self

    def table(self, name: str) -> TableDecl | None:
        for table in self.tables:
            if table.name == name:
                return table
        return None


# ---------------------------------------------------------------------------
# Allowed inputs and output needs (plan r2 section 5.1)
# ---------------------------------------------------------------------------


class LiteralListBinding(StrictContract):
    kind: Literal["literal_list"]
    values: list[ScalarValue] = Field(min_length=1, max_length=64)


class ScalarBinding(StrictContract):
    kind: Literal["scalar"]
    value: ScalarValue


class RangeBinding(StrictContract):
    kind: Literal["range"]
    lo: ScalarValue
    hi: ScalarValue


AllowedBinding = Annotated[
    Union[LiteralListBinding, ScalarBinding, RangeBinding],
    Field(discriminator="kind"),
]


class AllowedInput(StrictContract):
    name: str = Field(pattern=NAME_ALLOWED_INPUT)
    type: ValueType
    binding: AllowedBinding

    @model_validator(mode="after")
    def require_binding_type_consistency(self) -> "AllowedInput":
        kind = self.binding.kind
        if kind == "literal_list":
            for value in self.binding.values:  # type: ignore[attr-defined]
                if not scalar_matches_value_type(value, self.type):
                    raise ValueError("literal_list value does not match type")
        elif kind == "scalar":
            value = self.binding.value  # type: ignore[attr-defined]
            if not scalar_matches_value_type(value, self.type):
                raise ValueError("scalar value does not match type")
        else:
            if self.type not in ("integer", "number", "timestamp", "date"):
                raise ValueError("range bindings require comparable types")
            lo = self.binding.lo  # type: ignore[attr-defined]
            hi = self.binding.hi  # type: ignore[attr-defined]
            if not scalar_matches_value_type(lo, self.type) or not (
                scalar_matches_value_type(hi, self.type)
            ):
                raise ValueError("range endpoints do not match type")
            if lo > hi:  # type: ignore[operator]
                raise ValueError("range lo must not exceed hi")
        return self


class OutputNeed(StrictContract):
    name: str = Field(pattern=NAME_NEED)
    description: str = Field(min_length=1, max_length=1000)
    format: OutputFormat
    nullable: bool


class HumanReview(StrictContract):
    """Case-level human review is pinned pending for this tranche (r3 A5)."""

    status: Literal["pending"] = "pending"
    reviewer: None = None
    reviewed_at: None = None
    decision: None = None


class DynamicPolicy(StrictContract):
    policy_version: Literal["privacy-v0.2"] = "privacy-v0.2"
    execution_domain: Literal["LOCAL_TRUSTED"] = "LOCAL_TRUSTED"
    forbidden_capabilities: list[Annotated[str, Field(min_length=1, max_length=64)]] = Field(
        default_factory=lambda: ["external_network", "shell", "host_path"],
        max_length=16,
    )


class GenerationInput(StrictContract):
    """Generation-side case input; never contains evaluator content."""

    schema_version: Literal["generation-input/v1"] = "generation-input/v1"
    case_id: str = Field(pattern=NAME_CASE_ID)
    request: str = Field(min_length=1, max_length=8000)
    context_ref: str = Field(pattern=NAME_CONTEXT_ID)
    allowed_inputs: list[AllowedInput] = Field(
        default_factory=list, max_length=32
    )
    output_needs: list[OutputNeed] = Field(min_length=1, max_length=MAX_OUTPUTS)
    policy: DynamicPolicy
    split: Literal["dev"] = "dev"
    retrieval_eligible: Literal[False] = False
    annotation_status: Literal["draft_by_agent"] = "draft_by_agent"
    human_review: HumanReview = Field(default_factory=HumanReview)
    source_attribution: str = Field(min_length=1, max_length=2000)

    @model_validator(mode="after")
    def require_unique_names(self) -> "GenerationInput":
        input_names = [entry.name for entry in self.allowed_inputs]
        if len(input_names) != len(set(input_names)):
            raise ValueError("allowed_inputs names must be unique")
        need_names = [need.name for need in self.output_needs]
        if len(need_names) != len(set(need_names)):
            raise ValueError("output_needs names must be unique")
        return self


# ---------------------------------------------------------------------------
# Typed expressions (plan r2 section 3.2; r3 A3 null semantics)
# ---------------------------------------------------------------------------


class ExprLiteral(StrictContract):
    kind: Literal["literal"]
    value_type: ValueType
    value: ScalarValue

    @model_validator(mode="after")
    def require_value_type_match(self) -> "ExprLiteral":
        if not scalar_matches_value_type(self.value, self.value_type):
            raise ValueError("literal value does not match value_type")
        return self


class ExprColumn(StrictContract):
    kind: Literal["column"]
    name: str = Field(min_length=1, max_length=128)


class ExprBinary(StrictContract):
    kind: Literal["binary"]
    operator: Literal[
        "add", "subtract", "multiply", "divide",
        "eq", "ne", "lt", "le", "gt", "ge", "and", "or",
    ]
    operands: list["TypedExpr"] = Field(min_length=2, max_length=2)


class ExprIsNull(StrictContract):
    kind: Literal["is_null"]
    operand: ExprColumn


class ExprCoalesce(StrictContract):
    kind: Literal["coalesce"]
    operands: list["TypedExpr"] = Field(min_length=2, max_length=8)


TypedExpr = Annotated[
    Union[ExprLiteral, ExprColumn, ExprBinary, ExprIsNull, ExprCoalesce],
    Field(discriminator="kind"),
]

ExprBinary.model_rebuild()
ExprCoalesce.model_rebuild()


# ---------------------------------------------------------------------------
# Operator parameter contracts (plan r2 section 3.3; r3 A3)
# ---------------------------------------------------------------------------


class ScanParams(StrictContract):
    op: Literal["scan"]
    table: str = Field(min_length=1, max_length=128)
    columns: list[Annotated[str, Field(min_length=1, max_length=128)]] | None = Field(
        default=None, min_length=1, max_length=64
    )

    @model_validator(mode="after")
    def require_unique_columns(self) -> "ScanParams":
        if self.columns is not None and len(set(self.columns)) != len(self.columns):
            raise ValueError("scan columns must be unique")
        return self


class FilterPredicate(StrictContract):
    column: str = Field(min_length=1, max_length=128)
    op: Literal["eq", "ne", "in", "not_in", "lt", "le", "gt", "ge", "between"]
    value: ScalarValue | None = None
    values: list[ScalarValue] | None = Field(default=None, min_length=1, max_length=64)

    @model_validator(mode="after")
    def require_value_shape(self) -> "FilterPredicate":
        single = {"eq", "ne", "lt", "le", "gt", "ge"}
        multi = {"in", "not_in"}
        if self.op in single:
            if self.value is None or self.values is not None:
                raise ValueError("single-value predicate requires value only")
        elif self.op in multi:
            if self.values is None or self.value is not None:
                raise ValueError("multi-value predicate requires values only")
        else:  # between
            if self.values is None or len(self.values) != 2 or self.value is not None:
                raise ValueError("between predicate requires exactly two values")
        return self


class FilterParams(StrictContract):
    op: Literal["filter"]
    predicates: list[FilterPredicate] = Field(
        min_length=1, max_length=MAX_PREDICATES
    )


class ProjectParams(StrictContract):
    op: Literal["project"]
    columns: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(
        min_length=1, max_length=MAX_PROJECT_COLUMNS
    )
    rename: dict[str, str] | None = Field(default=None)

    @model_validator(mode="after")
    def require_rename_shape(self) -> "ProjectParams":
        if self.rename is not None:
            for old in self.rename:
                if old not in self.columns:
                    raise ValueError("rename key must be a selected column")
            if len(set(self.rename.values())) != len(self.rename):
                raise ValueError("rename targets must be injective")
        return self


class DerivedColumnDecl(StrictContract):
    name: str = Field(pattern=NAME_DERIVED_COLUMN)
    declared_type: ColumnType
    expr: TypedExpr


class DeriveParams(StrictContract):
    op: Literal["derive"]
    columns: list[DerivedColumnDecl] = Field(
        min_length=1, max_length=MAX_DERIVE_COLUMNS
    )

    @model_validator(mode="after")
    def require_unique_names(self) -> "DeriveParams":
        names = [column.name for column in self.columns]
        if len(names) != len(set(names)):
            raise ValueError("derived column names must be unique")
        return self


class SortKey(StrictContract):
    column: str = Field(min_length=1, max_length=128)
    direction: Literal["asc", "desc"]


class SortParams(StrictContract):
    op: Literal["sort"]
    keys: list[SortKey] = Field(min_length=1, max_length=MAX_SORT_KEYS)

    @model_validator(mode="after")
    def require_unique_key_columns(self) -> "SortParams":
        columns = [key.column for key in self.keys]
        if len(columns) != len(set(columns)):
            raise ValueError("sort key columns must be unique")
        return self


class LimitParams(StrictContract):
    op: Literal["limit"]
    count: int = Field(ge=0, le=MAX_LIMIT_COUNT)


class AggregateMeasure(StrictContract):
    name: str = Field(pattern=NAME_DERIVED_COLUMN)
    func: Literal["sum", "min", "max", "count", "count_distinct", "first", "last"]
    column: str | None = Field(default=None, min_length=1, max_length=128)
    declared_type: ColumnType
    order_by: list[SortKey] | None = Field(
        default=None, min_length=1, max_length=MAX_SORT_KEYS
    )

    @model_validator(mode="after")
    def require_measure_shape(self) -> "AggregateMeasure":
        if self.func == "count":
            # count = row count (no column) or non-null count (with column).
            if self.order_by is not None:
                raise ValueError("count cannot carry order_by")
        else:
            if self.column is None:
                raise ValueError("non-count measures require a column")
            if self.func in ("first", "last") and self.order_by is None:
                raise ValueError("first/last require order_by")
            if self.func not in ("first", "last") and self.order_by is not None:
                raise ValueError("only first/last may carry order_by")
        return self


class AggregateParams(StrictContract):
    op: Literal["aggregate"]
    group_by: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(
        default_factory=list, max_length=MAX_GROUP_BY
    )
    measures: list[AggregateMeasure] = Field(
        min_length=1, max_length=MAX_MEASURES
    )

    @model_validator(mode="after")
    def require_unique_group_by(self) -> "AggregateParams":
        if len(set(self.group_by)) != len(self.group_by):
            raise ValueError("group_by columns must be unique")
        names = [measure.name for measure in self.measures]
        if len(names) != len(set(names)):
            raise ValueError("measure names must be unique")
        overlap = set(names) & set(self.group_by)
        if overlap:
            raise ValueError("measure names must not collide with group_by")
        return self


class JoinKey(StrictContract):
    left_column: str = Field(min_length=1, max_length=128)
    right_column: str = Field(min_length=1, max_length=128)


class JoinParams(StrictContract):
    op: Literal["join"]
    how: Literal["inner", "left"]
    keys: list[JoinKey] = Field(min_length=1, max_length=MAX_JOIN_KEYS)
    right_aliases: dict[str, str] | None = Field(default=None)
    missing_flag: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def require_left_join_only_missing_flag(self) -> "JoinParams":
        if self.missing_flag is not None and self.how != "left":
            raise ValueError("missing_flag requires a left join")
        return self


class SummarizeField(StrictContract):
    name: str = Field(pattern=NAME_DERIVED_COLUMN)
    type: Literal["text", "json"]


class SummarizeParams(StrictContract):
    op: Literal["summarize"]
    instruction: str = Field(min_length=1, max_length=4000)
    output_fields: list[SummarizeField] = Field(
        min_length=1, max_length=MAX_SUMMARIZE_FIELDS
    )

    @model_validator(mode="after")
    def require_unique_fields(self) -> "SummarizeParams":
        names = [field.name for field in self.output_fields]
        if len(names) != len(set(names)):
            raise ValueError("output field names must be unique")
        return self


class SynthesizeParams(SummarizeParams):
    op: Literal["synthesize"]


OperatorParams = Annotated[
    Union[
        ScanParams,
        FilterParams,
        ProjectParams,
        DeriveParams,
        SortParams,
        LimitParams,
        AggregateParams,
        JoinParams,
        SummarizeParams,
        SynthesizeParams,
    ],
    Field(discriminator="op"),
]

NodeOp = Literal[
    "scan", "filter", "project", "derive", "sort", "limit",
    "aggregate", "join", "summarize", "synthesize",
]


class PlanNode(StrictContract):
    node_id: str = Field(pattern=NAME_NODE_ID)
    op: NodeOp
    inputs: list[Annotated[str, Field(min_length=1, max_length=64)]] = Field(
        default_factory=list, max_length=4
    )
    params: OperatorParams

    @model_validator(mode="after")
    def require_matching_params_tag(self) -> "PlanNode":
        if self.params.op != self.op:
            raise ValueError("node op and params op must match")
        if self.op == "scan" and self.inputs:
            raise ValueError("scan takes no inputs")
        return self


# ---------------------------------------------------------------------------
# Dynamic plan (plan r2 section 5.2)
# ---------------------------------------------------------------------------


class PlanOutput(StrictContract):
    model_config = ConfigDict(
        extra="forbid", strict=True, populate_by_name=True, serialize_by_alias=True
    )
    name: str = Field(min_length=1, max_length=64)
    from_node: str = Field(alias="from", min_length=1, max_length=64)
    field: str = Field(min_length=1, max_length=128)
    nullable: bool


class DynamicPlan(StrictContract):
    """Typed logical workflow DAG candidate (``dynamic-plan/v1``).

    A ``generate`` plan must be a complete graph/output (non-empty nodes and
    outputs, no reason); ``clarify``/``reject`` carry no executable payload and
    require a reason.  ``unsupported``/``unresolved`` keep representation gaps
    explicit on any disposition; nothing is silently weakened.
    """

    schema_version: Literal["dynamic-plan/v1"] = "dynamic-plan/v1"
    disposition: Literal["generate", "clarify", "reject"]
    reason: str | None = Field(default=None, min_length=1, max_length=4000)
    nodes: list[PlanNode] = Field(default_factory=list, max_length=MAX_NODES)
    outputs: list[PlanOutput] = Field(default_factory=list, max_length=MAX_OUTPUTS)
    unsupported: list[Annotated[str, Field(min_length=1, max_length=500)]] = Field(
        default_factory=list, max_length=MAX_UNSUPPORTED
    )
    unresolved: list[Annotated[str, Field(min_length=1, max_length=500)]] = Field(
        default_factory=list, max_length=MAX_UNSUPPORTED
    )
    private_scope: Literal["private", "local"] = "private"

    @model_validator(mode="after")
    def enforce_disposition_payload_rules(self) -> "DynamicPlan":
        if self.disposition == "generate":
            if not self.nodes or not self.outputs:
                raise ValueError(
                    "generate requires non-empty nodes and outputs"
                )
            if self.reason is not None:
                raise ValueError("generate cannot carry a decision reason")
        else:
            if self.nodes or self.outputs:
                raise ValueError(
                    "clarify/reject cannot carry nodes or outputs"
                )
            if self.reason is None:
                raise ValueError("clarify/reject require a reason")
        return self


# ---------------------------------------------------------------------------
# Derived schemas and validation results (plan r2 section 6)
# ---------------------------------------------------------------------------


class DerivedColumn(StrictContract):
    name: str = Field(pattern=NAME_TABLE_OR_COLUMN)
    type: ColumnType
    nullable: bool


class ValidationIssue(StrictContract):
    code: str = Field(min_length=1, max_length=64)
    path: str = Field(min_length=1, max_length=256)
    message: str = Field(min_length=1, max_length=300)


class DynamicValidationResult(StrictContract):
    """Structural/policy validity only; no semantic or admission claim."""

    schema_version: Literal["dynamic-validation/v1"] = "dynamic-validation/v1"
    valid: bool
    disposition: Literal["generate", "clarify", "reject"] | None = None
    issues: list[ValidationIssue] = Field(
        default_factory=list, max_length=MAX_DIAGNOSTICS
    )
    candidate_sha256: str | None = None


# ---------------------------------------------------------------------------
# Transport trace and planner contracts (plan r2 section 7; r3 A2; r4 B1/B3)
# ---------------------------------------------------------------------------


class TransportTrace(StrictContract):
    """Trusted provenance for one generation call.

    Raw hashes exist only for bytes actually received by the local HTTP
    client; dict-only adapters record ``unavailable`` raw state and raw hashes
    are never invented from reserialization (r3 A2/r4 B3).  Layered
    completeness states (r6 A2/r7 C3): ``wire_state`` distinguishes an
    observed-prefix read (``incomplete``) from a full body (``complete``) so a
    prefix hash cannot masquerade as a full-response hash;
    ``content_state`` separates extraction from JSON parsing — a fully
    extracted content hash is preserved even when parsing fails.

    The validator enforces *necessary* (not sufficient) trace-local rules
    (R2-03): hash syntax, wire/content observation consistency and the two
    legal ``unavailable`` forms.  ``available`` implies complete wire plus
    extracted content, but the converse does not hold — a complete+extracted
    observation may still be ``partial`` when the call itself failed (the
    trace carries no ``ok``; success/failure correlation lives on the
    attempt).
    """

    adapter_kind: Literal["local_http", "injected", "fake", "other"]
    raw_wire_sha256: str | None = Field(default=None, pattern=_HEX64_PATTERN)
    raw_content_sha256: str | None = Field(default=None, pattern=_HEX64_PATTERN)
    raw_state: Literal["available", "partial", "unavailable"] = "unavailable"
    wire_state: Literal["unavailable", "incomplete", "complete"] | None = None
    wire_bytes_observed: int | None = Field(default=None, ge=0)
    content_state: Literal[
        "unavailable", "not_string", "extracted", "parse_failed"
    ] | None = None
    finish_reason: str | None = Field(default=None, min_length=1, max_length=64)
    prompt_tokens: int | None = Field(default=None, ge=0)
    completion_tokens: int | None = Field(default=None, ge=0)
    candidate_canonical_sha256: str | None = Field(
        default=None, pattern=_HEX64_PATTERN
    )
    error_code: str | None = None

    @model_validator(mode="after")
    def require_consistent_observation(self) -> "TransportTrace":
        """Necessary-only consistency rules for observed wire/content state."""

        observed = self.wire_bytes_observed or 0
        if self.wire_state is None:
            # Legacy/generic form: nothing observed, nothing claimed.
            if self.content_state is not None:
                raise ValueError("generic trace must not claim a content state")
            if self.raw_wire_sha256 is not None or self.raw_content_sha256 is not None:
                raise ValueError("generic trace must not claim raw hashes")
            if observed != 0:
                raise ValueError("generic trace must not claim observed bytes")
            if self.raw_state != "unavailable":
                raise ValueError("generic trace cannot claim a partial/available state")
        else:
            if self.content_state is None:
                raise ValueError("typed transport trace requires a content state")
            if self.wire_state == "incomplete":
                if observed < 1 or self.raw_wire_sha256 is None:
                    raise ValueError(
                        "incomplete wire requires a positive count and prefix hash"
                    )
            elif self.wire_state == "complete":
                if observed > 0 and self.raw_wire_sha256 is None:
                    raise ValueError(
                        "complete wire with observed bytes requires a wire hash"
                    )
                if observed == 0 and self.raw_wire_sha256 not in (
                    None,
                    ZERO_BYTE_SHA256,
                ):
                    raise ValueError(
                        "empty complete wire hash must be absent or the zero-byte digest"
                    )
            else:  # unavailable
                if observed != 0 or self.raw_wire_sha256 is not None:
                    raise ValueError(
                        "unavailable wire must not claim bytes or a wire hash"
                    )
        if self.content_state in ("extracted", "parse_failed"):
            if self.raw_content_sha256 is None:
                raise ValueError(
                    "extracted/parse_failed content requires a content hash"
                )
        elif self.content_state in ("unavailable", "not_string"):
            if self.raw_content_sha256 is not None:
                raise ValueError(
                    "unavailable/not_string content must not carry a content hash"
                )
        if self.raw_state == "available" and (
            self.wire_state != "complete" or self.content_state != "extracted"
        ):
            raise ValueError(
                "available raw state requires complete wire and extracted content"
            )
        if self.raw_state == "unavailable" and (
            self.wire_state not in (None, "unavailable")
            or self.content_state not in (None, "unavailable")
            or self.raw_wire_sha256 is not None
            or self.raw_content_sha256 is not None
            or observed != 0
        ):
            raise ValueError("unavailable raw state must not claim observations")
        if (
            self.wire_state == "unavailable"
            and self.content_state == "unavailable"
            and self.raw_state != "unavailable"
        ):
            raise ValueError(
                "no observed bytes or content cannot claim a partial/available state"
            )
        return self


def _trusted_float(value: object) -> float:
    if type(value) is int or type(value) is float:
        return float(value)  # type: ignore[arg-type]
    raise ValueError("expected a numeric value, not a bool or other type")


# Bounded raw-capture budget per call (bytes).  A capture bound never
# silently drops data: observed/captured counts and the truncation flags on
# ``RawCallObservation`` always disclose it, and capture truncation is never
# model truncation.
CAPTURE_BYTE_LIMIT = 64 * 1024


class GenerationObservation(StrictContract):
    """Bounded, payload-free per-call observation (live-entry slice).

    Mirrors the authoritative :class:`TransportTrace` states/hashes so a
    report can describe what was actually observed without any raw payload;
    the duplicated fields must agree with the trace (asserted in tests).
    ``finish_reason`` is retained literally — an unknown reason is not
    relabelled as a length truncation.  Returned token counts and latency
    are observational, never guessed.
    """

    wire_state: Literal["unavailable", "incomplete", "complete"]
    wire_bytes_observed: int = Field(ge=0)
    raw_wire_sha256: str | None = Field(default=None, pattern=_HEX64_PATTERN)
    content_state: Literal[
        "unavailable", "not_string", "extracted", "parse_failed"
    ]
    raw_content_sha256: str | None = Field(default=None, pattern=_HEX64_PATTERN)
    finish_reason: str | None = Field(default=None, min_length=1, max_length=64)
    prompt_tokens: int | None = Field(default=None, ge=0)
    completion_tokens: int | None = Field(default=None, ge=0)
    latency_ms: int | None = Field(default=None, ge=0)
    error_code: str | None = None
    phase: str | None = None


class RawCallObservation(StrictContract):
    """Bounded raw evidence for one call (protected capture only).

    ``wire_b64``/``content_text`` are bounded by
    :data:`CAPTURE_BYTE_LIMIT`; the observed/captured byte counts and the
    ``*_capture_truncated`` flags always disclose any bound, and the hash
    fields are of the **original** observation so a truncated capture stays
    verifiable against the authoritative trace.

    This is a checked contract, not a self-report (LE-03): the captured
    payload must actually decode — strict standard Base64 for ``wire_b64``,
    UTF-8 for ``content_text`` — to exactly the recorded captured-byte count
    and stay within the ceiling, and an **untruncated** capture must hash to
    the recorded digest (nothing is demanded for fields that are absent, and
    an absent capture claims no observation).  A truncated capture keeps its
    producer-supplied digest unverified: a truncated payload is never used to
    reconstruct the original bytes or to guess their hash, and capture
    truncation is never model truncation.
    """

    wire_b64: str | None = None
    wire_observed_bytes: int = Field(default=0, ge=0)
    wire_captured_bytes: int = Field(default=0, ge=0)
    wire_capture_truncated: bool = False
    wire_sha256_of_observed: str | None = Field(
        default=None, pattern=_HEX64_PATTERN
    )
    content_text: str | None = None
    content_observed_bytes: int = Field(default=0, ge=0)
    content_captured_bytes: int = Field(default=0, ge=0)
    content_capture_truncated: bool = False
    content_sha256_of_observed: str | None = Field(
        default=None, pattern=_HEX64_PATTERN
    )

    @model_validator(mode="after")
    def require_bound_consistency(self) -> "RawCallObservation":
        if self.wire_captured_bytes > self.wire_observed_bytes:
            raise ValueError("captured wire cannot exceed observed wire")
        if self.content_captured_bytes > self.content_observed_bytes:
            raise ValueError("captured content cannot exceed observed content")
        if self.wire_captured_bytes > CAPTURE_BYTE_LIMIT:
            raise ValueError("captured wire exceeds the capture ceiling")
        if self.content_captured_bytes > CAPTURE_BYTE_LIMIT:
            raise ValueError("captured content exceeds the capture ceiling")
        if self.wire_capture_truncated != (
            self.wire_captured_bytes < self.wire_observed_bytes
        ):
            raise ValueError(
                "wire capture truncation must match the observed/captured counts"
            )
        if self.content_capture_truncated != (
            self.content_captured_bytes < self.content_observed_bytes
        ):
            raise ValueError(
                "content capture truncation must match the observed/captured counts"
            )
        if (self.wire_b64 is None) != (self.wire_captured_bytes == 0):
            raise ValueError("wire bytes must be present exactly when captured")
        if (self.content_text is None) != (self.content_captured_bytes == 0):
            raise ValueError("content text must be present exactly when captured")
        if self.wire_observed_bytes > 0 and self.wire_sha256_of_observed is None:
            raise ValueError("observed wire requires the hash of the observation")
        if (
            self.content_observed_bytes > 0
            and self.content_sha256_of_observed is None
        ):
            raise ValueError("observed content requires the hash of the observation")
        self._require_real_payload_bytes()
        return self

    def _require_real_payload_bytes(self) -> None:
        """Captured bytes must exist, decode and (when complete) hash (LE-03)."""

        if self.wire_b64 is not None:
            try:
                decoded = base64.b64decode(
                    self.wire_b64.encode("ascii"), validate=True
                )
            except (UnicodeEncodeError, binascii.Error, ValueError):
                raise ValueError(
                    "captured wire must be strict standard Base64"
                ) from None
            if len(decoded) != self.wire_captured_bytes:
                raise ValueError(
                    "captured wire bytes disagree with the decoded payload"
                )
            if (
                not self.wire_capture_truncated
                and self.wire_sha256_of_observed is not None
                and hashlib.sha256(decoded).hexdigest()
                != self.wire_sha256_of_observed
            ):
                raise ValueError(
                    "a complete wire capture must hash to the observed digest"
                )
        if self.content_text is not None:
            try:
                encoded = self.content_text.encode("utf-8")
            except UnicodeEncodeError:
                raise ValueError(
                    "captured content must be valid UTF-8 text"
                ) from None
            if len(encoded) != self.content_captured_bytes:
                raise ValueError(
                    "captured content bytes disagree with the recorded text"
                )
            if (
                not self.content_capture_truncated
                and self.content_sha256_of_observed is not None
                and hashlib.sha256(encoded).hexdigest()
                != self.content_sha256_of_observed
            ):
                raise ValueError(
                    "a complete content capture must hash to the observed digest"
                )


class TransportClassification(StrictContract):
    """Minimal saved transport labels for one generation run (LE-02).

    Written by ``run_generate`` beside the bounded observation and inherited
    by ``run_assess`` only through the *verified* generation record.  Absent
    labels are ``None`` — unknown is never reported as fake or as live — and
    ``evidence_eligible`` is never true in this slice: a configured transport
    is configuration, not execution attestation, so promotion stays deferred.
    A live-configured entry must be a proven non-test double; the configured
    config/manifest identity hashes accompany the claim so an assessment can
    describe the same configuration without loading any other artifact.
    """

    live_configured_transport: bool | None = None
    test_double: bool | None = None
    evidence_eligible: bool = False
    config_sha256: str | None = Field(default=None, pattern=_HEX64_PATTERN)
    manifest_sha256: str | None = Field(default=None, pattern=_HEX64_PATTERN)

    @model_validator(mode="after")
    def require_honest_labels(self) -> "TransportClassification":
        if self.evidence_eligible:
            raise ValueError(
                "evidence promotion is deferred; no run in this slice is "
                "evidence eligible"
            )
        if self.live_configured_transport and self.test_double is not False:
            raise ValueError(
                "a live-configured transport requires a proven non-test double"
            )
        return self


class PlannerConfig(StrictContract):
    schema_version: Literal["dynamic-planner-config/v1"] = (
        "dynamic-planner-config/v1"
    )
    seed: int
    temperature: float = Field(ge=0.0, le=2.0)
    max_tokens: int = Field(gt=0, le=131072)
    max_nodes: int = Field(default=MAX_NODES, gt=0, le=MAX_NODES)
    max_candidate_bytes: int = Field(
        default=MAX_INPUT_BYTES, gt=0, le=MAX_INPUT_BYTES
    )
    concurrency: Literal[1] = 1
    prompt_version: str = Field(
        default="dynamic-planner/v1", min_length=1, max_length=64
    )

    @field_validator("temperature", mode="before")
    @classmethod
    def widen_temperature(cls, value: object) -> object:
        return _trusted_float(value)


class PlannerOutcome(StrictContract):
    """Serializable generation outcome; the candidate dict is the verbatim
    model output (frozen snapshot) and may echo request wording (r4 B3:
    candidate.json is protected sensitive output, never sanitized)."""

    schema_version: Literal["dynamic-planner-outcome/v1"] = (
        "dynamic-planner-outcome/v1"
    )
    case_id: str = Field(pattern=NAME_CASE_ID)
    generation_status: Literal["transport_failure", "parse_failure", "model_response"]
    disposition: Literal["generate", "clarify", "reject"] | None = None
    candidate: dict[str, Any] | None = None
    candidate_canonical_sha256: str | None = None
    prompt_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    context_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    input_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    config_snapshot: dict[str, Any]
    transport_trace: TransportTrace
    structured_output: dict[str, str] = Field(
        default_factory=lambda: dict(STRUCTURED_OUTPUT_CLAIM)
    )
    error_code: str | None = None
    observation: GenerationObservation | None = None
    # Raw evidence is carried in memory only: ``exclude=True`` keeps it out
    # of every ordinary dump (planner result, report, provenance, stdout).
    raw_observation: RawCallObservation | None = Field(default=None, exclude=True)


STRUCTURED_OUTPUT_CLAIM: dict[str, str] = {
    "requested": "json_object",
    "server_enforcement": "unverified",
    "local_validation": "strict_json_object",
}


class GenerationProvenance(StrictContract):
    """Typed v2 generation provenance — one producer/reader contract (r7 C1).

    ``run_generate`` writes exactly this record; ``run_assess`` reads and
    validates the same schema.  ``mode`` records the operation
    (fixtures|generate|assess) and ``transport_trace.adapter_kind`` records
    the transport identity — independent vocabularies (r7 C2), never
    relabeled to fit a matrix.  ``candidate_canonical_sha256`` is null for a
    failed generation with no candidate; the failure bundle is retained.
    """

    schema_version: Literal["dynamic-provenance/v2"] = "dynamic-provenance/v2"
    case_id: str = Field(pattern=NAME_CASE_ID)
    case_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    context_ref: str = Field(pattern=NAME_CONTEXT_ID)
    context_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    candidate_canonical_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    request_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    prompt_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    config_snapshot: dict[str, Any]
    mode: Literal["fixtures", "generate", "assess"]
    transport_trace: TransportTrace


class PlannerResultRecord(StrictContract):
    """One generation-result record — the bundle's ``planner_result.json``.

    Single writer/reader contract (R2-07): ``run_generate`` writes exactly
    this record and the assessment side reconstructs it strictly.  Status
    invariants follow the actual producer behavior: ``model_response``
    retains a candidate and its canonical hash with no error code, and its
    ``disposition`` may be ``None`` when the parsed object carried an
    absent/unknown disposition — that is a structurally invalid candidate
    to be scored downstream, not a missing model response.  Failure
    statuses carry a null candidate hash, an error code and no
    disposition.  No status requires any particular trace shape: genuine
    injected/fixtures successes have unavailable raw traces, and an HTTP
    content-parse failure follows a successful attempt with a
    complete-wire trace.

    The optional ``transport`` labels and ``observation`` are *soft* fields:
    a legacy record without them still validates and reads as unknown.  When
    they are present they must be internally honest — a live-configured claim
    needs the local-http trace and both configured identity hashes, and the
    observation must agree with the authoritative trace it mirrors — so a
    contradictory record is unusable rather than promotable.  These checks
    establish internal consistency and linkage only; they are not
    authentication, and a fabricated but self-consistent record is still not
    evidence.
    """

    schema_version: Literal["dynamic-planner-result/v1"] = (
        "dynamic-planner-result/v1"
    )
    case_id: str = Field(pattern=NAME_CASE_ID)
    generation_status: Literal[
        "transport_failure", "parse_failure", "model_response"
    ]
    disposition: Literal["generate", "clarify", "reject"] | None = None
    candidate_canonical_sha256: str | None = Field(
        default=None, pattern=_HEX64_PATTERN
    )
    prompt_sha256: str = Field(pattern=_HEX64_PATTERN)
    context_sha256: str = Field(pattern=_HEX64_PATTERN)
    input_sha256: str = Field(pattern=_HEX64_PATTERN)
    config_snapshot: dict[str, Any]
    transport_trace: TransportTrace
    error_code: str | None = None
    observation: GenerationObservation | None = None
    transport: TransportClassification | None = None

    @model_validator(mode="after")
    def require_status_consistency(self) -> "PlannerResultRecord":
        if self.generation_status == "model_response":
            if self.candidate_canonical_sha256 is None:
                raise ValueError("model_response requires a candidate hash")
            if self.error_code is not None:
                raise ValueError("model_response must not carry an error code")
        else:
            if self.candidate_canonical_sha256 is not None:
                raise ValueError(
                    "failed generation must not carry a candidate hash"
                )
            if self.error_code is None:
                raise ValueError("failed generation requires an error code")
            if self.disposition is not None:
                raise ValueError(
                    "failed generation must not carry a disposition"
                )
        try:
            PlannerConfig.model_validate(self.config_snapshot)
        except Exception:
            raise ValueError(
                "config snapshot must reconstruct as PlannerConfig"
            ) from None
        if self.transport is not None and self.transport.live_configured_transport:
            if self.transport_trace.adapter_kind != "local_http":
                raise ValueError(
                    "a live-configured transport requires the local-http trace"
                )
            if (
                self.transport.config_sha256 is None
                or self.transport.manifest_sha256 is None
            ):
                raise ValueError(
                    "a live-configured transport requires the configured "
                    "config/manifest identity hashes"
                )
        if self.observation is not None:
            trace = self.transport_trace
            observation = self.observation
            # The observation mirrors the trace's observed values (a generic
            # trace reads as unavailable/zero); ``error_code``, ``phase`` and
            # ``latency_ms`` are observation-level and excluded.
            if (
                observation.wire_state != (trace.wire_state or "unavailable")
                or observation.wire_bytes_observed
                != (trace.wire_bytes_observed or 0)
                or observation.raw_wire_sha256 != trace.raw_wire_sha256
                or observation.content_state
                != (trace.content_state or "unavailable")
                or observation.raw_content_sha256 != trace.raw_content_sha256
                or observation.finish_reason != trace.finish_reason
                or observation.prompt_tokens != trace.prompt_tokens
                or observation.completion_tokens != trace.completion_tokens
            ):
                raise ValueError(
                    "the observation must agree with the authoritative "
                    "transport trace"
                )
        return self


__all__ = [
    "MAX_INPUT_BYTES",
    "MAX_REPORT_BYTES",
    "MAX_NODES",
    "MAX_EXPR_DEPTH",
    "MAX_EXPR_NODES",
    "MAX_DIAGNOSTICS",
    "NEUTRAL_NUMERIC_ENVELOPE",
    "AggregateMeasure",
    "AggregateParams",
    "AllowedBinding",
    "AllowedInput",
    "ColumnDecl",
    "ContextPackage",
    "DerivedColumn",
    "DerivedColumnDecl",
    "DeriveParams",
    "DynamicPlan",
    "DynamicPolicy",
    "DynamicValidationResult",
    "ExprBinary",
    "ExprCoalesce",
    "ExprColumn",
    "ExprIsNull",
    "ExprLiteral",
    "FilterParams",
    "FilterPredicate",
    "GenerationInput",
    "GenerationProvenance",
    "HumanReview",
    "JoinKey",
    "JoinParams",
    "LimitParams",
    "OutputNeed",
    "PlanNode",
    "PlanOutput",
    "ProjectParams",
    "RangeBinding",
    "ScalarBinding",
    "LiteralListBinding",
    "ScanParams",
    "SortKey",
    "SortParams",
    "StrictContract",
    "STRUCTURED_OUTPUT_CLAIM",
    "SummarizeField",
    "SummarizeParams",
    "SynthesizeParams",
    "TableDecl",
    "TransportTrace",
    "TypedExpr",
    "ValidationIssue",
    "frozen_snapshot",
    "is_hex64",
    "revalidate",
    "scalar_matches_value_type",
    "snapshot_sha256",
    "CAPTURE_BYTE_LIMIT",
    "GenerationObservation",
    "PlannerConfig",
    "PlannerOutcome",
    "PlannerResultRecord",
    "RawCallObservation",
    "TransportClassification",
]