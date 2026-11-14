"""chain-text-summary.py (release chain8, DESIGN.md B.8) on made-up records.

The records come from tests/fixtures/chain8-summary/make_records.py: a job of three small
trajectories in the layout of B.7, with the proxy's, the own step's and the adapter's records,
the vLLM log, its windows and arm A's manifest. The copies edited by ``adversarial`` and the
refused requests of ``own_status`` give the cases the summary must tell apart.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "chain8-summary"
SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "soc" / "stack" / "chain-text-summary.py"


def maker() -> Any:
    spec = importlib.util.spec_from_file_location("chain8_make_records", FIXTURES / "make_records.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run(chain: Path) -> tuple[dict[str, Any], str]:
    out = chain.parent / "text-summary.json"
    done = subprocess.run([sys.executable, str(SCRIPT), str(chain), "--json", str(out)],
                          capture_output=True, text=True, check=True)
    return json.loads(out.read_text("utf-8")), done.stdout


def made(tmp_path: Path, *kinds: str, **options: Any) -> Path:
    module = maker()
    chain = Path(module.make(str(tmp_path / "job"), **options))
    for kind in kinds:
        module.adversarial(str(chain), kind)
    return chain


def pairs_of(summary: dict[str, Any], kind: str) -> dict[str, dict[str, Any]]:
    return {pair["trajectory_id"]: pair for pair in summary["pairs"] if pair["kind"] == kind}


def test_the_three_pair_kinds_with_their_cache_state(tmp_path: Path) -> None:
    summary, text = run(made(tmp_path))
    b = pairs_of(summary, "B-own~B-engine")
    a_engine = pairs_of(summary, "A-own~B-engine")
    a_own = pairs_of(summary, "A-own~B-own")
    ids = ["m-final-s0", "final-f1-news-lite", "final-f2-single-aapl",
           "final-f2-pair-aapl-nvda", "final-f3-income-news-lite"]
    assert list(b) == ids and list(a_engine) == ids and list(a_own) == ids
    # Arm A's own step sends first, the engine second, arm B's own step third.
    for pair in b.values():
        assert pair["comparable"] and pair["body_same"] and pair["reply_same"]
        assert pair["seen"] == [2, 1] and pair["state"] == "matched"
    for pair in a_engine.values():
        assert pair["comparable"] and pair["seen"] == [0, 1] and pair["state"] == "unmatched"
    for pair in a_own.values():
        assert pair["comparable"] and pair["seen"] == [0, 2] and pair["state"] == "unmatched"
    assert b["m-final-s0"]["view_rows"] == 20 and b["final-f2-pair-aapl-nvda"]["view_rows"] == 2
    lines = [line for line in text.splitlines() if line.startswith("CHAIN8_")]
    assert lines == [
        "CHAIN8_TEXT_PAIRS kind=B-own~B-engine pairs=5 comparable=5 body_same=5 reply_same=5 "
        "state_matched=5",
        "CHAIN8_TEXT_PAIRS kind=A-own~B-engine pairs=5 comparable=5 body_same=5 reply_same=5 "
        "state_matched=0",
        "CHAIN8_TEXT_PAIRS kind=A-own~B-own pairs=5 comparable=5 body_same=5 reply_same=5 "
        "state_matched=0",
        "CHAIN8_ARM_A_UNCHANGED",
    ]
    assert summary["finals_reached"] == {"pass-a": 1, "finals-a": 4, "pass-b": 1, "finals-b": 4}
    assert summary["own_step"]["pass-a"] == {"sent": 1, "no_text_node": 2, "not_sent": {},
                                             "failed": 0}
    assert all(row["same"] for row in summary["engine_readback"])
    assert len(summary["engine_readback"]) == 5


def test_seen_before_is_not_still_cached_and_no_route_defect_is_claimed(tmp_path: Path) -> None:
    _summary, text = run(made(tmp_path))
    assert '"seen before"' in text and 'it is not "still cached"' in text
    assert "129,712 tokens" in text
    assert "not a route defect" in text
    assert "route defect:" not in text


def test_the_requests_carry_their_context(tmp_path: Path) -> None:
    summary, _text = run(made(tmp_path))
    rows = summary["requests"]
    assert [(row["pass"], row["route"]) for row in rows][:6] == [
        ("pass-a", "own"), ("finals-a", "own"), ("finals-a", "own"), ("finals-a", "own"),
        ("finals-a", "own"), ("pass-b", "engine")]
    engine = rows[5]
    body = json.loads((Path(str(made(tmp_path / "again"))) / "text-proxy" /
                       "req-0006.request.bin").read_text("utf-8"))
    assert engine["user_content_chars"] == len(body["messages"][-1]["content"])
    assert all(isinstance(row["prompt_tokens"], int) and row["finish_reason"] == "stop"
               for row in rows)


def test_view_rows_0_pairs_are_counted_apart(tmp_path: Path) -> None:
    summary, text = run(made(tmp_path, "view-rows-0"))
    b = pairs_of(summary, "B-own~B-engine")["final-f1-news-lite"]
    assert b["view_rows"] == 0 and b["comparable"]
    a = pairs_of(summary, "A-own~B-engine")["final-f1-news-lite"]
    assert a["view_rows"] == 5 and not a["comparable"] and a["why_not"] == "view_differs"
    assert "pairs with view_rows 0, counted apart: kind=B-own~B-engine pairs=1" in text
    assert ("CHAIN8_TEXT_PAIRS kind=B-own~B-engine pairs=4 comparable=4 body_same=4 "
            "reply_same=4 state_matched=4") in text


def test_a_refused_request_is_listed_apart_and_not_expected_as_a_line(tmp_path: Path) -> None:
    chain = made(tmp_path, own_status={"finals-b": {"final-f3-income-news-lite": 400}})
    summary, text = run(chain)
    assert [(entry["pass"], entry["trajectory_id"], entry["route"], entry["upstream_status"])
            for entry in summary["proxy"]["not_200"]] == [
        ("finals-b", "final-f3-income-news-lite", "own", 400)]
    span = summary["vllm_spans"]["own-b2"]
    assert span["text"] == 3 and span["proxy_forwarded_200"] == 3
    assert len(span["proxy_forwarded_other"]) == 1
    assert span["text_paired"] and span["seeds_match"]
    pair = pairs_of(summary, "B-own~B-engine")["final-f3-income-news-lite"]
    assert pair["body_same"] is True and pair["reply_same"] is None
    assert "body same, reply absent" in text


def test_spans_pair_text_lines_with_proxy_records_in_order(tmp_path: Path) -> None:
    summary, _text = run(made(tmp_path))
    spans = summary["vllm_spans"]
    assert {name: (entry["planner"], entry["text"], entry["proxy_forwarded_200"])
            for name, entry in spans.items()} == {
        "pass-a": (3, 0, 0), "finals-a": (0, 0, 0), "own-a": (0, 5, 5), "pass-b": (3, 1, 1),
        "own-b1": (0, 1, 1), "finals-b": (0, 4, 4), "own-b2": (0, 4, 4)}
    assert all(entry["text_paired"] and entry["seeds_match"] for entry in spans.values())
    assert summary["outside_spans"] == 0
    assert summary["text_before_last_pass_a_planner"] == 0


def test_a_missing_window_is_not_decidable(tmp_path: Path) -> None:
    chain = made(tmp_path)
    os.remove(chain / "windows" / "vllm-own-b1.log")
    summary, text = run(chain)
    assert summary["vllm_spans"]["own-b1"] == {"status": "not_decidable", "reason": "window"}
    assert "vllm span own-b1: not decidable (no window)" in text


def test_the_invariant_a_text_line_before_pass_as_last_planner_line(tmp_path: Path) -> None:
    summary, _text = run(made(tmp_path, "text-before-planner"))
    assert summary["text_before_last_pass_a_planner"] == 1
    assert summary["vllm_spans"]["pass-a"]["text"] == 1
    assert not summary["vllm_spans"]["pass-a"]["text_paired"]


def test_the_manifest_unchanged_changed_and_missing(tmp_path: Path) -> None:
    summary, text = run(made(tmp_path / "a", "manifest-changed"))
    assert summary["arm_a_manifest"] == "changed"
    assert summary["changed_files"] == ["finals-a/adapter/final-f1-news-lite/trajectory.json"]
    assert "CHAIN8_ARM_A_CHANGED 1 files" in text.splitlines()
    chain = made(tmp_path / "b")
    os.remove(chain / "arm-a-manifest.json")
    summary, text = run(chain)
    assert summary["arm_a_manifest"] == "missing"
    assert "CHAIN8_ARM_A_MISSING" in text.splitlines()
    # The log grows after arm A; only its recorded prefix is held.
    chain = made(tmp_path / "c")
    with open(chain / "vllm" / "vllm.log", "ab") as handle:
        handle.write(b"a later line\n")
    assert run(chain)[0]["arm_a_manifest"] == "unchanged"
    with open(chain / "vllm" / "vllm.log", "r+b") as handle:
        handle.write(b"X")
    summary, _text = run(chain)
    assert summary["changed_files"] == ["vllm/vllm.log (prefix)"]


def test_a_duplicate_engine_request_is_named(tmp_path: Path) -> None:
    summary, text = run(made(tmp_path, "duplicate-engine"))
    assert summary["proxy"]["duplicates"] == ["pass-b/m-final-s0/engine"]
    assert "duplicates pass-b/m-final-s0/engine" in text


def test_no_secret_is_read_or_printed(tmp_path: Path) -> None:
    chain = made(tmp_path)
    secret = "TESTKEY-not-a-secret-chain8"
    (chain / "text-proxy" / "proxy.log").write_text("Authorization: Bearer %s\n" % secret)
    (chain / "chain-text-bearer.token").write_text(secret + "\n")
    summary, text = run(chain)
    assert secret not in text and secret not in json.dumps(summary)


def test_a_missing_directory_exits_2(tmp_path: Path) -> None:
    done = subprocess.run([sys.executable, str(SCRIPT), str(tmp_path / "none")],
                          capture_output=True, text=True)
    assert done.returncode == 2 and done.stdout == ""


def marks_of(chain: Path) -> list[dict[str, Any]]:
    lines = (chain / "windows" / "offsets.jsonl").read_text("utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def write_marks(chain: Path, marks: list[dict[str, Any]]) -> None:
    (chain / "windows" / "offsets.jsonl").write_text(
        "".join(json.dumps(mark) + "\n" for mark in marks), "utf-8")


def test_a_malformed_mark_line_is_skipped_and_its_spans_are_not_decidable(
        tmp_path: Path) -> None:
    chain = made(tmp_path)
    marks = marks_of(chain)
    for mark in marks:
        if mark["name"] == "pass-a-end":
            del mark["vllm_bytes"]
        if mark["name"] == "own-b1-end":
            mark["epoch_ms"] = True
    write_marks(chain, marks)
    summary, text = run(chain)
    spans = summary["vllm_spans"]
    assert {name for name, entry in spans.items() if entry["status"] != "read"} == {
        "pass-a", "finals-a", "own-b1", "finals-b"}
    assert spans["own-a"]["status"] == "read" and spans["own-b2"]["status"] == "read"
    assert summary["outside_spans"] is None
    assert summary["text_before_last_pass_a_planner"] is None
    assert "text or unclassified lines before pass-a's last planner line: not decidable" in text


def test_an_internal_error_is_one_line_and_exit_code_3(tmp_path: Path, monkeypatch: Any,
                                                       capsys: Any) -> None:
    spec = importlib.util.spec_from_file_location("chain_text_summary_main", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def broken(_root: str) -> None:
        raise KeyError("record content that must not be printed")

    monkeypatch.setattr(module, "build", broken)
    monkeypatch.setattr(sys, "argv", ["chain-text-summary.py", str(tmp_path)])
    assert module.main() == 3
    captured = capsys.readouterr()
    assert captured.out == "chain-text-summary: internal error KeyError\n"
    assert "record content" not in captured.out + captured.err
    assert "Traceback" not in captured.out + captured.err


def test_no_planner_line_in_pass_as_span_is_not_decidable(tmp_path: Path) -> None:
    chain = made(tmp_path)
    at = {mark["name"]: mark["vllm_bytes"] for mark in marks_of(chain)}
    low, high = at["pass-a-start"], at["pass-a-end"]
    log_path = chain / "vllm" / "vllm.log"
    log = log_path.read_bytes()
    assert log[low:high].count(b"Received request") == 3
    # The same length, so every offset stays valid; pass-a's span then holds no request line.
    log_path.write_bytes(log[:low] + log[low:high].replace(b"Received request",
                                                           b"Xeceived request") + log[high:])
    summary, text = run(chain)
    assert summary["text_before_last_pass_a_planner"] is None
    assert summary["outside_spans"] == 0
    assert "text or unclassified lines before pass-a's last planner line: not decidable" in text


def test_a_completed_child_without_its_text_leaf_stays_in_the_read_back(tmp_path: Path) -> None:
    summary, text = run(made(tmp_path, "engine-leaf-missing"))
    rows = {row["trajectory_id"]: row for row in summary["engine_readback"]
            if row["pass"] == "pass-b"}
    assert rows["m-final-s0"]["child_status"] == "completed"
    assert rows["m-final-s0"]["leaf_text_sha256"] is None and rows["m-final-s0"]["same"] is False
    assert "engine read-back pass-b/m-final-s0: child completed, leaf equals the proxy's reply: no" \
        in text
