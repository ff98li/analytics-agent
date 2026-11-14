"""Compiler ``dynamic-sqlcompile/v1``: one validated relation -> one SELECT.

Input is a step that already passed :func:`analytics_agent.chain.step.validate_step`.
Every node becomes one CTE; a relation materialized by an earlier step is
recomputed from that step's own nodes as further CTEs.  Literals are inlined
(the statement travels as text through Lumilake to the worker), so every
identifier and literal is quoted here and nothing from a plan reaches the SQL
text unquoted.  Summarize/synthesize are never compiled.

Fixed semantics (stated to the model in the chain prompt):

- timestamps are UTC ``timestamp without time zone``; integer is ``bigint``,
  number is ``double precision``;
- divide is double-precision division and yields null on a zero divisor;
- text comparisons, sort keys and first/last order keys use byte order
  (``COLLATE "C"``); nulls sort last;
- an aggregate without group_by over an empty input yields no row;
- sum adds as exact decimals before converting back;
- sort ties, and any relation that is not the direct output of a sort, are
  ordered by all columns in declared order;
- limit keeps rows in the order of a sort node that is its direct input,
  otherwise in that all-column order;
- the outer statement returns at most ``ROW_CAP + 1`` rows.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Sequence

from analytics_agent.dynamic.models import DerivedColumn, PlanNode, PlanOutput

from analytics_agent.chain.step import TEXT_OPS

COMPILER_VERSION = "dynamic-sqlcompile/v1"
ROW_CAP = 1000
MAX_IDENTIFIER_BYTES = 63
READ_ONLY_LEADERS = ("SELECT", "WITH")
# The prompt view of a final relation (release chain8): at most this many rows,
# text cells cut to this many characters, the final statement in this CTE.
VIEW_ROWS = 20
VIEW_CELL_CHARS = 2000
VIEW_SOURCE_CTE = "chain_view_source"

_SQL_TYPE = {
    "text": "text",
    "integer": "bigint",
    "number": "double precision",
    "boolean": "boolean",
    "timestamp": "timestamp",
    "date": "date",
}
_BINARY_SYMBOL = {
    "add": "+", "subtract": "-", "multiply": "*",
    "eq": "=", "ne": "<>", "lt": "<", "le": "<=", "gt": ">", "ge": ">=",
    "and": "AND", "or": "OR",
}
_PREDICATE_SYMBOL = {
    "eq": "=", "ne": "<>", "lt": "<", "le": "<=", "gt": ">", "ge": ">=",
}
_INT64_MIN, _INT64_MAX = -(2**63), 2**63 - 1


class CompileRefused(ValueError):
    """The compiler declines a relation; ``code`` is stable, no plan text."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class PhysicalTable:
    schema: str
    name: str
    columns: dict[str, str]  # column name -> physical type


@dataclass(frozen=True)
class PhysicalBinding:
    """Where each base context table lives and its physical column types."""

    tables: dict[str, PhysicalTable]

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "PhysicalBinding":
        tables: dict[str, PhysicalTable] = {}
        for logical, entry in raw["tables"].items():
            tables[logical] = PhysicalTable(
                schema=str(entry["schema"]),
                name=str(entry["name"]),
                columns={str(k): str(v) for k, v in entry["columns"].items()},
            )
        return cls(tables=tables)


@dataclass
class ChainRelation:
    """An earlier step's materialized relation, kept as the plan that made it."""

    table: str
    nodes: list[PlanNode]
    root: str
    schemas: dict[str, list[DerivedColumn]]


@dataclass
class CompiledRelation:
    root: str
    sql: str
    sql_template: str
    columns: list[dict[str, Any]]
    order: str
    ctes: list[dict[str, str]] = field(default_factory=list)


def quote_identifier(name: str) -> str:
    if not isinstance(name, str) or not name or "\x00" in name:
        raise CompileRefused("IDENTIFIER_UNSUPPORTED", "empty or NUL identifier")
    if len(name.encode("utf-8")) > MAX_IDENTIFIER_BYTES:
        raise CompileRefused("IDENTIFIER_UNSUPPORTED", "identifier exceeds 63 bytes")
    return '"' + name.replace('"', '""') + '"'


def quote_literal(value: object, value_type: str) -> str:
    """One typed SQL literal; refuses anything it cannot represent exactly."""

    if value_type == "text":
        if type(value) is not str or "\x00" in value:
            raise CompileRefused("LITERAL_UNSUPPORTED", "text literal")
        if "\\" in value:
            return "E'" + value.replace("\\", "\\\\").replace("'", "''") + "'"
        return "'" + value.replace("'", "''") + "'"
    if value_type == "integer":
        if type(value) is not int or not _INT64_MIN <= value <= _INT64_MAX:
            raise CompileRefused("LITERAL_UNSUPPORTED", "integer literal")
        return f"CAST({value} AS bigint)"
    if value_type == "number":
        if type(value) is int:
            if not _INT64_MIN <= value <= _INT64_MAX:
                raise CompileRefused("LITERAL_UNSUPPORTED", "number literal")
            return f"CAST({value} AS double precision)"
        if type(value) is not float or not math.isfinite(value):
            raise CompileRefused("LITERAL_UNSUPPORTED", "number literal")
        return f"CAST({value!r} AS double precision)"
    if value_type == "boolean":
        if type(value) is not bool:
            raise CompileRefused("LITERAL_UNSUPPORTED", "boolean literal")
        return "TRUE" if value else "FALSE"
    if value_type == "timestamp":
        if type(value) is not str or len(value) != 20 or value[10] != "T" or value[-1] != "Z":
            raise CompileRefused("LITERAL_UNSUPPORTED", "timestamp literal")
        body = value[:10] + " " + value[11:19]
        if not all(ch.isdigit() or ch in "-: " for ch in body):
            raise CompileRefused("LITERAL_UNSUPPORTED", "timestamp literal")
        return f"TIMESTAMP '{body}'"
    if value_type == "date":
        if type(value) is not str or len(value) != 10 or not all(
            ch.isdigit() or ch == "-" for ch in value
        ):
            raise CompileRefused("LITERAL_UNSUPPORTED", "date literal")
        return f"DATE '{value}'"
    raise CompileRefused("LITERAL_UNSUPPORTED", f"type {value_type}")


def _sql_type(logical: str) -> str:
    try:
        return _SQL_TYPE[logical]
    except KeyError:
        raise CompileRefused("TYPE_UNSUPPORTED", f"column type {logical}") from None


def _ordered(column: DerivedColumn, direction: str, flip: bool = False) -> str:
    """One ORDER BY term: byte order for text, nulls last (first when flipped)."""

    expr = quote_identifier(column.name)
    if column.type == "text":
        expr += ' COLLATE "C"'
    descending = (direction == "desc") != flip
    nulls = "FIRST" if flip else "LAST"
    return f"{expr} {'DESC' if descending else 'ASC'} NULLS {nulls}"


def _order_terms(
    keys: Sequence[Any], columns: list[DerivedColumn], flip: bool = False
) -> list[str]:
    """Declared keys first, then every remaining column as the stable tiebreak."""

    by_name = {column.name: column for column in columns}
    terms: list[str] = []
    used: set[str] = set()
    for key in keys:
        terms.append(_ordered(by_name[key.column], key.direction, flip))
        used.add(key.column)
    for column in columns:
        if column.name not in used:
            terms.append(_ordered(column, "asc", flip))
    return terms


def _comparable(sql: str, logical: str) -> str:
    return f'{sql} COLLATE "C"' if logical == "text" else sql


def _expression(expr: Any, columns: dict[str, DerivedColumn]) -> tuple[str, str]:
    kind = expr.kind
    if kind == "literal":
        return quote_literal(expr.value, expr.value_type), expr.value_type
    if kind == "column":
        return quote_identifier(expr.name), columns[expr.name].type
    if kind == "is_null":
        return f"({quote_identifier(expr.operand.name)} IS NULL)", "boolean"
    if kind == "coalesce":
        parts = [_expression(operand, columns) for operand in expr.operands]
        return "COALESCE(" + ", ".join(sql for sql, _ in parts) + ")", parts[0][1]
    left, left_type = _expression(expr.operands[0], columns)
    right, right_type = _expression(expr.operands[1], columns)
    operator = expr.operator
    if operator == "divide":
        return (
            f"(CAST({left} AS double precision) / "
            f"NULLIF(CAST({right} AS double precision), 0))",
            "number",
        )
    symbol = _BINARY_SYMBOL[operator]
    if operator in ("add", "subtract", "multiply"):
        result = "integer" if left_type == right_type == "integer" else "number"
        return f"({left} {symbol} {right})", result
    if operator in ("and", "or"):
        return f"({left} {symbol} {right})", "boolean"
    return (
        f"({_comparable(left, left_type)} {symbol} {_comparable(right, right_type)})",
        "boolean",
    )


def _predicate(predicate: Any, column: DerivedColumn) -> str:
    target = _comparable(quote_identifier(column.name), column.type)
    op = predicate.op
    if op in _PREDICATE_SYMBOL:
        return f"{target} {_PREDICATE_SYMBOL[op]} {quote_literal(predicate.value, column.type)}"
    literals = [quote_literal(value, column.type) for value in predicate.values]
    if op == "between":
        return f"{target} BETWEEN {literals[0]} AND {literals[1]}"
    keyword = "IN" if op == "in" else "NOT IN"
    return f"{target} {keyword} ({', '.join(literals)})"


def _measure(measure: Any, columns: list[DerivedColumn]) -> str:
    by_name = {column.name: column for column in columns}
    func = measure.func
    if func == "count":
        inner = "*" if measure.column is None else quote_identifier(measure.column)
        return f"CAST(count({inner}) AS bigint)"
    source = by_name[measure.column]
    target = quote_identifier(source.name)
    if func == "count_distinct":
        return f"CAST(count(DISTINCT {target}) AS bigint)"
    if func == "sum":
        if source.type == "integer":
            return f"CAST(sum({target}) AS bigint)"
        return f"CAST(sum(CAST({target} AS numeric)) AS double precision)"
    if func in ("min", "max"):
        return f"CAST({func}({target}) AS double precision)"
    terms = _order_terms(measure.order_by or [], columns, flip=(func == "last"))
    return (
        f"CAST((array_agg({target} ORDER BY {', '.join(terms)}))[1] "
        f"AS {_sql_type(source.type)})"
    )


class _Builder:
    def __init__(
        self, binding: PhysicalBinding, chain: dict[str, ChainRelation]
    ) -> None:
        self.binding = binding
        self.chain = chain
        self.ctes: list[tuple[str, str, str]] = []  # name, sql, description
        self.emitted: dict[tuple[str, str], str] = {}
        self.in_progress: set[str] = set()

    def _add(self, sql: str, description: str) -> str:
        name = f"c{len(self.ctes) + 1}"
        self.ctes.append((name, sql, description))
        return name

    def relation(
        self,
        scope: str,
        nodes: list[PlanNode],
        root: str,
        schemas: dict[str, list[DerivedColumn]],
    ) -> str:
        by_id = {node.node_id: node for node in nodes}
        order: list[str] = []
        seen: set[str] = set()

        def visit(node_id: str) -> None:
            if node_id in seen:
                return
            seen.add(node_id)
            for ref in by_id[node_id].inputs:
                visit(ref)
            order.append(node_id)

        visit(root)
        for node_id in order:
            if (scope, node_id) in self.emitted:
                continue
            node = by_id[node_id]
            inputs = [self.emitted[(scope, ref)] for ref in node.inputs]
            input_schemas = [schemas[ref] for ref in node.inputs]
            sql = self._node(node, inputs, input_schemas, schemas[node_id], by_id)
            self.emitted[(scope, node_id)] = self._add(
                sql, f"{scope}:{node_id}:{node.op}"
            )
        return self.emitted[(scope, root)]

    def _scan(self, node: PlanNode, output: list[DerivedColumn]) -> str:
        table = node.params.table
        if table in self.chain:
            if table in self.in_progress:
                raise CompileRefused("CHAIN_CYCLE", "chain relation reads itself")
            relation = self.chain[table]
            self.in_progress.add(table)
            source = self.relation(
                table, relation.nodes, relation.root, relation.schemas
            )
            self.in_progress.discard(table)
            select = ", ".join(
                f"{quote_identifier(c.name)} AS {quote_identifier(c.name)}"
                for c in output
            )
            return f"SELECT {select} FROM {source}"
        physical = self.binding.tables.get(table)
        if physical is None:
            raise CompileRefused("TABLE_UNBOUND", "table has no physical binding")
        parts = []
        for column in output:
            physical_type = physical.columns.get(column.name)
            if physical_type is None:
                raise CompileRefused("COLUMN_UNBOUND", "column has no physical binding")
            source = "t." + quote_identifier(column.name)
            if column.type == "timestamp":
                if physical_type == "timestamp with time zone":
                    value = f"({source} AT TIME ZONE 'UTC')"
                elif physical_type == "timestamp without time zone":
                    value = source
                else:
                    raise CompileRefused(
                        "COLUMN_UNBOUND", "timestamp column has a non-timestamp type"
                    )
            else:
                value = f"CAST({source} AS {_sql_type(column.type)})"
            parts.append(f"{value} AS {quote_identifier(column.name)}")
        return (
            f"SELECT {', '.join(parts)} FROM "
            f"{quote_identifier(physical.schema)}.{quote_identifier(physical.name)} AS t"
        )

    def _node(
        self,
        node: PlanNode,
        inputs: list[str],
        input_schemas: list[list[DerivedColumn]],
        output: list[DerivedColumn],
        by_id: dict[str, PlanNode],
    ) -> str:
        op = node.op
        params = node.params
        if op in TEXT_OPS:
            raise CompileRefused("TEXT_NODE", "summarize/synthesize are not compiled")
        if op == "scan":
            return self._scan(node, output)
        source = inputs[0]
        columns = input_schemas[0]
        by_name = {column.name: column for column in columns}
        if op == "filter":
            clauses = [
                _predicate(predicate, by_name[predicate.column])
                for predicate in params.predicates
            ]
            return f"SELECT * FROM {source} WHERE {' AND '.join(clauses)}"
        if op == "project":
            rename = params.rename or {}
            select = ", ".join(
                f"{quote_identifier(name)} AS {quote_identifier(rename.get(name, name))}"
                for name in params.columns
            )
            return f"SELECT {select} FROM {source}"
        if op == "derive":
            parts = [f"{quote_identifier(c.name)} AS {quote_identifier(c.name)}" for c in columns]
            for decl in params.columns:
                value, _ = _expression(decl.expr, by_name)
                parts.append(
                    f"CAST({value} AS {_sql_type(decl.declared_type)}) "
                    f"AS {quote_identifier(decl.name)}"
                )
            return f"SELECT {', '.join(parts)} FROM {source}"
        if op == "sort":
            return f"SELECT * FROM {source}"
        if op == "limit":
            upstream = by_id[node.inputs[0]]
            keys = upstream.params.keys if upstream.op == "sort" else []
            terms = _order_terms(keys, columns)
            return (
                f"SELECT * FROM {source} ORDER BY {', '.join(terms)} "
                f"LIMIT {int(params.count)}"
            )
        if op == "aggregate":
            parts = [
                f"{quote_identifier(name)} AS {quote_identifier(name)}"
                for name in params.group_by
            ]
            for measure in params.measures:
                parts.append(
                    f"{_measure(measure, columns)} AS {quote_identifier(measure.name)}"
                )
            sql = f"SELECT {', '.join(parts)} FROM {source}"
            if params.group_by:
                return sql + " GROUP BY " + ", ".join(
                    quote_identifier(name) for name in params.group_by
                )
            return sql + " HAVING count(*) > 0"
        if op == "join":
            left, right = inputs
            left_columns, right_columns = input_schemas
            aliases = params.right_aliases or {}
            left_by = {column.name: column for column in left_columns}
            parts = [
                f"l.{quote_identifier(c.name)} AS {quote_identifier(c.name)}"
                for c in left_columns
            ]
            parts += [
                f"r.{quote_identifier(c.name)} AS "
                f"{quote_identifier(aliases.get(c.name, c.name))}"
                for c in right_columns
            ]
            right_source = f"{right} AS r"
            if params.missing_flag is not None:
                marker = "chain_matched"
                taken = {column.name for column in right_columns}
                while marker in taken:
                    marker += "_"
                right_source = (
                    f"(SELECT *, TRUE AS {quote_identifier(marker)} FROM {right}) AS r"
                )
                parts.append(
                    f"(r.{quote_identifier(marker)} IS NULL) AS "
                    f"{quote_identifier(params.missing_flag)}"
                )
            conditions = []
            for key in params.keys:
                key_type = left_by[key.left_column].type
                conditions.append(
                    f"{_comparable('l.' + quote_identifier(key.left_column), key_type)} = "
                    f"{_comparable('r.' + quote_identifier(key.right_column), key_type)}"
                )
            how = "LEFT JOIN" if params.how == "left" else "INNER JOIN"
            return (
                f"SELECT {', '.join(parts)} FROM {left} AS l {how} {right_source} "
                f"ON {' AND '.join(conditions)}"
            )
        raise CompileRefused("OP_UNSUPPORTED", f"operator {op}")


def compile_relation(
    nodes: list[PlanNode],
    root: str,
    schemas: dict[str, list[DerivedColumn]],
    binding: PhysicalBinding,
    chain: dict[str, ChainRelation] | None = None,
    *,
    row_cap: int = ROW_CAP,
) -> CompiledRelation:
    """Compile the relation produced by ``root`` into one read-only SELECT."""

    builder = _Builder(binding, dict(chain or {}))
    source = builder.relation("step", nodes, root, schemas)
    by_id = {node.node_id: node for node in nodes}
    columns = schemas[root]
    for column in columns:
        _sql_type(column.type)
    root_node = by_id[root]
    keys: Sequence[Any] = []
    order = "canonical"
    if root_node.op == "sort":
        keys, order = root_node.params.keys, "sort"
    elif root_node.op == "limit" and by_id[root_node.inputs[0]].op == "sort":
        keys, order = by_id[root_node.inputs[0]].params.keys, "sort"
    select = ", ".join(quote_identifier(column.name) for column in columns)
    with_clause = ",\n".join(f"{name} AS ({sql})" for name, sql, _ in builder.ctes)
    sql = (
        f"WITH {with_clause}\n"
        f"SELECT {select} FROM {source} "
        f"ORDER BY {', '.join(_order_terms(keys, columns))} LIMIT {int(row_cap) + 1}"
    )
    if not sql.lstrip().upper().startswith(READ_ONLY_LEADERS):
        raise CompileRefused("NOT_READ_ONLY", "statement does not start with WITH")
    return CompiledRelation(
        root=root,
        sql=sql,
        sql_template=sql.replace("{", "{{").replace("}", "}}"),
        columns=[
            {"name": c.name, "type": c.type, "nullable": c.nullable} for c in columns
        ],
        order=order,
        ctes=[{"cte": name, "node": description} for name, _, description in builder.ctes],
    )


def compile_prompt_view(
    nodes: list[PlanNode],
    root: str,
    schemas: dict[str, list[DerivedColumn]],
    binding: PhysicalBinding,
    chain: dict[str, ChainRelation] | None = None,
) -> CompiledRelation:
    """The prompt view of a final relation (release chain8): its first
    ``VIEW_ROWS`` rows in its own order, text cells cut to ``VIEW_CELL_CHARS``.

    The final statement stays unchanged inside one CTE.  The view sorts by the
    same terms, qualified with the CTE name so that PostgreSQL reads the input
    columns and never the cut output aliases; so the view is the first rows of
    the final relation in its order.
    """

    final = compile_relation(nodes, root, schemas, binding, chain)
    by_id = {node.node_id: node for node in nodes}
    columns = schemas[root]
    root_node = by_id[root]
    keys: Sequence[Any] = []
    if root_node.op == "sort":
        keys = root_node.params.keys
    elif root_node.op == "limit" and by_id[root_node.inputs[0]].op == "sort":
        keys = by_id[root_node.inputs[0]].params.keys
    source = VIEW_SOURCE_CTE
    parts = []
    for column in columns:
        name = quote_identifier(column.name)
        cell = f"{source}.{name}"
        if column.type == "text":
            parts.append(
                f"CASE WHEN char_length({cell}) > {VIEW_CELL_CHARS} "
                f"THEN left({cell}, {VIEW_CELL_CHARS}) || ' [cut: ' || char_length({cell}) "
                f"|| ' characters in all, the first {VIEW_CELL_CHARS} shown]' "
                f"ELSE {cell} END AS {name}"
            )
        else:
            parts.append(f"{cell} AS {name}")
    # Every order term starts with the quoted column name.
    terms = [f"{source}.{term}" for term in _order_terms(keys, columns)]
    sql = (
        f"WITH {source} AS (\n{final.sql}\n)\n"
        f"SELECT {', '.join(parts)} FROM {source} "
        f"ORDER BY {', '.join(terms)} LIMIT {VIEW_ROWS}"
    )
    return CompiledRelation(
        root=root,
        sql=sql,
        sql_template=sql.replace("{", "{{").replace("}", "}}"),
        columns=final.columns,
        order=final.order,
        ctes=final.ctes,
    )


def execution_plan(
    nodes: list[PlanNode], outputs: list[PlanOutput]
) -> dict[str, list[str]]:
    """Final-step split: relational roots to run, text nodes and what follows them.

    A relational node with no text node upstream is executable.  It is an
    execution root when an output binding reads it or one of its consumers is
    not executable (a text node, or a node downstream of one).
    """

    by_id = {node.node_id: node for node in nodes}
    blocked: dict[str, bool] = {}

    def is_blocked(node_id: str) -> bool:
        if node_id not in blocked:
            node = by_id[node_id]
            blocked[node_id] = node.op in TEXT_OPS or any(
                is_blocked(ref) for ref in node.inputs
            )
        return blocked[node_id]

    consumers: dict[str, list[str]] = {node.node_id: [] for node in nodes}
    for node in nodes:
        for ref in node.inputs:
            consumers[ref].append(node.node_id)
    bound = {output.from_node for output in outputs}
    roots, not_run, downstream = [], [], []
    for node in nodes:
        node_id = node.node_id
        if node.op in TEXT_OPS:
            not_run.append(node_id)
        elif is_blocked(node_id):
            downstream.append(node_id)
        elif node_id in bound or any(is_blocked(c) for c in consumers[node_id]):
            roots.append(node_id)
    return {"roots": roots, "not_run": not_run, "downstream_of_text_node": downstream}


__all__ = [
    "COMPILER_VERSION",
    "ChainRelation",
    "CompileRefused",
    "CompiledRelation",
    "PhysicalBinding",
    "PhysicalTable",
    "ROW_CAP",
    "VIEW_CELL_CHARS",
    "VIEW_ROWS",
    "VIEW_SOURCE_CTE",
    "compile_prompt_view",
    "compile_relation",
    "execution_plan",
    "quote_identifier",
    "quote_literal",
]
