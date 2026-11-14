"""Tests for deploy/soc/stack/chain-own-step.py (release chain8, B.6).

The fork's renderer is injected (a small fake with the fork's format_map rule
for the system message); the real renderer runs in two-routes-check.py. The
records are hand-made, with made-up tables (tests/fixtures/chain8-routes/).
The proxy is a stub HTTP server on 127.0.0.1; tokens are dummy words.
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import subprocess
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "deploy" / "soc" / "stack" / "chain-own-step.py"
FIXTURES = REPO / "tests" / "fixtures" / "chain8-routes"
BEARER = "TESTKEY-not-a-secret-chain8-own-step"
NOW = 1_800_000_000.0


def load_module():
    spec = importlib.util.spec_from_file_location("chain_own_step", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


own = load_module()


class _SafeDict(dict):
    # Copy of the fork's graph_templates._SafeDict (lines 320-322).
    def __missing__(self, key):
        return "{" + key + "}"


class FakeRenderer:
    """Stand-in for the fork's renderer: system via format_map, user = the df text."""

    def __init__(self, fail: Exception | None = None, conversations: int = 1):
        self.fail = fail
        self.conversations = conversations
        self.calls = []

    def render(self, system_content, item):
        self.calls.append((system_content, item))
        if self.fail is not None:
            raise self.fail
        conversation = [
            {"role": "system", "content": system_content.format_map(_SafeDict())},
            {"role": "user", "content": "TABLE " + item["table"]["df"]},
        ]
        return [conversation] * self.conversations

    @staticmethod
    def normalize(value):
        # Copy of the fork's shared.utils.json.normalize_numbers.
        if isinstance(value, dict):
            return {k: FakeRenderer.normalize(v) for k, v in value.items()}
        if isinstance(value, list):
            return [FakeRenderer.normalize(v) for v in value]
        if isinstance(value, float) and value.is_integer():
            return int(value)
        return value

    @staticmethod
    def info():
        return {"fork_src": "/fake", "graph_templates_sha256": None, "pandas": None,
                "tabulate": None}


class StubProxy:
    def __init__(self, status=200):
        self.requests = []
        self.status = status
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):  # noqa: N802
                body = self.rfile.read(int(self.headers["Content-Length"]))
                stub.requests.append({"path": self.path, "headers": dict(self.headers.items()),
                                      "body": body})
                data = json.dumps({"choices": [{"finish_reason": "length", "message": {
                    "role": "assistant", "content": "reply for %d bytes" % len(body)}}],
                    "usage": {"prompt_tokens": 5}}).encode("utf-8")
                self.send_response(stub.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def proxy():
    server = StubProxy()
    yield server
    server.close()


def fixture(name):
    return json.loads((FIXTURES / name).read_text("utf-8"))


def make_pass(tmp: Path, ids=("made-up-s0",)):
    pass_dir = tmp / "pass"
    pass_dir.mkdir()
    (pass_dir / "run-plan.json").write_text(json.dumps({"trajectories": [
        {"id": tid, "case_id": "made-up-case", "seed": 0, "mode": "model"} for tid in ids]}))
    (tmp / "bearer").write_text(BEARER + "\n")
    return pass_dir


def put_call(pass_dir, tid, payload, name="call-003.json"):
    directory = pass_dir / "adapter" / tid
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(json.dumps(payload))


def put_child(pass_dir, tid, payload, index=3):
    directory = pass_dir / "trajectories" / tid
    directory.mkdir(parents=True, exist_ok=True)
    text = payload if isinstance(payload, str) else json.dumps(payload)
    (directory / ("child-%d-result.json" % index)).write_text(text)


def args_for(pass_dir, tmp, pass_name, port, deadline=NOW + 1000):
    return types.SimpleNamespace(pass_name=pass_name, pass_dir=str(pass_dir),
                                 fork_src="/fake", proxy_port=port,
                                 bearer_file=str(tmp / "bearer"), deadline_epoch=deadline)


def run(pass_dir, tmp, pass_name, port, renderer=None, deadline=NOW + 1000):
    renderer = renderer or FakeRenderer()
    summary = own.run_pass(args_for(pass_dir, tmp, pass_name, port, deadline), renderer=renderer,
                           clock=lambda: NOW, log=lambda line: None)
    return summary


def record_of(pass_dir, tid="made-up-s0"):
    return json.loads((pass_dir / "own-step" / (tid + ".json")).read_text())


def view_pass(tmp, pass_name="pass-a"):
    pass_dir = make_pass(tmp)
    mode = "view" if pass_name in ("pass-a", "finals-a") else "engine"
    put_call(pass_dir, "made-up-s0", fixture("call-final-%s.json" % mode))
    put_child(pass_dir, "made-up-s0", fixture("child-result-%s.json" % mode))
    return pass_dir


EXPECTED_SYSTEM = "Summarize the two made-up rows; keep {x} literally."


def expected_body(df_text):
    # The canonical rule written out: sorted keys, "," and ":", UTF-8.
    messages = ('[{"content":"%s","role":"system"},{"content":%s,"role":"user"}]'
                % (EXPECTED_SYSTEM, json.dumps("TABLE " + df_text, ensure_ascii=False)))
    return ('{"chat_template_kwargs":{"enable_thinking":false},"max_tokens":1024,'
            '"messages":%s,"model":"cp5105-qwen3-8b","seed":0,"temperature":0.7}'
            % messages).encode("utf-8")


def df_of(child):
    outputs = child["data"]["result"]["outputs"]["round_3"]
    key = [k for k in outputs if "_s3_v1_" in k][0]
    return json.loads(outputs[key][0])["table"]["df"]


@pytest.mark.parametrize("pass_name", ["pass-a", "finals-a", "pass-b", "finals-b"])
def test_sends_the_canonical_body_once_per_trajectory(tmp_path, proxy, pass_name):
    pass_dir = view_pass(tmp_path, pass_name)
    summary = run(pass_dir, tmp_path, pass_name, proxy.port)
    assert {k: summary[k] for k in ("sent", "no_text_node", "not_sent", "failed")} == {
        "sent": 1, "no_text_node": 0, "not_sent": 0, "failed": 0}
    (sent,) = proxy.requests
    assert sent["path"] == "/r/%s/made-up-s0/own/v1/chat/completions" % pass_name
    assert sent["headers"]["Authorization"] == "Bearer " + BEARER
    assert sent["headers"]["Content-Type"] == "application/json"
    mode = "view" if pass_name in ("pass-a", "finals-a") else "engine"
    df_text = df_of(fixture("child-result-%s.json" % mode))
    assert sent["body"] == expected_body(df_text)
    record = record_of(pass_dir)
    assert record["status"] == "sent" and record["reason"] is None
    assert record["pass"] == pass_name and record["step_index"] == 3
    assert record["http_status"] == 200
    assert record["body_sha256"] == hashlib.sha256(sent["body"]).hexdigest()
    assert record["body_bytes"] == len(sent["body"])
    assert record["source"]["df_sha256"] == hashlib.sha256(df_text.encode()).hexdigest()
    assert record["source"]["df_chars"] == len(df_text)
    assert record["source"]["view_rows"] == 2
    prefix = "leaf_" if mode == "view" else "export_"
    assert record["source"]["output_key"] == prefix + "retrieval_round_3_s3_v1_2222"
    assert record["source"]["child_result"] == "trajectories/made-up-s0/child-3-result.json"
    assert record["instruction_sha256"] == hashlib.sha256(EXPECTED_SYSTEM.encode()).hexdigest()
    assert record["request_fields"] == {"model": "cp5105-qwen3-8b", "temperature": 0.7,
                                        "seed": 0, "max_tokens": 1024,
                                        "chat_template_kwargs": {"enable_thinking": False}}
    assert record["reply_text"] == "reply for %d bytes" % len(sent["body"])
    assert record["finish_reason"] == "length" and record["usage"] == {"prompt_tokens": 5}
    assert record["user_content_chars"] == len("TABLE " + df_text)
    assert record["url_path"] == sent["path"]
    assert record["sent_epoch_ms"] == int(NOW * 1000)
    assert set(record) == {
        "version", "trajectory_id", "pass", "status", "reason", "step_index", "source",
        "instruction_sha256", "system_content_sha256", "user_content_sha256",
        "user_content_chars", "request_fields", "body_bytes", "body_sha256", "url_path",
        "sent_epoch_ms", "answered_epoch_ms", "duration_ms", "http_status",
        "response_sha256", "reply_text", "reply_text_sha256", "finish_reason", "usage",
        "error", "renderer"}
    run_json = json.loads((pass_dir / "own-step" / "run.json").read_text())
    assert set(run_json) == {"started_epoch_ms", "ended_epoch_ms", "sent", "no_text_node",
                             "not_sent", "failed", "deadline_epoch"}
    for path in (pass_dir / "own-step").iterdir():
        assert oct(path.stat().st_mode & 0o777) == "0o600"
        assert BEARER not in path.read_text()


def test_body_bytes_for_a_fixed_conversation():
    conversation = [{"role": "system", "content": "Ä {x}"}, {"role": "user", "content": "| a |"}]
    fields = FakeRenderer.normalize({"seed": 1, "temperature": 1.0, "max_tokens": 1024,
                                     "model": "m", "chat_template_kwargs": {"enable_thinking": False}})
    body = own.canonical_json_bytes(dict(fields, messages=conversation))
    assert body == ('{"chat_template_kwargs":{"enable_thinking":false},"max_tokens":1024,'
                    '"messages":[{"content":"Ä {x}","role":"system"},'
                    '{"content":"| a |","role":"user"}],"model":"m","seed":1,'
                    '"temperature":1}').encode("utf-8")
    with pytest.raises(ValueError):
        own.canonical_json_bytes({"x": float("nan")})


@pytest.mark.parametrize("seconds_left, status, reason", [
    (189, "not_sent", "deadline"), (190, "sent", None), (191, "sent", None)])
def test_a_send_starts_only_if_now_plus_190_fits(tmp_path, proxy, seconds_left, status, reason):
    pass_dir = view_pass(tmp_path)
    summary = run(pass_dir, tmp_path, "pass-a", proxy.port, deadline=NOW + seconds_left)
    record = record_of(pass_dir)
    assert (record["status"], record["reason"]) == (status, reason)
    assert len(proxy.requests) == (1 if status == "sent" else 0)
    assert summary["not_sent"] == (1 if status == "not_sent" else 0)
    if status == "not_sent":
        assert record["body_sha256"] is not None and record["sent_epoch_ms"] is None


@pytest.mark.parametrize("pass_name, child, reason", [
    ("pass-a", "child-result-engine.json", "view_key_missing"),
    ("finals-a", "child-result-engine.json", "view_key_missing"),
    ("pass-b", "child-result-view.json", "view_key_missing"),
    ("finals-b", "child-result-view.json", "view_key_missing"),
])
def test_the_key_prefix_follows_the_pass_name(tmp_path, proxy, pass_name, child, reason):
    pass_dir = make_pass(tmp_path)
    mode = "view" if pass_name in ("pass-a", "finals-a") else "engine"
    put_call(pass_dir, "made-up-s0", fixture("call-final-%s.json" % mode))
    put_child(pass_dir, "made-up-s0", fixture(child))
    summary = run(pass_dir, tmp_path, pass_name, proxy.port)
    assert record_of(pass_dir)["reason"] == reason
    assert summary["not_sent"] == 1 and proxy.requests == []


def child_with(outputs):
    return {"ok": True, "data": {"job_id": "req-x", "result": {"outputs": outputs}}}


VIEW_KEY = "leaf_retrieval_round_3_s3_v1_2222"
GOOD_ITEM = fixture("child-result-view.json")["data"]["result"]["outputs"]["round_3"][VIEW_KEY]


@pytest.mark.parametrize("children, reason", [
    ([], "child_result_missing"),
    (["not json at all"], "child_result_missing"),
    ([{"ok": True, "data": {"job_id": "req-x", "result": None}}], "view_key_missing"),
    ([{"detail": "job not finished yet"}], "view_key_missing"),
    ([child_with({"round_3": {"leaf_retrieval_round_3_s3_r1_1": GOOD_ITEM}})],
     "view_key_missing"),
    ([child_with({"round_3": {"leaf_retrieval_round_3_xs3_v1_1": GOOD_ITEM}})],
     "view_key_missing"),
    ([child_with({"round_3": {VIEW_KEY: GOOD_ITEM, "leaf_retrieval_round_3_s3_v1_9": GOOD_ITEM}})],
     "view_key_ambiguous"),
    ([child_with({"round_2": {VIEW_KEY: GOOD_ITEM}}), child_with({"round_3": {VIEW_KEY: GOOD_ITEM}})],
     "view_key_ambiguous"),
    ([child_with({"round_3": {VIEW_KEY: GOOD_ITEM * 2}})], "view_items_not_one"),
    ([child_with({"round_3": {VIEW_KEY: []}})], "view_items_not_one"),
    ([child_with({"round_3": {VIEW_KEY: [{"table": {"df": "{}"}}]}})], "view_items_not_one"),
    ([child_with({"round_3": {VIEW_KEY: ["not json"]}})], "view_table_unreadable"),
    ([child_with({"round_3": {VIEW_KEY: [json.dumps({"table": {"df": 5}})]}})],
     "view_table_unreadable"),
    ([child_with({"round_3": {VIEW_KEY: [json.dumps({"table": {}})]}})],
     "view_table_unreadable"),
    ([child_with({"round_3": {VIEW_KEY: [json.dumps({"table": {"df": "[broken"}})]}})],
     "view_table_unreadable"),
])
def test_every_view_reason_on_hand_made_child_results(tmp_path, proxy, children, reason):
    pass_dir = make_pass(tmp_path)
    put_call(pass_dir, "made-up-s0", fixture("call-final-view.json"))
    for index, child in enumerate(children, start=1):
        put_child(pass_dir, "made-up-s0", child, index=index)
    summary = run(pass_dir, tmp_path, "pass-a", proxy.port)
    record = record_of(pass_dir)
    assert (record["status"], record["reason"]) == ("not_sent", reason)
    assert summary["not_sent"] == 1 and summary["no_text_node"] == 0
    assert proxy.requests == []


def test_no_text_node_is_counted_apart(tmp_path, proxy):
    ids = ("scripted", "f2-single-aapl-s0", "made-up-s0", "never-started")
    pass_dir = make_pass(tmp_path, ids)
    call = fixture("call-final-view.json")
    plain = json.loads(json.dumps(call))
    del plain["step"]["text_node"]
    put_call(pass_dir, "scripted", plain)
    put_call(pass_dir, "f2-single-aapl-s0", dict(call, step=None))
    put_call(pass_dir, "made-up-s0", plain, name="call-002.json")
    put_call(pass_dir, "made-up-s0", call)
    put_call(pass_dir, "made-up-s0", plain, name="call-004.json")
    put_child(pass_dir, "made-up-s0", fixture("child-result-view.json"))
    summary = run(pass_dir, tmp_path, "pass-a", proxy.port)
    assert {k: summary[k] for k in ("sent", "no_text_node", "not_sent", "failed")} == {
        "sent": 1, "no_text_node": 3, "not_sent": 0, "failed": 0}
    for tid in ("scripted", "f2-single-aapl-s0", "never-started"):
        assert record_of(pass_dir, tid)["reason"] == "no_text_node"
    assert record_of(pass_dir)["status"] == "sent"


def test_text_node_not_executed(tmp_path, proxy):
    pass_dir = make_pass(tmp_path)
    call = fixture("call-final-view.json")
    call["step"]["text_node"].update(status="not_executed", reason="TEXT_NODE_BUDGET",
                                     emitted_op_ids=[])
    put_call(pass_dir, "made-up-s0", call)
    put_child(pass_dir, "made-up-s0", fixture("child-result-view.json"))
    summary = run(pass_dir, tmp_path, "pass-a", proxy.port)
    assert record_of(pass_dir)["reason"] == "text_node_not_executed"
    assert summary["not_sent"] == 1 and proxy.requests == []


@pytest.mark.parametrize("renderer", [
    FakeRenderer(fail=ImportError("Missing optional dependency 'tabulate'.")),
    FakeRenderer(conversations=2),
])
def test_render_failed(tmp_path, proxy, renderer):
    pass_dir = view_pass(tmp_path)
    summary = run(pass_dir, tmp_path, "pass-a", proxy.port, renderer=renderer)
    record = record_of(pass_dir)
    assert (record["status"], record["reason"]) == ("failed", "render_failed")
    assert record["error"]
    assert summary["failed"] == 1 and proxy.requests == []


@pytest.mark.parametrize("request_fields", [
    {"model": "m", "temperature": 0.7, "seed": 0, "max_tokens": 1024},
    {"model": "m", "temperature": 0.7, "seed": 0, "max_tokens": 1024,
     "chat_template_kwargs": {}, "response_format": {"type": "json_object"}},
    None,
])
def test_request_fields_unexpected(tmp_path, proxy, request_fields):
    pass_dir = make_pass(tmp_path)
    call = fixture("call-final-view.json")
    call["step"]["text_node"]["request"] = request_fields
    put_call(pass_dir, "made-up-s0", call)
    put_child(pass_dir, "made-up-s0", fixture("child-result-view.json"))
    summary = run(pass_dir, tmp_path, "pass-a", proxy.port)
    record = record_of(pass_dir)
    assert (record["status"], record["reason"]) == ("failed", "request_fields_unexpected")
    assert summary["failed"] == 1 and proxy.requests == []


def test_integral_float_fields_are_normalized_as_the_fork_does(tmp_path, proxy):
    pass_dir = make_pass(tmp_path)
    call = fixture("call-final-view.json")
    call["step"]["text_node"]["request"]["temperature"] = 1.0
    put_call(pass_dir, "made-up-s0", call)
    put_child(pass_dir, "made-up-s0", fixture("child-result-view.json"))
    run(pass_dir, tmp_path, "pass-a", proxy.port)
    (sent,) = proxy.requests
    assert b'"temperature":1}' in sent["body"]


def test_no_answer_is_failed_http_error(tmp_path):
    pass_dir = view_pass(tmp_path)
    import socket
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    summary = run(pass_dir, tmp_path, "pass-a", port)
    record = record_of(pass_dir)
    assert (record["status"], record["reason"]) == ("failed", "http_error")
    assert "ConnectionRefusedError" in record["error"]
    assert summary["failed"] == 1


def test_any_http_answer_is_sent(tmp_path):
    refusing = StubProxy(status=401)
    try:
        pass_dir = view_pass(tmp_path)
        summary = run(pass_dir, tmp_path, "pass-a", refusing.port)
        record = record_of(pass_dir)
        assert (record["status"], record["http_status"]) == ("sent", 401)
        assert summary["sent"] == 1
    finally:
        refusing.close()


def test_count_df_rows_reads_pandas_layouts():
    assert own.count_df_rows('{"a":{"0":1,"1":2},"b":{"0":null,"1":3}}') == 2
    assert own.count_df_rows("{}") == 0
    assert own.count_df_rows('[{"a":1}]') == 1


def test_script_is_standard_library_only_at_import_time():
    tree = ast.parse(SCRIPT.read_text("utf-8"))
    names = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module.split(".")[0])
    assert names <= set(sys.stdlib_module_names), names


def test_bad_arguments_exit_2(tmp_path):
    def call(*extra):
        return subprocess.run([sys.executable, "-I", str(SCRIPT), "--fork-src", "/fake", *extra],
                              capture_output=True, text=True, timeout=60).returncode
    assert call() == 2
    assert call("--pass-name", "pass-c", "--pass-dir", str(tmp_path), "--proxy-port", "1",
                "--bearer-file", str(tmp_path / "b"), "--deadline-epoch", "1") == 2
    assert call("--pass-name", "pass-a", "--pass-dir", str(tmp_path), "--proxy-port", "1",
                "--bearer-file", str(tmp_path / "b"), "--deadline-epoch", "1") == 2
    assert call("--preflight", "--out", str(tmp_path / "p.json")) == 2


def test_cli_run_writes_records_and_exits_0(tmp_path):
    pass_dir = make_pass(tmp_path, ("scripted",))
    done = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "--pass-name", "finals-a", "--pass-dir",
         str(pass_dir), "--fork-src", str(tmp_path / "no-fork"), "--proxy-port", "1",
         "--bearer-file", str(tmp_path / "bearer"), "--deadline-epoch", "1"],
        capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    run_json = json.loads((pass_dir / "own-step" / "run.json").read_text())
    assert run_json["no_text_node"] == 1 and run_json["sent"] == 0
    assert "own-step pass=finals-a sent=0 no_text_node=1 not_sent=0 failed=0" in done.stdout


def test_preflight_without_the_fork_names_every_failure(tmp_path):
    out = tmp_path / "text-preflight.json"
    done = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "--preflight", "--out", str(out),
         "--fork-src", str(tmp_path / "no-fork"), "--expected-tree", "/a",
         "--observed-tree", "/a", "--fallback", "0", "--trusted-origins-count", "1"],
        capture_output=True, text=True, timeout=120)
    payload = json.loads(out.read_text())
    assert set(payload) == {"version", "ok", "errors", "versions", "render", "files",
                            "expected_tree", "observed_tree", "tree_match", "fallback",
                            "trusted_origins_count"}
    assert payload["version"] == "chain8-preflight/v1"
    assert payload["tree_match"] is True and payload["fallback"] is False
    assert payload["trusted_origins_count"] == 1
    assert set(payload["files"]) == set(own.FORK_FILES)
    assert done.returncode == (0 if payload["ok"] else 1)
    if payload["versions"]["tabulate"] is None or payload["versions"]["pandas"] is None:
        assert payload["render"] == {"user_content_sha256": None, "user_content_chars": None}
    assert not payload["ok"]


def test_preflight_tree_match_needs_equal_non_empty_paths(tmp_path):
    for expected, observed, match in (("/a", "/b", False), ("", "", False), ("/a", "/a", True)):
        args = types.SimpleNamespace(fork_src=str(tmp_path), out=str(tmp_path / "p.json"),
                                     expected_tree=expected, observed_tree=observed,
                                     fallback="1", trusted_origins_count=0)
        own.preflight(args)
        payload = json.loads((tmp_path / "p.json").read_text())
        assert payload["tree_match"] is match and payload["fallback"] is True
