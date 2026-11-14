"""The final step's text node (release chain8): guards, brace escaping, op
shapes, and the four scripted finals of deploy/soc/stack/chain-finals/.

The tests named ``test_pg_*`` run the statements on the demo PostgreSQL
(``CHAIN_TEST_PG_DSN``) and are skipped without it.
"""

from __future__ import annotations

import json
import types

import pytest

from analytics_agent.chain import textnode
from analytics_agent.chain.sqlcompile import (
    ChainRelation,
    CompileRefused,
    compile_prompt_view,
    compile_relation,
    execution_plan,
)
from analytics_agent.chain.step import step_context, validate_step
from analytics_agent.chain.textnode import (
    TEXT_IDENTIFIER_RE,
    TEXT_MAX_ROUND_OPS,
    TEXT_NODE_VERSION,
    escape_braces,
    plan_text_node,
)
from analytics_agent.dynamic.models import PlanNode

from chain_support import REPO, require_pack, run_sql

FIXTURES = REPO / "tests" / "fixtures" / "chain8-adapter"
FINALS = REPO / "deploy" / "soc" / "stack" / "chain-finals"
FINAL_CASES = {
    "f1-news-lite": ("dev-v02-f1-news-lite", 5),
    "f2-single-aapl": ("dev-v02-f2-single-aapl", 1),
    "f2-pair-aapl-nvda": ("dev-v02-f2-pair-aapl-nvda", 2),
    "f3-income-news-lite": ("dev-v02-f3-income-news-lite", 3),
}
MODEL = "cp5105-qwen3-8b"
URL_BASE = "http://127.0.0.1:19180/r/pass-b"
VIEW_KEYS = ["id", "op", "inputs", "data_spec"]


class SafeDict(dict):
    """A copy of the worker's mapping (FlowMesh graph_templates.py:320-322)."""

    def __missing__(self, key):  # type: ignore[override]
        return "{" + key + "}"


def fixture_step3():
    """chain7's f1-news-lite-s0 step 3, validated in the context its two
    earlier steps made, with the chain relations those steps left."""

    pack = require_pack()
    call = json.loads((FIXTURES / "f1-news-lite-s0-call-003.json").read_text("utf-8"))
    compiled = json.loads((FIXTURES / "chain7-compiled.json").read_text("utf-8"))
    (entry,) = [e for e in compiled["trajectories"] if e["trajectory_id"] == "f1-news-lite-s0"]
    case = pack.cases[entry["case_id"]]
    materialized, relations = [], {}
    for step in entry["steps"][:2]:
        result = validate_step(step["candidate"], case, step_context(pack.context, materialized),
                               step_index=step["step_index"])
        assert result.valid and result.kind == "continue"
        relation = result.materialized
        materialized.append(relation)
        relations[relation.table] = ChainRelation(
            relation.table, list(result.step.nodes), relation.from_node, result.schemas)
    result = validate_step(call["step"]["candidate"], case,
                           step_context(pack.context, materialized), step_index=3)
    assert result.valid and result.kind == "final"
    return pack, result, relations, call


def plan_for(result, relations, pack, *, mode, seed=0, step_index=3, used=(), roots=None,
             split=None, step=None, compile_view=None, trajectory_id="f1-news-lite-s0"):
    step = step or result.step
    split = split or execution_plan(step.nodes, step.outputs)
    if roots is None:
        roots = [(f"s{step_index}_r{n}", node_id)
                 for n, node_id in enumerate(split["roots"], start=1)]
    if compile_view is None:
        def compile_view(node_id):
            return compile_prompt_view(step.nodes, node_id, result.schemas, pack.binding,
                                       relations)
    return plan_text_node(step, split, roots, step_index=step_index, seed=seed,
                          used_op_ids=list(used), compile_view=compile_view, mode=mode,
                          model=MODEL, url_base=URL_BASE if mode == "engine" else None,
                          trajectory_id=trajectory_id)


def with_nodes(result, nodes):
    return types.SimpleNamespace(nodes=nodes, outputs=result.step.outputs)


def summarize_node(result):
    return [n for n in result.step.nodes if n.op == "summarize"][0]


def test_op_shapes_equal_the_contract_plans() -> None:
    pack, result, relations, call = fixture_step3()
    root_op = call["reply"]["ops"][0]
    for mode, name in (("view", "plan-pass-a.json"), ("engine", "plan-pass-b.json")):
        text = (FIXTURES / name).read_text("utf-8")
        expected = json.loads(text)
        plan = plan_for(result, relations, pack, mode=mode)
        assert plan.record["status"] == "emitted" and plan.record["reason"] is None
        # Op 0 is chain7's root as recorded; the text node adds the others.
        assert expected["ops"][0] == root_op
        assert plan.ops == expected["ops"][1:]
        for op in plan.ops:
            # Byte for byte: each added op appears in the contract's text as serialized here.
            assert json.dumps(op, ensure_ascii=False) in text
        assert plan.export == expected.get("export", [])
        assert list(plan.ops[0]) == VIEW_KEYS
    view = plan_for(result, relations, pack, mode="view")
    engine = plan_for(result, relations, pack, mode="engine")
    assert view.record["emitted_op_ids"] == ["s3_v1"] and view.record["url"] is None
    assert view.record["text_op_id"] == "s3_t1" and view.record["view_op_id"] == "s3_v1"
    assert engine.record["emitted_op_ids"] == ["s3_v1", "s3_t1"]
    assert engine.record["url"] == (
        "http://127.0.0.1:19180/r/pass-b/f1-news-lite-s0/engine/v1/chat/completions")
    assert engine.ops[1]["config"]["api"]["url"] == engine.record["url"]
    instruction = summarize_node(result).params.instruction
    for record in (view.record, engine.record):
        assert record["version"] == TEXT_NODE_VERSION
        assert record["instruction"] == instruction
        assert record["system_content"] == escape_braces(instruction)
        assert record["request"] == {
            "model": MODEL, "temperature": 0.7, "seed": 0, "max_tokens": 1024,
            "chat_template_kwargs": {"enable_thinking": False}}
        assert record["timeout_sec"] == 180.0
        assert (record["node_id"], record["op"], record["input_node"], record["input_op_id"]) \
            == ("n4", "summarize", "n3", "s3_r1")
        assert record["view_row_limit"] == 20 and record["view_cell_chars"] == 2000
        assert record["view_sql"].replace("{", "{{").replace("}", "}}") == \
            engine.ops[0]["data_spec"]["template"]
        assert record["outputs"] == [
            {"name": "summary", "from": "n4", "field": "summary", "nullable": False},
            {"name": "selection", "from": "n4", "field": "selection", "nullable": False}]
        assert record["output_fields"] == [{"name": "summary", "type": "text"},
                                           {"name": "selection", "type": "json"}]


def test_url_and_seed_follow_the_trajectory() -> None:
    pack, result, relations, _ = fixture_step3()
    plan = plan_for(result, relations, pack, mode="engine", seed=7, trajectory_id="abc-s7")
    config = plan.ops[1]["config"]
    assert config["seed"] == 7 and plan.record["request"]["seed"] == 7
    assert config["api"]["url"] == URL_BASE + "/abc-s7/engine/v1/chat/completions"
    assert list(config) == ["model", "temperature", "seed", "max_tokens",
                            "chat_template_kwargs", "api"]


def refused(plan, reason):
    assert plan.ops == [] and plan.export == []
    assert plan.record["status"] == "not_executed" and plan.record["reason"] == reason
    assert plan.record["emitted_op_ids"] == []
    assert plan.record["request"] is None and plan.record["view_sql"] is None
    return plan.record


def test_every_reason_code() -> None:
    pack, result, relations, _ = fixture_step3()
    nodes = list(result.step.nodes)
    summary = summarize_node(result)

    def replaced(**changes):
        raw = summary.model_dump(mode="python", by_alias=True)
        raw.update(changes)
        return PlanNode.model_validate(raw)

    two = with_nodes(result, nodes + [replaced(node_id="n5")])
    record = refused(plan_for(result, relations, pack, mode="view", step=two), "TEXT_NODE_COUNT")
    assert record["node_id"] is None

    synth = replaced(op="synthesize", params={
        "op": "synthesize", "instruction": "x" * 10,
        "output_fields": [{"name": "summary", "type": "text"}]})
    record = refused(plan_for(result, relations, pack, mode="view",
                              step=with_nodes(result, nodes[:-1] + [synth])),
                     "TEXT_NOT_SUMMARIZE")
    assert record["node_id"] == "n4" and record["instruction"] is None

    two_inputs = types.SimpleNamespace(node_id="n4", op="summarize", inputs=["n3", "n2"],
                                       params=summary.params)
    record = refused(plan_for(result, relations, pack, mode="view",
                              step=with_nodes(result, nodes[:-1] + [two_inputs])),
                     "TEXT_INPUT_COUNT")
    assert record["input_node"] is None and record["instruction"] is not None

    not_root = {"roots": ["n2"], "not_run": ["n4"], "downstream_of_text_node": []}
    record = refused(plan_for(result, relations, pack, mode="view", split=not_root,
                              roots=[("s3_r1", "n2")]), "TEXT_INPUT_NOT_ROOT")
    assert record["input_node"] == "n3" and record["input_op_id"] is None

    for instruction in ("s3_v1", "  latest  ", "chain_view", "a.b-c"):
        assert TEXT_IDENTIFIER_RE.match(instruction.strip())
        params = summary.params.model_copy(update={"instruction": instruction})
        node = types.SimpleNamespace(node_id="n4", op="summarize", inputs=["n3"], params=params)
        record = refused(plan_for(result, relations, pack, mode="engine",
                                  step=with_nodes(result, nodes[:-1] + [node])),
                         "TEXT_INSTRUCTION_IDENTIFIER")
        assert record["input_op_id"] == "s3_r1" and record["system_content"] is None

    record = refused(plan_for(result, relations, pack, mode="view",
                              roots=[(f"s3_r{n}", "n3") for n in range(1, TEXT_MAX_ROUND_OPS)]),
                     "TEXT_NODE_BUDGET")
    assert record["view_op_id"] is None
    # 14 roots and two text ops make 16 ops: allowed.
    assert plan_for(result, relations, pack, mode="engine",
                    roots=[(f"s3_r{n}", "n3") for n in range(1, TEXT_MAX_ROUND_OPS - 1)]
                    ).record["status"] == "emitted"

    for used in (["s3_v1"], ["s1_x", "s3_t1"]):
        record = refused(plan_for(result, relations, pack, mode="engine", used=used),
                         "TEXT_ID_COLLISION")
        assert record["view_op_id"] == "s3_v1" and record["detail"] in ("s3_v1", "s3_t1")
    record = refused(plan_for(result, relations, pack, mode="view",
                              roots=[("s3_r1", "n3"), ("s3_v1", "n2")],
                              split={"roots": ["n3", "n2"], "not_run": ["n4"],
                                     "downstream_of_text_node": []}),
                     "TEXT_ID_COLLISION")

    def refuse_view(node_id):
        raise CompileRefused("IDENTIFIER_UNSUPPORTED", "x")

    record = refused(plan_for(result, relations, pack, mode="engine", compile_view=refuse_view),
                     "TEXT_VIEW_REFUSED")
    assert record["detail"] == "IDENTIFIER_UNSUPPORTED"

    def other_fault(node_id):
        raise RuntimeError("not a refusal")

    with pytest.raises(RuntimeError):  # becomes TEXT_INTERNAL_ERROR in the adapter
        plan_for(result, relations, pack, mode="view", compile_view=other_fault)


def test_brace_guard_fires_when_escaping_breaks(monkeypatch) -> None:
    pack, result, relations, _ = fixture_step3()
    nodes = list(result.step.nodes)
    params = summarize_node(result).params.model_copy(update={"instruction": "keep {{a}} as is"})
    node = types.SimpleNamespace(node_id="n4", op="summarize", inputs=["n3"], params=params)
    step = with_nodes(result, nodes[:-1] + [node])
    assert plan_for(result, relations, pack, mode="view", step=step).record["status"] == "emitted"
    monkeypatch.setattr(textnode, "escape_braces", lambda text: text)
    refused(plan_for(result, relations, pack, mode="view", step=step), "TEXT_BRACE_UNSAFE")


@pytest.mark.parametrize("text", [
    "{", "}", "{{double}}", "a lone } here", "{0}", '{"a": 1}', "{s3_v1}", "}{",
    'Answer as JSON: {"summary": "..."} and keep {s1_v1} and {x} literally; a lone } and {{double}}.',
])
def test_escaped_text_round_trips_through_the_worker_format(text) -> None:
    escaped = escape_braces(text)
    assert escaped.format_map(SafeDict()) == text
    assert escaped.format_map(SafeDict({"s3_v1": "VIEW", "x": "X", "0": "Z"})) == text


def load_final(short):
    raw = (FINALS / f"{short}.json").read_text("utf-8")
    assert raw.endswith("\n") and raw.count("\n") == 1
    steps = json.loads(raw)["steps"]
    assert len(steps) == 1
    return steps[0]


def compiled_final(short):
    pack = require_pack()
    case_id, _ = FINAL_CASES[short]
    case = pack.cases[case_id]
    step = load_final(short)
    result = validate_step(step, case, pack.context, step_index=1)
    assert result.valid and result.kind == "final", [(i.code, i.path) for i in result.issues]
    split = execution_plan(result.step.nodes, result.step.outputs)
    assert len(split["roots"]) == 1 and split["not_run"] == ["summary"]
    root = split["roots"][0]
    final = compile_relation(result.step.nodes, root, result.schemas, pack.binding, {})
    view = compile_prompt_view(result.step.nodes, root, result.schemas, pack.binding, {})
    return pack, case, step, result, split, final, view


def test_the_four_scripted_finals_validate_split_and_compile() -> None:
    assert sorted(p.name for p in FINALS.iterdir()) == sorted(f"{s}.json" for s in FINAL_CASES)
    for short in FINAL_CASES:
        pack, case, step, result, split, final, view = compiled_final(short)
        instruction = [n for n in step["nodes"] if n["op"] == "summarize"][0]["params"][
            "instruction"]
        assert instruction == case.request
        assert "{" not in instruction and "}" not in instruction
        plan = plan_for(result, {}, pack, mode="engine", step_index=1, seed=0,
                        trajectory_id=f"final-{short}")
        assert plan.record["status"] == "emitted", plan.record
        assert [op["id"] for op in plan.ops] == ["s1_v1", "s1_t1"]
        assert plan.ops[0]["data_spec"]["template"] == view.sql_template


def cut(value):
    if isinstance(value, str) and len(value) > 2000:
        return value[:2000] + f" [cut: {len(value)} characters in all, the first 2000 shown]"
    return value


def test_pg_scripted_finals_return_rows_and_their_views_are_the_first_rows() -> None:
    for short, (_, expected_rows) in FINAL_CASES.items():
        *_, final, view = compiled_final(short)
        rows = run_sql(final.sql)
        assert len(rows) == expected_rows, short
        assert run_sql(view.sql) == [{k: cut(v) for k, v in row.items()} for row in rows[:20]]
