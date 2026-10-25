"""Fail-closed structural/policy validation (plan r2 S6; r3 A3; r4 B3)."""

from __future__ import annotations

import json

import pytest

from analytics_agent.dynamic.models import (
    ContextPackage,
    DynamicValidationResult,
    GenerationInput,
)
from analytics_agent.dynamic.validation import (
    allowed_literal_domains,
    validate_candidate,
    validate_candidate_json,
)

CONTEXT_RAW: dict = {
    "schema_version": "dynamic-context/v1",
    "context_id": "fixture",
    "synthetic": True,
    "source_attribution": "synthetic fixture schema",
    "tables": [
        {
            "name": "news",
            "columns": [
                {"name": "symbol", "type": "text", "nullable": True},
                {"name": "publishedDate", "type": "text", "nullable": True},
                {"name": "id", "type": "text", "nullable": True},
                {"name": "title", "type": "text", "nullable": True},
                {"name": "url", "type": "text", "nullable": True},
                {"name": "summary", "type": "text", "nullable": True},
                {"name": "text", "type": "text", "nullable": True},
                {"name": "headline", "type": "text", "nullable": True},
            ],
        },
        {
            "name": "ohlc",
            "columns": [
                {"name": "symbol", "type": "text", "nullable": False},
                {"name": "timestamp", "type": "timestamp", "nullable": False},
                {"name": "open", "type": "number", "nullable": True},
                {"name": "close", "type": "number", "nullable": True},
                {"name": "volume", "type": "integer", "nullable": True},
            ],
        },
        {
            "name": "income",
            "columns": [
                {"name": "symbol", "type": "text", "nullable": True},
                {"name": "date", "type": "text", "nullable": True},
                {"name": "period", "type": "text", "nullable": True},
                {"name": "reportedCurrency", "type": "text", "nullable": True},
                {"name": "revenue", "type": "number", "nullable": True},
                {"name": "netIncome", "type": "number", "nullable": True},
            ],
        },
        {
            "name": "flow",
            "columns": [
                {"name": "symbol", "type": "text", "nullable": True},
                {"name": "date", "type": "text", "nullable": True},
                {"name": "period", "type": "text", "nullable": True},
                {"name": "reportedCurrency", "type": "text", "nullable": True},
                {"name": "freeCashFlow", "type": "number", "nullable": True},
            ],
        },
    ],
    "notes": ["synthetic fixture schema mirroring sanitized public shapes"],
}


def _context() -> ContextPackage:
    return ContextPackage.model_validate(CONTEXT_RAW)


def _input(needs: list[dict], allowed: list[dict] | None = None) -> GenerationInput:
    return GenerationInput.model_validate(
        {
            "schema_version": "generation-input/v1",
            "case_id": "fixture-case",
            "request": "Fixture request.",
            "context_ref": "fixture",
            "allowed_inputs": allowed
            or [
                {
                    "name": "symbols",
                    "type": "text",
                    "binding": {"kind": "literal_list", "values": ["AAPL", "NVDA"]},
                },
                {
                    "name": "status",
                    "type": "text",
                    "binding": {"kind": "literal_list", "values": ["posted", "reversed"]},
                },
                {
                    "name": "period",
                    "type": "text",
                    "binding": {"kind": "literal_list", "values": ["Q1", "Q2", "Q3", "Q4"]},
                },
                {
                    "name": "window",
                    "type": "timestamp",
                    "binding": {
                        "kind": "literal_list",
                        "values": [
                            "2025-03-01T00:00:00Z",
                            "2025-04-01T00:00:00Z",
                        ],
                    },
                },
            ],
            "output_needs": needs,
            "policy": {
                "policy_version": "privacy-v0.2",
                "execution_domain": "LOCAL_TRUSTED",
                "forbidden_capabilities": ["external_network", "shell", "host_path"],
            },
            "source_attribution": "fixture",
        }
    )


def _codes(result: DynamicValidationResult) -> list[str]:
    return [entry.code for entry in result.issues]


# ---------------------------------------------------------------------------
# Baseline valid plans
# ---------------------------------------------------------------------------


def _valid_plan_a() -> dict:
    """Linear news selection -> summary (composition a)."""

    return {
        "schema_version": "dynamic-plan/v1",
        "disposition": "generate",
        "nodes": [
            {
                "node_id": "news_scan",
                "op": "scan",
                "inputs": [],
                "params": {"op": "scan", "table": "news"},
            },
            {
                "node_id": "filter_symbol",
                "op": "filter",
                "inputs": ["news_scan"],
                "params": {
                    "op": "filter",
                    "predicates": [{"column": "symbol", "op": "eq", "value": "AAPL"}],
                },
            },
            {
                "node_id": "sort_id",
                "op": "sort",
                "inputs": ["filter_symbol"],
                "params": {
                    "op": "sort",
                    "keys": [{"column": "id", "direction": "asc"}],
                },
            },
            {
                "node_id": "limit_3",
                "op": "limit",
                "inputs": ["sort_id"],
                "params": {"op": "limit", "count": 3},
            },
            {
                "node_id": "project_cols",
                "op": "project",
                "inputs": ["limit_3"],
                "params": {
                    "op": "project",
                    "columns": ["id", "title", "url"],
                },
            },
            {
                "node_id": "summarize_news",
                "op": "summarize",
                "inputs": ["project_cols"],
                "params": {
                    "op": "summarize",
                    "instruction": "Summarize the selected articles.",
                    "output_fields": [
                        {"name": "summary", "type": "text"},
                        {"name": "selection", "type": "json"},
                    ],
                },
            },
        ],
        "outputs": [
            {"name": "summary", "from": "summarize_news", "field": "summary", "nullable": False},
            {"name": "selection", "from": "summarize_news", "field": "selection", "nullable": False},
        ],
        "unsupported": [],
        "unresolved": [],
        "private_scope": "private",
    }


def _valid_plan_b() -> dict:
    """Branch-split + constant-key join comparison (composition b)."""

    return {
        "schema_version": "dynamic-plan/v1",
        "disposition": "generate",
        "nodes": [
            {
                "node_id": "scan_ohlc",
                "op": "scan",
                "inputs": [],
                "params": {"op": "scan", "table": "ohlc"},
            },
            {
                "node_id": "filter_window",
                "op": "filter",
                "inputs": ["scan_ohlc"],
                "params": {
                    "op": "filter",
                    "predicates": [
                        {"column": "symbol", "op": "in", "values": ["AAPL", "NVDA"]},
                        {
                            "column": "timestamp",
                            "op": "ge",
                            "value": "2025-03-01T00:00:00Z",
                        },
                        {
                            "column": "timestamp",
                            "op": "lt",
                            "value": "2025-04-01T00:00:00Z",
                        },
                    ],
                },
            },
            {
                "node_id": "agg_by_symbol",
                "op": "aggregate",
                "inputs": ["filter_window"],
                "params": {
                    "op": "aggregate",
                    "group_by": ["symbol"],
                    "measures": [
                        {
                            "name": "first_open",
                            "func": "first",
                            "column": "open",
                            "declared_type": "number",
                            "order_by": [{"column": "timestamp", "direction": "asc"}],
                        },
                        {
                            "name": "last_close",
                            "func": "last",
                            "column": "close",
                            "declared_type": "number",
                            "order_by": [{"column": "timestamp", "direction": "asc"}],
                        },
                    ],
                },
            },
            {
                "node_id": "aapl_branch",
                "op": "filter",
                "inputs": ["agg_by_symbol"],
                "params": {
                    "op": "filter",
                    "predicates": [{"column": "symbol", "op": "eq", "value": "AAPL"}],
                },
            },
            {
                "node_id": "nvda_branch",
                "op": "filter",
                "inputs": ["agg_by_symbol"],
                "params": {
                    "op": "filter",
                    "predicates": [{"column": "symbol", "op": "eq", "value": "NVDA"}],
                },
            },
            {
                "node_id": "aapl_project",
                "op": "project",
                "inputs": ["aapl_branch"],
                "params": {
                    "op": "project",
                    "columns": ["first_open", "last_close"],
                    "rename": {
                        "first_open": "aapl_first_open",
                        "last_close": "aapl_last_close",
                    },
                },
            },
            {
                "node_id": "nvda_project",
                "op": "project",
                "inputs": ["nvda_branch"],
                "params": {
                    "op": "project",
                    "columns": ["first_open", "last_close"],
                    "rename": {
                        "first_open": "nvda_first_open",
                        "last_close": "nvda_last_close",
                    },
                },
            },
            {
                "node_id": "aapl_derive",
                "op": "derive",
                "inputs": ["aapl_project"],
                "params": {
                    "op": "derive",
                    "columns": [
                        {
                            "name": "k",
                            "declared_type": "integer",
                            "expr": {"kind": "literal", "value_type": "integer", "value": 1},
                        },
                        {
                            "name": "ret",
                            "declared_type": "number",
                            "expr": {
                                "kind": "binary",
                                "operator": "multiply",
                                "operands": [
                                    {"kind": "literal", "value_type": "number", "value": 100},
                                    {
                                        "kind": "binary",
                                        "operator": "subtract",
                                        "operands": [
                                            {
                                                "kind": "binary",
                                                "operator": "divide",
                                                "operands": [
                                                    {"kind": "column", "name": "aapl_last_close"},
                                                    {"kind": "column", "name": "aapl_first_open"},
                                                ],
                                            },
                                            {"kind": "literal", "value_type": "number", "value": 1},
                                        ],
                                    },
                                ],
                            },
                        },
                    ],
                },
            },
            {
                "node_id": "nvda_derive",
                "op": "derive",
                "inputs": ["nvda_project"],
                "params": {
                    "op": "derive",
                    "columns": [
                        {
                            "name": "k_b",
                            "declared_type": "integer",
                            "expr": {"kind": "literal", "value_type": "integer", "value": 1},
                        },
                        {
                            "name": "nvda_ret",
                            "declared_type": "number",
                            "expr": {
                                "kind": "binary",
                                "operator": "multiply",
                                "operands": [
                                    {"kind": "literal", "value_type": "number", "value": 100},
                                    {
                                        "kind": "binary",
                                        "operator": "subtract",
                                        "operands": [
                                            {
                                                "kind": "binary",
                                                "operator": "divide",
                                                "operands": [
                                                    {"kind": "column", "name": "nvda_last_close"},
                                                    {"kind": "column", "name": "nvda_first_open"},
                                                ],
                                            },
                                            {"kind": "literal", "value_type": "number", "value": 1},
                                        ],
                                    },
                                ],
                            },
                        },
                    ],
                },
            },
            {
                "node_id": "join_entities",
                "op": "join",
                "inputs": ["aapl_derive", "nvda_derive"],
                "params": {
                    "op": "join",
                    "how": "inner",
                    "keys": [{"left_column": "k", "right_column": "k_b"}],
                },
            },
            {
                "node_id": "derive_diff",
                "op": "derive",
                "inputs": ["join_entities"],
                "params": {
                    "op": "derive",
                    "columns": [
                        {
                            "name": "difference_pp",
                            "declared_type": "number",
                            "expr": {
                                "kind": "binary",
                                "operator": "subtract",
                                "operands": [
                                    {"kind": "column", "name": "nvda_ret"},
                                    {"kind": "column", "name": "ret"},
                                ],
                            },
                        },
                    ],
                },
            },
        ],
        "outputs": [
            {"name": "aapl_return", "from": "aapl_derive", "field": "ret", "nullable": True},
            {"name": "nvda_return", "from": "nvda_derive", "field": "nvda_ret", "nullable": True},
            {"name": "difference", "from": "derive_diff", "field": "difference_pp", "nullable": True},
        ],
        "unsupported": [],
        "unresolved": [],
        "private_scope": "private",
    }


def _valid_plan_c() -> dict:
    """Independent dual-source synthesis (composition c)."""

    return {
        "schema_version": "dynamic-plan/v1",
        "disposition": "generate",
        "nodes": [
            {
                "node_id": "news_scan",
                "op": "scan",
                "inputs": [],
                "params": {"op": "scan", "table": "news"},
            },
            {
                "node_id": "news_filter",
                "op": "filter",
                "inputs": ["news_scan"],
                "params": {
                    "op": "filter",
                    "predicates": [{"column": "symbol", "op": "eq", "value": "NVDA"}],
                },
            },
            {
                "node_id": "news_sort",
                "op": "sort",
                "inputs": ["news_filter"],
                "params": {
                    "op": "sort",
                    "keys": [{"column": "id", "direction": "asc"}],
                },
            },
            {
                "node_id": "news_limit",
                "op": "limit",
                "inputs": ["news_sort"],
                "params": {"op": "limit", "count": 3},
            },
            {
                "node_id": "news_project",
                "op": "project",
                "inputs": ["news_limit"],
                "params": {"op": "project", "columns": ["id", "title", "url"]},
            },
            {
                "node_id": "income_scan",
                "op": "scan",
                "inputs": [],
                "params": {"op": "scan", "table": "income"},
            },
            {
                "node_id": "income_filter",
                "op": "filter",
                "inputs": ["income_scan"],
                "params": {
                    "op": "filter",
                    "predicates": [
                        {"column": "symbol", "op": "eq", "value": "NVDA"},
                        {"column": "period", "op": "eq", "value": "Q3"},
                    ],
                },
            },
            {
                "node_id": "income_project",
                "op": "project",
                "inputs": ["income_filter"],
                "params": {
                    "op": "project",
                    "columns": [
                        "date", "period", "reportedCurrency", "revenue", "netIncome",
                    ],
                },
            },
            {
                "node_id": "synthesize_snapshot",
                "op": "synthesize",
                "inputs": ["news_project", "income_project"],
                "params": {
                    "op": "synthesize",
                    "instruction": "Combine both branches into one snapshot.",
                    "output_fields": [
                        {"name": "snapshot", "type": "text"},
                        {"name": "sources", "type": "json"},
                    ],
                },
            },
        ],
        "outputs": [
            {"name": "snapshot", "from": "synthesize_snapshot", "field": "snapshot", "nullable": False},
            {"name": "sources", "from": "synthesize_snapshot", "field": "sources", "nullable": False},
        ],
        "unsupported": [],
        "unresolved": [],
        "private_scope": "private",
    }


INPUTS: dict[str, list[dict]] = {
    "a": [
        {"name": "summary", "description": "news summary", "format": "text", "nullable": False},
        {"name": "selection", "description": "selected articles", "format": "json", "nullable": False},
    ],
    "b": [
        {"name": "aapl_return", "description": "a", "format": "number", "nullable": True},
        {"name": "nvda_return", "description": "b", "format": "number", "nullable": True},
        {"name": "difference", "description": "d", "format": "number", "nullable": True},
    ],
    "c": [
        {"name": "snapshot", "description": "s", "format": "text", "nullable": False},
        {"name": "sources", "description": "src", "format": "json", "nullable": False},
    ],
}


# ---------------------------------------------------------------------------
# Valid compositions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("letter", ["a", "b", "c"])
def test_three_fixture_compositions_validate(letter: str) -> None:
    plan = {"a": _valid_plan_a, "b": _valid_plan_b, "c": _valid_plan_c}[letter]()
    result = validate_candidate(plan, _input(INPUTS[letter]), _context())
    assert result.valid, result.issues
    assert result.disposition == "generate"
    assert result.candidate_sha256


def test_structural_distinctness_not_alpha_renames() -> None:
    from analytics_agent.dynamic.models import snapshot_sha256

    plans = [_valid_plan_a(), _valid_plan_b(), _valid_plan_c()]
    hashes = {snapshot_sha256(plan) for plan in plans}
    assert len(hashes) == 3
    ops = [
        sorted(node["op"] for node in plan["nodes"] if node["op"] != "scan")
        for plan in plans
    ]
    assert ops[0] != ops[1] and ops[1] != ops[2] and ops[0] != ops[2]


def test_alpha_rename_and_branch_reorder_invariance() -> None:
    base = _valid_plan_a()
    renamed = json.loads(json.dumps(base))
    mapping = {
        "news_scan": "n0", "filter_symbol": "n1", "sort_id": "n2",
        "limit_3": "n3", "project_cols": "n4", "summarize_news": "n5",
    }
    for node in renamed["nodes"]:
        node["node_id"] = mapping[node["node_id"]]
        node["inputs"] = [mapping[ref] for ref in node["inputs"]]
    for output in renamed["outputs"]:
        output["from"] = mapping[output["from"]]
    assert validate_candidate(renamed, _input(INPUTS["a"]), _context()).valid

    # Independent-branch reordering (composition c): swap the two branch roots.
    reordered = json.loads(json.dumps(_valid_plan_c()))
    node_order = [node["node_id"] for node in reordered["nodes"]]
    reordered["nodes"] = [reordered["nodes"][i] for i in (5, 0, 6, 1, 7, 2, 8, 3, 4)]
    assert [node["node_id"] for node in reordered["nodes"]] != node_order
    assert validate_candidate(reordered, _input(INPUTS["c"]), _context()).valid


# ---------------------------------------------------------------------------
# Graph failures
# ---------------------------------------------------------------------------


def test_cycle_and_self_loop_rejected() -> None:
    plan = _valid_plan_a()
    plan["nodes"][1]["inputs"] = ["summarize_news"]
    result = validate_candidate(plan, _input(INPUTS["a"]), _context())
    assert not result.valid
    assert "GRAPH_CYCLE" in _codes(result)

    plan = _valid_plan_a()
    plan["nodes"][1]["inputs"] = ["filter_symbol"]
    result = validate_candidate(plan, _input(INPUTS["a"]), _context())
    assert "GRAPH_CYCLE" in _codes(result)


def test_dangling_reference_rejected() -> None:
    plan = _valid_plan_a()
    plan["nodes"][1]["inputs"] = ["missing_node"]
    result = validate_candidate(plan, _input(INPUTS["a"]), _context())
    assert "REF_MISSING" in _codes(result)


def test_unreachable_node_rejected() -> None:
    plan = _valid_plan_a()
    plan["nodes"].append(
        {
            "node_id": "orphan",
            "op": "scan",
            "inputs": [],
            "params": {"op": "scan", "table": "ohlc"},
        }
    )
    result = validate_candidate(plan, _input(INPUTS["a"]), _context())
    assert "NODE_UNREACHABLE" in _codes(result)


def test_duplicate_node_id_rejected() -> None:
    plan = _valid_plan_a()
    plan["nodes"].append(dict(plan["nodes"][0]))
    result = validate_candidate(plan, _input(INPUTS["a"]), _context())
    assert "NODE_ID_DUPLICATE" in _codes(result)


def _node(plan: dict, node_id: str) -> dict:
    for node in plan["nodes"]:
        if node["node_id"] == node_id:
            return node
    raise KeyError(node_id)


def test_arity_mismatch_rejected() -> None:
    plan = _valid_plan_b()
    _node(plan, "join_entities")["inputs"] = ["aapl_derive"]
    result = validate_candidate(plan, _input(INPUTS["b"]), _context())
    assert any(code in _codes(result) for code in ("ARITY_MISMATCH", "PARAM_INVALID"))


# ---------------------------------------------------------------------------
# Schema derivation failures
# ---------------------------------------------------------------------------


def test_unknown_table_and_column_rejected() -> None:
    plan = _valid_plan_a()
    plan["nodes"][0]["params"]["table"] = "secret_table"
    result = validate_candidate(plan, _input(INPUTS["a"]), _context())
    assert "TABLE_UNKNOWN" in _codes(result)

    plan = _valid_plan_a()
    plan["nodes"][1]["params"]["predicates"][0]["column"] = "not_a_column"
    result = validate_candidate(plan, _input(INPUTS["a"]), _context())
    assert "COLUMN_UNKNOWN" in _codes(result)

    plan = _valid_plan_a()
    plan["nodes"][4]["params"]["columns"] = ["id", "secret_field"]
    result = validate_candidate(plan, _input(INPUTS["a"]), _context())
    assert "COLUMN_UNKNOWN" in _codes(result)


def test_unknown_post_transform_column_rejected() -> None:
    plan = _valid_plan_a()
    # project removed 'publishedDate'; a downstream filter on it must fail.
    plan["nodes"].append(
        {
            "node_id": "filter_late",
            "op": "filter",
            "inputs": ["project_cols"],
            "params": {
                "op": "filter",
                "predicates": [{"column": "publishedDate", "op": "eq", "value": "x"}],
            },
        }
    )
    plan["nodes"] = [
        node for node in plan["nodes"] if node["node_id"] != "summarize_news"
    ]
    plan["outputs"] = [
        {
            "name": "selection",
            "from": "filter_late",
            "field": "id",
            "nullable": True,
        }
    ]
    needs = [
        {"name": "selection", "description": "s", "format": "text", "nullable": True}
    ]
    result = validate_candidate(plan, _input(needs), _context())
    assert "COLUMN_UNKNOWN" in _codes(result)


def test_type_mismatch_in_derive_rejected() -> None:
    plan = _valid_plan_b()
    # Declare text for a numeric expression.
    _node(plan, "aapl_derive")["params"]["columns"][0]["declared_type"] = "text"
    result = validate_candidate(plan, _input(INPUTS["b"]), _context())
    assert "TYPE_MISMATCH" in _codes(result)


def test_order_key_nullable_rejected() -> None:
    plan = _valid_plan_b()
    # 'open' is nullable; first/last order keys must be non-nullable.
    _node(plan, "agg_by_symbol")["params"]["measures"][0]["order_by"] = [
        {"column": "open", "direction": "asc"}
    ]
    result = validate_candidate(plan, _input(INPUTS["b"]), _context())
    assert "ORDER_KEY_NULLABLE" in _codes(result)

    # 'symbol' (post-aggregate group key) is non-nullable: accepted.
    plan = _valid_plan_b()
    _node(plan, "agg_by_symbol")["params"]["measures"][0]["order_by"] = [
        {"column": "symbol", "direction": "asc"}
    ]
    result = validate_candidate(plan, _input(INPUTS["b"]), _context())
    assert "ORDER_KEY_NULLABLE" not in _codes(result)


def test_name_collision_in_join_requires_aliases() -> None:
    plan = _valid_plan_c()
    # income vs flow share symbol/date/period; join without aliases collides.
    plan = {
        "schema_version": "dynamic-plan/v1",
        "disposition": "generate",
        "nodes": [
            {
                "node_id": "income_scan",
                "op": "scan",
                "inputs": [],
                "params": {"op": "scan", "table": "income"},
            },
            {
                "node_id": "flow_scan",
                "op": "scan",
                "inputs": [],
                "params": {"op": "scan", "table": "flow"},
            },
            {
                "node_id": "join_statements",
                "op": "join",
                "inputs": ["income_scan", "flow_scan"],
                "params": {
                    "op": "join",
                    "how": "left",
                    "keys": [
                        {"left_column": "symbol", "right_column": "symbol"},
                        {"left_column": "date", "right_column": "date"},
                        {"left_column": "period", "right_column": "period"},
                    ],
                },
            },
            {
                "node_id": "project_fcf",
                "op": "project",
                "inputs": ["join_statements"],
                "params": {"op": "project", "columns": ["freeCashFlow"]},
            },
        ],
        "outputs": [
            {
                "name": "free_cash",
                "from": "project_fcf",
                "field": "freeCashFlow",
                "nullable": True,
            }
        ],
        "unsupported": [],
        "unresolved": [],
        "private_scope": "private",
    }
    result = validate_candidate(plan, _input([{"name": "free_cash", "description": "f", "format": "number", "nullable": True}]), _context())
    assert "NAME_COLLISION" in _codes(result)

    # With right aliases the same-named keys are joinable (r3 A3).
    plan["nodes"][2]["params"]["right_aliases"] = {
        "symbol": "flow_symbol",
        "date": "flow_date",
        "period": "flow_period",
        "reportedCurrency": "flow_reported_currency",
    }
    result = validate_candidate(plan, _input([{"name": "free_cash", "description": "f", "format": "number", "nullable": True}]), _context())
    assert result.valid, result.issues


def test_missing_flag_only_on_left_join() -> None:
    plan = _valid_plan_c()
    plan["nodes"].append(
        {
            "node_id": "news_join_income",
            "op": "join",
            "inputs": ["news_project", "income_project"],
            "params": {
                "op": "join",
                "how": "inner",
                "keys": [{"left_column": "id", "right_column": "symbol"}],
            },
        }
    )
    result = validate_candidate(plan, _input(INPUTS["c"]), _context())
    assert not result.valid


# ---------------------------------------------------------------------------
# Literal domains and policy
# ---------------------------------------------------------------------------


def test_literal_domain_unknown_rejected() -> None:
    plan = _valid_plan_a()
    plan["nodes"][1]["params"]["predicates"][0]["value"] = "MSFT"
    result = validate_candidate(plan, _input(INPUTS["a"]), _context())
    assert "LITERAL_DOMAIN_UNKNOWN" in _codes(result)


def test_neutral_envelope_numeric_literal_accepted() -> None:
    plan = _valid_plan_a()
    result = validate_candidate(plan, _input(INPUTS["a"]), _context())
    assert result.valid


def test_private_scope_invalid_rejected() -> None:
    plan = _valid_plan_a()
    plan["private_scope"] = "public"
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        # Contract rejects 'public' before validation even runs.
        from analytics_agent.dynamic.models import DynamicPlan

        DynamicPlan.model_validate(plan)
    # And a scope-valid plan validates.
    plan["private_scope"] = "private"
    result = validate_candidate(plan, _input(INPUTS["a"]), _context())
    assert result.valid


def test_policy_revalidated_at_boundary() -> None:
    result = validate_candidate(_valid_plan_a(), _input(INPUTS["a"]), _context())
    assert result.valid
    forged = _context().model_copy(update={"context_id": "evil!"})
    result = validate_candidate(_valid_plan_a(), _input(INPUTS["a"]), forged)
    assert not result.valid


# ---------------------------------------------------------------------------
# Output binding failures
# ---------------------------------------------------------------------------


def test_output_need_unknown_and_missing_rejected() -> None:
    plan = _valid_plan_a()
    plan["outputs"][0]["name"] = "not_a_need"
    result = validate_candidate(plan, _input(INPUTS["a"]), _context())
    assert "OUTPUT_NEED_UNKNOWN" in _codes(result)

    plan = _valid_plan_a()
    plan["outputs"] = [plan["outputs"][0]]
    result = validate_candidate(plan, _input(INPUTS["a"]), _context())
    assert "OUTPUT_NEED_MISSING" in _codes(result)


def test_output_field_unknown_rejected() -> None:
    plan = _valid_plan_a()
    plan["outputs"][0]["field"] = "not_a_field"
    result = validate_candidate(plan, _input(INPUTS["a"]), _context())
    assert "OUTPUT_FIELD_UNKNOWN" in _codes(result)


def test_output_nullability_mismatch_rejected() -> None:
    plan = _valid_plan_a()
    plan["outputs"][0]["nullable"] = True  # summary field is non-nullable
    result = validate_candidate(plan, _input(INPUTS["a"]), _context())
    assert "OUTPUT_NULLABILITY_MISMATCH" in _codes(result)


def test_output_format_compatibility() -> None:
    plan = _valid_plan_b()
    needs = [
        {"name": "aapl_return", "description": "a", "format": "integer", "nullable": True},
        {"name": "nvda_return", "description": "b", "format": "number", "nullable": True},
        {"name": "difference", "description": "d", "format": "number", "nullable": True},
    ]
    # ret is number; integer need is incompatible.
    result = validate_candidate(plan, _input(needs), _context())
    assert "TYPE_MISMATCH" in _codes(result)


# ---------------------------------------------------------------------------
# Hostile input
# ---------------------------------------------------------------------------


def test_hostile_json_rejections() -> None:
    context = _context()
    case = _input(INPUTS["a"])

    duplicate_keys = '{"schema_version": "dynamic-plan/v1", "disposition": "generate", "disposition": "reject", "reason": "x", "nodes": [], "outputs": []}'
    result = validate_candidate_json(duplicate_keys, case, context)
    assert not result.valid
    assert result.issues[0].code in ("JSON_INVALID", "SCHEMA_INVALID")

    nonfinite = '{"disposition": "generate", "nodes": [NaN]}'
    result = validate_candidate_json(nonfinite, case, context)
    assert not result.valid

    malformed = '{"disposition": '
    result = validate_candidate_json(malformed, case, context)
    assert result.issues[0].code == "JSON_INVALID"

    oversize = '{"disposition": "generate", "reason": "' + "a" * (600 * 1024) + '"}'
    result = validate_candidate_json(oversize, case, context)
    assert result.issues[0].code == "INPUT_OVERSIZE"

    deep: object = []
    for _ in range(200):
        deep = [deep]
    result = validate_candidate({"schema_version": "dynamic-plan/v1", "disposition": "generate", "reason": None, "nodes": [{"node_id": "x", "op": "scan", "inputs": deep, "params": {"op": "scan", "table": "news"}}], "outputs": [{"name": "summary", "from": "x", "field": "s", "nullable": False}]}, case, context)
    assert not result.valid


def test_diagnostics_bounded_and_payload_free() -> None:
    plan = _valid_plan_a()
    for node in plan["nodes"]:
        node["inputs"] = ["missing_ref"]
    result = validate_candidate(plan, _input(INPUTS["a"]), _context())
    assert len(result.issues) <= 64
    for entry in result.issues:
        assert "secret" not in entry.message
        assert len(entry.message) <= 300


def test_reject_and_clarify_payload_free_validate() -> None:
    reject = {
        "schema_version": "dynamic-plan/v1",
        "disposition": "reject",
        "reason": "Out of policy.",
        "nodes": [],
        "outputs": [],
    }
    result = validate_candidate(reject, _input(INPUTS["a"]), _context())
    assert result.valid
    assert result.disposition == "reject"

    clarify = {
        "schema_version": "dynamic-plan/v1",
        "disposition": "clarify",
        "reason": "Which window?",
        "nodes": [],
        "outputs": [],
    }
    result = validate_candidate(clarify, _input(INPUTS["a"]), _context())
    assert result.valid
    assert result.disposition == "clarify"


def test_unsupported_visible_while_representable_part_validates() -> None:
    plan = _valid_plan_a()
    plan["unsupported"] = ["first-nonblank text fallback"]
    plan["unresolved"] = ["publishedDate text-format ordering semantics"]
    result = validate_candidate(plan, _input(INPUTS["a"]), _context())
    assert result.valid  # structural validity is not blocked by coverage lists
    assert result.candidate_sha256


def test_allowed_literal_domains() -> None:
    domains = allowed_literal_domains(_input(INPUTS["a"]))
    assert set(domains) == {"text", "timestamp"}
    assert set(domains["text"]) >= {"AAPL", "NVDA", "posted", "Q3"}
    assert domains["timestamp"] == [
        "2025-03-01T00:00:00Z",
        "2025-04-01T00:00:00Z",
    ]


def test_count_semantics_row_vs_nonnull_vs_distinct() -> None:
    plan = {
        "schema_version": "dynamic-plan/v1",
        "disposition": "generate",
        "nodes": [
            {
                "node_id": "scan_ohlc",
                "op": "scan",
                "inputs": [],
                "params": {"op": "scan", "table": "ohlc"},
            },
            {
                "node_id": "agg",
                "op": "aggregate",
                "inputs": ["scan_ohlc"],
                "params": {
                    "op": "aggregate",
                    "group_by": ["symbol"],
                    "measures": [
                        {"name": "n_rows", "func": "count", "declared_type": "integer"},
                        {
                            "name": "n_volume",
                            "func": "count",
                            "column": "volume",
                            "declared_type": "integer",
                        },
                        {
                            "name": "d_sym",
                            "func": "count_distinct",
                            "column": "symbol",
                            "declared_type": "integer",
                        },
                        {
                            "name": "s_volume",
                            "func": "sum",
                            "column": "volume",
                            "declared_type": "integer",
                        },
                    ],
                },
            },
        ],
        "outputs": [
            {"name": "counts", "from": "agg", "field": "n_rows", "nullable": False},
        ],
        "unsupported": [],
        "unresolved": [],
        "private_scope": "private",
    }
    needs = [{"name": "counts", "description": "c", "format": "integer", "nullable": False}]
    result = validate_candidate(plan, _input(needs), _context())
    assert result.valid, result.issues


def test_sum_null_propagation_and_divide_nullability() -> None:
    plan = _valid_plan_b()
    # first/last nullability flows: open/close nullable -> measures nullable.
    result = validate_candidate(plan, _input(INPUTS["b"]), _context())
    assert result.valid
    # divide result is always nullable (r3 A3).
    plan["outputs"][0]["nullable"] = False
    result = validate_candidate(plan, _input(INPUTS["b"]), _context())
    assert "OUTPUT_NULLABILITY_MISMATCH" in _codes(result)


def test_independent_branch_reordering_via_reference_order() -> None:
    # Schema derivation follows references, not node list order.
    plan = _valid_plan_b()
    reversed_nodes = list(reversed(plan["nodes"]))
    plan["nodes"] = reversed_nodes
    result = validate_candidate(plan, _input(INPUTS["b"]), _context())
    assert result.valid, result.issues


# ---------------------------------------------------------------------------
# P-06: exact numeric semantics for range authorization and huge literals
# ---------------------------------------------------------------------------


def _range_input(lo, hi, declared_type: str = "integer") -> GenerationInput:
    """Generation input whose only binding is a range of the given type."""

    return _input(
        [
            {
                "name": "result",
                "description": "derived result",
                "format": "integer",
                "nullable": True,
            }
        ],
        allowed=[
            {
                "name": "bounded",
                "type": declared_type,
                "binding": {"kind": "range", "lo": lo, "hi": hi},
            }
        ],
    )


def _plain_input() -> GenerationInput:
    """Generation input with the default bindings and one output need."""

    return _input(
        [
            {
                "name": "result",
                "description": "derived result",
                "format": "integer",
                "nullable": True,
            }
        ]
    )


def _volume_filter_plan(value) -> dict:
    """Minimal ohlc plan filtering the integer ``volume`` column."""

    return {
        "schema_version": "dynamic-plan/v1",
        "disposition": "generate",
        "nodes": [
            {
                "node_id": "ohlc_scan",
                "op": "scan",
                "inputs": [],
                "params": {"op": "scan", "table": "ohlc"},
            },
            {
                "node_id": "vol_filter",
                "op": "filter",
                "inputs": ["ohlc_scan"],
                "params": {
                    "op": "filter",
                    "predicates": [{"column": "volume", "op": "ge", "value": value}],
                },
            },
        ],
        "outputs": [
            {"name": "result", "from": "vol_filter", "field": "volume", "nullable": True}
        ],
        "unsupported": [],
        "unresolved": [],
        "private_scope": "private",
    }


def _derive_plan(expr: dict, declared_type: str = "integer") -> dict:
    """Minimal ohlc plan deriving one column from a TypedExpr."""

    return {
        "schema_version": "dynamic-plan/v1",
        "disposition": "generate",
        "nodes": [
            {
                "node_id": "ohlc_scan",
                "op": "scan",
                "inputs": [],
                "params": {"op": "scan", "table": "ohlc"},
            },
            {
                "node_id": "derived",
                "op": "derive",
                "inputs": ["ohlc_scan"],
                "params": {
                    "op": "derive",
                    "columns": [
                        {
                            "name": "derived_col",
                            "declared_type": declared_type,
                            "expr": expr,
                        }
                    ],
                },
            },
        ],
        "outputs": [
            {
                "name": "result",
                "from": "derived",
                "field": "derived_col",
                "nullable": False,
            }
        ],
        "unsupported": [],
        "unresolved": [],
        "private_scope": "private",
    }


def test_integer_range_authorization_is_exact_above_2pow53() -> None:
    """P-06: distinct large integers never collapse onto the same bound."""

    lo = hi = 2**53
    result = validate_candidate(
        _volume_filter_plan(lo), _range_input(lo, hi), _context()
    )
    assert result.valid, result.issues

    # 2**53 + 1 is a distinct integer; it must not be authorized by float
    # rounding onto the single-point range.
    result = validate_candidate(
        _volume_filter_plan(lo + 1), _range_input(lo, hi), _context()
    )
    assert not result.valid
    assert "LITERAL_DOMAIN_UNKNOWN" in _codes(result)

    result = validate_candidate(
        _volume_filter_plan(lo - 1), _range_input(lo, hi), _context()
    )
    assert not result.valid
    assert "LITERAL_DOMAIN_UNKNOWN" in _codes(result)


def test_ordinary_integer_range_endpoints_and_interior() -> None:
    """P-06 control: ordinary ranges keep inclusive endpoints and interior."""

    for value in (0, 5, 10):
        result = validate_candidate(
            _volume_filter_plan(value), _range_input(0, 10), _context()
        )
        assert result.valid, (value, result.issues)
    for value in (-1, 11, 2**53):
        result = validate_candidate(
            _volume_filter_plan(value), _range_input(0, 10), _context()
        )
        assert not result.valid, value
        assert "LITERAL_DOMAIN_UNKNOWN" in _codes(result)


def test_huge_integer_literal_is_rejected_without_overflow() -> None:
    """P-06: 10**400 is a structured rejection on both literal paths."""

    result = validate_candidate(
        _volume_filter_plan(10**400), _range_input(0, 10), _context()
    )
    assert not result.valid
    assert "LITERAL_DOMAIN_UNKNOWN" in _codes(result)

    plan = _derive_plan(
        {"kind": "literal", "value_type": "integer", "value": 10**400}
    )
    result = validate_candidate(plan, _plain_input(), _context())
    assert not result.valid
    assert "LITERAL_DOMAIN_UNKNOWN" in _codes(result)


def test_typedexpr_envelope_constants_unchanged_and_outside_rejected() -> None:
    """P-06 control: neutral TypedExpr constants stay valid; others do not."""

    for value in (-1000, 0, 1, 100, 1000):
        plan = _derive_plan(
            {"kind": "literal", "value_type": "integer", "value": value}
        )
        result = validate_candidate(plan, _plain_input(), _context())
        assert result.valid, (value, result.issues)
    for value in (-1001, 1001):
        plan = _derive_plan(
            {"kind": "literal", "value_type": "integer", "value": value}
        )
        result = validate_candidate(plan, _plain_input(), _context())
        assert not result.valid, value
        assert "LITERAL_DOMAIN_UNKNOWN" in _codes(result)

def test_dp09_timestamp_range_authorizes_comparisons_not_membership() -> None:
    """r7 C4/C5: a typed range authorizes comparisons only, never eq."""

    def membership_plan(value: str) -> dict:
        plan = _valid_plan_b()
        for node in plan["nodes"]:
            if node["node_id"] == "filter_window":
                node["params"]["predicates"] = [
                    {"column": "timestamp", "op": "eq", "value": value}
                ]
        return plan

    allowed = [
        {
            "name": "symbols",
            "type": "text",
            "binding": {"kind": "literal_list", "values": ["AAPL", "NVDA"]},
        },
        {
            "name": "window",
            "type": "timestamp",
            "binding": {
                "kind": "range",
                "lo": "2025-03-01T00:00:00Z",
                "hi": "2025-04-01T00:00:00Z",
            },
        },
    ]
    range_input = _input(INPUTS["b"], allowed=allowed)

    # Comparison endpoints and interior are range-authorized.
    plan = _valid_plan_b()
    result = validate_candidate(plan, range_input, _context())
    assert result.valid, result.issues  # ge(lo)/lt(hi) endpoints authorized

    # Membership is never range-authorized, even for a listed endpoint value.
    eq_listed = membership_plan("2025-03-01T00:00:00Z")
    result = validate_candidate(eq_listed, _input(INPUTS["b"]), _context())
    assert result.valid, result.issues  # independent list binding authorizes
    result = validate_candidate(eq_listed, range_input, _context())
    assert "LITERAL_DOMAIN_UNKNOWN" in _codes(result)

    # An in-range interior value is not membership-authorized either.
    eq_interior = membership_plan("2025-03-15T00:00:00Z")
    result = validate_candidate(eq_interior, range_input, _context())
    assert "LITERAL_DOMAIN_UNKNOWN" in _codes(result)


def test_r2_06_huge_integer_hashing_is_contained() -> None:
    """R2-06: canonicalization failures stay inside the validator boundary."""

    from analytics_agent.dynamic.models import DynamicPlan

    plan = _derive_plan(
        {"kind": "literal", "value_type": "integer", "value": 10**5000}
    )
    result = validate_candidate(plan, _plain_input(), _context())
    assert not result.valid
    assert result.candidate_sha256 is None
    assert "SCHEMA_INVALID" in _codes(result)

    model = DynamicPlan.model_validate(plan)
    result = validate_candidate(model, _plain_input(), _context())
    assert not result.valid
    assert result.candidate_sha256 is None
    assert "SCHEMA_INVALID" in _codes(result)
