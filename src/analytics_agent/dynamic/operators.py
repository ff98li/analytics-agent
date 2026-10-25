"""Typed operator vocabulary and schema derivation for ``dynamic-operators/v1``.

Implements the approved plan r2 section 3: the finite operator set
(scan/filter/project/derive/sort/limit/aggregate/join/summarize/synthesize),
exact typing and nullability derivation, bounded TypedExpr typing (r3 A3 null
semantics), and the neutral numeric-literal envelope (r3 A3).

Column derivation is declarative only.  Nothing here evaluates data, emits
SQL, or executes anything: unknown post-transform columns and type
mismatches are returned as issues, never repaired.
"""

from __future__ import annotations

from typing import Any

from analytics_agent.dynamic.models import (
    AggregateMeasure,
    ContextPackage,
    DerivedColumn,
    ExprBinary,
    ExprCoalesce,
    ExprColumn,
    ExprIsNull,
    ExprLiteral,
    FilterPredicate,
    MAX_EXPR_DEPTH,
    MAX_EXPR_NODES,
    NEUTRAL_NUMERIC_ENVELOPE,
    PlanNode,
    ScalarValue,
    ValidationIssue,
    scalar_matches_value_type,
)

_NUMERIC_TYPES = {"number", "integer"}
_COMPARABLE_TYPES = {"text", "integer", "number", "timestamp", "date"}
_EQ_NE_TYPES = {"text", "integer", "number", "boolean", "timestamp", "date"}
_OUTPUT_FIELD_TYPES = {"text", "json"}
_OUTPUT_FORMAT_COMPAT: dict[str, set[str]] = {
    "text": {"text"},
    "number": {"number", "integer"},
    "integer": {"integer"},
    "boolean": {"boolean"},
    "list": {"json"},
    "json": {"json"},
}


class OperatorError(ValueError):
    """Payload-free operator/typing failure; never echoes candidate values."""

    def __init__(self, code: str, path: str, message: str) -> None:
        super().__init__(f"{code} at {path}: {message}")
        self.code = code
        self.path = path
        self.message = message


def issue(code: str, path: str, message: str) -> ValidationIssue:
    return ValidationIssue(code=code, path=path, message=message)


def _column_index(columns: list[DerivedColumn]) -> dict[str, int]:
    return {column.name: index for index, column in enumerate(columns)}


def _require_column(
    columns: list[DerivedColumn],
    name: str,
    path: str,
    code: str = "COLUMN_UNKNOWN",
) -> DerivedColumn:
    index = _column_index(columns).get(name)
    if index is None:
        raise OperatorError(code, path, "column is not present in input schema")
    return columns[index]


# ---------------------------------------------------------------------------
# TypedExpr typing (r3 A3)
# ---------------------------------------------------------------------------


def _expr_size(expr: Any) -> int:
    kind = expr.kind
    if kind == "literal" or kind == "column":
        return 1
    if kind == "binary":
        return 1 + sum(_expr_size(operand) for operand in expr.operands)
    if kind == "is_null":
        return 1 + _expr_size(expr.operand)
    return 1 + sum(_expr_size(operand) for operand in expr.operands)


def _expr_depth(expr: Any) -> int:
    kind = expr.kind
    if kind in ("literal", "column"):
        return 1
    if kind == "binary":
        return 1 + max(_expr_depth(operand) for operand in expr.operands)
    if kind == "is_null":
        return 1 + _expr_depth(expr.operand)
    return 1 + max(_expr_depth(operand) for operand in expr.operands)


class ExprType:
    __slots__ = ("type", "nullable")

    def __init__(self, type: str, nullable: bool) -> None:
        self.type = type
        self.nullable = nullable


def type_expression(
    expr: Any,
    input_columns: list[DerivedColumn],
    allowed_literals: dict[str, list[ScalarValue]] | None,
    path: str,
) -> ExprType:
    """Type one TypedExpr against a single input schema.

    Null propagation (r3 A3): null operands yield null results (three-valued
    logic); ``divide`` is always nullable and returns null on a zero divisor;
    comparisons yield boolean, nullable iff any operand is nullable.
    """

    if _expr_size(expr) > MAX_EXPR_NODES:
        raise OperatorError("LIMIT_EXCEEDED", path, "expression node budget exceeded")
    if _expr_depth(expr) > MAX_EXPR_DEPTH:
        raise OperatorError("LIMIT_EXCEEDED", path, "expression depth exceeded")

    kind = expr.kind
    if kind == "literal":
        if not scalar_matches_value_type(expr.value, expr.value_type):
            raise OperatorError(
                "LITERAL_TYPE_MISMATCH",
                path,
                "literal value does not match declared type",
            )
        # Neutral numeric envelope (r3 A3): in-envelope integer/number
        # literals are permitted uniformly; outside it (or for other types)
        # a matching allowed_inputs binding is required.  The comparison is
        # exact and never coerces through float(), so a huge integer literal
        # is a plain out-of-envelope rejection instead of OverflowError
        # (P-06).
        if expr.value_type in ("integer", "number"):
            lo, hi = NEUTRAL_NUMERIC_ENVELOPE
            value = expr.value
            if type(value) in (int, float) and lo <= value <= hi:
                return ExprType(expr.value_type, False)
        if allowed_literals is None:
            raise OperatorError(
                "LITERAL_DOMAIN_UNKNOWN",
                path,
                "literal requires a bound allowed input",
            )
        candidates = allowed_literals.get(expr.value_type)
        if candidates is None or not any(
            _literal_eq(expr.value, bound) for bound in candidates
        ):
            raise OperatorError(
                "LITERAL_DOMAIN_UNKNOWN",
                path,
                "literal is outside the permitted input domain",
            )
        return ExprType(expr.value_type, False)

    if kind == "column":
        column = _require_column(input_columns, expr.name, path)
        return ExprType(column.type, column.nullable)

    if kind == "binary":
        left_type = type_expression(
            expr.operands[0], input_columns, allowed_literals, path
        )
        right_type = type_expression(
            expr.operands[1], input_columns, allowed_literals, path
        )
        return _type_binary(expr.operator, left_type, right_type, path)

    if kind == "is_null":
        operand = expr.operand
        if operand.kind != "column":
            raise OperatorError("TYPE_MISMATCH", path, "is_null requires a column")
        type_expression(operand, input_columns, allowed_literals, path)
        return ExprType("boolean", False)

    # coalesce
    operand_types = [
        type_expression(operand, input_columns, allowed_literals, path)
        for operand in expr.operands
    ]
    first = operand_types[0]
    for other in operand_types[1:]:
        if other.type != first.type:
            raise OperatorError(
                "TYPE_MISMATCH", path, "coalesce operands must share a type"
            )
    all_nullable = all(entry.nullable for entry in operand_types)
    return ExprType(first.type, all_nullable)


def _literal_eq(value: ScalarValue, bound: ScalarValue) -> bool:
    """Exact literal equality; int/float mixes compare without coercion.

    ``float`` is never applied to an operand, so distinct large integers do
    not collapse onto the same value and a huge integer literal is a plain
    mismatch instead of an ``OverflowError`` (P-06).
    """

    if type(value) in (int, float) and type(bound) in (int, float):
        return bool(value == bound)  # exact cross-type numeric comparison
    if type(value) is not type(bound):
        return False
    return value == bound  # type: ignore[return-value]


def _type_binary(operator: str, left: ExprType, right: ExprType, path: str) -> ExprType:
    nullable = left.nullable or right.nullable

    if operator in ("add", "subtract", "multiply"):
        if left.type not in _NUMERIC_TYPES or right.type not in _NUMERIC_TYPES:
            raise OperatorError(
                "TYPE_MISMATCH", path, f"{operator} requires numeric operands"
            )
        if operator == "multiply" and (left.type == "number" or right.type == "number"):
            result_type = "number"
        else:
            result_type = (
                "integer" if left.type == right.type == "integer" else "number"
            )
        if operator in ("add", "subtract") and (
            left.type == "number" or right.type == "number"
        ):
            result_type = "number"
        return ExprType(result_type, nullable)

    if operator == "divide":
        if left.type not in _NUMERIC_TYPES or right.type not in _NUMERIC_TYPES:
            raise OperatorError(
                "TYPE_MISMATCH", path, "divide requires numeric operands"
            )
        return ExprType("number", True)

    if operator in ("eq", "ne", "lt", "le", "gt", "ge"):
        if operator in ("eq", "ne"):
            if left.type not in _EQ_NE_TYPES or right.type not in _EQ_NE_TYPES:
                raise OperatorError(
                    "TYPE_MISMATCH", path, f"{operator} requires scalar operands"
                )
            if left.type != right.type and not (
                {left.type, right.type} <= _NUMERIC_TYPES
            ):
                raise OperatorError(
                    "TYPE_MISMATCH",
                    path,
                    f"{operator} operands must share a type (numeric cross allowed)",
                )
        else:
            if left.type not in _COMPARABLE_TYPES or right.type not in _COMPARABLE_TYPES:
                raise OperatorError(
                    "TYPE_MISMATCH",
                    path,
                    f"{operator} requires comparable operands",
                )
            if left.type != right.type and not (
                {left.type, right.type} <= _NUMERIC_TYPES
            ):
                raise OperatorError(
                    "TYPE_MISMATCH",
                    path,
                    "comparison operands must share a type",
                )
        return ExprType("boolean", nullable)

    # and/or
    if left.type != "boolean" or right.type != "boolean":
        raise OperatorError(
            "TYPE_MISMATCH", path, f"{operator} requires boolean operands"
        )
    return ExprType("boolean", nullable)


# ---------------------------------------------------------------------------
# Parameter typing helpers
# ---------------------------------------------------------------------------


def _check_predicate(
    predicate: FilterPredicate,
    columns: list[DerivedColumn],
    allowed_literals: dict[str, list[ScalarValue]] | None,
    allowed_ranges: dict[str, list[tuple[ScalarValue, ScalarValue]]] | None,
    path: str,
) -> None:
    """DP-09/r7 C4 predicate literal authorization.

    Membership ops (eq/ne/in/not_in) always require an independent
    scalar/literal_list binding of the matching type — a range alone never
    authorizes membership on any type.  Comparison ops (lt/le/gt/ge/between)
    accept an independent binding or range authorization with inclusive
    bounds/interior.  The neutral numeric envelope applies to TypedExpr
    constants only, never to filter predicates.
    """

    column = _require_column(columns, predicate.column, path)
    comparison_ops = ("lt", "le", "gt", "ge", "between")
    if predicate.op in ("eq", "ne", "lt", "le", "gt", "ge"):
        if not scalar_matches_value_type(predicate.value, column.type):
            raise OperatorError(
                "LITERAL_TYPE_MISMATCH",
                path,
                "predicate literal does not match the column type",
            )
        _check_literal_domain(
            predicate.value,
            column.type,
            allowed_literals,
            allowed_ranges if predicate.op in comparison_ops else None,
            predicate.op,
            path,
        )
    else:
        values = predicate.values or []
        for index, value in enumerate(values):
            if not scalar_matches_value_type(value, column.type):
                raise OperatorError(
                    "LITERAL_TYPE_MISMATCH",
                    f"{path}.values[{index}]",
                    "predicate literal does not match the column type",
                )
            _check_literal_domain(
                value,
                column.type,
                allowed_literals,
                allowed_ranges if predicate.op == "between" else None,
                predicate.op,
                f"{path}.values[{index}]",
            )


def _in_range(
    value: ScalarValue, bounds: list[tuple[ScalarValue, ScalarValue]]
) -> bool:
    """Inclusive endpoint/interior test with exact numeric semantics.

    Integer bounds and values are compared exactly (never through
    ``float``), so distinct large integers such as ``2**53`` and
    ``2**53 + 1`` can never collapse onto the same bound (P-06).  Mixed
    int/float comparisons use Python's exact cross-type ordering.
    """

    for lo, hi in bounds:
        if type(value) in (int, float) and type(lo) in (int, float):
            if type(hi) in (int, float) and lo <= value <= hi:  # type: ignore[operator]
                return True
        elif value == lo or lo <= value <= hi:  # type: ignore[operator]
            return True
    return False


def _check_literal_domain(
    value: ScalarValue,
    declared_type: str,
    allowed_literals: dict[str, list[ScalarValue]] | None,
    allowed_ranges: dict[str, list[tuple[ScalarValue, ScalarValue]]] | None,
    predicate_op: str,
    path: str,
) -> None:
    """Independent scalar/list binding first; range authorization for
    comparison operators with inclusive bounds/interior (r7 C4).  An
    independently authorized value is never revoked because a range is
    also present; a range alone never authorizes membership."""

    if allowed_literals is not None:
        candidates = allowed_literals.get(declared_type)
        if candidates is not None and any(
            _literal_eq(value, bound) for bound in candidates
        ):
            return
    if allowed_ranges is not None:
        bounds = allowed_ranges.get(declared_type)
        if bounds and _in_range(value, bounds):
            return  # comparison-only authorization, inclusive bounds/interior
    raise OperatorError(
        "LITERAL_DOMAIN_UNKNOWN",
        path,
        (
            "literal is outside the permitted input domain "
            "(membership requires an independent binding; ranges authorize "
            "comparisons only)"
        ),
    )


def _measure_type(
    measure: AggregateMeasure, column: DerivedColumn, path: str
) -> ExprType:
    if measure.func == "count":
        return ExprType("integer", False)
    if measure.func in ("sum", "min", "max"):
        if column.type not in _NUMERIC_TYPES:
            raise OperatorError(
                "TYPE_MISMATCH",
                path,
                "sum/min/max require a numeric column",
            )
        result = "integer" if (measure.func == "sum" and column.type == "integer") else "number"
        return ExprType(result, True)
    if measure.func == "count_distinct":
        return ExprType("integer", False)
    # first/last inherit the measure column's nullability.
    return ExprType(column.type, column.nullable)


def _check_measure_declared_type(
    measure: AggregateMeasure, derived: ExprType, path: str
) -> None:
    """DP-02: the declared measure type must match the derived type."""

    if measure.declared_type != derived.type:
        raise OperatorError(
            "TYPE_MISMATCH",
            path,
            "aggregate declared_type does not match the derived measure type",
        )


# ---------------------------------------------------------------------------
# Node schema derivation (plan r2 section 3.3)
# ---------------------------------------------------------------------------


def derive_node_schema(
    node: PlanNode,
    input_schemas: list[list[DerivedColumn]],
    context: ContextPackage,
    allowed_literals: dict[str, list[ScalarValue]] | None,
    allowed_ranges: dict[str, list[tuple[ScalarValue, ScalarValue]]] | None = None,
) -> list[DerivedColumn]:
    """Return the derived schema for *node* or raise ``OperatorError``.

    ``input_schemas`` are in the same order as ``node.inputs``.  All
    references resolve against derived schemas; unknown columns and type
    mismatches fail closed.
    """

    op = node.op
    params = node.params
    path = f"nodes[{node.node_id}]"

    if op == "scan":
        table = context.table(params.table)
        if table is None:
            raise OperatorError(
                "TABLE_UNKNOWN", path, "table is not in the context package"
            )
        if params.columns is not None:
            selected: list[DerivedColumn] = []
            by_name = {column.name: column for column in table.columns}
            for name in params.columns:
                column = by_name.get(name)
                if column is None:
                    raise OperatorError(
                        "COLUMN_UNKNOWN", path, "scanned column is not in the table"
                    )
                selected.append(
                    DerivedColumn(
                        name=column.name, type=column.type, nullable=column.nullable
                    )
                )
            return selected
        return [
            DerivedColumn(
                name=column.name, type=column.type, nullable=column.nullable
            )
            for column in table.columns
        ]

    if not input_schemas:
        raise OperatorError("ARITY_MISMATCH", path, "operator requires an input")

    if op == "filter":
        columns = input_schemas[0]
        for index, predicate in enumerate(params.predicates):
            _check_predicate(
                predicate,
                columns,
                allowed_literals,
                allowed_ranges,
                f"{path}.predicates[{index}]",
            )
        return list(columns)

    if op == "project":
        columns = input_schemas[0]
        selected = []
        index_map = _column_index(columns)
        for name in params.columns:
            if name not in index_map:
                raise OperatorError(
                    "COLUMN_UNKNOWN", path, "projected column is not in input"
                )
            column = columns[index_map[name]]
            output_name = (params.rename or {}).get(name, name)
            selected.append(
                DerivedColumn(
                    name=output_name, type=column.type, nullable=column.nullable
                )
            )
        names = [column.name for column in selected]
        if len(names) != len(set(names)):
            raise OperatorError("NAME_COLLISION", path, "projected names collide")
        return selected

    if op == "derive":
        columns = input_schemas[0]
        existing = {column.name for column in columns}
        derived: list[DerivedColumn] = list(columns)
        for index, decl in enumerate(params.columns):
            if decl.name in existing:
                raise OperatorError(
                    "NAME_COLLISION",
                    f"{path}.columns[{index}]",
                    "derived column collides with an existing name",
                )
            expr_type = type_expression(
                decl.expr, columns, allowed_literals, f"{path}.columns[{index}].expr"
            )
            if expr_type.type != decl.declared_type:
                raise OperatorError(
                    "TYPE_MISMATCH",
                    f"{path}.columns[{index}]",
                    "declared type does not match expression typing",
                )
            derived.append(
                DerivedColumn(
                    name=decl.name, type=decl.declared_type, nullable=expr_type.nullable
                )
            )
            existing.add(decl.name)
        return derived

    if op == "sort":
        columns = input_schemas[0]
        for key in params.keys:
            _require_column(columns, key.column, path)
        return list(columns)

    if op == "limit":
        return list(input_schemas[0])

    if op == "aggregate":
        columns = input_schemas[0]
        result: list[DerivedColumn] = []
        for name in params.group_by:
            column = _require_column(columns, name, path)
            # DP-02: group-by keys preserve the source column's nullability;
            # they are never promoted to non-null.
            result.append(
                DerivedColumn(
                    name=column.name, type=column.type, nullable=column.nullable
                )
            )
        for index, measure in enumerate(params.measures):
            if measure.func == "count":
                column_type = None
                if measure.column is not None:
                    _require_column(columns, measure.column, f"{path}.measures[{index}]")
            else:
                column = _require_column(
                    columns, measure.column or "", f"{path}.measures[{index}]"
                )
                column_type = column
            measure_type = _measure_type(
                measure, column_type, f"{path}.measures[{index}]"
            ) if column_type is not None else _measure_type(
                measure,
                DerivedColumn(name="__rows__", type="integer", nullable=False),
                f"{path}.measures[{index}]",
            )
            if measure.func == "count" and measure.column is None:
                measure_type = ExprType("integer", False)
            # DP-02: declared type must match the derived measure type.
            _check_measure_declared_type(
                measure, measure_type, f"{path}.measures[{index}]"
            )
            if measure.func in ("first", "last"):
                for key in measure.order_by or []:
                    ordered = _require_column(
                        columns, key.column, f"{path}.measures[{index}]"
                    )
                    if ordered.nullable:
                        raise OperatorError(
                            "ORDER_KEY_NULLABLE",
                            f"{path}.measures[{index}]",
                            "first/last order keys must be non-nullable",
                        )
            result.append(
                DerivedColumn(
                    name=measure.name,
                    type=measure_type.type,
                    nullable=measure_type.nullable,
                )
            )
        return result

    if op == "join":
        if len(input_schemas) != 2:
            raise OperatorError(
                "ARITY_MISMATCH", path, "join requires exactly two inputs"
            )
        left_columns, right_columns = input_schemas
        for index, key in enumerate(params.keys):
            left_column = _require_column(
                left_columns, key.left_column, f"{path}.keys[{index}]"
            )
            right_column = _require_column(
                right_columns, key.right_column, f"{path}.keys[{index}]"
            )
            if left_column.type != right_column.type and not (
                {left_column.type, right_column.type} <= _NUMERIC_TYPES
            ):
                raise OperatorError(
                    "TYPE_MISMATCH",
                    f"{path}.keys[{index}]",
                    "join key types are incompatible",
                )
        aliases = params.right_aliases or {}
        right_names = {column.name for column in right_columns}
        for original, alias in aliases.items():
            if original not in right_names:
                raise OperatorError(
                    "COLUMN_UNKNOWN",
                    f"{path}.right_aliases",
                    "aliased right column is not in the right input",
                )
        output: list[DerivedColumn] = list(left_columns)
        for column in right_columns:
            output_name = aliases.get(column.name, column.name)
            nullable = column.nullable or params.how == "left"
            entry = DerivedColumn(
                name=output_name, type=column.type, nullable=nullable
            )
            if any(existing.name == entry.name for existing in output):
                raise OperatorError(
                    "NAME_COLLISION",
                    path,
                    "join output names collide; use right_aliases",
                )
            output.append(entry)
        if params.missing_flag is not None:
            if any(
                existing.name == params.missing_flag for existing in output
            ):
                raise OperatorError(
                    "NAME_COLLISION",
                    path,
                    "missing_flag name collides with join output",
                )
            output.append(
                DerivedColumn(name=params.missing_flag, type="boolean", nullable=False)
            )
        return output

    if op in ("summarize", "synthesize"):
        if op == "summarize" and len(input_schemas) != 1:
            raise OperatorError(
                "ARITY_MISMATCH", path, "summarize requires exactly one input"
            )
        if op == "synthesize" and not 2 <= len(input_schemas) <= 4:
            raise OperatorError(
                "ARITY_MISMATCH", path, "synthesize requires two to four inputs"
            )
        return [
            DerivedColumn(name=field.name, type=field.type, nullable=False)
            for field in params.output_fields
        ]

    raise OperatorError("OP_UNKNOWN", path, "operator is not in the vocabulary")


ARITY: dict[str, tuple[int, int]] = {
    "scan": (0, 0),
    "filter": (1, 1),
    "project": (1, 1),
    "derive": (1, 1),
    "sort": (1, 1),
    "limit": (1, 1),
    "aggregate": (1, 1),
    "join": (2, 2),
    "summarize": (1, 1),
    "synthesize": (2, 4),
}


__all__ = [
    "ARITY",
    "OperatorError",
    "derive_node_schema",
    "issue",
    "type_expression",
]