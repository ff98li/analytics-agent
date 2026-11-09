#!/usr/bin/env python3
"""Scripted planner for the stack-v0110 dynamic smoke.

Serves POST /v1/chat/completions on loopback in the OpenAI chat-completions
shape that Lumilake's ``driver.api`` reads (``choices[0].message.content``).
The reply depends only on the node ids in the request's AVAILABLE NODES line,
never on a call counter:

    no node yet                      -> largest_company as n_largest
    n_largest present, n_income not  -> income_of wired to n_largest
    n_income present                 -> STOP

Each request body is written to --log-dir with the reply it got. No model and
no credential: the replies are fixed. Standard library only (Python 3.6+).
"""

import argparse
import http.server
import json
import os
import socketserver
import sys
import threading
import time

NODES_HEADER = "AVAILABLE NODES (existing, immutable, reference by id):"
MAX_BODY_BYTES = 1 << 20
MAX_LOGGED_REQUESTS = 50

ROUND_1_PLAN = {
    "next": "subgraph",
    "ops": [{"id": "n_largest", "ref": "largest_company", "inputs": []}],
}
ROUND_2_PLAN = {
    "next": "subgraph",
    "ops": [{"id": "n_income", "ref": "income_of", "inputs": ["n_largest"]}],
}
STOP_PLAN = {"next": "STOP"}


def available_nodes(body):
    """Return the node ids listed under AVAILABLE NODES in the system message."""
    messages = body.get("messages") if isinstance(body, dict) else None
    if not isinstance(messages, list):
        raise ValueError("request has no messages list")
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "system":
            continue
        content = message.get("content")
        if not isinstance(content, str):
            continue
        lines = content.splitlines()
        for index, line in enumerate(lines):
            if line.strip() == NODES_HEADER and index + 1 < len(lines):
                return [node.strip() for node in lines[index + 1].split(",") if node.strip()]
    raise ValueError("system message has no AVAILABLE NODES line")


def choose_plan(nodes):
    """Pick the scripted reply from the nodes that already exist."""
    if "n_income" in nodes:
        return STOP_PLAN
    if "n_largest" in nodes:
        return ROUND_2_PLAN
    return ROUND_1_PLAN


class PlannerServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True

    def __init__(self, log_dir):
        http.server.HTTPServer.__init__(self, ("127.0.0.1", 0), PlannerHandler)
        self.log_dir = log_dir
        self.lock = threading.Lock()
        self.received = 0

    def record(self, body, nodes, plan):
        with self.lock:
            self.received += 1
            sequence = self.received
        if sequence > MAX_LOGGED_REQUESTS:
            return
        entry = {
            "seq": sequence,
            "received_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "available_nodes": nodes,
            "reply": plan,
            "request": body,
        }
        path = os.path.join(self.log_dir, "request-%03d.json" % sequence)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as handle:
                json.dump(entry, handle, indent=2, sort_keys=True)
        except OSError as exc:
            sys.stderr.write("could not log request %d: %s\n" % (sequence, exc))


class PlannerHandler(http.server.BaseHTTPRequestHandler):
    timeout = 30
    server_version = "fake-planner"
    sys_version = ""

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self._reply(404, {"error": "unknown path"})
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY_BYTES:
            self._reply(413, {"error": "missing or oversized body"})
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            nodes = available_nodes(body)
        except ValueError as exc:
            self._reply(422, {"error": str(exc)})
            return
        plan = choose_plan(nodes)
        self.server.record(body, nodes, plan)
        self._reply(
            200,
            {
                "id": "fake-planner-%d" % self.server.received,
                "object": "chat.completion",
                "created": int(time.time()),
                "model": body.get("model", "scripted"),
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": json.dumps(plan)},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    def do_GET(self):
        self._reply(404, {"error": "unknown path"})

    def _reply(self, status, payload):
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port-file", required=True, help="where to write the bound port")
    parser.add_argument("--log-dir", required=True, help="directory for request logs")
    args = parser.parse_args()

    os.makedirs(args.log_dir, mode=0o700, exist_ok=True)
    server = PlannerServer(args.log_dir)
    port = server.server_address[1]
    tmp_path = "%s.tmp" % args.port_file
    with open(tmp_path, "w") as handle:
        handle.write("%d\n" % port)
    os.replace(tmp_path, args.port_file)
    print("fake-planner listening on 127.0.0.1:%d" % port, flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
