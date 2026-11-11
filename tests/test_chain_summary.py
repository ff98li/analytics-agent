"""chain-summary.py: the reply counts and the request pairing (release chain2).

The offline check runs scripted trajectories only, so the counts over model
replies and the pairing with the vLLM request log are exercised here, on a
small evidence directory written by hand in the layout chain-run.sh leaves.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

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

    def request_line(self, clock: str) -> None:
        self.lines.append("(APIServer pid=1) INFO 11-11 %s [request_logger.py:63] Received "
                          "request chatcmpl-x: params: SamplingParams(n=1)" % clock)

    def trajectory(self, name: str, calls: list[dict[str, Any]], stop: str | None, *,
                   mode: str = "model", runner: str = "finished") -> None:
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
                record["step"] = step
                steps.append({"step_index": call["step"], "observed": bool(op_ids),
                              "observed_rows": 1 if op_ids else None})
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
        self.write("adapter/%s/trajectory.json" % name, {
            "planner_calls": len(calls), "adapter_stop_reason": stop, "steps": steps})
        if runner == "finished":
            self.write("trajectories/%s/parent-record.json" % name, {
                "ok": True, "data": {"job_id": "p-" + name, "status": "completed",
                                     "error": None, "child_job_ids": children}})
            self.write("trajectories/%s/parent-result.json" % name, {
                "ok": True, "data": {"result": {"outputs": {"round": {
                    "plan": replies, "results": results}}}}})

    def summarize(self, log_file: bool = True) -> tuple[dict[str, Any], str]:
        self.write("run-plan.json", {"trajectories": self.plan})
        self.write("run-state.json", self.state)
        if log_file:
            log = self.root / "vllm" / "vllm.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_text("\n".join(self.lines) + "\n", "utf-8")
        out = self.root / "summary.json"
        done = subprocess.run([sys.executable, str(SCRIPT), str(self.root), "--json", str(out)],
                              capture_output=True, text=True, check=True)
        return json.loads(out.read_text("utf-8")), done.stdout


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
        assert summary["counts"]["model_calls"] == 12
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

