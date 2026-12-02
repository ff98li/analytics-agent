"""The adapter's rewrite loop (release chain3, RELEASE-SPEC-chain3 items 1, 3, 5),
the seed a rewrite is asked with (release chain4, RELEASE-SPEC-chain4 items 1, 2)
and the limit of four rewrites (release chain5, RELEASE-SPEC-chain5 item 1).

Every expectation comes from the spec: a refused reply of the three kinds that
can be sent back is asked again inside the same planner call, at most as often
as the limit allows (two in chain3 and chain4, four since chain5),
with the step's two messages unchanged, the refused reply and one repair
message; every other refusal decides the step as before. The expected repair
text is built from the spec's own block (tests/test_chain_prompt.py), never
from the code under test.
"""

from __future__ import annotations

import copy
import json
import math
import re
import shlex
from pathlib import Path

import pytest

from analytics_agent.chain.adapter import (
    Engine,
    ModelReply,
    ScriptedReplies,
    Trajectory,
    build_parser,
    main,
)
from analytics_agent.chain.prompt import build_chain_prompt, chain_state, messages_sha256
from analytics_agent.chain.step import STEP_BUDGET, step_context, validate_step

from chain_support import (
    continue_step,
    feb_bars,
    node,
    require_pack,
    scripted_steps,
)
from test_chain_prompt import spec_repair_message

SCRIPTED = "chain-scripted-aapl-feb"
SEED = 5
# Differs from SEED, so that a rewrite asked with the trajectory's seed (or a
# first reply asked with the rewrite seed) cannot pass.
REWRITE_SEED = 67
SPEC_MAX_PROMPT_BYTES = 30 * 1024
SPEC_MAX_PROMPT_TOKENS = 16384 - 8192 - 64
SPEC_START_LIMIT = 540.0
STAMP_RE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d{4}$")
MODEL_KEYS = {"mode", "ok", "error_code", "phase", "latency_ms", "prompt_tokens",
              "completion_tokens", "finish_reason", "raw_text"}
VALIDATION_KEYS = {"valid", "layer", "issues", "contract_errors", "contract_error_count"}
OBSERVATION_1 = ('rows=1\nfirst_open: n=1 sum=232.8 min=232.8 max=232.8 avg=232.8\n'
                 'preview=[{"symbol": "AAPL", "first_open": 232.79}]')
STACK = Path(__file__).resolve().parents[1] / "deploy" / "soc" / "stack"


# -- fakes and helpers ---------------------------------------------------------

class Clock:
    """A monotonic clock the test moves by hand."""

    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class Replies:
    """Prepared replies in order. Records what each call was asked with, moves
    the clock by the call's duration and raises a prepared exception in place
    of a reply."""

    def __init__(self, replies: list, clock: Clock, seconds: float = 1.0,
                 on_call=None) -> None:
        self.replies = list(replies)
        self.clock = clock
        self.seconds = seconds
        self.on_call = on_call
        self.asked: list[tuple[int, list, int]] = []

    def reply(self, step_index, messages, seed):
        self.asked.append((step_index, list(messages), seed))
        if self.on_call is not None:
            self.on_call(len(self.asked))
        self.clock.now += self.seconds
        item = self.replies.pop(0)
        if isinstance(item, BaseException):
            raise item
        return copy.deepcopy(item)

    @property
    def calls(self) -> int:
        return len(self.asked)


def parsed(content, text: str | None = None, *, prompt_tokens: int | None = 4400,
           completion_tokens: int | None = 700) -> ModelReply:
    """A reply whose text parsed as a JSON object."""

    return ModelReply("local_http", True, content=copy.deepcopy(content),
                      raw_text=json.dumps(content, indent=2) if text is None else text,
                      latency_ms=900, prompt_tokens=prompt_tokens,
                      completion_tokens=completion_tokens, finish_reason="stop")


def failed(code: str, phase: str, text: str | None = None, *,
           prompt_tokens: int | None = 4400, completion_tokens: int | None = 50,
           finish_reason: str | None = "stop") -> ModelReply:
    return ModelReply("local_http", False, raw_text=text, error_code=code, phase=phase,
                      latency_ms=800, prompt_tokens=prompt_tokens,
                      completion_tokens=completion_tokens, finish_reason=finish_reason)


def valid_first() -> dict:
    return copy.deepcopy(scripted_steps()[0])


def literal_refused() -> dict:
    """A graph-validation failure: a symbol outside the allowed literals."""

    step = valid_first()
    step["nodes"][1]["params"]["predicates"][0]["value"] = "MSFT"
    return step


# Chain7: the refused filter "feb" has no schema, so the two nodes after it are
# reported with COLUMN_UNKNOWN. Those issues follow from the refusal of the
# filter; the columns they name exist once the filter is right. They get no
# extra line, chain7 item 2 (an entry per issue, each empty).
LITERAL_REFUSED_DETAILS: dict[str, list[str]] = {
    "nodes[ends]": [],
    "nodes[ret].columns[0].expr": [],
}


def literal_lines() -> list[str]:
    return spec_lines(literal_refused(), details=LITERAL_REFUSED_DETAILS)


def schema_refused() -> dict:
    """A step-contract failure pydantic reports: an unknown top-level key."""

    step = valid_first()
    step["surprise"] = 1
    return step


def outputs_refused() -> dict:
    """A step-contract failure of the chain's own rules: a continue step with outputs."""

    step = valid_first()
    step["outputs"] = [{"name": "snapshot", "from": "ret", "field": "symbol",
                        "nullable": False}]
    return step


def final_first_step() -> dict:
    """A valid final first step of the scripted case."""

    step = valid_first()
    step["continuation"] = "final"
    step["materialize"] = []
    step["nodes"].append(node("say", "summarize", ["ret"], instruction="x", output_fields=[
        {"name": "snapshot", "type": "text"}, {"name": "sources", "type": "json"}]))
    step["outputs"] = [
        {"name": "return_percent", "from": "ret", "field": "return_percent", "nullable": True},
        {"name": "snapshot", "from": "say", "field": "snapshot", "nullable": False},
        {"name": "sources", "from": "say", "field": "sources", "nullable": False},
    ]
    return step


def request(nodes: list[str], observation: str | None = None, tag: str = "") -> dict:
    """A planner request in the shape Lumilake v0.1.10 sends to driver.api."""

    system = ["You are the planner for a dynamic analysis workflow.", "", f"GOAL: g{tag}",
              "", "AVAILABLE NODES (existing, immutable, reference by id):",
              ", ".join(["Symbols", *nodes]), "Symbols is the run's input node."]
    user = ("Emit the first subgraph that starts to advance the goal." if observation is None
            else "Here is the observation from the last round. Based on it, emit the next "
                 "subgraph, or STOP.\n\n" + observation)
    return {"model": "chain-adapter", "max_tokens": 8192, "temperature": 0.7,
            "messages": [{"role": "system", "content": "\n".join(system)},
                         {"role": "user", "content": user}]}


def make(tmp_path: Path, replies: list, *, max_rewrites: int = 2, case: str = SCRIPTED,
         step_budget: int = STEP_BUDGET, clock: Clock | None = None, seconds: float = 1.0,
         on_call=None, seed: int = SEED,
         rewrite_seed: int | None = None, thinking: bool = False) -> tuple[Engine, Replies]:
    pack = require_pack()
    clock = clock or Clock(100.0)
    source = Replies(replies, clock, seconds, on_call)
    trajectory = Trajectory("t1", pack.cases[case], seed, "model", source)
    engine = Engine(pack, {"t1": trajectory}, tmp_path, step_budget=step_budget,
                    max_rewrites=max_rewrites, rewrite_seed=rewrite_seed, monotonic=clock,
                    thinking=thinking)
    return engine, source


def ask(engine: Engine, body: dict, trajectory: str = "t1") -> dict:
    text = engine.handle(trajectory, body, json.dumps(body).encode("utf-8"))
    return json.loads(text)


def calls(tmp_path: Path, trajectory: str = "t1") -> list[dict]:
    return [json.loads(path.read_text("utf-8"))
            for path in sorted((tmp_path / trajectory).glob("call-*.json"))]


def summary(tmp_path: Path, trajectory: str = "t1") -> dict:
    return json.loads((tmp_path / trajectory / "trajectory.json").read_text("utf-8"))


def first_messages(case: str = SCRIPTED, step_budget: int = STEP_BUDGET) -> list:
    pack = require_pack()
    return build_chain_prompt(pack.cases[case], step_context(pack.context, []),
                              chain_state(1, [], step_budget))


def pairs(messages: list) -> list[tuple[str, str]]:
    return [(m.role, m.content) for m in messages]


def nbytes(messages: list) -> int:
    return sum(len(m.content.encode("utf-8")) for m in messages)


def spec_lines(candidate, *, case: str = SCRIPTED, step_index: int = 1,
               step_budget: int = STEP_BUDGET,
               details: dict[str, list[str]] | None = None) -> list[str]:
    """The report lines the spec prescribes for a refused step, built from the
    validator's own issues: code, path and message; under SCHEMA_INVALID one
    indented line per pydantic error. Only for short reports (no line cut).

    Since chain7 an issue with code NODE_UNREACHABLE or COLUMN_UNKNOWN may carry
    detail lines; ``details`` gives them by the issue's path, written by hand
    from the spec's templates, and every such issue must have an entry."""

    pack = require_pack()
    result = validate_step(candidate, pack.cases[case], pack.context,
                           step_index=step_index, step_budget=step_budget)
    assert not result.valid and len(result.issues) <= 8
    details = details or {}
    lines = []
    for issue in result.issues:
        lines.append(f"- {issue.code} at {issue.path}: {issue.message}")
        if issue.code in ("NODE_UNREACHABLE", "COLUMN_UNKNOWN"):
            assert issue.path in details, issue.path
        lines += details.get(issue.path, [])
        if issue.code == "SCHEMA_INVALID":
            assert result.contract_error_count <= 8
            lines += [f"  - at {e['loc'] or '$'}: {e['msg']} [{e['type']}]"
                      for e in result.contract_errors]
    return lines


def parse_failure(text: str) -> ModelReply:
    return failed("CONTENT_PARSE_FAILURE", "content_parse", text)


def assert_step_ends_as_its_last_attempt(step: dict) -> None:
    # Spec item 3 and criterion 8: each reply records what it ended as, and
    # the step's outcome is the last call's.
    assert all("outcome" in a for a in step["attempts"])
    assert step["outcome"] == step["attempts"][-1]["outcome"]


# -- C1, C2: fixed on the first rewrite; three refusals ------------------------

def test_fixed_on_the_first_rewrite(tmp_path: Path) -> None:
    engine, source = make(tmp_path, [parsed(literal_refused()), parsed(valid_first())])
    text = engine.handle("t1", request([]), json.dumps(request([])).encode("utf-8"))
    answer = json.loads(text)  # one JSON object: Lumilake gets a single plan
    assert answer["next"] == "subgraph"
    assert [op["id"] for op in answer["ops"]] == ["s1_feb_ohlc"]
    assert source.calls == 2
    (call,) = calls(tmp_path)
    step = call["step"]
    assert call["state"] == "answered" and call["reply"] == answer
    assert step["outcome"] == "emitted" and step["rewrite_stop"] is None
    assert [a["verdict"] for a in step["attempts"]] == ["step_invalid", "accepted"]
    assert [a["outcome"] for a in step["attempts"]] == ["step_invalid", "emitted"]
    assert_step_ends_as_its_last_attempt(step)
    assert summary(tmp_path)["steps"][0]["attempts"] == 2
    assert summary(tmp_path)["adapter_stop_reason"] is None


def test_three_refusals_stop_at_the_limit(tmp_path: Path) -> None:
    replies = [parsed(literal_refused()), parsed(schema_refused()),
               parsed(outputs_refused()), parsed(valid_first())]
    engine, source = make(tmp_path, replies)
    assert ask(engine, request([])) == {"next": "STOP"}
    assert source.calls == 3
    step = calls(tmp_path)[0]["step"]
    # The step's outcome is the last reply's, not the first one's.
    assert [a["verdict"] for a in step["attempts"]] == [
        "step_invalid", "step_parse_failure", "step_parse_failure"]
    assert step["outcome"] == "step_parse_failure"
    # A refused reply that was asked again ended as its verdict; the last one
    # ended as the step.
    assert [a["outcome"] for a in step["attempts"]] == [
        "step_invalid", "step_parse_failure", "step_parse_failure"]
    assert_step_ends_as_its_last_attempt(step)
    assert step["issue_codes"] == ["OUTPUTS_ON_CONTINUE"]
    assert step["rewrite_stop"] == "limit"
    assert summary(tmp_path)["adapter_stop_reason"] == "step_parse_failure"
    # The trajectory stays stopped; no further model call.
    assert ask(engine, request([], "rows=1", tag="2")) == {"next": "STOP"}
    assert source.calls == 3


# -- C3: what a rewrite request carries ------------------------------------------

def test_what_a_rewrite_request_carries(tmp_path: Path) -> None:
    text_a = json.dumps(literal_refused(), indent=2)
    text_b = json.dumps(schema_refused(), indent=1)
    replies = [parsed(literal_refused(), text_a), parsed(schema_refused(), text_b),
               parsed(valid_first())]
    engine, source = make(tmp_path, replies)
    ask(engine, request([]))
    assert source.calls == 3
    assert_step_ends_as_its_last_attempt(calls(tmp_path)[0]["step"])
    first = pairs(first_messages())
    (s1, m1, seed1), (s2, m2, seed2), (s3, m3, seed3) = source.asked
    assert (s1, s2, s3) == (1, 1, 1)
    assert seed1 == seed2 == seed3 == SEED
    assert pairs(m1) == first
    lines_a = literal_lines()
    lines_b = spec_lines(schema_refused())
    assert lines_a[0].startswith("- LITERAL_DOMAIN_UNKNOWN at ")
    assert lines_b[0].startswith("- SCHEMA_INVALID at $: ")
    assert pairs(m2) == first + [("assistant", text_a),
                                 ("user", spec_repair_message(lines_a))]
    # The second rewrite carries only the latest refused reply and its report.
    assert pairs(m3) == first + [("assistant", text_b),
                                 ("user", spec_repair_message(lines_b))]
    later = "\n".join(content for _, content in pairs(m3)[2:])
    assert text_a not in later and lines_a[0] not in later


# -- C4: the three kinds that are rewritten --------------------------------------

def _rewritten_kinds() -> list:
    not_object = failed("CONTENT_NOT_OBJECT", "content_parse", '["generate", "continue"]')
    clarify = {"disposition": "clarify"}
    reject = {"disposition": "reject", "reason": "no", "continuation": "final"}
    return [
        ("duplicate key",
         parse_failure('{"disposition": "generate", "disposition": "clarify"}'),
         ["- CONTENT_PARSE_FAILURE at $: duplicate JSON key"], "step_parse_failure",
         "CONTENT_PARSE_FAILURE", STEP_BUDGET),
        ("malformed",
         parse_failure('Here is the plan: {"disposition": "generate"}'),
         ["- CONTENT_PARSE_FAILURE at $: malformed JSON"], "step_parse_failure",
         "CONTENT_PARSE_FAILURE", STEP_BUDGET),
        ("not an object", not_object,
         ["- CONTENT_NOT_OBJECT at $: the reply is JSON but not an object"],
         "step_parse_failure", "CONTENT_NOT_OBJECT", STEP_BUDGET),
        ("a number, not an object", failed("CONTENT_NOT_OBJECT", "content_parse", "42"),
         ["- CONTENT_NOT_OBJECT at $: the reply is JSON but not an object"],
         "step_parse_failure", "CONTENT_NOT_OBJECT", STEP_BUDGET),
        ("contract, pydantic", parsed(schema_refused()), spec_lines(schema_refused()),
         "step_parse_failure", "SCHEMA_INVALID", STEP_BUDGET),
        ("contract, chain rule", parsed(outputs_refused()), spec_lines(outputs_refused()),
         "step_parse_failure", "OUTPUTS_ON_CONTINUE", STEP_BUDGET),
        ("graph validation", parsed(literal_refused()), literal_lines(),
         "step_invalid", "LITERAL_DOMAIN_UNKNOWN", STEP_BUDGET),
        ("continue at the last step", parsed(valid_first()),
         spec_lines(valid_first(), step_budget=1), "step_invalid",
         "STEP_BUDGET_EXCEEDED", 1),
        ("clarify breaking the contract", parsed(clarify), spec_lines(clarify),
         "step_parse_failure", "REASON_MISSING", STEP_BUDGET),
        ("reject breaking the contract", parsed(reject), spec_lines(reject),
         "step_parse_failure", "CONTINUATION_ON_DECISION", STEP_BUDGET),
    ]


REWRITTEN_LABELS = [
    "duplicate key", "malformed", "not an object", "a number, not an object",
    "contract, pydantic",
    "contract, chain rule", "graph validation", "continue at the last step",
    "clarify breaking the contract", "reject breaking the contract"]


@pytest.mark.parametrize("label", REWRITTEN_LABELS)
def test_the_kinds_that_are_rewritten(tmp_path: Path, label: str) -> None:
    # Built inside the test: the expected lines need the pack.
    kinds = {kind[0]: kind[1:] for kind in _rewritten_kinds()}
    assert list(kinds) == REWRITTEN_LABELS
    refused, lines, verdict, code, budget = kinds[label]
    fixed = final_first_step() if budget == 1 else valid_first()
    engine, source = make(tmp_path, [refused, parsed(fixed)], step_budget=budget)
    answer = ask(engine, request([]))
    assert answer["next"] == "subgraph"
    assert source.calls == 2
    step = calls(tmp_path)[0]["step"]
    one, two = step["attempts"]
    assert one["verdict"] == verdict and one["refusal_code"] == code
    assert one["report"] == lines
    assert two["verdict"] == "accepted"
    assert step["outcome"] == "emitted" and step["rewrite_stop"] is None
    assert one["outcome"] == verdict and two["outcome"] == "emitted"
    assert_step_ends_as_its_last_attempt(step)
    sent = pairs(source.asked[1][1])
    assert sent[2] == ("assistant", refused.raw_text)
    assert sent[3] == ("user", spec_repair_message(lines))


def test_the_transport_fields_of_a_parse_failure(tmp_path: Path) -> None:
    text = '{"disposition": "generate", "disposition": "clarify"}'
    engine, source = make(tmp_path, [parse_failure(text), parsed(valid_first())])
    ask(engine, request([]))
    model = calls(tmp_path)[0]["step"]["attempts"][0]["model"]
    assert model["error_code"] == "CONTENT_PARSE_FAILURE"
    assert model["phase"] == "content_parse" and model["raw_text"] == text
    assert "candidate" not in calls(tmp_path)[0]["step"]["attempts"][0]


# -- C5: the cases that are not rewritten ---------------------------------------

NOT_REWRITTEN = {
    "body parse, no text": (failed("BODY_PARSE_FAILURE", "body_parse"), "step_parse_failure"),
    "body not an object, no text": (failed("BODY_NOT_OBJECT", "body_parse"),
                                    "step_parse_failure"),
    "connection failed": (failed("CONNECTION_FAILED", "connect", prompt_tokens=None,
                                 completion_tokens=None), "generation_failure"),
    "connect timeout": (failed("SOCKET_TIMEOUT", "connect", prompt_tokens=None,
                               completion_tokens=None), "generation_failure"),
    "deadline in body read": (failed("DEADLINE_EXCEEDED", "body_read", prompt_tokens=None,
                                     completion_tokens=None), "generation_failure"),
    "not stopped, with text": (failed("COMPLETION_NOT_STOPPED", "completion",
                                      '{"disposition": "generate", "nodes": [',
                                      finish_reason="length"), "generation_failure"),
    "result invalid, with text": (failed("RESULT_INVALID", "result_validation",
                                         '{"disposition": "clarify", "reason": "x"}'),
                                  "generation_failure"),
    "content not a string": (failed("CONTENT_NOT_STRING", "content_parse"),
                             "step_parse_failure"),
    # The transport also reports a deadline that fires while it parses as a
    # parse failure; a text that is in fact a strict JSON object was not
    # refused for its content and is not sent back (F-001).
    "parse failure, text is a JSON object": (
        failed("CONTENT_PARSE_FAILURE", "content_parse",
               json.dumps({"disposition": "clarify", "reason": "which symbol?"})),
        "step_parse_failure"),
    "not an object, text is a JSON object": (
        failed("CONTENT_NOT_OBJECT", "content_parse",
               json.dumps({"disposition": "clarify", "reason": "which symbol?"})),
        "step_parse_failure"),
    "not an object, text does not parse": (
        failed("CONTENT_NOT_OBJECT", "content_parse", '{"disposition": "generate",'),
        "step_parse_failure"),
    "valid clarify": (parsed({"disposition": "clarify", "reason": "which symbol?"}),
                      "model_clarify"),
    "valid reject": (parsed({"disposition": "reject", "reason": "out of policy"}),
                     "model_reject"),
}


@pytest.mark.parametrize("label", list(NOT_REWRITTEN))
def test_the_cases_that_are_not_rewritten(tmp_path: Path, label: str) -> None:
    reply, outcome = NOT_REWRITTEN[label]
    engine, source = make(tmp_path, [reply, parsed(valid_first())])
    assert ask(engine, request([])) == {"next": "STOP"}
    assert source.calls == 1
    step = calls(tmp_path)[0]["step"]
    assert step["outcome"] == outcome
    assert summary(tmp_path)["adapter_stop_reason"] == outcome
    if reply.error_code is not None:
        # Ends as today: the transport's code is the stop detail.
        assert summary(tmp_path)["adapter_stop_detail"] == reply.error_code
    assert step["rewrite_stop"] == "not_rewritable"
    (attempt,) = step["attempts"]
    assert attempt["verdict"] == outcome and attempt["outcome"] == outcome
    assert_step_ends_as_its_last_attempt(step)
    assert attempt["report"] is None
    assert "refusal_code" not in attempt and "rewrite_request" not in attempt


def _compiler_refused() -> dict:
    """A step the validator accepts and the compiler refuses: a 64-character name."""

    return continue_step(feb_bars() + [node(
        "p", "project", ["feb"], columns=["symbol"], rename={"symbol": "s" * 64})], "p")


def test_an_accepted_step_the_compiler_refuses_is_not_rewritten(tmp_path: Path) -> None:
    engine, source = make(tmp_path, [parsed(_compiler_refused()), parsed(valid_first())])
    assert ask(engine, request([])) == {"next": "STOP"}
    assert source.calls == 1
    step = calls(tmp_path)[0]["step"]
    assert step["outcome"] == "compile_refused"
    assert summary(tmp_path)["adapter_stop_detail"] == "IDENTIFIER_UNSUPPORTED"
    # The validator's word stays "accepted"; what the reply ended as is the
    # compiler's refusal (spec item 3: each reply records its own outcome).
    (attempt,) = step["attempts"]
    assert attempt["verdict"] == "accepted"
    assert attempt["outcome"] == "compile_refused"
    assert_step_ends_as_its_last_attempt(step)
    assert step["rewrite_stop"] is None


def test_a_rewrite_the_compiler_refuses_ends_the_step(tmp_path: Path) -> None:
    replies = [parsed(literal_refused()), parsed(_compiler_refused()), parsed(valid_first())]
    engine, source = make(tmp_path, replies)
    assert ask(engine, request([])) == {"next": "STOP"}
    assert source.calls == 2
    step = calls(tmp_path)[0]["step"]
    assert [a["verdict"] for a in step["attempts"]] == ["step_invalid", "accepted"]
    assert [a["outcome"] for a in step["attempts"]] == ["step_invalid", "compile_refused"]
    assert step["outcome"] == "compile_refused"
    assert_step_ends_as_its_last_attempt(step)


def test_a_first_prompt_over_the_limit_calls_no_model(tmp_path: Path) -> None:
    engine, source = make(tmp_path, [parsed(valid_first()), parsed(valid_first())])
    ask(engine, request([]))
    huge = "rows=1\n" + "".join(f"c{i}: n=1 sum=1 min=1 max=1 avg=1\n" for i in range(400))
    assert ask(engine, request(["s1_feb_ohlc"], huge)) == {"next": "STOP"}
    assert source.calls == 1
    step = calls(tmp_path)[1]["step"]
    assert step["outcome"] == "prompt_budget_exceeded"
    assert step["prompt_bytes"] > SPEC_MAX_PROMPT_BYTES
    assert step["attempts"] == []
    assert summary(tmp_path)["steps"][1]["attempts"] == 0


def test_rows_above_the_cap_stop_without_asking_again(tmp_path: Path) -> None:
    # Known only after Lumilake ran the step: the adapter had already handed
    # it over, so nothing is rewritten (spec item 1), with rewrites enabled.
    replies = [parsed(literal_refused()), parsed(valid_first()), parsed(final_second())]
    engine, source = make(tmp_path, replies)
    assert ask(engine, request([]))["next"] == "subgraph"
    assert source.calls == 2
    emitted = engine.trajectories["t1"].steps[0]
    attempts = copy.deepcopy(emitted["attempts"])
    assert [a["outcome"] for a in attempts] == ["step_invalid", "emitted"]
    observation = "rows=1001\npreview=[]"
    assert ask(engine, request(["s1_feb_ohlc"], observation)) == {"next": "STOP"}
    assert source.calls == 2  # the spare reply is never asked for
    assert emitted["attempts"] == attempts
    assert emitted["outcome"] == "emitted" and emitted["observed_rows"] == 1001
    assert calls(tmp_path)[1]["step"] is None
    trajectory = summary(tmp_path)
    assert trajectory["adapter_stop_reason"] == "row_cap_exceeded"
    assert len(trajectory["steps"]) == 1 and trajectory["steps"][0]["attempts"] == 2


def test_the_call_after_an_executed_step_asks_only_for_the_next_step(
        tmp_path: Path) -> None:
    refused_text = json.dumps(literal_refused(), indent=2)
    replies = [parsed(literal_refused(), refused_text), parsed(valid_first()),
               parsed(final_second()), parsed(final_second())]
    engine, source = make(tmp_path, replies)
    assert ask(engine, request([]))["next"] == "subgraph"
    emitted = copy.deepcopy(engine.trajectories["t1"].steps[0]["attempts"])
    assert ask(engine, request(["s1_feb_ohlc"], OBSERVATION_1))["next"] == "subgraph"
    assert source.calls == 3
    step_index, messages, seed = source.asked[2]
    assert step_index == 2 and seed == SEED
    # The step's own first request: two messages, nothing of step 1's replies.
    assert [m.role for m in messages] == ["system", "user"]
    assert all(refused_text not in m.content for m in messages)
    assert all("Your reply above was refused" not in m.content for m in messages)
    second = calls(tmp_path)[1]["step"]
    assert second["step_index"] == 2
    assert second["prompt"] == [{"role": r, "content": c} for r, c in pairs(messages)]
    (attempt,) = second["attempts"]
    assert attempt["added_messages"] == [] and attempt["outcome"] == "emitted"
    assert engine.trajectories["t1"].steps[0]["attempts"] == emitted


# -- C6: the limits ---------------------------------------------------------------

def test_an_identical_rewrite_stops_the_loop(tmp_path: Path) -> None:
    text = json.dumps(literal_refused(), indent=2)
    replies = [parsed(literal_refused(), text), parsed(literal_refused(), text),
               parsed(valid_first())]
    engine, source = make(tmp_path, replies)
    assert ask(engine, request([])) == {"next": "STOP"}
    assert source.calls == 2
    step = calls(tmp_path)[0]["step"]
    assert step["rewrite_stop"] == "identical" and step["outcome"] == "step_invalid"
    assert [a["outcome"] for a in step["attempts"]] == ["step_invalid", "step_invalid"]
    assert_step_ends_as_its_last_attempt(step)


def test_a_rewrite_that_differs_by_one_byte_is_not_identical(tmp_path: Path) -> None:
    text = json.dumps(literal_refused(), indent=2)
    replies = [parsed(literal_refused(), text), parsed(literal_refused(), text + "\n"),
               parsed(valid_first())]
    engine, source = make(tmp_path, replies)
    assert ask(engine, request([]))["next"] == "subgraph"
    assert source.calls == 3
    assert_step_ends_as_its_last_attempt(calls(tmp_path)[0]["step"])


def _padded_parse_failure(total: int) -> tuple[ModelReply, int]:
    """A reply that is not strict JSON, sized so that its rewrite request is
    exactly ``total`` bytes; no token counts, so only the byte limit applies."""

    line = ["- CONTENT_PARSE_FAILURE at $: malformed JSON"]
    fixed = nbytes(first_messages()) + len(spec_repair_message(line).encode("utf-8"))
    head = '{"disposition": "generate",'
    text = head + " " * (total - fixed - len(head))
    assert nbytes(first_messages()) + len(text) + len(
        spec_repair_message(line).encode("utf-8")) == total
    return failed("CONTENT_PARSE_FAILURE", "content_parse", text, prompt_tokens=None,
                  completion_tokens=None), total


def test_a_rewrite_at_30_kib_is_sent(tmp_path: Path) -> None:
    reply, total = _padded_parse_failure(SPEC_MAX_PROMPT_BYTES)
    engine, source = make(tmp_path, [reply, parsed(valid_first())])
    assert ask(engine, request([]))["next"] == "subgraph"
    assert source.calls == 2
    assert nbytes(source.asked[1][1]) == total
    step = calls(tmp_path)[0]["step"]
    assert step["attempts"][0]["rewrite_request"]["prompt_bytes"] == total
    assert step["attempts"][1]["prompt_bytes"] == total
    assert_step_ends_as_its_last_attempt(step)


def test_a_rewrite_above_30_kib_is_not_sent(tmp_path: Path) -> None:
    reply, total = _padded_parse_failure(SPEC_MAX_PROMPT_BYTES + 1)
    engine, source = make(tmp_path, [reply, parsed(valid_first())])
    assert ask(engine, request([])) == {"next": "STOP"}
    assert source.calls == 1
    step = calls(tmp_path)[0]["step"]
    assert step["rewrite_stop"] == "prompt_bytes"
    assert step["outcome"] == "step_parse_failure"
    assert step["attempts"][0]["rewrite_request"]["prompt_bytes"] == total


def _estimate(prompt_tokens: int, completion_tokens: int, lines: list[str]) -> int:
    return prompt_tokens + completion_tokens + math.ceil(
        len(spec_repair_message(lines).encode("utf-8")) / 3)


def test_a_rewrite_at_the_token_estimate_limit_is_sent(tmp_path: Path) -> None:
    lines = literal_lines()
    completion = SPEC_MAX_PROMPT_TOKENS - _estimate(4400, 0, lines)
    replies = [parsed(literal_refused(), prompt_tokens=4400, completion_tokens=completion),
               parsed(valid_first())]
    engine, source = make(tmp_path, replies)
    assert ask(engine, request([]))["next"] == "subgraph"
    assert source.calls == 2
    request_size = calls(tmp_path)[0]["step"]["attempts"][0]["rewrite_request"]
    assert request_size["prompt_tokens_estimate"] == SPEC_MAX_PROMPT_TOKENS


def test_a_rewrite_above_the_token_estimate_is_not_sent(tmp_path: Path) -> None:
    lines = literal_lines()
    completion = SPEC_MAX_PROMPT_TOKENS + 1 - _estimate(4400, 0, lines)
    replies = [parsed(literal_refused(), prompt_tokens=4400, completion_tokens=completion),
               parsed(valid_first())]
    engine, source = make(tmp_path, replies)
    assert ask(engine, request([])) == {"next": "STOP"}
    assert source.calls == 1
    step = calls(tmp_path)[0]["step"]
    assert step["rewrite_stop"] == "prompt_tokens" and step["outcome"] == "step_invalid"
    assert step["attempts"][0]["rewrite_request"]["prompt_tokens_estimate"] == \
        SPEC_MAX_PROMPT_TOKENS + 1


def test_the_estimate_uses_the_first_request_s_prompt_tokens(tmp_path: Path) -> None:
    # The second rewrite is estimated from the step's first request as vLLM
    # counted it, not from the rewrite request just answered.
    lines_b = spec_lines(schema_refused())
    completion = SPEC_MAX_PROMPT_TOKENS + 1 - _estimate(4000, 0, lines_b)
    replies = [parsed(literal_refused(), prompt_tokens=4000, completion_tokens=100),
               parsed(schema_refused(), prompt_tokens=4200, completion_tokens=completion),
               parsed(valid_first())]
    engine, source = make(tmp_path, replies)
    assert ask(engine, request([])) == {"next": "STOP"}
    assert source.calls == 2
    step = calls(tmp_path)[0]["step"]
    assert step["rewrite_stop"] == "prompt_tokens"
    assert step["attempts"][1]["rewrite_request"]["prompt_tokens_estimate"] == \
        SPEC_MAX_PROMPT_TOKENS + 1
    assert [a["outcome"] for a in step["attempts"]] == ["step_invalid", "step_parse_failure"]
    assert_step_ends_as_its_last_attempt(step)


@pytest.mark.parametrize("counts", [(None, 100_000), (100_000, None), (None, None)])
def test_missing_token_counts_leave_only_the_byte_limit(tmp_path: Path, counts) -> None:
    prompt_tokens, completion_tokens = counts
    replies = [parsed(literal_refused(), prompt_tokens=prompt_tokens,
                      completion_tokens=completion_tokens), parsed(valid_first())]
    engine, source = make(tmp_path, replies)
    assert ask(engine, request([]))["next"] == "subgraph"
    assert source.calls == 2
    request_size = calls(tmp_path)[0]["step"]["attempts"][0]["rewrite_request"]
    assert request_size["prompt_tokens_estimate"] is None


def test_a_rewrite_starts_before_the_time_limit(tmp_path: Path) -> None:
    # The engine is made long before the planner call; the limit counts from
    # the receipt of the call.
    clock = Clock(0.0)
    engine, source = make(tmp_path, [parsed(literal_refused()), parsed(valid_first())],
                          clock=clock, seconds=539.0)
    clock.now = 10_000.0
    assert ask(engine, request([]))["next"] == "subgraph"
    assert source.calls == 2


def test_no_rewrite_starts_after_the_time_limit(tmp_path: Path) -> None:
    clock = Clock(0.0)
    engine, source = make(tmp_path, [parsed(literal_refused()), parsed(valid_first())],
                          clock=clock, seconds=541.0)
    clock.now = 10_000.0
    assert ask(engine, request([])) == {"next": "STOP"}
    assert source.calls == 1
    step = calls(tmp_path)[0]["step"]
    assert step["rewrite_stop"] == "time" and step["outcome"] == "step_invalid"


def test_the_time_limit_counts_the_whole_planner_call(tmp_path: Path) -> None:
    replies = [parsed(literal_refused()), parsed(schema_refused()), parsed(valid_first())]
    engine, source = make(tmp_path, replies, seconds=300.0)
    assert ask(engine, request([])) == {"next": "STOP"}
    assert source.calls == 2  # 300 s in: rewrite; 600 s in: no further rewrite
    step = calls(tmp_path)[0]["step"]
    assert step["rewrite_stop"] == "time" and step["outcome"] == "step_parse_failure"
    assert_step_ends_as_its_last_attempt(step)


def test_the_time_limit_restarts_with_each_planner_call(tmp_path: Path) -> None:
    replies = [parsed(literal_refused()), parsed(valid_first()),
               parsed(schema_refused()), parsed(final_second())]
    engine, source = make(tmp_path, replies, seconds=400.0)
    assert ask(engine, request([]))["next"] == "subgraph"
    second = ask(engine, request(["s1_feb_ohlc"], OBSERVATION_1))
    assert second["next"] == "subgraph"
    assert source.calls == 4


def final_second() -> dict:
    return copy.deepcopy(scripted_steps()[1])


def test_max_rewrites_zero_never_rewrites(tmp_path: Path) -> None:
    engine, source = make(tmp_path, [parsed(literal_refused()), parsed(valid_first())],
                          max_rewrites=0)
    assert ask(engine, request([])) == {"next": "STOP"}
    assert source.calls == 1
    step = calls(tmp_path)[0]["step"]
    assert step["outcome"] == "step_invalid" and len(step["attempts"]) == 1


def test_max_rewrites_one_rewrites_once(tmp_path: Path) -> None:
    replies = [parsed(literal_refused()), parsed(schema_refused()), parsed(valid_first())]
    engine, source = make(tmp_path, replies, max_rewrites=1)
    assert ask(engine, request([])) == {"next": "STOP"}
    assert source.calls == 2
    assert calls(tmp_path)[0]["step"]["rewrite_stop"] == "limit"
    assert_step_ends_as_its_last_attempt(calls(tmp_path)[0]["step"])


# Chain5: the allowed range is 0..4; a limit of two stays a valid setting.
@pytest.mark.parametrize("value", [-1, 5])
def test_max_rewrites_outside_zero_to_four_is_refused(tmp_path: Path, value: int) -> None:
    pack = require_pack()
    trajectory = Trajectory("t1", pack.cases[SCRIPTED], SEED, "model",
                            Replies([], Clock()))
    with pytest.raises(ValueError):
        Engine(pack, {"t1": trajectory}, tmp_path, max_rewrites=value)
    with pytest.raises(SystemExit) as caught:
        main(["--pack-dir", str(tmp_path), "--trajectories", str(tmp_path / "t.json"),
              "--record-dir", str(tmp_path / "r"), "--token-file", str(tmp_path / "k"),
              "--port-file", str(tmp_path / "p"), "--max-rewrites", str(value)])
    assert caught.value.code == 2
    assert not (tmp_path / "r").exists()


def test_a_limit_of_four_is_accepted(tmp_path: Path) -> None:
    pack = require_pack()
    trajectory = Trajectory("t1", pack.cases[SCRIPTED], SEED, "model",
                            Replies([], Clock()))
    engine = Engine(pack, {"t1": trajectory}, tmp_path, max_rewrites=4)
    assert engine.max_rewrites == 4
    # main() gets past the limit check and stops only at the token file this
    # test does not write, so the limit itself raised no usage error.
    with pytest.raises(FileNotFoundError):
        main(["--pack-dir", str(tmp_path), "--trajectories", str(tmp_path / "t.json"),
              "--record-dir", str(tmp_path / "r"), "--token-file", str(tmp_path / "k"),
              "--port-file", str(tmp_path / "p"), "--max-rewrites", "4"])
    assert not (tmp_path / "r").exists()


# -- chain5: a limit of four rewrites (RELEASE-SPEC-chain5 item 1) ---------------

def _five_refusals() -> list:
    """Five refused replies, each different from the one before, so that only
    the limit can stop the step."""

    return [parsed(literal_refused(), json.dumps(literal_refused(), indent=2)),
            parsed(schema_refused()),
            parsed(outputs_refused()),
            parsed(literal_refused(), json.dumps(literal_refused(), indent=1)),
            parsed(schema_refused(), json.dumps(schema_refused(), indent=1))]


def test_with_a_limit_of_four_five_refusals_stop_at_the_limit(tmp_path: Path) -> None:
    engine, source = make(tmp_path, _five_refusals() + [parsed(valid_first())],
                          max_rewrites=4)
    assert ask(engine, request([])) == {"next": "STOP"}
    assert source.calls == 5  # one first reply and four rewrites, never a sixth
    step = calls(tmp_path)[0]["step"]
    assert [a["attempt"] for a in step["attempts"]] == [1, 2, 3, 4, 5]
    assert step["rewrite_stop"] == "limit" and step["outcome"] == "step_parse_failure"
    assert [a["outcome"] for a in step["attempts"]] == [
        "step_invalid", "step_parse_failure", "step_parse_failure", "step_invalid",
        "step_parse_failure"]
    # Only the last attempt is not sent back, so only it has no rewrite request.
    assert ["rewrite_request" in a for a in step["attempts"]] == [True] * 4 + [False]
    assert_step_ends_as_its_last_attempt(step)
    trajectory = summary(tmp_path)
    assert trajectory["max_rewrites"] == 4
    assert trajectory["steps"][0]["attempts"] == 5
    assert trajectory["adapter_stop_reason"] == "step_parse_failure"
    assert ask(engine, request([], "rows=1", tag="2")) == {"next": "STOP"}
    assert source.calls == 5


@pytest.mark.parametrize("rewrites", [3, 4])
def test_with_a_limit_of_four_a_step_passes_at_a_late_rewrite(
        tmp_path: Path, rewrites: int) -> None:
    replies = _five_refusals()[:rewrites] + [parsed(valid_first())]
    engine, source = make(tmp_path, replies, max_rewrites=4)
    assert ask(engine, request([]))["next"] == "subgraph"
    assert source.calls == rewrites + 1
    step = calls(tmp_path)[0]["step"]
    assert step["outcome"] == "emitted" and step["rewrite_stop"] is None
    assert [a["verdict"] for a in step["attempts"]][-1] == "accepted"
    assert len(step["attempts"]) == rewrites + 1
    assert_step_ends_as_its_last_attempt(step)
    assert summary(tmp_path)["steps"][0]["attempts"] == rewrites + 1


@pytest.mark.parametrize("repeated", [2, 3])
def test_with_a_limit_of_four_a_rewrite_that_repeats_the_one_before_stops(
        tmp_path: Path, repeated: int) -> None:
    # With a limit of two the comparison could only stop the first rewrite;
    # with four it also stops the second (repeating the first) and the third
    # (repeating the second), before the limit is reached.
    replies = _five_refusals()[:repeated]
    replies.append(copy.deepcopy(replies[-1]))
    replies += [parsed(outputs_refused()), parsed(valid_first())]
    engine, source = make(tmp_path, replies, max_rewrites=4, rewrite_seed=REWRITE_SEED)
    assert ask(engine, request([])) == {"next": "STOP"}
    assert source.calls == repeated + 1  # not four attempts, nor five
    step = calls(tmp_path)[0]["step"]
    assert step["rewrite_stop"] == "identical"
    assert len(step["attempts"]) == repeated + 1
    last, before = step["attempts"][-1], step["attempts"][-2]
    assert last["model"]["raw_text"] == before["model"]["raw_text"]
    assert "rewrite_request" not in last
    assert_step_ends_as_its_last_attempt(step)


def test_with_a_limit_of_four_every_rewrite_is_asked_with_the_rewrite_seed(
        tmp_path: Path) -> None:
    engine, source = make(tmp_path, _five_refusals() + [parsed(valid_first())],
                          max_rewrites=4, rewrite_seed=REWRITE_SEED)
    assert ask(engine, request([])) == {"next": "STOP"}
    # The first reply keeps the trajectory's seed; all four rewrites use 67.
    assert _asked_seeds(source) == [SEED] + [REWRITE_SEED] * 4
    step = calls(tmp_path)[0]["step"]
    assert _recorded_seeds(step) == [SEED] + [REWRITE_SEED] * 4
    assert step["rewrite_stop"] == "limit"


# -- C7: records ----------------------------------------------------------------

def test_the_records_of_a_step_with_three_attempts(tmp_path: Path) -> None:
    bad_text = '{"disposition": "generate",'
    replies = [failed("CONTENT_PARSE_FAILURE", "content_parse", bad_text,
                      prompt_tokens=4400, completion_tokens=12),
               parsed(literal_refused(), prompt_tokens=5000, completion_tokens=800),
               parsed(valid_first(), prompt_tokens=5900, completion_tokens=750)]
    engine, source = make(tmp_path, replies)
    ask(engine, request([]))
    (call,) = calls(tmp_path)
    step = call["step"]
    first = first_messages()
    # The step's prompt keys are the first request's.
    assert step["prompt"] == [{"role": r, "content": c} for r, c in pairs(first)]
    assert step["prompt_sha256"] == messages_sha256(first)
    assert step["prompt_bytes"] == nbytes(first)
    attempts = step["attempts"]
    assert [a["attempt"] for a in attempts] == [1, 2, 3]
    # The reply keys are the last attempt's.
    for key in ("model", "candidate", "kind", "issue_codes", "validation"):
        assert step[key] == attempts[2][key], key
    assert step["candidate"] == valid_first() and step["issue_codes"] == []

    lines_1 = ["- CONTENT_PARSE_FAILURE at $: malformed JSON"]
    lines_2 = literal_lines()
    for index, attempt in enumerate(attempts):
        sent = source.asked[index][1]
        assert STAMP_RE.match(attempt["requested_at"]), attempt["requested_at"]
        assert attempt["prompt_sha256"] == messages_sha256(sent)
        assert attempt["prompt_bytes"] == nbytes(sent)
        assert attempt["added_messages"] == [
            {"role": m.role, "content": m.content} for m in sent[2:]]
        assert set(attempt["model"]) == MODEL_KEYS
        assert attempt["model"]["raw_text"] == replies[index].raw_text
        assert attempt["model"]["prompt_tokens"] == replies[index].prompt_tokens
        assert attempt["model"]["completion_tokens"] == replies[index].completion_tokens
        assert attempt["model"]["latency_ms"] == replies[index].latency_ms

    one, two, three = attempts
    assert one["added_messages"] == []
    assert two["added_messages"] == [
        {"role": "assistant", "content": bad_text},
        {"role": "user", "content": spec_repair_message(lines_1)}]
    assert three["added_messages"] == [
        {"role": "assistant", "content": replies[1].raw_text},
        {"role": "user", "content": spec_repair_message(lines_2)}]

    assert one["verdict"] == "step_parse_failure"
    assert one["refusal_code"] == "CONTENT_PARSE_FAILURE" and one["report"] == lines_1
    for key in ("candidate", "kind", "issue_codes", "validation"):
        assert key not in one
    assert one["rewrite_request"]["prompt_bytes"] == nbytes(source.asked[1][1])
    assert one["rewrite_request"]["prompt_tokens_estimate"] == _estimate(4400, 12, lines_1)

    assert two["verdict"] == "step_invalid"
    assert two["refusal_code"] == "LITERAL_DOMAIN_UNKNOWN" and two["report"] == lines_2
    assert two["candidate"] == literal_refused() and two["kind"] == "continue"
    assert two["issue_codes"][0] == "LITERAL_DOMAIN_UNKNOWN"
    assert [line.split(" ")[1] for line in lines_2
            if line.startswith("- ")] == two["issue_codes"]
    assert set(two["validation"]) == VALIDATION_KEYS
    assert two["validation"]["valid"] is False and two["validation"]["layer"] == "validation"
    assert two["validation"]["contract_errors"] == []
    assert two["validation"]["contract_error_count"] == 0
    assert two["rewrite_request"]["prompt_bytes"] == nbytes(source.asked[2][1])
    # Estimated from the first request's prompt tokens, not the second's.
    assert two["rewrite_request"]["prompt_tokens_estimate"] == _estimate(4400, 800, lines_2)

    assert three["verdict"] == "accepted" and three["report"] is None
    assert "refusal_code" not in three and "rewrite_request" not in three
    assert set(three["validation"]) == VALIDATION_KEYS and three["validation"]["valid"]

    assert step["outcome"] == "emitted" and step["rewrite_stop"] is None
    assert [a["outcome"] for a in attempts] == [
        "step_parse_failure", "step_invalid", "emitted"]
    assert_step_ends_as_its_last_attempt(step)
    trajectory = summary(tmp_path)
    assert trajectory["max_rewrites"] == 2
    assert trajectory["rewrite_start_limit_seconds"] == SPEC_START_LIMIT
    assert isinstance(trajectory["repair_version"], str) and trajectory["repair_version"]
    assert trajectory["steps"][0]["attempts"] == 3
    assert trajectory["steps"][0]["rewrite_stop"] is None


def test_a_schema_failure_records_its_contract_errors(tmp_path: Path) -> None:
    engine, _source = make(tmp_path, [parsed(schema_refused()), parsed(valid_first())])
    ask(engine, request([]))
    one = calls(tmp_path)[0]["step"]["attempts"][0]
    assert one["validation"]["contract_errors"] == [
        {"loc": "surprise", "type": "extra_forbidden", "msg": "Extra inputs are not permitted"}]
    assert one["validation"]["contract_error_count"] == 1


def test_each_model_call_finds_the_earlier_attempts_on_disk(tmp_path: Path) -> None:
    seen: list[dict] = []

    def snapshot(number: int) -> None:
        seen.append(json.loads((tmp_path / "t1" / "call-001.json").read_text("utf-8")))

    replies = [parsed(literal_refused()), parsed(schema_refused()), parsed(valid_first())]
    engine, _source = make(tmp_path, replies, on_call=snapshot)
    ask(engine, request([]))
    assert len(seen) == 3
    for number, call in enumerate(seen, start=1):
        attempts = call["step"]["attempts"]
        assert call["state"] == "reply_requested"
        assert len(attempts) == number
        assert "model" not in attempts[-1]
        assert all("model" in a and "verdict" in a for a in attempts[:-1])
        # An earlier attempt was asked again, so its outcome is its verdict.
        assert all(a["outcome"] == a["verdict"] for a in attempts[:-1])
        assert "outcome" not in attempts[-1]


def test_an_interrupted_rewrite_leaves_the_earlier_attempts_on_disk(tmp_path: Path) -> None:
    replies = [parsed(literal_refused()), SystemExit(0)]  # what SIGTERM does
    engine, source = make(tmp_path, replies)
    with pytest.raises(SystemExit):
        ask(engine, request([]))
    assert source.calls == 2
    (call,) = calls(tmp_path)
    assert call["state"] == "reply_requested" and "reply" not in call
    one, two = call["step"]["attempts"]
    assert one["verdict"] == "step_invalid" and one["model"]["raw_text"] == \
        replies[0].raw_text
    assert one["report"] == literal_lines()
    assert "rewrite_request" in one and "validation" in one
    assert one["outcome"] == "step_invalid"
    assert two["attempt"] == 2 and "model" not in two and "verdict" not in two
    assert "outcome" not in two  # the call was never answered
    assert two["added_messages"][0] == {"role": "assistant", "content": replies[0].raw_text}
    trajectory = summary(tmp_path)
    assert trajectory["steps"][0]["attempts"] == 2
    assert trajectory["adapter_stop_reason"] is None


# -- chain4: the seed of a rewrite (RELEASE-SPEC-chain4 items 1, 2) --------------

def _asked_seeds(source: Replies) -> list[int]:
    return [seed for _step, _messages, seed in source.asked]


def _recorded_seeds(step: dict) -> list[int]:
    return [attempt["seed"] for attempt in step["attempts"]]


def test_with_a_rewrite_seed_three_refusals_ask_two_rewrites_with_it(
        tmp_path: Path) -> None:
    replies = [parsed(literal_refused()), parsed(schema_refused()),
               parsed(outputs_refused()), parsed(valid_first())]
    engine, source = make(tmp_path, replies, rewrite_seed=REWRITE_SEED)
    assert ask(engine, request([])) == {"next": "STOP"}
    assert _asked_seeds(source) == [SEED, REWRITE_SEED, REWRITE_SEED]
    step = calls(tmp_path)[0]["step"]
    # Each attempt records the seed it was asked with, not the setting.
    assert _recorded_seeds(step) == [SEED, REWRITE_SEED, REWRITE_SEED]
    assert step["rewrite_stop"] == "limit"


def test_with_a_rewrite_seed_the_next_step_starts_with_the_trajectory_s_seed(
        tmp_path: Path) -> None:
    replies = [parsed(literal_refused()), parsed(valid_first()),
               parsed(final_second())]
    engine, source = make(tmp_path, replies, seed=1, rewrite_seed=REWRITE_SEED)
    assert ask(engine, request([]))["next"] == "subgraph"
    assert _asked_seeds(source) == [1, REWRITE_SEED]
    assert ask(engine, request(["s1_feb_ohlc"], OBSERVATION_1))["next"] == "subgraph"
    assert source.asked[2][0] == 2
    assert _asked_seeds(source) == [1, REWRITE_SEED, 1]
    first, second = (call["step"] for call in calls(tmp_path)[:2])
    assert _recorded_seeds(first) == [1, REWRITE_SEED]
    assert _recorded_seeds(second) == [1]


def test_without_a_rewrite_seed_every_attempt_keeps_the_trajectory_s_seed(
        tmp_path: Path) -> None:
    # Chain3's behaviour, now recorded.
    replies = [parsed(literal_refused()), parsed(schema_refused()),
               parsed(outputs_refused()), parsed(valid_first())]
    engine, source = make(tmp_path, replies)
    assert ask(engine, request([])) == {"next": "STOP"}
    assert _asked_seeds(source) == [SEED, SEED, SEED]
    assert _recorded_seeds(calls(tmp_path)[0]["step"]) == [SEED, SEED, SEED]


@pytest.mark.parametrize("rewrite_seed", [None, REWRITE_SEED, 0])
def test_trajectory_json_records_the_rewrite_seed(tmp_path: Path, rewrite_seed) -> None:
    engine, _source = make(tmp_path, [parsed(valid_first())], rewrite_seed=rewrite_seed)
    ask(engine, request([]))
    trajectory = summary(tmp_path)
    assert trajectory["rewrite_seed"] == rewrite_seed
    if rewrite_seed is not None:
        assert type(trajectory["rewrite_seed"]) is int
    assert trajectory["seed"] == SEED


def test_with_a_rewrite_seed_a_first_rewrite_equal_to_the_first_reply_stops(
        tmp_path: Path) -> None:
    # The seeds differ, but the next request would carry the same messages and
    # the same rewrite seed as this one, so asking again would repeat it.
    text = json.dumps(literal_refused(), indent=2)
    replies = [parsed(literal_refused(), text), parsed(literal_refused(), text),
               parsed(valid_first())]
    engine, source = make(tmp_path, replies, rewrite_seed=REWRITE_SEED)
    assert ask(engine, request([])) == {"next": "STOP"}
    assert _asked_seeds(source) == [SEED, REWRITE_SEED]
    step = calls(tmp_path)[0]["step"]
    assert step["rewrite_stop"] == "identical" and step["outcome"] == "step_invalid"
    assert _recorded_seeds(step) == [SEED, REWRITE_SEED]


def test_with_a_rewrite_seed_a_second_rewrite_equal_to_the_first_ends_at_the_limit(
        tmp_path: Path) -> None:
    # Both rewrites are asked with the rewrite seed. A second one that repeats
    # the first is the step's last attempt in any case: the limit of two is
    # looked at before the comparison, so the step records "limit".
    text_a = json.dumps(literal_refused(), indent=2)
    text_b = json.dumps(literal_refused(), indent=1)
    replies = [parsed(literal_refused(), text_a), parsed(literal_refused(), text_b),
               parsed(literal_refused(), text_b), parsed(valid_first())]
    engine, source = make(tmp_path, replies, rewrite_seed=REWRITE_SEED)
    assert ask(engine, request([])) == {"next": "STOP"}
    assert _asked_seeds(source) == [SEED, REWRITE_SEED, REWRITE_SEED]
    step = calls(tmp_path)[0]["step"]
    assert step["rewrite_stop"] == "limit" and step["outcome"] == "step_invalid"
    assert _recorded_seeds(step) == [SEED, REWRITE_SEED, REWRITE_SEED]
    assert step["attempts"][2]["model"]["raw_text"] == step["attempts"][1]["model"]["raw_text"]


@pytest.mark.parametrize("value", [-1, True, False, 67.0, "67"])
def test_engine_refuses_a_rewrite_seed_that_is_not_a_non_negative_integer(
        tmp_path: Path, value) -> None:
    pack = require_pack()
    trajectory = Trajectory("t1", pack.cases[SCRIPTED], SEED, "model",
                            Replies([], Clock()))
    with pytest.raises(ValueError):
        Engine(pack, {"t1": trajectory}, tmp_path, rewrite_seed=value)


def test_the_parser_reads_the_rewrite_seed() -> None:
    fixed = ["--pack-dir", "p", "--trajectories", "t.json", "--record-dir", "r",
             "--token-file", "k", "--port-file", "port"]
    assert build_parser().parse_args(fixed).rewrite_seed is None
    assert build_parser().parse_args(fixed + ["--rewrite-seed", "67"]).rewrite_seed == 67


def test_a_negative_rewrite_seed_is_refused(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as caught:
        main(["--pack-dir", str(tmp_path), "--trajectories", str(tmp_path / "t.json"),
              "--record-dir", str(tmp_path / "r"), "--token-file", str(tmp_path / "k"),
              "--port-file", str(tmp_path / "p"), "--rewrite-seed", "-1"])
    assert caught.value.code == 2
    assert not (tmp_path / "r").exists()


# -- C8: with max_rewrites 0, today's records plus added keys only ----------------

OLD_CALL_KEYS = {"adapter_stop_detail", "adapter_stop_reason", "available_nodes", "call",
                 "case_id", "observation", "received_at", "reply", "request",
                 "request_sha256", "seed", "state", "step", "trajectory_id"}
OLD_EMITTED_STEP_KEYS = {"candidate", "compiled", "execution", "issue_codes", "kind",
                         "model", "observed", "observed_rows", "op_ids", "outcome", "prompt",
                         "prompt_bytes", "prompt_sha256", "step_index", "validation"}
OLD_VALIDATION_KEYS = {"issues", "layer", "valid"}
OLD_TRAJECTORY_KEYS = {"adapter_stop_detail", "adapter_stop_reason", "case_id",
                       "compiler_version", "mode", "planner_calls", "prompt_version", "seed",
                       "step_budget", "steps", "trajectory_id"}
OLD_TRAJECTORY_STEP_KEYS = {"issue_codes", "kind", "observed", "observed_rows", "op_ids",
                            "outcome", "step_index"}
ADDED_STEP_KEYS = {"attempts", "rewrite_stop"}
ADDED_VALIDATION_KEYS = {"contract_errors", "contract_error_count"}
ADDED_TRAJECTORY_KEYS = {"max_rewrites", "rewrite_start_limit_seconds", "repair_version"}
# Release chain4: the trajectory records its rewrite seed, each attempt its seed.
CHAIN4_TRAJECTORY_KEYS = {"rewrite_seed"}
CHAIN4_ATTEMPT_KEYS = {"seed"}


def _scripted_bodies() -> list[dict]:
    return [request([]), request(["s1_feb_ohlc"], OBSERVATION_1),
            request(["s1_feb_ohlc", "s2_r1", "s2_r2"], "rows=4\npreview=[]", tag="3")]


def _run_scripted(directory: Path, bodies: list[dict], trajectory_id: str) -> None:
    pack = require_pack()
    trajectory = Trajectory(trajectory_id, pack.cases[SCRIPTED], 0, "scripted",
                            ScriptedReplies(scripted_steps()))
    engine = Engine(pack, {trajectory_id: trajectory}, directory)
    for body in bodies:
        engine.handle(trajectory_id, body, json.dumps(body).encode("utf-8"))


def test_with_no_rewrite_a_scripted_trajectory_only_gains_keys(tmp_path: Path) -> None:
    _run_scripted(tmp_path, _scripted_bodies(), "scripted")
    records = calls(tmp_path, "scripted")
    assert len(records) == 3
    for call in records:
        assert set(call) == OLD_CALL_KEYS
    for call in records[:2]:
        step = call["step"]
        assert set(step) == OLD_EMITTED_STEP_KEYS | ADDED_STEP_KEYS
        assert set(step["validation"]) == OLD_VALIDATION_KEYS | ADDED_VALIDATION_KEYS
        assert step["validation"]["contract_errors"] == []
        assert step["validation"]["contract_error_count"] == 0
        assert step["rewrite_stop"] is None
        (attempt,) = step["attempts"]
        assert attempt["verdict"] == "accepted" and attempt["added_messages"] == []
        assert attempt["outcome"] == step["outcome"] == "emitted"
        assert attempt["model"] == step["model"] and attempt["candidate"] == step["candidate"]
        assert attempt["prompt_sha256"] == step["prompt_sha256"]
        # Chain4: the one attempt records the trajectory's seed.
        assert CHAIN4_ATTEMPT_KEYS <= set(attempt)
        assert attempt["seed"] == call["seed"] == 0
    assert records[2]["step"] is None
    trajectory = summary(tmp_path, "scripted")
    assert set(trajectory) == (OLD_TRAJECTORY_KEYS | ADDED_TRAJECTORY_KEYS
                               | CHAIN4_TRAJECTORY_KEYS)
    assert trajectory["max_rewrites"] == 0
    assert trajectory["rewrite_seed"] is None and trajectory["seed"] == 0
    for entry in trajectory["steps"]:
        assert set(entry) == OLD_TRAJECTORY_STEP_KEYS | ADDED_STEP_KEYS
        assert entry["attempts"] == 1 and entry["rewrite_stop"] is None


# -- C11: the flags of the run script ---------------------------------------------

def _joined(text: str) -> str:
    return text.replace("\\\n", " ")


def _script_flags() -> tuple[list[str], list[str], list[str], dict[str, str]]:
    """The adapter flags chain-run.sh passes: the fixed ones of start_adapter,
    the model phase's and the scripted phase's; and the script's variables."""

    script = (STACK / "chain-run.sh").read_text("utf-8")
    variables = dict(re.findall(r"^([a-z_]+)=([0-9]+)$", script, re.M))
    body = re.search(r"^start_adapter\(\) \{\n(.*?)^\}", script, re.M | re.S).group(1)
    command = re.search(r"-m analytics_agent\.chain\.adapter(.*?)\"\$@\"",
                        _joined(body), re.S).group(1)
    fixed = shlex.split(command)
    # Chain8: the model phase is run_model_pass, which starts the adapter on
    # its first argument and adds text_args, empty unless the text node runs.
    model = re.search(r'start_adapter "\$1"(.*?); then',
                      _joined(script), re.S).group(1)
    model = model.replace('${text_args[@]+"${text_args[@]}"}', " ")
    # Chain9: run_model_pass also adds $(memory_args), which prints nothing
    # unless the memory switch is set and a pool was built.
    model = model.replace("$(memory_args)", " ")
    # Chain12: run_model_pass alone adds the thinking arguments.
    model = model.replace('${model_thinking_args[@]+"${model_thinking_args[@]}"}', " ")
    scripted = re.search(r'start_adapter "\$chain_dir/plan-scripted\.json"(.*?); then',
                         _joined(script), re.S).group(1)
    return fixed, shlex.split(model), shlex.split(scripted), variables


def _resolved(tokens: list[str], variables: dict[str, str]) -> list[str]:
    out = []
    for token in tokens:
        if token.startswith("$") and token[1:] in variables:
            out.append(variables[token[1:]])  # a number the script sets itself
        elif token.startswith("$"):
            out.append("/placeholder/" + token.strip("$").replace("/", "_"))
        else:
            out.append(token)
    return out


def test_the_run_script_s_flags_are_accepted() -> None:
    fixed, model, scripted, variables = _script_flags()
    flags = [t for t in fixed + model if t.startswith("--")]
    assert "--pack-dir" in flags and "--port-file" in flags
    assert "--max-rewrites" in flags and "--rewrite-start-limit" in flags
    assert "--local-http-config" in flags and "--serving-manifest" in flags
    # Chain4: only the model phase passes the rewrite seed, as the script's variable.
    assert "--rewrite-seed" in model
    assert model[model.index("--rewrite-seed") + 1] == "$rewrite_seed"
    assert variables["rewrite_seed"] == "67"
    # The start limit is the script's variable, beside the 300 s of one call.
    assert model[model.index("--rewrite-start-limit") + 1] == "$rewrite_start_limit_seconds"
    assert variables["rewrite_start_limit_seconds"] == "540"
    assert variables["call_deadline_seconds"] == "300"
    args = build_parser().parse_args(_resolved(fixed + model, variables))
    # Chain5: the model phase allows four rewrites (two in chain3 and chain4).
    assert args.max_rewrites == 4
    assert args.rewrite_start_limit == 540.0
    assert args.rewrite_seed == 67
    # The scripted phase passes no rewrite flag and runs with the defaults.
    assert scripted == []
    plain = build_parser().parse_args(_resolved(fixed + scripted, variables))
    assert plain.max_rewrites == 0 and plain.rewrite_start_limit == 540.0
    assert plain.rewrite_seed is None
    # Chain9: the model phase alone carries $(memory_args). With the switch
    # unset the command line is the one above, memory off; after a pool build
    # it gains the two options chain-memory-lib.sh prints.
    script = _joined((STACK / "chain-run.sh").read_text("utf-8"))
    assert script.count("$(memory_args)") == 1
    assert "$(memory_args)" in re.search(r'start_adapter "\$1"(.*?); then',
                                         script, re.S).group(1)
    assert args.memory == "off" and args.memory_store is None
    assert plain.memory == "off" and plain.memory_store is None
    lib = (STACK / "chain-memory-lib.sh").read_text("utf-8")
    printed = re.findall(r"""printf '%s\\n' "(--memory [^"]*)\"""", lib)
    assert len(printed) == 1
    with_memory = build_parser().parse_args(
        _resolved(fixed + model + shlex.split(printed[0]), variables))
    assert with_memory.memory == "on"
    assert with_memory.memory_store == Path("/placeholder/chain_dir_memory_pool.sqlite")


def test_the_start_limit_and_one_call_end_below_the_planner_timeout() -> None:
    _fixed, _model, _scripted, variables = _script_flags()
    yaml_text = (STACK / "chain-trajectory.yaml").read_text("utf-8")
    api = re.search(r"^  api:\n((?:    .*\n)+)", yaml_text, re.M).group(1)
    timeout = float(re.search(r"^    timeout_sec: ([0-9.]+)$", api, re.M).group(1))
    assert timeout == 900.0
    assert (float(variables["rewrite_start_limit_seconds"])
            + float(variables["call_deadline_seconds"])) < timeout


# -- chain7: a reply that repeats an earlier, not adjacent, reply ---------------

def _texts(*keys: str) -> list:
    """Refused replies by letter; equal letters are byte-identical texts."""

    made = {"A": parsed(literal_refused(), json.dumps(literal_refused(), indent=2)),
            "B": parsed(schema_refused()),
            "C": parsed(outputs_refused()),
            "D": parsed(literal_refused(), json.dumps(literal_refused(), indent=1))}
    return [copy.deepcopy(made[key]) for key in keys]


# A fifth reply is the last one under a limit of four in any case: the limit is
# looked at first (see below).
@pytest.mark.parametrize("letters, repeat_of", [("ABA", 1), ("ABCB", 2), ("ABCA", 1)])
def test_a_reply_equal_to_an_earlier_not_adjacent_reply_stops_with_repeat(
        tmp_path: Path, letters: str, repeat_of: int) -> None:
    replies = _texts(*letters) + [parsed(valid_first())]
    engine, source = make(tmp_path, replies, max_rewrites=4, rewrite_seed=REWRITE_SEED)
    assert ask(engine, request([])) == {"next": "STOP"}
    assert source.calls == len(letters)  # the repeated request is never sent
    step = calls(tmp_path)[0]["step"]
    assert step["rewrite_stop"] == "repeat"
    last = step["attempts"][-1]
    assert last["repeat_of"] == repeat_of
    assert last["model"]["raw_text"] == step["attempts"][repeat_of - 1]["model"]["raw_text"]
    assert "rewrite_request" not in last
    assert all("repeat_of" not in a for a in step["attempts"][:-1])
    assert_step_ends_as_its_last_attempt(step)
    assert summary(tmp_path)["steps"][0]["rewrite_stop"] == "repeat"
    assert summary(tmp_path)["adapter_stop_reason"] == step["outcome"]


def test_a_reply_equal_to_the_one_before_still_stops_as_identical(tmp_path: Path) -> None:
    # A also appears earlier, but the reply just before is the one it repeats.
    replies = _texts("A", "B", "B") + [parsed(valid_first())]
    engine, source = make(tmp_path, replies, max_rewrites=4)
    assert ask(engine, request([])) == {"next": "STOP"}
    assert source.calls == 3
    step = calls(tmp_path)[0]["step"]
    assert step["rewrite_stop"] == "identical"
    assert all("repeat_of" not in a for a in step["attempts"])
    replies = _texts("A", "B", "A", "A") + [parsed(valid_first())]
    engine, source = make(tmp_path / "two", replies, max_rewrites=4)
    assert ask(engine, request([])) == {"next": "STOP"}
    # The third reply repeats the first, so the step stops there already.
    assert source.calls == 3
    assert calls(tmp_path / "two")[0]["step"]["rewrite_stop"] == "repeat"


def test_the_limit_is_looked_at_before_a_repeat(tmp_path: Path) -> None:
    replies = _texts("A", "B", "A") + [parsed(valid_first())]
    engine, source = make(tmp_path, replies, max_rewrites=2)
    assert ask(engine, request([])) == {"next": "STOP"}
    assert source.calls == 3
    step = calls(tmp_path)[0]["step"]
    assert step["rewrite_stop"] == "limit"
    assert all("repeat_of" not in a for a in step["attempts"])


def test_a_reply_that_differs_from_every_earlier_one_by_a_byte_is_asked_again(
        tmp_path: Path) -> None:
    first = json.dumps(literal_refused(), indent=2)
    replies = [parsed(literal_refused(), first), parsed(schema_refused()),
               parsed(literal_refused(), first + " "), parsed(valid_first())]
    engine, source = make(tmp_path, replies, max_rewrites=4)
    assert ask(engine, request([]))["next"] == "subgraph"
    assert source.calls == 4


# -- chain12: the thinking switch ------------------------------------------------

def test_thinking_estimate_counts_the_text_not_the_reasoning(tmp_path: Path) -> None:
    text = json.dumps(literal_refused(), indent=2)
    reply = parsed(literal_refused(), text, prompt_tokens=4400, completion_tokens=9000)
    off_dir = tmp_path / "off"
    engine, source = make(off_dir, [reply])
    assert ask(engine, request([])) == {"next": "STOP"}
    assert source.calls == 1
    step = calls(off_dir)[0]["step"]
    assert step["rewrite_stop"] == "prompt_tokens"
    on_dir = tmp_path / "on"
    engine, source = make(on_dir, [reply, parsed(valid_first())], thinking=True)
    assert ask(engine, request([]))["next"] == "subgraph"
    assert source.calls == 2
    step = calls(on_dir)[0]["step"]
    estimate = step["attempts"][0]["rewrite_request"]["prompt_tokens_estimate"]
    assert 4400 < estimate <= SPEC_MAX_PROMPT_TOKENS
    assert step["attempts"][1]["prompt_bytes"] > 0


def test_the_thinking_summary_key_is_only_written_with_the_option(tmp_path: Path) -> None:
    make(tmp_path / "off", [parsed(valid_first())])
    # The factory's engine is inside make(); write one reply with it here.
    engine, _source = make(tmp_path / "off2", [parsed(valid_first())])
    ask(engine, request([]))
    assert "thinking" not in summary(tmp_path / "off2")
    engine, _source = make(tmp_path / "on", [parsed(valid_first())], thinking=True)
    ask(engine, request([]))
    assert summary(tmp_path / "on")["thinking"] is True


def test_a_length_stop_with_no_content_is_a_parse_failure_without_a_rewrite(
        tmp_path: Path) -> None:
    reply = failed("CONTENT_NOT_STRING", "content_parse", None,
                   completion_tokens=9000, finish_reason="length")
    engine, source = make(tmp_path, [reply], thinking=True)
    assert ask(engine, request([])) == {"next": "STOP"}
    assert source.calls == 1
    step = calls(tmp_path)[0]["step"]
    assert step["outcome"] == "step_parse_failure"
    assert len(step["attempts"]) == 1
    assert step["model"]["finish_reason"] == "length"


def test_an_empty_stop_with_no_content_is_a_parse_failure_without_a_rewrite(
        tmp_path: Path) -> None:
    reply = failed("CONTENT_PARSE_FAILURE", "content_parse", "",
                   completion_tokens=12, finish_reason="stop")
    engine, source = make(tmp_path, [reply], thinking=True)
    assert ask(engine, request([])) == {"next": "STOP"}
    assert source.calls == 1
    step = calls(tmp_path)[0]["step"]
    assert step["outcome"] == "step_parse_failure"
    assert len(step["attempts"]) == 1
    assert step["model"]["finish_reason"] == "stop"
