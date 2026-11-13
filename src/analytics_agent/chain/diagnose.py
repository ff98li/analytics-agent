"""Detail for the repair message, taken from the refused step itself (release chain7).

The validator's messages carry no payload by design: NODE_UNREACHABLE says how
many nodes lead nowhere, not which; COLUMN_UNKNOWN says that a column is
missing, not its name. The adapter holds the refused step plan, so the detail
is found here, in the chain layer, without changing ``analytics_agent.dynamic``:

- under NODE_UNREACHABLE, the ids of the nodes not reachable from the step's
  roots (a final step: the nodes named by outputs[].from; a continue step: the
  nodes named by materialize[].from), in plan order;
- under COLUMN_UNKNOWN at nodes[<id>]..., each column name referenced at that
  path that the node's input does not have, with the input's columns, and, in
  a derive node, a note when the name is declared in that same node: the note
  names the column that reads it, which is the one that has to move.

A step in which two nodes share an id gets no detail at all: a path no longer
says which of them the validator checked.

Input schemas are computed with the validator's own operator functions, in the
validator's own order (``validate_candidate``): a node is derived once all its
inputs are; a node whose derivation fails, or that reads such a node, has no
schema here. A COLUMN_UNKNOWN issue at a node whose input has no schema gets no
extra line: the validator checked that node against an empty input, so what it
reports there follows from the earlier refusal and says nothing about the
columns the input will have once that refusal is fixed.

Only names that match ``SHOWN_NAME`` are echoed; any other name taken from the
candidate is written as ``<name not shown>``. Node ids are echoed as they are:
the step contract already holds them to ``[a-z0-9][a-z0-9_-]{0,63}`` and the
validator prints them in its paths.

Every line is at most ``REPAIR_MESSAGE_CAP`` characters: a list that would
make it longer is shortened by whole items, and the items left out are counted
as " and N more". Nothing here raises into the planner call: on any failure
an issue simply gets no extra line.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from pydantic import ValidationError

from analytics_agent.dynamic.models import (
    ContextPackage,
    DerivedColumn,
    GenerationInput,
    PlanNode,
    ValidationIssue,
)
from analytics_agent.dynamic.operators import OperatorError, derive_node_schema
from analytics_agent.dynamic.validation import (
    allowed_comparison_ranges,
    allowed_literal_domains,
)

from analytics_agent.chain.prompt import REPAIR_MESSAGE_CAP

SHOWN_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
NOT_SHOWN = "<name not shown>"
UNREACHABLE_MAX_IDS = 16
MISSING_MAX_NAMES = 4
INPUT_MAX_COLUMNS = 40

UNREACHABLE_LINE = (
    "  - the nodes that lead nowhere: {ids}. Remove them from this step, or connect "
    "them so that they lead to the root."
)
MISSING_LINE = "  - not a column of that node's {input}: \"{name}\".{has}"
HAS_SENTENCE = " The {input} has: {columns}."
# What has to move is the expression that reads the name, not the column that
# defines it; the line says so by naming both (review of chain7, finding 2).
SAME_DERIVE_LINE = (
    "  - \"{name}\" is defined in this same derive node. A derive expression reads only "
    "the columns of its input. Keep \"{name}\" in this node and move \"{reader}\", which "
    "reads it, to a second derive node that takes this node as input."
)
# Used when the line above would be longer than REPAIR_MESSAGE_CAP.
SAME_DERIVE_SHORT_LINE = (
    "  - \"{name}\" is defined in this same derive node. Keep it there and move the "
    "expression that reads it to a second derive node that takes this node as input."
)

_NODE_PATH = re.compile(r"^nodes\[([^\]]*)\](.*)$")
_INDEXED = re.compile(r"^\.(columns|predicates|measures|keys)\[(\d+)\](\.expr)?$")


def shown(name: object) -> str:
    """``name`` when it is identifier-like, otherwise the placeholder."""

    if isinstance(name, str) and SHOWN_NAME.fullmatch(name):
        return name
    return NOT_SHOWN


def _listing(items: Sequence[str], at_most: int) -> tuple[list[str], int]:
    kept = list(items[:at_most])
    return kept, len(items) - len(kept)


def _joined(kept: Sequence[str], more: int) -> str:
    if not kept:
        return f"{more} not shown" if more else "none"
    text = ", ".join(kept)
    return f"{text} and {more} more" if more else text


def _fit(render, lists: list[list[str]], totals: list[int]) -> str:
    """``render`` applied to the lists, each shortened by whole items, the
    longest first, until the line is at most REPAIR_MESSAGE_CAP characters."""

    lists = [list(items) for items in lists]
    while True:
        line = render([_joined(items, total - len(items))
                       for items, total in zip(lists, totals)])
        if len(line) <= REPAIR_MESSAGE_CAP or not any(lists):
            return line
        longest = max(range(len(lists)), key=lambda n: len(lists[n]))
        lists[longest].pop()


# -- schemas --------------------------------------------------------------------

def node_schemas(
    nodes: Sequence[PlanNode],
    generation_input: GenerationInput,
    context: ContextPackage,
) -> dict[str, list[DerivedColumn] | None]:
    """Each node's output schema as the validator derives it, or None when it
    cannot be computed: its derivation fails, or an input has no schema or
    never resolves."""

    literals = allowed_literal_domains(generation_input)
    ranges = allowed_comparison_ranges(generation_input)
    # Same keying as the validator: a later node with a duplicate id wins.
    pending = {node.node_id: node for node in nodes}
    schemas: dict[str, list[DerivedColumn] | None] = {}
    progress = True
    while pending and progress:
        progress = False
        for node_id in list(pending):
            node = pending[node_id]
            if not all(ref in schemas for ref in node.inputs):
                continue
            inputs = [schemas[ref] for ref in node.inputs]
            if any(schema is None for schema in inputs):
                schemas[node_id] = None
            else:
                try:
                    schemas[node_id] = derive_node_schema(
                        node, inputs, context, literals, ranges)  # type: ignore[arg-type]
                except (OperatorError, ValidationError, TypeError, ValueError, KeyError):
                    schemas[node_id] = None
            del pending[node_id]
            progress = True
    for node_id in pending:
        schemas[node_id] = None
    return schemas


# -- NODE_UNREACHABLE -----------------------------------------------------------

def unreachable_nodes(step: Any) -> list[str]:
    """Ids of the step's nodes that no root leads to, in plan order."""

    nodes = list(step.nodes)
    if step.continuation == "continue":
        roots = [decl.from_node for decl in step.materialize]
    else:
        roots = [output.from_node for output in step.outputs]
    ids = {node.node_id for node in nodes}
    edges: dict[str, list[str]] = {node_id: [] for node_id in ids}
    for node in nodes:
        edges[node.node_id].extend(ref for ref in node.inputs if ref in ids)
    reachable: set[str] = set()
    stack = [root for root in roots if root in ids]
    while stack:
        current = stack.pop()
        if current in reachable:
            continue
        reachable.add(current)
        stack.extend(edges[current])
    return [node.node_id for node in nodes if node.node_id not in reachable]


def unreachable_line(ids: Sequence[str]) -> str:
    kept, _more = _listing(ids, UNREACHABLE_MAX_IDS)
    return _fit(lambda parts: UNREACHABLE_LINE.format(ids=parts[0]), [kept], [len(ids)])


# -- COLUMN_UNKNOWN -------------------------------------------------------------

def _expression_columns(expr: Any) -> list[str]:
    kind = getattr(expr, "kind", None)
    if kind == "column":
        return [expr.name]
    if kind == "is_null":
        return _expression_columns(expr.operand)
    if kind in ("binary", "coalesce"):
        names: list[str] = []
        for operand in expr.operands:
            names.extend(_expression_columns(operand))
        return names
    return []


def _referenced(node: PlanNode, rest: str) -> tuple[list[str], str] | None:
    """(column names referenced at the part of the path after nodes[<id>], which
    input they are read from: "input", "left", "right" or "join keys"), or None
    when the path is not one this module reads."""

    params = node.params
    op = node.op
    if rest == "":
        if op == "project":
            return list(params.columns), "input"
        if op == "sort":
            return [key.column for key in params.keys], "input"
        if op == "aggregate":
            return list(params.group_by), "input"
        return None
    if rest == ".right_aliases" and op == "join":
        return list((params.right_aliases or {}).keys()), "right"
    match = _INDEXED.match(rest)
    if match is None:
        return None
    field, index, expr = match.group(1), int(match.group(2)), match.group(3)
    if field == "columns" and op == "derive" and expr:
        if index < len(params.columns):
            return _expression_columns(params.columns[index].expr), "input"
    elif field == "predicates" and op == "filter" and not expr:
        if index < len(params.predicates):
            return [params.predicates[index].column], "input"
    elif field == "measures" and op == "aggregate" and not expr:
        if index < len(params.measures):
            measure = params.measures[index]
            names = [] if measure.column is None else [measure.column]
            names += [key.column for key in measure.order_by or []]
            return names, "input"
    elif field == "keys" and op == "join" and not expr:
        if index < len(params.keys):
            key = params.keys[index]
            return [key.left_column, key.right_column], "join keys"
    return None


def _unique(names: Sequence[str]) -> list[str]:
    seen: list[str] = []
    for name in names:
        if name not in seen:
            seen.append(name)
    return seen


def column_lines(
    node: PlanNode,
    rest: str,
    schemas: dict[str, list[DerivedColumn] | None],
) -> list[str]:
    """The extra lines under one COLUMN_UNKNOWN issue at nodes[<node>]<rest>.

    No line when the schema of the input that is read cannot be computed: then
    the issue is a consequence of an earlier refusal, and naming a column as
    missing would say something that need not be true of the corrected plan."""

    found = _referenced(node, rest)
    if found is None:
        return []
    names, side = found
    inputs = [schemas.get(ref) for ref in node.inputs]

    def column_names(schema: list[DerivedColumn]) -> list[str]:
        return [shown(column.name) for column in schema]

    def raw_names(schema: list[DerivedColumn]) -> set[str]:
        return {column.name for column in schema}

    if side == "join keys":
        # The path names the key, not the side whose column is missing, so both
        # inputs are listed; each key column is looked up in its own side.
        if len(inputs) != 2 or inputs[0] is None or inputs[1] is None:
            return []
        left_name, right_name = names
        missing = [name for name, schema in ((left_name, inputs[0]),
                                             (right_name, inputs[1]))
                   if name not in raw_names(schema)]
        lists = [column_names(inputs[0]), column_names(inputs[1])]
        label = "input"

        def render_has(parts: list[str]) -> str:
            return HAS_SENTENCE.format(
                input="input", columns=f"left: {parts[0]}; right: {parts[1]}")
    else:
        if side == "right":
            if len(inputs) != 2:
                return []
            schema = inputs[1]
            label = "right input"
        else:
            if len(inputs) != 1:
                return []
            schema = inputs[0]
            label = "input"
        if schema is None:
            return []
        missing = [name for name in names if name not in raw_names(schema)]
        lists = [column_names(schema)]

        def render_has(parts: list[str]) -> str:
            return HAS_SENTENCE.format(input=label, columns=parts[0])

    missing = _unique(missing)[:MISSING_MAX_NAMES]
    declared: set[str] = set()
    reader: str | None = None
    if node.op == "derive":
        declared = {decl.name for decl in node.params.columns}
        # The column whose expression the path names: the one that reads.
        indexed = _INDEXED.match(rest)
        if indexed is not None and int(indexed.group(2)) < len(node.params.columns):
            reader = node.params.columns[int(indexed.group(2))].name
    kept_lists = [_listing(items, INPUT_MAX_COLUMNS)[0] for items in lists]
    totals = [len(items) for items in lists]
    lines: list[str] = []
    for name in missing:
        text = shown(name)

        def render(parts: list[str], text: str = text) -> str:
            return MISSING_LINE.format(input=label, name=text, has=render_has(parts))

        lines.append(_fit(render, kept_lists, totals))
        # An expression that names its own column gets no such line: there is
        # nothing to keep and nothing to move.
        if name in declared and reader is not None and reader != name:
            line = SAME_DERIVE_LINE.format(name=text, reader=shown(reader))
            if len(line) > REPAIR_MESSAGE_CAP:
                line = SAME_DERIVE_SHORT_LINE.format(name=text)
            lines.append(line)
    return lines


# -- per issue ------------------------------------------------------------------

def diagnose(
    issues: Sequence[ValidationIssue],
    step: Any,
    generation_input: GenerationInput,
    context: ContextPackage,
) -> list[list[str]]:
    """The extra lines for each issue, in the issues' order (an empty list for
    an issue that gets none). Only the first issue with a given code and path
    gets lines: the validator may report a filter's missing column twice."""

    details: list[list[str]] = [[] for _ in issues]
    if step is None:
        return details
    try:
        schemas: dict[str, list[DerivedColumn] | None] | None = None
        by_id = {node.node_id: node for node in step.nodes}
        # Two nodes with one id: a path nodes[<id>] no longer says which node the
        # validator checked, and it checks some rules on every node while it
        # derives schemas for the later one only. No detail then, rather than a
        # detail about the wrong node (review of chain7, finding 1).
        if len(by_id) != len(step.nodes):
            return details
        seen: set[tuple[str, str]] = set()
        for position, entry in enumerate(issues):
            key = (entry.code, entry.path)
            if key in seen:
                continue
            seen.add(key)
            if entry.code == "NODE_UNREACHABLE":
                ids = unreachable_nodes(step)
                if ids:
                    details[position] = [unreachable_line(ids)]
            elif entry.code == "COLUMN_UNKNOWN":
                match = _NODE_PATH.match(entry.path)
                if match is None or match.group(1) not in by_id:
                    continue
                if schemas is None:
                    schemas = node_schemas(step.nodes, generation_input, context)
                details[position] = column_lines(
                    by_id[match.group(1)], match.group(2), schemas)
    except Exception:  # never into the planner call: no detail instead
        return [[] for _ in issues]
    return details


__all__ = [
    "INPUT_MAX_COLUMNS",
    "MISSING_MAX_NAMES",
    "NOT_SHOWN",
    "SHOWN_NAME",
    "UNREACHABLE_MAX_IDS",
    "column_lines",
    "diagnose",
    "node_schemas",
    "shown",
    "unreachable_line",
    "unreachable_nodes",
]
