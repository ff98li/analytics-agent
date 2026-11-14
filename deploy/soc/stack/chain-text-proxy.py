#!/usr/bin/env python3
"""Recording proxy for the text requests of release chain8.

Listens on 127.0.0.1 and accepts only

    POST /r/<pass>/<trajectory>/<route>/v1/chat/completions

with the bearer from --bearer-file and a Content-Length (no Transfer-Encoding).
It forwards the body bytes unchanged to the model server on
127.0.0.1:<upstream-port>/v1/chat/completions, and only when it read exactly
the declared number of bytes. It relays the upstream answer unchanged only
when the upstream body is a JSON object and the upstream status is not one the
task runner retries (500 or more, 408, 429); any other upstream answer becomes
a 502 JSON error without "usage", which the task runner does not retry, so a
text request is never sent twice. Every request gets a record in
--record-dir: req-NNNN.json, plus the raw request and response bodies of an
authorized request. The Authorization header value and its length are never
written.

Every answer is JSON, HTTP/1.0, with "Connection: close": the fork keeps one
pooled HTTP client per origin, and a pooled connection that the proxy closed
would turn into a retryable error and a second request.

Standard library only. Run with "python -I".
"""

import argparse
import datetime
import hashlib
import hmac
import http.client
import json
import os
import re
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# -I ignores PYTHONDONTWRITEBYTECODE; this keeps .pyc files out of every tree.
sys.dont_write_bytecode = True

RECORD_VERSION = "chain8-text-proxy/v1"
# Below the 180 s the fork waits for an answer, so the fork never times out.
UPSTREAM_TIMEOUT_DEFAULT = 170
MAX_BODY_BYTES_DEFAULT = 4194304
PATH_RE = re.compile(
    r"^/r/(pass-a|finals-a|pass-b|finals-b)/([a-z0-9][a-z0-9_-]{0,31})/(engine|own)"
    r"/v1/chat/completions$"
)
UPSTREAM_PATH = "/v1/chat/completions"
LENGTH_RE = re.compile(r"[0-9]+\Z")


def canonical_json_bytes(value):
    """The fork's canonical_json_bytes rule, copied (not imported)."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


def now_iso():
    return datetime.datetime.now().astimezone().isoformat(timespec="milliseconds")


def epoch_ms():
    return int(time.time() * 1000)


def read_secret(path):
    with open(path, "r", encoding="utf-8") as handle:
        value = handle.read().strip()
    if not value:
        raise ValueError("empty secret file")
    return value


def write_private(path, data):
    """Write bytes to a new 0600 file through a temporary name."""
    temporary = path + ".tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
    finally:
        os.close(fd)
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def body_facts(body):
    """Facts about a request body; none of them depends on headers."""
    facts = {"body_bytes": len(body), "body_sha256": sha256_hex(body), "body_canonical": False,
             "body_seed": None, "body_max_tokens": None, "body_has_response_format": False,
             "messages_sha256": None}
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return facts, None
    try:
        facts["body_canonical"] = canonical_json_bytes(parsed) == body
    except (TypeError, ValueError):
        facts["body_canonical"] = False
    if isinstance(parsed, dict):
        facts["body_seed"] = parsed.get("seed")
        facts["body_max_tokens"] = parsed.get("max_tokens")
        facts["body_has_response_format"] = "response_format" in parsed
        if "messages" in parsed:
            try:
                facts["messages_sha256"] = sha256_hex(canonical_json_bytes(parsed["messages"]))
            except (TypeError, ValueError):
                facts["messages_sha256"] = None
    return facts, parsed


def reply_facts(data):
    """Reply text hash, its length, finish reason and usage of a chat answer."""
    facts = {"reply_text_sha256": None, "reply_text_chars": None, "finish_reason": None,
             "usage": None}
    try:
        parsed = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return facts
    if not isinstance(parsed, dict):
        return facts
    usage = parsed.get("usage")
    facts["usage"] = usage if isinstance(usage, dict) else None
    choices = parsed.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        choice = choices[0]
        finish = choice.get("finish_reason")
        facts["finish_reason"] = finish if isinstance(finish, str) else None
        message = choice.get("message")
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            text = message["content"]
            facts["reply_text_sha256"] = sha256_hex(text.encode("utf-8"))
            facts["reply_text_chars"] = len(text)
    return facts


class Proxy:
    """Shared state: settings, the record counter and the seen-before counts."""

    def __init__(self, args, bearer, upstream_key):
        self.record_dir = args.record_dir
        self.upstream_port = args.upstream_port
        self.upstream_timeout = args.upstream_timeout
        self.max_body_bytes = args.max_body_bytes
        self.expected_auth = ("Bearer " + bearer).encode("utf-8")
        self.upstream_auth = "Bearer " + upstream_key
        self.lock = threading.Lock()
        self.seq = 0
        # Hashes of finished records answered 200 upstream, as (seq, hash).
        self.done_messages = []
        self.done_bodies = []

    def next_seq(self):
        with self.lock:
            self.seq += 1
            return self.seq

    def seen_before(self, seq, messages_sha256, body_sha256, upstream_status):
        """Count earlier 200 records with the same hashes; then add this one."""
        with self.lock:
            messages_seen = 0
            if messages_sha256 is not None:
                messages_seen = sum(1 for s, h in self.done_messages
                                    if s < seq and h == messages_sha256)
            bodies_seen = sum(1 for s, h in self.done_bodies if s < seq and h == body_sha256)
            if upstream_status == 200:
                if messages_sha256 is not None:
                    self.done_messages.append((seq, messages_sha256))
                self.done_bodies.append((seq, body_sha256))
            return messages_seen, bodies_seen

    def forward(self, body):
        """POST the body upstream; returns (status, content_type, data, error, ms)."""
        started = time.monotonic()
        connection = http.client.HTTPConnection("127.0.0.1", self.upstream_port,
                                                timeout=self.upstream_timeout)
        try:
            # Host stays (HTTP/1.1 needs it); no Accept-Encoding is added.
            connection.putrequest("POST", UPSTREAM_PATH, skip_accept_encoding=True)
            connection.putheader("Content-Type", "application/json")
            connection.putheader("Content-Length", str(len(body)))
            connection.putheader("Authorization", self.upstream_auth)
            connection.endheaders(body)
            response = connection.getresponse()
            data = response.read()
            content_type = response.getheader("Content-Type") or "application/json"
            status = response.status
            error = None
        except (OSError, http.client.HTTPException) as exc:
            status, content_type, data = None, None, None
            error = "%s: %s" % (type(exc).__name__, exc)
        finally:
            connection.close()
        return status, content_type, data, error, int((time.monotonic() - started) * 1000)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = "chain-text-proxy"
    sys_version = ""

    def log_message(self, fmt, *args):
        return

    def _answer(self, status, content_type, data):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass
        self.close_connection = True

    @staticmethod
    def _json(payload):
        return "application/json", json.dumps(payload).encode("utf-8")

    def _handle(self, method):
        proxy = self.server.proxy
        seq = proxy.next_seq()
        received_ms = epoch_ms()
        record = {
            "version": RECORD_VERSION, "seq": seq, "pass": None, "trajectory_id": None,
            "route": None, "path": self.path,
            "client": "%s:%s" % self.client_address[:2],
            "request_header_names": list(self.headers.keys()),
            "auth": "refused", "refusal": None,
            "received_at": now_iso(), "received_epoch_ms": received_ms,
            "body_bytes": None, "body_sha256": None, "body_canonical": None, "body_seed": None,
            "body_max_tokens": None, "body_has_response_format": None,
            "messages_sha256": None, "messages_seen_before": 0, "body_seen_before": 0,
            "request_file": None,
            "forwarded": False, "forwarded_epoch_ms": None, "upstream_status": None,
            "upstream_error": None, "upstream_ms": None,
            "relayed": False, "not_relayed_reason": None,
            "response_bytes": None, "response_sha256": None, "response_file": None,
            "reply_text_sha256": None, "reply_text_chars": None, "finish_reason": None,
            "usage": None, "answered_status": None, "answered_epoch_ms": None,
            "duration_ms": None,
        }
        name = "req-%04d" % seq
        try:
            status, content_type, data = self._serve(method, proxy, record, name)
        except Exception as exc:  # an internal fault still gets a JSON answer
            status = 500
            content_type, data = self._json({"error": {"type": "proxy_internal",
                                                       "message": type(exc).__name__}})
            record["upstream_error"] = record["upstream_error"] or (
                "proxy_internal %s: %s" % (type(exc).__name__, exc))
        record["answered_status"] = status
        record["answered_epoch_ms"] = epoch_ms()
        record["duration_ms"] = record["answered_epoch_ms"] - received_ms
        # The record is complete before the answer leaves, so a client that has
        # its answer always finds the record.
        path = os.path.join(proxy.record_dir, name + ".json")
        try:
            write_private(path, (json.dumps(record, indent=1) + "\n").encode("utf-8"))
        finally:
            self._answer(status, content_type, data)
        print("%s seq=%d pass=%s trajectory=%s route=%s auth=%s refusal=%s upstream=%s answered=%s"
              % (now_iso(), seq, record["pass"], record["trajectory_id"], record["route"],
                 record["auth"], record["refusal"], record["upstream_status"], status),
              flush=True)

    def _refuse(self, record, refusal, status):
        record["refusal"] = refusal
        return (status,) + self._json({"error": {"type": "proxy_refused", "message": refusal}})

    def _serve(self, method, proxy, record, name):
        """Returns (status, content type, body) of the answer; fills the record."""
        length_text = self.headers.get("Content-Length")
        try:
            length = int(length_text) if length_text is not None else 0
        except ValueError:
            length = -1
        if length >= 0:
            record["body_bytes"] = length
        if method != "POST":
            return self._refuse(record, "method", 405)
        match = PATH_RE.match(self.path)
        if match is None:
            self._drain(length, proxy.max_body_bytes)
            return self._refuse(record, "path", 404)
        record["pass"], record["trajectory_id"], record["route"] = match.groups()
        given = self.headers.get("Authorization")
        given_bytes = given.encode("latin-1", "replace") if given is not None else b""
        if given is None or not hmac.compare_digest(given_bytes, proxy.expected_auth):
            self._drain(length, proxy.max_body_bytes)
            return self._refuse(record, "bearer", 401)
        if (self.headers.get("Transfer-Encoding") is not None or length_text is None
                or LENGTH_RE.match(length_text.strip()) is None):
            # Only a body framed by a plain Content-Length is forwarded.
            self._drain(length, proxy.max_body_bytes)
            return self._refuse(record, "length", 411)
        if length < 0 or length > proxy.max_body_bytes:
            # Read and drop the body, so the client gets the 413, not a reset.
            self._discard(length)
            return self._refuse(record, "size", 413)
        body = self._read_exact(length)
        if len(body) != length:
            # The client closed before sending the declared body: forward nothing.
            return self._refuse(record, "incomplete", 400)
        record["auth"] = "ok"
        facts, _parsed = body_facts(body)
        record.update(facts)
        record["request_file"] = name + ".request.bin"
        write_private(os.path.join(proxy.record_dir, record["request_file"]), body)

        record["forwarded"] = True
        record["forwarded_epoch_ms"] = epoch_ms()
        status, content_type, data, error, upstream_ms = proxy.forward(body)
        record["upstream_ms"] = upstream_ms
        record["upstream_status"] = status
        record["upstream_error"] = error
        messages_seen, bodies_seen = proxy.seen_before(
            record["seq"], record["messages_sha256"], record["body_sha256"], status)
        record["messages_seen_before"] = messages_seen
        record["body_seen_before"] = bodies_seen
        if status is None:
            return (502,) + self._json({"error": {"type": "proxy_upstream", "message": error}})
        record["response_bytes"] = len(data)
        record["response_sha256"] = sha256_hex(data)
        record["response_file"] = name + ".response.bin"
        write_private(os.path.join(proxy.record_dir, record["response_file"]), data)
        record.update(reply_facts(data))
        # The task runner retries a body that is not a JSON object and a chat
        # answer with a status of 500 or more, 408 or 429; such an answer is
        # not passed on, so the text request is never sent a second time.
        try:
            answer = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            answer = None
        if not isinstance(answer, dict):
            reason = "not_json_object"
            message = "upstream body is not a JSON object"
        elif status >= 500 or status in (408, 429):
            reason = "retryable_status"
            message = "upstream status is one the task runner would retry"
        else:
            record["relayed"] = True
            return status, content_type, data
        record["not_relayed_reason"] = reason
        return (502,) + self._json({"error": {"type": "proxy_upstream_answer",
                                              "message": message, "upstream_status": status}})

    def _read_exact(self, length):
        chunks, left = [], length
        while left > 0:
            chunk = self.rfile.read(min(left, 65536))
            if not chunk:
                break
            chunks.append(chunk)
            left -= len(chunk)
        return b"".join(chunks)

    def _discard(self, length, cap=64 * 1024 * 1024):
        left = min(length, cap)
        while left > 0:
            chunk = self.rfile.read(min(left, 65536))
            if not chunk:
                break
            left -= len(chunk)

    def _drain(self, length, limit):
        # Read a small refused body so the client sees the answer, not a reset.
        if 0 < length <= limit:
            self._read_exact(length)

    def do_POST(self):  # noqa: N802 - http.server naming
        self._handle("POST")

    def do_GET(self):  # noqa: N802
        self._handle("GET")

    def do_PUT(self):  # noqa: N802
        self._handle("PUT")

    def do_DELETE(self):  # noqa: N802
        self._handle("DELETE")

    def do_PATCH(self):  # noqa: N802
        self._handle("PATCH")

    def do_HEAD(self):  # noqa: N802
        self._handle("HEAD")


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False


def build_parser():
    parser = argparse.ArgumentParser(description="recording proxy for chain8 text requests")
    parser.add_argument("--listen-port", type=int, required=True)
    parser.add_argument("--upstream-port", type=int, required=True)
    parser.add_argument("--upstream-key-file", required=True)
    parser.add_argument("--bearer-file", required=True)
    parser.add_argument("--record-dir", required=True)
    parser.add_argument("--ready-file", required=True)
    parser.add_argument("--upstream-timeout", type=float, default=UPSTREAM_TIMEOUT_DEFAULT)
    parser.add_argument("--max-body-bytes", type=int, default=MAX_BODY_BYTES_DEFAULT)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if os.path.lexists(args.ready_file):
        print("ready file already exists: %s" % args.ready_file, file=sys.stderr, flush=True)
        return 2
    try:
        bearer = read_secret(args.bearer_file)
        upstream_key = read_secret(args.upstream_key_file)
    except (OSError, ValueError) as exc:
        print("cannot read a secret file: %s" % type(exc).__name__, file=sys.stderr, flush=True)
        return 2
    os.makedirs(args.record_dir, mode=0o700, exist_ok=True)
    proxy = Proxy(args, bearer, upstream_key)
    try:
        server = Server(("127.0.0.1", args.listen_port), Handler)
    except OSError as exc:
        print("bind of 127.0.0.1:%d failed: %s" % (args.listen_port, exc), file=sys.stderr,
              flush=True)
        return 2
    server.proxy = proxy
    port = server.server_address[1]
    try:
        fd = os.open(args.ready_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as exc:
        print("cannot create the ready file: %s" % exc, file=sys.stderr, flush=True)
        server.server_close()
        return 2
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write("%d\n" % port)
    print("%s chain-text-proxy listening on 127.0.0.1:%d, upstream 127.0.0.1:%d, timeout %ss"
          % (now_iso(), port, args.upstream_port, args.upstream_timeout), flush=True)

    def stop(signum, frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()
    print("%s chain-text-proxy stopped after %d requests" % (now_iso(), proxy.seq), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
