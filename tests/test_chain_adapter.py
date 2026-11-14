"""Adapter trajectory logic (release chain1); the HTTP layer and the model
transport are covered by deploy/soc/stack/chain-offline-check.py and
chain-transport-check.py."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from analytics_agent.chain import adapter as adapter_module
from analytics_agent.chain.adapter import (
    MAX_PROMPT_BYTES,
    Engine,
    ModelReply,
    ScriptedReplies,
    Trajectory,
    available_nodes,
    build_parser,
    build_trajectories,
    last_observation,
)
from analytics_agent.chain.adapter import main as adapter_main

from chain_support import REPO, continue_step, feb_bars, node, require_pack, scripted_steps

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


# -- release chain8: the final step's text node ------------------------------

CHAIN8_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "chain8-adapter"
GOLDEN = CHAIN8_FIXTURES / "off-golden"
F1 = "f1-news-lite-s0"
TEXT_MODEL = "cp5105-qwen3-8b"
PASS_B = "http://127.0.0.1:19180/r/pass-b"
REPLY_FIELDS = ("mode", "ok", "error_code", "phase", "latency_ms", "prompt_tokens",
                "completion_tokens", "finish_reason", "raw_text")
ROOT_KEYS = ("execution", "compiled", "op_ids")


class RecordedReplies:
    """Serves chain7's recorded attempts of each step in order."""

    def __init__(self, calls):
        self._attempts = {c["step"]["step_index"]: c["step"]["attempts"]
                          for c in calls if c.get("step")}
        self._served = {}

    def reply(self, step_index, messages, seed):
        position = self._served.get(step_index, 0)
        self._served[step_index] = position + 1
        attempt = self._attempts[step_index][position]
        reply = ModelReply(**{k: (attempt.get("model") or {}).get(k) for k in REPLY_FIELDS})
        if reply.ok and "candidate" in attempt:
            reply.content = json.loads(json.dumps(attempt["candidate"]))
        return reply


def f1_calls() -> list[dict]:
    return [json.loads((CHAIN8_FIXTURES / f"{F1}-call-00{n}.json").read_text("utf-8"))
            for n in range(1, 5)]


def replay_f1(directory: Path, **text) -> list[str]:
    """chain7's f1-news-lite-s0 fed call by call to an Engine as the model pass
    builds it (settings from its trajectory.json); returns the reply texts."""

    pack = require_pack()
    calls = f1_calls()
    golden = json.loads((GOLDEN / "trajectory.json").read_text("utf-8"))
    trajectory = Trajectory(F1, pack.cases[golden["case_id"]], golden["seed"], "model",
                            RecordedReplies(calls))
    engine = Engine(pack, {F1: trajectory}, directory, step_budget=golden["step_budget"],
                    clock=lambda _: "-", max_rewrites=golden["max_rewrites"],
                    rewrite_start_limit=golden["rewrite_start_limit_seconds"],
                    rewrite_seed=golden["rewrite_seed"], monotonic=lambda: 0.0, **text)
    return [engine.handle(F1, c["request"], json.dumps(c["request"]).encode("utf-8"))
            for c in calls]


def golden_replies() -> list[str]:
    return json.loads((GOLDEN / "replies.json").read_text("utf-8"))


def test_mode_off_is_byte_identical_to_1f16927(tmp_path: Path) -> None:
    for sub, text in (("default", {}), ("off", {"text_mode": "off"})):
        assert replay_f1(tmp_path / sub, **text) == golden_replies()
        written = sorted(p.name for p in (tmp_path / sub / F1).iterdir())
        assert written == ["call-001.json", "call-002.json", "call-003.json", "call-004.json",
                           "trajectory.json"]
        for name in written:
            assert (tmp_path / sub / F1 / name).read_bytes() == (GOLDEN / name).read_bytes(), name


def expected_text(name: str) -> str:
    """The contract's plan with op 0 as the adapter serializes it (key order
    id, op, inputs, data_spec, as in 1f16927); the contract's text holds op 0
    as chain7's record stores it, with sorted keys."""

    contract = json.loads((CHAIN8_FIXTURES / name).read_text("utf-8"))
    root = json.loads(golden_replies()[2])["ops"][0]
    assert root == contract["ops"][0]
    return json.dumps({**contract, "ops": [root, *contract["ops"][1:]]}, ensure_ascii=False)


@pytest.mark.parametrize("mode, extra, plan_file", [
    ("view", {"text_model": TEXT_MODEL}, "plan-pass-a.json"),
    ("engine", {"text_model": TEXT_MODEL, "text_url_base": PASS_B}, "plan-pass-b.json"),
])
def test_view_and_engine_add_the_text_node_and_nothing_else(
        tmp_path: Path, mode: str, extra: dict, plan_file: str) -> None:
    replies = replay_f1(tmp_path, text_mode=mode, **extra)
    golden = golden_replies()
    contract_text = (CHAIN8_FIXTURES / plan_file).read_text("utf-8")
    assert json.loads(replies[2]) == json.loads(contract_text)
    assert replies[2] == expected_text(plan_file)
    assert list(json.loads(replies[2])) == (["next", "ops", "export"] if mode == "engine"
                                            else ["next", "ops"])
    # The other answers, the post-final STOP included, are chain7's.
    assert replies[:2] + replies[3:] == golden[:2] + golden[3:]
    assert replies[3] == json.dumps({"next": "STOP"})
    assert (tmp_path / F1 / "trajectory.json").read_bytes() == \
        (GOLDEN / "trajectory.json").read_bytes()
    for n in range(1, 5):
        name = f"call-00{n}.json"
        new = json.loads((tmp_path / F1 / name).read_text("utf-8"))
        old = json.loads((GOLDEN / name).read_text("utf-8"))
        if new["step"] is not None:
            for key in ROOT_KEYS:  # what the reference check reads
                assert json.dumps(new["step"][key], sort_keys=True) == \
                    json.dumps(old["step"][key], sort_keys=True), (name, key)
        text_node = (new["step"] or {}).pop("text_node", None)
        assert (text_node is not None) == (n == 3), name
        new.pop("reply"), old.pop("reply")
        assert new == old, name
    record = json.loads((tmp_path / F1 / "call-003.json").read_text("utf-8"))["step"]
    assert record["text_node"]["status"] == "emitted" and record["text_node"]["mode"] == mode
    assert record["op_ids"] == ["s3_r1"]
    final = json.loads((tmp_path / F1 / "call-004.json").read_text("utf-8"))
    assert final["adapter_stop_reason"] == "final" and final["step"] is None


def test_a_fault_in_the_text_node_gives_chain7s_plan(tmp_path: Path, monkeypatch) -> None:
    def broken(*args, **kwargs):
        raise RuntimeError("provoked")

    monkeypatch.setattr(adapter_module, "plan_text_node", broken)
    replies = replay_f1(tmp_path, text_mode="engine", text_model=TEXT_MODEL,
                        text_url_base=PASS_B)
    assert replies == golden_replies()
    record = json.loads((tmp_path / F1 / "call-003.json").read_text("utf-8"))["step"]
    assert record["text_node"] == {
        "version": "chain8-text-node/v1", "mode": "engine", "status": "not_executed",
        "reason": "TEXT_INTERNAL_ERROR", "detail": "RuntimeError", "emitted_op_ids": []}


def test_text_seed_is_the_trajectory_seed_after_a_rewrite(tmp_path: Path) -> None:
    """A one-step scripted final (chain-finals) whose first reply is refused and
    rewritten with --rewrite-seed: the text request keeps the trajectory's seed."""

    pack = require_pack()
    final = json.loads((REPO / "deploy" / "soc" / "stack" / "chain-finals" /
                        "f1-news-lite.json").read_text("utf-8"))["steps"][0]
    wrong = copy.deepcopy(final)
    wrong["nodes"][1]["params"]["predicates"][0]["value"] = "MSFT"

    class RefusedThenGood:
        def __init__(self):
            self.seeds = []

        def reply(self, step_index, messages, seed):
            self.seeds.append(seed)
            content = wrong if len(self.seeds) == 1 else final
            return ModelReply("scripted", True, content=copy.deepcopy(content),
                              raw_text=json.dumps(content, ensure_ascii=False))

    source = RefusedThenGood()
    trajectory = Trajectory("final-f1-news-lite", pack.cases["dev-v02-f1-news-lite"], 3,
                            "model", source)
    engine = Engine(pack, {"final-f1-news-lite": trajectory}, tmp_path, max_rewrites=2,
                    rewrite_seed=9, text_mode="engine", text_model=TEXT_MODEL,
                    text_url_base="http://127.0.0.1:19180/r/finals-b")
    body = request([])
    plan = json.loads(engine.handle("final-f1-news-lite", body, json.dumps(body).encode()))
    assert source.seeds == [3, 9]
    assert [op["id"] for op in plan["ops"]] == ["s1_r1", "s1_v1", "s1_t1"]
    assert plan["export"] == ["s1_v1"]
    assert plan["ops"][2]["config"]["seed"] == 3
    assert plan["ops"][2]["config"]["api"]["url"] == (
        "http://127.0.0.1:19180/r/finals-b/final-f1-news-lite/engine/v1/chat/completions")
    nodes = ["Symbols", "s1_r1", "s1_v1", "s1_t1"]
    stop = request(nodes, "rows=5\npreview=[]")
    assert json.loads(engine.handle("final-f1-news-lite", stop, json.dumps(stop).encode())) == \
        {"next": "STOP"}
    assert trajectory.stop_reason == "final"


def test_engine_refuses_bad_text_settings(tmp_path: Path) -> None:
    pack = require_pack()
    for text in ({"text_mode": "other", "text_model": "m", "text_url_base": "u"},
                 {"text_mode": "view"},
                 {"text_mode": "engine", "text_url_base": PASS_B},
                 {"text_mode": "engine", "text_model": TEXT_MODEL}):
        with pytest.raises(ValueError):
            Engine(pack, {}, tmp_path, **text)
    Engine(pack, {}, tmp_path, text_mode="view", text_model=TEXT_MODEL)
    base = ["--pack-dir", "p", "--trajectories", "t", "--record-dir", "r",
            "--token-file", "k", "--port-file", "f"]
    for extra in (["--text-mode", "view"], ["--text-mode", "engine", "--text-model", "m"],
                  ["--text-mode", "engine", "--text-url-base", PASS_B],
                  ["--text-mode", "other", "--text-model", "m"]):
        with pytest.raises(SystemExit) as stopped:
            adapter_main(base + extra)
        assert stopped.value.code == 2
    args = build_parser().parse_args(base)
    assert (args.text_mode, args.text_model, args.text_url_base) == ("off", None, None)
