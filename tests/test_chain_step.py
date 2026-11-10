"""Step contract dynamic-chain-step/v1 and its validation (release chain1)."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from analytics_agent.chain.step import (
    STEP_BUDGET,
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
