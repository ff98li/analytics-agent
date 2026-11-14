"""Compiler dynamic-sqlcompile/v1 (release chain1).

Golden SQL pins the text of the compiled statements; the tests named
``test_pg_*`` also run them on a PostgreSQL holding the four demo tables and
compare the rows with values obtained by plain hand-written SQL.
"""

from __future__ import annotations

import copy
import datetime
import json
import math
import os
from pathlib import Path

import pytest

from analytics_agent.chain.sqlcompile import (
    ROW_CAP,
    VIEW_CELL_CHARS,
    VIEW_ROWS,
    VIEW_SOURCE_CTE,
    ChainRelation,
    CompileRefused,
    compile_prompt_view,
    compile_relation,
    execution_plan,
    quote_identifier,
    quote_literal,
)
from analytics_agent.chain.step import step_context, validate_step

from chain_support import (
    GOLDEN_DIR,
    INCOME,
    NEWS,
    ODD_TEXT,
    OHLC,
    binary,
    col,
    continue_step,
    feb_bars,
    lit,
    node,
    operator_case,
    require_pack,
    run_sql,
    scripted_steps,
)

FEB = ('symbol = \'AAPL\' AND "timestamp" >= \'2025-02-01 00:00:00+00\' '
       'AND "timestamp" < \'2025-03-01 00:00:00+00\'')


def compiled(nodes, root, pack=None, case=None, chain=None, context=None):
    pack = pack or require_pack()
    case = case or operator_case(pack)
    result = validate_step(continue_step(nodes, root), case, context or pack.context,
                           step_index=1)
    assert result.valid, [(i.code, i.path, i.message) for i in result.issues]
    return compile_relation(result.step.nodes, root, result.schemas, pack.binding, chain)


def golden(name: str, sql: str) -> None:
    """Compare with the pinned text; CHAIN_WRITE_GOLDEN=1 writes it instead."""

    path = GOLDEN_DIR / name
    if os.environ.get("CHAIN_WRITE_GOLDEN") == "1":
        path.write_text(sql + "\n", "utf-8")
    assert path.read_text("utf-8") == sql + "\n", name


def scripted_relations():
    pack = require_pack()
    case = pack.cases["chain-scripted-aapl-feb"]
    first, second = scripted_steps()
    one = validate_step(first, case, pack.context, step_index=1)
    relation = one.materialized
    chain = {relation.table: ChainRelation(
        relation.table, one.step.nodes, relation.from_node, one.schemas)}
    two = validate_step(second, case, step_context(pack.context, [relation]), step_index=2)
    return pack, one, two, chain


AGGREGATES = [
    node("stats", "aggregate", ["feb"], group_by=[], measures=[
        {"name": "rows", "func": "count", "declared_type": "integer"},
        {"name": "priced", "func": "count", "column": "open", "declared_type": "integer"},
        {"name": "symbols", "func": "count_distinct", "column": "symbol",
         "declared_type": "integer"},
        {"name": "low", "func": "min", "column": "open", "declared_type": "number"},
        {"name": "high", "func": "max", "column": "close", "declared_type": "number"},
        {"name": "volume", "func": "sum", "column": "volume", "declared_type": "integer"},
        {"name": "turnover", "func": "sum", "column": "close", "declared_type": "number"},
    ]),
]

OPERATORS = feb_bars(["AAPL", "NVDA"]) + [
    node("priced", "filter", ["feb"], predicates=[
        {"column": "open", "op": "gt", "value": 0},
        {"column": "close", "op": "between", "values": [1, 100000]},
        {"column": "volume", "op": "le", "value": 10**12},
        {"column": "symbol", "op": "not_in", "values": ["zzz-no-such-title"]},
        {"column": "symbol", "op": "ne", "value": ODD_TEXT},
    ]),
    node("calc", "derive", ["priced"], columns=[
        {"name": "spread", "declared_type": "number",
         "expr": binary("subtract", col("close"), col("open"))},
        {"name": "up", "declared_type": "boolean",
         "expr": binary("and", binary("ge", col("close"), col("open")),
                        binary("ne", col("symbol"), lit("text", ODD_TEXT)))},
        {"name": "volume0", "declared_type": "integer",
         "expr": {"kind": "coalesce", "operands": [col("volume"), lit("integer", 0)]}},
        {"name": "no_volume", "declared_type": "boolean",
         "expr": {"kind": "is_null", "operand": col("volume")}},
        {"name": "ratio", "declared_type": "number",
         "expr": binary("divide", col("close"), binary("subtract", col("open"), col("open")))},
    ]),
    node("slim", "project", ["calc"],
         columns=["symbol", "timestamp", "spread", "up", "volume0", "no_volume", "ratio"],
         rename={"timestamp": "bar_time", "spread": "close_minus_open"}),
    node("ordered", "sort", ["slim"], keys=[
        {"column": "close_minus_open", "direction": "desc"},
        {"column": "bar_time", "direction": "asc"}]),
    node("top", "limit", ["ordered"], count=5),
]


def test_golden_sql_of_the_scripted_steps() -> None:
    pack, one, two, chain = scripted_relations()
    first = compile_relation(one.step.nodes, "ret", one.schemas, pack.binding)
    golden("scripted-s1-feb_ohlc.sql", first.sql)
    plan = execution_plan(two.step.nodes, two.step.outputs)
    assert plan == {"roots": ["joined", "top3"], "not_run": ["note"],
                    "downstream_of_text_node": []}
    joined = compile_relation(two.step.nodes, "joined", two.schemas, pack.binding, chain)
    top3 = compile_relation(two.step.nodes, "top3", two.schemas, pack.binding, chain)
    golden("scripted-s2-joined.sql", joined.sql)
    golden("scripted-s2-top3.sql", top3.sql)
    assert first.order == "canonical" and top3.order == "sort"
    # The step-1 relation is recomputed inside the step-2 statement.
    body = first.sql.rsplit("\nSELECT ", 1)[0][len("WITH "):]
    assert body in joined.sql
    for relation in (first, joined, top3):
        assert relation.sql.startswith("WITH ")
        assert relation.sql.endswith(f"LIMIT {ROW_CAP + 1}")
        assert ";" not in relation.sql


def test_golden_sql_of_the_other_operators() -> None:
    golden("operators-top.sql", compiled(OPERATORS, "top").sql)
    golden("operators-aggregates.sql", compiled(feb_bars(["AAPL", "NVDA"]) + AGGREGATES,
                                                "stats").sql)


def test_braces_are_doubled_only_in_the_template() -> None:
    relation = compiled(OPERATORS, "top")
    assert "{x}" in relation.sql and "{{x}}" in relation.sql_template
    # The worker renders every template with str.format().
    assert relation.sql_template.format() == relation.sql
    assert "E'O''Brien {x} \\\\ 100% \"q\"'" in relation.sql


def test_literals_and_identifiers_are_quoted() -> None:
    assert quote_identifier('fact_news-metadata') == '"fact_news-metadata"'
    assert quote_identifier('a"b') == '"a""b"'
    assert quote_literal("it's", "text") == "'it''s'"
    assert quote_literal("a\\'; DROP TABLE x; --", "text") == "E'a\\\\''; DROP TABLE x; --'"
    assert quote_literal(5, "integer") == "CAST(5 AS bigint)"
    assert quote_literal(5, "number") == "CAST(5 AS double precision)"
    assert quote_literal(-0.5, "number") == "CAST(-0.5 AS double precision)"
    assert quote_literal(True, "boolean") == "TRUE"
    assert quote_literal("2025-03-01T00:00:00Z", "timestamp") == "TIMESTAMP '2025-03-01 00:00:00'"
    assert quote_literal("2025-03-01", "date") == "DATE '2025-03-01'"
    for value, value_type in [
        ("a\x00b", "text"), (2**63, "integer"), (True, "integer"), (float("inf"), "number"),
        ("2025-03-01 00:00:00", "timestamp"), ("2025-03-01'--", "date"), ("x", "json"),
    ]:
        with pytest.raises(CompileRefused):
            quote_literal(value, value_type)
    for name in ("", "a\x00b", "x" * 64):
        with pytest.raises(CompileRefused):
            quote_identifier(name)


def test_refusals() -> None:
    pack = require_pack()
    case = pack.cases["chain-scripted-aapl-feb"]
    _first, second = scripted_steps()
    _pack, one, two, chain = scripted_relations()
    with pytest.raises(CompileRefused) as text_node:
        compile_relation(two.step.nodes, "note", two.schemas, pack.binding, chain)
    assert text_node.value.code == "TEXT_NODE"
    # A chain table the trajectory never materialized has no binding.
    with pytest.raises(CompileRefused) as unbound:
        compile_relation(two.step.nodes, "joined", two.schemas, pack.binding, {})
    assert unbound.value.code == "TABLE_UNBOUND"
    long_name = feb_bars() + [node("p", "project", ["feb"], columns=["symbol"],
                                   rename={"symbol": "s" * 64})]
    result = validate_step(continue_step(long_name, "p"), case, pack.context, step_index=1)
    assert result.valid
    with pytest.raises(CompileRefused) as too_long:
        compile_relation(result.step.nodes, "p", result.schemas, pack.binding)
    assert too_long.value.code == "IDENTIFIER_UNSUPPORTED"


def test_execution_plan_keeps_only_what_can_run() -> None:
    _pack, _one, two, _chain = scripted_relations()
    nodes = list(two.step.nodes)
    # A relational node that reads a text node cannot run, and makes the
    # relational node it also reads a root.
    extra = copy.deepcopy(nodes[0])
    plan = execution_plan(nodes, two.step.outputs)
    assert plan["roots"] == ["joined", "top3"] and plan["not_run"] == ["note"]
    from analytics_agent.dynamic.models import PlanNode

    after = PlanNode.model_validate(node("after", "project", ["note"], columns=["snapshot"]))
    plan = execution_plan(nodes + [after], two.step.outputs)
    assert plan["downstream_of_text_node"] == ["after"]
    assert extra.node_id == "market"


# -- rows on the demo tables ---------------------------------------------------


def test_pg_scripted_rows_match_hand_written_sql() -> None:
    pack, one, two, chain = scripted_relations()
    first = run_sql(compile_relation(one.step.nodes, "ret", one.schemas, pack.binding).sql)
    hand = run_sql(
        f'SELECT count(*) AS bars, sum(volume) AS total_volume FROM demo.fact_ohlc_10m WHERE {FEB}')
    opened = run_sql(f'SELECT open, "timestamp" AT TIME ZONE \'UTC\' AS ts FROM demo.fact_ohlc_10m '
                     f'WHERE {FEB} ORDER BY "timestamp" ASC LIMIT 1')[0]
    closed = run_sql(f'SELECT close, "timestamp" AT TIME ZONE \'UTC\' AS ts FROM demo.fact_ohlc_10m '
                     f'WHERE {FEB} ORDER BY "timestamp" DESC LIMIT 1')[0]
    assert len(first) == 1
    row = first[0]
    assert row["bars"] == hand[0]["bars"] == 1794
    assert row["total_volume"] == hand[0]["total_volume"]
    assert (row["first_open"], row["first_timestamp"]) == (opened["open"], opened["ts"])
    assert (row["last_close"], row["last_timestamp"]) == (closed["close"], closed["ts"])
    assert row["first_timestamp"] == datetime.datetime(2025, 2, 3, 9, 0, 1)
    assert math.isclose(row["return_percent"],
                        100 * (closed["close"] / opened["open"] - 1), rel_tol=1e-12)

    joined = run_sql(compile_relation(two.step.nodes, "joined", two.schemas, pack.binding, chain).sql)
    income = run_sql(
        "SELECT date, period, revenue FROM demo.fact_financials_std_fmp__fmp_income_statement "
        "WHERE symbol = 'AAPL' AND period IN ('Q1','Q2','Q3','Q4') "
        'ORDER BY date COLLATE "C" DESC LIMIT 1')[0]
    assert len(joined) == 1
    assert joined[0]["bars"] == 1794 and joined[0]["income_missing"] is False
    assert (joined[0]["income_date"], joined[0]["period"], joined[0]["revenue"]) == (
        income["date"], income["period"], income["revenue"])
    assert joined[0]["income_date"] == "2024-12-28"

    top3 = run_sql(compile_relation(two.step.nodes, "top3", two.schemas, pack.binding, chain).sql)
    ids = run_sql('SELECT id FROM demo."fact_news-metadata" WHERE symbol = \'AAPL\' '
                  'ORDER BY "publishedDate" COLLATE "C" DESC, id COLLATE "C" ASC LIMIT 3')
    assert [r["id"] for r in top3] == [r["id"] for r in ids]


def test_pg_aggregates_and_empty_input() -> None:
    both = '"timestamp" >= \'2025-02-01 00:00:00+00\' AND "timestamp" < \'2025-03-01 00:00:00+00\' ' \
           "AND symbol IN ('AAPL', 'NVDA')"
    stats = run_sql(compiled(feb_bars(["AAPL", "NVDA"]) + AGGREGATES, "stats").sql)
    hand = run_sql(
        "SELECT count(*) AS rows, count(open) AS priced, count(DISTINCT symbol) AS symbols, "
        "min(open) AS low, max(close) AS high, sum(volume) AS volume, "
        f"sum(close::numeric)::double precision AS turnover FROM demo.fact_ohlc_10m WHERE {both}")
    assert stats == [dict(hand[0])]
    assert stats[0]["symbols"] == 2

    empty = copy.deepcopy(feb_bars())
    window = empty[1]["params"]["predicates"]
    window[1]["value"], window[2]["value"] = window[2]["value"], window[1]["value"]
    assert run_sql(compiled(empty + AGGREGATES, "stats").sql) == []


def test_pg_filter_project_derive_sort_limit() -> None:
    rows = run_sql(compiled(OPERATORS, "top").sql)
    hand = run_sql(
        'SELECT symbol, "timestamp" AT TIME ZONE \'UTC\' AS bar_time, close - open AS close_minus_open, '
        "close >= open AS up, coalesce(volume, 0) AS volume0, volume IS NULL AS no_volume "
        "FROM demo.fact_ohlc_10m WHERE symbol IN ('AAPL', 'NVDA') "
        'AND "timestamp" >= \'2025-02-01 00:00:00+00\' AND "timestamp" < \'2025-03-01 00:00:00+00\' '
        "AND open > 0 AND close BETWEEN 1 AND 100000 AND volume <= 1000000000000 "
        'ORDER BY close - open DESC, "timestamp" ASC, symbol COLLATE "C" ASC LIMIT 5')
    assert len(rows) == 5
    assert list(rows[0]) == ["symbol", "bar_time", "close_minus_open", "up", "volume0",
                             "no_volume", "ratio"]
    for got, want in zip(rows, hand):
        assert all(got[key] == want[key] for key in want), (got, want)
        assert got["ratio"] is None  # divide by zero yields null


def test_pg_row_cap_and_canonical_limit() -> None:
    rows = run_sql(compiled(feb_bars(), "feb").sql)
    assert len(rows) == ROW_CAP + 1
    # limit without a sort keeps the first rows in all-column order.
    limited = run_sql(compiled(feb_bars() + [node("few", "limit", ["feb"], count=4)], "few").sql)
    hand = run_sql(f'SELECT "timestamp" AT TIME ZONE \'UTC\' AS ts FROM demo.fact_ohlc_10m '
                   f'WHERE {FEB} ORDER BY symbol COLLATE "C", "timestamp" LIMIT 4')
    assert [r["timestamp"] for r in limited] == [r["ts"] for r in hand]


def test_pg_joins_and_null_predicates() -> None:
    per_symbol = feb_bars(["AAPL", "NVDA"]) + [
        node("counts", "aggregate", ["feb"], group_by=["symbol"], measures=[
            {"name": "bars", "func": "count", "declared_type": "integer"}]),
        node("income", "scan", [], table=INCOME, columns=["symbol", "date", "period"]),
        node("aapl", "filter", ["income"], predicates=[
            {"column": "symbol", "op": "eq", "value": "AAPL"},
            {"column": "period", "op": "in", "values": ["Q1", "Q2", "Q3", "Q4"]}]),
        node("by_date", "sort", ["aapl"], keys=[{"column": "date", "direction": "desc"}]),
        node("latest", "limit", ["by_date"], count=1),
    ]
    left = run_sql(compiled(per_symbol + [node(
        "j", "join", ["counts", "latest"], how="left",
        keys=[{"left_column": "symbol", "right_column": "symbol"}],
        right_aliases={"symbol": "income_symbol"}, missing_flag="no_income")], "j").sql)
    assert [(r["symbol"], r["income_symbol"], r["date"], r["no_income"]) for r in left] == [
        ("AAPL", "AAPL", "2024-12-28", False), ("NVDA", None, None, True)]
    assert left[0]["bars"] == 1794
    inner = run_sql(compiled(per_symbol + [node(
        "j", "join", ["counts", "latest"], how="inner",
        keys=[{"left_column": "symbol", "right_column": "symbol"}],
        right_aliases={"symbol": "income_symbol"})], "j").sql)
    assert [r["symbol"] for r in inner] == ["AAPL"]

    # ne and not_in on real titles (none of them is null; nulls are covered by
    # test_pg_null_semantics).
    titles = [node("news", "scan", [], table=NEWS, columns=["id", "title"]),
              node("f", "filter", ["news"], predicates=[
                  {"column": "title", "op": "ne", "value": "zzz-no-such-title"},
                  {"column": "title", "op": "not_in", "values": [ODD_TEXT]}]),
              node("n", "aggregate", ["f"], group_by=[], measures=[
                  {"name": "rows", "func": "count", "declared_type": "integer"}])]
    counted = run_sql(compiled(titles, "n").sql)
    hand = run_sql('SELECT count(*) AS rows FROM demo."fact_news-metadata" WHERE title IS NOT NULL')
    assert counted == [dict(hand[0])]


def test_pg_null_semantics() -> None:
    """Nulls made by a left join: NVDA has no income row, so its income columns are null."""

    joined = feb_bars(["AAPL", "NVDA"]) + [
        node("counts", "aggregate", ["feb"], group_by=["symbol"], measures=[
            {"name": "bars", "func": "count", "declared_type": "integer"}]),
        node("income", "scan", [], table=INCOME, columns=["symbol", "date", "revenue"]),
        node("aapl", "filter", ["income"], predicates=[
            {"column": "symbol", "op": "eq", "value": "AAPL"}]),
        node("by_date", "sort", ["aapl"], keys=[{"column": "date", "direction": "desc"}]),
        node("latest", "limit", ["by_date"], count=1),
        node("j", "join", ["counts", "latest"], how="left",
             keys=[{"left_column": "symbol", "right_column": "symbol"}],
             right_aliases={"symbol": "income_symbol"}),
    ]
    base = run_sql(compiled(joined, "j").sql)
    assert [(r["symbol"], r["income_symbol"], r["revenue"] is None) for r in base] == [
        ("AAPL", "AAPL", False), ("NVDA", None, True)]
    # A null column satisfies no predicate, ne and not_in included.
    for predicate in ({"column": "income_symbol", "op": "ne", "value": "zzz-no-such-title"},
                      {"column": "income_symbol", "op": "not_in", "values": [ODD_TEXT]},
                      {"column": "revenue", "op": "ge", "value": 0}):
        kept = run_sql(compiled(joined + [node("k", "filter", ["j"], predicates=[predicate])],
                                "k").sql)
        assert [r["symbol"] for r in kept] == ["AAPL"], predicate
    # Measures over a group whose values are all null.
    measured = run_sql(compiled(joined + [node(
        "m", "aggregate", ["j"], group_by=["symbol"], measures=[
            {"name": "rows", "func": "count", "declared_type": "integer"},
            {"name": "dated", "func": "count", "column": "date", "declared_type": "integer"},
            {"name": "dates", "func": "count_distinct", "column": "date",
             "declared_type": "integer"},
            {"name": "total", "func": "sum", "column": "revenue", "declared_type": "number"},
            {"name": "least", "func": "min", "column": "revenue", "declared_type": "number"},
            {"name": "first_date", "func": "first", "column": "date", "declared_type": "text",
             "order_by": [{"column": "symbol", "direction": "asc"}]},
            {"name": "last_revenue", "func": "last", "column": "revenue",
             "declared_type": "number",
             "order_by": [{"column": "bars", "direction": "desc"}]},
        ])], "m").sql)
    assert measured[0]["symbol"] == "AAPL" and measured[0]["dated"] == 1
    assert measured[0]["total"] == base[0]["revenue"]
    assert measured[1] == {"symbol": "NVDA", "rows": 1, "dated": 0, "dates": 0, "total": None,
                           "least": None, "first_date": None, "last_revenue": None}
    # Arithmetic with a null operand is null; coalesce replaces it; is_null sees it.
    derived = run_sql(compiled(joined + [node("d", "derive", ["j"], columns=[
        {"name": "twice", "declared_type": "number",
         "expr": binary("multiply", col("revenue"), lit("integer", 2))},
        {"name": "or_zero", "declared_type": "number",
         "expr": {"kind": "coalesce", "operands": [col("revenue"), lit("number", 0)]}},
        {"name": "missing", "declared_type": "boolean",
         "expr": {"kind": "is_null", "operand": col("revenue")}},
        {"name": "positive", "declared_type": "boolean",
         "expr": binary("gt", col("revenue"), lit("integer", 0))},
    ])], "d").sql)
    assert (derived[1]["twice"], derived[1]["or_zero"], derived[1]["missing"],
            derived[1]["positive"]) == (None, 0.0, True, None)
    assert derived[0]["twice"] == 2 * base[0]["revenue"] and derived[0]["missing"] is False
    # Nulls sort last in both directions.
    for direction in ("asc", "desc"):
        ordered = run_sql(compiled(joined + [node("s", "sort", ["j"], keys=[
            {"column": "revenue", "direction": direction}])], "s").sql)
        assert [r["symbol"] for r in ordered] == ["AAPL", "NVDA"], direction


def test_pg_chain_scan_recomputes_the_earlier_relation() -> None:
    pack, one, _two, chain = scripted_relations()
    context = step_context(pack.context, [one.materialized])
    again = [node("m", "scan", [], table="chain.s1_feb_ohlc", columns=["symbol", "bars"])]
    rows = run_sql(compiled(again, "m", pack=pack, case=pack.cases["chain-scripted-aapl-feb"],
                            chain=chain, context=context).sql)
    assert rows == [{"symbol": "AAPL", "bars": 1794}]


# -- release chain8: the prompt view -----------------------------------------

CHAIN8_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "chain8-adapter"


def chain7_statements():
    """chain7's 12 compiled statements, each recompiled from its recorded
    candidate in the context and with the chain relations its earlier steps
    made: (trajectory, op id, recorded, compiled relation, view)."""

    pack = require_pack()
    fixture = json.loads((CHAIN8_FIXTURES / "chain7-compiled.json").read_text("utf-8"))
    found = []
    for entry in fixture["trajectories"]:
        case = pack.cases[entry["case_id"]]
        materialized, relations = [], {}
        for step in entry["steps"]:
            if not step["compiled"]:
                continue  # a refused step emitted nothing and made no relation
            result = validate_step(step["candidate"], case,
                                   step_context(pack.context, materialized),
                                   step_index=step["step_index"])
            assert result.valid, (entry["trajectory_id"], step["step_index"])
            for recorded in step["compiled"]:
                args = (result.step.nodes, recorded["node_id"], result.schemas, pack.binding,
                        relations)
                found.append((entry["trajectory_id"], recorded["op_id"], recorded,
                              compile_relation(*args), compile_prompt_view(*args)))
            if result.kind == "continue":
                relation = result.materialized
                materialized.append(relation)
                relations[relation.table] = ChainRelation(
                    relation.table, list(result.step.nodes), relation.from_node, result.schemas)
    assert len(found) == fixture["statements"] == 12
    return found


def test_compile_relation_equals_chain7_recorded_sql() -> None:
    for trajectory_id, op_id, recorded, relation, _view in chain7_statements():
        assert relation.sql == recorded["sql"], (trajectory_id, op_id)


def test_prompt_view_equals_the_contract_template() -> None:
    plan = json.loads((CHAIN8_FIXTURES / "plan-pass-a.json").read_text("utf-8"))
    (view_op,) = [op for op in plan["ops"] if op["id"] == "s3_v1"]
    (found,) = [item for item in chain7_statements()
                if item[0] == "f1-news-lite-s0" and item[1] == "s3_r1"]
    _, _, _, relation, view = found
    assert view.sql_template == view_op["data_spec"]["template"]
    assert view.sql.startswith(f"WITH {VIEW_SOURCE_CTE} AS (\n{relation.sql}\n)\nSELECT ")
    assert view.sql.endswith(f" LIMIT {VIEW_ROWS}")
    assert (view.root, view.columns, view.order, view.ctes) == (
        relation.root, relation.columns, relation.order, relation.ctes)
    assert VIEW_CELL_CHARS == 2000 and VIEW_ROWS == 20


def test_prompt_view_cuts_text_cells_only_and_keeps_braces_out_of_the_sql() -> None:
    pack = require_pack()
    nodes = feb_bars() + [node("few", "limit", ["feb"], count=3),
                          node("odd", "filter", ["few"], predicates=[
                              {"column": "symbol", "op": "ne", "value": ODD_TEXT}])]
    result = validate_step(continue_step(nodes, "odd"), operator_case(pack), pack.context,
                           step_index=1)
    assert result.valid
    view = compile_prompt_view(result.step.nodes, "odd", result.schemas, pack.binding)
    assert 'CASE WHEN char_length(chain_view_source."symbol") > 2000' in view.sql
    assert 'chain_view_source."open" AS "open"' in view.sql
    assert "{x}" in view.sql and "{{x}}" in view.sql_template
    assert view.sql_template.replace("{{", "{").replace("}}", "}") == view.sql


def view_cut(value):
    if isinstance(value, str) and len(value) > VIEW_CELL_CHARS:
        return (value[:VIEW_CELL_CHARS] + f" [cut: {len(value)} characters in all, the first "
                f"{VIEW_CELL_CHARS} shown]")
    return value


def test_pg_prompt_view_is_the_first_rows_of_the_final() -> None:
    for trajectory_id, op_id, _recorded, relation, view in chain7_statements():
        rows = run_sql(relation.sql)
        expected = [{k: view_cut(v) for k, v in row.items()} for row in rows[:VIEW_ROWS]]
        assert run_sql(view.sql) == expected, (trajectory_id, op_id)
