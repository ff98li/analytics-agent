"""Adapter trajectory logic (release chain1); the HTTP layer and the model
transport are covered by deploy/soc/stack/chain-offline-check.py and
chain-transport-check.py."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from analytics_agent.chain.adapter import (
    MAX_PROMPT_BYTES,
    Engine,
    ScriptedReplies,
    Trajectory,
    available_nodes,
    build_trajectories,
    last_observation,
)

from chain_support import continue_step, feb_bars, node, require_pack, scripted_steps

OBSERVATION_1 = ('rows=1\nfirst_open: n=1 sum=232.8 min=232.8 max=232.8 avg=232.8\n'
                 'preview=[{"symbol": "AAPL", "first_open": 232.79}]')


def request(nodes: list[str], observation: str | None = None,
            prior: list[str] | None = None) -> dict:
    """A planner request in the shape Lumilake v0.1.10 sends to driver.api."""

    system = ["You are the planner for a dynamic analysis workflow.", "", "GOAL: g"]
    if prior:
        system += ["", "PRIOR OBSERVATIONS:"]
        for index, text in enumerate(prior):
            system += [f"--- observation {index} ---", text]
    system += ["", "AVAILABLE NODES (existing, immutable, reference by id):",
               ", ".join(["Symbols", *nodes]), "Symbols is the run's input node."]
    user = ("Emit the first subgraph that starts to advance the goal." if observation is None
            else "Here is the observation from the last round. Based on it, emit the next "
                 "subgraph, or STOP.\n\n" + observation)
    return {"model": "chain-adapter", "max_tokens": 8192, "temperature": 0.7,
            "messages": [{"role": "system", "content": "\n".join(system)},
                         {"role": "user", "content": user}]}


class Counting(ScriptedReplies):
    def __init__(self, steps):
        super().__init__(steps)
        self.calls = 0

    def reply(self, step_index, messages, seed):
        self.calls += 1
        return super().reply(step_index, messages, seed)


def engine_for(tmp_path: Path, steps: list) -> tuple[Engine, Counting]:
    pack = require_pack()
    source = Counting(steps)
    trajectory = Trajectory("t1", pack.cases["chain-scripted-aapl-feb"], 3, "scripted", source)
    return Engine(pack, {"t1": trajectory}, tmp_path), source


def ask(engine: Engine, body: dict) -> dict:
    return json.loads(engine.handle("t1", body, json.dumps(body).encode("utf-8")))


def records(tmp_path: Path) -> list[dict]:
    return [json.loads(path.read_text("utf-8"))
            for path in sorted((tmp_path / "t1").glob("call-*.json"))]


def test_parsing_of_the_planner_request() -> None:
    body = request(["a", "b"], "rows=2\npreview=[]", prior=["rows=1"])
    assert available_nodes(body) == ["Symbols", "a", "b"]
    assert last_observation(body) == "rows=2\npreview=[]"
    assert last_observation(request([])) is None
    assert available_nodes({"messages": []}) is None


def test_scripted_trajectory_reaches_final(tmp_path: Path) -> None:
    engine, source = engine_for(tmp_path, scripted_steps())
    first = ask(engine, request([]))
    assert first["next"] == "subgraph" and [op["id"] for op in first["ops"]] == ["s1_feb_ohlc"]
    second = ask(engine, request(["s1_feb_ohlc"], OBSERVATION_1))
    assert [op["id"] for op in second["ops"]] == ["s2_r1", "s2_r2"]
    third = ask(engine, request(["s1_feb_ohlc", "s2_r1", "s2_r2"], "rows=4\npreview=[]",
                                prior=[OBSERVATION_1]))
    assert third == {"next": "STOP"}
    assert source.calls == 2  # the call after the final step asks no reply source
    for op in first["ops"] + second["ops"]:
        assert op["op"] == "DataRetrievalOp" and op["inputs"] == []
        assert set(op["data_spec"]) == {"type", "mode", "output_format", "template"}
        assert (op["data_spec"]["type"], op["data_spec"]["mode"],
                op["data_spec"]["output_format"]) == ("lumid", "sql", "jsonl")
        assert op["data_spec"]["template"].startswith("WITH c1 AS (")
    calls = records(tmp_path)
    assert [c["call"] for c in calls] == [1, 2, 3]
    assert [c["state"] for c in calls] == ["answered"] * 3
    assert calls[0]["step"]["kind"] == "continue" and calls[1]["step"]["kind"] == "final"
    assert calls[1]["step"]["execution"] == {
        "roots": ["joined", "top3"], "not_run": ["note"], "downstream_of_text_node": []}
    assert calls[2]["step"] is None and calls[2]["adapter_stop_reason"] == "final"
    step_2_prompt = calls[1]["step"]["prompt"][1]["content"]
    assert repr(OBSERVATION_1) in step_2_prompt and "chain.s1_feb_ohlc" in step_2_prompt
    # The chain state shows how to read the step-1 relation, not the node that made it.
    assert ("'read_with': {'node_id': '<new id>', 'op': 'scan', 'inputs': [], "
            "'params': {'op': 'scan', 'table': 'chain.s1_feb_ohlc'}}") in step_2_prompt
    assert calls[0]["step"]["candidate"]["materialize"] == [{"name": "feb_ohlc", "from": "ret"}]
    assert "from_node" not in step_2_prompt and "'ret'" not in step_2_prompt
    assert calls[0]["step"]["compiled"][0]["sql"].replace("{", "{{").replace("}", "}}") == \
        first["ops"][0]["data_spec"]["template"]
    summary = json.loads((tmp_path / "t1" / "trajectory.json").read_text("utf-8"))
    assert summary["adapter_stop_reason"] == "final" and summary["planner_calls"] == 3
    assert summary["prompt_version"] == "dynamic-chain-planner/v2"
    assert summary["seed"] == 3 and len(summary["steps"]) == 2
    assert summary["steps"][0]["observed_rows"] == 1


def test_a_repeated_request_is_answered_from_the_record(tmp_path: Path) -> None:
    engine, source = engine_for(tmp_path, scripted_steps())
    body = request([])
    assert ask(engine, body) == ask(engine, copy.deepcopy(body))
    assert source.calls == 1 and len(records(tmp_path)) == 1


def test_refusals_answer_stop_and_stay_stopped(tmp_path: Path) -> None:
    first, _second = scripted_steps()

    def stopped(steps: list, sub: str) -> dict:
        engine, source = engine_for(tmp_path / sub, steps)
        assert ask(engine, request([])) == {"next": "STOP"}
        assert ask(engine, request([], "rows=1")) == {"next": "STOP"}
        assert source.calls <= 1
        return json.loads((tmp_path / sub / "t1" / "trajectory.json").read_text("utf-8"))

    invalid = copy.deepcopy(first)
    invalid["nodes"][1]["params"]["predicates"][0]["value"] = "MSFT"
    summary = stopped([invalid], "invalid")
    assert summary["adapter_stop_reason"] == "step_invalid"
    assert summary["steps"][0]["issue_codes"][0] == "LITERAL_DOMAIN_UNKNOWN"

    contract = copy.deepcopy(first)
    contract["outputs"] = [{"name": "snapshot", "from": "ret", "field": "symbol",
                            "nullable": False}]
    assert stopped([contract], "contract")["adapter_stop_reason"] == "step_parse_failure"
    assert stopped([{"disposition": "clarify", "reason": "?"}], "clarify")[
        "adapter_stop_reason"] == "model_clarify"
    assert stopped([{"disposition": "reject", "reason": "no"}], "reject")[
        "adapter_stop_reason"] == "model_reject"
    assert stopped([], "exhausted")["adapter_stop_reason"] == "generation_failure"
    assert stopped(["not an object"], "text")["adapter_stop_reason"] == "step_parse_failure"

    long_name = continue_step(feb_bars() + [node(
        "p", "project", ["feb"], columns=["symbol"], rename={"symbol": "s" * 64})], "p")
    summary = stopped([long_name], "refused")
    assert summary["adapter_stop_reason"] == "compile_refused"
    assert summary["adapter_stop_detail"] == "IDENTIFIER_UNSUPPORTED"


def test_row_cap_and_protocol_mismatch(tmp_path: Path) -> None:
    engine, source = engine_for(tmp_path / "cap", scripted_steps())
    ask(engine, request([]))
    assert ask(engine, request(["s1_feb_ohlc"], "rows=1001\npreview=[]")) == {"next": "STOP"}
    assert source.calls == 1
    summary = json.loads((tmp_path / "cap" / "t1" / "trajectory.json").read_text("utf-8"))
    assert summary["adapter_stop_reason"] == "row_cap_exceeded"

    engine, source = engine_for(tmp_path / "nodes", scripted_steps())
    ask(engine, request([]))
    assert ask(engine, request(["something_else"], OBSERVATION_1)) == {"next": "STOP"}
    summary = json.loads((tmp_path / "nodes" / "t1" / "trajectory.json").read_text("utf-8"))
    assert summary["adapter_stop_reason"] == "protocol_mismatch" and source.calls == 1

    engine, source = engine_for(tmp_path / "early", scripted_steps())
    assert ask(engine, request([], OBSERVATION_1)) == {"next": "STOP"}
    assert source.calls == 0


def test_an_interrupted_reply_leaves_the_call_on_disk(tmp_path: Path) -> None:
    pack = require_pack()

    class Interrupted:
        def reply(self, step_index, messages, seed):
            raise SystemExit(0)  # what SIGTERM does during a model call

    trajectory = Trajectory("t1", pack.cases["chain-scripted-aapl-feb"], 0, "model",
                            Interrupted())
    engine = Engine(pack, {"t1": trajectory}, tmp_path)
    with pytest.raises(SystemExit):
        ask(engine, request([]))
    (call,) = records(tmp_path)
    assert call["state"] == "reply_requested" and "reply" not in call
    assert call["step"]["step_index"] == 1 and call["step"]["prompt"][0]["role"] == "system"
    assert "model" not in call["step"]
    summary = json.loads((tmp_path / "t1" / "trajectory.json").read_text("utf-8"))
    assert summary["planner_calls"] == 1 and summary["adapter_stop_reason"] is None


def test_an_over_long_prompt_is_refused_before_any_reply(tmp_path: Path) -> None:
    engine, source = engine_for(tmp_path, scripted_steps())
    ask(engine, request([]))
    huge = "rows=1\n" + "".join(f"c{i}: n=1 sum=1 min=1 max=1 avg=1\n" for i in range(400))
    assert len(huge) > 12 * 1024
    assert ask(engine, request(["s1_feb_ohlc"], huge)) == {"next": "STOP"}
    assert source.calls == 1
    summary = json.loads((tmp_path / "t1" / "trajectory.json").read_text("utf-8"))
    assert summary["adapter_stop_reason"] == "prompt_budget_exceeded"
    assert records(tmp_path)[1]["step"]["prompt_bytes"] > MAX_PROMPT_BYTES


def test_the_last_step_must_be_final(tmp_path: Path) -> None:
    first, _second = scripted_steps()
    again = continue_step([node("m", "scan", [], table="chain.s1_feb_ohlc")], "m", "copy")
    third = continue_step([node("m", "scan", [], table="chain.s2_copy")], "m", "more")
    engine, source = engine_for(tmp_path, [first, again, third])
    assert [op["id"] for op in ask(engine, request([]))["ops"]] == ["s1_feb_ohlc"]
    second = ask(engine, request(["s1_feb_ohlc"], OBSERVATION_1))
    assert [op["id"] for op in second["ops"]] == ["s2_copy"]
    # The second relation is recomputed from the first one's plan.
    assert '"demo"."fact_ohlc_10m"' in second["ops"][0]["data_spec"]["template"]
    assert ask(engine, request(["s1_feb_ohlc", "s2_copy"], OBSERVATION_1)) == {"next": "STOP"}
    summary = json.loads((tmp_path / "t1" / "trajectory.json").read_text("utf-8"))
    assert summary["adapter_stop_reason"] == "step_invalid"
    assert summary["steps"][2]["issue_codes"] == ["STEP_BUDGET_EXCEEDED"]
    assert source.calls == 3


def test_trajectory_specs_are_checked(tmp_path: Path) -> None:
    pack = require_pack()
    replies = tmp_path / "replies.json"
    replies.write_text(json.dumps({"steps": scripted_steps()}), "utf-8")
    good = {"id": "a-1", "case_id": "chain-scripted-aapl-feb", "seed": 0,
            "mode": "scripted", "replies": "replies.json"}
    assert list(build_trajectories(pack, [good], tmp_path, None)) == ["a-1"]
    for change in ({"id": "Bad Id"}, {"case_id": "nope"}, {"mode": "other"},
                   {"mode": "model"}, {"seed": "0"}):
        with pytest.raises(SystemExit):
            build_trajectories(pack, [{**good, **change}], tmp_path, None)
    with pytest.raises(SystemExit):
        build_trajectories(pack, [good, good], tmp_path, None)
