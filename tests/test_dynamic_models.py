"""Strict contracts for the dynamic tranche (plan r2 S2/R1; r3 A1/A3; r4 B2)."""

from __future__ import annotations

import base64
import hashlib

import pytest
from pydantic import ValidationError

from analytics_agent.catalog.canonical import CanonicalizationError
from analytics_agent.dynamic.models import (
    ContextPackage,
    DerivedColumn,
    DerivedColumnDecl,
    DynamicPlan,
    ExprBinary,
    ExprColumn,
    ExprCoalesce,
    ExprIsNull,
    ExprLiteral,
    FilterPredicate,
    GenerationInput,
    HumanReview,
    JoinKey,
    JoinParams,
    OutputNeed,
    PlanNode,
    PlanOutput,
    ProjectParams,
    StrictContract,
    frozen_snapshot,
    revalidate,
    scalar_matches_value_type,
    snapshot_sha256,
)


# ---------------------------------------------------------------------------
# Shared builders
# ---------------------------------------------------------------------------


def _finance_context() -> dict:
    return {
        "schema_version": "dynamic-context/v1",
        "context_id": "finance",
        "synthetic": False,
        "source_attribution": "sanitized public demo schema projection",
        "tables": [
            {
                "name": "demo.fact_ohlc_10m",
                "columns": [
                    {"name": "symbol", "type": "text", "nullable": False},
                    {"name": "timestamp", "type": "timestamp", "nullable": False},
                    {"name": "open", "type": "number", "nullable": True},
                    {"name": "close", "type": "number", "nullable": True},
                    {"name": "volume", "type": "integer", "nullable": True},
                ],
            }
        ],
    }


def _generation_input() -> dict:
    return {
        "schema_version": "generation-input/v1",
        "case_id": "dyn-f2",
        "request": "Compare AAPL and NVDA March returns.",
        "context_ref": "finance",
        "allowed_inputs": [
            {
                "name": "symbols",
                "type": "text",
                "binding": {"kind": "literal_list", "values": ["AAPL", "NVDA"]},
            }
        ],
        "output_needs": [
            {
                "name": "aapl_return",
                "description": "AAPL percentage return",
                "format": "number",
                "nullable": True,
            }
        ],
        "policy": {
            "policy_version": "privacy-v0.2",
            "execution_domain": "LOCAL_TRUSTED",
            "forbidden_capabilities": [
                "external_network", "shell", "host_path",
            ],
        },
        "split": "dev",
        "retrieval_eligible": False,
        "annotation_status": "draft_by_agent",
        "human_review": {
            "status": "pending",
            "reviewer": None,
            "reviewed_at": None,
            "decision": None,
        },
        "source_attribution": "protocol v0.1 F2 draft",
    }


def _plan_node_dict() -> dict:
    return {
        "node_id": "scan_ohlc",
        "op": "scan",
        "inputs": [],
        "params": {"op": "scan", "table": "demo.fact_ohlc_10m"},
    }


def _valid_generate_plan() -> dict:
    return {
        "schema_version": "dynamic-plan/v1",
        "disposition": "generate",
        "nodes": [
            {
                "node_id": "scan_ohlc",
                "op": "scan",
                "inputs": [],
                "params": {"op": "scan", "table": "demo.fact_ohlc_10m"},
            },
            {
                "node_id": "filter_symbols",
                "op": "filter",
                "inputs": ["scan_ohlc"],
                "params": {
                    "op": "filter",
                    "predicates": [
                        {
                            "column": "symbol",
                            "op": "in",
                            "values": ["AAPL", "NVDA"],
                        }
                    ],
                },
            },
            {
                "node_id": "sort_ts",
                "op": "sort",
                "inputs": ["filter_symbols"],
                "params": {
                    "op": "sort",
                    "keys": [{"column": "timestamp", "direction": "asc"}],
                },
            },
            {
                "node_id": "limit_rows",
                "op": "limit",
                "inputs": ["sort_ts"],
                "params": {"op": "limit", "count": 10},
            },
            {
                "node_id": "summarize_head",
                "op": "summarize",
                "inputs": ["limit_rows"],
                "params": {
                    "op": "summarize",
                    "instruction": "Summarize the selected rows.",
                    "output_fields": [{"name": "summary", "type": "text"}],
                },
            },
        ],
        "outputs": [
            {"name": "aapl_return", "from": "summarize_head", "field": "summary", "nullable": False}
        ],
        "unsupported": [],
        "unresolved": [],
        "private_scope": "private",
    }


# ---------------------------------------------------------------------------
# Strict base: coercion and shape rejection
# ---------------------------------------------------------------------------


def test_strict_rejects_numeric_string_and_bool_as_int() -> None:
    base = _generation_input()
    base["allowed_inputs"].append(
        {
            "name": "max_rows",
            "type": "integer",
            "binding": {"kind": "scalar", "value": 5},
        }
    )
    numeric_string = _generation_input()
    numeric_string["allowed_inputs"].append(
        {
            "name": "max_rows",
            "type": "integer",
            "binding": {"kind": "scalar", "value": "5"},
        }
    )
    GenerationInput.model_validate(base)
    with pytest.raises(ValidationError):
        GenerationInput.model_validate(numeric_string)


def test_strict_rejects_bool_as_int_and_int_as_bool() -> None:
    with pytest.raises(ValidationError):
        ExprLiteral.model_validate(
            {"kind": "literal", "value_type": "integer", "value": True}
        )
    with pytest.raises(ValidationError):
        ExprLiteral.model_validate(
            {"kind": "literal", "value_type": "boolean", "value": 1}
        )


def test_strict_rejects_tuple_for_list() -> None:
    plan = _valid_generate_plan()
    plan["nodes"][1]["inputs"] = tuple(["scan_ohlc"])
    with pytest.raises(ValidationError):
        DynamicPlan.model_validate(plan)


def test_extra_field_rejected() -> None:
    plan = _valid_generate_plan()
    plan["hidden_extra"] = "x"
    with pytest.raises(ValidationError):
        DynamicPlan.model_validate(plan)


# ---------------------------------------------------------------------------
# Null semantics: intended vs invalid nulls
# ---------------------------------------------------------------------------


def test_intended_nulls_accepted() -> None:
    review = HumanReview.model_validate(
        {
            "status": "pending",
            "reviewer": None,
            "reviewed_at": None,
            "decision": None,
        }
    )
    assert review.status == "pending"
    assert review.reviewer is None


def test_invalid_null_rejected() -> None:
    plan = _valid_generate_plan()
    plan["unsupported"] = None
    with pytest.raises(ValidationError):
        DynamicPlan.model_validate(plan)


def test_clarify_requires_reason_generate_forbids_reason() -> None:
    clarify = {
        "schema_version": "dynamic-plan/v1",
        "disposition": "clarify",
        "reason": "Ambiguous request window.",
        "nodes": [],
        "outputs": [],
        "unsupported": [],
        "unresolved": [],
    }
    validated = DynamicPlan.model_validate(clarify)
    assert validated.reason is not None

    no_reason = dict(clarify)
    no_reason["reason"] = None
    with pytest.raises(ValidationError):
        DynamicPlan.model_validate(no_reason)

    generate_with_reason = _valid_generate_plan()
    generate_with_reason["reason"] = "extra"
    with pytest.raises(ValidationError):
        DynamicPlan.model_validate(generate_with_reason)


def test_generate_requires_complete_graph_and_outputs() -> None:
    no_nodes = _valid_generate_plan()
    no_nodes["nodes"] = []
    with pytest.raises(ValidationError):
        DynamicPlan.model_validate(no_nodes)

    no_outputs = _valid_generate_plan()
    no_outputs["outputs"] = []
    with pytest.raises(ValidationError):
        DynamicPlan.model_validate(no_outputs)


def test_clarify_cannot_smuggle_graph_payload() -> None:
    smuggle = {
        "schema_version": "dynamic-plan/v1",
        "disposition": "reject",
        "reason": "Out of policy scope.",
        "nodes": [_plan_node_dict()],
        "outputs": [],
    }
    with pytest.raises(ValidationError):
        DynamicPlan.model_validate(smuggle)


# ---------------------------------------------------------------------------
# Boundary revalidation: model_construct / model_copy bypasses
# ---------------------------------------------------------------------------


def test_model_construct_forged_instance_rejected_at_boundary() -> None:
    good = GenerationInput.model_validate(_generation_input())
    forged = GenerationInput.model_construct(
        **{**good.model_dump(), "case_id": "../evil"}
    )
    with pytest.raises(ValidationError):
        revalidate(forged, GenerationInput)


def test_model_copy_update_bypass_rejected_at_boundary() -> None:
    good = GenerationInput.model_validate(_generation_input())
    forged = good.model_copy(update={"case_id": "dyn-f2\ninject"})
    with pytest.raises(ValidationError):
        revalidate(forged, GenerationInput)


def test_raw_boundary_requires_json_safety() -> None:
    with pytest.raises(CanonicalizationError):
        revalidate(float("nan"), GenerationInput)
    with pytest.raises(ValidationError):
        revalidate({"schema_version": "generation-input/v1"}, GenerationInput)


# ---------------------------------------------------------------------------
# Frozen snapshots and hashing
# ---------------------------------------------------------------------------


def test_frozen_snapshot_detaches_nested_mutables() -> None:
    plan = DynamicPlan.model_validate(_valid_generate_plan())
    snapshot = frozen_snapshot(plan)
    plan.nodes[0].params.model_copy()  # touch nested object
    snapshot["nodes"][0]["node_id"] = "mutated"
    fresh = frozen_snapshot(plan)
    assert fresh["nodes"][0]["node_id"] == "scan_ohlc"


def test_snapshot_hash_stable_under_mutation_of_source() -> None:
    raw = _valid_generate_plan()
    first_hash = snapshot_sha256(raw)
    nested = raw["nodes"][0]
    original_table = nested["params"]["table"]
    nested["params"]["table"] = "demo.fact_news-metadata"
    try:
        second_hash = snapshot_sha256(raw)
    finally:
        nested["params"]["table"] = original_table
    assert first_hash != second_hash
    nested["params"]["table"] = original_table
    assert snapshot_sha256(raw) == first_hash


def test_snapshot_hash_binds_content_not_format() -> None:
    raw = _valid_generate_plan()
    reordered = {
        "private_scope": "private",
        "unresolved": [],
        "unsupported": [],
        "outputs": raw["outputs"],
        "nodes": raw["nodes"],
        "disposition": "generate",
        "schema_version": "dynamic-plan/v1",
    }
    assert snapshot_sha256(raw) == snapshot_sha256(reordered)


# ---------------------------------------------------------------------------
# Scalar typing (r3 A3)
# ---------------------------------------------------------------------------


def test_scalar_matches_value_type_exact() -> None:
    assert scalar_matches_value_type(3, "integer")
    assert scalar_matches_value_type(3.5, "number")
    assert scalar_matches_value_type(3, "number")
    assert not scalar_matches_value_type(3.5, "integer")
    assert not scalar_matches_value_type("3", "integer")
    assert not scalar_matches_value_type(True, "integer")
    assert scalar_matches_value_type("2025-03-01T00:00:00Z", "timestamp")
    assert not scalar_matches_value_type("2025-03-01", "timestamp")
    assert scalar_matches_value_type("2025-03-01", "date")
    assert not scalar_matches_value_type("2025-13-01", "date")
    # Any string is a valid text scalar; the timestamp-literal protection
    # lives in expression typing (declared literal types), not scalar checks.
    assert scalar_matches_value_type("2025-03-01T00:00:00Z", "text")


def test_timestamp_literal_never_matches_text_column_in_expressions() -> None:
    from analytics_agent.dynamic.operators import type_expression, OperatorError

    columns = [
        DerivedColumn(name="publishedDate", type="text", nullable=True),
        DerivedColumn(name="ts", type="timestamp", nullable=False),
    ]
    # A declared timestamp literal compared against a text column fails;
    # the literal is domain-bound so the failure is the type mismatch.
    bad = ExprBinary.model_validate(
        {
            "kind": "binary",
            "operator": "ge",
            "operands": [
                {"kind": "column", "name": "publishedDate"},
                {
                    "kind": "literal",
                    "value_type": "timestamp",
                    "value": "2024-11-18T00:00:00Z",
                },
            ],
        }
    )
    with pytest.raises(OperatorError, match="TYPE_MISMATCH"):
        type_expression(
            bad,
            columns,
            {"timestamp": ["2024-11-18T00:00:00Z"]},
            "$",
        )
    # A timestamp literal against a real timestamp column is fine.
    good = ExprBinary.model_validate(
        {
            "kind": "binary",
            "operator": "ge",
            "operands": [
                {"kind": "column", "name": "ts"},
                {
                    "kind": "literal",
                    "value_type": "timestamp",
                    "value": "2025-03-01T00:00:00Z",
                },
            ],
        }
    )
    assert (
        type_expression(
            good, columns, {"timestamp": ["2025-03-01T00:00:00Z"]}, "$"
        ).type
        == "boolean"
    )
    # A filter predicate on a TEXT column accepts TEXT-shaped literals at
    # contract level (column typing is enforced during schema derivation).
    predicate = FilterPredicate.model_validate(
        {"column": "publishedDate", "op": "ge", "value": "2024-11-18 00:00:00"}
    )
    assert predicate.value == "2024-11-18 00:00:00"


# ---------------------------------------------------------------------------
# Expression typing rules (r3 A3)
# ---------------------------------------------------------------------------


def _columns() -> list[DerivedColumnDecl] | list:
    from analytics_agent.dynamic.models import DerivedColumn

    return [
        DerivedColumn(name="open", type="number", nullable=True),
        DerivedColumn(name="close", type="number", nullable=True),
        DerivedColumn(name="symbol", type="text", nullable=False),
        DerivedColumn(name="volume", type="integer", nullable=False),
        DerivedColumn(name="first_open", type="number", nullable=True),
    ]


def test_arithmetic_typing_and_nullability() -> None:
    from analytics_agent.dynamic.operators import type_expression

    columns = _columns()
    # (close - open) / open -> number, nullable
    expr = ExprBinary.model_validate(
        {
            "kind": "binary",
            "operator": "divide",
            "operands": [
                {
                    "kind": "binary",
                    "operator": "subtract",
                    "operands": [
                        {"kind": "column", "name": "close"},
                        {"kind": "column", "name": "open"},
                    ],
                },
                {"kind": "column", "name": "open"},
            ],
        }
    )
    result = type_expression(expr, columns, None, "$")
    assert result.type == "number"
    assert result.nullable is True

    # integer + integer -> integer, non-nullable
    expr = ExprBinary.model_validate(
        {
            "kind": "binary",
            "operator": "add",
            "operands": [
                {"kind": "column", "name": "volume"},
                {"kind": "literal", "value_type": "integer", "value": 1},
            ],
        }
    )
    result = type_expression(expr, columns, None, "$")
    assert result.type == "integer"
    assert result.nullable is False


def test_comparison_and_or_typing() -> None:
    from analytics_agent.dynamic.operators import type_expression

    columns = _columns()
    expr = ExprBinary.model_validate(
        {
            "kind": "binary",
            "operator": "or",
            "operands": [
                {"kind": "is_null", "operand": {"kind": "column", "name": "open"}},
                {
                    "kind": "binary",
                    "operator": "eq",
                    "operands": [
                        {"kind": "column", "name": "open"},
                        {"kind": "literal", "value_type": "number", "value": 0},
                    ],
                },
            ],
        }
    )
    result = type_expression(expr, columns, None, "$")
    assert result.type == "boolean"
    assert result.nullable is True


def test_coalesce_typing_and_mismatch_rejection() -> None:
    from analytics_agent.dynamic.operators import type_expression, OperatorError

    columns = _columns()
    good = ExprCoalesce.model_validate(
        {
            "kind": "coalesce",
            "operands": [
                {"kind": "column", "name": "open"},
                {"kind": "column", "name": "close"},
            ],
        }
    )
    result = type_expression(good, columns, None, "$")
    assert result.type == "number"

    bad = ExprCoalesce.model_validate(
        {
            "kind": "coalesce",
            "operands": [
                {"kind": "column", "name": "symbol"},
                {"kind": "column", "name": "open"},
            ],
        }
    )
    with pytest.raises(OperatorError, match="TYPE_MISMATCH"):
        type_expression(bad, columns, None, "$")


def test_numeric_literal_neutral_envelope() -> None:
    from analytics_agent.dynamic.operators import type_expression, OperatorError

    columns = _columns()
    inside = ExprLiteral.model_validate(
        {"kind": "literal", "value_type": "number", "value": 100}
    )
    assert type_expression(inside, columns, None, "$").type == "number"
    outside = ExprLiteral.model_validate(
        {"kind": "literal", "value_type": "number", "value": 100000}
    )
    with pytest.raises(OperatorError, match="LITERAL_DOMAIN_UNKNOWN"):
        type_expression(outside, columns, None, "$")
    bound = type_expression(
        outside, columns, {"number": [100000.0]}, "$"
    )
    assert bound.type == "number"


def test_text_literal_requires_binding() -> None:
    from analytics_agent.dynamic.operators import type_expression, OperatorError

    columns = _columns()
    literal = ExprLiteral.model_validate(
        {"kind": "literal", "value_type": "text", "value": "AAPL"}
    )
    with pytest.raises(OperatorError, match="LITERAL_DOMAIN_UNKNOWN"):
        type_expression(literal, columns, None, "$")
    allowed = {"text": ["AAPL"]}
    assert type_expression(literal, columns, allowed, "$").type == "text"


def test_expression_depth_and_size_bounds() -> None:
    from analytics_agent.dynamic.operators import type_expression, OperatorError

    columns = _columns()
    deep: dict = {"kind": "column", "name": "volume"}
    for _ in range(20):
        deep = {
            "kind": "binary",
            "operator": "add",
            "operands": [deep, {"kind": "literal", "value_type": "integer", "value": 1}],
        }
    expr = ExprBinary.model_validate(deep)
    with pytest.raises(OperatorError, match="LIMIT_EXCEEDED"):
        type_expression(expr, columns, None, "$")


# ---------------------------------------------------------------------------
# Operator parameter contract shapes
# ---------------------------------------------------------------------------


def test_filter_predicate_value_shape_rules() -> None:
    FilterPredicate.model_validate({"column": "symbol", "op": "eq", "value": "AAPL"})
    with pytest.raises(ValidationError):
        FilterPredicate.model_validate({"column": "symbol", "op": "eq"})
    FilterPredicate.model_validate(
        {"column": "symbol", "op": "in", "values": ["AAPL", "NVDA"]}
    )
    with pytest.raises(ValidationError):
        FilterPredicate.model_validate(
            {"column": "symbol", "op": "in", "value": "AAPL"}
        )
    FilterPredicate.model_validate(
        {"column": "open", "op": "between", "values": [0.1, 0.2]}
    )
    with pytest.raises(ValidationError):
        FilterPredicate.model_validate(
            {"column": "open", "op": "between", "values": [0.1]}
        )


def test_project_rename_injective_and_bound() -> None:
    ProjectParams.model_validate(
        {"op": "project", "columns": ["symbol", "open"], "rename": {"open": "o"}}
    )
    with pytest.raises(ValidationError):
        ProjectParams.model_validate(
            {
                "op": "project",
                "columns": ["symbol", "open"],
                "rename": {"symbol": "x", "open": "x"},
            }
        )
    with pytest.raises(ValidationError):
        ProjectParams.model_validate(
            {"op": "project", "columns": ["symbol"], "rename": {"open": "o"}}
        )


def test_join_params_missing_flag_requires_left_join() -> None:
    JoinParams.model_validate(
        {
            "op": "join",
            "how": "left",
            "keys": [JoinKey(left_column="k", right_column="k_b").model_dump()],
            "missing_flag": "match_missing",
        }
    )
    with pytest.raises(ValidationError):
        JoinParams.model_validate(
            {
                "op": "join",
                "how": "inner",
                "keys": [JoinKey(left_column="k", right_column="k_b").model_dump()],
                "missing_flag": "match_missing",
            }
        )


def test_aggregate_measure_shape_rules() -> None:
    from analytics_agent.dynamic.models import AggregateMeasure

    AggregateMeasure.model_validate(
        {"name": "row_count", "func": "count", "declared_type": "integer"}
    )
    AggregateMeasure.model_validate(
        {
            "name": "distinct_claims",
            "func": "count_distinct",
            "column": "claim_id",
            "declared_type": "integer",
        }
    )
    with pytest.raises(ValidationError):
        AggregateMeasure.model_validate(
            {"name": "m", "func": "first", "column": "open", "declared_type": "number"}
        )
    with pytest.raises(ValidationError):
        AggregateMeasure.model_validate(
            {
                "name": "m",
                "func": "sum",
                "column": "open",
                "declared_type": "number",
                "order_by": [{"column": "timestamp", "direction": "asc"}],
            }
        )


def test_plan_node_params_tag_must_match() -> None:
    node = _plan_node_dict()
    node["params"]["op"] = "filter"
    with pytest.raises(ValidationError):
        PlanNode.model_validate(node)


def test_output_alias_roundtrip() -> None:
    raw = {"name": "x", "from": "node", "field": "f", "nullable": True}
    output = PlanOutput.model_validate(raw)
    assert output.from_node == "node"
    assert output.model_dump(by_alias=True)["from"] == "node"


def test_context_and_generation_input_roundtrip() -> None:
    context = ContextPackage.model_validate(_finance_context())
    assert context.tables[0].name == "demo.fact_ohlc_10m"
    case = GenerationInput.model_validate(_generation_input())
    assert case.context_ref == "finance"
    assert case.human_review.status == "pending"


def test_context_rejects_duplicate_tables_and_columns() -> None:
    bad = _finance_context()
    bad["tables"].append(bad["tables"][0])
    with pytest.raises(ValidationError):
        ContextPackage.model_validate(bad)

    bad = _finance_context()
    bad["tables"][0]["columns"].append(bad["tables"][0]["columns"][0])
    with pytest.raises(ValidationError):
        ContextPackage.model_validate(bad)


def test_generation_input_rejects_duplicate_needs_and_inputs() -> None:
    base = _generation_input()
    base["output_needs"].append(dict(base["output_needs"][0]))
    with pytest.raises(ValidationError):
        GenerationInput.model_validate(base)

    base = _generation_input()
    base["allowed_inputs"].append(dict(base["allowed_inputs"][0]))
    with pytest.raises(ValidationError):
        GenerationInput.model_validate(base)


def test_human_review_cannot_be_forged_to_reviewed() -> None:
    with pytest.raises(ValidationError):
        HumanReview.model_validate(
            {
                "status": "reviewed",
                "reviewer": "Someone",
                "reviewed_at": None,
                "decision": "accept",
            }
        )


# ---------------------------------------------------------------------------
# StrictContract inheritance sanity
# ---------------------------------------------------------------------------


def test_all_new_contracts_subclass_strict_contract() -> None:
    from analytics_agent.dynamic import models as dynamic_models

    for name in (
        "ContextPackage",
        "GenerationInput",
        "DynamicPlan",
        "PlanNode",
        "PlanOutput",
        "TransportTrace",
        "PlannerConfig",
        "PlannerOutcome",
        "DynamicValidationResult",
        "ValidationIssue",
    ):
        model = getattr(dynamic_models, name)
        assert issubclass(model, StrictContract)
        assert model.model_config.get("strict") is True
        assert model.model_config.get("extra") == "forbid"


def test_generation_input_fixed_dev_fields() -> None:
    case = GenerationInput.model_validate(_generation_input())
    with pytest.raises(ValidationError):
        GenerationInput.model_validate(
            {**_generation_input(), "retrieval_eligible": True}
        )
    with pytest.raises(ValidationError):
        GenerationInput.model_validate(
            {**_generation_input(), "annotation_status": "human_reviewed"}
        )
    assert case.split == "dev"

# ---------------------------------------------------------------------------
# R2-03: TransportTrace necessary-only consistency rules
# ---------------------------------------------------------------------------


def _trace(**overrides):
    from analytics_agent.dynamic.models import TransportTrace

    base = {
        "adapter_kind": "local_http",
        "raw_state": "unavailable",
        "wire_state": "unavailable",
        "wire_bytes_observed": 0,
        "content_state": "unavailable",
    }
    base.update(overrides)
    return base


def test_trace_legal_forms_are_accepted() -> None:
    """Both preserved legal forms plus the observed-prefix/parse states."""

    from analytics_agent.dynamic.models import TransportTrace, ZERO_BYTE_SHA256

    # Legacy/generic dict-adapter form: nothing observed, nothing claimed.
    TransportTrace.model_validate({"adapter_kind": "injected", "raw_state": "unavailable"})
    TransportTrace.model_validate(
        {"adapter_kind": "other", "raw_state": "unavailable", "wire_bytes_observed": 0}
    )
    # HTTP pre-body failure: unavailable wire, zero bytes, no hashes.
    TransportTrace.model_validate(_trace())
    # Incomplete observed prefix with its exact count and hash.
    TransportTrace.model_validate(
        _trace(
            raw_state="partial",
            wire_state="incomplete",
            wire_bytes_observed=3,
            raw_wire_sha256="a" * 64,
        )
    )
    # Complete wire with parse failure: content hash preserved, partial.
    TransportTrace.model_validate(
        _trace(
            raw_state="partial",
            wire_state="complete",
            wire_bytes_observed=42,
            raw_wire_sha256="b" * 64,
            content_state="parse_failed",
            raw_content_sha256="c" * 64,
        )
    )
    # Complete+extracted on a failed result validation stays partial (D5/D3).
    TransportTrace.model_validate(
        _trace(
            raw_state="partial",
            wire_state="complete",
            wire_bytes_observed=42,
            raw_wire_sha256="b" * 64,
            content_state="extracted",
            raw_content_sha256="c" * 64,
        )
    )
    # Empty-body EOF: absent digest and the zero-byte digest are both legal.
    TransportTrace.model_validate(
        _trace(raw_state="partial", wire_state="complete", wire_bytes_observed=0)
    )
    TransportTrace.model_validate(
        _trace(
            raw_state="partial",
            wire_state="complete",
            wire_bytes_observed=0,
            raw_wire_sha256=ZERO_BYTE_SHA256,
        )
    )
    # Success: available implies complete + extracted.
    TransportTrace.model_validate(
        _trace(
            raw_state="available",
            wire_state="complete",
            wire_bytes_observed=10,
            raw_wire_sha256="d" * 64,
            content_state="extracted",
            raw_content_sha256="e" * 64,
        )
    )


def test_trace_impossible_claims_are_rejected() -> None:
    from analytics_agent.dynamic.models import TransportTrace

    cases = [
        # available with an incomplete wire
        _trace(
            raw_state="available",
            wire_state="incomplete",
            wire_bytes_observed=3,
            raw_wire_sha256="a" * 64,
            content_state="extracted",
            raw_content_sha256="b" * 64,
        ),
        # available with unextracted content
        _trace(
            raw_state="available",
            wire_state="complete",
            wire_bytes_observed=3,
            raw_wire_sha256="a" * 64,
        ),
        # malformed hash syntax
        _trace(
            raw_state="partial",
            wire_state="incomplete",
            wire_bytes_observed=3,
            raw_wire_sha256="not-a-sha256",
        ),
        # incomplete wire with no observed bytes
        _trace(raw_state="partial", wire_state="incomplete", wire_bytes_observed=0),
        # complete wire with bytes but no hash
        _trace(raw_state="partial", wire_state="complete", wire_bytes_observed=5),
        # empty complete wire with a non-empty digest
        _trace(
            raw_state="partial",
            wire_state="complete",
            wire_bytes_observed=0,
            raw_wire_sha256="f" * 64,
        ),
        # unavailable wire claiming bytes or hashes
        _trace(raw_state="partial", wire_state="unavailable", wire_bytes_observed=3),
        _trace(
            raw_state="partial",
            wire_state="unavailable",
            raw_wire_sha256="a" * 64,
        ),
        # extracted content without a content hash
        _trace(
            raw_state="partial",
            wire_state="complete",
            wire_bytes_observed=4,
            raw_wire_sha256="a" * 64,
            content_state="extracted",
        ),
        # not_string content carrying a content hash
        _trace(
            raw_state="partial",
            wire_state="complete",
            wire_bytes_observed=4,
            raw_wire_sha256="a" * 64,
            content_state="not_string",
            raw_content_sha256="b" * 64,
        ),
        # legacy form with a claimed content state
        _trace(raw_state="unavailable", wire_state=None, content_state="extracted"),
        # legacy form claiming observed bytes
        _trace(raw_state="unavailable", wire_state=None, wire_bytes_observed=3),
        # nothing observed yet claiming partial/available
        _trace(raw_state="partial"),
        # unavailable raw state with a wire hash
        _trace(raw_wire_sha256="a" * 64),
    ]
    for case in cases:
        with pytest.raises(ValidationError):
            TransportTrace.model_validate(case)


def test_attempt_success_correlation_rules() -> None:
    """LocalHttpAttempt ok/result/error/trace correlation (R2-03)."""

    from analytics_agent.inference.base import InferenceResult, ProviderMetadata
    from analytics_agent.inference.local_http import LocalHttpAttempt
    from analytics_agent.dynamic.models import TransportTrace

    metadata = ProviderMetadata(
        provider_id="local-http",
        endpoint="http://127.0.0.1:8077/v1/chat/completions",
        model_artifact="org/local-model",
        model_revision="sha256:fixed",
        protocol="openai-compatible",
        capability_version="local-http/v1",
        structured_output=False,
        auth_mode="bearer",
        timeout_seconds=2.0,
        lifecycle_mode="external",
        lifecycle_owner="project",
        resource_owner="project",
        evidence_eligible=False,
        test_double=True,
    )
    available = TransportTrace(
        adapter_kind="local_http",
        raw_state="available",
        wire_state="complete",
        wire_bytes_observed=2,
        raw_wire_sha256="a" * 64,
        content_state="extracted",
        raw_content_sha256="b" * 64,
    )
    result = InferenceResult(
        content={"disposition": "reject", "reason": "x"},
        provider=metadata,
        latency_ms=1,
    )
    LocalHttpAttempt.model_validate(
        {"ok": True, "result": result.model_dump(mode="python"), "trace": available.model_dump(mode="python")}
    )
    LocalHttpAttempt.model_validate(
        {
            "ok": False,
            "trace": TransportTrace(
                adapter_kind="local_http", raw_state="unavailable",
                wire_state="unavailable", wire_bytes_observed=0,
                content_state="unavailable",
            ).model_dump(mode="python"),
            "error_code": "CONNECTION_FAILED",
            "phase": "connect",
        }
    )
    bad = [
        # ok with no result
        {"ok": True, "trace": available.model_dump(mode="python"), "error_code": None},
        # ok with an error code
        {
            "ok": True,
            "result": result.model_dump(mode="python"),
            "trace": available.model_dump(mode="python"),
            "error_code": "X",
        },
        # ok with a non-available trace
        {
            "ok": True,
            "result": result.model_dump(mode="python"),
            "trace": _trace(raw_state="partial"),
        },
        # failure carrying a result
        {
            "ok": False,
            "result": result.model_dump(mode="python"),
            "trace": _trace(),
            "error_code": "X",
        },
        # failure with no error code
        {"ok": False, "trace": _trace(), "error_code": None},
        # failure claiming an available trace
        {
            "ok": False,
            "trace": available.model_dump(mode="python"),
            "error_code": "X",
        },
    ]
    for case in bad:
        with pytest.raises(ValidationError):
            LocalHttpAttempt.model_validate(case)


def _result_record(**overrides):
    base = {
        "schema_version": "dynamic-planner-result/v1",
        "case_id": "fixture-case",
        "generation_status": "model_response",
        "disposition": "generate",
        "candidate_canonical_sha256": "a" * 64,
        "prompt_sha256": "b" * 64,
        "context_sha256": "c" * 64,
        "input_sha256": "d" * 64,
        "config_snapshot": {
            "schema_version": "dynamic-planner-config/v1",
            "seed": 17,
            "temperature": 0.0,
            "max_tokens": 2048,
        },
        "transport_trace": {
            "adapter_kind": "injected",
            "raw_state": "unavailable",
        },
        "error_code": None,
    }
    base.update(overrides)
    return base


def test_r2_07_planner_result_record_invariants() -> None:
    """R2-07: writer-compatible statuses accepted, contradictions rejected."""

    from analytics_agent.dynamic.models import PlannerResultRecord

    # model_response may carry an absent disposition (invalid candidate).
    PlannerResultRecord.model_validate(_result_record(disposition=None))
    # Injected/fixtures successes legitimately have unavailable raw traces.
    PlannerResultRecord.model_validate(
        _result_record(transport_trace={"adapter_kind": "fake", "raw_state": "unavailable"})
    )
    # Failure statuses: null candidate hash, error code, no disposition.
    PlannerResultRecord.model_validate(
        _result_record(
            generation_status="transport_failure",
            disposition=None,
            candidate_canonical_sha256=None,
            error_code="ADAPTER_RAISED",
        )
    )
    # An HTTP content-parse failure follows a successful attempt with a
    # complete-wire trace and is equally legal.
    PlannerResultRecord.model_validate(
        _result_record(
            generation_status="parse_failure",
            disposition=None,
            candidate_canonical_sha256=None,
            error_code="CONTENT_PARSE_FAILURE",
            transport_trace={
                "adapter_kind": "local_http",
                "raw_state": "partial",
                "wire_state": "complete",
                "wire_bytes_observed": 10,
                "raw_wire_sha256": "e" * 64,
                "content_state": "parse_failed",
                "raw_content_sha256": "f" * 64,
            },
        )
    )

    bad = [
        _result_record(candidate_canonical_sha256=None),  # model_response, no hash
        _result_record(error_code="X"),  # model_response with error code
        _result_record(  # failure with a candidate hash
            generation_status="parse_failure",
            disposition=None,
            error_code="X",
        ),
        _result_record(  # failure without an error code
            generation_status="parse_failure",
            disposition=None,
            candidate_canonical_sha256=None,
        ),
        _result_record(  # failure with a disposition
            generation_status="transport_failure",
            candidate_canonical_sha256=None,
            error_code="X",
        ),
        _result_record(config_snapshot={"arbitrary": "self-description"}),
        _result_record(candidate_canonical_sha256="not-a-sha256"),
    ]
    for case in bad:
        with pytest.raises(ValidationError):
            PlannerResultRecord.model_validate(case)


# ---------------------------------------------------------------------------
# Live-entry observation contracts (bounds, disclosure, dump exclusion)
# ---------------------------------------------------------------------------


def test_observation_contracts_bounds_and_exclusion() -> None:
    """GenerationObservation mirrors the trace; raw is never dumped."""

    from analytics_agent.dynamic.models import (
        GenerationObservation,
        PlannerOutcome,
        RawCallObservation,
    )

    observation = GenerationObservation(
        wire_state="complete",
        wire_bytes_observed=10,
        raw_wire_sha256="a" * 64,
        content_state="extracted",
        raw_content_sha256="b" * 64,
        finish_reason="length",
        prompt_tokens=3,
        completion_tokens=4,
        latency_ms=5,
        error_code="COMPLETION_NOT_STOPPED",
        phase="completion",
    )
    wire = b"abc"
    content = "hello"
    raw = RawCallObservation(
        wire_b64=base64.b64encode(wire).decode("ascii"),
        wire_observed_bytes=len(wire),
        wire_captured_bytes=len(wire),
        wire_sha256_of_observed=hashlib.sha256(wire).hexdigest(),
        content_text=content,
        content_observed_bytes=len(content.encode("utf-8")),
        content_captured_bytes=len(content.encode("utf-8")),
        content_sha256_of_observed=hashlib.sha256(
            content.encode("utf-8")
        ).hexdigest(),
    )
    outcome = PlannerOutcome(
        case_id="case-1",
        generation_status="parse_failure",
        prompt_sha256="e" * 64,
        context_sha256="f" * 64,
        input_sha256="0" * 64,
        config_snapshot={},
        transport_trace={"adapter_kind": "other", "raw_state": "unavailable"},
        error_code="X",
        observation=observation,
        raw_observation=raw,
    )
    dumped = outcome.model_dump(mode="python")
    assert "raw_observation" not in dumped
    assert dumped["observation"]["finish_reason"] == "length"
    assert "hello" not in str(dumped) and "YWJj" not in str(dumped)
    # Legacy dumps (no observation key) still validate.
    legacy = {k: v for k, v in dumped.items() if k != "observation"}
    PlannerOutcome.model_validate(legacy)

    bad = [
        # observed wire without the hash of the observation
        dict(wire_b64="YWJj", wire_observed_bytes=3, wire_captured_bytes=3),
        # truncation flag inconsistent with the counts
        dict(
            wire_b64="YWJj",
            wire_observed_bytes=3,
            wire_captured_bytes=2,
            wire_capture_truncated=False,
            wire_sha256_of_observed="a" * 64,
        ),
        # captured exceeds observed
        dict(
            wire_b64="YWJj",
            wire_observed_bytes=3,
            wire_captured_bytes=4,
            wire_capture_truncated=False,
            wire_sha256_of_observed="a" * 64,
        ),
        # content without a content hash
        dict(content_text="x", content_observed_bytes=1, content_captured_bytes=1),
        # bytes present with a zero count
        dict(
            wire_b64="YWJj",
            wire_observed_bytes=0,
            wire_captured_bytes=0,
            wire_sha256_of_observed="a" * 64,
        ),
    ]
    for case in bad:
        with pytest.raises(ValidationError):
            RawCallObservation.model_validate(case)


def test_raw_capture_contract_enforces_real_payload_bytes() -> None:
    """LE-03: the captured payload itself must match the recorded counts.

    The contract is not a self-report: real UTF-8 / strict-Base64 byte
    lengths, the 64 KiB ceiling and (for a complete capture) the digest are
    checked, while absent fields claim nothing and an honestly truncated
    capture keeps its unverifiable digest of the full observation.
    """

    from analytics_agent.dynamic.models import (
        CAPTURE_BYTE_LIMIT,
        RawCallObservation,
    )

    def digest(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    # Valid multibyte content: counts are UTF-8 bytes, not characters.
    text = "日本語テキスト"
    encoded = text.encode("utf-8")
    multibyte = RawCallObservation(
        content_text=text,
        content_observed_bytes=len(encoded),
        content_captured_bytes=len(encoded),
        content_sha256_of_observed=digest(encoded),
    )
    assert len(encoded) != len(text)
    assert multibyte.content_capture_truncated is False

    # Honest truncation: real prefix bytes at the ceiling, the digest is of
    # the full observation and is deliberately not reconstructable here.
    prefix = "x" * CAPTURE_BYTE_LIMIT
    truncated = RawCallObservation(
        content_text=prefix,
        content_observed_bytes=CAPTURE_BYTE_LIMIT + 1000,
        content_captured_bytes=CAPTURE_BYTE_LIMIT,
        content_capture_truncated=True,
        content_sha256_of_observed=digest(
            (prefix + "y" * 1000).encode("utf-8")
        ),
    )
    assert truncated.content_capture_truncated is True

    wire = b'{"ok": true}'
    wire_ok = RawCallObservation(
        wire_b64=base64.b64encode(wire).decode("ascii"),
        wire_observed_bytes=len(wire),
        wire_captured_bytes=len(wire),
        wire_sha256_of_observed=digest(wire),
    )
    assert wire_ok.wire_captured_bytes == len(wire)

    # Nothing captured claims nothing: no digest is demanded for bytes that
    # were never observed (a pre-send failure or a legacy record).
    empty = RawCallObservation()
    assert empty.wire_captured_bytes == 0
    assert empty.content_sha256_of_observed is None
    assert empty.wire_sha256_of_observed is None

    bad = [
        # The three independent-audit counterexamples.
        # 1. more captured bytes than the ceiling allows
        {
            "content_text": "x" * (CAPTURE_BYTE_LIMIT + 1),
            "content_observed_bytes": CAPTURE_BYTE_LIMIT + 1,
            "content_captured_bytes": CAPTURE_BYTE_LIMIT + 1,
            "content_sha256_of_observed": "a" * 64,
        },
        # 2. the declared count contradicts the actual payload length
        {
            "content_text": "this is longer than one byte",
            "content_observed_bytes": 1,
            "content_captured_bytes": 1,
            "content_sha256_of_observed": "a" * 64,
        },
        # 3. wire bytes that are not Base64 at all
        {
            "wire_b64": "not base64!",
            "wire_observed_bytes": 1,
            "wire_captured_bytes": 1,
            "wire_sha256_of_observed": "a" * 64,
        },
        # 4. a complete wire capture whose digest is not of the payload
        {
            "wire_b64": base64.b64encode(b"abc").decode("ascii"),
            "wire_observed_bytes": 3,
            "wire_captured_bytes": 3,
            "wire_sha256_of_observed": "a" * 64,
        },
        # 5. Base64 that decodes to a different length than recorded
        {
            "wire_b64": base64.b64encode(b"abcd").decode("ascii"),
            "wire_observed_bytes": 3,
            "wire_captured_bytes": 3,
            "wire_sha256_of_observed": digest(b"abcd"),
        },
        # 6. a complete content capture whose digest is not of the text
        {
            "content_text": "hello",
            "content_observed_bytes": 5,
            "content_captured_bytes": 5,
            "content_sha256_of_observed": "a" * 64,
        },
    ]
    for case in bad:
        with pytest.raises(ValidationError):
            RawCallObservation.model_validate(case)


def _le_config_snapshot() -> dict:
    from analytics_agent.dynamic.models import PlannerConfig

    return PlannerConfig(seed=17, temperature=0.0, max_tokens=2048).model_dump(
        mode="python", warnings=False
    )


def _le_complete_trace() -> dict:
    return {
        "adapter_kind": "local_http",
        "raw_wire_sha256": "a" * 64,
        "raw_content_sha256": "f" * 64,
        "raw_state": "available",
        "wire_state": "complete",
        "wire_bytes_observed": 5,
        "content_state": "extracted",
        "finish_reason": "stop",
        "prompt_tokens": 1,
        "completion_tokens": 2,
    }


def _le_matching_observation() -> dict:
    return {
        "wire_state": "complete",
        "wire_bytes_observed": 5,
        "raw_wire_sha256": "a" * 64,
        "content_state": "extracted",
        "raw_content_sha256": "f" * 64,
        "finish_reason": "stop",
        "prompt_tokens": 1,
        "completion_tokens": 2,
    }


def _le_result_record(**overrides) -> dict:
    base = {
        "schema_version": "dynamic-planner-result/v1",
        "case_id": "case-1",
        "generation_status": "model_response",
        "disposition": "generate",
        "candidate_canonical_sha256": "b" * 64,
        "prompt_sha256": "c" * 64,
        "context_sha256": "d" * 64,
        "input_sha256": "e" * 64,
        "config_snapshot": _le_config_snapshot(),
        "transport_trace": _le_complete_trace(),
        "observation": _le_matching_observation(),
    }
    base.update(overrides)
    return base


def test_saved_transport_classification_must_be_honest() -> None:
    """LE-02: a live claim needs its prerequisites; promotion stays deferred."""

    from analytics_agent.dynamic.models import PlannerResultRecord

    live = {
        "live_configured_transport": True,
        "test_double": False,
        "evidence_eligible": False,
        "config_sha256": "1" * 64,
        "manifest_sha256": "2" * 64,
    }
    valid = PlannerResultRecord.model_validate(_le_result_record(transport=live))
    assert valid.transport is not None
    assert valid.transport.live_configured_transport is True

    # A new record with unknown labels is readable and ineligible.
    unknown = PlannerResultRecord.model_validate(
        _le_result_record(transport={"live_configured_transport": None, "test_double": None})
    )
    assert unknown.transport.evidence_eligible is False

    # A mocked run's own classification (non-live, proven test double) is a
    # legal record and keeps its hashes as identity, not as a live claim.
    mocked = PlannerResultRecord.model_validate(
        _le_result_record(transport={**live, "live_configured_transport": False, "test_double": True})
    )
    assert mocked.transport.live_configured_transport is False

    bad = [
        # live without a proven non-test double
        {**live, "test_double": None},
        # live without the configured identity hashes
        {**live, "config_sha256": None},
        {**live, "manifest_sha256": None},
        # live on a non-local-http trace
        {**live, "_trace": {"adapter_kind": "injected", "raw_state": "unavailable"}},
        # evidence promotion is deferred in this slice
        {"evidence_eligible": True},
        # a test double that also claims a live configuration
        {"live_configured_transport": True, "test_double": True},
    ]
    for case in bad:
        case = dict(case)
        trace = case.pop("_trace", None)
        overrides = {"transport": case}
        if trace is not None:
            overrides["transport_trace"] = trace
            overrides["observation"] = None
        with pytest.raises(ValidationError):
            PlannerResultRecord.model_validate(_le_result_record(**overrides))


def test_saved_observation_must_agree_with_its_trace() -> None:
    """LE-02: a mismatched observation is not promoted by passing pins."""

    from analytics_agent.dynamic.models import PlannerResultRecord

    mismatched = [
        {"wire_bytes_observed": 6},
        {"wire_state": "incomplete"},
        {"raw_wire_sha256": "9" * 64},
        {"content_state": "parse_failed"},
        {"raw_content_sha256": None},
        {"finish_reason": "length"},
        {"prompt_tokens": None},
        {"completion_tokens": 3},
    ]
    for change in mismatched:
        with pytest.raises(ValidationError):
            PlannerResultRecord.model_validate(
                _le_result_record(observation={**_le_matching_observation(), **change})
            )

    # A generic (legacy/injected) trace and its all-unavailable observation
    # still agree, and a record without either field stays valid and unknown.
    generic = _le_result_record(
        transport_trace={"adapter_kind": "injected", "raw_state": "unavailable"},
        observation={
            "wire_state": "unavailable",
            "wire_bytes_observed": 0,
            "content_state": "unavailable",
            "error_code": "TRANSPORT_ERROR",
        },
        transport=None,
    )
    record = PlannerResultRecord.model_validate(generic)
    assert record.transport is None
    assert record.observation.finish_reason is None

    legacy = PlannerResultRecord.model_validate(
        _le_result_record(observation=None, transport=None)
    )
    assert legacy.observation is None and legacy.transport is None
