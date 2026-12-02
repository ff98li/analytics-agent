"""Adapter trajectory logic (release chain1); the HTTP layer and the model
transport are covered by deploy/soc/stack/chain-offline-check.py and
chain-transport-check.py."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from analytics_agent.chain import adapter as adapter_module
from analytics_agent.inference.base import InferenceMessage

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


# -- release chain9: memory off and on ---------------------------------------------

import os  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402

from analytics_agent.chain.memory import MemoryChoice, build_store, open_and_choose  # noqa: E402

from chain_support import PACK_DIR  # noqa: E402

E4D48CC = "e4d48cc"
CHAIN9_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "chain9-memory"
CALL_KEYS = {"adapter_stop_detail", "adapter_stop_reason", "available_nodes", "call", "case_id",
             "observation", "received_at", "reply", "request", "request_sha256", "seed", "state",
             "step", "trajectory_id"}
EMITTED_STEP_KEYS = {"attempts", "candidate", "compiled", "execution", "issue_codes", "kind",
                     "model", "observed", "observed_rows", "op_ids", "outcome", "prompt",
                     "prompt_bytes", "prompt_sha256", "rewrite_stop", "step_index", "validation"}
ATTEMPT_KEYS = {"added_messages", "attempt", "candidate", "issue_codes", "kind", "model",
                "outcome", "prompt_bytes", "prompt_sha256", "report", "requested_at", "seed",
                "validation", "verdict"}
TRAJECTORY_KEYS = {"adapter_stop_detail", "adapter_stop_reason", "case_id", "compiler_version",
                   "max_rewrites", "mode", "planner_calls", "prompt_version", "repair_version",
                   "rewrite_seed", "rewrite_start_limit_seconds", "seed", "step_budget", "steps",
                   "trajectory_id"}
SUMMARY_STEP_KEYS = {"attempts", "issue_codes", "kind", "observed", "observed_rows", "op_ids",
                     "outcome", "rewrite_stop", "step_index"}
# Drives the scripted trajectory, and one whose first step is refused once and
# then rewritten, through an Engine of whichever tree is on PYTHONPATH.
DRIVER = r'''
import copy, json, sys
from pathlib import Path
sys.dont_write_bytecode = True
from analytics_agent.chain.adapter import Engine, ModelReply, Pack, ScriptedReplies, Trajectory

pack_dir, out = Path(sys.argv[1]), Path(sys.argv[2])
pack = Pack.load(pack_dir)
steps = json.loads((pack_dir / "scripted-replies.json").read_text("utf-8"))["steps"]
wrong = copy.deepcopy(steps[0])
wrong["nodes"][1]["params"]["predicates"][0]["value"] = "MSFT"

class Refused(ScriptedReplies):
    def __init__(self, steps):
        super().__init__(steps)
        self.first = True
    def reply(self, step_index, messages, seed):
        if self.first:
            self.first = False
            return ModelReply("scripted", True, content=copy.deepcopy(wrong),
                              raw_text=json.dumps(wrong))
        return super().reply(step_index, messages, seed)

case = pack.cases["chain-scripted-aapl-feb"]
trajectories = {"t1": Trajectory("t1", case, 3, "scripted", ScriptedReplies(steps)),
                "t2": Trajectory("t2", case, 0, "model", Refused(steps))}
engine = Engine(pack, trajectories, out, clock=lambda _: "-", monotonic=lambda: 0.0,
                max_rewrites=1, rewrite_seed=5)
obs = 'rows=1\nfirst_open: n=1\npreview=[{"symbol": "AAPL"}]'
def body(nodes, observation=None):
    system = "planner\n\nAVAILABLE NODES (existing, immutable, reference by id):\n" + \
        ", ".join(["Symbols", *nodes])
    user = ("Emit the first subgraph." if observation is None else
            "Here is the observation from the last round. Next.\n\n" + observation)
    return {"model": "m", "messages": [{"role": "system", "content": system},
                                        {"role": "user", "content": user}]}
for tid in ("t1", "t2"):
    for request in (body([]), body(["s1_feb_ohlc"], obs),
                    body(["s1_feb_ohlc", "s2_r1", "s2_r2"], "rows=4\npreview=[]")):
        engine.handle(tid, request, json.dumps(request).encode("utf-8"))
from analytics_agent.chain.adapter import build_parser
base = ["--pack-dir", "p", "--trajectories", "t", "--record-dir", "r", "--token-file", "k",
        "--port-file", "f", "--max-rewrites", "4", "--rewrite-seed", "67"]
print("PARSER " + json.dumps({k: (str(v) if v is not None and not isinstance(v, (int, float, str))
                                  else v) for k, v in vars(build_parser().parse_args(base)).items()},
                             sort_keys=True))
print("DRIVER_OK")
'''


def run_driver(src: Path, out: Path, work: Path) -> dict:
    """Runs DRIVER on the tree under src; returns the parsed defaults it printed."""

    driver = work / "chain9_driver.py"
    driver.write_text(DRIVER, "utf-8")
    env = {**os.environ, "PYTHONPATH": str(src), "PYTHONDONTWRITEBYTECODE": "1"}
    result = subprocess.run([sys.executable, str(driver), str(PACK_DIR), str(out)],
                            capture_output=True, text=True, env=env, cwd=str(work))
    assert result.returncode == 0 and "DRIVER_OK" in result.stdout, result.stderr[-2000:]
    (line,) = [l for l in result.stdout.splitlines() if l.startswith("PARSER ")]
    return json.loads(line[len("PARSER "):])


def old_src(tmp_path: Path) -> Path:
    """src/ of e4d48cc, unpacked from git into tmp_path."""

    target = tmp_path / "e4d48cc"
    target.mkdir()
    try:
        archive = subprocess.run(["git", "-C", str(REPO), "archive", E4D48CC, "src"],
                                 check=True, capture_output=True).stdout
        subprocess.run(["tar", "-x", "-C", str(target)], input=archive, check=True,
                       capture_output=True)
    except (OSError, subprocess.CalledProcessError):
        pytest.skip(f"git cannot archive {E4D48CC}")
    return target / "src"


def tree_json(directory: Path) -> dict[str, object]:
    return {str(p.relative_to(directory)): json.loads(p.read_text("utf-8"))
            for p in sorted(directory.rglob("*.json"))}


def test_memory_off_records_equal_e4d48cc(tmp_path: Path) -> None:
    require_pack()
    work = tmp_path / "work"
    work.mkdir()
    old_args = run_driver(old_src(tmp_path), tmp_path / "old", work)
    new_args = run_driver(REPO / "src", tmp_path / "new", work)
    # The command line without --memory parses to e4d48cc's values plus the two new ones.
    assert {k: v for k, v in new_args.items() if k not in ("memory", "memory_store")} == old_args
    assert (new_args["memory"], new_args["memory_store"]) == ("off", None)
    old, new = tree_json(tmp_path / "old"), tree_json(tmp_path / "new")
    assert sorted(old) == sorted(new) and len(old) == 8
    for name in old:  # the clock is fixed and no record holds a path: whole values
        assert new[name] == old[name], name
    for name in old:  # and the bytes, since both trees write with one serializer
        assert (tmp_path / "new" / name).read_bytes() == (tmp_path / "old" / name).read_bytes()


def run_scripted(engine: Engine) -> None:
    ask(engine, request([]))
    ask(engine, request(["s1_feb_ohlc"], OBSERVATION_1))
    ask(engine, request(["s1_feb_ohlc", "s2_r1", "s2_r2"], "rows=4\npreview=[]",
                        prior=[OBSERVATION_1]))


def test_memory_off_adds_no_record_key(tmp_path: Path) -> None:
    engine, _ = engine_for(tmp_path, scripted_steps())
    assert engine.memory_mode == "off"
    run_scripted(engine)
    calls = records(tmp_path)
    assert len(calls) == 3
    for call in calls:
        assert set(call) == CALL_KEYS
    for call in calls[:2]:
        assert set(call["step"]) == EMITTED_STEP_KEYS
        for attempt in call["step"]["attempts"]:
            assert set(attempt) == ATTEMPT_KEYS
    summary = json.loads((tmp_path / "t1" / "trajectory.json").read_text("utf-8"))
    assert set(summary) == TRAJECTORY_KEYS
    assert all(set(step) == SUMMARY_STEP_KEYS for step in summary["steps"])
    assert sorted(p.name for p in tmp_path.rglob("*")) == [
        "call-001.json", "call-002.json", "call-003.json", "t1", "trajectory.json"]


def fixture_pool(tmp_path: Path) -> Path:
    import hashlib

    data = CHAIN9_FIXTURES / "demonstrations.json"
    tmp_path.mkdir(parents=True, exist_ok=True)
    freeze = tmp_path / "FREEZE.txt"
    freeze.write_text(hashlib.sha256(data.read_bytes()).hexdigest() + "  demonstrations.json\n")
    store = tmp_path / "pool.sqlite"
    ok, _record, lines = build_store(data, freeze, PACK_DIR, store, 2)
    assert ok, lines
    return store


def on_engine(tmp_path: Path, steps: list, choices: dict, **settings) -> tuple[Engine, Counting]:
    pack = require_pack()
    source = Counting(steps)
    trajectory = Trajectory("t1", pack.cases["chain-scripted-aapl-feb"], 3, "scripted", source)
    return Engine(pack, {"t1": trajectory}, tmp_path, memory_mode="on",
                  memory_choices=choices, **settings), source


def chosen(tmp_path: Path) -> dict:
    pack = require_pack()
    start = open_and_choose(fixture_pool(tmp_path), context=pack.context, pack_cases=pack.cases,
                            pack_dir=PACK_DIR,
                            cases_by_trajectory={"t1": pack.cases["chain-scripted-aapl-feb"]})
    assert start.choices["t1"].status == "chosen"
    return dict(start.choices)


def strip_memory(value: dict) -> dict:
    value = copy.deepcopy(value)
    value.pop("memory", None)
    value.pop("received_at", None)
    for entry in value.get("steps") or []:
        entry.pop("memory", None)
    step = value.get("step")
    if isinstance(step, dict):
        for key in ("memory", "prompt", "prompt_sha256", "prompt_bytes"):
            step.pop(key, None)
        for attempt in step.get("attempts") or []:
            for key in ("memory_block_sha256", "prompt_sha256", "prompt_bytes",
                        "requested_at"):
                attempt.pop(key, None)
    return value


def block_lines(content: str) -> list[str]:
    return [line for line in content.split("\n") if line.startswith("worked_example: ")]


def test_memory_on_differs_only_in_prompt_and_memory(tmp_path: Path) -> None:
    import hashlib

    choices = chosen(tmp_path / "pool")
    off, _ = engine_for(tmp_path / "off", scripted_steps())
    on, _ = on_engine(tmp_path / "on", scripted_steps(), choices)
    run_scripted(off)
    run_scripted(on)
    names = sorted(p.name for p in (tmp_path / "off" / "t1").iterdir())
    assert names == sorted(p.name for p in (tmp_path / "on" / "t1").iterdir())
    for name in names:
        old = json.loads((tmp_path / "off" / "t1" / name).read_text("utf-8"))
        new = json.loads((tmp_path / "on" / "t1" / name).read_text("utf-8"))
        assert strip_memory(new) == strip_memory(old), name
    summary = json.loads((tmp_path / "on" / "t1" / "trajectory.json").read_text("utf-8"))
    assert summary["memory"] == choices["t1"].record()
    for n in (1, 2):
        new = json.loads((tmp_path / "on" / "t1" / f"call-00{n}.json").read_text("utf-8"))["step"]
        old = json.loads((tmp_path / "off" / "t1" / f"call-00{n}.json").read_text("utf-8"))["step"]
        assert new["prompt"][0] == old["prompt"][0]
        (line,) = block_lines(new["prompt"][1]["content"])
        block = line[len("worked_example: "):-1]
        lines = new["prompt"][1]["content"].split("\n")
        assert "\n".join(line_ for line_ in lines if line_ != line) == old["prompt"][1]["content"]
        memory = new["memory"]
        assert memory["status"] == "used" and memory["shown_step"] == min(n, 2)
        assert memory["block_sha256"] == hashlib.sha256(block.encode()).hexdigest()
        assert [a["memory_block_sha256"] for a in new["attempts"]] == [memory["block_sha256"]]
        assert summary["steps"][n - 1]["memory"] == {
            key: memory[key] for key in ("status", "shown_step", "block_sha256", "added_bytes")}
        assert new["prompt_bytes"] == old["prompt_bytes"] + memory["added_bytes"]
    assert not (tmp_path / "on" / "memory.json").exists()  # main() writes it, not the Engine


@pytest.mark.parametrize("choice", [MemoryChoice.missing("t1"),
                                    MemoryChoice.none("t1", "STORE_MISSING"),
                                    MemoryChoice.none("t1", "NO_MATCH")])
def test_memory_on_without_example_keeps_the_prompt(tmp_path: Path, choice) -> None:
    off, _ = engine_for(tmp_path / "off", scripted_steps())
    on, _ = on_engine(tmp_path / "on", scripted_steps(),
                      {} if choice.reason == "NOT_CHOSEN" else {"t1": choice})
    run_scripted(off)
    run_scripted(on)
    for n in (1, 2):
        new = json.loads((tmp_path / "on" / "t1" / f"call-00{n}.json").read_text("utf-8"))["step"]
        old = json.loads((tmp_path / "off" / "t1" / f"call-00{n}.json").read_text("utf-8"))["step"]
        assert new["prompt"] == old["prompt"] and new["prompt_sha256"] == old["prompt_sha256"]
        assert new["memory"]["status"] == "no_example"
        assert new["memory"]["reason"] == choice.reason
        assert new["attempts"][0]["memory_block_sha256"] is None


def test_memory_on_rewrite(tmp_path: Path) -> None:
    first, second = scripted_steps()
    wrong = copy.deepcopy(first)
    wrong["nodes"][1]["params"]["predicates"][0]["value"] = "MSFT"
    seen = []
    choices = chosen(tmp_path / "pool")
    pack = require_pack()

    class Stepper:
        """The refused reply, then the scripted ones, by attempt order."""

        def __init__(self):
            self.replies = [wrong, first, second]

        def reply(self, step_index, messages, seed):
            seen.append(list(messages))
            content = self.replies.pop(0)
            return ModelReply("scripted", True, content=copy.deepcopy(content),
                              raw_text=json.dumps(content))

    trajectory = Trajectory("t1", pack.cases["chain-scripted-aapl-feb"], 3, "model", Stepper())
    engine = Engine(pack, {"t1": trajectory}, tmp_path / "on", memory_mode="on",
                    memory_choices=choices, max_rewrites=1)
    first_answer = ask(engine, request([]))
    assert [op["id"] for op in first_answer["ops"]] == ["s1_feb_ohlc"]
    step = records(tmp_path / "on")[0]["step"]
    assert [a["verdict"] for a in step["attempts"]] == ["step_invalid", "accepted"]
    hashes = {a["memory_block_sha256"] for a in step["attempts"]}
    assert hashes == {step["memory"]["block_sha256"]} and None not in hashes
    assert len(seen) == 2 and len(seen[1]) == 4
    assert seen[1][1].content == seen[0][1].content == step["prompt"][1]["content"]
    assert len(block_lines(seen[1][1].content)) == 1


def test_engine_memory_arguments(tmp_path: Path) -> None:
    pack = require_pack()
    for bad in ({"memory_mode": "maybe"}, {"memory_mode": "off", "memory_choices": {}},
                {"memory_mode": "on"}):
        with pytest.raises(ValueError):
            Engine(pack, {}, tmp_path, **bad)
    assert Engine(pack, {}, tmp_path).memory_mode == "off"
    assert Engine(pack, {}, tmp_path, memory_mode="on", memory_choices={}).memory_mode == "on"
    base = ["--pack-dir", "p", "--trajectories", "t", "--record-dir", "r",
            "--token-file", "k", "--port-file", "f"]
    args = build_parser().parse_args(base)
    assert (args.memory, args.memory_store) == ("off", None)
    args = build_parser().parse_args(base + ["--memory", "on", "--memory-store", "/x/pool.sqlite"])
    assert (args.memory, args.memory_store) == ("on", Path("/x/pool.sqlite"))
    for extra in (["--memory", "on"], ["--memory-store", "x"], ["--memory", "maybe"],
                  ["--memory", "off", "--memory-store", "x"]):
        with pytest.raises(SystemExit) as stopped:
            adapter_main(base + extra)
        assert stopped.value.code == 2


def test_off_imports_no_store(tmp_path: Path) -> None:
    """Release chain9 (ruling I.2): importing the adapter and running an off
    Engine loads neither the memory module nor the store nor sqlite3."""

    code = r'''
import json, sys
sys.dont_write_bytecode = True
from pathlib import Path
from analytics_agent.chain.adapter import Engine, Pack, ScriptedReplies, Trajectory
pack_dir, out = Path(sys.argv[1]), Path(sys.argv[2])
pack = Pack.load(pack_dir)
steps = json.loads((pack_dir / "scripted-replies.json").read_text("utf-8"))["steps"]
engine = Engine(pack, {"t1": Trajectory("t1", pack.cases["chain-scripted-aapl-feb"], 0,
                                        "scripted", ScriptedReplies(steps))}, out)
body = {"messages": [{"role": "system", "content": "AVAILABLE NODES (existing, immutable, "
        "reference by id):\nSymbols"}, {"role": "user", "content": "Emit."}]}
answer = json.loads(engine.handle("t1", body, json.dumps(body).encode()))
assert answer["next"] == "subgraph", answer
print(json.dumps(sorted(name for name in ("analytics_agent.chain.memory",
      "analytics_agent.learning", "sqlite3", "_sqlite3") if name in sys.modules)))
'''
    require_pack()
    env = {**os.environ, "PYTHONPATH": str(REPO / "src"), "PYTHONDONTWRITEBYTECODE": "1"}
    result = subprocess.run([sys.executable, "-c", code, str(PACK_DIR), str(tmp_path / "r")],
                            capture_output=True, text=True, env=env, cwd=str(tmp_path))
    assert result.returncode == 0, result.stderr[-2000:]
    assert json.loads(result.stdout.strip().splitlines()[-1]) == []


def test_main_with_memory_on_reads_the_store_before_serving(tmp_path: Path, monkeypatch,
                                                              capsys) -> None:
    store = fixture_pool(tmp_path)
    before = store.read_bytes()
    replies = tmp_path / "replies.json"
    replies.write_text(json.dumps({"steps": scripted_steps()}), "utf-8")
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"trajectories": [
        {"id": "zz-1", "case_id": "chain-scripted-aapl-feb", "seed": 0, "mode": "scripted",
         "replies": "replies.json"},
        {"id": "zz-2", "case_id": "dev-v02-f1-news-lite", "seed": 0, "mode": "scripted",
         "replies": "replies.json"}]}), "utf-8")
    token = tmp_path / "token"
    token.write_text("t" * 40, "utf-8")
    record_dir = tmp_path / "adapter"

    class Started(Exception):
        pass

    def server(engine, token_text):
        # The store was read and closed, and memory.json written, before this.
        assert (record_dir / "memory.json").exists()
        assert engine.memory_mode == "on" and set(engine.memory_choices) == {"zz-1", "zz-2"}
        raise Started

    monkeypatch.setattr(adapter_module, "_Server", server)
    with pytest.raises(Started):
        adapter_main(["--pack-dir", str(PACK_DIR), "--trajectories", str(plan),
                      "--record-dir", str(record_dir), "--token-file", str(token),
                      "--port-file", str(tmp_path / "port"), "--memory", "on",
                      "--memory-store", str(store)])
    written = json.loads((record_dir / "memory.json").read_text("utf-8"))
    assert written["store_status"] == "read"
    assert written["store_sha256_before"] == written["store_sha256_after"]
    assert set(written["choices"]) == {"zz-1", "zz-2"}
    assert oct((record_dir / "memory.json").stat().st_mode & 0o777) == "0o600"
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("chain-adapter memory on: store read, 2 episodes in scope")
    assert out[1].startswith("chain-adapter memory: zz-1 example demo-v01-")
    assert out[2].startswith("chain-adapter memory: zz-2 example demo-v01-")
    assert store.read_bytes() == before

    monkeypatch.setattr(adapter_module, "_Server", server)
    missing = tmp_path / "absent.sqlite"
    record_dir = tmp_path / "adapter-missing"
    with pytest.raises(Started):
        adapter_main(["--pack-dir", str(PACK_DIR), "--trajectories", str(plan),
                      "--record-dir", str(record_dir), "--token-file", str(token),
                      "--port-file", str(tmp_path / "port"), "--memory", "on",
                      "--memory-store", str(missing)])
    written = json.loads((record_dir / "memory.json").read_text("utf-8"))
    assert written["store_status"] == "missing" and not missing.exists()
    assert {c["reason"] for c in written["choices"].values()} == {"STORE_MISSING"}


def test_memory_on_over_limit_keeps_the_prompt(tmp_path: Path) -> None:
    from dataclasses import replace

    choice = chosen(tmp_path / "pool")["t1"]
    demo = choice.demonstration
    padded = replace(choice, demonstration=replace(
        demo, request=demo.request + " Zorblex quintal mardow." * 120))
    off, _ = engine_for(tmp_path / "off", scripted_steps())
    on, _ = on_engine(tmp_path / "on", scripted_steps(), {"t1": padded})
    run_scripted(off)
    run_scripted(on)
    summary = json.loads((tmp_path / "on" / "t1" / "trajectory.json").read_text("utf-8"))
    for n in (1, 2):
        new = json.loads((tmp_path / "on" / "t1" / f"call-00{n}.json").read_text("utf-8"))["step"]
        old = json.loads((tmp_path / "off" / "t1" / f"call-00{n}.json").read_text("utf-8"))["step"]
        assert new["prompt"] == old["prompt"] and new["prompt_sha256"] == old["prompt_sha256"]
        assert (new["memory"]["status"], new["memory"]["reason"]) == ("over_limit", "OVER_LIMIT")
        assert new["memory"]["added_bytes"] > 3000 and new["memory"]["block_sha256"] is None
        assert [a["memory_block_sha256"] for a in new["attempts"]] == [None]
        assert summary["steps"][n - 1]["memory"]["status"] == "over_limit"
    assert summary["memory"]["status"] == "chosen"


# -- release chain9, line L: the ranking process's options ---------------------------

RANKER_FLAGS = ["--memory-ranker", "fake", "--memory-ranker-python", "/usr/bin/python3",
                "--memory-ranker-script", "/x/rank.py", "--memory-ranker-workdir", "/x/work"]


def test_the_ranker_options_leave_the_parser_namespace_unchanged(tmp_path: Path) -> None:
    require_pack()
    base = ["--pack-dir", "p", "--trajectories", "t", "--record-dir", "r",
            "--token-file", "k", "--port-file", "f"]
    for argv in (base, base + ["--memory", "on", "--memory-store", "/x/pool.sqlite"]):
        args = build_parser().parse_args(argv)
        assert [key for key in vars(args) if key.startswith("memory_ranker")] == []
    args = build_parser().parse_args(
        base + ["--memory", "on", "--memory-store", "/x/pool.sqlite"] + RANKER_FLAGS
        + ["--memory-ranker-option", "mode=ok", "--memory-ranker-option", "scores=a:1"])
    assert (args.memory_ranker, args.memory_ranker_python) == ("fake", "/usr/bin/python3")
    assert (args.memory_ranker_script, args.memory_ranker_workdir) == ("/x/rank.py", "/x/work")
    assert args.memory_ranker_option == ["mode=ok", "scores=a:1"]


def test_the_ranker_options_are_all_or_none_and_need_memory_on(tmp_path: Path) -> None:
    require_pack()
    base = ["--pack-dir", "p", "--trajectories", "t", "--record-dir", "r",
            "--token-file", "k", "--port-file", "f"]
    memory_on = base + ["--memory", "on", "--memory-store", "/x/pool.sqlite"]
    wrong = [
        base + ["--memory-ranker", "fake"],
        base + ["--memory-ranker-python", "/usr/bin/python3"],
        memory_on + RANKER_FLAGS[:2],
        memory_on + RANKER_FLAGS[2:4],
        base + RANKER_FLAGS,
        memory_on + ["--memory-ranker-option", "mode=ok"],
        memory_on + RANKER_FLAGS + ["--memory-ranker-option", "nonsense"],
        memory_on + RANKER_FLAGS + ["--memory-ranker-option", "=value"],
        memory_on + RANKER_FLAGS + ["--memory-ranker-option", "mode=ok",
                                    "--memory-ranker-option", "mode=again"],
        memory_on + ["--memory-ranker", "Fake"] + RANKER_FLAGS[2:],
    ]
    for argv in wrong:
        with pytest.raises(SystemExit) as stopped:
            adapter_main(argv)
        assert stopped.value.code == 2


def test_main_with_a_ranker_reads_the_choices_through_it(tmp_path: Path, monkeypatch,
                                                         capsys) -> None:
    store = fixture_pool(tmp_path)
    replies = tmp_path / "replies.json"
    replies.write_text(json.dumps({"steps": scripted_steps()}), "utf-8")
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"trajectories": [
        {"id": "zz-1", "case_id": "chain-scripted-aapl-feb", "seed": 0, "mode": "scripted",
         "replies": "replies.json"}]}), "utf-8")
    token = tmp_path / "token"
    token.write_text("t" * 40, "utf-8")
    record_dir = tmp_path / "adapter"
    fake = CHAIN9_FIXTURES / "fake-ranker.py"

    class Started(Exception):
        pass

    def server(engine, token_text):
        chosen = engine.memory_choices["zz-1"]
        assert chosen.demonstration.demo_id == "demo-v01-zzb-pair-bars"
        assert (chosen.matched, chosen.union) == (None, None)
        raise Started

    monkeypatch.setattr(adapter_module, "_Server", server)
    with pytest.raises(Started):
        adapter_main(["--pack-dir", str(PACK_DIR), "--trajectories", str(plan),
                      "--record-dir", str(record_dir), "--token-file", str(token),
                      "--port-file", str(tmp_path / "port"), "--memory", "on",
                      "--memory-store", str(store),
                      "--memory-ranker", "fake",
                      "--memory-ranker-python", sys.executable,
                      "--memory-ranker-script", str(fake),
                      "--memory-ranker-workdir", str(tmp_path / "ranker"),
                      "--memory-ranker-option",
                      "scores=demo-v01-zzb-pair-bars:2.0"])
    written = json.loads((record_dir / "memory.json").read_text("utf-8"))
    assert written["ranker"]["name"] == "fake"
    (call,) = written["ranker"]["calls"]
    assert call["status"] == "ok" and call["items"] == 2 and call["queries"] == 1
    assert written["choices"]["zz-1"]["matched"] is None
    assert written["choices"]["zz-1"]["episode_id"] == "demo-v01-zzb-pair-bars"
    out = capsys.readouterr().out.splitlines()
    assert out[1].startswith("chain-adapter memory: ranker fake ok, 2 items, 1 queries, ")
    assert out[2].startswith("chain-adapter memory: zz-1 example demo-v01-zzb-pair-bars "
                             "(score 2.000000 by fake, ")


# -- release chain12: the thinking switch ------------------------------------------

import base64  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from analytics_agent.chain.adapter import (  # noqa: E402
    LocalHttpReplies,
    _reasoning_from_wire,
    _rewrite_token_estimate,
)


def _wire(message: dict, *, truncated: bool = False) -> SimpleNamespace:
    payload = {"choices": [{"message": message, "finish_reason": "stop"}]}
    return SimpleNamespace(wire_b64=base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii"),
                           wire_capture_truncated=truncated, content_text="{}")


def _reply_from(message: dict, thinking: bool, *, truncated: bool = False) -> ModelReply:
    raw = _wire(message, truncated=truncated)
    attempt = SimpleNamespace(
        ok=True,
        result=SimpleNamespace(content={"ok": True}),
        trace=SimpleNamespace(prompt_tokens=10, completion_tokens=20, finish_reason="stop"),
        raw_observation=raw,
        error_code=None,
        phase=None,
    )
    adapter = SimpleNamespace(generate_with_trace=lambda request: attempt)
    messages = [InferenceMessage(role="user", content="ask")]
    return LocalHttpReplies(adapter, 0.7, 16384, thinking=thinking).reply(1, messages, 0)


def test_the_thinking_option_leaves_the_parser_namespace_unchanged() -> None:
    base = ["--pack-dir", "p", "--trajectories", "t", "--record-dir", "r",
            "--token-file", "k", "--port-file", "f"]
    plain = build_parser().parse_args(base)
    assert "thinking" not in vars(plain)
    asked = build_parser().parse_args(base + ["--thinking"])
    assert asked.thinking is True


def test_thinking_keeps_the_reasoning_text_from_the_wire() -> None:
    for key in ("reasoning", "reasoning_content"):
        reply = _reply_from({key: "think " + key, "content": "{}"}, True)
        record = reply.record()
        assert record["reasoning_state"] == "present"
        assert record["reasoning_text"] == "think " + key
    fallback = _reply_from({"reasoning": None, "reasoning_content": "fallback"}, True).record()
    assert fallback["reasoning_state"] == "present" and fallback["reasoning_text"] == "fallback"
    second = _reply_from({"reasoning": False, "reasoning_content": "checked"}, True).record()
    assert second["reasoning_state"] == "present" and second["reasoning_text"] == "checked"
    absent = _reply_from({"content": "{}"}, True).record()
    assert absent["reasoning_state"] == "absent" and absent["reasoning_text"] is None
    unreadable = _reply_from({"content": "{}"}, True, truncated=True).record()
    assert unreadable["reasoning_state"] == "unreadable"
    assert unreadable["reasoning_text"] is None
    plain = _reply_from({"reasoning": "kept"}, False).record()
    assert "reasoning_text" not in plain and "reasoning_state" not in plain


def test_thinking_reads_the_reasoning_state_from_the_recorded_bytes() -> None:
    present = _wire({"reasoning": "abc"})
    assert _reasoning_from_wire(present) == ("abc", "present")
    absent = _wire({"content": "{}"})
    assert _reasoning_from_wire(absent) == (None, "absent")
    broken = SimpleNamespace(wire_b64="not base64!", wire_capture_truncated=False)
    assert _reasoning_from_wire(broken) == (None, "unreadable")
    assert _reasoning_from_wire(None) == (None, "unreadable")


def test_thinking_counts_a_refused_reply_by_its_text() -> None:
    reply = ModelReply("local_http", False, raw_text="abcd", error_code="CONTENT_PARSE_FAILURE",
                       phase="content_parse", completion_tokens=9000)
    first = {"prompt_tokens": 100}
    assert _rewrite_token_estimate(first, reply, "xyz") == 9101
    assert _rewrite_token_estimate(first, reply, "xyz", thinking=True) == 103
    no_text = ModelReply("local_http", False, raw_text=None, completion_tokens=1)
    assert _rewrite_token_estimate(first, no_text, "xyz", thinking=True) is None


def _raw_body(message: Any, *, truncated: bool = False) -> SimpleNamespace:
    payload = {"choices": [{"message": message, "finish_reason": "stop"}]}
    return SimpleNamespace(
        wire_b64=base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii"),
        wire_capture_truncated=truncated, content_text="{}")


def test_unreadable_reasoning_never_raises_or_misreads_absent() -> None:
    from analytics_agent.inference.local_http import LocalHttpTransportError

    assert _reasoning_from_wire(_raw_body(None)) == (None, "unreadable")
    assert _reasoning_from_wire(_raw_body([])) == (None, "unreadable")
    assert _reasoning_from_wire(_raw_body({})) == (None, "absent")
    assert _reasoning_from_wire(_raw_body({"reasoning": "\ud800"})) == (None, "unreadable")
    assert _reasoning_from_wire(_raw_body({"reasoning": "\ud800",
                                           "reasoning_content": "checked"})) == (
        "checked", "present")
    assert _reasoning_from_wire(SimpleNamespace(wire_b64=None, wire_capture_truncated=False)) == (
        None, "unreadable")

    class Boom:
        def generate_with_trace(self, request):
            raise LocalHttpTransportError("SOCKET_TIMEOUT", phase="connect")

    messages = [InferenceMessage(role="user", content="ask")]
    reply = LocalHttpReplies(Boom(), 0.7, 16384, thinking=True).reply(1, messages, 0)
    record = reply.record()
    assert record["reasoning_state"] == "unreadable" and record["reasoning_text"] is None
    plain = LocalHttpReplies(Boom(), 0.7, 16384).reply(1, messages, 0).record()
    assert "reasoning_state" not in plain and "reasoning_text" not in plain
