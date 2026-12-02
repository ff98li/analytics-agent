"""chain-summary.py: the reply counts and the request pairing (release chain2),
the attempts and the rewrite counts (release chain3), the seeds (release chain4).

The offline check runs scripted trajectories only, so the counts over model
replies and the pairing with the vLLM request log are exercised here, on a
small evidence directory written by hand in the layout chain-run.sh leaves.
"""

from __future__ import annotations

import glob
import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "soc" / "stack" / "chain-summary.py"


def script_module() -> Any:
    spec = importlib.util.spec_from_file_location("chain_summary_script", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
DAY = "2026-11-11T"
ZONE = "+0800"
FRAME = json.dumps({"a": {"0": 1}})


def plan(continuation: str, nodes: list[dict[str, Any]]) -> dict[str, Any]:
    return {"disposition": "generate", "continuation": continuation, "nodes": nodes,
            "materialize": [], "outputs": []}


def scan(node_id: str, table: str) -> dict[str, Any]:
    return {"node_id": node_id, "op": "scan", "inputs": [],
            "params": {"op": "scan", "table": table}}


FIRST = json.dumps(plan("continue", [scan("n1", "demo.t")]))
READS = json.dumps(plan("final", [scan("m", "chain.s1_x")]))
REFS = json.dumps(plan("final", [{"node_id": "n2", "op": "sort", "inputs": ["n1"],
                                  "params": {"op": "sort"}}]))
WRAPPED = json.dumps({"output_contract": plan("continue", [scan("n1", "demo.t")])})
WRAPPED_READS = json.dumps({"output_contract": plan("final", [scan("m", "chain.s1_x")])})
# Another outer key, and a rename map that writes one key twice (not strict JSON).
WRAPPED_TWICE = ('{"plan": {"disposition": "generate", "nodes": [{"node_id": "p", '
                 '"op": "project", "inputs": ["s"], "params": {"op": "project", '
                 '"rename": {"a": "x", "a": "y"}}}]}}')


class Evidence:
    """One evidence directory; ``model`` and ``emit`` describe a planner call."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.plan: list[dict[str, Any]] = []
        self.state: dict[str, Any] = {}
        self.lines: list[str] = ["(APIServer pid=1) INFO 11-11 09:59:00 [api_server.py:1] ready"]

    def write(self, relative: str, payload: Any) -> None:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), "utf-8")

    def request_line(self, clock: str, seed: int | None = None, kind: str = "planner") -> None:
        params = "n=1" if seed is None else "n=1, top_p=0.8, seed=%d, stop=[]" % seed
        # A planner request as vLLM prints it (chain8 pairs only these): 8192
        # tokens and JSON output; a text request: 1024 tokens, no JSON output.
        params += {
            "planner": ", max_tokens=8192, structured_outputs=StructuredOutputsParams("
                       "json=None, json_object=True, structural_tag=None)",
            "text": ", max_tokens=1024, structured_outputs=None",
            "unclassified": ", max_tokens=512",
        }[kind]
        self.lines.append("(APIServer pid=1) INFO 11-11 %s [request_logger.py:63] Received "
                          "request chatcmpl-x: params: SamplingParams(%s)" % (clock, params))

    def trajectory(self, name: str, calls: list[dict[str, Any]], stop: str | None, *,
                   mode: str = "model", runner: str = "finished",
                   max_rewrites: int | None = None, rewrite_seed: int | None = None) -> None:
        self.plan.append({"id": name, "case_id": "case", "seed": 0, "mode": mode})
        self.state[name] = {"state": runner}
        replies = []
        children = []
        results = []
        steps = []
        for number, call in enumerate(calls, start=1):
            record: dict[str, Any] = {"call": number, "received_at": DAY + call["at"] + ZONE,
                                      "state": call.get("state", "answered"), "step": None}
            if "step" in call:
                op_ids = call.get("ops", [])
                step: dict[str, Any] = {"step_index": call["step"], "kind": call.get("kind"),
                                        "outcome": call.get("outcome"), "issue_codes": [],
                                        "op_ids": op_ids}
                if "model" in call:
                    step["model"] = {"mode": "scripted" if mode == "scripted" else "local_http",
                                     "ok": True, "phase": None, "error_code": None,
                                     "latency_ms": 2000, "prompt_tokens": 1,
                                     "completion_tokens": 1, "finish_reason": "stop",
                                     **call["model"]}
                if "attempts" in call:
                    # The chain3 layout: the step's reply keys repeat the last attempt.
                    # An entry that is not an object is written as it is.
                    attempts = [{"attempt": n, "prompt_sha256": "p%d" % n, **entry}
                                if isinstance(entry, dict) else entry
                                for n, entry in enumerate(call["attempts"], start=1)]
                    for entry in attempts:
                        if isinstance(entry, dict) and "model" in entry:
                            entry["model"] = {
                                "mode": "scripted" if mode == "scripted" else "local_http",
                                "ok": True, "phase": None, "error_code": None,
                                "latency_ms": 2000, "prompt_tokens": 1,
                                "completion_tokens": 1, "finish_reason": "stop",
                                **entry["model"]}
                    step["attempts"] = attempts
                    step["prompt_sha256"] = "p1"
                    step["rewrite_stop"] = call.get("rewrite_stop")
                    if attempts and isinstance(attempts[-1], dict) and "model" in attempts[-1]:
                        step["model"] = attempts[-1]["model"]
                    if attempts and isinstance(attempts[-1], dict):
                        step["issue_codes"] = attempts[-1].get("issue_codes", [])
                    step.update(call.get("step_keys", {}))
                record["step"] = step
                steps.append({"step_index": call["step"], "observed": bool(op_ids),
                              "observed_rows": 1 if op_ids else None})
                if "attempts" in call:
                    steps[-1]["attempts"] = len(call["attempts"])  # a count, as the adapter writes
            if record["state"] == "answered":
                ops = [{"id": op} for op in call.get("ops", [])]
                record["reply"] = {"next": "subgraph", "ops": ops} if ops else {"next": "STOP"}
                replies.append(record["reply"])
                if ops:
                    position = len(children) + 1
                    child = "c%d-%s" % (position, name)
                    children.append(child)
                    self.write("trajectories/%s/child-%d-record.json" % (name, position), {
                        "ok": True, "data": {"job_id": child, "status": "completed",
                                             "parent_job_id": "p-" + name}})
                    self.write("trajectories/%s/child-%d-result.json" % (name, position), {
                        "ok": True, "data": {"result": {"outputs": {"round_%d" % position: {
                            "leaf_retrieval_round_%d_%s_7" % (position, op["id"]): [
                                json.dumps({"table": {"df": FRAME}, "rows": 1})]
                            for op in ops}}}}})
                    results.append({"retrieval_round_%d_%s_7" % (position, op["id"]):
                                    [{"df": FRAME}] for op in ops})
            self.write("adapter/%s/call-%03d.json" % (name, number), record)
        summary: dict[str, Any] = {
            "planner_calls": len(calls), "adapter_stop_reason": stop, "steps": steps}
        if max_rewrites is not None:
            summary["max_rewrites"] = max_rewrites
        if rewrite_seed is not None:
            summary["rewrite_seed"] = rewrite_seed
        self.write("adapter/%s/trajectory.json" % name, summary)
        if runner == "finished":
            self.write("trajectories/%s/parent-record.json" % name, {
                "ok": True, "data": {"job_id": "p-" + name, "status": "completed",
                                     "error": None, "child_job_ids": children}})
            self.write("trajectories/%s/parent-result.json" % name, {
                "ok": True, "data": {"result": {"outputs": {"round": {
                    "plan": replies, "results": results}}}}})

    def finish(self, log_file: bool = True) -> None:
        self.write("run-plan.json", {"trajectories": self.plan})
        self.write("run-state.json", self.state)
        if log_file:
            log = self.root / "vllm" / "vllm.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_text("\n".join(self.lines) + "\n", "utf-8")

    def summarize(self, log_file: bool = True) -> tuple[dict[str, Any], str]:
        self.finish(log_file)
        out = self.root / "summary.json"
        done = subprocess.run([sys.executable, str(SCRIPT), str(self.root), "--json", str(out)],
                              capture_output=True, text=True, check=True)
        return json.loads(out.read_text("utf-8")), done.stdout

    def change(self, relative: str, edit: Any) -> None:
        """Rewrite one written record through ``edit``, after ``trajectory``."""
        path = self.root / relative
        payload = json.loads(path.read_text("utf-8"))
        edit(payload)
        path.write_text(json.dumps(payload), "utf-8")


def check_run(root: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    """The run chain-run.sh makes; its exit status decides the job's."""
    return subprocess.run([sys.executable, str(SCRIPT), str(root), "--check-scripted", *extra],
                          capture_output=True, text=True)


def failed(step: int, at: str, text: str, **model: Any) -> dict[str, Any]:
    return {"at": at, "step": step, "outcome": "step_parse_failure",
            "model": {"raw_text": text, **model}}


def emitted(step: int, at: str, text: str, op: str, kind: str = "continue") -> dict[str, Any]:
    return {"at": at, "step": step, "kind": kind, "outcome": "emitted", "ops": [op],
            "model": {"raw_text": text}}


def base(root: Path, *, skip_line: str | None = None, extra_line: str | None = None) -> Evidence:
    """Nine trajectories; every model call that was sent has its request line."""

    evidence = Evidence(root)

    def sent(clock: str) -> None:
        if extra_line is not None and extra_line < clock and extra_line not in sent.done:
            sent.done.add(extra_line)
            evidence.request_line(extra_line)
        if clock != skip_line:
            evidence.request_line(clock)

    sent.done = set()  # type: ignore[attr-defined]
    # A scripted trajectory that scans a chain table and ends final: never counted.
    evidence.trajectory("scripted", [
        emitted(1, "10:00:00", FIRST, "s1_x"), emitted(2, "10:00:01", READS, "s2_r1", "final"),
        {"at": "10:00:02"}], "final", mode="scripted")
    evidence.trajectory("wrap", [failed(1, "10:00:05", WRAPPED, latency_ms=3000)],
                        "step_parse_failure")
    sent("10:00:05")
    # vLLM logs this one in the following second.
    evidence.trajectory("dupkey", [failed(1, "10:00:08", WRAPPED_TWICE, ok=False,
                                          phase="content_parse",
                                          error_code="CONTENT_PARSE_FAILURE")],
                        "step_parse_failure")
    sent("10:00:09")
    evidence.trajectory("reads", [
        emitted(1, "10:00:20", FIRST, "s1_x"), emitted(2, "10:00:30", READS, "s2_r1", "final"),
        {"at": "10:00:40"}], "final")
    sent("10:00:20")
    sent("10:00:30")
    evidence.trajectory("refs", [
        emitted(1, "10:00:50", FIRST, "s1_x"),
        {"at": "10:01:00", "step": 2, "kind": "final", "outcome": "step_invalid",
         "model": {"raw_text": REFS}}], "step_invalid")
    sent("10:00:50")
    sent("10:01:00")
    evidence.trajectory("wrapscan", [
        emitted(1, "10:01:10", FIRST, "s1_x"), failed(2, "10:01:20", WRAPPED_READS)],
        "step_parse_failure")
    sent("10:01:10")
    sent("10:01:20")
    # Two calls received in the same second.
    evidence.trajectory("prose", [failed(1, "10:01:30", "Sure, here is the plan.", ok=False,
                                         phase="content_parse", latency_ms=100)],
                        "step_parse_failure")
    sent("10:01:30")
    evidence.trajectory("noplan", [failed(1, "10:01:30", '{"answer": "none"}', latency_ms=100)],
                        "step_parse_failure")
    sent("10:01:30")
    # Refused before anything was sent: no reply text and no request line.
    evidence.trajectory("unsent", [
        {"at": "10:01:40", "step": 1, "outcome": "generation_failure",
         "model": {"raw_text": None, "ok": False, "phase": "pre_send",
                   "error_code": "PRE_SEND", "latency_ms": 3}}], "generation_failure")
    return evidence


def test_counts_cover_model_replies_only(tmp_path: Path) -> None:
    summary, text = base(tmp_path).summarize()
    assert summary["counts"] == {
        "model_trajectories": 8, "model_final": 1, "model_calls": 11, "model_replies": 10,
        "wrapped": 3, "wrapped_keys": {"output_contract": 2, "plan": 1},
        "unreadable": 1, "no_plan": 1, "later_step_replies": 3, "later_step_chain_scan": 2,
    }
    shapes = {(view["trajectory_id"], step["step_index"]):
              (step["reply_shape"], step["outer_key"], step["scans_chain_table"])
              for view in summary["trajectories"] for step in view["steps"]}
    assert shapes[("wrap", 1)] == ("wrapped", "output_contract", False)
    assert shapes[("dupkey", 1)] == ("wrapped", "plan", False)
    assert shapes[("reads", 2)] == ("plan", None, True)
    assert shapes[("refs", 2)] == ("plan", None, False)
    assert shapes[("wrapscan", 2)] == ("wrapped", "output_contract", True)
    assert shapes[("prose", 1)] == ("unreadable", None, False)
    assert shapes[("noplan", 1)] == ("no_plan", None, False)
    assert shapes[("unsent", 1)] == (None, None, None)
    outcomes = {view["trajectory_id"]: view["outcome"] for view in summary["trajectories"]}
    assert outcomes["scripted"] == "final" and outcomes["reads"] == "final"
    assert "replies wrapped in an outer key: 3 of 10 (output_contract x2, plan x1)" in text
    assert "later-step replies that scan a chain table: 2 of 3" in text
    assert "model trajectories that reached final: 1 of 8" in text
    assert "replies that are not a JSON object / carry no step plan: 1 / 1 of 10" in text
    assert "model calls without a reply text: 1 of 11" in text


def test_every_sent_call_pairs_with_one_request_line(tmp_path: Path) -> None:
    summary, text = base(tmp_path).summarize()
    assert summary["vllm_pairing"] == {
        "request_lines": 10, "paired": 10, "unpaired_lines": [], "model_calls": 10,
        "calls_missing_a_line": 0, "log_present": True}
    assert all(view["problems"] == [] for view in summary["trajectories"]), text
    requests = {view["trajectory_id"]: view.get("vllm_requests")
                for view in summary["trajectories"]}
    assert requests["scripted"] is None
    assert requests["reads"] == {"calls": 2, "paired": 2}
    assert requests["prose"] == {"calls": 1, "paired": 1}
    assert requests["noplan"] == {"calls": 1, "paired": 1}
    assert requests["unsent"] == {"calls": 0, "paired": 0}
    stamps = {(view["trajectory_id"], step["step_index"]): step.get("vllm_request_at")
              for view in summary["trajectories"] for step in view["steps"]}
    assert stamps[("dupkey", 1)] == "11-11 10:00:09"  # one second after it was received
    assert stamps[("unsent", 1)] is None
    assert "vllm request lines / paired with an adapter call: 10 / 10\n" in text


def test_a_missing_or_an_extra_request_line_is_reported(tmp_path: Path) -> None:
    summary, text = base(tmp_path / "missing", skip_line="10:01:00").summarize()
    problems = {view["trajectory_id"]: view["problems"] for view in summary["trajectories"]
                if view["problems"]}
    assert problems == {"refs": [
        "no vLLM request line for the model call of step 2 (received 2026-11-11T10:01:00+0800)"]}
    assert summary["vllm_pairing"]["calls_missing_a_line"] == 1
    assert summary["vllm_pairing"]["paired"] == 9  # the calls after it still pair
    assert "MISMATCH (lines without a call: none; calls without a line: 1)" in text

    summary, text = base(tmp_path / "extra", extra_line="10:00:45").summarize()
    assert summary["vllm_pairing"] == {
        "request_lines": 11, "paired": 10, "unpaired_lines": ["11-11 10:00:45"],
        "model_calls": 10, "calls_missing_a_line": 0, "log_present": True}
    assert all(view["problems"] == [] for view in summary["trajectories"])
    assert "MISMATCH (lines without a call: 11-11 10:00:45; calls without a line: 0)" in text


def test_an_interrupted_call_may_or_may_not_have_a_line(tmp_path: Path) -> None:
    for with_line in (True, False):
        evidence = base(tmp_path / str(with_line))
        evidence.trajectory("cut", [{"at": "10:02:00", "step": 1, "state": "reply_requested"}],
                            None, runner="interrupted")
        if with_line:
            evidence.request_line("10:02:01")
        summary, _text = evidence.summarize()
        cut = summary["trajectories"][-1]
        assert cut["outcome"] == "interrupted" and cut["problems"] == []
        assert cut["steps"][0]["mode"] == "in_flight"
        assert cut["vllm_requests"] == {"calls": 1, "paired": 1 if with_line else 0}
        assert summary["vllm_pairing"]["unpaired_lines"] == []
        # A trajectory that did not run is left out of the counts (chain3).
        assert summary["counts"]["model_calls"] == 11
        assert summary["counts"]["model_replies"] == 10


def test_a_missing_request_log_is_reported_when_model_calls_exist(tmp_path: Path) -> None:
    summary, text = base(tmp_path).summarize(log_file=False)
    pairing = summary["vllm_pairing"]
    assert pairing["log_present"] is False and pairing["request_lines"] == 0
    assert pairing["model_calls"] == 10 and pairing["calls_missing_a_line"] == 10
    lacking = {view["trajectory_id"]: len(view["problems"]) for view in summary["trajectories"]}
    assert lacking == {"scripted": 0, "wrap": 1, "dupkey": 1, "reads": 2, "refs": 2,
                       "wrapscan": 2, "prose": 1, "noplan": 1, "unsent": 0}
    assert "0 / 0  (no vllm.log)  MISMATCH" in text
    # Before any model call the absent log is not a finding and prints no line.
    quiet = Evidence(tmp_path / "quiet")
    quiet.trajectory("scripted", [
        emitted(1, "10:00:00", FIRST, "s1_x"), emitted(2, "10:00:01", READS, "s2_r1", "final"),
        {"at": "10:00:02"}], "final", mode="scripted")
    quiet.trajectory("later", [], None, runner="not_started")
    summary, text = quiet.summarize(log_file=False)
    assert summary["vllm_pairing"]["model_calls"] == 0 and "vllm request lines" not in text
    assert all(view["problems"] == [] for view in summary["trajectories"])


def one_call(evidence: Evidence, name: str, at: str, **model: Any) -> None:
    evidence.trajectory(name, [failed(1, at, WRAPPED, **model)], "step_parse_failure")


def test_pairing_bounds(tmp_path: Path) -> None:
    # A request logged five seconds after the planner call was received, by a
    # model call that itself took 100 ms: still this call's line, because the
    # next call came later.
    slow = Evidence(tmp_path / "slow")
    one_call(slow, "a", "10:00:00", latency_ms=100)
    slow.request_line("10:00:05")
    one_call(slow, "b", "10:00:20")
    slow.request_line("10:00:20")
    summary, _text = slow.summarize()
    assert summary["vllm_pairing"]["paired"] == 2
    assert all(view["problems"] == [] for view in summary["trajectories"])

    # The whole-call deadline says body_read wherever it fires, so its call may
    # have no line; a read timeout was certainly sent and must have one.
    for code, expected in (("DEADLINE_EXCEEDED", 0), ("SOCKET_TIMEOUT", 1)):
        late = Evidence(tmp_path / code)
        one_call(late, "a", "10:00:00", raw_text=None, ok=False, phase="body_read",
                 error_code=code, latency_ms=300000)
        one_call(late, "b", "10:06:00")
        late.request_line("10:06:00")
        summary, _text = late.summarize()
        problems = {view["trajectory_id"]: view["problems"] for view in summary["trajectories"]}
        assert len(problems["a"]) == expected and problems["b"] == []
        assert summary["vllm_pairing"]["paired"] == 1
        assert summary["vllm_pairing"]["calls_missing_a_line"] == expected

    # An interrupted call that is not the last one does not take a later call's line.
    cut = Evidence(tmp_path / "cut")
    cut.trajectory("a", [{"at": "10:00:00", "step": 1, "state": "reply_requested"}], None,
                   runner="interrupted")
    one_call(cut, "b", "10:00:30")
    cut.request_line("10:00:30")
    summary, _text = cut.summarize()
    requests = {view["trajectory_id"]: view["vllm_requests"] for view in summary["trajectories"]}
    assert requests == {"a": {"calls": 1, "paired": 0}, "b": {"calls": 1, "paired": 1}}
    assert all(view["problems"] == [] for view in summary["trajectories"])


def test_odd_recorded_numbers_do_not_stop_the_summary(tmp_path: Path) -> None:
    odd = Evidence(tmp_path)
    one_call(odd, "a", "10:00:00", latency_ms="2000", prompt_tokens="12", completion_tokens=None)
    odd.request_line("10:00:00")
    one_call(odd, "b", "10:00:10", latency_ms=-5)
    odd.request_line("10:00:10")
    one_call(odd, "c", "10:00:20", latency_ms=float("inf"), prompt_tokens=float("nan"))
    odd.request_line("10:00:20")
    summary, text = odd.summarize()
    steps = {view["trajectory_id"]: view["steps"][0] for view in summary["trajectories"]}
    assert steps["a"]["latency_ms"] is None and steps["a"]["prompt_tokens"] is None
    assert steps["b"]["latency_ms"] is None
    assert steps["c"]["latency_ms"] is None and steps["c"]["prompt_tokens"] is None
    assert summary["vllm_pairing"]["paired"] == 3
    assert all(view["problems"] == [] for view in summary["trajectories"])
    assert "tokens 0+0" in text


def test_plan_recognition() -> None:
    module = script_module()
    inner = {"continuation": "final", "nodes": [scan("m", "chain.s1_x")]}

    def shape(value: Any) -> tuple[str, Any, Any]:
        kind, key, found = module.reply_shape(json.dumps(value))
        return kind, key, None if found is None else module.scans_chain_table(found)

    assert shape(plan("final", [scan("m", "chain.s1_x")])) == ("plan", None, True)
    assert shape(inner) == ("plan", None, True)  # a plan that lacks its disposition
    assert shape({"output_contract": inner}) == ("wrapped", "output_contract", True)
    assert shape({"result": {"plan": inner}}) == ("wrapped", "result", True)
    assert shape({"steps": [inner]}) == ("wrapped", "steps", True)
    assert shape({"note": "x", "data": {"rows": [1, 2]}}) == ("no_plan", None, None)
    assert shape([inner]) == ("unreadable", None, None)
    assert module.reply_shape("```json\n{}\n```")[0] == "unreadable"
    assert module.reply_shape('{"disposition": "generate"} trailing')[0] == "unreadable"
    deep = inner
    for _ in range(6):
        deep = {"w": deep}
    assert shape(deep) == ("no_plan", None, None)  # deeper than the search goes

    def scans(node: dict[str, Any]) -> bool:
        return module.scans_chain_table({"nodes": [node]})

    assert scans({"op": "scan", "params": {"table": "chain.s1_x"}})
    assert scans({"params": {"op": "scan", "table": 'CHAIN."s1_x"'}})
    assert scans({"op": "scan", "params": {"op": "scan", "table": '"chain"."s1_x"'}})
    assert not scans({"op": "scan", "params": {"op": "scan", "table": "demo.t"}})
    assert not scans({"op": "filter", "params": {"op": "filter", "table": "chain.s1_x"}})
    assert not scans({"op": "scan", "params": {"op": "scan", "table": None}})
    assert not module.scans_chain_table({"nodes": "chain.s1_x"})



# -- release chain3: attempts and rewrites ---------------------------------

CLARIFY = json.dumps({"disposition": "clarify", "reason": "which year?"})


def tried(at: str, verdict: str, text: str | None, code: str | None = None, *,
          prompt: int = 100, completion: int = 50, **model: Any) -> dict[str, Any]:
    """One attempt entry as the adapter writes it."""
    entry: dict[str, Any] = {"requested_at": DAY + at + ZONE, "verdict": verdict,
                             "model": {"raw_text": text, "prompt_tokens": prompt,
                                       "completion_tokens": completion, **model}}
    if code is not None:
        entry["refusal_code"] = code
        entry["issue_codes"] = [code]
    return entry


def stepped(step: int, at: str, outcome: str | None, attempts: list[dict[str, Any]], *,
            kind: str | None = None, ops: tuple[str, ...] = (), stop: str | None = None,
            **extra: Any) -> dict[str, Any]:
    return {"at": at, "step": step, "kind": kind, "outcome": outcome, "ops": list(ops),
            "attempts": attempts, "rewrite_stop": stop, **extra}


def lines_for(evidence: Evidence, *clocks: str) -> None:
    for clock in clocks:
        evidence.request_line(clock)


def accepted_after(refusals: int, step: int, start: int, op: str) -> dict[str, Any]:
    """A step whose reply is accepted after ``refusals`` refused ones."""
    attempts = [tried("10:%02d:%02d" % (start, 5 * n), "step_invalid", "bad %d" % n,
                      "REF_MISSING") for n in range(refusals)]
    attempts.append(tried("10:%02d:%02d" % (start, 5 * refusals), "accepted", FIRST))
    return stepped(step, "10:%02d:00" % start, "emitted", attempts, kind="final", ops=(op,))


def test_each_rewrite_fate(tmp_path: Path) -> None:
    evidence = Evidence(tmp_path)
    evidence.trajectory("ident", [stepped(1, "10:00:00", "step_invalid", [
        tried("10:00:00", "step_invalid", "A", "NODE_UNREACHABLE"),
        tried("10:00:05", "step_invalid", "A", "NODE_UNREACHABLE")], stop="identical")],
        "step_invalid", max_rewrites=2)
    lines_for(evidence, "10:00:00", "10:00:05")
    evidence.trajectory("passes", [stepped(1, "10:01:00", "emitted", [
        tried("10:01:00", "step_parse_failure", WRAPPED, "SCHEMA_INVALID"),
        tried("10:01:05", "accepted", FIRST)], kind="final", ops=("s1_r1",)),
        {"at": "10:01:30"}], "final", max_rewrites=2)
    lines_for(evidence, "10:01:00", "10:01:05")
    evidence.trajectory("again", [stepped(1, "10:02:00", "step_invalid", [
        tried("10:02:00", "step_invalid", "A", "REF_MISSING"),
        tried("10:02:05", "step_invalid", "B", "REF_MISSING", prompt=460, completion=60),
        tried("10:02:10", "step_invalid", "C", "NODE_UNREACHABLE", prompt=470)],
        stop="limit")], "step_invalid", max_rewrites=2)
    lines_for(evidence, "10:02:00", "10:02:05", "10:02:10")
    evidence.trajectory("clarify", [stepped(1, "10:03:00", "model_clarify", [
        tried("10:03:00", "step_parse_failure", "Sure.", "CONTENT_PARSE_FAILURE", ok=False,
              phase="content_parse", error_code="CONTENT_PARSE_FAILURE"),
        tried("10:03:05", "model_clarify", CLARIFY)], kind="clarify")],
        "model_clarify", max_rewrites=2)
    lines_for(evidence, "10:03:00", "10:03:05")
    evidence.trajectory("notext", [stepped(1, "10:04:00", "generation_failure", [
        tried("10:04:00", "step_invalid", "A", "REF_MISSING"),
        tried("10:04:05", "generation_failure", None, ok=False, phase="body_read",
              error_code="SOCKET_TIMEOUT")], stop="not_rewritable")],
        "generation_failure", max_rewrites=2)
    lines_for(evidence, "10:04:00", "10:04:05")
    evidence.trajectory("compiled", [stepped(1, "10:05:00", "compile_refused", [
        tried("10:05:00", "step_invalid", "A", "REF_MISSING"),
        tried("10:05:05", "accepted", FIRST)], kind="continue")],
        "compile_refused", max_rewrites=2)
    lines_for(evidence, "10:05:00", "10:05:05")
    summary, text = evidence.summarize()
    assert all(view["problems"] == [] for view in summary["trajectories"]), text
    rewrites = summary["rewrites"]
    assert rewrites["fates"] == {"identical": 1, "passed": 1, "refused_same_first_code": 1,
                                 "refused_other_first_code": 1, "other": 3}
    assert rewrites["other"] == {"model_clarify": 1, "no usable reply text": 1,
                                 "compile_refused": 1}
    fates = {(entry["trajectory_id"], entry["attempt"]): entry["fate"]
             for entry in rewrites["rewrites"]}
    assert fates == {("ident", 2): "identical", ("passes", 2): "passed",
                     ("again", 2): "refused_same_first_code",
                     ("again", 3): "refused_other_first_code", ("clarify", 2): "other",
                     ("notext", 2): "other", ("compiled", 2): "other"}
    again = [entry for entry in rewrites["rewrites"] if entry["trajectory_id"] == "again"]
    assert [(entry["prompt_token_delta"], entry["replaced_completion_tokens"])
            for entry in again] == [(360, 50), (370, 60)]
    assert ("rewrite fates: 7 rewrites; identical 1, passed 1, refused again, same first "
            "code 1, refused again, other first code 1, other 3 (compile_refused x1, "
            "model_clarify x1, no usable reply text x1)") in text
    table = text.split("rewrite table: trajectory, step, attempt: what it ended as\n", 1)[1]
    assert "  ident step 1 attempt 1: step_invalid [NODE_UNREACHABLE]\n" in table
    assert ("  ident step 1 attempt 2: step_invalid [NODE_UNREACHABLE]  fate identical"
            "  prompt tokens +0 vs replaced completion 50  rewrite stopped: identical\n") in table
    assert ("  passes step 1 attempt 2: emitted  fate passed  prompt tokens +0 vs replaced "
            "completion 50\n") in table
    assert ("  again step 1 attempt 3: step_invalid [NODE_UNREACHABLE]  fate refused again, "
            "other first code  prompt tokens +370 vs replaced completion 60  rewrite stopped: "
            "limit\n") in table
    assert "  clarify step 1 attempt 1: step_parse_failure [CONTENT_PARSE_FAILURE]\n" in table
    assert ("  clarify step 1 attempt 2: model_clarify  fate other (model_clarify)") in table
    assert ("  notext step 1 attempt 2: generation_failure [SOCKET_TIMEOUT]  fate other "
            "(no usable reply text)") in table
    assert "  compiled step 1 attempt 2: compile_refused  fate other (compile_refused)" in table


def test_final_within_zero_one_two_rewrites(tmp_path: Path) -> None:
    expected = {0: [1, 1, 1], 1: [0, 1, 1], 2: [0, 0, 1]}
    for refusals, within in expected.items():
        evidence = Evidence(tmp_path / str(refusals))
        if refusals < 2:
            evidence.trajectory("t", [accepted_after(refusals, 1, 0, "s1_r1"),
                                      {"at": "10:01:00"}], "final", max_rewrites=2)
        else:
            # The second step is the one that needs both rewrites.
            first = accepted_after(0, 1, 0, "s1_x")
            first["kind"] = "continue"
            evidence.trajectory("t", [first, accepted_after(2, 2, 1, "s2_r1"),
                                      {"at": "10:02:00"}], "final", max_rewrites=2)
        summary, text = evidence.summarize()
        assert summary["rewrites"]["final_within"] == within
        assert summary["rewrites"]["max_rewrites"] == 2
        assert summary["trajectories"][0]["rewrites_needed"] == refusals
        assert ("model trajectories that reach final with at most 0 / 1 / 2 rewrites: "
                "%d / %d / %d of 1 (max_rewrites 2)" % tuple(within)) in text
        # Under the run's own limit the number is the real count.
        assert "model trajectories that reached final: 1 of 1" in text
    # A run without rewrites cannot say what one or two would have done.
    evidence = Evidence(tmp_path / "none")
    evidence.trajectory("t", [accepted_after(0, 1, 0, "s1_r1"), {"at": "10:01:00"}], "final",
                        max_rewrites=0)
    summary, text = evidence.summarize()
    assert summary["rewrites"]["final_within"] == [1, None, None]
    assert ("model trajectories that reach final with at most 0 / 1 / 2 rewrites: "
            "1 / n/a / n/a of 1 (max_rewrites 0)") in text


def test_trajectories_that_did_not_run_are_listed_and_not_counted(tmp_path: Path) -> None:
    evidence = Evidence(tmp_path)
    evidence.trajectory("ran", [accepted_after(1, 1, 0, "s1_r1"), {"at": "10:01:00"}], "final",
                        max_rewrites=2)
    lines_for(evidence, "10:00:00", "10:00:05")
    # Cut during its first rewrite; its refused first reply must not count.
    evidence.trajectory("cut", [stepped(1, "10:02:00", None, [
        tried("10:02:00", "step_invalid", WRAPPED, "REF_MISSING"),
        {"requested_at": DAY + "10:02:05" + ZONE}], state="reply_requested")],
        None, runner="interrupted", max_rewrites=2)
    lines_for(evidence, "10:02:00", "10:02:05")
    evidence.trajectory("later", [], None, runner="not_started")
    summary, text = evidence.summarize()
    assert all(view["problems"] == [] for view in summary["trajectories"]), text
    counts = summary["counts"]
    assert counts["model_trajectories"] == 1 and counts["model_final"] == 1
    assert counts["model_calls"] == 1 and counts["wrapped"] == 0
    rewrites = summary["rewrites"]
    assert rewrites["model_trajectories_ran"] == 1
    assert rewrites["final_within"] == [0, 1, 1]
    assert sum(rewrites["fates"].values()) == 1  # the one rewrite of "ran"
    assert rewrites["not_run"] == [
        {"trajectory_id": "cut", "mode": "model", "state": "interrupted"},
        {"trajectory_id": "later", "mode": "model", "state": "not_started"}]
    cut = summary["trajectories"][1]
    assert cut["ran"] is False and cut["steps"][0]["attempts"][1]["mode"] == "in_flight"
    # Its calls still pair with their request lines.
    assert cut["vllm_requests"] == {"calls": 2, "paired": 2}
    assert summary["vllm_pairing"]["unpaired_lines"] == []
    assert "model trajectories that reached final: 1 of 1" in text
    assert "replies wrapped in an outer key: 0 of 1" in text
    assert "  cut step" not in text and "  ran step 1 attempt 2: emitted" in text
    assert "1 / 1 of 1 (max_rewrites 2)" in text
    assert text.rstrip("\n").endswith(
        "trajectories that did not run: cut (interrupted), later (not_started)")
    # Before any model trajectory ran (the scripted check's moment) the count
    # lines still print, over nothing.
    early = Evidence(tmp_path / "early")
    early.trajectory("scripted", [
        emitted(1, "10:00:00", FIRST, "s1_x"), emitted(2, "10:00:01", READS, "s2_r1", "final"),
        {"at": "10:00:02"}], "final", mode="scripted")
    early.trajectory("later", [], None, runner="not_started")
    summary, text = early.summarize(log_file=False)
    assert "model trajectories that reached final: 0 of 0" in text
    assert "model trajectories that reach final with at most 0 / 1 / 2 rewrites: " \
        "0 / n/a / n/a of 0 (max_rewrites 0)" in text
    assert text.rstrip("\n").endswith("trajectories that did not run: later (not_started)")


def test_every_attempt_pairs_with_its_own_request_line(tmp_path: Path) -> None:
    for missing in (None, "10:00:05"):
        evidence = Evidence(tmp_path / str(missing))
        evidence.trajectory("t", [accepted_after(2, 1, 0, "s1_r1"), {"at": "10:01:00"}],
                            "final", max_rewrites=2)
        lines_for(evidence, *[clock for clock in ("10:00:00", "10:00:05", "10:00:10")
                              if clock != missing])
        summary, text = evidence.summarize()
        view = summary["trajectories"][0]
        step = view["steps"][0]
        stamps = [attempt.get("vllm_request_at") for attempt in step["attempts"]]
        assert summary["vllm_pairing"]["model_calls"] == 3
        assert step["vllm_request_at"] == "11-11 10:00:00"  # the first attempt's
        if missing is None:
            assert stamps == ["11-11 10:00:00", "11-11 10:00:05", "11-11 10:00:10"]
            assert view["vllm_requests"] == {"calls": 3, "paired": 3}
            assert view["problems"] == []
            assert "vllm request lines / paired with an adapter call: 3 / 3\n" in text
        else:
            assert stamps == ["11-11 10:00:00", None, "11-11 10:00:10"]
            assert view["vllm_requests"] == {"calls": 3, "paired": 2}
            assert view["problems"] == ["no vLLM request line for model call 2 of step 1 "
                                        "(requested 2026-11-11T10:00:05+0800)"]
            assert summary["vllm_pairing"]["calls_missing_a_line"] == 1
            assert "MISMATCH (lines without a call: none; calls without a line: 1)" in text


def test_reply_counts_take_first_attempts_and_tokens_take_all(tmp_path: Path) -> None:
    evidence = Evidence(tmp_path)
    evidence.trajectory("t", [
        stepped(1, "10:00:00", "emitted", [
            tried("10:00:00", "step_parse_failure", WRAPPED, "SCHEMA_INVALID",
                  prompt=100, completion=50, latency_ms=3000),
            tried("10:00:05", "accepted", FIRST, prompt=300, completion=60)],
            kind="continue", ops=("s1_x",)),
        stepped(2, "10:00:20", "emitted", [
            tried("10:00:20", "step_invalid", REFS, "REF_MISSING", prompt=200, completion=40),
            tried("10:00:25", "accepted", READS, prompt=400, completion=30)],
            kind="final", ops=("s2_r1",)),
        {"at": "10:00:40"}], "final", max_rewrites=2)
    lines_for(evidence, "10:00:00", "10:00:05", "10:00:20", "10:00:25")
    summary, text = evidence.summarize()
    assert summary["counts"] == {
        "model_trajectories": 1, "model_final": 1, "model_calls": 2, "model_replies": 2,
        "wrapped": 1, "wrapped_keys": {"output_contract": 1}, "unreadable": 0, "no_plan": 0,
        "later_step_replies": 1, "later_step_chain_scan": 0}
    assert "replies wrapped in an outer key: 1 of 2 (output_contract x1)" in text
    assert "later-step replies that scan a chain table: 0 of 1" in text
    assert "model calls without a reply text: 0 of 2" in text
    assert "vllm request lines / paired with an adapter call: 4 / 4\n" in text
    assert "tokens 1000+180  model 9.0s" in text
    assert summary["trajectories"][0]["problems"] == []


def test_record_problems_of_criterion_8(tmp_path: Path) -> None:
    evidence = Evidence(tmp_path)
    clocks = iter("10:%02d:%02d" % (minute, second) for minute in range(30)
                  for second in (0, 10, 20, 30, 40, 50))

    def refused(count: int, code: str = "REF_MISSING") -> list[dict[str, Any]]:
        attempts = []
        for n in range(count):
            clock = next(clocks)
            evidence.request_line(clock)
            attempts.append(tried(clock, "step_invalid", "text %d" % n, code))
        return attempts

    def refusal(name: str, attempts: list[dict[str, Any]], outcome: str = "step_invalid",
                max_rewrites: int = 2, **extra: Any) -> None:
        evidence.trajectory(name, [stepped(1, attempts[0]["requested_at"][11:19] if attempts
                                           else "11:00:00", outcome, attempts, **extra)],
                            outcome, max_rewrites=max_rewrites)

    refusal("four", refused(4))
    refusal("overlimit", refused(2), max_rewrites=0)
    refusal("none", [])
    refusal("budget", [], outcome="prompt_budget_exceeded")
    refusal("follows", refused(1), outcome="step_parse_failure")
    accepted = tried(next(clocks), "accepted", FIRST)
    evidence.request_line(accepted["requested_at"][11:19])
    refusal("accepted", [accepted])
    refusal("model", refused(1), step_keys={"model": {"mode": "local_http", "raw_text": "x"}})
    refusal("prompt", refused(1), step_keys={"prompt_sha256": "another"})
    # Scripted trajectories run with max_rewrites 0 and one attempt per step.
    evidence.trajectory("scripted-two", [stepped(1, "11:00:00", "step_invalid", [
        tried("11:00:00", "step_invalid", "A", "REF_MISSING"),
        tried("11:00:01", "step_invalid", "B", "REF_MISSING")])],
        "step_invalid", mode="scripted", max_rewrites=0)
    scripted_ok = [accepted_after(0, 1, 50, "s1_x"), accepted_after(0, 2, 51, "s2_r1"),
                   {"at": "10:52:00"}]
    scripted_ok[0]["kind"] = "continue"
    evidence.trajectory("scripted", scripted_ok, "final", mode="scripted", max_rewrites=0)
    summary, text = evidence.summarize()
    problems = {view["trajectory_id"]: view["problems"] for view in summary["trajectories"]}
    assert problems == {
        "four": ["step 1 has 4 attempts, more than 3"],
        "overlimit": ["step 1 has 2 attempts, more than 1"],
        "none": ["step 1 has no attempt but ended step_invalid"],
        "budget": [],
        "follows": ["step 1 ended step_parse_failure, its last attempt step_invalid"],
        "accepted": ["step 1 ended step_invalid, its last attempt accepted"],
        "model": ["step 1: its model record is not its last attempt's"],
        "prompt": ["step 1: the first attempt's prompt is not the step's"],
        "scripted-two": ["step 1 has 2 attempts, more than 1",
                         "scripted step 1 has 2 attempts, not one"],
        "scripted": [],
    }, text
    assert summary["vllm_pairing"]["calls_missing_a_line"] == 0
    assert "  budget step 1 attempt -: prompt_budget_exceeded" in text


def test_a_record_without_attempts_is_one_attempt(tmp_path: Path) -> None:
    summary, text = base(tmp_path).summarize()
    steps = {(view["trajectory_id"], step["step_index"]): step
             for view in summary["trajectories"] for step in view["steps"]}
    for step in steps.values():
        assert len(step["attempts"]) == 1
        attempt = step["attempts"][0]
        assert attempt["derived_from_step"] is True
        assert attempt["requested_at"] == step["received_at"]
        assert attempt["ends_as"] == step["outcome"]
        assert attempt.get("vllm_request_at") == step.get("vllm_request_at")
        for key in ("mode", "reply_ok", "error_code", "phase", "prompt_tokens",
                    "completion_tokens", "latency_ms", "reply_shape", "outer_key"):
            assert attempt[key] == step[key]
    lines = text.splitlines()
    # Today's lines, then the chain3 block after all of them.
    assert lines[1] == ("wrap         case                         seed 0  step_parse_failure"
                        "   steps ?:step_parse_failure  rows -  tokens 1+1  model 3.0s")
    assert lines.index("model calls without a reply text: 1 of 11") \
        < lines.index("rewrite table: trajectory, step, attempt: what it ended as")
    assert "  reads step 2 attempt 1: emitted" in lines
    assert "  dupkey step 1 attempt 1: step_parse_failure [CONTENT_PARSE_FAILURE]" in lines
    assert ("model trajectories that reach final with at most 0 / 1 / 2 rewrites: "
            "1 / n/a / n/a of 8 (max_rewrites 0)") in lines
    assert lines[-1] == "trajectories that did not run: none"


# -- after the review of chain3 ---------------------------------------------

def test_an_attempt_that_is_not_a_record_keeps_its_place(tmp_path: Path) -> None:
    evidence = Evidence(tmp_path)
    evidence.trajectory("scripted", [
        stepped(1, "10:00:00", "emitted", [None, tried("10:00:00", "accepted", FIRST)],
                kind="continue", ops=("s1_x",)),
        accepted_after(0, 2, 1, "s2_r1"), {"at": "10:02:00"}],
        "final", mode="scripted", max_rewrites=0)
    summary, text = evidence.summarize()
    view = summary["trajectories"][0]
    assert len(view["steps"][0]["attempts"]) == 2
    assert view["problems"] == ["step 1: attempt 1 is not a record",
                                "step 1 has 2 attempts, more than 1",
                                "scripted step 1 has 2 attempts, not one"], text
    done = check_run(tmp_path)
    assert done.returncode == 1 and "Traceback" not in done.stderr
    assert ("criterion 8 the three records agree: FAIL (step 1: attempt 1 is not a record; "
            in done.stdout)
    assert "CHAIN_SCRIPTED_FAILED" in done.stdout


def test_an_attempt_count_unlike_trajectory_json_is_reported(tmp_path: Path) -> None:
    evidence = Evidence(tmp_path)
    evidence.trajectory("t", [accepted_after(1, 1, 0, "s1_r1"), {"at": "10:01:00"}], "final",
                        max_rewrites=2)
    lines_for(evidence, "10:00:00", "10:00:05")

    def one_attempt(summary: dict[str, Any]) -> None:
        summary["steps"][0]["attempts"] = 1

    evidence.change("adapter/t/trajectory.json", one_attempt)
    summary, text = evidence.summarize()
    assert summary["trajectories"][0]["problems"] == [
        "step 1 has 2 attempts, trajectory.json says 1"], text

    # A call still under way may be one attempt ahead of trajectory.json: the
    # adapter writes the two files one after the other.
    def under_way(call: dict[str, Any]) -> None:
        call["state"] = "reply_requested"

    evidence.change("adapter/t/call-001.json", under_way)
    summary, text = evidence.summarize()
    assert not any("trajectory.json says" in problem
                   for problem in summary["trajectories"][0]["problems"]), text


def test_records_of_the_wrong_type_do_not_stop_the_summary(tmp_path: Path) -> None:
    # A model record that is not an object reads as absent.
    odd = Evidence(tmp_path / "model")
    one_call(odd, "a", "10:00:00")

    def listed_model(record: dict[str, Any]) -> None:
        record["step"]["model"] = ["not", "an", "object"]

    odd.change("adapter/a/call-001.json", listed_model)
    summary, _text = odd.summarize()
    assert summary["trajectories"][0]["steps"][0]["mode"] is None

    # A run plan or run state that is not an object reads as empty.
    for name in ("run-plan.json", "run-state.json"):
        evidence = Evidence(tmp_path / name)
        one_call(evidence, "a", "10:00:00")
        evidence.request_line("10:00:00")
        evidence.finish()
        evidence.write(name, ["not", "an", "object"])
        done = check_run(evidence.root, "a")
        assert "Traceback" not in done.stderr and done.returncode == 1, done.stderr
        if name == "run-plan.json":
            assert "FAIL: no trajectory 'a' in the run plan" in done.stdout
        else:
            assert "criterion 8 the three records agree: PASS (ok)" in done.stdout

    # The first relation stored but unreadable: criterion 5 fails, no traceback.
    scripted = Evidence(tmp_path / "rows")
    scripted.trajectory("scripted", [
        emitted(1, "10:00:00", FIRST, "s1_x"), emitted(2, "10:00:01", READS, "s2_r1", "final"),
        {"at": "10:00:02"}], "final", mode="scripted")

    def compiled(sql: str, op: str, observation: str | None) -> Any:
        def edit(record: dict[str, Any]) -> None:
            record["step"]["compiled"] = [{"op_id": op, "sql": sql}]
            if observation is not None:
                record["observation"] = observation
        return edit

    scripted.change("adapter/scripted/call-001.json",
                    compiled("WITH a AS (SELECT 1),\nSELECT * FROM a", "s1_x", None))
    scripted.change("adapter/scripted/call-002.json",
                    compiled("WITH a AS (SELECT 1),\nSELECT * FROM a", "s2_r1", "rows=1 x"))

    def unreadable(result: dict[str, Any]) -> None:
        leaves = result["data"]["result"]["outputs"]["round_1"]
        for name in leaves:
            leaves[name] = [json.dumps({"table": {"df": "not a frame"}})]

    scripted.change("trajectories/scripted/child-1-result.json", unreadable)
    scripted.finish()
    done = check_run(scripted.root)
    assert "Traceback" not in done.stderr and done.returncode == 1, done.stderr
    assert ("criterion 5 round 2 recomputes the step-1 relation; request 2 carries round 1's "
            "observation: FAIL (step-1 CTEs in a round-2 statement: True;") in done.stdout


def test_a_step_without_an_accepted_attempt_counts_under_no_limit(tmp_path: Path) -> None:
    evidence = Evidence(tmp_path)
    # Final, but the emitted step's only attempt carries no accepted verdict.
    evidence.trajectory("unverdicted", [
        stepped(1, "10:00:00", "emitted", [{"requested_at": DAY + "10:00:00" + ZONE,
                                            "model": {"raw_text": FIRST}}],
                kind="final", ops=("s1_r1",)),
        {"at": "10:00:30"}], "final", max_rewrites=2)
    evidence.request_line("10:00:00")
    # Final, with an emitted step that has no attempt at all.
    evidence.trajectory("empty", [stepped(1, "10:01:00", "emitted", [], kind="final",
                                          ops=("s1_r1",)), {"at": "10:01:30"}],
                        "final", max_rewrites=2)
    summary, text = evidence.summarize()
    views = {view["trajectory_id"]: view for view in summary["trajectories"]}
    assert views["unverdicted"]["problems"] == ["step 1 ended emitted, its last attempt None"]
    assert views["empty"]["problems"] == ["step 1 has no attempt but ended emitted"]
    assert views["unverdicted"]["rewrites_needed"] is None
    assert views["empty"]["rewrites_needed"] is None
    assert summary["rewrites"]["final_within"] == [0, 0, 0]
    assert "0 / 0 / 0 of 2 (max_rewrites 2)" in text

    # A record before chain3: the one attempt of an emitted step was accepted.
    summary, text = base(tmp_path / "old").summarize()
    needed = {view["trajectory_id"]: view["rewrites_needed"] for view in summary["trajectories"]}
    assert needed["reads"] == 0 and needed["refs"] is None and needed["wrap"] is None
    assert summary["rewrites"]["final_within"] == [1, None, None]


def test_a_deadline_call_leaves_the_next_calls_line_to_it(tmp_path: Path) -> None:
    for sent in (False, True):
        evidence = Evidence(tmp_path / str(sent))
        # Its recorded 300 s reach past the next call's start.
        one_call(evidence, "a", "10:00:00", raw_text=None, ok=False, phase="body_read",
                 error_code="DEADLINE_EXCEEDED", latency_ms=300000)
        if sent:
            evidence.request_line("10:00:01")
        one_call(evidence, "b", "10:05:00")
        evidence.request_line("10:05:00")
        summary, _text = evidence.summarize()
        requests = {view["trajectory_id"]: view["vllm_requests"]
                    for view in summary["trajectories"]}
        assert requests == {"a": {"calls": 1, "paired": 1 if sent else 0},
                            "b": {"calls": 1, "paired": 1}}
        assert all(view["problems"] == [] for view in summary["trajectories"])
        assert summary["vllm_pairing"]["unpaired_lines"] == []
        assert summary["vllm_pairing"]["calls_missing_a_line"] == 0


def test_an_attempt_ends_as_its_own_outcome(tmp_path: Path) -> None:
    evidence = Evidence(tmp_path)
    # The compiler refused the accepted reply; the attempt says so itself.
    evidence.trajectory("compiled", [stepped(1, "10:00:00", "compile_refused", [
        dict(tried("10:00:00", "step_invalid", "A", "REF_MISSING"), outcome="step_invalid"),
        dict(tried("10:00:05", "accepted", FIRST), outcome="compile_refused")],
        kind="continue")], "compile_refused", max_rewrites=2)
    lines_for(evidence, "10:00:00", "10:00:05")
    # An attempt whose own outcome is not the step's.
    evidence.trajectory("unlike", [stepped(1, "10:01:00", "compile_refused", [
        dict(tried("10:01:00", "accepted", FIRST), outcome="emitted")], kind="continue")],
        "compile_refused", max_rewrites=2)
    lines_for(evidence, "10:01:00")
    summary, text = evidence.summarize()
    problems = {view["trajectory_id"]: view["problems"] for view in summary["trajectories"]}
    assert problems == {"compiled": [],
                        "unlike": ["step 1 ended compile_refused, its last attempt emitted"]}
    # An attempt whose own outcome does not follow from its verdict.
    evidence = Evidence(tmp_path / "second")
    evidence.trajectory("odd", [stepped(1, "10:02:00", "emitted", [
        dict(tried("10:02:00", "step_invalid", "A", "REF_MISSING"), outcome="emitted")],
        kind="continue")], "final", max_rewrites=2)
    lines_for(evidence, "10:02:00")
    odd, _text = evidence.summarize()
    assert ("step 1: attempt 1 ended emitted after the verdict step_invalid"
            in odd["trajectories"][0]["problems"])
    assert "  compiled step 1 attempt 1: step_invalid [REF_MISSING]\n" in text
    assert "  compiled step 1 attempt 2: compile_refused  fate other (compile_refused)" in text
    assert "  unlike step 1 attempt 1: emitted\n" in text


# -- release chain4: the rewrite seed ----------------------------------------

def seeded(step: int, at: str, outcome: str, seeds: list[int | None], *,
           ops: tuple[str, ...] = ()) -> dict[str, Any]:
    """A step refused once and then answered, each attempt with its recorded seed."""
    attempts = [tried(at, "step_invalid", "A", "REF_MISSING"),
                tried(at[:-2] + "05", "accepted", FIRST)]
    for attempt, seed in zip(attempts, seeds):
        if seed is not None:
            attempt["seed"] = seed
    return stepped(step, at, outcome, attempts, kind="final", ops=ops)


def seed_run(root: Path, seeds: list[int | None], line_seeds: list[int | None], *,
             rewrite_seed: int | None = 67) -> tuple[dict[str, Any], str]:
    """One model trajectory of seed 0 whose first step is rewritten once."""
    evidence = Evidence(root)
    evidence.trajectory("t", [seeded(1, "10:00:00", "emitted", seeds, ops=("s1_r1",)),
                              {"at": "10:01:00"}], "final", max_rewrites=2,
                        rewrite_seed=rewrite_seed)
    for clock, seed in zip(("10:00:00", "10:00:05"), line_seeds):
        evidence.request_line(clock, seed)
    return evidence.summarize()


def test_a_rewrite_asked_with_the_rewrite_seed_that_reached_vllm_is_no_problem(
        tmp_path: Path) -> None:
    summary, text = seed_run(tmp_path, [0, 67], [0, 67])
    view = summary["trajectories"][0]
    assert view["problems"] == [], text
    assert view["rewrite_seed"] == 67
    attempts = view["steps"][0]["attempts"]
    assert [(attempt["seed"], attempt["vllm_request_seed"]) for attempt in attempts] == [
        (0, 0), (67, 67)]
    assert "PROBLEMS" not in text and "vllm request lines / paired with an adapter call: 2 / 2\n" \
        in text


def test_a_request_line_with_another_seed_is_a_problem(tmp_path: Path) -> None:
    summary, text = seed_run(tmp_path, [0, 67], [0, 0])
    view = summary["trajectories"][0]
    assert view["problems"] == [
        "step 1: attempt 2 was asked with seed 67, the request line paired with it by time "
        "(stamped 11-11 10:00:05) has seed 0"], text
    assert view["steps"][0]["attempts"][1]["vllm_request_seed"] == 0
    assert ("PROBLEMS: step 1: attempt 2 was asked with seed 67, the request line paired with "
            "it by time (stamped 11-11 10:00:05) has seed 0") in text


def test_a_request_line_without_a_seed_is_a_problem(tmp_path: Path) -> None:
    summary, text = seed_run(tmp_path, [0, 67], [0, None])
    view = summary["trajectories"][0]
    assert view["problems"] == [
        "step 1: attempt 2 was asked with seed 67, the request line paired with it by time "
        "(stamped 11-11 10:00:05) has seed None"], text
    assert view["steps"][0]["attempts"][1]["vllm_request_seed"] is None


def test_a_first_attempt_with_another_seed_than_the_trajectorys_is_a_problem(
        tmp_path: Path) -> None:
    summary, text = seed_run(tmp_path, [67, 67], [67, 67])
    assert summary["trajectories"][0]["problems"] == [
        "step 1: attempt 1 records seed 67, expected 0"], text


def test_a_rewrite_with_the_trajectorys_seed_under_a_rewrite_seed_is_a_problem(
        tmp_path: Path) -> None:
    summary, text = seed_run(tmp_path, [0, 0], [0, 0])
    assert summary["trajectories"][0]["problems"] == [
        "step 1: attempt 2 records seed 0, expected 67"], text
    # Without a rewrite seed the trajectory's seed is the one expected.
    summary, text = seed_run(tmp_path / "none", [0, 0], [0, 0], rewrite_seed=None)
    view = summary["trajectories"][0]
    assert view["problems"] == [] and view["rewrite_seed"] is None, text


def test_a_seed_problem_fails_criterion_8_of_the_scripted_check(tmp_path: Path) -> None:
    evidence = Evidence(tmp_path)
    steps = [accepted_after(0, 1, 0, "s1_x"), accepted_after(0, 2, 1, "s2_r1"),
             {"at": "10:02:00"}]
    steps[0]["kind"] = "continue"
    steps[1]["attempts"][0]["seed"] = 1  # the trajectory's seed is 0
    evidence.trajectory("scripted", steps, "final", mode="scripted", max_rewrites=0)
    evidence.finish()
    done = check_run(tmp_path)
    assert done.returncode == 1 and "Traceback" not in done.stderr, done.stderr
    assert ("criterion 8 the three records agree: FAIL (step 2: attempt 1 records seed 1, "
            "expected 0)") in done.stdout


def test_records_without_seeds_are_not_checked(tmp_path: Path) -> None:
    summary, text = seed_run(tmp_path, [None, None], [5, None], rewrite_seed=None)
    view = summary["trajectories"][0]
    assert view["problems"] == [] and view["rewrite_seed"] is None, text
    assert [attempt["seed"] for attempt in view["steps"][0]["attempts"]] == [None, None]
    assert view["steps"][0]["attempts"][0]["vllm_request_seed"] == 5
    # A record before chain3: its derived attempt has neither seed.
    summary, text = base(tmp_path / "old").summarize()
    for view in summary["trajectories"]:
        assert view["problems"] == [] and view["rewrite_seed"] is None
        for step in view["steps"]:
            assert step["attempts"][0]["seed"] is None
            assert step["attempts"][0]["vllm_request_seed"] is None


# -- release chain5: four rewrites, and the review of chain4 -----------------

def test_final_within_three_and_four_rewrites_under_a_limit_of_four(tmp_path: Path) -> None:
    evidence = Evidence(tmp_path)
    # One trajectory per number of rewrites its one step needs, 0 to 4.
    for refusals in range(5):
        evidence.trajectory("r%d" % refusals, [accepted_after(refusals, 1, refusals, "s1_r1"),
                                               {"at": "10:%02d:50" % refusals}],
                            "final", max_rewrites=4)
        lines_for(evidence, *["10:%02d:%02d" % (refusals, 5 * n) for n in range(refusals + 1)])
    summary, text = evidence.summarize()
    assert all(view["problems"] == [] for view in summary["trajectories"]), text
    assert [view["rewrites_needed"] for view in summary["trajectories"]] == [0, 1, 2, 3, 4]
    rewrites = summary["rewrites"]
    assert rewrites["max_rewrites"] == 4
    assert rewrites["final_within"] == [1, 2, 3]
    assert rewrites["final_within_3_4"] == [4, 5]
    lines = text.splitlines()
    old = lines.index("model trajectories that reach final with at most 0 / 1 / 2 rewrites: "
                      "1 / 2 / 3 of 5 (max_rewrites 4)")
    assert lines[old + 1] == ("model trajectories that reach final with at most 3 / 4 "
                              "rewrites: 4 / 5 of 5 (max_rewrites 4)")
    assert "  r4 step 1 attempt 5: emitted  fate passed" in text
    # A limit of three cannot say what a fourth rewrite would have done.
    evidence = Evidence(tmp_path / "three")
    evidence.trajectory("t", [accepted_after(3, 1, 0, "s1_r1"), {"at": "10:00:50"}], "final",
                        max_rewrites=3)
    lines_for(evidence, "10:00:00", "10:00:05", "10:00:10", "10:00:15")
    summary, text = evidence.summarize()
    assert summary["rewrites"]["final_within"] == [0, 0, 0]
    assert summary["rewrites"]["final_within_3_4"] == [1, None]
    assert ("model trajectories that reach final with at most 3 / 4 rewrites: "
            "1 / n/a of 1 (max_rewrites 3)") in text


def test_a_run_with_a_limit_of_two_has_no_line_and_no_key_for_three_and_four(
        tmp_path: Path) -> None:
    for limit in (0, 2):
        evidence = Evidence(tmp_path / str(limit))
        evidence.trajectory("t", [accepted_after(0, 1, 0, "s1_r1"), {"at": "10:01:00"}],
                            "final", max_rewrites=limit)
        lines_for(evidence, "10:00:00")
        summary, text = evidence.summarize()
        assert "final_within_3_4" not in summary["rewrites"]
        assert "at most 3 / 4 rewrites" not in text
        assert "model trajectories that reach final with at most 0 / 1 / 2 rewrites: " in text
    # A record before chain3 has no limit at all.
    summary, text = base(tmp_path / "old").summarize()
    assert "final_within_3_4" not in summary["rewrites"] and "3 / 4 rewrites" not in text


def test_five_attempts_are_allowed_under_a_limit_of_four_only(tmp_path: Path) -> None:
    for limit, problems in ((4, []), (2, ["step 1 has 5 attempts, more than 3"])):
        evidence = Evidence(tmp_path / str(limit))
        evidence.trajectory("t", [accepted_after(4, 1, 0, "s1_r1"), {"at": "10:01:00"}],
                            "final", max_rewrites=limit)
        lines_for(evidence, "10:00:00", "10:00:05", "10:00:10", "10:00:15", "10:00:20")
        summary, text = evidence.summarize()
        assert summary["trajectories"][0]["problems"] == problems, text
    # A run that names a limit above four still allows five attempts at most.
    evidence = Evidence(tmp_path / "nine")
    evidence.trajectory("t", [accepted_after(5, 1, 0, "s1_r1"), {"at": "10:01:00"}], "final",
                        max_rewrites=9)
    lines_for(evidence, "10:00:00", "10:00:05", "10:00:10", "10:00:15", "10:00:20", "10:00:25")
    summary, text = evidence.summarize()
    assert summary["trajectories"][0]["problems"] == ["step 1 has 6 attempts, more than 5"], text


def test_a_request_line_shows_a_seed_only_in_a_complete_field() -> None:
    line_seed = script_module().line_seed
    head = "INFO 11-12 19:31:37 [request_logger.py:63] Received request x: params: "
    assert line_seed(head + "SamplingParams(n=1, seed=67, stop=[])") == 67
    assert line_seed(head + "SamplingParams(n=1, seed=67)") == 67
    assert line_seed(head + "SamplingParams(n=1, seed=-1, stop=[])") == -1
    # Cut right after the digits: the number might have gone on.
    assert line_seed(head + "SamplingParams(n=1, seed=6") is None
    assert line_seed(head + "SamplingParams(n=1, seed=67") is None
    assert line_seed(head + "SamplingParams(n=1, seed=67\n") is None
    assert line_seed(head + "SamplingParams(n=1, seed=None, stop=[])") is None
    assert line_seed(head + "n=1, seed=67, stop=[]") is None


def test_a_seed_that_is_not_an_integer_is_a_problem(tmp_path: Path) -> None:
    for value, shown in (("67", "'67'"), (True, "True"), (None, "None"), (67.0, "67.0")):
        evidence = Evidence(tmp_path / shown.strip("'"))
        step = seeded(1, "10:00:00", "emitted", [0, None], ops=("s1_r1",))
        step["attempts"][1]["seed"] = value
        evidence.trajectory("t", [step, {"at": "10:01:00"}], "final", max_rewrites=4,
                            rewrite_seed=67)
        evidence.request_line("10:00:00", 0)
        evidence.request_line("10:00:05", 67)
        summary, text = evidence.summarize()
        assert summary["trajectories"][0]["problems"] == [
            "step 1: attempt 2 records a seed that is not an integer: %s" % shown], text
    # Without the key the attempt is not checked, as in chain1 to chain3.
    summary, text = seed_run(tmp_path / "absent", [0, None], [0, 5])
    assert summary["trajectories"][0]["problems"] == [], text


def test_a_seed_mismatch_names_the_stamp_of_the_line_paired_by_time(tmp_path: Path) -> None:
    evidence = Evidence(tmp_path)
    evidence.trajectory("t", [seeded(1, "10:00:00", "emitted", [0, 67], ops=("s1_r1",)),
                              {"at": "10:01:00"}], "final", max_rewrites=4, rewrite_seed=67)
    evidence.request_line("10:00:00", 0)
    # vLLM logged the rewrite a second after it was asked, with another seed.
    evidence.request_line("10:00:06", 1)
    summary, text = evidence.summarize()
    assert summary["trajectories"][0]["problems"] == [
        "step 1: attempt 2 was asked with seed 67, the request line paired with it by time "
        "(stamped 11-11 10:00:06) has seed 1"], text
    assert summary["trajectories"][0]["steps"][0]["attempts"][1]["vllm_request_at"] \
        == "11-11 10:00:06"


# -- release chain7: a step stopped because a reply repeats an earlier one -------

def _repeating_step(stop: str) -> dict[str, Any]:
    """Three attempts, the third byte-identical to the first (not to the second)."""
    attempts = [tried("10:00:00", "step_invalid", "A", "NODE_UNREACHABLE"),
                tried("10:00:05", "step_parse_failure", "B", "MATERIALIZE_COUNT"),
                tried("10:00:10", "step_invalid", "A", "NODE_UNREACHABLE")]
    if stop == "repeat":
        attempts[2]["repeat_of"] = 1
    return stepped(1, "10:00:00", "step_invalid", attempts, stop=stop)


def test_a_repeat_is_counted_in_its_own_class(tmp_path: Path) -> None:
    evidence = Evidence(tmp_path)
    evidence.trajectory("rep", [_repeating_step("repeat")], "step_invalid", max_rewrites=4)
    lines_for(evidence, "10:00:00", "10:00:05", "10:00:10")
    summary, text = evidence.summarize()
    assert all(view["problems"] == [] for view in summary["trajectories"]), text
    rewrites = summary["rewrites"]
    assert rewrites["fates"] == {"identical": 0, "repeat": 1, "passed": 0,
                                 "refused_same_first_code": 0,
                                 "refused_other_first_code": 1, "other": 0}
    assert [entry["fate"] for entry in rewrites["rewrites"]] == [
        "refused_other_first_code", "repeat"]
    assert ("rewrite fates: 2 rewrites; identical 0, repeat 1, passed 0, refused again, "
            "same first code 0, refused again, other first code 1, other 0\n") in text
    assert ("  rep step 1 attempt 3: step_invalid [NODE_UNREACHABLE]  fate repeat  prompt "
            "tokens +0 vs replaced completion 50  rewrite stopped: repeat\n") in text


def test_without_a_repeat_stop_the_lines_are_as_before(tmp_path: Path) -> None:
    # The same texts under the stop "limit", as the chain5 and chain6 records
    # hold them: the fate comes from the record's stop, not from the texts, so
    # neither the counts nor the printed lines gain a "repeat".
    evidence = Evidence(tmp_path)
    evidence.trajectory("old", [_repeating_step("limit")], "step_invalid", max_rewrites=2)
    lines_for(evidence, "10:00:00", "10:00:05", "10:00:10")
    summary, text = evidence.summarize()
    assert all(view["problems"] == [] for view in summary["trajectories"]), text
    rewrites = summary["rewrites"]
    assert rewrites["fates"] == {"identical": 0, "passed": 0, "refused_same_first_code": 0,
                                 "refused_other_first_code": 2, "other": 0}
    assert ("rewrite fates: 2 rewrites; identical 0, passed 0, refused again, same first "
            "code 0, refused again, other first code 2, other 0\n") in text
    assert "repeat" not in text


# --- release chain8: text nodes, line classes, --vllm-log, --vllm-pairing --------------------

CHAIN8_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "chain8-summary"
TASK_DIR = Path(__file__).resolve().parents[2] / (
    ".agent-workflow/tasks/20260924-four-case-product-test")
# The output of chain-summary.py at 1f16927 on the records of the seven runs so far, plain and
# with --check-scripted --reference <the run's staged reference rows>: (exit code, sha256 of
# stdout, sha256 of the --json file). Every chain8 change must leave them as they are.
EARLIER_RUNS = [
    ("release-chain1/collected/job-1110786", "release-chain1/staging-b592fbb/stack-chain-v01",
     [(0, "9ccde9852501d144a0bbf8b1aaa745c811ec9f2177a228f5a601cc9cee903fff",
       "a2d751d5d0cd702a0f7d19563ed352fef06bde59e21a93dd6ecfcd580123ea3e"),
      (0, "f458dbd943a6f7f44e046ef4309636e52743a198c037a27e4a6259109d90ae69",
       "e4aa9eecd6de208adf621f000aa57cff560a0bcbd7a107a95bfd2756015e64c6")]),
    ("release-chain2-r2/collected/job-1117878", "release-chain2-r2/staging-c2f8821/stack-chain-v03",
     [(0, "c6f62b4166256a7fb5f872997b38ea582ddb2149b81eb88ce90841ec382dfc62",
       "1acc0f340edb019eb7cbc52a45c557eeeaf88919873f1913497231553b7698e2"),
      (0, "5271bcb92258b927180ba047fd13fd44dd88d1e86f99dad346a7e973e8553303",
       "00089366de27ccc505f81d30db99f2b64272268fb6cc0e08a37e0dd8429c10c6")]),
    ("release-chain3/collected/job-1121898", "release-chain3/staging-ccbb45c/stack-chain-v04",
     [(0, "7fedb9f10127868aa1da16b684278135be928d8d849e5e54375b44e2ddfa514d",
       "827f68b6f911a866862db0874c5c9f94a50603e646b0070f84a4590f42bb7cc4"),
      (0, "19ada1f444952f2e5d5b9620276b30e1ad94633d3913d8f4c86cb109416e3c84",
       "b96f8c89363746e1ca8000a82e07e0abd74b73150b134d36d6d08b2ea47b8bb5")]),
    ("release-chain4/collected/job-1122640", "release-chain4/staging-ab82487/stack-chain-v05",
     [(0, "1a49a75a8831d958a9d54c05ce33c83eb4f5d6e7b159cce0075bb9fd51cc5462",
       "e237d36b8f84d32f018a38d963255cc711284bb2602097428ccd7f642785266a"),
      (0, "3968427652c0a2de061d7c573ddefa4341b8a8b4c7926bab6d18b65721a410c8",
       "9f1ce5621373c642bedef977a24052250ce19293975afbad1bf35592345fb62e")]),
    ("release-chain5/collected/job-1123200", "release-chain5/staging-56c9ccf/stack-chain-v06",
     [(0, "1b84411fbb803b4af95c9a02cad6bf76b03eb24c668a32a64aa39409704f8cf6",
       "670a1e7049be6ab03588f63afc292538b2b7644f608e1870d3cc3ac4665dcd06"),
      (0, "9f4de2f9188e4c24d9ce19b1f1c7eda59b5c4c4d475328b5a77461ad2399d6c0",
       "50a3ae92ec43238f38910dd05b5bacd9b06ebb0fd3d01a3bac4bd537130dc833")]),
    ("release-chain6/collected/job-1124885", "release-chain6/staging-56c9ccf/stack-chain-v07",
     [(0, "2c677b2497cb9dc1381a6c7f73f9241c0d6b9b26f70857fd2d93f77490cb9341",
       "897d53c35c6ce088e629c0164c02f0fa747460dbdb561e555e13bfdb8672bd45"),
      (0, "39e4b3281afa17ed281d1750865364da81ae39f30bce2365b32ffa091e501395",
       "5581864250fa252367e25b0539bf6a7418402c984be6af9516f62e1cdf3a2db0")]),
    ("release-chain7/collected/job-1136172", "release-chain7/staging-1f16927/stack-chain-v08",
     [(0, "e3cbe465d34d1321709017c924e7d9c8f927cba5bef840cde6167221b7fb84ff",
       "a74c5f164f3689e0e46a9435ae7dc6c0608c39642aa23faf08d0e9ac363f9258"),
      (0, "f2539ace9ffcc2e3e57c8ac195c687414ea0d410c547d2e1dce4233f3af6ec44",
       "ba6fec8acc94cdf64c2b1cbc9e91b1fe17db86f8b36ce1f1629c21e0c5518846")]),
]


def collected_chain(job: str) -> Path | None:
    found = sorted(glob.glob(str(TASK_DIR / job / "stack-logs-*" / "chain")))
    return Path(found[0]) if found else None


def summary_bytes(args: list[str], out: Path) -> tuple[int, bytes, bytes]:
    done = subprocess.run([sys.executable, str(SCRIPT), *args, "--json", str(out)],
                          capture_output=True)
    return done.returncode, done.stdout, out.read_bytes()


def test_chain7_records_give_the_collected_summary_byte_for_byte(tmp_path: Path) -> None:
    chain = collected_chain("release-chain7/collected/job-1136172")
    if chain is None:
        pytest.skip("chain7's collected records are not on this machine")
    code, stdout, written = summary_bytes([str(chain)], tmp_path / "plain.json")
    assert code == 0
    assert stdout == (chain / "summary.txt").read_bytes()
    assert written == (chain / "summary.json").read_bytes()
    # With the scripted check: the criterion lines chain7 printed, then summary.txt with the
    # verdict line before the rewrite table; the JSON is summary.json plus scripted_checks.
    reference = TASK_DIR / "release-chain7/staging-1f16927/stack-chain-v08/chain-reference"
    code, stdout, written = summary_bytes(
        [str(chain), "--check-scripted", "--reference", str(reference)], tmp_path / "check.json")
    assert code == 0
    criteria = [line for line in (chain / "scripted-check.txt").read_text("utf-8").splitlines()
                if line.startswith("criterion ")]
    plain = (chain / "summary.txt").read_text("utf-8").split("\n")
    at = plain.index("rewrite table: trajectory, step, attempt: what it ended as")
    expected = "\n".join(criteria + plain[:at] + ["CHAIN_SCRIPTED_OK"] + plain[at:])
    assert stdout.decode("utf-8") == expected
    with_checks = json.loads(written)
    assert [check["ok"] for check in with_checks.pop("scripted_checks")] == [True] * 4
    assert with_checks == json.loads((chain / "summary.json").read_text("utf-8"))


@pytest.mark.parametrize("job, staging, expected", EARLIER_RUNS,
                         ids=[job.split("/")[0] for job, _s, _e in EARLIER_RUNS])
def test_the_output_on_the_seven_runs_so_far_is_that_of_1f16927(
        tmp_path: Path, job: str, staging: str, expected: list[tuple[int, str, str]]) -> None:
    chain = collected_chain(job)
    if chain is None:
        pytest.skip("the collected records of %s are not on this machine" % job)
    reference = TASK_DIR / staging / "chain-reference"
    got = []
    for label, args in (("plain", [str(chain)]),
                        ("check", [str(chain), "--check-scripted", "--reference", str(reference)])):
        code, stdout, written = summary_bytes(args, tmp_path / (label + ".json"))
        got.append((code, hashlib.sha256(stdout).hexdigest(), hashlib.sha256(written).hexdigest()))
    assert got == expected


def text_node(mode: str, status: str = "emitted", reason: str | None = None) -> dict[str, Any]:
    """step.text_node as the adapter writes it (DESIGN.md B.4), for chain7's f1 final step 3."""
    emitted_ids = {"view": ["s3_v1"], "engine": ["s3_v1", "s3_t1"]}[mode] \
        if status == "emitted" else []
    return {"version": "chain8-text-node/v1", "mode": mode, "status": status, "reason": reason,
            "detail": None, "node_id": "n4", "op": "summarize", "input_node": "n3",
            "input_op_id": "s3_r1", "view_op_id": "s3_v1", "text_op_id": "s3_t1",
            "emitted_op_ids": emitted_ids, "view_sql": None, "view_row_limit": 20,
            "view_cell_chars": 2000, "instruction": "Summarize.", "instruction_sha256": "0" * 64,
            "system_content": "Summarize.", "output_fields": [], "outputs": [],
            "request": {"model": "cp5105-qwen3-8b", "temperature": 0.7, "seed": 0,
                        "max_tokens": 1024, "chat_template_kwargs": {"enable_thinking": False}},
            "url": None if mode == "view" else "http://127.0.0.1:19180/r/pass-b/t/engine/v1/"
                                                  "chat/completions",
            "timeout_sec": 180.0}


def text_run(root: Path, shape: str, *, node: dict[str, Any] | None = None,
             child_edit: Any = None) -> Evidence:
    """One scripted trajectory whose final step 3 ran the m3 round of ``shape`` (pass-a or
    pass-b): the parent's round and the child's result are the fixtures copied from m3."""
    evidence = Evidence(root)
    parent = json.loads((CHAIN8_FIXTURES / ("m3-%s-parent-result.json" % shape)).read_text())
    child = json.loads((CHAIN8_FIXTURES / ("m3-%s-child-1-result.json" % shape)).read_text())
    if child_edit is not None:
        child_edit(child)
    plans = parent["data"]["result"]["outputs"]["round"]["plan"]
    name = "f1"
    evidence.plan.append({"id": name, "case_id": "case", "seed": 0, "mode": "scripted"})
    evidence.state[name] = {"state": "finished"}
    step = {"step_index": 3, "kind": "final", "outcome": "emitted", "issue_codes": [],
            "op_ids": ["s3_r1"], "model": {"mode": "scripted", "ok": True},
            "text_node": node if node is not None else text_node(
                "view" if shape == "pass-a" else "engine")}
    evidence.write("adapter/%s/call-001.json" % name, {
        "call": 1, "received_at": DAY + "10:00:00" + ZONE, "state": "answered",
        "step": step, "reply": plans[0]})
    evidence.write("adapter/%s/call-002.json" % name, {
        "call": 2, "received_at": DAY + "10:00:05" + ZONE, "state": "answered", "step": None,
        "reply": {"next": "STOP"}})
    evidence.write("adapter/%s/trajectory.json" % name, {
        "planner_calls": 2, "adapter_stop_reason": "final",
        "steps": [{"step_index": 3, "observed": True, "observed_rows": 3}]})
    child_id = child["data"]["job_id"]
    evidence.write("trajectories/%s/parent-record.json" % name, {
        "ok": True, "data": {"job_id": "p-f1", "status": "completed", "error": None,
                             "child_job_ids": [child_id]}})
    evidence.write("trajectories/%s/parent-result.json" % name, parent)
    evidence.write("trajectories/%s/child-1-record.json" % name, {
        "ok": True, "data": {"job_id": child_id, "status": "completed", "parent_job_id": "p-f1"}})
    evidence.write("trajectories/%s/child-1-result.json" % name, child)
    return evidence


def stored_df(shape: str, key: str) -> str:
    child = json.loads((CHAIN8_FIXTURES / ("m3-%s-child-1-result.json" % shape)).read_text())
    return json.loads(child["data"]["result"]["outputs"]["round_1"][key][0])["table"]["df"]


def test_a_pass_a_final_with_its_view_leaf_has_no_problem(tmp_path: Path) -> None:
    summary, text = text_run(tmp_path, "pass-a").summarize()
    (view,) = summary["trajectories"]
    assert view["problems"] == [], text
    assert view["outcome"] == "final"
    assert view["rows"] == {"s3_r1": 3} and view["emitted_ops"] == ["s3_r1"]
    df = stored_df("pass-a", "leaf_retrieval_round_1_s3_v1_8931")
    assert view["text_node"] == {
        "status": "emitted", "reason": None, "mode": "view", "step_index": 3,
        "view_op_id": "s3_v1", "text_op_id": "s3_t1", "view_rows": 3,
        "view_df_sha256": hashlib.sha256(df.encode("utf-8")).hexdigest(),
        "engine_text_sha256": None}
    assert "text node view emitted view_rows 3" in text


def test_a_pass_b_final_with_its_export_and_text_leaf_has_no_problem(tmp_path: Path) -> None:
    summary, text = text_run(tmp_path, "pass-b").summarize()
    (view,) = summary["trajectories"]
    assert view["problems"] == [], text
    assert view["rows"] == {"s3_r1": 3} and view["emitted_ops"] == ["s3_r1"]
    df = stored_df("pass-b", "export_retrieval_round_1_s3_v1_8931")
    reply = "STAND-IN summary: AAPL closed between 228.01 and 232.80 over three days."
    assert view["text_node"]["mode"] == "engine" and view["text_node"]["view_rows"] == 3
    assert view["text_node"]["view_df_sha256"] == hashlib.sha256(df.encode()).hexdigest()
    assert view["text_node"]["engine_text_sha256"] == hashlib.sha256(reply.encode()).hexdigest()
    # The text request is counted apart from the planner lines (none here).
    assert summary["vllm_pairing"]["text_request_lines"] == 0
    assert summary["vllm_pairing"]["unclassified_request_lines"] == 0


def test_a_missing_view_leaf_or_export_is_a_problem(tmp_path: Path) -> None:
    def drop(key: str) -> Any:
        return lambda child: child["data"]["result"]["outputs"]["round_1"].pop(key)

    summary, _text = text_run(tmp_path / "a", "pass-a",
                              child_edit=drop("leaf_retrieval_round_1_s3_v1_8931")).summarize()
    assert summary["trajectories"][0]["problems"] == [
        "round 1 stored ['s3_r1'], step 3 emitted ['s3_r1', 's3_v1']"]
    assert summary["trajectories"][0]["text_node"]["view_rows"] is None
    summary, _text = text_run(tmp_path / "b", "pass-b",
                              child_edit=drop("export_retrieval_round_1_s3_v1_8931")).summarize()
    assert summary["trajectories"][0]["problems"] == ["round 1 does not export the view s3_v1"]
    summary, _text = text_run(tmp_path / "c", "pass-b",
                              child_edit=drop("leaf_llm_round_1_s3_t1_9502")).summarize()
    assert summary["trajectories"][0]["problems"] == [
        "round 1 stored ['s3_r1'], step 3 emitted ['s3_r1', 's3_t1']"]
    assert summary["trajectories"][0]["text_node"]["engine_text_sha256"] is None


def test_a_text_node_not_executed_expects_the_roots_only(tmp_path: Path) -> None:
    node = text_node("view", status="not_executed", reason="TEXT_INPUT_NOT_ROOT")
    summary, text = text_run(
        tmp_path, "pass-a", node=node,
        child_edit=lambda child: child["data"]["result"]["outputs"]["round_1"].pop(
            "leaf_retrieval_round_1_s3_v1_8931")).summarize()
    (view,) = summary["trajectories"]
    # The parent's round still lists the view in this made-up record; it is set apart.
    assert view["problems"] == [], text
    assert view["text_node"]["status"] == "not_executed"
    assert "text node view not_executed[TEXT_INPUT_NOT_ROOT] view_rows -" in text


def test_an_unreadable_text_output_is_a_problem_not_an_error(tmp_path: Path) -> None:
    def garble(child: dict[str, Any]) -> None:
        child["data"]["result"]["outputs"]["round_1"]["leaf_llm_round_1_s3_t1_9502"] = ["{"]

    summary, _text = text_run(tmp_path, "pass-b", child_edit=garble).summarize()
    assert "round 1 has an unreadable text output s3_t1" in summary["trajectories"][0]["problems"]


def test_line_classes() -> None:
    line_class = script_module().line_class
    head = "INFO 11-14 03:20:41 [request_logger.py:63] Received request x: params: SamplingParams("
    planner = head + ("n=1, seed=0, max_tokens=8192, structured_outputs=StructuredOutputsParams("
                      "json=None, json_object=True, disable_any_whitespace=False), extra_args=None)")
    assert line_class(planner) == "planner"
    assert line_class(head + "n=1, seed=0, max_tokens=1024, structured_outputs=None)") == "text"
    assert line_class(head + "n=1, max_tokens=1024, structured_outputs=StructuredOutputsParams("
                      "json_object=True))") == "unclassified"
    assert line_class(head + "n=1, max_tokens=8192, structured_outputs=None)") == "unclassified"
    # A cut field counts as absent.
    assert line_class(head + "n=1, max_tokens=819") == "unclassified"
    assert line_class(head + "n=1, max_tokens=8192, json_object=True") == "unclassified"
    assert line_class("no params here") == "unclassified"


def test_text_and_unclassified_lines_are_counted_and_not_paired(tmp_path: Path) -> None:
    evidence = base(tmp_path)
    evidence.request_line("10:01:50", kind="text")
    evidence.request_line("10:01:51", kind="unclassified")
    evidence.request_line("10:01:52", kind="text")
    summary, text = evidence.summarize()
    pairing = summary["vllm_pairing"]
    assert pairing["request_lines"] == 10 and pairing["paired"] == 10
    assert pairing["unpaired_lines"] == [] and pairing["calls_missing_a_line"] == 0
    assert pairing["text_request_lines"] == 2 and pairing["unclassified_request_lines"] == 1
    assert "vllm request lines / paired with an adapter call: 10 / 10\n" in text
    assert "vllm request lines not paired here (text / unclassified): 2 / 1\n" in text


def test_without_other_lines_the_counts_and_the_line_stay_out(tmp_path: Path) -> None:
    summary, text = base(tmp_path).summarize()
    assert "text_request_lines" not in summary["vllm_pairing"]
    assert "not paired here" not in text


def test_a_relative_vllm_log_exits_2(tmp_path: Path) -> None:
    evidence = base(tmp_path)
    evidence.finish()
    done = subprocess.run([sys.executable, str(SCRIPT), str(tmp_path), "--vllm-log",
                           "vllm/vllm.log"], capture_output=True, text=True)
    assert done.returncode == 2 and done.stdout == ""
    assert "--vllm-log must be an absolute path" in done.stderr


def test_an_absolute_vllm_log_is_read_instead_of_the_default(tmp_path: Path) -> None:
    evidence = base(tmp_path)
    evidence.finish()
    window = tmp_path / "windows" / "vllm-pass-a.log"
    window.parent.mkdir()
    (tmp_path / "vllm" / "vllm.log").rename(window)
    out = tmp_path / "s.json"
    done = subprocess.run([sys.executable, str(SCRIPT), str(tmp_path), "--vllm-log", str(window),
                           "--json", str(out)], capture_output=True, text=True, check=True)
    pairing = json.loads(out.read_text())["vllm_pairing"]
    assert pairing["paired"] == 10 and pairing["log_present"] is True
    assert pairing["text_request_lines"] == 0 and pairing["unclassified_request_lines"] == 0
    assert "vllm request lines / paired with an adapter call: 10 / 10\n" in done.stdout


def test_vllm_pairing_not_decidable_pairs_nothing(tmp_path: Path) -> None:
    evidence = base(tmp_path)
    evidence.finish()
    out = tmp_path / "s.json"
    done = subprocess.run([sys.executable, str(SCRIPT), str(tmp_path), "--vllm-pairing",
                           "not-decidable", "--json", str(out)], capture_output=True, text=True,
                          check=True)
    summary = json.loads(out.read_text())
    assert summary["vllm_pairing"] == {"status": "not_decidable", "reason": "window"}
    assert all(view["problems"] == [] for view in summary["trajectories"])
    assert ("vllm request lines / paired with an adapter call: not decidable (the log window "
            "of this pass could not be cut)") in done.stdout


# -- release chain12: thinking runs -------------------------------------------------

def test_line_class_accepts_the_thinking_planner_max_tokens() -> None:
    module = script_module()
    assert module.line_class(
        "x SamplingParams(max_tokens=16384, json_object=True, seed=0)") == "planner"
    assert module.line_class(
        "x SamplingParams(max_tokens=8192, json_object=True, seed=0)") == "planner"
    assert module.line_class(
        "x SamplingParams(max_tokens=16384, json_object=False, seed=0)") == "unclassified"
    assert module.line_class(
        "x SamplingParams(max_tokens=1024, json_object=False, seed=0)") == "text"


def test_a_thinking_run_shows_the_text_estimate_of_the_replaced_reply() -> None:
    module = script_module()

    def attempt(text: str, completion: int) -> dict[str, Any]:
        return {"seed": 0, "requested_at": "2026-11-11T00:00:00+0800",
                "model": {"mode": "local_http", "ok": False,
                          "error_code": "CONTENT_PARSE_FAILURE", "phase": "content_parse",
                          "prompt_tokens": 10, "completion_tokens": completion,
                          "finish_reason": "stop", "raw_text": text},
                "verdict": "step_parse_failure"}

    call = {"state": "answered", "received_at": "2026-11-11T00:00:00+0800"}
    step = {"step_index": 1, "outcome": "step_parse_failure",
            "attempts": [attempt("{}", 9000), attempt("{\"a\": 1}", 9000)]}
    thinking_attempts, _problems = module.step_attempts(
        call, step, 4, False, 0, None, thinking=True)
    assert thinking_attempts[1]["replaced_completion_tokens"] == 1
    plain_attempts, _problems = module.step_attempts(
        call, step, 4, False, 0, None)
    assert plain_attempts[1]["replaced_completion_tokens"] == 9000


def test_the_text_summary_classifier_accepts_the_thinking_planner_limit() -> None:
    path = SCRIPT.parent / "chain-text-summary.py"
    spec = importlib.util.spec_from_file_location("chain_text_summary_script", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.line_class(
        "x SamplingParams(max_tokens=16384, json_object=True, seed=0)") == "planner"
    assert module.line_class(
        "x SamplingParams(max_tokens=8192, json_object=True, seed=0)") == "planner"


def test_the_rewrite_table_labels_the_thinking_value_as_an_estimate() -> None:
    module = script_module()
    attempt = {"attempt": 2, "ends_as": "step_parse_failure", "issue_codes": [],
               "refusal_code": "CONTENT_PARSE_FAILURE", "error_code": None,
               "fate": "other", "other_as": "other", "prompt_token_delta": 0,
               "replaced_completion_tokens": 1, "rewrite_stop": None}
    view = {"trajectory_id": "t", "mode": "model", "ran": True, "thinking": True,
            "steps": [{"step_index": 1, "outcome": "step_parse_failure",
                       "attempts": [{"attempt": 1, "ends_as": "step_parse_failure",
                                     "issue_codes": [], "refusal_code": None,
                                     "error_code": None, "rewrite_stop": None}, attempt]}]}
    fates = {name: 0 for name in ("identical", "passed", "refused_same_first_code",
                                  "refused_other_first_code", "other")}
    rewrites = {"final_within": [None, None, None], "model_trajectories_ran": 1,
                "max_rewrites": 4, "fates": fates, "other": {}, "not_run": []}
    text = module.render_rewrites([view], rewrites)
    assert "prompt tokens +0 vs resent text estimate 1" in text


def test_the_json_rewrite_row_names_the_thinking_estimate() -> None:
    module = script_module()
    attempt = {"attempt": 2, "ends_as": "step_parse_failure", "issue_codes": [],
               "refusal_code": "CONTENT_PARSE_FAILURE", "error_code": None,
               "fate": "other", "other_as": "other", "prompt_token_delta": 0,
               "replaced_completion_tokens": 1, "rewrite_stop": None}
    view = {"trajectory_id": "t", "mode": "model", "ran": True, "thinking": True,
            "outcome": "step_parse_failure", "rewrites_needed": None,
            "max_rewrites": 4,
            "steps": [{"step_index": 1, "outcome": "step_parse_failure",
                       "attempts": [{"attempt": 1, "ends_as": "step_parse_failure",
                                     "issue_codes": [], "refusal_code": None,
                                     "error_code": None, "rewrite_stop": None}, attempt]}]}
    summary = module.rewrite_summary([view])
    row = summary["rewrites"][0]
    assert row["replaced_text_estimate"] == 1
    assert "replaced_completion_tokens" not in row
    exported = module.json_export({"trajectories": [view]})
    attempt = exported["trajectories"][0]["steps"][0]["attempts"][1]
    assert attempt["replaced_text_estimate"] == 1
    assert "replaced_completion_tokens" not in attempt
