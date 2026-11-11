"""Step contract dynamic-chain-step/v1 and its validation (release chain1)."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from analytics_agent.chain.step import (
    STEP_BUDGET,
    ChainStep,
    chain_table_name,
    project_to_plan,
    step_context,
    validate_step,
)
from analytics_agent.dynamic.models import ContextPackage, GenerationInput
from analytics_agent.dynamic.planner import build_prompt
from analytics_agent.dynamic.validation import validate_candidate

from chain_support import (
    OHLC,
    V04_DIR,
    binary,
    col,
    continue_step,
    feb_bars,
    lit,
    node,
    require_pack,
    scripted_steps,
    operator_case,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "dynamic_v1"


def _fixtures() -> tuple[ContextPackage, dict[str, GenerationInput], dict[str, dict]]:
    context = ContextPackage.model_validate(
        json.loads((FIXTURES / "fixture_contexts.json").read_text("utf-8")))
    requests = {
        raw["case_id"]: GenerationInput.model_validate(raw)
        for raw in json.loads((FIXTURES / "fixture_requests.json").read_text("utf-8"))["requests"]
    }
    candidates: dict[str, dict] = {}
    for name in ("fixture_candidates_valid.json", "fixture_candidates_edge.json"):
        candidates.update(json.loads((FIXTURES / name).read_text("utf-8"))["candidates"])
    return context, requests, candidates


def _as_step(plan: dict) -> dict:
    step = copy.deepcopy(plan)
    step["schema_version"] = "dynamic-chain-step/v1"
    if step.get("disposition") == "generate":
        step["continuation"] = "final"
    return step


def _request_for(candidate_id: str, requests: dict[str, GenerationInput]) -> GenerationInput:
    if candidate_id in requests:
        return requests[candidate_id]
    return next(iter(requests.values()))


def _mutations(plan: dict) -> dict[str, dict]:
    """Invalid variants of a valid v1 plan, one defect each."""

    variants: dict[str, dict] = {}
    if plan.get("disposition") != "generate":
        return variants
    dropped = copy.deepcopy(plan)
    if len(dropped["outputs"]) > 1:
        dropped["outputs"] = dropped["outputs"][:-1]
        variants["output dropped"] = dropped
    dangling = copy.deepcopy(plan)
    for entry in dangling["nodes"]:
        if entry["inputs"]:
            entry["inputs"][0] = "no-such-node"
            break
    variants["dangling input"] = dangling
    dead = copy.deepcopy(plan)
    scan = copy.deepcopy(next(e for e in plan["nodes"] if e["op"] == "scan"))
    scan["node_id"] = "dead-branch"
    dead["nodes"].append(scan)
    variants["unreachable node"] = dead
    unknown = copy.deepcopy(plan)
    next(e for e in unknown["nodes"] if e["op"] == "scan")["params"]["table"] = "nowhere"
    variants["unknown table"] = unknown
    wrong_field = copy.deepcopy(plan)
    wrong_field["outputs"][0]["field"] = "no_such_field"
    variants["unknown output field"] = wrong_field
    scope = copy.deepcopy(plan)
    scope["private_scope"] = "public"
    variants["bad private_scope"] = scope
    return variants


def test_final_step_projection_matches_the_v1_validator_on_the_v1_fixtures() -> None:
    context, requests, candidates = _fixtures()
    compared = 0
    for candidate_id, plan in candidates.items():
        request = _request_for(candidate_id, requests)
        cases = {"as given": plan, **_mutations(plan)}
        for label, variant in cases.items():
            expected = validate_candidate(variant, request, context)
            actual = validate_step(_as_step(variant), request, context, step_index=1)
            assert actual.valid == expected.valid, (candidate_id, label)
            assert [(i.code, i.path) for i in actual.issues] == [
                (i.code, i.path) for i in expected.issues
            ], (candidate_id, label)
            compared += 1
    assert compared >= 20


def test_projection_restores_the_v1_shape() -> None:
    step = _as_step({"disposition": "generate", "nodes": [], "outputs": []})
    step["materialize"] = []
    assert project_to_plan(step) == {
        "disposition": "generate", "nodes": [], "outputs": [],
        "schema_version": "dynamic-plan/v1",
    }


def test_v1_prompt_bytes_are_unchanged() -> None:
    """build_prompt still produces the v0.4 pack's stored messages byte for byte."""

    stored = V04_DIR / "messages.json"
    if not stored.exists():
        pytest.skip(f"v0.4 pack not found at {V04_DIR}")
    context = ContextPackage.model_validate(json.loads(
        (V04_DIR / "contexts" / "finance-synthetic-coverage-v04.json").read_text("utf-8")))
    inputs = {
        raw["case_id"]: GenerationInput.model_validate(raw)
        for raw in json.loads((V04_DIR / "generation-inputs.json").read_text("utf-8"))["cases"]
    }
    entries = json.loads(stored.read_text("utf-8"))["cases"]
    assert len(entries) == 4
    for entry in entries:
        messages = build_prompt(inputs[entry["case_id"]], context)
        assert [{"role": m.role, "content": m.content} for m in messages] == entry["messages"]


def test_the_scripted_steps_validate_and_chain() -> None:
    pack = require_pack()
    case = pack.cases["chain-scripted-aapl-feb"]
    first, second = scripted_steps()
    one = validate_step(first, case, pack.context, step_index=1)
    assert one.valid and one.kind == "continue" and one.issues == []
    assert one.materialized.table == "chain.s1_feb_ohlc"
    assert [c.name for c in one.materialized.columns] == [
        "symbol", "first_open", "first_timestamp", "last_close", "last_timestamp",
        "total_volume", "bars", "return_percent",
    ]
    context = step_context(pack.context, [one.materialized])
    assert context.table("chain.s1_feb_ohlc") is not None
    two = validate_step(second, case, context, step_index=2)
    assert two.valid and two.kind == "final" and two.materialized is None
    # Without the chain table in the context the same step is rejected.
    alone = validate_step(second, case, pack.context, step_index=2)
    assert not alone.valid and "TABLE_UNKNOWN" in alone.issue_codes()


def _valid_continue(pack) -> dict:
    return continue_step(feb_bars(), "feb")


def test_continue_step_rules() -> None:
    pack = require_pack()
    case = operator_case(pack)

    def codes(step: dict, step_index: int = 1) -> list[str]:
        return validate_step(step, case, pack.context, step_index=step_index).issue_codes()

    assert codes(_valid_continue(pack)) == []

    with_output = _valid_continue(pack)
    with_output["outputs"] = [
        {"name": "snapshot", "from": "feb", "field": "symbol", "nullable": False}]
    assert codes(with_output) == ["OUTPUTS_ON_CONTINUE"]

    two = _valid_continue(pack)
    two["materialize"].append({"name": "again", "from": "bars"})
    assert codes(two) == ["MATERIALIZE_COUNT"]

    none = _valid_continue(pack)
    none["materialize"] = []
    assert codes(none) == ["MATERIALIZE_COUNT"]

    missing = _valid_continue(pack)
    missing["materialize"][0]["from"] = "nowhere"
    assert codes(missing) == ["MATERIALIZE_FROM_UNKNOWN"]

    dead = _valid_continue(pack)
    dead["nodes"].append(node("dead", "scan", [], table=OHLC))
    assert codes(dead) == ["NODE_UNREACHABLE"]

    # The root is the materialized node: a node behind it is still reachable,
    # one after it is not.
    behind = continue_step(feb_bars(), "bars")
    assert codes(behind) == ["NODE_UNREACHABLE"]

    literal = _valid_continue(pack)
    literal["nodes"][1]["params"]["predicates"][0]["value"] = "MSFT"
    assert codes(literal) == ["LITERAL_DOMAIN_UNKNOWN"]

    text = continue_step(
        feb_bars() + [node("say", "summarize", ["feb"], instruction="x",
                           output_fields=[{"name": "note", "type": "text"}])], "say")
    assert "CONTINUE_TEXT_OP" in codes(text)

    assert codes(_valid_continue(pack), step_index=STEP_BUDGET) == ["STEP_BUDGET_EXCEEDED"]
    assert codes(_valid_continue(pack), step_index=STEP_BUDGET - 1) == []

    bad_name = _valid_continue(pack)
    bad_name["materialize"][0]["name"] = "Bad-Name"
    assert codes(bad_name) == ["SCHEMA_INVALID"]


def test_disposition_rules() -> None:
    pack = require_pack()
    case = operator_case(pack)

    def result(step: object):
        return validate_step(step, case, pack.context, step_index=1)

    clarify = result({"disposition": "clarify", "reason": "which symbol?"})
    assert clarify.valid and clarify.kind == "clarify"
    reject = result({"disposition": "reject", "reason": "out of policy"})
    assert reject.valid and reject.kind == "reject"
    assert result({"disposition": "clarify"}).issue_codes() == ["REASON_MISSING"]
    assert result({"disposition": "reject", "reason": "x",
                   "continuation": "final"}).issue_codes() == ["CONTINUATION_ON_DECISION"]

    missing = continue_step(feb_bars(), "feb")
    del missing["continuation"]
    assert result(missing).issue_codes() == ["CONTINUATION_MISSING"]

    final_with_materialize = continue_step(feb_bars(), "feb")
    final_with_materialize["continuation"] = "final"
    assert result(final_with_materialize).issue_codes() == [
        "MATERIALIZE_ON_FINAL", "OUTPUTS_MISSING"]

    assert result("not an object").issue_codes() == ["SCHEMA_INVALID"]
    assert result({"disposition": "generate", "continuation": "continue",
                   "nodes": "x"}).issue_codes() == ["SCHEMA_INVALID"]
    extra = continue_step(feb_bars(), "feb")
    extra["surprise"] = 1
    assert result(extra).issue_codes() == ["SCHEMA_INVALID"]


def test_a_final_step_may_be_the_first_step() -> None:
    pack = require_pack()
    case = pack.cases["chain-scripted-aapl-feb"]
    first, _second = scripted_steps()
    step = copy.deepcopy(first)
    step["continuation"] = "final"
    step["materialize"] = []
    step["nodes"].append(node("say", "summarize", ["ret"], instruction="x", output_fields=[
        {"name": "snapshot", "type": "text"}, {"name": "sources", "type": "json"}]))
    step["outputs"] = [
        {"name": "return_percent", "from": "ret", "field": "return_percent", "nullable": True},
        {"name": "snapshot", "from": "say", "field": "snapshot", "nullable": False},
        {"name": "sources", "from": "say", "field": "sources", "nullable": False},
    ]
    result = validate_step(step, case, pack.context, step_index=1)
    assert result.valid and result.kind == "final", result.issues


def test_chain_table_names() -> None:
    assert chain_table_name(2, "peers") == "chain.s2_peers"
    assert binary("add", col("a"), lit("integer", 1))["operands"][1]["value"] == 1


# -- release chain3: where a reply breaks the step contract ---------------------

SENTINEL = "sentinel-value-7f3a"


def _pydantic_errors(candidate: dict) -> list[dict]:
    """What pydantic itself reports for the step contract, loc joined by dots."""

    with pytest.raises(ValidationError) as caught:
        ChainStep.model_validate(candidate)
    return [{"loc": ".".join(str(part) for part in error["loc"]),
             "type": str(error["type"]), "msg": str(error["msg"])}
            for error in caught.value.errors()]


def test_a_contract_failure_carries_each_error_without_the_input() -> None:
    pack = require_pack()
    case = operator_case(pack)
    step = continue_step(feb_bars(), "feb")
    step["private_scope"] = SENTINEL
    step["surprise"] = SENTINEL
    step["nodes"][1]["params"]["predicates"][0]["value"] = {"nested": SENTINEL}
    result = validate_step(step, case, pack.context, step_index=1)
    assert not result.valid and result.layer == "contract"
    expected = _pydantic_errors(step)
    assert len(expected) >= 3
    assert result.contract_errors == expected
    assert result.contract_error_count == len(expected)
    for entry in result.contract_errors:
        assert set(entry) == {"loc", "type", "msg"}
        assert all(isinstance(value, str) for value in entry.values())
        assert SENTINEL not in entry["msg"] and SENTINEL not in entry["type"]
    assert "surprise" in [e["loc"] for e in result.contract_errors]
    assert "private_scope" in [e["loc"] for e in result.contract_errors]
    assert SENTINEL not in json.dumps(result.contract_errors)


def _wrong_expression_kind(tag: str, other: str) -> dict:
    """A derive whose expression has an unknown kind; ``other`` sits in a
    sibling field of the same expression."""

    derive = node("d", "derive", ["feb"], columns=[{
        "name": "x", "declared_type": "number", "expr": {"kind": tag, "name": other}}])
    return continue_step(feb_bars() + [derive], "d")


def _wrong_params_op(tag: str, other: str) -> dict:
    """A derive node whose params name an unknown op; ``other`` sits in a
    sibling field of the same params."""

    derive = node("d", "derive", ["feb"])
    derive["params"] = {"op": tag, "columns": other}
    return continue_step(feb_bars() + [derive], "d")


@pytest.mark.parametrize("build", [_wrong_expression_kind, _wrong_params_op])
def test_a_wrong_tag_is_the_one_reply_value_a_message_quotes(build) -> None:
    # pydantic's copy of the input is dropped, but its own message for an
    # unknown discriminator names that tag (F-002, F-010). This pins exactly
    # that: the tag, and nothing else of the reply.
    pack = require_pack()
    case = operator_case(pack)
    messages = []
    for tag, other in (("tag-one-4b1e", SENTINEL), ("tag-two-9c2d", SENTINEL + "-b")):
        result = validate_step(build(tag, other), case, pack.context, step_index=1)
        assert not result.valid and result.layer == "contract"
        (entry,) = result.contract_errors
        assert set(entry) == {"loc", "type", "msg"}
        assert entry["type"] == "union_tag_invalid"
        assert f"'{tag}'" in entry["msg"]
        assert SENTINEL not in json.dumps(result.contract_errors)
        assert SENTINEL not in result.issues[0].message
        messages.append(entry["msg"].replace(tag, "<tag>"))
    # Apart from the tag the message does not depend on the reply.
    assert messages[0] == messages[1]


def test_the_position_is_the_dotted_pydantic_loc() -> None:
    pack = require_pack()
    case = pack.cases["dev-v02-f3-income-news-lite"]
    aggregate = node("agg", "aggregate", ["feb"], group_by=[], measures=[{
        "name": "latest", "func": "max", "column": "timestamp",
        "declared_type": "timestamp",
        "order_by": [{"column": "timestamp", "direction": "desc"}],
    }])
    result = validate_step(continue_step(feb_bars() + [aggregate], "agg"), case,
                           pack.context, step_index=1)
    assert result.contract_errors == [{
        "loc": "nodes.2.params.aggregate.measures.0", "type": "value_error",
        "msg": "Value error, only first/last may carry order_by"}]
    assert result.contract_error_count == 1
    # The existing issue and its message are unchanged.
    assert [(i.code, i.path, i.message) for i in result.issues] == [
        ("SCHEMA_INVALID", "$",
         "step failed contract validation: 1 errors; types: value_error")]


def test_the_schema_invalid_message_is_unchanged() -> None:
    pack = require_pack()
    case = operator_case(pack)
    step = continue_step(feb_bars(), "feb")
    step["private_scope"] = "public"
    step["surprise"] = 1
    result = validate_step(step, case, pack.context, step_index=1)
    assert result.issue_codes() == ["SCHEMA_INVALID"]
    assert result.issues[0].path == "$"
    assert result.issues[0].message == (
        "step failed contract validation: 2 errors; types: extra_forbidden, literal_error")
    shape = validate_step({"disposition": "generate", "continuation": "continue",
                           "nodes": "x"}, case, pack.context, step_index=1)
    assert shape.issues[0].message == \
        "step failed contract validation: 1 errors; types: list_type"
    assert shape.contract_errors == [
        {"loc": "nodes", "type": "list_type", "msg": "Input should be a valid list"}]


def test_the_count_is_exact_for_many_errors() -> None:
    pack = require_pack()
    case = operator_case(pack)
    nodes = [{**node(f"n{i}", "scan", [], table=OHLC), "x1": 1, "x2": 2, "x3": 3}
             for i in range(30)]
    result = validate_step(continue_step(nodes, "n0"), case, pack.context, step_index=1)
    assert result.contract_error_count == 90
    assert result.issues[0].message == \
        "step failed contract validation: 90 errors; types: extra_forbidden"


def test_every_contract_error_is_carried_also_beyond_64() -> None:
    # The spec puts every error's position, type and message in the new field.
    pack = require_pack()
    case = operator_case(pack)
    nodes = [{**node(f"n{i}", "scan", [], table=OHLC), "x1": 1, "x2": 2, "x3": 3}
             for i in range(30)]
    step = continue_step(nodes, "n0")
    result = validate_step(step, case, pack.context, step_index=1)
    assert result.contract_errors == _pydantic_errors(step)
    assert len(result.contract_errors) == 90


def test_a_valid_step_and_a_graph_failure_carry_no_contract_error() -> None:
    pack = require_pack()
    case = operator_case(pack)
    valid = validate_step(continue_step(feb_bars(), "feb"), case, pack.context, step_index=1)
    assert valid.valid and valid.contract_errors == [] and valid.contract_error_count == 0
    literal = continue_step(feb_bars(), "feb")
    literal["nodes"][1]["params"]["predicates"][0]["value"] = "MSFT"
    graph = validate_step(literal, case, pack.context, step_index=1)
    assert graph.layer == "validation" and graph.issue_codes() == ["LITERAL_DOMAIN_UNKNOWN"]
    assert graph.contract_errors == [] and graph.contract_error_count == 0
    # A contract failure found after pydantic accepted the shape has none either.
    decision = validate_step({"disposition": "clarify"}, case, pack.context, step_index=1)
    assert decision.layer == "contract" and decision.issue_codes() == ["REASON_MISSING"]
    assert decision.contract_errors == [] and decision.contract_error_count == 0
    clarify = validate_step({"disposition": "clarify", "reason": "which?"}, case,
                            pack.context, step_index=1)
    assert clarify.valid and clarify.contract_errors == []
