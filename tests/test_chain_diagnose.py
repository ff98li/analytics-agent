"""Detail lines of the repair message (release chain7, items 1 and 2).

Expected lines are written by hand from the approved templates; the issue
lines come from the validator. The test on the two recorded refusals of
chain6 reads what is unreachable or missing from the code's own result and
checks it against the plan, without a judgement of the plan written here.
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path

import pytest

from analytics_agent.chain.adapter import Engine, ModelReply, Trajectory
from analytics_agent.chain.diagnose import (
    column_lines,
    diagnose,
    node_schemas,
    unreachable_line,
    unreachable_nodes,
)
from analytics_agent.chain.prompt import (
    PROMPT_VERSION,
    REPAIR_MAX_LINES,
    REPAIR_MESSAGE_CAP,
    REPAIR_VERSION,
    messages_sha256,
    repair_issue_lines,
)
from analytics_agent.chain.step import ChainStep, step_context, validate_step

from chain_support import (
    INCOME,
    OHLC,
    binary,
    col,
    continue_step,
    feb_bars,
    lit,
    node,
    require_pack,
)
from test_chain_prompt import CHAIN2_R2_FIRST_PROMPT_SHA256

SCRIPTED = "chain-scripted-aapl-feb"
BARS_COLUMNS = "symbol, timestamp, open, close, volume"
UNREACHABLE_TAIL = ". Remove them from this step, or connect them so that they lead to the root."


def same_derive_line(name: str, reader: str) -> str:
    # Written by hand from the approved wording as the review of chain7 left it:
    # the line names the column that is defined here and the column that reads it.
    return (f'  - "{name}" is defined in this same derive node. A derive expression reads '
            f'only the columns of its input. Keep "{name}" in this node and move "{reader}", '
            "which reads it, to a second derive node that takes this node as input.")

CHAIN6 = Path(__file__).resolve().parents[2] / (
    ".agent-workflow/tasks/20260924-four-case-product-test/release-chain6/collected/"
    "job-1124885/stack-logs-1124885-xgph12/chain/adapter")


def report(candidate: dict, case: str = SCRIPTED):
    """(validation, report lines) as the adapter builds them for a refused step."""

    pack = require_pack()
    context = step_context(pack.context, [])
    result = validate_step(candidate, pack.cases[case], context, step_index=1)
    assert not result.valid and result.layer == "validation"
    details = diagnose(result.issues, result.step, pack.cases[case], context)
    lines = repair_issue_lines(result.issues, result.contract_errors,
                               result.contract_error_count, details=details)
    return result, lines


def issue_lines(result) -> list[str]:
    return [f"- {i.code} at {i.path}: {i.message}" for i in result.issues]


def assert_issue_lines_unchanged(result, lines: list[str]) -> None:
    # Every issue's own line is the validator's, and in the validator's order.
    assert [line for line in lines if line.startswith("- ")] == issue_lines(result)


def derive(node_id: str, inputs: list[str], *columns: tuple[str, str, dict]) -> dict:
    return node(node_id, "derive", inputs, columns=[
        {"name": name, "declared_type": declared, "expr": expr}
        for name, declared, expr in columns])


def scan(node_id: str) -> dict:
    return node(node_id, "scan", [], table=OHLC, columns=["symbol"])


# -- item 1: the nodes that lead nowhere -----------------------------------------

def test_the_unreachable_ids_are_listed_in_plan_order() -> None:
    nodes = [scan("z9")] + feb_bars()[:1] + [scan("a1")] + feb_bars()[1:] + [scan("m5")]
    result, lines = report(continue_step(nodes, "feb"))
    assert lines == [
        "- NODE_UNREACHABLE at nodes: 3 node(s) not reachable from output bindings",
        "  - the nodes that lead nowhere: z9, a1, m5" + UNREACHABLE_TAIL,
    ]
    assert_issue_lines_unchanged(result, lines)


def test_more_than_sixteen_unreachable_ids_are_capped() -> None:
    dangling = [scan(f"d{n:02d}") for n in range(20)]
    result, lines = report(continue_step(feb_bars() + dangling, "feb"))
    ids = ", ".join(f"d{n:02d}" for n in range(16))
    assert lines[1] == f"  - the nodes that lead nowhere: {ids} and 4 more" + UNREACHABLE_TAIL
    assert_issue_lines_unchanged(result, lines)


def test_sixteen_unreachable_ids_are_all_listed() -> None:
    line = unreachable_line([f"d{n:02d}" for n in range(16)])
    listed = line.split(": ", 1)[1].split(UNREACHABLE_TAIL)[0]
    assert listed == ", ".join(f"d{n:02d}" for n in range(16))


def test_the_roots_of_a_final_and_of_a_continue_step() -> None:
    nodes = feb_bars() + [scan("x"), node("lim", "limit", ["x"], count=1)]
    final = ChainStep.model_validate({
        "disposition": "generate", "continuation": "final", "nodes": nodes,
        "outputs": [{"name": "a", "from": "feb", "field": "symbol", "nullable": False}]})
    assert unreachable_nodes(final) == ["x", "lim"]
    to_lim = ChainStep.model_validate(continue_step(nodes, "lim"))
    assert unreachable_nodes(to_lim) == ["bars", "feb"]


def test_an_unreachable_line_stays_within_the_cap() -> None:
    ids = [f"{n:02d}" + "x" * 58 for n in range(20)]
    line = unreachable_line(ids)
    assert len(line) <= REPAIR_MESSAGE_CAP
    listed = line.split(": ", 1)[1].split(UNREACHABLE_TAIL)[0]
    shown, more = re.fullmatch(r"(.*) and (\d+) more", listed).groups()
    names = shown.split(", ")
    # Whole ids only, in order, and the count covers every id left out.
    assert names == ids[:len(names)] and len(names) + int(more) == 20


# -- item 2: the missing column ----------------------------------------------------

def test_the_missing_column_is_named_with_the_input_s_columns() -> None:
    nodes = feb_bars() + [derive("d", ["feb"], ("r", "number", col("nope")))]
    result, lines = report(continue_step(nodes, "d"))
    assert lines == [
        "- COLUMN_UNKNOWN at nodes[d].columns[0].expr: column is not present in input schema",
        f'  - not a column of that node\'s input: "nope". The input has: {BARS_COLUMNS}.',
    ]


def test_each_missing_name_gets_a_line_at_most_four() -> None:
    expr = binary("add", binary("add", col("m1"), col("open")),
                  binary("add", col("m2"), binary("add", col("m3"),
                         binary("add", col("m4"), col("m5")))))
    nodes = feb_bars() + [derive("d", ["feb"], ("r", "number", expr))]
    _result, lines = report(continue_step(nodes, "d"))
    assert lines[1:] == [
        f'  - not a column of that node\'s input: "{name}". The input has: {BARS_COLUMNS}.'
        for name in ("m1", "m2", "m3", "m4")]


def test_the_same_derive_sentence_appears_exactly_for_a_name_of_that_node() -> None:
    expr = binary("add", col("a"), col("nope"))
    nodes = feb_bars() + [derive("d", ["feb"], ("a", "number", col("open")),
                                 ("b", "number", expr))]
    result, lines = report(continue_step(nodes, "d"))
    assert lines == [
        "- COLUMN_UNKNOWN at nodes[d].columns[1].expr: column is not present in input schema",
        f'  - not a column of that node\'s input: "a". The input has: {BARS_COLUMNS}.',
        same_derive_line("a", "b"),
        f'  - not a column of that node\'s input: "nope". The input has: {BARS_COLUMNS}.',
    ]
    # A later declaration of the same node counts too; a name of another node does not.
    later = feb_bars() + [derive("d", ["feb"], ("b", "number", col("c")),
                                 ("c", "number", col("open")))]
    _result, lines = report(continue_step(later, "d"))
    assert lines[2] == same_derive_line("c", "b")
    other = feb_bars() + [derive("e", ["feb"], ("c", "number", col("open"))),
                          derive("d", ["feb"], ("b", "number", col("c")))]
    _result, lines = report(continue_step(other + [
        node("j", "join", ["e", "d"], how="inner",
             keys=[{"left_column": "symbol", "right_column": "symbol"}])], "j"))
    assert not any("same derive node" in line for line in lines)


def test_an_expression_that_names_its_own_column_gets_no_same_derive_line() -> None:
    # Nothing to keep and nothing to move: the column would read itself.
    nodes = feb_bars() + [derive("d", ["feb"], ("x", "number", col("x")))]
    _result, lines = report(continue_step(nodes, "d"))
    assert lines == [
        "- COLUMN_UNKNOWN at nodes[d].columns[0].expr: column is not present in input schema",
        f'  - not a column of that node\'s input: "x". The input has: {BARS_COLUMNS}.',
    ]


def test_a_same_derive_line_that_would_pass_the_cap_is_the_short_one() -> None:
    name, reader = "a" * 64, "b" * 64
    nodes = feb_bars() + [derive("d", ["feb"], (name, "number", col("open")),
                                 (reader, "number", col(name)))]
    _result, lines = report(continue_step(nodes, "d"))
    assert len(same_derive_line(name, reader)) > REPAIR_MESSAGE_CAP
    assert lines[2] == (f'  - "{name}" is defined in this same derive node. Keep it there and '
                        "move the expression that reads it to a second derive node that takes "
                        "this node as input.")
    assert len(lines[2]) <= REPAIR_MESSAGE_CAP


def test_two_nodes_with_one_id_get_no_detail() -> None:
    # nodes[<id>] no longer says which node the validator checked.
    dangling = continue_step(feb_bars() + [scan("x"), scan("x")], "feb")
    result, lines = report(dangling)
    assert [i.code for i in result.issues] == ["NODE_ID_DUPLICATE", "NODE_UNREACHABLE"]
    assert lines == issue_lines(result)
    twice = continue_step(feb_bars() + [
        derive("d", ["feb"], ("r", "number", col("nope"))),
        derive("d", ["feb"], ("r", "number", col("nope2")))], "d")
    result, lines = report(twice)
    assert "COLUMN_UNKNOWN" in [i.code for i in result.issues]
    assert lines == issue_lines(result)


def test_a_name_that_is_not_identifier_like_is_not_echoed() -> None:
    nodes = feb_bars() + [derive("d", ["feb"], ("r", "number", col("x; drop")))]
    _result, lines = report(continue_step(nodes, "d"))
    assert lines[1] == ('  - not a column of that node\'s input: "<name not shown>". '
                        f"The input has: {BARS_COLUMNS}.")
    assert "drop" not in "\n".join(lines)
    # Also a column of the input whose name came from the candidate.
    renamed = feb_bars() + [
        node("p", "project", ["feb"], columns=["symbol", "open"], rename={"open": "o-x"}),
        derive("d", ["p"], ("r", "number", col("nope")))]
    _result, lines = report(continue_step(renamed, "d"))
    assert lines[1] == ('  - not a column of that node\'s input: "nope". '
                        "The input has: symbol, <name not shown>.")
    # Exactly 64 characters is shown, 65 is not.
    for name, shown in (("a" * 64, "a" * 64), ("a" * 65, "<name not shown>")):
        nodes = feb_bars() + [derive("d", ["feb"], ("r", "number", col(name)))]
        _result, lines = report(continue_step(nodes, "d"))
        assert lines[1].startswith(f'  - not a column of that node\'s input: "{shown}".')


def test_an_input_whose_schema_cannot_be_computed_gets_no_extra_line() -> None:
    # The filter refuses a symbol outside the allowed literals, so it has no
    # schema, nor has the limit after it. The COLUMN_UNKNOWN the validator then
    # reports at the derive follows from that refusal: "open" is a column of
    # the bars once the filter is right, so no line may call it missing.
    nodes = feb_bars(["MSFT"]) + [
        node("lim", "limit", ["feb"], count=5),
        derive("d", ["lim"], ("r", "number", col("open")))]
    result, lines = report(continue_step(nodes, "d"))
    assert [i.code for i in result.issues] == ["LITERAL_DOMAIN_UNKNOWN", "COLUMN_UNKNOWN"]
    assert lines == [
        issue_lines(result)[0],
        "- COLUMN_UNKNOWN at nodes[d].columns[0].expr: column is not present in input schema",
    ]
    pack = require_pack()
    schemas = node_schemas(result.step.nodes, pack.cases[SCRIPTED], pack.context)
    assert schemas["bars"] is not None
    assert schemas["feb"] is None and schemas["lim"] is None and schemas["d"] is None


def test_the_columns_of_a_join_s_inputs() -> None:
    income = node("inc", "scan", [], table=INCOME, columns=["symbol", "date"])
    keys = feb_bars() + [income, node("j", "join", ["feb", "inc"], how="inner",
                                      keys=[{"left_column": "nope", "right_column": "symbol"}])]
    result, lines = report(continue_step(keys, "j"))
    assert lines == [
        "- COLUMN_UNKNOWN at nodes[j].keys[0]: column is not present in input schema",
        '  - not a column of that node\'s input: "nope". The input has: '
        f"left: {BARS_COLUMNS}; right: symbol, date.",
    ]
    aliases = feb_bars() + [income, node(
        "j", "join", ["feb", "inc"], how="inner",
        keys=[{"left_column": "symbol", "right_column": "symbol"}],
        right_aliases={"nope": "x", "date": "d2"})]
    _result, lines = report(continue_step(aliases, "j"))
    assert lines[1:] == [
        '  - not a column of that node\'s right input: "nope". The right input has: '
        "symbol, date."]


def test_a_filter_column_reported_twice_gets_its_detail_once() -> None:
    nodes = feb_bars() + [node("f", "filter", ["feb"], predicates=[
        {"column": "nope", "op": "eq", "value": "AAPL"}])]
    result, lines = report(continue_step(nodes, "f"))
    detail = f'  - not a column of that node\'s input: "nope". The input has: {BARS_COLUMNS}.'
    paths = [i.path for i in result.issues]
    assert paths == ["nodes[f].predicates[0]", "nodes[f].predicates[0]"]
    assert lines == [issue_lines(result)[0], detail, issue_lines(result)[1]]


def test_project_sort_aggregate_and_measure_paths() -> None:
    cases = [
        (node("x", "project", ["feb"], columns=["symbol", "nope"]), "nodes[x]"),
        (node("x", "sort", ["feb"], keys=[{"column": "nope", "direction": "asc"}]), "nodes[x]"),
        (node("x", "aggregate", ["feb"], group_by=["nope"], measures=[
            {"name": "n", "func": "count", "declared_type": "integer"}]), "nodes[x]"),
        (node("x", "aggregate", ["feb"], group_by=[], measures=[
            {"name": "n", "func": "first", "column": "open", "declared_type": "number",
             "order_by": [{"column": "nope", "direction": "asc"}]}]), "nodes[x].measures[0]"),
    ]
    for extra, path in cases:
        result, lines = report(continue_step(feb_bars() + [extra], "x"))
        assert [i.path for i in result.issues] == [path]
        assert lines[1:] == [
            f'  - not a column of that node\'s input: "nope". The input has: {BARS_COLUMNS}.']


def test_a_scan_column_gets_no_detail() -> None:
    nodes = [node("bars", "scan", [], table=OHLC, columns=["symbol", "nope"])]
    result, lines = report(continue_step(nodes, "bars"))
    assert lines == issue_lines(result)


# -- the limits of the repair message -------------------------------------------

def test_the_limits_hold_with_the_extra_lines() -> None:
    def four(k: int) -> dict:
        return binary("add", binary("add", col(f"m{k}1"), col(f"m{k}2")),
                      binary("add", col(f"m{k}3"), col(f"m{k}4")))

    # Three derive nodes read the February bars, whose schema is known, and each
    # names four columns the bars do not have: twelve detail lines for a budget
    # of eight. A final step binds an output to each, so that all three are
    # roots; the output names are not the case's, which adds issues after the
    # three that matter here.
    nodes = feb_bars() + [derive(f"d{n}", ["feb"], (f"r{n}", "number", four(n)))
                          for n in range(3)]
    final = {"schema_version": "dynamic-chain-step/v1", "disposition": "generate",
             "continuation": "final", "nodes": nodes,
             "outputs": [{"name": f"o{n}", "from": f"d{n}", "field": f"r{n}",
                          "nullable": True} for n in range(3)]}
    result, lines = report(final)
    assert [i.path for i in result.issues][:3] == [
        f"nodes[d{n}].columns[0].expr" for n in range(3)]
    detail = [line for line in lines if line.startswith("  - ")]
    # At most REPAIR_MAX_LINES detail lines in the message, in issue order; the
    # issue that lost its lines says how many.
    assert len(detail) == REPAIR_MAX_LINES
    assert detail == [
        f'  - not a column of that node\'s input: "m{k}{j}". The input has: {BARS_COLUMNS}.'
        for k in range(2) for j in range(1, 5)]
    assert lines[:5] == [issue_lines(result)[0]] + detail[:4]
    assert lines[5:10] == [issue_lines(result)[1]] + detail[4:]
    assert lines[10:12] == [issue_lines(result)[2], "  (4 more not shown)"]
    assert_issue_lines_unchanged(result, lines)
    assert all(len(line) <= REPAIR_MESSAGE_CAP for line in lines)


def test_the_forty_column_cap_of_the_input_listing() -> None:
    names = [f"c{n:02d}" for n in range(48)]
    nodes = feb_bars()
    previous = "feb"
    for block in range(3):
        nodes.append(derive(f"w{block}", [previous], *[
            (name, "integer", lit("integer", 1)) for name in names[16 * block:16 * block + 16]]))
        previous = f"w{block}"
    nodes.append(derive("d", [previous], ("r", "number", col("nope"))))
    pack = require_pack()
    result = validate_step(continue_step(nodes, "d"), pack.cases[SCRIPTED], pack.context,
                           step_index=1)
    schemas = node_schemas(result.step.nodes, pack.cases[SCRIPTED], pack.context)
    columns = [c.name for c in schemas["w2"]]
    assert len(columns) == 53
    (line,) = column_lines(result.step.nodes[-1], ".columns[0].expr", schemas)
    listed = line.split("The input has: ", 1)[1].rstrip(".")
    shown, more = re.fullmatch(r"(.*) and (\d+) more", listed).groups()
    assert len(line) <= REPAIR_MESSAGE_CAP
    assert shown.split(", ") == columns[:len(shown.split(", "))]
    # Forty fit in the cap here, so the forty-column rule is what cuts the list.
    assert len(shown.split(", ")) == 40 and more == "13"


def test_a_failure_inside_the_diagnosis_gives_no_detail() -> None:
    pack = require_pack()
    nodes = feb_bars() + [derive("d", ["feb"], ("r", "number", col("nope")))]
    result = validate_step(continue_step(nodes, "d"), pack.cases[SCRIPTED], pack.context,
                           step_index=1)

    class Broken:
        continuation = "continue"

        @property
        def nodes(self):
            raise RuntimeError("boom")

    assert diagnose(result.issues, Broken(), pack.cases[SCRIPTED], pack.context) == [[]]
    assert diagnose(result.issues, None, pack.cases[SCRIPTED], pack.context) == [[]]


# -- the first two messages and the version ---------------------------------------

def test_the_first_two_messages_of_a_rewrite_did_not_change(tmp_path: Path) -> None:
    pack = require_pack()
    unreachable = continue_step(feb_bars() + [scan("z9")], "feb")
    asked = []

    class Source:
        def reply(self, step_index, messages, seed):
            asked.append(list(messages))
            text = json.dumps(unreachable)
            return ModelReply("local_http", True, content=copy.deepcopy(unreachable),
                              raw_text=text + " " * len(asked))

    trajectory = Trajectory("t1", pack.cases[SCRIPTED], 5, "model", Source())
    engine = Engine(pack, {"t1": trajectory}, tmp_path, max_rewrites=1)
    body = {"messages": [{"role": "system", "content": "x"},
                         {"role": "user", "content": "go"}]}
    engine.handle("t1", body, json.dumps(body).encode("utf-8"))
    assert PROMPT_VERSION == "dynamic-chain-planner/v2"
    assert REPAIR_VERSION == "dynamic-chain-repair/v2"
    assert len(asked) == 2 and len(asked[1]) == 4
    expected = CHAIN2_R2_FIRST_PROMPT_SHA256[SCRIPTED]
    assert messages_sha256(asked[0]) == expected
    assert messages_sha256(asked[1][:2]) == expected
    assert asked[1][3].content.splitlines()[1:3] == [
        "- NODE_UNREACHABLE at nodes: 1 node(s) not reachable from output bindings",
        "  - the nodes that lead nowhere: z9" + UNREACHABLE_TAIL]
    record = json.loads((tmp_path / "t1" / "trajectory.json").read_text("utf-8"))
    assert record["repair_version"] == "dynamic-chain-repair/v2"


# -- the two recorded refusals of chain6 ------------------------------------------

def _recorded(trajectory: str, attempt: int) -> dict:
    path = CHAIN6 / trajectory / "call-001.json"
    if not path.exists():
        pytest.skip(f"chain6 records not found at {path}")
    step = json.loads(path.read_text("utf-8"))["step"]
    return step["attempts"][attempt - 1]


# Read off the two recorded plans by hand (review of chain7, finding 3). In the
# f3 reply the step materializes n4 and the nodes n5 to n8 (the news branch) feed
# nothing. In the f2-pair reply n5 is a derive over the aggregate n4, whose
# columns are its group key and its five measures; n5 defines return_percent in
# columns[0] and reads it in columns[1], which defines nvda_minus_aapl_pp.
RECORDED_F3_LINES = ["  - the nodes that lead nowhere: n5, n6, n7, n8" + UNREACHABLE_TAIL]
RECORDED_F2_PAIR_LINES = [
    '  - not a column of that node\'s input: "return_percent". The input has: symbol, '
    "first_open, first_open_ts, last_close, last_close_ts, sum_volume.",
    same_derive_line("return_percent", "nvda_minus_aapl_pp"),
]


@pytest.mark.parametrize("trajectory, case, attempt, expected", [
    ("f3-income-news-lite-s0", "dev-v02-f3-income-news-lite", 3, RECORDED_F3_LINES),
    ("f3-income-news-lite-s0", "dev-v02-f3-income-news-lite", 5, RECORDED_F3_LINES),
    ("f2-pair-aapl-nvda-s0", "dev-v02-f2-pair-aapl-nvda", 2, RECORDED_F2_PAIR_LINES),
    ("f2-pair-aapl-nvda-s0", "dev-v02-f2-pair-aapl-nvda", 4, RECORDED_F2_PAIR_LINES),
])
def test_the_recorded_refusals_get_lines_that_name_what_the_code_found(
        trajectory: str, case: str, attempt: int, expected: list[str]) -> None:
    recorded = _recorded(trajectory, attempt)
    pack = require_pack()
    context = step_context(pack.context, [])
    candidate = json.loads(recorded["model"]["raw_text"])
    result = validate_step(candidate, pack.cases[case], context, step_index=1)
    # The validator still says what it said in the run.
    assert [i.model_dump(mode="python") for i in result.issues] == \
        recorded["validation"]["issues"]
    details = diagnose(result.issues, result.step, pack.cases[case], context)
    lines = repair_issue_lines(result.issues, details=details)
    assert_issue_lines_unchanged(result, lines)
    (issue,) = result.issues
    assert details[0] == expected
    (extra, *rest) = details[0]
    if issue.code == "NODE_UNREACHABLE":
        ids = unreachable_nodes(result.step)
        assert extra == f"  - the nodes that lead nowhere: {', '.join(ids)}" + UNREACHABLE_TAIL
        # As many as the validator counted, and none of them on a path to the root.
        assert len(ids) == int(issue.message.split(" ")[0])
        root = result.step.materialize[0].from_node
        inputs = {n.node_id: n.inputs for n in result.step.nodes}
        reached, stack = set(), [root]
        while stack:
            current = stack.pop()
            if current not in reached:
                reached.add(current)
                stack.extend(inputs[current])
        assert set(ids) == set(inputs) - reached and rest == []
    else:
        assert issue.code == "COLUMN_UNKNOWN"
        node_id = re.match(r"nodes\[([^\]]+)\]", issue.path).group(1)
        target = next(n for n in result.step.nodes if n.node_id == node_id)
        schemas = node_schemas(result.step.nodes, pack.cases[case], context)
        (upstream,) = target.inputs
        have = [c.name for c in schemas[upstream]]
        name = re.match(r'  - not a column of that node\'s input: "([^"]+)"', extra).group(1)
        assert name not in have
        assert extra.endswith(f"The input has: {', '.join(have)}.")
        declared = [decl.name for decl in target.params.columns]
        # The name is one the failing expression reads, and that expression's own
        # column is the reader the line names.
        index = int(re.search(r"columns\[(\d+)\]\.expr$", issue.path).group(1))
        reading = target.params.columns[index]
        assert name in json.dumps(reading.expr.model_dump(mode="json"))
        assert name in declared and reading.name != name
        assert rest == [same_derive_line(name, reading.name)]
