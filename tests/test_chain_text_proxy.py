"""Tests for deploy/soc/stack/chain-text-proxy.py (release chain8, B.5).

The proxy runs as its own process ("python -I", as on the node) in front of a
stub model server on 127.0.0.1 that records what reaches it. The tokens are
dummy words.
"""

from __future__ import annotations

import ast
import hashlib
import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PROXY = REPO / "deploy" / "soc" / "stack" / "chain-text-proxy.py"
BEARER = "TESTKEY-not-a-secret-chain8-proxy-bearer"
UPSTREAM_KEY = "TESTKEY-not-a-secret-chain8-upstream"
PASSES = ("pass-a", "finals-a", "pass-b", "finals-b")
RECORD_KEYS = {
    "version", "seq", "pass", "trajectory_id", "route", "path", "client",
    "request_header_names", "auth", "refusal", "received_at", "received_epoch_ms",
    "body_bytes", "body_sha256", "body_canonical", "body_seed", "body_max_tokens",
    "body_has_response_format", "messages_sha256", "messages_seen_before", "body_seen_before",
    "request_file", "forwarded", "forwarded_epoch_ms", "upstream_status", "upstream_error",
    "upstream_ms", "relayed", "not_relayed_reason", "response_bytes", "response_sha256", "response_file", "reply_text_sha256",
    "reply_text_chars", "finish_reason", "usage", "answered_status", "answered_epoch_ms",
    "duration_ms",
}


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class StubModel:
    """Stand-in model server: replies with the body's sha256, records headers."""

    def __init__(self, status: int = 200, content_type: str = "application/json",
                 body: bytes | None = None):
        self.requests: list[dict] = []
        self.status = status
        self.content_type = content_type
        # A fixed answer body; None means the chat answer or the plain text.
        self.body = body
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                return

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                stub.requests.append({"path": self.path, "headers": dict(self.headers.items()),
                                      "body": body})
                if stub.body is not None:
                    data = stub.body
                elif stub.content_type == "application/json":
                    text = "STUB REPLY %s" % sha(body)
                    data = json.dumps({
                        "id": "stub", "object": "chat.completion",
                        "choices": [{"index": 0, "finish_reason": "stop",
                                     "message": {"role": "assistant", "content": text}}],
                        "usage": {"prompt_tokens": 7, "completion_tokens": 3,
                                  "total_tokens": 10}}).encode("utf-8")
                else:
                    data = b"plain upstream text"
                self.send_response(stub.status)
                self.send_header("Content-Type", stub.content_type)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class ProxyProcess:
    def __init__(self, tmp: Path, upstream_port: int, *, listen_port: int = 0,
                 max_body: int = 4194304, timeout: float | None = None):
        self.tmp = tmp
        self.record_dir = tmp / "records"
        self.ready = tmp / "proxy.ready"
        (tmp / "bearer").write_text(BEARER + "\n", "utf-8")
        (tmp / "upstream.key").write_text(UPSTREAM_KEY + "\n", "utf-8")
        self.log_path = tmp / "proxy.log"
        command = [sys.executable, "-I", str(PROXY), "--listen-port", str(listen_port),
                   "--upstream-port", str(upstream_port),
                   "--upstream-key-file", str(tmp / "upstream.key"),
                   "--bearer-file", str(tmp / "bearer"), "--record-dir", str(self.record_dir),
                   "--ready-file", str(self.ready), "--max-body-bytes", str(max_body)]
        if timeout is not None:
            command += ["--upstream-timeout", str(timeout)]
        self.log = open(self.log_path, "w")
        self.process = subprocess.Popen(command, stdout=self.log, stderr=subprocess.STDOUT,
                                        env={"PATH": os.environ.get("PATH", ""),
                                             "PYTHONDONTWRITEBYTECODE": "1"})
        self.port = None

    def wait_ready(self) -> int:
        for _ in range(200):
            if self.ready.exists() and self.ready.read_text().endswith("\n"):
                self.port = int(self.ready.read_text())
                return self.port
            if self.process.poll() is not None:
                raise AssertionError("proxy exited: " + self.log_path.read_text())
            time.sleep(0.05)
        raise AssertionError("proxy not ready")

    def stop(self):
        if self.process.poll() is None:
            self.process.terminate()
            self.process.wait(timeout=10)
        self.log.close()

    def records(self) -> list[dict]:
        return [json.loads(p.read_text("utf-8"))
                for p in sorted(self.record_dir.glob("req-*.json"))]


@pytest.fixture
def stub():
    server = StubModel()
    yield server
    server.close()


@pytest.fixture
def proxy(tmp_path, stub):
    process = ProxyProcess(tmp_path, stub.port)
    process.wait_ready()
    yield process
    process.stop()


def post(port, path, body: bytes, bearer: str | None = BEARER, method="POST"):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    headers = {"Content-Type": "application/json"}
    if bearer is not None:
        headers["Authorization"] = "Bearer " + bearer
    connection.request(method, path, body=body if method == "POST" else None, headers=headers)
    response = connection.getresponse()
    data = response.read()
    result = (response.status, dict(response.getheaders()), data, response.version)
    connection.close()
    return result


def chat_body(seed=0, content="hello {x}", **extra) -> bytes:
    body = {"model": "cp5105-qwen3-8b", "temperature": 0.7, "seed": seed, "max_tokens": 1024,
            "chat_template_kwargs": {"enable_thinking": False},
            "messages": [{"role": "system", "content": "sys"},
                         {"role": "user", "content": content}]}
    body.update(extra)
    return canonical(body)


def url(pass_name="pass-b", trajectory="f1-news-lite-s0", route="engine"):
    return "/r/%s/%s/%s/v1/chat/completions" % (pass_name, trajectory, route)


def test_upstream_timeout_constant_is_170_and_below_the_fork_timeout():
    tree = ast.parse(PROXY.read_text("utf-8"))
    values = [node.value.value for node in tree.body if isinstance(node, ast.Assign)
              and any(getattr(t, "id", None) == "UPSTREAM_TIMEOUT_DEFAULT" for t in node.targets)]
    assert values == [170]
    assert values[0] < 180.0


def test_imports_are_standard_library_only():
    tree = ast.parse(PROXY.read_text("utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module.split(".")[0])
    assert names <= set(sys.stdlib_module_names), names - set(sys.stdlib_module_names)


def test_forwards_each_pass_and_records_the_request(proxy, stub):
    for index, pass_name in enumerate(PASSES):
        route = "engine" if pass_name.endswith("-b") else "own"
        body = chat_body(seed=index)
        status, headers, data, version = post(proxy.port, url(pass_name, "final-f1-news-lite",
                                                              route), body)
        assert status == 200
        assert version == 10 and headers["Connection"] == "close"
        assert json.loads(data)["choices"][0]["message"]["content"] == "STUB REPLY " + sha(body)
    records = proxy.records()
    assert [r["seq"] for r in records] == [1, 2, 3, 4]
    assert [r["pass"] for r in records] == list(PASSES)
    assert len(stub.requests) == 4
    for record, sent in zip(records, stub.requests):
        assert record["version"] == "chain8-text-proxy/v1"
        assert record["auth"] == "ok" and record["refusal"] is None
        assert record["trajectory_id"] == "final-f1-news-lite"
        assert record["forwarded"] is True and record["upstream_status"] == 200
        assert record["answered_status"] == 200
        assert record["body_canonical"] is True
        assert record["body_seed"] == json.loads(sent["body"])["seed"]
        assert record["body_max_tokens"] == 1024
        assert record["body_has_response_format"] is False
        request_bytes = (proxy.record_dir / record["request_file"]).read_bytes()
        assert request_bytes == sent["body"]
        assert record["body_sha256"] == sha(request_bytes)
        assert record["body_bytes"] == len(request_bytes)
        assert record["messages_sha256"] == sha(canonical(json.loads(request_bytes)["messages"]))
        response_bytes = (proxy.record_dir / record["response_file"]).read_bytes()
        assert record["response_sha256"] == sha(response_bytes)
        reply = json.loads(response_bytes)["choices"][0]["message"]["content"]
        assert record["reply_text_sha256"] == sha(reply.encode("utf-8"))
        assert record["reply_text_chars"] == len(reply)
        assert record["finish_reason"] == "stop"
        assert record["usage"] == {"prompt_tokens": 7, "completion_tokens": 3,
                                   "total_tokens": 10}
        assert "Authorization" in record["request_header_names"]
        for name in ("received_at", "received_epoch_ms", "forwarded_epoch_ms", "upstream_ms",
                     "answered_epoch_ms", "duration_ms", "client"):
            assert record[name] is not None
    for path in proxy.record_dir.iterdir():
        assert oct(path.stat().st_mode & 0o777) == "0o600", path


def test_upstream_gets_only_the_three_headers_and_the_upstream_key(proxy, stub):
    post(proxy.port, url(), chat_body())
    (sent,) = stub.requests
    assert sent["path"] == "/v1/chat/completions"
    names = {name.lower() for name in sent["headers"]}
    # Host is required by HTTP/1.1; http.client adds no Accept-Encoding here.
    assert names == {"host", "content-type", "content-length", "authorization"}
    assert sent["headers"]["Authorization"] == "Bearer " + UPSTREAM_KEY
    assert sent["headers"]["Content-Type"] == "application/json"


def test_no_authorization_value_or_length_is_written(proxy):
    post(proxy.port, url(), chat_body())
    post(proxy.port, url(), chat_body(), bearer="TESTKEY-wrong-word")
    proxy.stop()
    texts = [p.read_bytes() for p in proxy.record_dir.iterdir()] + [proxy.log_path.read_bytes()]
    for data in texts:
        assert BEARER.encode() not in data
        assert UPSTREAM_KEY.encode() not in data
        assert b"TESTKEY-wrong-word" not in data
    for record in proxy.records():
        # Only the header name is kept; no key holds the value or its length.
        assert not [key for key in record if "authorization" in key.lower()]
        assert set(record) == RECORD_KEYS


def test_messages_and_body_seen_before_count_earlier_200_records(proxy, stub):
    first = chat_body(seed=0)
    other_seed = chat_body(seed=1)
    post(proxy.port, url("finals-a", "final-f1-news-lite", "own"), first)
    post(proxy.port, url("finals-b", "final-f1-news-lite", "engine"), first)
    post(proxy.port, url("finals-b", "final-f1-news-lite", "own"), first)
    post(proxy.port, url("pass-b", "final-f1-news-lite", "own"), other_seed)
    records = proxy.records()
    assert [r["messages_seen_before"] for r in records] == [0, 1, 2, 3]
    assert [r["body_seen_before"] for r in records] == [0, 1, 2, 0]
    assert len({r["messages_sha256"] for r in records}) == 1


def test_non_200_upstream_is_not_counted_as_seen(tmp_path):
    failing = StubModel(status=400)
    process = ProxyProcess(tmp_path, failing.port)
    try:
        process.wait_ready()
        body = chat_body()
        status, _, data, _ = post(process.port, url(), body)
        assert status == 400
        assert json.loads(data)["usage"]["total_tokens"] == 10
        failing.status = 200
        post(process.port, url(), body)
        post(process.port, url(), body)
        records = process.records()
        assert [r["upstream_status"] for r in records] == [400, 200, 200]
        assert [r["body_seen_before"] for r in records] == [0, 0, 1]
        assert [r["messages_seen_before"] for r in records] == [0, 0, 1]
    finally:
        process.stop()
        failing.close()


def assert_not_retryable(data: bytes) -> dict:
    """A non-relayed answer must be a JSON object without "usage".

    The task runner fails such an answer without a retry: it retries a body
    that is not a JSON object, and a JSON object with "usage" and a message
    content under a status of 500 or more, 408 or 429; a JSON object without
    "usage" fails before the status is looked at.
    """
    answer = json.loads(data)
    assert isinstance(answer, dict) and "usage" not in answer
    return answer


def check_wrapped(process, status, data, upstream_status, reason, upstream_body):
    assert status == 502
    error = assert_not_retryable(data)["error"]
    assert error["type"] == "proxy_upstream_answer"
    assert error["upstream_status"] == upstream_status
    (record,) = process.records()
    assert record["forwarded"] is True and record["auth"] == "ok"
    assert record["relayed"] is False and record["not_relayed_reason"] == reason
    assert record["upstream_status"] == upstream_status and record["answered_status"] == 502
    response_bytes = (process.record_dir / record["response_file"]).read_bytes()
    assert response_bytes == upstream_body
    assert record["response_bytes"] == len(upstream_body)
    assert record["response_sha256"] == sha(upstream_body)
    return error, record


def test_non_json_upstream_answer_is_not_relayed(tmp_path):
    plain = StubModel(status=500, content_type="text/plain")
    process = ProxyProcess(tmp_path, plain.port)
    try:
        process.wait_ready()
        status, headers, data, _ = post(process.port, url(), chat_body())
        assert headers["Content-Type"] == "application/json"
        error, record = check_wrapped(process, status, data, 500, "not_json_object",
                                      b"plain upstream text")
        assert error["message"] == "upstream body is not a JSON object"
        assert record["reply_text_sha256"] is None and record["usage"] is None
    finally:
        process.stop()
        plain.close()


@pytest.mark.parametrize("upstream_status", [500, 503, 429, 408])
def test_retryable_upstream_status_is_not_relayed(tmp_path, upstream_status):
    failing = StubModel(status=upstream_status)
    process = ProxyProcess(tmp_path, failing.port)
    try:
        process.wait_ready()
        body = chat_body()
        status, _, data, _ = post(process.port, url(), body)
        (sent,) = failing.requests
        upstream_body = (process.record_dir / "req-0001.response.bin").read_bytes()
        # The stub's answer is chat-shaped, with usage and a message content.
        upstream = json.loads(upstream_body)
        assert upstream["usage"] and upstream["choices"][0]["message"]["content"]
        error, record = check_wrapped(process, status, data, upstream_status,
                                      "retryable_status", upstream_body)
        assert error["message"] == "upstream status is one the task runner would retry"
        # The reply facts still come from the upstream body.
        assert record["usage"] == upstream["usage"] and record["finish_reason"] == "stop"
        assert record["reply_text_sha256"] == sha(("STUB REPLY " + sha(body)).encode("utf-8"))
        assert sent["body"] == body
    finally:
        process.stop()
        failing.close()


@pytest.mark.parametrize("upstream_body", [b'["a", {"usage": {}}]', b'"just a string"'])
def test_json_that_is_not_an_object_is_not_relayed(tmp_path, upstream_body):
    odd = StubModel(status=200, body=upstream_body)
    process = ProxyProcess(tmp_path, odd.port)
    try:
        process.wait_ready()
        status, _, data, _ = post(process.port, url(), chat_body())
        check_wrapped(process, status, data, 200, "not_json_object", upstream_body)
    finally:
        process.stop()
        odd.close()


def test_upstream_400_json_error_is_relayed_byte_for_byte(tmp_path):
    upstream_body = b'{"object":"error","message":"bad request","type":"BadRequestError","code":400}'
    failing = StubModel(status=400, body=upstream_body)
    process = ProxyProcess(tmp_path, failing.port)
    try:
        process.wait_ready()
        status, headers, data, _ = post(process.port, url(), chat_body())
        assert status == 400 and data == upstream_body
        assert headers["Content-Type"] == "application/json"
        (record,) = process.records()
        assert record["relayed"] is True and record["not_relayed_reason"] is None
        assert record["upstream_status"] == 400 and record["answered_status"] == 400
    finally:
        process.stop()
        failing.close()


def test_upstream_200_object_is_relayed_byte_for_byte(tmp_path):
    # Key order, spacing and escapes a re-serialisation would change.
    upstream_body = (b'{ "usage" :{"total_tokens":10,  "prompt_tokens":7},\n'
                     b'  "choices":[ {"message":{"content":"caf\\u00e9 \xc3\xa9","role":"assistant"},'
                     b'"finish_reason":"stop"}] , "id" : "z" }')
    odd = StubModel(status=200, content_type="application/json; charset=utf-8",
                    body=upstream_body)
    process = ProxyProcess(tmp_path, odd.port)
    try:
        process.wait_ready()
        status, headers, data, _ = post(process.port, url(), chat_body())
        assert status == 200 and data == upstream_body
        assert headers["Content-Type"] == "application/json; charset=utf-8"
        (record,) = process.records()
        assert record["relayed"] is True and record["not_relayed_reason"] is None
        assert record["answered_status"] == 200
        assert record["reply_text_sha256"] == sha("café é".encode("utf-8"))
    finally:
        process.stop()
        odd.close()


def raw_exchange(port, head: str, body: bytes = b"", shut_write: bool = False):
    """Send raw request bytes; returns (status, answer body)."""
    with socket.create_connection(("127.0.0.1", port), timeout=30) as sock:
        sock.sendall(head.encode("latin-1") + body)
        if shut_write:
            sock.shutdown(socket.SHUT_WR)
        chunks = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    answer = b"".join(chunks)
    top, data = answer.split(b"\r\n\r\n", 1)
    return int(top.split(b" ", 2)[1]), data


@pytest.mark.parametrize("length_header", [
    "",
    "Transfer-Encoding: chunked\r\n",
    "Content-Length: -1\r\n",
    "Content-Length: abc\r\n",
])
def test_body_without_a_plain_length_is_refused_411(proxy, stub, length_header):
    head = ("POST %s HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
            "Authorization: Bearer %s\r\n%s\r\n" % (url(), BEARER, length_header))
    status, data = raw_exchange(proxy.port, head)
    assert status == 411
    error = assert_not_retryable(data)["error"]
    assert error["type"] == "proxy_refused" and error["message"] == "length"
    (record,) = proxy.records()
    assert record["auth"] == "refused" and record["refusal"] == "length"
    assert record["forwarded"] is False and record["request_file"] is None
    assert record["relayed"] is False and record["not_relayed_reason"] is None
    assert record["answered_status"] == 411
    assert sorted(p.name for p in proxy.record_dir.iterdir()) == ["req-0001.json"]
    assert stub.requests == []


def test_every_answer_the_proxy_makes_itself_is_not_retryable(tmp_path, stub):
    """Every answer that is not a relayed upstream answer is a JSON object without "usage".

    This is what the task runner's rule needs: it retries a body that is not
    a JSON object (resp.json() raises an ordinary exception), and a chat
    answer with "usage" under a status of 500 or more, 408 or 429; a JSON
    object without "usage" fails before the status is looked at, so the task
    fails without a retry and the text request is not sent again.
    """
    (tmp_path / "refusals").mkdir()
    process = ProxyProcess(tmp_path / "refusals", stub.port, max_body=100)
    down_dir = tmp_path / "down"
    down_dir.mkdir()
    down = ProxyProcess(down_dir, free_port())
    try:
        process.wait_ready()
        down.wait_ready()
        answers = [
            post(process.port, "/r/pass-c/f1/engine/v1/chat/completions", chat_body()),
            post(process.port, url(), chat_body(), bearer="TESTKEY-wrong-word"),
            post(process.port, url(), chat_body(), method="GET"),
            post(process.port, url(), b"x" * 101),
            post(down.port, url(), chat_body()),
        ]
        head = ("POST %s HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer %s\r\n"
                "Content-Length: %s\r\n\r\n" % (url(), BEARER, "9" * 5000))
        status, data = raw_exchange(process.port, head)
        assert [a[0] for a in answers] + [status] == [404, 401, 405, 413, 502, 413]
        for answer_data in [a[2] for a in answers] + [data]:
            assert_not_retryable(answer_data)
        assert stub.requests == []
        for record in process.records() + down.records():
            assert record["relayed"] is False
            keys = list(record)
            at = keys.index("upstream_ms")
            assert keys[at + 1:at + 3] == ["relayed", "not_relayed_reason"]
    finally:
        process.stop()
        down.stop()


def test_body_shorter_than_its_length_is_refused_400(proxy, stub):
    head = ("POST %s HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
            "Authorization: Bearer %s\r\nContent-Length: 100\r\n\r\n" % (url(), BEARER))
    status, data = raw_exchange(proxy.port, head, b"0123456789", shut_write=True)
    assert status == 400
    error = assert_not_retryable(data)["error"]
    assert error["type"] == "proxy_refused" and error["message"] == "incomplete"
    (record,) = proxy.records()
    assert record["auth"] == "refused" and record["refusal"] == "incomplete"
    assert record["forwarded"] is False and record["request_file"] is None
    assert record["relayed"] is False and record["answered_status"] == 400
    assert not list(proxy.record_dir.glob("*.request.bin"))
    assert stub.requests == []


def test_body_canonical_and_missing_messages(proxy):
    loose = json.dumps({"model": "m", "messages": [{"role": "user", "content": "x"}],
                        "seed": 3}).encode("utf-8")
    post(proxy.port, url(), loose)
    post(proxy.port, url(), canonical({"model": "m", "seed": 4}))
    post(proxy.port, url(), b"not json")
    post(proxy.port, url(), chat_body(response_format={"type": "json_object"}))
    loose_record, no_messages, not_json, with_format = proxy.records()
    assert loose_record["body_canonical"] is False and loose_record["body_seed"] == 3
    assert loose_record["messages_sha256"] == sha(canonical([{"role": "user",
                                                              "content": "x"}]))
    assert no_messages["body_canonical"] is True and no_messages["messages_sha256"] is None
    assert not_json["body_canonical"] is False and not_json["messages_sha256"] is None
    assert not_json["body_seed"] is None and not_json["forwarded"] is True
    assert with_format["body_has_response_format"] is True


@pytest.mark.parametrize("path, bearer, method, status, refusal", [
    ("/r/pass-c/f1/engine/v1/chat/completions", BEARER, "POST", 404, "path"),
    ("/r/pass-b/F1/engine/v1/chat/completions", BEARER, "POST", 404, "path"),
    ("/r/pass-b/f1/proxy/v1/chat/completions", BEARER, "POST", 404, "path"),
    ("/r/pass-b/f1/engine/v1/chat/completions/x", BEARER, "POST", 404, "path"),
    ("/r/pass-b/" + "a" * 33 + "/engine/v1/chat/completions", BEARER, "POST", 404, "path"),
    ("/r/pass-b/f1/engine/v1/chat/completions", "TESTKEY-wrong-word", "POST", 401, "bearer"),
    ("/r/pass-b/f1/engine/v1/chat/completions", None, "POST", 401, "bearer"),
    ("/r/pass-b/f1/engine/v1/chat/completions", BEARER, "GET", 405, "method"),
])
def test_refusals_answer_json_and_store_no_body(proxy, stub, path, bearer, method, status,
                                                refusal):
    got, headers, data, version = post(proxy.port, path, chat_body(), bearer=bearer,
                                       method=method)
    assert got == status
    assert version == 10 and headers["Connection"] == "close"
    assert json.loads(data)["error"]["message"] == refusal
    (record,) = proxy.records()
    assert record["auth"] == "refused" and record["refusal"] == refusal
    assert record["request_file"] is None and record["forwarded"] is False
    assert record["answered_status"] == status
    assert sorted(p.name for p in proxy.record_dir.iterdir()) == ["req-0001.json"]
    assert stub.requests == []


def test_body_over_the_limit_is_refused_413(tmp_path, stub):
    process = ProxyProcess(tmp_path, stub.port, max_body=100)
    try:
        process.wait_ready()
        status, _, data, _ = post(process.port, url(), b"x" * 101)
        assert status == 413 and json.loads(data)["error"]["message"] == "size"
        status, _, _, _ = post(process.port, url(), canonical({"model": "m"}))
        assert status == 200
        first, second = process.records()
        assert first["refusal"] == "size" and first["request_file"] is None
        assert second["auth"] == "ok"
        assert stub.requests and len(stub.requests) == 1
    finally:
        process.stop()


def test_raw_http10_answer_has_connection_close(proxy):
    body = chat_body()
    request = ("POST %s HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
               "Authorization: Bearer %s\r\nContent-Length: %d\r\n\r\n"
               % (url(), BEARER, len(body))).encode("utf-8") + body
    with socket.create_connection(("127.0.0.1", proxy.port), timeout=30) as sock:
        sock.sendall(request)
        chunks = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    answer = b"".join(chunks)
    head = answer.split(b"\r\n\r\n", 1)[0].decode("latin-1")
    assert head.startswith("HTTP/1.0 200")
    assert "\r\nConnection: close" in head


def test_upstream_down_gives_502_proxy_upstream(tmp_path):
    process = ProxyProcess(tmp_path, free_port())
    try:
        process.wait_ready()
        status, headers, data, _ = post(process.port, url(), chat_body())
        assert status == 502 and headers["Connection"] == "close"
        error = json.loads(data)["error"]
        assert error["type"] == "proxy_upstream"
        assert "ConnectionRefusedError" in error["message"]
        (record,) = process.records()
        assert record["forwarded"] is True and record["upstream_status"] is None
        assert record["upstream_error"].startswith("ConnectionRefusedError")
        assert record["answered_status"] == 502 and record["response_file"] is None
        assert record["messages_seen_before"] == 0
    finally:
        process.stop()


def test_upstream_timeout_gives_502(tmp_path):
    class Slow(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_POST(self):  # noqa: N802
            time.sleep(3)

    slow = ThreadingHTTPServer(("127.0.0.1", 0), Slow)
    slow.daemon_threads = True
    threading.Thread(target=slow.serve_forever, daemon=True).start()
    process = ProxyProcess(tmp_path, slow.server_address[1], timeout=0.5)
    try:
        process.wait_ready()
        status, _, data, _ = post(process.port, url(), chat_body())
        assert status == 502
        assert "timed out" in json.loads(data)["error"]["message"]
    finally:
        process.stop()
        slow.shutdown()
        slow.server_close()


def test_exits_2_when_the_ready_file_exists(tmp_path, stub):
    (tmp_path / "proxy.ready").write_text("1\n")
    process = ProxyProcess(tmp_path, stub.port)
    assert process.process.wait(timeout=20) == 2
    process.stop()
    assert (tmp_path / "proxy.ready").read_text() == "1\n"


def test_exits_2_when_the_port_is_taken(tmp_path, stub):
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen(1)
        process = ProxyProcess(tmp_path, stub.port, listen_port=taken.getsockname()[1])
        assert process.process.wait(timeout=20) == 2
        process.stop()
    assert not (tmp_path / "proxy.ready").exists()


def test_ready_file_holds_the_bound_port(proxy):
    assert proxy.ready.read_text() == "%d\n" % proxy.port
    with socket.create_connection(("127.0.0.1", proxy.port), timeout=5):
        pass
