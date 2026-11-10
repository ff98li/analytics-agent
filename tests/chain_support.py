"""Shared helpers for the chain tests (release chain1).

The chain pack lives outside the repository (``docs/dynamic-chain-dev-v0.1``);
``CHAIN_PACK_DIR`` overrides its location.  Tests that execute SQL need
``CHAIN_TEST_PG_DSN`` (a libpq conninfo for a PostgreSQL holding the four demo
tables, password through ``PGPASSFILE``) and are skipped without it.
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any

import pytest

from analytics_agent.chain.adapter import Pack
from analytics_agent.dynamic.models import GenerationInput

REPO = Path(__file__).resolve().parents[1]
PACK_DIR = Path(os.environ.get("CHAIN_PACK_DIR", REPO.parent / "docs" / "dynamic-chain-dev-v0.1"))
V04_DIR = Path(os.environ.get("V04_PACK_DIR", REPO.parent / "docs" / "dynamic-coverage-dev-v0.4"))
GOLDEN_DIR = REPO / "tests" / "fixtures" / "chain"

OHLC = "demo.fact_ohlc_10m"
INCOME = "demo.fact_financials_std_fmp__fmp_income_statement"
NEWS = 'demo."fact_news-metadata"'
ODD_TEXT = "O'Brien {x} \\ 100% \"q\""


def require_pack() -> Pack:
    if not (PACK_DIR / "context.json").exists():
        pytest.skip(f"chain pack not found at {PACK_DIR}")
    return Pack.load(PACK_DIR)


def scripted_steps() -> list[dict[str, Any]]:
    return json.loads((PACK_DIR / "scripted-replies.json").read_text("utf-8"))["steps"]


def operator_case(pack: Pack) -> GenerationInput:
    """The scripted case with a few more allowed literals for operator tests."""

    raw = pack.cases["chain-scripted-aapl-feb"].model_dump(mode="python", by_alias=True)
    raw["allowed_inputs"] = [
        {"name": "symbols", "type": "text",
         "binding": {"kind": "literal_list", "values": ["AAPL", "NVDA"]}},
        {"name": "window", "type": "timestamp",
         "binding": {"kind": "literal_list",
                     "values": ["2025-02-01T00:00:00Z", "2025-03-01T00:00:00Z"]}},
        {"name": "any_time", "type": "timestamp",
         "binding": {"kind": "range", "lo": "2023-01-01T00:00:00Z",
                     "hi": "2026-01-01T00:00:00Z"}},
        {"name": "quarters", "type": "text",
         "binding": {"kind": "literal_list", "values": ["Q1", "Q2", "Q3", "Q4"]}},
        {"name": "odd_text", "type": "text",
         "binding": {"kind": "literal_list", "values": [ODD_TEXT, "zzz-no-such-title"]}},
        {"name": "prices", "type": "number",
         "binding": {"kind": "range", "lo": 0, "hi": 100000}},
        {"name": "volumes", "type": "integer",
         "binding": {"kind": "range", "lo": 0, "hi": 10**12}},
    ]
    return GenerationInput.model_validate(raw)


def node(node_id: str, op: str, inputs: list[str], **params: Any) -> dict[str, Any]:
    return {"node_id": node_id, "op": op, "inputs": inputs, "params": {"op": op, **params}}


def col(name: str) -> dict[str, Any]:
    return {"kind": "column", "name": name}


def lit(value_type: str, value: Any) -> dict[str, Any]:
    return {"kind": "literal", "value_type": value_type, "value": value}


def binary(operator: str, left: Any, right: Any) -> dict[str, Any]:
    return {"kind": "binary", "operator": operator, "operands": [left, right]}


def continue_step(nodes: list[dict[str, Any]], root: str, name: str = "rel") -> dict[str, Any]:
    return {
        "schema_version": "dynamic-chain-step/v1",
        "disposition": "generate",
        "continuation": "continue",
        "nodes": copy.deepcopy(nodes),
        "materialize": [{"name": name, "from": root}],
        "outputs": [],
        "unsupported": [],
        "unresolved": [],
        "private_scope": "private",
    }


def feb_bars(symbols: list[str] | None = None) -> list[dict[str, Any]]:
    """scan + filter: February-2025 bars of the given symbols (default AAPL)."""

    symbols = symbols or ["AAPL"]
    symbol = ({"column": "symbol", "op": "eq", "value": symbols[0]} if len(symbols) == 1
              else {"column": "symbol", "op": "in", "values": symbols})
    return [
        node("bars", "scan", [], table=OHLC,
             columns=["symbol", "timestamp", "open", "close", "volume"]),
        node("feb", "filter", ["bars"], predicates=[
            symbol,
            {"column": "timestamp", "op": "ge", "value": "2025-02-01T00:00:00Z"},
            {"column": "timestamp", "op": "lt", "value": "2025-03-01T00:00:00Z"},
        ]),
    ]


def pg_dsn() -> str:
    dsn = os.environ.get("CHAIN_TEST_PG_DSN")
    if not dsn:
        pytest.skip("CHAIN_TEST_PG_DSN is not set")
    return dsn


def run_sql(sql: str) -> list[dict[str, Any]]:
    import psycopg
    from psycopg.rows import dict_row

    conninfo = psycopg.conninfo.make_conninfo(
        pg_dsn(), options="-c default_transaction_read_only=on -c timezone=UTC")
    with psycopg.connect(conninfo, row_factory=dict_row) as connection:
        return connection.execute(sql).fetchall()
